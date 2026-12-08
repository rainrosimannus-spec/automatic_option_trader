"""Holdings-review catch-up (2026-12-08): the review slot moved to Tuesday 00:05 UTC and fell inside a
startup crash; with an in-memory jobstore APScheduler rolled it to January. Mirrors the screen's catch-up:
run marker in data/review_last_run.json, fire-time re-check, wait out a running screen."""
import json
from datetime import datetime

import pytz

from src.scheduler import jobs


def test_review_slot_is_the_tuesday_after_the_first_monday():
    now = datetime(2026, 12, 8, 3, 0, tzinfo=pytz.UTC)
    assert jobs.review_slot_utc(now, pytz.UTC, 0, 5) == datetime(2026, 12, 8, 0, 5, tzinfo=pytz.UTC)
    assert jobs.review_slot_utc(datetime(2027, 1, 20, tzinfo=pytz.UTC), pytz.UTC, 0, 5) \
        == datetime(2027, 1, 5, 0, 5, tzinfo=pytz.UTC)


def _patch(monkeypatch, called, running=False):
    import src.portfolio.scheduler as ps
    monkeypatch.setattr(ps, "job_portfolio_monthly_review", lambda cfg: called.append(cfg))
    import src.portfolio.screener_flag as sf
    monkeypatch.setattr(sf, "is_screener_running", lambda: running)


SLOT = datetime(2026, 12, 8, 0, 5, tzinfo=pytz.UTC)


def test_catchup_runs_and_writes_the_marker_when_nothing_ran(monkeypatch, tmp_path):
    called = []
    _patch(monkeypatch, called)
    monkeypatch.chdir(tmp_path)
    assert not jobs._review_ran_since(SLOT)
    jobs._catchup_monthly_review_if_still_needed("cfg", SLOT)
    assert called == ["cfg"]
    assert "run_date" in json.loads((tmp_path / "data" / "review_last_run.json").read_text())
    assert jobs._review_ran_since(SLOT)


def test_catchup_skips_when_the_marker_is_after_the_slot(monkeypatch, tmp_path):
    called = []
    _patch(monkeypatch, called)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "review_last_run.json").write_text(json.dumps({"run_date": "2026-12-08 00:06 UTC"}))
    monkeypatch.chdir(tmp_path)
    jobs._catchup_monthly_review_if_still_needed("cfg", SLOT)
    assert called == []


def test_marker_from_last_month_does_not_count(monkeypatch, tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "review_last_run.json").write_text(json.dumps({"run_date": "2026-11-03 22:10 UTC"}))
    monkeypatch.chdir(tmp_path)
    assert not jobs._review_ran_since(SLOT)


def test_catchup_defers_30_min_while_a_screen_runs(monkeypatch, tmp_path):
    called, added = [], []
    _patch(monkeypatch, called, running=True)

    class Sch:
        def add_job(self, *a, **k):
            added.append(k)

    monkeypatch.setattr(jobs, "get_scheduler", lambda: Sch())
    monkeypatch.chdir(tmp_path)
    jobs._catchup_monthly_review_if_still_needed("cfg", SLOT)
    assert called == []
    assert added and added[0]["id"] == "portfolio_review_catchup"
