"""Phase 2 (2026-11-04): cash-settled INDEX PUT sleeve — short XSP puts beside the wheel.

Why this exists: the single-name 0-3 DTE wheel finished ITM 33% of the time on names that
move 7-10% in a day and then held the broken stock. SPY breached a 3-day 2.5% put 1% of
the time this year, and a cash-settled European index put (XSP = SPX/10, $100 multiplier,
CBOE, PM-settled) can never become a stock lot. MarsWalk: wheel + sleeve (k=2.0, 1 DTE,
30% of NLV as margin) ≈ 24%/yr over the 6-year replay at 8.8% max DD with deliberately
flat-VIX pricing; sleeve alone 13.5%/yr. Mirrors src/marswalk/engine.py Params.index_put_*.

Lifecycle (own position type `index_put`, never touched by the wheel):
  scan   — at the configured ET times: gates (enabled, VIX, circuit breaker, intraday loss,
           margin usage, buying power, ladder count), spot, σ, strike = spot × (1 − max(floor,
           k·σ·√DTE)) on the 1-point grid, live quote, whatIf margin → contracts, then either
           log the would-be order (dry_run) or sell_index_put + record Trade + Position.
  manage — every 5 min in RTH: stop (ask ≥ stop_mult × credit → buy back) and settlement of
           yesterday's expiries at the index close (realized = premium − intrinsic − fees).
Shares cash and the IBKR margin gates with the wheel; nothing else.
"""
from __future__ import annotations

import math
from datetime import datetime, date, timedelta
from typing import Optional

from src.core.config import get_settings
from src.core.database import get_db
from src.core.logger import get_logger
from src.core.models import Position, Trade, PositionStatus, TradeType, OrderStatus

log = get_logger(__name__)

POSITION_TYPE = "index_put"
WING_TYPE = "index_put_wing"
INDEX_SYMBOLS = ("XSP", "SPX", "SPXW", "NDX", "XND", "RUT")


# ── pure helpers (unit-tested; same arithmetic as the MarsWalk sleeve) ──────────────────
def daily_sigma(closes: list[float], lookback: int = 20) -> Optional[float]:
    """σ of daily log returns over the last `lookback` closes. None on short history."""
    if not closes or len(closes) < 6:
        return None
    win = closes[-(lookback + 1):]
    rets = [math.log(win[i] / win[i - 1]) for i in range(1, len(win)) if win[i - 1] > 0 and win[i] > 0]
    if len(rets) < 5:
        return None
    mu = sum(rets) / len(rets)
    return (sum((r - mu) ** 2 for r in rets) / len(rets)) ** 0.5


def implied_daily_sigma(vix: Optional[float]) -> Optional[float]:
    """VIX (annualised %, e.g. 19.0) → daily σ: VIX/100/√252. None when no reading."""
    if vix is None or vix <= 0:
        return None
    return float(vix) / 100.0 / (252 ** 0.5)


def strike_sigma(realized: Optional[float], vix: Optional[float], source: str = "realized") -> Optional[float]:
    """σ that sets the short strike (Rain 2026-12-02). "realized": trailing σ20. "min_implied":
    min(realised, VIX-implied) so a post-crash lull is priced at today's VIX rather than at the crash
    days still inside the window; falls back to realised when VIX is unavailable."""
    if realized is None:
        return None
    if (source or "realized") != "min_implied":
        return realized
    imp = implied_daily_sigma(vix)
    return realized if imp is None else min(realized, imp)


def index_put_strike(spot: float, sigma: float, *, dte: int, sigma_k: float, otm_floor: float,
                     grid: float = 1.0) -> float:
    """spot × (1 − max(otm_floor, sigma_k × σ × √DTE)), rounded DOWN to the strike grid."""
    otm = max(otm_floor, sigma_k * sigma * math.sqrt(max(dte, 1)))
    raw = spot * (1.0 - otm)
    return math.floor(raw / grid) * grid


def margin_proxy_per_contract(spot: float, strike: float, margin_pct: float = 0.15) -> float:
    """SPAN-like proxy used only when IBKR whatIf is unavailable."""
    return max(margin_pct * spot - (spot - strike), 0.10 * strike) * 100.0


def contracts_for_budget(nlv: float, budget_pct: float, margin_per_contract: float,
                         margin_in_use: float, max_contracts: int) -> int:
    """How many contracts the remaining sleeve budget (budget_pct × NLV − margin already
    used by open sleeve puts) affords at `margin_per_contract`."""
    if nlv <= 0 or margin_per_contract <= 0:
        return 0
    free = budget_pct * nlv - margin_in_use
    return int(max(0, min(max_contracts, math.floor(free / margin_per_contract))))


def settlement_pnl(premium: float, strike: float, settle_px: float, qty: int,
                   commission_total: float = 0.0) -> tuple[float, float]:
    """(intrinsic paid, realized P&L) for a cash-settled short put at `settle_px`."""
    intrinsic = max(0.0, strike - settle_px) * 100.0 * qty
    realized = premium * 100.0 * qty - intrinsic - commission_total
    return round(intrinsic, 2), round(realized, 2)


def wing_strike(short_strike: float, width_pct: float, strikes: list[float] | None = None,
                grid: float = 1.0) -> float:
    """Wing `width_pct` below the short strike, rounded DOWN to the grid / snapped to the chain."""
    raw = short_strike * (1.0 - width_pct)
    k = math.floor(raw / grid) * grid
    if strikes:
        below = [x for x in strikes if x <= k]
        if below:
            k = max(below)
    return k


def spread_max_loss_per_contract(short_strike: float, wing: float, net_credit: float) -> float:
    """Defined-risk max loss per spread contract in dollars: (width − credit) × 100, floor $1."""
    return max((short_strike - wing) - net_credit, 0.01) * 100.0


def credit_ratio(net_credit: float, short_strike: float, wing: float) -> float:
    """Net credit as a share of the spread's max loss: credit / (width − credit). The number a short
    put spread is judged by (colleague's point C, 2026-12-05): over 2005-26 the live strike rule
    breaches 5.4% of the time at 1 DTE / 3.8% at 2 DTE, losing ~27% of the width when it does →
    breakeven ratio ≈ 1.4% (1 DTE) / 1.05% (2 DTE); live fills 11-30…12-04 paid 0.8–1.6%."""
    if not net_credit or net_credit <= 0 or short_strike <= wing:
        return 0.0
    return float(net_credit) / max((short_strike - wing) - net_credit, 0.01)


def credit_ratio_ok(net_credit: float, short_strike: float, wing: float, floor: float) -> bool:
    """True when no floor is set or the credit ratio clears it."""
    if not floor or floor <= 0:
        return True
    return credit_ratio(net_credit, short_strike, wing) >= float(floor)


def contracts_for_max_loss(nlv: float, max_loss_pct: float, max_loss_per_contract: float,
                           loss_in_use: float, max_contracts: int) -> int:
    """How many spreads the remaining max-loss budget (max_loss_pct × NLV − open spreads' max loss)
    affords at `max_loss_per_contract`."""
    if nlv <= 0 or max_loss_per_contract <= 0:
        return 0
    free = max_loss_pct * nlv - loss_in_use
    return int(max(0, min(max_contracts, math.floor(free / max_loss_per_contract))))


def five_day_change(closes: list[float]) -> Optional[float]:
    """SPY's change over the last 5 completed sessions: closes[-1] / closes[-6] − 1 (oldest→newest).
    None when fewer than 6 closes — the caller treats None as 'no cut' (fail-open)."""
    if not closes or len(closes) < 6:
        return None
    try:
        return float(closes[-1]) / float(closes[-6]) - 1.0
    except (TypeError, ZeroDivisionError):
        return None


def selloff_size_factor(change_5d: Optional[float], cut_pct: float, cut_factor: float,
                        pause_pct: float) -> float:
    """Tiered sell-off cut (Rain 2026-11-27). Multiplier on the size of a NEW spread:
    1.0 normally; `cut_factor` once the 5-day change is at or below −cut_pct; 0.0 (no new spread)
    at or below −pause_pct. A tier set to 0 is disabled. None (no data) → 1.0, fail-open.
    Shared by the live scan and the MarsWalk sim so the two cannot drift."""
    if change_5d is None:
        return 1.0
    if pause_pct and pause_pct > 0 and change_5d <= -pause_pct:
        return 0.0
    if cut_pct and cut_pct > 0 and change_5d <= -cut_pct:
        return max(0.0, min(1.0, float(cut_factor)))
    return 1.0


def per_position_max_loss_pct(max_loss_pct: float, max_open: int) -> float:
    """Equal share of the sleeve's max-loss budget for ONE of `max_open` overlapping spreads.
    max_open 1 → the whole budget (unchanged behaviour); 2 at 10% → 5% each."""
    return float(max_loss_pct) / float(max(1, int(max_open or 1)))


def spread_settlement_pnl(net_credit: float, short_strike: float, wing: Optional[float],
                          settle_px: float, qty: int, commission_total: float = 0.0) -> tuple[float, float, float]:
    """(short intrinsic paid, wing payoff received, realized) for a cash-settled put spread."""
    intrinsic = max(0.0, short_strike - settle_px) * 100.0 * qty
    wing_pay = max(0.0, (wing or 0.0) - settle_px) * 100.0 * qty if wing else 0.0
    realized = net_credit * 100.0 * qty - intrinsic + wing_pay - commission_total
    return round(intrinsic, 2), round(wing_pay, 2), round(realized, 2)


_SETTLEMENT_NOTE = "index_put settlement"


def _avg_fill(trade) -> Optional[float]:
    """ib_insync Trade → average fill price, None when nothing filled (or no broker object at all)."""
    try:
        v = float(trade.orderStatus.avgFillPrice or 0.0)
        return v if v > 0 else None
    except Exception:
        return None


def _fill_window(db, pos: Position) -> tuple[Optional[datetime], Optional[datetime]]:
    """The fills that belong to one ledger row: from a minute before it opened until the earlier of
    the next row on the same contract (two spreads can land on one strike) and the end of its expiry
    day — IBKR's expiry processing ($0 fills, or a cash settlement) arrives the next morning and is
    booked by the settlement path itself, never read back as an entry."""
    since = (pos.opened_at - timedelta(seconds=60)) if pos.opened_at else None
    until = None
    if pos.expiry:
        try:
            until = datetime.strptime(str(pos.expiry), "%Y%m%d") + timedelta(days=1)
        except ValueError:
            until = None
    if pos.opened_at:
        nxt = db.query(Position).filter(
            Position.symbol == pos.symbol, Position.position_type == pos.position_type,
            Position.strike == pos.strike, Position.expiry == pos.expiry,
            Position.id != pos.id, Position.opened_at > pos.opened_at,
        ).order_by(Position.opened_at.asc()).first()
        if nxt is not None and nxt.opened_at:
            cut = nxt.opened_at - timedelta(seconds=60)
            until = cut if until is None else min(until, cut)
    return since, until


def leg_fills(db, symbol: str, strike: float, expiry: str, since=None, until=None) -> dict:
    """What IBKR actually did on one leg: FILLED Trade rows at (symbol, strike, expiry) inside
    [since, until), settlement bookings excluded. Dollars — credit: puts sold × 100 × qty, debit: puts
    bought, commission: signed as IBKR reports it; n: fill rows with a price (IBKR's $0 expiry fills
    count for nothing). trade_sync rewrites the scan's own SUBMITTED row with the fill, so this is the
    same ledger the dashboard's sleeve row and the fill-closed shorts already use."""
    q = db.query(Trade).filter(Trade.symbol == symbol, Trade.strike == strike, Trade.expiry == expiry,
                               Trade.order_status == OrderStatus.FILLED)
    if since is not None:
        q = q.filter(Trade.created_at >= since)
    if until is not None:
        q = q.filter(Trade.created_at < until)
    credit = debit = commission = 0.0
    n = 0
    for t in q.all():
        if (t.notes or "").startswith(_SETTLEMENT_NOTE):
            continue
        if t.trade_type not in (TradeType.SELL_PUT, TradeType.BUY_PUT):
            continue
        qty = int(t.quantity or 0)
        px = float(t.fill_price if t.fill_price is not None else (t.premium or 0.0))
        dollars = px * 100.0 * qty
        if t.trade_type == TradeType.SELL_PUT:
            credit += dollars
        else:
            debit += dollars
        commission += float(t.commission or 0.0)
        if px > 0 and qty > 0:
            n += 1
    return {"credit": round(credit, 2), "debit": round(debit, 2), "commission": round(commission, 2), "n": n}


def settle_wing_row(db, wp: Position, settle_px: float, trade_note: Optional[str] = None) -> tuple[float, float]:
    """Close one long-wing row at settlement: payoff max(0, wing − settle) × 100 × qty; realized = payoff −
    what IBKR's fills say the wing cost (the quoted ask only when no fill row exists) − commissions.
    With `trade_note` a payoff Trade row is written when the payoff is positive. Returns (payoff, realized)."""
    qty = max(int(wp.quantity or 1), 1)
    wing_pay = round(max(0.0, float(wp.strike or 0.0) - float(settle_px)) * 100.0 * qty, 2)
    fills = leg_fills(db, wp.symbol, wp.strike, wp.expiry, *_fill_window(db, wp))
    paid = (fills["debit"] - fills["credit"]) if fills["n"] else float(wp.entry_premium or 0.0) * 100.0 * qty
    if trade_note is not None and wing_pay > 0:
        db.add(Trade(position_id=wp.id, symbol=wp.symbol, trade_type=TradeType.SELL_PUT, strike=wp.strike,
                     expiry=wp.expiry, premium=wing_pay / (100 * qty), quantity=qty, fill_price=wing_pay / (100 * qty),
                     commission=0.0, order_status=OrderStatus.FILLED,
                     notes=f"{_SETTLEMENT_NOTE} wing payoff at {settle_px:.2f} (${wing_pay:,.0f}){trade_note}"))
    wp.status = PositionStatus.CLOSED if wing_pay > 0 else PositionStatus.EXPIRED
    wp.closed_at = datetime.utcnow()
    wp.realized_pnl = round(wing_pay - paid - fills["commission"], 2)
    return wing_pay, wp.realized_pnl


def settle_spread(db, pos: Position, wing: Optional[float], settle_px: float, log_fn=None) -> tuple[float, float, float]:
    """Book the cash settlement of one short index put and its wing. Every Position row carries ITS OWN
    leg's P&L, read from IBKR's fills (`leg_fills`; the quoted entry premium only when no fill row exists,
    e.g. a dry-run ledger): short = premium received − intrinsic − commissions; wing = payoff − premium
    paid − commissions. Returns (intrinsic, wing payoff, realized of the whole spread).

    Until 2026-12-18 the short row held the spread's NET credit while the wing row still charged its own
    debit, so a wing bought for $21 cost the ledger $42; spreads trade_sync had already CLOSED from IBKR's
    $0 expiry fill were booked gross from the fills and escaped it. Quotes stood in for fills and no
    commission was ever booked. Eight settled spreads: fills +$666, ledger +$574."""
    qty = max(int(pos.quantity or 1), 1)
    intrinsic = round(max(0.0, float(pos.strike or 0.0) - float(settle_px)) * 100.0 * qty, 2)
    fills = leg_fills(db, pos.symbol, pos.strike, pos.expiry, *_fill_window(db, pos))
    gross = (fills["credit"] - fills["debit"]) if fills["n"] else float(pos.entry_premium or 0.0) * 100.0 * qty
    short_realized = round(gross - intrinsic - fills["commission"], 2)
    db.add(Trade(position_id=pos.id, symbol=pos.symbol, trade_type=TradeType.BUY_PUT,
                 strike=pos.strike, expiry=pos.expiry, premium=intrinsic / (100 * qty), quantity=pos.quantity,
                 fill_price=intrinsic / (100 * qty), commission=0.0, order_status=OrderStatus.FILLED,
                 notes=f"{_SETTLEMENT_NOTE} at {settle_px:.2f} (intrinsic ${intrinsic:,.0f})"))
    wing_pay = 0.0
    wing_realized = 0.0
    if wing:
        wing_pay = round(max(0.0, float(wing) - float(settle_px)) * 100.0 * qty, 2)
        db.add(Trade(position_id=pos.id, symbol=pos.symbol, trade_type=TradeType.SELL_PUT,
                     strike=wing, expiry=pos.expiry, premium=wing_pay / (100 * qty), quantity=pos.quantity,
                     fill_price=wing_pay / (100 * qty), commission=0.0, order_status=OrderStatus.FILLED,
                     notes=f"{_SETTLEMENT_NOTE} wing payoff at {settle_px:.2f} (${wing_pay:,.0f})"))
        for wp in db.query(Position).filter(
                Position.symbol == pos.symbol, Position.position_type == WING_TYPE,
                Position.strike == wing, Position.expiry == pos.expiry,
                Position.status == PositionStatus.OPEN).all():
            wing_realized += settle_wing_row(db, wp, settle_px)[1]
    pos.status = PositionStatus.CLOSED if intrinsic > 0 else PositionStatus.EXPIRED
    pos.closed_at = datetime.utcnow()
    pos.realized_pnl = short_realized
    realized = round(short_realized + wing_realized, 2)
    if log_fn:
        log_fn("index_put_settled", symbol=pos.symbol, strike=pos.strike, wing=wing, expiry=pos.expiry,
               settle=settle_px, intrinsic=intrinsic, wing_payoff=wing_pay, realized=realized,
               short_realized=short_realized, wing_realized=round(wing_realized, 2),
               commissions=fills["commission"], from_fills=bool(fills["n"]))
    return intrinsic, wing_pay, realized


def close_on_date(rows, expiry: str) -> Optional[float]:
    """The close of the row whose date is `expiry` (YYYYMMDD or YYYY-MM-DD); None when that day
    is not in `rows` (FMP historical-price-eod/full rows: {"date": "YYYY-MM-DD", "close": ...}).
    Matched by DATE, never by position — see IndexPutSeller._settlement_price."""
    want = expiry.replace("-", "")
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if str(r.get("date", ""))[:10].replace("-", "") == want and r.get("close") is not None:
            try:
                return float(r["close"])
            except (TypeError, ValueError):
                return None
    return None


def latest_close(rows) -> Optional[float]:
    """Close of the newest dated row, whatever order FMP returned them in."""
    best = None
    for r in rows or []:
        if isinstance(r, dict) and r.get("close") is not None and r.get("date"):
            if best is None or str(r["date"]) > str(best["date"]):
                best = r
    try:
        return float(best["close"]) if best else None
    except (TypeError, ValueError):
        return None


def fetch_spy_dated(days: int = 14) -> list:
    """Dated SPY daily bars for the last `days` calendar days (FMP, fail-safe → [])."""
    try:
        from src.portfolio.fmp import _get
        today = date.today()
        data = _get("historical-price-eod/full", "SPY",
                    {"from": (today - timedelta(days=days)).isoformat(), "to": today.isoformat()})
        return data if isinstance(data, list) else []
    except Exception:
        return []


def stop_triggered(ask: Optional[float], credit: float, stop_mult: float) -> bool:
    if not ask or ask <= 0 or credit <= 0 or stop_mult <= 0:
        return False
    return ask >= stop_mult * credit


def chain_strikes(spot: float, strikes: list[float], max_otm: float) -> list[float]:
    """Listed strikes from the money down to spot × (1 − max_otm), descending. Empty on no spot."""
    if not spot or spot <= 0 or not strikes:
        return []
    lo = spot * (1.0 - max_otm)
    return sorted((float(k) for k in strikes if lo <= k <= spot), reverse=True)


def append_jsonl(path, row: dict) -> None:
    import json
    from pathlib import Path
    pth = Path(path)
    pth.parent.mkdir(parents=True, exist_ok=True)
    with pth.open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def read_jsonl(path) -> list[dict]:
    import json
    from pathlib import Path
    pth = Path(path)
    if not pth.exists():
        return []
    rows = []
    for line in pth.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def settle_orphan_wings(db, today_yyyymmdd: str, settle_px_for, log_fn=None) -> list[str]:
    """Settle long wings whose short leg is no longer OPEN/EXPIRED (2026-12-07 incident).

    IBKR books a worthless expiry as a $0 fill on BOTH legs (06:17 UTC the next morning). trade_sync
    knows the short leg's type and marked it CLOSED from that fill; it does not know WING_TYPE, and the
    settlement loop in manage() only reaches a wing THROUGH an OPEN/EXPIRED short. The 2026-12-04
    696P wing therefore sat OPEN with its cost unrealised. This sweep books every past-expiry OPEN wing
    on its own: payoff max(0, wing − settle) × 100 × qty, realized = payoff − what the fills say it cost
    − commissions (settle_wing_row).
    `settle_px_for(expiry) -> float | None`; a missing price leaves the wing for the next pass."""
    acted: list[str] = []
    wings = db.query(Position).filter(
        Position.position_type == WING_TYPE,
        Position.status == PositionStatus.OPEN,
    ).all()
    for wp in wings:
        if not wp.expiry or wp.expiry >= today_yyyymmdd:
            continue
        live_short = db.query(Position).filter(
            Position.symbol == wp.symbol, Position.position_type == POSITION_TYPE,
            Position.expiry == wp.expiry,
            Position.status.in_([PositionStatus.OPEN, PositionStatus.EXPIRED]),
        ).first()
        if live_short is not None:
            continue            # the normal path settles this wing together with its short
        settle_px = settle_px_for(wp.expiry)
        if settle_px is None:
            if log_fn:
                log_fn("index_put_orphan_wing_price_missing", symbol=wp.symbol, strike=wp.strike, expiry=wp.expiry)
            continue
        wing_pay, _realized = settle_wing_row(db, wp, settle_px, trade_note=" [orphan sweep]")
        if log_fn:
            log_fn("index_put_orphan_wing_settled", symbol=wp.symbol, strike=wp.strike, expiry=wp.expiry,
                   settle=settle_px, wing_payoff=wing_pay, realized=wp.realized_pnl)
        acted.append(f"settle wing {wp.strike}")
    if acted:
        db.commit()
    return acted


def unsettled_expiries(rows: list[dict], today_yyyymmdd: str) -> list[str]:
    """Expiries that have chain rows, are past, and have no settle row yet."""
    have = {r["expiry"] for r in rows if r.get("type") == "chain" and r.get("expiry")}
    done = {r["expiry"] for r in rows if r.get("type") == "settle" and r.get("expiry")}
    return sorted(e for e in have - done if e < today_yyyymmdd)


def third_friday(y: int, m: int) -> date:
    d = date(y, m, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7 + 14)


def pick_monthly_expiry(expirations: list[str], today: date, min_dte: int = 7) -> Optional[str]:
    """The CBOE PUT roll: this month's 3rd Friday unless it is closer than `min_dte` calendar days (then
    next month's). Returns the listed expiry on that Friday, or the nearest listed one up to 3 days
    earlier (a holiday Friday lists Thursday). None when the chain has nothing there."""
    tf = third_friday(today.year, today.month)
    if (tf - today).days < min_dte:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        tf = third_friday(y, m)
    lo, hi = (tf - timedelta(days=3)).strftime("%Y%m%d"), tf.strftime("%Y%m%d")
    cands = [e for e in expirations if lo <= e <= hi]
    return max(cands) if cands else None


def atm_strike(spot: float, strikes: list[float] | None) -> float:
    """Highest listed strike at or below spot (PUT methodology); 1-point grid when the chain is unknown."""
    if strikes:
        below = [k for k in strikes if k <= spot]
        if below:
            return float(max(below))
    return float(int(spot))


def contracts_cash_secured(nlv: float, strike: float, notional_mult: float = 1.0, max_contracts: int = 50) -> int:
    """Fully collateralised sizing: notional_mult × NLV / (strike × 100), whole contracts, capped."""
    if not nlv or nlv <= 0 or not strike or strike <= 0:
        return 0
    return max(0, min(int(notional_mult * nlv / (strike * 100.0)), int(max_contracts)))


def monthly_roll_slot_free(expiry: Optional[str], today: date, now_et: datetime, afternoon_from_et: str = "12:00") -> bool:
    """A monthly put expiring TODAY no longer blocks the next sale once the afternoon scan runs: it settles
    at tonight's close, and the PUT index sells the new month on expiry day too."""
    if not expiry or expiry != today.strftime("%Y%m%d"):
        return False
    hh, mm = [int(x) for x in str(afternoon_from_et or "12:00").split(":")]
    return (now_et.hour, now_et.minute) >= (hh, mm)


def pick_expiry(expirations: list[str], today: date, dte: int) -> Optional[str]:
    """The expiry `dte` trading days out (Mon-Fri; holidays ignored — the chain only lists
    real expiries, so the next listed one at/after the target date is taken)."""
    target = today
    steps = 0
    while steps < dte:
        target += timedelta(days=1)
        if target.weekday() < 5:
            steps += 1
    tgt = target.strftime("%Y%m%d")
    for e in expirations:
        if e >= tgt:
            return e
    return None


# ── 2026-11-25: US session guard ───────────────────────────────────────────────────────────────
# The scan job fires every weekday at 10:10 / 14:10 ET and the stop every 5 min 9-16 ET, through
# holidays and 13:00 half-days. A DAY order placed into a closed session rests to the NEXT open with
# a stale strike and limit. Pure and tested; the IBKR calendar overlay (portfolio side's
# venue_hours, read only) is consulted when the process has one — closed if EITHER source says so.
US_INDEX_HOLIDAYS = {
    # NYSE / CBOE full-day closures, observed dates
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
    date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31),
    date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
US_INDEX_EARLY_CLOSE = {date(2026, 11, 27): (13, 0), date(2026, 12, 24): (13, 0), date(2027, 11, 26): (13, 0)}
US_INDEX_OPEN = (9, 30)
US_INDEX_CLOSE = (16, 0)
LAST_ENTRY_MIN_BEFORE_CLOSE = 20


def us_index_session(now_et: datetime, *, entry: bool = False) -> tuple[bool, str]:
    """(open, reason) for the US index-option session at `now_et` (Eastern wall clock, naive or
    aware). `entry=True` also refuses the last LAST_ENTRY_MIN_BEFORE_CLOSE minutes: a new spread
    with no time to be worked is not worth placing."""
    d = now_et.date()
    if d.weekday() >= 5:
        return False, "weekend"
    if d in US_INDEX_HOLIDAYS:
        return False, f"US holiday {d.isoformat()}"
    ch, cm = US_INDEX_EARLY_CLOSE.get(d, US_INDEX_CLOSE)
    mins = now_et.hour * 60 + now_et.minute
    if mins < US_INDEX_OPEN[0] * 60 + US_INDEX_OPEN[1]:
        return False, "before the 09:30 ET open"
    close_min = ch * 60 + cm
    if mins >= close_min:
        return False, f"after the {ch:02d}:{cm:02d} ET close"
    if entry and mins >= close_min - LAST_ENTRY_MIN_BEFORE_CLOSE:
        return False, f"within {LAST_ENTRY_MIN_BEFORE_CLOSE} min of the {ch:02d}:{cm:02d} ET close"
    return True, ""


def us_index_session_now(*, entry: bool = False) -> tuple[bool, str]:
    """`us_index_session` at the current Eastern time, then the IBKR calendar overlay when present."""
    import pytz
    now = datetime.now(pytz.timezone("US/Eastern"))
    ok, why = us_index_session(now, entry=entry)
    if not ok:
        return ok, why
    try:
        from src.portfolio.venue_hours import overlay_sessions   # read-only; filled by the portfolio side
        ov = overlay_sessions("USD", now)
        if ov is not None and not any(a <= now < b for a, b in ov):
            return False, "IBKR calendar: US venue closed now"
    except Exception:
        pass
    return True, ""


# ── the live seller ─────────────────────────────────────────────────────────────────────
class IndexPutSeller:
    def __init__(self, risk=None):
        self.cfg = get_settings().index_puts
        self.risk = risk

    @property
    def monthly(self) -> bool:
        """PUT-index shape (mode monthly_atm) — read from cfg each time so tests that swap cfg see it."""
        return str(getattr(self.cfg, "mode", "spread") or "spread") == "monthly_atm"

    # -- state helpers
    def _open_positions(self, db) -> list[Position]:
        return db.query(Position).filter(
            Position.status == PositionStatus.OPEN,
            Position.position_type == POSITION_TYPE,
        ).all()

    def _nlv(self) -> Optional[float]:
        try:
            from src.broker.account import get_account_summary
            summ = get_account_summary()
            v = (summ.get("net_liquidation_usd") or summ.get("net_liquidation")) if isinstance(summ, dict) \
                else (getattr(summ, "net_liquidation_usd", None) or getattr(summ, "net_liquidation", None))
            return float(v) if v else None
        except Exception as e:
            log.warning("index_put_nlv_unavailable", error=str(e))
            return None

    def _gates(self) -> tuple[bool, str]:
        """Reuse the wheel's account-level gates; none of the per-name ones."""
        if not self.cfg.enabled:
            return False, "disabled"
        sess_ok, sess_why = us_index_session_now(entry=True)
        if not sess_ok:
            return False, f"session: {sess_why}"
        if self.risk is None:
            return True, ""
        # monthly_atm (PUT-index shape): no VIX ceiling, no breaker, no intraday halt — the index sells
        # through every shock; only the account's buying power can stop it
        gates = ("check_buying_power",) if self.monthly else (
            "check_vix_gate", "check_daily_circuit_breaker", "check_intraday_loss",
            "check_margin_usage", "check_buying_power")
        for name in gates:
            fn = getattr(self.risk, name, None)
            if fn is None:
                continue
            try:
                chk = fn()
            except Exception as e:
                log.warning("index_put_gate_error", gate=name, error=str(e))
                continue
            if not chk.allowed:
                return False, f"{name}: {chk.reason}"
        try:
            vix = self.risk.get_regime().vix if hasattr(self.risk, "get_regime") else None
        except Exception:
            vix = None
        if not self.monthly and vix is not None and vix > self.cfg.vix_max:
            return False, f"VIX {vix:.1f} > {self.cfg.vix_max}"
        return True, ""

    # -- scan
    _spy_5d_cache: tuple[str, Optional[float]] | None = None

    def _spy_change_5d(self) -> Optional[float]:
        """SPY's change over the last 5 COMPLETED sessions from dated FMP rows (today's partial bar is
        dropped — the 10:10 scan must not see the morning as a finished day). Cached per calendar day.
        None on any failure → the cut stays off (fail-open) and a warning is logged."""
        today = date.today().isoformat()
        if self._spy_5d_cache and self._spy_5d_cache[0] == today:
            return self._spy_5d_cache[1]
        chg: Optional[float] = None
        try:
            from src.portfolio.fmp import _get
            start = (date.today() - timedelta(days=21)).isoformat()
            rows = _get("historical-price-eod/full", "SPY", {"from": start, "to": today}) or []
            done = sorted((r["date"], float(r["close"])) for r in rows
                          if isinstance(r, dict) and r.get("close") is not None and str(r.get("date", ""))[:10] < today)
            chg = five_day_change([c for _d, c in done])
            if chg is None:
                log.warning("index_put_spy_5d_unavailable", bars=len(done))
        except Exception as e:
            log.warning("index_put_spy_5d_failed", error=str(e))
        self._spy_5d_cache = (today, chg)
        return chg

    def dte_for(self, now_et: Optional[datetime] = None) -> int:
        """Trading days to expiry for THIS scan: `afternoon_dte` at/after `afternoon_from_et` ET, else `dte`
        (Rain 2026-12-01: the 14:10 scan sells the 2-DTE expiry; 0 keeps one dte for every scan)."""
        pm = int(getattr(self.cfg, "afternoon_dte", 0) or 0)
        if pm <= 0:
            return int(self.cfg.dte)
        if now_et is None:
            import pytz
            now_et = datetime.now(pytz.timezone("US/Eastern"))
        hh, mm = [int(x) for x in str(getattr(self.cfg, "afternoon_from_et", "12:00")).split(":")]
        return pm if (now_et.hour, now_et.minute) >= (hh, mm) else int(self.cfg.dte)

    def scan(self) -> dict | None:
        """One scan: returns the decision dict (also logged), or None when nothing to do."""
        ok, why = self._gates()
        blocked_by = None
        if not ok:
            if not self.cfg.enabled or not self.cfg.dry_run:
                log.info("index_put_scan_blocked", reason=why)
                return None
            # dry-run observes THROUGH the gates: price the trade it would have made and say
            # which gate would have stopped it, so a breaker week still produces data
            blocked_by = why
            log.info("index_put_scan_gate_would_block", reason=why)
        if self.monthly:
            return self._scan_monthly(blocked_by)
        from src.broker.market_data import (get_index_spot, get_index_option_params,
                                            get_index_option_quote)
        from src.broker.orders import get_whatif_margin_index, sell_index_put, buy_index_put_open
        from src.portfolio.fmp import get_price_history

        with get_db() as db:
            open_puts = self._open_positions(db)
            if len(open_puts) >= self.cfg.max_open:
                log.info("index_put_scan_ladder_full", open=len(open_puts), max_open=self.cfg.max_open)
                return None

            spot = get_index_spot(self.cfg.symbol, self.cfg.exchange)
            if not spot:
                log.warning("index_put_no_spot", symbol=self.cfg.symbol)
                return None
            closes = get_price_history("SPY", int(self.cfg.sigma_lookback * 1.6) + 15) or []
            sigma_realized = daily_sigma(closes, self.cfg.sigma_lookback)
            if sigma_realized is None:
                log.warning("index_put_no_sigma", bars=len(closes))
                return None
            try:
                vix_now = getattr(self.risk.get_regime(), "vix", None) if self.risk else None
            except Exception:
                vix_now = None
            sigma = strike_sigma(sigma_realized, vix_now, getattr(self.cfg, "sigma_source", "realized"))
            if sigma != sigma_realized:
                log.info("index_put_sigma_implied_used", realized=round(sigma_realized, 5), used=round(sigma, 5),
                         vix=vix_now, source=self.cfg.sigma_source)
            exps, strikes, _cid = get_index_option_params(self.cfg.symbol, self.cfg.exchange)
            dte = self.dte_for()
            expiry = pick_expiry(exps, date.today(), dte)
            if not expiry:
                log.warning("index_put_no_expiry", have=len(exps))
                return None
            strike = index_put_strike(spot, sigma, dte=dte, sigma_k=self.cfg.sigma_k,
                                      otm_floor=self.cfg.otm_floor)
            if strikes:
                below = [k for k in strikes if k <= strike]
                if below:
                    strike = max(below)
            self._log_chain(expiry, spot, sigma, strikes)
            bid, ask, con_id = get_index_option_quote(self.cfg.symbol, expiry, strike, "P",
                                                      self.cfg.exchange, self.cfg.trading_class)
            if not bid or bid < self.cfg.min_bid:
                log.info("index_put_bid_too_small", strike=strike, expiry=expiry, bid=bid)
                return None
            nlv = self._nlv()
            if not nlv:
                return None
            wing = None; wing_bid = wing_ask = None; wing_con = None
            net_credit = bid
            if self.cfg.spread_enabled:
                wing = wing_strike(strike, self.cfg.spread_width_pct, strikes)
                wing_bid, wing_ask, wing_con = get_index_option_quote(
                    self.cfg.symbol, expiry, wing, "P", self.cfg.exchange, self.cfg.trading_class)
                if not wing_ask or wing_ask <= 0:
                    log.info("index_put_wing_no_quote", wing=wing, expiry=expiry)
                    return None
                net_credit = bid - wing_ask
                if net_credit < self.cfg.min_net_credit:
                    log.info("index_put_net_credit_too_small", strike=strike, wing=wing, bid=bid,
                             wing_ask=wing_ask, net_credit=round(net_credit, 2))
                    return None
                # Credit / max-loss floor (2026-12-05): sell only when the market pays more than the
                # historical breach cost of this strike rule — per scan, since 1 DTE breaches more.
                ratio_floor = (float(getattr(self.cfg, "min_credit_ratio_afternoon", 0.0) or 0.0)
                               if dte >= 2 else float(getattr(self.cfg, "min_credit_ratio", 0.0) or 0.0))
                if not credit_ratio_ok(net_credit, strike, wing, ratio_floor):
                    log.info("index_put_credit_ratio_too_small", strike=strike, wing=wing, dte=dte,
                             net_credit=round(net_credit, 2), ratio=round(credit_ratio(net_credit, strike, wing), 4),
                             floor=ratio_floor)
                    return None
                ml_pc = spread_max_loss_per_contract(strike, wing, net_credit)
                in_use = sum(spread_max_loss_per_contract(p.strike, self._wing_of(db, p) or p.strike,
                                                          self._net_credit_of(db, p)) * p.quantity for p in open_puts)
                # max_loss_pct is the SLEEVE total; each of the max_open overlapping spreads gets an equal
                # share (Rain 2026-11-25: two open spreads at 10% = 5% each, daily cadence like the sim)
                qty = min(contracts_for_max_loss(nlv, self.cfg.max_loss_pct, ml_pc, in_use, self.cfg.max_contracts),
                          contracts_for_max_loss(nlv, per_position_max_loss_pct(self.cfg.max_loss_pct, self.cfg.max_open),
                                                 ml_pc, 0.0, self.cfg.max_contracts))
                margin_pc = ml_pc; m1 = None
            else:
                m1 = get_whatif_margin_index(self.cfg.symbol, expiry, strike, 1, bid,
                                             self.cfg.exchange, self.cfg.trading_class)
                margin_pc = m1 if m1 else margin_proxy_per_contract(spot, strike, self.cfg.margin_pct_fallback)
                in_use = sum(margin_proxy_per_contract(spot, p.strike, self.cfg.margin_pct_fallback) * p.quantity
                             for p in open_puts)
                qty = contracts_for_budget(nlv, self.cfg.budget_pct, margin_pc, in_use, self.cfg.max_contracts)
            # Tiered sell-off cut (Rain 2026-11-27): half size after a −3% week, nothing after −5%.
            chg5 = self._spy_change_5d()
            size_factor = selloff_size_factor(chg5, self.cfg.selloff_cut_5d_pct, self.cfg.selloff_cut_factor,
                                              self.cfg.selloff_pause_5d_pct)
            if size_factor < 1.0:
                before = qty
                qty = int(qty * size_factor)
                log.info("index_put_selloff_cut", spy_change_5d=round(chg5 * 100, 2) if chg5 is not None else None,
                         size_factor=size_factor, qty_before=before, qty=qty)
            # Total worst-case cap (Rain 2026-11-11): the sleeve never goes past the book's dome.
            wc_note = None
            if self.risk is not None and hasattr(self.risk, "worst_case_headroom"):
                try:
                    from src.core.config import get_settings as _gs
                    from src.strategy.worst_case import contracts_within
                    try:
                        room, _snap = self.risk.worst_case_headroom(scope="index")   # own carve-out (2026-11-20)
                    except TypeError:
                        room, _snap = self.risk.worst_case_headroom()
                    if room is not None:
                        wc = _gs().worst_case_cap
                        per = (max((strike - wing) - net_credit, 0.0) * 100) if wing else (strike * 100 * wc.index_gap)
                        q_wc = contracts_within(room, per, qty)
                        if q_wc < qty:
                            wc_note = f"worst_case_cap {qty}->{q_wc} (headroom ${room:,.0f}, per ${per:,.0f})"
                            qty = q_wc
                except Exception as e:
                    log.warning("index_put_worst_case_error", error=str(e))
            decision = {
                "symbol": self.cfg.symbol, "expiry": expiry, "dte": dte, "strike": strike, "spot": round(spot, 2),
                "sigma_daily": round(sigma, 5), "otm_pct": round((1 - strike / spot) * 100, 2),
                "bid": bid, "ask": ask, "wing": wing, "wing_ask": wing_ask,
                "net_credit": round(net_credit, 2),
                "max_loss_or_margin_per_contract": round(margin_pc, 0),
                "sizing": ("max_loss" if wing else ("whatif" if m1 else "proxy")), "nlv": round(nlv, 0),
                "qty": qty, "dry_run": self.cfg.dry_run, "blocked_by": blocked_by, "worst_case": wc_note,
                "spy_change_5d": round(chg5 * 100, 2) if chg5 is not None else None, "size_factor": size_factor,
            }
            if size_factor <= 0.0:
                log.info("index_put_selloff_pause", **decision)
                return decision
            if qty <= 0:
                log.info("index_put_no_budget", **decision)
                return decision
            if self.cfg.dry_run or blocked_by:
                log.info("index_put_DRY_RUN_would_sell", **decision)
                return decision

            now = datetime.utcnow()
            if wing:
                # wing FIRST: defined risk exists before the short put is ever on
                wtrade = buy_index_put_open(self.cfg.symbol, expiry, wing, qty, wing_ask,
                                            self.cfg.exchange, self.cfg.trading_class, wing_con)
                if not wtrade:
                    log.warning("index_put_wing_not_placed", **decision)
                    return decision
                from src.strategy.fx_treasury import _wait_fill
                from src.broker.connection import get_ib
                status, _f = _wait_fill(get_ib(), wtrade, 20.0)
                if status != "Filled":
                    log.warning("index_put_wing_not_filled_short_skipped", status=status, **decision)
                    # keep the wing: it is a cheap long; it is recorded so manage() settles it
                wing_fill = _avg_fill(wtrade) or wing_ask      # the ledger carries what was paid, not the quote
                db.add(Trade(position_id=None, symbol=self.cfg.symbol, trade_type=TradeType.BUY_PUT,
                             strike=wing, expiry=expiry, premium=wing_fill, quantity=qty, fill_price=wing_fill,
                             commission=0.0, order_id=wtrade.order.orderId, order_status=OrderStatus.SUBMITTED,
                             notes=f"index_put wing (long) under {strike}P"))
                db.add(Position(symbol=self.cfg.symbol, status=PositionStatus.OPEN, position_type=WING_TYPE,
                                strike=wing, expiry=expiry, entry_premium=wing_fill, cost_basis=None,
                                wheel_exit_mode=False, quantity=qty, total_premium_collected=0.0,
                                realized_pnl=0.0, unrealized_pnl=0.0, is_wheel=False, opened_at=now))
                db.commit()
                if status != "Filled":
                    return decision

            trade = sell_index_put(self.cfg.symbol, expiry, strike, qty, bid,
                                   self.cfg.exchange, self.cfg.trading_class, con_id)
            if not trade:
                return decision
            db.add(Trade(position_id=None, symbol=self.cfg.symbol, trade_type=TradeType.SELL_PUT,
                         strike=strike, expiry=expiry, premium=bid, quantity=qty, fill_price=bid,
                         commission=0.0, order_id=trade.order.orderId, order_status=OrderStatus.SUBMITTED,
                         bid_at_entry=bid, ask_at_entry=ask, mid_at_entry=(bid + ask) / 2 if ask else bid,
                         notes=f"index_put sleeve: spot {spot:.2f} σ {sigma:.4f} otm {decision['otm_pct']}%"
                               + (f" wing {wing}" if wing else "")))
            # Each ledger row carries ITS OWN leg (2026-12-18): the short's premium here, the wing's debit on
            # the wing row; the spread's net credit is _net_credit_of(). Booking the NET credit here while
            # the wing row charged its debit again understated every settled spread by one wing.
            db.add(Position(symbol=self.cfg.symbol, status=PositionStatus.OPEN, position_type=POSITION_TYPE,
                            strike=strike, expiry=expiry, entry_premium=bid, cost_basis=wing,
                            wheel_exit_mode=False, quantity=qty, total_premium_collected=bid * 100 * qty,
                            realized_pnl=0.0, unrealized_pnl=0.0, is_wheel=False, opened_at=now))
            db.commit()
            log.info("index_put_sold", order_id=trade.order.orderId, **decision)
            return decision

    def _scan_monthly(self, blocked_by: Optional[str]) -> dict | None:
        """PUT-index shape (Rain 2026-12-04): one ATM put, this/next month's 3rd Friday, contracts =
        monthly_notional_mult × NLV / (strike × 100). No wing, no stop, no cut, no VIX gate, no worst-case
        clamp (the instrument IS 1× the account by design — the −37% drawdown was accepted when chosen)."""
        from src.broker.market_data import get_index_spot, get_index_option_params, get_index_option_quote
        from src.broker.orders import sell_index_put
        import pytz
        now_et = datetime.now(pytz.timezone("US/Eastern"))
        today = date.today()
        with get_db() as db:
            still_open = [p for p in self._open_positions(db)
                          if not monthly_roll_slot_free(p.expiry, today, now_et, getattr(self.cfg, "afternoon_from_et", "12:00"))]
            if still_open:
                log.info("index_put_monthly_position_open",
                         open=[(p.strike, p.expiry, p.quantity) for p in still_open])
                return None
            spot = get_index_spot(self.cfg.symbol, self.cfg.exchange)
            if not spot:
                log.warning("index_put_no_spot", symbol=self.cfg.symbol)
                return None
            exps, strikes, _cid = get_index_option_params(self.cfg.symbol, self.cfg.exchange)
            expiry = pick_monthly_expiry(exps, today, int(getattr(self.cfg, "monthly_min_dte", 7) or 7))
            if not expiry:
                log.warning("index_put_no_monthly_expiry", have=len(exps))
                return None
            strike = atm_strike(spot, strikes)
            bid, ask, con_id = get_index_option_quote(self.cfg.symbol, expiry, strike, "P",
                                                      self.cfg.exchange, self.cfg.trading_class)
            if not bid or bid < self.cfg.min_bid:
                log.info("index_put_bid_too_small", strike=strike, expiry=expiry, bid=bid)
                return None
            nlv = self._nlv()
            if not nlv:
                return None
            mult = float(getattr(self.cfg, "monthly_notional_mult", 1.0) or 1.0)
            qty = contracts_cash_secured(nlv, strike, mult, self.cfg.max_contracts)
            dte = (datetime.strptime(expiry, "%Y%m%d").date() - today).days
            decision = {
                "mode": "monthly_atm", "symbol": self.cfg.symbol, "expiry": expiry, "dte_calendar": dte,
                "strike": strike, "spot": round(spot, 2), "otm_pct": round((1 - strike / spot) * 100, 2),
                "bid": bid, "ask": ask, "nlv": round(nlv, 0), "notional_mult": mult,
                "notional": round(strike * 100 * qty, 0), "qty": qty, "dry_run": self.cfg.dry_run,
                "blocked_by": blocked_by,
            }
            if qty <= 0:
                log.info("index_put_no_budget", **decision)
                return decision
            if self.cfg.dry_run or blocked_by:
                log.info("index_put_DRY_RUN_would_sell", **decision)
                return decision
            trade = sell_index_put(self.cfg.symbol, expiry, strike, qty, bid,
                                   self.cfg.exchange, self.cfg.trading_class, con_id)
            if not trade:
                return decision
            now = datetime.utcnow()
            db.add(Trade(position_id=None, symbol=self.cfg.symbol, trade_type=TradeType.SELL_PUT,
                         strike=strike, expiry=expiry, premium=bid, quantity=qty, fill_price=bid,
                         commission=0.0, order_id=trade.order.orderId, order_status=OrderStatus.SUBMITTED,
                         bid_at_entry=bid, ask_at_entry=ask, mid_at_entry=(bid + ask) / 2 if ask else bid,
                         notes=f"index_put monthly_atm: spot {spot:.2f} atm {strike} x{mult:g} NLV"))
            db.add(Position(symbol=self.cfg.symbol, status=PositionStatus.OPEN, position_type=POSITION_TYPE,
                            strike=strike, expiry=expiry, entry_premium=bid, cost_basis=None,
                            wheel_exit_mode=False, quantity=qty, total_premium_collected=bid * 100 * qty,
                            realized_pnl=0.0, unrealized_pnl=0.0, is_wheel=False, opened_at=now))
            db.commit()
            log.info("index_put_sold", order_id=trade.order.orderId, **decision)
            return decision

    def _wing_of(self, db, short_pos: Position) -> Optional[float]:
        """The wing strike paired with a short index put: stored in cost_basis at entry."""
        return short_pos.cost_basis if short_pos.cost_basis else None

    def _net_credit_of(self, db, short_pos: Position) -> float:
        """Spread credit per contract = the short's own premium less its wing's (each row has carried its
        own leg since 2026-12-18). A short without a wing row is its own credit."""
        credit = float(short_pos.entry_premium or 0.0)
        wing = self._wing_of(db, short_pos)
        if wing:
            wp = db.query(Position).filter(
                Position.symbol == short_pos.symbol, Position.position_type == WING_TYPE,
                Position.strike == wing, Position.expiry == short_pos.expiry,
            ).order_by(Position.id.desc()).first()
            if wp is not None:
                credit -= float(wp.entry_premium or 0.0)
        return max(credit, 0.0)

    # -- manage: stop + settlement
    def manage(self) -> list[str]:
        if not self.cfg.enabled:
            return []
        from src.broker.market_data import get_index_option_quote, get_index_spot
        from src.broker.orders import buy_to_close_index_put, sell_index_put_close
        acted: list[str] = []
        today = date.today().strftime("%Y%m%d")
        self._settle_chain_log(today, fetch_spy_dated)
        with get_db() as db:
            rows = db.query(Position).filter(
                Position.position_type == POSITION_TYPE,
                Position.status.in_([PositionStatus.OPEN, PositionStatus.EXPIRED]),
            ).all()
            # wings whose short was already CLOSED by trade_sync (IBKR's $0 expiry fill) never reach
            # the loop below — sweep them first so no 4-Dec-style orphan survives a morning sync
            acted += settle_orphan_wings(db, today, lambda exp: self._settlement_price(exp, fetch_spy_dated), log.info)
            for pos in rows:
                # settlement: expiry has passed and no settlement trade booked yet
                if pos.expiry and pos.expiry < today:
                    settled = db.query(Trade).filter(
                        Trade.symbol == pos.symbol, Trade.strike == pos.strike, Trade.expiry == pos.expiry,
                        Trade.trade_type == TradeType.BUY_PUT, Trade.notes.like("index_put settlement%"),
                    ).first()
                    if settled:
                        continue
                    settle_px = self._settlement_price(pos.expiry, fetch_spy_dated)
                    if settle_px is None:
                        log.warning("index_put_settlement_price_missing", symbol=pos.symbol, expiry=pos.expiry)
                        continue
                    wing = self._wing_of(db, pos)
                    settle_spread(db, pos, wing, settle_px, log.info)
                    db.commit()
                    acted.append(f"settle {pos.strike}")
                    continue
                if pos.status != PositionStatus.OPEN or self.cfg.stop_mult <= 0:
                    continue
                if not us_index_session_now()[0]:
                    continue        # closed session: quotes are stale, a buyback would rest to the next open
                _bid, ask, _cid = get_index_option_quote(pos.symbol, pos.expiry, pos.strike, "P",
                                                         self.cfg.exchange, self.cfg.trading_class)
                wing = self._wing_of(db, pos)
                wing_bid = None
                if wing:
                    wing_bid, _wa, _wc = get_index_option_quote(pos.symbol, pos.expiry, wing, "P",
                                                                self.cfg.exchange, self.cfg.trading_class)
                spread_mark = (ask - (wing_bid or 0.0)) if ask else None
                credit = self._net_credit_of(db, pos)
                if stop_triggered(spread_mark, credit, self.cfg.stop_mult):
                    limit = round(ask * 1.02 + 0.05, 2)
                    log.warning("index_put_stop_triggered", symbol=pos.symbol, strike=pos.strike, wing=wing,
                                expiry=pos.expiry, credit=credit, ask=ask, wing_bid=wing_bid, limit=limit)
                    if self.cfg.dry_run:
                        continue
                    trade = buy_to_close_index_put(pos.symbol, pos.expiry, pos.strike, pos.quantity, limit,
                                                   self.cfg.exchange, self.cfg.trading_class)
                    if trade:
                        db.add(Trade(position_id=pos.id, symbol=pos.symbol, trade_type=TradeType.BUY_PUT,
                                     strike=pos.strike, expiry=pos.expiry, premium=limit, quantity=pos.quantity,
                                     fill_price=limit, commission=0.0, order_id=trade.order.orderId,
                                     order_status=OrderStatus.SUBMITTED,
                                     notes=f"index_put stop at {self.cfg.stop_mult}x credit"))
                        db.commit()
                        acted.append(f"stop {pos.strike}")
                        # the short is gone (or going): sell the wing back only after the buyback fills
                        if wing and wing_bid:
                            from src.strategy.fx_treasury import _wait_fill
                            from src.broker.connection import get_ib
                            status, _f = _wait_fill(get_ib(), trade, 20.0)
                            if status == "Filled":
                                wtrade = sell_index_put_close(pos.symbol, pos.expiry, wing, pos.quantity,
                                                              round(wing_bid * 0.98, 2), self.cfg.exchange,
                                                              self.cfg.trading_class)
                                if wtrade:
                                    db.add(Trade(position_id=pos.id, symbol=pos.symbol, trade_type=TradeType.SELL_PUT,
                                                 strike=wing, expiry=pos.expiry, premium=round(wing_bid * 0.98, 2),
                                                 quantity=pos.quantity, fill_price=round(wing_bid * 0.98, 2),
                                                 commission=0.0, order_id=wtrade.order.orderId,
                                                 order_status=OrderStatus.SUBMITTED,
                                                 notes="index_put wing sold after stop"))
                                    db.commit()
        return acted

    def _log_chain(self, expiry: str, spot: float, sigma: float, strikes: list[float]) -> int:
        """Chain log: quote every strike from the money down to chain_log_max_otm in one burst and
        append one JSONL row. Never raises into the scan. Returns strikes quoted. Ran in dry-run only
        until 2026-12-11; now live too — it is the only source for calibrating the sim's far-OTM index
        pricing (MarsWalk index_put_skew_*) against what the market actually pays the sleeve."""
        if not getattr(self.cfg, "chain_log_enabled", False):
            return 0
        try:
            from src.broker.market_data import get_index_option_chain_quotes
            ks = chain_strikes(spot, strikes, float(self.cfg.chain_log_max_otm))
            if not ks:
                log.info("index_put_chain_no_strikes", spot=spot, have=len(strikes))
                return 0
            quotes = get_index_option_chain_quotes(self.cfg.symbol, expiry, ks, "P",
                                                   self.cfg.exchange, self.cfg.trading_class)
            row = {
                "type": "chain", "ts": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "symbol": self.cfg.symbol, "expiry": expiry, "spot": round(spot, 2),
                "sigma_daily": round(sigma, 5), "vix": None,
                "quotes": [{"strike": k, "otm_pct": round((1 - k / spot) * 100, 2),
                            "bid": quotes.get(k, (None, None))[0], "ask": quotes.get(k, (None, None))[1]}
                           for k in ks],
            }
            try:
                row["vix"] = getattr(self.risk.get_regime(), "vix", None) if self.risk else None
            except Exception:
                row["vix"] = None
            append_jsonl(self.cfg.chain_log_path, row)
            n_quoted = sum(1 for q in row["quotes"] if q["bid"] is not None)
            log.info("index_put_chain_logged", expiry=expiry, spot=round(spot, 2), strikes=len(ks),
                     quoted=n_quoted, nearest_bid=row["quotes"][0]["bid"] if row["quotes"] else None,
                     path=self.cfg.chain_log_path)
            return len(ks)
        except Exception as e:
            log.warning("index_put_chain_log_error", error=str(e))
            return 0

    def _settle_chain_log(self, today: str, fetch_dated=None) -> list[str]:
        """Append a settle row for every logged expiry that has passed and has none yet."""
        if not getattr(self.cfg, "chain_log_enabled", False):
            return []
        done: list[str] = []
        try:
            rows = read_jsonl(self.cfg.chain_log_path)
            for exp in unsettled_expiries(rows, today):
                px = self._settlement_price(exp, fetch_dated)
                if px is None:
                    continue
                append_jsonl(self.cfg.chain_log_path, {
                    "type": "settle", "ts": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "symbol": self.cfg.symbol, "expiry": exp, "settle_px": px})
                log.info("index_put_chain_settled", expiry=exp, settle_px=px)
                done.append(exp)
        except Exception as e:
            log.warning("index_put_chain_settle_error", error=str(e))
        return done

    def _settlement_price(self, expiry: str, fetch_dated=None) -> Optional[float]:
        """XSP settles on the SPX close of expiry day. Proxy: the SPY close ON THE EXPIRY DATE
        scaled by the latest XSP/SPY ratio.

        2026-11-24 BUG FIXED: the old version took an undated list of closes and assumed its last
        element was TODAY's close, then stepped back `trading days since expiry`. At the 09:00 ET
        settle job today's bar does not exist yet, so closes[-1] was already the expiry-day close
        and the step landed on the day BEFORE expiry: every chain-log settle (11-12 … 11-23) and
        any live settlement would have booked the scan day's own close (Mon 11-23 booked 691.18 =
        Fri's 689.81 × ratio; Monday closed 722.29). Rows are matched by DATE now."""
        from src.broker.market_data import get_index_spot
        rows = (fetch_dated or fetch_spy_dated)(14) or []
        px = close_on_date(rows, expiry)
        if px is None:
            return None
        spot_xsp = get_index_spot(self.cfg.symbol, self.cfg.exchange)
        spy_last = latest_close(rows)
        ratio = (spot_xsp / spy_last) if (spot_xsp and spy_last) else 1.0
        return round(px * ratio, 2)
