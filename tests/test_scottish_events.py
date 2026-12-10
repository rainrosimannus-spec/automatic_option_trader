"""2026-12-10: scheduled events (earnings) in the Scottish briefing — filtered to liquid US names, fail-soft."""
from datetime import date

from src.scottish import events


def test_filter_keeps_liquid_us_names_in_window_one_row_per_symbol():
    today = date(2026, 12, 10)
    rows = [
        {"symbol": "0R0P.L", "date": "2026-12-17", "epsEstimated": 0.07},        # foreign listing → out
        {"symbol": "ORCL", "date": "2026-12-11", "epsEstimated": 1.5, "revenueEstimated": 1.6e10},
        {"symbol": "ORCL", "date": "2026-12-18", "epsEstimated": 1.5},           # later duplicate → dropped
        {"symbol": "ADBE", "date": "2026-12-16", "epsEstimated": 5.1},
        {"symbol": "TINY", "date": "2026-12-12", "epsEstimated": 0.1},           # not in the universe → out
        {"symbol": "COST", "date": "2026-12-09", "epsEstimated": 4.0},           # yesterday → out
        {"symbol": "AVGO", "date": "2026-12-20", "epsEstimated": 2.0},           # beyond 7 days → out
        {"symbol": "LULU", "date": "bad-date"},
    ]
    out = events.filter_calendar(rows, {"ORCL", "ADBE", "COST", "AVGO", "LULU"}, today, 7)
    assert [(r["symbol"], r["date"], r["days_out"]) for r in out] == [("ORCL", "2026-12-11", 1), ("ADBE", "2026-12-16", 6)]
    assert out[0]["eps_est"] == 1.5 and out[0]["rev_est"] == 1.6e10


def test_upcoming_earnings_uses_fmp_and_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(events, "_CACHE_PATH", tmp_path / "ev.json")
    calls = []
    def fetch(ep, params):
        calls.append(ep)
        if ep == "earnings-calendar":
            assert params == {"from": "2026-12-10", "to": "2026-12-17"}
            return [{"symbol": "ORCL", "date": "2026-12-11"}, {"symbol": "ZZZZ", "date": "2026-12-11"}]
        if ep == "sp500-constituent":
            return [{"symbol": "ORCL"}, {"symbol": "ADBE"}]
        if ep == "nasdaq-constituent":
            return [{"symbol": "ADBE"}]
        return None
    out = events.upcoming_earnings(7, today=date(2026, 12, 10), fetch=fetch, now=1000.0)
    assert [r["symbol"] for r in out] == ["ORCL"] and calls == ["earnings-calendar", "sp500-constituent", "nasdaq-constituent"]
    out2 = events.upcoming_earnings(7, today=date(2026, 12, 10), fetch=fetch, now=1500.0)   # within TTL → no new calls
    assert [r["symbol"] for r in out2] == ["ORCL"] and len(calls) == 3


def test_upcoming_earnings_fails_soft(tmp_path, monkeypatch):
    monkeypatch.setattr(events, "_CACHE_PATH", tmp_path / "ev.json")      # never read the live cache
    assert events.upcoming_earnings(7, today=date(2026, 12, 10), fetch=lambda ep, p: None, now=1.0) == []


def test_briefing_carries_the_calendar_and_survives_a_dead_feed(tmp_path):
    from src.scottish import db as sdb
    from src.scottish.config import ScottishConfig
    from src.scottish.session import ScottishSession
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location('_scot_sess_tests', pathlib.Path(__file__).with_name('test_scottish_session.py'))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    FakeBroker = mod.FakeBroker
    sdb.reset_engine_for_tests(str(tmp_path / "s.db"))
    sess = ScottishSession(ScottishConfig(account="U_SCOT", enabled=True), FakeBroker())
    sess.events_fn = lambda: [{"symbol": "ORCL", "date": "2026-12-11", "days_out": 1}]
    text, _, brief = sess.build_briefing("scheduled")
    assert brief["earnings_next_7d"][0]["symbol"] == "ORCL" and "earnings_next_7d" in text
    def boom(): raise RuntimeError("feed down")
    sess.events_fn = boom
    _, _, brief = sess.build_briefing("scheduled")
    assert brief["earnings_next_7d"] == []


def test_prompt_explains_scheduled_events_and_regime_choice():
    from src.scottish.brain import SYSTEM_PROMPT
    assert "earnings_next_7d" in SYSTEM_PROMPT and "implied move" in SYSTEM_PROMPT
    assert "Regime, not recipe" in SYSTEM_PROMPT and "skip the bad days" in SYSTEM_PROMPT
