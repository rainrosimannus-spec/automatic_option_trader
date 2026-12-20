"""Roadmap stage 1 (2026-12-20, Rain: "Start with stage 1"): credibility-scaled sizing per tactic inside the hard
rail, a scored market view for no_action sessions (right = B, wrong = C), and the Sunday self-review session
that accepts no orders."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.scottish import credibility as cred
from src.scottish import db as sdb
from src.scottish import review as rv
from src.scottish import session as sess_mod
from src.scottish.brain import BrainResult, Plan, TOOLS, run_brain
from src.scottish.config import ScottishConfig
from src.scottish.rails import AccountCtx, ProposedOrder, Quote, check_order
from test_scottish_brain import FakeClient, tu
from test_scottish_session import FakeBroker, plan, scot_db  # noqa: F401


def R(i, grade, right=None, conf=0.7, tactic="index_premium"):
    return NS(id=i, grade=grade, thesis_right=(grade in "AB") if right is None else right, confidence=conf, tactic=tactic)


# ── credibility ───────────────────────────────────────────────────────────────────────────────────
def test_tactic_factor_unproven_then_earned_then_cut():
    assert cred.tactic_factor([]) == {"factor": 0.75, "n": 0, "a": 0, "d": 0, "overconfidence_pp": 0.0, "why": "unproven — 0 scored review(s), 3 needed"}
    assert cred.tactic_factor([R(1, "A"), R(2, "A")])["factor"] == 0.75
    # three A's at 70% confidence: 0.75 + 0.15 = 0.90, hit 100% > stated → no overconfidence cut
    f = cred.tactic_factor([R(1, "A"), R(2, "A"), R(3, "A")])
    assert f["factor"] == 0.90 and f["a"] == 3 and f["overconfidence_pp"] == -30.0
    # five A's reach the rail (ceiling 1.0)
    assert cred.tactic_factor([R(i, "A") for i in range(5)])["factor"] == 1.0
    assert cred.tactic_factor([R(i, "A") for i in range(9)])["factor"] == 1.0
    # D's shrink: 3 D's at 70% confidence → 0.75 − 0.30 = 0.45, overconfident by 70 pp → ×0.8 → floor 0.5
    f = cred.tactic_factor([R(1, "D"), R(2, "D"), R(3, "D")])
    assert f["factor"] == 0.5 and "overconfident by 70 pp" in f["why"]
    # overconfidence alone: 2 B (right) + 2 C (wrong) at 0.9 stated vs 50% hit → 0.75 × 0.8 = 0.60
    f = cred.tactic_factor([R(1, "B", conf=0.9), R(2, "B", conf=0.9), R(3, "C", conf=0.9), R(4, "C", conf=0.9)])
    assert f["factor"] == 0.6 and f["overconfidence_pp"] == 40.0
    # only the last 10 count: 10 old D's then 10 A's → the tactic has redeemed itself
    rows = [R(i, "D") for i in range(10)] + [R(10 + i, "A") for i in range(10)]
    assert cred.tactic_factor(rows)["factor"] == 1.0


def test_factors_cover_every_tactic_and_group_by_tactic():
    fx = cred.factors([R(1, "A"), R(2, "A"), R(3, "A"), R(4, "D", tactic="trend")], ["index_premium", "trend", "hedge"])
    assert fx["index_premium"]["factor"] == 0.9 and fx["trend"]["factor"] == 0.75 and fx["hedge"]["n"] == 0
    assert cred.factor_for([R(1, "A", tactic="x")] * 3, "x")["factor"] == 0.9


def test_rails_apply_the_cap_factor_to_the_rail_only_downward():
    ctx = AccountCtx(nlv=10_000.0, peak_nlv=10_000.0, day_start_nlv=10_000.0)
    ctx.quotes["SPY"] = Quote(bid=600.0, ask=600.2)
    o = ProposedOrder(symbol="SPY", action="BUY", quantity=6, sec_type="STK", limit_price=600.1)        # worst case 1,800
    rails = ScottishConfig().rails
    assert check_order(o, ctx, rails).ok                                                                # 1,800 ≤ 2,000
    v = check_order(o, ctx, rails, cap_factor=0.75)
    assert not v.ok and "credibility 0.75 = 1,500" in v.reason
    assert check_order(o, ctx, rails, cap_factor=1.5).ok and "credibility" not in check_order(o, ctx, rails, cap_factor=1.5).reason   # never above the rail


# ── no_action view ───────────────────────────────────────────────────────────────────────────────
def test_no_action_view_is_required_parsed_and_scored_b_or_c():
    schema = next(t for t in TOOLS if t["name"] == "no_action")["input_schema"]
    assert "view" in schema["required"]
    args = {"reason": "waiting", "tactics_priced": ["index_premium"], "lessons": [], "principles_add": [], "principles_drop": [],
            "view": {"underlying": "", "horizon_days": 5, "direction": "down", "range_low": 0, "range_high": 0, "confidence": 0.65}}
    res = run_brain(ScottishConfig(), "b", {}, client=FakeClient([[tu("no_action", args)]]))
    assert res.plan is None and res.view["underlying"] == "SPY" and res.view["direction"] == "down" and res.view["confidence"] == 0.65
    d = NS(id=9, nlv_at=10_000.0, tactic="index_premium,trend", horizon_end="2026-12-26")
    fc = {**res.view, "level_at": 600.0}
    r = rv.score(d, fc, [("a", 600.0), ("b", 590.0)], [], {}, sat_out=True)
    assert r["grade"] == "B" and r["tactic"] == "no_action" and r["pnl_total"] == 0.0 and r["thesis_right"]
    r = rv.score(d, fc, [("a", 600.0), ("b", 610.0)], [], {}, sat_out=True)
    assert r["grade"] == "C" and not r["thesis_right"] and r["brier"] == pytest.approx(0.65 ** 2, abs=1e-4)


def test_session_stores_the_view_scores_it_and_sizes_by_credibility(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = FakeBroker()
    s = sess_mod.ScottishSession(cfg, b)
    view = {"underlying": "SPY", "horizon_days": 2, "direction": "up", "range_low": 0.0, "range_high": 0.0, "expected_pnl": 0.0,
            "confidence": 0.6, "invalidation": ""}
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, brief, tools, **kw: BrainResult(no_action_reason="nothing", tactics_priced=["trend"], view=view))
    did = s.decide("scheduled")
    with sdb.scot_session() as db:
        d = db.get(sdb.Decision, did)
        assert d.status == "no_action" and d.horizon_end and '"direction":"up"' in d.forecast_json
        level_at = __import__("json").loads(d.forecast_json)["level_at"]
        assert level_at == pytest.approx(b.history("SPY")[-1][1])          # the briefing's SPY last
    # history ends above level_at? FakeBroker's series is rising and the last close equals level_at → "up" fails (move 0) → C
    assert s.score_due(today=date.fromisoformat(d.horizon_end) + timedelta(days=1)) == [did]
    with sdb.scot_session() as db:
        r = db.query(sdb.Review).one()
        assert r.tactic == "no_action" and r.grade == "C" and r.pnl_total == 0.0
        cal = rv.calibration(db.query(sdb.Review).all())
        assert "no_action" in cal["by_tactic"]
    # briefing shows sizing per tactic; a plan at the full rail is vetoed for an unproven tactic
    text, ctx, brief = s.build_briefing("scheduled")
    sz = brief["sizing"]
    assert sz["hard_rail_max_loss"] == 2000.0 and sz["by_tactic"]["index_premium"]["max_loss"] == 1500.0 and sz["by_tactic"]["index_premium"]["factor"] == 0.75
    p = plan(tactic="trend", orders=[{"symbol": "SPY", "action": "BUY", "quantity": 6, "limit_price": 600.1}])        # 1,800 fits the rail, not 75% of it
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, brief, tools, **kw: BrainResult(plan=p))
    did2 = s.decide("scheduled")
    with sdb.scot_session() as db:
        d2 = db.get(sdb.Decision, did2)
        rows = db.query(sdb.Order).filter(sdb.Order.decision_id == did2).all()
        assert d2.status == "vetoed" and d2.cap_factor == 0.75 and "credibility 0.75" in rows[0].rail_verdict
    assert b.placed == []
    # with credibility sizing off the same plan passes the rail
    s2 = sess_mod.ScottishSession(ScottishConfig(account="U_SCOT", enabled=True, dry_run=False, credibility_sizing=False), b)
    did3 = s2.decide("scheduled")
    with sdb.scot_session() as db:
        d3 = db.get(sdb.Decision, did3)
        assert d3.status == "executed" and d3.cap_factor == 1.0 and "sizing" in d3.briefing


# ── Sunday self-review ───────────────────────────────────────────────────────────────────────────
def test_weekly_review_takes_lessons_and_principles_but_never_orders(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = FakeBroker()
    s = sess_mod.ScottishSession(cfg, b)
    sent = []
    s.alerts = NS(send=lambda text, priority="default": sent.append((text, priority)))
    with sdb.scot_session() as db:
        db.add(sdb.Decision(id=3, status="executed", tactic="index_premium", thesis="sold the 690/680", horizon_end="2026-12-18", nlv_at=10_000.0))
        db.add(sdb.Review(decision_id=3, tactic="index_premium", underlying="XSP", direction="range", range_low=685, range_high=760, range_held=True,
                          thesis_right=True, confidence=0.7, brier=0.09, expected_pnl=40, pnl_total=46, pnl_realized=46, grade="A", horizon_end="2026-12-18",
                          move_pct=0.01, path_low_pct=-0.004, path_high_pct=0.01))
        sdb.journal(db, "veto", "something vetoed", 3)
    seen = {}
    def brain(c, text, tools, **kw):
        # run_brain receives the briefing TEXT; the JSON block sits between the header and the tool line
        seen["text"] = text; seen["kw"] = kw
        seen["brief"] = __import__("json").loads(text.split("BRIEFING (JSON):\n", 1)[1].split("\n\nTools:")[0])
        # a plan WITH orders on the Sunday review: lessons/principles must land, the orders must not
        p = plan(tactic="trend", orders=[{"symbol": "SPY", "action": "BUY", "quantity": 1, "limit_price": 600.0}],
                 forecast={"underlying": "SPY", "horizon_days": 5, "direction": "up", "range_low": 0, "range_high": 0, "expected_pnl": 10, "confidence": 0.55, "invalidation": "x"})
        return BrainResult(plan=p, lessons=[{"decision_id": 3, "lesson": "band held, under-sized"}], principles_add=["size the first spread at half the cap"])
    monkeypatch.setattr(sess_mod, "run_brain", brain)
    did = s.decide("weekly_review")
    wb = seen["brief"]["weekly_review"]
    assert seen["kw"] == {"must_review": [3]} and wb["reviews"][0]["decision_id"] == 3 and wb["sessions"][0]["id"] == 3
    assert any(j["kind"] == "veto" for j in wb["journal"]) and "WEEKLY SELF-REVIEW" in seen["text"]
    assert b.placed == []
    with sdb.scot_session() as db:
        d = db.get(sdb.Decision, did)
        assert d.status == "weekly_review" and d.thesis.startswith("[weekly review submitted a plan — orders discarded]")
        assert db.query(sdb.Order).filter(sdb.Order.decision_id == did).count() == 0
        assert db.query(sdb.Review).one().lesson == "band held, under-sized"
        assert [p.text for p in sdb.active_principles(db)] == ["size the first spread at half the cap"]
        assert d.horizon_end and '"direction":"up"' in d.forecast_json          # its view is scored like any other
    assert sent and sent[0][0].startswith("🥃 Scottish: weekly review —")
    # the normal path: no_action with the weekly note
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, brief, tools, **kw: BrainResult(no_action_reason="week: one A, under-sized; from Monday size to the cap"))
    did2 = s.decide("weekly_review")
    with sdb.scot_session() as db:
        d2 = db.get(sdb.Decision, did2)
        assert d2.status == "weekly_review" and d2.thesis.startswith("week: one A")
    assert "from Monday size to the cap" in sent[-1][0]


def test_config_and_jobs_for_stage1():
    c = ScottishConfig()
    assert c.weekly_review_day == "sun" and c.weekly_review_time_et == "17:00" and c.credibility_sizing is True
    src = open("src/scottish/main.py").read()
    assert 'session.decide("weekly_review")' in src and 'id="weekly_review"' in src
    from src.scottish.brain import SYSTEM_PROMPT
    assert "Sizing by credibility" in SYSTEM_PROMPT and "Sunday self-review" in SYSTEM_PROMPT and "`view`" in SYSTEM_PROMPT
