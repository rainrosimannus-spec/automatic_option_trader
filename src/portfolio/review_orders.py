"""
Orders for monthly-review cards — PORTFOLIO account only, and only after a manual approval.

The monthly review (src/portfolio/scheduler.py) writes three kinds of card: sell the position
(sell_stock_review), trim it (reduce_position_review), or sell a covered call on it
(sell_covered_call_review). Until now approving one only marked it "noted". This module turns an
approved card into a real order on the portfolio connection.

Three rules hold everywhere below:

  1. MANUAL ONLY. A card is acted on only when its status is "approved" AND its note carries the
     marker the dashboard's Approve button writes (core.suggestions.REVIEW_MANUAL_APPROVAL_NOTE).
     Nothing else in the system writes that marker, so no auto-approve switch, promotion job or
     stray status change can cause a sale. One approval sends ONE order, good for the day; if it
     ends unfilled the card returns to "pending" and waits for a new approval.

  2. THE BROKER'S POSITION DECIDES THE SIZE. Before any order the live IBKR position is read:
     shares held, minus shares already pledged to short calls, minus shares in working sell
     orders. The order is clamped to that; if the position cannot be read nothing is sent. The
     card's own quantity is only an upper bound — it may be a month old.

  3. NOTHING HERE TOUCHES THE OPTIONS ACCOUNT. Every call goes through the portfolio connection
     and its lock.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ib_insync import LimitOrder, Option

from src.core import quote_units as qu
from src.core.database import get_db
from src.core.logger import get_logger
from src.portfolio.symbols import broker_stock, broker_symbol, internal_symbol

log = get_logger(__name__)

DIRECT_SELL_ACTION = "direct_sell_review"
HOLDINGS_SELL_SIGNAL = "holdings_direct_sell"
HOLDINGS_SELL_EXPIRES_HOURS = 24 * 5
STOCK_ACTIONS = ("sell_stock_review", "reduce_position_review", DIRECT_SELL_ACTION)
CALL_ACTION = "sell_covered_call_review"

# A sale goes out as a limit a hair under the last trade: marketable in a normal book, never a
# market order.
SELL_LIMIT_DISCOUNT = 0.002
# DIRECT SELL button (Rain, 2026-10-22): the opposite posture to the review sale above. A review sale
# leaves a name and wants OUT, so it goes a hair UNDER the last trade and fills now. A direct sell is
# profit-taking by hand — "only over the purchasing price, I'm not in a hurry, but same day if
# possible, or a couple of days" — so it rests a little ABOVE the last trade and waits.
# +0.50% is the knee of the curve, measured over the last 250 days on the 76 live holdings
# (P[the day's high reaches open x (1+x)]):
#     +0.10% -> 94% same day, 97% in 3d      +0.75% -> 70% / 84%
#     +0.25% -> 89% / 95%                    +1.00% -> 61% / 79%
#     +0.50% -> 80% same day, 89% in 3d      +2.00% -> 35% / 60%
# Four fills in five land the same day and nine in ten inside three days, while still earning ~EUR 500
# on a EUR 100k sale versus hitting the bid. +1% buys half a percent more and costs 19pp of same-day
# odds, which stops matching "same day if possible".
DIRECT_SELL_PREMIUM = 0.005
# Hard floor: never below the purchase price. The 0.2% covers commission and FX so "above cost" is
# true NET, not merely gross.
DIRECT_SELL_COST_FLOOR = 0.002
DIRECT_SELL_DAYS = 3              # GTD, not DAY (re-clicking daily defeats "a couple of days") and
                                  # not GTC (an order you forgot can fill weeks later into a
                                  # different situation). The stale-order sweeper only cancels BUY
                                  # orders, so nothing else would ever clean a resting sell up.
# Exit-call rule (Rain, 2026-10-07): a call card beside EVERY sell/reduce card. A long-term holder
# who has decided to leave a name does better selling a call above today's price than selling
# today: called away, the stock went for more plus the premium; not called, the shares and the
# premium stay. Three tiers by where the price stands against cost:
CALL_OTM_PCT = 0.05            # below cost: strike at break-even, or 5% up if that is higher
EXIT_CALL_OTM_PROFIT = 0.08    # above cost: strike 8% up — paid to wait for a bit more
BREAKEVEN_REACH_PCT = 0.20     # break-even further than this has no near-dated bid: use the deep tier
LOSS_CALL_MAX_OTM_PCT = BREAKEVEN_REACH_PCT
# Deep tier (Rain, 2026-12-16, after the XRO 63 call capped a recovery to 81.85 on a 74.61 cost):
# NEVER a strike below the net purchase price — "I'm not in a hurry selling the positions even if
# they are deep down". The premium comes from TIME instead: the call goes ~6 months out, where a
# strike at cost still has a bid. If even that has none (IREN −70%), the executor's premium floor
# refuses and nothing is written — the shares wait.
DEEP_CALL_HORIZON_DAYS = 180
EXIT_CALL_DEEP_SIGNAL = "monthly_exit_call_deep"   # the far-dated at-cost tier (strike >= cost since 2026-12-16)
MIN_CALL_BID = 0.20        # same floor the option side uses for a covered call (min_premium)
MIN_CALL_DTE = 14
# A name sold on an approved review card is not bought back by the compounder for this long.
REBUY_BLOCK_DAYS = 90
# Transient failures (no quote yet, positions not loaded) are retried this many 60s cycles, then
# the card goes back to "pending" rather than retrying for ever.
MAX_ATTEMPTS = 10
# A just-placed order is not judged "ended" before its status has had time to arrive.
RECONCILE_GRACE_SECONDS = 90
# A card the executor claimed ("executing") but never resolved — the process was restarted mid-send,
# or the send hung on a slow gateway (ASTS 2026-10-20: claimed at 13:35 UTC, the job hung for an hour,
# the 14:36 restart killed it, and the card sat on "Sending to IBKR" for six days because nothing
# looked at "executing" again) — is recovered once it is this old. On the first pass after a start
# every such card is recovered at once: nothing can be in flight in a process that has just begun.
EXECUTING_STALE_SECONDS = 600

_DONE = ("Filled", "Cancelled", "ApiCancelled", "Inactive", "Rejected")
_PARTLY = "Partly filled"


# ── Pure rules ─────────────────────────────────────────────────────────────────────────────

def loss_call_strike(avg_cost: float, price: float) -> float:
    """Strike target for a covered call on a position held at a loss: the break-even, or 5%
    above the price if that is higher. Called away at this strike, the stock leaves at no loss."""
    return max(float(avg_cost or 0), float(price or 0) * (1 + CALL_OTM_PCT))


def loss_call_worth_a_card(avg_cost: float, price: float) -> bool:
    """False when the break-even sits so far above the price that no call there has a bid."""
    if not price or price <= 0 or not avg_cost or avg_cost <= 0:
        return False
    return loss_call_strike(avg_cost, price) <= price * (1 + LOSS_CALL_MAX_OTM_PCT)


def exit_call_plan(avg_cost: float, price: float, today: date) -> dict | None:
    """Strike, expiry and tier of the covered call offered beside an exit card.

    profit    — price at or above cost: strike 8% above the price, ~45-60 days out.
    breakeven — below cost but the break-even is within 20%: strike at break-even (or 5% up),
                ~45-60 days; called away means out at no loss.
    deep      — break-even further than 20% away: the SAME at-cost strike (never below the net
                purchase price). The card names the near expiry; the executor walks the listed
                expiries outward to `horizon` (DEEP_CALL_HORIZON_DAYS) and sends the FIRST whose bid
                clears the premium floor — a juicier near expiry wins, a far one is the fallback,
                nothing is written if none pays. Called away means out at no loss plus the premium.
    None when there is no usable price or cost."""
    if not price or price != price or price <= 0 or not avg_cost or avg_cost != avg_cost or avg_cost <= 0:
        return None                               # x != x rejects NaN (a closed market's quote)
    if price >= avg_cost:
        tier, strike, expiry = "profit", price * (1 + EXIT_CALL_OTM_PROFIT), review_call_expiry(today)
    elif avg_cost <= price * (1 + BREAKEVEN_REACH_PCT):
        tier, strike, expiry = "breakeven", loss_call_strike(avg_cost, price), review_call_expiry(today)
    else:
        tier, strike, expiry = "deep", loss_call_strike(avg_cost, price), review_call_expiry(today)
    strike = float(math.ceil(strike))
    return {"tier": tier, "strike": strike, "expiry": expiry,
            "horizon": today + timedelta(days=DEEP_CALL_HORIZON_DAYS) if tier == "deep" else None,
            "signal": EXIT_CALL_DEEP_SIGNAL if tier == "deep" else f"monthly_exit_call_{tier}",
            "pnl_pct": (price / avg_cost - 1) * 100,
            "called_pnl_pct": (strike / avg_cost - 1) * 100}


# The "Sell call" button on a holdings row (Rain, 2026-10-13): a covered call on a name he
# picks, with a quantity he types, on the principles of the hand-placed examples — strike at or
# above the purchase price, no hurry (good till cancelled), never more contracts than the shares
# cover. The click is the approval; the order goes through the same executor as a review card.
HOLDINGS_CALL_SIGNAL = "holdings_button_call"
HOLDINGS_CALL_EXPIRES_HOURS = 24 * 100       # a resting GTC call may work for weeks


def button_call_plan(avg_cost: float, price: float, today: date) -> dict | None:
    """Strike and expiry for the holdings-row button: the first strike at or above the purchase
    price (at least 5% above today's price), ~45-60 days out. When the purchase price is more than
    20% above today's price (`far`) the executor walks the expiries outward to `horizon`
    (DEEP_CALL_HORIZON_DAYS) and sends the first whose bid clears the premium floor. The strike is
    never below the purchase price (Rain, 2026-12-16)."""
    if not price or price != price or price <= 0 or not avg_cost or avg_cost != avg_cost or avg_cost <= 0:
        return None
    floor = max(float(avg_cost), float(price) * (1 + CALL_OTM_PCT))
    far = floor > price * (1 + BREAKEVEN_REACH_PCT)
    expiry = review_call_expiry(today)
    strike = float(math.ceil(floor))
    return {"strike": strike, "expiry": expiry, "far": far,
            "horizon": today + timedelta(days=DEEP_CALL_HORIZON_DAYS) if far else None,
            "pnl_pct": (price / avg_cost - 1) * 100, "called_pnl_pct": (strike / avg_cost - 1) * 100}


def _gtd_stamp(trading_days: int) -> str:
    """IBKR goodTillDate, `trading_days` sessions ahead at 23:59 UTC. Weekends skipped; holidays are
    not, which only ever makes the order live a day less — the safe direction for a resting sell."""
    d = date.today()
    left = max(1, trading_days)
    while left:
        d += timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d.strftime("%Y%m%d 23:59:00 UTC")


def request_holding_sell(symbol: str, shares) -> tuple[bool, str]:
    """The "Sell" button on a holdings row: sell `shares` of this name, by hand, above cost.

    Mirrors request_holding_call deliberately — same shape, same click-is-the-approval, same
    executor. Everything except the share count is decided here: the limit rests
    DIRECT_SELL_PREMIUM above the last trade but never below the purchase price net of costs, good
    for DIRECT_SELL_DAYS sessions.

    Refuses rather than silently selling less. `Book.free_shares` is the live IBKR position minus
    shares pledged to short calls minus shares already in working sells — so this cannot go short,
    cannot strip the cover off a written call (naked calls have happened three times on this system:
    CTAS, LRCX, CCJ), and cannot double-sell on a second click. The broker is the only size that
    counts; the DB is never consulted for it.
    """
    from src.core.config import get_settings
    from src.core.suggestions import (REVIEW_MANUAL_APPROVAL_NOTE, TradeSuggestion, approve_suggestion,
                                      create_suggestion)
    from src.portfolio.connection import _ensure_event_loop, get_portfolio_ib, is_portfolio_connected
    from src.portfolio.models import PortfolioHolding
    try:
        qty = int(str(shares).strip() or 0)
    except (TypeError, ValueError):
        return False, f"{symbol}: '{shares}' is not a share count."
    if qty <= 0:
        return False, f"{symbol}: share count must be positive."

    if not is_portfolio_connected():
        return False, (f"{symbol}: the broker is not connected — nothing sent "
                       f"(the live position is the only size that counts).")
    with get_db() as db:
        h = db.query(PortfolioHolding).filter(PortfolioHolding.symbol == symbol).first()
        if h is None:
            return False, f"{symbol}: not a holding."
        tier, ccy = (h.tier or "growth"), (h.currency or "USD")
        price, avg_cost = float(h.current_price or 0.0), float(h.avg_cost or 0.0)

    try:
        _ensure_event_loop()
        ib = get_portfolio_ib()
        book = read_book(ib, symbol, get_settings().portfolio.ibkr_account)
    except Exception as e:
        return False, f"{symbol}: the broker could not be read ({e}) — nothing sent."
    if book is None:
        return False, f"{symbol}: IBKR positions could not be read — nothing sent."
    if book.free_shares <= 0:
        return False, (f"{symbol}: no free shares — {book.long_shares} held, "
                       f"{book.short_call_shares} under calls, "
                       f"{book.working_stock_sells + book.working_call_sells} in working orders.")
    if qty > book.free_shares:
        return False, (f"{symbol}: {qty} shares asked, only {book.free_shares} free "
                       f"({book.long_shares} held, {book.short_call_shares} under calls, "
                       f"{book.working_stock_sells + book.working_call_sells} in working orders).")

    cost = book.avg_cost or avg_cost
    limit = max(price * (1 + DIRECT_SELL_PREMIUM), cost * (1 + DIRECT_SELL_COST_FLOOR)) if price else None
    if limit is None:
        return False, f"{symbol}: no live price on record — nothing sent."
    gain_pct = (limit / cost - 1) * 100 if cost else 0.0
    rationale = (
        f"DIRECT SELL (holdings page): {symbol} ({tier}), {qty} of {book.long_shares} shares. Limit "
        f"{limit:.2f} {ccy} — the higher of last {price:.2f} +{DIRECT_SELL_PREMIUM*100:.2f}% and your "
        f"{cost:.2f} cost +{DIRECT_SELL_COST_FLOOR*100:.1f}% for costs, so it can never fill below the "
        f"purchase price ({gain_pct:+.1f}% vs cost). Good for {DIRECT_SELL_DAYS} sessions, then it "
        f"expires. {book.free_shares} shares were free; {book.short_call_shares} stay under calls."
    )
    s = create_suggestion(
        symbol=symbol, action=DIRECT_SELL_ACTION, quantity=qty, source="rescreen", tier=tier,
        signal=HOLDINGS_SELL_SIGNAL, rationale=rationale, current_price=price, rank=0,
        funding_source="n/a", expires_hours=HOLDINGS_SELL_EXPIRES_HOURS,
    )
    if s is None:
        return False, f"{symbol}: the card could not be created (a duplicate may exist) — see Suggestions."
    with get_db() as db:
        row = db.query(TradeSuggestion).filter(
            TradeSuggestion.symbol == symbol, TradeSuggestion.action == DIRECT_SELL_ACTION,
            TradeSuggestion.signal == HOLDINGS_SELL_SIGNAL, TradeSuggestion.status == "pending",
        ).order_by(TradeSuggestion.id.desc()).first()
        card_id = row.id if row else None
    if card_id is None:
        return False, f"{symbol}: the card was not found after creation — see Suggestions."
    approve_suggestion(card_id, note=REVIEW_MANUAL_APPROVAL_NOTE)     # the click IS the approval
    log.info("holdings_sell_requested", symbol=symbol, shares=qty, limit=round(limit, 4),
             last=price, avg_cost=cost, free_shares=book.free_shares,
             short_call_shares=book.short_call_shares, card=card_id)
    return True, (f"{symbol}: SELL {qty} at {limit:.2f} {ccy} ({gain_pct:+.1f}% vs cost), good for "
                  f"{DIRECT_SELL_DAYS} sessions — goes to the broker within a minute of the market "
                  f"being open (card #{card_id}).")


def request_holding_call(symbol: str, contracts: int) -> tuple[bool, str]:
    """Create and approve the covered-call card for the holdings-row button. (ok, message).

    Refuses — sending nothing — when the broker is not connected (the live position is the
    only size that counts), when the quantity is more than the free shares cover, when a call
    card for the name is already open, or when the listing has no option market."""
    from src.core.config import get_settings
    from src.core.suggestions import (REVIEW_MANUAL_APPROVAL_NOTE, TradeSuggestion, approve_suggestion,
                                      create_suggestion)
    from src.portfolio.connection import _ensure_event_loop, get_portfolio_ib, is_portfolio_connected
    from src.portfolio.models import PortfolioHolding
    try:
        contracts = int(contracts)
    except (TypeError, ValueError):
        return False, "Enter the number of contracts first."
    if contracts < 1:
        return False, "Enter the number of contracts first."
    with get_db() as db:
        h = db.query(PortfolioHolding).filter(PortfolioHolding.symbol == symbol).first()
        if h is None or not h.shares:
            return False, f"{symbol}: no holding."
        shares, avg_cost, price = int(h.shares), float(h.avg_cost or 0), float(h.current_price or 0)
        ccy, exch, tier = (h.currency or "USD").upper(), h.exchange or "SMART", h.tier or "growth"
        open_card = db.query(TradeSuggestion).filter(
            TradeSuggestion.symbol == symbol, TradeSuggestion.action == CALL_ACTION,
            TradeSuggestion.status.in_(("pending", "approved", "executing", "submitted"))).first()
        if open_card is not None:
            return False, f"{symbol}: a call card is already open (#{open_card.id}, {open_card.status}) — see Suggestions."
    if ccy not in CALL_CURRENCIES:
        return False, f"{symbol}: no option market the executor can write on for a {ccy} listing."
    if not is_portfolio_connected():
        return False, "Portfolio broker connection is down — nothing sent. Try again in a minute."
    _ensure_event_loop()
    ib = get_portfolio_ib()
    book = read_book(ib, symbol, get_settings().portfolio.ibkr_account)
    if book is None:
        return False, "Could not read the live position from the broker — nothing sent."
    lot = option_lot(ib, symbol, exch, ccy, book.free_shares)
    if not lot:
        return False, f"{symbol}: the broker lists no option this position can cover ({book.free_shares} free shares)."
    cap = book.free_shares // lot
    if cap < 1:
        return False, (f"{symbol}: no free {lot}-share lot — {book.long_shares} shares held, "
                       f"{book.short_call_shares} already under calls, "
                       f"{book.working_stock_sells + book.working_call_sells} in working sell orders.")
    if contracts > cap:
        return False, (f"{symbol}: {contracts} contracts would need {contracts * lot} shares; only {book.free_shares} "
                       f"are free ({lot} a contract) — at most {cap}.")
    plan = button_call_plan(book.avg_cost or avg_cost, price, date.today())
    if plan is None:
        return False, f"{symbol}: no usable price or cost on record."
    strike, expiry = plan["strike"], plan["expiry"]
    rationale = (
        f"SELL CALL (holdings page): {symbol} ({tier}), {shares} shares @ {avg_cost:.2f}, now {price:.2f} {ccy} "
        f"({plan['pnl_pct']:+.1f}%). {contracts} covered call(s), strike {strike:.0f} (at or above the purchase price), "
        f"expiry {expiry.strftime('%b %d %Y')}, good till cancelled, at the bid. If called: {plan['called_pnl_pct']:+.1f}% "
        f"vs cost, plus the premium. The strike sent is never below your average cost at the broker."
    )
    s = create_suggestion(
        symbol=symbol, action=CALL_ACTION, quantity=contracts, source="rescreen", tier=tier,
        signal=HOLDINGS_CALL_SIGNAL, rationale=rationale, current_price=price, strike=strike,
        expiry=expiry.strftime("%Y%m%d"), right="C", rank=0, funding_source="n/a",
        expires_hours=HOLDINGS_CALL_EXPIRES_HOURS,
    )
    if s is None:
        return False, f"{symbol}: the card could not be created (a duplicate may exist) — see Suggestions."
    with get_db() as db:                        # the returned object is detached; re-read the id
        row = db.query(TradeSuggestion).filter(
            TradeSuggestion.symbol == symbol, TradeSuggestion.action == CALL_ACTION,
            TradeSuggestion.signal == HOLDINGS_CALL_SIGNAL, TradeSuggestion.status == "pending",
        ).order_by(TradeSuggestion.id.desc()).first()
        card_id = row.id if row else None
    if card_id is None:
        return False, f"{symbol}: the card was not found after creation — see Suggestions."
    approve_suggestion(card_id, note=REVIEW_MANUAL_APPROVAL_NOTE)     # the click IS the approval
    log.info("holdings_call_requested", symbol=symbol, contracts=contracts, strike=strike,
             expiry=expiry.strftime("%Y%m%d"), lot=lot, free_shares=book.free_shares, card=card_id)
    return True, (f"{symbol}: {contracts} call(s) at {strike:.0f}, {expiry.strftime('%b %d')}, good till cancelled — "
                  f"goes to the broker within a minute of the market being open (card #{card_id}).")


def review_call_expiry(today: date) -> date:
    """Expiry the monthly review proposes for a covered call: the third Friday of next month,
    or of the month after once today is past the 15th."""
    first = today.replace(day=1)

    def _next_month(d: date) -> date:
        return d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)

    target = _next_month(_next_month(first) if today.day > 15 else first)
    first_friday = target + timedelta(days=(4 - target.weekday()) % 7)
    return first_friday + timedelta(weeks=2)


def pick_strike(strikes, floor: float) -> float | None:
    """Lowest listed strike at or above `floor` — never below it."""
    ok = sorted(s for s in strikes if s >= floor - 1e-9)
    return ok[0] if ok else None


def pick_expiry(expirations, wanted: str | None, today: date) -> str | None:
    """Listed expiry closest to the card's, at least MIN_CALL_DTE days out."""
    try:
        want = datetime.strptime(wanted, "%Y%m%d").date() if wanted else today + timedelta(days=35)
    except ValueError:
        want = today + timedelta(days=35)
    best, best_gap = None, None
    for e in expirations:
        try:
            d = datetime.strptime(e, "%Y%m%d").date()
        except ValueError:
            continue
        if (d - today).days < MIN_CALL_DTE:
            continue
        gap = abs((d - want).days)
        if best_gap is None or gap < best_gap:
            best, best_gap = e, gap
    return best


@dataclass
class Book:
    """What IBKR shows for one name, in shares."""
    long_shares: int = 0
    avg_cost: float = 0.0
    short_call_shares: int = 0          # shares pledged to short calls already held
    working_stock_sells: int = 0        # shares in working SELL orders
    working_call_sells: int = 0         # shares in working SELL-call orders

    @property
    def free_shares(self) -> int:
        """Shares that can be sold, or have a call written on them, without going short/naked."""
        return max(0, self.long_shares - self.short_call_shares
                   - self.working_stock_sells - self.working_call_sells)


def sale_size(card_qty: int, book: Book, lot: int = 1) -> int:
    qty = min(int(card_qty or 0), book.free_shares)
    if lot > 1:
        qty = (qty // lot) * lot
    return max(0, qty)


def call_size(card_contracts: int, book: Book) -> int:
    return max(0, min(int(card_contracts or 0), book.free_shares // 100))


# ── Reading the broker ─────────────────────────────────────────────────────────────────────

def read_book(ib, symbol: str, account: str = "") -> Book | None:
    """Live position and working sell orders for `symbol`. None when positions cannot be read —
    callers must then send nothing."""
    from src.portfolio.connection import get_portfolio_lock
    try:
        with get_portfolio_lock():
            positions = list(ib.positions())
            open_trades = list(ib.openTrades())
    except Exception as e:
        log.warning("review_order_positions_unreadable", symbol=symbol, error=str(e))
        return None
    if not positions:
        return None                       # an account with holdings never reports none: not loaded
    underlying = broker_symbol(symbol)
    book = Book()
    for p in positions:
        if account and getattr(p, "account", "") and p.account != account:
            continue
        c = p.contract
        sec = getattr(c, "secType", "")
        if sec == "STK" and internal_symbol(c) == symbol:
            book.long_shares += int(p.position or 0)
            book.avg_cost = float(getattr(p, "avgCost", 0) or 0)
        elif sec == "OPT" and getattr(c, "right", "") == "C" and c.symbol == underlying \
                and (p.position or 0) < 0:
            book.short_call_shares += int(abs(p.position) * int(float(c.multiplier or 100)))
    for t in open_trades:
        c, o, st = t.contract, t.order, t.orderStatus
        if (getattr(st, "status", "") or "") in _DONE or str(getattr(o, "action", "")).upper() != "SELL":
            continue
        left = float(getattr(st, "remaining", 0) or 0) or float(getattr(o, "totalQuantity", 0) or 0)
        sec = getattr(c, "secType", "")
        if sec == "STK" and internal_symbol(c) == symbol:
            book.working_stock_sells += int(left)
        elif sec == "OPT" and getattr(c, "right", "") == "C" and c.symbol == underlying:
            book.working_call_sells += int(left * int(float(getattr(c, "multiplier", 100) or 100)))
    return book


def _last_price(ib, contract) -> float | None:
    """Last trade (else midpoint) for a qualified contract, in the unit the venue quotes.

    Asked on the native listing first; if that answers nothing, again routed SMART. The account
    holds no market-data permission for Tokyo's own feed ("No market data permissions for TSEJ
    STK"), so a DISCO (6146) call card approved by hand three times never priced — ten silent
    retries, back to "pending", approve again — while the buy scan prices the same names every
    two hours through SMART without trouble. Mirrors analyzer.analyze_stock, which qualifies on
    the native exchange and fetches bars via SMART."""
    import copy
    from src.portfolio.connection import get_portfolio_lock
    routes = [contract]
    if (getattr(contract, "exchange", "") or "").upper() != "SMART":
        via_smart = copy.copy(contract)
        via_smart.exchange = "SMART"
        routes.append(via_smart)
    for c in routes:
        for what in ("TRADES", "MIDPOINT"):
            try:
                with get_portfolio_lock():
                    bars = ib.reqHistoricalData(c, endDateTime="", durationStr="2 D",
                                                barSizeSetting="1 day", whatToShow=what, useRTH=False,
                                                formatDate=1, timeout=8)
                if bars and bars[-1].close and bars[-1].close > 0:
                    if c is not contract:
                        log.info("review_order_price_via_smart", symbol=getattr(contract, "symbol", "?"),
                                 native=getattr(contract, "exchange", "?"))
                    return float(bars[-1].close)
            except Exception as e:
                log.debug("review_order_price_failed", what=what, exchange=getattr(c, "exchange", "?"),
                          error=str(e) or repr(e))
    return None


# Listings whose covered calls the executor can write, each checked 2026-10-07 with a no-transmit
# preview on a real option of a held name: US (SMART), Hong Kong (SEHK, 500-share lots on Meituan),
# Japan (OSE.JPN), the Netherlands (EUREX/FTA), London (ICEEU; chain strikes come in pence) and
# Australia (ASX). Korea and Israel list no stock options.
CALL_CURRENCIES = frozenset({"USD", "HKD", "JPY", "EUR", "GBP", "AUD"})
# Rain, 2026-12-16: "the floor should be 100 USD per contract" — about EUR 90 in the EUR-base account.
# Below this a call is not worth pledging the shares for; the far-under-cost expiry walk uses the same
# floor to decide which expiry is the first that pays. (Was EUR 15 ≈ the US $0.20 x 100 bid floor.)
MIN_CALL_PREMIUM_BASE = 90.0     # per contract, in the account's base currency (~ USD 100)


def pick_chain(chains, shares: int, currency: str):
    """The option chain to write on. US: the SMART chain. Elsewhere the broker lists several
    (ASML has twelve: Eurex and Euronext, 100- and 10-share classes; AstraZeneca a 1,000-share
    class next to a 100-share one): take the deepest one (most expiries) whose contract the
    position can cover at least once — a 1,000-share class is useless for 815 shares."""
    chains = list(chains or [])
    if not chains:
        return None
    if (currency or "USD").upper() == "USD":
        smart = [c for c in chains if c.exchange == "SMART"]
        return smart[0] if smart else chains[0]
    fits = [c for c in chains if 0 < int(float(c.multiplier or 100)) <= max(int(shares), 0)]
    if not fits:
        return None
    return max(fits, key=lambda c: (len(c.expirations), int(float(c.multiplier or 100))))


def option_lot(ib, symbol: str, exchange: str, currency: str, shares: int) -> int | None:
    """Shares per option contract for this listing (100 in the US, 500 for Meituan ...), from the
    broker's chains. None when the broker lists no option the position can cover."""
    from src.portfolio.connection import get_portfolio_lock
    try:
        stock = broker_stock(symbol, exchange if currency != "USD" else "SMART", currency)
        with get_portfolio_lock():
            if not ib.qualifyContracts(stock) or not stock.conId:
                return None
            chain = pick_chain(ib.reqSecDefOptParams(stock.symbol, "", "STK", stock.conId), shares, currency)
        return int(float(chain.multiplier or 100)) if chain else None
    except Exception as e:
        log.warning("review_option_lot_failed", symbol=symbol, error=str(e))
        return None


def premium_ok(bid: float | None, multiplier: int, currency: str) -> bool:
    """A bid worth sending: at least MIN_CALL_PREMIUM_BASE per contract in base currency. The bid
    is in the unit the venue quotes (pence in London), so it is normalised first."""
    if not bid or bid != bid or bid <= 0:
        return False
    from src.portfolio import fx as _pfx
    per_contract = float(qu.quote_to_major(float(bid), currency)) * int(multiplier)
    rates = _pfx.load_fx_rates()
    if not _pfx.has_rate(currency, rates):
        return per_contract > 0
    return _pfx.to_base(per_contract, currency, rates) >= MIN_CALL_PREMIUM_BASE


def _options_open(currency: str) -> bool:
    """US options have their own window; elsewhere the stock's session stands in for the option's."""
    if (currency or "USD").upper() == "USD":
        return _us_options_open()
    from src.portfolio import buyer as b
    return b._market_open(currency)


def strike_in_major(strike: float, spot_major: float) -> float:
    """A listed strike in the stock's major unit. London's ICE classes report strikes in pence
    (13750 for the GBP 137.5 call) and other classes in pounds; nothing in the contract says
    which. A strike more than 20x the share price can only be a minor-unit figure."""
    k = float(strike or 0)
    if spot_major and spot_major > 0 and k > 20 * spot_major:
        return k / 100.0
    return k


def call_expiry_walk(expirations, first: str, today: date, far: bool) -> list[str]:
    """Expiries the executor tries, in order. Near the cost: the card's expiry and the next two
    (a strike may be missing from one class). Far under cost: the card's expiry, then ONE listed
    expiry per later calendar month (the one nearest the third Friday — weeklies skipped, a quote
    costs 2 s each) up to DEEP_CALL_HORIZON_DAYS, so the first that pays the premium floor wins."""
    later = sorted(e for e in expirations if e > first)
    if not far:
        return [first] + later[:2]
    horizon = (today + timedelta(days=DEEP_CALL_HORIZON_DAYS)).strftime("%Y%m%d")
    by_month: dict[str, str] = {}
    for e in later:
        if e > horizon or len(e) < 8:
            continue
        m = e[:6]
        if m == first[:6]:
            continue
        if m not in by_month or abs(int(e[6:8]) - 17) < abs(int(by_month[m][6:8]) - 17):
            by_month[m] = e
    return [first] + [by_month[m] for m in sorted(by_month)]


def _option_bid_ask(ib, opt):
    """One snapshot quote of a resolved option under the portfolio lock."""
    from src.portfolio.connection import get_portfolio_lock
    with get_portfolio_lock():
        ticker = ib.reqMktData(opt, "", True, False)
        ib.sleep(2)
        ib.cancelMktData(opt)
    return ticker.bid, ticker.ask


def resolve_call(ib, stock, chain, expiry: str, floor: float, spot_major: float | None = None):
    """The concrete listed call: the lowest strike at or above `floor` that the broker has for this
    expiry, as a fully identified contract. Strikes come from the broker's own contract list, not
    the chain's union — not every strike exists for every expiry, and a Hong Kong option cannot be
    resolved from fields at all. Strikes are compared in major units (see strike_in_major: London
    reports pence) — compared raw, the deep in-the-money 105 call "cleared" a GBP 136 floor on
    2026-10-07. The contract is then taken by its id alone and the broker fills in the fields;
    building it from reported fields fails with Error 478 when the units differ. Never below floor."""
    from ib_insync import Contract
    from src.portfolio.connection import get_portfolio_lock
    probe = Contract(secType="OPT", symbol=stock.symbol, exchange=chain.exchange, currency=stock.currency,
                     lastTradeDateOrContractMonth=expiry, right="C", tradingClass=chain.tradingClass)
    with get_portfolio_lock():
        details = ib.reqContractDetails(probe) or []
        if not details:
            probe.lastTradeDateOrContractMonth = expiry[:6]
            details = ib.reqContractDetails(probe) or []
    spot = float(spot_major or 0)
    major = lambda k: strike_in_major(k, spot)
    listed = sorted((d.contract for d in details if major(d.contract.strike) >= floor - 1e-9),
                    key=lambda c: major(c.strike))
    if not listed:
        return None
    opt = Option(conId=listed[0].conId, exchange=chain.exchange)
    with get_portfolio_lock():
        if not ib.qualifyContracts(opt) or not opt.conId:
            return None
    if major(opt.strike) < floor - 1e-9:                  # the broker's own figure must clear the floor too
        return None
    return opt


def _us_options_open(now: datetime | None = None) -> bool:
    import pytz
    et = (now or datetime.now(pytz.utc)).astimezone(pytz.timezone("US/Eastern"))
    return et.weekday() < 5 and (9, 35) <= (et.hour, et.minute) < (15, 55)


def _order_error(trade) -> str:
    for entry in reversed(getattr(trade, "log", None) or []):
        if getattr(entry, "message", ""):
            return entry.message
    return ""


# ── Card state ─────────────────────────────────────────────────────────────────────────────

def _waiting(reason: str) -> str:
    """Note for a card still approved and not yet sent. Keeps the manual-approval marker."""
    from src.core.suggestions import REVIEW_MANUAL_APPROVAL_NOTE
    return f"{REVIEW_MANUAL_APPROVAL_NOTE} — {reason}"


def _set(suggestion_id: int, status: str, note: str, **fields) -> str:
    from src.core.suggestions import TradeSuggestion
    with get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == suggestion_id).first()
        if s:
            s.status = status
            s.review_note = note
            for k, v in fields.items():
                setattr(s, k, v)
    return status


def _retry_or_release(suggestion_id: int, reason: str) -> str:
    """Transient obstacle: stay approved and try again next cycle; after MAX_ATTEMPTS hand the card
    back for a fresh approval instead of retrying for ever."""
    from src.core.suggestions import TradeSuggestion
    with get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == suggestion_id).first()
        if not s:
            return "skip"
        s.funding_attempts = (s.funding_attempts or 0) + 1
        if s.funding_attempts >= MAX_ATTEMPTS:
            s.status, s.funding_attempts = "pending", 0
            s.review_note = f"Nothing sent: {reason}. Approve again to retry."
        else:
            s.status = "approved"
            s.review_note = _waiting(f"{reason}; will retry")
        return s.status


def _claim(suggestion_id: int) -> bool:
    """approved -> executing, atomically, so two passes can never both send the order. Stamps the
    claim time so recover_stuck_executing() can tell a send in progress from one that died."""
    from src.core.suggestions import TradeSuggestion
    with get_db() as db:
        n = db.query(TradeSuggestion).filter(
            TradeSuggestion.id == suggestion_id, TradeSuggestion.status == "approved",
        ).update({"status": "executing", "reviewed_at": datetime.utcnow()}, synchronize_session=False)
        return n == 1


def _load(suggestion_id: int, actions) -> dict | None:
    """The card's fields if — and only if — it is a hand-approved review card of `actions`."""
    from src.core.suggestions import TradeSuggestion, is_manual_review_approval
    from src.portfolio.models import PortfolioHolding, PortfolioWatchlist
    with get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == suggestion_id).first()
        if not s or s.action not in actions or s.status != "approved" \
                or not is_manual_review_approval(s.review_note):
            return None
        row = (db.query(PortfolioHolding).filter(PortfolioHolding.symbol == s.symbol).first()
               or db.query(PortfolioWatchlist).filter(PortfolioWatchlist.symbol == s.symbol).first())
        return {"symbol": s.symbol, "action": s.action, "quantity": int(s.quantity or 0),
                "strike": s.strike, "expiry": s.expiry, "signal": s.signal or "",
                "exchange": (row.exchange if row and row.exchange else "SMART"),
                "currency": (row.currency if row and row.currency else "USD")}


def _preflight(suggestion_id: int) -> str | None:
    """Account-level reasons to send nothing right now. Returns the card status, or None to go on."""
    from src.core.config import get_settings
    from src.portfolio.connection import is_portfolio_connected
    if getattr(get_settings().portfolio, "readonly", False):
        return _set(suggestion_id, "approved", _waiting("portfolio account is read-only, nothing sent"))
    if not is_portfolio_connected():
        return _set(suggestion_id, "approved", _waiting("portfolio IBKR disconnected; will retry"))
    return None


# ── Stock sale ─────────────────────────────────────────────────────────────────────────────

def execute_review_stock_sale(suggestion_id: int) -> str:
    """Send the SELL limit order for a hand-approved sell / reduce review card."""
    from src.core.config import get_settings
    from src.portfolio import buyer as b
    from src.portfolio.connection import (_ensure_event_loop, get_portfolio_ib, get_portfolio_lock,
                                          refresh_portfolio_pending_orders_cache)
    card = _load(suggestion_id, STOCK_ACTIONS)
    if card is None:
        return "skip"
    blocked = _preflight(suggestion_id)
    if blocked:
        return blocked
    symbol, exch, ccy = card["symbol"], card["exchange"], card["currency"]
    if not b._market_open(ccy):
        return _set(suggestion_id, "approved", _waiting("order goes out when the market opens"))
    if not _claim(suggestion_id):
        return "skip"

    try:
        _ensure_event_loop()
        ib = get_portfolio_ib()
        book = read_book(ib, symbol, get_settings().portfolio.ibkr_account)
        if book is None:
            return _retry_or_release(suggestion_id, "IBKR positions could not be read")

        # Same qualification and routing as the buy side (see execute_portfolio_buy_suggestion).
        details = None
        if exch and exch != "SMART":
            contract = broker_stock(symbol, exch, ccy)
            with get_portfolio_lock():
                qualified = ib.qualifyContracts(contract)
                details = ib.reqContractDetails(broker_stock(symbol, exch, ccy))
            from src.portfolio import venue_hours as _vh
            _vh.note_venue_hours(ccy, exch, details)
            if not qualified or not details:
                return _retry_or_release(suggestion_id, f"contract not resolved on {exch}")
            valid = [e.strip() for e in (details[0].validExchanges or "").split(",") if e.strip()]
            contract.exchange = exch if exch in b._SMART_HANGS_EXCH else ("SMART" if "SMART" in valid else exch)
        else:
            contract = broker_stock(symbol, "SMART", ccy)
            with get_portfolio_lock():
                qualified = ib.qualifyContracts(contract)
            if not qualified:
                return _retry_or_release(suggestion_id, "contract not resolved")

        qty = sale_size(card["quantity"], book, b._board_lot(details, ccy))
        if qty <= 0:
            log.warning("review_sale_nothing_sellable", id=suggestion_id, symbol=symbol,
                        long=book.long_shares, short_call_shares=book.short_call_shares,
                        working_sells=book.working_stock_sells + book.working_call_sells)
            return _set(suggestion_id, "rejected",
                        f"Nothing sent: IBKR shows {book.long_shares} shares, "
                        f"{book.short_call_shares} pledged to short calls, "
                        f"{book.working_stock_sells + book.working_call_sells} already in sell orders.",
                        reviewed_at=datetime.utcnow())

        ref = _last_price(ib, contract)
        if not ref:
            return _retry_or_release(suggestion_id, "no price from IBKR")
        # Bars, quotes AND orders are all in the venue's QUOTE unit (London pence, Tel Aviv agorot —
        # priceMagnifier only rescales the tick table, see buyer._price_magnifier, proven 2026-10-16).
        magnifier = b._price_magnifier(details)
        if card["action"] == DIRECT_SELL_ACTION:
            # Rest ABOVE the last trade, but never under the purchase price (net of costs). Whichever
            # is higher wins: in profit the premium leads; near cost the floor does.
            cost_floor = (book.avg_cost or 0.0) * (1 + DIRECT_SELL_COST_FLOOR)
            raw = max(ref * (1 + DIRECT_SELL_PREMIUM), cost_floor)
        else:
            raw = ref * (1 - SELL_LIMIT_DISCOUNT)
        tick = b._effective_tick(ib, contract, raw, details=details, currency=ccy,
                                 exchange=getattr(contract, "exchange", None))
        order_price = b._round_to_tick(raw, tick, "SELL")

        order = LimitOrder("SELL", qty, order_price)
        order.tif = "DAY"
        if card["action"] == DIRECT_SELL_ACTION:
            order.tif = "GTD"
            order.goodTillDate = _gtd_stamp(DIRECT_SELL_DAYS)
        order.outsideRth = b._outside_rth_ok(ccy)
        with get_portfolio_lock():
            trade = ib.placeOrder(contract, order)
        status, _filled = b._await_order_outcome(
            ib, trade, qty, timeout=8.0, until=b._ORDER_DONE_STATES + ("Submitted", "PreSubmitted"))
        status = status or "Submitted"
        try:
            refresh_portfolio_pending_orders_cache()
        except Exception:
            pass

        ack = b._order_ack_fields(trade)
        price_major = round(qu.quote_to_major(order_price, ccy), 4)
        log.info("review_sale_order_placed", id=suggestion_id, symbol=symbol, shares=qty,
                 price=order_price, ref=ref, magnifier=magnifier, currency=ccy,
                 route=getattr(contract, "exchange", ""),
                 order_status=status, position_before=book.long_shares, card_qty=card["quantity"],
                 perm_id=ack.get("perm_id"), order_id=ack.get("order_id"))
        now = datetime.utcnow()
        if status == "Filled":
            return _set(suggestion_id, "executed", f"Filled: sold {qty} @ {order_price}",
                        quantity=qty, limit_price=price_major, reviewed_at=now)
        if status in ("Cancelled", "ApiCancelled", "Inactive", "Rejected"):
            why = _order_error(trade)
            return _set(suggestion_id, "pending",
                        f"IBKR did not take the order ({status}{': ' + why if why else ''}) — nothing "
                        f"sold. Approve again to re-send.", reviewed_at=now)
        # The lifetime shown must be the TIF actually sent, not always "today" (a direct sell is GTD).
        lifetime = (f"good for {DIRECT_SELL_DAYS} sessions"
                    if card["action"] == DIRECT_SELL_ACTION else "good for today")
        return _set(suggestion_id, "submitted",
                    f"Sent to IBKR: SELL {qty} @ {order_price}, {lifetime} "
                    f"(order {ack.get('order_id')}; position before {book.long_shares})",
                    quantity=qty, limit_price=price_major, reviewed_at=now)
    except Exception as e:
        err = str(e) or type(e).__name__
        log.error("review_sale_execution_failed", id=suggestion_id, symbol=symbol, error=err)
        # Not back to "approved": if the failure came after the order left, a retry would send a
        # second one. A fresh approval re-reads the position and working orders first.
        return _set(suggestion_id, "pending",
                    f"Execution failed: {err}. Check IBKR for a working order, then approve again.")


# ── Covered call ───────────────────────────────────────────────────────────────────────────

def execute_review_covered_call(suggestion_id: int) -> str:
    """Send the SELL-to-open call order for a hand-approved covered-call review card."""
    from src.core.config import get_settings
    from src.portfolio import buyer as b
    from src.portfolio.connection import (_ensure_event_loop, get_portfolio_ib, get_portfolio_lock,
                                          refresh_portfolio_pending_orders_cache)
    card = _load(suggestion_id, (CALL_ACTION,))
    if card is None:
        return "skip"
    blocked = _preflight(suggestion_id)
    if blocked:
        return blocked
    symbol, ccy, exch = card["symbol"], card["currency"], card["exchange"]
    if ccy not in CALL_CURRENCIES:
        return _set(suggestion_id, "rejected",
                    f"Nothing sent: no option market the executor can write on for a {ccy} listing.",
                    reviewed_at=datetime.utcnow())
    if not _options_open(ccy):
        return _set(suggestion_id, "approved", _waiting("order goes out when that market is trading"))
    if not _claim(suggestion_id):
        return "skip"

    try:
        _ensure_event_loop()
        ib = get_portfolio_ib()
        book = read_book(ib, symbol, get_settings().portfolio.ibkr_account)
        if book is None:
            return _retry_or_release(suggestion_id, "IBKR positions could not be read")

        stock = broker_stock(symbol, "SMART" if ccy == "USD" else exch, ccy)
        with get_portfolio_lock():
            qualified = ib.qualifyContracts(stock)
        if not qualified or not stock.conId:
            return _retry_or_release(suggestion_id, "stock contract not resolved")
        with get_portfolio_lock():
            chains = ib.reqSecDefOptParams(stock.symbol, "", "STK", stock.conId)
        chain = pick_chain(chains, book.free_shares, ccy)
        if chain is None:
            return _set(suggestion_id, "rejected",
                        f"Nothing sent: the broker lists no {symbol} option this position can cover "
                        f"({book.free_shares} free shares).", reviewed_at=datetime.utcnow())
        lot = int(float(chain.multiplier or 100))
        contracts = max(0, min(card["quantity"], book.free_shares // lot))
        if contracts <= 0:
            log.warning("review_call_nothing_uncovered", id=suggestion_id, symbol=symbol, lot=lot,
                        long=book.long_shares, short_call_shares=book.short_call_shares,
                        working_sells=book.working_stock_sells + book.working_call_sells)
            return _set(suggestion_id, "rejected",
                        f"Nothing sent: no free {lot}-share lot. IBKR shows {book.long_shares} shares, "
                        f"{book.short_call_shares} pledged to short calls, "
                        f"{book.working_stock_sells + book.working_call_sells} already in sell orders.",
                        reviewed_at=datetime.utcnow())

        spot_quote = _last_price(ib, stock)
        if not spot_quote:
            return _retry_or_release(suggestion_id, "no stock price from IBKR")
        spot = float(qu.quote_to_major(spot_quote, ccy))     # strikes, cost and the card are in major units

        # Never below the card's strike, never closer than 5% to today's price, and — except for
        # The broker's average cost is the floor for EVERY card since 2026-12-16 (the deep tier used
        # to sit below cost on purpose; the XRO 63 call then capped a recovery to 81.85 on 74.61).
        cost_floor = book.avg_cost
        floor = max(float(card["strike"] or 0), spot * (1 + CALL_OTM_PCT), cost_floor)

        expiry = pick_expiry(chain.expirations, card["expiry"], date.today())
        if not expiry:
            return _set(suggestion_id, "pending", "Nothing sent: no listed expiry far enough out.")
        # Far under cost (the at-cost floor more than 20% above the spot — FSLR −41%, IREN −71%): a
        # near-dated call at cost has no bid. Rain, 2026-12-16: never lower the strike — walk the
        # listed expiries from the card's outward, one per month, up to DEEP_CALL_HORIZON_DAYS, and
        # send the FIRST whose bid clears the premium floor. A juicier near expiry wins over a far
        # one; if none pays, nothing goes out and the shares wait. Otherwise (the common case) the
        # nearest expiry may merely list no strike above the floor (AstraZeneca's November class
        # stopped at 135 against a 136 floor): try the next two before giving up.
        far = floor > spot * (1 + BREAKEVEN_REACH_PCT)
        candidates = call_expiry_walk(chain.expirations, expiry, date.today(), far)
        opt, bid, ask = None, None, None
        for exp_try in candidates:
            o = resolve_call(ib, stock, chain, exp_try, floor, spot)
            if o is None:
                continue
            b_, a_ = _option_bid_ask(ib, o)
            if far and not premium_ok(b_, lot, ccy):
                log.info("review_call_expiry_walk_no_bid", symbol=symbol, expiry=exp_try, strike=o.strike, bid=b_)
                continue
            opt, bid, ask = o, b_, a_
            break
        if opt is None:
            if far:
                return _retry_or_release(
                    suggestion_id, f"no worthwhile bid for a call at or above {floor:.2f} {ccy} on any "
                                   f"listed expiry up to {candidates[-1] if candidates else expiry}")
            return _set(suggestion_id, "pending",
                        f"Nothing sent: no listed call at or above {floor:.2f} {ccy} for {expiry} or the two expiries after it.")
        expiry = opt.lastTradeDateOrContractMonth[:8]
        strike_major = strike_in_major(opt.strike, spot)
        if not premium_ok(bid, lot, ccy):
            return _retry_or_release(
                suggestion_id, f"no worthwhile bid for the {strike_major:g} call {expiry} on {chain.exchange}")
        # Limit AT THE BID, as the option side's covered-call writer does (wheel._write_call ->
        # orders.sell_covered_call): the bid is already on the option's price grid and the order
        # fills now instead of resting for a day and coming back for another approval.
        order_price = round(float(bid), 4)

        # The broker LISTS a London strike in pence (13750) but VALIDATES an order in pounds: sent
        # as listed, the order dies with Error 478 "requested strike 13750, in contract 137.5"
        # (AstraZeneca, 2026-10-07). Elsewhere the two are the same figure.
        opt.strike = strike_major
        order = LimitOrder("SELL", contracts, order_price)
        # Review cards are day orders (one approval, one day); the holdings-page button is the
        # user's "no hurry" order and rests until it fills.
        no_hurry = card.get("signal") == HOLDINGS_CALL_SIGNAL
        order.tif = "GTC" if no_hurry else "DAY"
        order.outsideRth = False
        with get_portfolio_lock():
            trade = ib.placeOrder(opt, order)
        status, _filled = b._await_order_outcome(
            ib, trade, contracts, timeout=8.0, until=b._ORDER_DONE_STATES + ("Submitted", "PreSubmitted"))
        status = status or "Submitted"
        try:
            refresh_portfolio_pending_orders_cache()
        except Exception:
            pass

        ack = b._order_ack_fields(trade)
        log.info("review_call_order_placed", id=suggestion_id, symbol=symbol, contracts=contracts,
                 strike=strike_major, expiry=expiry, price=order_price, bid=bid, ask=ask, spot=spot,
                 exchange=chain.exchange, trading_class=opt.tradingClass, lot=lot, currency=ccy,
                 floor=round(floor, 2), avg_cost=round(book.avg_cost, 2), order_status=status,
                 perm_id=ack.get("perm_id"), order_id=ack.get("order_id"))
        now = datetime.utcnow()
        what = f"{contracts}× {symbol} {expiry} {strike_major:g}C @ {order_price} {ccy} on {chain.exchange} ({lot} sh/contract)"
        fields = dict(quantity=contracts, strike=float(strike_major), expiry=expiry,
                      limit_price=order_price, reviewed_at=now)
        if status == "Filled":
            return _set(suggestion_id, "executed", f"Filled: sold {what}", **fields)
        if status in ("Cancelled", "ApiCancelled", "Inactive", "Rejected"):
            why = _order_error(trade)
            return _set(suggestion_id, "pending",
                        f"IBKR did not take the order ({status}{': ' + why if why else ''}) — nothing "
                        f"sold. Approve again to re-send.", reviewed_at=now)
        return _set(suggestion_id, "submitted",
                    f"Sent to IBKR: SELL {what}, {'good till cancelled' if no_hurry else 'good for today'} "
                    f"(order {ack.get('order_id')}; short call shares before {book.short_call_shares})", **fields)
    except Exception as e:
        err = str(e) or type(e).__name__
        log.error("review_call_execution_failed", id=suggestion_id, symbol=symbol, error=err)
        return _set(suggestion_id, "pending",
                    f"Execution failed: {err}. Check IBKR for a working order, then approve again.")


# ── After the order ────────────────────────────────────────────────────────────────────────

def reconcile_review_orders() -> int:
    """Settle review cards whose order is no longer working: filled -> executed; ended unfilled or
    partly filled -> back to "pending" for a NEW manual approval. Never re-sends anything."""
    from src.core.config import get_settings
    from src.core.suggestions import REVIEW_ONLY_ACTIONS, TradeSuggestion
    from src.portfolio.connection import _ensure_event_loop, get_portfolio_ib
    with get_db() as db:
        cards = [(s.id, s.symbol, s.action, int(s.quantity or 0), s.review_note or "", s.reviewed_at)
                 for s in db.query(TradeSuggestion).filter(
                     TradeSuggestion.status == "submitted",
                     TradeSuggestion.action.in_(REVIEW_ONLY_ACTIONS)).all()]
    if not cards:
        return 0
    _ensure_event_loop()
    ib = get_portfolio_ib()
    settled = 0
    now = datetime.utcnow()
    for sid, symbol, action, qty, note, sent_at in cards:
        if sent_at and (now - sent_at).total_seconds() < RECONCILE_GRACE_SECONDS:
            continue
        book = read_book(ib, symbol, get_settings().portfolio.ibkr_account)
        if book is None:
            continue
        is_call = action == CALL_ACTION
        if (book.working_call_sells if is_call else book.working_stock_sells) > 0:
            continue                                   # still working — leave it alone
        m = re.search(r"(?:position|short call shares) before (\d+)", note)
        if not m:
            _set(sid, "pending", "Order is no longer working at IBKR and its outcome could not be "
                                 "read — check the position, then approve again if still needed.")
            settled += 1
            continue
        before = int(m.group(1))
        done = ((book.short_call_shares - before) // 100) if is_call else (before - book.long_shares)
        unit = "contract(s)" if is_call else "shares"
        if done >= qty:
            _set(sid, "executed", f"Filled: sold {qty} {unit}", reviewed_at=now)
        elif done > 0:
            _set(sid, "pending", f"{_PARTLY}: sold {done} of {qty} {unit}, then the order ended. "
                                 f"Approve again to send the remaining {qty - done}.",
                 quantity=qty - done)
        else:
            _set(sid, "pending", "Order ended unfilled. Approve again to re-send at the current price.")
        log.info("review_order_settled", id=sid, symbol=symbol, action=action, sold=done, of=qty)
        settled += 1
    return settled


def recover_stuck_executing(stale_seconds: float = EXECUTING_STALE_SECONDS) -> int:
    """Settle review cards left in "executing" by a restart, a crash or a hung send. The broker
    decides: a working sell order of the card's kind means the order did go out -> "submitted", and
    the reconcile pass settles it from there; no working order -> back to "pending" for a fresh
    approval. Never re-sends anything. A card younger than `stale_seconds` may still be on its way
    and is left alone. Returns the count recovered."""
    from src.core.config import get_settings
    from src.core.suggestions import REVIEW_ONLY_ACTIONS, TradeSuggestion
    from src.portfolio.connection import _ensure_event_loop, get_portfolio_ib
    now = datetime.utcnow()
    with get_db() as db:
        cards = [(s.id, s.symbol, s.action, s.reviewed_at)
                 for s in db.query(TradeSuggestion).filter(
                     TradeSuggestion.status == "executing",
                     TradeSuggestion.action.in_(REVIEW_ONLY_ACTIONS)).all()]
    cards = [c for c in cards if c[3] is None or (now - c[3]).total_seconds() >= stale_seconds]
    if not cards:
        return 0
    _ensure_event_loop()
    ib = get_portfolio_ib()
    recovered = 0
    for sid, symbol, action, since in cards:
        book = read_book(ib, symbol, get_settings().portfolio.ibkr_account)
        if book is None:
            log.warning("review_card_stuck_unreadable", id=sid, symbol=symbol)
            continue
        is_call = action == CALL_ACTION
        working = book.working_call_sells if is_call else book.working_stock_sells
        stuck_min = int((now - since).total_seconds() // 60) if since else None
        if working > 0:
            # The reconcile pass settles a "submitted" card from the "before" figure in its note.
            # The order is still working, so today's position is the best "before" we have (a
            # partial fill before this point would be counted as never sold — the note says so).
            marker = (f"short call shares before {book.short_call_shares}" if is_call
                      else f"position before {book.long_shares}")
            status = _set(sid, "submitted",
                          f"Sent to IBKR — recovered: the executor was interrupted while sending, but a "
                          f"working {'call' if is_call else 'sell'} order for it is at the broker "
                          f"(position read at recovery; {marker})", reviewed_at=now)
        else:
            status = _set(sid, "pending",
                          "Nothing sent: the executor was interrupted while sending this order (a restart "
                          "or a hung gateway call) and IBKR shows no working order for it. Check the "
                          "position, then approve again if still wanted.", reviewed_at=now)
        log.info("review_card_recovered", id=sid, symbol=symbol, action=action, working=working,
                 stuck_minutes=stuck_min, status=status)
        recovered += 1
    return recovered


def approved_review_cards() -> list[tuple[int, str, str]]:
    """Hand-approved review cards still to be sent, oldest first, as (id, symbol, action)."""
    from src.core.suggestions import REVIEW_ONLY_ACTIONS, TradeSuggestion, is_manual_review_approval
    with get_db() as db:
        return [(s.id, s.symbol, s.action)
                for s in db.query(TradeSuggestion).filter(
                    TradeSuggestion.status == "approved",
                    TradeSuggestion.action.in_(REVIEW_ONLY_ACTIONS)).order_by(TradeSuggestion.id.asc()).all()
                if is_manual_review_approval(s.review_note)]


# True until the first pass of this process has run: that pass recovers every "executing" card
# whatever its age, since a process that has just started cannot have a send in flight.
_first_pass = True


def run_review_orders() -> None:
    """One pass: recover cards a dead send left in "executing", settle ended orders, then send every
    hand-approved card — at most ONE per name. A sale and a call approved together on the same stock
    go a minute apart, so the second reads the position after the first has landed and can never
    commit the same shares twice."""
    global _first_pass
    recover_stuck_executing(0 if _first_pass else EXECUTING_STALE_SECONDS)
    _first_pass = False
    reconcile_review_orders()
    seen: set[str] = set()
    for sid, symbol, action in approved_review_cards():
        if symbol in seen:
            continue
        seen.add(symbol)
        execute_review_card(sid, action)


def execute_review_card(suggestion_id: int, action: str) -> str:
    if action == CALL_ACTION:
        return execute_review_covered_call(suggestion_id)
    return execute_review_stock_sale(suggestion_id)


def review_sale_blocks(days: int = REBUY_BLOCK_DAYS) -> dict[str, str]:
    """Names the compounder must not buy, each with the reason shown on /watchlist: a hand-approved
    sale is in flight, partly done, or was filled within the last `days`. Without this the buyer
    sees the freshly opened gap to target — the biggest in the queue — and buys back what was
    just sold."""
    from src.core.suggestions import TradeSuggestion, is_manual_review_approval
    now = datetime.utcnow()
    cutoff = now - timedelta(days=days)
    out: dict[str, str] = {}
    with get_db() as db:
        for s in db.query(TradeSuggestion).filter(
                TradeSuggestion.action.in_(STOCK_ACTIONS),
                TradeSuggestion.status.in_(("approved", "executing", "submitted", "executed", "pending"))
        ).order_by(TradeSuggestion.id.asc()).all():
            note = s.review_note or ""
            if s.status in ("executing", "submitted") or (
                    s.status == "approved" and is_manual_review_approval(note)):
                out[s.symbol] = "A sale you approved on a review card is being sent or is working at the broker."
            elif s.status == "pending" and note.startswith(_PARTLY):
                out[s.symbol] = "A sale you approved on a review card is partly filled; the rest awaits your approval."
            elif s.status == "executed" and s.reviewed_at and s.reviewed_at >= cutoff:
                until = s.reviewed_at + timedelta(days=days)
                out[s.symbol] = (f"Sold on a review card you approved on {s.reviewed_at:%Y-%m-%d}. "
                                 f"Not bought back before {until:%Y-%m-%d} ({days} days).")
    return out


def review_sale_blocked_symbols(days: int = REBUY_BLOCK_DAYS) -> set[str]:
    return set(review_sale_blocks(days))
