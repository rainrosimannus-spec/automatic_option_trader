"""Scottish Looser broker — ONE IBKR connection of its own (client id 21 by default) on the
options gateway's login, bound to the Scottish account.

Isolation rules (2026-12-05):
  * every read of account values / positions / open orders keeps only `cfg.account`;
  * every order carries `order.account = cfg.account` — with two accounts under one login an
    order without it lands wherever the gateway's default points;
  * the connection object is a BoundIB with its own ConnLock and its own event loop (the
    pattern that keeps the options and portfolio connections from colliding — conn_guard.py).
Nothing here imports src.broker.connection, src.strategy.* or the options ledger.
"""
from __future__ import annotations

import asyncio
import math
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from ib_insync import IB, Index, LimitOrder, Option, Stock, util

from src.broker.conn_guard import BoundIB, ConnLock
from src.core.logger import get_logger
from src.scottish.config import ScottishConfig
from src.scottish.rails import Holding, Quote

log = get_logger(__name__)

_INFO_CODES = {2103, 2104, 2105, 2106, 2107, 2108, 2119, 2158}

# 2026-12-09: CBOE index options the trader may use (Rain enabled "Index Options" on the account; the
# probe's XSP what-ifs pass). symbol → (exchange, tradingClass). XSP = Mini-SPX, 1/10 of SPX, cash-settled,
# European — no assignment risk, the natural size for a five-figure account. Quotes of the underlying
# come from the Index contract (delayed-frozen fallback, no CBOE index feed on either login).
INDEX_OPTIONS: dict[str, tuple[str, str]] = {"XSP": ("CBOE", "XSP")}
# 2026-12-15: get_quotes("VIX") built Stock("VIX") -> unqualified -> empty quote; the trader noted "live VIX quote came back empty" twice
INDEX_LEVELS: dict[str, str] = {"VIX": "CBOE", "SPX": "CBOE", "NDX": "NASDAQ", "RUT": "RUSSELL", "VIX3M": "CBOE"}

# Standard strike increments, coarsest-first search picks the finest grid that fits the quote budget.
_STRIKE_INCREMENTS = (0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 50.0, 100.0)


def normalize_moneyness(m: float) -> float:
    """The brain writes 8 for ±8% as readily as 0.08 (2026-12-09 first session: 8 → the whole chain,
    thinned to four strikes, and it could not build a spread). >1 is read as percent; clamp 1%..50%."""
    try:
        m = float(m)
    except (TypeError, ValueError):
        return 0.10
    if m > 1.0:
        m = m / 100.0
    return min(max(m, 0.01), 0.50)


def strike_grid(strikes, spot: float, moneyness: float, budget: int) -> list[float]:
    """Strikes within ±moneyness of spot, thinned to at most `budget` by keeping the finest standard
    increment (0.5, 1, 2.5, 5, 10, 25 …) that fits — so the grid is always a tradeable ladder (a vertical
    needs neighbours), never every Nth strike of the raw union of all expiries' strikes."""
    near = sorted({float(k) for k in strikes if k and abs(float(k) / spot - 1) <= moneyness})
    budget = max(2, int(budget))
    if len(near) <= budget:
        return near
    finer: list[float] = []
    for inc in _STRIKE_INCREMENTS:
        grid = [k for k in near if abs(k / inc - round(k / inc)) < 1e-6]
        if 0 < len(grid) <= budget:
            if finer and len(grid) < budget // 2:
                # the coarser ladder would waste most of the budget (XSP: $1 strikes, no $2.5 ones → a $5 ladder
                # of 9 where 40 fit) → spend it on the finer ladder centred on spot; density beats width
                return sorted(sorted(finer, key=lambda k: abs(k - spot))[:budget])
            return grid
        if grid:
            finer = grid
    step = -(-len(near) // budget)
    return near[::step]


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
    maint_margin: float = 0.0
    excess_liquidity: float = 0.0
    unrealized: float = 0.0
    realized_day: float = 0.0
    currency: str = "USD"
    raw: dict = field(default_factory=dict)


def parse_account_values(vals) -> AccountNumbers:
    """Pure: ib.accountValues() rows (already filtered to one account) → AccountNumbers.
    Base-currency rows win; a tag seen only in one currency is taken as is. PnL tags may be negative."""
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
                          maint_margin=g("MaintMarginReq"), excess_liquidity=g("ExcessLiquidity"),
                          unrealized=g("UnrealizedPnL"), realized_day=g("RealizedPnL"), currency=cur,
                          raw={v.tag: v.value for v in (vals or []) if getattr(v, "currency", "") in ("BASE", "", "USD")})


class ScottishBroker:
    def __init__(self, cfg: ScottishConfig):
        self.cfg = cfg
        self._loop = None
        self.lock = ConnLock("scottish", lambda: self._loop)
        self.ib: Optional[IB] = None
        # read-only market-data connection (see ScottishConfig.quotes_port); None = use self.ib
        self._md_loop = None
        self.md_lock = ConnLock("scottish-md", lambda: self._md_loop)
        self.md: Optional[IB] = None
        self._md_last_try = 0.0

    # ── connection ─────────────────────────────────────────────────────────────────────────
    def port_open(self, timeout: float = 2.0) -> bool:
        try:
            with socket.create_connection((self.cfg.host, self.cfg.port), timeout=timeout):
                return True
        except OSError:
            return False

    def is_connected(self) -> bool:
        return self.ib is not None and self.ib.isConnected()

    def _on_error(self, reqId, errorCode, errorString, contract) -> None:
        if errorCode in _INFO_CODES or errorCode == 10349:   # 10349 = what-if preview chatter on 10.50
            log.debug("scottish_ibkr_info", code=errorCode, msg=errorString)
        elif errorCode < 2000:
            log.warning("scottish_ibkr_warning", code=errorCode, msg=errorString, req_id=reqId)
        else:
            log.error("scottish_ibkr_error", code=errorCode, msg=errorString, req_id=reqId)

    def connect(self, max_retries: int = 3) -> IB:
        if not self.port_open():
            raise ConnectionError(f"gateway not reachable on {self.cfg.host}:{self.cfg.port}")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        ib = BoundIB(self.lock, loop)
        ib.errorEvent += self._on_error
        last: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                ib.connect(host=self.cfg.host, port=self.cfg.port, clientId=self.cfg.client_id,
                           timeout=30, readonly=False, account=self.cfg.account)
                ib.RequestTimeout = 20
                ib.reqMarketDataType(1)          # live where subscribed (same login as the options side: OPRA)
                ib.sleep(1.5)
                self._loop = loop
                self.ib = ib
                managed = list(ib.managedAccounts() or [])
                log.info("scottish_connected", client_id=self.cfg.client_id, managed=managed, account=self.cfg.account)
                if self.cfg.account and self.cfg.account not in managed:
                    log.error("scottish_account_not_under_login", account=self.cfg.account, managed=managed)
                return ib
            except Exception as e:
                last = e
                log.warning("scottish_connect_failed", attempt=attempt, error=str(e) or repr(e))
                time.sleep(3 * attempt)
        raise ConnectionError(f"scottish connect failed: {last}")

    # ── read-only quote connection ─────────────────────────────────────────────────────────
    def quotes_split(self) -> bool:
        return bool(self.cfg.quotes_port) and self.cfg.quotes_port != self.cfg.port

    def quotes_connected(self) -> bool:
        return self.md is not None and self.md.isConnected()

    def connect_quotes(self) -> Optional[IB]:
        """Open the read-only market-data connection; None when not configured or not reachable."""
        if not self.quotes_split():
            return None
        try:
            with socket.create_connection((self.cfg.quotes_host, self.cfg.quotes_port), timeout=2.0):
                pass
        except OSError:
            log.warning("scottish_quotes_gateway_unreachable", host=self.cfg.quotes_host, port=self.cfg.quotes_port)
            return None
        loop = asyncio.new_event_loop()
        md = BoundIB(self.md_lock, loop)
        md.errorEvent += self._on_error
        try:
            md.connect(host=self.cfg.quotes_host, port=self.cfg.quotes_port, clientId=self.cfg.quotes_client_id,
                       timeout=30, readonly=True)
            md.RequestTimeout = 20
            md.reqMarketDataType(1)
            md.sleep(1.0)
        except Exception as e:
            log.warning("scottish_quotes_connect_failed", error=str(e) or repr(e))
            try: md.disconnect()
            except Exception: pass
            return None
        self._md_loop = loop
        self.md = md
        log.info("scottish_quotes_connected", port=self.cfg.quotes_port, client_id=self.cfg.quotes_client_id,
                 login_accounts=list(md.managedAccounts() or []))
        return md

    def ensure_quotes(self) -> None:
        """Health hook: (re)open the quote connection, at most once a minute."""
        if not self.quotes_split() or self.quotes_connected():
            return
        if time.monotonic() - self._md_last_try < 60:
            return
        self._md_last_try = time.monotonic()
        log.warning("scottish_quotes_reconnecting")
        self.connect_quotes()

    def _data(self) -> tuple[IB, ConnLock, bool]:
        """(connection, lock, live) for market-data calls: the read-only quote connection when it is
        configured and up, else the trading connection (delayed data on a user without subscriptions)."""
        if self.quotes_connected():
            return self.md, self.md_lock, True   # type: ignore[return-value]
        if self.quotes_split():
            self.ensure_quotes()
            if self.quotes_connected():
                return self.md, self.md_lock, True   # type: ignore[return-value]
            log.debug("scottish_quotes_fallback_trading_connection")
        return self.require(), self.lock, not self.quotes_split()

    def disconnect(self) -> None:
        for conn in (self.md, self.ib):
            try:
                if conn is not None:
                    conn.disconnect()
            except Exception:
                pass

    def require(self) -> IB:
        if not self.is_connected():
            raise ConnectionError("scottish IBKR not connected")
        return self.ib  # type: ignore[return-value]

    def ping(self, timeout: float = 5.0) -> bool:
        """Round trip to the gateway. isConnected() stays True after a 'connection reset by peer' until the event
        loop is pumped, so a decision could reach placeOrder on a dead socket (2026-12-11 14:47 ET: 'Socket
        disconnect' at the first leg, two orders left unsent). This pumps the loop and proves the socket."""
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
            log.warning("scottish_ping_failed", error=str(e) or repr(e))
            return False

    def reconnect(self, max_retries: int = 2) -> bool:
        try:
            if self.ib is not None:
                self.ib.disconnect()
        except Exception:
            pass
        self.ib = None
        try:
            self.connect(max_retries=max_retries)
            return True
        except Exception as e:
            log.error("scottish_reconnect_failed", error=str(e) or repr(e))
            return False

    def ensure_trading(self) -> bool:
        """Live trading connection or a fresh one; False when the gateway cannot be reached."""
        if self.ping():
            return True
        log.warning("scottish_trading_connection_dead_reconnecting")
        return self.reconnect()

    def find_open_order(self, symbol: str, sec_type: str, right: str, strike: float, expiry: str, action: str) -> Optional[dict]:
        """Our working order for this contract/side at the gateway (after a connection loss mid-placement)."""
        for r in self.open_orders():
            if (r["symbol"] == symbol and r["sec_type"] == sec_type and r["action"] == action
                    and (sec_type != "OPT" or (r["right"] == right and abs(r["strike"] - strike) < 1e-6 and r["expiry"] == expiry))):
                return r
        return None

    def managed_accounts(self) -> list[str]:
        return list(self.require().managedAccounts() or [])

    # ── account-filtered reads ─────────────────────────────────────────────────────────────
    def _own(self, rows):
        a = self.cfg.account
        return [r for r in (rows or []) if not a or getattr(r, "account", a) == a]

    def account_numbers(self) -> AccountNumbers:
        ib = self.require()
        with self.lock:
            vals = self._own(ib.accountValues())
            if not vals:
                try:
                    ib.reqAccountUpdates(True, self.cfg.account)
                    ib.sleep(2)
                except Exception:
                    pass
                vals = self._own(ib.accountValues())
        return parse_account_values(vals)

    def holdings(self) -> list[Holding]:
        ib = self.require()
        out: list[Holding] = []
        with self.lock:
            marks = {}
            for p in self._own(ib.portfolio()):
                marks[p.contract.conId] = (float(p.marketPrice or 0.0), float(p.averageCost or 0.0))
            for p in self._own(ib.positions()):
                c = p.contract
                if int(p.position) == 0:
                    continue
                mark, avg = marks.get(c.conId, (0.0, float(p.avgCost or 0.0)))
                if c.secType == "OPT":
                    avg = avg / 100.0          # IBKR reports option avgCost per contract (premium × 100)
                    out.append(Holding(symbol=c.symbol, quantity=int(p.position), sec_type="OPT", right=c.right,
                                       strike=float(c.strike), expiry=c.lastTradeDateOrContractMonth, mark=mark,
                                       avg_cost=avg))
                elif c.secType in ("STK", "ETF"):
                    out.append(Holding(symbol=c.symbol, quantity=int(p.position), sec_type="STK", mark=mark, avg_cost=avg))
                else:
                    out.append(Holding(symbol=f"{c.symbol}:{c.secType}", quantity=int(p.position), sec_type=c.secType, mark=mark, avg_cost=avg))
        return out

    def open_orders(self) -> list[dict]:
        ib = self.require()
        rows = []
        with self.lock:
            for t in ib.openTrades():
                if self.cfg.account and getattr(t.order, "account", "") not in ("", self.cfg.account):
                    continue
                c = t.contract
                rows.append({"order_id": t.order.orderId, "symbol": c.symbol, "sec_type": c.secType,
                             "right": getattr(c, "right", ""), "strike": float(getattr(c, "strike", 0) or 0),
                             "expiry": getattr(c, "lastTradeDateOrContractMonth", ""), "action": t.order.action,
                             "qty": int(t.order.totalQuantity), "limit": float(t.order.lmtPrice or 0),
                             "status": t.orderStatus.status, "filled": int(t.orderStatus.filled or 0)})
        return rows

    # ── market data (brain tools) ──────────────────────────────────────────────────────────
    def _contract(self, symbol: str, sec_type: str = "STK", right: str = "", strike: float = 0.0, expiry: str = ""):
        sym = symbol.upper()
        idx = INDEX_OPTIONS.get(sym)
        if sec_type == "OPT":
            if idx:
                c = Option(sym, expiry, strike, right, idx[0], currency="USD")
                c.tradingClass = idx[1]
            else:
                c = Option(sym, expiry, strike, right, "SMART", currency="USD")
            c.multiplier = "100"
            return c
        if idx:
            return Index(sym, idx[0], "USD")
        if sym in INDEX_LEVELS:
            return Index(sym, INDEX_LEVELS[sym], "USD")
        return Stock(sym, "SMART", "USD")

    def snapshot_quote(self, contract, wait: float = 3.0) -> Quote:
        """Live snapshot (quote connection); falls back to delayed when the live one stays empty."""
        ib, lock, _ = self._data()
        with lock:
            if not ib.qualifyContracts(contract):
                return Quote()
            # indices have no bid/ask and no live feed on either login → also try delayed-frozen (4)
            for mdt in ((1, 3, 4) if getattr(contract, "secType", "") == "IND" else (1, 3)):
                try:
                    ib.reqMarketDataType(mdt)
                    t = ib.reqMktData(contract, "", False, False)
                    deadline = time.monotonic() + wait
                    while time.monotonic() < deadline:
                        ib.sleep(0.25)
                        if _num(t.bid) or _num(t.ask) or _num(t.last):
                            break
                    ib.cancelMktData(contract)
                    q = Quote(bid=_num(t.bid), ask=_num(t.ask), last=_num(t.last) or _num(t.close))
                    if q.mid:
                        ib.reqMarketDataType(1)
                        return q
                except Exception as e:
                    log.debug("scottish_quote_failed", symbol=getattr(contract, "symbol", "?"), error=str(e))
            ib.reqMarketDataType(1)
        return Quote()

    def quotes(self, symbols: list[str]) -> dict[str, dict]:
        out = {}
        for s in symbols[:12]:
            s = s.upper().strip()
            q = self.snapshot_quote(self._contract(s))
            out[s] = {"bid": q.bid, "ask": q.ask, "last": q.last, "mid": q.mid}
        return out

    def option_quote(self, symbol: str, expiry: str, right: str, strike: float) -> Quote:
        return self.snapshot_quote(self._contract(symbol, "OPT", right, strike, expiry))

    def history(self, symbol: str, days: int = 260) -> list[tuple[str, float]]:
        ib, lock, _ = self._data()
        c = self._contract(symbol.upper())
        with lock:
            if not ib.qualifyContracts(c):
                return []
            dur = f"{min(max(days, 5), 365)} D"
            try:
                bars = ib.reqHistoricalData(c, endDateTime="", durationStr=dur, barSizeSetting="1 day",
                                            whatToShow="TRADES", useRTH=True, formatDate=1, timeout=20)
            except Exception as e:
                log.warning("scottish_history_failed", symbol=symbol, error=str(e))
                return []
        return [(str(b.date), float(b.close)) for b in bars or []]

    def index_level(self, symbol: str = "VIX", exchange: str = "CBOE") -> Optional[float]:
        """CBOE index level: live first, then delayed-frozen (type 4) — neither login subscribes to the
        CBOE index feed (Error 354), and delayed index values are free; the options side does the same."""
        ib, lock, _ = self._data()
        with lock:
            try:
                c = Index(symbol, exchange, "USD")
                if not ib.qualifyContracts(c):
                    return None
                for mdt in (1, 4):
                    ib.reqMarketDataType(mdt)
                    t = ib.reqMktData(c, "", False, False)
                    ib.sleep(3)
                    ib.cancelMktData(c)
                    v = _num(t.last) or _num(t.close) or (_num(t.bid) and _num(t.ask) and (t.bid + t.ask) / 2) or None
                    if v:
                        ib.reqMarketDataType(1)
                        return v
                ib.reqMarketDataType(1)
            except Exception as e:
                log.debug("scottish_index_failed", symbol=symbol, error=str(e))
                try: ib.reqMarketDataType(1)
                except Exception: pass
            return None

    def option_chain(self, symbol: str, min_dte: int, max_dte: int, moneyness_pct: float = 0.10,
                     max_contracts: int = 40, right: str = "", max_expirations: int = 3) -> dict:
        """Expirations in the DTE window and bid/ask for strikes within ±moneyness of spot.
        `right` "C"/"P" (or "" for both) and `max_expirations` 1..3 decide how the quote budget is spent:
        one right × one expiry gives the dense ladder a spread needs; both × three gives ~6 strikes each.
        Index underlyings (INDEX_OPTIONS) use their CBOE chain; stocks/ETFs the SMART one."""
        ib, lock, _ = self._data()
        sym = symbol.upper()
        moneyness = normalize_moneyness(moneyness_pct)
        rights = ("C", "P") if right not in ("C", "P") else (right,)
        n_exp = min(max(int(max_expirations or 3), 1), 3)
        under = self._contract(sym)
        q = self.snapshot_quote(under)
        spot = q.mid or q.last
        if not spot:
            return {"error": f"no quote for {sym}"}
        idx = INDEX_OPTIONS.get(sym)
        with lock:
            try:
                chains = ib.reqSecDefOptParams(under.symbol, "", under.secType, under.conId)
            except Exception as e:
                return {"error": f"chain params failed: {e}"}
            exps, strikes = set(), set()
            for ch in chains or []:
                if idx:
                    if ch.exchange != idx[0] or (ch.tradingClass or "") not in ("", idx[1]):
                        continue
                elif ch.exchange != "SMART":
                    continue
                exps.update(ch.expirations or [])
                strikes.update(ch.strikes or [])
        today = datetime.utcnow().date()
        def dte(e):
            return (datetime.strptime(e, "%Y%m%d").date() - today).days
        picked_exps = sorted(e for e in exps if min_dte <= dte(e) <= max_dte)[:n_exp]
        if not picked_exps:
            return {"symbol": sym, "spot": round(spot, 2), "expirations": [],
                    "note": f"no expirations {min_dte}..{max_dte} days out"}
        budget = max(2, max_contracts // (len(picked_exps) * len(rights)))
        near = strike_grid(strikes, spot, moneyness, budget)
        out = {"symbol": sym, "spot": round(spot, 2), "moneyness_used": moneyness, "expirations": [],
               "note": (f"bid/ask per contract (multiplier 100); {'CBOE index options, cash-settled' if idx else 'SMART-routed'}; "
                        f"grid thinned to ≤{budget} strikes per expiry/right — ask for one right and max_expirations 1 "
                        f"for a dense ladder")}
        for e in picked_exps:
            row = {"expiry": e, "dte": dte(e), "strikes": []}
            contracts = [self._contract(sym, "OPT", r, k, e) for k in near for r in rights]
            with lock:
                ib.qualifyContracts(*contracts)
                live = [(c, ib.reqMktData(c, "", False, False)) for c in contracts if c.conId]
                ib.sleep(4)
                for c, t in live:
                    try: ib.cancelMktData(c)
                    except Exception: pass
                    row["strikes"].append({"strike": float(c.strike), "right": c.right, "bid": _num(t.bid), "ask": _num(t.ask),
                                           "last": _num(t.last) or _num(t.close)})          # stage 2: outside RTH only last/close exist
            out["expirations"].append(row)
        return out

    # ── instrument eligibility ─────────────────────────────────────────────────────────────
    def stock_type(self, symbol: str) -> str:
        """IBKR ContractDetails.stockType ("COMMON", "ETF", ...) for a US stock; "" when unknown. Cached."""
        cache = self.__dict__.setdefault("_stock_type_cache", {})
        sym = symbol.upper()
        if sym in cache:
            return cache[sym]
        ib = self.require()
        st = ""
        try:
            with self.lock:
                c = self._contract(sym)
                if ib.qualifyContracts(c):
                    cds = ib.reqContractDetails(c)
                    st = str(getattr(cds[0], "stockType", "") or "") if cds else ""
        except Exception as e:
            log.debug("scottish_stock_type_failed", symbol=sym, error=str(e))
        cache[sym] = st
        return st

    def etf_block_reason(self, symbol: str, action: str, sec_type: str) -> str:
        """2026-12-09: the Scottish account is a MiFID "Retail" client; US ETF SHARES have no KID and the
        gateway rejects the buy (Error 201 "No Trading Permission, Customer Ineligible" — seen on the SPY
        what-if). Options on ETFs are fine. Returns the reason to refuse, or ""."""
        if sec_type != "STK" or action != "BUY":
            return ""
        if self.stock_type(symbol) == "ETF":
            return f"{symbol.upper()} is an ETF: shares cannot be bought in this account (EU PRIIPs rule, no KID); options on it are allowed"
        return ""

    # ── orders ─────────────────────────────────────────────────────────────────────────────
    def place_limit(self, symbol: str, action: str, quantity: int, limit_price: float, *, sec_type: str = "STK",
                    right: str = "", strike: float = 0.0, expiry: str = ""):
        """LIMIT / DAY / RTH, stamped with the Scottish account. Returns the ib_insync Trade or None."""
        ib = self.require()
        if not self.cfg.account:
            raise RuntimeError("refusing to place an order: scottish.account is empty")
        self.last_reject_reason = ""
        why = self.etf_block_reason(symbol, action, sec_type)
        if why:
            self.last_reject_reason = why
            log.error("scottish_etf_blocked", symbol=symbol, reason=why)
            return None
        c = self._contract(symbol, sec_type, right, strike, expiry)
        with self.lock:
            if not ib.qualifyContracts(c):
                log.error("scottish_qualify_failed", symbol=symbol, sec_type=sec_type, right=right, strike=strike, expiry=expiry)
                self.last_reject_reason = "contract did not qualify"
                return None
            order = LimitOrder(action, quantity, round(limit_price, 2))
            order.account = self.cfg.account
            order.tif = "DAY"
            order.outsideRth = False
            log.info("scottish_placing", symbol=symbol, sec_type=sec_type, right=right, strike=strike, expiry=expiry,
                     action=action, qty=quantity, limit=round(limit_price, 2), account=self.cfg.account)
            trade = ib.placeOrder(c, order)
            ib.sleep(1.5)
            st = trade.orderStatus.status
            if st in ("Cancelled", "Inactive"):
                msg = trade.log[-1].message if trade.log else ""
                log.error("scottish_order_rejected", symbol=symbol, status=st, reason=msg[:200])
                return None
            return trade

    def modify_limit(self, trade, new_price: float):
        ib = self.require()
        with self.lock:
            trade.order.lmtPrice = round(new_price, 2)
            trade.order.account = self.cfg.account
            ib.placeOrder(trade.contract, trade.order)
            ib.sleep(0.5)

    def cancel(self, trade) -> None:
        ib = self.require()
        with self.lock:
            try:
                ib.cancelOrder(trade.order)
                ib.sleep(0.5)
            except Exception as e:
                log.warning("scottish_cancel_failed", error=str(e))

    def cancel_all_own(self) -> int:
        ib = self.require()
        n = 0
        with self.lock:
            for t in ib.openTrades():
                if getattr(t.order, "account", "") in ("", self.cfg.account):
                    try:
                        ib.cancelOrder(t.order); n += 1
                    except Exception:
                        pass
            ib.sleep(1)
        return n

    def wait_fill(self, trade, secs: float) -> tuple[str, int, float, float]:
        """(status, filled_qty, avg_price, commission) after waiting up to `secs`."""
        ib = self.require()
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            ib.sleep(0.5)
            if trade.orderStatus.status in ("Filled", "Cancelled", "Inactive", "ApiCancelled"):
                break
        st = trade.orderStatus.status
        filled = int(trade.orderStatus.filled or 0)
        avg = float(trade.orderStatus.avgFillPrice or 0.0)
        comm = 0.0
        for f in trade.fills or []:
            try:
                comm += float(f.commissionReport.commission or 0.0)
            except Exception:
                pass
        return st, filled, avg, comm
