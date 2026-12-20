"""Rumor process: `python -m src.rumor.main` (tmux session "rumor").

Own log (logs/rumor.log), own database (data/rumor.db), own scheduler. 24/7: sources polled every minute,
the engine manages bets every 5 s from 04:00 to 16:00 ET, flattens at `flat_by_et`, scores the day's signals
against 1-minute bars after the close and refits the impact table. Dry run = paper fills on real quotes.
Exits with a clear line when disarmed (rumor.enabled false). Live mode additionally needs rumor.account."""
from __future__ import annotations

import signal
import sys
import threading
from datetime import datetime
import time

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from src.core.config import get_settings
from src.core.logger import get_logger, setup_logging
from sqlalchemy import select

from src.rumor import db as rdb
from src.rumor.quotes import Quotes
from src.rumor.sources import SLOW_POLLERS
from src.rumor.trader import RumorEngine, now_et


def _alerts(settings):
    try:
        from src.core.alerts import AlertConfig, AlertManager
        a = settings.raw.get("alerts", {}) or {}
        return AlertManager(AlertConfig(enabled=True, ntfy_enabled=a.get("ntfy_enabled", False), ntfy_topic=a.get("ntfy_topic", ""),
                                        ntfy_server=a.get("ntfy_server", "https://ntfy.sh"), alert_critical=True, alert_daily=True, alert_trades=True))
    except Exception:
        return None


def _llm(cfg):
    if not cfg.classify_with_llm:
        return None
    try:
        import anthropic
        key = (get_settings().raw.get("anthropic", {}) or {}).get("api_key", "")
        return anthropic.Anthropic(api_key=key, timeout=20, max_retries=1) if key else None
    except Exception:
        return None


def main() -> int:
    settings = get_settings()
    cfg = settings.rumor
    setup_logging(settings.app.log_level, log_file=cfg.log_file)
    log = get_logger("rumor")
    if not cfg.enabled:
        print("Rumor is disarmed (rumor.enabled: false). Nothing to do.")
        return 0
    if not cfg.dry_run and not cfg.account.strip():
        print("Rumor: dry_run is false but rumor.account is empty — refusing to start live.")
        return 2
    if not cfg.dry_run and cfg.account.strip() in (settings.ibkr.account, getattr(settings.scottish, "account", "")):
        print("Rumor REFUSES to start: rumor.account is the options or the Scottish account.")
        return 3
    rdb.get_rum_engine(cfg.db_path)
    quotes = Quotes(cfg)
    quotes.connect()
    broker = None
    if cfg.account.strip():
        from src.rumor.broker import RumorBroker
        broker = RumorBroker(cfg)
        if broker.port_open():
            try:
                broker.connect()
            except Exception as e:
                log.error("rumor_exec_connect_failed_at_start", error=str(e) or repr(e))
        else:
            log.warning("rumor_exec_gateway_unreachable", host=cfg.host, port=cfg.port, dry_run=cfg.dry_run)
        if not cfg.dry_run and not broker.is_connected():
            log.error("rumor_live_without_execution_link", note="no orders until the gateway answers; entries skipped, exits retried each pass")
    engine = RumorEngine(cfg, quotes, _alerts(settings), _llm(cfg), broker=broker)
    from src.rumor.impact import refit_strategies, score_multiday_signals
    with rdb.rum_session() as s:
        rdb.journal(s, "start", f"process started; execution {engine.exec_mode()}{' on ' + cfg.account if engine.exec_mode() != 'paper' else ''}; dry_run {cfg.dry_run}; "
                               f"paper capital {cfg.paper_capital:.0f}; quotes via :{cfg.quotes_port} ({'up' if quotes.connected() else 'FMP fallback'})")
        engine.stats(s)
        table = refit_strategies(s, cfg.strategies)
        act = [f"{k}:{st.mode}/{st.entry}/{st.hold_days}d" for k, st in sorted(table.items()) if st.active]
        rdb.journal(s, "stats", f"strategies active: {', '.join(act) or 'none'}; all other classes scored only")
    if broker is not None:
        try:
            engine.reconcile()
        except Exception as e:
            log.warning("rumor_reconcile_failed", error=str(e)[:160])
    try:                                                   # 2026-12-20 feedback loop: every closed bet carries a review
        with rdb.rum_session() as s:
            nb = engine.backfill_reviews(s)
            if nb:
                rdb.journal(s, "review", f"backfilled {nb} review(s) for closed bets without one")
    except Exception as e:
        log.warning("rumor_review_backfill_failed", error=str(e)[:160])
    engine.alert(f"started — {engine.exec_mode().upper()}, capital {cfg.paper_capital:.0f}, {cfg.rails.max_concurrent} slots, target +{cfg.target_net_pct:.1%} net")

    sched = BackgroundScheduler(timezone=pytz.UTC)
    et = pytz.timezone("US/Eastern")

    def safe(fn, label):
        def run():
            try:
                fn()
            except Exception as e:
                log.error("rumor_job_failed", job=label, error=str(e) or repr(e))
        return run

    sched.add_job(safe(engine.poll, "poll"), "interval", seconds=cfg.poll_secs, id="poll", name="Poll sources", max_instances=1, coalesce=True)

    def slow_poll():
        items = []
        for name, fn in SLOW_POLLERS.items():
            try:
                items.extend(fn() or [])
            except Exception as e:
                log.warning("rumor_slow_poller_failed", source=name, error=str(e)[:160])
        if items:
            engine.poll(items)
    sched.add_job(safe(slow_poll, "slow_poll"), "interval", minutes=15, id="slow_poll", name="Prediction markets", max_instances=1)

    from src.rumor.footprints import fast_footprints, slow_footprints

    def fp_fast():
        if engine.market_session(now_et()) in ("pre", "rth"):
            items = fast_footprints(quotes, quotes.fmp_full_quote)
            if items:
                engine.poll(items)
    sched.add_job(safe(fp_fast, "footprints_fast"), "interval", minutes=cfg.footprints_fast_min, id="fp_fast", name="Footprints: option flow + halt reopens", max_instances=1)

    from src.rumor.attention import app_ranks, wiki_spikes
    from src.rumor.earnings import earnings_surprises
    from src.rumor.ivfoot import iv_kinks
    from src.rumor.records import medium_records, slow_records
    from src.rumor.universe import passes, quote_facts

    def fp_slow():
        items = slow_footprints(quotes.fmp_full_quote) + slow_records() + app_ranks()
        if items:
            engine.poll(items)
    sched.add_job(safe(fp_slow, "footprints_slow"), "interval", minutes=60, id="fp_slow", name="Footprints: DoD contracts, trials, HSR, short volume, odds, FDA letters, stock loan, threshold lists", max_instances=1, next_run_time=__import__("datetime").datetime.now(pytz.UTC) + __import__("datetime").timedelta(seconds=90))

    def _in_universe(sym: str) -> bool:
        r = cfg.rails
        return passes(quote_facts(sym), min_price=r.min_price, min_market_cap=r.min_market_cap, min_avg_volume=r.min_avg_volume, min_avg_dollar_volume=r.min_avg_dollar_volume)[0]

    def fp_medium():
        items = medium_records()
        try:
            items += earnings_surprises(llm=engine.llm if cfg.classify_with_llm else None, model=cfg.classifier_model, in_universe=_in_universe)
        except Exception as e:
            log.warning("rumor_earnings_failed", error=str(e)[:160])
        if items:
            engine.poll(items)
    sched.add_job(safe(fp_medium, "records_medium"), "interval", minutes=5, id="fp_medium", name="Records: EDGAR full-text + scoop headlines + earnings surprises", max_instances=1,
                  next_run_time=__import__("datetime").datetime.now(pytz.UTC) + __import__("datetime").timedelta(seconds=45))

    def fp_iv():
        """Options-implied footprints on the watch set (names with a live signal in the last 48 h): in session every 30 min on the 12 most
        recent names (each read holds the quote link ~3–10 s), the full set of 40 once after the close."""
        if not quotes.connected():
            return
        in_session = engine.market_session(now_et()) in ("pre", "rth")
        names = [sym for sym, _ in engine.recent_symbols(hours=48, limit=12 if in_session else 40)]
        if names:
            items = iv_kinks(quotes, names)
            if items:
                engine.poll(items)
    sched.add_job(safe(fp_iv, "footprints_iv"), CronTrigger(minute="15,45", hour="9-16", day_of_week="mon-fri", timezone=et), id="fp_iv", name="Footprints: IV kink + skew shift (watch set)", max_instances=1)
    sched.add_job(safe(fp_iv, "footprints_iv_close"), CronTrigger(hour=16, minute=40, day_of_week="mon-fri", timezone=et), id="fp_iv_close", name="Footprints: IV surface after the close", max_instances=1)

    def fp_attention():
        pairs = engine.recent_symbols(hours=72, limit=60)
        items = wiki_spikes(pairs) if pairs else []
        if items:
            engine.poll(items)
    sched.add_job(safe(fp_attention, "footprints_attention"), CronTrigger(hour=7, minute=20, timezone=pytz.UTC), id="fp_attention", name="Attention: Wikipedia pageviews (watch set)", max_instances=1)

    from src.rumor.footprints import _court_token, court_rulings

    def fp_court():
        items = court_rulings(client=engine.llm, model=cfg.classifier_model)
        if items:
            engine.poll(items)
    if _court_token():
        sched.add_job(safe(fp_court, "footprints_court"), "interval", minutes=10, id="fp_court", name="Footprints: court dockets (CourtListener)", max_instances=1,
                      next_run_time=__import__("datetime").datetime.now(pytz.UTC) + __import__("datetime").timedelta(seconds=150))
    else:
        log.info("rumor_court_dockets_off", reason="no courtlistener.api_token in settings")

    def flatten():
        n = engine.flatten_all("eod")
        with rdb.rum_session() as s:
            rdb.journal(s, "exit", f"end of day: {n} bet(s) flattened")
    fh, fm = cfg.flat_by_et.split(":")
    sched.add_job(safe(flatten, "flatten"), CronTrigger(hour=int(fh), minute=int(fm), day_of_week="mon-fri", timezone=et), id="flatten", name="Flatten at the close", misfire_grace_time=600)

    def nightly():
        from src.rumor.impact import refit_class_stats, score_pending_signals
        with rdb.rum_session() as s:
            n = score_pending_signals(s)
            stats = refit_class_stats(s)
            live = {k: v for k, v in stats.items() if v["source"] == "live"}
            rdb.journal(s, "stats", f"scored {n} signals; live-fitted classes: {', '.join(sorted(live)) or 'none yet (priors)'}")
            n5 = score_multiday_signals(s)
            before = {k: st.mode for k, st in engine.strategies(s).items()}
            table = refit_strategies(s, cfg.strategies)
            changed = [f"{k}: {before.get(k, 'off')} → {st.mode} ({st.note[:80]})" for k, st in table.items() if before.get(k, "off") != st.mode]
            rdb.journal(s, "stats", f"5-day scores filled for {n5} signals" + (f"; STRATEGY CHANGES: {'; '.join(changed)}" if changed else "; strategies unchanged"))
            if changed:
                engine.alert("strategy table changed by live evidence: " + "; ".join(changed)[:300], priority="high")
            from src.rumor.review import calibration as _cal, factors as _fx, digest as _digest
            revs = s.scalars(select(rdb.Review)).all()
            rdb.journal(s, "review", "nightly: " + _digest(_cal(revs), _fx(revs))[:3000])
        engine._stats_at = 0.0
        engine._strategies_at = 0.0
    sched.add_job(safe(nightly, "nightly"), CronTrigger(hour=20, minute=30, day_of_week="mon-fri", timezone=et), id="nightly", name="Score signals + refit", misfire_grace_time=3600)

    def weekly_digest():
        """2026-12-20: the Sunday self-review, Rumor style — deterministic: calibration per class, sizing factors, account curve → journal + phone."""
        from src.rumor.review import account_curve, calibration, digest, factors
        with rdb.rum_session() as s:
            revs = s.scalars(select(rdb.Review)).all()
            curve = account_curve(s.scalars(select(rdb.Snapshot).order_by(rdb.Snapshot.id.asc())).all())
            text = digest(calibration(revs), factors(revs))
            col = colleague_line()
            if col:
                text += " | " + col
            if curve:
                text = (f"account {curve['total_pct']:+.1f}% in {curve['days']:.0f} d" + (f" ({curve['annualised_pct']:+.0f}%/yr)" if curve['annualised_pct'] is not None else "")
                        + f", max DD {curve['max_drawdown_pct']:.1f}%; " + text)
            rdb.journal(s, "weekly", text[:4000])
        engine.alert("weekly review — " + text[:700])
    wh, wm = cfg.weekly_digest_time_et.split(":")
    sched.add_job(safe(weekly_digest, "weekly"), CronTrigger(hour=int(wh), minute=int(wm), day_of_week=cfg.weekly_digest_day, timezone=et),
                  id="weekly", name=f"Weekly review digest {cfg.weekly_digest_day} {cfg.weekly_digest_time_et} ET", misfire_grace_time=3600)

    def control():
        with rdb.rum_session() as s:
            if rdb.get_state(s, "request_flatten") == "1":
                rdb.set_state(s, "request_flatten", "0")
                want = True
            else:
                want = False
        if want:
            n = engine.flatten_all("manual")
            with rdb.rum_session() as s:
                rdb.journal(s, "control", f"flatten requested on /rumor: {n} bet(s) closed")
    sched.add_job(safe(control, "control"), "interval", seconds=15, id="control", name="Control poll", max_instances=1)
    sched.add_job(safe(quotes.ensure, "quotes"), "interval", seconds=60, id="quotes", name="Quote link health", max_instances=1)

    def exec_health():
        """Execution link: reconnect when the gateway is back, then ledger-vs-account reconciliation (shadow + live)."""
        if broker is None:
            return
        if not broker.is_connected() and broker.port_open():
            broker.reconnect(max_retries=1)
        engine.reconcile()
    if broker is not None:
        sched.add_job(safe(exec_health, "exec_health"), "interval", minutes=5, id="exec_health", name="Execution link health + reconcile", max_instances=1)

    from src.rumor import heartbeat as hb
    from src.rumor import exchange as xchg
    from pathlib import Path as _Path
    _xchg_at = {"t": 0.0}

    def write_exchange():
        """Stage 4: what Rumor tells Scottish about itself — calibration, book, strategy modes. File-based, no imports across."""
        from src.rumor.review import account_curve as _curve, calibration as _cal, factors as _fx
        import json as _json
        try:
            with rdb.rum_session() as s:
                revs = s.scalars(select(rdb.Review)).all()
                cal = _cal(revs)
                book = rdb.get_state(s, "book_exposure", "")
                modes = {k: st.mode for k, st in engine.strategies(s).items()}
                payload = {"trader": "rumor", "what": "rule-based day trader on public catalysts in single names (paper, dry run)" if cfg.dry_run
                           else "rule-based day trader on public catalysts in single names (live)",
                           "calibration": {k: cal.get(k) for k in ("n", "hit_pct", "brier", "pnl", "overconfidence_pp")},
                           "by_class": {k: {"n": v.get("n"), "hit_pct": v.get("hit_pct"), "pnl": v.get("pnl")} for k, v in (cal.get("by_class") or {}).items()},
                           "class_factors": {k: v.get("factor") for k, v in _fx(revs).items()},
                           "book_exposure": _json.loads(book) if book else None,
                           "account_curve": _curve(s.scalars(select(rdb.Snapshot).order_by(rdb.Snapshot.id.asc())).all()),
                           "strategy_modes": modes, "open_bets": len(engine.open_bets(s))}
            xchg.write(str(_Path(cfg.exchange_dir) / xchg.RUMOR_FILE), payload)
        except Exception as e:
            log.warning("rumor_exchange_write_failed", error=str(e)[:160])

    def colleague_line() -> str:
        d = xchg.read(str(_Path(cfg.exchange_dir) / xchg.SCOTTISH_FILE))
        if not d:
            return ""
        c, v = d.get("calibration") or {}, d.get("latest_view") or {}
        s = f"colleague Scottish: {c.get('n') or 0} reviews, thesis right {c.get('thesis_right_pct')}%"
        if v:
            s += f"; latest view {v.get('underlying')} {v.get('direction')} over {v.get('horizon_days')} d at {v.get('confidence')} ({d.get('view_at')})"
        return s + " — information, not a signal"

    def heartbeat():
        import time as _time
        if _time.time() - _xchg_at["t"] >= 600:
            _xchg_at["t"] = _time.time()
            write_exchange()
        """2026-12-20: process liveness stamped every minute; the EXECUTION link is watched only when live (dry run runs on paper
        fills and FMP quotes, so a dark :4004 is expected there). Urgent push after N minutes down, hourly repeat, recovery announced.
        The quotes link state is recorded for the page (IBKR vs FMP fallback), never alerted — FMP carries the stock quotes."""
        exec_expected = broker is not None and not cfg.dry_run
        connected = True if not exec_expected else bool(broker.is_connected())
        alert = None
        try:
            with rdb.rum_session() as s:
                st = {k: rdb.get_state(s, k, "") for k in (hb.KEY_LAST, hb.KEY_DOWN_SINCE, hb.KEY_LAST_ALERT)}
                ctx = ""
                if not connected:
                    ctx = f"{len(engine.open_bets(s))} open bet(s); exits retry each pass, entries skipped until the link is back"
                new, alert = hb.tick(st, connected, datetime.utcnow(), alert_after_min=cfg.heartbeat_alert_after_min,
                                     repeat_min=cfg.heartbeat_repeat_min, context=ctx)
                for k, v in new.items():
                    if st.get(k, "") != v:
                        rdb.set_state(s, k, v)
                rdb.set_state(s, "quotes_link", "ibkr" if quotes.connected() else "fmp")
                rdb.set_state(s, "exec_watched", "1" if exec_expected else "0")
                if alert:
                    rdb.journal(s, "alert", alert[0])
        except Exception as e:
            log.warning("rumor_heartbeat_failed", error=str(e)[:160])
            return
        if alert:
            engine.alert(alert[0], priority=alert[1])
    sched.add_job(safe(heartbeat, "heartbeat"), "interval", seconds=60, id="heartbeat", name="Heartbeat", max_instances=1)
    heartbeat()
    sched.start()
    log.info("rumor_scheduler_started", jobs=[j.name for j in sched.get_jobs()])

    stop = threading.Event()

    def fast_loop():
        """Exits and entries every few seconds inside the session; a snapshot every minute outside it."""
        last_snap = 0.0
        while not stop.is_set():
            try:
                t = now_et()
                sess = engine.market_session(t)
                if sess in ("pre", "rth"):
                    engine.manage()
                    stop.wait(5)
                else:
                    if time.time() - last_snap > 300:
                        with rdb.rum_session() as s:
                            if engine.open_bets(s):
                                pass
                            s.add(rdb.Snapshot(nlv=engine.nlv(s), cash=engine.cash(s), open_bets=len(engine.open_bets(s)), state="closed"))
                        last_snap = time.time()
                    stop.wait(20)
            except Exception as e:
                log.error("rumor_fast_loop_failed", error=str(e) or repr(e))
                stop.wait(10)
    threading.Thread(target=fast_loop, name="rumor-fast", daemon=True).start()

    def shutdown(signum, frame):
        log.info("rumor_shutdown", signal=signum)
        try:
            sched.shutdown(wait=False)
        finally:
            quotes.disconnect()
            if broker is not None:
                broker.disconnect()
            stop.set()
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    while not stop.is_set():
        time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
