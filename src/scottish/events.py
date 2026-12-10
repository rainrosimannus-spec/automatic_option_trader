"""Scheduled events for the Scottish trader's briefing (2026-12-10, Rain: "trading the news?").

Unscheduled news is in the price before a slow trader can read it; scheduled events are not — the date is
known, the size of the move is priced in the options, and that price has historically run a little rich.
So the briefing lists the coming week's earnings for liquid US names (S&P 500 ∪ Nasdaq-100) and the trader
decides whether an event trade with defined risk is worth building. Source: FMP /stable/earnings-calendar
(single page for a 7-day window, ~550 rows world-wide) filtered by the FMP constituent lists.
Everything fails soft: any error → [] and the briefing simply has no calendar that session.
Nothing here imports the options side; the FMP key is read from settings like the rest of the repo."""
from __future__ import annotations

import json
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional

import requests

from src.core.config import get_settings
from src.core.logger import get_logger

log = get_logger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"
_CACHE_PATH = Path("data/scottish_events_cache.json")
_CONSTITUENTS_TTL = 7 * 86400          # index membership changes rarely
_CALENDAR_TTL = 6 * 3600               # three sessions a day → at most ~2 calendar calls a day


def _fmp_key() -> Optional[str]:
    try:
        return get_settings().raw.get("fmp", {}).get("api_key") or None
    except Exception:
        return None


def _get(endpoint: str, params: dict) -> Optional[list]:
    key = _fmp_key()
    if not key:
        return None
    try:
        r = requests.get(f"{FMP_BASE}/{endpoint}", params={**params, "apikey": key}, timeout=15)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else None
    except Exception as e:
        log.warning("scottish_events_fetch_failed", endpoint=endpoint, error=str(e))
        return None


def _load_cache() -> dict:
    try:
        return json.loads(_CACHE_PATH.read_text())
    except Exception:
        return {}


def _save_cache(c: dict) -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(c))
    except Exception as e:
        log.debug("scottish_events_cache_write_failed", error=str(e))


def liquid_universe(fetch: Callable[[str, dict], Optional[list]] = _get, now: float | None = None) -> set[str]:
    """S&P 500 ∪ Nasdaq-100 symbols (FMP constituent lists), cached a week. Empty set when unavailable."""
    now = now or time.time()
    cache = _load_cache()
    ent = cache.get("constituents") or {}
    if ent.get("symbols") and now - float(ent.get("ts", 0)) < _CONSTITUENTS_TTL:
        return set(ent["symbols"])
    syms: set[str] = set()
    for ep in ("sp500-constituent", "nasdaq-constituent"):
        rows = fetch(ep, {}) or []
        syms.update(str(r.get("symbol", "")).upper() for r in rows if r.get("symbol"))
    if syms:
        cache["constituents"] = {"ts": now, "symbols": sorted(syms)}
        _save_cache(cache)
        return syms
    return set(ent.get("symbols") or [])      # stale beats nothing


def filter_calendar(rows: list[dict], universe: set[str], today: date, days: int) -> list[dict]:
    """Keep liquid US names reporting within `days` from today; one row per symbol (earliest date),
    sorted by date then symbol. Each row: {symbol, date, days_out, eps_est, rev_est}."""
    horizon = today + timedelta(days=days)
    best: dict[str, dict] = {}
    for r in rows or []:
        sym = str(r.get("symbol") or "").upper()
        if not sym or (universe and sym not in universe) or "." in sym:
            continue
        try:
            d = date.fromisoformat(str(r.get("date")))
        except Exception:
            continue
        if d < today or d > horizon:
            continue
        cur = best.get(sym)
        if cur is None or d < date.fromisoformat(cur["date"]):
            best[sym] = {"symbol": sym, "date": d.isoformat(), "days_out": (d - today).days,
                         "eps_est": r.get("epsEstimated"), "rev_est": r.get("revenueEstimated")}
    return sorted(best.values(), key=lambda x: (x["date"], x["symbol"]))


def upcoming_earnings(days: int = 7, today: Optional[date] = None, fetch: Callable[[str, dict], Optional[list]] = _get,
                      now: float | None = None, limit: int = 80) -> list[dict]:
    """The coming week's earnings for liquid US names, for the briefing. [] on any failure."""
    today = today or date.today()
    now = now or time.time()
    cache = _load_cache()
    ent = cache.get("calendar") or {}
    rows = None
    if ent.get("rows") is not None and ent.get("from") == today.isoformat() and now - float(ent.get("ts", 0)) < _CALENDAR_TTL:
        rows = ent["rows"]
    if rows is None:
        rows = fetch("earnings-calendar", {"from": today.isoformat(), "to": (today + timedelta(days=days)).isoformat()})
        if rows is None:
            return []
        cache["calendar"] = {"ts": now, "from": today.isoformat(), "rows": rows}
        _save_cache(cache)
    uni = liquid_universe(fetch, now)
    out = filter_calendar(rows, uni, today, days)
    return out[:limit]
