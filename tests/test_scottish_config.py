"""Scottish Looser ships disarmed and can never point at the options account."""
from pathlib import Path

import yaml

from src.core.config import Settings
from src.scottish.config import ScottishConfig, account_clash


def test_defaults_are_disarmed_and_isolated():
    c = ScottishConfig()
    assert c.enabled is False and c.account == "" and c.armed is False
    assert c.client_id == 21 and c.db_path == "data/scottish.db" and c.log_file == "scottish.log"
    assert c.rails.per_position_max_loss_pct == 0.20 and c.rails.daily_loss_halt_pct == 0.25 and c.rails.drawdown_halt_pct == 0.40
    assert c.rails.allow_undefined_risk is False
    assert Settings().scottish.armed is False


def test_account_clash():
    assert account_clash(ScottishConfig(account="U1"), "U1") is True
    assert account_clash(ScottishConfig(account="U2"), "U1") is False
    assert account_clash(ScottishConfig(account=""), "U1") is False


def test_live_yaml_block_present_and_disarmed_until_rain_arms_it():
    y = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/settings.yaml").read_text())
    sc = y.get("scottish")
    assert sc is not None, "scottish: block missing from settings.yaml"
    assert sc["client_id"] == 21 and sc["port"] == 4003 and sc["port"] != y["ibkr"]["port"]   # 12-09: own gateway (user claudevaska)
    assert sc["account"] != y["ibkr"]["account"]
    assert sc["rails"]["per_position_max_loss_pct"] == 0.20
    assert sc["rails"]["daily_loss_halt_pct"] == 0.25
    assert sc["rails"]["drawdown_halt_pct"] == 0.40
    cfg = ScottishConfig(**sc)
    assert cfg.armed is False or cfg.account, "armed without an account"


def test_morning_session_runs_on_fable():
    y = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/settings.yaml").read_text())
    cfg = ScottishConfig(**y["scottish"])
    assert cfg.decision_models == {"09:45": "claude-fable-5-2"} and "09:45" in cfg.decision_times_et
    assert cfg.model == "claude-opus-5-5"
