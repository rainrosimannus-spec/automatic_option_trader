"""Insider filings read the way the literature says they carry information (Cohen, Malloy & Pomorski 2012 "Decoding Inside
Information"; Seyhun): the TRADE is weak evidence, the CONTEXT is the signal.

  routine vs opportunistic   an insider who traded the same way in the same calendar month in ≥ 2 of the prior 3 years is on a
                             schedule — routine trades carry no information; opportunistic ones do.
  cluster                    ≥ 3 distinct insiders buying in the open market within 10 days → insider_cluster (+1), the strongest
                             insider signal in the data.
  role                       CEO / CFO / president / chair 1.0 · director 0.7 · 10% owner 0.5 · other officer 0.6.
  size and timing            ≥ $1M adds; a buy after a 20-day drop ≥ 10% adds (contrarian insiders are right more often).
  unusual sale               a top insider's first open-market sale in a year, ≥ $2M, not routine → insider_sell_unusual (−1);
                             scheduled (10b5-1-style) selling repeats and is filtered out by the first-sale rule.
Inputs: the FMP latest-filings poll (sources.fmp_insiders) + the symbol's filing history (FMP insider-trading/search, cached ~6 h).
Every verdict is pre-judged (classifier "footprint"); failures fall back to the old flat rule in classify.by_rules."""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from src.core.logger import get_logger
from src.rumor.classify import Verdict
from src.rumor.sources import FMP, Item, _get_json, _keys

log = get_logger(__name__)
_CACHE = Path("data/rumor_insider_cache.json")
_TTL = 6 * 3600
CLUSTER_DAYS = 10
CLUSTER_MIN = 3
MIN_BUY_VALUE = 100_000.0
MIN_SELL_VALUE = 2_000_000.0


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


def fetch_history(symbol: str, fetch: Optional[Callable] = None, now: Optional[float] = None) -> list[dict]:
    """All Form 4 rows FMP has for the symbol (newest first, ≤ 200), cached ~6 h; [] on failure."""
    now = now or time.time()
    cache = _load()
    ent = cache.get(symbol)
    if ent and now - float(ent.get("ts", 0)) < _TTL:
        return ent.get("rows") or []
    try:
        if fetch is not None:
            rows = fetch(symbol) or []
        else:
            key, _ = _keys()
            rows = _get_json(FMP + "insider-trading/search", {"symbol": symbol, "page": 0, "limit": 200, "apikey": key}) or []
    except Exception as e:
        log.debug("rumor_insider_history_failed", symbol=symbol, error=str(e)[:120])
        rows = []
    slim = [{"name": str(r.get("reportingName") or ""), "type": str(r.get("transactionType") or "")[:1].upper(), "ad": str(r.get("acquisitionOrDisposition") or ""),
             "date": str(r.get("transactionDate") or r.get("filingDate") or "")[:10], "shares": _f(r.get("securitiesTransacted")), "price": _f(r.get("price")),
             "owner": str(r.get("typeOfOwner") or "")} for r in rows if isinstance(r, dict)]
    cache[symbol] = {"ts": now, "rows": slim}
    if len(cache) > 1500:
        for k in sorted(cache, key=lambda k: cache[k]["ts"])[:300]:
            del cache[k]
    _save(cache)
    return slim


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _d(s: str) -> Optional[date]:
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


_TOP = re.compile(r"\b(ceo|chief executive|cfo|chief financial|president|chair)", re.I)
_DIR = re.compile(r"\bdirector\b", re.I)
_TEN = re.compile(r"10%", re.I)


def role_weight(owner: str) -> float:
    o = owner or ""
    if _TOP.search(o):
        return 1.0
    if _DIR.search(o):
        return 0.7
    if _TEN.search(o):
        return 0.5
    return 0.6 if "officer" in o.lower() else 0.4


def is_routine(name: str, kind: str, when: date, history: list[dict]) -> bool:
    """Same insider, same direction (P buy / S sell), same calendar month in ≥ 2 of the prior 3 years."""
    years = set()
    for r in history:
        if r["name"] != name or r["type"] != kind:
            continue
        d = _d(r["date"])
        if d and d.month == when.month and 1 <= when.year - d.year <= 3:
            years.add(d.year)
    return len(years) >= 2


def cluster_size(when: date, history: list[dict], extra_name: str = "") -> int:
    names = {extra_name} if extra_name else set()
    lo = when - timedelta(days=CLUSTER_DAYS)
    for r in history:
        d = _d(r["date"])
        if r["type"] == "P" and r["ad"] in ("A", "") and d and lo <= d <= when and r["shares"] * r["price"] >= 10_000:
            names.add(r["name"])
    return len(names)


def first_sale_in_year(name: str, when: date, history: list[dict]) -> bool:
    lo = when - timedelta(days=365)
    for r in history:
        d = _d(r["date"])
        if r["name"] == name and r["type"] == "S" and d and lo <= d < when:
            return False
    return True


def judge(symbol: str, name: str, owner: str, kind: str, value: float, when: Optional[date], history: list[dict], ret20: float = 0.0) -> Optional[Verdict]:
    """kind P (open-market buy) or S (open-market sale) → pre-judged Verdict, or None when the filing says nothing."""
    when = when or datetime.utcnow().date()
    w = role_weight(owner)
    routine = is_routine(name, kind, when, history)
    if kind == "P":
        if value < MIN_BUY_VALUE:
            return Verdict("other", 0, 0.1, False, "footprint", f"insider buy ${value:,.0f} below ${MIN_BUY_VALUE:,.0f}")
        n = cluster_size(when, history, name)
        if n >= CLUSTER_MIN:
            conf = min(0.9, 0.7 + 0.05 * (n - CLUSTER_MIN) + (0.05 if value >= 1e6 else 0.0))
            return Verdict("insider_cluster", +1, conf, True, "footprint", f"{n} insiders bought within {CLUSTER_DAYS} days; this one {owner[:30]} ${value:,.0f}")
        conf = 0.45 + 0.2 * w + (0.1 if value >= 1e6 else 0.0) + (0.1 if ret20 <= -0.10 else 0.0) + (0.1 if not routine else -0.3)
        why = f"{'routine' if routine else 'opportunistic'} buy by {owner[:30] or 'insider'} ${value:,.0f}" + (f", after a {ret20:+.0%} 20-day move" if ret20 <= -0.10 else "")
        return Verdict("insider_buy", +1, round(max(0.2, min(0.9, conf)), 2), True, "footprint", why)
    if kind == "S":
        if value >= MIN_SELL_VALUE and w >= 0.7 and not routine and first_sale_in_year(name, when, history):
            conf = 0.6 + (0.1 if value >= 1e7 else 0.0) + (0.05 if w >= 1.0 else 0.0)
            return Verdict("insider_sell_unusual", -1, round(min(0.85, conf), 2), True, "footprint", f"first open-market sale in a year by {owner[:30]} ${value:,.0f}")
        return Verdict("other", 0, 0.1, False, "footprint", "insider sale (routine / small / repeat seller)")
    return None


def enrich(items: list[Item], fetch: Optional[Callable] = None, risk: Optional[Callable] = None) -> list[Item]:
    """Attach pre-judged verdicts to fmp_insider items in place (history per symbol cached). Fail-soft: items without a verdict
    fall through to the flat rule in classify.by_rules."""
    for it in items:
        if it.source != "fmp_insider" or not it.symbol:
            continue
        try:
            hist = fetch_history(it.symbol, fetch)
            ret20 = 0.0
            if risk is not None:
                try:
                    ret20 = float((risk(it.symbol) or {}).get("ret20", 0.0) or 0.0)
                except Exception:
                    ret20 = 0.0
            v = judge(it.symbol, str(it.extra.get("name") or ""), str(it.extra.get("owner") or ""), str(it.extra.get("kind") or "P"),
                      float(it.extra.get("value") or 0.0), _d(str(it.extra.get("txn_date") or "")), hist, ret20)
            if v is not None:
                it.extra["verdict"] = v
        except Exception as e:
            log.debug("rumor_insider_enrich_failed", symbol=it.symbol, error=str(e)[:120])
    return items
