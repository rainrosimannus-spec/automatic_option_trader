"""Rain 2026-12-02 (son's rule): no covered call on a lot until one pre-market exit window has passed;
the 30–60 DTE rescue repair is OFF in the live yaml (56-day THC call)."""
from datetime import datetime, date
import pytz

from src.strategy.wheel_rules import cc_lot_is_fresh
from src.core.config import RiskConfig

ET = pytz.timezone("US/Eastern")


def _utc(y, m, d, hh, mm):
    return ET.localize(datetime(y, m, d, hh, mm)).astimezone(pytz.utc).replace(tzinfo=None)


def test_evening_exercise_is_covered_next_morning():
    opened = _utc(2026, 11, 19, 22, 43)                     # THC put exercised Thu evening
    assert cc_lot_is_fresh(opened, _utc(2026, 11, 20, 8, 0))         # pre-market: still fresh
    assert not cc_lot_is_fresh(opened, _utc(2026, 11, 20, 9, 30))    # 09:30 scan may write


def test_mid_session_booking_waits_for_the_next_open():
    opened = _utc(2026, 11, 20, 10, 6)                      # Fri 10:06 ET (the real THC booking)
    assert cc_lot_is_fresh(opened, _utc(2026, 11, 20, 10, 6))
    assert cc_lot_is_fresh(opened, _utc(2026, 11, 20, 15, 59))
    assert cc_lot_is_fresh(opened, _utc(2026, 11, 23, 9, 15))        # Monday pre-market checks run first
    assert not cc_lot_is_fresh(opened, _utc(2026, 11, 23, 9, 30))    # Monday 09:30: call allowed


def test_holiday_is_skipped():
    hol = {date(2026, 11, 26)}                               # Thanksgiving
    opened = _utc(2026, 11, 25, 11, 0)
    assert cc_lot_is_fresh(opened, _utc(2026, 11, 26, 9, 30), hol)
    assert not cc_lot_is_fresh(opened, _utc(2026, 11, 27, 9, 30), hol)


def test_unknown_opened_at_is_not_fresh_and_flag_defaults_on():
    assert not cc_lot_is_fresh(None, _utc(2026, 11, 20, 8, 0))
    assert RiskConfig().cc_wait_for_premarket_exit is True


def test_live_yaml_turns_rescue_repair_off():
    import yaml, pathlib
    y = yaml.safe_load(pathlib.Path("config/settings.yaml").read_text())
    assert y["risk"]["cc_rescue_repair_enabled"] is False
