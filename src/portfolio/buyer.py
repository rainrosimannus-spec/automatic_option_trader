"""
Portfolio Buyer — three-tier long-term accumulation with put-entry mechanism.

Entry decision per stock:
  1. If price is already at/below target → direct buy
  2. Otherwise → sell cash-secured put at target strike price
     - If assigned → stock acquired at desired price minus premium
     - If expired → premium collected, re-sell put at same/lower strike

Tier-aware: different buy criteria for dividend, breakthrough, growth stocks.
"""
from __future__ import annotations

import math
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from typing import Optional

from ib_insync import IB, Stock, Option, LimitOrder, MarketOrder, Forex

from src.portfolio.symbols import broker_stock, broker_symbol, internal_symbol

from src.core import quote_units as qu
from src.core.logger import get_logger
from src.core.database import get_db
from src.portfolio.models import (
    PortfolioHolding, PortfolioTransaction, PortfolioWatchlist,
    PortfolioPutEntry, PortfolioState,
)
from src.portfolio.analyzer import HistoryFarmDead, PortfolioAnalyzer, StockAnalysis
from src.portfolio.config import PortfolioConfig
from src.portfolio.venues import partition_tradable
from src.portfolio.connection import _NON_SMART_EXCHANGES, _ensure_event_loop, get_portfolio_lock
from src.portfolio.ranker import (
    MarketRegime, CashPolicy, RankedSignal,
    rank_signals, detect_market_regime,
)

log = get_logger(__name__)


# Venues with an after-hours session, i.e. where order.outsideRth buys anything. US only.
# 2026-10-16: IBKR's own contract hours (tradingHours vs liquidHours) show an extended session for
# NVDA@SMART alone; Copenhagen, Amsterdam, Xetra, Zurich, London, Oslo and Toronto all have
# tradingHours == liquidHours. Carrying CAD/EUR/GBP/CHF/NOK/SEK/DKK here did two wrong things:
# _runway_floor gave them 0 minutes (an order could go out at the bell with nothing to catch it —
# the Ibiden failure mode), and the post-close "after-market" pass could only rest an unfillable
# order there. Asia/AU/ZA/IL reject out-of-hours orders outright (the HK 3690 case) and were never in.
_OUTSIDE_RTH_CCY = {"USD"}
# Currencies whose quotes reach this login in real time. Everywhere else the last 1-min bar is
# 10-21 minutes old (measured 2026-10-19), which is what cmp.ladder_plan's delayed_quote widens the
# leader's marketable cap for. Kept separate from _OUTSIDE_RTH_CCY: same set today, different meaning.
_REALTIME_QUOTE_CCY = {"USD"}

# Venues that advertise SMART in validExchanges but where SMART does NOT work at placement.
#
# TSEJ was in this set on the evidence "SMART silently hangs (permId=0, PendingSubmit,
# cancel→Error 10147), never a fill in 22 attempts". 2026-07-30: that evidence is CONTAMINATED and
# TSEJ is removed. Every one of those 22 attempts carried an illegal price — the limit was
# round(px, 2) and Tokyo quotes no fractional yen, so IBKR could never accept any of them. The
# retained logs show it without exception: 41556.75, 64641.6, 43683.27, 69244.5, 38330.7, 55697.1,
# 62269.8, 43596.9, 43405.95, 59978.4, 70611.3, 71164.05. And permId=0/PendingSubmit/10147 is
# precisely the signature the same bug produced on AEB (ASML), NSE (ITC) and TASE (NICE) — venues
# never blacklisted — while INGA filled on AEB through the identical code because €28.14 happened
# to land on a legal tick. So the hang is explained by the price, not by SMART.
#
# Forcing native then made things strictly worse: with a legal price (34850) IBKR now REJECTS
# outright with Error 10311 "This order will be directly routed to TSEJ ... Restriction is
# specified in Precautionary Settings", i.e. the gateway forbids direct routing. Native is a
# confirmed dead end; SMART is merely unproven. Empty set = trust validExchanges everywhere.
#
# NOT YET PROVEN: that SMART fills on TSEJ. It has never been tried with a legal price. The first
# such order is the test — watch for an ack (Submitted/PreSubmitted) rather than PendingSubmit.
_SMART_HANGS_EXCH: set[str] = set()

# Board lot (trading unit) by currency, used only as a FALLBACK when IBKR's ContractDetails
# doesn't report a size increment. Some venues reject any order size that isn't a multiple of
# the trading unit (Tokyo: Error 461 "should be a multiple of 100"). Tokyo standardised every
# TSE name to a 100-share unit in 2018, so JPY→100 is safe. Other venues rely on IBKR's own
# sizeIncrement/minSize (see _board_lot) so we never wrongly round a venue that trades in 1s.
_CCY_BOARD_LOT = {"JPY": 100}


def _sub_lot_verdict(shares: int, lot: int, lot_value: float | None, eff_max: float | None) -> str:
    """What to do when a sized buy is below one board lot: "round_up" to exactly one lot, or "skip".

    Flooring to the lot gives 0 shares, and leaving the card 'approved' had the 30s executor
    re-qualifying the contract and logging portfolio_order_below_one_lot forever — 938 times on
    2026-09-09 for 6920 (gap 66 sh vs a 100-sh lot) — while the name sat 10% underweight. The
    lot is the smallest fill the venue allows, so:
      * gap >= half a lot → buy one lot. Overshoots the target by < half a lot, inside the
        ~10% band the compounder already tolerates; and never larger than eff_max (the NLV-scaled
        per-order cap from single_buy_bounds) when that and the lot's value are known.
      * gap < half a lot → skip: the overshoot would exceed the gap itself. The card is retired
        (not retried) and the next scan re-sizes once the gap has grown.
    Pure; lot_value/eff_max may be None (unknown FX / config) → only the half-lot rule applies."""
    if shares * 2 < lot:
        return "skip"
    if lot_value and eff_max and lot_value > eff_max:
        return "skip"
    return "round_up"


def _board_lot(details, currency: str | None) -> int:
    """Trading unit (board lot) for a contract. Prefer what IBKR reports for THIS contract
    (sizeIncrement, then minSize); fall back to the venue's known unit by currency; default 1
    (any size legal, e.g. US). Order sizes must be floored to a multiple of this or lot-based
    venues reject them (Error 461)."""
    for attr in ("sizeIncrement", "minSize"):
        try:
            v = int(float(getattr(details[0], attr, 0) or 0)) if details else 0
        except Exception:
            v = 0
        if v > 1:
            return v
    return _CCY_BOARD_LOT.get((currency or "").upper(), 1)


def _outside_rth_ok(currency: str | None) -> bool:
    return (currency or "USD").upper() in _OUTSIDE_RTH_CCY


# Venue sessions live in src.portfolio.venue_hours: a minute-exact table copied from IBKR's
# liquidHours (closing auctions included, lunch breaks as segments) plus a live overlay of IBKR's
# per-day calendar (holidays, half-days) refreshed every scan. A currency MISSING from the table means
# "scan anyway" (always open), which is how NICE (ILS) got ordered into a shut Tel Aviv exchange at
# 00:09 UTC on a Friday — every currency the watchlist can hold must be listed there.
from src.portfolio import venue_hours as _vh
_MON_FRI = _vh.MON_FRI
_MARKET_HOURS = _vh.MARKET_HOURS
_EARLY_CLOSE = _vh.EARLY_CLOSE


def _venue_now(currency: str | None):
    """`datetime.now` in the venue's zone — read through THIS module's datetime so tests freeze one clock."""
    import pytz
    spec = _MARKET_HOURS.get((currency or "").upper())
    if not spec:
        return None
    return datetime.now(pytz.timezone(spec[0]))


def _sessions_now(currency: str | None, exchange: str | None = None):
    """(now, sessions) for the venue-local day: sessions are aware (start, end) pairs, () when the
    venue is shut all day (weekend, holiday), None when the currency is unmapped."""
    now = _venue_now(currency)
    if now is None:
        return None, None
    return now, _vh.sessions_for(currency, now, exchange)


def _session_close(currency: str | None, exchange: str | None = None):
    """(now, close) — the END of the day's final session (closing auction included), or (now, None)."""
    now, sessions = _sessions_now(currency, exchange)
    if now is None or not sessions:
        return now, None
    return now, sessions[-1][1]


def _market_open(currency: str | None, exchange: str | None = None) -> bool:
    """True when the venue that settles `currency` is in a trading session right now — minute-exact,
    lunch breaks excluded, holidays/half-days honoured when IBKR's calendar overlay knows the day.

    Unknown currency → True (scan anyway), matching the long-standing behaviour for names whose
    venue we haven't mapped. Prefer adding the currency to venue_hours over relying on that fallback."""
    now, sessions = _sessions_now(currency, exchange)
    if now is None:
        return True
    return any(start <= now < end for start, end in (sessions or ()))


def _late_session(currency: str | None, minutes: int, min_runway: int = 0) -> bool:  # noqa: C901
    """True when the venue that settles `currency` is within its FINAL `minutes` of the regular session,
    but with at least `min_runway` minutes still to run.

    Used to defer GREEN compounder buys to the late session — those below-fair, pulling-back names drift
    down intraday, so a late entry is measurably cheaper. Shares the _MARKET_HOURS table with _market_open
    (the table must not fork). Unknown currency → True (no venue map ⇒ don't gate, matching _market_open's
    scan-anyway fallback). minutes<=0 also returns True (gate disabled) so callers can no-op it via config.

    `min_runway` closes the other end of the window. Being inside the window says nothing about
    how much of it is LEFT, and an order placed with under a minute to run cannot fill: on 2026-09-21/22
    the scan grid landed at 05:58 UTC against an 06:00 UTC Tokyo/Sydney close and, after the executor's
    30s-per-order cycle, XRO reached ASX with 38 seconds and 6146 never left PreSubmitted. Refusing is
    strictly better than placing — there is no after-hours rescue on these venues (_aftermarket is gated
    to outside-RTH currencies), so the alternative to waiting for tomorrow's window is a dead order plus
    two hours of stale-cancel churn. min_runway=0 preserves the original behaviour exactly."""
    if minutes <= 0:
        return True
    now, close_dt = _session_close(currency)
    if now is None:
        return True                     # unmapped currency: no gate
    if close_dt is None:
        return False                    # shut all day (weekend, holiday)
    return (close_dt - timedelta(minutes=minutes)) <= now < (close_dt - timedelta(minutes=max(0, min_runway)))


def _runway_floor(currency: str | None, cc) -> int:
    """Minutes of session an order must have left before it is placed — 0 where the venue has an
    after-hours session (US: a limit placed at the bell still has the after-market hour, and the
    September record shows the closing auction FILLS), the configured floor everywhere else — Asia,
    Australia, South Africa, Israel AND Europe/Canada (no extended session on any of them per IBKR's
    contract hours, 2026-10-16), where a 3-minute order is a burnt day (Tencent/Pop Mart)."""
    if _outside_rth_ok(currency):
        return 0
    return max(0, int(getattr(cc, "late_session_min_runway_minutes", 0) or 0))


def _aftermarket(currency: str | None, minutes: int) -> bool:
    """True in the first `minutes` AFTER a venue's regular close — the after-hours fill window.

    _late_session lets a GREEN compounder buy fill in the last minutes BEFORE the close; this is the
    fallback for budget that STILL didn't fill by the bell: keep the name buyable for `minutes` into
    the after-hours session so a limit the market ran past intraday (or a cancel-and-reprice) gets
    another chance to fill after close, instead of the day's budget rolling to tomorrow. The compounder
    order already carries order.outsideRth (_outside_rth_ok), so it can transact in extended hours.

    Gated to venues WITH an after-hours session (US only — see _OUTSIDE_RTH_CCY): everywhere else an
    order placed after the close would just rest unfillable (or be refused outright). Shares the
    _MARKET_HOURS close_h with _late_session (the table must not fork). minutes<=0 disables it. Note
    the seamless handoff from _market_open (goes False at the session close) to this window."""
    if minutes <= 0 or not _outside_rth_ok(currency):
        return False
    now, close_dt = _session_close(currency)
    if now is None or close_dt is None:
        return False
    return close_dt <= now < close_dt + timedelta(minutes=minutes)


# ── Permission-block registry ────────────────────────────────────────────────────────────
# When an order is rejected because the account isn't permissioned to trade that exchange yet
# (IBKR Error 200 "No security definition" / "no trading permission" — e.g. Hong Kong/3690
# before worldwide perms activate), we pause the SYMBOL for a cooldown so the compounder scan
# stops re-creating doomed suggestions for it and the day's deploy budget flows to names that
# can actually fill. The name stays ranked/visible in the universe — it's just not given budget
# until the block expires (auto-retries) or perms are granted. In-memory: a restart clears it,
# so a blocked name gets one fresh attempt post-restart, then re-blocks if still failing.
_PERMISSION_BLOCK_HOURS = 24.0
# Symbols already reported as sitting on an unpermissioned venue. The scan runs every couple of
# hours and the watchlist barely changes, so log the fact once per process rather than on every
# pass — it is a standing condition, not an event.
_untradable_logged: set[str] = set()

_permission_blocked: dict[str, datetime] = {}


def _mark_permission_blocked(symbol: str, hours: float = _PERMISSION_BLOCK_HOURS) -> None:
    if symbol:
        _permission_blocked[symbol] = datetime.utcnow() + timedelta(hours=hours)
        log.warning("portfolio_symbol_permission_blocked", symbol=symbol, hours=hours)


def _is_permission_blocked(symbol: str) -> bool:
    until = _permission_blocked.get(symbol)
    if not until:
        return False
    if datetime.utcnow() < until:
        return True
    _permission_blocked.pop(symbol, None)   # cooldown elapsed — allow a retry
    return False


# Freeze selector lives in compounder.frozen_dropouts (SINGLE SOURCE OF TRUTH shared with the
# dashboard display path build_signals_from_watchlist, so the buy targets and the /watchlist tab
# never drift). Imported here for the run_compounder call site and the buyer-level unit tests.
from src.portfolio.compounder import frozen_dropouts as _frozen_dropouts


def _order_blocked_by_permission(trade) -> bool:
    """True if an order's cancel/rejection was a permission / no-security-definition error
    (the account can't trade that exchange yet), vs a transient cancel. Reads the IBKR
    TradeLogEntry codes/messages — Error 200 is the Hong Kong/3690 case."""
    try:
        for entry in (getattr(trade, "log", None) or []):
            code = getattr(entry, "errorCode", 0) or 0
            msg = (getattr(entry, "message", "") or "").lower()
            if code == 200 or "no security definition" in msg or "permission" in msg:
                return True
    except Exception:
        pass
    return False


# _ensure_event_loop imported from connection.py


# Tracks when each symbol was FIRST seen stuck in 'PendingSubmit' (so a freshly-placed order that's
# briefly PendingSubmit before it transmits isn't mistaken for stuck). In-memory; cleared on restart.
_pending_submit_since: dict[str, datetime] = {}
# ── Venue tick-size rounding ────────────────────────────────────────────────────────────
# Every limit price used to be `round(price, 2)`, which is only legal where the minimum tick IS
# 0.01. On any coarser grid IBKR accepts the order into PendingSubmit, never assigns a permId, and
# it sits there until our own stuck-order guard cancels it and (wrongly) blames "venue rights".
# 2026-07-28 evidence — every foreign order ever placed by the compounder hung on an illegal price:
#   6146  TSEJ  ¥55,697.1   6920 TSEJ ¥38,330.7   4385 TSEJ ¥3,858.77   (Tokyo has no fractional yen)
#   ITC   NSE   ₹287.28     (NSE tick ₹0.05)      NICE TASE 29,165.1    (agorot grid)
#   ASML  AEB   €1,404.69   (Euronext tick at €1.4k is €0.50, not €0.01)
# The control that proves it is not permissions/routing/currency: INGA filled on the SAME venue in
# the SAME currency at €28.14 — because at €28 the Euronext tick really is €0.01. US names always
# filled for the same reason. IBKR reports the grid as ContractDetails.minTick; use it.
_MIN_TICK_CACHE: dict[int, float] = {}      # conId -> minTick

# IBKR's ContractDetails.minTick is a FLOOR, not the applicable tick. On venues with a
# price-banded tick table it reports the FINEST tick across every band, so at a high price it is
# far too fine to be legal. 2026-07-29 proved it on Tokyo: minTick came back 0.1 for both names,
# so the snap was a no-op and the orders hung exactly as before —
#   6920  raw 35,617.2  -> "ticked" 35,617.2   (TSE has no fractional yen at ANY price)
#   6146  raw 52,471.05 -> "ticked" 52,471.0   (real grid there is Y100)
# So: take max(IBKR minTick, the band tick for this venue at this price). Rounding onto a COARSER
# grid is always legal on a finer one, so where a venue's band depends on data we don't have
# (TSE's TOPIX100 split, Euronext's liquidity bands) we deliberately use the COARSER table. The
# cost is at most one tick of price — Y100 on Y52,471 is 0.19%, and a BUY rounds DOWN, so it only
# ever bids slightly less.
#
# Tokyo Stock Exchange, non-TOPIX100 table (the coarser of the two; a multiple of Y100 is also a
# valid multiple of the TOPIX100 Y50). Pairs are (upper price bound inclusive, tick).
_TSE_TICK_BANDS: list[tuple[float, float]] = [
    (3_000, 1), (5_000, 5), (30_000, 10), (50_000, 50), (300_000, 100),
    (500_000, 500), (3_000_000, 1_000), (5_000_000, 5_000),
    (30_000_000, 10_000), (50_000_000, 50_000),
]
_TSE_TICK_ABOVE = 100_000.0


# Tel Aviv, in AGOROT (the quote AND order unit). IBKR's market rule 1266 is the same table in
# shekels — (0→0.001, 10→0.01, 100→0.1, 1000→1) — i.e. in the DISPLAY unit, quote / priceMagnifier.
# Mapped 2026-10-16 with what-if orders on ESLT: 999.5 ok; 9,999 ok; 50,010 ok / 50,001 refused;
# 100,010 refused; 231,900 ok / 231,850 / 231,810 / 231,801 refused (Error 110). Lower edges inclusive.
_TASE_TICK_BANDS = ((1_000, 0.1), (10_000, 1.0), (100_000, 10.0))
_TASE_TICK_ABOVE = 100.0


# SGX "Forced Order Range" (SGX Rulebook): the exchange REJECTS a limit order priced more than 30
# minimum bids from the last traded price; the Force Key override exists only on human terminals,
# and IBKR relays the refusal as a bare Cancelled with no message. 2026-11-04 and 11-11: every
# queue-leader buy on SGX (DBS, OCBC) carried the 1.5% delayed-venue premium = ~110 ticks above the
# tape and died in 3 s; a non-leader bid just below the market (SGX Ltd) rested fine. Stay inside the
# band with margin for the quote delay: the reference is a 10–20 min old print on this login, and
# 2026-11-12 showed a 25-tick cushion is too thin (DBS slid 11 ticks during the lag → 71.40 vs a live
# 71.04 = 36 ticks → refused; DBS moves >5 ticks in 15 min 22% of the time in the buy window). At
# 10 ticks none of DBS/OCBC/SGX Ltd moved far enough in 20 sessions to be refused; a buy limit above
# the ask fills AT the ask, so a smaller cushion never raises the price paid — it only rests the order
# below the ask (~7% of the time on DBS) instead of paying up. The band is ASYMMETRIC: the lower side
# keeps 25 ticks, because a 10-tick floor silently killed every SGX dip bid (S68's −1% = 21 ticks,
# 11-13/11-16 "no_rungs") — that bid is only refused if the price ROSE >5 ticks during the lag.
_SGX_TICKS_ABOVE_REFERENCE = 10   # BUY limit above the reference is clamped down to this
_SGX_TICKS_BELOW_REFERENCE = 25   # BUY limit further below than this is not sent
_SGX_FORCED_ORDER_RANGE_TICKS = _SGX_TICKS_ABOVE_REFERENCE   # kept for log readers / tests
# SGX minimum bid sizes for stocks: below S$0.20 → 0.001; S$0.20–1.995 → 0.005; S$2.00 and up → 0.01.
_SGX_TICK_BANDS: list[tuple[float, float]] = [(0.1999, 0.001), (1.9999, 0.005), (float("inf"), 0.01)]


def _sgx_tick(price: float) -> float:
    for bound, tick in _SGX_TICK_BANDS:
        if price <= bound:
            return tick
    return 0.01


def _sgx_range_clamp(price: float, reference: float | None,
                     ticks: int = _SGX_TICKS_ABOVE_REFERENCE,
                     ticks_below: int | None = None) -> tuple[float | None, str]:
    """Keep a BUY limit inside SGX's forced order range around `reference` (the last trade).

    Returns (price, note): the price unchanged ("ok"), clamped DOWN to reference + ticks ("clamped",
    a marketable limit still fills at the ask), or None ("below") when the bid sits more than `ticks`
    below the reference — the exchange would refuse it, so the caller must not send it. Unknown
    reference → unchanged ("no_reference")."""
    if not reference or reference <= 0 or not price or price <= 0:
        return price, "no_reference"
    tick = _sgx_tick(reference)
    if ticks_below is None:
        ticks_below = _SGX_TICKS_BELOW_REFERENCE if ticks == _SGX_TICKS_ABOVE_REFERENCE else ticks
    hi = reference + ticks * tick
    lo = reference - ticks_below * tick
    if price > hi + 1e-9:
        return _round_to_tick(hi, tick, "BUY"), "clamped"
    if price < lo - 1e-9:
        return None, "below"
    return price, "ok"


def _sgx_reference_price(ib, contract, fallback: float | None) -> float | None:
    """Last traded price for the SGX band: the current daily bar's close (a 10–20 min delayed print on
    this login, which is why the band keeps a 20-tick margin), else the caller's fallback."""
    try:
        with get_portfolio_lock():
            bars = ib.reqHistoricalData(contract, endDateTime="", durationStr="1 D",
                                        barSizeSetting="1 day", whatToShow="TRADES", useRTH=True)
        if bars and float(bars[-1].close or 0) > 0:
            return float(bars[-1].close)
    except Exception:
        pass
    return fallback if fallback and fallback > 0 else None


def _venue_band_tick(currency: str | None, price: float) -> float:
    """Conservative tick for venues whose grid widens with price and whose IBKR minTick lies.

    Returns 0.0 when we have no table for the venue — the caller then trusts IBKR's minTick, i.e.
    today's behaviour. Only add a venue here once its table is known; a wrong table is worse than
    none, because it would move prices off a grid that was already legal.
    """
    if not price or price <= 0:
        return 0.0
    if (currency or "").upper() == "JPY":
        for bound, tick in _TSE_TICK_BANDS:
            if price <= bound:
                return float(tick)
        return _TSE_TICK_ABOVE
    if (currency or "").upper() == "ILS":
        for bound, tick in _TASE_TICK_BANDS:
            if price < bound:
                return float(tick)
        return _TASE_TICK_ABOVE
    return 0.0


def _round_to_tick(price: float, min_tick: float | None, action: str = "BUY") -> float:
    """Snap `price` onto the venue's tick grid. BUY rounds DOWN, SELL rounds UP — never cross the
    price you intended by rounding. Falls back to the legacy 2dp when the tick is unknown, so a
    contract-details hiccup degrades to today's behaviour instead of blocking the order."""
    if not price or price <= 0:
        return price
    if not min_tick or min_tick <= 0:
        return round(price, 2)
    steps = price / min_tick
    steps = math.floor(steps + 1e-9) if action.upper() == "BUY" else math.ceil(steps - 1e-9)
    snapped = steps * min_tick
    # Decimals implied by the tick (0.01 -> 2, 0.5 -> 1, 10 -> 0); guards float dust like 1424.9999997.
    dec = max(0, min(6, -int(math.floor(math.log10(min_tick))) if min_tick < 1 else 0))
    return round(snapped, dec)


def _min_tick_for(ib, contract, details=None) -> float | None:
    """ContractDetails.minTick for a qualified contract, cached by conId. `details` reuses a
    reqContractDetails result the caller already fetched (the routing path always has one).
    Returns None when unknown — callers then keep the legacy 2dp rounding."""
    try:
        if details:
            t = float(getattr(details[0] if isinstance(details, list) else details, "minTick", 0) or 0)
            if t > 0:
                if getattr(contract, "conId", 0):
                    _MIN_TICK_CACHE[contract.conId] = t
                return t
        cid = getattr(contract, "conId", 0)
        if cid and cid in _MIN_TICK_CACHE:
            return _MIN_TICK_CACHE[cid]
        with get_portfolio_lock():
            det = ib.reqContractDetails(contract)
        if det:
            t = float(getattr(det[0], "minTick", 0) or 0)
            if t > 0:
                if cid:
                    _MIN_TICK_CACHE[cid] = t
                return t
    except Exception as e:
        log.warning("portfolio_min_tick_lookup_failed",
                    symbol=getattr(contract, "symbol", "?"), error=str(e))
    return None


# A bar older than this is not "live" — keep the analyzer price. 1,500 s, not 600: this login has
# no real-time subscription outside the US, so the last one-minute bar is 10-16 minutes old on
# every open Asian/European venue (measured 2026-10-19: Amsterdam 932 s, London 932 s, Singapore
# 632 s). At 600 s the refresh NEVER fired (zero compounder_price_refreshed in its first four days)
# and 6857 went out twice at the 11:30 JST morning close while Tokyo traded 2.5% higher. A
# 15-minute-old print is still far closer than a four-hour-old session close.
_FRESH_PRICE_MAX_AGE_S = 1500


def _fresh_bar_price(ib, contract, currency: str | None, max_age_s: int = _FRESH_PRICE_MAX_AGE_S):
    """The last one-minute bar's close, in MAJOR units, if it is younger than `max_age_s`; else None.

    The analyzer prices a name from its DAILY bar fetched outside regular hours on the SMART
    aggregate. 2026-10-16 that read Ibiden at ¥9,607 while Tokyo traded at ¥9,780, so a 0.7%
    discount became a 2.5% one and the order never came close. Worse, IBKR's partial daily bar for
    Tokyo FREEZES at the 11:30 morning-session close for the whole afternoon (2026-10-19: 6857 read
    ¥33,560 from 12:10 to 15:10 JST against a ¥34,240-34,600 market). One-minute bars follow the
    market with the login's data delay (10-16 min outside the US, no subscription) and cost one
    history request per ORDER, not per name scanned. Freshness is checked on the bar's own
    timestamp: a stale answer (shut venue, history farm lagging) returns None and the caller keeps
    the price it had. Never raises."""
    from src.portfolio.connection import get_portfolio_lock
    for use_rth in (True, False):
        try:
            with get_portfolio_lock():
                bars = ib.reqHistoricalData(contract, endDateTime="", durationStr="1800 S",
                                            barSizeSetting="1 min", whatToShow="TRADES",
                                            useRTH=use_rth, formatDate=2, timeout=6)
        except Exception as e:
            log.info("compounder_fresh_price_failed", symbol=getattr(contract, "symbol", "?"),
                     use_rth=use_rth, error=str(e) or repr(e))
            continue
        if not bars:
            continue
        last = bars[-1]
        try:
            ts = last.date
            if getattr(ts, "tzinfo", None) is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - ts).total_seconds()
        except Exception:
            continue
        close = float(last.close or 0)
        if close > 0 and 0 <= age <= max_age_s:
            return float(qu.quote_to_major(close, currency)), age
        # INFO, not debug: when this path yields nothing the order goes out on the analyzer's daily
        # bar, and that silence hid four days of a refresh that never once fired.
        log.info("compounder_fresh_price_stale", symbol=getattr(contract, "symbol", "?"),
                 use_rth=use_rth, age_s=round(age), close=close, max_age_s=max_age_s)
    return None


def _price_magnifier(details=None) -> float:
    """ContractDetails.priceMagnifier (1 when absent) — the DISPLAY scale, nothing more.

    Tel Aviv quotes ESLT at 231,864 agorot with priceMagnifier=100: TWS displays ₪2,318.64, but the
    API order is still priced in AGOROT, like the quote. What IS in the display unit is the tick
    table: market rule 1266 reads (0→0.001, 10→0.01, 100→0.1, 1000→1) in shekels, so the tick in
    order units is the rule increment at (price / magnifier), times the magnifier.

    Proven 2026-10-16 — the opposite of what 93e0829 assumed. That commit divided the order price by
    the magnifier and sent 178 ESLT at 2,318 (= ₪23.18 against a ₪2,302 market): IBKR accepted it
    ("Submitted"), it sat below the market for 55 minutes and expired unfilled at the Friday close.
    A what-if at 231,800 for 178 shares carries commission ₪412.60 (0.1% of ₪412,604); at 2,318
    the commission is the ₪15 minimum (notional ₪4,126). And the Oct-14 refusal of 219,954 was a
    TICK error, not a unit error: at that level the grid is 100 agorot (231,900 ok, 231,850 refused).
    London (pence, magnifier 1) is unaffected either way."""
    try:
        d = details[0] if isinstance(details, list) else details
        m = float(getattr(d, "priceMagnifier", 1) or 1)
        return m if m > 0 else 1.0
    except Exception:
        return 1.0


_MARKET_RULE_CACHE: dict[int, list] = {}        # ruleId -> [PriceIncrement, ...]


def _market_rule_tick(ib, details, exchange: str | None, price: float) -> float:
    """The AUTHORITATIVE tick: IBKR's own market rule for this venue at this price.

    ContractDetails.marketRuleIds is a comma-separated list positionally aligned with
    validExchanges, and reqMarketRule(id) returns the venue's real banded increment table as
    (lowEdge, increment) pairs. This is what minTick should have been — minTick is only the finest
    increment in that table, which is why Tokyo reported 0.1 for a name trading at Y52,471 whose
    actual grid is Y100.

    The rule table is in the DISPLAY unit (quote / priceMagnifier): Tel Aviv's rule 1266 reads
    1000→1 in shekels while orders are in agorot, so the band is looked up at price/magnifier and
    the increment is returned times the magnifier (see _price_magnifier). Magnifier 1 elsewhere.

    Cached by rule id (the tables are static). Returns 0.0 if anything is unavailable, so the
    caller falls back to minTick / the hardcoded band table.
    """
    try:
        d = details[0] if isinstance(details, list) else details
        if d is None:
            return 0.0
        magnifier = _price_magnifier(d)
        price = float(price) / magnifier
        rule_ids = [r.strip() for r in (getattr(d, "marketRuleIds", "") or "").split(",") if r.strip()]
        exchanges = [e.strip().upper() for e in (getattr(d, "validExchanges", "") or "").split(",")]
        if not rule_ids:
            return 0.0
        rid = None
        want = (exchange or "").strip().upper()
        for ex, r in zip(exchanges, rule_ids):
            if ex == want:
                rid = r
                break
        if rid is None:
            rid = rule_ids[0]           # fall back to the primary listing's rule
        rid_i = int(rid)
        increments = _MARKET_RULE_CACHE.get(rid_i)
        if increments is None:
            with get_portfolio_lock():
                increments = ib.reqMarketRule(rid_i) or []
            _MARKET_RULE_CACHE[rid_i] = increments
        best = 0.0
        for inc in increments:
            try:
                if float(inc.lowEdge) <= price:
                    best = float(inc.increment)
            except Exception:
                continue
        return best * magnifier if best > 0 else 0.0
    except Exception as e:
        log.warning("portfolio_market_rule_lookup_failed",
                    exchange=exchange, price=price, error=str(e))
        return 0.0


def _effective_tick(ib, contract, price: float, details=None,
                    currency: str | None = None, exchange: str | None = None) -> float | None:
    """The tick to round on — the COARSEST of every source that claims to know.

    Priority of truth is really: IBKR market rule > our band table > minTick. We take the max of
    all three rather than the first available, because a price on a COARSER grid is always legal on
    a finer one, so an over-coarse answer costs at most one tick (and a BUY rounds down, so it only
    ever bids less) while an over-fine answer hangs the order in PendingSubmit forever.

    None when nothing knows anything — _round_to_tick then falls back to the legacy 2dp.
    """
    # minTick is in the display unit as well (ESLT: 0.001 shekel = 0.1 agorot) — scale it when the
    # details are at hand; without them the ILS band table above is the safety net.
    ibkr_tick = (_min_tick_for(ib, contract, details=details) or 0.0) * _price_magnifier(details)
    band_tick = _venue_band_tick(currency or getattr(contract, "currency", None), price)
    rule_tick = _market_rule_tick(
        ib, details, exchange or getattr(contract, "exchange", None), price)
    eff = max(ibkr_tick, band_tick, rule_tick)
    return eff if eff > 0 else None


# Park/un-park hysteresis. The two legs are driven by the same target from different sides, so any
# residual wobble (a late partial fill, a target that moved between scans) can put a BUY right behind
# a SELL on the same ETF — paying both spreads to end up where we started. Records the last un-park so
# the parker can stand off for a cool-down. In-process; a restart clears it, which is fine — the worst
# case is one allowed round trip, not a loop.
_last_unpark_at: dict[str, datetime] = {}
_PARK_COOLDOWN_MINUTES = 30.0


def _recently_unparked(sym: str, minutes: float = _PARK_COOLDOWN_MINUTES) -> bool:
    ts = _last_unpark_at.get(sym or "")
    if not ts:
        return False
    return (datetime.utcnow() - ts).total_seconds() < minutes * 60.0


_LIVE_FX_CACHE: dict[str, float] = {}      # ccy -> LOCAL->BASE multiplier, resolved from IBKR


def resolve_fx_rate(ib, ccy: str, base: str) -> float | None:
    """LOCAL→BASE rate for `ccy`, from IBKR — the SAME broker that books the trade.

    Order: the account cache (IBKR's own ExchangeRate, written hourly) → a live snapshot of the
    IBKR FX pair → None.

    Why the pair fallback exists: IBKR reports an ExchangeRate only for currencies the account
    ALREADY HOLDS, so a first-ever buy in a new currency has no cached rate. Gating purely on the
    cache would deadlock those names forever — they can never be bought, so the rate never appears.
    HKD/AUD/ZAR are all in that state today (3690, 2318, XRO, CFR) even though IBKR quotes
    EUR.HKD / EUR.AUD / EUR.ZAR perfectly well.

    Returning None is a genuine "this currency is not dealable here", not a missing lookup: it means
    IBKR could not qualify the pair in EITHER direction. INR is the live example — no EURINR and no
    INREUR exist, because INR is not convertible for a non-resident account. That is also why an
    external rate source would NOT unblock India: the rate is not the blocker, the absence of any
    tradeable pair is. Pulling a mid off the internet would only let us size an order we still
    cannot fund, whose settlement would open an INR loan the debit-closer cannot repay (it needs the
    same non-existent pair). Fail closed instead.
    """
    if not ccy or ccy.upper() == (base or "").upper():
        return 1.0
    ccy = ccy.upper()
    from src.portfolio import fx as _pfx
    rates = _pfx.load_fx_rates()
    if _pfx.has_rate(ccy, rates):
        return _pfx.rate_to_base(ccy, rates)
    if ccy in _LIVE_FX_CACHE:
        return _LIVE_FX_CACHE[ccy]
    pair = None
    try:
        with get_portfolio_lock():
            for sym, cur in ((base, ccy), (ccy, base)):
                cand = Forex(sym + cur)
                try:
                    ib.qualifyContracts(cand)
                except Exception:
                    cand = None
                if cand is not None and getattr(cand, "conId", 0):
                    pair = cand
                    break
    except Exception as e:
        log.warning("portfolio_fx_pair_qualify_failed", ccy=ccy, base=base, error=str(e))
        return None
    if pair is None:
        log.warning("portfolio_fx_rate_undealable", ccy=ccy, base=base,
                    note="no FX pair in either direction — currency not dealable on this account")
        return None
    ccy_per_base = _fx_rate_ccy_per_base(ib, pair, base, ccy)
    if not ccy_per_base or ccy_per_base <= 0:
        log.warning("portfolio_fx_rate_unpriced", ccy=ccy, base=base, pair=pair.symbol)
        return None
    rate = 1.0 / ccy_per_base                     # ccy-per-base → base-per-ccy (LOCAL→BASE)
    # Sanity band: a real FX rate sits far inside this. Catches an inverted or garbage snapshot
    # before it turns into a share count.
    if not (1e-6 < rate < 1e6):
        log.warning("portfolio_fx_rate_out_of_band", ccy=ccy, rate=rate)
        return None
    _LIVE_FX_CACHE[ccy] = rate
    log.info("portfolio_fx_rate_from_pair", ccy=ccy, base=base, pair=pair.symbol, rate=rate)
    return rate


_STUCK_PENDING_SECONDS = 240.0      # PendingSubmit longer than this → never reached the exchange


def _cancel_portfolio_order_id(ib, order_id) -> bool:
    """Cancel a single portfolio order by id. LOOP-SAFE: ib.trades() is a pure cached-list read and
    ib.cancelOrder() is fire-and-forget (sends, no await) — NEITHER drives the asyncio loop (the wedge
    came from the analyzer's reqHistoricalData run_until_complete, not from cancel/trades). Serialized
    under get_portfolio_lock like every other IBKR call."""
    from src.portfolio.connection import get_portfolio_lock, _ensure_event_loop
    try:
        _ensure_event_loop()
        with get_portfolio_lock():
            for t in ib.trades():                       # pure property read — loop-free
                if getattr(getattr(t, "order", None), "orderId", None) == order_id:
                    ib.cancelOrder(t.order)             # fire-and-forget — loop-free
                    return True
    except Exception as e:
        log.warning("compounder_stuck_cancel_failed", order_id=order_id, error=str(e))
    return False


def detect_stuck_orders_from_cache(ib=None) -> int:
    """Prompt detector for orders that never reach the exchange (RACE/BVME PendingSubmit).

    DETECTION is loop-safe — reads ONLY the already-refreshed in-memory portfolio pending-orders cache
    (no IBKR calls). A compounder STK BUY that stays 'PendingSubmit' longer than _STUCK_PENDING_SECONDS
    can't fill at any price → venue-block the name (the deploy queue skips it and routes the budget to
    the next buy) + cancel its orphaned suggestion card. When `ib` is provided, ALSO cancel the stuck
    IBKR order(s) for the just-blocked names via _cancel_portfolio_order_id (loop-free fire-and-forget
    cancel — see that helper) so the order leaves the dashboard within ~5 min instead of lingering until
    the 4h scan. Do NOT reintroduce ib.trades()/cancelOrder into the *detection* path or run them for
    every order each tick — the earlier sweep that did so contended on the shared loop and wedged it
    (reverted 14ad4e0); here IBKR is touched only on the rare block event. Runs every ~5 min from
    job_portfolio_health_check.
    """
    from src.portfolio.connection import get_cached_portfolio_pending_orders
    from src.core.suggestions import TradeSuggestion
    now = datetime.utcnow()
    blocked: list[str] = []
    stuck_ids: dict[str, list] = {}     # sym -> [order_id] of its stuck PendingSubmit orders
    try:
        pending = get_cached_portfolio_pending_orders() or []
        cur_stuck: set[str] = set()
        for o in pending:
            if (o.get("sec_type") == "STK" and str(o.get("action") or "").upper() == "BUY"
                    and o.get("status") == "PendingSubmit"):
                sym = o.get("symbol")
                if not sym:
                    continue
                cur_stuck.add(sym)
                stuck_ids.setdefault(sym, []).append(o.get("order_id"))
                first = _pending_submit_since.setdefault(sym, now)
                if (now - first).total_seconds() >= _STUCK_PENDING_SECONDS and not _is_permission_blocked(sym):
                    _mark_permission_blocked(sym, hours=6.0)
                    blocked.append(sym)
        # Forget symbols no longer stuck (transmitted / filled / cancelled) so they get a clean retry.
        for sym in list(_pending_submit_since):
            if sym not in cur_stuck:
                _pending_submit_since.pop(sym, None)
        if blocked:
            with get_db() as db:
                ghosts = db.query(TradeSuggestion).filter(
                    TradeSuggestion.source == "portfolio",
                    TradeSuggestion.action == "buy_stock",
                    TradeSuggestion.status.in_(("submitted", "approved", "queued")),
                    TradeSuggestion.symbol.in_(blocked),
                ).all()
                for g in ghosts:
                    g.status = "cancelled"
                    # State the OBSERVATION, not a cause. This note used to read "(venue rights)",
                    # which is a guess this code never verifies — it reads no IBKR error code. That
                    # guess cost three weeks: every foreign order was hanging on an illegal tick-grid
                    # price (see _round_to_tick), while the dashboard confidently reported a
                    # permissions problem the account did not have.
                    g.review_note = (f"Order sat PendingSubmit >{int(_STUCK_PENDING_SECONDS)}s and was "
                                     f"never acknowledged by the venue — cancelled, budget to next. "
                                     f"Cause unverified (check tick size, routing, then permissions).")
            cancelled = 0
            if ib is not None:                          # targeted loop-free cancel of the stuck order(s)
                for sym in blocked:
                    for oid in stuck_ids.get(sym, []):
                        if oid is not None and _cancel_portfolio_order_id(ib, oid):
                            cancelled += 1
            log.warning("compounder_stuck_pending_blocked", symbols=sorted(blocked),
                        cancelled=cancelled,
                        note="never acknowledged by venue — order cancelled, symbol paused, budget "
                             "to next; cause UNVERIFIED (tick size / routing / permissions)")
    except Exception as e:
        log.warning("compounder_stuck_detect_failed", error=str(e))
    return len(blocked)


class PortfolioBuyer:
    """Execute buy decisions for the three-tier long-term portfolio."""

    def __init__(self, ib: IB, cfg: PortfolioConfig):
        self.ib = ib
        self.cfg = cfg
        self.analyzer = PortfolioAnalyzer(
            ib,
            sma_period=cfg.sma_period,
            rsi_period=cfg.rsi_period,
            min_discount_pct=cfg.min_discount_pct,
            rsi_oversold=cfg.rsi_oversold,
        )
        self.cash_policy = CashPolicy(
            cash_reserve_pct=cfg.cash_reserve_pct,
            margin_max_pct=cfg.margin_max_pct,
        )

    # ── Main scan ────────────────────────────────────────────
    def run_scan(self) -> list[str]:
        """
        Main scan loop:
        1. Detect market regime (VIX, SPY conditions)
        2. Determine deployable capital (cash / reserve override / margin)
        3. Analyze watchlist stocks per tier
        4. Rank signals with portfolio-aware scoring
        5. Execute entries in rank order until capital exhausted
        6. Check open put-entries for assignment/expiry
        """
        _ensure_event_loop()
        log.info("portfolio_scan_started")
        self._refresh_venue_calendar()

        bought = []

        # ── Manual HALT check — same system_state key as options trader ──
        try:
            from src.core.database import get_db
            from src.core.models import SystemState
            with get_db() as db:
                halt_state = db.query(SystemState).filter(
                    SystemState.key == "halted"
                ).first()
                if halt_state and halt_state.value == "true":
                    log.warning("portfolio_scan_halted", reason="manual halt active")
                    return bought
        except Exception as e:
            log.warning("portfolio_halt_check_failed", error=str(e))

        # ── Strategy branch: long-horizon compounder accumulation ──
        if getattr(self.cfg, "strategy", "classic") == "compounder":
            return self.run_compounder_scan()

        # Step 1: Detect market regime
        regime = self._detect_regime()
        self._store_state("market_regime", regime.regime_name)
        self._store_state("market_vix", str(round(regime.vix, 1)))

        # Step 1b: Market overbought guard (still applies — don't buy into euphoria)
        is_overbought, pct_above = self.analyzer.check_market_overbought(
            self.cfg.market_overbought_pct
        )

        if is_overbought and regime.regime_name == "normal":
            log.info("portfolio_market_overbought_parking_cash", pct_above_sma=pct_above)
            self._park_cash()
            self._store_state("market_status", "overbought")
            self._store_state("market_pct_above_sma", str(pct_above or ""))
            return bought

        self._store_state("market_status", regime.regime_name)
        self._store_state("market_pct_above_sma", str(pct_above or ""))

        # Step 2: Get account info and determine deployable capital
        available_cash = self._get_available_cash()
        if available_cash is None:
            log.warning("portfolio_cannot_get_cash")
            return bought

        net_liquidation = self._get_net_liquidation()
        if not net_liquidation:
            net_liquidation = available_cash

        # Step 2b: Margin/leverage gate — block buys when leverage is too high
        margin_used = self._get_maintenance_margin()
        if margin_used and net_liquidation and net_liquidation > 0:
            margin_pct = margin_used / net_liquidation * 100
            self._store_state("margin_utilization", str(round(margin_pct, 1)))

            # Hard gate: no new buys above 40% margin (except in special regimes)
            regime_name = regime.regime_name if regime else "normal"
            margin_limit = 40.0  # default

            # Allow slightly higher margin during capitulation/stabilization
            # (policy: up to 15% NLV margin usage = ~57% margin util)
            if regime_name in ("capitulation", "stabilization"):
                margin_limit = 55.0

            if margin_pct > margin_limit:
                log.warning("portfolio_margin_gate_blocked",
                            margin_pct=round(margin_pct, 1),
                            limit=margin_limit,
                            regime=regime_name)
                self._store_state("portfolio_blocked_reason",
                                  f"margin {margin_pct:.0f}% > {margin_limit:.0f}% limit")
                return bought

            # Soft gate: reduce deployable capital if margin is elevated
            if margin_pct > 25:
                # Scale down: at 25% margin use full cash, at 40% use 0
                scale = max(0.0, (margin_limit - margin_pct) / (margin_limit - 25))
                original_cash = available_cash
                available_cash = available_cash * scale
                log.info("portfolio_margin_reduced_capital",
                         margin_pct=round(margin_pct, 1),
                         scale=round(scale, 2),
                         original_cash=round(original_cash),
                         reduced_to=round(available_cash))

        # Also check: if cash balance is negative, don't buy on margin
        # (unless regime explicitly allows it)
        if available_cash < 0:
            regime_name = regime.regime_name if regime else "normal"
            if regime_name not in ("capitulation", "stabilization"):
                log.warning("portfolio_negative_cash_blocked",
                            cash=round(available_cash),
                            regime=regime_name)
                self._store_state("portfolio_blocked_reason", "negative cash balance")
                return bought

        # Step 3: Check open put-entries for assignment/expiry
        self._check_put_entries()

        # Step 4: Analyze watchlist stocks per tier
        watchlist = self._get_watchlist()
        if not watchlist:
            log.warning("portfolio_empty_watchlist")
            return bought

        signals: list[tuple[PortfolioWatchlist, StockAnalysis]] = []
        scanned = 0
        failed = 0
        failed_exchanges: dict[str, int] = {}
        skipped_exchanges: set[str] = set()

        for stock in watchlist:
            if stock.exchange in skipped_exchanges:
                failed += 1
                continue

            if not self._is_market_open(stock.currency, getattr(stock, "exchange", None)):
                continue

            try:
                analysis = self.analyzer.analyze_stock(
                    stock.symbol, stock.exchange, stock.currency,
                    tier=stock.tier,
                )
                if analysis:
                    self._update_watchlist_metrics(stock, analysis)
                    scanned += 1
                    failed_exchanges[stock.exchange] = 0
                    if analysis.buy_signal:
                        signals.append((stock, analysis))
                else:
                    failed += 1
                    failed_exchanges[stock.exchange] = failed_exchanges.get(stock.exchange, 0) + 1

            except Exception as e:
                failed += 1
                failed_exchanges[stock.exchange] = failed_exchanges.get(stock.exchange, 0) + 1
                log.warning("portfolio_analysis_error", symbol=stock.symbol,
                            error=str(e), error_type=type(e).__name__)

            if failed_exchanges.get(stock.exchange, 0) >= 3:
                log.warning("portfolio_exchange_skipped",
                            exchange=stock.exchange,
                            reason="3 consecutive timeouts — data farm likely unavailable")
                skipped_exchanges.add(stock.exchange)

        log.info("portfolio_scan_progress", scanned=scanned, failed=failed,
                 total=len(watchlist), skipped_exchanges=list(skipped_exchanges))

        if not signals:
            log.info("portfolio_no_signals")
            return bought

        # Step 5: Portfolio-aware ranking
        holdings_map = self._get_holdings_map()
        tier_weights = {
            "dividend": self.cfg.tier_allocation.dividend,
            "breakthrough": self.cfg.tier_allocation.breakthrough,
            "growth": self.cfg.tier_allocation.growth,
        }
        tier_values = self._get_tier_values()
        sector_counts = self._get_sector_counts()

        ranked = rank_signals(
            signals=signals,
            holdings=holdings_map,
            tier_weights=tier_weights,
            tier_values=tier_values,
            sector_counts=sector_counts,
            net_liquidation=net_liquidation,
            regime=regime,
            cash_policy=self.cash_policy,
        )

        # Determine deployable capital based on regime
        best_score = ranked[0].composite_score if ranked else 0
        deployable, funding_source = self.cash_policy.get_deployable(
            available_cash, net_liquidation, regime, best_score,
        )

        log.info("portfolio_capital_decision",
                 regime=regime.regime_name,
                 funding_source=funding_source,
                 available_cash=round(available_cash, 2),
                 deployable=round(deployable, 2),
                 net_liquidation=round(net_liquidation, 2),
                 signals_count=len(ranked))

        if deployable < self.cfg.min_single_buy_eur:
            log.info("portfolio_insufficient_deployable", deployable=round(deployable, 2))
            return bought

        # Step 6: Execute entries in rank order with sequential numbering
        suggestion_seq = 0  # sequential counter — no gaps in suggestion ranks

        for rs in ranked:
            if deployable < self.cfg.min_single_buy_eur:
                log.info("portfolio_capital_exhausted", remaining=round(deployable, 2))
                break

            # Find the matching signal pair
            stock_analysis = None
            for stock, analysis in signals:
                if stock.symbol == rs.symbol:
                    stock_analysis = (stock, analysis)
                    break
            if not stock_analysis:
                continue

            stock, analysis = stock_analysis

            # Skip if already has open put-entry
            if stock.has_open_put:
                log.debug("portfolio_skip_has_open_put", symbol=stock.symbol)
                continue

            # Apply tier-specific margin limit if using margin
            if rs.is_margin_trade:
                tier_limit = self.cash_policy.get_tier_margin_limit(
                    stock.tier, net_liquidation, regime
                )
                max_for_this = min(deployable, tier_limit)
            else:
                max_for_this = deployable

            # ── $5M scaling safeguards ──
            # 1. Hard dollar cap per position
            position_cap = min(
                (net_liquidation or 0) * self.cfg.position_cap_pct,
                self.cfg.position_cap_max_usd,
            )
            if position_cap > self.cfg.min_single_buy_eur and max_for_this > position_cap:
                log.info("portfolio_position_cap_applied",
                         symbol=stock.symbol,
                         cap=round(position_cap, 0),
                         was=round(max_for_this, 0))
                max_for_this = position_cap

            # 2. Total exposure cap — how much is already deployed today + open positions
            if not self._check_total_exposure(net_liquidation or 0):
                log.info("portfolio_total_exposure_cap_reached",
                         symbol=stock.symbol,
                         nlv=round(net_liquidation or 0, 0))
                break  # no point checking more stocks

            # 3. Daily deployment limit — how much new capital deployed today
            daily_deployed = self._get_daily_deployed()
            daily_cap = min(
                (net_liquidation or 0) * self.cfg.daily_deployment_pct,
                self.cfg.daily_deployment_max_usd,
            )
            if daily_cap > self.cfg.min_single_buy_eur and daily_deployed >= daily_cap:
                log.info("portfolio_daily_deployment_cap_reached",
                         symbol=stock.symbol,
                         deployed_today=round(daily_deployed, 0),
                         cap=round(daily_cap, 0))
                break  # no point checking more stocks

            buy_amount = self._calculate_buy_amount(
                analysis, net_liquidation, max_for_this
            )

            if buy_amount < self.cfg.min_single_buy_eur:
                log.info("portfolio_buy_amount_too_small",
                         symbol=stock.symbol, amount=round(buy_amount, 2))
                continue

            # This stock will produce a suggestion — assign sequential rank
            suggestion_seq += 1

            log.info("portfolio_ranked_entry",
                     suggestion_rank=suggestion_seq,
                     symbol=rs.symbol,
                     tier=rs.tier,
                     rank_score=round(rs.final_rank_score, 1),
                     signal_score=round(rs.composite_score, 1),
                     tier_bonus=round(rs.tier_underweight_bonus, 1),
                     sector_bonus=round(rs.sector_diversity_bonus, 1),
                     conc_penalty=round(rs.concentration_penalty, 1),
                     funding=rs.funding_source,
                     buy_amount=round(buy_amount, 2))

            # Decision: direct buy or put-entry?
            entry_method = self._choose_entry_method(stock, analysis)
            log.info("portfolio_entry_method_chosen",
                     symbol=stock.symbol, method=entry_method,
                     suggestion_mode=self.cfg.suggestion_mode)

            # Earnings guard — skip if earnings within 3 days (same rule as Maggy)
            try:
                from src.broker.market_data import has_upcoming_earnings
                if has_upcoming_earnings(stock.symbol, stock.exchange, stock.currency, within_days=3):
                    log.info("portfolio_earnings_skip", symbol=stock.symbol,
                             reason="earnings within 3 days")
                    continue
            except Exception as _e:
                log.debug("portfolio_earnings_check_failed", symbol=stock.symbol, error=str(_e))

            # Sentiment guard — skip if strongly negative news sentiment in last 7 days
            try:
                from src.portfolio.sentiment import get_news_sentiment
                from src.core.config import get_settings as _gs
                _api_key = _gs().raw.get("finnhub", {}).get("api_key", "")
                if _api_key:
                    _sent = get_news_sentiment(stock.symbol, _api_key, days=7)
                    if _sent["signal"] == "negative" and _sent["score"] < -0.3:
                        log.info("portfolio_sentiment_skip", symbol=stock.symbol,
                                 score=_sent["score"], articles=_sent["articles"])
                        continue
            except Exception as _e:
                log.debug("portfolio_sentiment_check_failed", symbol=stock.symbol, error=str(_e))

            # Chronos forecast guard — skip if model predicts down trend with confidence.
            # Gated by cfg.chronos_guard_enabled (ships OFF: forecasts are observed, not acted on).
            if getattr(self.cfg, "chronos_guard_enabled", False):
                try:
                    from src.portfolio.forecaster import latest_forecast
                    _fc = latest_forecast(stock.symbol)
                    if _fc and _fc.trend == "down" and _fc.confidence < 0.05:
                        log.info("portfolio_forecast_skip", symbol=stock.symbol,
                                 trend=_fc.trend, day10=_fc.forecast_day10,
                                 confidence=_fc.confidence, forecast_date=_fc.forecast_date)
                        continue
                except Exception as _e:
                    log.debug("portfolio_forecast_check_failed", symbol=stock.symbol, error=str(_e))

            if entry_method == "direct_buy":
                success = self._execute_buy(stock, analysis, buy_amount,
                                            funding_source=rs.funding_source,
                                            rank=suggestion_seq,
                                            rank_score=rs.final_rank_score)
                if success:
                    bought.append(stock.symbol)
                    deployable -= buy_amount
            elif entry_method == "put_entry":
                success = self._execute_put_entry(
                    stock, analysis,
                    rank=suggestion_seq,
                    rank_score=rs.final_rank_score,
                    funding_source=rs.funding_source,
                )
                if success:
                    bought.append(f"{stock.symbol}(P)")

        # Step 7: Reinvest dividends
        if self.cfg.reinvest_dividends:
            self._reinvest_dividends(deployable)

        log.info("portfolio_scan_completed", bought=bought, count=len(bought),
                 regime=regime.regime_name, funding=funding_source)
        return bought

    # ── Tier-specific criteria ───────────────────────────────
    # ── Market regime detection ─────────────────────────────────
    # ── Compounder accumulation strategy ─────────────────────
    def run_compounder_scan(self) -> list[str]:
        """
        Long-horizon 10x compounder accumulation (see src/portfolio/compounder.py):
        rank the universe by quality/growth + momentum, build conviction-weighted capped
        targets to the 25/15/60 tier proportions, deploy a base tranche steadily plus a
        crash reserve that fires on market drawdowns, choosing direct-buy vs put-sell by
        price intensity. Hold; never trim winners.
        """
        _ensure_event_loop()
        from src.portfolio import compounder as cmp
        cc = self.cfg.compounder
        log.info("compounder_scan_started")
        bought: list[str] = []

        cash = self._get_available_cash()
        if cash is None:
            log.warning("compounder_cannot_get_cash"); return bought
        nlv = self._get_net_liquidation() or cash
        if not nlv or nlv <= 0:
            log.warning("compounder_zero_nlv"); return bought

        # Resolve expiring/assigned put-entries first
        self._check_put_entries()

        # Market drawdown gauge (SPY) -> crash-reserve tranche state
        spy = self._get_market_price("SPY")
        rstate = self._load_reserve_state()
        if spy and spy > 0:
            _fired_before = rstate.tranches_fired
            rstate, dd = cmp.reserve_update(rstate, spy, tuple(cc.drawdown_tranches),
                                            rearm_on_new_high=getattr(cc, "reserve_rearm_on_new_high", True))
            self._save_reserve_state(rstate)
            if rstate.tranches_fired < _fired_before:
                # New SPY high → new cycle: the spent counter belongs to the old one.
                log.info("compounder_reserve_rearmed", peak=round(rstate.peak, 2),
                         tranches_before=_fired_before,
                         spent_before=self._get_state_value("compounder_reserve_spent"))
                self._store_state("compounder_reserve_spent", "0")
                self._store_state("compounder_reserve_spend_today", "0")
            self._store_state("compounder_gauge_at", datetime.utcnow().isoformat(timespec="seconds"))
        else:
            # Gauge unavailable (2026-10-08: SPY history timed out on every scan for 16h while the
            # HMDS farm was broken). Used to fall through as dd = 0.0 → the dashboard showed 0.0%
            # and crash_active was forced off for the whole outage. Keep the LAST KNOWN drawdown
            # instead; the dashboard flags the gauge as stale via compounder_gauge_at.
            dd = cmp.gauge_drawdown_fallback(self._get_state_value("compounder_drawdown_pct"))
            log.warning("compounder_market_gauge_stale", last_known_dd_pct=round(dd * 100, 1),
                        gauge_at=self._get_state_value("compounder_gauge_at"))
        # Rain, 2026-11-20: -10% releases one third of the reserve, -20% the rest, -30% opens the margin
        # basket (cc.reserve_release_schedule). The unreleased remainder is ring-fenced below.
        unlocked_dd = cmp.reserve_released_fraction(rstate.tranches_fired,
                                                    getattr(cc, "reserve_release_schedule", None),
                                                    len(cc.drawdown_tranches))
        # Crash dump (deploy the parked cash reserve fast) on ANY real drawdown tranche.
        crash_active = unlocked_dd > 0 and dd >= (cc.drawdown_tranches[0] if cc.drawdown_tranches else 1.0)
        # Capitulation = the DEEPEST tranche has been hit. The margin facility (below) is gated to this,
        # NOT to crash_active — margin is a last-resort supplement, the parked cash reserve is primary.
        deepest_dd = (cc.drawdown_tranches[-1] if cc.drawdown_tranches else 1.0)
        capitulation = dd >= deepest_dd
        # SPY extension above its 200-day trend — the froth signal. Computed ONCE here and reused by the
        # base-DCA throttle below (was a second check_market_overbought call). None => data unavailable.
        try:
            _, spy_ext = self.analyzer.check_market_overbought(cc.deploy_throttle_full_pct)
        except Exception as e:
            spy_ext = None
            log.warning("compounder_spy_ext_failed", error=str(e))
        market_extended = (spy_ext is not None and spy_ext > cc.deploy_throttle_start_pct)

        # Froth-GATED time backstop: if no crash comes, still bleed the reserve in slowly so we're never
        # permanently under-invested — BUT pause the bleed whenever SPY is extended above its 200-day
        # trend, so the reserve is not force-deployed into a melt-up top. 2021-22 backtest: the old
        # calendar-only backstop deployed the whole reserve BEFORE the crash ($0 dry powder); gating the
        # bleed on the same froth signal the base DCA already uses held it and deployed into the drawdown
        # instead (+~3.5pp full-cycle). Monotonic: once bled in, the reserve is not re-locked (never sell).
        import datetime as _dt
        start_str = self._get_state_value("compounder_start_date")
        if not start_str:
            start_str = _dt.date.today().isoformat()
            self._store_state("compounder_start_date", start_str)
        _today = _dt.date.today()
        try:
            days_since = (_today - _dt.date.fromisoformat(start_str)).days
        except Exception:
            days_since = 0
        eff_days = float(self._get_state_value("compounder_backstop_eff_days") or 0.0)
        last_bday = self._get_state_value("compounder_backstop_last_date")
        days_step = 0
        if last_bday:
            try:
                days_step = max(0, (_today - _dt.date.fromisoformat(last_bday)).days)
            except Exception:
                days_step = 0
        eff_days = cmp.backstop_bleed_step(eff_days, days_step,
                                           past_start=days_since > cc.backstop_start_days,
                                           market_extended=market_extended)
        self._store_state("compounder_backstop_eff_days", str(eff_days))
        self._store_state("compounder_backstop_last_date", _today.isoformat())
        backstop = (cmp.backstop_accrued_fraction(eff_days, cc.backstop_bleed_days)
                    if getattr(cc, "backstop_enabled", True) else 0.0)   # Rain 2026-11-30: OFF
        unlocked = max(unlocked_dd, backstop)
        # Rain, 2026-11-30: a fired tranche is spendable ONLY while the drawdown is still at or over the
        # line. Once SPY is back inside -10% the released third drops out of the SIZING (targets, the
        # park ring-fence, the budget) and only the slow backstop remains — a crash release has a clear
        # ending. The tranche itself stays fired (one-way), so the same leg re-opens the moment the line
        # is crossed again. Before this the released third stayed in live_invest for good, and the base
        # pace spent it at -6% drawdown (2026-11-25..30, EUR 200k/day out of the park).
        sizing_unlocked = cmp.sizing_release(unlocked_dd, backstop, crash_active)

        # ── Leverage gate (margin account) ───────────────────────────────────────────────
        # Cash-FIRST: the deployable base is genuine SETTLED cash (TotalCashValue), NOT the broker's
        # AvailableFunds — the latter already bakes in margin buying power, which silently levered the
        # book in calm markets. Margin is used ONLY when a crash drawdown-tranche is active, bounded by
        # crash_margin_pct, and the whole path is hard-stopped / soft-de-rated by the maintenance-margin
        # level. (The classic path's margin gate never ran for the compounder branch — this wires it in.)
        # Two brakes, not one (see the CompounderConfig block for why). The LOAN gate measures actual
        # leverage (borrowed/NLV) — that is the posture this account trades: nothing borrowed in normal
        # regimes, up to crash_margin_pct at capitulation. The MAINTENANCE gate measures the solvency
        # cushion (maint/NLV → 100% is a call). The old single gate used maint/NLV at 40%/25%, which
        # rises simply by BEING INVESTED — a cash-funded equity book carries ~25-30% — so it would have
        # de-rated and then blocked the tail of a completely unlevered deployment. Deployment scales by
        # the MIN of the two de-rates, so whichever brake is genuinely tighter wins.
        settled = self._get_settled_cash()
        base_cash = settled if settled is not None else cash
        maint = self._get_maintenance_margin() or 0.0
        margin_pct = (maint / nlv * 100.0) if nlv > 0 else 0.0
        loan_pct = (max(0.0, -base_cash) / nlv * 100.0) if nlv > 0 else 0.0
        self._store_state("margin_utilization", str(round(margin_pct, 1)))
        self._store_state("portfolio_loan_pct", str(round(loan_pct, 1)))
        loan_limit = cc.loan_hard_limit_crash_pct if capitulation else cc.loan_hard_limit_pct
        maint_limit = cc.maint_hard_limit_crash_pct if capitulation else cc.maint_hard_limit_pct
        if loan_pct > loan_limit:
            log.warning("compounder_loan_gate_blocked", loan_pct=round(loan_pct, 1),
                        limit=loan_limit, crash=crash_active, capitulation=capitulation)
            self._store_state("portfolio_blocked_reason",
                              f"margin loan {loan_pct:.0f}% of NLV > {loan_limit:.0f}% limit")
            return bought
        if margin_pct > maint_limit:
            log.warning("compounder_margin_gate_blocked", margin_pct=round(margin_pct, 1),
                        limit=maint_limit, crash=crash_active)
            self._store_state("portfolio_blocked_reason",
                              f"maintenance margin {margin_pct:.0f}% of NLV > {maint_limit:.0f}% limit")
            return bought
        soft_scale = min(cmp.leverage_derate(loan_pct, cc.loan_soft_floor_pct, loan_limit),
                         cmp.leverage_derate(margin_pct, cc.maint_soft_floor_pct, maint_limit))
        if soft_scale < 1.0:
            log.info("compounder_leverage_derate", soft_scale=round(soft_scale, 2),
                     loan_pct=round(loan_pct, 1), margin_pct=round(margin_pct, 1))

        # Hand-pinned permanent members (src/portfolio/permanent.py) get their watchlist row here if
        # the monthly screen has not run since they were configured — in the book after a restart.
        self._ensure_permanent_members()

        # Build ranked universe from live technicals + refreshed fundamental scores
        watch = self._get_watchlist()
        if not watch:
            log.warning("compounder_empty_watchlist"); return bought
        names: list[cmp.NameInput] = []
        analyses: dict[str, tuple] = {}
        skipped_exch: set[str] = set()
        # Venues this account has no IBKR permission for (ZAR/JSE, INR/NSE) leave the buy universe
        # HERE — before analysis, ranking, targets, the /watchlist star, FX funding and any order.
        # Dropping them at the top rather than letting a later gate refuse them is the whole point:
        # FSR led the buy queue for weeks and every attempt converted euros into rand before IBKR
        # answered Error 460, while an INR name would instead vanish silently at FX sizing because
        # no EUR.INR pair exists. Two accidents, one deliberate rule. The monthly screen removes
        # these names for good (tools/screen_universe.py enforce_stock_venue_policy); this covers
        # every scan in between. Removing them from `watch` also takes them out of the target-weight
        # denominator, so the capital they were holding redistributes to names that can spend it.
        watch, _blocked_venue = partition_tradable(watch)
        for _b in _blocked_venue:
            if _b.symbol not in _untradable_logged:
                _untradable_logged.add(_b.symbol)
                log.info("compounder_skip_untradable_venue", symbol=_b.symbol,
                         currency=_b.currency, exchange=_b.exchange,
                         note="no IBKR trading permission for this venue — "
                              "awaiting removal by the monthly screen")
        if not watch:
            log.warning("compounder_empty_watchlist"); return bought
        for s in watch:
            if s.exchange in skipped_exch:
                continue
            # Size targets over the FULL universe, but only BUY names whose market is open now. A name
            # whose market is closed still gets a FRESH analysis only if open; otherwise it keeps its
            # last STORED watchlist metrics and stays in the ranking/sizing set. CRITICAL: ranking only
            # the currently-open names splits each tier budget among that handful, ballooning their
            # per-name targets up to the leader cap — an off-hours scan (US closed, only LSE/EU open)
            # then over-buys e.g. AZN as if it were the entire growth tier. The full-universe denominator
            # keeps per-name targets stable; `analyses` (open + freshly priced) gates what we can buy.
            a = None
            # Eligible to BUY when the venue is open OR (fallback) in its first
            # cc.aftermarket_deploy_minutes after close — so a green whose budget didn't fill during
            # regular hours gets re-priced and re-placed in the after-market (outsideRth order) instead
            # of the budget rolling to tomorrow. Outside-RTH venues only (baked into _aftermarket).
            if self._is_market_open(s.currency, getattr(s, "exchange", None)) or _aftermarket(s.currency, cc.aftermarket_deploy_minutes):
                try:
                    a = self.analyzer.analyze_stock(s.symbol, s.exchange, s.currency, tier=s.tier)
                except HistoryFarmDead:
                    raise               # abort the scan and free the lock — see job_portfolio_scan
                except Exception as e:
                    log.warning("compounder_analyze_error", symbol=s.symbol, error=str(e))
                    a = None
                if a and a.current_price and a.current_price > 0:
                    self._update_watchlist_metrics(s, a)
                    analyses[s.symbol] = (s, a)        # open + freshly priced → eligible to BUY
            # Ranking/sizing input: fresh price if we have it, else the last stored watchlist metrics.
            price = (a.current_price if (a and a.current_price) else s.current_price) or 0.0
            if price <= 0:
                continue                                # never priced → can't rank/size
            names.append(cmp.NameInput(
                symbol=s.symbol, tier=(s.tier or "growth"),
                growth=s.growth_score or 0.0, forward_growth=s.forward_growth_score or 0.0,
                quality=s.quality_score or 0.0, valuation=s.valuation_score or 0.0,
                dividend_total_return=s.dividend_total_return_score or 0.0,
                risk_penalty=s.risk_total_penalty or 0.0,
                price=price,
                sma200=(a.sma_200 if a else s.sma_200),
                high_52w=(a.high_52w if a else s.high_52w),
                momentum_12_1=(getattr(a, "momentum_12_1", None) if a
                               else getattr(s, "momentum_12_1", None)),
                durability_pick=bool(getattr(s, "durability_pick", False)),
            ))
        if not names:
            log.info("compounder_no_priceable_names"); return bought

        # Durability picks (the screen's five protected growth slots) are lifted to the growth
        # tier's median rank INSIDE rank_universe — the dashboard twin calls the same function with
        # the same quantile, so the two allocations cannot drift on this.
        ranked = cmp.rank_universe(names, cc.rank_fund_weight, cc.rank_mom_weight,
                                   durability_floor_q=getattr(cc, "durability_rank_floor_quantile", 0.50))
        rank_idx = {r.symbol: i + 1 for i, r in enumerate(ranked)}
        # Screener drop-out handling (freeze+buffer). A HELD name the monthly screener dropped keeps
        # drawing new capital under the old behaviour, diluting current members. When enabled, FREEZE
        # such a name — its target is pinned to what's already invested below (never bought up, never
        # sold) — and exclude it from the fresh target allocation so target_weights REDISTRIBUTES its
        # budget to members. A drop-out still ranking within the hysteresis band (top members ×
        # freeze_buffer_mult) is NOT frozen. Leaders/targets are computed over the non-frozen set so the
        # redistribution is automatic. Crash-reserve deployment is a separate path and is unaffected.
        frozen_dropouts = (_frozen_dropouts(watch, rank_idx, getattr(cc, "freeze_buffer_topk", 0))
                           if getattr(cc, "freeze_dropped_names", False) else set())
        alloc_ranked = [r for r in ranked if r.symbol not in frozen_dropouts]
        leaders = cmp.leader_symbols(alloc_ranked, cc.leader_top_frac)

        # Targets sized to base + currently-unlocked reserve (full base always live).
        # Compounder uses its own tier budgets (cc.tier_*) so the universe screener / classic
        # strategy aren't affected; leaders carry the higher cap.
        investable = nlv * (1 - cc.cash_buffer_pct)
        # CRASH LEVERAGE (ships OFF). Raise the TARGET in a deep drawdown so a gap actually opens and
        # the margin sleeve becomes reachable — without this, holdings and targets deflate together and
        # a -30% crash buys ~1% of NLV with the whole sleeve unused. Applied HERE and nowhere else:
        # nlv is left untouched because it is the denominator of both safety gates (see config.py).
        _crash_lev = cmp.crash_leverage(dd, getattr(cc, "crash_leverage_ladder", None),
                                        getattr(cc, "crash_leverage_enabled", False))
        live_invest = investable * (cc.base_pct + (1 - cc.base_pct) * sizing_unlocked) * (1.0 + _crash_lev)
        if _crash_lev > 0:
            log.warning("compounder_crash_leverage_armed", leverage_pct=round(_crash_lev * 100, 2),
                        drawdown_pct=round(dd * 100, 1), target_uplift=round(investable * _crash_lev),
                        note="targeting ABOVE NLV on purpose — the book will borrow to close this gap")
        self._store_state("compounder_crash_leverage_pct", str(round(_crash_lev * 100, 2)))
        tier_budgets = {
            "breakthrough": cc.tier_breakthrough,
            "dividend": cc.tier_dividend,
            "growth": cc.tier_growth,
        }
        held = self._get_holdings_map()           # symbol -> FILLED market value (excludes the park ETF)
        # Rain, 2026-11-30: frozen drop-outs are INSIDE the budget. Their capital stays invested until
        # Rain sells (TENB: dropped by the screen, +50% and growing), so the members share what is left
        # of live_invest AFTER it — not the whole sleeve on top of it. Before this the 36 frozen names
        # (~EUR 1.9M) sat outside the tier budgets: the target total ran 11.65M on 10.41M investable,
        # and that unfundable "gap" is what kept the daily pace alive with the base already full.
        frozen_capital = sum(held.get(_s, 0.0) for _s in frozen_dropouts)
        member_invest = cmp.member_invest(live_invest, frozen_capital)
        targets = cmp.target_weights(alloc_ranked, tier_budgets, member_invest, cc.per_name_cap_pct,
                                     leader_syms=leaders, leader_cap_pct=cc.leader_cap_pct,
                                     conviction_power=cc.conviction_power,
                                     abs_ceiling=cc.per_name_abs_ceiling)
        # Sector cap: keep any single sector's TARGET ≤ sector_cap_pct of NLV. The tier/per-name caps are
        # sector-blind, so a momentum-led growth book could otherwise pile its top names into one sector
        # (AI/semis) — on a margin account that concentrates the drawdown that can trip a maintenance call.
        # New-buy sizing only; held winners are never trimmed.
        sectors = {s.symbol: (getattr(s, "sector", "") or "") for s in watch}
        targets = cmp.apply_sector_caps(targets, sectors, cc.sector_cap_pct * nlv)
        # Per-name order-size bounds scale with NLV (account grows ~$50k → $11M+); flat $5k/$100k
        # blocked deployment below ~$4M. See compounder.single_buy_bounds.
        min_buy, max_buy = cmp.single_buy_bounds(nlv, cc)

        # Pin each frozen drop-out's target to its currently-invested value: with target == current MV the
        # buy loop's `cur >= tgt*0.98` test always holds, so it's never bought up — and nothing here sells,
        # so the position is simply held flat until the screener re-admits it (which clears the freeze).
        for _s in frozen_dropouts:
            targets[_s] = held.get(_s, 0.0)
        if frozen_dropouts:
            log.info("compounder_froze_dropouts", count=len(frozen_dropouts),
                     symbols=sorted(frozen_dropouts)[:20])
        # Yellow patience (Rain, 2026-11-30): a yellow name may be bought up to HALF its target from
        # day 0 and the other half once it has been in the universe yellow_stage_days trading days
        # (clock from the big-deposit date for names present then, else first_seen_at). The cap is
        # applied to the TARGET so target_total, the gap and the queue all see the same number — and
        # the dashboard twin (build_signals_from_watchlist) applies the identical cap.
        _ypat = bool(getattr(cc, "yellow_patience_enabled", False))
        _yellow_capped = 0
        if _ypat:
            import datetime as _dt
            _fs = {s.symbol: getattr(s, "first_seen_at", None) for s in watch}
            _ytoday = _dt.date.today()
            for r in alloc_ranked:
                _t = targets.get(r.symbol, 0.0)
                if _t <= 0:
                    continue
                _att = cmp.fair_price_attractiveness(r.price, r.sma200, r.high_52w)
                _age = cmp.yellow_age_days(_fs.get(r.symbol), getattr(cc, "yellow_clock_start_date", None), _ytoday)
                _capped = cmp.yellow_target_cap(_t, _att, _age, getattr(cc, "yellow_stage_days", 60), True)
                if _capped < _t:
                    _yellow_capped += 1
                targets[r.symbol] = _capped
        self._store_state("compounder_yellow_half_capped", str(_yellow_capped))
        deployed = sum(held.values())
        parked = self._get_parked_value()         # cash reserve parked in the park ETF (XEON, sellable on demand)
        # Re-price every scan: cancel the prior scan's still-resting compounder BUY orders so each
        # green name is re-evaluated and re-placed at the CURRENT price. Prices move between the
        # 4-hourly scans — a stale DAY limit may no longer fill, or the name may have risen above
        # fair (we'd no longer buy it at all). Mirrors the options side's cancel-then-rescan. Filled
        # shares are holdings (not open orders) so they're untouched; only watchlist names are swept,
        # leaving the cash-park ETF and any manual/non-universe orders alone.
        self._cancel_stale_compounder_buys({getattr(s, "symbol", None) for s in watch})
        # Net resting DAY-limit BUY orders (from earlier scans/days) into both the budget gate and
        # the per-name underweight check, so we don't re-ladder a working name or deploy today's
        # budget twice intraday. Holdings reflect only fills; the orders below are still working.
        from src.portfolio.connection import refresh_portfolio_pending_orders_cache
        try:
            refresh_portfolio_pending_orders_cache()
        except Exception:
            pass
        open_buy = self._open_buy_map()           # symbol -> notional of resting BUY orders
        # Expire orphaned buy cards: a 'submitted' suggestion whose order is no longer working (it died
        # on its own — IBKR-rejected, went Inactive, or filled — NOT cancelled by us above, which the
        # _cancel_stale orphan-cleanup already handles) would otherwise linger 'submitted' (inflating the
        # pending count) until the EOD expires_at sweep. The pending cache was just refreshed, so any
        # working order is in open_buy; a 'submitted' portfolio buy with no working order is a ghost.
        # Portfolio cleans its OWN cards off its OWN account here (never the options-account reconciler).
        self._expire_orphan_buy_suggestions(working_syms=set(open_buy.keys()))
        # Net in compounder buy SUGGESTIONS queued but not yet placed at IBKR (suggestion mode): they
        # aren't resting orders yet, so without this a follow-up scan re-creates them and deploys the
        # day's budget twice. Folding them into open_buy makes deployed_eff, deployed_today, the accrual
        # window, AND the per-name underweight check all account for this in-flight intent.
        for _sym, _notional in self._pending_buy_suggestion_map().items():
            open_buy[_sym] = open_buy.get(_sym, 0.0) + _notional
        # ALSO net in TODAY's EXECUTED-but-not-yet-synced buys — fills that landed BETWEEN scans before
        # the holdings position-sync ran. Without this a follow-up scan sees the name still underweight
        # (shares not in `held` yet, order no longer resting) and buys it again (VRT 2026-08-26 double-buy,
        # ~$14k past target). Self-correcting: each card drops out once its fill lands in `held`.
        # Prefer IBKR's live positions over any card-status inference (see the helper's docstring: the
        # status route has failed four times because the orphan-expiry rewrites the status first).
        # Fall back to the status-based map only when IBKR is unreadable, so this is never LESS
        # protective than before. Either/or, never both — folding both would double-count one fill.
        _shortfall = self._ibkr_position_shortfall_map()
        if _shortfall is None:
            # Say so. Both paths are silent on success, so without this line nobody can tell which
            # guard is actually live — and running on the weaker one unnoticed is how the double-buy
            # survived four fixes. A warning, because the fallback is known-defeatable.
            log.warning("compounder_position_truth_unavailable",
                        note="IBKR positions unreadable — falling back to the status-based unsynced "
                             "map, which _expire_orphan_buy_suggestions can defeat (NU 2026-09-30)")
            _shortfall = self._unsynced_executed_buy_map()
        for _sym, _notional in _shortfall.items():
            open_buy[_sym] = open_buy.get(_sym, 0.0) + _notional
        deployed_eff = deployed + sum(open_buy.values())
        target_total = sum(targets.values())
        open_put_syms = self._open_put_symbols()
        # Cash-first + bounded crash margin (see the leverage gate above). deployable_cash uses SETTLED
        # cash so once cash hits the buffer the book stops buying in normal regimes (no accidental
        # leverage); a fired tranche adds up to crash_margin_pct×NLV of NEW borrowing, net of any loan
        # already outstanding (negative settled cash). soft_scale de-rates as maint-margin rises.
        buffer_amt = nlv * cc.cash_buffer_pct
        deployable_cash = max(0.0, base_cash - buffer_amt)
        already_borrowed = max(0.0, -base_cash)
        # The cash reserve is PARKED in the park ETF (XEON) for yield; it's sellable on demand, so count it as
        # deployable (the executor un-parks it just-in-time before placing). Without this the cash-first
        # gate would read the parked reserve as "no cash" and starve deployment.
        margin_ok = capitulation if cc.margin_capitulation_only else crash_active
        crash_margin = max(0.0, cc.crash_margin_pct * nlv - already_borrowed) if margin_ok else 0.0
        # ...but ONLY while the park's venue is open. 2026-11-20: the first crash tranche fired after
        # Xetra had closed; the gate still counted the EUR 1.95M park, the scan wrote 59 US cards against
        # it, and 53 died at the FX leg (the euros were in XEON, unsellable until Monday) — 53 alerts,
        # nothing bought. Outside Xetra hours only liquid cash above the buffer is real money; the parker
        # keeps that runway topped up on every European scan (buffer + a day's pace + any released
        # reserve). The UNRELEASED reserve is ring-fenced out of the park's contribution so neither the
        # base pace nor the first leg can spend the deeper legs' powder.
        _base_ccy = (getattr(self.cfg, "base_currency", "EUR") or "EUR").upper()
        _park_open = _market_open(_base_ccy)
        _unreleased = cmp.unreleased_reserve(investable, cc.base_pct, sizing_unlocked)
        # Rain, 2026-11-30: the NEXT leg is staged in liquid cash (XEON sells on Xetra only, a US- or
        # Asia-hours tranche found nothing to spend). Three figures follow from it:
        #   _staging   — cash the parker keeps un-parked for that leg (joins the runway);
        #   _park_floor— park value no sale may go below (the legs BEYOND the next one);
        #   _protected — un-released reserve that is in cash rather than XEON: spoken for, not budget.
        _sched = getattr(cc, "reserve_release_schedule", None)
        _stage_on = bool(getattr(cc, "reserve_stage_next_leg_liquid", True))
        _rtotal = cmp.reserve_total(investable, cc.base_pct)
        _staging = cmp.reserve_staging(_rtotal, rstate.tranches_fired, _sched,
                                       len(cc.drawdown_tranches), enabled=_stage_on)
        _park_floor = cmp.park_floor(_rtotal, rstate.tranches_fired, _sched, len(cc.drawdown_tranches),
                                     unreleased=_unreleased, staging_enabled=_stage_on)
        _protected = cmp.protected_liquid(_unreleased, parked)
        # The floor every park SALE honours (parker refill AND the just-in-time un-park before a buy).
        self._store_state("compounder_reserve_floor", str(round(_park_floor)))
        self._store_state("compounder_reserve_staging", str(round(_staging)))
        self._store_state("compounder_reserve_protected_liquid", str(round(_protected)))
        free_cash = cmp.fundable_cash(deployable_cash, parked, _park_open, _unreleased,
                                      crash_margin, soft_scale, protected_liquid=_protected)
        if parked > 0 and not _park_open:
            log.info("compounder_park_not_fundable_now", parked=round(parked),
                     liquid_deployable=round(deployable_cash), free_cash=round(free_cash),
                     note="park venue shut — only liquid cash counts this session")
        # Per-day DCA throttle: base_pace is a per-DAY budget but the scan runs every 30 min, so cap
        # the day's TOTAL deployment at base_pace by subtracting what's already gone out today. Measure
        # that from ACTUALLY FILLED buys (PortfolioTransaction), NOT the scan's intended spend — orders
        # that never filled (a stuck HK PendingSubmit, a direct-route-cancelled US name) must not eat
        # the day's budget. The date filter resets it automatically each day.
        from sqlalchemy import func as _func
        from src.portfolio import fx as _pfx
        _fx_rates = _pfx.load_fx_rates()
        _today = datetime.utcnow().strftime("%Y-%m-%d")
        with get_db() as _db:
            # PortfolioTransaction.amount is stored in each fill's LOCAL currency (£ for an LSE fill),
            # so a raw SUM mixes currencies — group by currency and FX-normalise to base. Without this
            # a £4,693 AZN fill counts as 4,693 base instead of ~€5,443, mis-stating the day's pace.
            _fills_rows = _db.query(
                PortfolioTransaction.currency,
                _func.coalesce(_func.sum(PortfolioTransaction.amount), 0.0),
            ).filter(
                PortfolioTransaction.action == "buy",
                PortfolioTransaction.created_at >= _today + " 00:00:00",
                # Parking idle cash into the yield ETF is NOT compounder deployment — exclude it or a
                # single ~€400k park would swamp the day's pace and zero the stock-buy budget.
                PortfolioTransaction.symbol != (self.cfg.cash_yield_symbol or "__none__"),
            ).group_by(PortfolioTransaction.currency).all()
            # NET today's SELLS back out. Deployment is capital COMMITTED today, so a same-day sell
            # (manual de-risking, a trim, an assignment unwind) returns budget that the buy-only sum
            # kept charged for the rest of the day. Buys are imported from IBKR regardless of who
            # placed them (source='ibkr_sync'), so a manual buy already counts here — verified
            # 2026-07-28, a manual 57-share ASML fill correctly drove the day's room to 0; sells were
            # the asymmetric half. Floor at 0 so a net-sell day can't manufacture extra budget.
            _sell_rows = _db.query(
                PortfolioTransaction.currency,
                _func.coalesce(_func.sum(PortfolioTransaction.amount), 0.0),
            ).filter(
                PortfolioTransaction.action == "sell",
                PortfolioTransaction.created_at >= _today + " 00:00:00",
                PortfolioTransaction.symbol != (self.cfg.cash_yield_symbol or "__none__"),
            ).group_by(PortfolioTransaction.currency).all()
            _fills_today = max(0.0, _pfx.sum_base(_fills_rows, _fx_rates)
                               - _pfx.sum_base(_sell_rows, _fx_rates))
        # deployed_today = committed capital today = today's FILLS + still-working BUY orders. Counting
        # open_buy too means a placed order reduces the day's budget immediately (so the budget moves
        # with the buys, not only once they fill), while cancelled/failed orders — which leave open_buy
        # — don't. DAY orders don't survive overnight, so open_buy is today's working notional.
        deployed_today = _fills_today + sum(open_buy.values())
        # Froth throttle: slow the base DCA when SPY is extended above its 200-day trend (deploy slower
        # into euphoria, full speed once at/below trend). Linear ramp from deploy_throttle_start_pct
        # (full pace) to deploy_throttle_full_pct (floor). Never throttles the crash dump. The compounder
        # otherwise ignored the overbought guard entirely and would deploy at full pace into froth.
        # Reuses spy_ext computed once above (the same froth signal that gates the reserve backstop).
        pace_throttle = 1.0
        if spy_ext is not None and spy_ext > cc.deploy_throttle_start_pct:
            _span = max(0.1, cc.deploy_throttle_full_pct - cc.deploy_throttle_start_pct)
            _frac = min(1.0, (spy_ext - cc.deploy_throttle_start_pct) / _span)
            pace_throttle = max(cc.deploy_throttle_floor, 1.0 - _frac * (1.0 - cc.deploy_throttle_floor))
        self._store_state("compounder_pace_throttle", str(round(pace_throttle, 2)))
        # Reserve accounting (Rain 2026-11-20). What a live tranche may deploy on TOP of the base pace is
        # the released share of the reserve not yet spent. "Spent" = deployment above the base allowance
        # on crash-active days: today's share is live (deployed_today - base pace, so a dying card hands
        # its room back); earlier days roll into a persisted counter at the first scan of a new day.
        # Monotonic like the tranches themselves — nothing re-locks reserve once it has been spent.
        _gap_now = max(0.0, target_total - deployed_eff)
        _base_pace_today = cmp.base_daily_pace(investable, cc.base_pct, cc.dca_horizon_days,
                                               _gap_now, deployed_today,
                                               cc.lump_horizon_days, pace_throttle)
        _rs_prior = float(self._get_state_value("compounder_reserve_spent") or 0.0)
        _rs_date = self._get_state_value("compounder_reserve_spend_date") or ""
        _rs_today_saved = float(self._get_state_value("compounder_reserve_spend_today") or 0.0)
        if _rs_date and _rs_date != _today:
            _rs_prior += _rs_today_saved                      # yesterday's reserve spend is final
            self._store_state("compounder_reserve_spent", str(round(_rs_prior)))
            _rs_today_saved = 0.0
        # Not gated on crash_active: an intraday bounce after a tranche fires must not erase the spend
        # (2026-12-11 — see reserve_spend_today_carry). Monotonic within the day as well.
        _rs_today = cmp.reserve_spend_today_carry(_rs_today_saved, deployed_today, _base_pace_today,
                                                  rstate.tranches_fired)
        self._store_state("compounder_reserve_spend_today", str(round(_rs_today)))
        self._store_state("compounder_reserve_spend_date", _today)
        reserve_room = cmp.reserve_room(investable, cc.base_pct, unlocked_dd,
                                        _rs_prior + _rs_today) if crash_active else 0.0
        self._store_state("compounder_reserve_room", str(round(reserve_room)))
        self._store_state("compounder_reserve_released",
                          str(round(cmp.reserve_total(investable, cc.base_pct) * unlocked_dd)))
        if crash_active:
            log.info("compounder_crash_reserve", tranches=rstate.tranches_fired,
                     released_frac=round(unlocked_dd, 3),
                     released=round(cmp.reserve_total(investable, cc.base_pct) * unlocked_dd),
                     spent_prior_days=round(_rs_prior), spent_today=round(_rs_today),
                     room=round(reserve_room), base_pace=round(_base_pace_today),
                     unreleased=round(_unreleased), park_open=_park_open)
        budget = cmp.daily_deploy_budget(
            investable, cc.base_pct, cc.dca_horizon_days, sizing_unlocked,
            deployed_eff, target_total, crash_active, free_cash,
            deployed_today=deployed_today,
            lump_horizon_days=cc.lump_horizon_days, pace_throttle=pace_throttle,
            reserve_room=reserve_room)

        # Middle road: when the per-DAY pace is below the minimum ORDER size (froth-throttled and/or
        # lump-stretched on a large account — e.g. ~$19k/day vs a $44k min_buy at $11M NLV), the daily
        # budget never reaches min_buy and deployment STALLS (every brick < min_buy → skipped). Bank the
        # allowance over a trailing window long enough to fund ONE min-size order, then deploy a single
        # fee-efficient ~min_buy chunk. Average pace stays ≈ base_pace; orders never go below min_buy, so
        # IBKR commissions stay trivial (~$1-2 on a $44k order). Crash dump is unaffected (full gap).
        remaining_gap = max(0.0, target_total - deployed_eff)
        if not crash_active and budget < min_buy and remaining_gap >= min_buy and free_cash >= min_buy:
            base_pace = cmp.base_daily_pace(investable, cc.base_pct, cc.dca_horizon_days,
                                            remaining_gap, deployed_today,
                                            cc.lump_horizon_days, pace_throttle)
            if base_pace > 0:
                import math
                accrual_days = min(cc.lump_horizon_days, max(1, math.ceil(min_buy / base_pace)))
                cal_window = accrual_days + accrual_days // 2 + 2   # ~×1.5 to span weekends (loose)
                _wstart = (datetime.utcnow().date() - timedelta(days=cal_window)).isoformat() + " 00:00:00"
                with get_db() as _db:
                    _window_rows = _db.query(
                        PortfolioTransaction.currency,
                        _func.coalesce(_func.sum(PortfolioTransaction.amount), 0.0),
                    ).filter(PortfolioTransaction.action == "buy",
                             PortfolioTransaction.created_at >= _wstart,
                             # Exclude park-ETF (XEON) fills like the daily _fills_today query — else
                             # recent multi-million parking buys poison deployed_window and suppress the
                             # accrual top-up that funds a single min-size order.
                             PortfolioTransaction.symbol != (self.cfg.cash_yield_symbol or "__none__"),
                             ).group_by(PortfolioTransaction.currency).all()
                    _fills_window = _pfx.sum_base(_window_rows, _fx_rates)   # FX-normalise (local→base)
                deployed_window = _fills_window + sum(open_buy.values())
                banked = base_pace * accrual_days - deployed_window
                if banked >= min_buy:
                    budget = max(budget, min(remaining_gap, free_cash, banked))
                    log.info("compounder_accrual_budget", base_pace=round(base_pace),
                             accrual_days=accrual_days, banked=round(banked), budget=round(budget))

        # Burn-in deployment cap — FINAL ceiling on this scan's budget. Caps TOTAL committed capital
        # (deployed_eff = filled holdings + working orders + pending suggestions) until the live FX /
        # unpark / order-placement paths are validated at small size. Self-arms off detected deposits and
        # ramps up over burn_in_ramp_days (or an explicit manual cap); 0 = no cap. Applies even to the
        # crash dump (don't lever into a half-trusted execution path). Parking still runs below, so a
        # bound scan parks idle reserve rather than leaving it as drag. See _compounder_burn_in_cap().
        burn_cap = self._compounder_burn_in_cap(cc, investable)
        if burn_cap > 0:
            room_to_cap = max(0.0, burn_cap - deployed_eff)
            if budget > room_to_cap:
                log.info("compounder_burn_in_cap_binding", cap=round(burn_cap),
                         deployed=round(deployed_eff), budget_before=round(budget),
                         budget_after=round(room_to_cap))
                budget = room_to_cap
                self._store_state(
                    "portfolio_blocked_reason",
                    f"burn-in cap ${burn_cap:,.0f} reached (committed ${deployed_eff:,.0f}) — "
                    f"ramping up automatically; raise compounder.burn_in_* to scale faster")

        # Persist state for the dashboard cards
        self._store_state("strategy", "compounder")
        self._store_state("compounder_reserve_peak", str(round(rstate.peak, 2)))
        self._store_state("compounder_drawdown_pct", str(round(dd * 100, 1)))
        self._store_state("compounder_tranches_fired", str(rstate.tranches_fired))
        self._store_state("compounder_reserve_unlocked_pct", str(round(unlocked * 100, 1)))
        self._store_state("compounder_backstop_pct", str(round(backstop * 100, 1)))
        self._store_state("compounder_sizing_unlocked_pct", str(round(sizing_unlocked * 100, 1)))
        self._store_state("compounder_frozen_capital", str(round(frozen_capital)))
        self._store_state("compounder_member_invest", str(round(member_invest)))
        self._store_state("compounder_investable", str(round(investable)))
        self._store_state("compounder_live_target", str(round(target_total)))
        self._store_state("compounder_deployed", str(round(deployed)))
        self._store_state("compounder_daily_budget", str(round(budget)))
        # Header badge: a real scan completed (priceable names existed). The compounder always
        # accumulates, so "normal" = deploying; flag active crash-reserve deployment separately.
        # This block is only reached with priceable names, so the "Awaiting first scan" placeholder
        # persists correctly until the first market-hours scan, then flips and stays (persisted).
        self._store_state("market_status", "crash" if crash_active else "normal")

        log.info("compounder_state", nlv=round(nlv), cash=round(cash), deployed=round(deployed),
                 target_total=round(target_total), budget=round(budget),
                 drawdown_pct=round(dd * 100, 1), tranches=rstate.tranches_fired,
                 crash_active=crash_active, ranked=len(ranked))

        # Laggard re-fill gate (cc.laggard_refill_*): remember every name that has EVER been filled to
        # target (FILLED holdings only — resting orders don't count; frozen drop-outs are excluded
        # because their target is pinned to their holding, so "full" would be artificial). Then, for
        # names ranked below the cutoff that carry that flag, skip topping the gap back up unless the
        # price sits at least laggard_refill_drop_pct below the average purchase price. Targets move
        # with NLV, so a laggard's gap re-opens continuously; this stops the continuous re-fill.
        # A live crash tranche bypasses it, exactly like the other buy-ordering gates below.
        _reached_raw = self._get_state_value("compounder_target_reached")
        reached = cmp.parse_target_reached(_reached_raw)
        _today_iso = _dt.date.today().isoformat()
        if _reached_raw is None:
            # First scan ever with the gate: names filled to target BEFORE it existed would never be
            # flagged (they may already sit below 98% again — VER: filled 100% on 2026-09-09, 95% by
            # 09-15). Seed once from the executed buy cards, whose rationale records the order's brick,
            # target and holding at the time. Never re-runs once the key exists.
            try:
                from src.core.suggestions import TradeSuggestion
                with get_db() as db:
                    _hist = db.query(TradeSuggestion.symbol, TradeSuggestion.created_at,
                                     TradeSuggestion.rationale).filter(
                        TradeSuggestion.source == "portfolio",
                        TradeSuggestion.action == "buy_stock",
                        TradeSuggestion.status == "executed",
                    ).order_by(TradeSuggestion.created_at).all()
                reached = cmp.seed_target_reached_from_history(
                    [(h[0], h[1].isoformat() if h[1] else "", h[2]) for h in _hist], set(held))
                log.info("compounder_target_reached_seeded", names=sorted(reached))
            except Exception as e:
                log.warning("compounder_target_reached_seed_failed", error=str(e))
        for r in ranked:
            if r.symbol in frozen_dropouts:
                continue
            reached = cmp.update_target_reached(reached, r.symbol, held.get(r.symbol, 0.0),
                                                targets.get(r.symbol, 0.0), _today_iso)
        for _sym in [k for k in reached if k not in held]:
            reached = cmp.update_target_reached(reached, _sym, 0.0, 0.0, _today_iso)  # closed → forget
        import json as _json
        self._store_state("compounder_target_reached", _json.dumps(reached))
        held_back: set[str] = set()
        _rank_min = int(getattr(cc, "laggard_refill_rank_min", 0) or 0)
        if _rank_min > 0 and not crash_active:
            avg_costs = self._get_avg_cost_map()
            for r in ranked:
                if targets.get(r.symbol, 0.0) <= 0 or r.symbol in frozen_dropouts:
                    continue
                _ac = avg_costs.get(r.symbol)
                if cmp.laggard_refill_blocked(rank_idx.get(r.symbol), _rank_min, r.symbol in reached,
                                              r.price, _ac, cc.laggard_refill_drop_pct):
                    held_back.add(r.symbol)
                    _cur_f = held.get(r.symbol, 0.0)
                    _tgt_f = targets.get(r.symbol, 0.0)
                    if _cur_f < _tgt_f * cmp.TARGET_FULL_FRAC:      # only log names with a real gap
                        log.info("compounder_laggard_refill_held_back", symbol=r.symbol,
                                 rank=rank_idx.get(r.symbol, 0), rank_min=_rank_min,
                                 price=round(r.price, 2), avg_cost=(round(_ac, 2) if _ac else None),
                                 drop_pct=(round((1 - r.price / _ac) * 100, 1) if _ac else None),
                                 need_drop_pct=round(cc.laggard_refill_drop_pct * 100, 1),
                                 target=round(_tgt_f), current=round(_cur_f),
                                 reached_on=reached.get(r.symbol))

        # Always publish the ranking/signals to the dashboard — even with no deploy budget,
        # so /watchlist reflects the current universe ranking & intended actions.
        # A name being sold — or sold in the last 90 days — on a hand-approved review card is not
        # bought: the sale opens the biggest gap in the queue, and the buyer would otherwise put
        # straight back what was just taken out. Unreadable ⇒ empty, i.e. the behaviour before.
        try:
            from src.portfolio.review_orders import review_sale_blocks
            review_sold = review_sale_blocks()
        except Exception as _e:
            log.warning("compounder_review_sale_block_unavailable", error=str(_e))
            review_sold = {}
        self._persist_compounder_signals(ranked, targets, held, open_put_syms,
                                         rank_idx, crash_active, cc, leaders, held_back=held_back,
                                         review_sold=review_sold)

        # No deploy budget today? Do NOT return here — the deploy loop below naturally no-ops (every
        # brick fails the min_buy floor when budget < min_buy), so no buys happen, but we still fall
        # through to PARK idle reserve cash at the end. Parking is treasury management and must run
        # regardless of whether there's deploy budget this scan; `spent` stays 0, so nothing the loop
        # intends to buy is wrongly withheld from parking.
        if budget < min_buy:
            log.info("compounder_no_budget_today", budget=round(budget), min_buy=round(min_buy))

        # Buy queue — accumulate toward the conviction targets, filling the biggest underweight $ gap
        # first. GREEN names (at/below fair price, attractiveness >= 0) are filled FIRST; YELLOW names
        # (above fair price) are NOT skipped — they're filled LAST, only if budget remains after the
        # greens. So we always make progress toward the targets (time-in-market), preferring better
        # entries first. Put-selling is retired: we fill the target rather than wait to be paid.
        # `cur` is FILLED holdings + resting BUY notional so a working name isn't re-laddered/double-counted.
        # Built over the FULL ranked universe first (not just names whose market is open now), so the
        # head of the order is a stable "next buy" the dashboard can show at any hour; `queue` is then
        # the market-open slice of it. Filtering AFTER the sort preserves the relative order, so the
        # deploy loop sees exactly the queue it saw before this split.
        candidates = []
        for r in ranked:
            tgt = targets.get(r.symbol, 0.0)
            if tgt <= 0:
                continue
            cur = held.get(r.symbol, 0.0) + open_buy.get(r.symbol, 0.0)
            if cur >= tgt * 0.98:
                continue                          # already at/working toward target — hold
            if r.symbol in review_sold:
                log.info("compounder_skip_sold_on_review", symbol=r.symbol)
                continue                          # sold on an approved review card — no re-buy
            if r.symbol in held_back:
                continue                          # laggard re-fill gate: filled once, not −15% vs avg cost
            if r.symbol in open_put_syms:
                continue                          # legacy: respect any still-open put on the name
            if _is_permission_blocked(r.symbol):
                continue                          # exchange not permissioned yet — keep it ranked/
                                                  # visible, but don't spend today's budget on a
                                                  # doomed order; auto-retries after the cooldown
            attractiveness = cmp.fair_price_attractiveness(r.price, r.sma200, r.high_52w)
            uw = (tgt - cur) / tgt if tgt > 0 else 0.0
            candidates.append((attractiveness, uw, r, tgt, cur))
        # Green (attractiveness >= 0) before yellow (< 0); within each band, biggest underweight $ gap
        # first (gap-to-target convergence — backtested +~1pp CAGR vs quality-rank ordering at equal DD,
        # because it routes marginal cash to the laggards and reaches the conviction targets faster).
        # Quality already lives in the targets (rank_score**conviction_power); the buy order only needs
        # to close the gap, so re-ranking by quality here would double-concentrate the path. (tgt=x[3],
        # cur=x[4]; gap = tgt - cur.)
        # Amendment (cc.yellow_after_greens_once_full): a green that has ALREADY been filled once sorts
        # BEHIND the yellows — its re-opened gap is a marginal top-up, and a never-filled yellow has the
        # stronger claim. Never-filled greens stay first. A live crash tranche keeps the plain
        # green-first order (crash regime untouched). Band via cmp.queue_band; `reached` is the same
        # once-full map the laggard gate uses.
        _prefer_yellow = bool(getattr(cc, "yellow_after_greens_once_full", False)) and not crash_active
        candidates.sort(key=lambda x: (cmp.queue_band(x[0], x[2].symbol in reached, _prefer_yellow),
                                       -(x[3] - x[4])))
        # Publish the head of the order for /watchlist (hollow-star ticker). Full-universe, so it
        # survives a scan run while the leader's own market is shut. A yellow can only be at the head
        # when NO blocking green is outstanding anywhere — those sort first — so this agrees with the
        # gate below.
        self._store_state("compounder_next_buy", candidates[0][2].symbol if candidates else "")
        queue = [c for c in candidates if c[2].symbol in analyses]

        # Is ANY green still short of its target? Greens outrank yellows: a yellow (extended, above
        # fair) name may only be bought once the whole GREEN list has reached target — never before,
        # no matter how much budget is free. Amendment (cc.yellow_after_greens_once_full): "reached
        # target" means AT LEAST ONCE — a green that was filled and has since drifted to a marginal
        # re-opened gap no longer blocks (it queues behind the yellows instead). Judged over the FULL
        # ranked list, not `queue`, because queue only holds names whose market is open right now: a US
        # green that is underweight but closed must still block an EU yellow, or the priority inverts
        # across time zones. Greens that can NEVER fill (no permission yet, an open put on the name, or
        # held back by the laggard gate) are excluded — else they'd block yellow forever.
        greens_outstanding = False
        for _r in ranked:
            _tgt = targets.get(_r.symbol, 0.0)
            if (_tgt <= 0 or _r.symbol in open_put_syms or _is_permission_blocked(_r.symbol)
                    or _r.symbol in held_back         # a held-back green must not block yellows
                    or _r.symbol in review_sold):     # nor one sold on review
                continue
            _cur = held.get(_r.symbol, 0.0) + open_buy.get(_r.symbol, 0.0)
            if cmp.green_blocks_yellow(cmp.fair_price_attractiveness(_r.price, _r.sma200, _r.high_52w),
                                       _cur, _tgt, _r.symbol in reached, _prefer_yellow):
                greens_outstanding = True
                break

        # Solid-star ticker on /watchlist: the head of the queue that can actually trade THIS scan.
        # Mirrors the loop's gate below exactly — a yellow is unbuyable while any green is outstanding
        # (unless a crash tranche bypasses it, or the priority gate is off), so it is skipped here too.
        # A green merely waiting for its late-session window is NOT skipped: that's a defer inside the
        # same day, and it still holds the claim on today's budget. Empty when nothing can trade now.
        # Yellow patience: reserve a share of today's budget for yellows with a gap, so the "after
        # greens" rule actually reaches them (it never did — some green is always outstanding).
        _ygap_total = sum(max(0.0, c[3] - c[4]) for c in queue if c[0] < 0)
        yellow_reserved = cmp.yellow_reserved_budget(
            budget, float(getattr(cc, "yellow_budget_share", 0.0) or 0.0), _ygap_total,
            crash_active, greens_outstanding, enabled=_ypat,
            hard_floor=float(getattr(cc, "min_single_buy_floor", 2000.0) or 0.0))
        self._store_state("compounder_yellow_reserved", str(round(yellow_reserved)))
        # Yellow bank (Rain, 2026-12-07): the quarter alone never clears the min-order floor at normal
        # budgets, so each day's UNSPENT share is carried forward and the biggest-gap yellow is bought
        # once the bank holds a whole brick. Greens never draw on it; a crash neither accrues nor spends.
        _ybank_on = _ypat and bool(getattr(cc, "yellow_bank_enabled", True))
        _ybank = cmp.yellow_bank_roll(cmp.yellow_bank_parse(self._get_state_value("compounder_yellow_bank")),
                                      datetime.utcnow().strftime("%Y-%m-%d"))
        if _ybank_on:
            _ybank = cmp.yellow_bank_accrue(_ybank, yellow_reserved)
        _ybank_avail = cmp.yellow_bank_available(_ybank, _ygap_total, crash_active, enabled=_ybank_on)
        _bank_used = 0.0               # what the bank paid out this scan
        self._store_state("compounder_yellow_bank", cmp.yellow_bank_dump(_ybank))
        self._store_state("compounder_yellow_bank_available", str(round(_ybank_avail)))
        _yellow_blocked = ((not crash_active) and cc.late_session_only_green and greens_outstanding
                           and yellow_reserved <= 0 and _ybank_avail <= 0)
        self._store_state("compounder_next_buy_now",
                          next((c[2].symbol for c in queue if c[0] >= 0 or not _yellow_blocked), ""))

        spent = 0.0
        spent_green = spent_yellow = 0.0
        greens_exhausted = False       # the greens' share of today's budget is used up (yellow reserve on)
        cash_room = free_cash          # bounds total resting notional placed this scan
        for attractiveness, uw, r, tgt, cur in queue:
            _bank_room = max(0.0, _ybank_avail - _bank_used)
            if spent - _bank_used >= budget and _bank_room <= 0:
                break
            stock, a = analyses[r.symbol]
            green = attractiveness >= 0
            # Yellow patience gate: a yellow behind outstanding greens may use only the reserved share;
            # a green may not eat into it. A crash lifts both, as it lifts every gate.
            _ygated = (not crash_active) and cc.late_session_only_green and greens_outstanding and not green
            if green and greens_exhausted:
                continue
            budget_left = budget - (spent - _bank_used)   # the bank's payouts sit outside today's budget
            if _ygated:
                # A yellow may use today's reserved share plus whatever the bank holds — never the greens' share.
                budget_left = min(budget_left + _bank_room, (yellow_reserved - spent_yellow) + _bank_room)
                if budget_left <= 0:
                    log.info("compounder_hold_yellow_greens_underweight", symbol=stock.symbol)
                    continue
            elif green:
                if yellow_reserved > 0:
                    budget_left = min(budget_left, (budget - yellow_reserved) - spent_green)
                if budget_left <= 0:
                    greens_exhausted = True
                    continue
            else:
                budget_left += _bank_room       # yellow with no green ahead of it: its own money still counts
            brick = min(max_buy, tgt - cur, budget_left)
            # The min-order floor must never make a name PERMANENTLY unbuyable. min_buy is 0.4% of
            # NLV and SCALES WITH IT, while a per-name target is a slice of the tier budget — so on a
            # large book the floor overtakes the smallest targets and those names are skipped every
            # scan, forever, with the gap never growing enough to clear it. 2026-07-30: 18 of 106
            # names were in that state (WKL EUR13k, ABF EUR19k ... SU EUR40k, CFR EUR33k), including
            # ranks 15/22/23/24/28/31 — well-ranked names starved purely by arithmetic, and it gets
            # worse as NLV grows.
            # So when the whole remaining GAP is under the floor, allow one order that CLOSES it
            # completely (never a partial dust order — brick < gap still fails, e.g. when the day's
            # budget is short, and it simply waits). cc.min_single_buy_floor remains an absolute
            # hard floor so genuine dust is still skipped.
            _gap = max(0.0, tgt - cur)
            _hard_floor = float(getattr(cc, "min_single_buy_floor", 2000.0) or 0.0)
            _eff_floor = min_buy if _gap >= min_buy else max(_gap, _hard_floor)
            # A name under its floor is skipped when the NAME is too small (dust) but the whole
            # scan STOPS when the BUDGET is too small — see compounder.floor_verdict. Continuing
            # past a leader that today's allowance cannot fund would hand the remainder to a
            # smaller, lower-ranked name, which is the one thing the queue order exists to
            # prevent. Foreign names keep their session-window advantage: the budget is ample on
            # those scans, so their US-deferred seniors return "skip", not "stop".
            _verdict = cmp.floor_verdict(brick, _eff_floor, budget_left)
            if _verdict == "stop":
                log.info("compounder_budget_held_for_leader", symbol=r.symbol,
                         rank=rank_idx.get(r.symbol, 0), gap=round(_gap),
                         eff_floor=round(_eff_floor), budget_left=round(budget_left),
                         note="today's allowance cannot fund the leader — banking it rather "
                              "than spending it further down the queue")
                if green and (yellow_reserved > 0 or _bank_room > 0):
                    greens_exhausted = True     # bank the greens' share, still serve the yellow reserve/bank
                    continue
                break
            if _verdict == "skip":
                continue
            idx = rank_idx.get(r.symbol, 0)
            is_leader = r.symbol in leaders
            green = attractiveness >= 0
            # Buy order is PRIORITY first, timing second — timing must never invert the priority:
            #   GREEN: bought by rank/underweight, but only in the last cc.late_session_minutes of the
            #          name's OWN session — these pulling-back names drift down intraday, so a late entry
            #          is ≈1% cheaper (29 real buys + the 5-regime sim).
            #   YELLOW: only ever bought once the ENTIRE green list has reached target at least once
            #          (greens_outstanding is False — see cc.yellow_after_greens_once_full) — and then
            #          with no late gate, so it fills early in the day. A yellow must never take budget
            #          a never-filled green has a claim on; once-filled greens' re-fills queue AFTER it.
            # Gating green alone is what broke this: greens got skipped all morning and the loop fell
            # through to yellow, which took the day's budget with an order resting under the fair cap that
            # could not fill — and open_buy still charged it against deployed_today, starving the greens in
            # their own window. A crash tranche bypasses both gates (urgent deploy).
            if not crash_active and cc.late_session_only_green:
                if green:
                    # Green buys in the last cc.late_session_minutes before close, MINUS the final
                    # cc.late_session_min_runway_minutes — an order needs enough session left to fill.
                    # If that pass didn't fill (fast market / cancel), the _aftermarket fallback keeps it
                    # buyable for the first cc.aftermarket_deploy_minutes after close (outsideRth) — but
                    # only on outside-RTH venues, so for Asia/AU the runway floor is the ONLY protection.
                    _runway = _runway_floor(stock.currency, cc)     # 0 on after-hours venues
                    if not (_late_session(stock.currency, cc.late_session_minutes, _runway)
                            or _aftermarket(stock.currency, cc.aftermarket_deploy_minutes)):
                        # Distinguish "too early" from "too late to fill": the second means a scan landed
                        # against the bell and the name is waiting for tomorrow's window, which is the
                        # signal to check the scan grid's phase, not the gate.
                        _too_late = _runway > 0 and _late_session(stock.currency, cc.late_session_minutes)
                        log.info("compounder_defer_green_no_runway" if _too_late
                                 else "compounder_defer_green_to_late_session",
                                 symbol=stock.symbol, currency=stock.currency,
                                 runway_floor_min=_runway if _too_late else None)
                        continue
            a.signal_type = "compounder_direct"
            # Conviction: green-underweight names, leaders, and crash tranches bid near market so the
            # position actually fills (Rain is stagnation-averse); extended (yellow) names that aren't
            # urgent bid deeper for a better entry — they're filled only after the greens (queue order).
            urgency = max(uw if green else 0.0, 1.0 if is_leader else 0.0, 1.0 if crash_active else 0.0)
            bsym = qu.ccy_symbol(getattr(self.cfg, "base_currency", "EUR") or "EUR")   # brick/target are base-ccy
            psym = qu.ccy_symbol(getattr(stock, "currency", None))                          # price is the stock's own
            rat = (
                f"Compounder #{idx} {stock.tier} (10x {r.s10x:.0f}, mom p{r.momentum_pct * 100:.0f}, "
                f"rank {r.rank_score:.0f}). Direct buy {bsym}{brick:,.0f} toward target {bsym}{tgt:,.0f} "
                f"(now {bsym}{cur:,.0f}, {uw * 100:.0f}% underweight). Price {psym}{r.price:.2f} "
                f"{'cheap/fair' if green else 'extended — filled after greens'} vs trend"
                f"{'; LEADER — always direct + dip rungs' if is_leader else ''}"
                f"{'; CRASH tranche active' if crash_active else ''}."
            )
            core_placed, total_placed = self._execute_compounder_buy(
                stock, a, brick, urgency, is_leader, cash_room,
                # Pass the EFFECTIVE floor, not the raw one: _execute_compounder_buy re-applies it to
                # the core rung, so a gap-closing order that this loop just allowed would be rejected
                # there instead — the name would still never be bought.
                rank=idx, rank_score=r.rank_score, rationale=rat, min_buy=_eff_floor)
            if total_placed > 0:
                bought.append(stock.symbol)
                spent += core_placed        # throttle base pace by the core rung only
                if green:
                    spent_green += core_placed
                else:
                    spent_yellow += core_placed
                    _ybank, _from_bank = cmp.yellow_bank_charge(_ybank, core_placed)
                    if _from_bank > 0:
                        _bank_used += _from_bank
                        log.info("compounder_yellow_bank_spend", symbol=stock.symbol, core=round(core_placed),
                                 from_bank=round(_from_bank), bank_left=round(_ybank.banked))
                    self._store_state("compounder_yellow_bank", cmp.yellow_bank_dump(_ybank))
                cash_room -= total_placed    # dips draw extra cash/reserve, not the base budget

        # Park any standing idle cash (the crash reserve + undeployed slack) into the park ETF (XEON) for yield;
        # the executor un-parks it just-in-time when it's time to deploy. Cash backing this scan's intended
        # buys (`spent`) and still-working orders is left liquid so fills don't open a margin loan.
        # One day's WORKING CAPITAL must be sitting in cash before the next trading day opens, and the
        # next day opens in ASIA. The park venue (Xetra) is 07:00-15:00 UTC; Tokyo opens 00:00 UTC and
        # Sydney/HK soon after — all of them trade while Xetra is SHUT, so a just-in-time sale during
        # an Asian session can never fill. The sale that funds Asia therefore has to happen in the
        # PREVIOUS European session. Passing the day's pace here makes it part of the park target, so
        # the parker never parks it away and the un-park leg (already gated on the EUR venue being
        # open) tops it back up on each European scan — ~4 chances between 07:00 and 15:00 UTC.
        # Use the stable base pace, not the scan's remaining `budget`: the point is to pre-fund
        # TOMORROW, and remaining-budget is 0 by the end of a day that deployed.
        _day_budget = cmp.base_daily_pace(investable, cc.base_pct, cc.dca_horizon_days,
                                          remaining_gap, deployed_today,
                                          cc.lump_horizon_days, pace_throttle)
        # Rain, 2026-11-23: after a tranche fired, nothing goes back into the park until the drawdown has
        # stayed under the line for cc.park_hold_days_after_crash days running (see cmp.park_hold_after_crash).
        _first_line = cc.drawdown_tranches[0] if cc.drawdown_tranches else 1.0
        _park_hold, _below_since = cmp.park_hold_after_crash(
            rstate.tranches_fired, dd, _first_line,
            self._get_state_value("compounder_dd_below_line_since"),
            datetime.utcnow().strftime("%Y-%m-%d"),
            int(getattr(cc, "park_hold_days_after_crash", 10) or 0))
        self._store_state("compounder_dd_below_line_since", _below_since or "")
        if _park_hold and not crash_active:
            log.info("compounder_park_held_after_crash", below_line_since=_below_since,
                     hold_days=getattr(cc, "park_hold_days_after_crash", 10), drawdown_pct=round(dd * 100, 1))
        self._park_compounder_excess(nlv, spent, deposit_runway=self._deposit_runway(cc),
                                     day_budget=_day_budget, crash_active=crash_active,
                                     reserve_room=reserve_room, park_hold=_park_hold,
                                     parked=parked, reserve_floor=_park_floor, staging=_staging)

        self._store_state("compounder_last_spent", str(round(spent)))
        # deployed_today is computed live from actual fills each scan (see above) — just persist the
        # current value for the dashboard. Failed/unfilled orders never inflate it.
        self._store_state("compounder_deployed_today", str(round(deployed_today)))
        log.info("compounder_scan_completed", actions=len(bought), spent=round(spent),
                 deployed_today=round(deployed_today), bought=bought)
        return bought

    def _persist_compounder_signals(self, ranked, targets, held, open_put_syms,
                                    rank_idx, crash_active, cc, leaders=None, held_back=None,
                                    review_sold=None):
        """Write the per-name ranking / targets / intended-action table to PortfolioState
        for the /watchlist dashboard. Called every scan (even with no deploy budget) so the
        dashboard always reflects the current universe ranking."""
        try:
            import json as _json
            from src.portfolio import compounder as cmp
            leaders = leaders or set()
            held_back = held_back or set()
            review_sold = review_sold or {}
            signals = []
            for r in ranked:
                tgt = targets.get(r.symbol, 0.0)
                cur = held.get(r.symbol, 0.0)
                attractiveness = cmp.fair_price_attractiveness(r.price, r.sma200, r.high_52w)
                uw = (tgt - cur) / tgt if tgt > 0 else 0.0
                if r.symbol in open_put_syms:
                    action = "put_open"
                elif tgt <= 0:
                    action = "—"
                elif cur >= tgt * 0.98:
                    action = "hold"
                elif r.symbol in review_sold:
                    action = "review_sold"  # sold on an approved review card — not re-bought
                elif r.symbol in held_back:
                    action = "held_back"   # laggard re-fill gate (see run_compounder)
                elif attractiveness < 0:
                    action = "fill"      # yellow — above fair price; filled after greens, in rank order
                else:
                    action = "direct"    # green & underweight — buy first, in quality-rank order
                signals.append({
                    "symbol": r.symbol, "tier": r.tier, "rank": rank_idx.get(r.symbol, 0),
                    "rank_score": round(r.rank_score, 1), "s10x": round(r.s10x, 1),
                    "mom_pct": round(r.momentum_pct * 100, 0), "price": round(r.price, 2),
                    "target": round(tgt), "current": round(cur),
                    "underweight_pct": round(uw * 100, 0),
                    "attractiveness": round(attractiveness, 3), "action": action,
                })
            self._store_state("compounder_signals", _json.dumps(signals))
        except Exception as e:
            log.warning("compounder_signals_persist_failed", error=str(e))

    def _get_market_price(self, symbol: str = "SPY") -> float | None:
        """Latest price for a market gauge (SPY) via the shared IBKR data path."""
        try:
            # Use the PORTFOLIO connection — calling the options-side
            # get_stock_price here ran on the portfolio loop and raised
            # "This event loop is already running" (cross-connection).
            from src.portfolio.connection import get_portfolio_stock_price
            return get_portfolio_stock_price(symbol, exchange="SMART", currency="USD")
        except Exception as e:
            log.warning("compounder_market_price_failed", symbol=symbol, error=str(e))
            return None

    def _get_state_value(self, key: str) -> str | None:
        with get_db() as db:
            s = db.query(PortfolioState).filter(PortfolioState.key == key).first()
            return s.value if s else None

    def _open_put_symbols(self) -> set[str]:
        with get_db() as db:
            rows = db.query(PortfolioPutEntry).filter(
                PortfolioPutEntry.status == "open"
            ).all()
            return {r.symbol for r in rows}

    def _load_reserve_state(self):
        import json
        from src.portfolio.compounder import ReserveState
        with get_db() as db:
            st = db.query(PortfolioState).filter(
                PortfolioState.key == "compounder_reserve_state"
            ).first()
            if st and st.value:
                try:
                    d = json.loads(st.value)
                    return ReserveState(float(d.get("peak", 0.0)), int(d.get("tranches_fired", 0)))
                except Exception:
                    pass
        return ReserveState(0.0, 0)

    def _save_reserve_state(self, state):
        import json
        self._store_state(
            "compounder_reserve_state",
            json.dumps({"peak": state.peak, "tranches_fired": state.tranches_fired}),
        )

    def _detect_regime(self) -> MarketRegime:
        """Gather SPY + VIX data to determine market regime."""
        _ensure_event_loop()

        spy_data = {}
        vix = None

        try:
            # Get VIX
            from ib_insync import Index
            vix_contract = Index("VIX", "CBOE", "USD")
            with get_portfolio_lock():
                self.ib.qualifyContracts(vix_contract)
                vix_bars = self.ib.reqHistoricalData(
                    vix_contract, endDateTime="", durationStr="15 D",
                    barSizeSetting="1 day", whatToShow="TRADES",
                    useRTH=False, formatDate=1, timeout=8,
                )
            if vix_bars:
                vix = float(vix_bars[-1].close)
                # VIX 10 days ago for stabilization detection
                if len(vix_bars) >= 10:
                    spy_data["vix_10d_ago"] = float(vix_bars[-10].close)
        except Exception as e:
            log.warning("regime_vix_error", error=str(e))

        try:
            # Get SPY data
            spy_contract = Stock("SPY", "SMART", "USD")
            with get_portfolio_lock():
                self.ib.qualifyContracts(spy_contract)
                spy_bars = self.ib.reqHistoricalData(
                    spy_contract, endDateTime="", durationStr="260 D",
                    barSizeSetting="1 day", whatToShow="TRADES",
                    useRTH=False, formatDate=1, timeout=10,
                )
            if spy_bars and len(spy_bars) >= 200:
                closes = [b.close for b in spy_bars]
                highs = [b.high for b in spy_bars]

                spy_data["price"] = closes[-1]
                spy_data["sma_200"] = sum(closes[-200:]) / 200
                spy_data["sma_10"] = sum(closes[-10:]) / 10 if len(closes) >= 10 else closes[-1]
                spy_data["high_52w"] = max(highs[-252:]) if len(highs) >= 252 else max(highs)
        except Exception as e:
            log.warning("regime_spy_error", error=str(e))

        return detect_market_regime(vix, spy_data)

    def _get_holdings_map(self) -> dict[str, float]:
        """Get symbol → market value map for all holdings, in the account BASE currency. Excludes the
        cash-yield ETF (XEON) — that's a parked cash RESERVE, not a deployed compounder position, so it
        must not count toward targets. Market value is stored in the holding's LOCAL currency (£ for an
        LSE name); targets are base-ccy, so FX-normalise here or a foreign holding is mis-measured
        against its target by the FX rate (see src.portfolio.fx)."""
        from src.portfolio import fx as pfx
        park = getattr(self.cfg, "cash_yield_symbol", None)
        rates = pfx.load_fx_rates()
        with get_db() as db:
            holdings = db.query(PortfolioHolding).filter(
                PortfolioHolding.shares > 0
            ).all()
            return {
                h.symbol: pfx.to_base(h.market_value or h.total_invested or 0, h.currency, rates)
                for h in holdings if h.symbol != park
            }

    def _get_avg_cost_map(self) -> dict[str, float]:
        """symbol → average purchase price of every open holding, in the holding's LOCAL currency —
        the same unit as the ranker's price (both come from IBKR), so price/avg_cost is unit-free.
        Used by the laggard re-fill gate; the park ETF is excluded like everywhere else."""
        park = getattr(self.cfg, "cash_yield_symbol", None)
        with get_db() as db:
            holdings = db.query(PortfolioHolding).filter(PortfolioHolding.shares > 0).all()
            return {h.symbol: float(h.avg_cost or 0.0) for h in holdings if h.symbol != park}

    def _get_parked_value(self) -> float:
        """Market value of the cash reserve parked in the park ETF (XEON), in the account BASE currency
        — sellable on demand, so it counts as deployable cash (the executor un-parks it just-in-time
        before placing a buy). FX-normalise from the holding's stored currency to base (XEON is
        EUR-denominated = base, so this is a no-op today, but stays correct if the park ETF changes)."""
        from src.portfolio import fx as pfx
        park = getattr(self.cfg, "cash_yield_symbol", None)
        if not park or not getattr(self.cfg, "cash_yield_enabled", False):
            return 0.0
        with get_db() as db:
            h = db.query(PortfolioHolding).filter(
                PortfolioHolding.symbol == park, PortfolioHolding.shares > 0
            ).first()
            return pfx.to_base(float(h.market_value or h.total_invested or 0.0), h.currency) if h else 0.0

    def _per_currency_cash(self) -> dict:
        """Map {CCY: cash balance} for the portfolio account (skips the BASE roll-up row). Mirrors
        src.strategy.fx_treasury._per_currency_cash for the options account."""
        out: dict[str, float] = {}
        try:
            with get_portfolio_lock():
                vals = self.ib.accountValues()
            for v in vals:
                if v.tag == "CashBalance" and v.currency and v.currency != "BASE":
                    try:
                        out[v.currency.upper()] = float(v.value)
                    except (ValueError, TypeError):
                        continue
        except Exception as e:
            log.warning("portfolio_per_currency_cash_failed", error=str(e))
        return out

    def manage_fx_treasury(self) -> None:
        """Close any standing NON-BASE currency debit (foreign margin loan) by converting base→ccy, so
        a foreign buy/settlement never leaves us borrowing that currency at margin rates. One-directional
        (never ccy→base) and self-sizing; acts on the LARGEST debit per pass (the next daily run takes the
        next one). Double-gated: no-op unless fx_treasury_enabled; places NO orders while fx_treasury_dry_run
        (burn-in). Reuses the pre-buy funder `_ensure_currency_funding` (target = a small positive buffer,
        so with a negative `have` it converts |debit|+buffer). Mirrors src.strategy.fx_treasury."""
        cfg = self.cfg
        if not getattr(cfg, "fx_treasury_enabled", False) or getattr(cfg, "readonly", False):
            return
        dry = bool(getattr(cfg, "fx_treasury_dry_run", True))
        base = (getattr(cfg, "base_currency", "EUR") or "EUR").upper()
        try:
            nlv = self._get_net_liquidation() or 0.0
            if nlv <= 0:
                return

            from src.strategy.fx_treasury import plan_debit_close, crash_regime_active
            # SUSPENDED during a crash regime (Rain: only close debt when there's NO crash) — a foreign
            # loan carried into a drawdown is intentional leverage; don't de-lever against the crash-buy.
            if crash_regime_active():
                log.info("portfolio_fx_treasury_suspended_crash")
                return

            cash = self._per_currency_cash()
            thr = float(getattr(cfg, "fx_debit_close_threshold_pct", 0.005) or 0.0)
            buf_pct = float(getattr(cfg, "fx_settlement_buffer_pct", 0.005) or 0.0)

            import src.portfolio.fx as _pfx0
            debits = []
            for ccy, bal in cash.items():
                if ccy == base:
                    continue
                # HARD RULE: only ever act on an actual DEBT. A positive foreign balance is left
                # exactly as it is — this pass converts base->ccy to repay a loan, so running it on a
                # credit would BUY more of a currency we already hold long. It is never a sweep of
                # foreign cash back to base (that direction does not exist here, by design).
                if bal >= 0:
                    continue
                # Compare the debt against the dust threshold IN BASE. `bal` is in the foreign
                # currency but `nlv` (and therefore nlv*threshold_pct) is in base, so the raw
                # comparison mixed units: a ¥1,000,000 debit (≈€5.4k) looked ~186x bigger than it is
                # and tripped a €54.6k threshold, while a £50,000 debit (≈€58.5k) looked smaller than
                # it is and slipped under. Normalise first; skip when the rate is unknown rather than
                # guess at 1.0 (see fx.has_rate).
                if not _pfx0.has_rate(ccy):
                    log.warning("portfolio_fx_treasury_skip_no_rate", ccy=ccy, bal=round(bal),
                                note="no cached ExchangeRate — cannot size the debit in base")
                    continue
                bal_base = _pfx0.to_base(bal, ccy)
                dc = plan_debit_close(bal_base, nlv, thr, buf_pct)
                if dc["act"]:
                    debits.append((ccy, bal, dc, bal_base))
            if not debits:
                return
            # Largest debit FIRST, ranked in base — ranking on the raw balance put every yen debit at
            # the top purely because ¥ numbers are large (¥1m ≈ €5.4k would outrank a £50k ≈ €58.5k
            # loan). Matters now that the pass works through all of them in order.
            debits.sort(key=lambda x: x[3])
            # Close EVERY actionable debit in this pass, largest first. Acting on debits[0] only meant
            # a book carrying loans in several currencies needed one calendar day per currency to get
            # clean — and this job runs once a day, so the tail kept accruing borrow interest for a
            # week while each pass "succeeded". The per-currency threshold below still filters dust.
            alerts = None
            try:
                from src.core.alerts import get_alert_manager
                alerts = get_alert_manager()
            except Exception:
                pass
            import src.portfolio.fx as pfx

            closed_any = False
            for _i, (ccy, ccy_cash, _dc, _bal_base) in enumerate(debits):
                # Target a small POSITIVE ccy cushion after the close (rate-free: a fraction of the
                # debit), so _ensure_currency_funding converts |debit| + cushion and lands positive.
                target_ccy = abs(ccy_cash) * buf_pct
                # EUR to free from the XEON park before the SELL-EUR leg (est. from cached FX).
                base_per_ccy = pfx.to_base(1.0, ccy)
                need_base = (abs(ccy_cash) + target_ccy) * base_per_ccy if base_per_ccy > 0 else 0.0

                log.info("portfolio_fx_treasury_debit", dry_run=dry, ccy=ccy,
                         ccy_cash=round(ccy_cash), target_ccy=round(target_ccy),
                         est_eur=round(need_base), nlv=round(nlv),
                         debit_base=round(_bal_base),
                         remaining_debits=[c for c, _, _, _ in debits[_i + 1:]])

                if dry:
                    if alerts:
                        alerts.treasury_alert(
                            f"{ccy} debit auto-close (dry-run)",
                            f"{ccy} balance {ccy_cash:,.0f} (debit) → would convert ≈€{need_base:,.0f} "
                            f"EUR→{ccy} to clear it (+ small buffer). No order placed (burn-in).",
                            dry_run=True,
                        )
                    continue

                # ARMED: free EUR from the park first (best-effort), then convert base→ccy.
                if need_base > 0:
                    _unpark_yield(self.ib, cfg, need_base, settle_ccy=base)
                ok = _ensure_currency_funding(self.ib, ccy, base, target_ccy, cfg=cfg)
                closed_any = closed_any or ok
                log.info("portfolio_fx_treasury_debit_close", ccy=ccy, ok=ok,
                         ccy_cash=round(ccy_cash), nlv=round(nlv))
                if alerts:
                    msg = (f"{ccy} balance {ccy_cash:,.0f} (debit) → convert EUR→{ccy} to clear "
                           f"(target +{target_ccy:,.0f}).\n{'OK' if ok else 'FAILED — check manually'}")
                    (alerts.treasury_alert(f"{ccy} debit auto-close", msg, dry_run=False) if ok
                     else alerts.critical(f"Portfolio FX: {ccy} debit close FAILED", msg))
            log.info("portfolio_fx_treasury_pass_done", debits=len(debits),
                     closed_any=closed_any, dry_run=dry)
        except Exception as e:
            log.error("portfolio_fx_treasury_error", error=str(e))

    def _deposit_runway(self, cc) -> float:
        """Cash to keep OUT of the park right now: the still-undeployed part of RECENT deposits.

        Why deposits and not a standing reserve — XEON is a €STR money-market ETF whose NAV accrues
        ~2%/yr (~0.0055%/day) against a round-trip spread. Park cash and sell it again inside
        ~park_reserve_days and the accrual has NOT covered the spread, so the round trip realises a
        LOSS; hold past that and it is a gain. So the rule is not "always keep N days of cash" — it is
        "don't park money you are about to spend". Freshly deposited cash is exactly that money: it
        waits in cash until it has either been deployed or aged enough to park profitably.

        Crucially this covers ONLY the added cash (Rain, 2026-07-28). It is not an account-wide
        runway: money already parked stays parked, and once a deposit is spent or ages out, nothing is
        held back. Steady state is therefore ~everything in XEON, with each day's buying funded by a
        just-in-time sale of roughly one day's budget — which is a loss-free sale, because those
        shares are long past the spread.

        Sizing: total deposits younger than park_reserve_days, MINUS everything bought since the
        oldest of them (the park ETF excluded — parking is not deployment). Floored at 0. Deposits are
        recorded in the account BASE currency (amount_original), same as the cash line this is
        compared against.

        Returns 0.0 when the ledger is unreadable — the caller then falls back to the NLV buffer,
        which parks MORE rather than less. Erring toward parked is the safe side: the failure it
        avoids is holding idle cash, not spending money we don't have.
        """
        try:
            days = int(getattr(cc, "park_reserve_days", 10) or 0)
            if days <= 0:
                return 0.0
            cutoff = (datetime.utcnow().date() - timedelta(days=days)).isoformat()
            acct = getattr(self.cfg, "ibkr_account", None) or None
            from src.portfolio.models import PortfolioCapitalInjection
            with get_db() as db:
                q = db.query(PortfolioCapitalInjection).filter(
                    PortfolioCapitalInjection.date >= cutoff)
                if acct:
                    q = q.filter(PortfolioCapitalInjection.account_id == acct)
                rows = q.all()
                if not rows:
                    return 0.0
                deposited = sum(float(r.amount_original or 0.0) for r in rows)
                oldest = min(str(r.date)[:10] for r in rows)
                from sqlalchemy import func as _f
                buy_rows = db.query(
                    PortfolioTransaction.currency,
                    _f.coalesce(_f.sum(PortfolioTransaction.amount), 0.0),
                ).filter(
                    PortfolioTransaction.action == "buy",
                    PortfolioTransaction.created_at >= oldest + " 00:00:00",
                    PortfolioTransaction.symbol != (self.cfg.cash_yield_symbol or "__none__"),
                ).group_by(PortfolioTransaction.currency).all()
            from src.portfolio import fx as _pfx
            spent_since = _pfx.sum_base(buy_rows, _pfx.load_fx_rates())
            runway = max(0.0, deposited - spent_since)
            log.info("compounder_deposit_runway", window_days=days, since=oldest,
                     deposited=round(deposited), spent_since=round(spent_since),
                     runway=round(runway))
            return runway
        except Exception as e:
            log.warning("compounder_deposit_runway_failed", error=str(e))
            return 0.0

    def _park_compounder_excess(self, nlv: float, spent_this_scan: float,
                                deposit_runway: float = 0.0,
                                day_budget: float = 0.0,
                                crash_active: bool = False,
                                reserve_room: float = 0.0,
                                park_hold: bool = False,
                                parked: float | None = None,
                                reserve_floor: float = 0.0,
                                staging: float = 0.0) -> None:
        """Hold the base-currency cash line at the deploy runway, parking or un-parking the ETF to suit.

        `parked` / `reserve_floor` (Rain, 2026-11-30: "it should not have touched the tier-2 reserve at
        all"): the un-park leg never sells the park below `reserve_floor`, the UNRELEASED crash reserve.
        The ring-fence used to hold only inside one scan's budget; this refill then sold the very same
        shares the next morning to pre-fund the day (9,662 → 4,308 XEON in a week at -6% drawdown).

        `park_hold` (Rain, 2026-11-23) suspends the PARK leg only — after a crash tranche has fired, cash
        raised from the park stays cash until the drawdown has been under the line for
        cc.park_hold_days_after_crash days running (cmp.park_hold_after_crash). The un-park leg is unaffected.

        `reserve_room` (crash only) is the released-but-unspent crash reserve: it joins the runway so the
        first European scan after a tranche fires raises it from the park, in daylight, for the US
        session that follows. 2026-11-20: the tranche fired after Xetra closed, nothing was raised, and
        every US buy died unfunded.

        Idle cash above the runway is parked for yield; a runway that has drained below it is refilled
        out of the park. Cash committed to in-flight buys (resting orders + suggestion cards) is never
        parked out from under them, which would open a margin loan.

        Un-parking here — not only just-in-time in the executor — is what makes non-European sessions
        tradeable at all: the park's venue (Xetra) is shut while Tokyo/HK/Sydney trade, so a JIT sale
        during those sessions can never fill. Both legs are no-ops when the park venue is closed.

        `deposit_runway` is the un-deployed remainder of recent deposits (see _deposit_runway) — the
        only cash deliberately kept OUT of the park, because selling park shares inside
        park_reserve_days costs more in spread than they have accrued. It decays to 0 as that money is
        spent or ages, after which the book runs ~fully parked and each day's buying is funded by a
        JIT sale. `crash_active` suspends the park leg entirely (dry powder stays cash).

        `spent_this_scan` is retained for the log line only; it is already inside the in-flight total.
        Best-effort, gated on cash_yield_enabled + not-readonly."""
        cc = self.cfg.compounder
        if not getattr(self.cfg, "cash_yield_enabled", False) or getattr(self.cfg, "readonly", False):
            return
        try:
            # In-flight buys must be composed EXACTLY as the budget gate composes them (resting IBKR
            # orders + queued/approved/executing suggestion cards). Reading only _open_buy_map here was
            # blind to suggestion cards, so in suggestion_mode this parked the very cash an approved buy
            # was about to draw — the loan this function's docstring promises to avoid — and, now that
            # the same figure drives the un-park, it would under-restore the runway. Same lesson as the
            # park-symbol exclusion: every path feeding one gate has to agree.
            open_buy_now = sum(self._open_buy_map().values()) \
                + sum(self._pending_buy_suggestion_map().values())
            # Keep a cash RUNWAY un-parked so routine daily buys fund from cash (via _unpark_yield's
            # cash-first path) rather than selling the ETF each time. By the time the runway drains and
            # the ETF must be sold, its NAV has accrued past the buy-side spread, so the sale isn't at a
            # loss. Runway = park_reserve_days × the day's deploy budget, floored by the NLV buffer.
            # The runway is the un-deployed remainder of RECENT DEPOSITS (see _deposit_runway), not a
            # standing multiple of the day's budget. Parking cash and selling it again inside
            # park_reserve_days realises a loss (spread > accrual), so freshly deposited money — the
            # money about to be spent — stays in cash until it is deployed or ages past the spread.
            # Once it does, nothing is held back and the book runs ~fully parked, each day's buying
            # funded by a JIT sale of shares long past their spread.
            # The NLV buffer remains the FLOOR (cc.cash_buffer_pct, 3% — an operational cushion for FX
            # settlement and foreign legs, deliberately configured; set it to 0 to park to the bone).
            # PLUS one day's working capital, always. That money is spent within a day, so parking it
            # would sell it back well inside the loss window — and, decisively, the day starts in ASIA
            # while the park venue is shut, so it cannot be raised just-in-time. Keeping it liquid IS
            # the "sell one day's budget of XEON per day" behaviour: the un-park leg replenishes it on
            # a European scan, funding the Asian session that follows ~9 hours later.
            # ADDITIVE, as the paragraph above says: the buffer is the floor the budget gate subtracts
            # (deployable_cash = cash - buffer), so a runway equal to the buffer leaves deployable_cash at
            # zero exactly when the park is shut and cannot be sold. One day's pace (or the deposit
            # remainder, whichever is larger) sits ON TOP of it, plus any released crash reserve.
            # `staging` (2026-11-30): the next tranche's money, kept liquid for a US- or Asia-hours
            # crash. Additive like the buffer — the budget gate never counts it (protected_liquid).
            _reserve = (nlv * cc.cash_buffer_pct
                        + max(0.0, deposit_runway, day_budget)
                        + max(0.0, reserve_room)
                        + max(0.0, staging))
            _park_min = getattr(cc, "cash_park_min", 5000.0)

            # Both legs key off the BASE-CURRENCY CASH LINE, never TotalCashValue. The park ETF is
            # bought and sold in EUR, and a foreign buy's IDEALPRO conversion sells EUR — so EUR is the
            # only balance that matters here. Reading the base-converted total instead let the parker
            # see "excess" that lived in the USD/GBP lines and buy XEON with EUR on margin.
            base_ccy = (getattr(self.cfg, "base_currency", "EUR") or "EUR").upper()
            base_cash = _ccy_cash(self.ib, base_ccy)
            if base_cash is None:
                return                     # cash line unreadable — never park or un-park on a guess
            # `spent_this_scan` is NOT added: every buy it counts was just written as a suggestion card
            # (suggestion_mode) or placed as a resting order (direct mode), so it is already inside
            # open_buy_now. Adding it again inflated `target` by up to a full day's deployment, which the
            # new un-park leg would have answered by selling park shares to raise cash nothing needed.
            target = _reserve + open_buy_now

            excess = base_cash - target
            if excess >= _park_min:
                # CRASH EXCEPTION (Rain): never park into a crash. Cash freed by the drawdown tranches
                # is dry powder for the dip — locking it into the ETF (and then needing to sell it
                # back, possibly inside the loss window) works against the whole point. Un-parking
                # stays available below. Mirrors manage_fx_treasury, which likewise suspends in a crash.
                if crash_active:
                    log.info("compounder_park_skipped_crash", excess=round(excess))
                    return
                if park_hold:
                    log.info("compounder_park_skipped_hold_after_crash", excess=round(excess))
                    return
                # Don't buy back what we just sold. An un-park inside the cool-down means cash was
                # deliberately raised moments ago; parking it now is the round trip this pair keeps
                # producing. Let the next scan decide, by which point the cash has either been spent
                # or is genuinely surplus.
                if _recently_unparked(getattr(self.cfg, "cash_yield_symbol", "") or ""):
                    log.info("compounder_park_skipped_cooldown",
                             symbol=self.cfg.cash_yield_symbol, excess=round(excess),
                             cooldown_min=_PARK_COOLDOWN_MINUTES)
                    return
                self._park_cash(amount=excess)
                return

            # Runway is SHORT — top it back up out of the park. Without this the pair is one-way: cash
            # only ever flows INTO the ETF, and the runway is rebuilt solely by JIT sales in the
            # executor. A JIT sale can't work outside Xetra hours, so once the runway drained the EUR
            # line sat near zero (~€3.5k) all night and every Asian buy died at the FX leg with Error
            # 201 — Tokyo/HK/Sydney all close before Xetra opens, so those sessions can never fund
            # themselves JIT. Restoring the runway during EU hours is what makes them fundable at all.
            # The `_park_min` deadband on both sides stops a park→un-park round-trip on small drifts.
            if excess > -_park_min or not _market_open(base_ccy):
                return
            short = -excess
            from src.portfolio import compounder as cmp
            _parked = parked if parked is not None else self._get_parked_value()
            allow = cmp.park_sellable(_parked, reserve_floor)
            restore = min(short, allow)
            if restore < _park_min:
                log.info("compounder_runway_restore_blocked_reserve", base_ccy=base_ccy,
                         short=round(short), parked=round(_parked), reserve_floor=round(reserve_floor),
                         sellable=round(allow),
                         note="the un-released crash reserve is ring-fenced — cash stays at the buffer "
                              "and the budget runs dry rather than spend the deeper legs' powder")
                return
            log.info("compounder_runway_restore", base_ccy=base_ccy, target=round(target),
                     cash=round(base_cash), short=round(short), restore=round(restore),
                     spent=round(spent_this_scan), day_budget=round(day_budget),
                     deposit_runway=round(deposit_runway), reserve_room=round(reserve_room),
                     reserve_floor=round(reserve_floor),
                     note="pre-funds the next Asian session — Xetra is shut when Tokyo opens")
            _unpark_yield(self.ib, self.cfg, base_cash + restore, settle_ccy=base_ccy,
                          reserve_floor=reserve_floor)
        except Exception as e:
            log.warning("compounder_park_excess_error", error=str(e))

    def _cancel_stale_compounder_buys(self, watchlist_symbols: set) -> int:
        """Cancel still-resting compounder stock BUY orders so the scan re-prices them at the current
        market. Only watchlist symbols are touched (the cash-park ETF and any non-universe/manual
        orders are left alone); filled shares are holdings, not open orders, so they survive. Only
        working/unfilled BUY orders are cancelled — the scan then re-places the names that are still
        green & underweight at the current price (and simply doesn't re-place ones now above fair)."""
        cancelled = 0
        cancelled_syms: set[str] = set()
        try:
            _ensure_event_loop()
            park_sym = getattr(self.cfg, "cash_yield_symbol", None)
            # NOTE: read ib.trades() (ALL tracked orders), not ib.openTrades() — ib_insync treats
            # 'Inactive' as a done-state and HIDES it from openTrades(), so an order that IBKR parked
            # as Inactive (rejected/held at a foreign venue, e.g. a stuck BVME PendingSubmit) was
            # invisible to both this sweep AND the pending cache, and could never be cancelled (the
            # user can't cancel an API order from TWS either). And do NOT skip 'Inactive' — attempt to
            # cancel it (harmless if already dead). Truly-final states are still skipped.
            _TERMINAL = {"Filled", "Cancelled", "ApiCancelled", "PendingCancel"}
            with get_portfolio_lock():
                trades = list(self.ib.trades())
            for t in trades:
                c = getattr(t, "contract", None)
                o = getattr(t, "order", None)
                st = getattr(getattr(t, "orderStatus", None), "status", "") or ""
                if c is None or o is None:
                    continue
                sym = internal_symbol(c)          # internal name (two companies can share a ticker)
                if getattr(c, "secType", "") != "STK" \
                        or str(getattr(o, "action", "")).upper() != "BUY":
                    continue
                if sym not in watchlist_symbols or sym == park_sym or st in _TERMINAL:
                    continue
                try:
                    with get_portfolio_lock():
                        self.ib.cancelOrder(o)
                except Exception as ce:
                    # Cancelling an already-dead Inactive order can raise — log and keep sweeping
                    # the rest rather than aborting the whole pass on one stuck order.
                    log.warning("compounder_cancel_stale_buy_failed", symbol=sym,
                                order_id=getattr(o, "orderId", None), status=st, error=str(ce))
                    continue
                cancelled += 1
                cancelled_syms.add(sym)
                log.info("compounder_cancel_stale_buy", symbol=sym,
                         order_id=getattr(o, "orderId", None), status=st)
                # If the order we're re-pricing NEVER reached the exchange — still 'PendingSubmit'
                # (IBKR took it but never transmitted, e.g. missing venue rights/market-data) or
                # 'Inactive' (rejected/held) a full scan-cycle after placement — it can't fill at ANY
                # price. Mark the name venue-blocked so the deploy queue SKIPS it and routes the budget
                # to the next fillable buy, instead of churning ever-higher orders that never fill.
                # Auto-retries after the cooldown and on restart (in case the rights get approved).
                if st in ("PendingSubmit", "Inactive"):
                    _mark_permission_blocked(sym, hours=6.0)
                    log.warning("compounder_order_never_reached_exchange", symbol=sym, status=st,
                                note="venue rights/market-data likely missing — skipping, budget to next")
            if cancelled:
                with get_portfolio_lock():
                    self.ib.sleep(2)   # let the cancels settle before the scan reads open orders
        except Exception as e:
            log.warning("compounder_cancel_stale_buys_failed", error=str(e))
        # Cancelling the order orphans its suggestion: the card stays 'submitted' with no live order
        # (a portfolio-side ghost) until the EOD expires_at sweep. Expire it here so the dashboard's
        # pending count stays honest and the portfolio cleans its OWN ghosts (the options-account
        # reconciler must never touch portfolio suggestions — see jobs.py). The scan re-creates a fresh
        # suggestion below for any name still underweight, so this only clears the now-dead one.
        if cancelled_syms:
            try:
                from src.core.suggestions import TradeSuggestion
                with get_db() as db:
                    ghosts = db.query(TradeSuggestion).filter(
                        TradeSuggestion.source == "portfolio",
                        TradeSuggestion.action == "buy_stock",
                        TradeSuggestion.status == "submitted",
                        TradeSuggestion.symbol.in_(cancelled_syms),
                    ).all()
                    for g in ghosts:
                        g.status = "expired"
                        g.review_note = "Order cancelled by scan re-price"
                    if ghosts:
                        log.info("compounder_expired_orphan_suggestions", count=len(ghosts),
                                 symbols=sorted({g.symbol for g in ghosts}))
            except Exception as e:
                log.warning("compounder_expire_orphan_suggestions_failed", error=str(e))
        if cancelled:
            log.info("compounder_stale_buys_cancelled", count=cancelled)
        return cancelled

    def _expire_orphan_buy_suggestions(self, working_syms: set) -> int:
        """Expire 'submitted' portfolio buy_stock cards that no longer have a working IBKR order.

        Complements the _cancel_stale orphan-cleanup (which handles orders WE cancelled to re-price):
        this catches orders that died on their OWN — IBKR-rejected, went Inactive, or filled — which
        would otherwise leave the card 'submitted' (inflating the pending count) until the EOD
        expires_at sweep. `working_syms` = symbols with a live BUY order this scan (from the just-
        refreshed pending cache). A filled buy is normally already marked 'executed' by the fill sync,
        so it isn't 'submitted' here; expiring the card never cancels the IBKR order or moves budget
        (open_buy reflects live orders), so a rare timing mismatch is cosmetic and self-corrects."""
        from src.core.suggestions import TradeSuggestion
        n = 0
        try:
            with get_db() as db:
                rows = db.query(TradeSuggestion).filter(
                    TradeSuggestion.source == "portfolio",
                    TradeSuggestion.action == "buy_stock",
                    TradeSuggestion.status == "submitted",
                ).all()
                for s in rows:
                    if s.symbol not in working_syms:
                        s.status = "expired"
                        # Name the case that actually dominates. The old wording listed
                        # "filled/cancelled/rejected" and omitted the common one — a DAY limit that
                        # simply ran out the session unfilled — so a routine no-fill read as though
                        # something had gone wrong at the broker. (2026-09-22: the /suggestions badge
                        # also keyed off the word "cancelled" inside this very string; that now
                        # anchors on how the note starts, so this text is free to be accurate.)
                        s.review_note = "Order no longer live — unfilled at close, cancelled or rejected"
                        n += 1
                if n:
                    log.info("compounder_expired_dead_order_suggestions", count=n)
        except Exception as e:
            log.warning("compounder_expire_orphan_suggestions_failed", error=str(e))
        return n

    def _open_buy_map(self) -> dict[str, float]:
        """symbol → notional of currently-RESTING stock BUY orders at IBKR, in the account BASE currency.

        Holdings reflect only FILLED shares (sync truth), so resting DAY-limit rungs from an
        earlier scan/day are invisible to _get_holdings_map. Netting this into both the per-name
        underweight check and the daily-budget gate prevents (a) re-laddering a name that already
        has working orders and (b) deploying today's budget twice intraday. Reads the pending-order
        cache; caller should refresh it first so the snapshot is current.
        """
        from src.portfolio.connection import get_cached_portfolio_pending_orders
        from src.portfolio import fx as pfx
        rates = pfx.load_fx_rates()
        park = getattr(self.cfg, "cash_yield_symbol", None)
        out: dict[str, float] = {}
        for o in get_cached_portfolio_pending_orders() or []:
            try:
                if o.get("sec_type") != "STK" or o.get("action") != "BUY":
                    continue
                # A resting BUY of the cash-yield PARK ETF (XEON) is idle-cash parking, NOT compounder
                # deployment — mirror the fills-side exclusion (see the _fills_today query). Counting it
                # would inflate deployed_today / deployed_eff and zero the stock-buy budget: a single
                # ~€1.9M resting park order (or the leftover XEON target-bug order) starves real names.
                if park and o.get("symbol") == park:
                    continue
                rem = float(o.get("remaining") or 0)
                px = float(o.get("limit_price") or 0)
                if rem <= 0 or px <= 0:
                    continue
                ccy = (o.get("currency") or "").upper()
                # LSE/GBP orders quote in PENCE — convert to pounds first so the notional is in the
                # order's major LOCAL unit, then FX-normalise local→base so it matches holdings/targets
                # (all base-ccy). Without the pence step an AZN order counts ~100× its value (14222 × 33
                # ≈ 469k) and swamps the daily budget; without the FX step a foreign order is mis-scaled.
                px = qu.quote_to_major(px, ccy)       # every minor-unit venue, not GBP alone
                out[o["symbol"]] = out.get(o["symbol"], 0.0) + pfx.to_base(rem * px, ccy, rates)
            except Exception:
                continue
        return out

    def _pending_buy_suggestion_map(self) -> dict[str, float]:
        """symbol → notional ($) of portfolio buy_stock suggestions that are queued/approved/executing
        but NOT yet resting at IBKR. In suggestion_mode the compounder writes a buy card each scan and a
        separate 30s executor places it later; between those two moments no IBKR order exists, so the
        order is invisible to _open_buy_map — and a follow-up scan would re-create it and deploy the day's
        budget twice. Netting these in (alongside resting orders) closes that window so the budget gate,
        deployed_today, and the per-name underweight check all see in-flight intent. Empty in live-direct
        mode (no pending cards). Conservative: an order momentarily both 'executing' here AND already
        resting at IBKR is double-counted for ~2s, which only slightly slows deployment (the safe way)."""
        from src.core.suggestions import TradeSuggestion
        from src.portfolio import fx as pfx
        rates = pfx.load_fx_rates()
        park = getattr(self.cfg, "cash_yield_symbol", None)
        out: dict[str, float] = {}
        try:
            with get_db() as db:
                # symbol → currency for the universe, so a foreign suggestion's notional (stored in its
                # LOCAL currency: est_cost = shares × local price) is FX-normalised to base like holdings.
                ccy_map = {w.symbol: (w.currency or "USD")
                           for w in db.query(PortfolioWatchlist).all()}
                rows = db.query(TradeSuggestion).filter(
                    TradeSuggestion.source == "portfolio",
                    TradeSuggestion.action == "buy_stock",
                    TradeSuggestion.status.in_(("pending", "approved", "queued", "executing")),
                    # Parking the cash-yield ETF (XEON) is not compounder deployment — exclude it from the
                    # budget gate exactly like resting park orders and filled park buys (line ~789).
                    TradeSuggestion.symbol != (park or "__none__"),
                ).all()
                for s in rows:
                    notional = float(s.est_cost or 0.0)
                    if notional <= 0 and s.quantity and s.limit_price:
                        notional = float(s.quantity) * float(s.limit_price)
                    if notional > 0:
                        out[s.symbol] = out.get(s.symbol, 0.0) + pfx.to_base(
                            notional, ccy_map.get(s.symbol, "USD"), rates)
        except Exception as e:
            log.warning("compounder_pending_suggestion_map_failed", error=str(e))
        return out

    def _ibkr_position_shortfall_map(self) -> dict[str, float] | None:
        """symbol → notional (base ccy) by which IBKR's LIVE stock position EXCEEDS the holdings
        snapshot this scan reads as `cur`. None when IBKR cannot be read, so the caller can fall back.

        Ground truth, replacing any attempt to infer "did we already buy it" from card status. That
        inference has failed four times, each fix adding the one status the latest incident exposed —
        _open_buy_map (resting), _pending_buy_suggestion_map (pending/approved/queued/executing),
        _unsynced_executed_buy_map (executed), and a reverted attempt at 'submitted'. It cannot be
        made to work: _expire_orphan_buy_suggestions runs EARLIER in the same scan and rewrites a
        placed-and-filled card to 'expired', because it cannot tell "the order died" from "the order
        filled" — both look like a submitted card with no working order — so it destroys the last
        trace that money went out. NU 2026-09-30 proved it: that expiry fired at 20:05:46, the exact
        second of the second scan, and NU was bought twice for one gap (USD 223,650 into a ~112k
        hole, two days' DCA budget in 17 minutes).

        Positions, not fills-plus-a-timestamp: holdings.updated_at is onupdate=utcnow, so the hourly
        price refresh bumps it without touching shares, which makes it useless as a "has the share
        count caught up" cutoff. A position difference needs no timestamp, is immune to BOTH lags
        (fill→transaction and transaction→holdings), and self-zeroes the moment the sync lands. It
        also follows the standing rule that IBKR is source-of-truth for positions, the same way
        sell_stock already clamps to ib.positions.

        Can only ever ADD, never subtract: if IBKR is at or below the DB the symbol is omitted, so a
        stale-high holdings row can never be used to unblock buying. Note the shortfall also reaches
        deployed_today through open_buy, so a fill already written to PortfolioTransaction but not yet
        to holdings is briefly charged twice against the day's pace — conservative, and it clears on
        the next sync."""
        from src.portfolio import fx as pfx
        from src.portfolio.models import PortfolioHolding
        park = getattr(self.cfg, "cash_yield_symbol", None)
        try:
            with get_portfolio_lock():
                positions = self.ib.positions() or []
            if not positions:
                return None                 # disconnected / nothing cached -> let the caller fall back
            rates = pfx.load_fx_rates()
            with get_db() as db:
                rows = db.query(PortfolioHolding).all()
                db_sh = {h.symbol: float(h.shares or 0.0) for h in rows}
                db_px = {h.symbol: float(h.current_price or 0.0) for h in rows}
            out: dict[str, float] = {}
            for p in positions:
                c = getattr(p, "contract", None)
                if c is None or getattr(c, "secType", "") != "STK":
                    continue
                # The SAME name sync.py keys PortfolioHolding by — internal_symbol(contract): the raw
                # broker ticker for every ordinary name, the aliased name where two companies share
                # a ticker. Anything else here would fail to match the row it is compared against.
                sym = internal_symbol(c)
                if not sym or sym == park:
                    continue
                extra = float(getattr(p, "position", 0.0) or 0.0) - db_sh.get(sym, 0.0)
                if extra <= 0:
                    continue                # DB level or ahead -> nothing unsynced to add
                # Price the extra shares off the stored mark (what `cur` itself is denominated in),
                # else IBKR's own average cost for the position.
                px = db_px.get(sym) or float(getattr(p, "avgCost", 0.0) or 0.0)
                if px <= 0:
                    continue
                out[sym] = out.get(sym, 0.0) + pfx.to_base(
                    extra * px, getattr(c, "currency", "USD") or "USD", rates)
            if out:
                log.info("compounder_ibkr_position_shortfall",
                         symbols=sorted(out), total=round(sum(out.values())),
                         note="IBKR holds more than the holdings snapshot — folded in so the gap "
                              "cannot be bought twice")
            return out
        except Exception as e:
            log.warning("compounder_ibkr_position_shortfall_failed", error=str(e))
            return None

    def _unsynced_executed_buy_map(self) -> dict[str, float]:
        """symbol → notional ($) of TODAY's compounder buy_stock suggestions that have EXECUTED
        (filled) but whose shares are not yet in the holdings snapshot `cur` reads.

        Holdings sync from LIVE IBKR positions (sync_ibkr_holdings) on a separate cadence from the
        scan. A buy that fills BETWEEN two scans — e.g. the two green late-session scans near the close —
        is invisible to every existing check: not in `held` (the position sync hasn't run since the
        fill), not in `_open_buy_map` (the order FILLED, so it is no longer a resting order), and not in
        `_pending_buy_suggestion_map` (that covers only pending/approved/queued/executing, never
        executed). So the follow-up scan re-buys the name — VRT 2026-08-26 was bought twice ~17min apart
        and overshot its target by ~$14k. Folding this in (alongside resting orders + pending cards)
        closes that window.

        Self-correcting, and safe against double-counting: an executed card is skipped once the holdings
        sync has incorporated its fill — detected by the symbol's holding.updated_at having advanced to
        at/after the card's fill timestamp (the same position sync that writes the shares stamps
        updated_at). So once the fill lands in `held`, this stops adding it — it can never inflate `cur`
        past the real position and wrongly BLOCK further buying. Empty in live-direct mode with no cards."""
        from src.core.suggestions import TradeSuggestion
        from src.portfolio.models import PortfolioHolding
        from src.portfolio import fx as pfx
        import datetime as _dt
        rates = pfx.load_fx_rates()
        park = getattr(self.cfg, "cash_yield_symbol", None)
        today = _dt.date.today().isoformat()
        out: dict[str, float] = {}
        try:
            with get_db() as db:
                ccy_map = {w.symbol: (w.currency or "USD")
                           for w in db.query(PortfolioWatchlist).all()}
                hold_upd = {h.symbol: h.updated_at for h in db.query(PortfolioHolding).all()}
                rows = db.query(TradeSuggestion).filter(
                    TradeSuggestion.source == "portfolio",
                    TradeSuggestion.action == "buy_stock",
                    TradeSuggestion.status == "executed",
                    TradeSuggestion.created_at >= today,
                    TradeSuggestion.symbol != (park or "__none__"),
                ).all()
                for s in rows:
                    # Skip once the holdings position-sync has picked this fill up (its updated_at is
                    # at/after the card's fill time). reviewed_at ≈ fill time; fall back to created_at.
                    stamp = s.reviewed_at or s.created_at
                    hu = hold_upd.get(s.symbol)
                    try:
                        # Skip ONLY when we can confirm the fill is already in `held` (holdings synced
                        # at/after it). hu is None = no holding row yet = brand-new position → NOT synced
                        # → fold. On a type anomaly, skip (fall back to today's behavior, never block a buy).
                        if hu is not None and stamp is not None and hu >= stamp:
                            continue
                    except TypeError:
                        continue
                    notional = float(s.est_cost or 0.0)
                    if notional <= 0 and s.quantity and s.limit_price:
                        notional = float(s.quantity) * float(s.limit_price)
                    if notional > 0:
                        out[s.symbol] = out.get(s.symbol, 0.0) + pfx.to_base(
                            notional, ccy_map.get(s.symbol, "USD"), rates)
        except Exception as e:
            log.warning("compounder_unsynced_executed_map_failed", error=str(e))
        return out

    def _compounder_burn_in_cap(self, cc, investable: float) -> float:
        """Active burn-in ceiling on TOTAL committed capital (0 = disabled / no cap).

        A manual `burn_in_max_deployed` > 0 always wins (explicit operator cap). Otherwise, when
        `burn_in_auto_arm` is set, the cap SELF-ARMS off authoritative deposit data: when cumulative
        deposits (PortfolioCapitalInjection, NOT NLV — which moves with the market) jump by at least
        `burn_in_trigger_deposit`, a large lump is landing → hold deployment to `burn_in_floor` and ramp
        the ceiling linearly to full (`investable`) over `burn_in_ramp_days`, then auto-disarm. So an
        $11M arriving ~$1M/day deploys at a controlled, self-scaling pace through the freshly-live
        funding paths, while the small pre-deposit account (no big deposit) is never throttled.

        State (PortfolioState): compounder_burn_in_deposits_seen (last cumulative total — baselined on
        the first scan so PRE-EXISTING deposits never arm) and compounder_burn_in_armed_date.
        """
        manual = getattr(cc, "burn_in_max_deployed", 0.0) or 0.0
        if manual > 0:
            return manual
        if not getattr(cc, "burn_in_auto_arm", False):
            return 0.0

        import datetime as _dt
        from sqlalchemy import func as _func
        from src.portfolio.models import PortfolioCapitalInjection
        try:
            with get_db() as _db:
                total_dep = float(_db.query(
                    _func.coalesce(_func.sum(PortfolioCapitalInjection.amount_usd), 0.0)
                ).scalar() or 0.0)
        except Exception as e:
            log.warning("compounder_burn_in_deposit_read_failed", error=str(e))
            return 0.0

        seen_str = self._get_state_value("compounder_burn_in_deposits_seen")
        armed_str = self._get_state_value("compounder_burn_in_armed_date")
        # First ever scan: baseline the seen-total so deposits already in the account don't arm a burn-in.
        if seen_str is None:
            self._store_state("compounder_burn_in_deposits_seen", str(round(total_dep, 2)))
            return 0.0
        seen = float(seen_str or 0.0)
        trigger = getattr(cc, "burn_in_trigger_deposit", 500000.0)
        if total_dep - seen >= trigger:
            # A large new deposit landed — re-baseline, and arm the burn-in if not already armed (an
            # already-running ramp keeps its original clock so successive daily deposits don't reset it).
            self._store_state("compounder_burn_in_deposits_seen", str(round(total_dep, 2)))
            if not armed_str:
                armed_str = _dt.date.today().isoformat()
                self._store_state("compounder_burn_in_armed_date", armed_str)
                log.info("compounder_burn_in_armed", new_deposit=round(total_dep - seen),
                         total_deposits=round(total_dep), floor=getattr(cc, "burn_in_floor", 250000.0),
                         ramp_days=getattr(cc, "burn_in_ramp_days", 21))

        if not armed_str:
            return 0.0
        floor = getattr(cc, "burn_in_floor", 250000.0)
        ramp_days = max(1, int(getattr(cc, "burn_in_ramp_days", 21)))
        try:
            days = (_dt.date.today() - _dt.date.fromisoformat(armed_str)).days
        except Exception:
            days = 0
        if days >= ramp_days:
            # Window elapsed — the live paths have run for the full burn-in; disarm so the cap lifts.
            # Zero the published cap too: it is a DISPLAY key (the dashboard budget card clamps by it),
            # and leaving the last ramp value behind reads as a still-binding ceiling forever.
            self._store_state("compounder_burn_in_armed_date", "")
            self._store_state("compounder_burn_in_cap", "0")
            self._store_state("compounder_burn_in_day", "")
            log.info("compounder_burn_in_complete", days=days, ramp_days=ramp_days)
            return 0.0
        from src.portfolio import compounder as _cmp
        cap = _cmp.burn_in_ceiling(days, ramp_days, floor, investable)
        self._store_state("compounder_burn_in_cap", str(round(cap)))
        self._store_state("compounder_burn_in_day", f"{days}/{ramp_days}")
        return cap

    def _get_tier_values(self) -> dict[str, float]:
        """Get total value per tier."""
        with get_db() as db:
            holdings = db.query(PortfolioHolding).filter(
                PortfolioHolding.shares > 0
            ).all()
            tier_vals: dict[str, float] = {"dividend": 0, "breakthrough": 0, "growth": 0}
            for h in holdings:
                val = h.market_value or h.total_invested or 0
                tier = getattr(h, 'tier', 'growth') or 'growth'
                tier_vals[tier] = tier_vals.get(tier, 0) + val
            return tier_vals

    def _get_sector_counts(self) -> dict[str, int]:
        """Get count of holdings per sector."""
        with get_db() as db:
            holdings = db.query(PortfolioHolding).filter(
                PortfolioHolding.shares > 0
            ).all()
            counts: dict[str, int] = {}
            for h in holdings:
                sector = getattr(h, 'sector', '') or ''
                if sector:
                    counts[sector] = counts.get(sector, 0) + 1
            return counts

    def _get_tier_criteria(self, tier: str) -> tuple[float, float]:
        """Return (min_discount_pct, rsi_oversold) for the given tier."""
        if tier == "dividend":
            return self.cfg.dividend_min_discount_pct, self.cfg.dividend_rsi_oversold
        elif tier == "breakthrough":
            return self.cfg.breakthrough_min_discount_pct, self.cfg.breakthrough_rsi_oversold
        else:  # growth
            return self.cfg.min_discount_pct, self.cfg.rsi_oversold

    # ── Entry method decision ────────────────────────────────
    def _choose_entry_method(self, stock: PortfolioWatchlist, analysis: StockAnalysis) -> str:
        """
        Decide: buy directly or sell a put at target price?

        Rules:
        - If put-entry is disabled → always direct buy
        - Composite score > 75 (very strong signal) → direct buy
        - Deep discount (>15% below SMA) → direct buy (rare opportunity)
        - RSI < 20 → direct buy (extreme oversold, grab it)
        - Volume surge + trend healthy → direct buy (capitulation in uptrend)
        - Otherwise → sell put at target strike (get paid to wait)
        """
        if not self.cfg.put_entry.enabled:
            return "direct_buy"

        # Very strong composite signal → buy now
        # Threshold 75 chosen post-rebalance: under the new 30/70 raw/quality
        # blend, composite=75 requires raw_score>=15, ensuring direct-buy
        # candidates always have at least some price-side entry signal,
        # not just high quality at exact-SMA pricing. Below 75 → CSP path.
        if analysis.composite_score > 75:
            log.info("portfolio_direct_buy_strong_signal", symbol=stock.symbol,
                     score=round(analysis.composite_score, 1))
            return "direct_buy"

        # Deep discount or extreme oversold → buy now, don't wait
        if analysis.discount_pct and analysis.discount_pct > 15:
            log.info("portfolio_direct_buy_deep_discount", symbol=stock.symbol,
                     discount=round(analysis.discount_pct, 1))
            return "direct_buy"

        if analysis.rsi_14 and analysis.rsi_14 < 20:
            log.info("portfolio_direct_buy_extreme_oversold", symbol=stock.symbol,
                     rsi=round(analysis.rsi_14, 1))
            return "direct_buy"

        # Capitulation in an uptrend → high conviction entry
        if analysis.volume_surge and analysis.trend_healthy:
            log.info("portfolio_direct_buy_capitulation", symbol=stock.symbol)
            return "direct_buy"

        # Otherwise → sell put at target price (get paid to wait)
        return "put_entry"

    # ── Put-entry execution ──────────────────────────────────
    def _execute_put_entry(self, stock: PortfolioWatchlist, analysis: StockAnalysis,
                           rank: int = 0, rank_score: float = 0.0,
                           funding_source: str = "cash",
                           rationale: str | None = None,
                           target_discount_override: float | None = None) -> bool:
        """
        Sell a cash-secured put at the target buy price.
        Strike = current price * (1 - target_discount_pct/100)
        """
        _ensure_event_loop()

        if not analysis.current_price or analysis.current_price <= 0:
            return False

        try:
            # Calculate target strike (compounder can pass a deeper discount for
            # extended names via target_discount_override)
            target_discount = (
                target_discount_override if target_discount_override is not None
                else self.cfg.put_entry.target_discount_pct
            ) / 100
            target_strike = analysis.current_price * (1 - target_discount)

            # Find available option chain
            contract = broker_stock(stock.symbol, stock.exchange, stock.currency)
            with get_portfolio_lock():
                self.ib.qualifyContracts(contract)

                chains = self.ib.reqSecDefOptParams(
                    broker_symbol(stock.symbol), '', 'STK', contract.conId
                )
            if not chains:
                log.debug("portfolio_no_option_chains", symbol=stock.symbol)
                return False

            # Find SMART exchange chain
            smart_chains = [c for c in chains if c.exchange == 'SMART']
            chain = smart_chains[0] if smart_chains else chains[0]

            # Find best expiration in our DTE range
            today = datetime.now().date()
            best_exp = None
            for exp_str in sorted(chain.expirations):
                from datetime import datetime as dt
                exp_date = dt.strptime(exp_str, "%Y%m%d").date()
                dte = (exp_date - today).days
                if self.cfg.put_entry.min_dte <= dte <= self.cfg.put_entry.max_dte:
                    best_exp = exp_str
                    break  # take earliest in range

            if not best_exp:
                log.debug("portfolio_no_expiry_in_range", symbol=stock.symbol)
                return False

            # Find closest strike to our target
            available_strikes = sorted(chain.strikes)
            best_strike = min(available_strikes, key=lambda s: abs(s - target_strike))

            # Only use strikes below current price (OTM puts)
            if best_strike >= analysis.current_price:
                otm_strikes = [s for s in available_strikes if s < analysis.current_price]
                if not otm_strikes:
                    return False
                best_strike = min(otm_strikes, key=lambda s: abs(s - target_strike))

            # Create and qualify the option contract
            opt = Option(stock.symbol, best_exp, best_strike, 'P',
                         chain.exchange, currency=stock.currency)
            with get_portfolio_lock():
                qualified = self.ib.qualifyContracts(opt)
            if not qualified or opt.conId <= 0:
                return False

            # Live bid only — no BS. Snapshot quote for the option we are about to sell.
            # Market-data type is set on THIS (portfolio) connection. It used to call the options
            # side's _ensure_market_data_type(), which set it on the OPTIONS gateway — the wrong
            # connection for a quote requested here.
            with get_portfolio_lock():
                try:
                    self.ib.reqMarketDataType(4)   # 4 = delayed frozen (most permissive)
                except Exception:
                    pass
                ticker = self.ib.reqMktData(opt, "", True, False)
                self.ib.sleep(2)
                self.ib.cancelMktData(opt)
            real_bid = ticker.bid
            if not real_bid or real_bid <= 0 or real_bid == float("inf") or real_bid == -1.0:
                log.info("portfolio_no_live_bid_skipping", symbol=stock.symbol,
                         strike=best_strike, expiry=best_exp)
                return False
            sell_price = round(real_bid, 2)
            if sell_price < 0.05:
                return False

            # Suggestion mode — create approval request
            if self.cfg.suggestion_mode:
                from src.core.suggestions import create_suggestion
                effective_cost = best_strike - sell_price
                create_suggestion(
                    symbol=stock.symbol,
                    action="sell_put",
                    quantity=self.cfg.put_entry.max_contracts,
                    limit_price=round(sell_price, 2),
                    order_type="LMT",
                    strike=best_strike,
                    expiry=best_exp,
                    right="P",
                    source="portfolio",
                    tier=stock.tier,
                    signal=f"put_entry_{analysis.signal_type}",
                    rationale=rationale or (
                        f"Rank #{rank} (score {rank_score:.0f}). "
                        f"Sell CSP to enter {stock.symbol} at effective ${effective_cost:.2f}. "
                        f"Strike ${best_strike}, premium ${sell_price:.2f}, "
                        f"expiry {best_exp}. "
                        f"Stock {analysis.discount_pct:.1f}% below SMA, RSI {analysis.rsi_14:.0f}"
                    ),
                    current_price=analysis.current_price,
                    sma_200=analysis.sma_200,
                    rsi_14=analysis.rsi_14,
                    est_cost=round(best_strike * self.cfg.put_entry.max_contracts * 100, 2),
                    rank=rank,
                    rank_score=rank_score,
                    funding_source=funding_source,
                )
                log.info("portfolio_put_suggestion_created",
                         symbol=stock.symbol,
                         strike=best_strike,
                         expiry=best_exp,
                         premium=round(sell_price, 2))
                return True

            # Live mode — place the order
            contracts = self.cfg.put_entry.max_contracts
            order = LimitOrder('SELL', contracts, round(sell_price, 2))
            order.tif = 'GTC'  # Good till cancelled — we want this to fill
            order.outsideRth = True  # allow extended hours fills
            with get_portfolio_lock():
                trade = self.ib.placeOrder(opt, order)
                self.ib.sleep(2)

            # Refresh dashboard cache so new order appears immediately
            try:
                from src.portfolio.connection import refresh_portfolio_pending_orders_cache
                refresh_portfolio_pending_orders_cache()
            except Exception:
                pass

            # Record in database
            effective_cost = best_strike - sell_price
            with get_db() as db:
                entry = PortfolioPutEntry(
                    symbol=stock.symbol,
                    tier=stock.tier,
                    exchange=stock.exchange,
                    currency=stock.currency,
                    strike=best_strike,
                    expiry=best_exp,
                    contracts=contracts,
                    premium=round(sell_price, 2),
                    total_premium=round(sell_price * contracts * 100, 2),
                    status="open",
                    effective_cost=round(effective_cost, 2),
                )
                db.add(entry)

                # Update watchlist
                wl = db.query(PortfolioWatchlist).filter(
                    PortfolioWatchlist.symbol == stock.symbol
                ).first()
                if wl:
                    wl.has_open_put = True
                    wl.put_strike = best_strike
                    wl.put_expiry = best_exp
                    wl.target_buy_price = effective_cost

            self._record_transaction(
                symbol=stock.symbol,
                action="sell_put",
                shares=0,
                price=sell_price,
                amount=round(sell_price * contracts * 100, 2),
                currency=stock.currency,
                signal=f"put_entry_{stock.tier}",
                strike=best_strike,
                expiry=best_exp,
                premium_collected=round(sell_price * contracts * 100, 2),
                tier=stock.tier,
                notes=f"Target entry at ${effective_cost:.2f} (strike ${best_strike} - premium ${sell_price:.2f})",
            )

            log.info("portfolio_put_entry_placed",
                     symbol=stock.symbol,
                     tier=stock.tier,
                     strike=best_strike,
                     expiry=best_exp,
                     premium=round(sell_price, 2),
                     effective_cost=round(effective_cost, 2))

            return True

        except Exception as e:
            log.error("portfolio_put_entry_error", symbol=stock.symbol, error=str(e))
            return False

    # ── Check put-entry status ───────────────────────────────
    def _check_put_entries(self):
        """Check open put-entries for assignment or expiry."""
        _ensure_event_loop()

        with get_db() as db:
            open_puts = db.query(PortfolioPutEntry).filter(
                PortfolioPutEntry.status == "open"
            ).all()

        if not open_puts:
            return

        today = datetime.now().date()

        for entry in open_puts:
            try:
                from datetime import datetime as dt
                exp_date = dt.strptime(entry.expiry, "%Y%m%d").date()

                if today > exp_date:
                    # Expired — check if assigned by looking at portfolio positions
                    with get_portfolio_lock():
                        positions = self.ib.positions()
                    assigned = any(
                        internal_symbol(p.contract) == entry.symbol and
                        p.position > 0 and
                        isinstance(p.contract, Stock)
                        for p in positions
                    )

                    if assigned:
                        self._handle_put_assignment(entry)
                    else:
                        self._handle_put_expiry(entry)

            except Exception as e:
                log.warning("portfolio_put_check_error",
                            symbol=entry.symbol, error=str(e))

    def _handle_put_assignment(self, entry: PortfolioPutEntry):
        """Put was assigned — record the stock acquisition."""
        shares = entry.contracts * 100
        effective_cost = entry.strike - entry.premium

        with get_db() as db:
            pe = db.query(PortfolioPutEntry).filter(
                PortfolioPutEntry.id == entry.id
            ).first()
            # Idempotency guard (mirrors wheel d9550e6): if this put-entry was
            # already processed as an assignment — a concurrent _check_put_entries
            # run or a retry — skip. Re-running double-adds holding shares (self-
            # heals via the IBKR holdings sync) AND appends a duplicate
            # put_assigned transaction (append-only, does NOT self-heal). This is
            # a reporting guard only; no order logic lives in this method.
            if pe and pe.status == "assigned":
                log.info("portfolio_put_assignment_already_processed",
                         symbol=entry.symbol, entry_id=entry.id,
                         note="skipping duplicate holding + transaction")
                return
            if pe:
                pe.status = "assigned"
                pe.assigned_shares = shares
                pe.effective_cost = effective_cost
                pe.closed_at = datetime.utcnow()

            # Create/update holding
            h = db.query(PortfolioHolding).filter(
                PortfolioHolding.symbol == entry.symbol
            ).first()

            if h:
                total_cost = h.avg_cost * h.shares + effective_cost * shares
                h.shares += shares
                h.avg_cost = total_cost / h.shares if h.shares > 0 else 0
                h.total_invested += effective_cost * shares
                h.last_bought = datetime.utcnow()
            else:
                h = PortfolioHolding(
                    symbol=entry.symbol,
                    tier=entry.tier,
                    exchange=entry.exchange,
                    currency=entry.currency,
                    shares=shares,
                    avg_cost=effective_cost,
                    total_invested=effective_cost * shares,
                    entry_method="put_entry",
                    target_price=entry.strike,
                    first_bought=datetime.utcnow(),
                    last_bought=datetime.utcnow(),
                )
                db.add(h)

            # Clear watchlist put flag
            wl = db.query(PortfolioWatchlist).filter(
                PortfolioWatchlist.symbol == entry.symbol
            ).first()
            if wl:
                wl.has_open_put = False

        # Dedup the assignment transaction on its natural key — an assignment for
        # a given contract is a one-time event. Together with the status guard
        # above this covers re-entry, retries, and sequential double-calls (the
        # IBM/IONQ duplicate-row class). Reporting guard only.
        with get_db() as db:
            dup_tx = db.query(PortfolioTransaction).filter(
                PortfolioTransaction.symbol == entry.symbol,
                PortfolioTransaction.action == "put_assigned",
                PortfolioTransaction.strike == entry.strike,
                PortfolioTransaction.expiry == entry.expiry,
            ).first()
        if dup_tx:
            log.info("portfolio_put_assigned_tx_deduped",
                     symbol=entry.symbol, strike=entry.strike, expiry=entry.expiry)
        else:
            self._record_transaction(
                symbol=entry.symbol,
                action="put_assigned",
                shares=shares,
                price=effective_cost,
                amount=round(effective_cost * shares, 2),
                currency=entry.currency,
                strike=entry.strike,
                expiry=entry.expiry,
                premium_collected=entry.total_premium,
                tier=entry.tier,
                notes=f"Put assigned at ${entry.strike}, effective cost ${effective_cost:.2f}",
            )

        log.info("portfolio_put_assigned",
                 symbol=entry.symbol,
                 shares=shares,
                 strike=entry.strike,
                 effective_cost=round(effective_cost, 2))

    def _handle_put_expiry(self, entry: PortfolioPutEntry):
        """Put expired worthless — collect premium, optionally re-sell."""
        with get_db() as db:
            pe = db.query(PortfolioPutEntry).filter(
                PortfolioPutEntry.id == entry.id
            ).first()
            if pe:
                pe.status = "expired"
                pe.closed_at = datetime.utcnow()

            wl = db.query(PortfolioWatchlist).filter(
                PortfolioWatchlist.symbol == entry.symbol
            ).first()
            if wl:
                wl.has_open_put = False

        self._record_transaction(
            symbol=entry.symbol,
            action="put_expired",
            shares=0,
            price=0,
            amount=0,
            currency=entry.currency,
            strike=entry.strike,
            expiry=entry.expiry,
            premium_collected=entry.total_premium,
            tier=entry.tier,
            notes=f"Put expired worthless, kept ${entry.total_premium:.2f} premium",
        )

        log.info("portfolio_put_expired",
                 symbol=entry.symbol,
                 strike=entry.strike,
                 premium_kept=entry.total_premium)

        # Auto re-sell if enabled (will happen on next scan cycle)
        if self.cfg.put_entry.auto_resell:
            log.info("portfolio_put_will_resell", symbol=entry.symbol)

    # ── Buy amount calculation ───────────────────────────────
    def _check_total_exposure(self, net_liq: float) -> bool:
        """
        Check if total portfolio exposure is within cap.
        Cap = min(NLV × total_exposure_pct, total_exposure_max_usd).
        Returns True if more deployment is allowed, False if cap reached.
        Skipped on small accounts where cap would be below min_single_buy_eur.
        """
        cap = min(net_liq * self.cfg.total_exposure_pct, self.cfg.total_exposure_max_usd)
        if cap < self.cfg.min_single_buy_eur:
            return True  # small account — skip check
        try:
            from src.core.database import get_db
            from src.portfolio.models import PortfolioHolding, PortfolioPutEntry
            with get_db() as db:
                holdings = db.query(PortfolioHolding).filter(
                    PortfolioHolding.shares > 0
                ).all()
                total = sum(h.market_value or 0 for h in holdings)
                open_puts = db.query(PortfolioPutEntry).filter(
                    PortfolioPutEntry.status == "open"
                ).all()
                total += sum((p.strike * p.contracts * 100) for p in open_puts)
            if total >= cap:
                log.info("portfolio_total_exposure_cap",
                         total=round(total, 0), cap=round(cap, 0),
                         nlv=round(net_liq, 0))
                return False
        except Exception as e:
            log.warning("portfolio_exposure_check_failed", error=str(e))
        return True

    def _get_daily_deployed(self) -> float:
        """
        Sum of capital deployed today — stock buys + put collateral, in the account BASE
        currency. Both `amount` and `strike` are stored in each row's LOCAL currency, so a
        raw SUM mixes currencies and mis-measures the cap against a base-ccy daily_cap
        (see src.portfolio.fx / _fills_today).
        """
        try:
            from src.core.database import get_db
            from src.portfolio.models import PortfolioTransaction, PortfolioPutEntry
            from src.portfolio import fx as pfx
            from datetime import date, datetime
            today_start = datetime.combine(date.today(), datetime.min.time())
            rates = pfx.load_fx_rates()
            with get_db() as db:
                txns = db.query(PortfolioTransaction).filter(
                    PortfolioTransaction.action == "buy",
                    PortfolioTransaction.created_at >= today_start,
                    # Exclude the cash-yield ETF — a cash-reserve park isn't deployment (see _fills_today).
                    PortfolioTransaction.symbol != (self.cfg.cash_yield_symbol or "__none__"),
                ).all()
                stock_deployed = pfx.sum_base(
                    ((t.currency, t.amount or 0) for t in txns), rates
                )
                puts = db.query(PortfolioPutEntry).filter(
                    PortfolioPutEntry.status == "open",
                    PortfolioPutEntry.opened_at >= today_start,
                ).all()
                put_collateral = pfx.sum_base(
                    ((p.currency, p.strike * p.contracts * 100) for p in puts), rates
                )
            return stock_deployed + put_collateral
        except Exception as e:
            log.warning("portfolio_daily_deployed_check_failed", error=str(e))
            return 0.0

    def _calculate_buy_amount(
        self,
        analysis: StockAnalysis,
        net_liq: float | None,
        deployable: float,
    ) -> float:
        """Calculate how much to buy, respecting tier allocation and limits.

        Returns an amount in the account BASE currency — the caller compares it against
        min_single_buy_eur and decrements a base-ccy `deployable`.
        """
        from src.portfolio import fx as pfx
        max_buy = min(self.cfg.max_single_buy_eur, deployable)

        # Check portfolio concentration limit
        if net_liq and net_liq > 0:
            current_value = self._get_holding_value(analysis.symbol)
            max_for_stock = (net_liq * self.cfg.max_portfolio_pct) - current_value
            max_buy = min(max_buy, max(0, max_for_stock))

        # Scale by signal strength (30-100% of max)
        strength_factor = 0.3 + (analysis.signal_strength / 100) * 0.7
        buy_amount = max_buy * strength_factor

        # Per-share cost in the account BASE currency. `current_price` is in the instrument's
        # LOCAL currency (CAD for a TSX name) while buy_amount is base — dividing a base brick
        # by a LOCAL price under-sizes every foreign name by its FX rate (the AZN bug). Same
        # LOCAL→BASE conversion as the compounder ladder in _execute_compounder_buy; the rate
        # is 1.0 for base-ccy names, so US/EUR sizing is unchanged.
        price_base = (analysis.current_price or 0) * pfx.rate_to_base(analysis.currency or "USD")

        # Round to whole shares
        if price_base > 0:
            buy_amount = int(buy_amount / price_base) * price_base

        # Deep discount or extreme oversold → full allocation
        if analysis.discount_pct and analysis.discount_pct > 15:
            buy_amount = min(self.cfg.max_single_buy_eur, deployable)
            if price_base > 0:
                buy_amount = int(buy_amount / price_base) * price_base

        if analysis.rsi_14 and analysis.rsi_14 < 20:
            buy_amount = min(self.cfg.max_single_buy_eur, deployable)
            if price_base > 0:
                buy_amount = int(buy_amount / price_base) * price_base

        return round(buy_amount, 2)

    # ── Direct buy execution ─────────────────────────────────
    def _execute_buy(
        self,
        stock: PortfolioWatchlist,
        analysis: StockAnalysis,
        buy_amount: float,
        funding_source: str = "cash",
        rank: int = 0,
        rank_score: float = 0.0,
        rationale: str | None = None,
    ) -> bool:
        """Place a limit buy order or create a suggestion if in suggestion_mode.

        `buy_amount` is in the account BASE currency (see _calculate_buy_amount).
        """
        from src.portfolio import fx as pfx
        _ensure_event_loop()

        if not analysis.current_price or analysis.current_price <= 0:
            return False

        try:
            # Size off the BASE per-share cost (price × LOCAL→BASE rate) — a base amount ÷ a
            # LOCAL price under-buys a foreign name by its FX rate. The order itself still
            # prices in LOCAL currency, which is what IBKR expects.
            price_base = analysis.current_price * pfx.rate_to_base(analysis.currency or "USD")
            if price_base <= 0:
                return False
            shares = int(buy_amount / price_base)
            if shares <= 0:
                return False

            limit_price = round(analysis.current_price * 0.998, 2)

            # Build rationale with ranking info
            margin_note = ""
            if "margin" in funding_source:
                margin_note = f" [MARGIN: {funding_source}]"

            # Suggestion mode — create approval request instead of placing order
            if self.cfg.suggestion_mode:
                from src.core.suggestions import create_suggestion
                create_suggestion(
                    symbol=stock.symbol,
                    action="buy_stock",
                    quantity=shares,
                    limit_price=limit_price,
                    order_type="LMT",
                    source="portfolio",
                    tier=stock.tier,
                    signal=analysis.signal_type,
                    rationale=rationale or (
                        f"Rank #{rank} (score {rank_score:.0f}). "
                        f"{analysis.signal_type}: price ${analysis.current_price:.2f} "
                        f"vs SMA ${analysis.sma_200:.2f} "
                        f"({analysis.discount_pct:.1f}% discount), "
                        f"RSI {analysis.rsi_14:.0f}"
                        f"{margin_note}"
                    ),
                    current_price=analysis.current_price,
                    sma_200=analysis.sma_200,
                    rsi_14=analysis.rsi_14,
                    est_cost=round(shares * limit_price, 2),
                    rank=rank,
                    rank_score=rank_score,
                    funding_source=funding_source,
                )
                log.info("portfolio_suggestion_created",
                         symbol=stock.symbol,
                         action="buy_stock",
                         shares=shares,
                         price=limit_price,
                         signal=analysis.signal_type)
                return True

            # Live mode — place actual order
            contract = broker_stock(stock.symbol, stock.exchange, stock.currency)
            with get_portfolio_lock():
                self.ib.qualifyContracts(contract)

            # limit_price is in MAJOR units (the analyzer normalised the quote at ingest); a
            # minor-unit venue must be ordered in the unit IBKR quotes — same reversal as the
            # suggestion executor below. See src.core.quote_units.
            order = LimitOrder("BUY", shares, round(qu.major_to_quote(limit_price, stock.currency), 2))
            order.tif = "DAY"
            order.outsideRth = _outside_rth_ok(stock.currency)

            with get_portfolio_lock():
                trade = self.ib.placeOrder(contract, order)
                self.ib.sleep(2)

            # Refresh dashboard cache so new order appears immediately
            try:
                from src.portfolio.connection import refresh_portfolio_pending_orders_cache
                refresh_portfolio_pending_orders_cache()
            except Exception:
                pass

            log.info("portfolio_buy_placed",
                     symbol=stock.symbol,
                     tier=stock.tier,
                     shares=shares,
                     price=limit_price,
                     amount=round(shares * limit_price, 2),
                     signal=analysis.signal_type)

            self._record_transaction(
                symbol=stock.symbol,
                action="buy",
                shares=shares,
                price=limit_price,
                amount=round(shares * limit_price, 2),
                currency=stock.currency,
                signal=analysis.signal_type,
                sma_200=analysis.sma_200,
                rsi=analysis.rsi_14,
                discount_pct=analysis.discount_pct,
                tier=stock.tier,
            )

            self._update_holding(stock, shares, limit_price)
            return True

        except Exception as e:
            log.error("portfolio_buy_error", symbol=stock.symbol, error=str(e))
            return False

    # ── Compounder direct buy: conviction-scaled DAY limit ladder ──────────
    def _execute_compounder_buy(
        self,
        stock: PortfolioWatchlist,
        analysis: StockAnalysis,
        core_amount: float,
        urgency: float,
        is_leader: bool,
        cash_room: float,
        rank: int = 0,
        rank_score: float = 0.0,
        rationale: str | None = None,
        min_buy: float | None = None,
    ) -> tuple[float, float]:
        """Place a conviction-scaled DAY limit ladder (live) or one core-rung suggestion card
        (suggestion mode). Returns (core_placed_notional, total_placed_notional).

        Unlike the legacy _execute_buy, this does NOT optimistically touch holdings or record a
        buy transaction — resting DAY limits may not fill, so sync_ibkr_holdings() is the single
        source of truth for fills (run_compounder_scan nets resting orders via _open_buy_map so a
        working name isn't re-laddered). `cash_room` caps total resting notional placed this call
        to keep the account out of unintended margin; the core rung has priority over dip rungs.
        """
        _ensure_event_loop()
        px = analysis.current_price
        if not px or px <= 0 or core_amount <= 0:
            return (0.0, 0.0)
        # Price the limit off a LIVE bar when the venue is open (see _fresh_bar_price); the daily
        # bar the analyzer carries can be an hour or more old — and on an outside-RTH aggregate,
        # a thin off-exchange print. The card then also shows the price the limit was built on.
        if _market_open(stock.currency):
            try:
                from src.portfolio.symbols import broker_stock
                _c = broker_stock(stock.symbol, stock.exchange or "SMART", stock.currency or "USD")
                with get_portfolio_lock():
                    _q = self.ib.qualifyContracts(_c)
                if _q:
                    if (stock.exchange or "SMART") not in _NON_SMART_EXCHANGES:
                        _c.exchange = "SMART"
                    fresh = _fresh_bar_price(self.ib, _c, stock.currency)
                    if fresh:
                        live, age = fresh
                        if live > 0 and abs(live / px - 1.0) >= 0.001:
                            log.info("compounder_price_refreshed", symbol=stock.symbol,
                                     bar_price=round(px, 4), live_price=round(live, 4),
                                     drift_pct=round((live / px - 1.0) * 100, 2), age_s=round(age))
                            px = live
                            analysis.current_price = live
            except Exception as e:
                log.warning("compounder_price_refresh_failed", symbol=stock.symbol, error=str(e))

        from src.portfolio import compounder as cmp
        from src.portfolio import fx as pfx
        cc = self.cfg.compounder
        # core_amount (the caller's brick) and the floors/cash_room are all in the account BASE currency,
        # but `px` and the ladder rung prices are in the instrument's LOCAL currency (£ for an LSE name).
        # Convert each rung price to base for share-sizing — a base brick ÷ a LOCAL price over-buys a
        # foreign name by its FX rate (the AZN bug). `rate` is LOCAL→BASE (1.0 for base/USD-on-USD).
        ccy = stock.currency or "USD"
        # FAIL CLOSED on an unpriceable currency. rate_to_base falls back to 1.0 when IBKR has not
        # reported an ExchangeRate for `ccy` (it only reports currencies the account already holds),
        # and 1.0 turns the share-count division below into nonsense: 2026-07-28 an ITC order sized
        # ₹287.28/share as if it were €287.28 — 196 shares (~€600) booked as €56,307 of deployment.
        # resolve_fx_rate falls back to a live IBKR FX-pair snapshot, so a first-ever buy in a new
        # currency is NOT deadlocked (gating on the account cache alone would block HKD/AUD/ZAR
        # forever: no buy → no holding → no reported rate → no buy). None means IBKR does not deal
        # the pair at all (INR) — skip the name rather than size it on a guess.
        _base_ccy = (getattr(cc, "base_currency", None)
                     or getattr(self.cfg, "base_currency", "EUR") or "EUR")
        rate = resolve_fx_rate(self.ib, ccy, _base_ccy)
        if not rate or rate <= 0:
            log.warning("portfolio_buy_skipped_no_fx_rate", symbol=stock.symbol, ccy=ccy,
                        note="no IBKR rate (cache or pair) — refusing to size at 1.0")
            return (0.0, 0.0)
        # NLV-scaled core-rung floor (the caller's brick already cleared it); fall back to the
        # configured cap if not threaded through, so the method is safe to call standalone.
        core_floor = min_buy if min_buy is not None else cc.min_single_buy
        plan = cmp.ladder_plan(px, urgency, is_leader, cc,
                               sma200=analysis.sma_200, high_52w=analysis.high_52w,
                               delayed_quote=ccy.upper() not in _REALTIME_QUOTE_CCY)
        if not plan:
            return (0.0, 0.0)

        # Resolve rungs to (local price, shares); core sized from core_amount, dips as frac of it.
        # Share count uses the BASE per-share cost (price × rate); the order itself prices in LOCAL.
        rungs: list[tuple[float, int]] = []
        for i, (price, frac) in enumerate(plan):
            if price <= 0:
                continue
            # Snap onto the venue's coarse band BEFORE sizing, so the suggestion card carries the
            # price that will actually be sent. The card used to show the raw ladder price while the
            # executor sent a snapped one — 6920 displayed 34863.45 against an order of 34850.0 —
            # which read as "still placing decimals" long after the orders were legal. Band table
            # only here (no IBKR round trip in the scan loop); the executor still applies the
            # authoritative market-rule tick, which can only round the same way or finer.
            price = _round_to_tick(price, _venue_band_tick(ccy, price) or None, "BUY")
            if (getattr(stock, "exchange", "") or "").upper() == "SGX":
                _clamped, _band = _sgx_range_clamp(price, px)
                if _clamped is None:
                    log.info("compounder_rung_sgx_range_skipped", symbol=stock.symbol, rung=i,
                             price=price, reference=px, ticks_below=_SGX_TICKS_BELOW_REFERENCE)
                    continue
                if _band == "clamped":
                    log.info("compounder_rung_sgx_range_clamped", symbol=stock.symbol, rung=i,
                             raw_price=price, price=_clamped, reference=px,
                             ticks=_SGX_TICKS_ABOVE_REFERENCE)
                    price = _clamped
            shares = int((core_amount * frac) / (price * rate))
            notional_base = shares * price * rate
            # Core rung must clear the NLV-scaled min order; dip rungs just need to be non-trivial.
            floor = core_floor if i == 0 else 1000.0
            if i == 0 and core_amount >= floor:
                # The REQUEST clears the floor, so the only shortfall left is int() truncation —
                # never a reason to strand a name. Allow the filled notional to come up short by
                # less than one share.
                # This is what silently killed every gap-closing order: the caller sizes one EXACTLY
                # at this floor (it passes min_buy=_eff_floor, which IS the whole remaining gap once
                # that gap is under min_buy), and shares = int(gap / per_share) then always buys
                # strictly less than `gap`, so `notional_base < floor` was true every single time.
                # The 2026-07-30 escape hatch meant to un-strand those names had therefore never once
                # fired — 20 names / EUR 629k of target frozen at ~80%, LLY and ALAB among them, each
                # ratcheting in as soon as its residual gap fell below min_buy.
                # Gating on core_amount >= floor keeps genuine dust rejected: a request BELOW the
                # floor gets no tolerance, so a high-priced name can't sneak a sub-floor order
                # through on the back of one large share.
                floor = max(0.0, floor - price * rate)
            if shares <= 0 or notional_base < floor:
                continue
            rungs.append((price, shares))
        if not rungs or rungs[0][1] <= 0:
            # Loud on purpose: the caller drops this name with no other trace — no order, no
            # suggestion, no `spent`, nothing in `bought`. A name that led the buy queue and then
            # bought nothing must never again be invisible (that is what hid the bug above).
            log.warning("compounder_buy_no_rungs", symbol=stock.symbol, ccy=ccy,
                        core_amount=round(core_amount), core_floor=round(core_floor),
                        price=px, rate=round(rate, 6),
                        per_share_base=round(px * rate, 4) if px and rate else None)
            return (0.0, 0.0)

        core_price, core_shares = rungs[0]

        # Suggestion mode — one card at the core-rung price (no dip cards; keep the queue clean).
        if self.cfg.suggestion_mode:
            from src.core.suggestions import create_suggestion
            create_suggestion(
                symbol=stock.symbol, action="buy_stock", quantity=core_shares,
                limit_price=core_price, order_type="LMT", source="portfolio",
                tier=stock.tier, signal=analysis.signal_type,
                rationale=rationale, current_price=px,
                sma_200=analysis.sma_200, rsi_14=analysis.rsi_14,
                est_cost=round(core_shares * core_price, 2),
                rank=rank, rank_score=rank_score, funding_source="cash",
            )
            log.info("compounder_suggestion_created", symbol=stock.symbol,
                     shares=core_shares, price=core_price, urgency=round(urgency, 2),
                     leader=is_leader, signal=analysis.signal_type)
            # Card est_cost is the actual LOCAL order cost; the RETURN must be base-ccy so the caller's
            # `spent`/budget/cash_room accounting (all base) nets a foreign order at its true base value.
            est_base = round(core_shares * core_price * rate, 2)
            return (est_base, est_base)

        # Live mode — place each rung as a DAY limit, core first, bounded by cash_room.
        # A broker error on one symbol must not abort the whole scan — return whatever filled.
        core_placed = 0.0
        total_placed = 0.0
        try:
            contract = broker_stock(stock.symbol, stock.exchange, stock.currency)
            with get_portfolio_lock():
                self.ib.qualifyContracts(contract)

            # Un-park the park-ETF (XEON) reserve, then fund the FX leg, then GATE on the authoritative
            # funding path for this currency: the FX conversion for a foreign buy, or the XEON unpark for a
            # same-currency buy. If that path could not be funded, SKIP this name rather than silently
            # open a margin loan (fail-closed). The 4-hourly scan re-creates the buy when cash is ready.
            # Funding is settled in the instrument's LOCAL currency (the FX leg converts base→local to
            # buy the foreign stock; the XEON unpark frees the park ETF's EUR), so size the ask in LOCAL.
            total_notional = sum(price * shares for price, shares in rungs)
            base_ccy = getattr(self.cfg, "base_currency", "EUR") or "EUR"
            unpark_ok = _unpark_yield(self.ib, self.cfg, total_notional, settle_ccy=ccy)
            fx_ok = _ensure_currency_funding(self.ib, ccy, base_ccy, total_notional, cfg=self.cfg)
            funded = fx_ok if ccy.upper() != base_ccy.upper() else unpark_ok
            if not funded:
                log.warning("compounder_buy_unfunded_skip", symbol=stock.symbol,
                            ccy=ccy, notional=round(total_notional))
                return (0.0, 0.0)

            # `cash_room` and the returned notionals are base-ccy (the caller's budget/spent are base),
            # while the order prices in LOCAL — convert each rung's spend to base for the gate/return.
            # Tick grid for this venue — an unsnapped foreign price hangs in PendingSubmit forever.
            room = cash_room
            for i, (price, shares) in enumerate(rungs):
                notional_base = shares * price * rate
                if notional_base > room:
                    continue                      # can't afford this rung — skip (core has priority)
                # Per-rung: the band tick depends on the rung's own price, so it cannot be hoisted.
                price = _round_to_tick(
                    price, _effective_tick(self.ib, contract, price, currency=ccy), "BUY")
                order = LimitOrder("BUY", shares, price)
                order.tif = "DAY"
                order.outsideRth = _outside_rth_ok(stock.currency)
                with get_portfolio_lock():
                    self.ib.placeOrder(contract, order)
                    self.ib.sleep(1)
                room -= notional_base
                total_placed += notional_base
                if i == 0:
                    core_placed = notional_base
                log.info("compounder_rung_placed", symbol=stock.symbol, rung=i,
                         shares=shares, price=price, notional_base=round(notional_base),
                         ccy=ccy, leader=is_leader)
        except Exception as e:
            log.error("compounder_buy_error", symbol=stock.symbol, error=str(e),
                      placed=round(total_placed))
            return (core_placed, total_placed)

        if total_placed <= 0:
            return (0.0, 0.0)

        # Refresh dashboard cache so the new working orders appear immediately.
        try:
            from src.portfolio.connection import refresh_portfolio_pending_orders_cache
            refresh_portfolio_pending_orders_cache()
        except Exception:
            pass

        log.info("compounder_ladder_placed", symbol=stock.symbol, tier=stock.tier,
                 rungs=len(rungs), core=round(core_placed), total=round(total_placed),
                 urgency=round(urgency, 2), leader=is_leader, signal=analysis.signal_type)
        return (core_placed, total_placed)

    # ── Cash management ──────────────────────────────────────
    def _park_cash(self, amount: float | None = None):
        """Park excess cash in treasury ETF for yield. With `amount` set (compounder path), park exactly
        that much; otherwise (classic path) park all available cash above the 5% reserve."""
        if not self.cfg.cash_yield_enabled:
            return
        # Stop re-firing a park order the venue keeps rejecting (e.g. a US ETF an EU account can't trade
        # — Error 201/PRIIPs/KID). Set on the first rejection below; auto-clears after the cooldown / on
        # restart so a config change to a tradeable ETF gets a fresh attempt.
        if _is_permission_blocked(self.cfg.cash_yield_symbol):
            return
        # Same venue rule as the un-park: the ETF trades on one exchange. A park BUY placed while it's
        # shut rests overnight instead of filling — and a resting BUY counts against deployed_today,
        # which is how a €1.9M overnight parking order once zeroed the 00:00-04:00 deploy budget.
        if not _market_open(self.cfg.cash_yield_currency):
            return
        _ensure_event_loop()
        try:
            if amount is not None:
                parkable = amount
                if parkable < 1000:
                    return
            else:
                available = self._get_available_cash()
                if not available or available < 1000:
                    return
                net_liq = self._get_net_liquidation() or available
                reserve = net_liq * self.cfg.cash_reserve_pct
                parkable = available - reserve
                if parkable < 1000:
                    return

            contract = Stock(
                self.cfg.cash_yield_symbol,
                self.cfg.cash_yield_exchange,
                self.cfg.cash_yield_currency,
            )
            park_exch = self.cfg.cash_yield_exchange or "IBIS"
            with get_portfolio_lock():
                self.ib.qualifyContracts(contract)
                # Price on SMART (unchanged — this data request has always worked there), but keep the
                # ORDER on the configured native venue. Placing the buy on SMART let IBKR pick a
                # different book than _unpark_yield's sell: 2026-07-28 sold 755 XEON on GETTEX2 and
                # bought 56 back on IBIS2 the same day, paying both spreads on a round trip that
                # should never have crossed venues. See the matching note in _unpark_yield.
                contract.exchange = "SMART"
                bars = self.ib.reqHistoricalData(
                    contract, endDateTime="",
                    durationStr="2 D", barSizeSetting="1 day",
                    whatToShow="TRADES", useRTH=False,
                    formatDate=1, timeout=8,
                )
                contract.exchange = park_exch          # one book for both legs of the park round trip

            price = float(bars[-1].close) if bars else None
            if not price or price <= 0:
                return

            shares = int(parkable / price)
            if shares <= 0:
                return

            _bid = price * 1.001
            _tick = _effective_tick(self.ib, contract, _bid,
                                    currency=self.cfg.cash_yield_currency)
            # Cent grid, same reason as the un-park sell: raw minTick 0.0001 vs market rule 0.005
            # put the price off-grid and IBKR never accepted the order (Error 110, 2026-10-30).
            order = LimitOrder("BUY", shares, _round_to_tick(_bid, max(_tick or 0.0, 0.01), "BUY"))
            order.tif = "DAY"
            order.outsideRth = _outside_rth_ok(self.cfg.cash_yield_currency)
            with get_portfolio_lock():
                trade = self.ib.placeOrder(contract, order)
                self.ib.sleep(1)

            # Refresh dashboard cache so new order appears immediately
            try:
                from src.portfolio.connection import refresh_portfolio_pending_orders_cache
                refresh_portfolio_pending_orders_cache()
            except Exception:
                pass

            # Only report parked on a real outcome — a rejection (e.g. EU PRIIPs/KID 201) flips the order
            # PendingSubmit→Inactive→Cancelled within ~200ms, well inside the sleep above. On rejection,
            # venue-block the symbol so the scan stops re-placing the doomed order every cycle and the
            # cash simply stays liquid; don't log it as "parked" (that was the misleading-success bug).
            status = ""
            try:
                status = getattr(getattr(trade, "orderStatus", None), "status", "") or ""
            except Exception:
                pass
            if status in ("Cancelled", "Inactive", "ApiCancelled"):
                if _order_blocked_by_permission(trade):
                    # Hard venue/permission rejection (e.g. a US ETF on an EU account — Error 201 /
                    # PRIIPs / no-KID): venue-block so the scan stops re-placing the doomed order.
                    _mark_permission_blocked(self.cfg.cash_yield_symbol, hours=24.0)
                    log.warning("portfolio_cash_park_rejected", symbol=self.cfg.cash_yield_symbol,
                                status=status, note="venue-blocked; cash stays liquid (ETF not tradeable here)")
                else:
                    # Transient cancel (e.g. the ETF's market is closed right now, no route) — do NOT
                    # block; just don't claim it parked. It retries on the next scan when the venue opens.
                    log.warning("portfolio_cash_park_unfilled", symbol=self.cfg.cash_yield_symbol,
                                status=status, note="not filled (market closed / transient) — retry next scan")
                return
            log.info("portfolio_cash_parked", symbol=self.cfg.cash_yield_symbol,
                     shares=shares, amount=round(shares * price, 2), status=status)
        except Exception as e:
            log.warning("portfolio_park_cash_error", error=str(e))

    def _reinvest_dividends(self, deployable: float):
        """Dividends increase available balance, deployed in next buy cycle."""
        pass

    # ── Account queries ──────────────────────────────────────
    def _get_available_cash(self) -> float | None:
        try:
            _ensure_event_loop()
            with get_portfolio_lock():
                values = self.ib.accountValues()
            for item in values:
                if item.tag == "AvailableFunds" and item.currency in ("EUR", "BASE"):
                    return float(item.value)
            for item in values:
                if item.tag == "TotalCashValue":
                    return float(item.value)
            return None
        except Exception as e:
            log.warning("portfolio_cash_query_error", error=str(e))
            return None

    def _get_settled_cash(self) -> float | None:
        """Genuine settled cash in base currency (TotalCashValue) — can be NEGATIVE on a margin loan.
        The cash-first deployable base uses this, NOT AvailableFunds (which already includes margin
        buying power and silently levered the compounder in calm markets)."""
        try:
            _ensure_event_loop()
            with get_portfolio_lock():
                values = self.ib.accountValues()
            for item in values:
                if item.tag == "TotalCashValue" and item.currency in ("EUR", "BASE"):
                    return float(item.value)
            for item in values:
                if item.tag == "TotalCashValue":
                    return float(item.value)
            return None
        except Exception as e:
            log.warning("portfolio_settled_cash_query_error", error=str(e))
            return None

    def _get_net_liquidation(self) -> float | None:
        try:
            _ensure_event_loop()
            with get_portfolio_lock():
                values = self.ib.accountValues()
            for item in values:
                if item.tag == "NetLiquidation":
                    return float(item.value)
            return None
        except Exception:
            return None

    def _get_maintenance_margin(self) -> float | None:
        """Get current maintenance margin requirement from IBKR."""
        try:
            _ensure_event_loop()
            with get_portfolio_lock():
                values = self.ib.accountValues()
            for item in values:
                if item.tag == "MaintMarginReq" and item.currency in ("EUR", "BASE"):
                    return float(item.value)
            for item in values:
                if item.tag == "MaintMarginReq":
                    return float(item.value)
            return None
        except Exception:
            return None

    def _get_holding_value(self, symbol: str) -> float:
        """Holding market value in the account BASE currency (compared against base NLV caps)."""
        from src.portfolio import fx as pfx
        with get_db() as db:
            h = db.query(PortfolioHolding).filter(
                PortfolioHolding.symbol == symbol
            ).first()
            return pfx.to_base(h.market_value or h.total_invested or 0, h.currency) if h else 0

    # ── Database helpers ─────────────────────────────────────
    def _ensure_permanent_members(self) -> list[str]:
        """Every configured permanent member (PortfolioConfig.permanent_members) has a watchlist row
        flagged durability_pick=True and not pending removal. Missing rows are inserted as plain
        growth rows with zero scores — the ranker's median floor sizes them, so the zero fundamentals
        never matter. A row without a price is priced HERE, venue open or not (IBKR history gives the
        last close off-hours): the scan loop only prices names whose venue is open, and /watchlist hides
        unpriced rows, so a member inserted on a Monday morning in Europe would otherwise be invisible
        and unranked until the US opened. Idempotent; one query when nothing is missing. Returns the
        symbols inserted."""
        from src.portfolio.permanent import permanent_rationale
        from src.portfolio.symbols import canonical_symbol
        members = list(getattr(self.cfg, "permanent_members", None) or [])
        if not members:
            return []
        inserted: list[str] = []
        unpriced: list[tuple[str, str, str]] = []      # (symbol, exchange, currency) with no price yet
        try:
            with get_db() as db:
                rows = {w.symbol: w for w in db.query(PortfolioWatchlist).all()}
                for m in members:
                    sym = canonical_symbol(str(getattr(m, "symbol", "") or "").strip())
                    if not sym:
                        continue
                    w = rows.get(sym)
                    if w is None:
                        exch = getattr(m, "exchange", None) or "SMART"
                        ccy = getattr(m, "currency", None) or "USD"
                        db.add(PortfolioWatchlist(
                            symbol=sym, name=(getattr(m, "name", "") or sym),
                            exchange=exch, currency=ccy,
                            sector="Permanent", tier="growth", category="growth",
                            rationale=permanent_rationale(m), durability_pick=True,
                            growth_score=0.0, valuation_score=0.0, quality_score=0.0,
                            forward_growth_score=0.0, fundamentals_complete=False,
                            screened_at=datetime.utcnow(), first_seen_at=datetime.utcnow()))
                        inserted.append(sym)
                        unpriced.append((sym, exch, ccy))
                        log.info("compounder_permanent_member_added", symbol=sym,
                                 rationale=permanent_rationale(m))
                        continue
                    if not ((w.current_price or 0) > 0):
                        unpriced.append((sym, w.exchange or "SMART", w.currency or "USD"))
                    changed = False
                    if not getattr(w, "durability_pick", False):
                        w.durability_pick = True; changed = True
                    if getattr(w, "pending_removal", False):
                        w.pending_removal = False; w.pending_removal_reason = None; changed = True
                    if (w.tier or "growth") != "growth":
                        w.tier = "growth"; w.category = "growth"; changed = True
                    if not (w.rationale or "").startswith("Permanent member"):
                        w.rationale = permanent_rationale(m); changed = True
                    if changed:
                        log.info("compounder_permanent_member_repinned", symbol=sym)
                db.commit()
        except Exception as e:
            log.warning("compounder_permanent_members_failed", error=str(e))
        # Seed a price for rows that have none (fresh insert, or a stub that sat unpriced over a
        # weekend). Off-hours this is the last close — enough to rank, size and show the row; the
        # scan loop re-prices it live once the venue opens. Failure is not fatal: the scan loop
        # prices it when the venue opens, exactly as before.
        for sym, exch, ccy in unpriced:
            try:
                a = self.analyzer.analyze_stock(sym, exch, ccy, tier="growth")
                if a and a.current_price and a.current_price > 0:
                    # _update_watchlist_metrics reads only .symbol off the row object.
                    self._update_watchlist_metrics(SimpleNamespace(symbol=sym), a)
                    log.info("compounder_permanent_member_priced", symbol=sym,
                             price=round(float(a.current_price), 2))
                else:
                    log.warning("compounder_permanent_member_unpriced", symbol=sym)
            except Exception as e:
                log.warning("compounder_permanent_member_price_failed", symbol=sym, error=str(e))
        return inserted

    def _get_watchlist(self) -> list[PortfolioWatchlist]:
        with get_db() as db:
            all_stocks = db.query(PortfolioWatchlist).all()
            # CRITICAL: never let the cash-yield PARK ETF (XEON) into the ranked/buyable universe. It
            # can land in portfolio_watchlist because the holdings-sync auto-adds every held position
            # (the parked reserve IS a holding) as an 'existing_holding' growth name. If ranked, its
            # smooth money-market uptrend reads as a permanently-"green" underweight target (its park
            # holdings are excluded from _get_holdings_map), so the deploy loop buys it as a STOCK and
            # monopolises the daily budget — starving the real names. Park logic uses cfg.cash_yield_symbol
            # directly and does NOT need a watchlist row, so filtering here is always safe.
            park = getattr(self.cfg, "cash_yield_symbol", None)
            all_stocks = [s for s in all_stocks if s.symbol != park]
            # Sort: non-SMART exchanges first (European/Asian available now),
            # then SMART (US) — so we get prices for available markets quickly
            non_us = [s for s in all_stocks if s.exchange != "SMART"]
            us = [s for s in all_stocks if s.exchange == "SMART"]
            return non_us + us

    def _update_watchlist_metrics(self, stock: PortfolioWatchlist, analysis: StockAnalysis):
        with get_db() as db:
            entry = db.query(PortfolioWatchlist).filter(
                PortfolioWatchlist.symbol == stock.symbol
            ).first()
            if entry:
                entry.current_price = analysis.current_price
                entry.sma_200 = analysis.sma_200
                entry.discount_pct = analysis.discount_pct
                entry.rsi_14 = analysis.rsi_14
                entry.high_52w = analysis.high_52w
                entry.momentum_12_1 = getattr(analysis, "momentum_12_1", None)
                entry.buy_signal = analysis.buy_signal
                entry.signal_type = analysis.signal_type if analysis.buy_signal else None
                entry.raw_score = round(analysis.composite_score, 1)
                entry.updated_at = datetime.utcnow()
                entry.last_metrics_success = datetime.utcnow()
                entry.metrics_stale = False

                if analysis.composite_score > 0:
                    log.info("portfolio_score_saved",
                             symbol=stock.symbol,
                             score=round(analysis.composite_score, 1),
                             signal=analysis.buy_signal,
                             discount=round(analysis.discount_pct, 1) if analysis.discount_pct else None)

    def update_watchlist_metrics(self):
        """
        Update SMA, RSI, discount for ALL watchlist stocks.
        Runs independently from run_scan() so metrics are always fresh,
        even when margin gate blocks buying.
        """
        _ensure_event_loop()
        with get_db() as db:
            watchlist = db.query(PortfolioWatchlist).all()

        if not watchlist:
            return

        updated = 0
        failed = 0
        failed_exchanges: dict[str, int] = {}
        skipped_exchanges: set[str] = set()

        for stock in watchlist:
            if stock.exchange in skipped_exchanges:
                failed += 1
                continue

            try:
                analysis = self.analyzer.analyze_stock(
                    stock.symbol, stock.exchange, stock.currency,
                    tier=stock.tier,
                )
                if analysis:
                    self._update_watchlist_metrics(stock, analysis)
                    updated += 1
                    failed_exchanges[stock.exchange] = 0
                else:
                    failed += 1
                    failed_exchanges[stock.exchange] = failed_exchanges.get(stock.exchange, 0) + 1
            except HistoryFarmDead as e:
                # Nothing further will price until the farm answers again; stop crawling and let
                # the other portfolio jobs have the lock. The metrics already saved stand.
                log.error("portfolio_metrics_aborted_history_farm_dead", updated=updated,
                          failed=failed, error=str(e))
                break
            except Exception as e:
                failed += 1
                failed_exchanges[stock.exchange] = failed_exchanges.get(stock.exchange, 0) + 1
                log.warning("portfolio_metrics_error", symbol=stock.symbol, error=str(e))

            if failed_exchanges.get(stock.exchange, 0) >= 3:
                skipped_exchanges.add(stock.exchange)
                log.warning("portfolio_metrics_exchange_skipped",
                            exchange=stock.exchange, consecutive_failures=3)

        # If many failed due to timeouts, recalc scores from existing DB data
        if failed > updated and updated == 0:
            self.recalc_scores_from_db()

        # Mark stocks stale when last_metrics_success is older than 24h.
        # Stocks whose analyze just succeeded already had metrics_stale=False set
        # by _update_watchlist_metrics; this pass catches stocks that failed or
        # were skipped and are past the staleness threshold.
        from datetime import timedelta
        stale_cutoff = datetime.utcnow() - timedelta(hours=24)
        stale_count = 0
        with get_db() as db:
            entries = db.query(PortfolioWatchlist).all()
            for e in entries:
                if e.last_metrics_success is None or e.last_metrics_success < stale_cutoff:
                    if not e.metrics_stale:
                        e.metrics_stale = True
                        stale_count += 1

        log.info("portfolio_metrics_updated",
                 updated=updated, failed=failed, total=len(watchlist),
                 newly_stale=stale_count)

    def _compute_compound_quality(self) -> None:
        """
        Compute compound quality score for all watchlist stocks.
        Each tier uses a tier-appropriate raw quality metric, then normalizes
        within-tier to 1-100 based on actual score distance (best=100, worst=1).
        Stored as compound_quality_pct in portfolio_watchlist.

        Tier formulas:
          growth / breakthrough: raw = 0.40*growth + 0.25*valuation + 0.35*quality
            (matches screener's portfolio_score formula exactly, so compound
            ranks stocks on the same basis the screener selected them on)
          dividend: raw = dividend_total_return_score
            (the screener's dividend-specific ranking metric)

        Called by recalc_scores_from_db() before the 80/20 composite blend.
        """
        with get_db() as db:
            all_stocks = db.query(PortfolioWatchlist).all()

            # Group by tier
            by_tier: dict[str, list] = {}
            for s in all_stocks:
                by_tier.setdefault(s.tier, []).append(s)

            for tier, stocks in by_tier.items():
                # Compute tier-specific raw score per stock
                raw: dict[str, float] = {}
                for s in stocks:
                    if tier == "dividend":
                        # Dividend tier ranks on dividend_total_return_score only
                        raw[s.symbol] = s.dividend_total_return_score or 0.0
                    else:
                        # Growth and breakthrough use portfolio_score formula
                        g = s.growth_score or 0.0
                        v = s.valuation_score or 0.0
                        q = s.quality_score or 0.0
                        raw[s.symbol] = g * 0.40 + v * 0.25 + q * 0.35

                if not raw:
                    continue

                min_raw = min(raw.values())
                max_raw = max(raw.values())
                spread = max_raw - min_raw

                for s in stocks:
                    if spread > 0:
                        # Normalize: best=100, worst=1, proportional to actual distance
                        pct = ((raw[s.symbol] - min_raw) / spread) * 99 + 1
                    else:
                        # All stocks identical score — give everyone 50
                        pct = 50.0

                    entry = db.query(PortfolioWatchlist).filter(
                        PortfolioWatchlist.symbol == s.symbol
                    ).first()
                    if entry:
                        entry.compound_quality_pct = round(pct, 1)

            db.commit()
        log.info("compound_quality_computed")

    def recalc_scores_from_db(self):
        """
        Recalculate composite scores using metrics already in the database.
        No IBKR connection needed — uses stored SMA, RSI, discount values.
        Useful when metrics were fetched but scores weren't saved yet.
        """
        from src.portfolio.analyzer import TIER_PARAMS

        # Compute compound quality scores first — needed for 70/30 blending
        self._compute_compound_quality()

        with get_db() as db:
            watchlist = db.query(PortfolioWatchlist).all()

        if not watchlist:
            return

        recalced = 0
        for stock in watchlist:
            if stock.discount_pct is None or stock.rsi_14 is None:
                continue

            params = TIER_PARAMS.get(stock.tier, TIER_PARAMS["growth"])
            score = 0.0
            triggered = False

            # SMA discount signal (0-40 points)
            min_disc = params["min_discount_pct"]
            if stock.discount_pct >= min_disc:
                triggered = True
                score += min(40, (stock.discount_pct / min_disc) * 20)

            # RSI oversold signal (0-30 points)
            rsi_threshold = params["rsi_oversold"]
            if stock.rsi_14 <= rsi_threshold:
                triggered = True
                score += min(30, ((rsi_threshold - stock.rsi_14) / rsi_threshold) * 30 + 15)

            if not triggered:
                score = 0.0

            # Apply structural risk penalty
            # Use raw SQL to avoid ORM column caching issues
            risk_penalty = 0.0
            try:
                from sqlalchemy import text
                from src.core.database import get_engine
                with get_engine().connect() as conn:
                    row = conn.execute(text(
                        "SELECT risk_total_penalty FROM portfolio_watchlist WHERE symbol = :sym"
                    ), {"sym": stock.symbol}).fetchone()
                    if row and row[0]:
                        risk_penalty = float(row[0])
            except Exception:
                pass

            raw_score = score  # save before penalty
            if risk_penalty > 0 and score > 0:
                original = score
                score = max(0, score - risk_penalty)
                if score == 0:
                    log.info("portfolio_risk_penalty_blocked_recalc",
                             symbol=stock.symbol,
                             original_score=round(original, 1),
                             penalty=risk_penalty)

            with get_db() as db:
                entry = db.query(PortfolioWatchlist).filter(
                    PortfolioWatchlist.symbol == stock.symbol
                ).first()
                if entry:
                    entry.raw_score = round(raw_score, 1)
                    # 30/70 blend: raw signal (30%) + compound quality (70%).
                    # Buffett-style: quality screened upstream, fair price
                    # is the dominant factor, panic adds urgency.
                    quality_pct = entry.compound_quality_pct or 50.0
                    blended = (score * 0.30) + (quality_pct * 0.70)
                    entry.composite_score = round(blended, 1)
                    # Composite floor — see analyzer.py MIN_COMPOSITE_FOR_ACTION
                    if score > 0 and blended >= 40.0 and not entry.buy_signal:
                        entry.buy_signal = True
                        if entry.discount_pct and entry.discount_pct >= min_disc:
                            entry.signal_type = "below_sma"
                        elif entry.rsi_14 and entry.rsi_14 <= rsi_threshold:
                            entry.signal_type = "rsi_oversold"

            if score > 0:
                recalced += 1
                log.info("portfolio_score_recalced", symbol=stock.symbol, score=round(score, 1))

        log.info("portfolio_scores_recalced", count=recalced, total=len(watchlist))

    def _record_transaction(self, **kwargs):
        with get_db() as db:
            db.add(PortfolioTransaction(**kwargs))

    def _update_holding(self, stock: PortfolioWatchlist, shares: int, price: float):
        with get_db() as db:
            h = db.query(PortfolioHolding).filter(
                PortfolioHolding.symbol == stock.symbol
            ).first()
            if h:
                total_cost = h.avg_cost * h.shares + price * shares
                h.shares += shares
                h.avg_cost = total_cost / h.shares if h.shares > 0 else 0
                h.total_invested += price * shares
                h.last_bought = datetime.utcnow()
            else:
                h = PortfolioHolding(
                    symbol=stock.symbol,
                    name=stock.name,
                    exchange=stock.exchange,
                    currency=stock.currency,
                    sector=stock.sector,
                    tier=stock.tier,
                    shares=shares,
                    avg_cost=price,
                    total_invested=price * shares,
                    entry_method="direct_buy",
                    first_bought=datetime.utcnow(),
                    last_bought=datetime.utcnow(),
                )
                db.add(h)

    def _store_state(self, key: str, value: str):
        with get_db() as db:
            state = db.query(PortfolioState).filter(PortfolioState.key == key).first()
            if state:
                state.value = value
                state.updated_at = datetime.utcnow()
            else:
                db.add(PortfolioState(key=key, value=value))

    def _refresh_venue_calendar(self) -> None:
        """Teach the venue-hours overlay IBKR's day-by-day calendar (holidays, half-days) for every
        venue on the watchlist — one reqContractDetails per (currency, exchange), at most every 6 h.
        Never fatal: on any failure the static table stands, exactly as before the overlay existed."""
        try:
            with get_db() as db:
                rows = (db.query(PortfolioWatchlist.currency, PortfolioWatchlist.exchange,
                                 PortfolioWatchlist.symbol)
                        .filter(PortfolioWatchlist.currency.isnot(None)).all())
            seen: dict[tuple[str, str], str] = {}
            for ccy, exch, sym in rows:
                key = ((ccy or "").upper(), (exch or "SMART").upper())
                if key[0] and sym and key not in seen:
                    seen[key] = sym
            venues = [(c, e, sym) for (c, e), sym in seen.items()]
            _vh.refresh_calendar(self.ib, venues, lock=get_portfolio_lock())
        except Exception as e:
            log.warning("venue_hours_refresh_skipped", error=str(e))

    def _is_market_open(self, currency: str, exchange: str | None = None) -> bool:
        """Check if the market for a given currency is currently open (see module-level _market_open,
        which the funding path shares — the table must not fork). The exchange lets the calendar
        overlay answer venue-specifically (Vienna closed, Frankfurt open)."""
        return _market_open(currency, exchange)

    def update_holdings_prices(self):
        """Update current prices and P&L for all holdings."""
        _ensure_event_loop()
        with get_db() as db:
            holdings = db.query(PortfolioHolding).filter(
                PortfolioHolding.shares > 0
            ).all()
            for h in holdings:
                try:
                    contract = broker_stock(h.symbol, h.exchange, h.currency)
                    with get_portfolio_lock():
                        self.ib.qualifyContracts(contract)
                    # Only override to SMART for exchanges that support it
                    # Non-US/EU/developed exchanges must keep their original exchange
                    _non_smart_exchanges = {"SEHK", "JSE", "SGX", "TASE", "NSE", "ASX",
                                            "BSE", "KSE", "KRX", "TWSE", "BKK", "IDX"}
                    if h.exchange not in _non_smart_exchanges:
                        contract.exchange = "SMART"
                    price = None
                    for what in ("TRADES", "MIDPOINT"):
                        try:
                            with get_portfolio_lock():
                                bars = self.ib.reqHistoricalData(
                                    contract, endDateTime="",
                                    durationStr="2 D", barSizeSetting="1 day",
                                    whatToShow=what, useRTH=False,
                                    formatDate=1, timeout=8,
                                )
                            if bars:
                                price = float(bars[-1].close)
                                break
                        except Exception:
                            pass
                        self.ib.sleep(0.5)
                    if not price:
                        # HMDS history farm down (2026-10-08) → live snapshot instead of leaving the
                        # holding's price/market value frozen for the duration of the outage.
                        from src.portfolio.connection import get_portfolio_snapshot_price
                        with get_portfolio_lock():
                            _live = get_portfolio_snapshot_price(self.ib, contract, None)  # raw units; normalised below
                        if _live and _live > 0:
                            price = _live
                            log.info("portfolio_holding_price_live_fallback", symbol=h.symbol, price=price)
                    if price and price > 0:
                        # IBKR returns LSE/GBP prices in PENCE — normalise to pounds, identical to the
                        # analyzer (analyzer.py:156) and the seven other GBP-handling sites. This was
                        # the ONE price path missing it, so it intermittently stored pence and the
                        # holding showed ~100× its value + a bogus gain (the AZN +9907% case).
                        price = qu.quote_to_major(price, h.currency)   # pence, agorot, ... -> major
                        h.current_price = price
                        h.market_value = price * h.shares
                        h.unrealized_pnl = h.market_value - h.total_invested
                        h.unrealized_pnl_pct = (
                            (h.unrealized_pnl / h.total_invested * 100)
                            if h.total_invested > 0 else 0
                        )
                        h.updated_at = datetime.utcnow()
                except Exception as e:
                    log.debug("portfolio_price_update_error", symbol=h.symbol, error=str(e))


def _fx_conversion_plan(base: str, ccy: str, shortfall_ccy: float, rate_ccy_per_base: float,
                        pair_symbol: str, idealpro_min_base: float,
                        min_convert: float = 1000.0) -> dict:
    """Pure decision for the pre-buy FX conversion — no IBKR access, so it's unit-testable.

    Given the shortfall in the stock's currency, the live rate (units of `ccy` per 1 unit of `base`),
    and which currency is the SYMBOL of the canonical IBKR cash pair (IBKR defines only one direction
    per pair — e.g. EUR.HKD, never HKD.EUR), decide whether to place an IDEALPRO conversion and with
    what action/qty. Quantity is always denominated in the pair's symbol currency (IBKR convention),
    with a small buffer so rate drift can't leave the buy a hair short.

    Returns {place, action, qty, base_value, reason}:
      • place=False reason='funded'    — nothing to convert (shortfall below min_convert).
      • place=False reason='no_rate'   — couldn't price the leg; caller proceeds (auto-FX) non-blocking.
      • place=False reason='below_min' — leg value under the IDEALPRO minimum; let IBKR auto-FX it.
      • place=True                     — fire a real IDEALPRO conversion (action/qty set)."""
    base = (base or "").upper()
    ccy = (ccy or "").upper()
    if shortfall_ccy <= 0 or shortfall_ccy < min_convert:
        return {"place": False, "action": None, "qty": 0, "base_value": 0.0, "reason": "funded"}
    if not rate_ccy_per_base or rate_ccy_per_base <= 0:
        return {"place": False, "action": None, "qty": 0, "base_value": 0.0, "reason": "no_rate"}
    base_value = shortfall_ccy / rate_ccy_per_base
    if base_value < idealpro_min_base:
        return {"place": False, "action": None, "qty": 0, "base_value": base_value, "reason": "below_min"}
    buf = 1.01
    if (pair_symbol or "").upper() == ccy:
        # Canonical pair is ccy.base (symbol == ccy) → BUY ccy directly; qty denominated in ccy.
        return {"place": True, "action": "BUY", "qty": int(round(shortfall_ccy * buf)),
                "base_value": base_value, "reason": "convert"}
    # Canonical pair is base.ccy (symbol == base) → SELL base to receive ccy; qty denominated in base.
    return {"place": True, "action": "SELL", "qty": int(round(base_value * buf)),
            "base_value": base_value, "reason": "convert"}


def _fx_rate_ccy_per_base(ib, pair, base: str, ccy: str) -> float:
    """Snapshot the FX mid for `pair` and return it as units of `ccy` per 1 unit of `base`.
    The quoted price is symbol-per-currency, so invert when the pair's symbol is the stock ccy.
    Returns 0.0 on any failure (caller treats that as 'unpriced' and proceeds via auto-FX)."""
    try:
        from src.portfolio.connection import fx_pair_price
        px = fx_pair_price(ib, pair, get_portfolio_lock())      # live mid, else Friday's daily close
        if not px:
            return 0.0
        # Pair price is HKD-per-EUR when symbol==base (EUR.HKD); invert when symbol==ccy.
        if (pair.symbol or "").upper() == (base or "").upper():
            return px
        return 1.0 / px
    except Exception:
        return 0.0


# Why the last FX funding attempt for a currency deferred ("liquidity" = the base cash is parked and
# the park venue is shut). The executor reads it to word the card honestly and to keep a cash-timing
# wait from being treated as a broken FX pair (24 h permission block + one alert per card).
_FX_DEFER_REASON: dict[str, str] = {}
_UNFUNDED_ALERT_EVERY_MIN = 30.0
_unfunded_alert_at: datetime | None = None
_unfunded_since_alert: list[str] = []


def _unfunded_alert_due(now: datetime | None = None) -> bool:
    """One 'buys unfunded' alert per _UNFUNDED_ALERT_EVERY_MIN, not one per card (53 on 2026-11-20)."""
    global _unfunded_alert_at
    now = now or datetime.utcnow()
    if _unfunded_alert_at is None or (now - _unfunded_alert_at).total_seconds() >= _UNFUNDED_ALERT_EVERY_MIN * 60:
        _unfunded_alert_at = now
        return True
    return False


def _ensure_currency_funding(ib, stock_ccy: str, base_ccy: str, notional_ccy: float,
                             cfg=None, min_convert: float = 1000.0) -> bool:
    """Auto-convert base currency into a foreign stock's settlement currency BEFORE the buy, so the
    trade is cash-funded and no overnight margin loan accrues. IBKR otherwise borrows the foreign ccy
    automatically even when base-currency cash is positive — recurring margin interest with no return
    benefit, and invisible to the (base-currency) leverage gate.

    IBKR exposes only ONE direction per FX pair (e.g. EUR.HKD, never HKD.EUR), so we qualify the
    canonical pair and derive BUY/SELL + qty from which side it's quoted (see `_fx_conversion_plan`).

    Returns True if the buy MAY proceed: same-currency, already-funded, a sub-min remainder, a leg
    BELOW the IDEALPRO minimum (left to IBKR auto-FX — converting it is impossible, and the residual
    margin is a few hundred currency units that self-cures), or a conversion that filled. Returns
    False only when a REAL, above-minimum shortfall could NOT be converted (order errored / didn't
    fill) — the caller treats that as fatal and SKIPS rather than silently open a foreign margin loan
    (fail-closed)."""
    ccy = (stock_ccy or "").upper()
    base = (base_ccy or "EUR").upper()
    if not ccy or ccy == base or notional_ccy <= 0:
        return True
    idealpro_min_base = float(getattr(cfg, "fx_idealpro_min_base", 22000.0) or 0.0)
    wait_secs = float(getattr(cfg, "fx_fill_wait_secs", 12.0) or 12.0)
    try:
        have = 0.0
        with get_portfolio_lock():
            vals = ib.accountValues()
        for v in vals:
            if v.tag == "CashBalance" and v.currency == ccy:
                have = float(v.value)
                break
        shortfall = notional_ccy - have
        if shortfall < min_convert:
            return True                   # already funded, or a sub-min remainder left to the loan

        # Qualify the canonical pair. Try base-first (for an EUR base this is the IBKR-canonical
        # direction, so no spurious Error-200), then ccy-first. If neither resolves (e.g. no FX
        # permission for this pair), let IBKR auto-FX rather than block — but log it so a persistent
        # large-leg failure is visible.
        pair = None
        with get_portfolio_lock():
            for sym, cur in ((base, ccy), (ccy, base)):
                cand = Forex(sym + cur)
                try:
                    ib.qualifyContracts(cand)
                except Exception:
                    cand = None
                if cand is not None and getattr(cand, "conId", 0):
                    pair = cand
                    break
        if pair is None:
            log.warning("portfolio_fx_no_pair", ccy=ccy, base=base)
            return True

        rate = _fx_rate_ccy_per_base(ib, pair, base, ccy)
        plan = _fx_conversion_plan(base, ccy, shortfall, rate, pair.symbol,
                                   idealpro_min_base, min_convert)
        if not plan["place"]:
            if plan["reason"] == "below_min":
                log.info("portfolio_fx_below_idealpro_min", ccy=ccy, base=base,
                         base_value=round(plan["base_value"]), min_base=round(idealpro_min_base))
            elif plan["reason"] == "no_rate":
                log.warning("portfolio_fx_no_rate", ccy=ccy, base=base)
            return True                   # proceed; IBKR auto-FX funds the sub-min / unpriced leg

        # EUR-liquidity precheck (mirrors the options twin fx_treasury._convert_to_ccy). The leg
        # SELLs `pair.symbol` — for the canonical EUR.<local> pair that's the base (EUR), qty in EUR.
        # If the account doesn't actually HOLD those euros (everything parked in XEON, and an Asian-
        # session buy can't unwind the park because Xetra is shut) the SELL opens a leveraged/negative
        # EUR balance that IBKR rejects with Error 201 'FX trade would expose account to currency
        # leverage'. Defer (fail-closed) rather than fire the doomed order — the caller's
        # funding_attempts/expire logic then handles it (no order spam). _ccy_cash returns None on a
        # read error, so we only defer on a POSITIVE shortfall, never on an unreadable balance.
        if plan["action"] == "SELL":
            liquid_sold = _ccy_cash(ib, pair.symbol)
            if liquid_sold is not None and liquid_sold < plan["qty"]:
                log.warning("portfolio_fx_deferred_insufficient_liquidity",
                            ccy=ccy, base=base, sold_ccy=pair.symbol,
                            need=round(plan["qty"]), have=round(liquid_sold),
                            pair=pair.symbol + pair.currency)
                _FX_DEFER_REASON[ccy] = "liquidity"
                return False
        _FX_DEFER_REASON.pop(ccy, None)

        # Above the IDEALPRO minimum → place the real conversion and verify the fill (fail-closed).
        with get_portfolio_lock():
            trade = ib.placeOrder(pair, MarketOrder(plan["action"], plan["qty"]))
        waited = 0.0
        while waited < wait_secs:
            with get_portfolio_lock():
                ib.sleep(1.0)
            waited += 1.0
            st = (trade.orderStatus.status or "")
            if st in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                break
        status = trade.orderStatus.status or ""
        filled = float(trade.orderStatus.filled or 0.0)
        if status == "Filled" or filled >= plan["qty"] * 0.9:
            log.info("portfolio_fx_funded", ccy=ccy, base=base,
                     pair=pair.symbol + pair.currency, action=plan["action"],
                     qty=plan["qty"], status=status)
            return True
        # Didn't fill — cancel the leftover so it doesn't linger as a working order, then fail closed.
        try:
            with get_portfolio_lock():
                ib.cancelOrder(trade.order)
        except Exception:
            pass
        log.warning("portfolio_fx_fund_unfilled", ccy=ccy, pair=pair.symbol + pair.currency,
                    action=plan["action"], qty=plan["qty"], status=status, filled=filled)
        return False
    except Exception as e:
        log.warning("portfolio_fx_fund_failed", ccy=ccy, error=str(e))
        return False


# A resting order needs longer than one placeOrder round-trip to reach a terminal state. Checking
# after ~2s and cancelling on "not filled yet" cancelled XEON sells that were seconds from trading:
# the un-park raised nothing on three consecutive scans (EUR cash line unchanged at €549,754) so the
# runway never refilled. Poll instead, and only give up on a genuine timeout.
_ORDER_FILL_WAIT_SECONDS = 20.0
_CANCEL_CONFIRM_SECONDS = 5.0      # how long an un-park waits for IBKR to acknowledge its cancel
_UNPARK_LIMIT_DISCOUNT = 0.002     # un-park sell limit = last close × (1 − this); a cap, not the fill price
_ORDER_POLL_SECONDS = 1.0
_ORDER_DONE_STATES = ("Filled", "Cancelled", "ApiCancelled", "Inactive", "Rejected")


def _await_order_outcome(ib, trade, shares: float,
                         timeout: float = _ORDER_FILL_WAIT_SECONDS,
                         until: tuple = _ORDER_DONE_STATES) -> tuple[str, float]:
    """Pump the event loop until `trade` reaches one of `until`, fills, or `timeout` elapses.

    `until` defaults to the terminal states — right when the caller needs the order DONE (an un-park
    sell). A caller that only needs to know IBKR ACKNOWLEDGED the order passes the resting states too,
    so a legitimately-resting limit returns as soon as it is live rather than burning the timeout.

    Returns (status, filled). The IB lock is taken per poll and released between polls — holding it
    for the whole wait would stall every other job sharing this connection's loop."""
    status, filled = "", 0.0
    waited = 0.0
    while True:
        try:
            status = trade.orderStatus.status or ""
            filled = float(trade.orderStatus.filled or 0.0)
        except Exception:
            status, filled = "", 0.0
        if status in until or filled >= shares * 0.9 or waited >= timeout:
            return status, filled
        with get_portfolio_lock():
            ib.sleep(_ORDER_POLL_SECONDS)
        waited += _ORDER_POLL_SECONDS


def _order_ack_fields(trade) -> dict:
    """IBKR's acknowledgement evidence for an order.

    `perm_id` is the tell: IBKR stamps a non-zero permId the moment it ACCEPTS an order. An order
    that stays PendingSubmit with perm_id=0, and whose cancel comes back Error 10147 ('OrderId not
    found'), never reached IBKR at all — it is our ghost, not a resting order. Logged at placement so
    this is answerable from the log instead of by inference."""
    try:
        st = trade.orderStatus
        return {"perm_id": int(getattr(st, "permId", 0) or 0),
                "why_held": getattr(st, "whyHeld", "") or "",
                "order_id": int(getattr(trade.order, "orderId", 0) or 0),
                "con_id": int(getattr(trade.contract, "conId", 0) or 0),
                "route": getattr(trade.contract, "exchange", "") or "",
                "primary": getattr(trade.contract, "primaryExchange", "") or "",
                "trading_class": getattr(trade.contract, "tradingClass", "") or "",
                # IBKR's own words on the order (error/cancel reasons land in trade.log). 2026-11-04:
                # two SGX buys came back Cancelled seconds after acceptance and nothing recorded why.
                "ibkr_messages": _trade_messages(trade)}
    except Exception:
        return {}


def _trade_messages(trade, limit: int = 3) -> str:
    """The last broker messages attached to an order, '; '-joined, '' when there are none."""
    try:
        msgs = [str(e.message).strip() for e in (getattr(trade, "log", None) or [])
                if getattr(e, "message", None)]
        return "; ".join(msgs[-limit:])[:400]
    except Exception:
        return ""


def _ccy_cash(ib, ccy: str) -> float | None:
    """Settled CashBalance in ONE currency (can be negative on a margin debit). None if unreadable.

    Distinct from TotalCashValue, which is the base-converted sum across every currency: the account
    can hold a healthy base-currency total while the EUR line is ~zero, and it is the EUR line that an
    IDEALPRO EUR→foreign conversion draws on. Selling EUR you don't hold is what IBKR rejects with
    Error 201 'FX trade would expose account to currency leverage'. Treating TotalCashValue as the EUR
    line is also how the park drained: it read 'excess cash' off other currencies' balances and bought
    XEON with EUR it did not have, on margin, until the EUR line sat near zero.

    Returns None rather than 0.0 on a read failure so callers fail closed — a transient
    accountValues() error must never be mistaken for 'no cash' and trigger a park liquidation."""
    try:
        with get_portfolio_lock():
            vals = ib.accountValues()
        for v in vals:
            if v.tag == "CashBalance" and (v.currency or "").upper() == (ccy or "").upper():
                return float(v.value)
        return 0.0                        # connected, no line for this ccy → genuinely zero
    except Exception:
        return None


def _reserve_floor_from_state() -> float:
    """The un-released crash reserve the last scan ring-fenced (compounder_reserve_floor, base ccy).
    0 when unknown — then nothing is protected, exactly the pre-2026-11-30 behaviour."""
    try:
        with get_db() as db:
            row = db.query(PortfolioState).filter(PortfolioState.key == "compounder_reserve_floor").first()
            return max(0.0, float(row.value)) if row and row.value else 0.0
    except Exception:
        return 0.0


def _unpark_yield(ib, cfg, needed: float, settle_ccy: str | None = None,
                  reserve_floor: float | None = None) -> bool:
    """Sell enough of the cash-yield ETF (XEON) to raise ~`needed` of cash BEFORE a stock buy, so the
    buy is funded from the parked reserve instead of opening a margin loan. XEON is a EUR overnight-rate
    (€STR) money-market ETF (tight spreads, ~flat accruing NAV) so a sell is effectively a cash withdrawal.

    Returns True if the buy MAY proceed (disabled/readonly, nothing parked, ETF-currency cash already
    covers the need, or the sell filled). Returns False ONLY when this unpark is the AUTHORITATIVE
    funding path — i.e. the settlement currency equals the ETF currency, so its proceeds directly fund
    the buy (no FX leg) — liquid cash in that currency is short, AND the sell failed to fill. In that
    one case the caller SKIPS rather than draw margin. For a foreign buy the FX leg is the real funding
    gate, so an unpark hiccup there stays best-effort and never blocks (returns True)."""
    if not getattr(cfg, "cash_yield_enabled", False) or getattr(cfg, "readonly", False) or needed <= 0:
        return True
    sym = getattr(cfg, "cash_yield_symbol", None)
    if not sym:
        return True
    park_ccy = (getattr(cfg, "cash_yield_currency", "USD") or "USD").upper()
    # Authoritative only when the ETF's proceeds settle the buy directly (same currency, no FX leg).
    fatal_on_fail = (settle_ccy or "").upper() == park_ccy
    try:
        # Fund from LIQUID CASH in the relevant currency FIRST — only sell the ETF for the genuine
        # shortfall, so routine buys draw the un-parked cash runway (left for exactly this) instead of
        # churning the reserve on every buy. Same-ccy buy → the ETF/settlement currency; a foreign buy's
        # FX leg draws BASE-ccy cash, so check that. (Was gated on fatal_on_fail, so foreign USD buys
        # always sold XEON even with ample EUR cash — needless spread churn.)
        _cash_ccy = park_ccy if fatal_on_fail else (getattr(cfg, "base_currency", park_ccy) or park_ccy).upper()
        # `needed` arrives in the stock's SETTLEMENT (local) currency (£ for AZN, ¥ for 4385, HK$ for
        # SEHK …), but `have` below and the XEON price used to size the sale are in the park/base currency
        # (EUR). Convert to base FIRST — otherwise a high-value ccy is sized as if it were EUR and the
        # ENTIRE park gets dumped: the 4385 case sent ¥11.8M through int(needed/€149) → 71,098 shares
        # (the whole park), which never fills, so no EUR is freed and the downstream FX leg goes Inactive.
        # to_base passes an unknown/missing rate through unscaled (same-ccy EUR buys are a no-op).
        from src.portfolio import fx as _pfx
        needed_base = _pfx.to_base(needed, settle_ccy, _pfx.load_fx_rates()) if settle_ccy else needed
        have = _ccy_cash(ib, _cash_ccy)
        if have is None:
            # Couldn't read the cash line — don't guess. Guessing 0.0 here would sell park shares we
            # may not need to sell; guessing "plenty" would open a margin loan. Fail closed.
            log.warning("portfolio_unpark_cash_unreadable", symbol=sym, ccy=_cash_ccy)
            return not fatal_on_fail
        if have >= needed_base:
            return True                   # liquid cash already covers it — don't sell the ETF
        shortfall = max(0.0, needed_base - have)
        with get_portfolio_lock():
            positions = ib.positions()
        pos = next((p for p in positions
                    if getattr(p, "contract", None) is not None
                    and internal_symbol(p.contract) == sym), None)
        held_shares = int(getattr(pos, "position", 0) or 0) if pos else 0
        if held_shares <= 0:
            # Nothing parked. The upstream free_cash gate already bounds deployment to settled cash +
            # parked, so 'nothing parked' means settled cash is the funding source — proceed.
            return True
        # A sale is genuinely required. The park ETF trades on ONE venue (XEON/Xetra) and a sell placed
        # while it is shut cannot fill, so it frees no cash for THIS buy — and because every ~30s
        # executor retry placed a fresh MarketOrder that nothing ever cancelled, twenty queued overnight
        # and all filled at the 07:00 UTC open: 7,394 shares (~€1.1M) liquidated for buys that never
        # happened, then re-parked an hour later. Never place into a closed venue. This check sits AFTER
        # the cash-first and nothing-parked returns above so an already-funded buy is never blocked
        # merely because the park is shut — it doesn't need the park at all.
        if not _market_open(park_ccy):
            log.info("portfolio_unpark_skipped_market_closed", symbol=sym, park_ccy=park_ccy,
                     settle_ccy=settle_ccy, needed=round(needed), shortfall=round(shortfall))
            return not fatal_on_fail
        # Pin the park venue for the ORDER. Routing this SELL via SMART while _park_cash's BUY also
        # went via SMART let IBKR pick a DIFFERENT book for each leg — 2026-07-28: sold 755 XEON on
        # GETTEX2 and bought 56 back on IBIS2 the same day, paying both spreads on a round trip that
        # should never have crossed venues. cfg.cash_yield_exchange already names the intended book
        # (IBIS); both legs now use it. Pricing stays on SMART, where it has always worked.
        park_exch = getattr(cfg, "cash_yield_exchange", "IBIS") or "IBIS"
        contract = Stock(sym, park_exch, cfg.cash_yield_currency)
        with get_portfolio_lock():
            ib.qualifyContracts(contract)
            contract.exchange = "SMART"
            bars = ib.reqHistoricalData(contract, endDateTime="", durationStr="2 D",
                                        barSizeSetting="1 day", whatToShow="TRADES",
                                        useRTH=False, formatDate=1, timeout=8)
            contract.exchange = park_exch
        price = float(bars[-1].close) if bars else None
        if not price or price <= 0:
            return not fatal_on_fail       # can't price the ETF; only fatal if its proceeds were required
        # Rain, 2026-11-30: never sell below the UNRELEASED crash reserve. Every un-park path goes
        # through here, so the ring-fence holds at the one place the park is actually sold.
        from src.portfolio import compounder as cmp
        floor = _reserve_floor_from_state() if reserve_floor is None else max(0.0, reserve_floor)
        sellable_shares = cmp.park_sellable_shares(held_shares, price, floor)
        want = int(shortfall / price) + 1
        if sellable_shares <= 0:
            log.info("portfolio_unpark_blocked_reserve_floor", symbol=sym, held_shares=held_shares,
                     reserve_floor=round(floor), shortfall=round(shortfall), settle_ccy=settle_ccy)
            return not fatal_on_fail
        if want > sellable_shares:
            log.info("portfolio_unpark_capped_reserve_floor", symbol=sym, wanted=want,
                     sellable=sellable_shares, reserve_floor=round(floor))
        shares = min(sellable_shares, want)
        if shares <= 0:
            return True
        # A marketable DAY LIMIT a hair under the last close, NOT a market IOC. IOC was chosen on
        # 2026-07-28 so a sell could never fill after the wait below gave up on it (the cancel was
        # fire-and-forget). But IBKR does not support IOC on Xetra's ETF segment at all — a direct
        # IBIS2 order is rejected with "The time-in-force IOC is invalid for this combination of
        # exchange and security type" (what-if probe 2026-10-30) — and on SMART it merely SIMULATES
        # it: 2026-10-16→30 the simulated IOC came back "Cancelled by System", filled 0, on 45 of 52
        # attempts, so the EUR runway sat at €52k against a €340k target for two weeks. A limit DAY
        # is native everywhere; the late-fill hazard is closed below by WAITING for the cancel to be
        # confirmed instead of firing it and walking away. The limit is a cap, not the fill price —
        # Xetra executes at the best bid — so the discount only has to clear the spread plus a day's
        # NAV drift on a money-market ETF (~0.01%); 0.2% is ample and bounds the worst case.
        # Snap to a CENT, never finer. Without contract details _effective_tick returns IBKR's raw
        # minTick (0.0001 for XEON) while the venue's market rule is 0.005: 2026-10-30 every un-park
        # sell went out at 150.3497 and IBKR refused it (Error 110, "does not conform to the minimum
        # price variation") — the order never existed, sat PendingSubmit for the 20 s wait, and the
        # cancel came back 10147. A cent is a multiple of every grid this ETF can have (0.005 / 0.001
        # / 0.0001), the SELL rounds UP so the cap only gets looser, and a cent on a 0.2% discount is
        # noise. The park BUY below uses the same floor.
        try:
            _tick = _effective_tick(ib, contract, price, currency=park_ccy)
        except Exception:
            _tick = None
        limit = _round_to_tick(price * (1.0 - _UNPARK_LIMIT_DISCOUNT), max(_tick or 0.0, 0.01), "SELL")
        order = LimitOrder("SELL", shares, limit)
        order.tif = "DAY"
        with get_portfolio_lock():
            trade = ib.placeOrder(contract, order)
        # Wait for a real outcome. A marketable sell into an open Xetra normally trades in well under
        # a second, but the fill callback does not always land inside a single short sleep — deciding
        # after ~2s and cancelling killed sells that were about to trade.
        status, filled = _await_order_outcome(ib, trade, shares)
        if status == "Filled" or filled >= shares * 0.9:
            _last_unpark_at[sym] = datetime.utcnow()      # arm the parker's cool-down
            log.info("portfolio_unparked", symbol=sym, shares=shares, filled=filled, limit=limit,
                     raised=round(filled * price) or round(shares * price), status=status)
            return True
        # Still not done after the wait. Cancel the leftover so it can't rest and fill later against a
        # buy that has long since expired (see the market-closed note above) — and CONFIRM the cancel:
        # a DAY order that trades in the gap between our cancel and IBKR's acknowledgement is a fill
        # we must count (2026-07-28: 755 shares filled after a fire-and-forget cancel and the parker
        # bought them back an hour later). Fail closed if this unpark was the authoritative funding
        # path. Mirrors _ensure_currency_funding.
        if status not in _ORDER_DONE_STATES:
            try:
                with get_portfolio_lock():
                    ib.cancelOrder(trade.order)
            except Exception:
                pass
            status, filled = _await_order_outcome(ib, trade, shares, timeout=_CANCEL_CONFIRM_SECONDS)
            if status == "Filled" or filled >= shares * 0.9:
                _last_unpark_at[sym] = datetime.utcnow()
                log.info("portfolio_unparked", symbol=sym, shares=shares, filled=filled, limit=limit,
                         raised=round(filled * price), status=status, note="filled while cancelling")
                return True
            if status not in _ORDER_DONE_STATES:
                # IBKR has not acknowledged the cancel. The order may still trade; nothing else to do
                # from here but say so loudly — the parker's cool-down and the next scan's position
                # read absorb a late fill, exactly as before.
                log.error("portfolio_unpark_cancel_unconfirmed", symbol=sym, shares=shares,
                          status=status, filled=filled)
        if filled > 0:
            _last_unpark_at[sym] = datetime.utcnow()      # a partial still raised cash
        # A partial fill still raised cash; report it so the shortfall is visible.
        log.warning("portfolio_unpark_unfilled", symbol=sym, shares=shares, status=status,
                    filled=filled, raised=round(filled * price), limit=limit)
        return not fatal_on_fail
    except Exception as e:
        log.warning("portfolio_unpark_error", error=str(e))
        return not fatal_on_fail


def execute_portfolio_buy_suggestion(suggestion_id: int) -> str:
    """Place the real LimitOrder for an approved portfolio buy_stock suggestion.

    Mirrors the options side's approve -> queued -> executor flow (_execute_approved_order_inner),
    but places the order on the PORTFOLIO IBKR connection (U26413485) — the options executor's
    buy_stock branch was a no-op stub and never routed here, which is why approved portfolio buys
    never reached IBKR. Returns the resulting suggestion status string.

    Idempotent: marks the suggestion 'executing' before placing so a second pass can't double-fire,
    and skips if an open order for the same symbol already exists on the portfolio account.
    """
    from src.core.suggestions import TradeSuggestion
    from src.core.config import get_settings
    from src.portfolio.connection import (
        get_portfolio_ib, is_portfolio_connected,
        refresh_portfolio_pending_orders_cache,
    )

    # ── Load + validate, then claim the suggestion (status='executing') ──
    with get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == suggestion_id).first()
        if not s or s.source != "portfolio" or s.action != "buy_stock":
            return "skip"
        if s.status not in ("approved", "queued", "executing"):
            return s.status
        if not s.quantity or s.quantity <= 0 or not s.limit_price or s.limit_price <= 0:
            s.status = "approved"
            s.review_note = "Invalid quantity/price — not placed"
            return "approved"

        if getattr(get_settings().portfolio, "readonly", False):
            s.review_note = "Portfolio account read-only — order not placed"
            return s.status
        if not is_portfolio_connected():
            s.review_note = "Portfolio IBKR disconnected — will retry next cycle"
            return s.status

        # Exchange/currency for the stock contract come from the watchlist row.
        wl = db.query(PortfolioWatchlist).filter(
            PortfolioWatchlist.symbol == s.symbol).first()
        exch = (wl.exchange if wl and wl.exchange else "SMART")
        ccy = (wl.currency if wl and wl.currency else "USD")
        symbol = s.symbol
        shares = int(s.quantity)
        limit_price = round(float(s.limit_price), 2)
        _card_price = float(getattr(s, "current_price", None) or 0.0)   # SGX band fallback reference

        s.status = "executing"
        s.review_note = "Placing order on portfolio account"
        db.commit()

    # ── Place the order on the live portfolio connection ──
    try:
        _ensure_event_loop()
        ib = get_portfolio_ib()

        # Dedup: if an order for this symbol is already working, don't place another.
        try:
            with get_portfolio_lock():
                open_trades = ib.openTrades()
            for t in open_trades:
                c = getattr(t, "contract", None)
                if c is not None and getattr(c, "secType", "STK") == "STK" \
                        and internal_symbol(c) == symbol:
                    with get_db() as db:
                        s = db.query(TradeSuggestion).filter(
                            TradeSuggestion.id == suggestion_id).first()
                        if s:
                            s.status = "submitted"
                            s.review_note = "Order already open on IBKR"
                    log.info("portfolio_exec_dedup_open_order", id=suggestion_id, symbol=symbol)
                    return "submitted"
        except Exception as e:
            log.debug("portfolio_exec_dedup_check_failed", error=str(e))

        # Qualify on the NATIVE listing exchange, then route where IBKR SAYS this contract can route
        # (its validExchanges) — don't hardcode a rule. Two independent failure modes forced this:
        #   1. Qualifying directly on SMART returns Error 200 "No security definition" for symbols SMART
        #      can't resolve by ticker (numeric HK/Japan tickers 3690/2318/4385, NSE, ...) — order never
        #      places. Native qualification resolves the conId AND pins the correct listing for dual-listed
        #      names (ASML on AEB vs NASDAQ, AZN on LSE vs its US ADR).
        #   2. Routing is venue-specific and CONTRADICTORY: SMART fills LSE/AEB but HANGS on TSEJ (Tokyo)
        #      and Error-200s on TASE (Tel Aviv) at placement; native/direct fills those but is rejected on
        #      ASX with Error 10311. No blanket "always SMART" / "always native" rule works (each breaks the
        #      other set). So ask IBKR: route SMART iff it lists SMART in validExchanges for THIS contract,
        #      else route on the native exchange. US names (exch == SMART) are unchanged.
        #
        # The ORDER CONTRACT comes from qualifyContracts — the only construction IBKR has ever accepted
        # here. Placing the `ContractDetails.contract` object instead (2026-07-09 .. 07-10) got every
        # foreign order silently dropped: IBKR resolved the conId, then never acknowledged the order —
        # permId stayed 0, status stuck PendingSubmit, whyHeld empty, and cancelling it returned Error
        # 10147 "OrderId not found". Zero foreign fills for that whole window (AZN, ASML, NICE, 4385),
        # while US orders on qualifyContracts filled normally on the same connection. reqContractDetails
        # is now used ONLY to read validExchanges for the routing decision.
        details = None      # set on the foreign path; also feeds the tick-grid lookup below
        if exch and exch != "SMART":
            contract = broker_stock(symbol, exch, ccy)              # NATIVE listing — resolves conId
            with get_portfolio_lock():
                qualified = ib.qualifyContracts(contract)
                details = ib.reqContractDetails(broker_stock(symbol, exch, ccy))
            _vh.note_venue_hours(ccy, exch, details)        # free: the calendar overlay learns this venue's days
            if not qualified or not details:
                log.warning("portfolio_order_qualify_failed", id=suggestion_id, symbol=symbol,
                            exchange=exch, currency=ccy)
                with get_db() as db:
                    s = db.query(TradeSuggestion).filter(
                        TradeSuggestion.id == suggestion_id).first()
                    if s:
                        s.status = "approved"   # transient — leave for the next cycle to retry
                        s.review_note = f"Contract not resolved on {exch} yet — will retry"
                return "approved"
            valid = [e.strip() for e in (details[0].validExchanges or "").split(",") if e.strip()]
            force_native = exch in _SMART_HANGS_EXCH
            contract.exchange = exch if force_native else ("SMART" if "SMART" in valid else exch)
            log.info("portfolio_order_routing", id=suggestion_id, symbol=symbol,
                     route=contract.exchange, native=exch, smart_valid=("SMART" in valid),
                     forced_native=force_native,
                     valid_exchanges=details[0].validExchanges)
        else:
            contract = broker_stock(symbol, "SMART", ccy)
            with get_portfolio_lock():
                ib.qualifyContracts(contract)

        # Board-lot rounding. Lot-based venues (Tokyo above all) reject any order size that isn't a
        # multiple of the stock's trading unit — a raw dollar-target/price share count like 454 got
        # cancelled with Error 461 "should be a multiple of 100". Floor to the lot IBKR reports for
        # this contract, falling back to the venue's known unit. US/SMART stay lot=1 (unchanged).
        lot = _board_lot(details, ccy)
        if lot > 1:
            rounded = (shares // lot) * lot
            if rounded <= 0:
                # Below one lot. Decide once — round UP to a single lot or retire the card — rather
                # than leave it 'approved' for the 30s executor to retry (and re-qualify) forever.
                _lot_value = _eff_max = None
                try:
                    from src.portfolio.connection import get_cached_portfolio_account
                    from src.portfolio.compounder import single_buy_bounds
                    _acct = get_cached_portfolio_account() or {}
                    _rate = 1.0 if ccy in ("USD", "BASE") else (_acct.get("fx_rates") or {}).get(ccy)
                    if _rate:
                        _lot_value = lot * float(limit_price) * float(_rate)
                    _nlv = float(_acct.get("nlv") or 0)
                    if _nlv > 0:
                        _eff_max = single_buy_bounds(_nlv, get_settings().portfolio.compounder)[1]
                except Exception as _e:
                    log.warning("portfolio_order_lot_bounds_unavailable", id=suggestion_id, symbol=symbol,
                                error=str(_e))
                verdict = _sub_lot_verdict(shares, lot, _lot_value, _eff_max)
                if verdict == "round_up":
                    log.info("portfolio_order_lot_rounded_up", id=suggestion_id, symbol=symbol,
                             exchange=exch, lot=lot, raw_shares=shares, shares=lot,
                             lot_value=_lot_value, eff_max=_eff_max)
                    rounded = lot
                else:
                    log.warning("portfolio_order_below_one_lot", id=suggestion_id, symbol=symbol,
                                exchange=exch, shares=shares, lot=lot, lot_value=_lot_value,
                                eff_max=_eff_max)
                    with get_db() as db:
                        s = db.query(TradeSuggestion).filter(
                            TradeSuggestion.id == suggestion_id).first()
                        if s:
                            s.status = "expired"   # retired, NOT retried — the next scan re-sizes it
                            s.reviewed_at = datetime.utcnow()
                            s.review_note = (f"Gap {shares} sh is under half a {lot}-share board lot on "
                                             f"{exch} — skipped until the gap grows")
                    return "expired"
            if rounded != shares:
                log.info("portfolio_order_lot_rounded", id=suggestion_id, symbol=symbol,
                         exchange=exch, lot=lot, raw_shares=shares, shares=rounded)
                shares = rounded

        # Minor-unit venues (LSE quotes GBP in pence, JSE quotes ZAR in cents) must be ORDERED in the
        # same unit IBKR quotes. The analyzer normalised the quote to major units at ingest, so the
        # suggestion's limit_price is in pounds/rand — convert back here (exactly reverses the ingest
        # division, so it equals IBKR's original quote). Share count is unit-independent; only the
        # price changes. See src.core.quote_units.
        # Snap onto the venue's tick grid. `round(..., 2)` is only legal where minTick == 0.01; on a
        # coarser grid IBKR parks the order in PendingSubmit forever (see _round_to_tick). `details` is
        # already in hand on the foreign path — reuse it rather than re-querying.
        # The order unit IS the quote unit, priceMagnifier or not (Tel Aviv: agorot; proven 2026-10-16,
        # see _price_magnifier). The magnifier only rescales the tick table, inside _effective_tick.
        _quote_price = qu.major_to_quote(limit_price, ccy)
        _magnifier = _price_magnifier(details)
        _raw_price = _quote_price
        _tick = _effective_tick(ib, contract, _raw_price, details=details, currency=ccy,
                                exchange=getattr(contract, "exchange", None))
        order_price = _round_to_tick(_raw_price, _tick, "BUY")
        if (exch or "").upper() == "SGX":
            _ref = _sgx_reference_price(ib, contract, _card_price)
            _clamped, _band = _sgx_range_clamp(order_price, _ref)
            if _clamped is None:
                log.info("portfolio_order_sgx_range_skipped", id=suggestion_id, symbol=symbol,
                         limit=order_price, reference=_ref, ticks_below=_SGX_TICKS_BELOW_REFERENCE)
                with get_db() as db:
                    s = db.query(TradeSuggestion).filter(TradeSuggestion.id == suggestion_id).first()
                    if s:
                        s.status = "expired"   # retired, NOT retried — the next scan re-prices it
                        s.reviewed_at = datetime.utcnow()
                        s.review_note = (f"SGX forced order range: bid {order_price} is more than "
                                         f"{_SGX_TICKS_BELOW_REFERENCE} ticks below the last trade "
                                         f"{_ref} — the exchange would refuse it; re-priced next scan")
                return "expired"
            if _band == "clamped":
                log.info("portfolio_order_sgx_range_clamped", id=suggestion_id, symbol=symbol,
                         raw_limit=order_price, limit=_clamped, reference=_ref,
                         ticks=_SGX_TICKS_ABOVE_REFERENCE)
                order_price = _clamped
        if _tick or _magnifier != 1.0:
            log.info("portfolio_order_price_ticked", id=suggestion_id, symbol=symbol,
                     min_tick=_tick,
                     ibkr_tick=_min_tick_for(ib, contract, details=details),
                     rule_tick=_market_rule_tick(ib, details,
                                                 getattr(contract, "exchange", None), _raw_price),
                     magnifier=_magnifier, quote=round(_quote_price, 4),
                     raw=round(_raw_price, 4), ticked=order_price)
        # Fund the foreign-currency leg up front (settlement is in MAJOR units; order_price is in the
        # quote unit) so the buy doesn't silently open a margin loan in the foreign ccy.
        notional_settle = shares * qu.quote_to_major(order_price, ccy)
        # Un-park the park-ETF (XEON) reserve, then convert the FX leg, then GATE on the authoritative funding
        # path for this currency. If it could not be funded, leave the suggestion 'approved' (retry next
        # cycle) rather than place an order that silently opens a margin loan (fail-closed).
        pcfg = get_settings().portfolio
        unpark_ok = _unpark_yield(ib, pcfg, notional_settle, settle_ccy=ccy)
        fx_ok = _ensure_currency_funding(ib, ccy, pcfg.base_currency, notional_settle, cfg=pcfg)
        funded = fx_ok if (ccy or "").upper() != (pcfg.base_currency or "EUR").upper() else unpark_ok
        if not funded:
            # The suggestion-execution job runs every ~30s, so a permanently-unfundable foreign leg
            # would re-fire (and re-spam IBKR) forever while sitting 'approved'. Count the attempts and
            # EXPIRE + alert once the cap is hit, so a broken FX pair / missing permission is visible
            # instead of a silent perpetual retry. (A genuinely transient shortfall recovers well
            # within the cap.)
            max_tries = int(getattr(pcfg, "fx_funding_max_attempts", 6) or 6)
            _liquidity_wait = _FX_DEFER_REASON.get((ccy or "").upper()) == "liquidity"
            _park = getattr(pcfg, "cash_yield_symbol", None) or "the park ETF"
            log.warning("portfolio_suggestion_unfunded_skip", id=suggestion_id, symbol=symbol,
                        ccy=ccy, notional=round(notional_settle),
                        reason=("base cash parked, park venue shut" if _liquidity_wait else "fx"))
            with get_db() as db:
                s = db.query(TradeSuggestion).filter(TradeSuggestion.id == suggestion_id).first()
                if s:
                    s.funding_attempts = (s.funding_attempts or 0) + 1
                    if s.funding_attempts >= max_tries and _liquidity_wait:
                        # Not an FX failure: the euros exist but sit in the park while its venue is
                        # shut. Retire the card without blaming the pair, never stand the name down,
                        # and alert once per half hour instead of once per card. The scan re-creates
                        # the buy once the parker has raised the cash (first European scan).
                        s.status = "expired"
                        s.review_note = (f"Not funded: EUR cash is parked in {_park} and its venue is "
                                         f"shut — raised at the next Xetra session, re-created then")
                        _unfunded_since_alert.append(symbol)
                        if _unfunded_alert_due():
                            try:
                                from src.core.alerts import get_alert_manager
                                _n = len(_unfunded_since_alert)
                                get_alert_manager().critical(
                                    "Portfolio buys waiting for cash",
                                    f"{_n} buy card(s) ({', '.join(_unfunded_since_alert[:8])}"
                                    f"{'…' if _n > 8 else ''}) could not be funded: EUR is parked in "
                                    f"{_park} and its venue is shut. They are re-created once the "
                                    f"parker raises the cash at the next Xetra session.")
                                _unfunded_since_alert.clear()
                            except Exception:
                                pass
                        return "expired"
                    if s.funding_attempts >= max_tries:
                        s.status = "expired"
                        s.review_note = (f"Could not fund {ccy} leg after {s.funding_attempts} "
                                         f"attempts (FX conversion failed) — needs review")
                        # Stand the name down for a day. Without this the next scan re-creates
                        # the same doomed card, and because an unheld name has the biggest gap
                        # it sits at the head of the queue — every pass of that session goes to
                        # it and the names behind it get nothing. Seen coming 2026-10-06: IBKR
                        # refuses any conversion into KRW ("Not allowed to open position in KRW"),
                        # which would have starved Hong Kong and Tokyo through the Asian session.
                        _mark_permission_blocked(symbol, hours=24.0)
                        try:
                            from src.core.alerts import get_alert_manager
                            get_alert_manager().critical(
                                "Portfolio buy unfunded",
                                f"{symbol} ({ccy}) expired after {s.funding_attempts} failed "
                                f"FX-funding attempts. Check FX permission / pair for {ccy}.")
                        except Exception:
                            pass
                        return "expired"
                    s.status = "approved"   # retry next cycle; do not place an unfunded (margin) order
                    s.review_note = (f"Waiting for EUR cash (parked in {_park}, venue shut) — try "
                                     f"{s.funding_attempts}/{max_tries}" if _liquidity_wait else
                                     f"Skipped — could not fund {ccy} leg (try {s.funding_attempts}/"
                                     f"{max_tries}); will retry")
            return "approved"
        order = LimitOrder("BUY", shares, order_price)
        order.tif = "DAY"
        order.outsideRth = _outside_rth_ok(ccy)

        with get_portfolio_lock():
            trade = ib.placeOrder(contract, order)
        # Wait only until IBKR ACKNOWLEDGES the order (Submitted/PreSubmitted) or it reaches a terminal
        # state — a non-marketable limit is SUPPOSED to rest, so acknowledgement, not a fill, is the
        # success condition here. Never cancel from this path. If it is still PendingSubmit when the
        # wait ends, IBKR has not taken the order (see _order_ack_fields).
        # Short wait: an ack is a round-trip, not a fill. The executor re-fires every ~30s, so it must
        # not sit here for a ghost order that will never be acknowledged.
        _ack_states = _ORDER_DONE_STATES + ("Submitted", "PreSubmitted")
        fill_status, _filled = _await_order_outcome(ib, trade, shares, timeout=8.0, until=_ack_states)
        fill_status = fill_status or "Submitted"

        try:
            refresh_portfolio_pending_orders_cache()
        except Exception:
            pass

        _ack = _order_ack_fields(trade)
        if fill_status != "Filled" and (fill_status == "PendingSubmit" or not _ack.get("perm_id")):
            # Unacknowledged after the wait. This is the AZN/ASML/NICE/4385 signature: the order never
            # reached IBKR (perm_id=0), so the stuck-detector later cancels our own ghost and blames the
            # venue. Log the full contract/route so the cause is diagnosable without a live test order.
            log.warning("portfolio_order_not_acknowledged", id=suggestion_id, symbol=symbol,
                        status=fill_status, currency=ccy, limit=order_price,
                        outside_rth=order.outsideRth, **_ack)

        with get_db() as db:
            s = db.query(TradeSuggestion).filter(
                TradeSuggestion.id == suggestion_id).first()
            if s:
                if fill_status == "Filled":
                    s.status = "executed"
                    s.review_note = "Filled"
                elif fill_status in ("Cancelled", "ApiCancelled", "Inactive", "Rejected"):
                    # Terminal non-fill (no trading permission, direct-route block, etc.). REJECT —
                    # do NOT bounce back to 'approved', which made the 30s executor hammer the same
                    # doomed order forever (the AZN/XRO loop). The 2-hourly scan re-creates a fresh
                    # suggestion for still-green names, so genuinely-tradeable names retry at that
                    # cadence; permanently-blocked ones just show their reason and stop churning.
                    s.status = "rejected"
                    s.review_note = f"Order {fill_status} — not placed"
                    if _ack.get("ibkr_messages"):
                        s.review_note += f" — IBKR: {_ack['ibkr_messages']}"
                    # If the rejection is a permission / no-security-definition error (the account
                    # can't trade this exchange yet — e.g. HK/3690), pause the symbol so the scan
                    # stops re-creating doomed suggestions and the daily budget flows to fillable
                    # names. Auto-expires; resumes once perms are granted.
                    if _order_blocked_by_permission(trade):
                        _mark_permission_blocked(symbol)
                        s.review_note = (f"Order {fill_status} — {ccy} not permissioned yet; "
                                         f"paused (auto-retries later, doesn't block budget)")
                else:
                    s.status = "submitted"
                    s.review_note = f"Order {fill_status} — awaiting fill"
        # price = what was actually SENT (tick-snapped), not the suggestion's raw limit. Logging
        # limit_price here misreported every foreign order and masked the tick problem: 6146 showed
        # price=52471.05 in this line while the order carried the snapped 52471.0.
        log.info("portfolio_suggestion_order_placed", id=suggestion_id, symbol=symbol,
                 shares=shares, price=order_price, raw_limit=limit_price,
                 exchange=exch, currency=ccy,
                 order_status=fill_status, perm_id=_ack.get("perm_id"),
                 why_held=_ack.get("why_held"), ibkr_messages=_ack.get("ibkr_messages"))
        return fill_status

    except Exception as e:
        err = str(e) or type(e).__name__
        log.error("portfolio_suggestion_execution_failed", id=suggestion_id,
                  symbol=symbol, error=err)
        with get_db() as db:
            s = db.query(TradeSuggestion).filter(
                TradeSuggestion.id == suggestion_id).first()
            if s:
                s.status = "approved"  # back to approved so it can retry / be visible
                s.review_note = f"Execution failed: {err}"
        return "approved"
