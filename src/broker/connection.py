"""
IBKR connection manager — ONE connection per gateway, serialized access.

Architecture:
- Single IB connection (clientId from config) handles ALL operations:
  scans, orders, trade sync, market data, account queries.
- All access serialized through a threading lock to prevent conflicts.
- Health check job monitors and reconnects if needed.
- No separate scan/order/sync connections — eliminates pacing issues.

This is the OPTIONS connection. Since 2026-10-06 its lock is its own: the PORTFOLIO connection
(src/portfolio/connection.py) has a separate lock, so neither side's jobs can make the other
side wait. What makes two locks safe is in src/broker/conn_guard.py — read that first.
"""
from __future__ import annotations

import socket
import time
import threading
from typing import Optional

from ib_insync import IB

from src.broker.conn_guard import BoundIB, ConnLock
from src.core.config import get_settings
from src.core.logger import get_logger

log = get_logger(__name__)

_ib: Optional[IB] = None
_main_loop = None  # The event loop the OPTIONS connection lives on (its own — never shared)
# The OPTIONS connection's lock (re-entrant). NOT shared with the portfolio connection.
_ib_lock = ConnLock("options", lambda: _main_loop)

# IBKR info codes that are NOT errors (farm status notifications)
_INFO_CODES = {
    2103, 2104, 2105, 2106, 2107, 2108, 2119, 2158,
}


def is_port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    """Quick TCP check — is TWS/Gateway listening on this port?"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (ConnectionRefusedError, TimeoutError, OSError):
        return False


def get_ib() -> IB:
    """Return the singleton IB connection if connected, otherwise raise.
    NEVER reconnects — health check job handles that."""
    global _ib
    if _ib is not None and _ib.isConnected():
        return _ib
    raise ConnectionError("IBKR not connected — waiting for health check to reconnect")


def get_ib_lock() -> ConnLock:
    """Return the OPTIONS connection's lock for serializing requests (re-entrant; supports
    `with`, acquire(timeout=..), acquire(blocking=False), release())."""
    return _ib_lock


def ensure_main_event_loop():
    """Set the current thread's event loop to the main IB connection's loop.
    This is critical — ib_insync processes responses via the event loop,
    so ALL threads must use the same loop as the connection.

    When _main_loop is None (startup, or after reconnect() cleared it), reuse
    the current loop ONLY if it's open and we're on the main thread; otherwise
    create a FRESH loop. Without this branch a reconnect driven by the
    APScheduler health-check WORKER thread reused the stale/wedged shared loop,
    and ib.connect()'s run_until_complete raised "This event loop is already
    running" — so the options side never recovered after the nightly 02:00
    gateway auto-restart (the portfolio side did, because its _connect() has
    always called this same guard). Mirrors src/portfolio/connection.py
    :_ensure_event_loop — the half of the fix that commit 813ec6a missed."""
    import asyncio
    global _main_loop
    if _main_loop is not None:
        asyncio.set_event_loop(_main_loop)
        return
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed() or threading.current_thread() is not threading.main_thread():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)


def initial_connect() -> IB:
    """Connect at startup. Only called once from main.py."""
    global _ib
    _ib = _connect(max_retries=5)
    return _ib



def _install_order_account_tag(ib: IB, account: str) -> None:
    """Stamp settings.ibkr.account on every order and what-if this connection sends.

    2026-12-09: a second account (the Scottish Looser partition) appears under the options login.
    IBKR's API has no default account on a multi-account login — an order without Order.account
    is REJECTED (TWS API docs, "Managed accounts" / "Financial advisor orders"). Until now no
    options-side caller set the field (22 placeOrder sites), which was fine with one account.
    Wrapping the instance covers every caller of get_ib(); an order that already names an
    account is left alone; an unset ibkr.account installs nothing (single-account behaviour)."""
    if not account or getattr(ib, "_aot_order_account", None):
        return
    _place, _whatif = ib.placeOrder, ib.whatIfOrder

    def place_order(contract, order):
        if not getattr(order, "account", ""):
            order.account = account
        return _place(contract, order)

    def what_if_order(contract, order):
        if not getattr(order, "account", ""):
            order.account = account
        return _whatif(contract, order)

    ib.placeOrder = place_order
    ib.whatIfOrder = what_if_order
    ib._aot_order_account = account

def _connect(max_retries: int = 3) -> IB:
    """Establish connection to IBKR TWS / Gateway."""
    cfg = get_settings().ibkr

    if not is_port_open(cfg.host, cfg.port):
        raise ConnectionError(
            f"Options Trader TWS not reachable on {cfg.host}:{cfg.port}. "
            f"Is TWS for account {cfg.account} running with API enabled on port {cfg.port}?"
        )

    # This connection gets its OWN fresh loop, on every connect and every reconnect — never the
    # thread's default. At startup both connections are made on the main thread; adopting its
    # default loop here is what put the options and portfolio connections on ONE loop, and that
    # shared loop is the only reason they ever needed one shared lock. See conn_guard.py.
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    ib = BoundIB(_ib_lock, loop)
    _install_order_account_tag(ib, (cfg.account or "").strip())
    ib.errorEvent += _on_error
    ib.disconnectedEvent += _on_disconnected

    log.info("connecting_to_ibkr",
             host=cfg.host, port=cfg.port,
             client_id=cfg.client_id, readonly=cfg.readonly)

    for attempt in range(1, max_retries + 1):
        try:
            # Hold the options lock for the post-connect setup calls so no options job
            # interleaves with them. Re-entrant, so safe if the calling thread holds it.
            with _ib_lock:
                ib.connect(
                    host=cfg.host, port=cfg.port,
                    clientId=cfg.client_id,
                    timeout=cfg.timeout,
                    readonly=cfg.readonly,
                    account=cfg.account or "",
                )
                ib.RequestTimeout = 15
                ib.reqMarketDataType(4)
                ib.sleep(2)

            # Publish the loop this connection lives on (the lock and ensure_main_event_loop
            # point threads at it).
            global _main_loop
            _main_loop = loop

            log.info("ibkr_connected",
                     account=ib.managedAccounts(),
                     readonly=cfg.readonly)
            return ib
        except Exception as e:
            wait = min(5 * (2 ** (attempt - 1)), 30)
            log.warning("ibkr_connect_failed",
                        attempt=attempt, max=max_retries,
                        error=str(e), retry_in=wait)
            if attempt < max_retries:
                try:
                    ib.disconnect()
                except Exception:
                    pass
                time.sleep(wait)
            else:
                raise ConnectionError(
                    f"Failed to connect to IBKR after {max_retries} attempts: {e}"
                ) from e
    raise ConnectionError("Unreachable")


def disconnect() -> None:
    """Gracefully disconnect from IBKR."""
    global _ib
    if _ib and _ib.isConnected():
        _ib.disconnect()
        log.info("ibkr_disconnected")
    _ib = None


def is_connected() -> bool:
    return _ib is not None and _ib.isConnected()


def reconnect() -> IB:
    """Force a fresh reconnection. Only called by health check job."""
    global _ib, _main_loop
    if _ib:
        try:
            _ib.disconnect()
        except Exception:
            pass
    _ib = None
    _main_loop = None  # force fresh event loop on reconnect
    time.sleep(10)  # give IBKR gateway time to release client ID before reconnecting
    _ib = _connect(max_retries=3)
    return _ib


def _on_disconnected() -> None:
    """Socket to the options gateway dropped (its daily 07:00-Lux auto-restart, IBKR's nightly
    reset, a hand restart). Arm an early health-check retry so the trader reconnects within ~30 s
    instead of waiting for the next 5-min check (2026-11-20). Also fires on our own deliberate
    disconnect/reconnect — harmless: the retry finds us connected (or the scheduler stopped)."""
    log.warning("ibkr_socket_disconnected")
    try:
        from src.scheduler.jobs import on_options_disconnected
        on_options_disconnected()
    except Exception as e:
        log.debug("ibkr_disconnect_hook_failed", error=str(e))


def _on_error(reqId: int, errorCode: int, errorString: str, contract) -> None:
    """Handle IBKR error events."""
    if errorCode in _INFO_CODES:
        log.debug("ibkr_farm_status", code=errorCode, msg=errorString)
    elif errorCode < 2000:
        log.debug("ibkr_warning", code=errorCode, msg=errorString)
    else:
        log.error("ibkr_error", code=errorCode, msg=errorString, req_id=reqId)
