"""Rumor live broker — ONE IBKR connection of its own on the Rumor sub-account's gateway (rumor.port,
default 4004, client id rumor.client_id), bound to rumor.account. Built 2026-12-12 while the account is
still an application at IBKR; the engine keeps paper fills until `rumor.dry_run` is false AND this
connection is up.

Modes (decided by the engine, see RumorEngine.exec_mode):
  paper   — no account configured, or no gateway: fills simulated on real quotes (the dry run so far);
  shadow  — account configured, dry_run true, gateway up: real account numbers are read and every order
            the engine WOULD send is journaled ("would send …"), fills stay paper;
  live    — dry_run false: orders go to IBKR, fills/commissions come back from IBKR.

Isolation rules (same as Scottish, 2026-12-05):
  * every read of account values / positions / open orders keeps only `cfg.account`;
  * every order carries `order.account = cfg.account` and refuses to go out when it is empty;
  * own BoundIB + ConnLock + event loop (src/broker/conn_guard.py), nothing shared with the options,
    portfolio or Scottish connections; nothing here imports src.broker.connection/orders/account.
  * ETF SHARES are blocked (EU PRIIPs/KID: the options login cannot buy SPY shares either — Scottish
    found this 2026-12-09); the SPY beta hedge therefore stays a paper leg until a PRIIPs-free
    instrument (XSP options / MES) is wired.
"""
from __future__ import annotations

import asyncio
import math
import socket
import time
from dataclasses import dataclass, field
from typing import Optional

from ib_insync import IB, LimitOrder, Stock

from src.broker.conn_guard import BoundIB, ConnLock
from src.core.logger import get_logger
from src.rumor.config import RumorConfig

log = get_logger(__name__)

_INFO_CODES = {2103, 2104, 2105, 2106, 2107, 2108, 2119, 2158}
_DONE = ("Filled", "Cancelled", "Inactive", "ApiCancelled")


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return f if not math.isnan(f) and f > 0 else None
    except (TypeError, ValueError):
        return None


@dataclass
class AccountNumbers:
    nlv: float = 0.0
    cash: float = 0.0
    buying_power: float = 0.0
    excess_liquidity: float = 0.0
    unrealized: float = 0.0
    realized_day: float = 0.0
    currency: str = "USD"
    at: float = 0.0                                # time.time() of the read


def parse_account_values(vals) -> AccountNumbers:
    """Pure: ib.accountValues() rows (already filtered to one account) → AccountNumbers. Base-currency rows win."""
    pick: dict[str, float] = {}
    rank: dict[str, int] = {}
    cur = "USD"
    for v in vals or []:
        try:
            f = float(v.value)
        except (TypeError, ValueError):
            continue
        if math.isnan(f):
            continue
        r = 0 if v.currency in ("BASE", "") else 1
        if v.tag not in pick or r < rank[v.tag]:
            pick[v.tag], rank[v.tag] = f, r
        if v.tag == "NetLiquidation" and v.currency not in ("BASE", ""):
            cur = v.currency
    g = lambda t: float(pick.get(t, 0.0))
    return AccountNumbers(nlv=g("NetLiquidation"), cash=g("TotalCashValue"), buying_power=g("BuyingPower"),
                          excess_liquidity=g("ExcessLiquidity"), unrealized=g("UnrealizedPnL"), realized_day=g("RealizedPnL"),
                          currency=cur, at=time.time())


@dataclass
class Fill:
    status: str                                    # Filled | Partial | Unfilled | Rejected | Blocked | Error
    filled: int = 0
    avg_price: float = 0.0
    commission: float = 0.0                        # from IBKR commission reports; 0 when not (yet) reported
    order_ids: list = field(default_factory=list)
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.filled > 0 and self.avg_price > 0


@dataclass
class Position:
    symbol: str
    quantity: int                                  # signed
    avg_cost: float = 0.0
    mark: float = 0.0


class RumorBroker:
    def __init__(self, cfg: RumorConfig):
        self.cfg = cfg
        self._loop = None
        self.lock = ConnLock("rumor-exec", lambda: self._loop)
        self.ib: Optional[IB] = None
        self._numbers: Optional[AccountNumbers] = None
        self._stock_type: dict[str, str] = {}
        self.last_reject_reason = ""

    # ── connection ─────────────────────────────────────────────────────────────────────────
    def port_open(self, timeout: float = 2.0) -> bool:
        try:
            with socket.create_connection((self.cfg.host, self.cfg.port), timeout=timeout):
                return True
        except OSError:
            return False

    def is_connected(self) -> bool:
        try:
            return self.ib is not None and self.ib.isConnected()
        except Exception:
            return False

    def _on_error(self, reqId, errorCode, errorString, contract) -> None:
        if errorCode in _INFO_CODES or errorCode == 10349:
            log.debug("rumor_ibkr_info", code=errorCode, msg=errorString)
        elif errorCode < 2000:
            log.warning("rumor_ibkr_warning", code=errorCode, msg=errorString, req_id=reqId)
        else:
            log.error("rumor_ibkr_error", code=errorCode, msg=errorString, req_id=reqId)

    def connect(self, max_retries: int = 3) -> IB:
        if not self.cfg.account.strip():
            raise RuntimeError("rumor.account is empty — the execution link is only for the Rumor sub-account")
        if not self.port_open():
            raise ConnectionError(f"gateway not reachable on {self.cfg.host}:{self.cfg.port}")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        ib = BoundIB(self.lock, loop)
        ib.errorEvent += self._on_error
        last: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                with self.lock:
                    ib.connect(host=self.cfg.host, port=self.cfg.port, clientId=self.cfg.client_id, timeout=30,
                               readonly=False, account=self.cfg.account)
                    ib.RequestTimeout = 20
                    ib.reqMarketDataType(3)        # this login has no data subscriptions; quotes come from Quotes (:4002 / FMP)
                    ib.sleep(1.5)
                    managed = list(ib.managedAccounts() or [])
                self.ib = ib
                log.info("rumor_exec_connected", client_id=self.cfg.client_id, port=self.cfg.port, managed=managed, account=self.cfg.account)
                if self.cfg.account not in managed:
                    log.error("rumor_account_not_under_login", account=self.cfg.account, managed=managed)
                return ib
            except Exception as e:
                last = e
                log.warning("rumor_exec_connect_failed", attempt=attempt, error=str(e) or repr(e))
                time.sleep(3 * attempt)
        raise ConnectionError(f"rumor exec connect failed: {last}")

    def disconnect(self) -> None:
        try:
            if self.ib is not None:
                with self.lock:
                    self.ib.disconnect()
        except Exception:
            pass
        self.ib = None

    def require(self) -> IB:
        if not self.is_connected():
            raise ConnectionError("rumor execution link not connected")
        return self.ib  # type: ignore[return-value]

    def ping(self, timeout: float = 5.0) -> bool:
        """Round trip; isConnected() lies after a reset until the loop is pumped (Scottish 2026-12-11)."""
        if not self.is_connected():
            return False
        ib = self.ib
        try:
            with self.lock:
                old = ib.RequestTimeout
                ib.RequestTimeout = timeout
                try:
                    ib.reqCurrentTime()
                finally:
                    ib.RequestTimeout = old
            return ib.isConnected()
        except Exception as e:
            log.warning("rumor_exec_ping_failed", error=str(e) or repr(e))
            return False

    def reconnect(self, max_retries: int = 2) -> bool:
        self.disconnect()
        try:
            self.connect(max_retries=max_retries)
            return True
        except Exception as e:
            log.error("rumor_exec_reconnect_failed", error=str(e) or repr(e))
            return False

    def ensure_trading(self) -> bool:
        if self.ping():
            return True
        if not self.port_open():
            return False
        log.warning("rumor_exec_link_dead_reconnecting")
        return self.reconnect()

    # ── account-filtered reads ─────────────────────────────────────────────────────────────
    def _own(self, rows):
        a = self.cfg.account
        return [r for r in (rows or []) if not a or getattr(r, "account", a) == a]

    def managed_accounts(self) -> list[str]:
        with self.lock:
            return list(self.require().managedAccounts() or [])

    def account_numbers(self, max_age: float = 20.0) -> Optional[AccountNumbers]:
        """NLV / cash of the Rumor account, cached `max_age` seconds; None when the link is down."""
        if self._numbers is not None and time.time() - self._numbers.at < max_age:
            return self._numbers
        if not self.is_connected():
            return None
        ib = self.ib
        try:
            with self.lock:
                vals = self._own(ib.accountValues())
                if not vals:
                    ib.reqAccountUpdates(True, self.cfg.account)
                    ib.sleep(2)
                    vals = self._own(ib.accountValues())
            n = parse_account_values(vals)
            if n.nlv > 0:
                self._numbers = n
            return n if n.nlv > 0 else self._numbers
        except Exception as e:
            log.warning("rumor_account_read_failed", error=str(e)[:160])
            return self._numbers

    def positions(self) -> list[Position]:
        ib = self.require()
        out: list[Position] = []
        with self.lock:
            marks = {p.contract.conId: float(p.marketPrice or 0.0) for p in self._own(ib.portfolio())}
            for p in self._own(ib.positions()):
                c = p.contract
                if int(p.position) == 0 or c.secType not in ("STK", "ETF"):
                    continue
                out.append(Position(symbol=c.symbol, quantity=int(p.position), avg_cost=float(p.avgCost or 0.0), mark=marks.get(c.conId, 0.0)))
        return out

    def open_orders(self) -> list[dict]:
        ib = self.require()
        rows = []
        with self.lock:
            for t in ib.openTrades():
                if getattr(t.order, "account", "") not in ("", self.cfg.account):
                    continue
                rows.append({"order_id": t.order.orderId, "symbol": t.contract.symbol, "action": t.order.action,
                             "qty": int(t.order.totalQuantity), "limit": float(t.order.lmtPrice or 0),
                             "status": t.orderStatus.status, "filled": int(t.orderStatus.filled or 0)})
        return rows

    # ── instruments ────────────────────────────────────────────────────────────────────────
    def stock_type(self, symbol: str) -> str:
        """IBKR stockType (COMMON / ETF / ADR / …), cached; '' when unknown."""
        if symbol in self._stock_type:
            return self._stock_type[symbol]
        kind = ""
        try:
            ib = self.require()
            with self.lock:
                cds = ib.reqContractDetails(Stock(symbol, "SMART", "USD"))
            kind = (cds[0].stockType or "").upper() if cds else ""
        except Exception as e:
            log.debug("rumor_stock_type_failed", symbol=symbol, error=str(e)[:120])
        if kind:
            self._stock_type[symbol] = kind
        return kind

    def block_reason(self, symbol: str) -> str:
        kind = self.stock_type(symbol)
        if kind in ("ETF", "ETN", "ETC", "FUND"):
            return f"{symbol} is an {kind}: shares not tradable on this account (EU PRIIPs/KID)"
        return ""

    # ── orders ─────────────────────────────────────────────────────────────────────────────
    def execute(self, symbol: str, action: str, quantity: int, limit_price: float, wait: float = 20.0) -> Fill:
        """Marketable LIMIT / DAY / RTH stamped with the Rumor account; waits up to `wait` s; a partial fill
        cancels the remainder and reports what filled; commission from IBKR's reports when they arrived."""
        if not self.cfg.account.strip():
            return Fill("Blocked", reason="rumor.account is empty")
        if quantity < 1 or not limit_price or limit_price <= 0:
            return Fill("Blocked", reason="bad quantity/price")
        if action not in ("BUY", "SELL"):
            return Fill("Blocked", reason=f"bad action {action}")
        why = self.block_reason(symbol)
        if why:
            self.last_reject_reason = why
            log.error("rumor_order_blocked", symbol=symbol, reason=why)
            return Fill("Blocked", reason=why)
        try:
            ib = self.require()
        except ConnectionError as e:
            return Fill("Error", reason=str(e))
        c = Stock(symbol, "SMART", "USD")
        try:
            with self.lock:
                if not ib.qualifyContracts(c):
                    log.error("rumor_qualify_failed", symbol=symbol)
                    return Fill("Rejected", reason="contract did not qualify")
                order = LimitOrder(action, int(quantity), round(float(limit_price), 2))
                order.account = self.cfg.account
                order.tif = "DAY"
                order.outsideRth = False
                log.info("rumor_placing", symbol=symbol, action=action, qty=quantity, limit=round(limit_price, 2), account=self.cfg.account)
                trade = ib.placeOrder(c, order)
                ib.sleep(1.0)
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline and trade.orderStatus.status not in _DONE:
                    ib.sleep(0.5)
                st = trade.orderStatus.status
                if st not in _DONE:
                    try:
                        ib.cancelOrder(trade.order)
                        ib.sleep(1.5)
                    except Exception as e:
                        log.warning("rumor_cancel_failed", order_id=trade.order.orderId, error=str(e)[:120])
                    st = trade.orderStatus.status
                filled = int(trade.orderStatus.filled or 0)
                avg = float(trade.orderStatus.avgFillPrice or 0.0)
                comm = 0.0
                for f in trade.fills or []:
                    try:
                        comm += float(f.commissionReport.commission or 0.0)
                    except Exception:
                        pass
                ids = [trade.order.orderId]
            if filled <= 0:
                msg = trade.log[-1].message if trade.log else ""
                status = "Rejected" if st in ("Inactive", "Cancelled") and msg and "cancel" not in msg.lower() else "Unfilled"
                log.warning("rumor_order_unfilled", symbol=symbol, action=action, qty=quantity, status=st, reason=msg[:160])
                return Fill(status, 0, 0.0, comm, ids, reason=msg[:200])
            status = "Filled" if filled >= quantity else "Partial"
            log.info("rumor_filled", symbol=symbol, action=action, filled=filled, of=quantity, avg=avg, commission=comm, status=status)
            return Fill(status, filled, avg, comm, ids)
        except Exception as e:
            log.error("rumor_order_error", symbol=symbol, action=action, error=str(e) or repr(e))
            return Fill("Error", reason=(str(e) or repr(e))[:200])

    def cancel_all_own(self) -> int:
        ib = self.require()
        n = 0
        with self.lock:
            for t in ib.openTrades():
                if getattr(t.order, "account", "") in ("", self.cfg.account):
                    try:
                        ib.cancelOrder(t.order)
                        n += 1
                    except Exception:
                        pass
            ib.sleep(1)
        return n
