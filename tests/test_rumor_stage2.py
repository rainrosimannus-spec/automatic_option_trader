"""Stage 2 for Rumor (2026-12-20, Rain: "for both"): the book-risk sense with a net-β rail, and edge-to-noise on every bet."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from src.rumor import bookrisk as br
from src.rumor import db as rdb
from src.rumor import review as rv
from src.rumor.config import RumorConfig
from test_rumor import FakeQuotes, _engine, _no_network_risk, fresh_db  # noqa: F401


def test_noise_exposure_and_breach():
    assert br.noise_bp(0.02, 1) == 200.0 and br.noise_bp(0.02, 4) == 400.0 and br.noise_bp(0.0, 5) == 0.0
    bets = [NS(id=1, symbol="A", side="LONG", quantity=10, last_mark=100.0, entry_price=99.0, strategy="with"),
            NS(id=2, symbol="B", side="SHORT", quantity=5, last_mark=0.0, entry_price=200.0, strategy="with"),
            NS(id=3, symbol="SPY", side="SHORT", quantity=1, last_mark=700.0, entry_price=700.0, strategy="hedge")]
    beta = {"A": 1.5, "B": 0.5, "SPY": 1.0}.get
    e = br.exposure(bets, 10_000.0, beta)
    assert e["gross_pct"] == 27.0 and e["long_pct"] == 10.0 and e["short_pct"] == 17.0
    assert e["net_beta"] == pytest.approx(1500 - 500 - 700) and e["net_beta_pct"] == 3.0 and len(e["rows"]) == 3
    assert br.exposure([], 0.0, beta)["gross_pct"] is None
    breach, after = br.would_breach(300.0, 10_000.0, 5_000.0, 1.5, "LONG", 0.75)
    assert breach and after == 78.0
    assert br.would_breach(300.0, 10_000.0, 2_000.0, 1.0, "LONG", 0.75) == (False, 23.0)
    assert br.would_breach(300.0, 10_000.0, 9_000.0, 1.0, "SHORT", 0.75) == (True, -87.0)
    assert br.would_breach(300.0, 10_000.0, 9_000.0, 1.0, "LONG", 0.0)[0] is False                 # rail off


def test_review_carries_edge_to_noise_and_digest_buckets():
    b = NS(id=1, status="closed", strategy="with", quantity=100, entry_price=100.0, pnl=78.0, fees=2.0, klass="gov_contract", side="LONG", symbol="LMT",
           expected_bp=120.0, confidence=0.8, exit_reason="target_trail", entry_time=datetime(2026, 12, 18, 15), exit_time=datetime(2026, 12, 18, 16), noise_bp=240.0)
    r = rv.score_bet(b, 0.05)
    assert r["noise_bp"] == 240.0 and r["edge_to_noise"] == 0.5
    R = lambda i, hit, en, pnl: NS(id=i, grade="A" if hit else "D", direction_hit=hit, confidence=0.7, klass="k", brier=0.1, pnl=pnl, realised_bp=50.0, expected_bp=100.0, edge_to_noise=en)
    cal = rv.calibration([R(1, True, 0.3, 10), R(2, False, 0.4, -20), R(3, True, 1.2, 30), R(4, True, 0.0, 5)])
    assert set(cal["by_edge_to_noise"]) == {"<0.5", ">=1"} and cal["by_edge_to_noise"]["<0.5"]["n"] == 2 and cal["by_edge_to_noise"][">=1"]["hit_pct"] == 100.0
    assert "edge/noise <0.5: 2 bets hit 50%" in rv.digest(cal, {})


def test_entry_gate_on_book_net_beta_and_noise_stored(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda sym, bench="SPY", **kw: {"sigma": 0.02, "beta": 3.0, "ret20": 0.0, "n": 60, "source": "test"})
    cfg = RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 3, "min_market_cap": 1e9, "hedge_multiday": False, "max_net_beta_exposure_pct": 0.40},
                      credibility_sizing=False)
    eng = _engine(cfg, intraday_all=False)
    with rdb.rum_session() as s:
        for i, sym in enumerate(("LMT", "NOC")):
            s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, i), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol=sym, klass="gov_contract",
                             direction=1, confidence=0.8, in_universe=True, dedupe_key=sym))
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)
    eng.quotes.set("NOC", 99.9, 100.1, 100.0)
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 11, 9, 32)))
    out = eng.manage()
    # sized notional $1,677 × β 3 = $5,031 = 50% net β > the 40% rail → both signals skipped, nothing opened
    assert out["entries"] == 0
    with rdb.rum_session() as s:
        sigs = {x.symbol: x for x in s.query(rdb.Signal).all()}
        assert "book net β exposure would be +50%" in sigs["LMT"].note and any(j.kind == "gate" for j in s.query(rdb.Journal).all())
    # with β 1.0 the first bet fits (17%), the second too (33%), the third would reach 49% → gated although a slot is free
    monkeypatch.setattr(tr, "vol_beta", lambda sym, bench="SPY", **kw: {"sigma": 0.02, "beta": 1.0, "ret20": 0.0, "n": 60, "source": "test"})
    with rdb.rum_session() as s:
        for x in s.query(rdb.Signal).all():
            x.note = ""
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 3), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="GD", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="GD"))
    eng.quotes.set("GD", 99.9, 100.1, 100.0)
    out = eng.manage()
    with rdb.rum_session() as s:
        bets = eng.open_bets(s)
        assert out["entries"] == 2 and len(bets) == 2 and all(b.noise_bp == pytest.approx(br.noise_bp(0.02, 5)) for b in bets)
        book = __import__("json").loads(rdb.get_state(s, "book_exposure"))
        assert book["gross_pct"] == pytest.approx(32.0, abs=0.7) and book["net_beta_pct"] == pytest.approx(32.0, abs=0.7)
        gated = [x for x in s.query(rdb.Signal).all() if "book net β exposure would be" in (x.note or "")]
        assert len(gated) == 1
    # closing one writes a review with edge/noise
    eng.quotes.set(bets[0].symbol, 101.0, 101.2, 101.1)
    with rdb.rum_session() as s:
        b = s.get(rdb.Bet, bets[0].id)
        eng._exit(s, b, eng.quotes.quote(b.symbol), "manual")
    with rdb.rum_session() as s:
        r = s.query(rdb.Review).one()
        assert r.noise_bp == pytest.approx(br.noise_bp(0.02, 5)) and r.edge_to_noise > 0


def test_rail_default_page_tile_and_isolation(fresh_db):
    assert RumorConfig().rails.max_net_beta_exposure_pct == 0.75
    from fastapi.testclient import TestClient
    from src.web.app import create_app
    client = TestClient(create_app())
    with rdb.rum_session() as s:
        rdb.set_state(s, "book_exposure", rdb.dumps({"nlv": 10000, "gross_pct": 27.0, "long_pct": 10.0, "short_pct": 17.0, "net_beta_pct": 3.0, "gross": 2700, "net_beta": 300, "rows": []}))
    body = client.get("/rumor").text
    assert "book risk" in body and "β +3%" in body and "gross 27%" in body and "rail ±75%" in body
    import re
    banned = re.compile(r"^src\.(strategy|scheduler|broker\.(connection|orders|account|market_data)|core\.(database|models)|marswalk|portfolio|scottish)")
    import ast
    for mod in ("src/rumor/bookrisk.py", "src/rumor/review.py", "src/rumor/heartbeat.py"):
        tree = ast.parse(open(mod).read())
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            assert not any(banned.match(n) for n in names), (mod, names)
