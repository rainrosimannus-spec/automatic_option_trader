"""Rain 2026-12-02: no option sells in the first minutes after the US open; a contract with a bid-ask spread
wider than max_option_spread_pct of its mid is passed over."""
from datetime import datetime
from pathlib import Path

import pytz

from src.core.config import StrategyConfig
from src.strategy.wheel_rules import spread_too_wide, in_us_opening_window

ET = pytz.timezone("US/Eastern")


def test_spread_gate_thresholds():
    assert not spread_too_wide(1.82, 1.95, 0.50)            # GOOG 7%
    assert not spread_too_wide(1.31, 2.12, 0.50)            # V 47% — kept
    assert spread_too_wide(2.95, 7.00, 0.50)                # ADSK 81%
    assert spread_too_wide(0.40, 6.30, 0.50)                # ISRG 176%
    assert spread_too_wide(0.10, 2.83, 0.50)                # DG
    assert not spread_too_wide(0.40, 6.30, 0.0)             # knob off
    assert not spread_too_wide(0.0, 1.0, 0.5) and not spread_too_wide(1.0, None, 0.5)
    assert StrategyConfig().max_option_spread_pct == 0.50 and StrategyConfig().open_skip_minutes == 10


def test_opening_window():
    d = lambda h, m, s=0: ET.localize(datetime(2026, 12, 3, h, m, s))      # Thursday
    assert in_us_opening_window(d(9, 30), 10)
    assert in_us_opening_window(d(9, 39, 59), 10)
    assert not in_us_opening_window(d(9, 40), 10)
    assert not in_us_opening_window(d(9, 29, 59), 10)
    assert not in_us_opening_window(d(10, 0), 10)
    assert not in_us_opening_window(d(9, 30), 0)                           # knob off
    assert not in_us_opening_window(ET.localize(datetime(2026, 12, 5, 9, 30)), 10)   # Saturday


def test_both_screeners_and_both_jobs_carry_the_gates():
    scr = Path("src/strategy/screener.py").read_text()
    assert scr.count("spread_too_wide(real_bid, real_ask") == 2          # puts and calls
    jobs = Path("src/scheduler/jobs.py").read_text()
    assert "scan_skipped_opening_window" in jobs and "covered_calls_skipped_opening_window" in jobs
    assert Path("src/web/templates/dashboard.html").read_text().count("Opening window + spread gate") == 1
