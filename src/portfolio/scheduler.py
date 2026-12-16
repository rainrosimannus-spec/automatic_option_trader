"""
Portfolio scheduler jobs — periodic buy scans, price updates, annual rescreen.

Single IBKR connection owned by src.portfolio.connection — mirrors broker/connection.py pattern.
All jobs call get_portfolio_ib() which returns the singleton or raises.
job_portfolio_health_check() is the only place that reconnects.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime

from ib_insync import IB

from src.core.logger import get_logger
from src.portfolio.config import PortfolioConfig
from src.portfolio.symbols import broker_stock as _broker_stock
from src.portfolio.buyer import PortfolioBuyer
from src.portfolio.symbols import canonical_symbol
from src.portfolio.connection import (
    _ensure_event_loop,
    get_portfolio_ib,
    get_portfolio_lock,
    is_portfolio_connected,
    reconnect_portfolio,
    refresh_portfolio_account_cache_from,
)

log = get_logger(__name__)

_consecutive_disconnect_checks: int = 0
# Scan liveness — proof the portfolio buy-scan is actually completing. job_portfolio_scan stamps
# _last_successful_portfolio_scan on every clean run; job_portfolio_health_check (every 5 min) pages
# if it goes stale. Seeded to "now" at import so a fresh process doesn't false-alarm before its first scan.
_last_successful_portfolio_scan: float = time.time()
_last_scan_stale_alert: float = 0.0


def job_portfolio_health_check(cfg: PortfolioConfig):
    """Periodic health check — reconnect on disconnect, mirrors job_health_check()."""
    from src.portfolio.connection import _ensure_event_loop as _ensure_portfolio_event_loop
    _ensure_portfolio_event_loop()
    global _consecutive_disconnect_checks

    if not is_portfolio_connected():
        _consecutive_disconnect_checks += 1
        log.warning("portfolio_disconnected_attempting_reconnect",
                    consecutive_failures=_consecutive_disconnect_checks)
        try:
            reconnect_portfolio()
            if is_portfolio_connected():
                log.info("portfolio_reconnected_successfully")
                _consecutive_disconnect_checks = 0
        except Exception as e:
            log.error("portfolio_reconnect_failed", error=str(e))
        return

    _consecutive_disconnect_checks = 0

    # Refresh account cache on every health check so dashboard stays fresh
    try:
        ib = get_portfolio_ib()
        refresh_portfolio_account_cache_from(ib)
    except Exception as e:
        log.warning("portfolio_health_cache_refresh_failed", error=str(e))

    # Refresh open orders cache for portfolio dashboard
    try:
        from src.portfolio.connection import refresh_portfolio_open_orders_cache
        refresh_portfolio_open_orders_cache()
    except Exception as e:
        log.warning("portfolio_health_orders_refresh_failed", error=str(e))

    # Refresh pending orders cache for portfolio dashboard. This used to be done by the OPTIONS
    # health check; each side now refreshes its own caches on its own gateway (2026-10-06).
    try:
        from src.portfolio.connection import refresh_portfolio_pending_orders_cache
        refresh_portfolio_pending_orders_cache()
    except Exception as e:
        log.warning("portfolio_health_pending_refresh_failed", error=str(e))

    # Prompt detection of orders that never reach the exchange (e.g. RACE/BVME stuck PendingSubmit,
    # missing venue rights): venue-block the name so the next scan skips it and the budget routes to the
    # next buy — instead of waiting up to 4h for the scan's _cancel_stale. DETECTION reads ONLY the
    # in-memory pending cache (no IBKR). It touches IBKR (a single fire-and-forget cancelOrder) ONLY on
    # the rare block event — NOT a per-tick sweep over all orders (that earlier sweep wedged the shared
    # asyncio loop; reverted 14ad4e0). cancelOrder/trades() don't run_until_complete, so they're loop-safe.
    try:
        from src.portfolio.buyer import detect_stuck_orders_from_cache
        _n_blocked = detect_stuck_orders_from_cache(ib=get_portfolio_ib())
        # A stuck order was just cancelled → its deploy budget is now free. Pull the recurring compounder
        # scan EARLIER (≈90s) instead of waiting up to 4h, so the freed budget flows to the next fillable,
        # underweight name. SAFETY: we re-run the SAME scan — which re-evaluates budget/caps/per-name
        # targets from scratch and is budget-capped every run — so this can NEVER over-deploy or "serial
        # buy"; it just tries the next candidate. It only ever pulls the scan sooner (never delays it),
        # only fires when a block actually happened, and modifies the existing job (no pile-up). This also
        # fixes the after-restart wasted cycle: RACE grabs the startup scan, gets blocked, and the freed
        # budget redeploys within minutes rather than 4h.
        if _n_blocked:
            try:
                import pytz
                from datetime import datetime as _dt, timedelta as _td
                from src.scheduler.jobs import get_scheduler
                _sched = get_scheduler()
                if _sched:
                    _soon = _dt.now(pytz.UTC) + _td(seconds=90)
                    for _j in _sched.get_jobs():
                        if _j.name == "Portfolio Buy Scan (24/7)":
                            if _j.next_run_time is None or _j.next_run_time > _soon:
                                _j.modify(next_run_time=_soon)
                                log.info("compounder_redeploy_triggered", blocked=_n_blocked, run_in_s=90)
                            break
            except Exception as _re:
                log.warning("compounder_redeploy_trigger_failed", error=str(_re))
    except Exception as e:
        log.warning("portfolio_health_stuck_detect_failed", error=str(e))

    # Write portfolio_nlv to today's snapshot row so graph stays current
    try:
        from src.portfolio.connection import get_cached_portfolio_account
        from src.core.database import get_db
        from src.core.models import AccountSnapshot
        from sqlalchemy import text
        from datetime import datetime
        portfolio_cache = get_cached_portfolio_account()
        portfolio_nlv = portfolio_cache.get("nlv", 0.0)
        if portfolio_nlv > 0:
            today = datetime.utcnow().strftime("%Y-%m-%d")
            with get_db() as db:
                total_invested = db.execute(
                    text("SELECT COALESCE(SUM(amount_usd), 0) FROM portfolio_capital_injections")
                ).scalar() or 0.0
                existing = db.query(AccountSnapshot).filter(
                    AccountSnapshot.date == today
                ).first()
                if existing:
                    existing.portfolio_nlv = round(portfolio_nlv, 2)
                    if not existing.portfolio_invested or existing.portfolio_invested <= 0:
                        existing.portfolio_invested = round(total_invested, 2)
                else:
                    db.add(AccountSnapshot(
                        date=today,
                        net_liquidation=0.0,
                        options_premium_collected=0.0,
                        portfolio_nlv=round(portfolio_nlv, 2),
                        portfolio_invested=round(total_invested, 2),
                        portfolio_market_value=0.0,
                    ))
    except Exception as e:
        log.warning("portfolio_health_snapshot_failed", error=str(e))

    # ── Scan liveness watchdog ──────────────────────────────────────────────────────────────
    # Page if no buy-scan has COMPLETED within scan_staleness_alert_hours. The scan job swallows its
    # own exceptions (so the scheduler survives) — this is what makes a silent stall visible. Re-pages
    # at most once per staleness window so a prolonged outage doesn't spam every 5 minutes.
    try:
        global _last_scan_stale_alert
        stale_h = float(getattr(cfg, "scan_staleness_alert_hours", 6.0) or 0.0)
        if stale_h > 0:
            ago_h = (time.time() - _last_successful_portfolio_scan) / 3600.0
            if ago_h >= stale_h and (time.time() - _last_scan_stale_alert) >= stale_h * 3600.0:
                _last_scan_stale_alert = time.time()
                log.error("portfolio_scan_stale", hours_since=round(ago_h, 1), threshold_h=stale_h)
                from src.core.alerts import get_alert_manager
                get_alert_manager().critical(
                    "Portfolio scan STALLED",
                    f"No portfolio buy-scan has completed in {ago_h:.1f}h "
                    f"(threshold {stale_h:.0f}h). Deployment is paused — check the portfolio IBKR "
                    f"gateway and scheduler (grep logs for portfolio_scan_job_error).",
                )
    except Exception as e:
        log.warning("portfolio_scan_liveness_check_failed", error=str(e))


# A dead history farm (analyzer.HistoryFarmDead) gets ONE reconnect of the portfolio session per
# this many seconds. 2026-10-29 a fresh session answered bars at once after 80 minutes of silence;
# 2026-10-08 the farm was broken on both gateways for 16 h, so the reconnect is a cheap try, not a
# cure, and must not be retried every pass.
FARM_RECONNECT_EVERY_S = 1800
_last_farm_reconnect = 0.0


def _reconnect_for_dead_farm() -> bool:
    """Fresh portfolio session after HistoryFarmDead, rate-limited. True when a reconnect ran."""
    global _last_farm_reconnect
    now = time.time()
    if now - _last_farm_reconnect < FARM_RECONNECT_EVERY_S:
        log.warning("portfolio_farm_reconnect_skipped",
                    last_s_ago=int(now - _last_farm_reconnect))
        return False
    _last_farm_reconnect = now
    try:
        from src.portfolio.connection import reconnect_portfolio
        reconnect_portfolio()
        log.info("portfolio_farm_reconnected", connected=is_portfolio_connected())
    except Exception as e:
        log.error("portfolio_farm_reconnect_failed", error=str(e))
    return True


def job_portfolio_scan(cfg: PortfolioConfig) -> bool:
    """Scan watchlist for buy opportunities. True on a clean completion, False when the scan did
    not run to the end (disabled, raised, or aborted on a dead history farm)."""

    if not cfg.enabled:
        return False

    from src.portfolio.analyzer import HistoryFarmDead
    with get_portfolio_lock():
        try:
            ib = get_portfolio_ib()
            buyer = PortfolioBuyer(ib, cfg)
            bought = buyer.run_scan()
            # Stamp liveness ONLY on a clean completion — a scan that raised must look stale so the
            # health check can page. A scan that ran but found nothing to buy still "completed".
            global _last_successful_portfolio_scan
            _last_successful_portfolio_scan = time.time()
            log.info("portfolio_scan_job_done", bought=bought)
            return True
        except HistoryFarmDead as e:
            # Stop crawling: every further name would time out too, and the lock this job holds
            # is what the buy executor, trade sync and the other windows are waiting for.
            log.error("portfolio_scan_aborted_history_farm_dead", error=str(e))
            _reconnect_for_dead_farm()
            return False
        except Exception as e:
            log.error("portfolio_scan_job_error", error=str(e))
            return False


def job_portfolio_aftermarket_fill(cfg: PortfolioConfig):
    """After-market fallback fill — runs the SAME buy scan as the 2h grid, but ONLY in the first
    CompounderConfig.aftermarket_deploy_minutes AFTER a venue's close (default 60 min).

    Purpose: if a green buy's daily budget did NOT fill during regular hours — the limit was left
    behind by a fast market, or the operator cancelled it — the single in-window pass can't retry
    before the bell, and the budget would otherwise roll to tomorrow. This keeps running the scan for
    60 min into the after-market: the compounder order already carries order.outsideRth, so a fresh
    re-priced limit can transact in extended hours. It is self-conditioned on 'no fill during market
    hours' by the budget math itself — if the budget already deployed during RTH, deployed_today is
    high and the scan no-ops (budget < min_buy); only leftover budget deploys after close.

    Cheap no-op outside the window: gated purely on _aftermarket (datetime math over the venue map,
    venues with an after-hours session only — the US), so it touches no IBKR/FMP until a real
    after-market window is open."""
    if not cfg.enabled:
        return
    try:
        from src.portfolio.config import CompounderConfig
        from src.portfolio.buyer import _aftermarket, _MARKET_HOURS
        cc = CompounderConfig()
        if cc.aftermarket_deploy_minutes <= 0:
            return
        if not any(_aftermarket(ccy, cc.aftermarket_deploy_minutes) for ccy in _MARKET_HOURS):
            return
    except Exception as e:
        log.warning("portfolio_aftermarket_fill_gate_failed", error=str(e))
        return
    log.info("portfolio_aftermarket_fill_pass")
    job_portfolio_scan(cfg)          # serialized via get_portfolio_lock — safe alongside the 2h grid


# Venue-windows already served by job_portfolio_late_session_fill: currency -> venue-local date.
# Deliberately in-process: a restart re-arms every window, which is the safe direction (an extra pass
# costs one scan; a missed one costs a day's buy). Bounded by the currency map, so it cannot grow.
_late_session_served: dict[str, str] = {}


def _watchlist_currencies() -> set[str] | None:
    """Currencies the compounder could actually buy today, or None if that can't be determined.

    _MARKET_HOURS maps fifteen currencies; the live watchlist holds seven (USD/EUR/CAD/JPY/HKD/GBP/AUD)
    — ZAR and INR are dropped outright by the venue policy, and SGD/ILS/CHF/NOK/SEK/DKK have never been
    screened in. Without this filter the late-session job wakes for Singapore, Mumbai and Tel Aviv too,
    and since EVERY scan re-prices EVERY resting compounder order regardless of venue, those are three
    daily cancel/replace sweeps bought with zero exposure. Cheap: one sqlite read, no IBKR.

    None on failure so the caller fails OPEN — an extra scan is the same churn this job had before the
    filter, whereas failing closed would silently disable the runway fix."""
    try:
        from src.core.database import get_db
        from src.portfolio.models import PortfolioWatchlist
        from src.portfolio.venues import is_untradable_currency
        with get_db() as db:
            rows = db.query(PortfolioWatchlist.currency).distinct().all()
        # Drop the blocked home markets too. The monthly screen reroutes such a name to a US listing
        # of the same company or removes it, but that runs once a month — between screens a ZAR/INR row
        # can sit in the watchlist, and the buyer partitions it out on EVERY scan. Waking for a venue
        # the buyer is guaranteed to skip is precisely the wasted cancel/replace sweep this filter
        # exists to stop, so honour the same one list here (venues.py: "one list, two enforcement
        # points" — this makes three, reading it rather than restating it).
        return {(c or "").upper() for (c,) in rows
                if c and not is_untradable_currency(c)} or None
    except Exception as e:
        log.warning("portfolio_late_session_currency_filter_failed", error=str(e))
        return None


def job_portfolio_late_session_fill(cfg: PortfolioConfig):
    """Late-session pass — the SAME buy scan as the 2h grid, fired ONCE per venue window, as early in
    that window as the 5-min sub-grid allows.

    2026-10-19: the window is 40 minutes (late_session_minutes), so "as early in the window" now means
    25-40 minutes before the bell — the pre-close entry the intraday-drift measurement actually priced.
    With the old 120-minute window this pass bought ~110 minutes before the close and gave that drift up.

    ONCE, not every 15 minutes, and that is the whole design. Every scan calls
    _cancel_stale_compounder_buys, which cancels EVERY working compounder BUY order with no age guard
    so the scan can re-price it at the current market. On the 2h grid that is one re-price per order.
    Polling this window every 15 min would cancel and re-place eight times inside it, so a limit resting
    below market would never live long enough to be hit — and re-pricing to the current market on every
    pass is precisely the chase that scripts/… A/B-rejected in favour of buying the dip
    (yellow-pricing-fix-rejected-2026-07-03). The bug was never "too few scans"; it was that the ONE
    scan landed at a phase that left no runway. One well-placed pass fixes it and adds no churn.

    Why this exists. Green buys are deliberately confined to the last `late_session_minutes` of a name's
    OWN session, and the main scan runs on a 2h IntervalTrigger. A 120-minute window against a 120-minute
    grid admits exactly ONE scan, and its position inside the window is set by the grid's phase — which is
    anchored to process start, so a restart silently re-rolls it. On 2026-09-21/22 the phase put that one
    scan at 05:58 UTC against an 06:00 UTC Tokyo/Sydney close: after the executor's 30s-per-order cycle the
    orders reached the venue with 38-55 seconds left and died. The runway floor (buyer._late_session
    min_runway) now REFUSES those; without this job that refusal would just mean the Asian names never
    buy on a badly-phased grid, because their one scan lands in the excluded tail.

    This decouples the two: a 5-min sub-grid WATCHES for the window opening, and the first tick inside
    it runs the scan and latches the venue for that trading day. So the buy is attempted with a known
    runway instead of whatever the 2h phase happened to leave — and exactly once, so the
    stale-buy re-pricer still sees one pass, as on the 2h grid. Shares the sub-grid and the self-gating
    shape with job_portfolio_aftermarket_fill; that job intentionally has no latch, because its window
    is a 60-minute fill-or-lose fallback rather than the primary entry.

    Cheap no-op outside every window: gated purely on _late_session (datetime math over the venue map),
    so it touches no IBKR/FMP until a real window is open. Belt and braces even if the latch is somehow
    defeated — the scan's own budget math is idempotent: once the day's allowance is deployed,
    deployed_today is high and a repeat pass no-ops."""
    if not cfg.enabled:
        return
    try:
        import pytz
        from src.portfolio.config import CompounderConfig
        # Take "now" from the buyer module, the same clock _late_session reads. Importing datetime
        # directly here would give the latch a SECOND source of truth, and the two can disagree across
        # a venue-local midnight — serving one window twice or skipping one entirely.
        from src.portfolio import buyer as _buyer
        from src.portfolio.buyer import _late_session, _MARKET_HOURS, _runway_floor
        _dt = _buyer.datetime
        cc = CompounderConfig()
        if not getattr(cc, "late_session_fill_pass", False):
            return                      # switched off — see config.py
        if not cc.late_session_only_green or cc.late_session_minutes <= 0:
            return                      # gate disabled ⇒ the 2h grid already buys whenever it likes
        # Key the latch on the VENUE-LOCAL date, not UTC: an Asian window opens on a UTC day that its
        # own calendar may already have rolled past, so a UTC key would serve two windows as one.
        held = _watchlist_currencies()          # None ⇒ couldn't read it ⇒ don't filter
        open_now: dict[str, str] = {}
        for ccy, spec in _MARKET_HOURS.items():
            tz_name = spec[0]
            if held is not None and ccy not in held:
                continue                        # no name settles in this currency — nothing to buy
            if _late_session(ccy, cc.late_session_minutes, _runway_floor(ccy, cc)):
                open_now[ccy] = _dt.now(pytz.timezone(tz_name)).strftime("%Y-%m-%d")
        unserved = [c for c, d in open_now.items() if _late_session_served.get(c) != d]
        if not unserved:
            return
    except Exception as e:
        log.warning("portfolio_late_session_fill_gate_failed", error=str(e))
        return
    # Mark BEFORE the scan: if it raises, we still don't re-enter every 15 min for the rest of the
    # window. The 2h grid remains the backstop, exactly as it was before this job existed.
    for ccy, day in open_now.items():
        _late_session_served[ccy] = day
    log.info("portfolio_late_session_fill_pass", venues=sorted(unserved))
    ok = job_portfolio_scan(cfg)     # serialized via get_portfolio_lock — safe alongside the 2h grid
    if ok is False:
        # The scan did not run to the end (dead history farm, or it raised). The window is still
        # open, so give it back to the sub-grid: the next 5-min tick retries — on the fresh session
        # when the farm was the cause — instead of writing the venue off for the day.
        _unlatch_late_session(unserved)


def _unlatch_late_session(venues) -> None:
    for ccy in venues:
        _late_session_served.pop(ccy, None)
    log.warning("portfolio_late_session_fill_unlatched", venues=sorted(venues))


def job_portfolio_fx_treasury(cfg: PortfolioConfig):
    """Close any standing non-base foreign-currency debit (FX margin loan) on the portfolio account,
    so we don't pay borrow interest on a CAD/GBP/etc. balance. No-op unless enabled; dry-run by default."""
    if not cfg.enabled:
        return
    with get_portfolio_lock():
        try:
            ib = get_portfolio_ib()
            PortfolioBuyer(ib, cfg).manage_fx_treasury()
        except Exception as e:
            log.error("portfolio_fx_treasury_job_error", error=str(e))


def job_portfolio_update_prices(cfg: PortfolioConfig):
    """Update holdings with current market prices."""

    if not cfg.enabled:
        return

    with get_portfolio_lock():
        try:
            ib = get_portfolio_ib()
            buyer = PortfolioBuyer(ib, cfg)
            buyer.update_holdings_prices()
            log.info("portfolio_prices_updated")
            # Refresh cached account data for dashboard
            try:
                from src.portfolio.connection import refresh_portfolio_account_cache_from
                refresh_portfolio_account_cache_from(ib)
            except Exception:
                pass
        except Exception as e:
            log.error("portfolio_price_update_error", error=str(e))


def job_portfolio_update_metrics(cfg: PortfolioConfig):
    """Update watchlist metrics (SMA, RSI, discount) independently from buy scan."""

    if not cfg.enabled:
        return

    try:
        with get_portfolio_lock():
            ib = get_portfolio_ib()
            buyer = PortfolioBuyer(ib, cfg)
        # Order matters: fetch fresh metrics FIRST, then recalc composite.
        # Previous order (recalc then fetch) left newly-added stocks with
        # composite=0 because recalc skips stocks with NULL discount/rsi,
        # and fresh metrics arriving after recalc triggered no second recalc.
        # update_watchlist_metrics makes blocking IBKR calls — must NOT hold portfolio lock
        # Each internal IBKR call acquires the lock itself via _ensure_event_loop
        buyer.update_watchlist_metrics()
        # recalc_scores_from_db is DB-only — uses the now-fresh metrics
        buyer.recalc_scores_from_db()
    except Exception as e:
        log.error("portfolio_metrics_update_error", error=str(e))






def _assess_structural_risks():
    """
    Ask the screener's AI model to reassess structural risks for all current watchlist symbols.
    Rewrites config/structural_risks.yaml completely.
    Called monthly after screener phase 2.
    Processes in batches of 40 to stay within token limits.
    """
    import requests, json, yaml
    from pathlib import Path
    from src.core.config import get_settings
    from src.core.database import get_db
    from src.portfolio.models import PortfolioWatchlist

    with get_db() as db:
        watchlist = db.query(PortfolioWatchlist).all()

    if not watchlist:
        return

    symbols_info = [
        {"symbol": w.symbol, "name": w.name or w.symbol, "sector": w.sector or "", "tier": w.tier or "growth"}
        for w in watchlist
    ]

    risk_keys = ["ai_disruption", "regulatory", "geopolitical", "single_product", "profitability"]
    ant_key = get_settings().raw.get("anthropic", {}).get("api_key", "")
    if not ant_key:
        log.warning("structural_risks_no_api_key")
        return

    def _call_claude(batch):
        prompt_lines = [
            "You are a structural risk analyst for a long-term equity portfolio. Be conservative and specific.",
            "",
            "For each stock, assess ONLY risks that are material, specific, and well-documented.",
            "The strong default is NO risk (omit the key entirely). Only flag what is genuinely notable.",
            "",
            "Risk categories and what qualifies:",
            "  ai_disruption: AI/LLMs directly threaten the CORE business model. Not 'AI is changing everything' — only flag if the primary revenue stream is being replaced by AI (e.g. UiPath RPA replaced by agents, search replaced by AI answers).",
            "  regulatory: Active, specific antitrust case, pricing regulation, or policy risk. Not general 'regulation exists'.",
            "  geopolitical: Meaningful China/Taiwan manufacturing exposure, sanctions risk, or revenue concentration in politically unstable markets.",
            "  single_product: >50% revenue from one product or one customer. Not just 'they have a flagship product'.",
            "  profitability: Currently unprofitable with significant cash burn. Profitable companies never get this flag.",
            "",
            "Levels:",
            "  low = minor background risk, worth noting",
            "  medium = real, manageable risk investors should know about",
            "  high = severe or near-term existential risk",
            "",
            "Rules:",
            "  - Stable dividend stocks, diversified industrials, banks, utilities: almost always empty {}",
            "  - Blue chip tech (MSFT, GOOG, AMZN): at most 1-2 flags, never all five",
            "  - Pre-revenue biotech/deeptech: profitability: high is appropriate",
            "  - Chinese stocks: geopolitical: medium or high is appropriate",
            "  - If unsure, use 'low' not 'medium'. If very unsure, omit entirely.",
            "",
            "Return a JSON object. Each key is the stock symbol.",
            "Value is an object with ONLY the risk keys that apply (non-none). Omit keys with no risk.",
            "If no material risks: return {} for that stock.",
            "Return raw JSON only — no markdown, no explanation.",
            "",
            "Stocks:",
            json.dumps(batch, indent=2),
        ]
        # Same entry point as the screener's other AI calls (tools/screen_universe.py), so this
        # job follows the one model switch (SCREENER_AI_PROFILE) instead of pinning its own. It
        # used to POST to claude-sonnet-4-6 and read content[0].text — on a current model the
        # first block is thinking, not the answer, and a non-streaming request behind a 60s
        # timeout cannot wait for it. The helper streams, reads the answer by block type and
        # falls back to the previously approved model if the active one fails. No web search:
        # these are judgement flags on names we already hold data for, 40 per batch.
        from tools.screen_universe import _anthropic_messages
        text = _anthropic_messages("\n".join(prompt_lines), max_tokens=4000,
                                   label="structural risks").strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        return json.loads(text.strip())

    # Process in batches of 40
    valid_levels = {"low", "medium", "high"}
    clean = {}
    batch_size = 40
    for i in range(0, len(symbols_info), batch_size):
        batch = symbols_info[i:i + batch_size]
        try:
            result = _call_claude(batch)
            for sym, flags in result.items():
                if not isinstance(flags, dict):
                    clean[sym] = {}
                    continue
                # Only keep valid non-none values
                filtered = {k: v for k, v in flags.items() if k in risk_keys and v in valid_levels}
                clean[sym] = filtered
            log.info("structural_risks_batch_done", batch=i // batch_size + 1, symbols=len(result))
        except Exception as e:
            log.warning("structural_risks_batch_failed", batch=i // batch_size + 1, error=str(e))

    if not clean:
        log.warning("structural_risks_no_results")
        return

    yaml_path = Path("config/structural_risks.yaml")
    header = (
        "# ============================================================\n"
        "# Structural Risk Flags — auto-generated monthly by screener\n"
        "# ============================================================\n"
        "# Risk levels: none, low, medium, high\n"
        "# Penalty: none=0, low=5, medium=10, high=20\n"
        "# ============================================================\n\n"
    )
    yaml_path.write_text(header + yaml.dump(clean, default_flow_style=False, sort_keys=True))
    log.info("structural_risks_yaml_written", symbols=len(clean))

    # Apply to DB
    _RISK_PENALTY = {"none": 0, "low": 1, "medium": 2, "high": 3}
    from src.core.database import get_engine
    from sqlalchemy import text as _text
    engine = get_engine()
    updated = 0
    with engine.connect() as conn:
        for sym, flags in clean.items():
            total = sum(_RISK_PENALTY.get(flags.get(k, "none"), 0) for k in risk_keys)
            result = conn.execute(_text(
                "UPDATE portfolio_watchlist SET "
                "risk_ai_disruption = :ai, risk_regulatory = :reg, "
                "risk_geopolitical = :geo, risk_single_product = :prod, "
                "risk_profitability = :prof, risk_total_penalty = :penalty "
                "WHERE symbol = :symbol"
            ), {"ai": flags.get("ai_disruption", "none"), "reg": flags.get("regulatory", "none"),
                "geo": flags.get("geopolitical", "none"), "prod": flags.get("single_product", "none"),
                "prof": flags.get("profitability", "none"), "penalty": total, "symbol": sym})
            if result.rowcount > 0:
                updated += 1
        conn.commit()
    log.info("structural_risks_db_updated", updated=updated)


def job_portfolio_monthly_screen(cfg: PortfolioConfig):
    """
    Monthly screener — first Monday of each month, 17:05 US/Eastern (see portfolio_rescreen in
    src/scheduler/jobs.py). Sets the Screener-page running flag for its whole duration so a
    scheduled run shows on the page exactly like a manual Run-now.

    Four phases:
      1. Screen global universe → update screened_universe.yaml + options_universe.yaml
      2. Diff against current watchlist → add new stocks, flag removals
         (never remove stocks with open positions — mark as pending_removal instead)
      3. Review existing holdings → CC suggestions, sell suggestions, reclassification
      4. Send alert with summary

    CRITICAL: sell/reduce/CC suggestions are NEVER auto-executed.
    They always require manual approval via dashboard.
    Breakthrough tier: always manual regardless of auto mode setting.
    """

    if not cfg.enabled:
        return

    from src.portfolio.screener_flag import set_running_flag, clear_running_flag
    set_running_flag()
    try:
        try:
            _job_portfolio_monthly_screen(cfg)
        except _RetryAfterReconnect as r:
            # The connection answered nothing (2026-10-05: a thread bound to the loop of a
            # connection the Sunday gateway restart had replaced). Rebind, reconnect, try once
            # more — outside the lock, which the first attempt has released.
            log.warning("portfolio_monthly_screen_broker_not_answering", error=str(r),
                        action="reconnecting portfolio IBKR and retrying the screen once")
            try:
                reconnect_portfolio()
            except Exception as e:
                log.error("portfolio_monthly_screen_reconnect_failed", error=str(e))
            _job_portfolio_monthly_screen(cfg, attempt=2)
    finally:
        clear_running_flag()


class _RetryAfterReconnect(Exception):
    """First screen attempt found the broker connection not answering; the wrapper reconnects
    and runs the screen once more. Never raised on the second attempt."""


def _broker_not_answering(e: BaseException) -> bool:
    return type(e).__name__ == "BrokerNotAnswering"


def _job_portfolio_monthly_screen(cfg: PortfolioConfig, attempt: int = 1):
    # Bind this thread to the connection's CURRENT event loop before the first broker call.
    # A pool thread keeps whatever loop it was last bound to; after a reconnect that loop is dead
    # and every request from it times out (the whole 2026-10-05 screen, 579 names, 2h45m).
    _ensure_event_loop()
    with get_portfolio_lock():
        log.info("portfolio_monthly_screen_started", attempt=attempt,
                 date=datetime.utcnow().strftime("%Y-%m-%d"))

        # Per-run archive (src/portfolio/screener_runs.py): before-snapshot now, results as soon
        # as the screener returns, status at the end. Never allowed to stop the screen.
        _run_dir = None
        try:
            from src.portfolio import screener_runs as _sr
            _run_dir = _sr.start_run()
        except Exception as _e_sr:
            log.warning("screener_run_archive_start_failed", error=str(_e_sr))

        try:
            ib = get_portfolio_ib()

            # ══════════════════════════════════════════════════════
            # PHASE 1: Screen universe
            # ══════════════════════════════════════════════════════
            from tools.screen_universe import (
                UniverseScreener, write_screened_universe, write_options_universe,
                substitute_us_twins,
            )
            from pathlib import Path

            regions = [r.strip() for r in cfg.rescreen_regions.split(",") if r.strip()] or None

            screener = UniverseScreener(ib)
            # NLV-gated options universe: widen as the account grows so a higher
            # deployment cap diversifies across more names rather than stacking
            # (50 <$2M, 60 $2-4M, 75 >=$4M). Breakthrough names stay eligible —
            # the options universe ranks portfolio_universe by options_score, which
            # already includes breakthrough. Inert at the current NLV (stays 50).
            from src.portfolio.connection import get_cached_portfolio_account
            _nlv = (get_cached_portfolio_account() or {}).get("nlv", 0) or 0
            # 2026-12-02 (Rain): the options pool is every gate-passer, not a slice of the 100 — the
            # options-side quality filter does the cutting. options_pool_count 0 = no cut.
            _opts_count = int(getattr(cfg, "options_pool_count", 0) or 0)
            log.info("options_universe_pool", nlv=round(_nlv), options_pool_count=_opts_count or "all")
            portfolio_universe, options_universe, all_scores = screener.screen_all(
                regions=regions,
                min_market_cap=cfg.rescreen_min_market_cap,
                growth_count=cfg.tier_count_growth,
                dividend_count=cfg.tier_count_dividend,
                breakthrough_count=cfg.tier_count_breakthrough,
                options_count=_opts_count,
                durability_protect_count=getattr(cfg, "tier_count_durability_picks", 5),
                permanent_members=[m.model_dump() for m in (getattr(cfg, "permanent_members", None) or [])],
            )
            if _run_dir is not None:
                try:
                    _sr.save_results(_run_dir, screener, portfolio_universe, options_universe, all_scores)
                except Exception as _e_sr:
                    log.warning("screener_run_archive_results_failed", error=str(_e_sr))

            # Guard: if screener returned 0 stocks, abort — do not overwrite files
            if len(portfolio_universe) == 0:
                log.error("portfolio_monthly_screen_empty_results",
                          msg="Screener returned 0 stocks — aborting to preserve existing universe")
                raise RuntimeError(
                    "Screener returned 0 stocks globally — see the per-name errors in the console log. "
                    "Existing universe preserved."
                )
            # Guard: a COLLAPSED screen must not overwrite a healthy universe either. 2026-11-02:
            # the broker refused every fundamentals request (TWS API 10.47 de-supported them), the
            # price request died with it, 561 names "failed" the market-cap floor and a 32-name
            # universe was written over 128 — 36 watchlist names deleted, 69 holdings flagged for
            # removal, the options universe cut to 27. Below 60% of the previous count (and never
            # below 40 names) the run stops here with the files and the watchlist untouched.
            try:
                from src.core.database import get_db as _get_db
                from src.portfolio.models import PortfolioWatchlist as _PW
                with _get_db() as _db:
                    _prev_n = int(_db.query(_PW).count())
            except Exception:
                _prev_n = 0
            _floor_n = max(40, int(0.6 * _prev_n))
            if len(portfolio_universe) < _floor_n:
                log.error("portfolio_monthly_screen_collapsed", screened=len(portfolio_universe),
                          previous=_prev_n, floor=_floor_n)
                raise RuntimeError(
                    f"Screener returned only {len(portfolio_universe)} stocks against a universe of "
                    f"{_prev_n} (floor {_floor_n}) — aborting to preserve the existing universe. "
                    "Check the console log for broker refusals (Error 10358 = fundamentals "
                    "de-supported) or missing prices."
                )

            # Write output files
            write_screened_universe(
                portfolio_universe,
                Path("config/screened_universe.yaml"),
            )
            # Reroute foreign names whose native option venue doesn't fill
            # (Montréal/CDE, TSEJ, SEHK, NSE, ASX) to their US-listed twin
            # before persisting — Amsterdam (AEB) and London (LSE) stay native.
            substitute_us_twins(options_universe, ib)
            write_options_universe(
                options_universe,
                Path("config/options_universe.yaml"),
            )

            # Invalidate options universe cache so trader picks up new universe
            from src.core.config import get_options_universe
            get_options_universe.cache_clear()

            new_symbols = {s.symbol for s in portfolio_universe}
            new_tiers = {s.symbol: s.tier for s in portfolio_universe}

            log.info("portfolio_monthly_screen_phase1_done",
                     portfolio=len(portfolio_universe),
                     options=len(options_universe))

            # ══════════════════════════════════════════════════════
            # PHASE 2: Diff watchlist — add new, flag removals
            # ══════════════════════════════════════════════════════
            from src.core.database import get_db
            from src.portfolio.models import PortfolioWatchlist, PortfolioHolding
            from src.portfolio.permanent import (PERMANENT_RATIONALE_PREFIX as _PERM_PREFIX,
                                                 is_permanent_rationale as _is_perm_rationale,
                                                 permanent_symbols)

            added = []
            flagged_removal = []

            with get_db() as db:
                # Get current watchlist symbols
                current_watchlist = {
                    w.symbol: w
                    for w in db.query(PortfolioWatchlist).all()
                }

                # Get symbols with open positions
                open_positions = {
                    h.symbol
                    for h in db.query(PortfolioHolding).filter(
                        PortfolioHolding.shares > 0
                    ).all()
                }

                reclassified = []

                # Add new stocks from screener
                for score in portfolio_universe:
                    # Collapse share-class aliases (GOOGL -> GOOG) at the DB boundary so the
                    # same company can never get a second watchlist row under another ticker.
                    sym = canonical_symbol(score.symbol)
                    # breakthrough stored as tier="breakthrough", category="growth"
                    # (category only has growth/dividend for legacy compat)
                    new_category = "dividend" if score.tier == "dividend" else "growth"
                    # Re-fetch from DB to avoid stale dict on repeated runs
                    existing_wl = db.query(PortfolioWatchlist).filter(
                        PortfolioWatchlist.symbol == sym
                    ).first()
                    if existing_wl is None:
                        db.add(PortfolioWatchlist(
                            symbol=sym,
                            name=score.name,
                            exchange=score.exchange,
                            currency=score.currency,
                            sector=score.sector,
                            tier=score.tier,
                            rationale=(score.rationale if score.tier == "breakthrough"
                                       else (f"{_PERM_PREFIX}{score.durability_note}" if getattr(score, "permanent_member", False)
                                             else f"Durability pick — {score.durability_note}" if getattr(score, "durability_pick", False) else None)),
                            durability_score=getattr(score, "durability_score", None),
                            durability_pick=bool(getattr(score, "durability_pick", False)),
                            growth_score=score.growth_score,
                            valuation_score=score.valuation_score,
                            quality_score=score.quality_score,
                            forward_growth_score=score.forward_growth_score,
                            fundamentals_complete=score.fundamentals_complete,
                            dividend_total_return_score=score.dividend_total_return_score if score.tier == "dividend" else None,
                            category=new_category,
                            screened_at=datetime.utcnow(),
                            first_seen_at=datetime.utcnow(),
                        ))
                        added.append(sym)
                    else:
                        # Update scores for existing watchlist entries
                        w = existing_wl if existing_wl is not None else current_watchlist.get(sym)
                        if w is None:
                            continue
                        # Detect reclassification
                        old_tier = w.tier or w.category or "growth"
                        if old_tier != score.tier:
                            reclassified.append({
                                "symbol": sym,
                                "from_tier": old_tier,
                                "to_tier": score.tier,
                                "reason": f"Screener reclassified from {old_tier} to {score.tier}",
                            })
                            w.tier = score.tier
                            w.category = new_category
                        # Update rationale for breakthrough stocks
                        if score.tier == "breakthrough" and score.rationale:
                            w.rationale = score.rationale
                        # Durability index + the five protected growth slots — re-derived every
                        # screen, so a row that lost its slot is un-flagged here (never left stale).
                        w.durability_score = getattr(score, "durability_score", None)
                        _was_pick = bool(getattr(w, "durability_pick", False))
                        w.durability_pick = bool(getattr(score, "durability_pick", False))
                        if getattr(score, "permanent_member", False):
                            w.rationale = f"{_PERM_PREFIX}{getattr(score, 'durability_note', '')}"
                        elif w.durability_pick:
                            w.rationale = f"Durability pick — {getattr(score, 'durability_note', '')}"
                        elif _was_pick and ((w.rationale or "").startswith("Durability pick")
                                            or _is_perm_rationale(w.rationale)):
                            w.rationale = None
                        w.growth_score = score.growth_score
                        w.valuation_score = score.valuation_score
                        w.quality_score = score.quality_score
                        w.forward_growth_score = score.forward_growth_score
                        w.fundamentals_complete = score.fundamentals_complete
                        w.dividend_total_return_score = score.dividend_total_return_score if score.tier == "dividend" else None
                        w.screened_at = datetime.utcnow()
                        # Clear pending_removal if stock re-qualifies
                        if w.pending_removal:
                            w.pending_removal = False
                            w.pending_removal_reason = None

                # WHY each name fell out, where the screen recorded it (growth gate, size ceiling).
                # Stored on the watchlist row so the dashboard can show it and the monthly review
                # can raise a sell card on the screen's own verdict.
                from src.portfolio import growth_gate as _gg_reason
                _why_dropped: dict = {}
                for _r in getattr(screener, "_rejects", []) or []:
                    if _r.get("category") == "growth_gate":
                        _why_dropped[_r.get("symbol")] = _gg_reason.removal_reason(_r)
                    elif _r.get("category") == "market_cap_ceiling":
                        _why_dropped.setdefault(_r.get("symbol"), f"size ceiling: {_r.get('detail') or ''}".strip())

                # Names the IPO rider handed over recently: the screen has not had them in its pool,
                # so "not selected" is not a verdict. Keep them — unless the screen DID score and
                # reject them (growth gate / size ceiling), which is a verdict.
                try:
                    from src.ipo.models import handoff_protected_symbols
                    _ipo_protected = handoff_protected_symbols(db) - set(_why_dropped)
                except Exception as e:
                    log.warning("ipo_handoff_protect_failed", error=str(e))
                    _ipo_protected = set()

                # Permanent members (src/portfolio/permanent.py): never deleted, never flagged — a run
                # that could not score one keeps the row as it is (the buyer re-creates it anyway).
                _perm_syms = permanent_symbols(getattr(cfg, "permanent_members", None) or [])

                # Flag stocks no longer in screener results
                for sym, wl_entry in current_watchlist.items():
                    if sym not in new_symbols:
                        if sym in _perm_syms:
                            log.info("monthly_screen_kept_permanent_member", symbol=sym)
                            if getattr(wl_entry, "pending_removal", False):
                                wl_entry.pending_removal = False
                                wl_entry.pending_removal_reason = None
                            wl_entry.durability_pick = True
                            continue
                        if sym in _ipo_protected and sym not in open_positions:
                            log.info("monthly_screen_kept_ipo_handoff", symbol=sym)
                            continue
                        if sym in open_positions:
                            # Cannot remove — open position exists
                            if hasattr(wl_entry, "pending_removal"):
                                wl_entry.pending_removal = True
                                _why = _why_dropped.get(sym)
                                wl_entry.pending_removal_reason = (
                                    "No longer in screened universe"
                                    + (f" — {_why}. " if _why else ". ")
                                    + "Pending removal — open position exists."
                                )
                            flagged_removal.append(sym)
                        else:
                            # Safe to remove — no open position
                            db.delete(wl_entry)
                            flagged_removal.append(sym)

                # ── Phase 2b: refresh scores for held holdings not in top-100 ──
                # Stocks held with open positions that fell off the new universe
                # would otherwise keep stale scores. Refresh from all_scores when
                # the screener has data, else compute fresh via _score_stock.
                all_scores_by_sym = {s.symbol: s for s in all_scores}
                refreshed_from_pool = 0
                refreshed_via_live = 0

                for sym in open_positions:
                    if sym in new_symbols:
                        continue  # already updated by main Phase 2 loop
                    wl_entry = current_watchlist.get(sym)
                    if wl_entry is None:
                        continue

                    if sym in all_scores_by_sym:
                        # Cheap path — screener already scored this
                        score = all_scores_by_sym[sym]
                        wl_entry.growth_score = score.growth_score
                        wl_entry.valuation_score = score.valuation_score
                        wl_entry.quality_score = score.quality_score
                        wl_entry.forward_growth_score = score.forward_growth_score
                        wl_entry.fundamentals_complete = score.fundamentals_complete
                        wl_entry.dividend_total_return_score = (
                            score.dividend_total_return_score
                            if wl_entry.tier == "dividend"
                            else None
                        )
                        wl_entry.screened_at = datetime.utcnow()
                        refreshed_from_pool += 1
                    else:
                        # Off-pool held stock — needs explicit live scoring
                        try:
                            score = screener._score_stock(
                                sym,
                                wl_entry.exchange or "SMART",
                                wl_entry.currency or "USD",
                            )
                            if score is not None:
                                wl_entry.growth_score = score.growth_score
                                wl_entry.valuation_score = score.valuation_score
                                wl_entry.quality_score = score.quality_score
                                wl_entry.forward_growth_score = score.forward_growth_score
                                wl_entry.fundamentals_complete = score.fundamentals_complete
                                wl_entry.dividend_total_return_score = (
                                    score.dividend_total_return_score
                                    if wl_entry.tier == "dividend"
                                    else None
                                )
                                wl_entry.screened_at = datetime.utcnow()
                                refreshed_via_live += 1
                        except Exception as e:
                            log.warning("phase2b_score_failed", symbol=sym, error=str(e))

                log.info("portfolio_monthly_screen_phase2b_done",
                         refreshed_from_pool=refreshed_from_pool,
                         refreshed_via_live=refreshed_via_live,
                         total_refreshed=refreshed_from_pool + refreshed_via_live)

            log.info("portfolio_monthly_screen_phase2_done",
                     added=len(added),
                     flagged_removal=len(flagged_removal))


            # ══════════════════════════════════════════════════════
            # PHASE 2.5: Reassess structural risks for full watchlist
            # ══════════════════════════════════════════════════════
            try:
                _assess_structural_risks()
                log.info('portfolio_monthly_screen_risks_done')
            except Exception as e:
                log.warning('portfolio_monthly_screen_risks_failed', error=str(e))

            # ══════════════════════════════════════════════════════
            # PHASE 3: Holdings review runs as separate job (job_portfolio_monthly_review)
            # Scheduled the night after this screener — 17:05 ET, Tuesday after the first Monday
            # ══════════════════════════════════════════════════════
            log.info("portfolio_monthly_screen_phase3_skipped",
                     reason="holdings review is now a separate scheduled job")

            # ══════════════════════════════════════════════════════
            # PHASE 4: Alert
            # ══════════════════════════════════════════════════════
            _send_monthly_screen_alert(
                len(portfolio_universe),
                added,
                flagged_removal,
                [],
            )

            # ══════════════════════════════════════════════════════
            # Write run log for Screener page
            # ══════════════════════════════════════════════════════
            import json as _json
            from pathlib import Path as _Path
            _log_path = _Path("data/screener_last_run.json")
            _log_path.parent.mkdir(parents=True, exist_ok=True)
            # Breakthrough-scan visibility: what the AI proposed, what made the tier, and what was
            # dropped (with the stage — qualify/fundamentals vs. the eligibility gate — and reason).
            _ELIG_STAGE = {"etf", "market_cap_floor", "reverse_split"}
            _bt_scan = {
                "proposed": getattr(screener, "_breakthrough_proposed", []),
                "accepted": sorted(s.symbol for s in portfolio_universe if s.tier == "breakthrough"),
                # v2 rules: breakthrough names whose financials earned them a place in the
                # growth tier this run (moved there, not dropped).
                "graduated": getattr(screener, "_breakthrough_graduated", []),
                "dropped": [
                    {"symbol": r.get("symbol"),
                     "stage": "eligibility" if r.get("category") in _ELIG_STAGE else "qualify/fundamentals",
                     "reason": r.get("category"),
                     "detail": r.get("detail")}
                    for r in getattr(screener, "_rejects", [])
                    if r.get("tier") == "breakthrough"
                ],
            }
            # Growth-gate visibility: which candidates the entry gate (durable growth + quality,
            # src/portfolio/growth_gate.py) kept OUT of the growth tier and why, held names first.
            # A tier that runs short of its nominal size shows up here as slots_filled < slots.
            from src.portfolio import growth_gate as _gg
            _gate_rejects = [r for r in getattr(screener, "_rejects", [])
                             if r.get("category") == "growth_gate"]
            _growth_gate = {
                "growth_floor_pct": _gg.GROWTH_FLOOR_PCT,
                "quality_floor": _gg.QUALITY_FLOOR,
                "slots_filled": sum(1 for s in portfolio_universe if s.tier == "growth"),
                "rejected": sorted(
                    ({"symbol": r.get("symbol"), "held": r.get("symbol") in open_positions,
                      "score": r.get("score"), "durable_growth_pct": r.get("durable_growth_pct"),
                      "quality": r.get("quality"), "reason": r.get("detail"),
                      "substance": "; ".join(r.get("quality_failures") or [])}
                     for r in _gate_rejects),
                    key=lambda d: (not d["held"], -(d["score"] or 0))),
            }
            _log_path.write_text(_json.dumps({
                "status": "success",
                "run_date": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                "stocks_screened": len(portfolio_universe),
                "added": [
                    {
                        "symbol": s.symbol,
                        "name": s.name,
                        "tier": s.tier,
                        "megatrend": s.megatrend if s.tier == "breakthrough" else "",
                        "rationale": s.rationale if s.tier == "breakthrough" else "",
                    }
                    for s in portfolio_universe if s.symbol in added
                ],
                "removed": [
                    sym for sym in flagged_removal
                    if sym not in open_positions
                ],
                "flagged_removal": flagged_removal,
                "reclassified": reclassified,
                "breakthrough_scan": _bt_scan,
                "growth_gate": _growth_gate,
                # Durability picks: what the discovery call proposed, what passed the durable gate,
                # the five protected names and the ordinary members they displaced.
                "durability": getattr(screener, "_durability", {}),
                # Permanent members: hand-pinned names kept in the growth tier (and who made room).
                "permanent": getattr(screener, "_permanent", {}),
                # Ranked candidate lists per tier — the portfolio page's soft/hard drop-out rule.
                "tier_rankings": getattr(screener, "_tier_rankings", {}),
                "suggestions_created": [],
            }, indent=2))

            log.info("portfolio_monthly_screen_done",
                     screened=len(portfolio_universe),
                     added=len(added),
                     flagged=len(flagged_removal),
                     suggestions=0)
            if _run_dir is not None:
                try:
                    _sr.finish_run(_run_dir, "success")
                except Exception as _e_sr:
                    log.warning("screener_run_archive_finish_failed", error=str(_e_sr))

        except Exception as e:
            if _run_dir is not None:
                try:
                    _sr.finish_run(_run_dir, "retry" if (_broker_not_answering(e) and attempt == 1)
                                   else "error", error=str(e))
                except Exception as _e_sr:
                    log.warning("screener_run_archive_finish_failed", error=str(_e_sr))
            if _broker_not_answering(e) and attempt == 1:
                raise _RetryAfterReconnect(str(e)) from e      # wrapper reconnects and retries
            import traceback
            log.error("portfolio_monthly_screen_error", error=str(e), traceback=traceback.format_exc())
            import json as _json
            from pathlib import Path as _Path
            _log_path = _Path("data/screener_last_run.json")
            _log_path.parent.mkdir(parents=True, exist_ok=True)
            _log_path.write_text(_json.dumps({
                "status": "error",
                "run_date": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
                "error": str(e),
            }, indent=2))
            try:
                from src.core.alerts import get_alert_manager
                get_alert_manager().critical(
                    "Monthly Screener FAILED",
                    f"Error: {str(e)}\nManual intervention required."
                )
            except Exception:
                pass


# Keep old name as alias for backward compatibility during transition
job_portfolio_annual_rescreen = job_portfolio_monthly_screen

def job_portfolio_monthly_review(cfg: PortfolioConfig):
    """
    Monthly holdings review — runs 17:05 ET on the Tuesday after the first Monday,
    i.e. the night after job_portfolio_monthly_screen, whose universe files it reads.

    For each holding, independently evaluates two actions:
      1. CC harvesting: sell OTM covered call (delta 0.15-0.20, 45-90 DTE)
         if annualized premium yield > 8%. Income, not an exit.
         Only for dividend and growth tiers (not breakthrough).
      2. Trailing stop: attach 5% trailing stop if fundamentals deteriorating
         or stock dropped off screened universe.

    CC and trailing stop are NOT mutually exclusive — both can run simultaneously.
    CC harvests income on the upside; trailing stop protects on the downside.

    suggestion_mode=True  → both go to dashboard for manual approval
    suggestion_mode=False → CC submitted to IBKR directly, trailing stop activates
    """
    if not cfg.enabled:
        return

    _ensure_event_loop()        # see _job_portfolio_monthly_screen — a stale loop times out every call
    with get_portfolio_lock():
        log.info("portfolio_monthly_review_started",
                 date=datetime.utcnow().strftime("%Y-%m-%d"))
        try:
            ib = get_portfolio_ib()
            _review_existing_holdings_monthly(ib, cfg, _get_current_screened_symbols(), _get_current_screened_tiers())
            log.info("portfolio_monthly_review_done")
        except Exception as e:
            log.error("portfolio_monthly_review_error", error=str(e))


def _get_current_screened_symbols() -> set:
    """Get the set of symbols currently in the screened universe (DB)."""
    from src.core.database import get_db
    from src.portfolio.models import PortfolioWatchlist
    with get_db() as db:
        return {w.symbol for w in db.query(PortfolioWatchlist).all()}


def _get_current_screened_tiers() -> dict:
    """Get symbol -> tier mapping from current screened universe (DB)."""
    from src.core.database import get_db
    from src.portfolio.models import PortfolioWatchlist
    with get_db() as db:
        return {w.symbol: (w.tier or "growth") for w in db.query(PortfolioWatchlist).all()}





def _get_chronos_trend(symbol):
    """Chronos 10-day trend ("up"/"down"/"flat") for exit-card suppression, or None.
    None (= no suppression) unless portfolio.chronos_guard_enabled is on — the forecast
    is stored nightly regardless, this only decides whether the review ACTS on it."""
    try:
        from src.core.config import get_settings
        if not getattr(get_settings().portfolio, "chronos_guard_enabled", False):
            return None
        from src.portfolio.forecaster import latest_forecast
        fc = latest_forecast(symbol)
        if fc: return fc.trend
    except Exception: pass
    return None

def _review_existing_holdings(
    ib: IB,
    cfg: PortfolioConfig,
    new_watchlist_symbols: set[str],
) -> list[dict]:
    """
    Review all existing portfolio holdings and create suggestions for:
      - SELL: stock dropped off new watchlist AND has poor fundamentals
      - REDUCE: overweight position (>12% of portfolio) or deteriorating trend
      - SELL COVERED CALL: stock above SMA, not growing, harvest premium

    CRITICAL: All suggestions are created as "pending" with source="rescreen".
    They are NEVER auto-executed. Manual approval required.

    Returns list of suggestion summaries for the alert.
    """
    from src.core.database import get_db
    from src.portfolio.models import PortfolioHolding
    from src.core.suggestions import create_suggestion
    from src.portfolio.connection import get_portfolio_stock_price as get_stock_price

    suggestions = []

    with get_db() as db:
        holdings = db.query(PortfolioHolding).filter(
            PortfolioHolding.shares > 0
        ).all()

        if not holdings:
            return suggestions

        # Calculate portfolio totals
        total_value = sum(h.market_value or h.total_invested or 0 for h in holdings)
        if total_value <= 0:
            return suggestions

    # Analyze each holding
    for holding in holdings:
        symbol = holding.symbol
        # The cash-yield PARK ETF (XEON) is a parked cash reserve, not a compounder position — never
        # review it as an over-concentrated / dropped holding (it's legitimately ~all of the book when
        # deployment is mid-DCA). Its share falls naturally as cash redeploys into real names.
        if getattr(cfg, "cash_yield_symbol", None) and symbol == cfg.cash_yield_symbol:
            continue
        shares = holding.shares
        avg_cost = holding.avg_cost
        market_value = holding.market_value or (shares * (holding.current_price or avg_cost))
        position_pct = market_value / total_value if total_value > 0 else 0
        pnl_pct = holding.unrealized_pnl_pct or 0
        tier = holding.tier

        # Get fresh price data
        try:
            current_price = get_stock_price(
                symbol,
                exchange=holding.exchange or "SMART",
                currency=holding.currency or "USD",
            )
        except Exception:
            current_price = holding.current_price

        if not current_price or current_price <= 0:
            continue

        # Get SMA for trend analysis
        sma_200 = None
        try:
            from src.portfolio.analyzer import PortfolioAnalyzer
            analyzer = PortfolioAnalyzer(ib)
            analysis = analyzer.analyze_stock(
                symbol,
                holding.exchange or "SMART",
                holding.currency or "USD",
                tier=tier,
            )
            if analysis:
                sma_200 = analysis.sma_200
        except Exception:
            pass

        pct_vs_sma = 0
        if sma_200 and sma_200 > 0:
            pct_vs_sma = ((current_price - sma_200) / sma_200) * 100

        # ── Decision logic ──

        # 1. SELL: Dropped off watchlist + losing money + below SMA
        dropped_off = symbol not in new_watchlist_symbols
        if dropped_off and pnl_pct < -10 and pct_vs_sma < -10:
            rationale = (
                f"ANNUAL REVIEW: {symbol} dropped off new watchlist. "
                f"P&L: {pnl_pct:+.1f}%, price {pct_vs_sma:+.1f}% vs SMA. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, "
                f"now ${current_price:.2f}. "
                f"Consider selling — fundamentals no longer qualify."
            )
            _cu=_get_chronos_trend(symbol)=="up"
            (not _cu) and create_suggestion(
                symbol=symbol,
                action="sell_stock_review",  # special action — requires manual execution
                quantity=shares,
                limit_price=round(current_price * 0.998, 2),
                source="rescreen",
                tier=tier,
                signal="annual_review_sell",
                trailing_stop_pct=0.05,
                trailing_peak_price=current_price,
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                rank=0,  # review suggestions don't have buy-ranks
                funding_source="n/a",
                expires_hours=720,  # 30 days to review
            )
            suggestions.append({
                "symbol": symbol, "action": "SELL",
                "reason": f"Dropped off watchlist, P&L {pnl_pct:+.1f}%",
            })
            continue

        # 2. REDUCE: Position >12% of portfolio (overconcentrated)
        if position_pct > 0.12:
            target_pct = 0.08  # reduce to 8%
            target_value = total_value * target_pct
            reduce_value = market_value - target_value
            reduce_shares = int(reduce_value / current_price)
            if reduce_shares > 0:
                rationale = (
                    f"ANNUAL REVIEW: {symbol} is {position_pct:.1%} of portfolio "
                    f"(above 12% concentration limit). "
                    f"Suggest reducing by {reduce_shares} shares to bring to ~8%. "
                    f"P&L: {pnl_pct:+.1f}%, current ${current_price:.2f}."
                )
                _cu=_get_chronos_trend(symbol)=="up"
                (not _cu) and create_suggestion(
                    symbol=symbol,
                    action="reduce_position_review",
                    quantity=reduce_shares,
                    limit_price=round(current_price * 0.998, 2),
                    source="rescreen",
                    tier=tier,
                    signal="annual_review_reduce",
                    rationale=rationale,
                    current_price=current_price,
                    sma_200=sma_200,
                    rank=0,
                    funding_source="n/a",
                    expires_hours=720,
                )
                suggestions.append({
                    "symbol": symbol, "action": "REDUCE",
                    "reason": f"Position {position_pct:.0%} > 12% limit",
                })
                continue

        # 3. SELL COVERED CALL: Stock well above SMA + in profit + not breakthrough tier
        # (Don't cap upside on breakthrough stocks — they're the moonshots)
        if (pct_vs_sma > 15 and pnl_pct > 20 and tier != "breakthrough"
                and shares >= 100):
            rationale = (
                f"ANNUAL REVIEW: {symbol} is {pct_vs_sma:+.1f}% above 200d SMA "
                f"and up {pnl_pct:+.1f}%. Consider selling covered call to "
                f"harvest premium while holding. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, "
                f"now ${current_price:.2f}."
            )
            create_suggestion(
                symbol=symbol,
                action="sell_covered_call_review",
                quantity=shares // 100,  # contracts = shares / 100
                source="rescreen",
                tier=tier,
                signal="annual_review_cc",
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                rank=0,
                funding_source="n/a",
                expires_hours=720,
            )
            suggestions.append({
                "symbol": symbol, "action": "SELL CC",
                "reason": f"+{pct_vs_sma:.0f}% above SMA, P&L +{pnl_pct:.0f}%",
            })
            continue

        # 4. SELL: Dropped off watchlist but still in profit — gentle suggestion
        if dropped_off and pnl_pct > 5:
            rationale = (
                f"ANNUAL REVIEW: {symbol} no longer in screened watchlist "
                f"but still profitable ({pnl_pct:+.1f}%). "
                f"Consider trimming or selling while in profit. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, "
                f"now ${current_price:.2f}."
            )
            _cu=_get_chronos_trend(symbol)=="up"
            (not _cu) and create_suggestion(
                symbol=symbol,
                action="sell_stock_review",
                quantity=shares,
                limit_price=round(current_price * 0.998, 2),
                source="rescreen",
                tier=tier,
                signal="annual_review_trim_profit",
                trailing_stop_pct=0.05,
                trailing_peak_price=current_price,
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                rank=0,
                funding_source="n/a",
                expires_hours=720,
            )
            suggestions.append({
                "symbol": symbol, "action": "CONSIDER SELL",
                "reason": f"Off watchlist but profitable ({pnl_pct:+.1f}%)",
            })

    return suggestions


def _send_rescreen_alert(stocks_screened: int, review_suggestions: list[dict]):
    """Send alert summarizing rescreen results and pending suggestions."""
    from src.core.alerts import get_alert_manager
    from src.core.suggestions import get_pending_suggestions

    alert = get_alert_manager()

    # Count all pending suggestions (both buy and review)
    pending = get_pending_suggestions()
    pending_count = len(pending)

    lines = [
        f"📋 Annual Portfolio Rescreen Complete",
        f"",
        f"Screened: {stocks_screened} stocks ($1B+ market cap)",
        f"Date: {datetime.utcnow().strftime('%Y-%m-%d')}",
    ]

    if review_suggestions:
        lines.append(f"")
        lines.append(f"⚠️ {len(review_suggestions)} holding review suggestions:")
        for s in review_suggestions[:10]:  # max 10 in alert
            lines.append(f"  • {s['symbol']}: {s['action']} — {s['reason']}")
        if len(review_suggestions) > 10:
            lines.append(f"  ... and {len(review_suggestions) - 10} more")

    if pending_count > 0:
        lines.append(f"")
        lines.append(f"🔔 {pending_count} total suggestions awaiting approval")
        lines.append(f"Review on dashboard → Approve or Reject each one")
    else:
        lines.append(f"")
        lines.append(f"✅ No actions needed — portfolio looks healthy")

    alert._send("\n".join(lines), priority="high", tags="clipboard")


def _fmp_matches_holding(symbol: str, name: str | None, currency: str | None,
                         exchange: str | None = None) -> bool:
    """Is the company FMP returns for `symbol` the company we hold?

    FMP is keyed by US ticker and tickers collide across markets: Verbund (VSE: VER) comes back
    as VEREIT, Inc. — a US REIT whose record shows a dividend cut, which the dividend health
    check would have turned into a sell card for an Austrian utility. A USD holding shares
    FMP's ticker space and is trusted as-is. A non-USD holding is trusted only when FMP's
    company name matches ours under the screener's strict same-issuer rule (Suncor on TSE and
    AstraZeneca on LSE resolve to their own US lines and pass). No profile, no name, or any
    doubt => False: the review makes no fundamentals-based suggestion for that holding."""
    if (currency or "USD").upper() == "USD":
        return True
    try:
        from src.portfolio.fmp import _get as _fmp_get_raw
        from tools.screen_universe import _same_company, fmp_symbol
        # Since 2026-11-03 FMP is asked by exchange-suffixed ticker (ASML.AS, 0700.HK ...), which
        # is unambiguous — a suffixed listing is trusted on the ticker, a name mismatch is logged.
        fsym = fmp_symbol(symbol, exchange, currency)
        prof = _fmp_get_raw("profile", fsym)
        fmp_name = (prof[0] or {}).get("companyName") if isinstance(prof, list) and prof else None
        same = bool(name and fmp_name and _same_company(name, fmp_name))
        ok = same or (fsym != str(symbol).upper() and bool(fmp_name))
        if fmp_name and not same:
            log.warning("monthly_review_fmp_identity_mismatch", symbol=symbol, fmp_symbol=fsym, held=name,
                        fmp=fmp_name, trusted=ok,
                        msg=("suffixed ticker trusted despite the name" if ok else
                             "FMP data is not this company — no fundamentals-based card"))
        return ok
    except Exception as e:
        log.warning("monthly_review_fmp_identity_check_failed", symbol=symbol, error=str(e))
        return False


def _broker_review_figures(ib, holding, symbol: str, current_price: float | None) -> dict:
    """The broker's own figures for one holding (revenue trend, dividend health, cash flow, net
    debt) — src/portfolio/ibkr_fundamentals.get_ibkr_review_fundamentals. Identity is certain:
    the contract is built from the holding's own listing, not looked up by ticker at a data
    provider. {} on any failure: the review then makes no fundamentals-based suggestion."""
    try:
        from src.portfolio.ibkr_fundamentals import get_ibkr_review_fundamentals
        contract = _broker_stock(symbol, holding.exchange or "SMART", holding.currency or "USD")
        with get_portfolio_lock():
            if not ib.qualifyContracts(contract):
                return {}
        return get_ibkr_review_fundamentals(ib, contract, current_price=current_price) or {}
    except Exception as e:
        log.warning("monthly_review_broker_figures_failed", symbol=symbol, error=str(e))
        return {}


def _review_existing_holdings_monthly(
    ib: IB,
    cfg: PortfolioConfig,
    new_watchlist_symbols: set[str],
    new_tiers: dict[str, str],
) -> list[dict]:
    """
    Monthly review of existing holdings. Creates suggestions for:
      - SELL: dropped off watchlist + losing money + below SMA
      - SELL (profit): dropped off watchlist but still profitable
      - REDUCE: overweight position (>12% of portfolio)
      - SELL COVERED CALL: dividend tier above SMA + profitable
                           growth tier: only when the name is a REAL growth drop-off
      - RECLASSIFY: growth→dividend when growth has stopped and dividends started

    Rules:
      - Breakthrough tier: never suggest sell/CC based on price/metrics alone
      - Growth tier: sell / CC only for a REAL DROP-OFF, defined by the same growth gate the
        screener uses for entry (src/portfolio/growth_gate.py): durable revenue growth below
        the floor AND the latest half-year below it too. A name that is merely slower than it
        was (the old rule fired below 15% trailing growth — about half the tier, including
        names the screener ranks at the top), or one that fails the floor on history but is
        growing again, gets no card. Missing data never produces a card.
      - Growth tier, quality: a sell card when a held name's quality score has fallen to the
        sell threshold (40) or below — ten points under the entry floor (section 1d). The card
        says what is wrong in substance. Never for ranking outside the 60, and not for a score
        that has only slipped under the floor (that name is frozen, nothing more).
      - Dividend tier: CC when above SMA + profitable (own disqualification rules, unchanged)
      - Data: the same figures the screen scores on. The data provider (FMP) where it describes
        this company, the BROKER'S OWN figures otherwise — which is every non-US holding FMP has
        no statements for. Before 2026-10-04 the review read FMP only and could never produce a
        card for those holdings. Dividend cut and payout come from the broker whenever it has
        them, as in the screen: FMP's "cut" is a drop in YIELD, which a rising price also causes.
      - Never auto-execute any suggestion here
      - Skip CC if open covered call already exists on that symbol
    """
    from src.core.database import get_db
    from src.portfolio.models import PortfolioHolding
    from src.core.suggestions import create_suggestion, TradeSuggestion
    from src.portfolio.connection import get_portfolio_stock_price as get_stock_price
    from src.portfolio.fmp import get_full_fundamentals, get_growth_trend
    from src.portfolio import growth_gate
    from datetime import datetime, timedelta

    suggestions = []

    with get_db() as db:
        holdings = db.query(PortfolioHolding).filter(
            PortfolioHolding.shares > 0
        ).all()

        if not holdings:
            return suggestions

        total_value = sum(
            h.market_value or h.total_invested or 0 for h in holdings
        )
        if total_value <= 0:
            return suggestions

        # Why each dropped holding left its tier, as the screen recorded it on the watchlist row.
        from src.portfolio.models import PortfolioWatchlist as _PWL_reason
        dropped_reason = {
            w.symbol: (w.pending_removal_reason or "")
            for w in db.query(_PWL_reason).filter(_PWL_reason.pending_removal == True).all()  # noqa: E712
        }
        # The growth tier's durability picks (scarce-human-labour names the screen guarantees a
        # slot at a 3% growth floor) are NOT judged by the growth drop-off rules below — a 5%
        # grower is what they are meant to be. Their membership is the next screen's call.
        _durability_picks = {
            w.symbol for w in db.query(_PWL_reason).filter(_PWL_reason.durability_pick == True).all()  # noqa: E712
        }

        # Check which symbols already have open covered call suggestions
        open_cc_symbols = {
            s.symbol for s in db.query(TradeSuggestion).filter(
                TradeSuggestion.action == "sell_covered_call_review",
                TradeSuggestion.status == "pending",
            ).all()
        }

    held_facts: dict[str, dict] = {}      # per reviewed holding, for the loss-call pass after the loop

    for holding in holdings:
        symbol = holding.symbol
        # The cash-yield PARK ETF (XEON) is a parked cash reserve, not a compounder position — never
        # review it as an over-concentrated / dropped holding (it's legitimately ~all of the book when
        # deployment is mid-DCA). Its share falls naturally as cash redeploys into real names.
        if getattr(cfg, "cash_yield_symbol", None) and symbol == cfg.cash_yield_symbol:
            continue
        shares = holding.shares
        avg_cost = holding.avg_cost
        market_value = holding.market_value or (
            shares * (holding.current_price or avg_cost)
        )
        position_pct = market_value / total_value if total_value > 0 else 0
        pnl_pct = holding.unrealized_pnl_pct or 0

        # Use tier from new screener results if available, else from holding
        tier = new_tiers.get(symbol, holding.tier or "growth")
        # Growth-tier rules (drop-off sell card, quality sell-off card, growth-slowing CC card) apply
        # to ordinary growth members only — see _durability_picks above.
        _growth_rules = tier == "growth" and symbol not in _durability_picks

        try:
            current_price = get_stock_price(
                symbol,
                exchange=holding.exchange or "SMART",
                currency=holding.currency or "USD",
            )
        except Exception:
            current_price = holding.current_price

        if not current_price or current_price <= 0:
            continue

        # SMA analysis
        sma_200 = None
        try:
            from src.portfolio.analyzer import PortfolioAnalyzer
            analyzer = PortfolioAnalyzer(ib)
            analysis = analyzer.analyze_stock(
                symbol,
                holding.exchange or "SMART",
                holding.currency or "USD",
                tier=tier,
            )
            if analysis:
                sma_200 = analysis.sma_200
        except Exception:
            pass

        pct_vs_sma = 0
        if sma_200 and sma_200 > 0:
            pct_vs_sma = ((current_price - sma_200) / sma_200) * 100

        dropped_off = symbol not in new_watchlist_symbols

        # ── 1. Breakthrough: never touch based on metrics ──
        if tier == "breakthrough":
            continue

        held_facts[symbol] = {
            "shares": shares, "avg_cost": avg_cost, "price": current_price, "tier": tier,
            "currency": holding.currency or "USD", "exchange": holding.exchange or "SMART", "sma_200": sma_200,
        }

        # Every fundamentals-based suggestion below reads FMP by ticker; make sure FMP is
        # talking about THIS company before believing any of it.
        fmp_ok = _fmp_matches_holding(symbol, holding.name, holding.currency, holding.exchange)
        from tools.screen_universe import fmp_symbol as _fmp_symbol
        _fsym = _fmp_symbol(symbol, holding.exchange, holding.currency)   # FMP ticker for this listing

        # ── 1b. Dividend disqualification ──────────────────
        # Primary: dividend cut OR payout >90%
        # Secondary (2+ triggers): FCF negative 2yr, high debt, revenue shrinking in both windows
        if tier == "dividend":
            try:
                fmp = (get_full_fundamentals(_fsym) or {}) if fmp_ok else {}
                brk = _broker_review_figures(ib, holding, symbol, current_price)
                _src = "+".join(n for n, d in (("provider", fmp), ("broker", brk)) if d)
                if fmp or brk:
                    # Broker first for the dividend itself (per-share history, so a cut is a cut);
                    # provider first for the rest, broker where the provider has nothing.
                    payout = brk["payout_ratio"] if brk.get("payout_ratio") is not None else fmp.get("payout_ratio", 0)
                    div_cut = brk["dividend_cut"] if "dividend_cut" in brk else fmp.get("dividend_cut", False)
                    rev_yoy = fmp["revenue_yoy_pct"] if fmp.get("revenue_yoy_pct") is not None else (brk.get("revenue_yoy_pct") or 0)
                    # The key is revenue_avg_annual_pct (src/portfolio/fmp.py). This used to read
                    # "revenue_avg_pct", which that module never writes, so the value was always
                    # 0 and the revenue test below could never fire.
                    rev_avg = fmp["revenue_avg_annual_pct"] if fmp.get("revenue_avg_annual_pct") is not None else (
                        brk.get("revenue_cagr_pct") if brk.get("revenue_cagr_pct") is not None else (brk.get("revenue_avg_pct") or 0))
                    fcf_neg = fmp["fcf_negative_years"] if fmp.get("fcf_negative_years") is not None else (brk.get("fcf_negative_years_5yr") or 0)
                    de = fmp["debt_to_equity"] if fmp.get("debt_to_equity") is not None else (brk.get("net_debt_to_equity") or 0)
                    revenue_shrinking = rev_yoy < 0 and rev_avg < 0   # last year AND 3yr average

                    # Primary disqualifiers — the dividend itself is in trouble
                    primary_fail = (
                        div_cut
                        or payout > 90
                    )

                    # Secondary disqualifiers — need two. Shrinking revenue sits HERE, not among
                    # the primaries where it was (dead) before: for a dividend payer it is
                    # corroboration, not proof. On its own it mostly reflects commodity prices
                    # (Suncor: -3.5% last year, -5.4% average, dividend well covered) and would
                    # put a sell card on every energy name in a soft oil year.
                    secondary_count = sum([
                        fcf_neg >= 2,          # FCF negative 2+ years
                        de > 2.0,              # high and rising debt
                        revenue_shrinking,     # sales falling in both windows
                    ])

                    if primary_fail or secondary_count >= 2:
                        reason_parts = []
                        if div_cut:
                            reason_parts.append("dividend cut detected")
                        if payout > 90:
                            reason_parts.append(f"payout ratio {payout:.0f}%")
                        if revenue_shrinking:
                            reason_parts.append(
                                f"revenue shrinking ({rev_yoy:+.1f}% last year, {rev_avg:+.1f}%/yr 3yr average)")
                        if fcf_neg >= 2:
                            reason_parts.append(f"FCF negative {fcf_neg} years")
                        if de > 2.0:
                            reason_parts.append(f"D/E ratio {de:.1f}")

                        rationale = (
                            f"MONTHLY REVIEW: {symbol} (dividend) failing health check. "
                            f"{', '.join(reason_parts)} (figures: {_src}). "
                            f"Position: {shares} shares @ ${avg_cost:.2f}, now ${current_price:.2f}. "
                            f"P&L: {pnl_pct:+.1f}%."
                        )
                        _cu=_get_chronos_trend(symbol)=="up"
                        (not _cu) and create_suggestion(
                            symbol=symbol,
                            action="sell_stock_review",
                            quantity=shares,
                            limit_price=round(current_price * 0.998, 2),
                            source="rescreen",
                            tier=tier,
                            signal="monthly_dividend_disqualified",
                            trailing_stop_pct=0.05,
                            trailing_peak_price=current_price,
                            rationale=rationale,
                            current_price=current_price,
                            sma_200=sma_200,
                            rank=0,
                            funding_source="n/a",
                            expires_hours=720,
                        )
                        suggestions.append({
                            "symbol": symbol, "action": "SELL",
                            "reason": f"Dividend disqualified: {', '.join(reason_parts)}",
                        })
                        continue
            except Exception:
                pass

        # ── 1c. Growth drop-off check ─────────────────────
        # One verdict per held growth name, in the screener's own terms. `real_dropoff` =
        # durable growth below the entry floor AND the latest half-year below it too.
        #   real drop-off + dividend started (yield >2.5%)  → reclassify to dividend
        #   real drop-off + no dividend + held 6+ months    → sell card
        #   real drop-off + well above SMA + in profit      → covered-call card (section 4)
        # Anything else — including a name the screen dropped for failing the floor on history
        # while it is growing again now — gets nothing here; the buyer simply freezes it.
        growth_v = None
        _growth_src = ""
        _growth_brk: dict = {}
        if _growth_rules:
            try:
                _trend = get_growth_trend(_fsym) if fmp_ok else None
                _growth_src = "provider"
                if not _trend or _trend.get("revenue_ttm_pct") is None:
                    # The provider has nothing for this company (most non-US names): use the
                    # broker's revenue history — the same source the screen scores it on.
                    _growth_brk = _broker_review_figures(ib, holding, symbol, current_price)
                    if _growth_brk.get("revenue_ttm_pct") is not None or _growth_brk.get("revenue_cagr_pct") is not None:
                        _trend = {"revenue_cagr_pct": _growth_brk.get("revenue_cagr_pct"),
                                  "revenue_ttm_pct": _growth_brk.get("revenue_ttm_pct"),
                                  "revenue_recent_half_pct": _growth_brk.get("revenue_recent_half_pct")}
                        _growth_src = "broker"
                if _trend:
                    growth_v = growth_gate.growth_verdict(
                        _trend.get("revenue_cagr_pct"), _trend.get("revenue_ttm_pct"),
                        _trend.get("revenue_recent_half_pct"))
                    log.info("monthly_review_growth_verdict", symbol=symbol, source=_growth_src,
                             real_dropoff=growth_v.real_dropoff,
                             passes_floor=growth_v.passes_growth_floor, reason=growth_v.reason)
                else:
                    log.warning("monthly_review_growth_unknown", symbol=symbol,
                                msg="no revenue history from the provider or the broker — no growth-based card")
            except Exception as _e:
                log.warning("monthly_review_growth_verdict_failed", symbol=symbol, error=str(_e))
        if _growth_rules and growth_v is not None:
            try:
                fmp = (get_full_fundamentals(_fsym) or {}) if fmp_ok else {}
                if fmp is not None:
                    div_yield = fmp.get("dividend_yield") or _growth_brk.get("dividend_yield") or 0
                    growth_slowing = growth_v.real_dropoff

                    if growth_slowing:
                        if div_yield > 2.5:
                            # Reclassify to dividend — update DB directly
                            from src.core.database import get_db as _get_db
                            from src.portfolio.models import PortfolioWatchlist as _PWL
                            with _get_db() as _db:
                                _w = _db.query(_PWL).filter(_PWL.symbol == symbol).first()
                                if _w and _w.tier == "growth":
                                    _w.tier = "dividend"
                                    _w.category = "dividend"
                                    _db.commit()
                            suggestions.append({
                                "symbol": symbol, "action": "RECLASSIFIED",
                                "reason": f"Growth→Dividend: {growth_v.reason}, div yield {div_yield:.1f}%",
                            })
                        else:
                            # Growth slowing, no dividend — check how long held.
                            # Use earliest buy transaction for this symbol. The compounder writes
                            # stock buys as action "buy" (buyer.py PortfolioTransaction); the older
                            # names are kept in case a writer ever uses them. UNKNOWN hold time
                            # must fail CLOSED (0 days → no sell card): a 999-day fallback here
                            # filtered on actions that were never written and put a "held 6+ months"
                            # sell card on TT five days after purchase (2026-09-08).
                            held_days = 0
                            try:
                                from src.core.database import get_db as _get_db2
                                from src.portfolio.models import PortfolioTransaction as _PTX
                                from datetime import date as _date
                                from sqlalchemy import func as _func
                                with _get_db2() as _db2:
                                    first_tx = _db2.query(_func.min(_PTX.created_at)).filter(
                                        _PTX.symbol == symbol,
                                        _PTX.action.in_(["buy", "buy_stock", "put_assigned"]),
                                    ).scalar()
                                    if first_tx:
                                        held_days = (_date.today() - first_tx.date()).days
                                    else:
                                        log.warning("monthly_review_hold_days_unknown", symbol=symbol,
                                                    msg="no buy transaction — treating as newly held, no sell card")
                            except Exception as _e:
                                log.warning("monthly_review_hold_days_lookup_failed", symbol=symbol, error=str(_e))
                            if held_days > 180:  # held 6+ months with slowing growth, no dividend
                                rationale = (
                                    f"MONTHLY REVIEW: {symbol} (growth) is a real growth drop-off — "
                                    f"{growth_v.reason} (figures: {_growth_src}). "
                                    f"It no longer meets the growth tier's entry rule and the latest "
                                    f"half-year confirms it. No dividend started after {held_days} days. "
                                    f"Consider exiting. "
                                    f"Position: {shares} shares @ ${avg_cost:.2f}, now ${current_price:.2f}. "
                                    f"P&L: {pnl_pct:+.1f}%."
                                )
                                _cu=_get_chronos_trend(symbol)=="up"
                                (not _cu) and create_suggestion(
                                    symbol=symbol,
                                    action="sell_stock_review",
                                    quantity=shares,
                                    limit_price=round(current_price * 0.998, 2),
                                    source="rescreen",
                                    tier=tier,
                                    signal="monthly_growth_thesis_weak",
                                    trailing_stop_pct=0.05,
                                    trailing_peak_price=current_price,
                                    rationale=rationale,
                                    current_price=current_price,
                                    sma_200=sma_200,
                                    rank=0,
                                    funding_source="n/a",
                                    expires_hours=720,
                                )
                                suggestions.append({
                                    "symbol": symbol, "action": "CONSIDER SELL",
                                    "reason": f"Real growth drop-off ({growth_v.reason}), no dividend after {held_days}d",
                                })
            except Exception:
                pass

        # ── 1d. Quality drop-out ─────────────────────────────
        # A held growth name the SCREEN dropped on quality, whose quality score has fallen to
        # growth_gate.QUALITY_SELL_THRESHOLD or below — a clear ten points under the entry floor.
        # Ranking outside the 60 is not a reason to sell and gets no card; nor is a score that has
        # merely slipped under the floor (that name is frozen and nothing more). The card states
        # what is wrong in substance (growth_gate.essential_quality_failures). The growth test
        # above cannot see this case: Xero and Meituan grow 17% and 8% a year and earn almost
        # nothing on their capital.
        # The verdict and the facts are the screen's own, read from the watchlist row, so card
        # and tier can never disagree. No holding-period gate: the reason is structural, not a
        # slow quarter.
        _already_carded = any(s_.get("symbol") == symbol and s_.get("action") in ("SELL", "CONSIDER SELL")
                              for s_ in suggestions)
        _q_drop = growth_gate.quality_dropout_from_reason(dropped_reason.get(symbol))
        if _growth_rules and not _already_carded and _q_drop and growth_gate.is_quality_selloff(_q_drop[0]):
            _q_score, _q_substance = _q_drop
            _growth_note = (f" Growth is not the problem: {growth_v.reason}."
                            if growth_v is not None and not growth_v.real_dropoff else "")
            rationale = (
                f"MONTHLY REVIEW: {symbol} (growth) quality has fallen to {_q_score:.1f} — below the "
                f"sell threshold of {growth_gate.QUALITY_SELL_THRESHOLD:.0f} (the tier's entry floor "
                f"is {growth_gate.QUALITY_FLOOR:.0f})."
                + (f" In substance: {_q_substance}." if _q_substance else "")
                + f"{_growth_note} "
                f"The position is frozen: held, no new money. Consider exiting. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, now ${current_price:.2f}. "
                f"P&L: {pnl_pct:+.1f}%."
            )
            _cu=_get_chronos_trend(symbol)=="up"
            (not _cu) and create_suggestion(
                symbol=symbol,
                action="sell_stock_review",
                quantity=shares,
                limit_price=round(current_price * 0.998, 2),
                source="rescreen",
                tier=tier,
                signal="monthly_quality_dropout",
                trailing_stop_pct=0.05,
                trailing_peak_price=current_price,
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                rank=0,
                funding_source="n/a",
                expires_hours=720,
            )
            suggestions.append({
                "symbol": symbol, "action": "CONSIDER SELL",
                "reason": f"Quality {_q_score:.1f} below sell threshold {growth_gate.QUALITY_SELL_THRESHOLD:.0f}"
                          + (f": {_q_substance}" if _q_substance else ""),
            })

        # ── 2. SELL: dropped off + losing + below SMA ──────
        if dropped_off and pnl_pct < -10 and pct_vs_sma < -10:
            rationale = (
                f"MONTHLY REVIEW: {symbol} dropped off screened universe. "
                f"P&L: {pnl_pct:+.1f}%, price {pct_vs_sma:+.1f}% vs 200d SMA. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, now ${current_price:.2f}. "
                f"Consider selling — fundamentals no longer qualify."
            )
            _cu=_get_chronos_trend(symbol)=="up"
            (not _cu) and create_suggestion(
                symbol=symbol,
                action="sell_stock_review",
                quantity=shares,
                limit_price=round(current_price * 0.998, 2),
                source="rescreen",
                tier=tier,
                signal="monthly_review_sell",
                trailing_stop_pct=0.05,
                trailing_peak_price=current_price,
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                rank=0,
                funding_source="n/a",
                expires_hours=720,
            )
            suggestions.append({
                "symbol": symbol, "action": "SELL",
                "reason": f"Off watchlist, P&L {pnl_pct:+.1f}%, below SMA",
            })
            continue

        # ── 3. REDUCE: overconcentrated (>12%) ─────────────
        if position_pct > 0.12:
            target_value = total_value * 0.08
            reduce_value = market_value - target_value
            reduce_shares = int(reduce_value / current_price)
            if reduce_shares > 0:
                rationale = (
                    f"MONTHLY REVIEW: {symbol} is {position_pct:.1%} of portfolio "
                    f"(above 12% concentration limit). "
                    f"Suggest reducing by {reduce_shares} shares to ~8%. "
                    f"P&L: {pnl_pct:+.1f}%, current ${current_price:.2f}."
                )
                _cu=_get_chronos_trend(symbol)=="up"
                (not _cu) and create_suggestion(
                    symbol=symbol,
                    action="reduce_position_review",
                    quantity=reduce_shares,
                    limit_price=round(current_price * 0.998, 2),
                    source="rescreen",
                    tier=tier,
                    signal="monthly_review_reduce",
                    trailing_stop_pct=0.05,
                    trailing_peak_price=current_price,
                    rationale=rationale,
                    current_price=current_price,
                    sma_200=sma_200,
                    rank=0,
                    funding_source="n/a",
                    expires_hours=720,
                )
                suggestions.append({
                    "symbol": symbol, "action": "REDUCE", "shares": reduce_shares,
                    "reason": f"Position {position_pct:.0%} > 12% limit",
                })
                continue

        # ── 4. SELL COVERED CALL ────────────────────────────
        # Dividend tier: above SMA + profitable + no open CC + enough shares
        # Growth tier: above SMA + profitable + a real growth drop-off (verdict from 1c)
        growth_slowing = bool(_growth_rules and growth_v is not None and growth_v.real_dropoff)

        cc_trigger = (
            pct_vs_sma > 15
            and pnl_pct > 20
            and shares >= 100
            and symbol not in open_cc_symbols
            and (
                tier == "dividend"
                or (_growth_rules and growth_slowing)
            )
        )
        if cc_trigger:
            # Calculate strike: 5% OTM from current price
            strike = round(current_price * 1.05, 0)
            # Third Friday of next month (of the month after, once past mid-month).
            from datetime import date
            from src.portfolio.review_orders import review_call_expiry
            third_friday = review_call_expiry(date.today())
            expiry_str = third_friday.strftime("%Y%m%d")

            rationale = (
                f"MONTHLY REVIEW: {symbol} ({tier}) is {pct_vs_sma:+.1f}% above "
                f"200d SMA and up {pnl_pct:+.1f}%. "
                + (f"Real growth drop-off — {growth_v.reason}. " if growth_slowing else "")
                + f"Suggest selling covered call to harvest premium. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, now ${current_price:.2f}. "
                f"Suggested: {shares // 100} contract(s), strike ${strike:.0f}, "
                f"expiry {third_friday.strftime('%b %d %Y')} (~30 DTE)."
            )
            create_suggestion(
                symbol=symbol,
                action="sell_covered_call_review",
                quantity=shares // 100,
                source="rescreen",
                tier=tier,
                signal="monthly_cc_review",
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                strike=strike,
                expiry=expiry_str,
                right="C",
                rank=0,
                funding_source="n/a",
                expires_hours=720,
            )
            suggestions.append({
                "symbol": symbol, "action": "SELL CC",
                "reason": f"+{pct_vs_sma:.0f}% above SMA, P&L +{pnl_pct:.0f}%, strike ${strike:.0f} exp {third_friday.strftime('%b %d')}",
            })
            open_cc_symbols.add(symbol)  # prevent duplicate within same run
            continue

        # ── 5. SELL: dropped off but profitable ────────────
        if dropped_off and pnl_pct > 5:
            rationale = (
                f"MONTHLY REVIEW: {symbol} no longer in screened universe "
                f"but still profitable ({pnl_pct:+.1f}%). "
                f"Consider trimming or selling while in profit. "
                f"Position: {shares} shares @ ${avg_cost:.2f}, now ${current_price:.2f}."
            )
            _cu=_get_chronos_trend(symbol)=="up"
            (not _cu) and create_suggestion(
                symbol=symbol,
                action="sell_stock_review",
                quantity=shares,
                limit_price=round(current_price * 0.998, 2),
                source="rescreen",
                tier=tier,
                signal="monthly_review_trim_profit",
                trailing_stop_pct=0.05,
                trailing_peak_price=current_price,
                rationale=rationale,
                current_price=current_price,
                sma_200=sma_200,
                rank=0,
                funding_source="n/a",
                expires_hours=720,
            )
            suggestions.append({
                "symbol": symbol, "action": "CONSIDER SELL",
                "reason": f"Off watchlist but profitable ({pnl_pct:+.1f}%)",
            })

    suggestions.extend(_exit_call_cards(suggestions, held_facts, open_cc_symbols, ib=ib))
    return suggestions


def _exit_call_cards(suggestions: list[dict], held_facts: dict[str, dict],
                     open_cc_symbols: set[str], ib=None) -> list[dict]:
    """A covered-call card beside every sell or reduce card the review wrote (growth and dividend
    holdings; breakthrough is never reviewed).

    The sell card stays; this is the alternative next to it. For a long-term holder who has
    decided to leave a name, a call above today's price beats selling today: called away, the
    stock went for more plus the premium; not called, the shares and the premium stay. The strike
    depends on where the price stands against cost (review_orders.exit_call_plan): 8% up when in
    profit, at break-even when that is within reach, 12% up when it is not — then the card states
    the smaller loss a call-away would realise. Every market the executor can write on
    (review_orders.CALL_CURRENCIES), at least one contract's worth of shares — the contract size
    comes from the broker (500 for Meituan) — and no call card already open.
    Like every review card it does nothing until approved by hand."""
    from datetime import date
    from src.core.suggestions import create_suggestion
    from src.portfolio import review_orders as ro

    out: list[dict] = []
    flagged: dict[str, dict] = {}
    for s_ in suggestions:
        if s_.get("action") in ("SELL", "CONSIDER SELL", "REDUCE"):
            flagged.setdefault(s_["symbol"], s_)
    for symbol, card in flagged.items():
        f = held_facts.get(symbol)
        if not f or symbol in open_cc_symbols:
            continue
        shares, avg_cost, price = f["shares"], f["avg_cost"], f["price"]
        covered = min(shares, int(card.get("shares") or shares))      # a REDUCE card covers its trim
        if f["currency"] not in ro.CALL_CURRENCIES:
            continue
        lot = ro.option_lot(ib, symbol, f.get("exchange") or "SMART", f["currency"], covered) if ib is not None else 100
        if not lot or covered < lot:
            if lot:
                log.info("review_exit_call_skipped_under_one_lot", symbol=symbol, shares=covered, lot=lot)
            continue
        plan = ro.exit_call_plan(avg_cost, price, date.today())
        if plan is None:
            continue
        strike, expiry, tier = plan["strike"], plan["expiry"], plan["tier"]
        contracts = covered // lot
        head = (f"MONTHLY REVIEW: {symbol} ({f['tier']}) is flagged "
                f"{'to reduce' if card.get('action') == 'REDUCE' else 'for exit'}: "
                f"{shares} shares @ {avg_cost:.2f}, now {price:.2f} {f['currency']} ({plan['pnl_pct']:+.1f}%). ")
        if tier == "profit":
            body = (f"Alternative to selling now: sell {contracts} covered call(s), strike {strike:.0f} "
                    f"(8% above the price), expiry {expiry.strftime('%b %d %Y')}. Paid to wait; if "
                    f"called you sell {plan['called_pnl_pct']:+.1f}% above cost instead of "
                    f"{plan['pnl_pct']:+.1f}% today.")
            reason = f"In profit: call at {strike:.0f} exp {expiry.strftime('%b %d')} instead of selling now"
        elif tier == "breakeven":
            body = (f"Alternative to selling at a loss: sell {contracts} covered call(s), strike "
                    f"{strike:.0f} (your break-even, or 5% above the price if higher), expiry "
                    f"{expiry.strftime('%b %d %Y')}. Premium while waiting; out at no loss if called. "
                    f"The strike sent is never below your average cost at the broker.")
            reason = f"At a loss ({plan['pnl_pct']:+.1f}%): call at break-even {strike:.0f} exp {expiry.strftime('%b %d')}"
        else:
            body = (f"Break-even is far for a near-dated call. Alternative to selling at {plan['pnl_pct']:+.1f}% "
                    f"today: sell {contracts} covered call(s), strike {strike:.0f} (your break-even, never below "
                    f"the purchase price). Expiry {expiry.strftime('%b %d %Y')} or, if that has no bid, the first "
                    f"later month up to {plan['horizon'].strftime('%b %Y')} whose bid clears the premium floor. "
                    f"If called you leave at {plan['called_pnl_pct']:+.1f}% vs cost plus the premium; if not, "
                    f"you keep the shares and the premium. No hurry either way.")
            reason = (f"Deep loss ({plan['pnl_pct']:+.1f}%): call at break-even {strike:.0f}, "
                      f"first paying expiry up to {plan['horizon'].strftime('%b %Y')}")
        create_suggestion(
            symbol=symbol,
            action="sell_covered_call_review",
            quantity=contracts,
            source="rescreen",
            tier=f["tier"],
            signal=plan["signal"],
            rationale=head + body,
            current_price=price,
            sma_200=f["sma_200"],
            strike=strike,
            expiry=expiry.strftime("%Y%m%d"),
            right="C",
            rank=0,
            funding_source="n/a",
            expires_hours=720,
        )
        open_cc_symbols.add(symbol)
        out.append({"symbol": symbol, "action": "SELL CC", "reason": reason})
    return out


def _send_monthly_screen_alert(
    stocks_screened: int,
    added: list[str],
    flagged_removal: list[str],
    review_suggestions: list[dict],
):
    """Send alert summarizing monthly screen results."""
    from src.core.alerts import get_alert_manager
    from src.core.suggestions import get_pending_suggestions

    alert = get_alert_manager()
    pending_count = len(get_pending_suggestions())

    lines = [
        f"📋 Monthly Portfolio Screen Complete",
        f"Date: {datetime.utcnow().strftime('%Y-%m-%d')}",
        f"Screened: {stocks_screened} stocks globally",
    ]

    if added:
        lines.append(f"")
        lines.append(f"✅ {len(added)} new stocks added to watchlist:")
        lines.append(f"  {', '.join(added[:10])}")
        if len(added) > 10:
            lines.append(f"  ... and {len(added) - 10} more")

    if flagged_removal:
        lines.append(f"")
        lines.append(f"⚠️ {len(flagged_removal)} stocks flagged for removal:")
        lines.append(f"  {', '.join(flagged_removal[:10])}")

    if review_suggestions:
        lines.append(f"")
        lines.append(f"⚠️ {len(review_suggestions)} holding review suggestions:")
        for s in review_suggestions[:10]:
            lines.append(f"  • {s['symbol']}: {s['action']} — {s['reason']}")
        if len(review_suggestions) > 10:
            lines.append(f"  ... and {len(review_suggestions) - 10} more")

    if pending_count > 0:
        lines.append(f"")
        lines.append(f"🔔 {pending_count} total suggestions awaiting approval on dashboard")
    else:
        lines.append(f"")
        lines.append(f"✅ No actions needed — portfolio looks healthy")

    alert._send("\n".join(lines), priority="high", tags="clipboard")


def _first_finite_price(*vals) -> float:
    """First value that is a real, positive number. NaN is TRUTHY in Python and compares False against
    everything, so `ticker.last or ticker.close or 0` returned NaN when IBKR had no quote — and NaN then
    slipped past both the `<= 0` fail-closed guard and the `< strike` test. 0.0 when nothing usable."""
    for v in vals:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and f > 0:
            return f
    return 0.0


def _settlement_stock_price(ib, contract) -> float:
    """Stock price used to classify a zero-priced option close as expired (stock below strike) or
    assigned (at/above). Snapshot last/close first; when that is NaN — Tokyo/OSE after hours has no
    streaming entitlement (Error 354), which on 2026-12-10 booked 41 expired IBIDEN 9000 calls as an
    assignment of 4,100 shares at the strike — fall back to the last regular-hours daily close.
    0.0 when neither is usable, so the caller keeps failing closed."""
    px = 0.0
    try:
        ticker = ib.reqMktData(contract, "", False, False)
        ib.sleep(2)
        px = _first_finite_price(getattr(ticker, "last", None), getattr(ticker, "close", None))
        try:
            ib.cancelMktData(contract)
        except Exception:
            pass
    except Exception:
        px = 0.0
    if px > 0:
        return px
    try:
        bars = ib.reqHistoricalData(contract, "", "5 D", "1 day", "TRADES", useRTH=True, formatDate=1)
        for b in reversed(bars or []):
            px = _first_finite_price(getattr(b, "close", None))
            if px > 0:
                return px
    except Exception:
        pass
    return 0.0


def job_portfolio_sync_trades(cfg: PortfolioConfig):
    """
    Sync IBKR executions into PortfolioTransaction for watchlist symbols.

    Imports put sells, put buys (close), stock buys, and stock sells
    that involve symbols on the portfolio watchlist.
    This ensures portfolio trade history reflects all activity on
    watchlist stocks regardless of whether option trader or portfolio
    manager initiated the trade.
    """
    from src.portfolio.connection import _ensure_event_loop as _ensure_portfolio_event_loop
    _ensure_portfolio_event_loop()

    if not cfg.enabled:
        return

    with get_portfolio_lock():
        try:
            from src.core.database import get_db
            from src.portfolio.models import PortfolioTransaction, PortfolioWatchlist
            from datetime import datetime

            # Use portfolio connection (port 7496), NOT options connection
            ib = get_portfolio_ib()
            if ib is None:
                log.debug("portfolio_trade_sync_not_connected")
                return

            # Get fills from IBKR — always request fresh executions first
            try:
                ib.reqExecutions()
                ib.sleep(2)
                fills = ib.fills()
            except Exception as e:
                log.error("portfolio_trade_sync_fetch_error", error=str(e))
                return

            if not fills:
                return

            # Get watchlist symbols
            with get_db() as db:
                wl_rows = db.query(PortfolioWatchlist).all()
                watchlist_symbols = {w.symbol: w for w in wl_rows}

            # Load contract sizes from yaml (not in DB model)
            import yaml as _yaml
            try:
                with open("config/watchlist.yaml") as _f:
                    _wl_yaml = _yaml.safe_load(_f)
                _contract_sizes = {}
                for _section in _wl_yaml.values():
                    if isinstance(_section, list):
                        for _entry in _section:
                            if isinstance(_entry, dict) and "symbol" in _entry:
                                _contract_sizes[_entry["symbol"]] = _entry.get("contract_size", 100)
            except Exception:
                _contract_sizes = {}

            # Existing exec IDs to skip duplicates
            existing = db.query(PortfolioTransaction.ibkr_exec_id).filter(
                PortfolioTransaction.ibkr_exec_id.isnot(None)
            ).all()
            existing_ids = {row[0] for row in existing}

            imported = 0

            for fill in fills:
                exec_id = fill.execution.execId
                if not exec_id or exec_id in existing_ids:
                    continue

                contract = fill.contract
                # Internal name: a fill in Schneider ("SU", EUR) must not be booked as Suncor ("SU").
                # Options keep their underlying ticker (internal_symbol only translates stocks).
                from src.portfolio.symbols import internal_symbol as _internal_symbol
                symbol = _internal_symbol(contract)
                execution = fill.execution
                side = execution.side  # "BOT" or "SLD"

                # Only sync watchlist symbols
                if symbol not in watchlist_symbols:
                    continue

                # Only sync trades from the portfolio account
                trade_account = getattr(execution, 'acctNumber', '')
                if trade_account and cfg.ibkr_account and trade_account != cfg.ibkr_account:
                    continue

                wl = watchlist_symbols[symbol]

                # Parse execution time
                try:
                    exec_time = datetime.strptime(
                        execution.time, "%Y%m%d %H:%M:%S"
                    ) if isinstance(execution.time, str) else execution.time
                except Exception:
                    exec_time = datetime.utcnow()

                # Commission
                commission = 0.0
                if fill.commissionReport:
                    commission = fill.commissionReport.commission or 0.0

                sec_type = contract.secType
                # The contract's own size first (500 for a Meituan option, 10 for a mini class) —
                # the yaml/watchlist figure is a default, not what was traded.
                try:
                    _own_mult = int(float(getattr(contract, "multiplier", 0) or 0))
                except (TypeError, ValueError):
                    _own_mult = 0
                wl_contract_size = _own_mult or _contract_sizes.get(symbol) or getattr(wl, 'contract_size', None) or 100
                wl_currency = getattr(wl, 'currency', 'USD') or 'USD'

                def _opt_price(p):
                    """Convert option price: GBP options are in pence, divide by 100."""
                    return p / 100.0 if wl_currency == 'GBP' else p
                right = getattr(contract, 'right', '')
                strike = getattr(contract, 'strike', 0.0) or 0.0
                expiry = getattr(contract, 'lastTradeDateOrContractMonth', '') or ''
                price = execution.price
                qty = abs(int(execution.shares))

                # Classify into portfolio transaction action
                action = None
                shares = 0
                amount = 0.0
                premium_collected = None

                if sec_type == "STK":
                    # IBKR returns LSE/GBP execution prices in PENCE — normalise to pounds so the
                    # recorded price/amount (and everything downstream: deployed_today, the budget
                    # gate, Recent Transactions) are in pounds, consistent with the holding sync
                    # (item.averageCost is already pounds) and the analyzer. Without this an AZN
                    # buy records as 14222 × 33 ≈ 469k and swamps the daily budget → stuck at 0.
                    # Same rule for every minor-unit venue (LSE pence, TASE agorot) — one list,
                    # src.core.quote_units, instead of a GBP check here that Tel Aviv would miss.
                    # Tel Aviv orders are in agorot too (priceMagnifier=100 is display-only, proven
                    # 2026-10-16), so the fill should come back in agorot; until the first one is
                    # seen the watchlist price (major units) arbitrates — quote_units.fill_price_to_major.
                    from src.core import quote_units as _qu
                    _fill_ccy = str(getattr(contract, "currency", "") or "")
                    _ref_major = float(getattr(wl, "current_price", 0) or 0) or None
                    price = _qu.fill_price_to_major(price, _fill_ccy, _ref_major)
                    if price == execution.price and _qu.is_minor_unit_quoted(_fill_ccy):
                        log.info("trade_sync_fill_price_kept_major", symbol=symbol, currency=_fill_ccy,
                                 price=price, reference=_ref_major)
                    if side == "BOT":
                        action = "buy"
                        shares = qty
                        amount = qty * price
                    else:
                        action = "sell"
                        shares = qty
                        amount = qty * price

                elif sec_type in ("OPT", "FOP") and right == "P":
                    if side == "SLD":
                        action = "sell_put"
                        premium_collected = _opt_price(price) * qty * wl_contract_size
                        amount = premium_collected
                    else:
                        # Buying back a put — check if it's a close, assignment, or expiry
                        if price <= 0.01:
                            # Price ~0 means either assigned (ITM) or expired (OTM)
                            # Check current stock price vs strike to distinguish
                            try:
                                stock_contract = _broker_stock(symbol, wl.exchange or "SMART", wl.currency or "USD")
                                ib.qualifyContracts(stock_contract)
                                stock_price = _settlement_stock_price(ib, stock_contract)
                            except Exception:
                                stock_price = 0

                            # Fail-closed: refuse to classify when price fetch failed.
                            # Better to miss a record than misclassify expired vs assigned.
                            if stock_price <= 0:
                                log.warning("portfolio_put_classification_skipped_no_price",
                                            symbol=symbol, strike=strike,
                                            note="stock price fetch failed — skipping; reconcile manually")
                                continue
                            if stock_price > strike:
                                # Stock is above strike — put expired worthless OTM
                                action = "expired"
                                price = 0.0
                                amount = 0.0
                            else:
                                # Stock at or below strike — put was assigned ITM
                                action = "put_assigned"
                                price = strike
                                contract_size = getattr(wl, 'contract_size', None) or 100
                                shares = qty * contract_size
                                amount = strike * shares
                        else:
                            action = "buy_put"
                            amount = _opt_price(price) * qty * wl_contract_size

                elif sec_type in ("OPT", "FOP") and right == "C":
                    if side == "SLD":
                        action = "sell_call"
                        premium_collected = _opt_price(price) * qty * wl_contract_size
                        amount = premium_collected
                    else:
                        # Buying back a call — check if expired, assigned, or genuine close
                        if price <= 0.01:
                            try:
                                stock_contract = _broker_stock(symbol, wl.exchange or "SMART", wl.currency or "USD")
                                ib.qualifyContracts(stock_contract)
                                stock_price = _settlement_stock_price(ib, stock_contract)
                            except Exception:
                                stock_price = 0

                            # Fail-closed: refuse to classify when price fetch failed.
                            # Better to miss a record than misclassify expired vs assigned.
                            if stock_price <= 0:
                                log.warning("portfolio_call_classification_skipped_no_price",
                                            symbol=symbol, strike=strike,
                                            note="stock price fetch failed — skipping; reconcile manually")
                                continue
                            if stock_price < strike:
                                # Stock below strike — call expired worthless OTM
                                action = "call_expired"
                                price = 0.0
                                amount = 0.0
                            else:
                                # Stock at or above strike — call was assigned ITM
                                action = "call_assigned"
                                price = strike
                                contract_size = getattr(wl, 'contract_size', None) or 100
                                shares = qty * contract_size
                                amount = strike * shares
                        else:
                            action = "buy_call"
                            amount = _opt_price(price) * qty * wl_contract_size
                else:
                    # Other instrument types — skip
                    continue

                if action is None:
                    continue

                # Build notes
                if sec_type in ("OPT", "FOP"):
                    notes = (
                        f"IBKR sync: {side} {qty} {symbol} "
                        f"{expiry} ${strike}{right} @ ${price:.2f}"
                    )
                else:
                    notes = f"IBKR sync: {side} {qty} {symbol} @ ${price:.2f}"

                with get_db() as db:
                    db.add(PortfolioTransaction(
                        symbol=symbol,
                        action=action,
                        shares=shares,
                        price=price,
                        amount=amount,
                        commission=commission,
                        currency=wl.currency or "USD",
                        strike=strike if strike else None,
                        expiry=expiry if expiry else None,
                        premium_collected=premium_collected,
                        tier=wl.tier or "growth",
                        notes=notes,
                        source="ibkr_sync",
                        ibkr_exec_id=exec_id,
                        created_at=exec_time,
                    ))
                    existing_ids.add(exec_id)
                    imported += 1

                    # Reconcile the suggestion to 'executed' on its fill. The executor only sets it to
                    # 'submitted' (awaiting fill); the fill lands here asynchronously, and without this
                    # the suggestion drifts to 'expired' even though it filled (the GOOG case — held +
                    # transaction present, but suggestion said expired). Flip the most recent matching
                    # portfolio buy_stock suggestion, including one that already wrongly expired.
                    if action == "buy":
                        from src.core.suggestions import TradeSuggestion as _TS
                        _sug = (db.query(_TS)
                                .filter(_TS.source == "portfolio", _TS.action == "buy_stock",
                                        _TS.symbol == symbol,
                                        _TS.status.in_(["submitted", "executing", "queued",
                                                        "approved", "pending", "expired"]))
                                .order_by(_TS.id.desc()).first())
                        if _sug is not None:
                            _sug.status = "executed"
                            _sug.review_note = "Filled (reconciled from IBKR fill)"

                    # If put was assigned, create/update portfolio holding
                    if action == "put_assigned":
                        try:
                            from src.portfolio.models import PortfolioHolding
                            from datetime import datetime as dt
                            contract_size = getattr(wl, 'contract_size', None) or 100
                            assigned_shares = qty * contract_size
                            with get_db() as hdb:
                                h = hdb.query(PortfolioHolding).filter(
                                    PortfolioHolding.symbol == symbol
                                ).first()
                                if h:
                                    total_cost = h.avg_cost * h.shares + strike * assigned_shares
                                    h.shares += assigned_shares
                                    h.avg_cost = total_cost / h.shares
                                    h.total_invested += strike * assigned_shares
                                    h.last_bought = exec_time
                                    h.updated_at = dt.utcnow()
                                else:
                                    hdb.add(PortfolioHolding(
                                        symbol=symbol,
                                        name=wl.name if hasattr(wl, 'name') else symbol,
                                        exchange=wl.exchange or "SMART",
                                        currency=wl.currency or "USD",
                                        sector=wl.sector if hasattr(wl, 'sector') else "Unknown",
                                        shares=assigned_shares,
                                        avg_cost=strike,
                                        total_invested=strike * assigned_shares,
                                        current_price=strike,
                                        market_value=strike * assigned_shares,
                                        unrealized_pnl=0.0,
                                        unrealized_pnl_pct=0.0,
                                        total_dividends=0.0,
                                        first_bought=exec_time,
                                        last_bought=exec_time,
                                        updated_at=dt.utcnow(),
                                        tier=wl.tier or "growth",
                                        entry_method="put_entry",
                                        target_price=strike,
                                    ))
                            log.info("put_assigned_holding_created", symbol=symbol,
                                     shares=assigned_shares, strike=strike)
                        except Exception as he:
                            log.warning("put_assigned_holding_error", symbol=symbol, error=str(he))

                    log.info("portfolio_trade_synced",
                             symbol=symbol, action=action,
                             price=price, qty=qty, exec_id=exec_id)

            if imported > 0:
                log.info("portfolio_trade_sync_done", imported=imported)

            # Refresh holdings from live IBKR positions — run AFTER the buy rows above are committed
            # (the get_db block at the top of this function has closed by here), so sync_ibkr_holdings'
            # new-holding fallback dedups against them and never invents a phantom put_assigned
            # DUPLICATE of a real buy (the RKLB case). reqPositions is the source of truth for stock
            # rows; the compounder's buys fill async so the executor can't write them at place-time.
            # Ran only on connect before — post-connect fills never reached the portfolio/watchlist
            # pages even though Trade History did. RLock → re-entry under the held lock is safe.
            try:
                from src.portfolio.sync import sync_ibkr_holdings
                log.info("portfolio_holdings_synced", count=sync_ibkr_holdings(ib))
            except Exception as e:
                log.warning("portfolio_holdings_sync_failed", error=str(e))

            # Write portfolio_nlv to snapshot — same pattern as options trade sync
            try:
                from src.portfolio.connection import get_cached_portfolio_account
                from src.core.models import AccountSnapshot
                from sqlalchemy import text
                portfolio_cache = get_cached_portfolio_account()
                portfolio_nlv = portfolio_cache.get("nlv", 0.0)
                if portfolio_nlv > 0:
                    today = datetime.utcnow().strftime("%Y-%m-%d")
                    with get_db() as db:
                        total_invested = db.execute(
                            text("SELECT COALESCE(SUM(amount_usd), 0) FROM portfolio_capital_injections")
                        ).scalar() or 0.0
                        existing = db.query(AccountSnapshot).filter(
                            AccountSnapshot.date == today
                        ).first()
                        if existing:
                            existing.portfolio_nlv = round(portfolio_nlv, 2)
                            if not existing.portfolio_invested or existing.portfolio_invested <= 0:
                                existing.portfolio_invested = round(total_invested, 2)
                        else:
                            db.add(AccountSnapshot(
                                date=today,
                                net_liquidation=0.0,
                                options_premium_collected=0.0,
                                portfolio_nlv=round(portfolio_nlv, 2),
                                portfolio_invested=round(total_invested, 2),
                                portfolio_market_value=0.0,
                            ))
            except Exception as e:
                log.warning("portfolio_sync_nlv_snapshot_failed", error=str(e))

        except Exception as e:
            log.error("portfolio_trade_sync_error", error=str(e))

def job_portfolio_trailing_stop_monitor(cfg):
    """
    Monitor active sell_stock_review and reduce_position_review suggestions
    that have a trailing stop set. Every 15 min:
      - Fetch current price
      - Update trailing_peak_price if price has risen
      - If price drops >= 5% below peak, create a new sell_stock_review suggestion
        with updated limit_price and clear rationale (manual approval required)
    """
    from src.core.suggestions import TradeSuggestion, create_suggestion
    from src.core.database import get_db
    from src.portfolio.connection import get_portfolio_ib
    from src.portfolio.connection import get_portfolio_stock_price as get_stock_price
    import datetime as dt

    WATCH_ACTIONS = {"sell_stock_review", "reduce_position_review"}

    try:
        with get_db() as db:
            candidates = db.query(TradeSuggestion).filter(
                TradeSuggestion.action.in_(WATCH_ACTIONS),
                TradeSuggestion.status.in_(["pending"]),
                TradeSuggestion.trailing_stop_pct.isnot(None),
                TradeSuggestion.trailing_peak_price.isnot(None),
            ).all()

            if not candidates:
                return

            for s in candidates:
                try:
                    price = get_stock_price(s.symbol)
                    if not price or price <= 0:
                        continue

                    # Update peak if price has risen
                    if price > s.trailing_peak_price:
                        s.trailing_peak_price = price
                        log.info("trailing_peak_updated",
                                 symbol=s.symbol, peak=round(price, 2))
                        continue

                    # Check if price has dropped >= trailing_stop_pct below peak
                    stop_price = round(s.trailing_peak_price * (1 - s.trailing_stop_pct), 2)
                    if price <= stop_price:
                        log.info("trailing_stop_triggered",
                                 symbol=s.symbol,
                                 peak=round(s.trailing_peak_price, 2),
                                 stop=stop_price,
                                 current=round(price, 2))
                        # Expire the original suggestion
                        s.status = "expired"
                        s.review_note = (
                            f"Trailing stop triggered — new suggestion created "
                            f"at ${stop_price:.2f}"
                        )
                        # Create a fresh suggestion with updated limit price
                        create_suggestion(
                            symbol=s.symbol,
                            action=s.action,
                            quantity=s.quantity,
                            limit_price=stop_price,
                            order_type="LMT",
                            source=s.source or "portfolio",
                            tier=s.tier or "growth",
                            signal="trailing_stop_triggered",
                            rationale=(
                                f"TRAILING STOP TRIGGERED: {s.symbol} fell to "
                                f"${price:.2f}, which is {s.trailing_stop_pct*100:.0f}% "
                                f"below peak of ${s.trailing_peak_price:.2f}. "
                                f"Suggested limit: ${stop_price:.2f}. "
                                f"Requires manual approval."
                            ),
                            current_price=price,
                            sma_200=s.sma_200,
                            rank=0,
                            funding_source="n/a",
                            expires_hours=720,
                        )
                except Exception as e:
                    log.warning("trailing_stop_check_failed",
                                symbol=s.symbol, error=str(e))
    except Exception as e:
        log.error("trailing_stop_monitor_error", error=str(e))


def job_portfolio_review_orders(cfg):
    """Send the order for each review card the user approved BY HAND, and settle the cards whose
    order has ended. A card that was not approved on the dashboard is never touched;
    see src/portfolio/review_orders.py for the rules (manual only, position read first)."""
    from src.portfolio import review_orders
    from src.portfolio.connection import is_portfolio_connected
    try:
        if not is_portfolio_connected():
            return
        _ensure_event_loop()
        review_orders.run_review_orders()
    except Exception as e:
        log.error("portfolio_review_orders_error", error=str(e))
