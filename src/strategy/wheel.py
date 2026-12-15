"""
Wheel strategy — detect put assignments and write covered calls.

Flow:
1. Detect expired/assigned puts (new stock position appears)
2. Update position records
3. Write covered calls on assigned stock
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from src.broker.account import get_stock_positions
from src.broker.orders import sell_covered_call
from src.core.config import get_settings
from src.core.database import get_db
from src.core.models import (
    Position, Trade, PositionStatus, TradeType, OrderStatus,
)
from src.core.logger import get_logger
from src.strategy.screener import screen_calls
from src.strategy.risk import RiskManager
from src.strategy.universe import UniverseManager
from src.strategy.wheel_rules import (stop_loss_triggered, effective_stop_pct, cc_write_blocked_by_stop,
                                      hold_clock_triggered, stop_decision, drawdown_from_high)
from src.strategy.lot_sale import sale_limit, reprice_decision, LIQUIDATION_SOURCES_ALL

log = get_logger(__name__)


def _realized_cc_premium_per_share(db, stock_pos) -> float:
    """
    Sum realized_pnl from CLOSED covered call positions on this stock since
    assignment. Returns a per-share figure.

    Unlike total_premium_collected (optimistic, at-write turnover tracker),
    this reflects actual realized premium after buybacks/assignments/expiry.
    Used for net_cost_basis calculations that drive strike selection.
    """
    closed_ccs = (
        db.query(Position)
        .filter(
            Position.symbol == stock_pos.symbol,
            Position.position_type == "covered_call",
            Position.status.in_([
                PositionStatus.CLOSED,
                PositionStatus.ASSIGNED,
                PositionStatus.EXPIRED,
            ]),
            Position.opened_at >= stock_pos.opened_at,
        )
        .all()
    )
    cc_total = sum((p.realized_pnl or 0) for p in closed_ccs)
    shares = max(stock_pos.quantity, 1)
    return cc_total / shares


def _confirmed_downtrend(symbol: str, spot: float) -> bool:
    """G4 for the below-breakeven CC: is this name in a confirmed downtrend?

    True only when spot is below its own 200d SMA AND has no 20-day upward
    momentum (spot <= its close 20 trading days ago). FAIL-SAFE: any missing /
    insufficient price history returns False, so a below-breakeven call is NEVER
    written without positive downtrend confirmation (markets trend up — only cap
    a loss on a name that is demonstrably not participating).
    """
    try:
        from src.portfolio.fmp import get_price_history
        prices = get_price_history(symbol, 300)   # ~300 calendar days → ≥200 closes
    except Exception:
        return False
    if not prices or len(prices) < 201 or not spot:
        return False
    ma200 = sum(prices[-200:]) / 200.0
    price_20d_ago = prices[-21]
    return spot < ma200 and spot <= price_20d_ago


def _ibkr_share_verdict(ibkr_shares, symbol: str, db_total_shares: int):
    """Reconcile a DB stock lot against live IBKR holdings before writing a CC / exiting.

    A lot sold via the live-exit path has no covered call, so check_called_away never
    closes it and its DB row can read phantom-OPEN until trade_sync reconciles — the naked
    call / naked short trap. This decides what to do with only a TRUSTED, non-empty read:

    - ibkr_shares is None/empty ({} may be a transient portfolio blip) → ('ok', db_total_shares):
      proceed on the DB; the sell_stock clamp still backstops any actual sale.
    - populated map that OMITS symbol, or shows < 1 lot → ('skip', None): shares are gone.
    - populated map with fewer shares than the DB → ('clamp', real_shares): size down.
    - otherwise → ('ok', db_total_shares).
    """
    if not ibkr_shares:
        return ("ok", db_total_shares)
    real = ibkr_shares.get(symbol, 0)
    if real < 100:
        return ("skip", None)
    if real < db_total_shares:
        return ("clamp", real)
    return ("ok", db_total_shares)


def _covered_call_contracts(db, symbol: str) -> int:
    """Covered-call CONTRACTS backing `symbol` right now — gap-safe against the sync lag.

    The `covered_call` Position rows are authoritative, but trade_sync writes them only
    AFTER a fill syncs. In that window (observed ~13 min) a naked call gets double-written:
    2026-07-30 LRCX held 100 shares yet sold 2× 400C, because every scan between the first
    fill (14:00) and the position sync (14:13) read covered=0 and wrote again. The old bridge
    (count today's FILLED SELL_CALL trades) was blind here because _write_call records the
    trade as SUBMITTED and trade_sync only flips it to FILLED later; it also counted trade
    ROWS, so a single qty=2 order under-counted.

    Fix: count `covered_call` positions opened BEFORE today, plus today's SELL_CALL coverage
    from the trade rows _write_call writes SYNCHRONOUSLY at placement — counting BOTH SUBMITTED
    and FILLED, and summing CONTRACTS not rows. Excluding today's positions stops the position
    and its originating trades from double-counting once the sync catches up.
    """
    from sqlalchemy import func as _func
    from datetime import date as _date
    today_str = _date.today().strftime("%Y-%m-%d")
    prior = db.query(Position).filter(
        Position.symbol == symbol,
        Position.status == PositionStatus.OPEN,
        Position.position_type == "covered_call",
        Position.opened_at < today_str,
    ).all()
    covered = sum(p.quantity for p in prior)
    today_qty = db.query(_func.coalesce(_func.sum(Trade.quantity), 0)).filter(
        Trade.symbol == symbol,
        Trade.trade_type == TradeType.SELL_CALL,
        Trade.order_status.in_([OrderStatus.SUBMITTED, OrderStatus.FILLED]),
        Trade.created_at >= today_str,
    ).scalar() or 0
    return int(covered) + int(today_qty)


def _assignment_strike(db, symbol: str, lots_needed: int) -> float | None:
    """Share-weighted ASSIGNMENT strike over the most recent assignments up to `lots_needed`
    lots — the price the shares were put to us at. With blended lots (215 + 105 → 160) a
    single trade's strike is wrong, so weight across the lots actually held. None when no
    assignment trade carries a strike (caller must fail closed)."""
    assignment_trades = db.query(Trade).filter(
        Trade.symbol == symbol,
        Trade.trade_type == TradeType.ASSIGNMENT,
    ).order_by(Trade.created_at.desc()).all()
    acc_lots = 0
    strike_num = 0.0
    for t in assignment_trades:
        if not t.strike or not t.quantity:
            continue
        take = min(t.quantity, lots_needed - acc_lots)
        if take <= 0:
            break
        strike_num += t.strike * take
        acc_lots += take
        if acc_lots >= lots_needed:
            break
    if acc_lots <= 0:
        return None
    return round(strike_num / acc_lots, 2)


LIQUIDATION_SOURCES = ("wheel_stop", "wheel_unwind")


def _hold_clock_days(rc) -> int:
    """wheel_max_hold_days when the hold clock is on, else 0 (2026-12-05)."""
    if not getattr(rc, "wheel_hold_clock_enabled", False):
        return 0
    return int(getattr(rc, "wheel_max_hold_days", 0) or 0)


def _first_assigned_at(db, symbol: str):
    """Earliest opened_at over the symbol's OPEN wheel stock lots (a top-up does not reset the clock).
    None when the DB is unavailable or no lot is open — the clock then fails closed."""
    try:
        rows = db.query(Position.opened_at).filter(
            Position.symbol == symbol, Position.status == PositionStatus.OPEN,
            Position.position_type == "stock", Position.is_wheel == True).all()
    except Exception:
        return None
    dates = [r[0] for r in rows if r[0] is not None]
    return min(dates) if dates else None



def _reconcile_liquidation_suggestions(db) -> int:
    """Flip stale wheel_stop / wheel_unwind sale markers so they cannot block a lot forever.

    The sale itself is a DAY limit order; nothing in trade_sync matches a stock-sale
    suggestion to its fill (that matching is keyed on strike/expiry). Without this, every
    stop/unwind marker stayed "submitted" for good — the 2026-11-04 first run left FTNT's
    unfilled sale marker in place, which would have blocked both the next day's retry and
    any covered call on the still-held lot. Rule: a marker whose symbol has a FILLED
    SELL_STOCK trade at/after its creation → "filled"; a marker from an earlier UTC day
    (its DAY order is dead) → "expired". Today's markers stay live. Returns rows changed."""
    from src.core.suggestions import TradeSuggestion
    from datetime import date as _date
    today_start = datetime.combine(_date.today(), datetime.min.time())
    rows = db.query(TradeSuggestion).filter(
        TradeSuggestion.action == "sell_stock",
        TradeSuggestion.source.in_(LIQUIDATION_SOURCES),
        TradeSuggestion.status == "submitted",
    ).all()
    changed = 0
    for sg in rows:
        filled = db.query(Trade).filter(
            Trade.symbol == sg.symbol,
            Trade.trade_type == TradeType.SELL_STOCK,
            Trade.order_status == OrderStatus.FILLED,
            Trade.created_at >= sg.created_at,
        ).first()
        if filled:
            sg.status = "filled"
            sg.review_note = "Filled at IBKR (reconciled by the wheel)"
            changed += 1
        elif sg.created_at and sg.created_at < today_start:
            sg.status = "expired"
            sg.review_note = "DAY sale order not filled — marker expired (reconciled by the wheel)"
            changed += 1
    if changed:
        db.commit()
        log.info("liquidation_markers_reconciled", changed=changed)
    return changed


def _liquidation_in_flight(db, symbol: str) -> bool:
    """True while a stop/unwind stock sale for `symbol` placed TODAY is submitted and not
    yet seen filled. The CC writer and the pre-market exit must leave such a lot alone —
    never write a new call on shares that are on their way out. Older markers are dead
    DAY orders (see _reconcile_liquidation_suggestions) and never block."""
    from src.core.suggestions import TradeSuggestion
    from datetime import date as _date
    today_start = datetime.combine(_date.today(), datetime.min.time())
    return db.query(TradeSuggestion).filter(
        TradeSuggestion.symbol == symbol,
        TradeSuggestion.action == "sell_stock",
        TradeSuggestion.source.in_(LIQUIDATION_SOURCES),
        TradeSuggestion.status == "submitted",
        TradeSuggestion.created_at >= today_start,
    ).count() > 0


def _ibkr_short_calls(symbol: str) -> list[dict] | None:
    """Short CALL contracts IBKR holds on `symbol` right now: [{expiry, strike, qty, avg_cost}].
    None when the read fails — callers fail CLOSED (never sell shares with the call side unverified).

    2026-12-04 MSFT: the stop sold the lot 5 min after the writer had sold a fresh 487.5C. The DB
    `covered_call` row is created by the 15-min position sync, so the DB read "no call" and the
    stop left a naked short call. IBKR's own position list is the truth the sale must check."""
    try:
        from src.broker.account import get_option_positions
        items = get_option_positions()
    except Exception as e:
        log.warning("ibkr_option_positions_unavailable", symbol=symbol, error=str(e))
        return None
    out: list[dict] = []
    for p in items or []:
        c = p.contract
        if c.symbol != symbol or getattr(c, "right", "") != "C" or p.position >= 0:
            continue
        out.append({"expiry": c.lastTradeDateOrContractMonth, "strike": float(c.strike),
                    "qty": int(abs(p.position)), "avg_cost": float(getattr(p, "averageCost", 0.0) or 0.0)})
    return out


def reconcile_short_calls(db, symbol: str, open_calls: list, ibkr_calls: list[dict] | None):
    """Make the DB's open covered_call rows agree with IBKR's short calls BEFORE a lot sale.
    Every IBKR short call missing from the DB (sold this quarter-hour, not yet synced) gets its
    row booked here so the buyback loop sees it. Returns the full list to buy back, or None when
    IBKR could not be read (fail closed: the caller keeps the lot and retries next pass)."""
    if ibkr_calls is None:
        return None
    result = list(open_calls)
    for c in ibkr_calls:
        if any(str(p.expiry) == str(c["expiry"]) and abs(float(p.strike or 0) - c["strike"]) < 1e-6
               for p in result):
            continue
        prem = c["avg_cost"] / 100.0
        pos = Position(symbol=symbol, status=PositionStatus.OPEN, position_type="covered_call",
                       strike=c["strike"], expiry=c["expiry"], entry_premium=prem, quantity=c["qty"],
                       total_premium_collected=prem * c["qty"] * 100, is_wheel=True,
                       opened_at=datetime.utcnow())
        db.add(pos)
        db.flush()
        log.warning("short_call_booked_from_ibkr_before_sale", symbol=symbol, strike=c["strike"],
                    expiry=c["expiry"], qty=c["qty"],
                    note="IBKR shows a short call the DB had not synced yet — booked, will be bought back first")
        result.append(pos)
    return result


def reprice_lot_sales(db, currency: str = "USD") -> dict[str, str]:
    """Walk every resting lot sale placed TODAY (stop / unwind / exit) to the live bid.

    2026-11-24 (Rain): the ADSK exit sale rested at a stale bid for 47 minutes while every
    scan returned early on its "submitted" marker. Now each CC scan and stop pass re-judges
    the resting order with a fresh two-sided quote (lot_sale.reprice_decision):
      modify — new marketable limit (bid × (1 − pad), an exit never under strike + fee);
      cancel — an EXIT whose condition is gone (mid < strike + fee): order cancelled, marker
               expired, so the same scan can write the covered call instead;
      keep   — unusable quote or the limit already sits where it should.
    A marker whose order is no longer open at IBKR and has no fill (cancelled by hand,
    rejected, swept) is expired so it cannot block the lot for the rest of the day — the exact
    hole the ADSK unwind fell into. Returns {symbol: action}. Fail-safe: any IBKR error → {}.
    """
    from src.core.suggestions import TradeSuggestion
    from datetime import date as _date
    rc = get_settings().risk
    if not getattr(rc, "wheel_sale_reprice_enabled", True):
        return {}
    pad = float(getattr(rc, "wheel_sale_bid_pad_pct", 0.0005))
    fee = float(getattr(rc, "wheel_sell_fee_per_share", 0.04))
    today_start = datetime.combine(_date.today(), datetime.min.time())
    markers = db.query(TradeSuggestion).filter(
        TradeSuggestion.action == "sell_stock",
        TradeSuggestion.source.in_(LIQUIDATION_SOURCES_ALL),
        TradeSuggestion.status == "submitted",
        TradeSuggestion.created_at >= today_start,
    ).all()
    if not markers:
        return {}
    from src.broker.orders import get_open_orders, modify_limit_price, cancel_order
    from src.broker.market_data import get_stock_live_quote
    from src.scheduler.jobs import _order_is_ours
    try:
        open_orders = get_open_orders()
    except Exception as e:
        log.warning("wheel_lot_sale_reprice_no_orders", error=str(e))
        return {}
    out: dict[str, str] = {}
    for sg in markers:
        sym = sg.symbol
        cands = [t for t in open_orders
                 if str(getattr(t.contract, "symbol", "")).upper() == sym.upper()
                 and str(getattr(t.contract, "secType", "")).upper() == "STK"
                 and str(getattr(t.order, "action", "")).upper() == "SELL"
                 and _order_is_ours(t)]
        if not cands:
            filled = db.query(Trade).filter(
                Trade.symbol == sym,
                Trade.trade_type == TradeType.SELL_STOCK,
                Trade.order_status == OrderStatus.FILLED,
                Trade.created_at >= sg.created_at,
            ).first()
            if filled:
                sg.status = "filled"
                sg.review_note = "Filled at IBKR (reconciled by the wheel)"
            else:
                sg.status = "expired"
                sg.review_note = ("Sale order no longer open at IBKR and no fill seen — marker "
                                  "cleared so the lot can be re-judged (reprice_lot_sales)")
                log.warning("wheel_lot_sale_order_gone", symbol=sym, source=sg.source,
                            limit=sg.limit_price)
            out[sym] = "filled" if filled else "gone"
            continue
        cands.sort(key=lambda t: abs(float(getattr(t.order, "totalQuantity", 0) or 0) - float(sg.quantity or 0)))
        t = cands[0]
        quote = get_stock_live_quote(sym, "SMART", currency)
        if quote is None:
            out[sym] = "keep"
            continue
        bid, ask, _last = quote
        floor = None
        if sg.source == "wheel_exit":
            strike = _assignment_strike(db, sym, max(1, int(sg.quantity or 100) // 100))
            if strike is not None:
                floor = strike + fee
        current = float(getattr(t.order, "lmtPrice", 0) or 0) or (float(sg.limit_price) if sg.limit_price else None)
        action, new = reprice_decision(sg.source, bid, ask, current, exit_floor=floor, pad_pct=pad)
        if action == "modify":
            try:
                modify_limit_price(t, new)
            except Exception as e:
                log.warning("wheel_lot_sale_reprice_failed", symbol=sym, error=str(e))
                out[sym] = "keep"
                continue
            sg.limit_price = new
            sg.review_note = f"Re-priced to {new} (bid {round(bid, 2)}) by the wheel — awaiting fill"
            row = db.query(Trade).filter(Trade.order_id == t.order.orderId,
                                         Trade.trade_type == TradeType.SELL_STOCK).first()
            if row is not None:
                row.fill_price = new
            log.info("wheel_lot_sale_repriced", symbol=sym, source=sg.source, old=current,
                     new=new, bid=round(bid, 2), ask=round(ask, 2))
        elif action == "cancel":
            try:
                cancel_order(t)
            except Exception as e:
                log.warning("wheel_lot_sale_cancel_failed", symbol=sym, error=str(e))
                out[sym] = "keep"
                continue
            sg.status = "expired"
            sg.review_note = (f"Exit condition gone (mid {round((bid + ask) / 2, 2)} < "
                              f"{round(floor, 2)}) — sale cancelled, covered call may be written")
            row = db.query(Trade).filter(Trade.order_id == t.order.orderId,
                                         Trade.trade_type == TradeType.SELL_STOCK).first()
            if row is not None:
                row.order_status = OrderStatus.CANCELLED
            log.info("wheel_exit_sale_cancelled_condition_lost", symbol=sym, bid=round(bid, 2),
                     ask=round(ask, 2), floor=round(floor, 2))
        out[sym] = action
    db.commit()
    return out


def _sell_lot_direct(db, symbol: str, shares: int, bid: float, *, source: str,
                     rationale: str, signal: str, current_price: float | None,
                     currency: str = "USD", start_limit: float | None = None):
    """Sell `shares` of a wheel lot NOW at a limit of `bid` and record it — the stop and the
    package unwind both end here. Direct order (not a suggestion awaiting approval: only
    auto_approve_options/portfolio exist, so a sell_stock suggestion would sit unapproved),
    recorded exactly like _write_call records a covered call: a SUBMITTED Trade row plus a
    TradeSuggestion(status="submitted") so the sale shows on /suggestions and trade_sync can
    reconcile the fill. orders.sell_stock itself clamps to the shares IBKR shows held and
    refuses on a flat position (fail-closed) — the naked-short guard stays inside the order
    helper. Returns the IBTrade or None."""
    from src.broker.orders import sell_stock
    from src.core.suggestions import TradeSuggestion
    from datetime import timedelta
    if shares <= 0 or not bid or bid <= 0:
        return None
    # 2026-11-24: a hair UNDER the bid so the sale is marketable when it reaches IBKR (the
    # ADSK exit at exactly the bid arrived 12 s later under the market and rested all day).
    limit = sale_limit(bid, getattr(get_settings().risk, "wheel_sale_bid_pad_pct", 0.0005))
    if limit is None:
        return None
    # 2026-12-15: the package unwind starts the sale at the stock's mid and walks it down to this
    # marketable limit (work_limit_order); every other caller sells marketable at once.
    if start_limit is not None and start_limit > limit:
        limit = round(float(start_limit), 2)
    bid = limit
    trade = sell_stock(symbol, shares, limit_price=round(bid, 2), currency=currency)
    if not trade:
        log.warning("wheel_lot_sell_not_placed", symbol=symbol, shares=shares, source=source)
        return None
    db.add(Trade(
        position_id=None,
        symbol=symbol,
        trade_type=TradeType.SELL_STOCK,
        strike=0.0,
        expiry="",
        premium=0.0,
        quantity=shares,
        fill_price=round(bid, 2),
        commission=0.0,
        order_id=trade.order.orderId,
        order_status=OrderStatus.SUBMITTED,
        notes=f"{source}: sell {shares} {symbol} @ {round(bid, 2)} — {signal}",
    ))
    db.add(TradeSuggestion(
        symbol=symbol,
        action="sell_stock",
        order_type="LMT",
        quantity=shares,
        limit_price=round(bid, 2),
        source=source,
        tier="wheel",
        signal=signal,
        rationale=rationale,
        current_price=round(current_price, 2) if current_price else None,
        status="submitted",
        reviewed_at=None,
        review_note="Pending fill — submitted to IBKR",
        rank=1,
        rank_score=1.0,
        funding_source="wheel",
        expires_at=datetime.utcnow() + timedelta(days=30),
    ))
    db.commit()
    log.info("wheel_lot_sell_placed", symbol=symbol, shares=shares, limit=round(bid, 2),
             source=source, order_id=trade.order.orderId)
    return trade


class WheelManager:
    """Manages the wheel: assignment detection → covered call writing."""

    def __init__(self, risk: RiskManager, universe: UniverseManager | None = None):
        self.risk = risk
        self.universe = universe or UniverseManager()
        self.cfg = get_settings().strategy

    def check_assignments(self) -> list[str]:
        """
        Detect put assignments by comparing IBKR stock positions
        against our tracked short puts that have expired.
        Returns list of newly assigned symbols.
        """
        log.info("checking_assignments")
        assigned_symbols: list[str] = []

        # Get current stock positions from broker
        stock_positions = get_stock_positions()

        with get_db() as db:
            # Find short puts that should have expired
            expired_puts = (
                db.query(Position)
                .filter(
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "short_put",
                )
                .all()
            )

            today = datetime.now().strftime("%Y%m%d")

            for put_pos in expired_puts:
                symbol = put_pos.symbol

                # EARLY ASSIGNMENT (2026-11-20, THC 280P exercised the evening before its
                # 11-20 expiry): the stock-delivery fill is proof of assignment on ANY day, so
                # book it as soon as trade_sync has pulled it. The expiry gate below is only
                # for the worthless-expiry path. Without this, the lot sat unbooked all expiry
                # day — open put on the dashboard, 100 shares at IBKR, no covered call, stop
                # check blind — until the 00:20 check the morning after.
                from src.broker.trade_sync import assignment_delivery_fill
                if put_pos.expiry and put_pos.expiry >= today:
                    early = assignment_delivery_fill(
                        db, symbol, put_pos.strike, put_pos.opened_at, put_pos.quantity)
                    if early is not None:
                        log.info("put_assigned_early", symbol=symbol, strike=put_pos.strike,
                                 expiry=put_pos.expiry, delivery_at=str(early.created_at))
                        self._handle_assignment(db, put_pos, symbol)
                        assigned_symbols.append(symbol)
                    continue

                # Only act once the expiry day has fully PASSED (strict <).
                # Comparing <= today fires at 00:00 ET on expiry day, before the
                # option has actually expired — premature. Matches trade_sync.
                if put_pos.expiry and put_pos.expiry < today:
                    # IBKR is the source of truth. A worthless expiry is booked
                    # by IBKR as a buy-to-close (BUY_PUT, ~$0). If such a closing
                    # fill exists, the put was NOT assigned — let trade_sync mark
                    # it EXPIRED/CLOSED. Stock presence alone is NOT evidence of
                    # assignment: a covered call on the same symbol always has
                    # stock behind it, which previously caused worthless-expired
                    # puts to be misread as assigned.
                    # Assignment is proven by the stock-DELIVERY fill (BUY_STOCK at
                    # ~strike, dated after the put opened) — NOT by the absence of a $0
                    # buy-to-close. IBKR books a $0 BUY_PUT close for assignments too, so
                    # the old "$0 close ⇒ worthless" test skipped every real assignment.
                    delivery = assignment_delivery_fill(
                        db, symbol, put_pos.strike, put_pos.opened_at, put_pos.quantity)
                    if delivery is not None:
                        # Stock was delivered → genuine assignment (blend / create lot).
                        self._handle_assignment(db, put_pos, symbol)
                        assigned_symbols.append(symbol)
                        continue

                    closing_fill = (
                        db.query(Trade)
                        .filter(
                            Trade.symbol == symbol,
                            Trade.strike == put_pos.strike,
                            Trade.expiry == put_pos.expiry,
                            Trade.trade_type == TradeType.BUY_PUT,
                            Trade.order_status == OrderStatus.FILLED,
                            Trade.created_at >= put_pos.opened_at,
                        )
                        .first()
                    )
                    if closing_fill:
                        # $0 buy-to-close and NO stock delivery → worthless expiry;
                        # trade_sync is the sole source of truth for booking it CLOSED.
                        log.info("put_expiry_worthless_ibkr_confirmed",
                                 symbol=symbol, strike=put_pos.strike,
                                 expiry=put_pos.expiry)
                        continue

                    # Neither delivery nor a $0 close yet — do NOT mark expired locally;
                    # defer to the next sync (avoids timezone flipping, e.g. AUD options
                    # expiring in Sydney time while the server clock is behind).
                    log.debug("put_expiry_pending_ibkr_confirmation",
                              symbol=symbol, expiry=put_pos.expiry)

        log.info("assignment_check_done", assigned=assigned_symbols)
        return assigned_symbols

    def _handle_assignment(self, db, put_pos: Position, symbol: str) -> None:
        """Process a put assignment — close the put, blend shares into the lot.

        Dedup key = the assigned PUT itself (one ASSIGNMENT Trade per
        position_id). If this put already has an ASSIGNMENT trade, the whole
        assignment (put close + stock blend) already happened on a prior cycle,
        so we return before touching anything. This is what makes the handler
        safe against the re-fire path: trade_sync keeps reopening the put while
        it is still live in IBKR, so check_assignments re-selects it repeatedly.

        Multiple assignments of the SAME symbol at DIFFERENT strikes are BLENDED
        into one open wheel stock row — a share-weighted cost basis with summed
        quantity and premiums (matches the MarsWalk engine blend). The old guard
        skipped the second assignment on "a stock row already exists", which
        silently dropped the second lot's shares, leaving them naked + invisible
        to covered-call writing.
        """
        log.info(
            "put_assigned",
            symbol=symbol,
            strike=put_pos.strike,
            premium=put_pos.entry_premium,
        )

        # Close the put position
        put_pos.status = PositionStatus.ASSIGNED
        put_pos.closed_at = datetime.utcnow()

        # Dedup on THIS put: an ASSIGNMENT trade for this position_id means the
        # assignment was already fully processed (put closed + shares blended).
        # Re-fire (trade_sync reopening the still-live put) is then a no-op. This
        # MUST gate the stock mutation too, not just the Trade row — otherwise a
        # re-fire would double-count the assigned shares.
        existing_assignment = (
            db.query(Trade)
            .filter(
                Trade.position_id == put_pos.id,
                Trade.trade_type == TradeType.ASSIGNMENT,
            )
            .first()
        )
        if existing_assignment:
            log.info("assignment_already_processed", symbol=symbol,
                     put_id=put_pos.id, note="skipping duplicate assignment")
            return

        db.add(Trade(
            position_id=put_pos.id,
            symbol=symbol,
            trade_type=TradeType.ASSIGNMENT,
            strike=put_pos.strike or 0,
            expiry=put_pos.expiry or "",
            premium=0,
            quantity=put_pos.quantity,
            fill_price=put_pos.strike or 0,
            order_status=OrderStatus.FILLED,
            notes="Put assigned — received 100 shares",
        ))

        # Blend into the existing open wheel stock lot if one exists, else create
        # it. Share-weighted cost basis so a second assignment at a different
        # strike folds in correctly (e.g. 215 + 105 → 160), with summed shares
        # and premiums. Formula mirrors MarsWalk engine.py.
        new_qty = 100 * put_pos.quantity
        add_basis = (put_pos.strike or 0) - put_pos.entry_premium
        from src.core.config import get_settings as _gs
        exit_mode_enabled = _gs().risk.wheel_exit_mode_enabled

        existing_stock = db.query(Position).filter(
            Position.symbol == symbol,
            Position.status == PositionStatus.OPEN,
            Position.position_type == "stock",
            Position.is_wheel == True,
        ).first()

        if existing_stock:
            old_qty = existing_stock.quantity or 0
            old_basis = existing_stock.cost_basis or 0.0
            tot_qty = old_qty + new_qty
            blended_basis = (
                (old_basis * old_qty + add_basis * new_qty) / tot_qty
                if tot_qty else add_basis
            )
            existing_stock.cost_basis = blended_basis
            existing_stock.quantity = tot_qty
            existing_stock.total_premium_collected = (
                (existing_stock.total_premium_collected or 0.0)
                + put_pos.total_premium_collected
            )
            # Arm exit mode if newly enabled; never downgrade an armed lot.
            if exit_mode_enabled and not existing_stock.wheel_exit_mode:
                existing_stock.wheel_exit_mode = True
            log.info("assignment_blended", symbol=symbol,
                     old_qty=old_qty, add_qty=new_qty, new_qty=tot_qty,
                     old_basis=round(old_basis, 2),
                     add_basis=round(add_basis, 2),
                     new_basis=round(blended_basis, 2))
            return

        # Create stock position (cost basis = strike - premium received)
        cost_basis = add_basis
        stock_pos = Position(
            symbol=symbol,
            status=PositionStatus.OPEN,
            position_type="stock",
            cost_basis=cost_basis,
            quantity=new_qty,
            total_premium_collected=put_pos.total_premium_collected,
            is_wheel=True,
            wheel_exit_mode=exit_mode_enabled,
        )
        db.add(stock_pos)
        if exit_mode_enabled:
            log.info("wheel_exit_mode_activated", symbol=symbol,
                     cost_basis=round(cost_basis, 2))

    def _handle_expiry_worthless(self, db, put_pos: Position) -> None:
        """Put expired worthless — full premium is profit."""
        log.info(
            "put_expired_worthless",
            symbol=put_pos.symbol,
            strike=put_pos.strike,
            premium=put_pos.entry_premium,
        )
        put_pos.status = PositionStatus.EXPIRED
        put_pos.closed_at = datetime.utcnow()
        put_pos.realized_pnl = put_pos.total_premium_collected

    def check_pre_market_exit(self) -> list[str]:
        """
        Pre-market wheel-exit check.

        For each currently-uncovered wheel stock position, fetch a live
        quote and create a sell_stock suggestion if the mid-price is at
        or above (assignment_strike + sell_fee_per_share).

        Threshold uses the original ASSIGNMENT trade's strike — not the
        stored cost_basis (which is strike - premium). Reading 1: the rule
        fires at "called away" level. CC premium accumulated during the
        wheel is bonus, not part of the exit threshold.

        Quote validation: requires a two-sided quote with bid > 0,
        ask > 0, and (ask - bid) / mid < 2% to reject phantom oddlot
        pre-market quotes.

        Returns list of symbols where a suggestion was created.
        """
        if not self.cfg.wheel_enabled:
            return []

        from src.core.config import get_settings as _gs
        from src.core.suggestions import create_suggestion
        from src.broker.market_data import get_stock_live_quote
        from src.core.models import Trade, TradeType, OrderStatus

        sell_fee = _gs().risk.wheel_sell_fee_per_share
        fired: list[str] = []

        log.info("wheel_exit_scan_started")

        with get_db() as db:
            stock_positions = (
                db.query(Position)
                .filter(
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "stock",
                    Position.is_wheel == True,
                )
                .all()
            )

            from src.broker.orders import get_cached_open_orders
            open_orders = get_cached_open_orders()

            # Reconcile DB stock lots against live IBKR holdings BEFORE deciding to exit —
            # same read write_covered_calls uses. Without this the exit path sizes off a
            # stale DB count: a call-away/assignment that reduced IBKR shares but never
            # decremented the DB row leaves an inflated total, so lots_needed − covered
            # manufactures phantom "uncovered" lots and fires a sell on shares that are in
            # fact fully covered — the 2026-08-25 CTAS incident (db=400 ibkr=200, 200 fully
            # covered, exit sold the covered 200 → 2 naked calls). Fail-safe: a raised read
            # yields None and we proceed on the DB; the sell_stock clamp still backstops.
            try:
                ibkr_shares = get_stock_positions()          # {symbol: shares}, non-zero only
            except Exception as e:
                ibkr_shares = None                           # untrusted read → skip reconcile
                log.warning("wheel_exit_ibkr_shares_unavailable", error=str(e))

            symbols_seen = set()
            for stock_pos in stock_positions:
                symbol = stock_pos.symbol
                if symbol in symbols_seen:
                    continue
                symbols_seen.add(symbol)

                # Same uncovered-detection logic as write_covered_calls
                all_stock = db.query(Position).filter(
                    Position.symbol == symbol,
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "stock",
                    Position.is_wheel == True,
                ).all()
                total_shares = sum(p.quantity for p in all_stock)
                lots_needed = total_shares // 100

                # Clamp/skip to real IBKR holdings, exactly as write_covered_calls does, so a
                # stale DB lot can never manufacture a phantom uncovered lot to sell.
                _verdict, _real = _ibkr_share_verdict(ibkr_shares, symbol, total_shares)
                if _verdict == "skip":
                    log.info("wheel_exit_skip_no_ibkr_shares", symbol=symbol,
                             db_shares=total_shares,
                             ibkr_shares=(ibkr_shares or {}).get(symbol, 0),
                             note="DB lot not held at IBKR (likely sold, DB not yet synced) — skip")
                    continue
                if _verdict == "clamp":
                    log.info("cc_clamp_to_ibkr_shares", symbol=symbol,
                             db_shares=total_shares, ibkr_shares=_real)
                    total_shares = _real
                    lots_needed = total_shares // 100

                if _liquidation_in_flight(db, symbol):
                    continue  # stop/unwind sale already on its way — nothing to exit

                covered_contracts = _covered_call_contracts(db, symbol)

                pending_contracts = sum(
                    o.get("qty", 0) for o in open_orders
                    if o.get("symbol") == symbol and o.get("right") == "C"
                )
                from src.core.suggestions import TradeSuggestion
                pending_db = db.query(TradeSuggestion).filter(
                    TradeSuggestion.symbol == symbol,
                    TradeSuggestion.action == "sell_covered_call",
                    TradeSuggestion.status == "submitted",
                ).count()
                pending_contracts += pending_db

                lots_to_cover = lots_needed - covered_contracts - pending_contracts
                if lots_to_cover <= 0:
                    continue  # has CC coverage — wheel handles this

                # Live-price exit decision (shared with the covered-call writer): sell the
                # shares directly when the live mid is at/above the share-weighted called-away
                # (assignment) level + fee. One source of truth so the CC writer and this
                # pre-market job can never disagree. Sell only the UNCOVERED shares — those NOT
                # backing an open/pending covered call — so an exit can never strip collateral
                # off a live CC and leave it naked.
                uncovered_shares = total_shares - (covered_contracts + pending_contracts) * 100
                if self._live_exit_opportunity(db, symbol, total_shares, lots_needed,
                                               sell_shares=uncovered_shares):
                    fired.append(symbol)

        log.info("wheel_exit_scan_completed", symbols=fired)
        return fired

    def _live_exit_opportunity(self, db, symbol: str, total_shares: int, lots_needed: int,
                               sell_shares: int | None = None) -> bool:
        """True when a LIVE quote shows the stock is already at/above its share-weighted
        called-away (assignment) level + sell fee — i.e. selling the shares directly beats
        writing a covered call. Creates a `sell_stock` suggestion (once) and returns True so
        the caller sells directly instead of writing a CC.

        Shared by `check_pre_market_exit` and `write_covered_calls` so both use ONE threshold
        and quote rule (no divergence). The threshold uses the original ASSIGNMENT strike —
        the price the shares were put to us at — NOT the stored cost_basis (strike − premium);
        accumulated CC premium is bonus, not part of the exit bar. Requires a two-sided quote
        with (ask − bid)/mid < 2% to reject phantom pre-market oddlot prints. This uses a fresh
        live price, unlike the CC screener which reads the stale daily-close.

        `sell_shares` is how many shares to actually sell — the UNCOVERED shares only
        (total_shares minus what existing covered calls back). Selling `total_shares` would
        dump shares that are collateral for open CCs and leave those calls naked; on a fully
        uncovered lot it equals total_shares (unchanged). Defaults to total_shares when the
        caller does not supply it (fully-uncovered / backward-compatible). The threshold is
        still weighted over lots_needed (the whole assigned lot) — the exit bar is unchanged;
        only the sold quantity is scoped to the uncovered portion.
        """
        from src.core.config import get_settings as _gs
        from src.core.suggestions import create_suggestion, TradeSuggestion
        from src.broker.market_data import get_stock_live_quote
        from src.core.models import Trade, TradeType

        qty_to_sell = total_shares if sell_shares is None else sell_shares
        if qty_to_sell <= 0:
            return False  # nothing uncovered to sell (shares already fully backing CCs)

        # Dedup: an exit sale already queued for this name → sell directly (skip CC), don't duplicate.
        already = db.query(TradeSuggestion).filter(
            TradeSuggestion.symbol == symbol,
            TradeSuggestion.action == "sell_stock",
            TradeSuggestion.source == "wheel_exit",
            TradeSuggestion.status == "submitted",
        ).count()
        if already:
            return True

        # Share-weighted called-away level across the most-recent assignments up to the held lot
        # count. With blended lots (e.g. 215 + 105 → 160) a single trade's strike is wrong — using
        # the latest would dump the whole lot at a loss.
        strike = _assignment_strike(db, symbol, lots_needed)   # share-weighted called-away level
        if strike is None:
            log.warning("wheel_exit_no_assignment_strike", symbol=symbol,
                        note="cannot compute threshold without strike")
            return False

        sell_fee = _gs().risk.wheel_sell_fee_per_share
        threshold = strike + sell_fee

        quote = get_stock_live_quote(symbol)
        if quote is None:
            log.info("wheel_exit_no_quote", symbol=symbol)
            return False
        bid, ask, last = quote
        mid = (bid + ask) / 2
        spread_pct = (ask - bid) / mid if mid > 0 else 1.0
        if spread_pct >= 0.02:
            log.info("wheel_exit_spread_too_wide", symbol=symbol, bid=bid, ask=ask,
                     spread_pct=round(spread_pct, 4))
            return False
        if mid < threshold:
            log.info("wheel_exit_below_threshold", symbol=symbol, mid=round(mid, 2),
                     threshold=round(threshold, 2), strike=strike)
            return False

        # Conditions met — sell the stock directly instead of writing a covered call.
        # 2026-11-24: limit a hair under the bid (marketable on arrival) but never under the
        # exit bar itself; reprice_lot_sales walks it with the bid on every later scan.
        exit_limit = max(sale_limit(bid, getattr(_gs().risk, "wheel_sale_bid_pad_pct", 0.0005)) or bid,
                         round(threshold, 2))
        create_suggestion(
            symbol=symbol,
            action="sell_stock",
            quantity=qty_to_sell,
            limit_price=exit_limit,
            source="wheel_exit",
            signal=f"mid={round(mid, 2)} strike={strike} fee={sell_fee}",
            rationale=(
                f"Exit opportunity: live mid ${round(mid, 2)} >= assignment ${strike} + fee "
                f"${sell_fee}. Sell {qty_to_sell} uncovered shares of {symbol} directly at/above "
                f"the called-away level instead of writing a covered call."
            ),
            current_price=mid,
            order_type="LMT",
            funding_source="wheel",
        )
        log.info("wheel_exit_suggestion_fired", symbol=symbol, mid=round(mid, 2),
                 strike=strike, shares=qty_to_sell)
        return True

    def _spy_below_ma200(self) -> bool | None:
        """True/False when the risk module knows where SPY last CLOSED against its 200-day average
        (prior completed close — Rain 2026-12-04, after the live-bar flag flipped 20%→10% between the
        09:35 and 10:05 passes), None when it does not (the stop then stays at its base distance)."""
        try:
            regime = self.risk.get_regime() if self.risk is not None else None
            dist = getattr(regime, "spy_distance_below_ma200_close", None) if regime is not None else None
            return None if dist is None else bool(dist > 0)
        except Exception as e:
            log.warning("wheel_stop_spy_regime_unavailable", error=str(e))
            return None

    def _spy_drawdown_from_high(self, rc) -> float | None:
        """SPY's drawdown from its rolling `wheel_stop_market_gate_lookback`-bar high on COMPLETED
        closes (today's bar excluded — at 15:45 ET it is still live). Cached per UTC day. None when
        the gate is off or the data is missing (the stop then runs plain — fail toward the rule)."""
        if not getattr(rc, "wheel_stop_market_gate_enabled", False):
            return None
        today = datetime.utcnow().date().isoformat()
        cache = getattr(self, "_spy_dd_cache", None)
        if cache and cache[0] == today:
            return cache[1]
        dd = None
        try:
            # own FMP call: the wheel never imports the index sleeve (house rule)
            from datetime import timedelta
            from src.portfolio.fmp import _get as _fmp_get
            lookback = int(getattr(rc, "wheel_stop_market_gate_lookback", 60) or 60)
            _today = datetime.utcnow().date()
            rows = _fmp_get("historical-price-eod/full", "SPY",
                            {"from": (_today - timedelta(days=int(lookback * 1.6) + 10)).isoformat(),
                             "to": _today.isoformat()})
            rows = rows if isinstance(rows, list) else []
            closes = [float(r["close"]) for r in sorted(rows, key=lambda r: str(r.get("date")))
                      if isinstance(r, dict) and r.get("close") and str(r.get("date"))[:10] < today]
            dd = drawdown_from_high(closes, lookback)
        except Exception as e:
            log.warning("wheel_stop_market_gate_unavailable", error=str(e))
        self._spy_dd_cache = (today, dd)
        return dd

    def _gate_kwargs(self, rc) -> dict:
        return dict(hard_pct=float(getattr(rc, "wheel_stop_hard_pct", 0.0) or 0.0),
                    market_dd=self._spy_drawdown_from_high(rc),
                    gate_pct=float(getattr(rc, "wheel_stop_market_gate_dd", 0.0) or 0.0),
                    gate_enabled=bool(getattr(rc, "wheel_stop_market_gate_enabled", False)))

    def _stop_pending(self, db, symbol: str, lots_needed: int, rc) -> bool:
        """True when the assigned-lot stop already holds on this lot's live mid (so the next stop
        pass, ≤ 30 min away, will sell it). The CC writer skips such a lot. USD lots only — the
        stop itself skips foreign lots. Fail-open on missing data: no quote → write as before."""
        currency = self.universe.get_currency(symbol) or "USD"
        if currency != "USD":
            return False
        clock_days = _hold_clock_days(rc)
        if clock_days and hold_clock_triggered(_first_assigned_at(db, symbol), datetime.utcnow(), clock_days, since=getattr(rc, "wheel_hold_clock_since", None)):
            log.info("covered_call_skipped_hold_clock", symbol=symbol, max_hold_days=clock_days,
                     note="lot has reached its hold clock — the stop pass sells it, no new call")
            return True
        if not getattr(rc, "wheel_stop_loss_enabled", False):
            return False
        strike = _assignment_strike(db, symbol, lots_needed)
        if not strike:
            return False
        try:
            from src.broker.market_data import get_stock_live_quote
            quote = get_stock_live_quote(symbol, "SMART", currency)
        except Exception as e:
            log.warning("cc_stop_pending_quote_error", symbol=symbol, error=str(e))
            return False
        if not quote:
            return False
        bid, ask, _last = quote
        mid = (bid + ask) / 2 if bid and ask else 0.0
        stop_pct = effective_stop_pct(float(rc.wheel_stop_loss_pct),
                                      float(getattr(rc, "wheel_stop_bear_pct", 0.0) or 0.0),
                                      self._spy_below_ma200(),
                                      enabled=bool(getattr(rc, "wheel_stop_bear_enabled", False)))
        hit = cc_write_blocked_by_stop(mid, strike, stop_pct)
        if hit:
            # 2026-12-07 market gate: a lot HELD through a market sell-off keeps earning calls
            sell, why = stop_decision(mid, strike, stop_pct=stop_pct, **self._gate_kwargs(rc))
            if not sell:
                return False
            log.info("covered_call_skipped_stop_pending", symbol=symbol, mid=round(mid, 2),
                     assignment_strike=strike, stop_pct=stop_pct, reason=why,
                     note="lot is at/under its stop line — the stop pass sells it, no new call")
        return hit

    def check_stop_loss(self) -> list[str]:
        """Assigned-lot STOP (Rain, 2026-11-04): sell a wheel lot outright once its live mid is
        `wheel_stop_loss_pct` (8%) or more below the share-weighted assignment strike.

        Runs once a day at 15:45 ET (daily-close basis, the same bar the MarsWalk mirror
        judges on). Order of operations is the naked-call-safe one:
          1. IBKR positions first — skip/clamp a lot the broker no longer shows (fail-closed).
          2. Two-sided live quote, spread < 2% (same guard as the live exit).
          3. If an open covered call backs the lot: buy it back at ask + 5c and WAIT for the
             fill (wheel_stop_fill_wait_secs). No fill → log, leave the lot, retry tomorrow.
          4. Only then sell the whole lot at bid via _sell_lot_direct.
        Returns the symbols whose sale was placed. US/SMART lots only (orders.sell_stock).
        """
        from src.core.config import get_settings as _gs
        from src.broker.market_data import get_stock_live_quote, get_option_live_price
        from src.strategy.profit_taker import ProfitTaker, early_close_limit
        from src.strategy.fx_treasury import _wait_fill
        from src.broker.connection import get_ib

        rc = _gs().risk
        stop_on = bool(getattr(rc, "wheel_stop_loss_enabled", False))
        clock_days = _hold_clock_days(rc)     # 2026-12-05 hold clock rides the same pass
        if not self.cfg.wheel_enabled or not (stop_on or clock_days):
            return []
        spy_below = self._spy_below_ma200()
        stop_pct = effective_stop_pct(float(rc.wheel_stop_loss_pct), float(getattr(rc, "wheel_stop_bear_pct", 0.0) or 0.0),
                                      spy_below, enabled=bool(getattr(rc, "wheel_stop_bear_enabled", False)))
        wait_secs = float(getattr(rc, "wheel_stop_fill_wait_secs", 20.0))
        sold: list[str] = []
        gate = self._gate_kwargs(rc)
        log.info("wheel_stop_scan_started", stop_pct=stop_pct, spy_below_ma200=spy_below,
                 base_pct=float(rc.wheel_stop_loss_pct), stop_on=stop_on, hold_clock_days=clock_days,
                 market_gate=gate["gate_enabled"], spy_dd_from_high=(round(gate["market_dd"], 4) if gate["market_dd"] is not None else None),
                 gate_dd=gate["gate_pct"], hard_pct=gate["hard_pct"])

        with get_db() as db:
            _reconcile_liquidation_suggestions(db)
            try:
                reprice_lot_sales(db)
            except Exception as e:
                log.warning("wheel_lot_sale_reprice_error", error=str(e))
            stock_positions = (
                db.query(Position)
                .filter(
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "stock",
                    Position.is_wheel == True,
                )
                .all()
            )
            try:
                ibkr_shares = get_stock_positions()
            except Exception as e:
                ibkr_shares = None
                log.warning("wheel_stop_ibkr_shares_unavailable", error=str(e))

            symbols_seen: set[str] = set()
            for stock_pos in stock_positions:
                symbol = stock_pos.symbol
                if symbol in symbols_seen:
                    continue
                symbols_seen.add(symbol)
                currency = self.universe.get_currency(symbol) or "USD"
                if currency != "USD":
                    log.info("wheel_stop_skip_foreign", symbol=symbol, currency=currency)
                    continue
                if _liquidation_in_flight(db, symbol):
                    log.info("wheel_stop_already_in_flight", symbol=symbol)
                    continue

                all_stock = db.query(Position).filter(
                    Position.symbol == symbol,
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "stock",
                    Position.is_wheel == True,
                ).all()
                total_shares = sum(p.quantity for p in all_stock)
                verdict, real = _ibkr_share_verdict(ibkr_shares, symbol, total_shares)
                if verdict == "skip":
                    log.info("wheel_stop_skip_no_ibkr_shares", symbol=symbol, db_shares=total_shares)
                    continue
                if verdict == "clamp":
                    total_shares = real
                lots_needed = total_shares // 100
                if lots_needed <= 0:
                    continue

                strike = _assignment_strike(db, symbol, lots_needed)
                if strike is None:
                    log.warning("wheel_stop_no_assignment_strike", symbol=symbol)
                    continue
                quote = get_stock_live_quote(symbol, "SMART", currency)
                if quote is None:
                    log.info("wheel_stop_no_quote", symbol=symbol)
                    continue
                bid, ask, _last = quote
                mid = (bid + ask) / 2 if bid and ask else 0.0
                if not mid or (ask - bid) / mid >= 0.02:
                    log.info("wheel_stop_spread_too_wide", symbol=symbol, bid=bid, ask=ask)
                    continue
                first_assigned = min((p.opened_at for p in all_stock if p.opened_at), default=None)
                held_days = (datetime.utcnow().date() - first_assigned.date()).days if first_assigned else None
                stop_hit, stop_why = (stop_decision(mid, strike, stop_pct=stop_pct, **gate) if stop_on else (False, ""))
                clock_hit = bool(clock_days) and hold_clock_triggered(first_assigned, datetime.utcnow(), clock_days, since=getattr(rc, "wheel_hold_clock_since", None))
                if stop_why == "held_market_gate" and not clock_hit:
                    # 2026-12-07 (Rain): the lot is at/under its stop line but SPY is ≥ gate_dd below its
                    # 60-bar high — the drop is the market's; holding beat selling in every year 2017-2026.
                    # Sold on the first close check with the gate open and the lot still under the line.
                    log.info("wheel_stop_held_market_gate", symbol=symbol, mid=round(mid, 2), assignment_strike=strike,
                             drawdown_pct=round((mid / strike - 1) * 100, 1), spy_dd_from_high=round(gate["market_dd"], 4),
                             gate_dd=gate["gate_pct"], hard_line=round(strike * (1 - gate["hard_pct"]), 2) if gate["hard_pct"] else None,
                             held_days=held_days)
                    continue
                if not stop_hit and not clock_hit:
                    log.debug("wheel_stop_not_triggered", symbol=symbol, mid=round(mid, 2),
                              strike=strike, trigger=round(strike * (1 - stop_pct), 2),
                              held_days=held_days, hold_clock_days=clock_days)
                    continue
                reason = (stop_why or "stop_loss") if stop_hit else "hold_clock"

                log.warning("wheel_stop_triggered", symbol=symbol, reason=reason, mid=round(mid, 2),
                            assignment_strike=strike, shares=total_shares, held_days=held_days,
                            drawdown_pct=round((mid / strike - 1) * 100, 1))

                # Step 3: buy back every open covered call on the name and wait for the fills.
                open_calls = db.query(Position).filter(
                    Position.symbol == symbol,
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "covered_call",
                ).all()
                # IBKR truth (2026-12-04 MSFT): a call sold minutes ago has no DB row until the
                # 15-min sync — book it from the broker's position list, or refuse to sell the
                # shares at all when that list cannot be read.
                open_calls = reconcile_short_calls(db, symbol, open_calls, _ibkr_short_calls(symbol))
                if open_calls is None:
                    log.warning("wheel_stop_skip_calls_unverified", symbol=symbol,
                                note="IBKR option positions unreadable — lot kept, retry next pass")
                    continue
                all_filled = True
                if open_calls:
                    stock = self.universe.get_stock(symbol)
                    opt_exchange = stock.opt_exchange if stock else "SMART"
                    taker = ProfitTaker()
                    ib = get_ib()
                    for cpos in open_calls:
                        _cbid, cask = get_option_live_price(
                            symbol, cpos.expiry, cpos.strike, "C", opt_exchange, currency)
                        if not cask or cask <= 0:
                            log.warning("wheel_stop_no_call_ask", symbol=symbol, strike=cpos.strike)
                            all_filled = False
                            break
                        ctrade = taker._close_covered_call(
                            db, cpos, cask, opt_exchange, currency,
                            reason=reason, limit_price=early_close_limit(cask))
                        if not ctrade:
                            all_filled = False
                            break
                        status, _filled = _wait_fill(ib, ctrade, wait_secs)
                        if status != "Filled":
                            log.warning("wheel_stop_buyback_pending", symbol=symbol,
                                        strike=cpos.strike, status=status,
                                        note="call buyback not filled — lot kept, retry next run")
                            all_filled = False
                            break
                        log.info("wheel_stop_buyback_filled", symbol=symbol, strike=cpos.strike)
                if not all_filled:
                    continue

                # Step 4: the lot is uncovered (or just became so) — sell it at bid.
                if stop_hit:
                    rationale = (f"Assigned-lot stop: live mid ${round(mid, 2)} is "
                                 f"{abs(mid / strike - 1):.1%} below the assignment strike ${strike} "
                                 f"(stop {stop_pct:.0%}). Sell all {total_shares} shares of {symbol} "
                                 f"instead of holding a broken name.")
                else:
                    rationale = (f"Hold clock: {symbol} has been held {held_days} calendar days since its first "
                                 f"assignment (limit {clock_days}). Sell all {total_shares} shares at the live "
                                 f"bid (mid ${round(mid, 2)} vs assignment strike ${strike}) and recycle the "
                                 f"capital into new puts — the wheel is an options strategy, not a holding.")
                trade = _sell_lot_direct(
                    db, symbol, total_shares, bid,
                    source="wheel_stop",
                    signal=f"{reason} mid={round(mid, 2)} strike={strike} stop={stop_pct:.0%} held={held_days}d",
                    rationale=rationale,
                    current_price=mid, currency=currency)
                if trade:
                    sold.append(symbol)

        log.info("wheel_stop_scan_completed", symbols=sold)
        return sold

    def write_covered_calls(self) -> list[str]:
        """
        For all stock positions from assignments, write covered calls.
        Returns list of symbols where calls were written.
        """
        if not self.cfg.wheel_enabled:
            return []

        log.info("scanning_for_covered_calls")
        written: list[str] = []

        # Regime switch for CC selection — evaluate the crash detector ONCE per
        # scan (day-level idempotent state machine) and thread it into _write_call.
        # crash_active=True → bolster branch; False → velocity-always branch.
        try:
            crash_active, _crash_reason = self.risk.evaluate_crash_detector()
        except Exception as e:
            log.warning("cc_crash_detector_error", error=str(e))
            crash_active = False

        from src.core.config import get_settings as _gs
        risk_cfg = _gs().risk

        with get_db() as db:
            _reconcile_liquidation_suggestions(db)
            try:
                reprice_lot_sales(db)
            except Exception as e:
                log.warning("wheel_lot_sale_reprice_error", error=str(e))
            stock_positions = (
                db.query(Position)
                .filter(
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "stock",
                    Position.is_wheel == True,
                )
                .all()
            )

            from src.broker.orders import get_cached_open_orders
            open_orders = get_cached_open_orders()

            # IBKR-truth reconcile (guards the direct-sell blind spot). A lot sold via the
            # live-exit path (cc_sell_above_assignment) has NO covered call, so
            # check_called_away never closes it and its DB row can read phantom-OPEN until
            # trade_sync's independent position_sync catches up. Reading actual IBKR holdings
            # here stops the CC writer — and its inline live-exit — from writing a naked call
            # or queuing a phantom re-sell on shares we no longer own. Same call
            # check_assignments/check_called_away already trust. Fail-safe: on a raised read
            # we get None and skip the reconcile (proceed on DB); the sell_stock clamp
            # backstops any sell regardless. (get_stock_positions imported at module top.)
            try:
                ibkr_shares = get_stock_positions()          # {symbol: shares}, non-zero only
            except Exception as e:
                ibkr_shares = None                           # untrusted read → skip reconcile
                log.warning("cc_ibkr_shares_unavailable", error=str(e))

            # Group stock positions by symbol to handle multiple lots
            symbols_seen = set()
            for stock_pos in stock_positions:
                symbol = stock_pos.symbol
                if symbol in symbols_seen:
                    continue
                symbols_seen.add(symbol)

                # Count total stock shares for this symbol
                all_stock = db.query(Position).filter(
                    Position.symbol == symbol,
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "stock",
                    Position.is_wheel == True,
                ).all()
                total_shares = sum(p.quantity for p in all_stock)
                lots_needed = total_shares // 100

                # Reconcile the DB lot against live IBKR holdings before acting so the CC writer
                # and its inline live-exit can never act on shares we no longer own.
                _verdict, _real = _ibkr_share_verdict(ibkr_shares, symbol, total_shares)
                if _verdict == "skip":
                    log.info("cc_skip_no_ibkr_shares", symbol=symbol, db_shares=total_shares,
                             ibkr_shares=(ibkr_shares or {}).get(symbol, 0),
                             note="DB lot not held at IBKR (likely sold, DB not yet synced) — skip")
                    continue
                if _verdict == "clamp":
                    log.info("cc_clamp_to_ibkr_shares", symbol=symbol,
                             db_shares=total_shares, ibkr_shares=_real)
                    total_shares = _real
                    lots_needed = total_shares // 100

                # A stop / package-unwind sale in flight → the lot is leaving; never write a
                # new call on it (would be naked the moment the sale fills).
                if _liquidation_in_flight(db, symbol):
                    log.info("covered_call_skipped_liquidation_in_flight", symbol=symbol)
                    continue

                # Covered-call contracts already backing this name — gap-safe (see helper).
                covered_contracts = _covered_call_contracts(db, symbol)

                # Count pending IBKR call orders
                pending_contracts = sum(
                    o.get("qty", 0) for o in open_orders
                    if o.get("symbol") == symbol and o.get("right") == "C"
                )
                # Also check DB for submitted CC suggestions (survives restart)
                from src.core.suggestions import TradeSuggestion
                pending_db = db.query(TradeSuggestion).filter(
                    TradeSuggestion.symbol == symbol,
                    TradeSuggestion.action == "sell_covered_call",
                    TradeSuggestion.status == "submitted",
                ).count()
                pending_contracts += pending_db

                lots_to_cover = lots_needed - covered_contracts - pending_contracts

                if lots_to_cover <= 0:
                    log.info("covered_call_fully_covered",
                             symbol=symbol, lots=lots_needed,
                             covered=covered_contracts, pending=pending_contracts)
                    continue

                log.info("covered_call_lots_to_cover",
                         symbol=symbol, lots_needed=lots_needed,
                         covered=covered_contracts, pending=pending_contracts,
                         to_cover=lots_to_cover)

                # Pre-CC live-price exit: if a FRESH live quote shows the stock is already at/above
                # its assignment (called-away) level + fee, sell the shares directly instead of
                # writing a deep-ITM call. This overrides the stale daily-close the CC screener reads
                # — the exact gap that let a deep-ITM CC be written on ANET while it traded above its
                # $165 assignment. Gated so it can be toggled without a code change. Sell only the
                # uncovered shares so an exit never strips collateral off an existing CC.
                uncovered_shares = total_shares - (covered_contracts + pending_contracts) * 100
                if risk_cfg.cc_sell_above_assignment_enabled and \
                        self._live_exit_opportunity(db, symbol, total_shares, lots_needed,
                                                    sell_shares=uncovered_shares):
                    log.info("covered_call_skipped_live_exit", symbol=symbol,
                             note="stock at/above assignment level — sold directly instead of writing CC")
                    continue

                # Rain 2026-12-02 (son's rule): a lot booked since the last 09:30 ET open has not had its
                # pre-market exit window yet — sell-if-profitable comes first, the call only after.
                if getattr(risk_cfg, "cc_wait_for_premarket_exit", True):
                    from src.strategy.wheel_rules import cc_lot_is_fresh
                    newest = max((p.opened_at for p in all_stock if p.opened_at), default=None)
                    if cc_lot_is_fresh(newest, datetime.utcnow()):
                        log.info("covered_call_deferred_fresh_lot", symbol=symbol, opened_at=str(newest),
                                 note="no call until the lot has been through one pre-market exit window")
                        continue
                # 2026-12-04 (MSFT): never write a call on a lot the stop is about to sell — the sim
                # runs its stop section before its CC writes; this is the live mirror of that order.
                if self._stop_pending(db, symbol, lots_needed, risk_cfg):
                    continue
                try:
                    result = self._write_call(db, stock_pos, contracts=lots_to_cover, crash_active=crash_active)
                    if result:
                        written.append(symbol)
                except Exception as e:
                    log.error("covered_call_error", symbol=symbol, error=str(e))

        log.info("covered_calls_written", symbols=written)
        return written

    def _write_call(self, db, stock_pos: Position, contracts: int = 0, crash_active: bool = False) -> bool:
        """
        Screen and sell a covered call on an assigned stock position.

        Regime-specific (2026-06-23), switched by the crash detector:
        - Normal (crash_active=False) → VELOCITY-ALWAYS: deep-ITM exit-velocity
          call on every assigned lot + breakeven floor relaxed by
          cc_exit_loss_tolerance_pct → called away in days, small loss accepted.
        - Crash (crash_active=True) → BOLSTER: no exit-velocity, strict net-basis
          floor, defensive patient OTM CCs out to cc_crash_dte_max.
        Strike floor never below (relaxed) net cost basis; rescue band still
        applies for names already below breakeven.
        """
        symbol = stock_pos.symbol
        cost_basis = stock_pos.cost_basis
        exchange = self.universe.get_exchange(symbol)
        currency = self.universe.get_currency(symbol)
        contract_size = self.universe.get_contract_size(symbol)

        # Get current stock price to determine recovery level
        from src.broker.market_data import get_stock_price
        current_price = get_stock_price(symbol, exchange, currency)

        # Net cost basis = true breakeven including realized CC premiums.
        # Uses realized_pnl from closed CCs (honest) rather than total_premium_collected
        # (optimistic turnover figure) so loss-on-buyback is reflected.
        realized_cc_per_share = _realized_cc_premium_per_share(db, stock_pos)
        net_cost_basis = (cost_basis or 0) - realized_cc_per_share

        # ── Regime-specific CC selection (2026-06-23) ──────────────────────
        # DEFAULT = VELOCITY-ALWAYS in every regime: deep-ITM exit-velocity call on
        # EVERY assigned lot + breakeven floor relaxed by cc_exit_loss_tolerance_pct
        # → called away in days, small loss accepted, capital recycled to the put
        # engine. Replaces the old below-MA200 distressed-exit + interest-surcharge
        # branch (velocity-always now covers broken names too).
        #
        # The crash-bolster branch (defensive patient OTM + strict floor when the
        # crash detector fires) is RETAINED but DISABLED by default
        # (cc_crash_bolster_enabled=False). MarsWalk A/B (2026-06-23,
        # data/cc_regime_sweep_ab) REJECTED every bolster variant — defensive AND
        # aggressive-dump — across all 7 crash regimes (negative CRASH-sum vs
        # velocity-everywhere, max-DD unchanged): the CC branch isn't a crash lever
        # because crash P&L is dominated by the held-stock notional, and holding
        # longer forgoes the recycling velocity captures. Crash defense lives on the
        # put-entry side (crash detector → strangle/halt) + hedge module. Flag kept
        # for future experimentation. Mirrored in MarsWalk engine + dashboard chip.
        from src.core.config import get_settings as _gs
        risk_cfg = _gs().risk

        in_rescue = bool(current_price and cost_basis and current_price < cost_basis * risk_cfg.cc_rescue_threshold)
        repair = getattr(risk_cfg, "cc_rescue_repair_enabled", True)
        bolster = crash_active and getattr(risk_cfg, "cc_crash_bolster_enabled", False)
        dte_max_override = None
        dte_min_override = None

        if bolster:
            # BOLSTER (off by default): strict floor, defensive patient OTM, longer DTE.
            wheel_branch = "crash_bolster"
            cc_delta_min = risk_cfg.cc_crash_delta_min
            cc_delta_max = risk_cfg.cc_crash_delta_max
            dte_max_override = risk_cfg.cc_crash_dte_max
            floor_basis = net_cost_basis                       # strict: never below breakeven
        else:
            # VELOCITY-ALWAYS: relax floor by the small-loss tolerance for a fast
            # exit; deep-ITM exit-velocity is attempted below for non-rescue names.
            floor_basis = net_cost_basis * (1.0 - max(risk_cfg.cc_exit_loss_tolerance_pct, 0.0))
            if in_rescue:
                # Mildly underwater: deep-ITM won't clear the floor. With repair ON
                # (default), write a LONGER-DTE OTM call above breakeven to harvest
                # real time-value (never locks a loss) — a 1-7 DTE above-breakeven
                # call is worthless, a 30-60 DTE one isn't. With repair OFF, the
                # legacy single rescue band (0.05-0.35Δ at the 1-7 DTE window).
                cc_delta_min, cc_delta_max = 0.05, 0.35
                if repair:
                    wheel_branch = "rescue_repair"
                    dte_min_override = risk_cfg.cc_rescue_repair_dte_min
                    dte_max_override = risk_cfg.cc_rescue_repair_dte_max
                else:
                    wheel_branch = "rescue"
            else:
                wheel_branch = "velocity"
                cc_delta_min = self.cfg.cc_delta_min
                cc_delta_max = self.cfg.cc_delta_max

        min_strike = floor_basis if self.cfg.cc_above_cost_basis and floor_basis > 0 else None

        # 2026-12-05 (Rain: "there can be open calls on stocks if you close in 14 days in any case"):
        # never write a call that outlives the hold clock — cap the DTE band at the days left on the
        # clock (≥ 1), so the clock-day sale finds an expired or expiring call, not a buyback.
        clock_cap_dte = None
        clock_days = _hold_clock_days(risk_cfg)
        if clock_days:
            first = _first_assigned_at(db, symbol) or getattr(stock_pos, "opened_at", None)
            _since = getattr(risk_cfg, "wheel_hold_clock_since", None)
            if first is not None and _since and first.date() < datetime.fromisoformat(str(_since)[:10]).date():
                first = None      # grandfathered lot: no clock, no DTE cap
            if first is not None:
                remaining = clock_days - (datetime.utcnow().date() - first.date()).days
                clock_cap_dte = max(1, remaining)
                base_max = dte_max_override if dte_max_override is not None else self.cfg.cc_dte_max
                if clock_cap_dte < base_max:
                    dte_max_override = clock_cap_dte
                    if dte_min_override is not None and dte_min_override > clock_cap_dte:
                        dte_min_override = clock_cap_dte
                    log.info("covered_call_dte_capped_by_hold_clock", symbol=symbol, cap_dte=clock_cap_dte,
                             remaining_days=remaining, branch=wheel_branch)

        log.info("covered_call_params", symbol=symbol,
                 exit_mode=stock_pos.wheel_exit_mode,
                 wheel_branch=wheel_branch,
                 crash_active=crash_active,
                 cost_basis=round(cost_basis, 2) if cost_basis else None,
                 net_cost_basis=round(net_cost_basis, 2),
                 min_strike=round(min_strike, 2) if min_strike else None,
                 current_price=round(current_price, 2) if current_price else None,
                 dte_min=dte_min_override if dte_min_override is not None else self.cfg.cc_dte_min,
                 dte_max=dte_max_override if dte_max_override is not None else self.cfg.cc_dte_max,
                 delta_range=(cc_delta_min, cc_delta_max))

        candidate = None
        # Velocity-always: try a deep-ITM call (near-certain call-away next
        # expiry) on EVERY assigned lot → return to cash in days. Skipped in
        # rescue (stock already below breakeven, no deep-ITM strike clears the
        # floor) and when the (default-off) bolster branch is active.
        if (self.cfg.wheel_exit_velocity_enabled and risk_cfg.cc_velocity_always
                and not bolster and not in_rescue):
            candidate = screen_calls(
                symbol,
                exchange=exchange,
                currency=currency,
                min_strike=min_strike,
                delta_min_override=self.cfg.wheel_exit_velocity_delta_min,
                delta_max_override=self.cfg.wheel_exit_velocity_delta_max,
                max_dte_override=dte_max_override if clock_cap_dte is not None else None,
            )
            if candidate:
                log.info("cc_exit_velocity_deep_itm", symbol=symbol,
                         strike=candidate.strike, delta=round(candidate.delta, 2),
                         note="deep-ITM CC for fast call-away (velocity-always)")

        # Fallback band: crash bolster (patient OTM, longer DTE), rescue_repair
        # (longer-DTE OTM time-value above breakeven), legacy rescue (far-OTM
        # 1-7 DTE), or the normal patient band when no deep-ITM candidate cleared
        # the floor.
        if not candidate:
            candidate = screen_calls(
                symbol,
                exchange=exchange,
                currency=currency,
                min_strike=min_strike,
                delta_min_override=cc_delta_min,
                delta_max_override=cc_delta_max,
                max_dte_override=dte_max_override,
                min_dte_override=dte_min_override,
            )

        # Lever 3a — token rescue (2026-07-02): a lot too deep underwater (e.g. IREN at −20%) whose only
        # ≥-breakeven strikes sit below the 0.05Δ rescue floor gets NO call at all above → dead capital,
        # zero premium. Retry once with the delta floor dropped to ~0.01 so we grab the nearest
        # ≥-breakeven strike that still carries a real, fee-clearing bid (screen_calls keeps min_strike =
        # breakeven and the fee floor, so this NEVER writes below breakeven and never writes sub-fee dross;
        # a truly hopeless lot with no fee-clearing strike stays uncovered by design). Live-only fix —
        # MarsWalk has no fee/liquidity floor so it can't score it ([[live-marswalk-parity-rule]] exempt).
        if (not candidate and in_rescue and min_strike
                and getattr(risk_cfg, "cc_token_rescue_enabled", True)):
            candidate = screen_calls(
                symbol,
                exchange=exchange,
                currency=currency,
                min_strike=min_strike,
                delta_min_override=0.01,
                delta_max_override=cc_delta_max,
                max_dte_override=dte_max_override,
                min_dte_override=dte_min_override,
            )
            if candidate:
                log.info("cc_token_rescue", symbol=symbol, strike=candidate.strike,
                         delta=round(candidate.delta, 3), bid=candidate.bid,
                         note="token far-OTM CC on deep-underwater lot that had no standard candidate")

        # Below-breakeven last resort (2026-07-26, STRICT): a chronically dead lot
        # that even token rescue can't cover ≥breakeven. Write a CAPPED below-
        # breakeven OTM call — but ONLY when aged (G2) + deep (G3) + in a confirmed
        # downtrend (G4), never locking more than cc_bbe_max_lock below basis (G5),
        # strike above spot (deep ⇒ bbe_floor > spot) so a loss realizes only on a
        # recovery — never a fire-sale at the bottom. Turns dead capital into income
        # + recycling on genuine zombies (e.g. an IREN still −20% and falling after a
        # full quarter). Live-only ([[live-marswalk-parity-rule]] exempt like Lever
        # 3a: MarsWalk has no fee floor so it can't score it — proven inert in-sim).
        if (not candidate and in_rescue and current_price and cost_basis
                and getattr(risk_cfg, "cc_below_breakeven_enabled", True)):
            _opened = getattr(stock_pos, "opened_at", None)
            age_days = (datetime.utcnow() - _opened).days if _opened else 0
            deep = current_price <= cost_basis * (1.0 - getattr(risk_cfg, "cc_bbe_min_drawdown", 0.20))
            aged = age_days >= getattr(risk_cfg, "cc_bbe_min_age_days", 90)
            if aged and deep and _confirmed_downtrend(symbol, current_price):
                bbe_floor = cost_basis * (1.0 - getattr(risk_cfg, "cc_bbe_max_lock", 0.10))
                candidate = screen_calls(
                    symbol,
                    exchange=exchange,
                    currency=currency,
                    min_strike=bbe_floor,          # below breakeven but capped; > spot since deep
                    delta_min_override=0.01,
                    delta_max_override=cc_delta_max,
                    max_dte_override=dte_max_override,
                    min_dte_override=dte_min_override,
                )
                if candidate:
                    log.warning(
                        "cc_below_breakeven", symbol=symbol, strike=candidate.strike,
                        cost_basis=round(cost_basis, 2), bbe_floor=round(bbe_floor, 2),
                        current_price=round(current_price, 2), age_days=age_days,
                        bid=candidate.bid,
                        locked_loss_pct=round((1 - candidate.strike / cost_basis) * 100, 1),
                        note="capped below-breakeven CC on aged/deep/downtrend zombie lot")

        if not candidate:
            log.debug("no_call_candidate", symbol=symbol)
            return False

        # Place the order
        if not contracts:
            contracts = stock_pos.quantity // contract_size
        trade = sell_covered_call(
            symbol=symbol,
            expiry=candidate.expiry,
            strike=candidate.strike,
            quantity=contracts,
            limit_price=round(candidate.bid, 2),
            exchange=(getattr(candidate.contract, "exchange", None) or exchange),
            currency=currency,
            trading_class=getattr(candidate.contract, "tradingClass", None),
            con_id=getattr(candidate.contract, "conId", None),
        )

        if not trade:
            return False

        # Record trade only — Position will be created by trade_sync after fill
        trade_record = Trade(
            position_id=None,
            symbol=symbol,
            trade_type=TradeType.SELL_CALL,
            strike=candidate.strike,
            expiry=candidate.expiry,
            premium=candidate.bid,
            quantity=contracts,
            fill_price=candidate.bid,
            order_id=trade.order.orderId,
            order_status=OrderStatus.SUBMITTED,
            delta_at_entry=candidate.delta,
            iv_at_entry=candidate.iv,
            # Decision-time quote (same unit as premium/fill_price here) for
            # Consigliere execution-quality. Guarded: never raises if missing.
            bid_at_entry=getattr(candidate, "bid", None),
            ask_at_entry=getattr(candidate, "ask", None),
            mid_at_entry=getattr(candidate, "mid", None),
        )
        db.add(trade_record)

        # Create a TradeSuggestion entry so the covered call appears on the Suggestions page
        from src.core.suggestions import TradeSuggestion
        from datetime import timedelta
        suggestion = TradeSuggestion(
            symbol=symbol,
            action="sell_covered_call",
            order_type="sell_covered_call",
            quantity=contracts,
            limit_price=round(candidate.bid, 2),
            strike=candidate.strike,
            expiry=candidate.expiry,
            right="C",
            source="options",
            tier="wheel",
            signal=f"delta={round(candidate.delta, 3)} wheel",
            rationale=f"Wheel: sell covered call {candidate.expiry} ${candidate.strike}C @ ${round(candidate.bid, 2)} (delta {round(candidate.delta, 3)}, IV {round(candidate.iv * 100, 1)}%)",
            current_price=round(current_price, 2) if current_price else None,
            iv_rank=round(candidate.iv * 100, 1),
            est_cost=round(candidate.bid * contract_size * contracts, 2),
            bid_at_entry=getattr(candidate, "bid", None),
            ask_at_entry=getattr(candidate, "ask", None),
            mid_at_entry=getattr(candidate, "mid", None),
            status="submitted",
            reviewed_at=None,
            review_note="Pending fill — submitted to IBKR",
            rank=1,
            rank_score=1.0,
            funding_source="wheel",
            opt_exchange=(getattr(candidate.contract, "exchange", None) or exchange),
            opt_currency=currency,
            opt_con_id=(getattr(candidate.contract, "conId", None) or None),
            trading_class=(getattr(candidate.contract, "tradingClass", None) or None),
            expires_at=datetime.utcnow() + timedelta(days=30),
        )
        db.add(suggestion)

        # Update stock position's total premium
        stock_pos.total_premium_collected += candidate.bid * contract_size * contracts

        log.info(
            "covered_call_sold",
            symbol=symbol,
            strike=candidate.strike,
            expiry=candidate.expiry,
            premium=round(candidate.bid, 2),
            cost_basis=round(cost_basis, 2) if cost_basis else None,
            current_price=round(current_price, 2) if current_price else None,
        )
        return True

    def check_called_away(self) -> list[str]:
        """
        Detect covered calls that were assigned (stock called away).
        Closes both the call and stock positions.
        """
        called: list[str] = []
        stock_positions = get_stock_positions()

        with get_db() as db:
            open_calls = (
                db.query(Position)
                .filter(
                    Position.status == PositionStatus.OPEN,
                    Position.position_type == "covered_call",
                )
                .all()
            )

            today = datetime.now().strftime("%Y%m%d")

            for call_pos in open_calls:
                if call_pos.expiry and call_pos.expiry <= today:
                    symbol = call_pos.symbol
                    shares = stock_positions.get(symbol, 0)

                    if shares < 100 * call_pos.quantity:
                        # Stock was called away (early exercise OR post-expiry assignment).
                        # IBKR confirms via shares dropping below covered amount.
                        self._handle_called_away(db, call_pos, symbol)
                        called.append(symbol)
                    else:
                        # Stock still held — call has NOT been exercised.
                        # Do NOT mark expired locally; trade_sync is the sole
                        # source of truth for worthless expiry. This avoids
                        # flipping status repeatedly while IBKR still has the
                        # contract open (especially intra-day on expiry date).
                        log.debug("call_expiry_pending_ibkr_confirmation",
                                  symbol=symbol, strike=call_pos.strike, expiry=call_pos.expiry)

        return called

    def _handle_called_away(self, db, call_pos: Position, symbol: str) -> None:
        """Process covered call assignment — stock sold at strike."""
        log.info("stock_called_away", symbol=symbol, strike=call_pos.strike)

        # Close the call position
        call_pos.status = PositionStatus.ASSIGNED
        call_pos.closed_at = datetime.utcnow()

        # Close the stock position
        stock_pos = (
            db.query(Position)
            .filter(
                Position.symbol == symbol,
                Position.status == PositionStatus.OPEN,
                Position.position_type == "stock",
            )
            .first()
        )
        if stock_pos:
            # Mark stock position CLOSED. Do NOT compute realized_pnl here —
            # trade_sync owns that calculation from BUY_STOCK/SELL_STOCK trades.
            # The previous formula (sale - cost + total_premium) double-counted
            # the put premium because cost_basis is already net of put premium,
            # AND total_premium_collected was already realized when each option
            # closed. Result was wildly negative realized values on assignments.
            stock_pos.status = PositionStatus.CLOSED
            stock_pos.closed_at = datetime.utcnow()
            log.info(
                "wheel_cycle_complete",
                symbol=symbol,
                total_premium=round(stock_pos.total_premium_collected, 2),
                note="realized_pnl computed by trade_sync from stock trades",
            )

        # Record the trade
        trade = Trade(
            position_id=call_pos.id,
            symbol=symbol,
            trade_type=TradeType.CALLED_AWAY,
            strike=call_pos.strike or 0,
            expiry=call_pos.expiry or "",
            premium=0,
            quantity=call_pos.quantity,
            fill_price=call_pos.strike or 0,
            order_status=OrderStatus.FILLED,
            notes="Covered call assigned — stock called away",
        )
        db.add(trade)


def lot_net_basis(db, stock_pos) -> dict:
    """Rain 2026-12-05: the lot's CURRENT net purchase price, every premium counted.

    cost_basis is stored as assignment strike − put premium. Realized covered-call premium
    (closed/expired/assigned calls since the lot opened) lowers it further; an OPEN call's
    premium counts only once that call is closed, so it is shown separately. Returns
    per-share figures for the dashboard; all keys present, None where unknown."""
    shares = max(stock_pos.quantity or 0, 1)
    lots = max(shares // 100, 1)
    assign = _assignment_strike(db, stock_pos.symbol, lots)
    cb = stock_pos.cost_basis or 0.0
    cc_realized = _realized_cc_premium_per_share(db, stock_pos) if cb else 0.0
    open_calls = (
        db.query(Position)
        .filter(Position.symbol == stock_pos.symbol,
                Position.position_type == "covered_call",
                Position.status == PositionStatus.OPEN,
                Position.opened_at >= stock_pos.opened_at)
        .all()
    )
    cc_open = sum((c.entry_premium or 0.0) * (c.quantity or 1) * 100 for c in open_calls) / shares
    net = cb - cc_realized
    return {
        "assign_strike": assign,
        "put_premium": round(assign - cb, 2) if assign and cb else None,
        "cc_realized": round(cc_realized, 2),
        "cc_open": round(cc_open, 2),
        "n_cc_open": len(open_calls),
        "net": round(net, 2) if cb else None,
        "net_incl_open": round(net - cc_open, 2) if cb else None,
    }
