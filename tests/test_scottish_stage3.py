"""Roadmap stage 3 (2026-12-20, Rain: "stage 3?"): earned rails — the per-position rail moves only on scored blocks of reviews,
deterministically, inert at record zero — and the trader's own versioned playbook, edited only in the Sunday self-review."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.scottish import db as sdb
from src.scottish import earned
from src.scottish import session as sess_mod
from src.scottish.brain import BrainResult, Forecast, TOOLS, SYSTEM_PROMPT
from src.scottish.config import ScottishConfig
from test_scottish_session import FakeBroker, plan, scot_db  # noqa: F401


def R(i, pnl, right, conf):
    return NS(id=i, pnl_total=pnl, thesis_right=right, confidence=conf)


def test_earned_rail_is_inert_then_steps_on_judged_blocks():
    e = earned.earned_rail([], 10_000, 10_000, False)
    assert e["pct"] == 0.20 and e["steps"] == 0 and e["blocks"] == 0 and not e["dd_cut"] and "20 more" in e["next_step_needs"]
    # 19 reviews: still nothing judged
    rows = [R(i, 10.0, True, 0.6) for i in range(19)]
    assert earned.earned_rail(rows, 10_000, 10_000, False)["pct"] == 0.20
    # block 1 paid and calibrated → +1 step
    rows.append(R(19, 10.0, True, 0.6))
    e = earned.earned_rail(rows, 10_000, 10_000, False)
    assert e["pct"] == 0.225 and e["steps"] == 1 and e["block_log"][0].startswith("block 1: +1")
    # block 2 paid but overconfident (conf 0.95 vs hit 60%) → 0
    rows += [R(20 + i, 5.0 if i % 5 < 3 else -4.0, i % 5 < 3, 0.95) for i in range(20)]
    e = earned.earned_rail(rows, 10_000, 10_000, False)
    assert e["steps"] == 1 and "overconfidence" in e["block_log"][1]
    # block 3 lost → −1
    rows += [R(40 + i, -10.0, False, 0.3) for i in range(20)]
    assert earned.earned_rail(rows, 10_000, 10_000, False)["pct"] == 0.20
    # bounds: eight winning blocks cannot exceed 30%
    big = [R(i, 10.0, True, 0.6) for i in range(20 * 8)]
    assert earned.earned_rail(big, 10_000, 10_000, False)["pct"] == 0.30
    bad = [R(i, -10.0, False, 0.6) for i in range(20 * 8)]
    assert earned.earned_rail(bad, 10_000, 10_000, False)["pct"] == 0.10
    # deterministic: order of input does not matter
    assert earned.earned_rail(list(reversed(rows)), 10_000, 10_000, False) == earned.earned_rail(rows, 10_000, 10_000, False)


def test_drawdown_cut_halves_with_hysteresis():
    rows = [R(i, 10.0, True, 0.6) for i in range(20)]      # 22.5% earned
    e = earned.earned_rail(rows, 8_400, 10_000, False)      # −16% → cut
    assert e["dd_cut"] and e["pct"] == 0.1125
    e = earned.earned_rail(rows, 9_000, 10_000, True)       # −10%: still cut (hysteresis)
    assert e["dd_cut"] and e["pct"] == 0.1125
    e = earned.earned_rail(rows, 9_300, 10_000, True)       # −7%: restored
    assert not e["dd_cut"] and e["pct"] == 0.225
    e = earned.earned_rail(rows, 9_000, 10_000, False)      # −10% from a clean state: no cut
    assert not e["dd_cut"]
    assert earned.earned_rail([R(i, -10.0, False, 0.6) for i in range(160)], 5_000, 10_000, False)["pct"] == 0.10   # floor holds under the cut


def test_schema_prompt_and_briefing_carry_stage3(scot_db):
    sp = next(t for t in TOOLS if t["name"] == "submit_plan")["input_schema"]
    na = next(t for t in TOOLS if t["name"] == "no_action")["input_schema"]
    for sch in (sp, na):
        assert "principles_confirm" in sch["required"] and "playbook_update" in sch["required"]
    assert "Earned rails (stage 3)" in SYSTEM_PROMPT and "Playbook (stage 3)" in SYSTEM_PROMPT
    cfg = ScottishConfig(account="U_SCOT", enabled=True)
    assert cfg.earned_rails and cfg.playbook_path.endswith("scottish_playbook.md")
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["rails"]["earned"]["per_position_pct"] == 0.20 and brief["rails"]["earned"]["base_pct"] == 0.20
    assert brief["playbook"]["version"] == 0 and "Sunday" in brief["playbook"]["editable"]
    assert brief["sizing"]["hard_rail_max_loss"] == pytest.approx(brief["account"]["nlv"] * 0.20)
    assert brief["_rail_pct"] == 0.20
    # the page's chip reads the state the session wrote
    with sdb.scot_session() as db:
        assert sdb.get_state(db, "earned_rail_pct") == "0.2000"


def test_earned_rail_binds_the_plan_and_is_recorded(scot_db, monkeypatch, tmp_path):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False, playbook_path=str(tmp_path / "pb.md"))
    b = FakeBroker()
    s = sess_mod.ScottishSession(cfg, b)
    sent = []
    s.alerts = NS(send=lambda text, priority="default": sent.append(text))
    s.build_briefing("scheduled")                              # first measurement at record zero: 20%, silent
    # eight losing blocks on the record → rail at the 10% floor
    with sdb.scot_session() as db:
        for i in range(160):
            db.add(sdb.Review(decision_id=1, pnl_total=-10.0, thesis_right=False, confidence=0.6, grade="D", tactic="index_premium",
                              direction="down", scored_at=datetime.utcnow()))
    # a 6-share SPY buy at ~600: worst case 1,800 = 18% of 10k → passes a 20% rail, is vetoed at 10%
    p = plan(orders=[{"action": "BUY", "symbol": "SPY", "sec_type": "STK", "quantity": 6, "limit_price": 600.0, "note": "test"}])
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, text, tools, **kw: BrainResult(plan=p))
    did = s.decide("scheduled")
    with sdb.scot_session() as db:
        d = db.get(sdb.Decision, did)
        assert d.rail_pct == 0.10
        o = db.query(sdb.Order).filter(sdb.Order.decision_id == did).one()
        assert o.status == "vetoed" and "10%" in (o.rail_verdict or "") or "1,000" in (o.rail_verdict or "") or "1000" in (o.rail_verdict or "")
        assert any(j.kind == "rail" and "20.0% → 10.0%" in j.text for j in db.query(sdb.Journal).all())
    assert any("per-position rail now 10.0%" in t for t in sent)


def test_playbook_only_in_the_sunday_review_and_principles_promote(scot_db, monkeypatch, tmp_path):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=True, playbook_path=str(tmp_path / "pb.md"))
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    with sdb.scot_session() as db:
        db.add(sdb.Principle(text="no 1-DTE credit into a Fed day"))
        db.add(sdb.Principle(text="stale, never confirmed", created_at=datetime.utcnow() - timedelta(days=40)))
    res = BrainResult(no_action_reason="nothing priced", view=Forecast(underlying="SPY", horizon_days=1, direction="flat", confidence=0.5).model_dump())
    res.playbook_update = "## Setups\n- sell XSP put spreads at 2σ when IV/RV > 1"
    res.principles_confirm = [1]
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, text, tools, **kw: res)
    s.decide("scheduled")                                     # weekday: playbook edit ignored, confirmation counted
    with sdb.scot_session() as db:
        assert sdb.current_playbook(db) is None and db.get(sdb.Principle, 1).confirmations == 1 and not db.get(sdb.Principle, 1).promoted
        assert any("edit ignored outside the Sunday" in j.text for j in db.query(sdb.Journal).all())
        assert db.get(sdb.Principle, 2).active                # pruning only on Sunday
    s.decide("weekly_review")                                 # Sunday: playbook v1, second confirmation, stale principle pruned
    s.decide("weekly_review")                                 # third confirmation → promoted; identical text → no new version
    with sdb.scot_session() as db:
        pb = sdb.current_playbook(db)
        assert pb.version == 1 and pb.text.startswith("## Setups")
        p1 = db.get(sdb.Principle, 1)
        assert p1.confirmations == 3 and p1.promoted
        assert not db.get(sdb.Principle, 2).active and any("unconfirmed after 30 days" in j.text for j in db.query(sdb.Journal).all())
        assert any("PROMOTED #1" in j.text for j in db.query(sdb.Journal).all())
    assert (tmp_path / "pb.md").read_text().startswith("# Scottish Looser playbook — version 1")
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["playbook"]["version"] == 1 and brief["playbook"]["confirmed_principles"][0]["id"] == 1
    # a long edit is clipped, a changed text makes version 2
    res.playbook_update = "x" * 7000
    s.decide("weekly_review")
    with sdb.scot_session() as db:
        pb = sdb.current_playbook(db)
        assert pb.version == 2 and len(pb.text) == sdb.PLAYBOOK_MAX_CHARS
