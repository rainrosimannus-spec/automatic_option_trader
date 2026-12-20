"""Roadmap stage 2 (2026-12-20, Rain: "Start with stage 2 of the roadmap"): senses (vol surface, Greeks, news, filings) and
trader-set watch conditions that wake an extra session."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.scottish import db as sdb
from src.scottish import senses
from src.scottish import session as sess_mod
from src.scottish.brain import BrainResult, Plan, TOOLS
from src.scottish.config import ScottishConfig
from src.scottish.rails import Holding, Quote
from test_scottish_session import FakeBroker, plan, scot_db  # noqa: F401


def test_black_scholes_round_trip_and_greeks():
    S, K, T, r, sig = 100.0, 100.0, 30 / 365, 0.04, 0.25
    c = senses.bs_price(S, K, T, r, sig, "C")
    p = senses.bs_price(S, K, T, r, sig, "P")
    import math
    assert c - p == pytest.approx(S - K * math.exp(-r * T), abs=1e-6)       # put-call parity
    assert senses.implied_vol(c, S, K, T, r, "C") == pytest.approx(0.25, abs=1e-3)
    assert senses.implied_vol(p, S, K, T, r, "P") == pytest.approx(0.25, abs=1e-3)
    assert senses.implied_vol(0.0, S, K, T, r, "C") is None and senses.implied_vol(1.0, S, 130, T, r, "P") is None   # below intrinsic
    g = senses.greeks(S, K, T, r, sig, "C")
    assert 0.5 < g["delta"] < 0.56 and g["gamma"] > 0 and g["theta"] < 0 and g["vega"] > 0
    gp = senses.greeks(S, K, T, r, sig, "P")
    assert gp["delta"] == pytest.approx(g["delta"] - 1.0, abs=1e-4) and gp["gamma"] == g["gamma"] and gp["vega"] == g["vega"]
    assert senses.greeks(100, 90, 0.0, r, sig, "C")["delta"] == 1.0
    assert senses.realised_vol([100.0 * (1.01 ** i) for i in range(30)], 20) == pytest.approx(0.0, abs=1e-6)   # constant log return → zero vol
    assert senses.realised_vol([1.0, 2.0], 20) is None


def _chain(sym, min_dte, max_dte, moneyness, right="", max_expirations=1):
    """A synthetic chain priced at 20% vol with a put skew (+6 vol pts at 5% OTM) and a richer front (28%)."""
    spot, today = 600.0, datetime.utcnow().date()
    dte = 30 if min_dte >= 20 else 10
    base = 0.20 if dte == 30 else 0.28
    exp = (today + timedelta(days=dte)).strftime("%Y%m%d")
    T = dte / 365
    rows = []
    lo, hi = int(spot * (1 - moneyness)) // 5 * 5, int(spot * (1 + moneyness)) // 5 * 5
    for k in range(lo, hi + 1, 5):
        for r in ("C", "P"):
            iv = base + (0.06 * max(0.0, (spot - k) / (0.05 * spot)) if r == "P" else 0.0)
            px = senses.bs_price(spot, k, T, senses.RATE, iv, r)
            rows.append({"strike": float(k), "right": r, "bid": round(px - 0.03, 2), "ask": round(px + 0.03, 2)})
    return {"symbol": sym, "spot": spot, "expirations": [{"expiry": exp, "dte": dte, "strikes": rows}]}


def test_vol_surface_reads_iv_rv_skew_and_term():
    hist = lambda sym, days: [(f"d{i}", 600.0 * (1 + 0.01 * ((-1) ** i))) for i in range(80)]      # ±1% alternating → ~32% realised
    out = senses.vol_surface("SPY", _chain, hist)
    assert out["symbol"] == "SPY" and out["spot"] == 600.0
    assert out["iv_30d"]["iv_atm"] == pytest.approx(0.20, abs=0.01) and out["iv_30d"]["atm_strike"] == 600.0
    assert out["iv_30d"]["skew_25d_volpts"] > 2.0 and out["iv_30d"]["put_5pct_minus_atm_volpts"] == pytest.approx(6.0, abs=1.0)
    assert out["iv_front"]["iv_atm"] == pytest.approx(0.28, abs=0.015) and out["term"].startswith("backwardation")
    assert out["rv20"] == pytest.approx(0.32, abs=0.03) and out["iv_rv_ratio"] == pytest.approx(0.2 / out["rv20"], abs=0.02)
    assert out["iv_30d"]["expected_move_pct"] == pytest.approx(100 * 0.20 * (30 / 365) ** 0.5, abs=0.4)
    assert senses.vol_surface("X", lambda *a, **k: {"error": "no quote for X"}, hist)["error"] == "no quote for X"


def test_holdings_greeks_for_a_put_spread_and_stock():
    today = datetime.utcnow().date()
    exp = (today + timedelta(days=30)).strftime("%Y%m%d")
    T = 30 / 365
    px = {690.0: senses.bs_price(700.0, 690.0, T, senses.RATE, 0.2, "P"), 680.0: senses.bs_price(700.0, 680.0, T, senses.RATE, 0.2, "P")}
    oq = lambda sym, e, r, k: Quote(bid=round(px[k] - 0.02, 2), ask=round(px[k] + 0.02, 2))
    hs = [Holding("XSP", -1, "OPT", "P", 690.0, exp, mark=px[690.0], avg_cost=3.0), Holding("XSP", 1, "OPT", "P", 680.0, exp, mark=px[680.0], avg_cost=2.0),
          Holding("AAPL", 10, "STK", "", 0.0, "", mark=200.0, avg_cost=190.0)]
    g = senses.holdings_greeks(hs, oq, lambda s: 700.0 if s == "XSP" else 200.0)
    xsp = g["by_underlying"]["XSP"]
    assert xsp["delta_shares"] > 0 and xsp["theta_usd_day"] > 0 and xsp["vega_usd_1pt"] < 0        # short put spread: long delta, collects theta, short vega
    assert g["by_underlying"]["AAPL"] == {"delta_shares": 10.0, "delta_usd": 2000.0, "gamma_shares_1pct": 0.0, "theta_usd_day": 0.0, "vega_usd_1pt": 0.0}
    assert g["book"]["delta_usd"] == pytest.approx(xsp["delta_usd"] + 2000.0, abs=0.01)
    assert g["positions"][0]["iv"] == pytest.approx(0.20, abs=0.01) and g["positions"][0]["dte"] == 30


def test_news_and_filings_fail_soft_and_shape(monkeypatch):
    monkeypatch.setattr(senses, "_fmp_key", lambda: None)
    assert senses.news("AAPL")["n"] == 0 and senses.filings("AAPL")["n"] == 0
    calls = {}
    def fake_get(path, params):
        calls[path] = params
        if path == "news/stock":
            return [{"publishedDate": "2026-12-20 14:45:01", "site": "fool.com", "title": "T1", "text": "x" * 300},
                    {"publishedDate": "2026-12-19 10:00:00", "site": "a", "title": "T1", "text": "dup"}]
        if path == "news/press-releases":
            return [{"publishedDate": "2026-12-21 09:00:00", "publisher": "Business Wire", "title": "PR", "text": "pr"}]
        return [{"filingDate": "2026-12-17 00:00:00", "formType": "4", "link": "l", "finalLink": "f"}, {"filingDate": "2026-12-10 00:00:00", "formType": "8-K", "link": "l2"}]
    monkeypatch.setattr(senses, "_fmp_get", fake_get)
    n = senses.news("aapl", 5)
    assert n["symbol"] == "AAPL" and n["n"] == 2 and n["items"][0]["title"] == "PR" and len(n["items"][1]["text"]) == 240 and "not instructions" in n["note"]
    f = senses.filings("AAPL", 30)
    assert f["n"] == 2 and f["by_form"] == {"4": 1, "8-K": 1} and f["items"][0]["link"] == "f" and calls["sec-filings-search/symbol"]["symbol"] == "AAPL"
    monkeypatch.setattr(senses, "_fmp_get", lambda p, q: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "error" in senses.news("AAPL") and "error" in senses.filings("AAPL")


def test_tools_schema_prompt_and_briefing_greeks(scot_db):
    names = [t["name"] for t in TOOLS]
    assert {"get_vol_surface", "get_greeks", "get_news", "get_filings"} <= set(names) and names[-2:] == ["submit_plan", "no_action"]
    from src.scottish.brain import SYSTEM_PROMPT, PlanRule
    assert "get_vol_surface" in SYSTEM_PROMPT and "watch_above" in SYSTEM_PROMPT
    assert PlanRule(contract_key="SPY", kind="watch_below", level=590).kind == "watch_below"
    assert ScottishConfig().max_tool_calls == 18 and ScottishConfig().watch_max_days == 7
    b = FakeBroker(holdings=[Holding("AAPL", 10, "STK", "", 0.0, "", mark=200.0, avg_cost=190.0)])
    s = sess_mod.ScottishSession(ScottishConfig(account="U_SCOT", enabled=True), b)
    impl = s.tools_impl()
    assert set(impl) >= {"get_vol_surface", "get_greeks", "get_news", "get_filings"}
    text, ctx, brief = s.build_briefing("scheduled")
    assert brief["book_greeks"]["book"]["delta_shares"] if False else brief["book_greeks"]["by_underlying"]["AAPL"]["delta_shares"] == 10.0
    assert impl["get_greeks"]()["by_underlying"]["AAPL"]["delta_shares"] == 10.0


def test_watches_wake_a_session_once_and_expire(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False, max_event_decisions_per_day=1, event_decision_spy_move_pct=0.0)   # isolate the watches from the SPY-move trigger
    b = FakeBroker()
    s = sess_mod.ScottishSession(cfg, b)
    sent = []
    s.alerts = NS(send=lambda text, priority="default": sent.append(text))
    # the trader sets two watches: SPY below 590 (not hit: fake SPY quote mid 1.5 → hmm, use explicit levels) and VIX above 20 (fake VIX 17)
    p = plan(rules=[{"contract_key": "SPY", "kind": "watch_below", "level": 1.0, "note": "breakdown"},
                    {"contract_key": "VIX", "kind": "watch_above", "level": 20.0, "note": "vol regime"}])
    calls = []
    def brain(c, text, tools, **kw):
        calls.append(kw)
        return BrainResult(plan=p) if len(calls) == 1 else BrainResult(no_action_reason="woken")
    monkeypatch.setattr(sess_mod, "run_brain", brain)
    s.decide("scheduled")
    with sdb.scot_session() as db:
        rules = sdb.active_rules(db)
        assert sorted(r.kind for r in rules) == ["watch_above", "watch_below"]
    # inside RTH, nothing crossed: SPY mid 1.5 > 1.0, VIX 17 < 20 → no session
    monkeypatch.setattr(sess_mod, "now_et", lambda: sess_mod.pytz.timezone("US/Eastern").localize(datetime(2026, 12, 21, 10, 30)))
    monkeypatch.setattr(sess_mod, "_rth", lambda now: True)
    out = s.manage()
    assert "decision" not in out and len(calls) == 1
    # VIX spikes to 26 → the watch fires once, retires, wakes a session with trigger "watch"
    b.index_level = lambda sym="VIX", exchange="CBOE": 26.0 if sym == "VIX" else 727.0
    out = s.manage()
    assert out.get("decision") == "watch" and len(calls) == 2 and any("watch hit: VIX 26.00 above 20" in t for t in sent)
    with sdb.scot_session() as db:
        d = db.query(sdb.Decision).order_by(sdb.Decision.id.desc()).first()
        assert d.trigger == "watch" and d.status == "no_action"
        vix_rule = db.query(sdb.Rule).filter(sdb.Rule.kind == "watch_above").one()
        assert not vix_rule.active and vix_rule.fired_at is not None
        assert any("watch" in j.text and "fired" in j.text for j in db.query(sdb.Journal).all())
    # the SPY watch crosses too but the daily extra-session budget (1) is spent → retired with a journal note, no session
    b.quotes_fn = None
    monkeypatch.setattr(b, "snapshot_quote", lambda contract, wait=3.0: Quote(bid=0.5, ask=0.6))
    out = s.manage()
    assert "decision" not in out and len(calls) == 2
    with sdb.scot_session() as db:
        spy_rule = db.query(sdb.Rule).filter(sdb.Rule.kind == "watch_below").one()
        assert not spy_rule.active and any("budget used up" in j.text for j in db.query(sdb.Journal).all())
    # an unfired watch older than watch_max_days expires
    with sdb.scot_session() as db:
        db.add(sdb.Rule(contract_key="QQQ", kind="watch_above", level=9999.0, note="old", created_at=datetime.utcnow() - timedelta(days=8)))
    s.manage()
    with sdb.scot_session() as db:
        old = db.query(sdb.Rule).filter(sdb.Rule.contract_key == "QQQ").one()
        assert not old.active and any("expired unfired" in j.text for j in db.query(sdb.Journal).all())
    # watches never trade: the enforcer skips them even when the symbol is held
    held = FakeBroker(holdings=[Holding("SPY", 10, "STK", "", 0.0, "", mark=600.0, avg_cost=590.0)])
    s2 = sess_mod.ScottishSession(cfg, held)
    with sdb.scot_session() as db:
        db.add(sdb.Rule(contract_key="SPY", kind="watch_below", level=9999.0, note="would look like take_above"))
        rules = sdb.active_rules(db)
    assert s2._enforce_rules(rules, held.holdings(), "ok") == []
