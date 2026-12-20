"""Stage 3 — earned risk budget for Rumor (2026-12-20, Rain: stage 3 "for both"). Pure, deterministic, inert at zero.

Rumor's rail is the risk per bet (share of NLV to the effective stop). The base stays the operator's; the
multiplier is earned: every complete block of STEP_REVIEWS closed-bet reviews is judged once — net P&L > 0 and
hit rate ≥ HIT_MIN → ×1.25 (one step up); net P&L < 0 → one step down. Bounds ×0.5 … ×2.0. The drawdown throttle
in sizing.py (×0.5 / ×0.25 from the NLV peak) stays as it is and multiplies on top. Rumor's playbook is its
strategy table (refit nightly from live evidence with BH + holdout), so stage 3 adds nothing there."""
from __future__ import annotations

from typing import Iterable

STEP_REVIEWS = 30
STEP_MULT = 1.25
MIN_MULT = 0.5
MAX_MULT = 2.0
HIT_MIN = 0.45


def earned_risk(reviews: Iterable, base_pct: float) -> dict:
    rows = sorted(reviews, key=lambda r: getattr(r, "id", 0) or 0)
    n_blocks = len(rows) // STEP_REVIEWS
    steps, log = 0, []
    for i in range(n_blocks):
        block = rows[i * STEP_REVIEWS:(i + 1) * STEP_REVIEWS]
        pnl = sum(float(r.pnl or 0.0) for r in block)
        hit = sum(1 for r in block if r.direction_hit) / len(block)
        if pnl > 0 and hit >= HIT_MIN:
            steps += 1; log.append(f"block {i + 1}: +1 (net ${pnl:+.0f}, hit {hit:.0%})")
        elif pnl < 0:
            steps -= 1; log.append(f"block {i + 1}: −1 (net ${pnl:+.0f})")
        else:
            log.append(f"block {i + 1}: 0 (net ${pnl:+.0f}, hit {hit:.0%})")
    mult = max(MIN_MULT, min(MAX_MULT, STEP_MULT ** steps))
    partial = len(rows) - n_blocks * STEP_REVIEWS
    return {"mult": round(mult, 4), "risk_pct": round(base_pct * mult, 5), "base_pct": base_pct, "steps": steps, "blocks": n_blocks,
            "block_log": log, "partial": partial, "bounds": [MIN_MULT, MAX_MULT],
            "next_step_needs": f"{STEP_REVIEWS - partial} more reviewed bet(s) to complete the block; up when the block's net P&L > 0 and hit ≥ {HIT_MIN:.0%}, down when net < 0",
            "why": f"base {base_pct:.2%} × {mult:.2f} ({n_blocks} judged block(s) of {STEP_REVIEWS}, {steps:+d} step(s))"}
