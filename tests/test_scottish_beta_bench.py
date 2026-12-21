"""2026-12-21 — beta-matched SPY benchmark for the Scottish Looser (Rain: "you are not beating the spy; just notice").

A short-put-spread book is levered long delta; its return in a rally is beta, not skill. Every snapshot now
carries the book's $-delta, and vs_spy() compounds beta_t × SPY's move into a beta-matched benchmark whose
residual (alpha_pct) is the only part that belongs to the trader."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.scottish.scorecard import vs_spy


def _snap(i, nlv, spy, delta):
    return NS(ts=datetime(2026, 12, 10, 14) + timedelta(hours=i), nlv=nlv, spy=spy, delta_usd=delta)


def test_beta_matched_spy_equals_beta_times_move_for_constant_beta():
    # beta 0.5 throughout, SPY +2% → beta-matched +1%; account +3% → alpha +2 pp
    snaps = [_snap(0, 10_000, 700.0, 5_000), _snap(1, 10_150, 707.0, 5_075), _snap(2, 10_300, 714.0, 5_150)]
    r = vs_spy(snaps)
    assert r["spy_pct"] == 2.0
    assert r["beta_avg"] == 0.5 and r["beta_now"] == 0.5
    assert r["beta_spy_pct"] == pytest.approx(1.0, abs=0.02)
    assert r["alpha_pct"] == pytest.approx(r["account_pct"] - r["beta_spy_pct"], abs=0.01)
    assert r["beta_coverage_pct"] == 100.0


def test_flat_book_has_zero_beta_benchmark():
    snaps = [_snap(0, 10_000, 700.0, 0.0), _snap(1, 10_000, 735.0, 0.0)]
    r = vs_spy(snaps)
    assert r["beta_spy_pct"] == 0.0 and r["alpha_pct"] == 0.0 and r["beta_now"] == 0.0


def test_unmeasured_snapshots_borrow_the_mean_beta_and_report_coverage():
    # first interval unmeasured (NULL, pre-feature rows), second measured at beta 1.0
    snaps = [_snap(0, 10_000, 700.0, None), _snap(1, 10_100, 707.0, 10_100), _snap(2, 10_200, 714.1, 10_200)]
    r = vs_spy(snaps)
    assert r["beta_avg"] == 1.0
    assert r["beta_coverage_pct"] == 50.0
    assert r["beta_spy_pct"] == pytest.approx(r["spy_pct"], abs=0.02)   # beta 1 everywhere → matches SPY


def test_no_measured_beta_leaves_benchmark_none_but_raw_numbers_intact():
    snaps = [_snap(0, 10_000, 700.0, None), _snap(1, 10_300, 714.0, None)]
    r = vs_spy(snaps)
    assert r["account_pct"] == 3.0 and r["spy_pct"] == 2.0 and r["diff_pct"] == 1.0
    assert r["beta_spy_pct"] is None and r["alpha_pct"] is None and r["beta_coverage_pct"] == 0.0


def test_snapshot_model_has_nullable_delta_column():
    from src.scottish import db as sdb
    col = sdb.Snapshot.__table__.c.delta_usd
    assert col.nullable is True and col.default is None


def test_prompt_tells_the_trader_weeks_are_noise_and_names_the_beta_benchmark():
    from src.scottish import brain
    text = brain.SYSTEM_PROMPT if hasattr(brain, "SYSTEM_PROMPT") else open(brain.__file__).read()
    assert "BETA-MATCHED SPY" in text
    assert "never write that you are beating SPY on a window under a quarter" in text


def test_book_delta_uses_marks_and_never_raises(monkeypatch):
    from src.scottish.session import ScottishSession
    sess = ScottishSession.__new__(ScottishSession)
    sess._spot_of = lambda sym: 730.0
    assert sess._book_delta_usd([]) == 0.0
    h = NS(key="SPY 20261226 P 700", symbol="SPY", sec_type="OPT", expiry="20261226", right="P", strike=700.0, quantity=-1, mark=1.5)
    d = sess._book_delta_usd([h])
    assert d is not None and d > 0          # short put = positive $-delta
    sess._spot_of = lambda sym: (_ for _ in ()).throw(RuntimeError("gateway down"))
    # a failing spot leaves the row's spot at 0 → delta_usd None per row → book total 0.0, never an exception
    assert sess._book_delta_usd([h]) is not None
