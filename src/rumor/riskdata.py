"""Per-name risk inputs for sizing and hedging: daily volatility, beta to the hedge instrument, 20-day return.
One FMP daily-history call per symbol per day (cached in data/rumor_risk_cache.json); conservative fallbacks when unknown."""
from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from src.core.logger import get_logger
from src.rumor.impact import daily_closes

log = get_logger(__name__)
_CACHE = Path("data/rumor_risk_cache.json")
_TTL = 20 * 3600
FALLBACK = {"sigma": 0.025, "beta": 1.0, "ret20": 0.0, "n": 0, "source": "fallback"}


def _load() -> dict:
    try:
        return json.loads(_CACHE.read_text())
    except Exception:
        return {}


def _save(c: dict) -> None:
    try:
        _CACHE.parent.mkdir(parents=True, exist_ok=True)
        _CACHE.write_text(json.dumps(c))
    except Exception:
        pass


def _log_returns(closes: list[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]


def risk_from_closes(sym_closes: list[float], bench_closes: list[float], vol_window: int = 20, beta_window: int = 60) -> dict:
    """sigma = std of the last `vol_window` daily log returns; beta = cov/var against the benchmark over `beta_window`
    returns (clamped 0..3); ret20 = 20-day simple return. Pure."""
    r = _log_returns(sym_closes)
    if len(r) < 10:
        return dict(FALLBACK)
    w = r[-vol_window:]
    m = sum(w) / len(w)
    sigma = math.sqrt(sum((x - m) ** 2 for x in w) / max(1, len(w) - 1))
    beta = 1.0
    rb = _log_returns(bench_closes)
    n = min(len(r), len(rb), beta_window)
    if n >= 20:
        a, b = r[-n:], rb[-n:]
        ma, mb = sum(a) / n, sum(b) / n
        cov = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (n - 1)
        var = sum((y - mb) ** 2 for y in b) / (n - 1)
        if var > 0:
            beta = max(0.0, min(3.0, cov / var))
    ret20 = (sym_closes[-1] / sym_closes[-21] - 1.0) if len(sym_closes) > 21 and sym_closes[-21] > 0 else 0.0
    return {"sigma": max(0.005, min(0.25, sigma)), "beta": beta, "ret20": ret20, "n": len(r), "source": "fmp"}


def vol_beta(symbol: str, bench: str = "SPY", fetch: Optional[Callable] = None, today: Optional[date] = None, now: Optional[float] = None) -> dict:
    """{sigma, beta, ret20, n, source} for `symbol` against `bench`; cached ~20 h; FALLBACK when history is missing."""
    sym = symbol.upper()
    now = now or time.time()
    cache = _load()
    ent = cache.get(sym)
    if ent and now - float(ent.get("ts", 0)) < _TTL:
        return ent["risk"]
    today = today or datetime.utcnow().date()
    start = today - timedelta(days=110)
    try:
        sc = [x["c"] for x in daily_closes(sym, start, today, fetch=fetch)]
        bc = [x["c"] for x in daily_closes(bench, start, today, fetch=fetch)]
        risk = risk_from_closes(sc, bc) if sc else dict(FALLBACK)
    except Exception as e:
        log.debug("rumor_risk_failed", symbol=sym, error=str(e)[:120])
        risk = dict(FALLBACK)
    cache[sym] = {"ts": now, "risk": risk}
    if len(cache) > 3000:
        for k in sorted(cache, key=lambda k: cache[k]["ts"])[:500]:
            del cache[k]
    _save(cache)
    return risk
