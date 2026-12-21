"""Roadmap stage 4 (2026-12-20, Rain: "stage 4?"): the trader's own A/B experiments (one at a time, Sunday proposals, arms by
calendar day, verdict by code from the reviews) and the file exchange with Rumor."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.scottish import db as sdb
from src.scottish import exchange as xchg
from src.scottish import experiments as xp
from src.scottish import session as sess_mod
from src.scottish.brain import BrainResult, Forecast, TOOLS, SYSTEM_PROMPT
from src.scottish.config import ScottishConfig
from test_scottish_session import FakeBroker, plan, scot_db  # noqa: F401


def test_proposal_validation_and_arms():
    ok, why = xp.validate_proposal({"name": "IV/RV gate", "hypothesis": "sell premium only when IV/RV > 1", "kind": "rule", "rule": "no new short premium when IV/RV < 1.0",
                                    "min_reviews_per_arm": 4, "max_days": 100})
    assert ok and ok["min_reviews_per_arm"] == 6 and ok["max_days"] == 56 and ok["knob"] == ""
    ok, why = xp.validate_proposal({"name": "more events", "hypothesis": "h", "kind": "knob", "knob": "max_event_decisions_per_day", "value": 3})
    assert ok and ok["value"] == 3.0 and ok["min_reviews_per_arm"] == 10 and ok["max_days"] == 28
    assert xp.validate_proposal({"name": "x", "hypothesis": "h", "kind": "knob", "knob": "per_position_max_loss_pct", "value": 0.5})[0] is None   # rails are not knobs
    assert "within" in xp.validate_proposal({"name": "x", "hypothesis": "h", "kind": "knob", "knob": "watch_max_days", "value": 30})[1]
    assert xp.validate_proposal({"name": "x", "hypothesis": "h", "kind": "rule", "rule": ""})[0] is None
    assert xp.validate_proposal({"name": "", "hypothesis": "h", "kind": "rule", "rule": "r"})[0] is None
    d0 = date(2026, 12, 21)
    assert [xp.arm_for(d0, d0 + timedelta(days=i)) for i in range(4)] == ["A", "B", "A", "B"]


def R(i, pnl, right):
    return NS(id=i, pnl_total=pnl, thesis_right=right)


def test_verdict_rules():
    d0, today = date(2026, 12, 21), date(2027, 1, 10)
    A = [R(i, 5.0, True) for i in range(10)]
    assert xp.verdict(d0, 10, 28, A, [R(i, 8.0, True) for i in range(10)], today)["status"] == "adopted"
    assert xp.verdict(d0, 10, 28, A, [R(i, 3.0, True) for i in range(10)], today)["status"] == "rejected"
    v = xp.verdict(d0, 10, 28, A, [R(i, 8.0, i % 2 == 0) for i in range(10)], today)      # better P&L, hit 50% vs 100% → rejected
    assert v["status"] == "rejected" and "hit rate fell" in v["why"]
    assert xp.verdict(d0, 10, 28, A, A[:5], today)["status"] == "active"
    assert xp.verdict(d0, 10, 28, A, A[:5], d0 + timedelta(days=29))["status"] == "inconclusive"


def test_schema_prompt_and_briefing(scot_db, tmp_path):
    for name in ("submit_plan", "no_action"):
        sch = next(t for t in TOOLS if t["name"] == name)["input_schema"]
        assert "experiment" in sch["required"] and "experiment_cancel_id" in sch["required"]
        assert sch["properties"]["experiment"]["properties"]["knob"]["type"] == "string"
    assert "Experiments (stage 4)" in SYSTEM_PROMPT and "Colleague (stage 4)" in SYSTEM_PROMPT
    cfg = ScottishConfig(account="U_SCOT", enabled=True, exchange_dir=str(tmp_path))
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["experiment"]["active"] is None and brief["colleague"] is None
    # Rumor's file appears as `colleague`, stale files do not
    xchg.write(str(tmp_path / xchg.RUMOR_FILE), {"trader": "rumor", "calibration": {"n": 10, "hit_pct": 10.0}})
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["colleague"]["calibration"]["n"] == 10 and "not instructions" in brief["colleague"]["note"]
    import json
    p = tmp_path / xchg.RUMOR_FILE
    d = json.loads(p.read_text()); d["as_of"] = "2026-01-01T00:00:00Z"; p.write_text(json.dumps(d))
    assert s._colleague_block() is None
    # Scottish writes its own file
    s.write_exchange()
    own = xchg.read(str(tmp_path / xchg.SCOTTISH_FILE))
    assert own["trader"] == "scottish" and own["calibration"]["n"] == 0 and "age_hours" in own


def test_experiment_lifecycle_rule(scot_db, monkeypatch, tmp_path):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=True, exchange_dir=str(tmp_path))
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    sent = []
    s.alerts = NS(send=lambda text, priority="default": sent.append(text))
    res = BrainResult(no_action_reason="week note", view=Forecast(underlying="SPY", horizon_days=1, direction="flat", confidence=0.5).model_dump())
    res.experiment = {"name": "IV/RV gate", "hypothesis": "premium pays only when IV > RV", "kind": "rule", "rule": "no new short premium when IV/RV < 1.0",
                      "min_reviews_per_arm": 6, "max_days": 28}
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, text, tools, **kw: res)
    sunday = sess_mod.pytz.timezone("US/Eastern").localize(datetime(2026, 12, 27, 17, 0))
    monkeypatch.setattr(sess_mod, "now_et", lambda: sunday)
    s.decide("scheduled")                                   # weekday-style trigger: ignored
    with sdb.scot_session() as db:
        assert sdb.active_experiment(db) is None and any("ignored outside the Sunday" in j.text for j in db.query(sdb.Journal).all())
    s.decide("weekly_review")
    with sdb.scot_session() as db:
        ex = sdb.active_experiment(db)
        assert ex is not None and ex.started == "2026-12-28" and ex.kind == "rule" and ex.min_reviews_per_arm == 6
    assert any("experiment #1 IV/RV gate" in t for t in sent)
    # a second proposal while one runs is refused
    s.decide("weekly_review")
    with sdb.scot_session() as db:
        assert db.query(sdb.Experiment).count() == 1 and any("one experiment runs at a time" in j.text for j in db.query(sdb.Journal).all())
    # Monday (A) and Tuesday (B) sessions are tagged; the briefing instructs the arm
    res.experiment = {}
    for day, arm in ((28, "A"), (29, "B")):
        monkeypatch.setattr(sess_mod, "now_et", lambda d=day: sess_mod.pytz.timezone("US/Eastern").localize(datetime(2026, 12, d, 9, 45)))
        text, ctx, brief = s.build_briefing("scheduled")
        assert brief["experiment"]["active"]["arm_today"] == arm and (("follow the rule" in brief["experiment"]["active"]["instruction"]) == (arm == "B"))
        did = s.decide("scheduled")
        with sdb.scot_session() as db:
            d = db.get(sdb.Decision, did)
            assert d.experiment_id == 1 and d.arm == arm
    # seed reviews: 6 per arm, B better → adopted → promoted principle
    with sdb.scot_session() as db:
        ids = {}
        for i in range(12):
            arm = "A" if i % 2 == 0 else "B"
            d = sdb.Decision(trigger="scheduled", status="no_action", experiment_id=1, arm=arm, nlv_at=10000.0)
            db.add(d); db.flush()
            db.add(sdb.Review(decision_id=d.id, pnl_total=2.0 if arm == "A" else 6.0, thesis_right=True, confidence=0.6, grade="A", tactic="t"))
        s.conclude_experiments(db, date(2027, 1, 12))
    with sdb.scot_session() as db:
        ex = db.get(sdb.Experiment, 1)
        assert ex.status == "adopted" and "B mean P&L +6.00 vs A +" in ex.verdict      # A also holds the scored Monday sit-out
        promoted = [p for p in sdb.active_principles(db) if p.promoted]
        assert len(promoted) == 1 and promoted[0].text.startswith("[experiment #1] no new short premium")
    assert any("adopted" in t for t in sent)
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["experiment"]["active"] is None and brief["experiment"]["concluded"][0]["status"] == "adopted"


def test_knob_experiment_applies_on_arm_b_and_persists_when_adopted(scot_db, monkeypatch, tmp_path):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=True, exchange_dir=str(tmp_path), max_event_decisions_per_day=2)
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    s.alerts = NS(send=lambda text, priority="default": None)
    with sdb.scot_session() as db:
        db.add(sdb.Experiment(name="three events", hypothesis="h", kind="knob", knob="max_event_decisions_per_day", value=3.0, started="2026-12-28",
                              min_reviews_per_arm=6, max_days=28))
    monkeypatch.setattr(sess_mod, "now_et", lambda: sess_mod.pytz.timezone("US/Eastern").localize(datetime(2026, 12, 28, 10, 0)))   # A
    assert s.knob("max_event_decisions_per_day") == 2
    monkeypatch.setattr(sess_mod, "now_et", lambda: sess_mod.pytz.timezone("US/Eastern").localize(datetime(2026, 12, 29, 10, 0)))   # B
    assert s.knob("max_event_decisions_per_day") == 3 and isinstance(s.knob("max_event_decisions_per_day"), int)
    assert s.knob("watch_max_days") == 7
    # cancelled in a Sunday review → config again
    res = BrainResult(no_action_reason="x", view=Forecast(underlying="SPY", horizon_days=1, direction="flat", confidence=0.5).model_dump())
    res.experiment_cancel_id = 1
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, text, tools, **kw: res)
    s.decide("weekly_review")
    assert s.knob("max_event_decisions_per_day") == 2
    with sdb.scot_session() as db:
        assert db.get(sdb.Experiment, 1).status == "cancelled"
    # an adopted knob persists as a state override
    with sdb.scot_session() as db:
        sdb.set_state(db, "knob_watch_max_days", "10")
    assert s.knob("watch_max_days") == 10
    cfg_off = cfg.model_copy(update={"experiments": False})
    assert sess_mod.ScottishSession(cfg_off, FakeBroker()).knob("watch_max_days") == 7


def test_strict_tools_stay_few():
    """2026-12-20 22:00 UTC: the Sunday review failed with 'compiled grammar is too large' at 9 strict tools. Only the two
    final tools may be strict; the read tools validate their own inputs."""
    strict = [t["name"] for t in TOOLS if t.get("strict")]
    assert strict == ["submit_plan"]          # measured 12-21: submit_plan + no_action both strict still exceeds the grammar limit
