"""Stage 3 — earned rails (2026-12-20, Rain: "stage 3?"). Pure, deterministic, inert at record zero.

The per-position worst-case rail starts at the base (20% of NLV) and moves only on scored evidence:
  • every complete block of STEP_REVIEWS scored reviews is judged once: net P&L of the block > 0 AND stated
    confidence no more than 10 pp above the hit rate → one step UP (+2.5 pp); net P&L < 0 → one step DOWN;
  • bounds set by the operator: MIN_PCT 10% … MAX_PCT 30%;
  • a drawdown of DD_CUT (15%) from the NLV peak halves the rail at once and keeps it halved until the drawdown
    is back inside DD_RESTORE (7.5%) — the 40% hard halt and the 25% day halt never move.
The trader is told the current rail, how it was earned and what the next step needs. Nothing here guesses:
the same reviews always give the same rail."""
from __future__ import annotations

from typing import Iterable

BASE_PCT = 0.20
MIN_PCT = 0.10
MAX_PCT = 0.30
STEP = 0.025
STEP_REVIEWS = 20
OVERCONFIDENCE_MAX_PP = 10.0
DD_CUT = 0.15
DD_RESTORE = 0.075


def _block_verdict(rows: list) -> tuple[int, str]:
    pnl = sum(float(r.pnl_total or 0.0) for r in rows)
    n = len(rows)
    hit = sum(1 for r in rows if r.thesis_right) / n
    conf = sum(float(r.confidence or 0.0) for r in rows) / n
    over = 100 * (conf - hit)
    if pnl > 0 and over <= OVERCONFIDENCE_MAX_PP:
        return 1, f"+1 (net {pnl:+.0f}, overconfidence {over:+.0f} pp)"
    if pnl < 0:
        return -1, f"−1 (net {pnl:+.0f})"
    return 0, f"0 (net {pnl:+.0f}, overconfidence {over:+.0f} pp > {OVERCONFIDENCE_MAX_PP:.0f})" if pnl > 0 else "0 (flat)"


def earned_rail(reviews: Iterable, nlv: float, peak_nlv: float, dd_cut_active: bool, base: float = BASE_PCT) -> dict:
    """{pct, base, steps, blocks, block_log, partial, next_step_needs, drawdown_pct, dd_cut, why}.
    dd_cut_active: the hysteresis flag the caller keeps (set at DD_CUT, cleared at DD_RESTORE); returned updated."""
    rows = sorted(reviews, key=lambda r: getattr(r, "id", 0) or 0)
    steps, log = 0, []
    n_blocks = len(rows) // STEP_REVIEWS
    for i in range(n_blocks):
        block = rows[i * STEP_REVIEWS:(i + 1) * STEP_REVIEWS]
        d, why = _block_verdict(block)
        steps += d
        log.append(f"block {i + 1}: {why}")
    pct = max(MIN_PCT, min(MAX_PCT, base + STEP * steps))
    partial = len(rows) - n_blocks * STEP_REVIEWS
    dd = (1.0 - nlv / peak_nlv) if (peak_nlv and nlv and peak_nlv > 0) else 0.0
    cut = bool(dd_cut_active)
    if dd >= DD_CUT:
        cut = True
    elif dd < DD_RESTORE:
        cut = False
    if cut:
        pct = max(MIN_PCT, pct * 0.5)
    why = (f"base {base:.0%}, {n_blocks} judged block(s) of {STEP_REVIEWS} reviews → {steps:+d} step(s) of {STEP:.1%}"
           + (f"; drawdown {dd:.1%} ≥ {DD_CUT:.0%} from the peak → rail halved until it is back inside {DD_RESTORE:.1%}" if cut else ""))
    return {"pct": round(pct, 4), "base": base, "steps": steps, "blocks": n_blocks, "block_log": log, "partial": partial,
            "next_step_needs": f"{STEP_REVIEWS - partial} more scored review(s) to complete the block; the block steps up when its net P&L > 0 "
                               f"and stated confidence is within {OVERCONFIDENCE_MAX_PP:.0f} pp of the hit rate, down when net P&L < 0",
            "bounds": [MIN_PCT, MAX_PCT], "drawdown_pct": round(dd, 4), "dd_cut": cut, "why": why}
