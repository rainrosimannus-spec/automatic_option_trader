"""Sizing (risk budget to the effective stop, edge × drawdown scaling) and the beta hedge leg on multi-day holds (2026-12-12)."""
from __future__ import annotations

from datetime import datetime

import pytest

from src.rumor import db as rdb
from src.rumor.config import RumorConfig
from src.rumor.riskdata import risk_from_closes
from src.rumor.sizing import dd_throttle, equal_slot, size_notional
from test_rumor import FakeQuotes, _engine, _no_network_risk, fresh_db  # noqa: F401


def test_size_notional_budget_edge_and_throttle():
    base = size_notional(nlv=10_000, cash=10_000, sigma=0.02, hold_days=5, stop_pct=0.05, edge_bp=100, confidence=1.0,
                         risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100)
    # effective stop = max(5%, 2 × 2% × √5 = 8.9%) → $100 / 0.089 = $1,118
    assert base.eff_stop == pytest.approx(0.0894, abs=1e-3) and base.notional == pytest.approx(1118, abs=2) and base.edge_mult == 1.0
    low_vol = size_notional(nlv=10_000, cash=10_000, sigma=0.01, hold_days=5, stop_pct=0.05, edge_bp=100, confidence=1.0,
                            risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100)
    assert low_vol.eff_stop == 0.05 and low_vol.notional == pytest.approx(2000, abs=1)              # the strategy stop binds
    weak = size_notional(nlv=10_000, cash=10_000, sigma=0.01, hold_days=5, stop_pct=0.05, edge_bp=30, confidence=0.6,
                         risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100)
    assert weak.edge_mult == 0.5 and weak.notional == pytest.approx(1000, abs=1)                     # edge clamp floor
    strong = size_notional(nlv=10_000, cash=10_000, sigma=0.01, hold_days=5, stop_pct=0.05, edge_bp=400, confidence=0.9,
                           risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100)
    assert strong.edge_mult == 1.5 and strong.notional == pytest.approx(2500, abs=1)                 # 1.5× cap, under the 25% NLV cap
    capped = size_notional(nlv=10_000, cash=10_000, sigma=0.005, hold_days=1, stop_pct=0.01, edge_bp=400, confidence=1.0,
                           risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100)
    assert capped.notional == 2500                                                                   # 25% of NLV cap
    poor = size_notional(nlv=10_000, cash=900, sigma=0.01, hold_days=5, stop_pct=0.05, edge_bp=100, confidence=1.0,
                         risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100)
    assert poor.notional == 900                                                                      # never more than free cash
    dd = size_notional(nlv=9_000, cash=9_000, sigma=0.01, hold_days=5, stop_pct=0.05, edge_bp=100, confidence=1.0,
                       risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100, dd_pct=0.10)
    assert dd.throttle == 0.25 and dd.notional == pytest.approx(450, abs=1)
    assert dd_throttle(0.06, 0.05, 0.10) == 0.5 and dd_throttle(0.0, 0.05, 0.10) == 1.0
    assert equal_slot(10_000, 4) == 2500 and equal_slot(10_000, 0) == 0


def test_risk_from_closes_sigma_beta_fallback():
    import math
    rs = [0.01 * math.sin(i / 3.0) for i in range(80)]                     # a varying market return series
    spy = [100.0]; sym = [50.0]
    for x in rs:
        spy.append(spy[-1] * math.exp(x)); sym.append(sym[-1] * math.exp(2 * x))   # the name moves 2× SPY every day → β 2
    r = risk_from_closes(sym, spy)
    assert r["beta"] == pytest.approx(2.0, abs=0.05) and 0.005 < r["sigma"] < 0.03 and r["source"] == "fmp"
    assert risk_from_closes([1, 2, 3], spy)["source"] == "fallback"


def test_multiday_entry_sizes_by_risk_and_opens_a_beta_hedge(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda sym, bench="SPY", **kw: {"sigma": 0.02, "beta": 1.5, "ret20": 0.0, "n": 60, "source": "test"})
    eng = _engine(RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 3, "min_market_cap": 1e9, "hedge_multiday": True}, credibility_sizing=False), intraday_all=False)   # pins the pure risk-sizing number; the credibility factor has its own test
    with rdb.rum_session() as s:                                                        # hedge leg ON here (default off since 2026-12-14: paper mirrors live)
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 0), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="LMT", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="a"))
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)
    eng.quotes.set("SPY", 700.0, 700.2, 700.1)
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 11, 9, 32)))
    out = eng.manage()
    assert out["entries"] == 1 and out["open"] == 1                                            # the hedge leg does not take a slot
    with rdb.rum_session() as s:
        bets = {b.strategy: b for b in eng.open_bets(s)}
        lmt, hedge = bets["with"], bets["hedge"]
        # risk 1% of 10k = $100 to stop max(5%, 2 × 2% × √5 = 8.9%) → $1,118 × edge min(1.5, 273×0.8/100) = 1.5 → $1,677 → 16 shares
        assert lmt.quantity == 16 and "size: risk 1.0% NLV" in lmt.note
        assert hedge.symbol == "SPY" and hedge.side == "SHORT" and hedge.hedge_of == lmt.id and hedge.hold_until == lmt.hold_until
        assert hedge.quantity == int(1.5 * 16 * lmt.entry_price // hedge.entry_price) == 3           # β 1.5 × $1,602 / $700
        assert len(eng.open_positions(s)) == 1 and len(eng.open_bets(s)) == 2
    assert eng.flatten_all("eod") == 0                                                              # multi-day + its hedge stay overnight
    # parent exits on hold_end → the hedge leg closes with it, at the SPY quote, reason hedge_hold_end
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 17, 15, 51)))
    eng.quotes.set("LMT", 104.9, 105.1, 105.0)
    eng.quotes.set("SPY", 707.0, 707.2, 707.1)
    out = eng.manage()
    assert out["exits"] == 1
    with rdb.rum_session() as s:
        closed = {b.strategy: b for b in s.query(rdb.Bet).filter(rdb.Bet.status == "closed").all()}
        assert closed["with"].exit_reason == "hold_end" and closed["with"].pnl > 0
        assert closed["hedge"].exit_reason == "hedge_hold_end" and closed["hedge"].pnl < 0            # SPY rose 1% against the short
        assert eng.open_bets(s) == []
        assert eng.cash(s) == pytest.approx(10000.0 + closed["with"].pnl + closed["hedge"].pnl, abs=0.05)


def test_drawdown_throttle_and_equal_mode(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    eng = _engine(RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 3, "min_market_cap": 1e9, "hedge_multiday": False}, credibility_sizing=False), intraday_all=False)
    with rdb.rum_session() as s:
        rdb.set_state(s, "peak_nlv", 11500.0)                                                       # 13% under the peak → ×0.25
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 0), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="LMT", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="a"))
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 11, 9, 32)))
    eng.manage()
    with rdb.rum_session() as s:
        b = eng.open_bets(s)[0]
        assert b.quantity == 3 and "dd 0.25" in b.note                                                # σ 2.5% → $894 × 1.5 × 0.25 = $335 → 3 shares
    eng2 = _engine(RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 2, "min_market_cap": 1e9, "sizing_mode": "equal", "hedge_multiday": False}), intraday_all=False)
    rdb.reset_engine_for_tests(str(__import__("pathlib").Path(rdb._engine.url.database).with_name("rumor3.db")))
    with rdb.rum_session() as s:
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 0), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="LMT", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="a"))
    eng2.quotes.set("LMT", 99.9, 100.1, 100.0)
    eng2.manage()
    with rdb.rum_session() as s:
        b = eng2.open_bets(s)[0]
        assert b.quantity == 49 and "equal slot" in b.note                                            # $10k / 2 slots at 100.11
