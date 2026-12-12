"""Rumor process: `python -m src.rumor.main` (tmux session "rumor").

Own log (logs/rumor.log), own database (data/rumor.db), own scheduler. 24/7: sources polled every minute,
the engine manages bets every 5 s from 04:00 to 16:00 ET, flattens at `flat_by_et`, scores the day's signals
against 1-minute bars after the close and refits the impact table. Dry run = paper fills on real quotes.
Exits with a clear line when disarmed (rumor.enabled false). Live mode additionally needs rumor.account."""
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
        engine._stats_at = 0.0
        engine._strategies_at = 0.0
    sched.add_job(safe(nightly, "nightly"), CronTrigger(hour=20, minute=30, day_of_week="mon-fri", timezone=et), id="nightly", name="Score signals + refit", misfire_grace_time=3600)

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
