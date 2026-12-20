"""2026-12-20 (Rain: "build the feedback loop and the heartbeat"). The trader's plan carries a forecast; code scores
it at the horizon (review.py); the next session must write a lesson for every scored decision (brain bounces a
plan without one); principles are the trader's own bounded rule list; the heartbeat alerts after N minutes
without the gateway and announces the recovery; the page shows all of it."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.scottish import db as sdb
from src.scottish import heartbeat as hb
from src.scottish import review as rv
from src.scottish import session as sess_mod
from src.scottish.brain import BrainResult, Plan, TOOLS, run_brain
from src.scottish.config import ScottishConfig
from src.scottish.rails import Holding
from test_scottish_brain import FakeClient, GOOD, tu
from test_scottish_session import FakeBroker, scot_db  # noqa: F401  (fixture)


def _order(decision_id, action, qty, price, *, symbol="XSP", sec_type="OPT", right="P", strike=690.0, expiry="20270121", comm=1.0, when=None, oid=1):
    return NS(id=oid, decision_id=decision_id, symbol=symbol, sec_type=sec_type, right=right, strike=strike, expiry=expiry, action=action,
              filled_qty=qty, fill_price=price, commission=comm, status="filled", ts=when or datetime(2026, 12, 18, 17, 30),
              updated_at=when or datetime(2026, 12, 18, 17, 30))


# ── review.py: pure scoring ───────────────────────────────────────────────────────────────────────
def test_horizon_counts_trading_days_and_due_means_the_horizon_day_has_passed():
    assert rv.trading_days_after(date(2026, 12, 18), 1) == date(2026, 12, 21)        # Friday → Monday
    assert rv.horizon_end(datetime(2026, 12, 18, 17, 30), 5) == "2026-12-25"
    d = NS(horizon_end="2026-12-22", status="executed")
    assert not rv.is_due(d, date(2026, 12, 22)) and rv.is_due(d, date(2026, 12, 23))
    assert rv.is_due(NS(horizon_end="2026-12-22", status="no_action"), date(2027, 1, 1))        # stage 1: a no_action view is scored too
    assert not rv.is_due(NS(horizon_end="2026-12-22", status="vetoed"), date(2027, 1, 1))
    assert not rv.is_due(NS(horizon_end="", status="executed"), date(2027, 1, 1))


def test_score_credit_spread_that_held_its_band_grade_a():
    """690/680 XSP put spread sold for 0.80 net, 1 contract: forecast range 685–760 over 5 days; XSP drifted up 1%, band
    held, the spread was bought back for 0.30 → +$50 − commissions vs expected +$40."""
    d = NS(id=23, nlv_at=10_300.0, tactic="index_premium", horizon_end="2026-12-25")
    fc = {"underlying": "XSP", "direction": "range", "range_low": 685.0, "range_high": 760.0, "expected_pnl": 40.0,
          "confidence": 0.7, "level_at": 727.0}
    closes = [("2026-12-18", 727.0), ("2026-12-21", 724.0), ("2026-12-22", 730.0), ("2026-12-23", 733.0), ("2026-12-24", 734.3)]
    fills = [_order(23, "SELL", 1, 3.59, strike=690.0, oid=1), _order(23, "BUY", 1, 2.79, strike=680.0, oid=2),
             _order(23, "BUY", 1, 2.20, strike=690.0, oid=3, when=datetime(2026, 12, 24, 15, 0)),
             _order(23, "SELL", 1, 1.90, strike=680.0, oid=4, when=datetime(2026, 12, 24, 15, 0))]
    r = rv.score(d, fc, closes, fills, marks={})
    assert r["move_pct"] == pytest.approx(734.3 / 727 - 1, abs=1e-4) and r["path_low_pct"] == pytest.approx(724 / 727 - 1, abs=1e-4)
    assert r["range_held"] and r["direction_hit"] and r["thesis_right"]
    # short 690: 3.59 → 2.20 = +139; long 680: 2.79 → 1.90 = −89; 4 commissions
    assert r["pnl_realized"] == pytest.approx(139 - 89 - 4, abs=0.01) and r["pnl_open"] == 0.0
    assert r["grade"] == "A" and r["brier"] == pytest.approx((0.7 - 1) ** 2, abs=1e-4)
    assert r["pnl_pct_nlv"] == pytest.approx(46 / 10_300, abs=1e-4) and r["decision_id"] == 23


def test_score_wrong_direction_with_open_lots_marked_grade_d_and_flat_band():
    d = NS(id=5, nlv_at=10_000.0, tactic="trend", horizon_end="2026-12-23")
    fc = {"underlying": "AAPL", "direction": "up", "range_low": 0, "range_high": 0, "expected_pnl": 150.0, "confidence": 0.8, "level_at": 200.0}
    closes = [("2026-12-18", 200.0), ("2026-12-19", 196.0), ("2026-12-22", 193.0)]
    fills = [_order(5, "BUY", 10, 200.0, symbol="AAPL", sec_type="STK", right="", strike=0.0, expiry="", comm=1.0, oid=1)]
    r = rv.score(d, fc, closes, fills, marks={"AAPL": 193.0})
    assert not r["direction_hit"] and not r["thesis_right"] and not r["range_held"]
    assert r["pnl_realized"] == -1.0 and r["pnl_open"] == pytest.approx(-70.0) and r["pnl_total"] == pytest.approx(-71.0)
    assert r["grade"] == "D" and r["brier"] == pytest.approx(0.64, abs=1e-4)
    # "flat" is ±1%; a wrong call that still made money is a C (defended), not an A
    fc2 = {**fc, "direction": "flat", "confidence": 0.5}
    r2 = rv.score(d, fc2, closes, [], marks={})
    assert not r2["direction_hit"] and r2["grade"] == "C" and r2["pnl_total"] == 0.0
    assert rv.score(d, {**fc, "direction": "flat"}, [("d", 200.0), ("d2", 201.0)], [], {})["direction_hit"]


def test_calibration_and_account_curve():
    R = lambda **k: NS(**{"tactic": "index_premium", "thesis_right": True, "confidence": 0.7, "brier": 0.09, "pnl_total": 40.0,
                           "expected_pnl": 40.0, "pnl_pct_nlv": 0.004, "grade": "A", **k})
    cal = rv.calibration([R(), R(thesis_right=False, grade="D", pnl_total=-80.0, brier=0.49), R(tactic="trend", confidence=0.9)])
    assert cal["n"] == 3 and cal["thesis_right_pct"] == pytest.approx(66.7) and cal["avg_confidence_pct"] == pytest.approx(76.7)
    assert cal["overconfidence_pp"] == pytest.approx(10.0) and cal["pnl_total"] == 0.0 and cal["pnl_vs_expected"] == -120.0
    assert cal["grades"] == {"A": 2, "D": 1} and set(cal["by_tactic"]) == {"index_premium", "trend"}
    assert rv.calibration([]) == {"n": 0}
    t0 = datetime(2026, 12, 9, 15, 0)
    snaps = [NS(ts=t0, nlv=10_000.0), NS(ts=t0 + timedelta(days=5), nlv=10_300.0), NS(ts=t0 + timedelta(days=8), nlv=10_100.0),
             NS(ts=t0 + timedelta(days=30), nlv=10_400.0)]
    c = rv.account_curve(snaps)
    assert c["total_pct"] == 4.0 and c["max_drawdown_pct"] == pytest.approx(-1.94, abs=0.01) and c["days"] == 30.0
    assert c["annualised_pct"] == pytest.approx(((1.04) ** (365 / 30) - 1) * 100, abs=0.1)
    assert rv.account_curve([NS(ts=t0, nlv=1.0)]) is None


# ── brain: the forecast is in the schema; a due review without a lesson is bounced ───────────────
def test_plan_schema_carries_forecast_lessons_principles_and_bounces_a_missing_lesson():
    sub = next(t for t in TOOLS if t["name"] == "submit_plan")["input_schema"]
    assert {"forecast", "lessons", "principles_add", "principles_drop"} <= set(sub["required"])
    assert "lessons" in next(t for t in TOOLS if t["name"] == "no_action")["input_schema"]["required"]
    good = {**GOOD, "forecast": {"underlying": "SPY", "horizon_days": 5, "direction": "up", "range_low": 0, "range_high": 0,
                                 "expected_pnl": 60, "confidence": 0.6, "invalidation": "close under 580"},
            "lessons": [], "principles_add": ["never add to a loser"], "principles_drop": []}
    client = FakeClient([[tu("submit_plan", good)],                                                   # no lesson for #7 → bounced
                         [tu("submit_plan", {**good, "lessons": [{"decision_id": 7, "lesson": "sold too early; the band held"}]}, "t2")]])
    res = run_brain(ScottishConfig(), "briefing", {}, client=client, must_review=[7])
    assert isinstance(res.plan, Plan) and res.plan.forecast.underlying == "SPY" and res.plan.forecast.horizon_days == 5
    assert res.lessons == [{"decision_id": 7, "lesson": "sold too early; the band held"}] and res.principles_add == ["never add to a loser"]
    # the fake client keeps a reference to the shared message list, so look the bounce up rather than index it
    bounce = next(c for m in client.calls[1]["messages"] if isinstance(m.get("content"), list)
                  for c in m["content"] if isinstance(c, dict) and c.get("is_error"))
    assert "lessons missing for decision(s) [7]" in bounce["content"]
    assert res.transcript[0]["result"].startswith("lessons missing")
    # no_action is held to the same duty, and passes when the lesson is there
    client = FakeClient([[tu("no_action", {"reason": "nothing", "tactics_priced": ["trend"], "lessons": [], "principles_add": [], "principles_drop": [3]})],
                         [tu("no_action", {"reason": "nothing", "tactics_priced": ["trend"], "lessons": [{"decision_id": 9, "lesson": "x"}],
                                           "principles_add": [], "principles_drop": [3]}, "t2")]])
    res = run_brain(ScottishConfig(), "briefing", {}, client=client, must_review=[9])
    assert res.plan is None and res.no_action_reason == "nothing" and res.lessons[0]["decision_id"] == 9 and res.principles_drop == [3]
    # without a due review nothing changes for the old callers
    res = run_brain(ScottishConfig(), "briefing", {}, client=FakeClient([[tu("submit_plan", good)]]))
    assert isinstance(res.plan, Plan)


def test_system_prompt_explains_the_loop_without_naming_any_arena():
    from src.scottish.brain import SYSTEM_PROMPT
    assert "forecast" in SYSTEM_PROMPT and "lessons" in SYSTEM_PROMPT and "principles" in SYSTEM_PROMPT and "Brier" in SYSTEM_PROMPT
    assert "arena" not in SYSTEM_PROMPT.lower() and "prize" not in SYSTEM_PROMPT.lower()


# ── session: forecast stored, scored when due, lesson demanded, principles applied, briefing shows it ──
def _plan_with_forecast(**fc):
    base = {"thesis": "sell the 690/680", "regime": "range", "tactic": "index_premium",
            # the fake broker quotes every option 1.0/1.2, so limits sit at 1.1 (a far limit is vetoed by the rails)
            "orders": [{"symbol": "XSP", "action": "BUY", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 680, "expiry": "20270121", "limit_price": 1.1, "group": "g"},
                       {"symbol": "XSP", "action": "SELL", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 690, "expiry": "20270121", "limit_price": 1.1, "group": "g"}],
            "rules": [], "cancel_rule_ids": [], "next_review": "",
            "forecast": {"underlying": "XSP", "horizon_days": 3, "direction": "range", "range_low": 685.0, "range_high": 760.0,
                         "expected_pnl": 40.0, "confidence": 0.7, "invalidation": "close under 690", **fc}}
    return Plan.model_validate(base)


class ReviewBroker(FakeBroker):
    """SPY history for the proxy path: flat 727 then up; XSP level 727 → scaled 1:1."""
    def history(self, sym, days=260):
        base = datetime.combine(date.today(), datetime.min.time()) - timedelta(days=20)        # 20 days back, 20 ahead
        return [((base + timedelta(days=i)).strftime("%Y%m%d"), 727.0 + (i - 20) * 1.5 if i >= 20 else 727.0) for i in range(41)]
    def index_level(self, sym="VIX", exchange="CBOE"): return 17.0 if sym == "VIX" else 727.0


def test_decide_stores_forecast_then_scores_it_and_the_next_briefing_demands_a_lesson(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = ReviewBroker()
    s = sess_mod.ScottishSession(cfg, b)
    seen = {}
    def fake_brain(c, brief, tools, **kw):
        seen["kw"] = kw
        return BrainResult(plan=_plan_with_forecast())
    monkeypatch.setattr(sess_mod, "run_brain", fake_brain)
    did = s.decide("scheduled")
    assert seen["kw"] == {}                                             # nothing due yet → old call shape
    with sdb.scot_session() as db:
        d = db.get(sdb.Decision, did)
        assert d.status == "executed" and d.horizon_end == rv.horizon_end(d.ts, 3)
        fc = __import__("json").loads(d.forecast_json)
        assert fc["underlying"] == "XSP" and fc["level_at"] == 727.0 and fc["confidence"] == 0.7
        assert d.spy_at == pytest.approx(b.history("SPY")[-1][1])
        assert db.query(sdb.Review).count() == 0
    # not due yet: nothing scored
    assert s.score_due(today=date.fromisoformat(d.horizon_end)) == []
    # the day after the horizon: scored from the proxy closes; both legs filled at the limits, still open → marks
    b._holdings = [Holding("XSP", -1, "OPT", "P", 690.0, "20270121", mark=0.9, avg_cost=1.1),
                   Holding("XSP", 1, "OPT", "P", 680.0, "20270121", mark=1.0, avg_cost=1.1)]
    assert s.score_due(today=date.fromisoformat(d.horizon_end) + timedelta(days=1)) == [did]
    with sdb.scot_session() as db:
        r = db.query(sdb.Review).one()
        assert r.decision_id == did and r.source == "proxy" and r.underlying == "XSP" and r.lesson == ""
        assert r.range_held and r.thesis_right and r.grade in ("A", "B")
        # open marks: short 1.1 → 0.9 = +20, long 1.1 → 1.0 = −10; commissions 2 × 1.0 from the fake broker
        assert r.pnl_open == pytest.approx(20 - 10) and r.pnl_realized == pytest.approx(-2.0) and r.pnl_total == pytest.approx(8.0)
        assert any(j.kind == "review" for j in db.query(sdb.Journal).all())
    # idempotent
    assert s.score_due(today=date.fromisoformat(d.horizon_end) + timedelta(days=2)) == []
    # the next briefing lists it under reviews.due and the brain is told it must write the lesson
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["_must_review"] == [did] and brief["reviews"]["due"][0]["decision_id"] == did
    assert brief["reviews"]["due"][0]["thesis_then"].startswith("sell the 690/680") and brief["reviews"]["calibration"]["n"] == 1
    assert "account_curve" in brief and brief["principles"] == [] and f"decision(s) [{did}]" in text
    # the trader answers with a lesson and a principle; both land in the ledger
    def brain2(c, brief, tools, **kw):
        seen["kw2"] = kw
        return BrainResult(no_action_reason="watching", tactics_priced=["index_premium"],
                           lessons=[{"decision_id": did, "lesson": "the band held; I under-sized"}], principles_add=["size the first spread at half the rail"])
    monkeypatch.setattr(sess_mod, "run_brain", brain2)
    did2 = s.decide("scheduled")
    assert seen["kw2"] == {"must_review": [did]}
    with sdb.scot_session() as db:
        r = db.query(sdb.Review).one()
        assert r.lesson == "the band held; I under-sized" and r.lesson_decision_id == did2
        ps = sdb.active_principles(db)
        assert len(ps) == 1 and ps[0].text.startswith("size the first") and ps[0].decision_id == did2
        kinds = {j.kind for j in db.query(sdb.Journal).all()}
        assert {"lesson", "principle"} <= kinds
    # retire it; the list is bounded
    def brain3(c, brief, tools, **kw):
        return BrainResult(no_action_reason="x", tactics_priced=[], principles_drop=[ps[0].id],
                           principles_add=[f"p{i}" for i in range(sdb.MAX_PRINCIPLES + 2)])
    monkeypatch.setattr(sess_mod, "run_brain", brain3)
    s.decide("scheduled")
    with sdb.scot_session() as db:
        active = sdb.active_principles(db)
        assert len(active) == sdb.MAX_PRINCIPLES and all(p.text.startswith("p") for p in active)
        assert db.get(sdb.Principle, ps[0].id).active is False
    text, _, brief = s.build_briefing("scheduled")
    assert brief["_must_review"] == [] and len(brief["principles"]) == sdb.MAX_PRINCIPLES and brief["reviews"]["recent_lessons"][0]["lesson"]


# ── heartbeat ─────────────────────────────────────────────────────────────────────────────────────
def test_heartbeat_alerts_once_after_the_grace_repeats_hourly_and_announces_recovery():
    t0 = datetime(2026, 12, 20, 6, 0)
    st, a = hb.tick({}, True, t0)
    assert a is None and st[hb.KEY_LAST] == t0.isoformat(timespec="seconds") and st[hb.KEY_DOWN_SINCE] == ""
    st, a = hb.tick(st, False, t0 + timedelta(minutes=1))
    assert a is None and st[hb.KEY_DOWN_SINCE] == (t0 + timedelta(minutes=1)).isoformat(timespec="seconds")
    st, a = hb.tick(st, False, t0 + timedelta(minutes=9))
    assert a is None                                                      # inside the 10-minute grace
    st, a = hb.tick(st, False, t0 + timedelta(minutes=12), context="1 open position(s)")
    assert a is not None and a[1] == "urgent" and "11 min" in a[0] and "1 open position(s)" in a[0]
    st, a = hb.tick(st, False, t0 + timedelta(minutes=40))
    assert a is None                                                      # repeat only hourly
    st, a = hb.tick(st, False, t0 + timedelta(minutes=75))
    assert a is not None and "74 min" in a[0]
    st, a = hb.tick(st, True, t0 + timedelta(minutes=80))
    assert a == ("gateway back after 79 min down", "default") and st[hb.KEY_DOWN_SINCE] == "" and st[hb.KEY_LAST_ALERT] == ""
    # a blip shorter than the grace recovers silently
    st, _ = hb.tick(st, False, t0 + timedelta(minutes=90))
    st, a = hb.tick(st, True, t0 + timedelta(minutes=92))
    assert a is None
    s = hb.status(st, t0 + timedelta(minutes=93))
    assert s["alive"] and s["gateway_connected"] and s["heartbeat_age_min"] == 1
    s = hb.status({hb.KEY_LAST: (t0 - timedelta(minutes=30)).isoformat(), hb.KEY_DOWN_SINCE: ""}, t0)
    assert not s["alive"] and not s["gateway_connected"] and s["heartbeat_age_min"] == 30
    assert hb.status({}, t0)["alive"] is False


def test_config_has_heartbeat_and_review_settings():
    c = ScottishConfig()
    assert c.heartbeat_alert_after_min == 10 and c.heartbeat_repeat_min == 60 and c.review_time_et == "16:35"


# ── page ──────────────────────────────────────────────────────────────────────────────────────────
def test_page_shows_heartbeat_reviews_and_principles(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.web.app import create_app
    app = create_app()
    sdb.reset_engine_for_tests(str(tmp_path / "p.db"))
    monkeypatch.setattr("src.web.routes.scottish.get_scottish_config", lambda: ScottishConfig(account="U_X", enabled=True, db_path=str(tmp_path / "p.db")))
    with sdb.scot_session() as s:
        s.add(sdb.Snapshot(nlv=10_000.0, spy=600.0))
        s.add(sdb.Decision(id=4, status="executed", tactic="index_premium", thesis="sold the 690/680", horizon_end="2026-12-23"))
        s.add(sdb.Review(decision_id=4, tactic="index_premium", underlying="XSP", direction="range", range_low=685, range_high=760, range_held=True,
                         thesis_right=True, confidence=0.7, brier=0.09, expected_pnl=40, pnl_total=46, pnl_realized=46, grade="A", horizon_end="2026-12-23",
                         move_pct=0.01, path_low_pct=-0.004, path_high_pct=0.01, lesson="the band held; under-sized"))
        s.add(sdb.Principle(text="size the first spread at half the rail"))
        sdb.set_state(s, hb.KEY_LAST, datetime.utcnow().isoformat())                                    # process alive …
        sdb.set_state(s, hb.KEY_DOWN_SINCE, (datetime.utcnow() - timedelta(minutes=25)).isoformat())     # … gateway gone 25 min
    client = TestClient(app)
    r = client.get("/scottish")
    assert r.status_code == 200
    body = r.text
    assert "GATEWAY DOWN" in body and "the band held; under-sized" in body and "size the first spread" in body and "thesis right 100.0%" in body
    st = client.get("/scottish/api/status").json()
    assert st["heartbeat"]["gateway_connected"] is False and st["heartbeat"]["alive"] is True and st["heartbeat"]["down_min"] >= 25
    with sdb.scot_session() as s:
        sdb.set_state(s, hb.KEY_DOWN_SINCE, "")
    assert "gateway connected" in client.get("/scottish").text
    with sdb.scot_session() as s:
        sdb.set_state(s, hb.KEY_LAST, (datetime.utcnow() - timedelta(minutes=30)).isoformat())
    assert "PROCESS SILENT" in client.get("/scottish").text
