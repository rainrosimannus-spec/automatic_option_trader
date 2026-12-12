"""Numeric earnings surprise + guidance read, options-implied footprints, attention data (2026-12-12)."""
from __future__ import annotations

from datetime import date, datetime

import pytest

import src.rumor.attention as att
import src.rumor.earnings as earn
import src.rumor.ivfoot as ivf
from src.rumor.classify import CLASSES
from src.rumor.impact import PRIORS
from src.rumor.trader import MAX_AGE_MIN


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(earn, "_STATE", tmp_path / "e.json")
    monkeypatch.setattr(ivf, "_STATE", tmp_path / "iv.json")
    monkeypatch.setattr(att, "_STATE", tmp_path / "a.json")


def test_classes_wired():
    for k in ("earnings_sue_pos", "earnings_sue_neg", "iv_kink", "skew_shift", "attention_spike"):
        assert k in CLASSES and k in PRIORS and k in MAX_AGE_MIN


# ── earnings ─────────────────────────────────────────────────────────────────
ADBE_PAST = [(6.13, 6.08), (5.96, 5.82), (6.06, 5.87), (5.5, 5.4), (5.31, 5.18), (5.06, 4.97), (5.08, 4.97), (4.81, 4.66)]


def test_sue_and_judge():
    # Adobe beats by 5 cents every quarter: a 5-cent beat is NOT a surprise (SUE ≈ −0.6 on the company's own history)
    z = earn.sue(6.38, 6.33, ADBE_PAST)
    assert -1.5 < z < 0.5 and earn.judge_surprise("ADBE", 6.38, 6.33, ADBE_PAST, 6.866e9, 6.829e9) is None
    # a 60-cent beat on that history is a ~+10σ event
    v, z, rev = earn.judge_surprise("ADBE", 6.93, 6.33, ADBE_PAST, 7.2e9, 6.829e9)
    assert v.klass == "earnings_sue_pos" and v.direction == 1 and z > 4 and v.confidence == pytest.approx(0.82) and "revenue +5.4%" in v.reason
    v, z, rev = earn.judge_surprise("ADBE", 5.90, 6.33, ADBE_PAST, 6.5e9, 6.829e9)
    assert v.klass == "earnings_sue_neg" and v.direction == -1 and z < -3
    # revenue disagreeing trims the confidence
    agree = earn.judge_surprise("X", 1.30, 1.00, [(1.0, 0.9), (1.1, 1.0), (0.9, 0.95), (1.2, 1.1), (1.0, 1.0)], 110.0, 100.0)[0]
    disagree = earn.judge_surprise("X", 1.30, 1.00, [(1.0, 0.9), (1.1, 1.0), (0.9, 0.95), (1.2, 1.1), (1.0, 1.0)], 90.0, 100.0)[0]
    assert agree.confidence - disagree.confidence == pytest.approx(0.10)
    assert earn.sue(1.0, 0.9, [(1.0, 0.9)]) is None                                       # too little history


class _Resp:
    def __init__(self, text):
        self.content = [type("B", (), {"text": text})()]


class _LLM:
    """Stands in for anthropic.Anthropic(): .messages.create(**kw) → a response with .content[0].text."""
    def __init__(self, text):
        self.text, self.calls = text, 0
        outer = self
        class _M:
            @staticmethod
            def create(**kw):
                outer.calls += 1
                return _Resp(outer.text)
        self.messages = _M()


def test_earnings_surprises_pipeline_with_guidance_read():
    cal = [{"symbol": "ADBE", "date": "2026-12-09", "epsActual": "6.93", "epsEstimated": "6.33", "revenueActual": "7200000000", "revenueEstimated": "6829074000"},
           {"symbol": "0HFR.L", "date": "2026-12-11", "epsActual": "0.1", "epsEstimated": "0.05"},                      # not a US symbol
           {"symbol": "AVXL", "date": "2026-12-11", "epsActual": "None", "epsEstimated": "-0.11"},                       # no actual yet
           {"symbol": "SMALL", "date": "2026-12-11", "epsActual": "0.52", "epsEstimated": "0.50"}]                        # in line
    hist = {"ADBE": [{"date": "2026-12-09", "epsActual": "6.93", "epsEstimated": "6.33"}] + [{"date": f"2025-{i:02d}-01", "epsActual": a, "epsEstimated": e} for i, (a, e) in enumerate(ADBE_PAST, start=1)],
            "SMALL": [{"date": f"2025-{i:02d}-01", "epsActual": a, "epsEstimated": e} for i, (a, e) in enumerate([(0.5, 0.45), (0.4, 0.42), (0.6, 0.5), (0.45, 0.5), (0.5, 0.48)], start=1)]}
    pr = {"ADBE": [{"title": "Adobe Closes FY26 With Record Revenue", "text": "Adobe raised its fiscal 2027 revenue target to $30.5B from $29.8B ...", "url": "u"}]}
    def fetch(path, params):
        if path == "earnings-calendar":
            return cal
        if path == "earnings":
            return hist.get(params["symbol"], [])
        if path == "news/press-releases":
            return pr.get(params["symbols"], [])
        raise AssertionError(path)
    llm = _LLM('{"guidance": "raised", "confidence": 0.9, "quote": "raised its fiscal 2027 revenue target to $30.5B from $29.8B"}')
    items = earn.earnings_surprises(fetch=fetch, today=date(2026, 12, 11), llm=llm, model="m", in_universe=lambda s: True)
    assert [(i.source, i.symbol, i.extra["verdict"].klass) for i in items] == [("earnings_sue", "ADBE", "earnings_sue_pos"), ("earnings_read", "ADBE", "guidance_up")]
    assert items[1].extra["verdict"].direction == 1 and items[1].extra["verdict"].confidence == pytest.approx(0.85) and llm.calls == 1
    assert earn.earnings_surprises(fetch=fetch, today=date(2026, 12, 11), llm=llm, model="m") == []          # done: never re-emitted
    assert earn.read_guidance(_LLM("no json here"), "m", "X", "t", "x") is None
    assert earn.read_guidance(_LLM('{"guidance": "sideways"}'), "m", "X", "t", "x") is None


# ── options-implied ──────────────────────────────────────────────────────────
def test_iv_kink_fires_once_and_skew_shift_is_directional():
    surf = {"X": {"front_exp": "20261219", "back_exp": "20270116", "iv_front": 0.60, "iv_back": 0.40, "skew": 0.03},
            "Y": {"front_exp": "20261219", "back_exp": "20270116", "iv_front": 0.42, "iv_back": 0.40, "skew": 0.02}}
    items = ivf.iv_kinks(None, ["X", "Y"], today=date(2026, 12, 10), surface=lambda s: surf.get(s))
    assert [(i.symbol, i.extra["verdict"].klass) for i in items] == [("X", "iv_kink")] and items[0].extra["verdict"].direction == 0
    assert ivf.iv_kinks(None, ["X"], today=date(2026, 12, 10), surface=lambda s: surf.get(s)) == []            # same day: stored, not re-fired
    assert ivf.iv_kinks(None, ["X"], today=date(2026, 12, 11), surface=lambda s: surf.get(s)) == []            # kink persists: no new item
    surf["X"]["skew"] = 0.10                                                                                   # puts bid +7 vol points
    items = ivf.iv_kinks(None, ["X"], today=date(2026, 12, 12), surface=lambda s: surf.get(s))
    assert [(i.extra["verdict"].klass, i.extra["verdict"].direction) for i in items] == [("skew_shift", -1)]
    surf["X"].update(iv_front=0.40, skew=0.10)                                                                # kink gone (ratio 1.0)
    assert ivf.iv_kinks(None, ["X"], today=date(2026, 12, 13), surface=lambda s: surf.get(s)) == []
    surf["X"].update(iv_front=0.56)                                                                           # re-appears from below the reset line → fires again
    items = ivf.iv_kinks(None, ["X"], today=date(2026, 12, 14), surface=lambda s: surf.get(s))
    assert [i.extra["verdict"].klass for i in items] == ["iv_kink"]
    surf["X"].update(skew=0.03)                                                                               # calls bid → +1
    items = ivf.iv_kinks(None, ["X"], today=date(2026, 12, 15), surface=lambda s: surf.get(s))
    assert [(i.extra["verdict"].klass, i.extra["verdict"].direction) for i in items] == [("skew_shift", 1)]
    assert ivf.iv_kinks(None, ["Z"], surface=lambda s: None) == []                                           # no chain: nothing


# ── attention ────────────────────────────────────────────────────────────────
def test_wiki_spike_and_app_ranks():
    series = [(f"202611{d:02d}", 800) for d in range(10, 31)] + [("20261201", 820), ("20261202", 790), ("20261203", 4000)]
    it = att.judge_views("ADBE", series)
    assert it and it.extra["verdict"].klass == "attention_spike" and it.extra["verdict"].direction == 0 and "5.0×" in it.extra["verdict"].reason
    assert att.judge_views("ADBE", series[:-1] + [("20261203", 2400)]) is None                                 # 3×: under the line
    assert att.judge_views("TINY", [(f"202611{d:02d}", 50) for d in range(10, 31)] + [("20261201", 400)]) is None  # 8× but under 500 views
    def fetch(url, params=None):
        if "opensearch" in url or (params and params.get("action") == "opensearch"):
            return ["Adobe", ["Adobe Inc.", "Adobe Photoshop"], [], []]
        assert "Adobe_Inc." in url
        return {"items": [{"timestamp": f"{d}00", "views": v} for d, v in series]}
    items = att.wiki_spikes([("ADBE", "Adobe Inc."), ("NONE", "")], today=date(2026, 12, 4), fetch=fetch)
    assert [i.symbol for i in items] == ["ADBE"]
    assert att.wiki_spikes([("ADBE", "Adobe Inc.")], today=date(2026, 12, 4), fetch=fetch) == []             # once per day
    assert att.map_publisher("Meta Platforms, Inc.") == "META" and att.map_publisher("AMZN Mobile LLC") == "AMZN" and att.map_publisher("Fire Apps Ltd") is None
    day1 = {"feed": {"results": [{"artistName": "Google"}] * 5 + [{"artistName": "Shopify Inc."}] + [{"artistName": "Nobody"}] * 30 + [{"artistName": "Reddit, Inc."}]}}
    assert att.app_ranks(today=date(2026, 12, 10), fetch=lambda u: day1) == []                              # baseline day
    day2 = {"feed": {"results": [{"artistName": "Tesla, Inc."}, {"artistName": "Reddit, Inc."}] + [{"artistName": "Nobody"}] * 40 + [{"artistName": "Shopify Inc."}]}}
    items = att.app_ranks(today=date(2026, 12, 11), fetch=lambda u: day2)
    assert sorted((i.symbol, i.extra["rank"], i.extra["prev_rank"]) for i in items) == [("RDDT", 2, 37), ("TSLA", 1, None)]    # SHOP fell: silent
    assert att.app_ranks(today=date(2026, 12, 11), fetch=lambda u: day2) == []                               # once per day


def test_new_modules_respect_isolation():
    import ast, pathlib
    banned = ("src.strategy", "src.scheduler", "src.broker.connection", "src.broker.orders", "src.broker.account", "src.broker.market_data",
              "src.core.database", "src.core.models", "src.marswalk", "src.portfolio", "src.scottish")
    for mod in ("earnings", "ivfoot", "attention", "evidence", "insiders", "sizing", "riskdata"):
        tree = ast.parse(pathlib.Path(f"src/rumor/{mod}.py").read_text())
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) else [])
            for n in names:
                assert not any((n or "").startswith(b) for b in banned), (mod, n)


def test_rumor_perf_chart_starts_at_zero_from_the_paper_start():
    """Rain 2026-12-12: the /rumor chart drew -4.82% -> -4.52% as a rising line because the first
    point was already the first day's close. The series now starts at 0% on the paper start."""
    import datetime as dt
    from src.web.routes.rumor import perf_series

    d0 = dt.datetime(2026, 12, 10, 12, 8)
    pts = [(d0, 10000.0), (d0 + dt.timedelta(hours=6), 9517.57), (d0 + dt.timedelta(days=1, hours=9), 9548.36)]
    p = perf_series(pts, start_nlv=10000.0)
    assert p["labels"] == ["start", "2026-12-10", "2026-12-11"]
    assert p["actual"] == [0.0, -4.82, -4.52]
    assert p["start"] == "2026-12-10 12:08" and p["start_nlv"] == 10000.0
    # no explicit start: the first snapshot is the base
    assert perf_series(pts)["actual"][0] == 0.0
    assert perf_series([]) == {"labels": [], "actual": [], "start": None, "start_nlv": None}
