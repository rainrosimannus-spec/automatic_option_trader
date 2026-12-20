"""2026-12-20 (Rain: "apply all the same to the Rumor"): bet reviews (expected edge + confidence vs outcome, grade A–D, Brier),
calibration per class, credibility-scaled sizing per class, the heartbeat on the execution link when live, the weekly digest,
and the page sections."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.rumor import db as rdb
from src.rumor import heartbeat as hb
from src.rumor import review as rv
from src.rumor.config import RumorConfig
from test_rumor import FakeQuotes, _engine, _no_network_risk, fresh_db  # noqa: F401


def B(i, pnl, fees=2.0, qty=100, entry=100.0, side="LONG", klass="gov_contract", expected=120.0, conf=0.8, exit_reason="target_trail",
      status="closed", strategy="with"):
    t0 = datetime(2026, 12, 18, 15, 0)
    return NS(id=i, status=status, strategy=strategy, quantity=qty, entry_price=entry, pnl=pnl, fees=fees, klass=klass, side=side, symbol="LMT",
              expected_bp=expected, confidence=conf, exit_reason=exit_reason, entry_time=t0, exit_time=t0 + timedelta(minutes=90))


def test_score_bet_grades():
    # right and paid: gross +$80 on $10,000 = +80 bp ≥ half of 120 expected → A
    r = rv.score_bet(B(1, pnl=78.0), stop_pct=0.05)
    assert r["grade"] == "A" and r["realised_bp"] == 80.0 and r["direction_hit"] and r["brier"] == pytest.approx(0.04) and r["hold_min"] == 90.0
    # right but under-paid: +$20 gross = 20 bp < 60 → B
    assert rv.score_bet(B(2, pnl=18.0), 0.05)["grade"] == "B"
    # wrong but defended: −$100 gross = −100 bp, stop budget 500 bp → inside half → C
    assert rv.score_bet(B(3, pnl=-102.0), 0.05)["grade"] == "C"
    # wrong and paid: −$300 gross = −300 bp > 250 → D
    r = rv.score_bet(B(4, pnl=-302.0, exit_reason="disaster"), 0.05)
    assert r["grade"] == "D" and r["brier"] == pytest.approx(0.64)
    # hedge legs and open bets are not reviewed
    assert rv.score_bet(B(5, pnl=1.0, strategy="hedge"), 0.05) is None and rv.score_bet(B(6, pnl=1.0, status="open"), 0.05) is None


def test_calibration_class_factor_and_digest():
    R = lambda i, g, hit, conf=0.8, klass="gov_contract", pnl=10.0, rbp=50.0: NS(id=i, grade=g, direction_hit=hit, confidence=conf, klass=klass,
                                                                                 brier=(conf - (1 if hit else 0)) ** 2, pnl=pnl, realised_bp=rbp, expected_bp=120.0)
    rows = [R(1, "A", True), R(2, "A", True), R(3, "D", False, pnl=-80, rbp=-300), R(4, "B", True, klass="earnings_beat"), R(5, "C", False, klass="earnings_beat", pnl=-5, rbp=-20)]
    cal = rv.calibration(rows)
    assert cal["n"] == 5 and cal["hit_pct"] == 60.0 and cal["avg_confidence_pct"] == 80.0 and cal["overconfidence_pp"] == 20.0
    assert cal["by_class"]["gov_contract"]["grades"] == {"A": 2, "D": 1} and cal["by_class"]["earnings_beat"]["n"] == 2
    assert rv.calibration([]) == {"n": 0}
    assert rv.class_factor([])["factor"] == 0.75 and rv.class_factor(rows[:2])["factor"] == 0.75
    # gov_contract: 2 A, 1 D → 0.75 + 0.10 − 0.10 = 0.75; hit 67% vs stated 80% → 13 pp, no cut
    assert rv.class_factor(rows[:3])["factor"] == 0.75
    assert rv.class_factor([R(i, "A", True) for i in range(5)])["factor"] == 1.0
    f = rv.class_factor([R(1, "D", False), R(2, "D", False), R(3, "D", False)])
    assert f["factor"] == 0.5 and "overconfident by 80 pp" in f["why"]
    fx = rv.factors(rows, ["takeover"])
    assert set(fx) == {"gov_contract", "earnings_beat", "takeover"} and fx["takeover"]["n"] == 0
    d = rv.digest(cal, fx)
    assert d.startswith("5 bets: hit 60% vs stated 80%") and "gov_contract: 3 bets" in d and "size ×0.75" in d
    assert rv.digest({"n": 0}, {}) == "no closed bets reviewed yet"
    t0 = datetime(2026, 12, 9)
    c = rv.account_curve([NS(ts=t0, nlv=10_000.0), NS(ts=t0 + timedelta(days=10), nlv=9_500.0), NS(ts=t0 + timedelta(days=20), nlv=10_200.0)])
    assert c["total_pct"] == 2.0 and c["max_drawdown_pct"] == -5.0 and c["annualised_pct"] is not None


def test_heartbeat_module_is_the_scottish_state_machine():
    t0 = datetime(2026, 12, 20, 6, 0)
    st, a = hb.tick({}, True, t0)
    assert a is None and st[hb.KEY_DOWN_SINCE] == ""
    st, a = hb.tick(st, False, t0 + timedelta(minutes=1))
    st, a = hb.tick(st, False, t0 + timedelta(minutes=12), context="2 open bet(s)")
    assert a is not None and a[1] == "urgent" and "2 open bet(s)" in a[0]
    st, a = hb.tick(st, True, t0 + timedelta(minutes=30))
    assert a == ("gateway back after 29 min down", "default")
    assert hb.status(st, t0 + timedelta(minutes=31))["alive"]


def test_entry_records_expectation_exit_writes_a_review_and_sizing_uses_the_class_factor(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda sym, bench="SPY", **kw: {"sigma": 0.02, "beta": 1.5, "ret20": 0.0, "n": 60, "source": "test"})
    eng = _engine(RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 3, "min_market_cap": 1e9, "hedge_multiday": False}), intraday_all=False)
    with rdb.rum_session() as s:
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 0), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="LMT", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="a"))
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 11, 9, 32)))
    assert eng.manage()["entries"] == 1
    with rdb.rum_session() as s:
        b = eng.open_bets(s)[0]
        # the pure risk size is 16 shares (test_rumor_sizing); an unproven class gets 75% → 12
        assert b.quantity == 12 and "× credibility 0.75 (unproven" in b.note
        assert b.expected_bp > 0 and b.confidence == 0.8
        bid = b.id
    # close it at a profit: the review lands with the grade and the journal line
    eng.quotes.set("LMT", 101.0, 101.2, 101.1)
    with rdb.rum_session() as s:
        b = s.get(rdb.Bet, bid)
        eng._exit(s, b, eng.quotes.quote("LMT"), "manual")
    with rdb.rum_session() as s:
        r = s.query(rdb.Review).one()
        assert r.bet_id == bid and r.klass == "gov_contract" and r.direction_hit and r.grade in ("A", "B") and r.confidence == 0.8
        assert any(j.kind == "review" for j in s.query(rdb.Journal).all())
        # idempotent: backfill adds nothing for a reviewed bet
        assert eng.backfill_reviews(s) == 0
        # a closed bet without a review (older rows) is backfilled once
        s.add(rdb.Bet(symbol="NVO", side="LONG", klass="fda_approval", quantity=5, entry_time=datetime(2026, 12, 9, 15, 0), entry_price=100.0,
                      exit_time=datetime(2026, 12, 9, 16, 0), exit_price=99.0, exit_reason="eod", fees=2.0, pnl=-7.0, status="closed", strategy="intraday"))
        s.flush()
        assert eng.backfill_reviews(s) == 1 and eng.backfill_reviews(s) == 0
        assert s.query(rdb.Review).filter(rdb.Review.klass == "fda_approval").one().grade == "C"
    # five A reviews on the class → factor 1.0 → the next bet sizes at the full budget
    with rdb.rum_session() as s:
        for i in range(5):
            s.add(rdb.Review(bet_id=900 + i, klass="gov_contract", grade="A", direction_hit=True, confidence=0.7, expected_bp=100, realised_bp=80, pnl=10))
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 5), published_at=datetime(2026, 12, 10, 21, 35), source="dod", symbol="NOC", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="b"))
    eng.quotes.set("NOC", 99.9, 100.1, 100.0)
    assert eng.manage()["entries"] == 1
    with rdb.rum_session() as s:
        noc = [b for b in eng.open_bets(s) if b.symbol == "NOC"][0]
        assert "× credibility 1.00" in noc.note and noc.quantity > 12


def test_config_main_wiring_and_page(fresh_db):
    c = RumorConfig()
    assert c.heartbeat_alert_after_min == 10 and c.heartbeat_repeat_min == 60 and c.credibility_sizing is True and c.weekly_digest_day == "sun"
    src = open("src/rumor/main.py").read()
    for needle in ('id="heartbeat"', 'id="weekly"', "backfill_reviews", "exec_expected = broker is not None and not cfg.dry_run"):
        assert needle in src, needle
    wd = open("deploy/watchdog-trader.sh").read()
    assert wd.count("watchdog relaunched it") >= 2 and 'Title: Rumor' in wd
    from fastapi.testclient import TestClient
    from src.web.app import create_app
    client = TestClient(create_app())
    with rdb.rum_session() as s:
        s.add(rdb.Review(bet_id=7, klass="gov_contract", side="LONG", symbol="LMT", grade="A", direction_hit=True, confidence=0.8, expected_bp=120, realised_bp=80, pnl=78.0, exit_reason="target_trail"))
        rdb.set_state(s, hb.KEY_LAST, datetime.utcnow().isoformat())
        rdb.set_state(s, hb.KEY_DOWN_SINCE, (datetime.utcnow() - timedelta(minutes=25)).isoformat())
        rdb.set_state(s, "exec_watched", "1")
        rdb.set_state(s, "quotes_link", "fmp")
    body = client.get("/rumor").text
    assert "process alive" in body and "EXECUTION LINK DOWN" in body and "FMP fallback" in body
    assert "#7 LONG LMT" in body and "gov_contract ×0.75" in body and "hit 100.0% vs stated 80.0%" in body
    with rdb.rum_session() as s:
        rdb.set_state(s, "exec_watched", "0"); rdb.set_state(s, hb.KEY_LAST, (datetime.utcnow() - timedelta(minutes=30)).isoformat())
    body = client.get("/rumor").text
    assert "PROCESS SILENT" in body and "EXECUTION LINK" not in body
