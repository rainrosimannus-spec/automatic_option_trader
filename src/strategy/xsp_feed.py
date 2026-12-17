"""XSP quote feed for a second trader on this machine (Rain 2026-12-17, son's spec).

The options trader already reads the XSP index and its put chain for its own sleeve; this module
publishes those numbers once a minute during US trading hours to a small file that another Linux
user can read, so the other trader needs no IBKR market-data line of its own:

  * the XSP index level with the time it was read;
  * bid / ask for XSP puts on the next two expiries (1 and 2 trading days out — the sleeve sells
    1 and 2 days out), every listed strike from `band_pct` under the index up to the index, each
    with the time of its last tick;
  * written as `xsp_quotes.json` AND `xsp_quotes.db` (SQLite) in `xsp_feed.dir`, world-readable.

Self-refreshing (Rain): every publish REPLACES the previous files whole — a temp file is written
and renamed over the old one, so a reader never sees a half-written file and the files hold only
the latest snapshot, no history. The reader only ever reads.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from src.core.logger import get_logger

log = get_logger(__name__)

JSON_NAME = "xsp_quotes.json"
DB_NAME = "xsp_quotes.db"
README_NAME = "README.txt"

README = """XSP quote feed — written by the options trader, read-only for everyone else.

Files (replaced whole on every refresh, about once a minute 09:30-16:00 ET on trading days):
  xsp_quotes.json  one JSON document, see below
  xsp_quotes.db    SQLite with the same content: tables meta(key,value),
                   index_level(symbol, level, quote_time, source), put_quotes(expiry, dte, strike, bid, ask, quote_time)

JSON layout:
  generated_at   ISO-8601 UTC time the snapshot was published
  symbol         "XSP"
  index          {"level": <float>, "time": <ISO-8601 UTC of the index print>,
                  "source": "fmp" (real-time print) | "ibkr_delayed" (15-minute delayed tick, backup)}
  band           {"low": <index × (1 − band_pct)>, "high": <index>, "pct": <band_pct>}
  expiries       [{"expiry": "YYYYMMDD", "dte": <trading days out>,
                   "puts": [{"strike": <float>, "bid": <float|null>, "ask": <float|null>,
                             "time": <ISO-8601 UTC of the last tick, or null>}, ...]}, ...]
A null bid/ask means IBKR showed no side for that strike in the refresh window. Read the whole file
in one go (it is renamed into place atomically); do not hold it open between refreshes.
"""


def band_strikes(strikes: list[float], spot: float, band_pct: float) -> list[float]:
    """Listed strikes from spot × (1 − band_pct) up to and including the spot, ascending."""
    if not spot or spot <= 0:
        return []
    lo, hi = spot * (1.0 - band_pct), spot
    return sorted(float(k) for k in strikes if lo <= float(k) <= hi)


def feed_expiries(expirations: list[str], today: date, dtes: list[int]) -> list[tuple[str, int]]:
    """[(expiry, dte)] for the requested trading-day distances, de-duplicated, chain order."""
    from src.strategy.index_puts import pick_expiry
    out: list[tuple[str, int]] = []
    seen = set()
    for d in dtes:
        e = pick_expiry(expirations, today, int(d))
        if e and e not in seen:
            seen.add(e)
            out.append((e, int(d)))
    return out


def _iso(ts) -> Optional[str]:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc).isoformat(timespec="seconds")
    return str(ts)


def build_payload(symbol: str, spot: float, spot_time, band_pct: float,
                  quotes: list[tuple[str, int, dict]], source: str = "ibkr_delayed") -> dict:
    """quotes: [(expiry, dte, {strike: (bid, ask, tick_time)})] → the JSON document.
    source: "fmp" (real-time print) or "ibkr_delayed" (15-minute delayed tick)."""
    return {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "symbol": symbol,
        "index": {"level": round(float(spot), 4), "time": _iso(spot_time), "source": source},
        "band": {"low": round(spot * (1.0 - band_pct), 2), "high": round(spot, 2), "pct": band_pct},
        "expiries": [
            {"expiry": exp, "dte": dte,
             "puts": [{"strike": float(k), "bid": b, "ask": a, "time": _iso(t)}
                      for k, (b, a, t) in sorted(q.items())]}
            for exp, dte, q in quotes
        ],
    }


def _replace(tmp: str, dst: Path) -> None:
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)                      # atomic on the same filesystem: readers see old or new, never half


def write_json(payload: dict, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".xsp_quotes.", suffix=".json.tmp", dir=str(directory))
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    dst = directory / JSON_NAME
    _replace(tmp, dst)
    return dst


def write_sqlite(payload: dict, directory: Path) -> Path:
    """A fresh database built beside the live one, then renamed over it — the table never holds
    two snapshots (Rain: 'erase old data after new data has stored')."""
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".xsp_quotes.", suffix=".db.tmp", dir=str(directory))
    os.close(fd)
    con = sqlite3.connect(tmp)
    try:
        con.executescript("""
            PRAGMA journal_mode=DELETE;
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE index_level (symbol TEXT, level REAL, quote_time TEXT, source TEXT);
            CREATE TABLE put_quotes (expiry TEXT, dte INTEGER, strike REAL, bid REAL, ask REAL, quote_time TEXT);
        """)
        con.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("generated_at", payload["generated_at"]), ("symbol", payload["symbol"]),
            ("band_low", str(payload["band"]["low"])), ("band_high", str(payload["band"]["high"])),
            ("band_pct", str(payload["band"]["pct"]))])
        con.execute("INSERT INTO index_level VALUES (?, ?, ?, ?)",
                    (payload["symbol"], payload["index"]["level"], payload["index"]["time"],
                     payload["index"].get("source", "ibkr_delayed")))
        con.executemany("INSERT INTO put_quotes VALUES (?, ?, ?, ?, ?, ?)", [
            (e["expiry"], e["dte"], p["strike"], p["bid"], p["ask"], p["time"])
            for e in payload["expiries"] for p in e["puts"]])
        con.commit()
    finally:
        con.close()
    dst = directory / DB_NAME
    _replace(tmp, dst)
    return dst


def publish(payload: dict, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o755)
    except OSError:
        pass
    readme = directory / README_NAME
    if not readme.exists():
        readme.write_text(README)
        os.chmod(readme, 0o644)
    write_json(payload, directory)
    write_sqlite(payload, directory)


def ib_free(timeout: float) -> bool:
    """True when the options IBKR lock can be taken within `timeout` s (taken and released at once —
    a probe, so a burst that follows waits at most for a request already in flight). The feed never
    queues behind the trader's own jobs (Rain 2026-12-17: 'don't let this job jam my current jobs')."""
    from src.broker.connection import get_ib_lock
    lk = get_ib_lock()
    if lk.acquire(timeout=max(0.0, float(timeout))):
        lk.release()
        return True
    return False


@dataclass
class XspQuoteFeed:
    """One refresh = spot + two expiries' put band → files. Qualified contracts are cached per
    expiry for the day so a refresh is one quote burst per expiry, not a chain lookup."""
    cfg: object
    _chain_day: Optional[date] = None
    _expirations: list = field(default_factory=list)
    _strikes: list = field(default_factory=list)

    def _chain(self, today: date):
        if self._chain_day != today or not self._expirations:
            from src.broker.market_data import get_index_option_params
            exps, strikes, _ = get_index_option_params(self.cfg.symbol, self.cfg.exchange)
            if exps and strikes:
                self._chain_day, self._expirations, self._strikes = today, list(exps), list(strikes)
        return self._expirations, self._strikes

    def refresh(self, today: Optional[date] = None) -> Optional[dict]:
        from src.broker.market_data import _fmp_index_quote, get_index_spot_quote, get_index_option_chain_ticks
        today = today or date.today()
        wait = float(getattr(self.cfg, "lock_wait_secs", 0.5) or 0.0)
        # Index level: FMP's real-time print first (no IB lock, no request on the trader's
        # connection); IBKR's delayed tick only when FMP has nothing fresh. 2026-12-17: the
        # trader's connection received no delayed index tick for most of the morning.
        q = _fmp_index_quote(self.cfg.symbol)
        if q is not None:
            spot, spot_time, source = q[0], q[1], "fmp"
        else:
            if not ib_free(wait):
                log.debug("xsp_feed_yielded", step="spot")
                return None
            r = get_index_spot_quote(self.cfg.symbol, self.cfg.exchange, waits=(3.0,), fmp=False)
            if not r:
                log.info("xsp_feed_no_spot")
                return None
            spot, spot_time, source = r
        exps, strikes = self._chain(today)
        if not exps:
            log.info("xsp_feed_no_chain")
            return None
        band = band_strikes(strikes, spot, float(self.cfg.band_pct))
        batch = max(1, int(self.cfg.batch))
        quotes = []
        for exp, dte in feed_expiries(exps, today, list(self.cfg.dtes)):
            ticks = {}
            for i in range(0, len(band), batch):            # one burst at a time, lock probed before each
                if not ib_free(wait):
                    log.info("xsp_feed_yielded", step="quotes", expiry=exp, done=len(ticks), of=len(band))
                    return None
                ticks.update(get_index_option_chain_ticks(
                    self.cfg.symbol, exp, band[i:i + batch], "P", self.cfg.exchange, self.cfg.trading_class,
                    settle_secs=float(self.cfg.settle_secs)))
            quotes.append((exp, dte, ticks))
        payload = build_payload(self.cfg.symbol, spot, spot_time, float(self.cfg.band_pct), quotes, source=source)
        publish(payload, Path(self.cfg.dir))
        n = sum(1 for e in payload["expiries"] for p in e["puts"] if p["bid"] is not None)
        log.info("xsp_feed_published", spot=round(spot, 2), source=source, expiries=[e["expiry"] for e in payload["expiries"]],
                 strikes=len(band), quoted=n, dir=str(self.cfg.dir))
        return payload
