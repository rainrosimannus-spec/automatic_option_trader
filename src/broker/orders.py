"""
Order management — place, modify, cancel orders via IBKR.

Uses the MAIN IBKR connection (same as scans and market data).
All access serialized through get_ib_lock() to prevent conflicts.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Optional

from ib_insync import (
    IB, LimitOrder, MarketOrder, Option, Stock, Trade as IBTrade,
)

from src.broker.connection import get_ib, get_ib_lock, is_connected
from src.core.logger import get_logger

log = get_logger(__name__)


# ── Foreign-venue option routing + guards ──────────────────────────────────────────────────
# US options place on SMART/USD and fill fine; EVERYTHING below is gated on a non-SMART
# exchange so the US path stays byte-for-byte unchanged. Foreign option orders were failing
# because the order was built on the underlying's EQUITY exchange (e.g. WKL on AEB) instead of
# the DERIVATIVES exchange IBKR actually lists the option on (FTA/EUREX) → Error 200
# "No security definition", perm_id=0. We re-resolve the real option exchange + tradingClass
# that IBKR reports (reqSecDefOptParams) and qualify the contract before placing. Mirrors the
# portfolio buyer's foreign fixes (src/portfolio/buyer.py:36-129).

_OUTSIDE_RTH_CCY = {"USD", "CAD", "EUR", "GBP", "CHF", "NOK", "SEK", "DKK"}


def _outside_rth_ok(currency: str | None) -> bool:
    return (currency or "USD").upper() in _OUTSIDE_RTH_CCY


# (timezone, open_hour, close_hour, trading_weekdays) — weekday() Mon=0 … Sun=6. Mirrors
# buyer._MARKET_HOURS: never send a foreign order into a shut venue (it can't reach the
# exchange, sits PendingSubmit, gets cancelled). TASE (ILS) trades Sun–Thu.
_MON_FRI = (0, 1, 2, 3, 4)
_MARKET_HOURS = {
    "USD": ("US/Eastern", 9, 16, _MON_FRI),
    "CAD": ("US/Eastern", 9, 16, _MON_FRI),
    "EUR": ("Europe/Berlin", 9, 17, _MON_FRI),
    "CHF": ("Europe/Berlin", 9, 17, _MON_FRI),
    "GBP": ("Europe/London", 8, 16, _MON_FRI),
    "NOK": ("Europe/Berlin", 9, 17, _MON_FRI),
    "SEK": ("Europe/Berlin", 9, 17, _MON_FRI),
    "DKK": ("Europe/Berlin", 9, 17, _MON_FRI),
    "JPY": ("Asia/Tokyo", 9, 15, _MON_FRI),
    "AUD": ("Australia/Sydney", 10, 16, _MON_FRI),
    "HKD": ("Asia/Hong_Kong", 9, 16, _MON_FRI),
    "SGD": ("Asia/Singapore", 9, 17, _MON_FRI),
    "ZAR": ("Africa/Johannesburg", 9, 17, _MON_FRI),
    "ILS": ("Asia/Jerusalem", 10, 17, (6, 0, 1, 2, 3)),
}


def _market_open(currency: str | None) -> bool:
    """True when the venue that settles `currency` is in its regular session. Unknown ccy → True."""
    import pytz
    hours = _MARKET_HOURS.get((currency or "").upper())
    if not hours:
        return True
    tz_name, open_h, close_h, days = hours
    now = datetime.now(pytz.timezone(tz_name))
    return now.weekday() in days and open_h <= now.hour < close_h


# Permission-block registry: after IBKR rejects a foreign order for no-trading-permission /
# no-security-definition (Error 200), pause the SYMBOL so the scanner stops re-creating doomed
# suggestions. In-memory (a restart clears it → one fresh attempt post-restart). US never hits
# Error 200, so US names are never blocked.
_PERMISSION_BLOCK_HOURS = 24.0
_permission_blocked: dict[str, datetime] = {}


def _mark_permission_blocked(symbol: str, hours: float = _PERMISSION_BLOCK_HOURS) -> None:
    if symbol:
        _permission_blocked[symbol] = datetime.utcnow() + timedelta(hours=hours)
        log.warning("option_symbol_permission_blocked", symbol=symbol, hours=hours)


def _is_permission_blocked(symbol: str) -> bool:
    until = _permission_blocked.get(symbol)
    if not until:
        return False
    if datetime.utcnow() < until:
        return True
    _permission_blocked.pop(symbol, None)
    return False


def _order_blocked_by_permission(trade) -> bool:
    """True if a rejection means the account can't trade this contract yet, so the symbol should
    cool down rather than re-attempt every scan: permission / no-security-definition (Error 200),
    or the Montréal Exchange 'MXShortCode is required' (Error 201) that CDE options hit until the
    MX client identifier is provisioned."""
    try:
        for entry in (getattr(trade, "log", None) or []):
            code = getattr(entry, "errorCode", 0) or 0
            msg = (getattr(entry, "message", "") or "").lower()
            if (code == 200 or "no security definition" in msg or "permission" in msg
                    or "mxshortcode" in msg):
                return True
    except Exception:
        pass
    return False


def _build_foreign_option(
    symbol: str, expiry: str, strike: float, right: str,
    exchange: str, currency: str, con_id: int | None, trading_class: str | None,
) -> Option:
    """Build a foreign option contract from identity RESOLVED AT SCAN TIME (the real derivatives
    exchange e.g. FTA/EUREX, conId, tradingClass) and passed in via the suggestion.

    Deliberately does NO IBKR calls — no qualify, no reqSecDefOptParams — so it never touches the
    event loop (lock-only). The scan already qualified this exact contract, so conId makes the
    placement unambiguous; IBKR resolves it the same way it resolves the unqualified US SMART
    contracts the wheel has always placed."""
    opt = Option(symbol, expiry, strike, right, exchange, currency=currency)
    opt.multiplier = "100"
    if con_id:
        opt.conId = con_id
    if trading_class:
        opt.tradingClass = trading_class
    log.info("option_foreign_route", symbol=symbol, exchange=exchange,
             con_id=con_id, trading_class=trading_class)
    return opt


def get_whatif_margin(
    symbol: str,
    expiry: str,
    strike: float,
    right: str = "P",
    quantity: int = 1,
    limit_price: float = 0.0,
    exchange: str = "SMART",
    currency: str = "USD",
) -> float | None:
    """
    Use IBKR whatIfOrder to get actual initial margin for a short option.
    Returns initial margin change (absolute), or None if unavailable.
    Does NOT place an order.
    """
    try:
        with get_ib_lock():
            ib = get_ib()
            contract = Option(symbol, expiry, strike, right, exchange, currency=currency)
            contract.multiplier = "100"
            order = LimitOrder("SELL", quantity, limit_price or 0.01)
            order_state = ib.whatIfOrder(contract, order)
            if order_state and hasattr(order_state, "initMarginChange"):
                val = order_state.initMarginChange
                if val and str(val) not in ("", "1.7976931348623157E308"):
                    margin = abs(float(val))
                    log.info("whatif_margin", symbol=symbol, strike=strike,
                             margin=round(margin, 0))
                    return margin
    except Exception as e:
        log.warning("whatif_margin_error", symbol=symbol, error=str(e) or repr(e))
    return None


def sell_put(
    symbol: str,
    expiry: str,
    strike: float,
    quantity: int = 1,
    limit_price: Optional[float] = None,
    exchange: str = "SMART",
    currency: str = "USD",
    trading_class: str | None = None,
    con_id: int | None = None,
) -> Optional[IBTrade]:
    """Sell to open a put option."""
    with get_ib_lock():
        ib = get_ib()
        if exchange and exchange != "SMART":
            if not _market_open(currency):
                log.info("option_market_closed_skip", symbol=symbol, exchange=exchange,
                         currency=currency, action="sell_put")
                return None
            contract = _build_foreign_option(symbol, expiry, strike, "P", exchange, currency,
                                             con_id, trading_class)
            rth = _outside_rth_ok(currency)
        else:
            contract = Option(symbol, expiry, strike, "P", exchange, currency=currency)
            contract.multiplier = "100"
            rth = False

        if limit_price:
            order = LimitOrder("SELL", quantity, limit_price)
        else:
            order = MarketOrder("SELL", quantity)

        order.tif = "DAY"
        order.outsideRth = rth

        log.info("placing_sell_put",
                 symbol=symbol, strike=strike, expiry=expiry,
                 qty=quantity, limit=limit_price,
                 exchange=exchange, currency=currency)

        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = ""
        if trade.log:
            log_msg = trade.log[-1].message if trade.log[-1].message else ""

        log.info("order_status_after_place", symbol=symbol, strike=strike,
                 expiry=expiry, status=status, message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.warning("order_cancelled_pending_retry", symbol=symbol, strike=strike,
                        expiry=expiry, status=status, reason=log_msg[:200],
                        note="broker cancelled (often price-cap/aggressiveness on a stale delayed quote); the strategy auto-repices on its next cycle")
            if exchange != "SMART" and _order_blocked_by_permission(trade):
                _mark_permission_blocked(symbol)
            return None

        if status == "PreSubmitted":
            log.warning("order_presubmitted_may_not_execute", symbol=symbol,
                        strike=strike, status=status, message=log_msg[:200])

        return trade



def sell_call_to_open_naked(
    symbol: str,
    expiry: str,
    strike: float,
    quantity: int = 1,
    limit_price: Optional[float] = None,
    exchange: str = "SMART",
    currency: str = "USD",
    trading_class: str | None = None,
    con_id: int | None = None,
) -> Optional[IBTrade]:
    """Sell to open a NAKED short call — strangle leg (no underlying stock).

    Mirror of sell_put with right="C". Used by strangle_when_grind mode: when
    the wheel sells a put, this also sells a symmetric-delta call at the same
    expiry. If the call expires ITM and is assigned, IBKR will short-sell the
    underlying — handled by the daily ITM-avoidance check in
    src/strategy/cash_carry.py:close_naked_calls_before_assignment (closes
    naked calls when ITM AND DTE <= strangle_itm_close_dte).

    Requires IBKR portfolio margin (the broker must accept naked short calls)."""
    with get_ib_lock():
        ib = get_ib()
        if exchange and exchange != "SMART":
            if not _market_open(currency):
                log.info("option_market_closed_skip", symbol=symbol, exchange=exchange,
                         currency=currency, action="sell_call_naked")
                return None
            contract = _build_foreign_option(symbol, expiry, strike, "C", exchange, currency,
                                             con_id, trading_class)
            rth = _outside_rth_ok(currency)
        else:
            contract = Option(symbol, expiry, strike, "C", exchange, currency=currency)
            contract.multiplier = "100"
            rth = False

        if limit_price:
            order = LimitOrder("SELL", quantity, limit_price)
        else:
            order = MarketOrder("SELL", quantity)
        order.tif = "DAY"
        order.outsideRth = rth

        log.info("placing_sell_call_naked",
                 symbol=symbol, strike=strike, expiry=expiry,
                 qty=quantity, limit=limit_price,
                 exchange=exchange, currency=currency)

        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
        log.info("naked_call_status", symbol=symbol, strike=strike,
                 expiry=expiry, status=status, message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.error("naked_call_rejected", symbol=symbol, strike=strike,
                      expiry=expiry, status=status, reason=log_msg[:200])
            if exchange != "SMART" and _order_blocked_by_permission(trade):
                _mark_permission_blocked(symbol)
            return None
        return trade


def buy_to_close_call_naked(
    symbol: str,
    expiry: str,
    strike: float,
    quantity: int = 1,
    limit_price: Optional[float] = None,
    exchange: str = "SMART",
    currency: str = "USD",
) -> Optional[IBTrade]:
    """Buy-to-close a naked short call (strangle leg). Used by the ITM-
    avoidance check to flatten before assignment. Mirror of buy_to_close_call
    but tagged for strangle accounting."""
    with get_ib_lock():
        ib = get_ib()
        contract = Option(symbol, expiry, strike, "C", exchange, currency=currency)
        contract.multiplier = "100"

        if limit_price:
            order = LimitOrder("BUY", quantity, limit_price)
        else:
            order = MarketOrder("BUY", quantity)
        order.tif = "DAY"
        order.outsideRth = False

        log.info("placing_buy_close_naked_call",
                 symbol=symbol, strike=strike, expiry=expiry,
                 qty=quantity, limit=limit_price)
        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
        log.info("naked_call_close_status", symbol=symbol, status=status,
                 message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.error("naked_call_close_rejected", symbol=symbol,
                      status=status, reason=log_msg[:200])
            return None
        return trade


def buy_treasury_etf(
    symbol: str,
    shares: int,
    limit_price: Optional[float] = None,
) -> Optional[IBTrade]:
    """Place a BUY order on a Treasury / money-market ETF (e.g. SGOV) for the
    cash-and-carry feature. Mirrors `sell_put` shape — uses ib_lock, returns
    IBTrade or None on rejection. Limit when price given, else market.

    Called by src/strategy/cash_carry.py when the grind detector switches ON
    and idle cash should be rotated into the ETF for yield."""
    with get_ib_lock():
        ib = get_ib()
        contract = Stock(symbol, "SMART", "USD")
        ib.qualifyContracts(contract)

        if limit_price:
            order = LimitOrder("BUY", shares, limit_price)
        else:
            order = MarketOrder("BUY", shares)
        order.tif = "DAY"
        order.outsideRth = False

        log.info("placing_buy_treasury_etf",
                 symbol=symbol, shares=shares, limit=limit_price)
        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
        log.info("treasury_etf_buy_status", symbol=symbol, status=status,
                 message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.error("treasury_etf_buy_rejected", symbol=symbol,
                      status=status, reason=log_msg[:200])
            return None
        return trade


def sell_treasury_etf(
    symbol: str,
    shares: int,
    limit_price: Optional[float] = None,
) -> Optional[IBTrade]:
    """Place a SELL order on a Treasury / money-market ETF. Mirror of
    buy_treasury_etf — called when the grind detector switches OFF and the
    cash-carry position is being unwound back to USD."""
    with get_ib_lock():
        ib = get_ib()
        contract = Stock(symbol, "SMART", "USD")
        ib.qualifyContracts(contract)

        if limit_price:
            order = LimitOrder("SELL", shares, limit_price)
        else:
            order = MarketOrder("SELL", shares)
        order.tif = "DAY"
        order.outsideRth = False

        log.info("placing_sell_treasury_etf",
                 symbol=symbol, shares=shares, limit=limit_price)
        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
        log.info("treasury_etf_sell_status", symbol=symbol, status=status,
                 message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.error("treasury_etf_sell_rejected", symbol=symbol,
                      status=status, reason=log_msg[:200])
            return None
        return trade


def sell_stock(
    symbol: str,
    shares: int,
    limit_price: Optional[float] = None,
    currency: str = "USD",
) -> Optional[IBTrade]:
    """Liquidate a held stock lot — the wheel exit for an assigned put whose stock
    has recovered to/above its assignment strike (`wheel_exit`). US/SMART only for
    now (matches the working wheel path; foreign stock exits are out of scope until
    the foreign order path is proven end-to-end). Mirror of sell_treasury_etf:
    ib_lock, qualify, LIMIT when a price is given else MARKET, returns IBTrade/None."""
    with get_ib_lock():
        ib = get_ib()
        contract = Stock(symbol, "SMART", currency)
        ib.qualifyContracts(contract)

        # Hard safety clamp: never sell more than IBKR actually shows us holding, and refuse
        # outright if the position is flat/short. Guards every sell path (the four wheel_exit
        # crons + the CC-writer's inline live-exit) against a phantom DB row that trade_sync
        # hasn't reconciled yet — the naked-short trap. Mirrors _verify_short_position used by
        # buy_to_close_put. Fail-CLOSED: on any doubt (read error, no position), do not sell.
        try:
            from src.core.config import get_settings
            acct_id = get_settings().ibkr.account
        except Exception:
            acct_id = None
        try:
            held = sum(
                int(p.position)
                for p in ib.positions()
                if p.contract.symbol == symbol
                and p.contract.secType == "STK"
                and p.position > 0
                and (not acct_id or p.account == acct_id)
            )
        except Exception as e:
            log.error("sell_stock_position_check_failed", symbol=symbol, error=str(e))
            return None
        if held <= 0:
            log.warning("sell_stock_refused_not_held", symbol=symbol, requested=shares,
                        note="IBKR shows no long position — refusing (stale DB row?)")
            return None
        if shares > held:
            log.warning("sell_stock_clamped_to_held", symbol=symbol,
                        requested=shares, held=held)
            shares = held

        if limit_price:
            order = LimitOrder("SELL", shares, limit_price)
            # Wheel EXIT: allow extended-hours fills. Safe because it's a LIMIT (fills only
            # at the exit price or better) — gives the recovered lot more chance to clear and
            # goes live the instant RTH opens. A market order can't run outsideRth, so keep RTH.
            order.outsideRth = True
        else:
            order = MarketOrder("SELL", shares)
            order.outsideRth = False
        order.tif = "DAY"

        log.info("placing_sell_stock", symbol=symbol, shares=shares, limit=limit_price)
        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
        log.info("sell_stock_status", symbol=symbol, status=status, message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.error("sell_stock_rejected", symbol=symbol, status=status, reason=log_msg[:200])
            return None
        return trade


def _verify_short_position(symbol: str, expiry: str, strike: float,
                           right: str, quantity: int) -> bool:
    """
    Safety check: verify IBKR account shows a matching short position
    before any buy-to-close. Prevents accidental naked-long positions
    from DB/reality drift.

    Returns True only if: symbol + expiry + strike + right match AND
    position.position < 0 AND abs(position.position) >= quantity.
    """
    try:
        ib = get_ib()
        from src.broker.account import own_positions
        for p in own_positions(ib.positions()):
            c = p.contract
            if (c.symbol == symbol
                and getattr(c, "right", "") == right
                and float(getattr(c, "strike", 0) or 0) == float(strike)
                and getattr(c, "lastTradeDateOrContractMonth", "") == expiry
                and p.position < 0
                and abs(p.position) >= quantity):
                return True
        return False
    except Exception as e:
        log.error("verify_short_position_exception", symbol=symbol, error=str(e))
        return False

def buy_to_close_put(
    symbol: str,
    expiry: str,
    strike: float,
    quantity: int = 1,
    limit_price: Optional[float] = None,
    exchange: str = "SMART",
    currency: str = "USD",
) -> Optional[IBTrade]:
    """Buy to close a short put position."""
    if not _verify_short_position(symbol, expiry, strike, "P", quantity):
        log.error("buy_to_close_put_BLOCKED_no_matching_short",
                  symbol=symbol, expiry=expiry, strike=strike, quantity=quantity)
        return None
    with get_ib_lock():
        ib = get_ib()
        contract = Option(symbol, expiry, strike, "P", exchange, currency=currency)
        ib.qualifyContracts(contract)

        if limit_price:
            order = LimitOrder("BUY", quantity, limit_price)
        else:
            order = MarketOrder("BUY", quantity)

        order.tif = "DAY"

        log.info("placing_buy_put_close",
                 symbol=symbol, strike=strike, expiry=expiry,
                 qty=quantity, exchange=exchange)

        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = ""
        if trade.log:
            log_msg = trade.log[-1].message if trade.log[-1].message else ""
        log.info("order_status_after_place", symbol=symbol, strike=strike,
                 expiry=expiry, status=status, action="buy_close_put",
                 message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.warning("order_cancelled_pending_retry", symbol=symbol, strike=strike,
                        expiry=expiry, status=status, reason=log_msg[:200],
                        note="broker cancelled (often price-cap/aggressiveness on a stale delayed quote); the strategy auto-repices on its next cycle")
            return None

        return trade



def buy_to_close_call(
    symbol: str,
    expiry: str,
    strike: float,
    quantity: int = 1,
    limit_price: Optional[float] = None,
    exchange: str = "SMART",
    currency: str = "USD",
) -> Optional[IBTrade]:
    """Buy to close a short covered call position."""
    if not _verify_short_position(symbol, expiry, strike, "C", quantity):
        log.error("buy_to_close_call_BLOCKED_no_matching_short",
                  symbol=symbol, expiry=expiry, strike=strike, quantity=quantity)
        return None
    with get_ib_lock():
        ib = get_ib()
        contract = Option(symbol, expiry, strike, "C", exchange, currency=currency)
        ib.qualifyContracts(contract)

        if limit_price:
            order = LimitOrder("BUY", quantity, limit_price)
        else:
            order = MarketOrder("BUY", quantity)

        order.tif = "DAY"

        log.info("placing_buy_call_close",
                 symbol=symbol, strike=strike, expiry=expiry,
                 qty=quantity, exchange=exchange)

        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = ""
        if trade.log:
            log_msg = trade.log[-1].message if trade.log[-1].message else ""
        log.info("order_status_after_place", symbol=symbol, strike=strike,
                 expiry=expiry, status=status, action="buy_close_call",
                 message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.warning("order_cancelled_pending_retry", symbol=symbol, strike=strike,
                        expiry=expiry, status=status, reason=log_msg[:200],
                        note="broker cancelled (often price-cap/aggressiveness on a stale delayed quote); the strategy auto-repices on its next cycle")
            return None

        return trade

def sell_covered_call(
    symbol: str,
    expiry: str,
    strike: float,
    quantity: int = 1,
    limit_price: Optional[float] = None,
    exchange: str = "SMART",
    currency: str = "USD",
    trading_class: str | None = None,
    con_id: int | None = None,
) -> Optional[IBTrade]:
    """Sell to open a covered call."""
    with get_ib_lock():
        ib = get_ib()
        if exchange and exchange != "SMART":
            if not _market_open(currency):
                log.info("option_market_closed_skip", symbol=symbol, exchange=exchange,
                         currency=currency, action="sell_call")
                return None
            contract = _build_foreign_option(symbol, expiry, strike, "C", exchange, currency,
                                             con_id, trading_class)
            rth = _outside_rth_ok(currency)
        else:
            contract = Option(symbol, expiry, strike, "C", exchange, currency=currency)
            ib.qualifyContracts(contract)
            rth = False

        if limit_price:
            order = LimitOrder("SELL", quantity, limit_price)
        else:
            order = MarketOrder("SELL", quantity)

        order.tif = "DAY"
        order.outsideRth = rth

        log.info("placing_sell_call",
                 symbol=symbol, strike=strike, expiry=expiry,
                 qty=quantity, limit=limit_price,
                 exchange=exchange, currency=currency)

        trade = ib.placeOrder(contract, order)
        ib.sleep(2)

        status = trade.orderStatus.status
        log_msg = ""
        if trade.log:
            log_msg = trade.log[-1].message if trade.log[-1].message else ""
        log.info("order_status_after_place", symbol=symbol, strike=strike,
                 expiry=expiry, status=status, action="sell_call",
                 message=log_msg[:200])

        if status in ("Cancelled", "Inactive"):
            log.warning("order_cancelled_pending_retry", symbol=symbol, strike=strike,
                        expiry=expiry, status=status, reason=log_msg[:200],
                        note="broker cancelled (often price-cap/aggressiveness on a stale delayed quote); the strategy auto-repices on its next cycle")
            if exchange != "SMART" and _order_blocked_by_permission(trade):
                _mark_permission_blocked(symbol)
            return None

        return trade



def cancel_order(trade: IBTrade) -> None:
    """Cancel an open order."""
    with get_ib_lock():
        ib = get_ib()
        ib.cancelOrder(trade.order)
        log.info("order_cancelled", order_id=trade.order.orderId)


def modify_limit_price(trade: IBTrade, new_price: float) -> IBTrade:
    """Re-price a resting limit order in place (same orderId, new lmtPrice) — IBKR treats a
    placeOrder with an existing id as a modify. Used by the wheel to walk a lot sale to the
    live bid every scan (2026-11-24, ADSK exit sale rested unfilled into earnings)."""
    with get_ib_lock():
        ib = get_ib()
        old = trade.order.lmtPrice
        trade.order.lmtPrice = round(float(new_price), 2)
        out = ib.placeOrder(trade.contract, trade.order)
        log.info("order_repriced", order_id=trade.order.orderId,
                 symbol=getattr(trade.contract, "symbol", "?"), old=old, new=trade.order.lmtPrice)
        return out


def get_open_orders() -> list[IBTrade]:
    """Get all open/pending orders."""
    with get_ib_lock():
        ib = get_ib()
        return ib.openTrades()


# ── Cached open orders for dashboard (non-blocking) ──
_cached_orders: list = []
_cache_lock = threading.Lock()


def refresh_open_orders_cache() -> None:
    """Refresh the open orders cache. Called by health check job.
    Uses the main connection."""
    global _cached_orders
    try:
        if not is_connected():
            return
        with get_ib_lock():
            ib = get_ib()
            ib.reqAllOpenOrders()
            ib.sleep(2)
            trades = ib.openTrades()
            new_cache = []
            for oo in trades:
                c = oo.contract
                new_cache.append({
                    "order_id": oo.order.orderId,
                    "symbol": getattr(c, 'symbol', '?'),
                    "action": oo.order.action,
                    "qty": int(oo.order.totalQuantity),
                    "limit": oo.order.lmtPrice if hasattr(oo.order, 'lmtPrice') else None,
                    "strike": getattr(c, 'strike', None),
                    "expiry": getattr(c, 'lastTradeDateOrContractMonth', None),
                    "right": getattr(c, 'right', None),
                    "status": oo.orderStatus.status,
                })
            with _cache_lock:
                _cached_orders = new_cache
    except Exception:
        pass
    finally:
        # If not connected or failed, clear stale cache so dashboard shows empty
        if not is_connected():
            with _cache_lock:
                _cached_orders = []


def get_cached_open_orders() -> list:
    """Return cached open orders (non-blocking, for dashboard)."""
    with _cache_lock:
        return list(_cached_orders)


# ── Phase 2 (2026-11-04): cash-settled index puts (XSP on CBOE) ─────────────────────────
def _index_option(symbol: str, expiry: str, strike: float, right: str, exchange: str,
                  trading_class: str | None, con_id: int | None):
    c = Option(symbol, expiry, strike, right, exchange, currency="USD")
    c.multiplier = "100"
    if trading_class:
        c.tradingClass = trading_class
    if con_id:
        c.conId = con_id
    return c


def get_whatif_margin_index(symbol: str, expiry: str, strike: float, quantity: int = 1,
                            limit_price: float = 0.0, exchange: str = "CBOE",
                            trading_class: str | None = None) -> float | None:
    """IBKR whatIf initial margin for selling `quantity` index puts. None when unavailable."""
    try:
        with get_ib_lock():
            ib = get_ib()
            c = _index_option(symbol, expiry, strike, "P", exchange, trading_class, None)
            if not ib.qualifyContracts(c):
                return None
            st = ib.whatIfOrder(c, LimitOrder("SELL", quantity, limit_price or 0.01))
            val = getattr(st, "initMarginChange", None)
            if val and str(val) not in ("", "1.7976931348623157E308"):
                return abs(float(val))
    except Exception as e:
        log.warning("whatif_margin_index_error", symbol=symbol, error=str(e) or repr(e))
    return None


def sell_index_put(symbol: str, expiry: str, strike: float, quantity: int, limit_price: float,
                   exchange: str = "CBOE", trading_class: str | None = None,
                   con_id: int | None = None) -> Optional[IBTrade]:
    """Sell to open a cash-settled index put (LIMIT, DAY, RTH)."""
    with get_ib_lock():
        ib = get_ib()
        c = _index_option(symbol, expiry, strike, "P", exchange, trading_class, con_id)
        if not ib.qualifyContracts(c):
            log.error("sell_index_put_qualify_failed", symbol=symbol, expiry=expiry, strike=strike)
            return None
        order = LimitOrder("SELL", quantity, round(limit_price, 2))
        order.tif = "DAY"
        order.outsideRth = False
        log.info("placing_sell_index_put", symbol=symbol, expiry=expiry, strike=strike,
                 qty=quantity, limit=round(limit_price, 2))
        trade = ib.placeOrder(c, order)
        ib.sleep(2)
        status = trade.orderStatus.status
        msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
        log.info("order_status_after_place", symbol=symbol, strike=strike, expiry=expiry,
                 status=status, action="sell_index_put", message=msg[:200])
        if status in ("Cancelled", "Inactive"):
            log.error("sell_index_put_rejected", symbol=symbol, strike=strike, status=status,
                      reason=msg[:200])
            return None
        return trade


def buy_to_close_index_put(symbol: str, expiry: str, strike: float, quantity: int,
                           limit_price: float, exchange: str = "CBOE",
                           trading_class: str | None = None) -> Optional[IBTrade]:
    """Buy to close a short index put (LIMIT, DAY). Verifies a matching short at IBKR first."""
    if not _verify_short_position(symbol, expiry, strike, "P", quantity):
        log.error("buy_to_close_index_put_BLOCKED_no_matching_short",
                  symbol=symbol, expiry=expiry, strike=strike, quantity=quantity)
        return None
    with get_ib_lock():
        ib = get_ib()
        c = _index_option(symbol, expiry, strike, "P", exchange, trading_class, None)
        ib.qualifyContracts(c)
        order = LimitOrder("BUY", quantity, round(limit_price, 2))
        order.tif = "DAY"
        log.info("placing_buy_index_put_close", symbol=symbol, expiry=expiry, strike=strike,
                 qty=quantity, limit=round(limit_price, 2))
        trade = ib.placeOrder(c, order)
        ib.sleep(2)
        status = trade.orderStatus.status
        if status in ("Cancelled", "Inactive"):
            msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
            log.error("buy_to_close_index_put_rejected", symbol=symbol, strike=strike,
                      status=status, reason=msg[:200])
            return None
        return trade


def buy_index_put_open(symbol: str, expiry: str, strike: float, quantity: int, limit_price: float,
                       exchange: str = "CBOE", trading_class: str | None = None,
                       con_id: int | None = None) -> Optional[IBTrade]:
    """Buy to OPEN a long index put — the defined-risk wing under a short put (LIMIT, DAY, RTH)."""
    with get_ib_lock():
        ib = get_ib()
        c = _index_option(symbol, expiry, strike, "P", exchange, trading_class, con_id)
        if not ib.qualifyContracts(c):
            log.error("buy_index_put_open_qualify_failed", symbol=symbol, expiry=expiry, strike=strike)
            return None
        order = LimitOrder("BUY", quantity, round(limit_price, 2))
        order.tif = "DAY"
        order.outsideRth = False
        log.info("placing_buy_index_put_open", symbol=symbol, expiry=expiry, strike=strike,
                 qty=quantity, limit=round(limit_price, 2))
        trade = ib.placeOrder(c, order)
        ib.sleep(2)
        status = trade.orderStatus.status
        if status in ("Cancelled", "Inactive"):
            msg = trade.log[-1].message if trade.log and trade.log[-1].message else ""
            log.error("buy_index_put_open_rejected", symbol=symbol, strike=strike, status=status, reason=msg[:200])
            return None
        return trade


def sell_index_put_close(symbol: str, expiry: str, strike: float, quantity: int, limit_price: float,
                         exchange: str = "CBOE", trading_class: str | None = None) -> Optional[IBTrade]:
    """Sell to CLOSE a long index put (the wing). Refuses unless IBKR shows the long."""
    try:
        with get_ib_lock():
            ib = get_ib()
            held = 0
            from src.broker.account import own_positions
            for p in own_positions(ib.positions()):
                cc = p.contract
                if (cc.secType == "OPT" and cc.symbol == symbol and cc.right == "P"
                        and float(cc.strike) == float(strike)
                        and cc.lastTradeDateOrContractMonth == expiry and p.position > 0):
                    held += int(p.position)
    except Exception as e:
        log.error("sell_index_put_close_position_check_failed", symbol=symbol, error=str(e))
        return None
    if held < quantity:
        log.error("sell_index_put_close_BLOCKED_not_held", symbol=symbol, strike=strike, held=held, wanted=quantity)
        return None
    with get_ib_lock():
        ib = get_ib()
        c = _index_option(symbol, expiry, strike, "P", exchange, trading_class, None)
        ib.qualifyContracts(c)
        order = LimitOrder("SELL", quantity, round(limit_price, 2))
        order.tif = "DAY"
        trade = ib.placeOrder(c, order)
        ib.sleep(2)
        status = trade.orderStatus.status
        if status in ("Cancelled", "Inactive"):
            return None
        return trade
