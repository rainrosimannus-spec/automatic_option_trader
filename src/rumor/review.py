"""Rumor feedback loop (2026-12-20, Rain: "apply all the same to the Rumor"). Pure functions, no I/O.

Rumor has no discretionary brain — its "forecast" is the number it bet on: the class's expected edge in basis
points and the classifier's confidence, stored on the Bet at entry. When the bet closes, code scores it:
  realised_bp   gross move in the bet's direction, in bp of the entry notional (fees shown separately)
  direction_hit the name moved the way the bet needed
  grade         A right and paid (≥ half the expected edge, net ≥ 0) · B right but under-paid · C wrong but
                defended (loss inside half the stop budget) · D wrong and paid for it
  brier         (confidence − hit)² — is the classifier's confidence worth anything?
calibration() per class is the honest record; class_factor() turns it into sizing: a class gets three
quarters of its risk budget until it has 3 closed reviews, +5 pp per A and −10 pp per D over its last 10,
a fifth off while stated confidence runs 15 pp above the hit rate, floor half, ceiling full.
account_curve() is the objective (total, annualised, max drawdown). Same shape as src/scottish/review.py and
credibility.py, copied because src.rumor may not import src.scottish."""
from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

UNPROVEN = 0.75
FLOOR = 0.50
CEIL = 1.00
MIN_REVIEWS = 3
WINDOW = 10
A_STEP = 0.05
D_STEP = 0.10
OVERCONFIDENCE_PP = 15.0
OVERCONFIDENCE_CUT = 0.8


def score_bet(bet, stop_pct: float) -> Optional[dict]:
    """Review row (dict) for a CLOSED bet; None for hedge legs and bets without an entry."""
    if getattr(bet, "status", "") != "closed" or getattr(bet, "strategy", "") == "hedge":
        return None
    qty, entry = int(bet.quantity or 0), float(bet.entry_price or 0.0)
    if qty <= 0 or entry <= 0:
        return None
    notional = qty * entry
    gross = float(bet.pnl or 0.0) + float(bet.fees or 0.0)
    realised_bp = 1e4 * gross / notional
    expected_bp = float(getattr(bet, "expected_bp", 0.0) or 0.0)
    conf = min(max(float(getattr(bet, "confidence", 0.0) or 0.0), 0.0), 1.0)
    hit = gross > 0
    net = float(bet.pnl or 0.0)
    stop_bp = 1e4 * max(float(stop_pct or 0.0), 0.005)
    if hit:
        grade = "A" if (net >= 0 and realised_bp >= 0.5 * expected_bp) else "B"
    else:
        grade = "C" if -realised_bp <= 0.5 * stop_bp else "D"
    noise = float(getattr(bet, "noise_bp", 0.0) or 0.0)
    return {"bet_id": bet.id, "klass": bet.klass or "other", "strategy": bet.strategy or "", "side": bet.side or "", "symbol": bet.symbol,
            "noise_bp": round(noise, 1), "edge_to_noise": round(expected_bp / noise, 2) if noise > 0 else 0.0,
            "expected_bp": round(expected_bp, 1), "confidence": conf, "realised_bp": round(realised_bp, 1), "pnl": round(net, 2),
            "fees": round(float(bet.fees or 0.0), 2), "direction_hit": bool(hit), "grade": grade,
            "brier": round((conf - (1.0 if hit else 0.0)) ** 2, 4), "exit_reason": bet.exit_reason or "",
            "hold_min": round(((bet.exit_time - bet.entry_time).total_seconds() / 60.0), 1) if bet.exit_time and bet.entry_time else 0.0}


def calibration(reviews: Iterable) -> dict:
    rows = list(reviews)
    if not rows:
        return {"n": 0}
    def block(rs):
        n = len(rs)
        hit = sum(1 for r in rs if r.direction_hit) / n
        conf = sum(float(r.confidence or 0.0) for r in rs) / n
        return {"n": n, "hit_pct": round(100 * hit, 1), "avg_confidence_pct": round(100 * conf, 1), "overconfidence_pp": round(100 * (conf - hit), 1),
                "brier": round(sum(float(r.brier or 0.0) for r in rs) / n, 3), "realised_bp": round(sum(float(r.realised_bp or 0.0) for r in rs) / n, 1),
                "expected_bp": round(sum(float(r.expected_bp or 0.0) for r in rs) / n, 1), "pnl": round(sum(float(r.pnl or 0.0) for r in rs), 2),
                "grades": {g: sum(1 for r in rs if r.grade == g) for g in "ABCD" if any(r.grade == g for r in rs)}}
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r.klass or "other", []).append(r)
    out = block(rows)
    out["by_class"] = {k: block(v) for k, v in sorted(by.items())}
    # stage 2: does a bet below the name's own noise floor ever pay? buckets of expected edge / σ√hold
    known = [r for r in rows if float(getattr(r, "edge_to_noise", 0.0) or 0.0) > 0]
    if known:
        buckets = {"<0.5": [r for r in known if r.edge_to_noise < 0.5], "0.5-1": [r for r in known if 0.5 <= r.edge_to_noise < 1.0],
                   ">=1": [r for r in known if r.edge_to_noise >= 1.0]}
        out["by_edge_to_noise"] = {k: block(v) for k, v in buckets.items() if v}
    return out


def class_factor(reviews: Iterable) -> dict:
    rows = sorted(reviews, key=lambda r: getattr(r, "id", 0) or 0)[-WINDOW:]
    n = len(rows)
    if n < MIN_REVIEWS:
        return {"factor": UNPROVEN, "n": n, "a": 0, "d": 0, "overconfidence_pp": 0.0, "why": f"unproven — {n} closed review(s), {MIN_REVIEWS} needed"}
    a = sum(1 for r in rows if r.grade == "A")
    d = sum(1 for r in rows if r.grade == "D")
    hit = sum(1 for r in rows if r.direction_hit) / n
    conf = sum(float(r.confidence or 0.0) for r in rows) / n
    over_pp = round(100 * (conf - hit), 1)
    f = UNPROVEN + A_STEP * a - D_STEP * d
    parts = [f"{a} A (+{A_STEP * a:.2f})", f"{d} D (−{D_STEP * d:.2f})"]
    if over_pp > OVERCONFIDENCE_PP:
        f *= OVERCONFIDENCE_CUT
        parts.append(f"overconfident by {over_pp:.0f} pp (×{OVERCONFIDENCE_CUT})")
    f = max(FLOOR, min(CEIL, f))
    return {"factor": round(f, 3), "n": n, "a": a, "d": d, "overconfidence_pp": over_pp, "why": f"last {n} reviews: " + ", ".join(parts)}


def factors(reviews: Iterable, classes: Iterable[str] = ()) -> dict[str, dict]:
    by: dict[str, list] = {}
    for r in reviews:
        by.setdefault(r.klass or "other", []).append(r)
    out = {k: class_factor(v) for k, v in by.items()}
    for k in classes:
        out.setdefault(k, class_factor([]))
    return out


def account_curve(snapshots: Iterable) -> Optional[dict]:
    pts = [(s.ts, float(s.nlv)) for s in snapshots if getattr(s, "nlv", None) and s.nlv > 0 and getattr(s, "ts", None)]
    if len(pts) < 2:
        return None
    start_ts, start = pts[0]
    end_ts, nlv = pts[-1]
    days = max(0.0, (end_ts - start_ts).total_seconds() / 86400.0)
    peak, mdd = start, 0.0
    for _, v in pts:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    total = nlv / start - 1.0
    ann = ((1.0 + total) ** (365.0 / days) - 1.0) * 100 if days >= 7 and total > -1 else None
    return {"since": start_ts.strftime("%Y-%m-%d"), "days": round(days, 1), "start_nlv": round(start, 2), "nlv": round(nlv, 2),
            "total_pct": round(100 * total, 2), "annualised_pct": round(ann, 1) if ann is not None else None,
            "max_drawdown_pct": round(100 * mdd, 2), "note": "annualised shown from 7 days on"}


def digest(cal: dict, fx: dict) -> str:
    """One journal/alert line per class: hit vs stated confidence, realised vs expected, sizing factor."""
    if not cal or not cal.get("n"):
        return "no closed bets reviewed yet"
    parts = []
    for k, b in sorted(cal.get("by_class", {}).items(), key=lambda kv: -kv[1]["n"]):
        f = fx.get(k, {}).get("factor", UNPROVEN)
        parts.append(f"{k}: {b['n']} bets, hit {b['hit_pct']:.0f}% vs stated {b['avg_confidence_pct']:.0f}%, "
                     f"{b['realised_bp']:+.0f} bp vs {b['expected_bp']:+.0f} expected, ${b['pnl']:+.0f}, size ×{f:.2f}")
    en = cal.get("by_edge_to_noise")
    tail = ""
    if en:
        tail = " | edge/noise " + ", ".join(f"{k}: {v['n']} bets hit {v['hit_pct']:.0f}% ${v['pnl']:+.0f}" for k, v in en.items())
    return f"{cal['n']} bets: hit {cal['hit_pct']:.0f}% vs stated {cal['avg_confidence_pct']:.0f}% (Brier {cal['brier']}); " + "; ".join(parts) + tail
