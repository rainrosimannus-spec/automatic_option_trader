"""Real-time quotes for Rumor: a READ-ONLY ib_insync connection to the options gateway (the company's market data;
same pattern as the Scottish quote split, own client id), FMP as fallback (regular + pre/after-market quotes).
Also the IBKR market scanners (pre-market movers, unusual option volume) as an extra public signal source."""
from __future__ import annotations

import asyncio
import math
from datetime import datetime
import socket
import time
from dataclasses import dataclass
from typing import Optional

import requests

from src.core.logger import get_logger
from src.rumor.config import RumorConfig

log = get_logger(__name__)


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return f if not math.isnan(f) and f > 0 else None
    except (TypeError, ValueError):
        return None


@dataclass
class Q:
    bid: Optional[float] = None
    ask: Optional[float] = None
    last: Optional[float] = None
    volume: Optional[float] = None
    source: str = ""

    @property
    def mid(self) -> Optional[float]:
        if self.bid and self.ask:
            return (self.bid + self.ask) / 2
        return self.last

    @property
    def ok(self) -> bool:
        return bool(self.mid)


class Quotes:
    def __init__(self, cfg: RumorConfig):
        self.cfg = cfg
        self.ib = None
        self.lock = None
        self._loop = None
        self._last_try = 0.0
        self._tickers: dict[str, object] = {}

    # ── IBKR read-only ─────────────────────────────────────────────
    def connect(self):
        if not self.cfg.quotes_port:
            return None
        self._last_try = time.time()
        try:
            with socket.create_connection((self.cfg.quotes_host, self.cfg.quotes_port), timeout=2.0):
                pass
        except OSError:
            log.warning("rumor_quotes_gateway_unreachable", port=self.cfg.quotes_port)
            return None
        try:
            from src.broker.conn_guard import BoundIB, ConnLock
            loop = asyncio.new_event_loop()
            self.lock = ConnLock("rumor-md", loop) if self.lock is None else self.lock
            ib = BoundIB(self.lock, loop)
            with self.lock:
                ib.connect(host=self.cfg.quotes_host, port=self.cfg.quotes_port, clientId=self.cfg.quotes_client_id, timeout=30, readonly=True)
                ib.reqMarketDataType(1)
            self.ib, self._loop = ib, loop
            log.info("rumor_quotes_connected", port=self.cfg.quotes_port, client_id=self.cfg.quotes_client_id)
            return ib
        except Exception as e:
            log.warning("rumor_quotes_connect_failed", error=str(e)[:200])
            return None

    def connected(self) -> bool:
        try:
            return self.ib is not None and self.ib.isConnected()
        except Exception:
            return False

    def ensure(self) -> None:
        if not self.connected() and time.time() - self._last_try > 60:
            self.connect()

    def disconnect(self) -> None:
        try:
            if self.ib is not None:
                with self.lock:
                    self.ib.disconnect()
        except Exception:
            pass
        self.ib = None

    def _ib_quote(self, symbol: str, wait: float = 2.0) -> Q:
        from ib_insync import Stock
        ib = self.ib
        try:
            with self.lock:
                t = self._tickers.get(symbol)
                if t is None:
                    c = Stock(symbol, "SMART", "USD")
                    if not ib.qualifyContracts(c):
                        return Q()
                    t = ib.reqMktData(c, "", False, False)
                    self._tickers[symbol] = t
                    deadline = time.monotonic() + wait
                    while time.monotonic() < deadline and not (_num(t.bid) or _num(t.last)):
                        ib.sleep(0.2)
                else:
                    ib.sleep(0.05)
                return Q(_num(t.bid), _num(t.ask), _num(t.last) or _num(t.close), _num(t.volume), "ibkr")
        except Exception as e:
            log.debug("rumor_ib_quote_failed", symbol=symbol, error=str(e)[:120])
            return Q()

    def release(self, symbol: str) -> None:
        t = self._tickers.pop(symbol, None)
        if t is not None and self.connected():
            try:
                with self.lock:
                    self.ib.cancelMktData(t.contract)
            except Exception:
                pass

    # ── FMP fallback ─────────────────────────────────────────────────
    def _fmp_quote(self, symbol: str) -> Q:
        try:
            from src.core.config import get_settings
            key = (get_settings().raw.get("fmp", {}) or {}).get("api_key", "")
            r = requests.get("https://financialmodelingprep.com/stable/aftermarket-quote", params={"symbol": symbol, "apikey": key}, timeout=6)
            rows = r.json() if r.status_code == 200 else []
            if rows:
                q = rows[0]
                bid, ask = _num(q.get("bidPrice")), _num(q.get("askPrice"))
                if bid and ask:
                    return Q(bid, ask, None, _num(q.get("volume")), "fmp_after")
            r = requests.get("https://financialmodelingprep.com/stable/quote-short", params={"symbol": symbol, "apikey": key}, timeout=6)
            rows = r.json() if r.status_code == 200 else []
            if rows:
                px = _num(rows[0].get("price"))
                return Q(None, None, px, _num(rows[0].get("volume")), "fmp")
        except Exception as e:
            log.debug("rumor_fmp_quote_failed", symbol=symbol, error=str(e)[:120])
        return Q()

    def quote(self, symbol: str) -> Q:
        """FMP first: both IBKR logins serve only DELAYED US stock data to the API (probe 2026-12-10, mdt 1 = NaN), while FMP's
        quote is real-time. The IBKR link stays for scanners and live OPRA option volumes."""
        if self.cfg.use_ibkr_stock_quotes:
            self.ensure()
            if self.connected():
                q = self._ib_quote(symbol)
                if q.ok:
                    return q
        return self._fmp_quote(symbol)

    def fmp_full_quote(self, symbol: str) -> Optional[dict]:
        try:
            from src.core.config import get_settings
            key = (get_settings().raw.get("fmp", {}) or {}).get("api_key", "")
            r = requests.get("https://financialmodelingprep.com/stable/quote", params={"symbol": symbol, "apikey": key}, timeout=6)
            rows = r.json() if r.status_code == 200 else []
            return rows[0] if rows else None
        except Exception:
            return None

    def option_volume_split(self, symbol: str, wait: float = 3.0) -> tuple[Optional[float], Optional[float]]:
        """Live call vs put volume on the front expiry, strikes within ±8% of spot (OPRA is live on the options login)."""
        if not self.connected():
            return None, None
        try:
            from ib_insync import Option, Stock
            fq = self.fmp_full_quote(symbol)
            spot = float((fq or {}).get("price") or 0)
            if spot <= 0:
                return None, None
            with self.lock:
                c = Stock(symbol, "SMART", "USD")
                if not self.ib.qualifyContracts(c):
                    return None, None
                params = [p for p in self.ib.reqSecDefOptParams(c.symbol, "", c.secType, c.conId) if p.exchange == "SMART"]
                if not params:
                    return None, None
                p = params[0]
                today = datetime.utcnow().strftime("%Y%m%d")
                exps = sorted(e for e in p.expirations if e >= today)
                if not exps:
                    return None, None
                strikes = [s for s in sorted(p.strikes) if abs(s - spot) / spot <= 0.08][:14]
                opts = [Option(symbol, exps[0], s, r, "SMART", tradingClass=p.tradingClass) for s in strikes for r in ("C", "P")]
                opts = [o for o in self.ib.qualifyContracts(*opts) if o.conId]
                tks = [self.ib.reqMktData(o, "", False, False) for o in opts]
                self.ib.sleep(wait)
                cv = sum((t.volume or 0) for o, t in zip(opts, tks) if o.right == "C" and t.volume == t.volume)
                pv = sum((t.volume or 0) for o, t in zip(opts, tks) if o.right == "P" and t.volume == t.volume)
                for o in opts:
                    self.ib.cancelMktData(o)
            return float(cv), float(pv)
        except Exception as e:
            log.debug("rumor_option_split_failed", symbol=symbol, error=str(e)[:160])
            return None, None

    # ── IBKR scanners as a public signal source ──────────────────────────
    def scanner(self, code: str, location: str = "STK.US.MAJOR", n: int = 25) -> list[dict]:
        """TOP_PERC_GAIN / TOP_PERC_LOSE / HOT_BY_VOLUME / OPT_VOLUME_MOST_ACTIVE ... from IBKR; [] when unavailable."""
        if not self.connected():
            return []
        try:
            from ib_insync import ScannerSubscription
            sub = ScannerSubscription(instrument="STK", locationCode=location, scanCode=code, numberOfRows=n, abovePrice=5.0, aboveVolume=200000)
            with self.lock:
                rows = self.ib.reqScannerData(sub, [], [])
            return [{"rank": r.rank, "symbol": r.contractDetails.contract.symbol} for r in rows or []]
        except Exception as e:
            log.debug("rumor_scanner_failed", code=code, error=str(e)[:160])
            return []
