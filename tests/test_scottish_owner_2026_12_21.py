"""2026-12-21 — owner's changes after Rain handed the Scottish Looser over ("do whatever you want with scottish
to succeed"): VIX term structure in the briefing, the Sunday review on the strongest model at the deepest
effort, and the owner's priors in the prompt."""
from types import SimpleNamespace as NS

from src.scottish.config import ScottishConfig
from src.scottish.session import ScottishSession


def _sess(levels: dict):
    s = ScottishSession.__new__(ScottishSession)
    s.broker = NS(index_level=lambda sym, exchange="CBOE": levels.get(sym))
    return s


def test_vix_term_contango_and_ratios():
    t = _sess({"VIX9D": 15.12, "VIX3M": 20.09, "VIX6M": 22.32}).vix_term(17.34)
    assert t["shape"] == "contango" and t["vix_over_vix3m"] == 0.863 and t["vix9d_over_vix"] == 0.872
    assert t["VIX6M"] == 22.32 and t["VIX"] == 17.34


def test_vix_term_backwardation_and_flat():
    assert _sess({"VIX3M": 30.0}).vix_term(36.0)["shape"] == "backwardation"
    assert _sess({"VIX3M": 20.0}).vix_term(19.5)["shape"] == "flat"


def test_vix_term_fails_soft_without_the_three_month_point():
    s = _sess({})
    assert s.vix_term(None) is None
    assert s.vix_term(17.0) == {"VIX": 17.0}            # partial, no shape claimed
    s.broker = NS(index_level=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("354")))
    assert s.vix_term(17.0) == {"VIX": 17.0}


def test_market_snapshot_carries_vix_term(monkeypatch):
    s = ScottishSession.__new__(ScottishSession)
    closes = [(f"d{i}", 700.0 + i) for i in range(30)]
    s.broker = NS(history=lambda sym, n: closes if sym == "SPY" else [],
                  index_level=lambda sym, exchange="CBOE": {"VIX": 17.0, "VIX3M": 20.0, "XSP": 73.0}.get(sym))
    snap = s.market_snapshot()
    assert snap["VIX"] == 17.0 and snap["vix_term"]["shape"] == "contango" and snap["XSP"] == 73.0


def test_weekly_review_uses_strongest_model_and_deepest_effort_by_default():
    cfg = ScottishConfig()
    assert cfg.weekly_review_model == "claude-fable-5-2" and cfg.weekly_review_effort == "xhigh"
    assert cfg.effort == "high"                      # ordinary sessions unchanged


def test_decide_applies_the_weekly_override_only_to_the_review(monkeypatch):
    seen = {}

    def fake_build(self, trigger):
        raise _Stop(trigger)

    class _Stop(Exception):
        pass

    s = ScottishSession.__new__(ScottishSession)
    s.cfg = ScottishConfig(model="claude-opus-5-5", effort="high")
    monkeypatch.setattr(ScottishSession, "build_briefing", fake_build)
    # capture the cfg copy: decide() computes it before build_briefing — read it through model_copy
    captured = []
    orig = ScottishConfig.model_copy

    def spy_copy(self_cfg, *a, **k):
        c = orig(self_cfg, *a, **k)
        captured.append(c)
        return c

    monkeypatch.setattr(ScottishConfig, "model_copy", spy_copy)
    for trig in ("weekly_review", "scheduled"):
        try:
            s.decide(trig)
        except _Stop:
            pass
    assert captured and captured[0].model == "claude-fable-5-2" and captured[0].effort == "xhigh"
    assert len(captured) == 1                        # the scheduled session made no copy → cfg unchanged


def test_prompt_carries_the_owners_priors_and_the_term_structure():
    from src.scottish.brain import SYSTEM_PROMPT
    assert "Owner's priors" in SYSTEM_PROMPT and "vix_term" in SYSTEM_PROMPT
    assert "backwardation" in SYSTEM_PROMPT and "640/650 → 655/665 → 680/690" in SYSTEM_PROMPT
    assert "the playbook is yours" in SYSTEM_PROMPT
