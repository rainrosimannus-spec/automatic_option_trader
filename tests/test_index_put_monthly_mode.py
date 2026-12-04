"""PUT-style monthly sleeve mode (Rain 2026-12-04): ships dormant (mode "spread"), one ATM XSP put a month on the
3rd Friday, cash-secured sizing, no gates; single-name puts switchable off; the switch script edits settings.yaml
by key inside its section and keeps every comment."""
from datetime import date, datetime
from pathlib import Path

from src.core.config import IndexPutConfig, StrategyConfig
from src.strategy.index_puts import (atm_strike, contracts_cash_secured, monthly_roll_slot_free,
                                     pick_monthly_expiry, third_friday)


def test_ships_in_spread_mode_with_single_names_on():
    assert IndexPutConfig().mode == "spread"
    assert IndexPutConfig().monthly_notional_mult == 1.0 and IndexPutConfig().monthly_min_dte == 7
    assert StrategyConfig().put_selling_enabled is True


def test_third_friday_and_monthly_roll():
    assert third_friday(2026, 12) == date(2026, 12, 18) and third_friday(2027, 1) == date(2027, 1, 15)
    exps = ["20261211", "20261217", "20261218", "20261231", "20270114", "20270115", "20270129"]
    # early in the month → this month's 3rd Friday
    assert pick_monthly_expiry(exps, date(2026, 12, 7)) == "20261218"
    # fewer than 7 days to it → next month's
    assert pick_monthly_expiry(exps, date(2026, 12, 14)) == "20270115"
    # on expiry day itself → next month's
    assert pick_monthly_expiry(exps, date(2026, 12, 18)) == "20270115"
    # holiday Friday: the chain lists Thursday → taken
    assert pick_monthly_expiry(["20270114"], date(2027, 1, 4)) == "20270114"
    # nothing listed near the Friday → None, never a random weekly
    assert pick_monthly_expiry(["20261211", "20261231"], date(2026, 12, 7)) is None


def test_atm_strike_is_the_highest_listed_at_or_below_spot():
    assert atm_strike(729.71, [725.0, 728.0, 729.0, 730.0, 731.0]) == 729.0
    assert atm_strike(730.0, [729.0, 730.0, 731.0]) == 730.0
    assert atm_strike(729.71, None) == 729.0
    assert atm_strike(729.71, [740.0, 750.0]) == 729.0          # chain above spot → grid fallback


def test_cash_secured_sizing():
    # $201,890 NLV / (729 × 100) = 2.77 → 2 contracts at 1×; 4 at 1.5×
    assert contracts_cash_secured(201_890, 729.0) == 2
    assert contracts_cash_secured(201_890, 729.0, 1.5) == 4
    assert contracts_cash_secured(201_890, 729.0, 1.0, max_contracts=1) == 1
    assert contracts_cash_secured(0, 729.0) == 0 and contracts_cash_secured(201_890, 0) == 0


def test_expiring_put_frees_its_slot_only_in_the_afternoon():
    today = date(2026, 12, 18)
    morning, afternoon = datetime(2026, 12, 18, 10, 10), datetime(2026, 12, 18, 14, 10)
    assert monthly_roll_slot_free("20261218", today, morning) is False
    assert monthly_roll_slot_free("20261218", today, afternoon) is True
    assert monthly_roll_slot_free("20270115", today, afternoon) is False   # not expiring today
    assert monthly_roll_slot_free(None, today, afternoon) is False


def test_seller_reads_the_mode_and_drops_the_vix_gates_in_monthly(monkeypatch):
    from src.strategy import index_puts as ip
    cfg = IndexPutConfig(enabled=True, mode="monthly_atm")

    class _S:
        index_puts = cfg
    monkeypatch.setattr(ip, "get_settings", lambda: _S)
    monkeypatch.setattr(ip, "us_index_session_now", lambda entry=False: (True, ""))

    class _Chk:
        def __init__(self, ok, why=""):
            self.allowed, self.reason = ok, why

    class _Risk:
        def check_vix_gate(self): return _Chk(False, "VIX 40 rising")
        def check_daily_circuit_breaker(self): return _Chk(False, "cb")
        def check_buying_power(self): return _Chk(True)
        def get_regime(self):
            class R: vix = 48.0
            return R()
    s = ip.IndexPutSeller(_Risk())
    assert s.monthly is True
    assert s._gates() == (True, "")                 # VIX 48, breaker tripped: the monthly put still sells
    cfg2 = IndexPutConfig(enabled=True, mode="spread")
    _S.index_puts = cfg2
    s2 = ip.IndexPutSeller(_Risk())
    ok, why = s2._gates()
    assert ok is False and "vix" in why.lower()


def test_put_seller_scan_is_a_noop_when_switched_off(monkeypatch):
    from src.strategy import put_seller as ps
    seller = ps.PutSeller.__new__(ps.PutSeller)
    seller.cfg = StrategyConfig(put_selling_enabled=False)
    assert seller.run_scan("SMART") == []


YAML_SAMPLE = """# header comment
strategy:
  wheel_enabled: true
  cc_dte_min: 1                # keep
index_puts:
  enabled: true
  dry_run: false              # LIVE from Mon 2026-11-30
  dte: 1
  max_open: 3                 # Rain 2026-12-01

worst_case_cap:
  enabled: true
"""


def test_switch_script_edits_keys_in_place_and_keeps_comments():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "sw", Path(__file__).resolve().parents[1] / "scripts" / "switch_options_mode.py")
    sw = importlib.util.module_from_spec(spec); spec.loader.exec_module(sw)
    out = sw.apply(YAML_SAMPLE, "monthly")
    assert "  mode: monthly_atm" in out and "  put_selling_enabled: false" in out
    assert "  dry_run: false              # LIVE from Mon 2026-11-30" in out     # untouched line kept verbatim
    assert "# header comment" in out and "  cc_dte_min: 1                # keep" in out
    assert "worst_case_cap:\n  enabled: true" in out
    # inserted under the right headers
    assert out.index("strategy:") < out.index("put_selling_enabled") < out.index("index_puts:")
    assert out.index("index_puts:") < out.index("mode: monthly_atm") < out.index("worst_case_cap:")
    back = sw.apply(out, "spread")
    assert "  mode: spread" in back and "  put_selling_enabled: true" in back
    # a second application replaces the value and keeps the key's own comment
    again = sw.apply(back, "monthly")
    assert again.count("mode:") == 1 and "mode: monthly_atm   # spread = 1-3 DTE" in again
    import yaml
    cfg = yaml.safe_load(again)
    assert cfg["index_puts"]["mode"] == "monthly_atm" and cfg["strategy"]["put_selling_enabled"] is False
    assert cfg["index_puts"]["enabled"] is True and cfg["index_puts"]["dry_run"] is False


def test_dashboard_chip_describes_the_monthly_mode():
    html = (Path(__file__).resolve().parents[1] / "src/web/templates/dashboard.html").read_text()
    assert "PUT-style monthly" in html and "index_put_mode == 'monthly_atm'" in html
    assert "8.4%/yr 1996–2026" in html
