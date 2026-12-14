"""Bet sizing (Rain 2026-12-11 "do all": move toward frontier practice). Pure functions, no I/O.

Equal-slot sizing (cash / free slots) is replaced by a risk budget: each bet risks `risk_per_bet_pct` of NLV to its effective stop,
where the effective stop is the wider of the strategy's stop and `vol_stop_mult` × daily σ × √hold_days (a 5% stop on a name that
moves 4% a day is not a 5% risk). The budget is scaled by the class's measured edge × confidence against `edge_ref_bp` (clamped
0.5×–1.5×), throttled by the account's drawdown from its NLV peak (×0.5 beyond `dd_throttle_pct`, ×0.25 beyond
`dd_throttle_hard_pct`), and capped at `max_notional_pct` of NLV and at free cash. The result is a notional, not a share count."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class SizeResult:
    notional: float
    eff_stop: float
    edge_mult: float
    throttle: float
    why: str


def dd_throttle(dd_pct: float, soft: float, hard: float) -> float:
    if hard > 0 and dd_pct >= hard:
        return 0.25
    if soft > 0 and dd_pct >= soft:
        return 0.5
    return 1.0


def size_notional(*, nlv: float, cash: float, sigma: float, hold_days: int, stop_pct: float, edge_bp: float, confidence: float,
                  risk_per_bet_pct: float, max_notional_pct: float, vol_stop_mult: float, edge_ref_bp: float,
                  dd_pct: float = 0.0, dd_soft: float = 0.05, dd_hard: float = 0.10, stop_cap: float = 0.0) -> SizeResult:
    nlv = max(0.0, nlv)
    cash = max(0.0, cash)
    horizon = max(1, hold_days)
    vol_stop = vol_stop_mult * max(0.0, sigma) * math.sqrt(horizon)
    eff_stop = max(stop_pct or 0.0, vol_stop, 0.01)
    if stop_cap > 0:
        eff_stop = min(eff_stop, max(stop_cap, stop_pct or 0.0))             # capped, never below the strategy's own stop
    base = nlv * risk_per_bet_pct / eff_stop
    edge_mult = 1.0
    if edge_ref_bp > 0:
        edge_mult = max(0.5, min(1.5, (max(0.0, edge_bp) * max(0.0, min(1.0, confidence))) / edge_ref_bp))
    throttle = dd_throttle(dd_pct, dd_soft, dd_hard)
    notional = min(base * edge_mult * throttle, nlv * max_notional_pct, cash)
    why = (f"risk {risk_per_bet_pct:.1%} NLV / stop {eff_stop:.1%} (σ {sigma:.1%}/d × √{horizon}) → ${base:,.0f} × edge {edge_mult:.2f} × dd {throttle:.2f}"
           f" → ${notional:,.0f} (cap {max_notional_pct:.0%} NLV, cash ${cash:,.0f})")
    return SizeResult(round(notional, 2), eff_stop, edge_mult, throttle, why)


def equal_slot(cash: float, free_slots: int) -> float:
    return max(0.0, cash) / free_slots if free_slots > 0 else 0.0
