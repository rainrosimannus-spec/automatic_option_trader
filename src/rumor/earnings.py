"""Earnings read numerically (Rain 2026-12-11 "do all"): the headline "beats estimates" is binary; the size of the surprise against the
company's own history is what the post-earnings drift literature sizes on (Bernard & Thomas 1989 standardised unexpected earnings).

  SUE  = (EPS actual − consensus) / σ of the company's last 8 quarterly surprises   (floor on σ: 2% of |consensus|, 1 cent)
  |SUE| ≥ 2 → earnings_sue_pos (+1) / earnings_sue_neg (−1), confidence 0.5 + 0.1·(|SUE| − 2) capped 0.85, ±0.05 when the revenue
  surprise agrees / disagrees. Then, for names that pass the universe gate, Haiku reads the earnings press release for GUIDANCE
  (raised / lowered / maintained / none) and emits a guidance_up / guidance_down item (source "earnings_read") when it finds one;
  the numeric surprise and the guidance are two separate signals so evidence stacking can combine them.
Inputs: FMP earnings-calendar (actuals appear minutes after the release), FMP earnings history per symbol, FMP press releases."""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from src.core.logger import get_logger
from src.rumor.classify import Verdict
from src.rumor.sources import FMP, Item, _get_json, _keys

log = get_logger(__name__)
_STATE = Path("data/rumor_earnings_state.json")
SUE_MIN = 2.0
_SYM = re.compile(r"^[A-Z]{1,5}$")
_GUIDE_SYSTEM = ("You read an earnings press release for a trader. Answer ONLY JSON: {\"guidance\": \"raised\"|\"lowered\"|\"maintained\"|\"none\", "
                 "\"confidence\": 0..1, \"quote\": \"<the sentence that says so, ≤ 200 chars>\"}. \"raised\"/\"lowered\" only when the company changes "
                 "its OWN prior outlook or guides clearly above/below the consensus figure given; initial guidance without a comparison is \"none\".")


def _load() -> dict:
    try:
        return json.loads(_STATE.read_text())
    except Exception:
        return {}


def _save(st: dict) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        _STATE.write_text(json.dumps(st))
    except Exception:
        pass


def _f(v) -> Optional[float]:
    try:
        if v is None or v == "None":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def sue(actual: float, estimate: float, past: list[tuple[float, float]]) -> Optional[float]:
    """past = [(actual, estimate), …] of earlier quarters (any order); needs ≥ 4 with both numbers."""
    diffs = [a - e for a, e in past if a is not None and e is not None]
    if len(diffs) < 4:
        return None
    diffs = diffs[:8]
    m = sum(diffs) / len(diffs)
    sd = math.sqrt(sum((d - m) ** 2 for d in diffs) / (len(diffs) - 1))
    sd = max(sd, 0.02 * abs(estimate), 0.01)
    return (actual - estimate) / sd


def judge_surprise(symbol: str, actual: float, estimate: float, past: list[tuple[float, float]], rev_actual: Optional[float], rev_est: Optional[float]) -> Optional[tuple[Verdict, float, Optional[float]]]:
    z = sue(actual, estimate, past)
    if z is None or abs(z) < SUE_MIN:
        return None
    rev_pct = None
    if rev_actual and rev_est:
        rev_pct = rev_actual / rev_est - 1.0
    conf = 0.5 + 0.1 * (abs(z) - SUE_MIN)
    if rev_pct is not None:
        conf += 0.05 if (rev_pct > 0) == (z > 0) else -0.05
    conf = round(max(0.3, min(0.85, conf)), 2)
    klass = "earnings_sue_pos" if z > 0 else "earnings_sue_neg"
    why = f"SUE {z:+.1f} (EPS {actual:.2f} vs {estimate:.2f})" + (f", revenue {rev_pct:+.1%} vs consensus" if rev_pct is not None else "")
    return Verdict(klass, 1 if z > 0 else -1, conf, True, "footprint", why), z, rev_pct


def _calendar(fetch, d0: date, d1: date) -> list[dict]:
    if fetch is not None:
        return fetch("earnings-calendar", {"from": d0.isoformat(), "to": d1.isoformat()}) or []
    key, _ = _keys()
    return _get_json(FMP + "earnings-calendar", {"from": d0.isoformat(), "to": d1.isoformat(), "apikey": key}) or []


def _history(fetch, symbol: str) -> list[dict]:
    if fetch is not None:
        return fetch("earnings", {"symbol": symbol, "limit": 12}) or []
    key, _ = _keys()
    return _get_json(FMP + "earnings", {"symbol": symbol, "limit": 12, "apikey": key}) or []


def _press_release(fetch, symbol: str) -> Optional[dict]:
    if fetch is not None:
        rows = fetch("news/press-releases", {"symbols": symbol, "limit": 3}) or []
    else:
        key, _ = _keys()
        rows = _get_json(FMP + "news/press-releases", {"symbols": symbol, "limit": 3, "apikey": key}) or []
    for r in rows:
        t = (r.get("title") or "").lower()
        if any(w in t for w in ("results", "quarter", "earnings", "fiscal", "financial")):
            return r
    return rows[0] if rows else None


def read_guidance(client, model: str, symbol: str, title: str, text: str, consensus_note: str = "") -> Optional[dict]:
    """Haiku reads the release; {guidance, confidence, quote} or None. The FMP release text is short (≈ 500 chars): the reader sees
    the headline and the opening; guidance stated deeper in the release is missed, not invented."""
    if client is None or not (title or text):
        return None
    try:
        user = f"SYMBOL: {symbol}\nTITLE: {title[:300]}\n{consensus_note}\nTEXT: {(text or '')[:3000]}"
        resp = client.messages.create(model=model, max_tokens=160, system=_GUIDE_SYSTEM, messages=[{"role": "user", "content": user}])
        out = "".join(getattr(b, "text", "") for b in resp.content)
        m = re.search(r"\{.*\}", out, re.S)
        if not m:
            return None
        j = json.loads(m.group(0))
        g = str(j.get("guidance", "none")).lower()
        if g not in ("raised", "lowered", "maintained", "none"):
            return None
        return {"guidance": g, "confidence": float(max(0.0, min(1.0, j.get("confidence", 0.0)))), "quote": str(j.get("quote", ""))[:200]}
    except Exception as e:
        log.debug("rumor_guidance_read_failed", symbol=symbol, error=str(e)[:120])
        return None


def earnings_surprises(fetch: Optional[Callable] = None, today: Optional[date] = None, llm=None, model: str = "", in_universe: Optional[Callable] = None,
                       now: Optional[datetime] = None) -> list[Item]:
    """Every few minutes: new actuals in the calendar for yesterday..today → SUE items; guidance read for in-universe names with a surprise."""
    today = today or datetime.utcnow().date()
    now = now or datetime.utcnow()
    st = _load()
    done: dict = st.setdefault("done", {})
    out: list[Item] = []
    try:
        rows = _calendar(fetch, today - timedelta(days=1), today)
    except Exception as e:
        log.warning("rumor_earnings_calendar_failed", error=str(e)[:120])
        return out
    for r in rows:
        sym = str(r.get("symbol") or "").upper()
        actual, est = _f(r.get("epsActual")), _f(r.get("epsEstimated"))
        if not _SYM.match(sym) or actual is None or est is None:
            continue
        key = f"{sym}:{r.get('date')}"
        if key in done:
            continue
        done[key] = now.isoformat()
        try:
            hist = _history(fetch, sym)
            past = [(_f(h.get("epsActual")), _f(h.get("epsEstimated"))) for h in hist if str(h.get("date")) != str(r.get("date"))]
            past = [(a, e) for a, e in past if a is not None and e is not None]
            res = judge_surprise(sym, actual, est, past, _f(r.get("revenueActual")), _f(r.get("revenueEstimated")))
        except Exception as e:
            log.debug("rumor_sue_failed", symbol=sym, error=str(e)[:120])
            continue
        if res is None:
            continue
        v, z, rev_pct = res
        out.append(Item("earnings_sue", sym, f"Earnings surprise {sym}: {v.reason}", "", "", now, {"verdict": v, "sue": round(z, 2), "rev_pct": rev_pct, "date": r.get("date")}))
        if llm is not None and (in_universe is None or in_universe(sym)):
            try:
                pr = _press_release(fetch, sym)
                if pr:
                    g = read_guidance(llm, model, sym, pr.get("title") or "", pr.get("text") or "", f"CONSENSUS EPS this quarter: {est:.2f}")
                    if g and g["guidance"] in ("raised", "lowered") and g["confidence"] >= 0.5:
                        gv = Verdict("guidance_up" if g["guidance"] == "raised" else "guidance_down", 1 if g["guidance"] == "raised" else -1,
                                     round(min(0.85, 0.5 + 0.4 * g["confidence"]), 2), True, "footprint", f"guidance {g['guidance']}: {g['quote'][:120]}")
                        out.append(Item("earnings_read", sym, f"Guidance {g['guidance']} ({sym}): {(pr.get('title') or '')[:80]}", pr.get("text") or "", pr.get("url") or "", now,
                                        {"verdict": gv, "quote": g["quote"]}))
            except Exception as e:
                log.debug("rumor_guidance_failed", symbol=sym, error=str(e)[:120])
    if len(done) > 3000:
        for k in sorted(done, key=lambda k: done[k])[:800]:
            del done[k]
    _save(st)
    return out
