"""Evidence stacking and refit hygiene (BH false-discovery control + walk-forward holdout), 2026-12-12."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from src.rumor import db as rdb
from src.rumor.classify import CLASSES
from src.rumor.evidence import Stack, Vote, class_weight, stack, to_item, votes_from_signals
from src.rumor.impact import PRIORS, bh_pass, holdout_agrees, p_two_sided, refit_strategies
from src.rumor.strategies import SEED
from src.rumor.trader import MAX_AGE_MIN
from test_rumor import _engine, _no_network_risk, fresh_db  # noqa: F401


def test_stack_rules():
    assert stack("X", [Vote("takeover_rumor", 1, 0.6)]) is None                                            # one class is not a stack
    st = stack("X", [Vote("takeover_rumor", 1, 0.6), Vote("flow_calls", 1, 0.7)])
    assert st and st.direction == 1 and st.classes == ("flow_calls", "takeover_rumor") and st.score == pytest.approx(1.3) and st.confidence == 0.61
    assert stack("X", [Vote("takeover_rumor", 1, 0.6), Vote("flow_calls", 1, 0.5)]) is None                  # 1.1 < 1.2
    assert stack("X", [Vote("takeover_rumor", 1, 0.6), Vote("flow_calls", 1, 0.7), Vote("offering", -1, 0.6)]) is None   # contradicted
    amp = stack("X", [Vote("takeover_rumor", 1, 0.6), Vote("flow_calls", 1, 0.5), Vote("halt_reopen", 0, 0.9)])
    assert amp and amp.score == pytest.approx(1.375) and amp.amplifiers == ("halt_reopen",)                   # 1.1 × 1.25
    three = stack("X", [Vote("takeover_rumor", 1, 0.6), Vote("flow_calls", 1, 0.7), Vote("insider_cluster", 1, 0.8), Vote("flow_calls", 1, 0.9)])
    assert three.classes == ("flow_calls", "insider_cluster", "takeover_rumor") and three.score == pytest.approx(2.3) and three.confidence > 0.7
    live = {"flow_calls": {"n": 40, "t": 3.0}, "takeover_rumor": {"n": 40, "t": -3.0}}
    assert class_weight("flow_calls", 1, live["flow_calls"]) == 2.0 and class_weight("takeover_rumor", 1, live["takeover_rumor"]) == 0.5
    assert class_weight("x", 1, {"n": 5, "t": 4.0}) == 1.0
    weighted = stack("X", [Vote("takeover_rumor", 1, 0.6), Vote("flow_calls", 1, 0.7)], live)
    assert weighted.score == pytest.approx(0.6 * 0.5 + 0.7 * 2.0)
    it = to_item(three)
    assert it.source == "evidence" and it.extra["verdict"].klass == "stacked" and it.extra["verdict"].direction == 1 and "3 classes agree" in it.extra["verdict"].reason
    assert "stacked" in CLASSES and "stacked" in PRIORS and "stacked" in MAX_AGE_MIN and SEED["stacked"].active


def test_engine_emits_stacked_signal_once(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    from src.rumor.footprints import _item
    from src.rumor.classify import Verdict
    from src.rumor.sources import Item
    monkeypatch.setattr(tr, "quote_facts", lambda sym: {"price": 50.0, "market_cap": 5e9, "avg_volume": 3e6, "exchange": "NYSE"})
    eng = _engine(intraday_all=False)
    eng.poll([_item("flow", "ACME", "calls", Verdict("flow_calls", 1, 0.7, True, "footprint", "x"), published=datetime.utcnow())])
    with rdb.rum_session() as s:
        from sqlalchemy import select
        assert [x.klass for x in s.scalars(select(rdb.Signal)).all()] == ["flow_calls"]                        # one class: nothing stacked
    r = eng.poll([Item("fmp_news", "ACME", "Acme agrees to acquire Beta for $45 per share in cash", published_at=datetime.utcnow())])
    assert r["stacked"] == 1
    with rdb.rum_session() as s:
        from sqlalchemy import select
        sigs = {x.klass: x for x in s.scalars(select(rdb.Signal)).all()}
        assert sigs["stacked"].direction == 1 and sigs["stacked"].source == "evidence" and sigs["stacked"].in_universe and sigs["stacked"].classifier == "footprint"
        assert "flow_calls + takeover" in sigs["stacked"].title
    r = eng.poll([Item("fmp_pr", "ACME", "Acme agrees to acquire Beta for $45 per share in cash (NYSE: ACME) update", published_at=datetime.utcnow())])
    assert r["stacked"] == 0                                                                                 # same class set: no second stack
    with rdb.rum_session() as s:
        from datetime import time as dtime
        from src.rumor.strategies import trade_day
        t_open = tr.ET.localize(datetime.combine(trade_day(datetime.utcnow()), dtime(9, 35)))                  # the signal's trade day, whatever the wall clock
        assert [c.klass for c, _st in eng.candidates(s, t_open)].count("stacked") == 1    # the seed strategy trades it


def test_bh_and_holdout():
    assert p_two_sided(1.96) == pytest.approx(0.05, abs=0.001)
    # three classes: one strong, two marginal at t ≈ 2.6 (p ≈ 0.0093) → with m = 3 and q = 0.10 the thresholds are 0.033 / 0.067 / 0.10: all pass;
    # a crowd of weak classes cannot drag each other through: twelve at p 0.12 fail (0.12 > 13/13 × 0.10), the strong one survives
    assert bh_pass({"a": 1e-6, "b": 0.0093, "c": 0.0093}, 0.10) == {"a", "b", "c"}
    many = {f"k{i}": 0.12 for i in range(12)}; many["a"] = 1e-6
    assert bh_pass(many, 0.10) == {"a"}
    assert bh_pass({}, 0.1) == set()
    ok, hm, hn = holdout_agrees([100.0] * 30 + [120.0] * 10, 105.0)
    assert ok and hm == pytest.approx(116.67, abs=0.01) and hn == 12                                 # 30% of 40 = 12: ten 120s + two 100s
    flip, hm, _ = holdout_agrees([100.0] * 30 + [-50.0] * 12, 57.0)
    assert not flip and hm < 0
    assert holdout_agrees([1.0] * 8, 1.0)[0] is False                                                       # too few for a holdout


def test_refit_withholds_promotion_when_holdout_flips(fresh_db):
    base = datetime(2026, 10, 1)
    with rdb.rum_session() as s:
        for i in range(40):                                            # a consistent class: promoted
            s.add(rdb.Signal(seen_at=base + timedelta(hours=i), source="t", symbol="A", title=str(i), dedupe_key=f"a{i}", klass="odds_jump", direction=1, confidence=0.8,
                             in_universe=True, xs_d5=150.0 + (i % 5) * 10))
        for i in range(40):                                            # same full-sample t, but the last 30 % reversed: withheld
            s.add(rdb.Signal(seen_at=base + timedelta(hours=i), source="t", symbol="B", title=str(i), dedupe_key=f"b{i}", klass="cyber_incident", direction=-1, confidence=0.8,
                             in_universe=True, xs_d5=(300.0 if i < 28 else -200.0) + (i % 5) * 10))
        table = refit_strategies(s)
        rows = {r.klass: r for r in s.query(rdb.StrategyRow).all()}
    assert table["odds_jump"].mode == "with" and "BH q=0.10 passed" in table["odds_jump"].note
    assert "cyber_incident" not in table and rows["cyber_incident"].mode == "off" and rows["cyber_incident"].live_n == 40 and rows["cyber_incident"].live_t > 2.5
