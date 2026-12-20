"""Rumor book risk (2026-12-20, stage 2 "wider senses" — Rain: "for both"). Pure functions, no I/O.

Rumor sizes each bet on its own stop; nothing looked at the BOOK. Three catalyst longs with β 1.5 each are one
market bet. exposure() measures the open book as shares of NLV: gross, long, short and the β-weighted net; the
rail `max_net_beta_exposure_pct` caps the net β exposure a new bet may push the book to (hedge legs count, they
are real exposure). noise_bp() is the name's own daily noise over the hold horizon — the review loop stores
each bet's edge-to-noise so the digest can show whether bets below the noise floor ever paid."""
from __future__ import annotations

import math
from typing import Callable, Iterable


def noise_bp(sigma: float, hold_days: int) -> float:
    """σ (daily, fraction) × √max(1, hold) in bp — the move a name makes by itself over the horizon."""
    return round(1e4 * max(0.0, float(sigma or 0.0)) * math.sqrt(max(1, int(hold_days or 0))), 1)


def exposure(bets: Iterable, nlv: float, beta_fn: Callable[[str], float]) -> dict:
    """Open book as shares of NLV. mark = last_mark or entry_price; β from beta_fn(symbol) (1.0 on failure)."""
    nlv = float(nlv or 0.0)
    rows, gross, long_, short_, net_beta = [], 0.0, 0.0, 0.0, 0.0
    for b in bets:
        mark = float(getattr(b, "last_mark", 0.0) or getattr(b, "entry_price", 0.0) or 0.0)
        qty = int(getattr(b, "quantity", 0) or 0)
        if mark <= 0 or qty <= 0:
            continue
        try:
            beta = float(beta_fn(b.symbol) or 1.0)
        except Exception:
            beta = 1.0
        sign = 1.0 if getattr(b, "side", "LONG") == "LONG" else -1.0
        notional = mark * qty
        gross += notional
        long_ += notional if sign > 0 else 0.0
        short_ += notional if sign < 0 else 0.0
        net_beta += sign * notional * beta
        rows.append({"bet_id": getattr(b, "id", 0), "symbol": b.symbol, "side": getattr(b, "side", ""), "notional": round(notional, 2),
                     "beta": round(beta, 2), "beta_notional": round(sign * notional * beta, 2), "strategy": getattr(b, "strategy", "")})
    pct = (lambda x: round(100 * x / nlv, 1) if nlv > 0 else None)
    return {"nlv": round(nlv, 2), "gross_pct": pct(gross), "long_pct": pct(long_), "short_pct": pct(short_), "net_beta_pct": pct(net_beta),
            "gross": round(gross, 2), "net_beta": round(net_beta, 2), "rows": rows}


def would_breach(net_beta: float, nlv: float, add_notional: float, add_beta: float, side: str, rail_pct: float) -> tuple[bool, float]:
    """(breach?, resulting net β exposure in % of NLV) if a bet of add_notional × add_beta is added on `side`."""
    if rail_pct <= 0 or nlv <= 0:
        return False, round(100 * net_beta / nlv, 1) if nlv > 0 else 0.0
    sign = 1.0 if side == "LONG" else -1.0
    after = net_beta + sign * add_notional * float(add_beta or 1.0)
    pct = 100 * after / nlv
    return abs(pct) > 100 * rail_pct + 1e-9, round(pct, 1)
