"""Scottish Looser process: `python -m src.scottish.main` (tmux session "scottish").

Own log file (logs/scottish.log), own IBKR client id, own database, own scheduler. Exits with a
clear line when disarmed (scottish.enabled false or account empty) and refuses to start when the
configured account is the options account.
"""
from __future__ import annotations

import signal
import sys
import threading
import time

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from src.core.config import get_settings
from src.core.logger import get_logger, setup_logging
from src.scottish import db as sdb
from src.scottish.broker import ScottishBroker
from src.scottish.config import account_clash
from src.scottish.session import ScottishSession, _rth, now_et


def _alerts(settings):
    try:
        from src.core.alerts import AlertConfig, AlertManager
        a = settings.raw.get("alerts", {}) or {}
        return AlertManager(AlertConfig(enabled=True, ntfy_enabled=a.get("ntfy_enabled", False), ntfy_topic=a.get("ntfy_topic", ""),
                                        ntfy_server=a.get("ntfy_server", "https://ntfy.sh"), alert_critical=True, alert_daily=True,
                                        alert_trades=True))
    except Exception:
        return None


def main() -> int:
    settings = get_settings()
    cfg = settings.scottish
    setup_logging(settings.app.log_level, log_file=cfg.log_file)
    log = get_logger("scottish")
    if not cfg.enabled:
        log.info("scottish_disarmed", reason="scottish.enabled is false in settings.yaml")
        print("Scottish Looser is disarmed (scottish.enabled: false). Nothing to do.")
        return 0
    if not cfg.account.strip():
        log.error("scottish_disarmed", reason="scottish.account is empty")
        print("Scottish Looser: scottish.account is empty — put the new IBKR account id in settings.yaml first.")
        return 2
    if account_clash(cfg, settings.ibkr.account):
        log.error("scottish_refused", reason="scottish.account equals ibkr.account")
        print("Scottish Looser REFUSES to start: scottish.account is the options account.")
        return 3
    sdb.get_scot_engine(cfg.db_path)
    alerts = _alerts(settings)
    broker = ScottishBroker(cfg)
    session = ScottishSession(cfg, broker, alerts)

    def connect_with_retries(max_wait=180, every=10):
        deadline = time.time() + max_wait
        while time.time() < deadline:
            if broker.port_open():
                try:
                    return broker.connect(max_retries=1)
                except Exception as e:
                    log.warning("scottish_connect_retry", error=str(e))
            time.sleep(every)
        return None

    ib = connect_with_retries()
    managed = broker.managed_accounts() if ib is not None else []
    if broker.quotes_split():
        md = broker.connect_quotes()
        log.info("scottish_quotes_split", port=cfg.quotes_port, up=md is not None)
    with sdb.scot_session() as s:
        sdb.journal(s, "start", f"process started; account {cfg.account}; managed {managed}; dry_run {cfg.dry_run}")
    if ib is not None and cfg.account not in managed:
        log.error("scottish_account_missing", account=cfg.account, managed=managed)
        session.alert(f"account {cfg.account} is NOT under this login (managed: {managed}). Not trading.", priority="urgent")
        # stay up so the page and the health check work; decisions refuse below
    session.alert(f"started — account {cfg.account}, model {cfg.model}, dry_run {cfg.dry_run}, rails 20%/25%/40%")
    if ib is not None:
        try:
            session.reconcile_stale_orders()
        except Exception as e:
            log.warning("scottish_reconcile_failed", error=str(e))

    sched = BackgroundScheduler(timezone=pytz.UTC)
    et = pytz.timezone("US/Eastern")

    def guarded(fn, label):
        def run():
            if not broker.is_connected():
                log.warning("scottish_job_skipped_disconnected", job=label)
                return
            if cfg.account not in (broker.managed_accounts() or [cfg.account]):
                log.error("scottish_job_refused_account", job=label)
                return
            try:
                fn()
            except Exception as e:
                log.error("scottish_job_failed", job=label, error=str(e) or repr(e))
        return run

    for hhmm in cfg.decision_times_et:
        h, m = hhmm.split(":")
        model = cfg.decision_models.get(hhmm) or cfg.model
        sched.add_job(guarded(lambda _m=model: session.decide("scheduled", model=_m), f"decide {hhmm} ({model})"),
                      CronTrigger(hour=int(h), minute=int(m), day_of_week="mon-fri", timezone=et),
                      id=f"decide_{hhmm}", name=f"Decision {hhmm} ET", max_instances=1, coalesce=True, misfire_grace_time=600)
    sched.add_job(guarded(session.manage, "manage"),
                  CronTrigger(minute=f"*/{cfg.manage_every_min}", hour="9-16", day_of_week="mon-fri", timezone=et),
                  id="manage", name="Manage (rules, rails, snapshot)", max_instances=1, coalesce=True, misfire_grace_time=120)

    def control_poll():
        """Page requests (decide now) outside the manage cadence; nothing trades outside RTH anyway."""
        try:
            with sdb.scot_session() as s:
                want = sdb.get_state(s, "request_decision") == "1"
            if want and _rth(now_et()) and broker.is_connected():
                with sdb.scot_session() as s:
                    sdb.set_state(s, "request_decision", "0")
                session.decide("manual")
            with sdb.scot_session() as s:
                want_weekly = sdb.get_state(s, "request_weekly_review") == "1"      # 2026-12-21: re-run a failed Sunday review by hand
            if want_weekly and broker.is_connected():
                with sdb.scot_session() as s:
                    sdb.set_state(s, "request_weekly_review", "0")
                session.decide("weekly_review")
        except Exception as e:
            log.warning("scottish_control_poll_failed", error=str(e))
    sched.add_job(control_poll, "interval", seconds=30, id="control", name="Control poll", max_instances=1)

    from src.scottish import heartbeat as hb
    from datetime import datetime as _dt
    import json as _json

    def _heartbeat(connected: bool):
        """2026-12-20: stamp last_heartbeat, track the outage, push an urgent alert after N minutes down."""
        alert = None
        try:
            with sdb.scot_session() as s:
                st = {k: sdb.get_state(s, k, "") for k in (hb.KEY_LAST, hb.KEY_DOWN_SINCE, hb.KEY_LAST_ALERT)}
                ctx = ""
                if not connected:
                    try:
                        from sqlalchemy import select as _sel
                        last = s.scalars(_sel(sdb.Snapshot).order_by(sdb.Snapshot.id.desc()).limit(1)).first()
                        n_pos = len(_json.loads(last.positions_json or "[]")) if last else 0
                        ctx = f"{n_pos} open position(s) on the last snapshot; next session {cfg.decision_times_et[0]} ET on a trading day"
                    except Exception:
                        ctx = ""
                new, alert = hb.tick(st, connected, _dt.utcnow(), alert_after_min=cfg.heartbeat_alert_after_min,
                                     repeat_min=cfg.heartbeat_repeat_min, context=ctx)
                for k, v in new.items():
                    if st.get(k, "") != v:
                        sdb.set_state(s, k, v)
                if alert:
                    sdb.journal(s, "alert", alert[0])
        except Exception as e:
            log.warning("scottish_heartbeat_failed", error=str(e))
            return
        if alert:
            session.alert(alert[0], priority=alert[1])

    _xchg_at = {"t": 0.0}

    def _exchange():
        import time as _time
        if _time.time() - _xchg_at["t"] >= 600:
            _xchg_at["t"] = _time.time()
            session.write_exchange()

    def health():
        _exchange()
        broker.ensure_quotes()
        # 2026-12-11: ping, not isConnected() — a peer reset is invisible until the loop is pumped
        if broker.ping():
            _heartbeat(True)
            return
        log.warning("scottish_reconnecting")
        if broker.reconnect(max_retries=1):
            with sdb.scot_session() as s:
                sdb.journal(s, "start", "reconnected to the gateway")
            try:
                session.reconcile_stale_orders()
            except Exception as e:
                log.warning("scottish_reconcile_failed", error=str(e))
            _heartbeat(True)
        else:
            _heartbeat(False)
    sched.add_job(health, "interval", seconds=60, id="health", name="Health check", max_instances=1)
    _heartbeat(ib is not None)

    # 2026-12-20 feedback loop: score the decisions whose forecast horizon passed, after the close (the briefing
    # also scores on demand, so a lesson is never more than one session late)
    # Stage 1 (2026-12-20): Sunday self-review — no orders, the week's lessons and principles, a weekly note pushed to the phone
    wh, wm = cfg.weekly_review_time_et.split(":")
    sched.add_job(guarded(lambda: session.decide("weekly_review"), "weekly review"),
                  CronTrigger(hour=int(wh), minute=int(wm), day_of_week=cfg.weekly_review_day, timezone=et),
                  id="weekly_review", name=f"Weekly self-review {cfg.weekly_review_day} {cfg.weekly_review_time_et} ET",
                  max_instances=1, coalesce=True, misfire_grace_time=3600)
    rh, rm = cfg.review_time_et.split(":")
    sched.add_job(guarded(session.score_due, "review"), CronTrigger(hour=int(rh), minute=int(rm), day_of_week="mon-fri", timezone=et),
                  id="review", name=f"Review scoring {cfg.review_time_et} ET", max_instances=1, coalesce=True, misfire_grace_time=3600)
    sched.start()
    log.info("scottish_scheduler_started", jobs=[j.name for j in sched.get_jobs()])

    stop = threading.Event()

    def shutdown(signum, frame):
        log.info("scottish_shutdown", signal=signum)
        try:
            sched.shutdown(wait=False)
        finally:
            broker.disconnect()
            stop.set()
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    while not stop.is_set():
        time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
