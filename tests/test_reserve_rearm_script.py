"""--rearm on scripts/compounder_reserve_seed.py: new cycle, SPY peak kept (Rain, 2026-12-02)."""
import importlib.util
import json
import os

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "compounder_reserve_seed.py")
_spec = importlib.util.spec_from_file_location("compounder_reserve_seed", _PATH)
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)


def test_rearm_keeps_peak_and_zeroes_cycle():
    v = seed.rearm_values(json.dumps({"peak": 781.28, "tranches_fired": 1}), None, "2026-12-02")
    assert json.loads(v["compounder_reserve_state"]) == {"peak": 781.28, "tranches_fired": 0}
    assert v["compounder_reserve_spent"] == "0"
    assert v["compounder_reserve_spend_today"] == "0"
    assert v["compounder_reserve_spend_date"] == "2026-12-02"


def test_rearm_peak_override_and_missing_state():
    v = seed.rearm_values(None, 800.0, "2026-12-02")
    assert json.loads(v["compounder_reserve_state"]) == {"peak": 800.0, "tranches_fired": 0}
    v2 = seed.rearm_values("not json", None, "2026-12-02")
    assert json.loads(v2["compounder_reserve_state"]) == {"peak": 0.0, "tranches_fired": 0}


def test_rearm_matches_buyer_new_high_path():
    """Same outcome as compounder.reserve_update on a new high with rearm_on_new_high."""
    from src.portfolio import compounder as cmp
    st = cmp.ReserveState(781.28, 1)
    st2, _dd = cmp.reserve_update(st, 790.0, (0.10, 0.20, 0.30), rearm_on_new_high=True)
    assert st2.tranches_fired == 0
    v = seed.rearm_values(json.dumps({"peak": 790.0, "tranches_fired": 1}), None, "2026-12-02")
    assert json.loads(v["compounder_reserve_state"])["tranches_fired"] == st2.tranches_fired
