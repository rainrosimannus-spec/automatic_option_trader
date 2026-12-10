"""Liquidity gate + symbol resolution for the Rumor system (FMP quote cache, one call per new symbol per day)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Optional

import requests

from src.core.logger import get_logger

log = get_logger(__name__)
_CACHE = Path("data/rumor_universe_cache.json")
_TTL = 20 * 3600
FMP = "https://financialmodelingprep.com/stable/"
_BAD = {"SPY", "QQQ", "IWM", "DIA", "TLT", "GLD", "SLV", "XLF", "XLE", "XLK", "VXX", "UVXY", "SQQQ", "TQQQ", "SOXL", "SOXS", "ARKK"}


def _key() -> str:
    try:
        from src.core.config import get_settings
        return (get_settings().raw.get("fmp", {}) or {}).get("api_key", "") or ""
    except Exception:
        return ""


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


def quote_facts(symbol: str, fetch=None, now: float | None = None) -> Optional[dict]:
    """{price, market_cap, avg_volume, exchange, name} from FMP /quote, cached ~20 h. None when unknown."""
    sym = symbol.upper().strip()
    if not sym or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,6}", sym):
        return None
    now = now or time.time()
    cache = _load()
    ent = cache.get(sym)
    if ent and now - float(ent.get("ts", 0)) < _TTL:
        return ent.get("facts")
    facts = None
    try:
        if fetch is not None:
            rows = fetch(sym)
        else:
            r = requests.get(FMP + "quote", params={"symbol": sym, "apikey": _key()}, timeout=10)
            rows = r.json() if r.status_code == 200 else []
        if rows:
            q = rows[0]
            avg = float(q.get("avgVolume") or 0)
            prof = {}
            if fetch is None and (not avg or not q.get("marketCap")):
                # /quote carries no avgVolume early in the day (seen 2026-12-10: LMT 841k today's volume vs 1.24M average) → /profile
                try:
                    pr = requests.get(FMP + "profile", params={"symbol": sym, "apikey": _key()}, timeout=10)
                    prof = (pr.json() or [{}])[0] if pr.status_code == 200 else {}
                except Exception:
                    prof = {}
                avg = float(prof.get("averageVolume") or avg or 0)
            facts = {"price": float(q.get("price") or prof.get("price") or 0), "market_cap": float(q.get("marketCap") or prof.get("marketCap") or 0),
                     "avg_volume": avg, "exchange": str(q.get("exchange") or prof.get("exchange") or ""),
                     "name": str(q.get("name") or prof.get("companyName") or ""), "is_fund": bool(prof.get("isEtf") or prof.get("isFund"))}
    except Exception as e:
        log.debug("rumor_quote_facts_failed", symbol=sym, error=str(e)[:120])
    cache[sym] = {"ts": now, "facts": facts}
    _save(cache)
    return facts


def passes(facts: Optional[dict], *, min_price: float, min_market_cap: float, min_avg_volume: float, min_avg_dollar_volume: float = 5e7) -> tuple[bool, str]:
    if not facts:
        return False, "no quote facts"
    ex = facts.get("exchange", "").upper()
    if ex and not any(x in ex for x in ("NYSE", "NASDAQ", "AMEX", "NMS", "NYQ", "NGM", "NCM")):
        return False, f"exchange {ex}"
    if facts["price"] < min_price:
        return False, f"price {facts['price']:.2f} < {min_price}"
    if facts["market_cap"] < min_market_cap:
        return False, f"cap {facts['market_cap']/1e9:.1f}B < {min_market_cap/1e9:.0f}B"
    if facts.get("is_fund"):
        return False, "ETF/fund"
    if facts["avg_volume"] < min_avg_volume and facts["avg_volume"] * facts["price"] < min_avg_dollar_volume:
        return False, f"avg vol {facts['avg_volume']/1e6:.1f}M sh / ${facts['avg_volume']*facts['price']/1e6:.0f}M < {min_avg_volume/1e6:.0f}M / ${min_avg_dollar_volume/1e6:.0f}M"
    return True, "ok"


def is_etf_like(symbol: str) -> bool:
    return symbol.upper() in _BAD


_TICKER_IN_TEXT = re.compile(r"\((?:NYSE|NASDAQ|Nasdaq|NYSE American|NYSEAMERICAN|NYSE Arca)\s*:\s*([A-Z][A-Z.\-]{0,5})\)")


def symbol_from_text(text: str) -> str:
    """Press releases name the listing: '(NASDAQ: NVDA)' / '(NYSE: GE)'. First match or ''."""
    m = _TICKER_IN_TEXT.search(text or "")
    return m.group(1).upper() if m else ""
