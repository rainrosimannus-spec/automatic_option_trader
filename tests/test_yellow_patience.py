"""Yellow patience (Rain, 2026-11-30): a yellow name may be bought up to HALF its target from day 0
and the other half once it has been in the universe 60 trading days; the clock counts from the day
the EUR 10.96M deposit completed (2026-07-07) for names present then, else from first_seen_at. A share
of the daily budget is reserved for yellows so the "after greens" rule actually reaches them. The
calendar backstop that bled the reserve from day 90 is OFF."""
import datetime as dt
from types import SimpleNamespace

import pytest

from src.portfolio import compounder as cmp
from src.portfolio.config import PortfolioConfig

CC = PortfolioConfig().compounder
TIER_ALLOC = {"breakthrough": CC.tier_breakthrough, "dividend": CC.tier_dividend, "growth": CC.tier_growth}
NLV = 10_731_820.0


def test_config_defaults():
    assert CC.yellow_patience_enabled is True
    assert CC.yellow_clock_start_date == "2026-07-07"
    assert CC.yellow_stage_days == 60 and CC.yellow_budget_share == 0.25
    assert CC.backstop_enabled is False                 # "stop the after-90-days reserve spending"


def test_weekdays_between():
    fri, mon = dt.date(2026, 11, 27), dt.date(2026, 11, 30)
    assert cmp.weekdays_between(fri, mon) == 1
    assert cmp.weekdays_between(mon, dt.date(2026, 12, 7)) == 5
    assert cmp.weekdays_between(mon, mon) == 0 and cmp.weekdays_between(mon, fri) == 0
    assert cmp.weekdays_between(dt.date(2026, 7, 7), dt.date(2026, 11, 30)) == 104


def test_age_counts_from_the_deposit_for_old_names_and_from_first_seen_for_new_ones():
    today = dt.date(2026, 11, 30)
    assert cmp.yellow_age_days(None, "2026-07-07", today) == 104                  # in the universe since the deposit
    assert cmp.yellow_age_days(dt.datetime(2026, 11, 4), "2026-07-07", today) == 18   # Nov screen entrant
    assert cmp.yellow_age_days(dt.datetime(2026, 5, 1), "2026-07-07", today) == 104   # older than the deposit → deposit
    assert cmp.yellow_age_days(None, None, today) == 0


def test_half_then_whole():
    assert cmp.yellow_target_frac(0, 60) == 0.5
    assert cmp.yellow_target_frac(59, 60) == 0.5
    assert cmp.yellow_target_frac(60, 60) == 1.0
    assert cmp.yellow_target_frac(104, 60, enabled=False) == 0.0
    assert cmp.yellow_target_cap(100_000.0, -0.1, 10, 60) == 50_000.0
    assert cmp.yellow_target_cap(100_000.0, -0.1, 104, 60) == 100_000.0
    assert cmp.yellow_target_cap(100_000.0, +0.2, 10, 60) == 100_000.0           # green: untouched
    assert cmp.yellow_target_cap(100_000.0, -0.1, 10, 60, enabled=False) == 100_000.0


def test_reserved_share():
    assert cmp.yellow_reserved_budget(200_000.0, 0.25, 900_000.0, False, True) == 50_000.0
    assert cmp.yellow_reserved_budget(200_000.0, 0.25, 30_000.0, False, True) == 30_000.0   # capped at the gaps
    assert cmp.yellow_reserved_budget(200_000.0, 0.25, 900_000.0, True, True) == 0.0        # crash lifts every gate
    assert cmp.yellow_reserved_budget(200_000.0, 0.25, 900_000.0, False, False) == 0.0      # no green outstanding
    assert cmp.yellow_reserved_budget(200_000.0, 0.25, 900_000.0, False, True, enabled=False) == 0.0
    assert cmp.yellow_reserved_budget(4_000.0, 0.25, 900_000.0, False, True, hard_floor=2_000.0) == 0.0


def _row(symbol, *, score=70.0, price=100.0, sector="Technology", yellow=False, first_seen=None):
    # yellow = above its 200-day line and at its 52-week high → attractiveness < 0
    sma = price * 0.8 if yellow else price * 1.1
    hi = price if yellow else price * 1.5
    return SimpleNamespace(
        symbol=symbol, tier="growth", sector=sector, currency="USD", current_price=price,
        growth_score=score, forward_growth_score=score, quality_score=score,
        valuation_score=score, dividend_total_return_score=score, risk_total_penalty=0.0,
        sma_200=sma, high_52w=hi, momentum_12_1=0.2, pending_removal=False, category="growth",
        first_seen_at=first_seen)


def _targets(rows):
    out = cmp.build_signals_from_watchlist(rows, {}, NLV, CC, TIER_ALLOC, unlocked=0.0)
    return {s["symbol"]: s for s in out}


def test_dashboard_twin_caps_a_young_yellow_at_half_and_an_old_one_not_at_all():
    sectors = ["Technology", "Financial", "Industrial", "Energy", "Healthcare"]
    base = [_row(f"S{i:02d}", score=90 - i, sector=sectors[i % 5]) for i in range(38)]
    young = _row("Y_NEW", score=71, sector="Energy", yellow=True,
                 first_seen=dt.datetime.utcnow() - dt.timedelta(days=14))        # ~10 trading days
    old = _row("Y_OLD", score=71, sector="Energy", yellow=True, first_seen=None)  # since the deposit
    green_twin = _row("G_TWIN", score=71, sector="Energy")
    sig = _targets(base + [young, old, green_twin])
    assert sig["Y_OLD"]["target"] == pytest.approx(sig["G_TWIN"]["target"], rel=0.02)
    assert sig["Y_NEW"]["target"] == pytest.approx(sig["G_TWIN"]["target"] * 0.5, rel=0.02)
    assert sig["Y_NEW"]["action"] == "fill" and sig["Y_OLD"]["action"] == "fill"
