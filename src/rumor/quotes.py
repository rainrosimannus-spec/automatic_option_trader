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


def in_rth(now: Optional[datetime] = None) -> bool:
    """09:30–16:00 ET on a weekday (no holiday calendar: a holiday only means the stricter RTH check runs on a closed market)."""
    import pytz
    t = now or datetime.now(pytz.timezone("US/Eastern"))
    if t.tzinfo is None:
        t = pytz.utc.localize(t).astimezone(pytz.timezone("US/Eastern"))
    return t.weekday() < 5 and (9, 30) <= (t.hour, t.minute) < (16, 0)


def sanitize_quote(bid: Optional[float], ask: Optional[float], last: Optional[float], max_spread_bp: float = 40.0,
                   max_dev_pct: float = 0.015, rth: bool = True) -> tuple[Optional[float], Optional[float]]:
    """Drop a bid/ask that cannot be a live two-sided market: crossed, wider than max_spread_bp, or (in RTH, when a last trade is
    known) a mid further than max_dev_pct from the last trade. 2026-12-14: FMP's aftermarket bid/ask lingers from the pre-market
    into the first RTH minutes and printed stops 5–9% outside the day's range (INCY 127.85 on a 118 high, BKR 43.66 on a 44.55 low)."""
    if not bid or not ask or bid <= 0 or ask <= 0 or ask < bid:
        return None, None
    mid = (bid + ask) / 2
    if (ask - bid) / mid * 1e4 > max_spread_bp:
        return None, None
    if rth and last and last > 0 and abs(mid - last) / last > max_dev_pct:
        return None, None
    return bid, ask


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
            self._loop = loop
            if self.lock is None:
                self.lock = ConnLock("rumor-md", lambda: self._loop)       # a GETTER (the loop object itself raised ibkr_lock_pin_failed on every take)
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
            bid = ask = vol = None
            if rows:
                q = rows[0]
                bid, ask, vol = _num(q.get("bidPrice")), _num(q.get("askPrice")), _num(q.get("volume"))
            # the last trade is read every time: it is the mark, and the bid/ask is only kept when it agrees with it
            r = requests.get("https://financialmodelingprep.com/stable/quote-short", params={"symbol": symbol, "apikey": key}, timeout=6)
            rows = r.json() if r.status_code == 200 else []
            px = _num(rows[0].get("price")) if rows else None
            vol = vol or (_num(rows[0].get("volume")) if rows else None)
            bid, ask = sanitize_quote(bid, ask, px, self.cfg.quote_max_spread_bp, self.cfg.quote_max_dev_pct, rth=in_rth())
            if (bid and ask) or px:
                return Q(bid, ask, px, vol, "fmp_after" if bid else "fmp")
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

    def iv_surface(self, symbol: str, wait: float = 3.0) -> Optional[dict]:
        """ATM implied vol on the front expiry (≥ 2 days out) and the next expiry ≥ 21 days after it, plus the 5%-OTM put−call IV skew
        on the back expiry — from IBKR's model greeks (available after hours too). None when the link or the chain is missing."""
        if not self.connected():
            return None
        try:
            from ib_insync import Option, Stock
            fq = self.fmp_full_quote(symbol)
            spot = float((fq or {}).get("price") or 0)
            if spot <= 0:
                return None
            with self.lock:
                c = Stock(symbol, "SMART", "USD")
                if not self.ib.qualifyContracts(c):
                    return None
                params = [p for p in self.ib.reqSecDefOptParams(c.symbol, "", c.secType, c.conId) if p.exchange == "SMART"]
                if not params:
                    return None
                p = params[0]
                today = datetime.utcnow().date()
                exps = sorted(e for e in p.expirations if (datetime.strptime(e, "%Y%m%d").date() - today).days >= 2)
                if not exps:
                    return None
                front = exps[0]
                fd = datetime.strptime(front, "%Y%m%d").date()
                backs = [e for e in exps if (datetime.strptime(e, "%Y%m%d").date() - fd).days >= 21]
                if not backs:
                    return None
                back = backs[0]
                # the per-expiry strike sets (the chain's union holds strikes a weekly does not list)
                listed: dict[str, dict[tuple[float, str], object]] = {}
                cache = self.__dict__.setdefault("_chain_cache", {})
                for e in (front, back):
                    ck = (symbol, e, today.isoformat())
                    if ck not in cache:                                   # the strike set of an expiry does not change intraday: one read per day
                        cds = self.ib.reqContractDetails(Option(symbol, e, exchange="SMART", tradingClass=p.tradingClass))
                        cache[ck] = {(cd.contract.strike, cd.contract.right): cd.contract for cd in cds}
                        for k in [k for k in cache if k[2] != today.isoformat()]:
                            del cache[k]
                    listed[e] = cache[ck]
                def pick(e, target, right):
                    ks = sorted({k for k, r in listed[e] if r == right}, key=lambda k: abs(k - target))
                    return listed[e][(ks[0], right)] if ks else None
                atm_f = min({k for k, _ in listed[front]}, key=lambda k: abs(k - spot), default=None)
                atm_b = min({k for k, _ in listed[back]}, key=lambda k: abs(k - spot), default=None)
                if atm_f is None or atm_b is None:
                    return None
                opts = [pick(front, atm_f, "C"), pick(front, atm_f, "P"), pick(back, atm_b, "C"), pick(back, atm_b, "P"), pick(back, spot * 0.95, "P"), pick(back, spot * 1.05, "C")]
                if any(o is None for o in opts):
                    return None
                tks = [self.ib.reqMktData(o, "106", False, False) for o in opts]
                self.ib.sleep(wait)
                ivs = []
                for t in tks:
                    mg = t.modelGreeks
                    iv = getattr(mg, "impliedVol", None) if mg else None
                    if iv is None or iv != iv or iv <= 0:
                        iv = t.impliedVolatility if t.impliedVolatility == t.impliedVolatility and (t.impliedVolatility or 0) > 0 else None
                    ivs.append(iv)
                for o in opts:
                    self.ib.cancelMktData(o)
            def avg(a, b):
                v = [x for x in (a, b) if x]
                return sum(v) / len(v) if v else None
            iv_front, iv_back = avg(ivs[0], ivs[1]), avg(ivs[2], ivs[3])
            skew = (ivs[4] - ivs[5]) if ivs[4] and ivs[5] else None
            if not iv_front or not iv_back:
                return None
            return {"front_exp": front, "back_exp": back, "iv_front": iv_front, "iv_back": iv_back, "skew": skew, "spot": spot}
        except Exception as e:
            log.debug("rumor_iv_surface_failed", symbol=symbol, error=str(e)[:160])
            return None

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
