"""
Scheduled jobs — multi-market scans, position checks, assignment detection.
Each market gets its own scan job running during that market's hours.

Market sessions (local time):
  US   (SMART) : 09:30–16:00 US/Eastern
  Swiss (SWX)  : 09:00–17:30 Europe/Zurich
  Japan (TSE)  : 09:00–15:00 Asia/Tokyo
  Norway (OSE) : 09:00–16:20 Europe/Oslo
  Australia (ASX): 10:00–16:00 Australia/Sydney
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timedelta
from functools import partial, wraps

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pytz

from src.core.config import get_settings
from src.core.database import get_db
from src.core.models import SystemState
from src.core.logger import get_logger
from src.strategy.universe import UniverseManager
from src.strategy.risk import RiskManager
from src.strategy.put_seller import PutSeller
from src.strategy.wheel import WheelManager
from src.strategy.profit_taker import ProfitTaker
from src.strategy.hedge import TailHedge
from src.broker.connection import is_connected, reconnect
from src.broker.account import own_values as _own_values  # 2026-12-05: multi-account login filter


log = get_logger(__name__)

_scheduler: BackgroundScheduler | None = None


def _ensure_event_loop():
    """Set this thread's event loop to the main IB connection's loop.
    ib_insync processes all responses via the event loop, so every thread
    must use the same loop as the connection — otherwise requests time out."""
    from src.broker.connection import ensure_main_event_loop
    ensure_main_event_loop()


def _is_paused() -> bool:
    """Check if trading is manually paused or halted."""
    with get_db() as db:
        # Check legacy pause
        paused = db.query(SystemState).filter(SystemState.key == "paused").first()
        if paused and paused.value == "true":
            return True
        # Check halt
        halted = db.query(SystemState).filter(SystemState.key == "halted").first()
        if halted and halted.value == "true":
            return True
        return False


def _ensure_connected() -> bool:
    """Ensure IBKR connection is live. Returns True if connected.
    Does a quick port check first to avoid long retry delays when TWS is down."""
    if is_connected():
        return True

    from src.core.config import get_settings
    from src.broker.connection import is_port_open
    cfg = get_settings().ibkr
    if not is_port_open(cfg.host, cfg.port):
        log.warning("options_tws_not_reachable", host=cfg.host, port=cfg.port)
        return False

    try:
        reconnect()
        return True
    except Exception as e:
        log.error("reconnect_failed", error=str(e))
        return False


# Single scan lock — only one scan runs at a time through the main connection
_scan_lock = threading.Lock()

# ── Resilience tracking ────────────────────────────────────
import time as _time_mod
_app_start_time: float = _time_mod.time()
_last_successful_scan: float = _time_mod.time()
_consecutive_disconnect_checks: int = 0  # how many health checks found TWS down
_tws_unreachable_alerted: bool = False   # avoid spamming TWS-down alerts
_disconnect_since: float | None = None   # epoch of the first health check that found us down
_DISCONNECT_ALERT_MIN = 15               # TWS-unreachable alert after this long down (was 3 × 5-min checks)
_HEALTH_RETRY_SECS = 60                  # while down, re-check every minute instead of every 5
_DISCONNECT_EVENT_RETRY_SECS = 30        # first re-check after the socket-drop event (gateway relogin ~10 s)
_reconnect_guard = threading.Lock()      # interval job + retry job must never reconnect at once


def _arm_health_check_retry(seconds: int, why: str) -> None:
    """One-shot health check `seconds` from now (2026-11-20). The options gateway's daily
    07:00-Lux auto-restart drops :4002 for ~10 s; the 5-min interval check then left the trader
    disconnected for 4–9 min every morning, long enough for a needless restart-all by hand. Fixed
    job id + replace_existing so retries never pile up; no-op when the scheduler is not running
    (shutdown fires the disconnect event too)."""
    try:
        from apscheduler.triggers.date import DateTrigger
        sched = get_scheduler()
        if sched is None or not getattr(sched, "running", False):
            return
        when = datetime.now(pytz.UTC) + timedelta(seconds=seconds)
        sched.add_job(job_health_check, DateTrigger(run_date=when), id="health_check_retry",
                      name="IBKR Health Check (retry)", max_instances=1, replace_existing=True)
        log.info("health_check_retry_armed", in_secs=seconds, why=why)
    except Exception as e:
        log.warning("health_check_retry_arm_failed", error=str(e))


def on_options_disconnected() -> None:
    """Called from the options connection's disconnectedEvent (src/broker/connection.py)."""
    _arm_health_check_retry(_DISCONNECT_EVENT_RETRY_SECS, "socket_disconnected")




def job_scan_market(market: str):
    """Scan a specific market's stocks using the main IBKR connection.
    Only one scan runs at a time — serialized through _scan_lock."""
    _ensure_event_loop()
    if _is_paused():
        log.info("trading_paused_skipping_scan", market=market)
        return
    # Rain 2026-12-02: no option sells in the first minutes after the US open (opening quotes are
    # $2-6 wide) — the 09:30 ET pass is skipped, the 10:00 pass runs.
    if market == "SMART":
        import pytz
        from src.strategy.wheel_rules import in_us_opening_window
        _skip = int(getattr(get_settings().strategy, "open_skip_minutes", 0) or 0)
        _now_et = datetime.now(pytz.timezone("US/Eastern"))
        if in_us_opening_window(_now_et, _skip):
            log.info("scan_skipped_opening_window", market=market, now_et=_now_et.strftime("%H:%M"), skip_minutes=_skip)
            return

    # Wait up to 5 minutes for other scan to finish, then give up
    acquired = _scan_lock.acquire(timeout=300)
    if not acquired:
        log.warning("scan_skipped_waited_5min", market=market)
        return

    try:
        if not _ensure_connected():
            log.error("scan_connection_failed", error="IBKR not connected", market=market)
            return

        import time as _time

        universe = UniverseManager()
        symbols = universe.symbols_for_market(market)
        if not symbols:
            return

        # Cancel any unfilled orders for this market before placing new ones
        try:
            from src.broker.orders import get_open_orders, cancel_order
            from src.core.database import get_db
            from src.core.suggestions import TradeSuggestion
            market_symbols = [s.upper() for s in symbols]
            for oo in get_open_orders():
                sym = getattr(oo.contract, 'symbol', '')
                if sym.upper() in market_symbols:
                    # Never sweep BUY orders: these close a live short (CC
                    # profit-take, put buyback) or are stock/hedge buys we want
                    # to fill. The sweep exists only to clear stale SELL *entry*
                    # orders left from a prior scan. Cancelling a fresh
                    # buy-to-close strands a live short (the NVDA-call case).
                    action = str(getattr(oo.order, 'action', '')).upper()
                    if action == 'BUY':
                        log.info("scan_skip_close_order",
                                 market=market, symbol=sym,
                                 order_id=oo.order.orderId, action=action)
                        continue
                    # Never sweep stock orders: the option scan only ever
                    # places short-option *entry* orders, so any STK order on
                    # a scanned symbol belongs to another path. A stock SELL
                    # here is a wheel_exit lot sale (an assigned lot sold
                    # at/above the called-away level) that we WANT to fill —
                    # cancelling it strands the lot uncovered AND unsold, and
                    # leaves the wheel_exit suggestion stuck 'submitted' so no
                    # retry ever fires (the ISRG case, 2026-07-13).
                    sec_type = str(getattr(oo.contract, 'secType', '')).upper()
                    if sec_type == 'STK':
                        log.info("scan_skip_stock_order",
                                 market=market, symbol=sym,
                                 order_id=oo.order.orderId, action=action)
                        continue
                    log.info("scan_cancelling_stale_order",
                             market=market, symbol=sym,
                             order_id=oo.order.orderId)
                    cancel_order(oo)
            # Expire submitted suggestions that have no matching filled trade
            from src.core.models import Trade, OrderStatus
            with get_db() as db:
                stale = db.query(TradeSuggestion).filter(
                    TradeSuggestion.status == "submitted",
                    TradeSuggestion.source == "options",  # never expire PORTFOLIO suggestions here
                    TradeSuggestion.symbol.in_(market_symbols),
                ).all()
                for s in stale:
                    filled = db.query(Trade).filter(
                        Trade.symbol == s.symbol,
                        Trade.strike == s.strike,
                        Trade.expiry == s.expiry,
                        Trade.order_status == OrderStatus.FILLED,
                    ).first()
                    if not filled:
                        s.status = "expired"
                        s.review_note = "Cancelled by next scan"
                        log.info("scan_expiring_submitted_suggestion", id=s.id, symbol=s.symbol)
        except Exception as e:
            log.warning("scan_cancel_stale_orders_failed", market=market, error=str(e))

        log.info("market_scan_starting", market=market, stocks=len(symbols))

        risk = RiskManager(universe)
        seller = PutSeller(universe, risk)
        seller.run_scan(market=market)

        # Track successful scan for heartbeat
        global _last_successful_scan
        _last_successful_scan = _time.time()
    except Exception as e:
        log.error("scan_error", market=market, error=str(e))
    finally:
        _scan_lock.release()



def job_expire_market_suggestions(market: str):
    """Expire all active option suggestions for a market when it closes.
    Fresh suggestions will be created on next trading day's first scan."""
    _ensure_event_loop()
    from src.core.suggestions import TradeSuggestion
    from src.core.database import get_db

    universe = UniverseManager()
    market_symbols = [s.upper() for s in universe.symbols_for_market(market)]

    # Cancel any live IBKR orders for this market's symbols at close
    try:
        from src.broker.orders import get_open_orders, cancel_order
        open_orders = get_open_orders()
        cancelled = []
        for oo in open_orders:
            sym = getattr(oo.contract, 'symbol', '')
            if sym.upper() in market_symbols:
                log.info("market_close_cancelling_order",
                         market=market, symbol=sym,
                         order_id=oo.order.orderId)
                cancel_order(oo)
                cancelled.append(sym)
        if cancelled:
            log.info("market_close_orders_cancelled",
                     market=market, symbols=cancelled)
    except Exception as e:
        log.warning("market_close_cancel_failed", market=market, error=str(e))

    with get_db() as db:
        active = db.query(TradeSuggestion).filter(
            TradeSuggestion.status.in_(["pending", "submitted", "approved", "queued"]),
            TradeSuggestion.source == "options",
            TradeSuggestion.symbol.in_(market_symbols),
        ).all()
        for s in active:
            s.status = "expired"
            s.review_note = f"Expired at {market} market close"
        if active:
            log.info("market_close_suggestions_expired",
                     market=market, count=len(active))


def _order_is_ours(trade) -> bool:
    """True when an open order was placed by THIS API client (settings ibkr.client_id).

    IBKR delivers every open order of the account on connect, including ones placed from
    another client id (a hand order, a script). Those cannot be cancelled from here —
    cancelOrder returns Error 10147 — so sweeps must skip them.
    """
    try:
        own = int(get_settings().ibkr.client_id)
    except Exception:
        return True  # unknown config: keep the old behaviour
    cid = getattr(getattr(trade, "order", None), "clientId", None)
    return cid is None or int(cid) == own


def _cc_sweep_may_cancel(trade) -> bool:
    """The covered-call scan's pre-sweep exists only to clear stale short-option ENTRY orders
    (last scan's unfilled CC sells) before fresh ones are written. It must never cancel:
      - a stock order: a stop / unwind / wheel-exit lot sale is a STK SELL we WANT to fill
        (ADSK 2026-11-24: cancelled 9 min after the unwind placed it);
      - a BUY: a buy-to-close of a live short (CC profit-take, put buyback, stop/unwind
        buyback) — cancelling it strands the short.
    Unknown secType/action (test doubles, odd contracts) keep the old behaviour (cancel)."""
    sec_type = str(getattr(getattr(trade, "contract", None), "secType", "") or "").upper()
    if sec_type == "STK":
        return False
    action = str(getattr(getattr(trade, "order", None), "action", "") or "").upper()
    if action == "BUY":
        return False
    # 2026-12-04 XSP: the 10:00 CC pass started the second the 10:10 index scan had placed its
    # short leg (wing already filled) and swept that SELL → three orphan long wings, no credit.
    # The index sleeve's orders are never this sweep's business, and nothing placed within the
    # last CC_SWEEP_MIN_AGE_S can be "last scan's stale order" either.
    symbol = str(getattr(getattr(trade, "contract", None), "symbol", "") or "").upper()
    try:
        idx_symbol = str(get_settings().index_puts.symbol or "").upper()
    except Exception:
        idx_symbol = "XSP"
    if symbol and symbol == (idx_symbol or "XSP"):
        return False
    placed = _order_placed_at(trade)
    if placed is not None and (datetime.now(pytz.UTC) - placed).total_seconds() < CC_SWEEP_MIN_AGE_S:
        return False
    return True


CC_SWEEP_MIN_AGE_S = 120.0


def _order_placed_at(trade):
    """UTC time the order was placed, from ib_insync's trade log (first entry); None if unknown."""
    try:
        entries = getattr(trade, "log", None) or []
        t = getattr(entries[0], "time", None) if entries else None
        if t is None:
            return None
        return t if t.tzinfo else t.replace(tzinfo=pytz.UTC)
    except Exception:
        return None


def _catchup_monthly_screen_if_still_needed(portfolio_cfg):
    """Startup catch-up for the monthly screen, re-checked AT FIRE TIME.

    2026-11-03: the catch-up was scheduled at startup (run log said the month's run had failed),
    Rain pressed Run-now a minute later, the catch-up queued behind that run on the job lock and
    started the moment it finished — a second 75-minute screen over a universe that had just
    been rebuilt. The collapse guard stopped it from writing, but its error log overwrote the
    successful run's log and the page said the month had failed. So: skip when a screen is
    running now, or when the run log already shows a success this month.
    """
    try:
        from src.portfolio.screener_flag import is_screener_running
        if is_screener_running():
            log.info("monthly_screen_catchup_skipped", reason="a screen is running right now")
            return
    except Exception:
        pass
    try:
        import json as _json
        from pathlib import Path as _Path
        _rl = _json.loads(_Path("data/screener_last_run.json").read_text())
        _last = datetime.strptime(_rl.get("run_date", ""), "%Y-%m-%d %H:%M UTC").date()
        _today = datetime.now(pytz.UTC).date()
        _first = _today.replace(day=1)
        _fm = _first + timedelta(days=(7 - _first.weekday()) % 7)
        if _rl.get("status") == "success" and _last >= _fm:
            log.info("monthly_screen_catchup_skipped", reason="this month's screen already succeeded",
                     run_date=_rl.get("run_date"))
            return
    except Exception:
        pass
    from src.portfolio.scheduler import job_portfolio_monthly_screen as _run_screen
    _run_screen(portfolio_cfg)


_REVIEW_MARK_PATH = "data/review_last_run.json"


def review_slot_utc(now_utc: datetime, tz, hour: int, minute: int) -> datetime:
    """This month's holdings-review slot — the Tuesday after the first Monday at hour:minute in tz — as UTC."""
    first = now_utc.date().replace(day=1)
    fm = first + timedelta(days=(7 - first.weekday()) % 7)
    tue = fm + timedelta(days=1)
    return tz.localize(datetime(tue.year, tue.month, tue.day, hour, minute)).astimezone(pytz.UTC)


def _review_ran_since(slot_utc: datetime) -> bool:
    try:
        import json as _json
        from pathlib import Path as _Path
        raw = _json.loads(_Path(_REVIEW_MARK_PATH).read_text())
        ran = datetime.strptime(raw.get("run_date", ""), "%Y-%m-%d %H:%M UTC").replace(tzinfo=pytz.UTC)
        return ran >= slot_utc
    except Exception:
        return False


def job_portfolio_monthly_review_tracked(portfolio_cfg):
    """The holdings review plus a run marker (data/review_last_run.json) so a missed Tuesday slot is
    caught up at the next startup. 2026-12-08: the slot moved to 00:05 UTC and fell inside a 16-minute
    startup outage; the in-memory jobstore rolled it to January — the review had no marker and no catch-up."""
    from src.portfolio.scheduler import job_portfolio_monthly_review as _run_review
    _run_review(portfolio_cfg)
    try:
        import json as _json
        from pathlib import Path as _Path
        _Path(_REVIEW_MARK_PATH).parent.mkdir(parents=True, exist_ok=True)
        _Path(_REVIEW_MARK_PATH).write_text(_json.dumps(
            {"run_date": datetime.now(pytz.UTC).strftime("%Y-%m-%d %H:%M UTC")}))
    except Exception as e:
        log.warning("monthly_review_marker_write_failed", error=str(e))


def _catchup_monthly_review_if_still_needed(portfolio_cfg, slot_utc: datetime):
    """Startup catch-up for the holdings review, re-checked at fire time. A screen in progress (its own
    catch-up or Run-now) is rebuilding the universe files the review reads: look again in 30 minutes
    rather than review half-written files or drop the month."""
    try:
        from src.portfolio.screener_flag import is_screener_running
        running = is_screener_running()
    except Exception:
        running = False
    if running:
        sch = get_scheduler()
        if sch is None:
            log.info("monthly_review_catchup_skipped", reason="a screen is running and there is no scheduler to retry on")
            return
        from apscheduler.triggers.date import DateTrigger
        retry_at = datetime.now(pytz.UTC) + timedelta(minutes=30)
        sch.add_job(partial(_catchup_monthly_review_if_still_needed, portfolio_cfg, slot_utc),
                    DateTrigger(run_date=retry_at), id="portfolio_review_catchup",
                    name="Portfolio Monthly Holdings Review (startup catch-up)",
                    max_instances=1, replace_existing=True)
        log.info("monthly_review_catchup_deferred", reason="a screen is running right now", retry_at=str(retry_at))
        return
    if _review_ran_since(slot_utc):
        log.info("monthly_review_catchup_skipped", reason="this month's review already ran")
        return
    log.info("monthly_review_catchup_running", slot=str(slot_utc))
    job_portfolio_monthly_review_tracked(portfolio_cfg)


def job_check_assignments():
    """Check for put assignments and write covered calls."""
    _ensure_event_loop()
    if _is_paused():
        return

    universe = UniverseManager()
    risk = RiskManager(universe)
    wheel = WheelManager(risk, universe=universe)

    # Serialize the WHOLE assignment→CC cycle through _scan_lock. Assignment
    # detection now mutates stock lots (blends shares into one row), and several
    # market-close schedules can fire near-simultaneously. Without the lock
    # around check_assignments, two runs could both pass the per-put ASSIGNMENT
    # dedup gate before either commits and double-count the assigned shares.
    acquired = _scan_lock.acquire(timeout=60)
    if not acquired:
        log.warning("covered_call_skipped_scan_lock_timeout")
        return
    try:
        # Assignment detection requires IBKR connection (needs stock positions)
        if _ensure_connected():
            assigned = wheel.check_assignments()
            called = wheel.check_called_away()
        else:
            log.warning("assignment_check_skipped_no_connection",
                        reason="IBKR not connected — skipping assignment detection, still writing CCs")

        # Cancel any unfilled covered call orders before writing new ones
        from src.broker.orders import get_open_orders, cancel_order
        from src.core.database import get_db
        from src.core.suggestions import TradeSuggestion
        # Cancel ALL unfilled options orders before fresh scan — but only OUR orders.
        # The gateway also hands us open orders of other API clients (2026-10-29..11-02: a
        # hand-placed GTC "SELL 1 XFFE @ 217.90" from client 19); IBKR refuses to cancel those
        # from this client (Error 10147 "OrderId ... not found") so the sweep just logged an
        # error every 30 min. Foreign orders are left alone.
        for oo in get_open_orders():
            if not _order_is_ours(oo):
                log.debug("cc_scan_skipping_foreign_order",
                          symbol=getattr(oo.contract, 'symbol', '?'),
                          order_id=oo.order.orderId, client_id=oo.order.clientId)
                continue
            if not _cc_sweep_may_cancel(oo):
                # 2026-11-24 ADSK: the package unwind bought the 260C back and placed the lot
                # sale at 261.61; nine minutes later this sweep cancelled that STK order, so the
                # lot sat uncovered AND unsold with its wheel_unwind marker blocking the stop,
                # the CC writer and the exit for the rest of the day. Same guards as the put
                # scan's sweep (jobs.py, the ISRG 2026-07-13 case): never a stock order, never
                # a BUY (a buy-to-close strands a live short).
                log.info("cc_scan_keeping_order",
                         symbol=getattr(oo.contract, 'symbol', '?'),
                         order_id=oo.order.orderId,
                         sec_type=getattr(oo.contract, 'secType', '?'),
                         action=getattr(oo.order, 'action', '?'))
                continue
            log.info("cc_scan_cancelling_unfilled_order",
                     symbol=getattr(oo.contract, 'symbol', '?'),
                     order_id=oo.order.orderId)
            cancel_order(oo)
        # Expire submitted suggestions that have no matching filled trade
        from src.core.models import Trade, OrderStatus
        with get_db() as db:
            stale = db.query(TradeSuggestion).filter(
                TradeSuggestion.status == "submitted",
                TradeSuggestion.source == "options",  # never expire PORTFOLIO suggestions here
            ).all()
            for s in stale:
                filled = db.query(Trade).filter(
                    Trade.symbol == s.symbol,
                    Trade.strike == s.strike,
                    Trade.expiry == s.expiry,
                    Trade.order_status == OrderStatus.FILLED,
                ).first()
                if not filled:
                    s.status = "expired"
                    s.review_note = "Cancelled by next scan"
                    log.info("cc_scan_expiring_submitted_suggestion", id=s.id, symbol=s.symbol)
        # Rain 2026-12-02: no covered-call sells in the opening window either (09:30 pass → 10:00).
        import pytz as _pytz
        from src.strategy.wheel_rules import in_us_opening_window as _in_open
        if _in_open(datetime.now(_pytz.timezone("US/Eastern")),
                    int(getattr(get_settings().strategy, "open_skip_minutes", 0) or 0)):
            log.info("covered_calls_skipped_opening_window")
        else:
            wheel.write_covered_calls()
    finally:
        _scan_lock.release()



def job_check_assignments_if_expiring(currencies: list):
    """
    Run assignment check only if there are open positions expiring today
    in the given currencies. Used for non-US market close triggers.
    """
    from src.core.database import get_db
    from src.core.models import Position, PositionStatus
    from src.strategy.universe import UniverseManager
    from datetime import datetime

    today = datetime.now().strftime("%Y%m%d")
    universe = UniverseManager()

    with get_db() as db:
        open_puts = (
            db.query(Position)
            .filter(
                Position.status == PositionStatus.OPEN,
                Position.position_type == "short_put",
                Position.expiry <= today,
            )
            .all()
        )
        # Filter by currency
        relevant = []
        for p in open_puts:
            stock = universe.get_stock(p.symbol)
            if stock and stock.currency in currencies:
                relevant.append(p)

    if not relevant:
        log.info("no_expiring_positions_skipping", currencies=currencies)
        return

    log.info("expiring_positions_found", currencies=currencies,
             symbols=[p.symbol for p in relevant])
    job_check_assignments()


def job_check_profit():
    """Check open positions for profit-taking opportunities."""
    _ensure_event_loop()
    if _is_paused():
        return
    if not is_connected():
        return

    taker = ProfitTaker()
    taker.check_positions()
    taker.check_covered_calls()
    taker.check_tested_puts()  # #2 — no-op unless strategy.roll_tested_puts_enabled


def job_execute_queued():
    """Pick up manually approved (queued) suggestions and execute them."""
    _ensure_event_loop()
    if _is_paused():
        return
    if not is_connected():
        return
    # Wait for the IB lock to be free before attempting execution
    from src.broker.connection import get_ib_lock
    acquired = get_ib_lock().acquire(timeout=10)
    if not acquired:
        log.info("execute_queued_skipped_lock_busy")
        return
    get_ib_lock().release()
    try:
        from src.core.suggestions import TradeSuggestion, _execute_approved_order
        from src.core.database import get_db
        from src.broker.account import get_account_summary
        from src.core.config import get_settings
        import time as _time

        cfg = get_settings()

        from src.broker.orders import get_whatif_margin

        # Get current margin headroom once
        headroom = None
        try:
            acct = get_account_summary()
            if acct and acct.net_liquidation > 0:
                margin_pct = acct.maintenance_margin / acct.net_liquidation
                if margin_pct >= cfg.risk.max_margin_usage:
                    # Check if there are covered call suggestions pending — those don't consume margin
                    from src.core.suggestions import TradeSuggestion
                    from src.core.database import get_db as _get_db
                    with _get_db() as _db:
                        cc_pending = _db.query(TradeSuggestion).filter(
                            TradeSuggestion.status.in_(["queued", "pending"]),
                            TradeSuggestion.source == "options",
                            TradeSuggestion.action.in_(["sell_covered_call", "sell_call"]),
                        ).count()
                    if cc_pending == 0:
                        log.info("execute_queued_margin_blocked", margin_pct=f"{margin_pct:.1%}")
                        return
                    log.info("execute_queued_margin_blocked_cc_exempt", margin_pct=f"{margin_pct:.1%}", cc_pending=cc_pending)
                from src.strategy.risk import RiskManager
                from src.strategy.universe import UniverseManager
                rm = RiskManager(UniverseManager())
                dynamic_ceiling = rm.dynamic_margin_ceiling()
                from src.broker.account import nlv_usd
                headroom = nlv_usd(acct) * (dynamic_ceiling - margin_pct)   # USD: est_margin_impact is USD
                per_position_cap = nlv_usd(acct) * 0.60
        except Exception as e:
            log.warning("execute_queued_acct_failed", error=str(e))
            log.warning("execute_queued_blocking_on_error", msg="headroom unknown — blocking execution for safety")
            return

        # Build candidate list: queued first, then pending — all ordered by rank
        selected = None
        with get_db() as db:
            candidates = db.query(TradeSuggestion).filter(
                TradeSuggestion.status.in_(["queued", "pending"]),
                TradeSuggestion.source.in_(["options", "wheel_exit"]),
            ).order_by(TradeSuggestion.rank.asc()).limit(3).all()

            for s in candidates:
                if headroom is None:
                    log.warning("execute_queued_blocking_no_headroom", symbol=s.symbol,
                                msg="headroom unknown — blocking execution for safety")
                    break
                if headroom is not None:
                    # Covered calls are fully covered by held stock — zero margin
                    # required, so skip the whatif-margin gate. Claim atomically
                    # (queued/pending → executing) so _execute_approved_order_inner,
                    # which only runs approved/executing rows, actually places the
                    # order rather than silently returning. Match both the canonical
                    # action ("sell_covered_call", what wheel.py creates) and the
                    # legacy "sell_call" label defensively.
                    if s.action in ("sell_covered_call", "sell_call"):
                        from sqlalchemy import update as _sa_update
                        claimed = db.execute(
                            _sa_update(TradeSuggestion)
                            .where(TradeSuggestion.id == s.id,
                                   TradeSuggestion.status.in_(["queued", "pending"]))
                            .values(status="executing")
                        )
                        db.commit()
                        if claimed.rowcount != 1:
                            log.info("execute_queued_claim_lost", id=s.id, symbol=s.symbol)
                            continue
                        selected = s
                        break

                    # Wheel-exit stock sell reduces exposure — no option whatif applies. Claim
                    # it here (queued/pending → executing) so _execute_approved_order_inner,
                    # which only runs approved/executing rows, actually executes it rather than
                    # skipping.
                    if s.action == "sell_stock":
                        from sqlalchemy import update as _sa_update
                        claimed = db.execute(
                            _sa_update(TradeSuggestion)
                            .where(TradeSuggestion.id == s.id,
                                   TradeSuggestion.status.in_(["queued", "pending"]))
                            .values(status="executing")
                        )
                        db.commit()
                        if claimed.rowcount != 1:
                            log.info("execute_queued_claim_lost", id=s.id, symbol=s.symbol)
                            continue
                        selected = s
                        break
                    try:
                        real_margin = get_whatif_margin(
                            symbol=s.symbol,
                            expiry=s.expiry or "",
                            strike=s.strike or 0,
                            right="C" if (s.action or "").endswith("call") else "P",
                            quantity=s.quantity or 1,
                            limit_price=s.limit_price or 0.0,
                            exchange=s.opt_exchange or "SMART",
                            currency=s.opt_currency or "USD",
                        )
                        est_margin = real_margin if real_margin else (s.strike or 0) * 100 * (s.quantity or 1) * 0.20
                        log.info("execute_queued_margin_check",
                                 symbol=s.symbol, rank=s.rank,
                                 est_margin=f"${est_margin:,.0f}",
                                 headroom=f"${headroom:,.0f}",
                                 source="whatif" if real_margin else "estimate")
                        if est_margin > headroom:
                            log.info("execute_queued_rank_too_big",
                                     symbol=s.symbol, rank=s.rank,
                                     est_margin=f"${est_margin:,.0f}")
                            s.review_note = f"Insufficient margin (${est_margin:,.0f} needed, ${headroom:,.0f} available)"
                            s.status = "expired"
                            log.info("execute_queued_expired_no_margin",
                                     symbol=s.symbol, rank=s.rank)
                            continue
                    except Exception as e:
                        log.warning("execute_queued_whatif_failed", symbol=s.symbol, error=str(e))

                # This one fits — claim it atomically. A conditional UPDATE that
                # only flips queued/pending → executing guarantees a row can be
                # claimed by exactly one runner even if a future trigger overlaps
                # this job (defense beyond max_instances=1). rowcount==0 means
                # someone else already took it — skip to the next candidate.
                from sqlalchemy import update as _sa_update
                claimed = db.execute(
                    _sa_update(TradeSuggestion)
                    .where(TradeSuggestion.id == s.id,
                           TradeSuggestion.status.in_(["queued", "pending"]))
                    .values(status="executing")
                )
                db.commit()
                if claimed.rowcount != 1:
                    log.info("execute_queued_claim_lost", id=s.id, symbol=s.symbol)
                    continue
                selected = s
                break

        if not selected:
            return

        log.info("executing_queued_suggestion", id=selected.id, symbol=selected.symbol, rank=selected.rank)
        # Small delay to let previous order settle
        _time.sleep(5)
        _execute_approved_order(selected.id)

    except Exception as e:
        log.warning("queued_suggestion_error", error=str(e))


def job_execute_portfolio_buys():
    """Execute PORTFOLIO buy_stock suggestions on the portfolio account.

    The options executor (job_execute_queued) filters source=='options', and the core
    buy_stock branch is a no-op stub — so approved portfolio buys never reached IBKR. This is
    the portfolio analogue: it picks the highest-rank portfolio buy and routes it to the real
    portfolio executor, ONE per cycle to pace deployment (the per-name size was already set by
    the compounder when the suggestion was created).

    Auto-execute: when auto_approve_portfolio is ON, PENDING suggestions are eligible too and are
    promoted to approved here. This is required because auto-approve-on-create only fires for the
    absolute rank-1 name, but the green-only buying policy means the top actionable suggestion is
    usually NOT rank 1 (ranks above it are yellow / get no suggestion) — so without this, every
    portfolio suggestion sat pending forever showing "Sending to IBKR" with no order ever placed.
    When auto-approve is OFF, only user-approved (queued/approved) suggestions execute."""
    try:
        from datetime import datetime as _dt
        from src.core.suggestions import TradeSuggestion
        from src.core.models import SystemState
        from src.portfolio.connection import is_portfolio_connected
        if not is_portfolio_connected():
            return
        with get_db() as db:
            aa = db.query(SystemState).filter(
                SystemState.key == "auto_approve_portfolio").first()
            statuses = ["queued", "approved"]
            if aa is not None and aa.value == "true":
                statuses.append("pending")   # auto-execute pending greens, top rank first
            sel = (
                db.query(TradeSuggestion)
                .filter(
                    TradeSuggestion.status.in_(statuses),
                    TradeSuggestion.source == "portfolio",
                    TradeSuggestion.action == "buy_stock",
                )
                .order_by(TradeSuggestion.rank.asc())
                .first()
            )
            if sel is None:
                return
            target_id, target_sym = sel.id, sel.symbol
            if sel.status == "pending":
                # Promote so the executor (which gates on approved/queued/executing) will place it.
                sel.status = "approved"
                sel.reviewed_at = _dt.utcnow()
                sel.review_note = "auto-approved (portfolio auto-execute)"
                db.commit()
        log.info("executing_portfolio_buy", id=target_id, symbol=target_sym)
        from src.portfolio.buyer import execute_portfolio_buy_suggestion
        execute_portfolio_buy_suggestion(target_id)
    except Exception as e:
        log.warning("portfolio_buy_executor_error", error=str(e))


def _is_any_market_open() -> bool:
    """Check if at least one major market is currently open."""
    import pytz
    from datetime import datetime as dt
    market_hours = {
        "US/Eastern": (9, 16),
        "Europe/Berlin": (9, 17),
        "Europe/London": (8, 16),
        "Asia/Tokyo": (9, 15),
    }
    for tz_name, (open_h, close_h) in market_hours.items():
        try:
            tz = pytz.timezone(tz_name)
            now = dt.now(tz)
            if now.weekday() < 5 and open_h <= now.hour < close_h:
                return True
        except Exception:
            pass
    return False


# Track consecutive price fetch failures for stale detection
_stale_fail_count = 0
_stale_success_count = 0
_STALE_THRESHOLD = 10  # consecutive failures during market hours before reconnect


def record_price_success():
    """Called from market_data when a price fetch succeeds."""
    global _stale_fail_count, _stale_success_count
    _stale_fail_count = 0
    _stale_success_count += 1


def record_price_failure():
    """Called from market_data when a price fetch fails."""
    global _stale_fail_count
    _stale_fail_count += 1


def _detect_stale_connection():
    """Disabled — forced reconnects cause client ID conflicts in TWS."""
    global _stale_fail_count
    _stale_fail_count = 0
    return


def job_health_check():
    """
    Periodic health check — reconnect on disconnect, circuit breaker on daily loss,
    refresh VIX/SPY for dashboard, detect prolonged TWS outages.
    """
    _ensure_event_loop()
    global _consecutive_disconnect_checks, _tws_unreachable_alerted, _disconnect_since

    if not is_connected():
        if not _reconnect_guard.acquire(blocking=False):
            return  # the interval job and a retry fired together — one reconnect at a time
        try:
            _consecutive_disconnect_checks += 1
            if _disconnect_since is None:
                _disconnect_since = _time_mod.time()
            down_min = int((_time_mod.time() - _disconnect_since) // 60)
            log.warning("ibkr_disconnected_attempting_reconnect",
                         consecutive_failures=_consecutive_disconnect_checks, down_min=down_min)
            try:
                _ensure_connected()
                if is_connected():
                    log.info("ibkr_reconnected_successfully", down_min=down_min)
                    _consecutive_disconnect_checks = 0
                    _tws_unreachable_alerted = False
                    _disconnect_since = None
                    return
            except Exception as e:
                log.error("ibkr_reconnect_failed", error=str(e))

            # Still down: re-check in a minute, not in five (2026-11-20).
            _arm_health_check_retry(_HEALTH_RETRY_SECS, "still_disconnected")

            # Alert once after _DISCONNECT_ALERT_MIN minutes down — keyed to elapsed time, not to
            # the number of checks, now that checks run every minute while down.
            if down_min >= _DISCONNECT_ALERT_MIN and not _tws_unreachable_alerted:
                try:
                    from src.core.alerts import get_alert_manager
                    alerts = get_alert_manager()
                    alerts.tws_unreachable_alert(minutes_down=down_min)
                    _tws_unreachable_alerted = True
                except Exception:
                    pass
        finally:
            _reconnect_guard.release()
        return
    else:
        # Connected — reset counters
        if _consecutive_disconnect_checks > 0 or _disconnect_since is not None:
            _consecutive_disconnect_checks = 0
            _tws_unreachable_alerted = False
            _disconnect_since = None

    # Stale connection detector: if connected but price fetches keep failing
    # during market hours, force reconnect
    if is_connected():
        _detect_stale_connection()

    # Refresh open orders cache for dashboard (non-blocking)
    if is_connected():
        try:
            from src.broker.orders import refresh_open_orders_cache
            refresh_open_orders_cache()
        except Exception:
            pass

    # NOTE: the portfolio (Winston) open/pending-order caches are NOT refreshed here any more.
    # They take the PORTFOLIO lock, so this OPTIONS health check sat behind any long portfolio
    # job — 2026-10-06 it was stuck for over an hour behind the monthly screener, which also
    # meant no options reconnect could have happened in that time. Each side refreshes its own
    # caches: see job_portfolio_health_check (src/portfolio/scheduler.py).

    # Reconcile submitted OPTIONS-ACCOUNT suggestions against live IBKR orders on the OPTIONS account.
    # Any submitted option suggestion with no matching live order is a ghost — expire it.
    # CRITICAL: scope to source=='options' ONLY (positive whitelist, matching every sibling reconciler).
    # get_cached_open_orders() is the OPTIONS account's cache and the match key is the option right
    # (P/C). Suggestions on OTHER sources live on the separate Winston/portfolio account or are review
    # cards and would never match here: a portfolio stock buy (no right) OR a portfolio/rescreen option
    # EXIT (covered call source='rescreen', put source='portfolio') — all were being expired ~2 min
    # after placement, killing compounder buys and churning deployment. Those have their own
    # lifecycles (per-market expiry, compounder cancel-and-replace, the 720h review TTL), so this
    # OPTIONS-account reconciler must not touch them. (A blunt source!='portfolio' still wrongly caught
    # 'rescreen'/'ipo' — the whitelist is the correct fix.)
    if is_connected():
        try:
            from src.broker.orders import get_cached_open_orders
            from src.core.database import get_db
            from src.core.suggestions import TradeSuggestion
            live_orders = get_cached_open_orders()
            live_symbols_rights = {
                (o.get("symbol", "").upper(), o.get("right", ""))
                for o in live_orders
            }
            with get_db() as db:
                submitted = db.query(TradeSuggestion).filter(
                    TradeSuggestion.status == "submitted",
                    TradeSuggestion.source == "options",
                ).all()
                for s in submitted:
                    right = "P" if s.action == "sell_put" else "C"
                    if (s.symbol.upper(), right) not in live_symbols_rights:
                        s.status = "expired"
                        log.info("health_check_expiring_ghost_suggestion",
                                 id=s.id, symbol=s.symbol, action=s.action)
        except Exception as e:
            log.warning("health_check_reconcile_failed", error=str(e))

    # Scan zombie check removed — single connection, no zombies possible

    # Refresh VIX and SPY for dashboard display — only every 5 minutes
    # Skip if a scan is currently running to avoid pacing violations
    if is_connected() and not _scan_lock.locked():
        import time
        _last_regime = getattr(job_health_check, '_last_regime', 0)
        if time.time() - _last_regime > 300:  # 5 minutes
            try:
                from src.strategy.risk import RiskManager
                from src.strategy.universe import UniverseManager
                universe = UniverseManager()
                risk = RiskManager(universe)
                risk.get_regime(force_refresh=True)
                job_health_check._last_regime = time.time()
            except Exception:
                pass  # non-critical, dashboard just shows stale data

    # Circuit breaker: check daily P&L
    # Skip if already halted — no need to keep checking
    if is_connected():
        already_halted = False
        with get_db() as db:
            h = db.query(SystemState).filter(SystemState.key == "halted").first()
            already_halted = h is not None and h.value == "true"

        if already_halted:
            return  # already halted, don't spam

        try:
            from src.broker.connection import get_ib
            ib = get_ib()

            # Use ib.pnl() for accurate daily P&L
            # Falls back to accountValues if pnl() not available
            daily_pnl = None
            net_liq = None

            # Try the PnL API first (most accurate for daily)
            try:
                pnl_list = ib.pnl()
                if pnl_list:
                    p = pnl_list[0]
                    daily_pnl = p.dailyPnL if hasattr(p, 'dailyPnL') and p.dailyPnL is not None else None
            except Exception:
                pass

            # Get net liquidation from account values
            values = _own_values(ib.accountValues())
            for v in values:
                if v.tag == "NetLiquidation" and v.currency in ("EUR", "BASE", "USD"):
                    net_liq = float(v.value)
                # Fallback: look for DailyPnL in account values
                if daily_pnl is None and v.tag == "DailyPnL" and v.currency in ("EUR", "BASE", "USD"):
                    daily_pnl = float(v.value)

            if daily_pnl is not None and net_liq and net_liq > 0:
                daily_loss_pct = abs(daily_pnl) / net_liq * 100 if daily_pnl < 0 else 0
                if daily_loss_pct >= 5.0:
                    log.warning("CIRCUIT_BREAKER_TRIGGERED",
                                daily_loss_pct=round(daily_loss_pct, 2),
                                daily_pnl=round(daily_pnl, 2),
                                net_liq=round(net_liq, 2))
                    with get_db() as db:
                        state = db.query(SystemState).filter(
                            SystemState.key == "halted"
                        ).first()
                        if state:
                            state.value = "true"
                        else:
                            db.add(SystemState(key="halted", value="true"))
                        reason_text = f"circuit_breaker_{daily_loss_pct:.1f}pct"
                        reason_state = db.query(SystemState).filter(
                            SystemState.key == "halt_reason"
                        ).first()
                        if reason_state:
                            reason_state.value = reason_text
                        else:
                            db.add(SystemState(
                                key="halt_reason",
                                value=reason_text
                            ))

                    # Send ONE critical alert
                    try:
                        from src.core.alerts import get_alert_manager
                        get_alert_manager().halt_alert(
                            f"Circuit breaker: {daily_loss_pct:.1f}% daily loss "
                            f"(P&L: {daily_pnl:,.2f}, Net Liq: {net_liq:,.2f})"
                        )
                    except Exception:
                        pass
        except Exception:
            pass  # don't let circuit breaker check crash the health check


def job_check_hedge():
    """Check and maintain SPY tail hedge."""
    _ensure_event_loop()
    if _is_paused():
        return
    if not _ensure_connected():
        return

    hedge = TailHedge()
    result = hedge.check_and_maintain_hedge()
    if result:
        log.info("hedge_action", result=result)


def job_daily_summary():
    """Send end-of-day summary notification after US market close."""
    _ensure_event_loop()
    if not _ensure_connected():
        return

    try:
        from src.broker.connection import get_ib
        from src.core.alerts import get_alert_manager

        ib = get_ib()
        alerts = get_alert_manager()
        values = _own_values(ib.accountValues())

        net_liq = 0.0
        realized = 0.0
        unrealized = 0.0
        daily_pnl = 0.0

        for v in values:
            if v.tag == "NetLiquidation" and v.currency in ("EUR", "BASE", "USD"):
                net_liq = float(v.value)
            elif v.tag == "RealizedPnL" and v.currency in ("EUR", "BASE", "USD"):
                realized = float(v.value)
            elif v.tag == "UnrealizedPnL" and v.currency in ("EUR", "BASE", "USD"):
                unrealized = float(v.value)

        daily_pnl = realized + unrealized

        # Count open positions and today's trades
        from src.core.models import Position, PositionStatus, TradeLog
        open_count = 0
        trades_today = 0
        with get_db() as db:
            open_count = db.query(Position).filter(
                Position.status == PositionStatus.OPEN
            ).count()
            today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            trades_today = db.query(TradeLog).filter(
                TradeLog.timestamp >= today_start
            ).count() if hasattr(TradeLog, 'timestamp') else 0

        # Calculate annualized return (simple: daily P&L / net_liq * 252)
        annual_return = None
        if net_liq > 0 and daily_pnl != 0:
            # This is a rough estimate — proper tracking needs inception date
            daily_return_pct = daily_pnl / net_liq * 100
            annual_return = daily_return_pct * 252  # rough annualization

        alerts.daily_summary(
            net_liq=net_liq,
            daily_pnl=daily_pnl,
            realized_pnl=realized,
            unrealized_pnl=unrealized,
            open_positions=open_count,
            trades_today=trades_today,
            annual_return_pct=annual_return,
        )

    except Exception as e:
        log.error("daily_summary_error", error=str(e))



def job_premarket_regime_check():
    """🌅 Pre-market regime check — runs at 9:00 AM ET before first scan.
    Classifies market conditions and sends an alert so you know what to expect.
    GREEN = sell premium normally, YELLOW = be selective, RED = sit out."""
    _ensure_event_loop()

    try:
        from src.core.alerts import get_alert_manager
        from src.strategy.universe import UniverseManager
        from src.strategy.risk import RiskManager

        alerts = get_alert_manager()
        universe = UniverseManager()
        risk = RiskManager(universe)

        # Refresh regime data
        regime = risk.get_regime(force_refresh=True)
        vix = regime.vix

        # Classify regime
        if vix is None:
            verdict = "UNKNOWN"
            detail = "VIX data unavailable — proceed with caution"
        elif vix > 30:
            verdict = "RED"
            detail = f"VIX {vix:.1f} — crisis level, sit out or go very wide OTM"
        elif vix > 20:
            verdict = "YELLOW"
            detail = f"VIX {vix:.1f} — elevated, sell conservatively with wider strikes"
        elif vix > 15:
            verdict = "GREEN"
            detail = f"VIX {vix:.1f} — normal, sell premium at standard delta range"
        else:
            verdict = "GREEN"
            detail = f"VIX {vix:.1f} — low vol, use tighter delta range (0.15-0.25)"

        # SPY MA assessment
        spy_status = "bullish" if regime.spy_bullish else ("bearish" if regime.spy_bullish is False else "unknown")
        eu_status = "bullish" if regime.eu_bullish else ("bearish" if regime.eu_bullish is False else "unknown")
        asia_status = "bullish" if regime.asia_bullish else ("bearish" if regime.asia_bullish is False else "unknown")

        spy_action = "Sell puts normally" if verdict == "GREEN" else ("Reduce size or skip" if verdict == "YELLOW" else "Sit in cash")
        message = (
            "🌅 Pre-Market Regime: " + verdict + "\n"
            + detail + "\n"
            + "SPY trend: " + spy_status + " | EU: " + eu_status + " | Asia: " + asia_status + "\n"
            + "Strategy: " + spy_action
        )

        log.info("premarket_regime", verdict=verdict, vix=vix,
                 spy=spy_status, eu=eu_status, asia=asia_status)
        alerts._send(message, priority="default", tags="regime,premarket")

    except Exception as e:
        log.error("premarket_regime_error", error=str(e))


def job_wheel_exit_check():
    """🎯  Pre-market wheel-exit check.

    For each uncovered wheel stock position, fetch a live quote and create a
    sell_stock suggestion if the mid-price >= assignment_strike + sell_fee.

    Runs at 15-min intervals 07:30-09:15 ET pre-market, plus a 09:35 ET RTH
    safety net. Only fires for wheel stocks without an open covered call.
    """
    _ensure_event_loop()

    try:
        universe = UniverseManager()
        risk = RiskManager(universe)
        wheel = WheelManager(risk, universe)
        fired = wheel.check_pre_market_exit()

        if fired:
            log.info("wheel_exit_check_completed", symbols=fired, count=len(fired))
        else:
            log.debug("wheel_exit_check_no_suggestions")

    except Exception as e:
        log.error("wheel_exit_check_error", error=str(e))


# Intraday stop window (ET): first check 09:35 (5 min after the open, past the opening print),
# last 15:35; the 15:45 daily-close check is a separate job and always runs.
_WHEEL_STOP_INTRADAY_START = (9, 35)
_WHEEL_STOP_INTRADAY_END = (15, 40)


def _wheel_stop_intraday_window(now_et) -> bool:
    """True when a clock time (ET) is inside the intraday stop window [09:35, 15:40)."""
    hm = (now_et.hour, now_et.minute)
    return _WHEEL_STOP_INTRADAY_START <= hm < _WHEEL_STOP_INTRADAY_END


def job_wheel_stop_check_intraday():
    """🛑  Assigned-lot stop, INTRADAY pass (Rain, 2026-11-20) — every 30 min 09:35–15:35 ET.

    Same routine as the 15:45 close check (buyback first, IBKR positions first, whole lot at
    bid). Added after VRT closed 6.6 pts past the 20% stop on 11-20 because the once-a-day check
    saw it once. Off via risk.wheel_stop_intraday_enabled. MarsWalk judges daily closes only, so
    this pass is parity-exempt (chip says so)."""
    from src.core.config import get_settings as _gs
    if not getattr(_gs().risk, "wheel_stop_intraday_enabled", False):
        return
    now_et = datetime.now(pytz.timezone("US/Eastern"))
    if not _wheel_stop_intraday_window(now_et):
        return
    _run_wheel_stop_check(label="intraday")


def job_wheel_stop_check():
    """🛑  Assigned-lot stop (Rain, 2026-11-04) — once a day at 15:45 ET.

    Sells a wheel stock lot outright when its live mid is wheel_stop_loss_pct (8%) or
    more below the assignment strike; an open covered call is bought back first and the
    shares leave only after that fill. Serialized through _scan_lock because it mutates
    lots and places orders, like job_check_assignments.
    """
    _run_wheel_stop_check(label="close")


def _run_wheel_stop_check(label: str = "close"):
    _ensure_event_loop()
    if _is_paused():
        return
    if not is_connected():
        return
    acquired = _scan_lock.acquire(timeout=60)
    if not acquired:
        log.warning("wheel_stop_skipped_scan_lock_timeout", pass_=label)
        return
    try:
        universe = UniverseManager()
        risk = RiskManager(universe)
        wheel = WheelManager(risk, universe)
        sold = wheel.check_stop_loss()
        if sold:
            log.info("wheel_stop_check_completed", symbols=sold, count=len(sold), pass_=label)
            try:
                alerts._send(f"🛑 Assigned-lot stop sold: {', '.join(sold)}",
                             priority="default", tags="wheel,stop")
            except Exception:
                pass
    except Exception as e:
        log.error("wheel_stop_check_error", error=str(e))
    finally:
        _scan_lock.release()


def job_exit_wrongness_score():
    """📏 Exit scorecard (Rain 2026-12-07: "integrate the wrongness estimation … as a rule/modus
    operandi"). Weekly: every lot sale on the options account is marked against the close 5/10/20
    trading days later; wrong = the lot would be worth more held. Written to data/exit_wrongness.json
    (dashboard reads it) and logged. Read-only on the DB; FMP closes only."""
    try:
        import json as _json
        import importlib.util as _ilu
        from pathlib import Path as _P
        spec = _ilu.spec_from_file_location("exit_wrongness_report", _P("scripts/exit_wrongness_report.py"))
        mod = _ilu.module_from_spec(spec); spec.loader.exec_module(mod)
        from src.core.config import get_settings as _gs
        summary = mod.compute(str(_gs().app.options_db_path), quiet=True)
        _P("data").mkdir(exist_ok=True)
        _P("data/exit_wrongness.json").write_text(_json.dumps(summary, indent=1))
        log.info("exit_wrongness_scored", **{k: v for k, v in summary.items() if k != "by_rule"},
                 by_rule=summary.get("by_rule"))
    except Exception as e:
        log.error("exit_wrongness_score_error", error=str(e))


def job_index_put_scan():
    """📐 Phase 2 — index put sleeve scan (XSP, cash-settled). Off / dry-run until enabled."""
    _ensure_event_loop()
    from src.core.config import get_settings as _gs
    if not _gs().index_puts.enabled:
        return
    if _is_paused() or not is_connected():
        return
    acquired = _scan_lock.acquire(timeout=600)
    if not acquired:
        log.warning("index_put_scan_skipped_scan_lock_timeout")
        return
    try:
        from src.strategy.index_puts import IndexPutSeller
        universe = UniverseManager()
        risk = RiskManager(universe)
        IndexPutSeller(risk).scan()
    except Exception as e:
        log.error("index_put_scan_error", error=str(e))
    finally:
        _scan_lock.release()
    # Rain 2026-12-17: the shared XSP feed publishes right after the scan, from the same chain the
    # scan used (cached per day) and fresh quotes — sequential, so it never contends with the scan.
    try:
        job_xsp_feed(after_scan=True)
    except Exception as e:
        log.debug("xsp_feed_after_scan_error", error=str(e))


def job_xsp_gth_quote_log(time_et: str):
    """Read-only GTH quote log for the XSP sleeve (Rain 2026-12-08 "start the GTH log"): quotes, no orders.
    Takes no scan lock — the market-data helpers hold the IB lock per call."""
    _ensure_event_loop()
    from src.core.config import get_settings as _gs
    cfg = _gs().index_puts
    if not getattr(cfg, "gth_log_enabled", False):
        return
    if _is_paused() or not is_connected():
        log.info("xsp_gth_log_skipped", time_et=time_et, reason="paused or not connected")
        return
    try:
        from src.strategy.xsp_gth_log import label_for, snapshot
        snapshot(label_for(time_et), cfg)
    except Exception as e:
        log.warning("xsp_gth_log_error", time_et=time_et, error=str(e))


def job_shadow_selector_scan():
    """Shadow selector (Rain 2026-11-25): what the SIMULATOR's price-only rule would sell now — paper only."""
    _ensure_event_loop()
    from src.core.config import get_settings as _gs
    if not _gs().shadow_selector.enabled:
        return
    if _is_paused() or not is_connected():
        return
    acquired = _scan_lock.acquire(timeout=600)
    if not acquired:
        log.warning("shadow_scan_skipped_scan_lock_timeout")
        return
    try:
        from src.strategy.shadow_selector import ShadowSelector
        universe = UniverseManager()
        risk = RiskManager(universe)
        ShadowSelector(universe, risk).scan()
    except Exception as e:
        log.error("shadow_scan_error", error=str(e))
    finally:
        _scan_lock.release()


def job_shadow_selector_settle():
    """Book yesterday's shadow expiries at the FMP close (no IBKR)."""
    from src.core.config import get_settings as _gs
    if not _gs().shadow_selector.enabled:
        return
    try:
        from src.strategy.shadow_selector import ShadowSelector
        ShadowSelector(None, None).settle()
    except Exception as e:
        log.error("shadow_settle_error", error=str(e))


def job_shadow_universe_refresh(force: bool = False):
    """Monthly (and on a stale store): refresh index membership + ~400 days of bars for the
    current S&P 500 ∪ Nasdaq-100 members, the shadow selector's universe. FMP only, a few minutes."""
    from src.core.config import get_settings as _gs
    cfg = _gs().shadow_selector
    if not cfg.enabled:
        return
    try:
        from src.marswalk import pit_universe as pit
        latest = pit.latest_bar_date()
        if not force and latest and (datetime.utcnow().date() - datetime.strptime(latest, "%Y-%m-%d").date()).days < cfg.stale_after_days:
            log.info("shadow_universe_fresh", latest_bar=latest)
            return
        res = pit.refresh_recent(days=cfg.refresh_days)
        log.info("shadow_universe_refreshed", **{k: (v if k != "empty" else len(v)) for k, v in res.items()})
    except Exception as e:
        log.error("shadow_universe_refresh_error", error=str(e))


_xsp_feed_singleton = None
_xsp_feed_dir_warned = False


def _xsp_feed_quiet(now_et, scan_times: list, quiet_min: int) -> bool:
    """True inside [scan time, scan time + quiet_min) ET for any XSP scan time — the per-minute feed
    stays out of the scan's way; the scan job publishes a snapshot itself when it is done."""
    for t in scan_times or []:
        try:
            hh, mm = [int(x) for x in str(t).split(":")]
        except ValueError:
            continue
        start = now_et.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if start <= now_et < start + timedelta(minutes=int(quiet_min)):
            return True
    return False


def job_xsp_feed(after_scan: bool = False):
    """XSP quote feed for the second trader on this machine (Rain 2026-12-17): once a minute in US
    index hours, publish the index level + put bid/ask band to world-readable files, replaced whole.
    Read-only market data — runs even when trading is paused; skipped when disconnected, outside
    the session, in the quiet minutes after an XSP scan time (unless called BY the scan, after_scan),
    or when the share directory cannot be written (logged once). Inside, every IBKR step first probes
    the connection lock and yields the minute rather than queue behind another job."""
    global _xsp_feed_singleton, _xsp_feed_dir_warned
    _ensure_event_loop()
    from src.core.config import get_settings as _gs
    s = _gs()
    cfg = getattr(s, "xsp_feed", None)
    if cfg is None or not cfg.enabled or not is_connected():
        return
    from src.strategy.index_puts import us_index_session_now
    open_, _why = us_index_session_now()
    if not open_:
        return
    if not after_scan:
        now_et = datetime.now(pytz.timezone("US/Eastern"))
        if _xsp_feed_quiet(now_et, getattr(getattr(s, "index_puts", None), "scan_times_et", None) or [],
                           int(getattr(cfg, "quiet_after_scan_min", 3) or 0)):
            return
    from pathlib import Path
    d = Path(cfg.dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        if not os.access(d, os.W_OK):
            raise PermissionError(str(d))
    except Exception as e:
        if not _xsp_feed_dir_warned:
            log.warning("xsp_feed_dir_unavailable", dir=str(d), error=str(e),
                        hint="sudo mkdir -p DIR && sudo chown <trader user> DIR && sudo chmod 755 DIR")
            _xsp_feed_dir_warned = True
        return
    _xsp_feed_dir_warned = False
    try:
        from src.strategy.xsp_feed import XspQuoteFeed
        if _xsp_feed_singleton is None:
            _xsp_feed_singleton = XspQuoteFeed(cfg)
        _xsp_feed_singleton.refresh()
    except Exception as e:
        log.error("xsp_feed_error", error=str(e))


def job_index_put_manage():
    """📐 Phase 2 — index put sleeve: stop (ask ≥ 3× credit) + cash settlement of expiries."""
    _ensure_event_loop()
    from src.core.config import get_settings as _gs
    if not _gs().index_puts.enabled:
        return
    if _is_paused() or not is_connected():
        return
    try:
        from src.strategy.index_puts import IndexPutSeller
        acted = IndexPutSeller(None).manage()
        if acted:
            log.info("index_put_manage_acted", acted=acted)
    except Exception as e:
        log.error("index_put_manage_error", error=str(e))


def job_heartbeat():
    """💚 Daily heartbeat — proof of life sent every morning.
    If you stop receiving this, something is wrong."""
    _ensure_event_loop()

    try:
        from src.core.alerts import get_alert_manager
        from src.broker.connection import get_ib
        import time

        alerts = get_alert_manager()
        connected = is_connected()

        net_liq = 0.0
        margin_pct = 0.0
        open_positions = 0

        if connected:
            try:
                ib = get_ib()
                values = _own_values(ib.accountValues())
                for v in values:
                    if v.tag == "NetLiquidation" and v.currency in ("EUR", "BASE", "USD"):
                        net_liq = float(v.value)
                    elif v.tag == "FullMaintMarginReq" and v.currency in ("EUR", "BASE", "USD"):
                        margin = float(v.value)
                        if net_liq > 0:
                            margin_pct = margin / net_liq * 100
            except Exception:
                pass

            from src.core.models import Position, PositionStatus
            with get_db() as db:
                open_positions = db.query(Position).filter(
                    Position.status == PositionStatus.OPEN
                ).count()

        uptime_hours = (time.time() - _app_start_time) / 3600
        scan_ago_sec = time.time() - _last_successful_scan
        if scan_ago_sec < 3600:
            last_scan = f"{int(scan_ago_sec / 60)}m ago"
        else:
            last_scan = f"{scan_ago_sec / 3600:.1f}h ago"

        alerts.heartbeat_alert(
            net_liq=net_liq,
            margin_pct=margin_pct,
            open_positions=open_positions,
            uptime_hours=uptime_hours,
            last_scan_ago=last_scan,
            connection_ok=connected,
        )

    except Exception as e:
        log.error("heartbeat_error", error=str(e))


def job_margin_monitor():
    """Check margin and NLV every health check cycle.
    Alert on high margin (>85%) or large drawdown (>5% single day)."""
    _ensure_event_loop()
    if not is_connected():
        return

    try:
        from src.broker.connection import get_ib
        from src.core.alerts import get_alert_manager
        from src.core.models import AccountSnapshot

        ib = get_ib()
        alerts = get_alert_manager()
        values = _own_values(ib.accountValues())

        net_liq = 0.0
        margin = 0.0
        for v in values:
            if v.tag == "NetLiquidation" and v.currency in ("EUR", "BASE", "USD"):
                net_liq = float(v.value)
            elif v.tag == "FullMaintMarginReq" and v.currency in ("EUR", "BASE", "USD"):
                margin = float(v.value)

        if net_liq <= 0:
            return

        margin_pct = margin / net_liq * 100

        # Margin warning at 85%
        if margin_pct > 85:
            # Only alert once per hour (use a simple timestamp tracker)
            last_margin_alert = getattr(job_margin_monitor, '_last_alert', 0)
            import time
            if time.time() - last_margin_alert > 3600:
                alerts.margin_warning_alert(margin_pct, net_liq)
                job_margin_monitor._last_alert = time.time()

        # Drawdown check: compare current NLV to yesterday's snapshot
        with get_db() as db:
            from datetime import date as _date, timedelta
            yesterday = (_date.today() - timedelta(days=1)).isoformat()
            snap = db.query(AccountSnapshot).filter(
                AccountSnapshot.date == yesterday
            ).first()
            if snap and snap.net_liquidation and snap.net_liquidation > 0:
                drop_pct = (snap.net_liquidation - net_liq) / snap.net_liquidation * 100
                if drop_pct > 5:
                    last_dd_alert = getattr(job_margin_monitor, '_last_dd_alert', 0)
                    import time
                    if time.time() - last_dd_alert > 3600:
                        alerts.drawdown_alert(drop_pct, net_liq, snap.net_liquidation)
                        job_margin_monitor._last_dd_alert = time.time()

    except Exception as e:
        log.error("margin_monitor_error", error=str(e))


def job_fx_treasury():
    """Daily FX treasury on the EUR-base options account: close any USD margin debit
    (self-sizing EUR→USD, one-directional) and park idle cash per currency (EUR→XEON,
    USD→XFFE). No-op unless risk.fx_treasury_enabled; places no orders while dry_run.
    See src/strategy/fx_treasury.py."""
    _ensure_event_loop()
    if not is_connected():
        return
    try:
        from src.strategy.fx_treasury import manage_fx_treasury
        if manage_fx_treasury() == "deferred":
            _rearm_fx_treasury_retry()
    except Exception as e:
        log.error("fx_treasury_job_error", error=str(e))


def _rearm_fx_treasury_retry():
    """Schedule a one-off debit-close retry at the next moment the park ETF can trade.

    The 14:00 UTC cron is the ONLY scheduled slot inside the ETF window (08:00-16:30 UTC), and the
    restart nudge lands wherever the process restarted (e.g. 20:14 UTC — outside it). Without this,
    a deferral left the USD margin loan (-$36.5k, ~17% NLV) accruing negative carry for a FULL DAY.
    Self-limiting: once the debit actually closes, plan_debit_close stops acting, no deferral is
    returned, and nothing re-arms. Fixed job id + replace_existing so retries never pile up."""
    try:
        from apscheduler.triggers.date import DateTrigger

        from src.strategy.fx_treasury import next_etf_retry_time
        sched = get_scheduler()
        if sched is None:
            return
        when = next_etf_retry_time()
        sched.add_job(
            job_fx_treasury,
            DateTrigger(run_date=when),
            id="fx_treasury_retry",
            name="FX Treasury (deferred retry)",
            max_instances=1,
            replace_existing=True,
        )
        log.info("fx_treasury_retry_armed", run_at=str(when))
    except Exception as e:
        log.warning("fx_treasury_retry_arm_failed", error=str(e))


def job_db_cleanup():
    """Weekly database cleanup — purge old suggestions, vacuum SQLite."""
    try:
        from src.core.suggestions import TradeSuggestion

        cutoff = datetime.utcnow() - timedelta(days=7)
        with get_db() as db:
            # Delete expired/rejected suggestions older than 7 days
            old_suggestions = db.query(TradeSuggestion).filter(
                TradeSuggestion.status.in_(["expired", "rejected"]),
                TradeSuggestion.created_at < cutoff,
            ).all()
            count = len(old_suggestions)
            for s in old_suggestions:
                db.delete(s)

        if count > 0:
            log.info("db_cleanup_suggestions", deleted=count)

        # Vacuum SQLite to reclaim space
        import sqlite3
        from src.core.config import get_settings
        db_path = get_settings().app.db_path
        conn = sqlite3.connect(db_path)
        conn.execute("VACUUM")
        conn.close()
        log.info("db_cleanup_vacuum_complete")

    except Exception as e:
        log.error("db_cleanup_error", error=str(e))


def job_record_accruals():
    """Record daily interest accrual snapshots for all active Bruno loans."""
    from datetime import date
    from src.borrower.models import get_session_factory
    from src.borrower.accrual import record_all_snapshots
    try:
        session = get_session_factory()()
        try:
            result = record_all_snapshots(session, date.today())
            session.commit()
            log.info(
                "bruno_accruals_recorded",
                created=result["created"],
                skipped=result["skipped"],
                loans_processed=len(result["loan_ids_processed"]),
            )
        finally:
            session.close()
    except Exception as e:
        log.error("bruno_accruals_error", error=str(e))


def job_write_backup_ledger():
    """Write the weekly offline backup ledger (docs/governance.md §2.2)."""
    try:
        from src.borrower.backup_ledger import write_ledger
        path = write_ledger()
        log.info("bruno_backup_ledger_written", path=str(path))
    except Exception as e:
        log.error("bruno_backup_ledger_error", error=str(e))


def job_loan_gate_proposals():
    """Daily 06:30 UTC: compute loan-gate report; for each active loan whose
    rate exceeds the binding trailing return, insert a PENDING
    LoanRepaymentProposal row if one doesn't already exist. Idempotent on
    (loan_id, status=PENDING). See src/borrower/loan_gates.py."""
    from datetime import date
    try:
        from src.borrower.loan_gates import compute_loan_gates
        from src.borrower.models import (
            LoanRepaymentProposal, ProposalStatus, get_session_factory,
        )
        report = compute_loan_gates()
        if report.new_loan_status != "BLOCK" or not report.repay_recommendations:
            log.info(
                "bruno_loan_gate_no_proposals",
                status=report.new_loan_status,
                recs=len(report.repay_recommendations),
            )
            return
        session = get_session_factory()()
        created = 0
        skipped = 0
        try:
            for rec in report.repay_recommendations:
                # Idempotency: skip if a non-terminal proposal already exists for
                # this loan. PENDING = awaiting admin, APPROVED = movement form
                # opened, EXECUTED/REJECTED = terminal so re-recommendation is OK.
                existing = (
                    session.query(LoanRepaymentProposal)
                    .filter(
                        LoanRepaymentProposal.loan_id == rec.loan_id,
                        LoanRepaymentProposal.status.in_([
                            ProposalStatus.PENDING, ProposalStatus.APPROVED,
                        ]),
                    )
                    .first()
                )
                if existing is not None:
                    skipped += 1
                    continue
                proposal = LoanRepaymentProposal(
                    loan_id=rec.loan_id,
                    proposed_amount=rec.outstanding,
                    proposed_currency=rec.currency,
                    proposed_date=date.today(),
                    reason=rec.reason,
                    status=ProposalStatus.PENDING,
                )
                session.add(proposal)
                created += 1
            session.commit()
            log.info(
                "bruno_loan_gate_proposals_run",
                created=created, skipped_existing=skipped,
                total_recs=len(report.repay_recommendations),
            )
        finally:
            session.close()
        # Outbound email alert is integration-gated — DB writes always run.
        from src.core.config import get_settings
        if get_settings().app.bruno_run_integrations and created > 0:
            log.info("bruno_loan_gate_email_would_send", count=created)
            # SMTP plumbing intentionally not invoked here — Bruno's outbound
            # email path is still in dev (CLAUDE.md "What's next" #3). When SMTP
            # is wired up, send a digest to PRINCIPALS naming the affected loans.
    except Exception as e:
        log.error("bruno_loan_gate_error", error=str(e))


def job_merit_pull_quarter():
    """Pull the just-ended quarter's Merit closing balances. No-op when
    `bruno_run_integrations` is off; on Rasmus's production clone this runs
    every 1st of Feb/May/Aug/Nov (30 days after quarter-end) to give the
    bookkeeper time to post the quarter."""
    try:
        from datetime import date as _date
        from src.borrower.merit_api import pull_quarter
        today = _date.today()
        cq = ((today.month - 1) // 3) + 1
        if cq == 1:
            year, quarter = today.year - 1, 4
        else:
            year, quarter = today.year, cq - 1
        result = pull_quarter(year, quarter)
        log.info("bruno_merit_pulled", year=year, quarter=quarter, **result)
    except Exception as e:
        log.error("bruno_merit_pull_error", error=str(e))


def job_deadman_check():
    """Daily dead-man state check (docs/governance.md §3.2). No-op when the
    switch is disabled (default on dev codebase). When warning or frozen,
    logs at the appropriate level so external monitoring can pick it up."""
    try:
        from src.borrower.deadman import compute_state, executor_contact
        s = compute_state()
        if not s.enabled:
            return
        if s.state == "frozen":
            log.error(
                "bruno_deadman_frozen",
                days_since_last_login=s.days_since_last_login,
                last_login_email=s.last_login_email,
                executor=executor_contact(),
            )
        elif s.state == "warning":
            log.warning(
                "bruno_deadman_warning",
                days_since_last_login=s.days_since_last_login,
                last_login_email=s.last_login_email,
                warning_threshold=s.warning_threshold_days,
                freeze_threshold=s.freeze_threshold_days,
            )
        else:
            log.info("bruno_deadman_ok", days_since_last_login=s.days_since_last_login)
    except Exception as e:
        log.error("bruno_deadman_error", error=str(e))


def job_generate_quarterly_statements():
    """Generate quarterly lender statement PDFs for the just-ended quarter.
    Idempotent: re-generating the same period overwrites existing PDFs."""
    try:
        from datetime import date
        from src.borrower.statements import generate_quarter_for_all_lenders
        today = date.today()
        # The just-ended quarter is the one before the current one
        current_q = ((today.month - 1) // 3) + 1
        if current_q == 1:
            year, quarter = today.year - 1, 4
        else:
            year, quarter = today.year, current_q - 1
        result = generate_quarter_for_all_lenders(year, quarter)
        log.info("bruno_statements_generated", year=year, quarter=quarter, **result)
    except Exception as e:
        log.error("bruno_statements_error", error=str(e))


def create_scheduler() -> BackgroundScheduler:
    """
    Create and configure the multi-market job scheduler.
    Each market gets scan jobs that run every 30 min during its trading hours.
    """
    global _scheduler
    cfg = get_settings().schedule

    # Use UTC internally — each job specifies its own timezone.
    #
    # Worker pool: 32, not APScheduler's default 10. The options and portfolio sides have
    # separate IBKR locks (src/broker/conn_guard.py) so that a long portfolio job — the monthly
    # screener holds the portfolio lock 30-75 min — cannot make option jobs wait. But every
    # portfolio job that fires meanwhile parks a worker thread on that lock (~17 such jobs), and
    # with only 10 workers those parked threads alone would use up the pool and starve the
    # option jobs anyway. A parked thread costs nothing; max_instances=1 per job bounds the total.
    from apscheduler.executors.pool import ThreadPoolExecutor as _SchedThreadPool
    scheduler = BackgroundScheduler(
        timezone=pytz.UTC,
        executors={"default": _SchedThreadPool(max_workers=32)},
    )

    universe = UniverseManager()

    # ── Per-market scan jobs ────────────────────────────────
    enabled_markets = cfg.enabled_markets  # empty list = all markets
    for exchange in universe.markets:
        # Skip markets not in enabled list (if list is set)
        if enabled_markets and exchange not in enabled_markets:
            log.info("market_scan_skipped", exchange=exchange, reason="not in enabled_markets")
            continue

        session = universe.get_market_session(exchange)
        if not session:
            log.warning("unknown_market_session", exchange=exchange)
            continue

        tz_name, open_h, open_m, close_h, close_m = session
        tz = pytz.timezone(tz_name)
        stock_count = len(universe.symbols_for_market(exchange))

        # CronTrigger that fires every 30 min during market hours
        # hour range: open_h to close_h-1 (last scan starts before close)
        # Stagger minutes per market to avoid race condition on global _ib swap
        market_minutes = {
            "SMART": "0,30",
            "SMART_EU": "10,40",
            "SMART_ASIA": "20,50",
        }
        scan_minute = market_minutes.get(exchange, "0,30")
        scan_hour = f"{open_h}-{close_h - 1}" if close_h > open_h else f"{open_h}"

        scheduler.add_job(
            partial(job_scan_market, exchange),
            CronTrigger(
                hour=scan_hour,
                minute=scan_minute,
                day_of_week="mon-fri",
                timezone=tz,
            ),
            id=f"scan_{exchange}",
            name=f"Scan {exchange} ({stock_count} stocks)",
            max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
            replace_existing=True,
        )

        # If market is currently open, also fire an immediate scan
        from datetime import datetime as _dt, timedelta as _td
        now_local = _dt.now(tz)
        if (now_local.weekday() < 5
                and open_h <= now_local.hour < close_h):
            # Stagger startup scans so they don't all fire at once
            if not hasattr(create_scheduler, '_startup_delay'):
                create_scheduler._startup_delay = 45
            else:
                create_scheduler._startup_delay += 60

            scheduler.add_job(
                partial(job_scan_market, exchange),
                'date',
                run_date=_dt.now(pytz.UTC) + _td(seconds=create_scheduler._startup_delay),
                id=f"scan_{exchange}_startup",
                name=f"Startup Scan {exchange}",
                max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
            )

        log.info(
            "market_scan_scheduled",
            exchange=exchange,
            timezone=tz_name,
            hours=f"{open_h:02d}:{open_m:02d}–{close_h:02d}:{close_m:02d}",
            stocks=stock_count,
        )


        # Expire suggestions at market close
        scheduler.add_job(
            partial(job_expire_market_suggestions, exchange),
            CronTrigger(
                hour=close_h,
                minute=0,
                day_of_week="mon-fri",
                timezone=tz,
            ),
            id=f"expire_{exchange}",
            name=f"Expire {exchange} suggestions",
            max_instances=1,
        )

    # ── Assignment checks ──
    us_tz = pytz.timezone("US/Eastern")
    eu_tz = pytz.timezone("Europe/Berlin")
    asia_tz = pytz.timezone("Asia/Tokyo")
    utc_tz = pytz.timezone("UTC")

    # US market hours — every 30 min 08:00-16:00 ET
    scheduler.add_job(
        job_check_assignments,
        CronTrigger(hour="8-15", minute="0,30", day_of_week="mon-fri", timezone=us_tz),
        id="check_assignments",
        name="Check Assignments US",
        max_instances=1,
    )

    # EU market hours — every 30 min 08:00-22:00 Berlin
    scheduler.add_job(
        job_check_assignments,
        CronTrigger(hour="8-21", minute="10,40", day_of_week="mon-fri", timezone=eu_tz),
        id="check_assignments_eu",
        name="Check Assignments EU",
        max_instances=1,
    )

    # ASIA market hours — every 30 min 09:00-16:00 Tokyo
    scheduler.add_job(
        job_check_assignments,
        CronTrigger(hour="9-15", minute="20,50", day_of_week="mon-fri", timezone=asia_tz),
        id="check_assignments_asia",
        name="Check Assignments ASIA",
        max_instances=1,
    )

    # `timedelta` is shadowed as a function-local further down, so alias it
    # locally to avoid an UnboundLocalError (same reason the FX job below does).
    from datetime import timedelta as _timedelta
    # Overnight settlement — 03:00 UTC daily (catches all overnight expiries).
    # Also runs ~200s after every restart (mirrors the FX Treasury startup nudge
    # below): without it, an assignment whose trades synced AFTER the last 03:00
    # run stays an OPEN put with no stock lot until the next cron — which on a
    # weekend is 03:00 the following day. Trades mirror IBKR executions instantly,
    # but the put→stock flip only happens here, so holdings would otherwise lag
    # trades by up to a day. The startup run reconciles within ~3 min of restart.
    scheduler.add_job(
        job_check_assignments,
        CronTrigger(hour="3", minute="0", timezone=utc_tz),
        id="check_assignments_overnight",
        name="Check Assignments Overnight",
        max_instances=1,
        next_run_time=datetime.now(pytz.UTC) + _timedelta(seconds=200),
    )

    # ── PRIVATE intraday CC-timing instrumentation (default OFF) ──────────────
    # Read-only: snapshots the would-be covered call at three US-session
    # checkpoints to study whether writing later in the day beats the open in a
    # V-recovery. Adds NOTHING to the running scheduler unless CC_TIMING_LOGGER=1
    # is set in the environment, so live trading is unaffected by default. Not
    # surfaced on the dashboard. See src/analysis/cc_timing_logger.py.
    import os as _os
    if _os.environ.get("CC_TIMING_LOGGER") == "1":
        from src.analysis.cc_timing_logger import job_log_cc_timing
        for _hh, _mm, _lbl in ((10, 0, "10:00ET"), (11, 30, "11:30ET"), (14, 0, "14:00ET")):
            scheduler.add_job(
                partial(job_log_cc_timing, _lbl),
                CronTrigger(hour=_hh, minute=_mm, day_of_week="mon-fri", timezone=us_tz),
                id=f"cc_timing_{_lbl}",
                name=f"CC timing snapshot {_lbl}",
                max_instances=1,
            )
        log.info("cc_timing_logger_enabled", checkpoints=["10:00ET", "11:30ET", "14:00ET"])

    # FX treasury — once daily at 14:00 UTC (London/NY overlap: tightest EUR.USD spreads,
    # overnight assignment debits already settled, and Xetra+LSE open for the park ETFs).
    # Double-gated in the job/module: no-op unless fx_treasury_enabled, no orders while dry_run.
    from datetime import timedelta as _timedelta
    scheduler.add_job(
        job_fx_treasury,
        CronTrigger(hour="14", minute="0", day_of_week="mon-fri", timezone=utc_tz),
        id="fx_treasury",
        name="FX Treasury (USD debit-close + cash parking)",
        max_instances=1,
        # Run ~180s after every restart too (mirrors the Portfolio Buy Scan's startup nudge), so idle
        # cash parks promptly instead of waiting for the daily 14:00 slot. The debit-close runs 24/5;
        # the parking legs self-guard on ETF market hours (see manage_fx_treasury). (`timedelta` is
        # shadowed as a function-local further down, so alias it locally to avoid an UnboundLocalError.)
        next_run_time=datetime.now(pytz.UTC) + _timedelta(seconds=180),
    )

    # Japan/Australia close ~06:00 UTC
    scheduler.add_job(
        partial(job_check_assignments_if_expiring, ["JPY", "AUD"]),
        CronTrigger(hour="6", minute="15", day_of_week="mon-fri", timezone=utc_tz),
        id="check_assignments_apac",
        name="Check Assignments APAC",
        max_instances=1,
    )

    # Europe (Eurex: EUR, CHF, NOK) close ~13:00 UTC
    scheduler.add_job(
        partial(job_check_assignments_if_expiring, ["EUR", "CHF", "NOK"]),
        CronTrigger(hour="13", minute="15", day_of_week="mon-fri", timezone=utc_tz),
        id="check_assignments_europe",
        name="Check Assignments Europe",
        max_instances=1,
    )

    # UK (LSE: GBP) close ~15:30 UTC
    scheduler.add_job(
        partial(job_check_assignments_if_expiring, ["GBP"]),
        CronTrigger(hour="15", minute="45", day_of_week="mon-fri", timezone=utc_tz),
        id="check_assignments_uk",
        name="Check Assignments UK",
        max_instances=1,
    )

    # ── Profit check — every 5 min ──
    scheduler.add_job(
        job_check_profit,
        IntervalTrigger(minutes=cfg.position_check_minutes),
        id="check_profit",
        name="Check Profit Targets",
        max_instances=1,
    )

    # ── Queued suggestion executor — every 30s (manual approve pickup) ──
    scheduler.add_job(
        job_execute_queued,
        IntervalTrigger(seconds=30),
        id="execute_queued",
        name="Execute Queued Suggestions",
        max_instances=1,
    )

    # ── Portfolio buy executor — every 30s, one order/cycle (approve -> real order) ──
    scheduler.add_job(
        job_execute_portfolio_buys,
        IntervalTrigger(seconds=30),
        id="execute_portfolio_buys",
        name="Execute Portfolio Buys",
        max_instances=1,
    )

    # ── Health check — every 5 min (reduced to avoid pacing violations) ──
    scheduler.add_job(
        job_health_check,
        IntervalTrigger(minutes=5),
        id="health_check",
        name="IBKR Health Check",
        max_instances=1,
    )

    # ── IBKR Trade Sync — every 15 min, pulls real executions ──
    scheduler.add_job(
        _job_trade_sync,
        IntervalTrigger(minutes=15),
        id="trade_sync",
        name="IBKR Trade Sync",
        max_instances=1,
    )

    # ── Hedge check — once daily at 10:30 AM ET ──
    scheduler.add_job(
        job_check_hedge,
        CronTrigger(hour=10, minute=30, day_of_week="mon-fri", timezone=us_tz),
        id="check_hedge",
        name="Check/Roll SPY Hedge",
        max_instances=1,
    )

    # ── Daily summary alert — 16:15 ET (after US close) ──
    scheduler.add_job(
        job_daily_summary,
        CronTrigger(hour=16, minute=15, day_of_week="mon-fri", timezone=us_tz),
        id="daily_summary",
        name="Daily Summary Alert",
        max_instances=1,
    )

    # ── Daily heartbeat — 8:00 AM ET every day (including weekends) ──
    scheduler.add_job(
        job_heartbeat,
        CronTrigger(hour=8, minute=0, timezone=us_tz),
        id="heartbeat",
        name="Daily Heartbeat",
        max_instances=1,
    )

    # ── Pre-market regime check — 9:00 AM ET weekdays ──
    scheduler.add_job(
        job_premarket_regime_check,
        CronTrigger(hour=9, minute=0, day_of_week="mon-fri", timezone=us_tz),
        id="premarket_regime",
        name="Pre-Market Regime Check",
        max_instances=1,
    )

    # ── Wheel-exit check — pre-market 07:30/45 ET ──
    scheduler.add_job(
        job_wheel_exit_check,
        CronTrigger(hour=7, minute="30,45", day_of_week="mon-fri", timezone=us_tz),
        id="wheel_exit_check_premarket_early",
        name="Wheel Exit Check (Pre-market early)",
        max_instances=1,
    )

    # ── Wheel-exit check — pre-market 08:00-08:45 ET ──
    scheduler.add_job(
        job_wheel_exit_check,
        CronTrigger(hour=8, minute="0,15,30,45", day_of_week="mon-fri", timezone=us_tz),
        id="wheel_exit_check_premarket_mid",
        name="Wheel Exit Check (Pre-market mid)",
        max_instances=1,
    )

    # ── Wheel-exit check — pre-market 09:00/15 ET ──
    scheduler.add_job(
        job_wheel_exit_check,
        CronTrigger(hour=9, minute="0,15", day_of_week="mon-fri", timezone=us_tz),
        id="wheel_exit_check_premarket_late",
        name="Wheel Exit Check (Pre-market late)",
        max_instances=1,
    )

    # ── Wheel-exit check — 09:35 ET RTH safety net ──
    scheduler.add_job(
        job_wheel_exit_check,
        CronTrigger(hour=9, minute=35, day_of_week="mon-fri", timezone=us_tz),
        id="wheel_exit_check_rth",
        name="Wheel Exit Check (RTH safety net)",
        max_instances=1,
    )

    # ── Assigned-lot stop — 15:45 ET daily (daily-close basis) ──
    scheduler.add_job(
        job_wheel_stop_check,
        CronTrigger(hour=15, minute=45, day_of_week="mon-fri", timezone=us_tz),
        id="wheel_stop_check",
        name="Wheel Stop Check (assigned-lot −8% stop)",
        max_instances=1,
    )
    # ── Assigned-lot stop — intraday pass every 30 min 09:35–15:35 ET (Rain 2026-11-20) ──
    scheduler.add_job(
        job_wheel_stop_check_intraday,
        CronTrigger(hour="9-15", minute="5,35", day_of_week="mon-fri", timezone=us_tz),
        id="wheel_stop_check_intraday",
        name="Wheel Stop Check (intraday, every 30 min RTH)",
        max_instances=1,
    )

    # ── Exit scorecard — Saturday 12:00 UTC + once ~2 min after start (Rain 2026-12-07) ──
    scheduler.add_job(
        job_exit_wrongness_score,
        CronTrigger(day_of_week="sat", hour=12, minute=0, timezone="UTC"),
        id="exit_wrongness_score",
        name="Exit scorecard (lot sales vs +5/+10/+20 td)",
        max_instances=1,
    )
    # local alias: create_scheduler() re-imports `timedelta` further down (the catch-up block), which
    # makes the bare name a function-local and raised UnboundLocalError here on 2026-12-08 00:00 —
    # three watchdog relaunches crashed at this line before the alias was added.
    from datetime import timedelta as _td_boot
    scheduler.add_job(job_exit_wrongness_score, "date",
                      run_date=datetime.utcnow() + _td_boot(minutes=2),
                      id="exit_wrongness_score_boot", name="Exit scorecard (boot)")

    # ── Phase 2: index put sleeve — scans at the configured ET times, manage every 5 min RTH ──
    try:
        from src.core.config import get_settings as _gs_idx
        for _t in (_gs_idx().index_puts.scan_times_et or []):
            _hh, _mm = [int(x) for x in _t.split(":")]
            scheduler.add_job(
                job_index_put_scan,
                CronTrigger(hour=_hh, minute=_mm, day_of_week="mon-fri", timezone=us_tz),
                id=f"index_put_scan_{_hh:02d}{_mm:02d}",
                name=f"Index Put Scan {_t} ET (XSP sleeve)",
                max_instances=1,
            )
        scheduler.add_job(
            job_index_put_manage,
            CronTrigger(hour="9-16", minute="*/5", day_of_week="mon-fri", timezone=us_tz),
            id="index_put_manage",
            name="Index Put Manage (stop + settlement)",
            max_instances=1,
        )
        # XSP quote feed for the second trader on this machine (Rain 2026-12-17): every interval,
        # the job itself gates on the US index session and on the share directory.
        _feed_cfg = getattr(_gs_idx(), "xsp_feed", None)
        if _feed_cfg is not None and _feed_cfg.enabled:
            scheduler.add_job(
                job_xsp_feed,
                IntervalTrigger(seconds=max(20, int(_feed_cfg.interval_secs))),
                id="xsp_feed",
                name="XSP quote feed (shared file, read-only consumer)",
                max_instances=1, coalesce=True,
            )
        # Read-only GTH quote log (Rain 2026-12-08): 02:00 / 07:00 / 10:12 ET, Mon–Fri (Monday 02:00 ET
        # is the Sunday-night session). Registered whenever the sleeve is; the job itself checks the flag.
        for _t in (getattr(_gs_idx().index_puts, "gth_log_times_et", None) or []):
            _hh, _mm = [int(x) for x in _t.split(":")]
            scheduler.add_job(
                partial(job_xsp_gth_quote_log, _t),
                CronTrigger(hour=_hh, minute=_mm, day_of_week="mon-fri", timezone=us_tz),
                id=f"xsp_gth_log_{_hh:02d}{_mm:02d}",
                name=f"XSP GTH quote log {_t} ET (read-only)",
                max_instances=1,
            )
    except Exception as _e:
        log.warning("index_put_jobs_not_registered", error=str(_e))

    # ── Shadow selector (Rain 2026-11-25): the simulator's pick, on paper, beside the live screener ──
    try:
        from src.core.config import get_settings as _gs_sh
        from apscheduler.triggers.date import DateTrigger as _ShDateTrigger
        _sh = _gs_sh().shadow_selector
        for _t in (_sh.scan_times_et or []):
            _hh, _mm = [int(x) for x in _t.split(":")]
            scheduler.add_job(
                job_shadow_selector_scan,
                CronTrigger(hour=_hh, minute=_mm, day_of_week="mon-fri", timezone=us_tz),
                id=f"shadow_selector_scan_{_hh:02d}{_mm:02d}",
                name=f"Shadow Selector Scan {_t} ET (paper)",
                max_instances=1,
            )
        _sh_h, _sh_m = [int(x) for x in _sh.settle_time_et.split(":")]
        scheduler.add_job(
            job_shadow_selector_settle,
            CronTrigger(hour=_sh_h, minute=_sh_m, day_of_week="mon-fri", timezone=us_tz),
            id="shadow_selector_settle", name="Shadow Selector Settle (FMP close)", max_instances=1,
        )
        scheduler.add_job(
            job_shadow_universe_refresh,
            CronTrigger(day="1", hour=3, minute=20, timezone=utc_tz),
            id="shadow_universe_refresh", name="Shadow Selector Universe Refresh (monthly, FMP)", max_instances=1,
        )
        # stale-store catch-up shortly after start (no-op when the store is fresh)
        scheduler.add_job(
            job_shadow_universe_refresh,
            _ShDateTrigger(run_date=datetime.now(pytz.UTC) + _timedelta(seconds=240)),
            id="shadow_universe_refresh_startup", name="Shadow Selector Universe Refresh (startup check)",
            max_instances=1,
        )
    except Exception as _e:
        log.warning("shadow_selector_jobs_not_registered", error=str(_e))

    # ── Margin & drawdown monitor — every 30 min during US hours ──
    scheduler.add_job(
        job_margin_monitor,
        CronTrigger(hour="9-16", minute="15,45", day_of_week="mon-fri", timezone=us_tz),
        id="margin_monitor",
        name="Margin & Drawdown Monitor",
        max_instances=1,
    )

    # ── Database cleanup — Sunday 3:00 AM ET ──
    scheduler.add_job(
        job_db_cleanup,
        CronTrigger(hour=3, minute=0, day_of_week="sun", timezone=us_tz),
        id="db_cleanup",
        name="Weekly DB Cleanup",
        max_instances=1,
    )

    # ── Portfolio jobs (long-term builder) — runs 24/7 ────────
    portfolio_cfg = get_settings().portfolio
    if portfolio_cfg.enabled:
        from datetime import datetime as dt, timedelta
        from src.portfolio.scheduler import (
            job_portfolio_scan, job_portfolio_update_prices,
            job_portfolio_update_metrics, job_portfolio_monthly_screen,
            job_portfolio_monthly_review, job_portfolio_sync_trades, job_portfolio_trailing_stop_monitor,
            job_portfolio_review_orders,
            job_portfolio_fx_treasury, job_portfolio_aftermarket_fill,
            job_portfolio_late_session_fill,
        )
        from src.portfolio.forecaster import job_portfolio_chronos_forecast

        # Buy scan — every N hours, 24/7
        # Stagger: prices first (60s), trade sync (90s), metrics (120s), scan later (180s)
        prices_first_run = dt.now(pytz.UTC) + timedelta(seconds=60)
        trade_sync_first_run = dt.now(pytz.UTC) + timedelta(seconds=90)
        metrics_first_run = dt.now(pytz.UTC) + timedelta(seconds=120)
        scan_first_run = dt.now(pytz.UTC) + timedelta(seconds=180)

        # Fixed UTC grid, not an interval anchored to process start. 2026-10-16: the hourly price
        # update (then at xx:38) and the 2h scan (xx:40) sat on the same broker lock; on a morning the
        # history farm was slow the update took 16 min, the scan started at xx:54 and reached Hong
        # Kong 4 minutes before its close. Now the update runs at :30 and the scan at :10 of every
        # check_interval_hours-th hour, so a restart cannot re-roll them into collision.
        _scan_hours = max(1, int(portfolio_cfg.check_interval_hours or 2))
        scheduler.add_job(
            partial(job_portfolio_scan, portfolio_cfg),
            CronTrigger(hour=f"*/{_scan_hours}", minute=10, timezone=pytz.UTC),
            id="portfolio_scan",
            name="Portfolio Buy Scan (24/7)",
            max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
            next_run_time=scan_first_run,
        )

        # After-market fallback fill — every 15 min, but a cheap no-op unless a venue is in its first
        # aftermarket_deploy_minutes after close (the job self-gates on _aftermarket before touching
        # IBKR/FMP). If a green's daily budget did NOT fill during regular hours, this re-prices and
        # re-places it (the compounder order carries outsideRth) so it fills in the after-market instead
        # of rolling to tomorrow. Self-conditioned on "no fill during RTH" by the budget math (deployed
        # budget → scan no-ops). Serializes on get_portfolio_lock — safe alongside the 2h grid.
        if portfolio_cfg.compounder.aftermarket_deploy_minutes > 0:
            scheduler.add_job(
                partial(job_portfolio_aftermarket_fill, portfolio_cfg),
                IntervalTrigger(minutes=15),
                id="portfolio_aftermarket_fill",
                name="Portfolio After-Market Fill (post-close)",
                max_instances=1,
                misfire_grace_time=300,
                coalesce=True,
                next_run_time=scan_first_run + timedelta(seconds=90),
            )

        # Late-session pass — ticks every 5 min but SCANS ONCE per venue window, on the first tick after
        # that window opens; a cheap no-op otherwise. 2026-10-19: the window is 40 min (config), so the
        # first tick inside it is 25-40 min before the bell — the entry the drift measurement priced —
        # and 5-min ticks guarantee ~3 chances inside the 25-min band above the runway floor even when
        # the :30 price update holds the lock (Singapore's 08:36-09:01 band overlaps it). The 2h grid is an IntervalTrigger anchored to
        # process start, so against a 120-min window it admits exactly one scan at a phase the last
        # restart chose at random; on 2026-09-21/22 that put it 2 minutes before the Tokyo/Sydney close
        # and the orders died with <1 min of runway. Catching the window's OPEN makes the grid's phase
        # irrelevant. Once, not per-tick: every scan re-prices all working buys, so polling would never
        # let a below-market limit rest. Serializes on get_portfolio_lock.
        if (portfolio_cfg.compounder.late_session_fill_pass
                and portfolio_cfg.compounder.late_session_only_green
                and portfolio_cfg.compounder.late_session_minutes > 0):
            scheduler.add_job(
                partial(job_portfolio_late_session_fill, portfolio_cfg),
                IntervalTrigger(minutes=5),
                id="portfolio_late_session_fill",
                name="Portfolio Late-Session Fill (pre-close)",
                max_instances=1,
                misfire_grace_time=300,
                coalesce=True,
                next_run_time=scan_first_run + timedelta(seconds=150),
            )

        # Price updates — every hour at :30, 24/7 (fixed so it never lands on the :10 buy scan)
        scheduler.add_job(
            partial(job_portfolio_update_prices, portfolio_cfg),
            CronTrigger(minute=30, timezone=pytz.UTC),
            id="portfolio_prices",
            name="Portfolio Price Update",
            max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
            next_run_time=prices_first_run,
        )

        # Foreign-debit auto-close (FX treasury) — daily, offset from the options 14:00 UTC pass to
        # avoid shared-lock contention. Closes any standing non-base ccy margin loan (dry-run by default).
        scheduler.add_job(
            partial(job_portfolio_fx_treasury, portfolio_cfg),
            CronTrigger(hour=13, minute=30, day_of_week="mon-fri", timezone=pytz.UTC),
            id="portfolio_fx_treasury",
            name="Portfolio FX Treasury (foreign-debit close)",
            max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
        )

        # Trade sync — import IBKR put/stock trades for watchlist symbols
        scheduler.add_job(
            partial(job_portfolio_sync_trades, portfolio_cfg),
            IntervalTrigger(minutes=30),
            id="portfolio_trade_sync",
            name="Portfolio Trade Sync (IBKR)",
            max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
            next_run_time=trade_sync_first_run,
        )

        # Metrics updates (SMA, RSI, discount) — every 4 hours
        # Runs independently from buy scan so metrics show even when margin blocks buying
        scheduler.add_job(
            partial(job_portfolio_update_metrics, portfolio_cfg),
            IntervalTrigger(hours=portfolio_cfg.check_interval_hours),
            id="portfolio_metrics",
            name="Portfolio Watchlist Metrics",
            max_instances=1,
            misfire_grace_time=1800,
            coalesce=True,
            next_run_time=metrics_first_run,
        )

        # One wall-clock for the screener, its startup catch-up, and the next-night review.
        # 2026-12-08 (Rain): "set the regular runs to Monday from 00:05 from now on" — pinned to UTC.
        # The 17:05 ET slot (below, kept for the record) assumed a 75-minute run finishing before the
        # portfolio gateway's 23:40 UTC restart; the 12-07 run took 110 min, lost its broker connection
        # at 23:45, ran blind and collapsed (83 < 84 floor). 00:05 UTC starts 20 min after the gateway
        # has logged back in (23:45:06 on 12-07) and ends ~02:30, inside the Asian session — while the
        # compounder has no budget to deploy, holding its lock there costs nothing (Rain 2026-12-08),
        # and the options side never trades Asia. The screener spends Claude API tokens on every run,
        # so one clean run beats a weekday slot that needs re-runs. Variable names keep the _ET suffix
        # because the catch-up arithmetic and the review trigger below read them.
        _SCREEN_TZ = pytz.UTC
        _SCREEN_HOUR_ET, _SCREEN_MINUTE_ET = 0, 5

        # Monthly screener — first Monday of each month, 17:05 US/Eastern (Monday EVENING;
        # 21:05 UTC in summer / 22:05 UTC in winter; 23:05 / 23:05 in Luxembourg — CEST and EST
        # shift the same weeks, so it reads 23:05 local all year bar a fortnight of DST skew).
        # Screens global universe, updates watchlist, CC suggestions, reclassifications.
        #
        # WHY THIS SLOT: the run takes 30-75 min (Aug 2026: 22:30 -> 23:46 UTC) and holds
        # get_portfolio_lock() the whole time, so it stalls every PORTFOLIO-account IBKR call for
        # the duration. (Until 2026-10-06 that lock was shared with the options side and it
        # stalled both accounts; the options side now has its own lock and is unaffected — see
        # src/broker/conn_guard.py.) It also needs the portfolio gateway UP throughout (contract
        # qualification, substitute_us_twins). The trading clock has one nightly dead window:
        #   17:00 ET  — US after-market fallback fill ends (aftermarket_deploy_minutes=60 past the
        #               16:00 close; job_portfolio_aftermarket_fill). After this nothing trades in
        #               either account until Asia: the per-exchange option scans run only inside
        #               each venue's session, compounder green buys only in a session's last 2h.
        #   23:40 UTC — the portfolio gateway's DAILY auto-restart begins (verified in
        #               ~/ibc/logs/portfolio/*.txt: 23:40 Exit Session Setting -> 23:45:00
        #               "Restart in progress" -> 23:45:06 "Login has completed"; weekend restarts
        #               take far longer). A run still going at 23:40 loses IBKR mid-flight.
        #   00:00 UTC — Tokyo and Sydney open (09:00 JST / 10:00 AEST; 23:00 UTC under AEDT).
        # There is NO slot after the restart: the gateway is back ~15 min before Tokyo, and the
        # trader's health check reconnects on a 5-min cadence on top — so the run must finish
        # BEFORE the restart, and the only way to buy margin is to start earlier. 17:05 ET gives
        # 21:05-23:40 UTC = 155 min in summer and 22:05-23:40 UTC = 95 min in winter, against a
        # 75-min worst case. The previous 22:30 UTC slot left 70 min and August ran 6 min past it.
        #
        # Pinned to US/Eastern, not UTC and not local: the opening deadline (US after-market)
        # moves with US DST while the restart is fixed in UTC, so an ET pin keeps the front margin
        # constant and only the back margin breathes (95-155 min), which is the safe direction.
        # 17:05 not 17:00 so the last 15-min after-market pass (up to 16:59) has released the lock.
        #
        # Weekday, not weekend: IBKR maintenance runs at the weekend and there is no market data,
        # and job_portfolio_monthly_screen aborts on an empty result
        # (portfolio_monthly_screen_empty_results) rather than overwrite a good universe with a
        # bad one. Monday evening gives it a full trading day of fresh data.
        #
        # 2026-12-08: the paragraphs above describe the 17:05 ET slot. The live slot is now the first
        # Monday 00:05 UTC (see _SCREEN_TZ / _SCREEN_HOUR_ET above): Sunday evening in New York, Monday
        # morning in Tokyo, 20 minutes after the gateway's nightly restart has completed.
        scheduler.add_job(
            partial(job_portfolio_monthly_screen, portfolio_cfg),
            CronTrigger(
                day_of_week="mon",
                day="1-7",      # first Monday of month (day 1-7 that falls on Monday)
                hour=_SCREEN_HOUR_ET,
                minute=_SCREEN_MINUTE_ET,
                timezone=_SCREEN_TZ,
            ),
            id="portfolio_rescreen",
            name="Portfolio Monthly Screen",
            max_instances=1,
            replace_existing=True,
            misfire_grace_time=1800,   # if the 17:05 ET fire is delayed while the process is UP, still run
            coalesce=True,
        )

        # Startup catch-up for the monthly screener. This scheduler uses an in-memory jobstore (jobs are
        # re-added fresh on every startup), so a first-Monday 17:05 ET fire that was MISSED while the
        # process was down — OR a run that STARTED but was killed mid-run by a restart (it takes 30-60
        # min) — is NOT retried by APScheduler; next_run just rolls to next month. So misfire_grace_time
        # alone can't help here. Instead: read the screener run-log and, if this month's run is due but
        # hasn't COMPLETED successfully, fire a one-off catch-up a few minutes after startup. Self-limits
        # — once a run writes status=success this month, the condition is false and nothing is scheduled.
        try:
            import json as _json
            from pathlib import Path as _Path
            from apscheduler.triggers.date import DateTrigger
            _today_utc = dt.now(pytz.UTC).date()
            _first = _today_utc.replace(day=1)
            _fm = _first + timedelta(days=(7 - _first.weekday()) % 7)   # first Monday of this month
            _fire_utc = _SCREEN_TZ.localize(
                datetime(_fm.year, _fm.month, _fm.day, _SCREEN_HOUR_ET, _SCREEN_MINUTE_ET)
            ).astimezone(pytz.UTC)
            _completed_this_month = False
            try:
                _rl = _json.loads(_Path("data/screener_last_run.json").read_text())
                _last = datetime.strptime(_rl.get("run_date", ""), "%Y-%m-%d %H:%M UTC").date()
                _completed_this_month = _rl.get("status") == "success" and _last >= _fm
            except Exception:
                _completed_this_month = False
            if dt.now(pytz.UTC) > _fire_utc and not _completed_this_month:
                _catchup_at = dt.now(pytz.UTC) + timedelta(minutes=5)
                scheduler.add_job(
                    partial(_catchup_monthly_screen_if_still_needed, portfolio_cfg),
                    DateTrigger(run_date=_catchup_at),
                    id="portfolio_rescreen_catchup",
                    name="Portfolio Monthly Screen (startup catch-up)",
                    max_instances=1,
                    replace_existing=True,
                )
                log.info("monthly_screen_catchup_scheduled",
                         run_at=str(_catchup_at), first_monday=str(_fm))
        except Exception as e:
            log.warning("monthly_screen_catchup_setup_failed", error=str(e))

        # Monthly holdings review — the night AFTER the screener: 17:05 ET on the Tuesday that
        # follows the first Monday. Reviews holdings, CC harvesting + trailing stops.
        #
        # Must run after the screener, not before: it reads the screened-universe files the
        # screener writes (_get_current_screened_symbols / _get_current_screened_tiers), and one
        # of its two rules keys on "stock dropped off screened universe" — the screener's own
        # output. At its previous 4 AM ET slot it ran ~14h AHEAD of the evening screener and
        # would have acted on the PREVIOUS month's universe. It also takes get_portfolio_lock(),
        # and 4 AM ET = 08:00 UTC is the European open plus Hong Kong's close.
        #
        # Same 17:05 ET -> 23:40 UTC quiet window as the screener (see the rationale on that job),
        # one night later — the screener alone can take 75 min of a 95-min winter window, so there
        # is no room to chain them on the same night.
        #
        # day="2-8" + Tuesday is exactly the Tuesday after the first Monday, with no guard needed:
        # the first Monday is day 1-7, so its Tuesday is day 2-8, and only one Tuesday can fall in
        # an span of seven days.
        scheduler.add_job(
            partial(job_portfolio_monthly_review_tracked, portfolio_cfg),   # 2026-12-08: writes the run marker
            CronTrigger(
                day_of_week="tue",
                day="2-8",
                hour=_SCREEN_HOUR_ET,
                minute=_SCREEN_MINUTE_ET,
                timezone=_SCREEN_TZ,
            ),
            id="portfolio_monthly_review",
            name="Portfolio Monthly Holdings Review",
            max_instances=1,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # Startup catch-up for the review (2026-12-08) — the same in-memory-jobstore gap as the screen's:
        # a Tuesday slot missed while the process was down (this morning: 00:05 UTC inside a startup
        # crash) is not retried, it rolls to next month. If this month's slot has passed and the run
        # marker shows no review since, fire one 12 minutes after startup — behind the screen's own
        # 5-minute catch-up, which the fire-time check then waits out on the screener flag.
        try:
            from apscheduler.triggers.date import DateTrigger as _RvDateTrigger
            from datetime import timedelta as _td_rv
            _rv_slot = review_slot_utc(dt.now(pytz.UTC), _SCREEN_TZ, _SCREEN_HOUR_ET, _SCREEN_MINUTE_ET)
            if dt.now(pytz.UTC) > _rv_slot and not _review_ran_since(_rv_slot):
                _rv_at = dt.now(pytz.UTC) + _td_rv(minutes=12)
                scheduler.add_job(
                    partial(_catchup_monthly_review_if_still_needed, portfolio_cfg, _rv_slot),
                    _RvDateTrigger(run_date=_rv_at),
                    id="portfolio_review_catchup",
                    name="Portfolio Monthly Holdings Review (startup catch-up)",
                    max_instances=1,
                    replace_existing=True,
                )
                log.info("monthly_review_catchup_scheduled", run_at=str(_rv_at), slot=str(_rv_slot))
        except Exception as e:
            log.warning("monthly_review_catchup_setup_failed", error=str(e))

        # Daily portfolio Flex sync — 8 AM ET (IBKR overnight statements reliably settled by then,
        # and 8h clear of the 16:00 ET options sync so it never inherits that IP throttle).
        # ONE Flex fetch does everything: deposits/withdrawals → invested base, accrued interest,
        # and YTD dividends (see refresh_accrued_interest_from_flex → sync_portfolio_flex).
        from src.portfolio.connection import refresh_accrued_interest_from_flex
        scheduler.add_job(
            refresh_accrued_interest_from_flex,
            CronTrigger(hour=8, minute=0, timezone=us_tz),
            id="portfolio_interest_refresh",
            name="Portfolio Flex Sync (deposits + interest + dividends)",
            max_instances=1,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # Trailing stop monitor — every 15 min during market hours
        trailing_first_run = dt.now(pytz.UTC) + timedelta(seconds=150)
        scheduler.add_job(
            partial(job_portfolio_trailing_stop_monitor, portfolio_cfg),
            IntervalTrigger(minutes=15),
            id="portfolio_trailing_stop",
            name="Portfolio Trailing Stop Monitor",
            max_instances=1,
            misfire_grace_time=600,
            coalesce=True,
            next_run_time=trailing_first_run,
        )

        # Review-card orders — every minute. Sends the order for a sell / reduce / covered-call
        # review card ONLY after it was approved by hand on the dashboard; idle otherwise.
        scheduler.add_job(
            partial(job_portfolio_review_orders, portfolio_cfg),
            IntervalTrigger(seconds=60),
            id="portfolio_review_orders",
            name="Portfolio Review Orders (manual approval only)",
            max_instances=1,
            coalesce=True,
        )

        # Benchmark history refresh (BRK-B + SPY) — daily at 6 AM ET (after market close data is settled)
        from src.portfolio.connection import refresh_brkb_history as _refresh_brkb
        def _job_brkb_refresh():
            try:
                from src.portfolio.connection import get_portfolio_ib
                ib = get_portfolio_ib()
                _refresh_brkb(ib)
            except Exception as e:
                log.warning("brkb_daily_refresh_failed", error=str(e))
        scheduler.add_job(
            _job_brkb_refresh,
            CronTrigger(hour=6, minute=30, timezone=us_tz),
            id="portfolio_brkb_refresh",
            name="Portfolio Benchmark History Refresh (BRK-B, SPY)",
            max_instances=1,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # Chronos nightly forecast — 17:30 ET (after US close, before Asian open)
        scheduler.add_job(
            partial(job_portfolio_chronos_forecast, portfolio_cfg),
            CronTrigger(hour=17, minute=30, timezone=us_tz),
            id="portfolio_chronos_forecast",
            name="Portfolio Chronos Nightly Forecast",
            max_instances=1,
            misfire_grace_time=3600,
            coalesce=True,
        )

        # Portfolio health check — every 5 minutes, mirrors options job_health_check()
        from src.portfolio.scheduler import job_portfolio_health_check
        scheduler.add_job(
            partial(job_portfolio_health_check, portfolio_cfg),
            IntervalTrigger(minutes=5),
            id="portfolio_health_check",
            name="Portfolio IBKR Health Check",
            max_instances=1,
            misfire_grace_time=300,
            coalesce=True,
        )

        log.info("portfolio_scheduler_enabled",
                 account=portfolio_cfg.ibkr_account,
                 scan_interval=f"{portfolio_cfg.check_interval_hours}h (UTC cron, :10)",
                 mode="24/7 extended hours")

    # ── Bridge job (annual harvest) ─────────────────────────
    # Runs daily at noon ET, but only acts on the configured date
    from src.portfolio.bridge import CashBridge, BridgeConfig
    bridge_cfg = BridgeConfig()  # defaults; overridden by dashboard state at runtime
    scheduler.add_job(
        _job_bridge_check,
        CronTrigger(hour=12, minute=0, timezone=us_tz),
        id="bridge_check",
        name="Cash Bridge Daily Check",
        max_instances=1,
    )

    _scheduler = scheduler

    # ── Consigliere daily review ─────────────────────────────
    scheduler.add_job(
        _job_consigliere_review,
        CronTrigger(hour=17, minute=30, timezone=us_tz),  # 5:30 PM ET, after market close
        id="consigliere_review",
        name="Consigliere Daily Review",
        max_instances=1,
    )
    log.info("consigliere_scheduled", time="17:30 ET daily")

    # ── MarsWalk weekly resilience sweep (deep off-hours) ─────
    scheduler.add_job(
        _job_marswalk_sweep,
        CronTrigger(day_of_week="sun", hour=3, minute=0, timezone=us_tz),  # Sun 3AM ET
        id="marswalk_sweep",
        name="MarsWalk Weekly Resilience Sweep",
        max_instances=1,
    )
    log.info("marswalk_scheduled", time="Sun 03:00 ET weekly")

    # ── Arena NLV snapshots (2026-12-11): trader (own USD NLV) + the other contestants' snapshot tables, read-only ──
    def _job_arena_snapshot():
        _ensure_event_loop()
        try:
            from src.arena.config import get_arena_config
            from src.arena.service import take_snapshots
            cfg = get_arena_config()
            if cfg.enabled:
                take_snapshots(cfg)
        except Exception as e:
            log.warning("arena_snapshot_failed", error=str(e))

    scheduler.add_job(
        _job_arena_snapshot,
        IntervalTrigger(minutes=30),
        id="arena_snapshot",
        name="Arena NLV Snapshot",
        max_instances=1,
    )

    # ── Daily Account Snapshot ────────────────────────────────
    def _job_account_snapshot():
        """Save daily NLV snapshot for performance charts."""
        _ensure_event_loop()
        try:
            from src.core.models import AccountSnapshot, Trade, TradeType
            from src.core.database import get_db
            from src.broker.account import get_account_summary
            from src.portfolio.models import PortfolioHolding
            from datetime import datetime

            today = datetime.utcnow().strftime("%Y-%m-%d")

            # Get options account NLV
            summary = get_account_summary()
            nlv = summary.net_liquidation if summary and summary.net_liquidation > 0 else 0

            # Get cumulative options premium
            with get_db() as db:
                trades = db.query(Trade).filter(
                    Trade.order_status.in_(["FILLED", "filled"])
                ).all()

            cum_premium = 0.0
            for t in trades:
                if t.trade_type in (TradeType.SELL_PUT, TradeType.SELL_CALL):
                    cum_premium += (t.premium or 0) * (t.quantity or 1) * 100 - (t.commission or 0)
                elif t.trade_type in (TradeType.BUY_PUT, TradeType.BUY_CALL):
                    cum_premium -= (t.premium or 0) * (t.quantity or 1) * 100 + (t.commission or 0)

            # Get portfolio values
            with get_db() as db:
                holdings = db.query(PortfolioHolding).filter(
                    PortfolioHolding.shares > 0
                ).all()

            # Convert non-USD holdings to USD using FMP FX rates
            def _to_usd(amount, currency):
                if not amount or currency in ("USD", None):
                    return amount or 0.0
                try:
                    import requests
                    from src.core.config import load_config
                    cfg = load_config()
                    api_key = cfg.get("fmp", {}).get("api_key", "")
                    pair = f"{currency}USD"
                    url = f"https://financialmodelingprep.com/stable/quote?symbol={pair}&apikey={api_key}"
                    r = requests.get(url, timeout=5)
                    d = r.json()
                    if d and isinstance(d, list) and "price" in d[0]:
                        return amount * float(d[0]["price"])
                except Exception:
                    pass
                return amount  # fallback: no conversion

            # Use capital injections table as authoritative invested capital
            with get_db() as db:
                port_invested = db.execute(
                    text("SELECT COALESCE(SUM(amount_usd), 0) FROM portfolio_capital_injections")
                ).scalar() or 0.0
            port_value = sum(_to_usd(h.market_value or 0, h.currency) for h in holdings)

            # Get portfolio NLV — same level as port_value, outside DB block
            from src.portfolio.connection import get_cached_portfolio_account
            portfolio_cache = get_cached_portfolio_account()
            portfolio_nlv = portfolio_cache.get("nlv", 0.0)

            # Upsert today's snapshot
            with get_db() as db:
                existing = db.query(AccountSnapshot).filter(
                    AccountSnapshot.date == today
                ).first()

                if existing:
                    if nlv > 0:
                        existing.net_liquidation = nlv
                    existing.options_premium_collected = round(cum_premium, 2)
                    existing.portfolio_invested = round(port_invested, 2)
                    existing.portfolio_market_value = round(port_value, 2)
                    if portfolio_nlv > 0:
                        existing.portfolio_nlv = round(portfolio_nlv, 2)
                else:
                    # Don't seed today's first snapshot with a 0 NLV (account summary not loaded yet,
                    # e.g. right after a restart) — that shows as a -100% false fall on the chart.
                    # Carry the last known good NLV forward until a real value lands (update branch
                    # above then overwrites it once nlv > 0).
                    nlv_to_write = round(nlv, 2)
                    if nlv <= 0:
                        prev = db.query(AccountSnapshot).filter(
                            AccountSnapshot.net_liquidation > 0
                        ).order_by(AccountSnapshot.date.desc()).first()
                        nlv_to_write = prev.net_liquidation if prev else 0.0
                    db.add(AccountSnapshot(
                        date=today,
                        net_liquidation=nlv_to_write,
                        options_premium_collected=round(cum_premium, 2),
                        portfolio_invested=round(port_invested, 2),
                        portfolio_market_value=round(port_value, 2),
                        portfolio_nlv=round(portfolio_nlv, 2) if portfolio_nlv > 0 else 0.0,
                    ))

            log.info("account_snapshot_saved", date=today, nlv=round(nlv, 2))
        except Exception as e:
            log.error("account_snapshot_error", error=str(e))

    def _job_options_injection_sync():
        """Pull the option-trader account's deposit history from IBKR Flex and
        record it as capital injections, so the performance chart dilutes (not
        spikes) when fresh cash arrives. No-op until the options Flex creds are set."""
        _ensure_event_loop()
        try:
            from src.portfolio.capital_injections import sync_options_injections_from_ibkr
            added = sync_options_injections_from_ibkr()
            if added:
                log.info("options_injections_synced", added=added)
        except Exception as e:
            log.error("options_injection_sync_error", error=str(e))

    scheduler.add_job(
        _job_options_injection_sync,
        CronTrigger(hour=16, minute=0, timezone=us_tz),  # before the close snapshot
        id="options_injection_sync",
        name="Options Deposit Sync (Flex)",
        max_instances=1,
    )

    # NOTE (2026-07-11): the standalone portfolio deposit sync that used to run at 17:00 ET was
    # REMOVED. It ran its own Flex SendRequest an hour after the 16:00 options sync and inherited
    # IBKR's IP-scoped Flex throttle (Error 1001), failing "still throttled" every night — so the
    # portfolio deposit ledger never synced and Total Invested fell back to hand-seeded rows.
    # Deposit sync now happens inside the 08:00 ET "Portfolio Flex Sync" job (refresh_accrued_
    # interest_from_flex → sync_portfolio_flex), which fetches the statement ONCE and extracts
    # deposits + accrued interest + dividends together — one request per day, no self-contention.

    # Snapshot at market open and market close (to catch both)
    scheduler.add_job(
        _job_account_snapshot,
        CronTrigger(hour=9, minute=35, timezone=us_tz),  # shortly after US market open
        id="account_snapshot_open",
        name="Account Snapshot (Open)",
        max_instances=1,
    )
    scheduler.add_job(
        _job_account_snapshot,
        CronTrigger(hour=16, minute=5, timezone=us_tz),  # shortly after US market close
        id="account_snapshot_close",
        name="Account Snapshot (Close)",
        max_instances=1,
    )
    log.info("account_snapshot_scheduled")

    # Startup snapshot removed — health check writes portfolio_nlv every 5 min

    # ── IPO Rider jobs ────────────────────────────────────────
    from src.ipo.trader import IpoTrader
    from src.ipo.scanner import scan_ipo_calendar

    def _job_ipo_scan():
        """Scan for newly tradeable IPO tickers."""
        _ensure_event_loop()
        try:
            from src.broker.connection import get_ib, get_ib_lock
            ib = get_ib()
            trader = IpoTrader(ib)
            # Serialize IB access through the OPTIONS connection's lock — IpoTrader drives the
            # event loop directly and MUST NOT race a concurrent scan/CC/put fetch
            # ("This event loop is already running").
            with get_ib_lock():
                trader.scan_for_new_ipos()
        except Exception as e:
            log.error("ipo_scan_error", error=str(e))

    def _job_ipo_check_exits():
        """Check if any IPO flip orders have filled."""
        _ensure_event_loop()
        try:
            from src.broker.connection import get_ib, get_ib_lock
            ib = get_ib()
            trader = IpoTrader(ib)
            with get_ib_lock():
                trader.check_flip_exits()
        except Exception as e:
            log.error("ipo_exit_check_error", error=str(e))

    def _job_ipo_check_lockups():
        """Phase 2 lockup re-entries on portfolio account (port 7496)."""
        try:
            from src.portfolio.connection import (
                get_portfolio_ib, get_portfolio_lock, _ensure_event_loop as _ensure_portfolio_loop,
            )
            _ensure_portfolio_loop()          # this job works on the PORTFOLIO gateway only
            ib = get_portfolio_ib()
            trader = IpoTrader(ib)
            # The PORTFOLIO connection's own lock (not the options lock).
            with get_portfolio_lock():
                trader.check_lockup_entries()
        except Exception as e:
            log.error("ipo_lockup_check_error", error=str(e))

    def _job_ipo_date_scan():
        """Resolve IPO ticker + first-trading-day from SEC EDGAR (authoritative), then fall back to the
        Finnhub/scrape calendar only for names SEC couldn't resolve yet (pre-S-1)."""
        _ensure_event_loop()
        try:
            from src.ipo.listing import sync_listings_from_sec
            sync_listings_from_sec()
        except Exception as e:
            log.error("ipo_sec_listing_scan_error", error=str(e))
        try:
            scan_ipo_calendar()
        except Exception as e:
            log.error("ipo_date_scan_error", error=str(e))

    # IPO jobs are LOW priority: IPO events move on a daily timescale (new listings, lockup
    # expiries known days ahead), and check_flip_exits only reconciles whether an already-RESTING
    # flip order filled (the exit price is set at IBKR — slower polling delays only the fill
    # bookkeeping, never the exit). So they run every 30 min, NOT every 5 — they should slot into
    # free time between the important scans (Buy Scan, option put/CC scans), not compete with them
    # every 5 minutes. jitter scatters each fire ±2 min so the three don't align with each other or
    # land on the Buy Scan's :25 slot. (Correctness is already guaranteed by the shared lock; this
    # is purely to stop the low-value IPO churn from crowding the loop.)
    scheduler.add_job(
        _job_ipo_scan,
        IntervalTrigger(minutes=30, jitter=120),
        id="ipo_scan",
        name="IPO Ticker Scan",
        max_instances=1,
    )
    scheduler.add_job(
        _job_ipo_check_exits,
        IntervalTrigger(minutes=30, jitter=120),
        id="ipo_exits",
        name="IPO Exit & Lockup Check",
        max_instances=1,
    )
    scheduler.add_job(
        _job_ipo_check_lockups,
        IntervalTrigger(minutes=30, jitter=120),
        id="ipo_lockups",
        name="IPO Phase 2 Lockup Check",
        max_instances=1,
    )

    # IPO date calendar scan — daily at 8 AM ET
    scheduler.add_job(
        _job_ipo_date_scan,
        CronTrigger(hour=8, minute=0, timezone=us_tz),
        id="ipo_date_scan",
        name="IPO Date Calendar Scan",
        max_instances=1,
    )

    log.info("ipo_rider_scheduled")

    # Bruno: record daily interest accrual snapshots — 05:30 UTC daily (quiet window)
    scheduler.add_job(
        job_record_accruals,
        CronTrigger(hour=5, minute=30, timezone=utc_tz),
        id="bruno_record_accruals",
        name="Bruno: Record Daily Accruals",
        max_instances=1,
    )

    # Bruno: write offline backup ledger CSV — Sundays 05:45 UTC (governance.md §2.2)
    scheduler.add_job(
        job_write_backup_ledger,
        CronTrigger(day_of_week="sun", hour=5, minute=45, timezone=utc_tz),
        id="bruno_backup_ledger",
        name="Bruno: Weekly Offline Backup Ledger",
        max_instances=1,
    )

    # Bruno: generate quarterly lender statement PDFs — quarter-end + 1 day,
    # 06:00 UTC (governance.md §5.8). Apr 2 / Jul 2 / Oct 2 / Jan 2.
    scheduler.add_job(
        job_generate_quarterly_statements,
        CronTrigger(month="1,4,7,10", day=2, hour=6, minute=0, timezone=utc_tz),
        id="bruno_generate_statements",
        name="Bruno: Quarterly Lender Statements",
        max_instances=1,
    )

    # Bruno: Merit balance pull — 1st of Feb/May/Aug/Nov at 07:00 UTC (governance.md §4.2).
    # No-op when bruno_run_integrations is off; gives the bookkeeper 30 days
    # after quarter-end to post the quarter before Bruno pulls.
    scheduler.add_job(
        job_merit_pull_quarter,
        CronTrigger(month="2,5,8,11", day=1, hour=7, minute=0, timezone=utc_tz),
        id="bruno_merit_pull",
        name="Bruno: Quarterly Merit Balance Pull",
        max_instances=1,
    )

    # Bruno: dead-man check — daily 06:15 UTC (governance.md §3.2). No-op when
    # DEADMAN_ENABLED is not set; logs state otherwise.
    scheduler.add_job(
        job_deadman_check,
        CronTrigger(hour=6, minute=15, timezone=utc_tz),
        id="bruno_deadman_check",
        name="Bruno: Dead-man State Check",
        max_instances=1,
    )

    # Bruno: loan-gate proposals — daily 06:30 UTC. Computes trailing trading
    # return vs each active loan's rate and inserts PENDING repay proposals.
    # See src/borrower/loan_gates.py + /borrower/proposals admin page.
    scheduler.add_job(
        job_loan_gate_proposals,
        CronTrigger(hour=6, minute=30, timezone=utc_tz),
        id="bruno_loan_gate_proposals",
        name="Bruno: Daily Loan-gate Proposals",
        max_instances=1,
    )

    # Strangle: daily ITM-avoidance check for naked short calls — 30 min
    # before US market close (15:30 ET = 20:30 UTC during DST / 21:30 UTC
    # outside DST; use 20:30 + 21:30 to cover both, jobs are idempotent).
    # Closes any naked short call that is ITM AND DTE ≤ threshold to avoid
    # being assigned into a short stock position overnight.
    from src.strategy.cash_carry import close_naked_calls_before_assignment
    scheduler.add_job(
        close_naked_calls_before_assignment,
        CronTrigger(hour="20,21", minute=30, day_of_week="mon-fri", timezone=utc_tz),
        id="strangle_itm_check",
        name="Strangle: ITM-Avoidance Check (Naked Calls)",
        max_instances=1,
    )

    return scheduler


def _job_trade_sync():
    """Periodic IBKR trade sync — imports real executions."""
    _ensure_event_loop()
    if not _ensure_connected():
        return
    try:
        from src.broker.trade_sync import (
            sync_ibkr_trades, sync_ibkr_positions, reconcile_submitted_trades,
            pending_assignment_symbols
        )
        imported = sync_ibkr_trades()
        if imported:
            log.info("trade_sync_job_done", imported=imported)
        # Also sync positions
        pos_changes = sync_ibkr_positions()
        if pos_changes:
            log.info("position_sync_job_done", changes=pos_changes)
        # Event-driven assignment booking. position_sync DEFERS a detected assignment
        # (delivery fill present, put kept OPEN) to check_assignments — the only path that
        # creates the stock lot + writes the covered call. That job's crons are mon–fri
        # plus one 03:00 UTC daily run, so an assignment that syncs Saturday morning (after
        # the 03:00 run) would sit off the holdings view AND uncovered until Sunday 03:00.
        # Fire it NOW when a delivery has landed but isn't booked yet. _handle_assignment
        # books the lot from the DB delivery fill alone (no market data), so this works on a
        # closed market; the CC leg still defers to a session with data. Idempotent and
        # self-limiting — once booked the put leaves OPEN, so the trigger clears.
        try:
            pending = pending_assignment_symbols()
            if pending:
                log.info("assignment_check_triggered_by_delivery", symbols=pending)
                job_check_assignments()
        except Exception as e:
            log.error("assignment_delivery_trigger_error", error=str(e))
        # Reconcile phantom SUBMITTED rows (orders that died at IBKR without a fill)
        reconciled = reconcile_submitted_trades()
        if reconciled:
            log.info("trade_sync_reconciled_phantoms", count=reconciled)
    except Exception as e:
        log.error("trade_sync_job_error", error=str(e))


def _job_bridge_check():
    """Daily bridge check — reads config from dashboard state."""
    _ensure_event_loop()
    if not _ensure_connected():
        return

    from src.portfolio.bridge import CashBridge, BridgeConfig
    from src.broker.connection import get_ib

    # Read bridge settings from DB state (set via dashboard)
    enabled = _get_state_value("bridge_enabled") == "true"
    if not enabled:
        return

    try:
        cfg = BridgeConfig(
            enabled=True,
            transfer_pct=float(_get_state_value("bridge_transfer_pct") or "10") / 100,
            min_portfolio_value=float(_get_state_value("bridge_min_value") or "1000000"),
            transfer_month=int(_get_state_value("bridge_month") or "7"),
            transfer_day=int(_get_state_value("bridge_day") or "31"),
            source_account=_get_state_value("bridge_source_account") or "",
            target_account=_get_state_value("bridge_target_account") or "",
            dry_run=_get_state_value("bridge_dry_run") != "false",
        )
        bridge = CashBridge(get_ib(), cfg)
        result = bridge.check_and_transfer()
        if result:
            log.info("bridge_check_result", **result)
    except Exception as e:
        log.error("bridge_check_error", error=str(e))


def _get_state_value(key: str) -> str | None:
    """Read a value from SystemState."""
    with get_db() as db:
        state = db.query(SystemState).filter(SystemState.key == key).first()
        return state.value if state else None


def _job_marswalk_sweep():
    """Off-hours MarsWalk resilience sweep: fetch historical data (IBKR, read-only,
    dedicated clientId) + replay all regimes through the shared selection cores.
    Writes only to the isolated marswalk.db — never trades.db."""
    _ensure_event_loop()
    try:
        from src.marswalk.service import run_all_regimes
        # 2026-12-11: the sweep runs the PAGE's canonical parameters (it ran a bare 5-14 DTE Params() before, so the
        # Sunday cards disagreed with every Run-button card — Rain saw "huge minus" synthetic rows on 12-06) and adds
        # four extra random scan-order draws per regime → the luck band shown under each card (selection bias).
        from src.web.routes.marswalk import _build_params, _form_defaults
        run_all_regimes(_build_params(_form_defaults()), fetch=True, band_draws=4)
        log.info("marswalk_sweep_complete")
    except Exception as e:
        log.warning("marswalk_sweep_error", error=str(e))


def _job_consigliere_review():
    """Daily Consigliere analysis — runs after market close."""
    _ensure_event_loop()
    try:
        from src.consigliere.advisor import Consigliere
        advisor = Consigliere()
        findings = advisor.run_daily_review()
        log.info("consigliere_daily_complete", findings=len(findings))

        # Send alert if there are new suggestions
        if findings:
            from src.core.alerts import AlertManager, AlertConfig
            try:
                cfg = get_settings()
                alerts = AlertManager(AlertConfig(
                    ntfy_topic=cfg.alerts.ntfy_topic,
                    enabled=cfg.alerts.enabled,
                ))
                warning_count = len([f for f in findings if f.severity in ("warning", "critical")])
                alerts.send(
                    title="🤵 Consigliere Review Complete",
                    body=(
                        f"{len(findings)} new insights generated.\n"
                        f"{'⚠ ' + str(warning_count) + ' require attention.' if warning_count else 'No urgent items.'}\n"
                        f"Review at dashboard → Consigliere"
                    ),
                    priority="high" if warning_count else "default",
                    tags="consigliere",
                )
            except Exception:
                pass  # alerts are best-effort
    except Exception as e:
        log.error("consigliere_review_error", error=str(e))


def get_scheduler() -> BackgroundScheduler | None:
    return _scheduler
