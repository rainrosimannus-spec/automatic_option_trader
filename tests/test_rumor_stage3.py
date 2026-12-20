"""Stage 3 for Rumor (2026-12-20): the risk budget per bet is earned block by block from reviewed bets; inert at zero."""
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from src.rumor import db as rdb
from src.rumor import earned
from src.rumor.config import RumorConfig
from test_rumor import _engine, fresh_db  # noqa: F401


def R(i, pnl, hit):
    return NS(id=i, pnl=pnl, direction_hit=hit)


def test_earned_risk_inert_then_steps_within_bounds():
    e = earned.earned_risk([], 0.01)
    assert e["mult"] == 1.0 and e["risk_pct"] == 0.01 and e["blocks"] == 0 and "30 more" in e["next_step_needs"]
    rows = [R(i, 10.0, True) for i in range(29)]
    assert earned.earned_risk(rows, 0.01)["mult"] == 1.0
    rows.append(R(29, 10.0, True))
    e = earned.earned_risk(rows, 0.01)
    assert e["mult"] == 1.25 and e["risk_pct"] == 0.0125 and e["steps"] == 1
    # paid but hit rate 40% < 45% → 0
    rows += [R(30 + i, 30.0 if i % 5 < 2 else -5.0, i % 5 < 2) for i in range(30)]
    assert earned.earned_risk(rows, 0.01)["steps"] == 1
    rows += [R(60 + i, -1.0, False) for i in range(30)]
    assert earned.earned_risk(rows, 0.01)["mult"] == 1.0
    assert earned.earned_risk([R(i, 1.0, True) for i in range(30 * 6)], 0.01)["mult"] == 2.0
    assert earned.earned_risk([R(i, -1.0, False) for i in range(30 * 6)], 0.01)["mult"] == 0.5
    assert earned.earned_risk(list(reversed(rows)), 0.01) == earned.earned_risk(rows, 0.01)


def test_sizing_uses_the_earned_budget(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda sym, bench="SPY", **kw: {"sigma": 0.02, "beta": 1.0, "ret20": 0.0, "n": 60, "source": "test"})
    cfg = RumorConfig(dry_run=True, paper_capital=10000.0, credibility_sizing=False, rails={"max_concurrent": 3, "min_market_cap": 1e9, "hedge_multiday": False})
    assert cfg.earned_rails
    eng = _engine(cfg, intraday_all=False)
    sig = rdb.Signal(seen_at=datetime(2026, 12, 10, 22), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="LMT", klass="gov_contract",
                     direction=1, confidence=0.8, in_universe=True, dedupe_key="LMT")
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)
    with rdb.rum_session() as s:
        st = eng.strategies(s)[sig.klass]
        base_notional, base_why, _ = eng.bet_notional(s, sig, st, 10000.0, 3)
        assert "earned risk" not in base_why
        for i in range(30):
            s.add(rdb.Review(bet_id=i + 1, grade="A", direction_hit=True, pnl=5.0, confidence=0.7, klass="gov_contract", expected_bp=50.0, realised_bp=60.0, brier=0.1))
    with rdb.rum_session() as s:
        up_notional, up_why, _ = eng.bet_notional(s, sig, st, 10000.0, 3)
        assert up_notional == pytest.approx(base_notional * 1.25, rel=0.02) and "[earned risk ×1.25: +1 step(s)]" in up_why
    cfg2 = cfg.model_copy(update={"earned_rails": False})
    eng2 = _engine(cfg2, intraday_all=False)
    eng2.quotes.set("LMT", 99.9, 100.1, 100.0)
    with rdb.rum_session() as s:
        off_notional, _, _ = eng2.bet_notional(s, sig, st, 10000.0, 3)
        assert off_notional == pytest.approx(base_notional)


def test_page_shows_the_earned_budget(fresh_db):
    from fastapi.testclient import TestClient
    from src.web.app import create_app
    body = TestClient(create_app()).get("/rumor").text
    assert "Earned risk budget" in body and "× <span" in body and "30 more reviewed bet(s)" in body
