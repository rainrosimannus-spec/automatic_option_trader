"""create_scheduler() must build with every job registered (2026-12-08 00:00 UTC: an UnboundLocalError
on a shadowed `timedelta` at the exit-scorecard boot job crashed the trader at startup; the watchdog
relaunched it every 5 minutes into the same crash for 15 minutes). No test called create_scheduler()
before this one. Builds only — the scheduler is never started here."""


def test_create_scheduler_registers_every_job_without_starting():
    from src.scheduler.jobs import create_scheduler
    s = create_scheduler()
    try:
        names = [j.name for j in s.get_jobs()]
        assert len(names) >= 60
        assert "Exit scorecard (lot sales vs +5/+10/+20 td)" in names
        assert "Exit scorecard (boot)" in names
        assert "Portfolio Monthly Screen" in names
        assert "Portfolio Monthly Holdings Review" in names
        assert "XSP GTH quote log 02:00 ET (read-only)" in names and "XSP GTH quote log 10:12 ET (read-only)" in names
        assert "Wheel Stop Check (assigned-lot −8% stop)" in names
    finally:
        try:
            s.shutdown(wait=False)
        except Exception:
            pass


def test_monthly_screen_fires_first_monday_0005_utc():
    """Rain 2026-12-08: regular runs Monday 00:05 UTC; the review the Tuesday after."""
    import pytz
    from datetime import datetime
    from src.scheduler.jobs import create_scheduler
    s = create_scheduler()
    try:
        by = {j.id: j for j in s.get_jobs()}
        now = datetime(2026, 12, 8, 1, 0, tzinfo=pytz.UTC)
        assert by["portfolio_rescreen"].trigger.get_next_fire_time(None, now) == datetime(2027, 1, 4, 0, 5, tzinfo=pytz.UTC)
        assert by["portfolio_monthly_review"].trigger.get_next_fire_time(None, now) == datetime(2027, 1, 5, 0, 5, tzinfo=pytz.UTC)
    finally:
        try:
            s.shutdown(wait=False)
        except Exception:
            pass
