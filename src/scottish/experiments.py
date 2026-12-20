"""Stage 4 — the trader's own experiments (2026-12-20, Rain: "stage 4?"). Pure, deterministic, inert without a proposal.

The trader may propose ONE experiment at a time, only in the Sunday self-review: a hypothesis, and either a RULE it
will follow (prose, enforced by the trader itself) or a KNOB from the whitelist below with a value inside Rain's
bounds (applied by code). Code assigns the arm per calendar day — A = baseline, B = treatment, alternating from the
start date — tags every decision with it, and scores the two arms from the same reviews the rails use. The verdict
is a fixed rule, not a judgement: once each arm has min_reviews_per_arm scored reviews, ADOPT when arm B's mean P&L
per decision beats A's and its hit rate is within 5 pp of A's (or better); otherwise REJECT. Past max_days without
the sample → INCONCLUSIVE. Adopted rules become promoted principles; adopted knobs persist as state overrides.
The hard rails (per-position, day, halt) are not knobs here and never will be."""
from __future__ import annotations

from datetime import date, datetime
from typing import Iterable, Optional

# knob → (min, max, type). The trader's own levers; the rails are not on this list on purpose.
KNOBS: dict[str, tuple[float, float, type]] = {
    "event_decision_spy_move_pct": (0.010, 0.030, float),   # SPY move that wakes an extra session
    "max_event_decisions_per_day": (1, 3, int),             # extra sessions a day (SPY move + watches)
    "watch_max_days": (3, 14, int),                         # how long an unfired watch lives
}
MIN_REVIEWS_PER_ARM = (6, 30)
MAX_DAYS = (14, 56)
HIT_TOLERANCE = 0.05
DEFAULT_MIN_REVIEWS = 10
DEFAULT_MAX_DAYS = 28


def validate_proposal(p: dict) -> tuple[Optional[dict], str]:
    """Normalise a proposal from the brain. Returns (clean, "") or (None, reason)."""
    if not isinstance(p, dict):
        return None, "not an object"
    name = str(p.get("name") or "").strip()[:80]
    hyp = str(p.get("hypothesis") or "").strip()[:600]
    kind = str(p.get("kind") or "").strip().lower()
    if not name or not hyp:
        return None, "name and hypothesis are required"
    if kind not in ("rule", "knob"):
        return None, "kind must be rule or knob"
    out = {"name": name, "hypothesis": hyp, "kind": kind, "knob": "", "value": 0.0, "rule": ""}
    if kind == "rule":
        rule = str(p.get("rule") or "").strip()[:400]
        if not rule:
            return None, "a rule experiment needs the rule text"
        out["rule"] = rule
    else:
        knob = str(p.get("knob") or "").strip()
        if knob not in KNOBS:
            return None, f"knob must be one of {sorted(KNOBS)}"
        lo, hi, typ = KNOBS[knob]
        try:
            val = typ(float(p.get("value")))
        except (TypeError, ValueError):
            return None, "value must be a number"
        if not (lo <= val <= hi):
            return None, f"{knob} must be within [{lo}, {hi}]"
        out["knob"], out["value"] = knob, float(val)
    def _clamp(key, bounds, default):
        try:
            v = int(float(p.get(key) or 0)) or default
        except (TypeError, ValueError):
            v = default
        return max(bounds[0], min(bounds[1], v))
    out["min_reviews_per_arm"] = _clamp("min_reviews_per_arm", MIN_REVIEWS_PER_ARM, DEFAULT_MIN_REVIEWS)
    out["max_days"] = _clamp("max_days", MAX_DAYS, DEFAULT_MAX_DAYS)
    return out, ""


def arm_for(started: date, day: date) -> str:
    """A on even calendar days since the start, B on odd — deterministic, no state."""
    return "B" if (day - started).days % 2 == 1 else "A"


def _arm_stats(rows: list) -> dict:
    n = len(rows)
    if n == 0:
        return {"n": 0, "mean_pnl": None, "hit_pct": None, "pnl_total": 0.0}
    pnl = sum(float(r.pnl_total or 0.0) for r in rows)
    hit = sum(1 for r in rows if r.thesis_right) / n
    return {"n": n, "mean_pnl": round(pnl / n, 2), "hit_pct": round(100 * hit, 1), "pnl_total": round(pnl, 2)}


def verdict(started: date, min_reviews_per_arm: int, max_days: int, reviews_a: Iterable, reviews_b: Iterable, today: date) -> dict:
    """{status: active|adopted|rejected|inconclusive, a, b, why}."""
    a, b = _arm_stats(list(reviews_a)), _arm_stats(list(reviews_b))
    days = (today - started).days
    if a["n"] >= min_reviews_per_arm and b["n"] >= min_reviews_per_arm:
        better = b["mean_pnl"] > a["mean_pnl"]
        hit_ok = (b["hit_pct"] - a["hit_pct"]) >= -100 * HIT_TOLERANCE
        if better and hit_ok:
            return {"status": "adopted", "a": a, "b": b, "days": days,
                    "why": f"B mean P&L {b['mean_pnl']:+.2f} vs A {a['mean_pnl']:+.2f} per decision, hit {b['hit_pct']:.0f}% vs {a['hit_pct']:.0f}% ({b['n']}+{a['n']} reviews)"}
        return {"status": "rejected", "a": a, "b": b, "days": days,
                "why": f"B mean P&L {b['mean_pnl']:+.2f} vs A {a['mean_pnl']:+.2f}, hit {b['hit_pct']:.0f}% vs {a['hit_pct']:.0f}% — " + ("worse P&L" if not better else "hit rate fell > 5 pp")}
    if days > max_days:
        return {"status": "inconclusive", "a": a, "b": b, "days": days,
                "why": f"{days} days > {max_days} with {a['n']}/{b['n']} reviews per arm (needed {min_reviews_per_arm} each)"}
    return {"status": "active", "a": a, "b": b, "days": days,
            "why": f"{a['n']}/{b['n']} reviews per arm of {min_reviews_per_arm} needed, day {days} of {max_days}"}
