"""Scottish Looser feedback loop — predict → measure → reflect (2026-12-20, Rain: "build the feedback loop").

Every plan carries the trader's own forecast (brain.Forecast): the underlying it is a view on, a horizon in
trading days, a direction, the price band the thesis assumes, the P&L it expects and a confidence. When the
horizon has passed, `score()` measures what happened — the underlying's move and path from real closes, the
decision's own P&L from its fills (rule closes carry the opening decision's id) plus the mark of what is still
open — and grades the decision. The grade is code; the LESSON is the trader's: the next briefing lists every
scored decision without a lesson and the brain refuses a plan that leaves one unwritten (brain.run_brain
must_review). `calibration()` turns the reviews into the numbers the trader reads before deciding again:
hit rate vs stated confidence per tactic, P&L vs expectation, Brier score.

Pure functions over plain rows; the session supplies closes and fills. Nothing here imports the broker.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

INDEX_PROXY = {"XSP": "SPY", "SPX": "SPY", "SPXW": "SPY", "NDX": "QQQ", "XND": "QQQ", "RUT": "IWM"}
FLAT_BAND = 0.01          # "flat" means the underlying ended within ±1% of where it was


def trading_days_after(d: date, n: int) -> date:
    """n weekdays after d (holidays ignored: a day late is a day late, never a day early)."""
    out = d
    step = 0
    while step < max(int(n), 0):
        out += timedelta(days=1)
        if out.weekday() < 5:
            step += 1
    return out


def horizon_end(decided_at: datetime, horizon_days: int) -> str:
    return trading_days_after(decided_at.date(), horizon_days).isoformat()


SAT_OUT_TACTIC = "no_action"   # the tactic key under which a no_action session's market view is scored


def is_due(decision, today: date) -> bool:
    """A decision is due for review once its horizon date has passed (the close of that day is in)."""
    he = getattr(decision, "horizon_end", "") or ""
    # no_action sessions carry a market `view` (stage 1): scored like a forecast, with no fills
    if not he or getattr(decision, "status", "") not in ("executed", "partial", "no_action", "weekly_review"):
        return False
    try:
        return date.fromisoformat(he) < today
    except ValueError:
        return False


def _fifo(fills: Iterable) -> tuple[float, list[tuple[str, int, float, str]]]:
    """(realised P&L incl. commissions, open lots [(key, signed_qty, price, sec_type)]) over one decision's fills."""
    rows = sorted((o for o in fills if getattr(o, "status", "") in ("filled", "partial") and (getattr(o, "filled_qty", 0) or 0) > 0),
                  key=lambda o: (o.updated_at or o.ts, o.id))
    lots: dict[str, deque] = defaultdict(deque)
    realized = 0.0
    for o in rows:
        key = f"{o.symbol} {o.expiry} {o.right} {o.strike:g}" if o.sec_type == "OPT" else o.symbol
        mult = 100 if o.sec_type == "OPT" else 1
        signed = int(o.filled_qty) * (1 if o.action == "BUY" else -1)
        price = float(o.fill_price or 0.0)
        realized -= float(o.commission or 0.0)
        q = lots[key]
        remaining = signed
        while remaining and q and (q[0][0] > 0) != (remaining > 0):
            lot = q[0]
            take = min(abs(lot[0]), abs(remaining))
            realized += ((price - lot[1]) if lot[0] > 0 else (lot[1] - price)) * take * mult
            lot[0] -= take if lot[0] > 0 else -take
            remaining -= take if remaining > 0 else -take
            if lot[0] == 0:
                q.popleft()
        if remaining:
            q.append([remaining, price, o.sec_type])
    open_lots = [(k, lot[0], lot[1], lot[2]) for k, q in lots.items() for lot in q]
    return round(realized, 2), open_lots


def score(decision, forecast: dict, closes: list[tuple[str, float]], fills: Iterable, marks: dict[str, float],
          source: str = "history", sat_out: bool = False) -> dict:
    """Measure one decision against its forecast.
    closes: dated closes of the underlying (or its proxy, already scaled) from the decision day to the horizon;
    fills: this decision's Order rows; marks: current marks by contract key for lots still open.
    sat_out (stage 1): a no_action session's view — right → B (right but unpaid), wrong → C (wrong, cost nothing)."""
    level_at = float(forecast.get("level_at") or 0.0)
    path = [float(c) for _, c in closes if c] if closes else []
    level_end = path[-1] if path else level_at
    move = (level_end / level_at - 1.0) if level_at else 0.0
    lo = (min(path) / level_at - 1.0) if (path and level_at) else 0.0
    hi = (max(path) / level_at - 1.0) if (path and level_at) else 0.0
    direction = str(forecast.get("direction") or "")
    r_lo, r_hi = float(forecast.get("range_low") or 0.0), float(forecast.get("range_high") or 0.0)
    has_range = r_lo > 0 and r_hi > r_lo
    range_held = bool(has_range and path and all(r_lo <= c <= r_hi for c in path))
    if direction == "up":
        direction_hit = move > 0
    elif direction == "down":
        direction_hit = move < 0
    elif direction == "flat":
        direction_hit = abs(move) <= FLAT_BAND
    elif direction == "range":
        direction_hit = range_held if has_range else abs(move) <= FLAT_BAND
    else:
        direction_hit = False
    thesis_right = bool(direction_hit and (range_held if has_range and direction != "range" else True))
    realized, open_lots = _fifo(fills)
    pnl_open = 0.0
    for key, qty, price, sec_type in open_lots:
        mark = marks.get(key)
        if mark is None:
            continue
        pnl_open += (mark - price) * qty * (100 if sec_type == "OPT" else 1)
    pnl_total = round(realized + pnl_open, 2)
    nlv_at = float(getattr(decision, "nlv_at", 0.0) or 0.0)
    conf = min(max(float(forecast.get("confidence") or 0.0), 0.0), 1.0)
    expected = float(forecast.get("expected_pnl") or 0.0)
    if sat_out:
        grade = "B" if thesis_right else "C"
    elif thesis_right:
        grade = "A" if pnl_total >= 0.5 * expected and pnl_total >= 0 else "B"
    else:
        grade = "C" if pnl_total >= 0 else "D"
    return {
        "decision_id": decision.id, "horizon_end": getattr(decision, "horizon_end", "") or "",
        "tactic": SAT_OUT_TACTIC if sat_out else (getattr(decision, "tactic", "") or ""), "underlying": str(forecast.get("underlying") or ""),
        "level_at": round(level_at, 4), "level_end": round(level_end, 4), "move_pct": round(move, 4),
        "path_low_pct": round(lo, 4), "path_high_pct": round(hi, 4),
        "direction": direction, "direction_hit": bool(direction_hit), "range_low": r_lo, "range_high": r_hi,
        "range_held": range_held, "thesis_right": thesis_right, "confidence": conf,
        "brier": round((conf - (1.0 if thesis_right else 0.0)) ** 2, 4), "expected_pnl": expected,
        "pnl_realized": realized, "pnl_open": round(pnl_open, 2), "pnl_total": pnl_total,
        "pnl_pct_nlv": round(pnl_total / nlv_at, 4) if nlv_at else 0.0, "grade": grade, "source": source,
    }


def calibration(reviews: Iterable) -> dict:
    """What the reviews say about the trader: per tactic and overall — n, how often the thesis was right vs the
    confidence it stated (gap > 0 = overconfident), P&L vs what it expected, Brier score, grades."""
    rows = list(reviews)
    if not rows:
        return {"n": 0}
    def agg(rs):
        n = len(rs)
        right = sum(1 for r in rs if r.thesis_right)
        conf = sum(r.confidence for r in rs) / n
        return {"n": n, "thesis_right_pct": round(100.0 * right / n, 1), "avg_confidence_pct": round(100.0 * conf, 1),
                "overconfidence_pp": round(100.0 * (conf - right / n), 1), "brier": round(sum(r.brier for r in rs) / n, 3),
                "pnl_total": round(sum(r.pnl_total for r in rs), 2), "pnl_expected": round(sum(r.expected_pnl for r in rs), 2),
                "pnl_vs_expected": round(sum(r.pnl_total - r.expected_pnl for r in rs), 2),
                "pnl_pct_nlv": round(100.0 * sum(r.pnl_pct_nlv for r in rs), 2),
                "grades": {g: sum(1 for r in rs if r.grade == g) for g in "ABCD" if any(r.grade == g for r in rs)}}
    by_tac: dict[str, list] = defaultdict(list)
    for r in rows:
        by_tac[r.tactic or "other"].append(r)
    out = agg(rows)
    out["by_tactic"] = {t: agg(rs) for t, rs in sorted(by_tac.items())}
    return out


def account_curve(snapshots: Iterable) -> Optional[dict]:
    """The objective, in the trader's own briefing: days live, total return, annualised, max drawdown, and the
    rate the account would need to double in 5 years (14.9%/yr) for scale. One point per snapshot."""
    pts = sorted(((sn.ts, float(sn.nlv)) for sn in snapshots if (getattr(sn, "nlv", 0) or 0) > 0), key=lambda x: x[0])
    if len(pts) < 2:
        return None
    (t0, n0), (t1, n1) = pts[0], pts[-1]
    days = max((t1 - t0).total_seconds() / 86400.0, 1.0)
    total = n1 / n0 - 1.0
    ann = (n1 / n0) ** (365.0 / days) - 1.0 if days >= 7 else None
    peak = pts[0][1]
    mdd = 0.0
    for _, v in pts:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    return {"since": t0.strftime("%Y-%m-%d"), "days": round(days, 1), "start_nlv": round(n0, 2), "nlv": round(n1, 2),
            "total_pct": round(100 * total, 2), "annualised_pct": round(100 * ann, 1) if ann is not None else None,
            "max_drawdown_pct": round(100 * mdd, 2), "note": "annualised is noise under ~3 months; the drawdown is not"}
