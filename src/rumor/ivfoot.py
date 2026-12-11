"""Options-implied footprints from the live OPRA chain on the options login (read-only link in quotes.py):

  iv_kink     the front expiry's ATM implied vol stands ≥ 25 % above the next monthly's — the market prices an event before the
              front expiry. Direction-free: an amplifier for evidence stacking, fires once when the kink appears (not every day it persists).
  skew_shift  the 5 %-OTM put IV minus the 5 %-OTM call IV on the back expiry moved ≥ 5 vol points day over day: puts bid (−1) or
              calls bid (+1). Low confidence; scored, not traded, until the refit promotes it.
State: data/rumor_iv_state.json {SYM: {date: [ratio, skew]}}. Front = first expiry ≥ 2 calendar days out; back = first ≥ 21 days after it."""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from src.core.logger import get_logger
from src.rumor.classify import Verdict
from src.rumor.sources import Item

log = get_logger(__name__)
_STATE = Path("data/rumor_iv_state.json")
KINK_RATIO = 1.25
KINK_RESET = 1.10
SKEW_JUMP = 0.05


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


def judge_surface(symbol: str, surf: dict, prev: Optional[list], today: date, now: Optional[datetime] = None) -> list[Item]:
    """surf = {front_exp, back_exp, iv_front, iv_back, skew}; prev = the last stored [ratio, skew] from an EARLIER day or None."""
    now = now or datetime.utcnow()
    out: list[Item] = []
    ivf, ivb, skew = surf.get("iv_front"), surf.get("iv_back"), surf.get("skew")
    if not ivf or not ivb or ivb <= 0:
        return out
    ratio = ivf / ivb
    prev_ratio = prev[0] if prev else None
    prev_skew = prev[1] if prev and len(prev) > 1 else None
    if ratio >= KINK_RATIO and (prev_ratio is None or prev_ratio < KINK_RESET):
        v = Verdict("iv_kink", 0, min(0.8, 0.4 + (ratio - KINK_RATIO)), True, "footprint", f"front {surf.get('front_exp')} IV {ivf:.0%} vs {surf.get('back_exp')} {ivb:.0%} (×{ratio:.2f})")
        out.append(Item("iv", symbol, f"IV kink {symbol}: front ×{ratio:.2f} over the next monthly", "", "", now, {"verdict": v, "ratio": round(ratio, 3), "day": today.isoformat()}))
    if skew is not None and prev_skew is not None and abs(skew - prev_skew) >= SKEW_JUMP:
        d = -1 if skew > prev_skew else 1
        v = Verdict("skew_shift", d, min(0.6, 0.3 + 2 * abs(skew - prev_skew)), True, "footprint", f"put−call 5%-OTM IV skew {prev_skew:+.0%} → {skew:+.0%}")
        out.append(Item("iv", symbol, f"Skew shift {symbol}: {'puts' if d < 0 else 'calls'} bid ({prev_skew:+.0%} → {skew:+.0%})", "", "", now,
                        {"verdict": v, "skew": round(skew, 3), "prev_skew": round(prev_skew, 3), "day": today.isoformat()}))
    return out


def iv_kinks(quotes, symbols: Iterable[str], today: Optional[date] = None, surface: Optional[Callable] = None) -> list[Item]:
    """Read the surface for each symbol (quotes.iv_surface unless `surface` is given), compare with the stored earlier day, store today."""
    today = today or datetime.utcnow().date()
    st = _load()
    out: list[Item] = []
    read = surface or (quotes.iv_surface if quotes is not None else None)
    if read is None:
        return out
    for sym in sorted(set(s.upper() for s in symbols if s)):
        try:
            surf = read(sym)
        except Exception as e:
            log.debug("rumor_iv_surface_failed", symbol=sym, error=str(e)[:120])
            surf = None
        if not surf or not surf.get("iv_front") or not surf.get("iv_back"):
            continue
        hist = st.setdefault(sym, {})
        earlier = [d for d in sorted(hist) if d < today.isoformat()]
        prev = hist[earlier[-1]] if earlier else None
        if today.isoformat() not in hist:                                   # judge once per day; later reads only refresh the stored surface
            out.extend(judge_surface(sym, surf, prev, today))
        hist[today.isoformat()] = [round(surf["iv_front"] / surf["iv_back"], 4), round(surf["skew"], 4) if surf.get("skew") is not None else None]
        for d in sorted(hist)[:-15]:
            del hist[d]
    if len(st) > 600:
        for k in sorted(st, key=lambda k: max(st[k]) if st[k] else "")[:150]:
            del st[k]
    _save(st)
    return out
