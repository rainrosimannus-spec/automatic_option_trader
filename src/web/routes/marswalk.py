"""
MarsWalk route — resilience-backtest dashboard.

Reads the isolated marswalk.db only. The config panel posts DTE/delta; Run-now
launches a background sweep across all regimes (engine + shared selection cores).
"""
from __future__ import annotations

import json
from dataclasses import asdict

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse

from src.web.template_engine import templates
from src.core.config import get_settings, StrategyConfig, RiskConfig
from src.marswalk.regimes import load_config
from src.marswalk.engine import Params
from src.marswalk.pricing import SHORT_DTE_K
from src.marswalk.models import get_mw_db, Run, Point
from src.marswalk import service
from src.core.logger import get_logger

log = get_logger(__name__)
router = APIRouter()


def _build_params(form: dict) -> Params:
    """Build engine Params from the dashboard form/account knobs PLUS overlay the
    detector/strategy TRIGGER fields read from the user's effective live config
    (get_settings().risk). This is the parity rule applied in the read direction:
    RiskConfig mirrors every Params trigger field 1:1 (config.py:271-306), so the
    backtest simulates exactly what the live trader would do under each regime —
    triggering the strangle / crash / cash-carry responses per the user's config.

    Used by BOTH the page-load matching path (GET, with the rendered defaults) and
    the "Run now" path (POST, with submitted form values) so their param signatures
    agree byte-for-byte. The account/DTE/delta knobs keep their existing sourcing
    (form defaults from Pydantic class defaults — the deliberate octoserver-stale-
    YAML workaround); only the trigger overlay reads get_settings().

    One naming seam: live `cash_carry_*` detector fields map to engine
    `high_vol_grind_*` (same detector, legacy engine name); the live
    `cash_carry_enabled` master switch maps to the `cash_carry_when_grind` action.
    """
    g = form.get
    r = get_settings().risk
    wc = get_settings().worst_case_cap
    return Params(
        # ── account / DTE / delta knobs — from the form ──
        dte_min=max(0, int(g("dte_min"))),
        dte_max=max(int(g("dte_min")), int(g("dte_max"))),
        delta_min=max(0.01, float(g("delta_min"))),
        delta_max=max(float(g("delta_min")), float(g("delta_max"))),
        put_min_premium=max(0.0, float(g("put_min_premium", 0.0) or 0.0)),
        cc_dte_min=max(0, int(g("cc_dte_min"))),
        cc_dte_max=max(int(g("cc_dte_min")), int(g("cc_dte_max"))),
        cc_delta_min=max(0.01, float(g("cc_delta_min"))),
        cc_delta_max=max(float(g("cc_delta_min")), float(g("cc_delta_max"))),
        cc_min_premium=max(0.0, float(g("cc_min_premium", 0.0) or 0.0)),
        start_capital=max(1000.0, float(g("start_nlv"))),
        total_exposure_pct=max(0.01, float(g("collateral_cap_pct")) / 100.0),
        short_dte_uplift_k=max(0.0, float(g("uplift_k", 1.0))),
        gap_stress=min(0.9, max(0.0, float(g("gap_stress_pct", 0)) / 100.0)),
        margin_on=bool(g("margin_on")),
        margin_multiple=max(1.0, min(10.0, float(g("margin_multiple", 5.0)))),
        max_positions=max(1, min(200, int(g("max_positions")))),
        iv_rank_min=max(0.0, min(100.0, float(g("iv_rank_min")))),
        vix_halt=max(10.0, min(100.0, float(g("vix_halt")))),
        max_margin_usage=max(0.05, min(2.0, float(g("max_margin_usage_pct")) / 100.0)),
        # ── triggers — from the user's live config (RiskConfig) ──
        high_vol_grind_enabled=r.cash_carry_detector_enabled,
        high_vol_grind_realized_vol_threshold=r.cash_carry_realized_vol_threshold,
        high_vol_grind_trend_window_days=r.cash_carry_trend_window_days,
        high_vol_grind_trend_max_abs_pct=r.cash_carry_trend_max_abs_pct,
        high_vol_grind_detect_window_days=r.cash_carry_detect_window_days,
        high_vol_grind_on_days_required=r.cash_carry_on_days_required,
        high_vol_grind_off_days_required=r.cash_carry_off_days_required,
        cash_carry_when_grind=r.cash_carry_enabled,
        strangle_when_grind=r.strangle_when_grind,
        strangle_call_delta_min=r.strangle_call_delta_min,
        strangle_call_delta_max=r.strangle_call_delta_max,
        crash_when_active_enabled=r.crash_when_active_enabled,
        crash_realized_vol_threshold=r.crash_realized_vol_threshold,
        crash_trend_abs_pct=r.crash_trend_abs_pct,
        crash_detect_window_days=r.crash_detect_window_days,
        crash_on_days_required=r.crash_on_days_required,
        crash_off_days_required=r.crash_off_days_required,
        crash_carry_when_active=r.crash_carry_when_active,
        crash_strangle_when_active=r.crash_strangle_when_active,
        # ── Phase-1 wheel rules + caps — from the user's live config (2026-11-25: the page ran the
        # pre-November rule set; it now mirrors what the trader actually enforces) ──
        wheel_stop_loss_enabled=r.wheel_stop_loss_enabled,
        wheel_stop_loss_pct=r.wheel_stop_loss_pct,
        # 2026-11-26 (Rain): stop 10% while SPY < MA200 → the sim's sell-off mode with ma 200, no
        # off-high condition, same-day on/off, action none, selloff_stop_pct = the live bear stop
        selloff_mode_enabled=bool(getattr(r, "wheel_stop_bear_enabled", False)),
        selloff_ma_days=200, selloff_off_high_pct=0.0, selloff_on_days=1, selloff_exit_days=1,
        selloff_action="none", selloff_stop_pct=float(getattr(r, "wheel_stop_bear_pct", 0.0) or 0.0),
        # 2026-12-05 (Rain): hold clock → the sim's wheel_max_hold_days (0 when off)
        wheel_max_hold_days=(int(getattr(r, "wheel_max_hold_days", 0) or 0)
                             if getattr(r, "wheel_hold_clock_enabled", False) else 0),
        cc_package_unwind_enabled=r.cc_package_unwind_enabled,
        cc_package_unwind_min_profit_pct=r.cc_package_unwind_min_profit_pct,
        cc_package_unwind_min_dte=r.cc_package_unwind_min_dte,
        cc_package_unwind_tiny_call_ask=float(getattr(r, "cc_package_unwind_tiny_call_ask", 0.0) or 0.0),
        cc_package_unwind_max_time_value_pct=float(getattr(r, "cc_package_unwind_max_time_value_pct", 0.0) or 0.0),
        max_single_name_notional_pct=r.max_single_name_notional_pct,
        max_single_name_one_lot_pct=r.max_single_name_one_lot_pct,
        put_reentry_cooldown_days=r.put_reentry_cooldown_days,
        put_reentry_cooldown_scope=r.put_reentry_cooldown_scope,
        put_universe_max_breach_rate=r.put_universe_max_breach_rate,
        put_otm_floor_mode=get_settings().strategy.put_otm_floor_mode,
        put_otm_realized_k=get_settings().strategy.put_otm_realized_k,
        worst_case_cap_pct=(wc.cap_pct if wc.enabled else 0.0),
        worst_case_single_gap=wc.single_gap,
        worst_case_stock_gap=wc.stock_gap,
        worst_case_index_gap=wc.index_gap,
        worst_case_index_carve_out_pct=wc.index_carve_out_pct,
        # 2026-12-05: the live sleeve's credit / max-loss floor (morning value; the sim has one scan a day)
        index_put_min_credit_ratio=float(getattr(getattr(get_settings(), "index_puts", None), "min_credit_ratio", 0.0) or 0.0),
        # Rain 2026-12-04: when the live sleeve runs the PUT-index shape, the page runs it too
        # (monthly ATM, cash-secured, no rules); the wheel is off on the page iff new puts are off live
        # 2026-12-11 (Rain: selection bias): live PutSeller.scan shuffles the universe before selling the first
        # qualifying names; the page mirrors that (seed 0). The Sunday sweep adds seeds 1..4 → luck band on the card.
        selection_mode="random", selection_seed=0,
        **_index_sleeve_params(),
    )


def _index_sleeve_params() -> dict:
    ip = getattr(get_settings(), "index_puts", None)
    if not ip or not ip.enabled:
        return {}
    if str(getattr(ip, "mode", "spread")) == "spread":
        # Rain 2026-12-11 ("why is XSP out when it is in in real life?"): the live spread sleeve is part of the book, so the
        # page's canonical run carries it, mirroring the live settings (one scan a day at the close ≈ the 10:10 ET 1-DTE scan).
        # The index leg is priced with the WPUT haircut (ATM level) × the OTM skew calibrated on the sleeve's own live quotes
        # (engine.py index_put_skew_*, Nov-Dec 2026 only; recalibrate on the live chain log in January).
        return dict(index_put_enabled=True, index_put_spread_enabled=bool(getattr(ip, "spread_enabled", True)),
                    index_put_spread_width_pct=float(getattr(ip, "spread_width_pct", 0.03) or 0.03),
                    index_put_max_loss_pct=float(getattr(ip, "max_loss_pct", 0.05) or 0.05),
                    index_put_dte=int(getattr(ip, "dte", 1) or 1), index_put_max_open=int(getattr(ip, "max_open", 1) or 1),
                    index_put_sigma_k=float(getattr(ip, "sigma_k", 2.0) or 2.0), index_put_sigma_source=str(getattr(ip, "sigma_source", "realized")),
                    index_put_otm_floor=float(getattr(ip, "otm_floor", 0.01) or 0.01), index_put_vix_max=float(getattr(ip, "vix_max", 35.0) or 35.0),
                    index_put_stop_mult=float(getattr(ip, "stop_mult", 0.0) or 0.0),
                    index_put_selloff_cut_pct=float(getattr(ip, "selloff_cut_5d_pct", 0.0) or 0.0),
                    index_put_selloff_cut_factor=float(getattr(ip, "selloff_cut_factor", 0.5) or 0.5),
                    index_put_selloff_pause_pct=float(getattr(ip, "selloff_pause_5d_pct", 0.0) or 0.0))
    if str(getattr(ip, "mode", "spread")) != "monthly_atm":
        return {}
    return dict(index_put_enabled=True, index_put_expiry_mode="monthly", index_put_strike_mode="atm",
                index_put_strike_step=1.0, index_put_sizing="cash_secured",
                index_put_notional_mult=float(getattr(ip, "monthly_notional_mult", 1.0) or 1.0),
                index_put_max_open=1, index_put_vix_max=999.0, index_put_stop_mult=0.0,
                index_put_spread_enabled=False, index_put_selloff_cut_pct=0.0, index_put_selloff_pause_pct=0.0,
                index_put_only=not bool(getattr(get_settings().strategy, "put_selling_enabled", True)))


def _active_triggers() -> dict:
    """Read-only snapshot of which detector/strategy triggers the live config has
    enabled — surfaced in the UI so the user can see what the scenario cards
    reflect. Keys map to human labels; values are bool ON/OFF."""
    r = get_settings().risk
    return {
        "high-vol-grind detector": r.cash_carry_detector_enabled,
        "strangle (on grind)": r.strangle_when_grind,
        "cash-carry (on grind)": r.cash_carry_enabled,
        "crash detector": r.crash_when_active_enabled,
        "strangle (on crash)": r.crash_strangle_when_active,
        "cash-carry (on crash)": r.crash_carry_when_active,
    }


_NOTE_KEYS = ("start_capital", "dte_min", "dte_max", "delta_min", "delta_max", "universe_mode",
              "selection_mode", "collateral_cap_pct", "max_positions", "wheel_stop_loss_pct", "selloff_stop_pct",
              "max_single_name_notional_pct", "short_dte_uplift_k", "margin_enabled")


def _params_note(run_params_json: str | None, canonical_json: str, limit: int = 6) -> str | None:
    """Human line on how a stored run's settings differ from the page's current form values.
    None when they match or cannot be compared."""
    try:
        a = json.loads(run_params_json or "{}"); b = json.loads(canonical_json or "{}")
    except Exception:
        return None
    diffs = []
    for k in list(_NOTE_KEYS) + sorted(set(a) | set(b)):
        if k in {d[0] for d in diffs} or a.get(k) == b.get(k):
            continue
        diffs.append((k, a.get(k), b.get(k)))
    if not diffs:
        return None
    def fmt(v):
        return f"{v:,.0f}" if isinstance(v, (int, float)) and abs(v) >= 1000 else str(v)
    parts = [f"{k} {fmt(x)} (form {fmt(y)})" for k, x, y in diffs[:limit]]
    if len(diffs) > limit:
        parts.append(f"+{len(diffs) - limit} more")
    return "; ".join(parts)


@router.get("/marswalk", response_class=HTMLResponse)
def marswalk_page(request: Request):
    from datetime import date
    today = date.today().isoformat()
    universe, regimes = load_config()

    # "Run now as it is" — defaults mirror the LIVE aggressive son-mode config
    # we committed in c522a8e + hybrid wheel 63d8ed8. Read from the Pydantic
    # class defaults (committed Python intent) instead of get_settings(), so
    # the UI shows the canonical aggressive setup even on hosts where
    # settings.yaml still carries stale pre-aggressive overrides (octoserver
    # YAML migration is task #48). No DB-driven last_params override — the
    # form always starts at the canonical live config, never at stale prior
    # runs. Put DTE is VIX-tiered in live; the US low/mid-VIX tier is 0-3.
    defaults = _form_defaults()

    # Canonical config signature: the engine Params the rendered defaults + the
    # user's live triggers produce, serialized exactly as save_run does
    # (engine.py: json.dumps(asdict(params))). Page-load shows ONLY runs matching
    # this signature, so the cards reflect the current configured triggers and
    # never the stale/experimental sweeps that share dte/delta but differ in the
    # trigger flags.
    canonical = _build_params(defaults)
    canonical_json = json.dumps(asdict(canonical))

    cards = []
    with get_mw_db() as db:
        for reg in regimes:
            run = (db.query(Run).filter_by(regime_id=reg.id)
                   .filter(Run.params_json == canonical_json)
                   .order_by(Run.created_at.desc()).first())
            stale = False
            if run is None:
                # 2026-11-25: a manual "Run now" with changed knobs writes a different signature and
                # _replace_prior drops the canonical rows, so the card went blank and the page looked
                # dead. Show the regime's latest run and say which settings it used.
                run = (db.query(Run).filter_by(regime_id=reg.id)
                       .order_by(Run.created_at.desc()).first())
                stale = run is not None
            chart = None
            if run:
                pts = (db.query(Point).filter_by(run_id=run.id)
                       .order_by(Point.date).all())
                if pts:
                    # Stored points include ~280d of pre-regime warmup (MA200
                    # + IV-rank baseline) during which the engine doesn't
                    # trade — that's why the chart had a long flat lead-in.
                    # Filter to the effective regime window (analog for forward
                    # scenarios, native otherwise).
                    eff_s, eff_e, _ = reg.effective_window(today)
                    in_window = [p for p in pts if eff_s <= p.date <= eff_e]
                    pts_to_show = in_window if in_window else pts
                    # Rebase the target curve so it starts at 0 at the first
                    # visible day. Engine computes target_pct as 24% compounded
                    # over days-since-engine-start, but the engine's start is
                    # ~280d BEFORE the regime window — so by the time the
                    # visible chart begins, target is already at ~19% absolute
                    # while actual is at 0%. The visual delta lied. Now both
                    # curves start at 0; what's plotted is the GAIN over the
                    # visible window vs the GAIN required at 24%/yr.
                    if pts_to_show:
                        actual_base = pts_to_show[0].return_pct
                        target_base = pts_to_show[0].target_pct
                    else:
                        actual_base = target_base = 0
                    chart = {
                        "labels": [p.date for p in pts_to_show],
                        "actual": [p.return_pct - actual_base for p in pts_to_show],
                        "target": [p.target_pct - target_base for p in pts_to_show],
                    }
            is_forward = str(reg.start) > today
            has_analog = is_forward and reg.historical_analog is not None
            # Annualize ONLY when window is long enough for the extrapolation
            # to be honest. Below this threshold, compounding the daily yield
            # to a year produces absurd numbers (e.g. carry_2024 18-day +9.9%
            # compounds to +573%/yr — mathematically valid but practically
            # meaningless). Short windows show raw % over Nd instead.
            ANNUAL_MIN_DAYS = 90
            eff_start, eff_end, _ = reg.effective_window(today)
            try:
                from datetime import date as _date
                days = max(1, (_date.fromisoformat(eff_end) - _date.fromisoformat(eff_start)).days)
            except Exception:
                days = 365
            # Rain 2026-12-11 ("I will see the Lows, right? I think this would be wise"): when a luck band exists
            # the card's headline is the WORST of the random scan-order draws (return and drawdown); the shown
            # draw (seed 0), the median and the best stay in the small print.
            headline_raw = run.final_return_pct if run else None
            headline_dd = run.max_drawdown_pct if run else None
            if run and run.band_n and run.band_lo is not None:
                headline_raw = run.band_lo
                if run.band_dd_hi is not None:
                    headline_dd = max(run.max_drawdown_pct or 0.0, run.band_dd_hi)
            final_annual_pct = None
            if (run and headline_raw is not None
                    and days >= ANNUAL_MIN_DAYS):
                base = 1 + headline_raw / 100.0
                # 2026-12-02: a wiped account (ai_crash −107%) gave a negative base → complex → 500 page
                final_annual_pct = -100.0 if base <= 0 else (base ** (365.0 / days) - 1) * 100.0
            cards.append({
                "regime": reg, "run": run, "chart": chart,
                "is_forward": is_forward, "has_analog": has_analog,
                "days": days,
                "headline_raw": headline_raw, "headline_dd": headline_dd,
                "final_annual_pct": final_annual_pct,
                "target_annual_pct": 24.0,   # TARGET_ANNUAL in engine.py
                "short_window": days < ANNUAL_MIN_DAYS,
                "stale": stale,
            })
    shown = [c["run"] for c in cards if c["run"] is not None]
    last_sweep_at = max((r.created_at for r in shown if r.created_at), default=None)
    stale_runs = [c["run"] for c in cards if c.get("stale")]
    params_note = _params_note(stale_runs[0].params_json, canonical_json) if stale_runs else None

    # First time this config is opened, no run matches the canonical signature.
    # Per the user's intent ("run it then first time"), auto-launch the sweep so
    # the cards populate with the current configured triggers. Guarded so it
    # fires once per signature (service.should_autorun) and never while a sweep
    # is already running — the page's 8s auto-refresh + running banner surface
    # progress, and matching rows appear as the sweep completes.
    if (any(c["run"] is None for c in cards)
            and not service.is_running()
            and service.should_autorun(canonical_json)):
        service.run_all_async(canonical, fetch=not _is_us_rth_now())

    return templates.TemplateResponse("marswalk.html", {
        "request": request,
        "cards": cards,
        "defaults": defaults,
        "active_triggers": _active_triggers(),
        "universe": universe,
        "running": service.is_running(),
        "status": service.status(),
        "last_sweep_at": last_sweep_at.strftime("%Y-%m-%d %H:%M UTC") if last_sweep_at else None,
        "params_note": params_note,
        "n_stale": len(stale_runs),
        "is_rth": _is_us_rth_now(),
    })


def _form_defaults() -> dict:
    """The form's default values = the canonical live config (see the comments inside). Pulled out of
    the page route (2026-11-26) so a test can check every default against the min/max the template
    puts on its input — the browser silently refuses to submit a form with a value outside them."""
    s = StrategyConfig()
    r = RiskConfig()
    # 2026-11-25 (Rain): the money actually put in — net deposits from the Flex ledger in USD at
    # the FX of each deposit date (the sim books in USD) — not a $4M stress test.
    default_nlv = _default_nlv()
    # Derive collateral_cap_pct + max_positions from the live NLV ramp (mirrors
    # risk._effective_total_exposure_pct + scheduler options-count ladder), not
    # the pre-ramp base. At $4M this lifts cap from 20% → 40%, which is what
    # the live trader would actually grant a $4M account. Otherwise the engine
    # would silently bind notional at $4M × 20% × 5x = $4M and flatline.
    ramp_cap_pct, ramp_max_pos = _nlv_ramp(default_nlv)
    defaults = {
        "dte_min": 0,
        "dte_max": 3,
        "delta_min": s.delta_min,
        "delta_max": s.delta_max,
        "put_min_premium": s.min_premium_put,
        "cc_dte_min": s.cc_dte_min,
        "cc_dte_max": s.cc_dte_max,
        "cc_delta_min": s.cc_delta_min,
        "cc_delta_max": s.cc_delta_max,
        "cc_min_premium": s.min_premium,
        # Account & deployment knobs — large-account stress test ($4M).
        "start_nlv": default_nlv,
        "collateral_cap_pct": ramp_cap_pct,
        # The calibrated short-DTE uplift (pricing.SHORT_DTE_K: 0.33 since the 2026-11-24 fidelity
        # audit against the account's own fills; 1.0 priced the same contracts at 1.61x reality).
        "uplift_k": SHORT_DTE_K,
        "gap_stress_pct": 0,
        # Live trades with IBKR portfolio margin → on by default.
        "margin_on": True,
        "margin_multiple": 5.0,
        "max_positions": ramp_max_pos,
        # Risk gates — aggressive son-mode values.
        "iv_rank_min": s.iv_rank_min,
        "vix_halt": r.vix_pause_threshold,
        # Son-mode 60% margin ceiling.
        "max_margin_usage_pct": round(r.max_margin_usage * 100, 1),
    }
    return defaults


def _default_nlv(fallback: float = 220_000.0) -> float:
    """Start capital for the page = net capital deposited into the options account (deposits −
    withdrawals, each at its deposit-date FX, in USD), rounded to the nearest $1,000 so the run
    signature stays stable. Falls back to `fallback` until the options Flex sync has filled the
    ledger. Rain 2026-11-25: "make the 220k dynamic, so the sum always represents the money
    actually put in"."""
    try:
        from src.web.routes.dashboard import _get_total_invested
        usd = float(_get_total_invested().get("usd") or 0.0)
        if usd >= 1_000:
            return float(round(usd / 1_000.0) * 1_000)
    except Exception:
        pass
    return float(fallback)


def _nlv_ramp(nlv: float) -> tuple[float, int]:
    """Return (collateral_cap_pct, max_positions) for a given NLV. Mirrors the
    JS mwApplyNlvRamp() ladder in templates/marswalk.html so server-rendered
    initial defaults match what the client would compute on user change.

    Why this matters: the engine treats params.total_exposure_pct > 0 as a
    fixed override and skips its own _exposure_ramp(prev_nlv) fallback. So if
    the form rendered the base 20% at $4M NLV, the engine would cap notional
    at $4M × 20% × 5x margin = $4M instead of the $4M × 40% × 5x = $8M the
    live system would actually grant a $4M account. This made backtests look
    flat — the cap was the binding constraint, not the strategy."""
    # Growth-mode 2026-05-26: cap converges with max_margin_usage (80%) at the
    # top tier — collateral and margin governors bind together. Smaller accounts
    # ramp up faster than before so the engine actually uses available capacity.
    if nlv >= 5_000_000:
        return 80.0, 75
    if nlv >= 4_000_000:
        return 80.0, 50
    if nlv >= 2_000_000:
        return 60.0, 50
    if nlv >=   500_000:
        return 40.0, 30
    if nlv >=   200_000:
        return 30.0, 15
    if nlv >=   100_000:
        return 25.0, 10
    if nlv >=    50_000:
        return 20.0,  8
    if nlv >=    25_000:
        return 20.0,  6
    return 20.0, 4


def _is_us_rth_now() -> bool:
    """NYSE regular trading hours check (Mon–Fri 09:30–16:00 ET, naive — no
    holiday/early-close detection). During RTH the live trader is hammering
    IBKR; the marswalk fetch contends for the portfolio lock and stalls. We
    flip to cached-only mode in that window."""
    from datetime import time
    try:
        from zoneinfo import ZoneInfo
    except Exception:
        return False  # fail open — keep prior fetch=True behavior
    from datetime import datetime as _dt
    now_et = _dt.now(ZoneInfo("America/New_York"))
    if now_et.weekday() >= 5:  # Sat=5, Sun=6
        return False
    return time(9, 30) <= now_et.time() <= time(16, 0)


@router.post("/marswalk/run")
def marswalk_run(
    dte_min: int = Form(...), dte_max: int = Form(...),
    delta_min: float = Form(...), delta_max: float = Form(...),
    put_min_premium: float = Form(0.0),
    cc_dte_min: int = Form(...), cc_dte_max: int = Form(...),
    cc_delta_min: float = Form(...), cc_delta_max: float = Form(...),
    cc_min_premium: float = Form(0.0),
    # Test configuration
    start_nlv: float = Form(100000), collateral_cap_pct: float = Form(20),
    uplift_k: float = Form(1.0), gap_stress_pct: float = Form(0),
    margin_on: str = Form(""), margin_multiple: float = Form(5.0),
    max_positions: int = Form(10),
    iv_rank_min: float = Form(20.0), vix_halt: float = Form(30.0),
    max_margin_usage_pct: float = Form(80.0),
):
    # Account/DTE/delta knobs come from the submitted form; the detector/strategy
    # triggers are overlaid from the live config inside _build_params (so a custom
    # "Run now" still simulates the user's configured triggers).
    params = _build_params({
        "dte_min": dte_min, "dte_max": dte_max,
        "delta_min": delta_min, "delta_max": delta_max,
        "put_min_premium": put_min_premium,
        "cc_dte_min": cc_dte_min, "cc_dte_max": cc_dte_max,
        "cc_delta_min": cc_delta_min, "cc_delta_max": cc_delta_max,
        "cc_min_premium": cc_min_premium,
        "start_nlv": start_nlv, "collateral_cap_pct": collateral_cap_pct,
        "uplift_k": uplift_k, "gap_stress_pct": gap_stress_pct,
        "margin_on": margin_on, "margin_multiple": margin_multiple,
        "max_positions": max_positions,
        "iv_rank_min": iv_rank_min, "vix_halt": vix_halt,
        "max_margin_usage_pct": max_margin_usage_pct,
    })
    # Auto-skip IBKR fetch during US RTH — the live trader saturates the
    # portfolio lock and the marswalk fetch otherwise stalls (45s per call ×
    # missing symbols). Off-hours, do the fresh fetch.
    fetch = not _is_us_rth_now()
    # 2026-11-26: the web server keeps no access log, so a pressed button left no trace at all.
    log.info("marswalk_run_requested", fetch=fetch, start_nlv=start_nlv, dte=f"{dte_min}-{dte_max}",
             delta=f"{delta_min}-{delta_max}", uplift_k=uplift_k, already_running=service.is_running())
    service.run_all_async(params, fetch=fetch)
    return RedirectResponse(url="/marswalk", status_code=303)


@router.get("/marswalk/status")
def marswalk_status():
    """Sweep progress for the page's 3-second poll: {active, msg, done, total, queued, finished_at}.
    Reads an in-memory dict only — answers even while the sweep thread is busy."""
    return JSONResponse(service.status())


# ── Short-DTE pricing calibration ────────────────────────────────────────
# Run via curl: curl -X POST http://localhost:<port>/marswalk/calibrate-pricing
# Snapshots live chain mids vs BSM theoretical for 0-7 DTE OTM puts across
# the universe, writes data/pricing_calibration_<YYYYMMDD>.jsonl. Must run
# in-process (uses portfolio IB singleton per ibkr-access-in-process-locked).
import threading as _threading
_calibration_state = {"active": False, "msg": "idle", "result": None}


def _run_calibration_thread():
    from tools.calibrate_short_dte_pricing import run_calibration
    _calibration_state["active"] = True
    _calibration_state["msg"] = "running"
    try:
        result = run_calibration()
        _calibration_state["result"] = result
        _calibration_state["msg"] = "done"
    except Exception as e:
        _calibration_state["result"] = {"status": "error", "msg": str(e)}
        _calibration_state["msg"] = "error"
    finally:
        _calibration_state["active"] = False


@router.post("/marswalk/calibrate-pricing")
def calibrate_pricing():
    """Trigger the short-DTE pricing calibration snapshot in a background thread.
    Returns immediately; check /marswalk/calibrate-pricing/status for progress."""
    if _calibration_state["active"]:
        return {"status": "already_running", "msg": _calibration_state["msg"]}
    _threading.Thread(target=_run_calibration_thread, daemon=True).start()
    return {"status": "started"}


@router.get("/marswalk/calibrate-pricing/status")
def calibrate_pricing_status():
    """Snapshot of the last calibration run."""
    return dict(_calibration_state)
