"""Credibility-scaled sizing (2026-12-20, roadmap stage 1 — Rain: "start with stage 1").

The hard rail (worst case per position ≤ 20% of NLV) does not move. Inside it, each TACTIC earns its size:
a tactic with no scored record gets three quarters of the rail; every A grade (right and paid) in its last ten
reviews adds 5 pp, every D grade (wrong and paid for it) takes 10 pp; a tactic whose stated confidence runs
more than 15 pp above its hit rate is cut by a fifth on top. Floor half the rail, ceiling the rail itself.
Pure functions over Review rows; the session applies the factor to the rail cap and tells the trader the
effective cap per tactic in the briefing, so sizing is never a surprise."""
from __future__ import annotations

from typing import Iterable

UNPROVEN = 0.75       # share of the rail a tactic gets before it has a record
FLOOR = 0.50
CEIL = 1.00
MIN_REVIEWS = 3       # fewer scored reviews than this = unproven
WINDOW = 10           # only the last N reviews of the tactic count — a tactic can redeem itself
A_STEP = 0.05
D_STEP = 0.10
OVERCONFIDENCE_PP = 15.0
OVERCONFIDENCE_CUT = 0.8


def tactic_factor(reviews: Iterable) -> dict:
    """{factor, n, a, d, overconfidence_pp, why} for ONE tactic's Review rows (any order)."""
    rows = sorted(reviews, key=lambda r: getattr(r, "id", 0) or 0)[-WINDOW:]
    n = len(rows)
    if n < MIN_REVIEWS:
        return {"factor": UNPROVEN, "n": n, "a": 0, "d": 0, "overconfidence_pp": 0.0,
                "why": f"unproven — {n} scored review(s), {MIN_REVIEWS} needed"}
    a = sum(1 for r in rows if r.grade == "A")
    d = sum(1 for r in rows if r.grade == "D")
    hit = sum(1 for r in rows if r.thesis_right) / n
    conf = sum(float(r.confidence or 0.0) for r in rows) / n
    over_pp = round(100 * (conf - hit), 1)
    f = UNPROVEN + A_STEP * a - D_STEP * d
    parts = [f"{a} A (+{A_STEP * a:.2f})", f"{d} D (−{D_STEP * d:.2f})"]
    if over_pp > OVERCONFIDENCE_PP:
        f *= OVERCONFIDENCE_CUT
        parts.append(f"overconfident by {over_pp:.0f} pp (×{OVERCONFIDENCE_CUT})")
    f = max(FLOOR, min(CEIL, f))
    return {"factor": round(f, 3), "n": n, "a": a, "d": d, "overconfidence_pp": over_pp,
            "why": f"last {n} reviews: " + ", ".join(parts)}


def factors(reviews: Iterable, tactics: Iterable[str]) -> dict[str, dict]:
    """Factor per tactic for every name in `tactics` (unknown tactics → unproven)."""
    by: dict[str, list] = {}
    for r in reviews:
        by.setdefault(r.tactic or "other", []).append(r)
    out = {t: tactic_factor(by.get(t, [])) for t in tactics}
    for t, rs in by.items():
        if t not in out:
            out[t] = tactic_factor(rs)
    return out


def factor_for(reviews: Iterable, tactic: str) -> dict:
    return tactic_factor([r for r in reviews if (r.tactic or "other") == (tactic or "other")])
