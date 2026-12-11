"""
MarsWalk orchestration: run the chosen params across all regimes.

Run-now launches this in a background thread (the sweep is heavy). A nightly
off-hours scheduler job calls run_all_regimes directly.
"""
from __future__ import annotations

import threading
from datetime import datetime

from src.core.logger import get_logger
from src.marswalk.regimes import load_config
from dataclasses import replace as _replace
from src.marswalk.engine import Params, run_regime, save_run
from src.marswalk import data as mw_data
from src.marswalk.synthetic import apply_halts, apply_shocks
from src.marswalk.models import get_mw_db, Run, Point
from src.marswalk import pit_universe as pit

log = get_logger("marswalk.service")

# Simple single-flight status (one sweep at a time).
_state = {"active": False, "msg": "idle", "done": 0, "total": 0, "queued": False, "finished_at": None}

# 2026-11-25: a "Run now" pressed while a sweep is active used to be dropped silently
# (run_all_regimes returned at its single-flight check). It is now queued — latest request
# wins — and starts the moment the active sweep ends.
_pending: list = []

# Signature of the last config we auto-launched a sweep for. Guards the GET-side
# "auto-run first time" so a config with no stored runs triggers exactly one sweep
# per process-life — even if some regimes error out and never produce a matching
# row, we don't re-launch on every page refresh. Manual "Run now" bypasses this.
_last_autorun_sig: str | None = None


def is_running() -> bool:
    return _state["active"]


def status() -> dict:
    return dict(_state)


def should_autorun(sig: str) -> bool:
    """Return True (and record `sig`) if we have NOT already auto-launched a sweep
    for this config signature this process. Records atomically so concurrent
    page-loads don't double-launch. Manual Run-now does not touch this guard."""
    global _last_autorun_sig
    if _last_autorun_sig == sig:
        return False
    _last_autorun_sig = sig
    return True


def _replace_prior(regime_id: str, params: Params) -> dict | None:
    """Drop the previous run for this regime+param-set so the page shows one
    current curve per regime (avoids pile-up). Returns the prior run's luck band when its
    parameters are byte-identical to the new ones, so a Run-button rerun (single draw) keeps
    the Sunday band instead of blanking it until the next sweep (2026-12-11)."""
    import json as _json
    from dataclasses import asdict as _asdict
    carried = None
    same = _json.dumps(_asdict(params))
    with get_mw_db() as db:
        prior = db.query(Run).filter_by(
            regime_id=regime_id, dte_min=params.dte_min, dte_max=params.dte_max,
            delta_min=params.delta_min, delta_max=params.delta_max,
        ).all()
        for r in prior:
            if r.band_n and r.params_json == same:
                carried = dict(band_lo=r.band_lo, band_hi=r.band_hi, band_med=r.band_med,
                               band_n=r.band_n, band_dd_hi=r.band_dd_hi)
            db.query(Point).filter_by(run_id=r.id).delete()
            db.delete(r)
    return carried


def _carry_band(regime_id: str, carried: dict) -> None:
    with get_mw_db() as db:
        run = db.query(Run).filter_by(regime_id=regime_id).order_by(Run.id.desc()).first()
        if run:
            for k, v in carried.items():
                setattr(run, k, v)


def band_stats(values: list[float]) -> tuple[float, float, float, int]:
    """(lo, hi, median, n) of the final returns across scan-order draws."""
    v = sorted(float(x) for x in values)
    n = len(v)
    med = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0
    return v[0], v[-1], med, n


def _attach_band(regime_id: str, values: list[float], dds: list[float] | None = None) -> None:
    lo, hi, med, n = band_stats(values)
    with get_mw_db() as db:
        run = db.query(Run).filter_by(regime_id=regime_id).order_by(Run.id.desc()).first()
        if run:
            run.band_lo, run.band_hi, run.band_med, run.band_n = lo, hi, med, n
            if dds:
                run.band_dd_hi = max(float(x) for x in dds)


def run_one_regime(reg, universe, params: Params, fetch: bool = True, band_draws: int = 0, state: dict | None = None):
    """One regime: data → PIT universe → synthetic transforms → run → save (+ luck band). Returns the result dict
    or None. Shared by run_all_regimes and by out-of-process runners (scripts) that parallelise regimes."""
    # Per-regime universe extension (e.g. broad-market names added
    # to gfc_2008/debt_2011/flash_2010 to test sector-diversified
    # wheel survival in pre-2015 windows). None for most regimes.
    ext = reg.universe_extension or []
    eff_universe = list(universe) + [s for s in ext if s not in universe]
    # Forward-scenario regimes use Yahoo for their historical analog
    # window — RTH-safe and free of IBKR contention. Always fetch
    # them regardless of the global `fetch` flag (which controls
    # the IBKR path).
    _, _, is_analog = reg.effective_window()
    if fetch or is_analog:
        mw_data.ensure_market_data(reg, eff_universe)
    market = mw_data.load_market(reg, eff_universe)
    if not market:
        log.warning("marswalk_no_data", regime=reg.id)
        return None
    # Point-in-time universe (2026-11-24 fidelity audit): replace the static list
    # with the as-of screen when the PIT store exists; index bars come from the regime.
    universe_schedule = None
    if getattr(params, "universe_mode", "static") == "pit" and pit.pit_available():
        try:
            pit_names, pit_market, universe_schedule = pit.regime_inputs(reg)
            if pit_names and universe_schedule:
                pit_market.update({k: v for k, v in market.items() if k.startswith("^")})
                market, eff_universe = pit_market, pit_names
                log.info("marswalk_pit_universe", regime=reg.id, names=len(pit_names),
                         rebalances=len(universe_schedule))
        except Exception as e:
            log.warning("marswalk_pit_universe_failed", regime=reg.id, error=str(e))
            universe_schedule = None
    # Synthetic exchange-blackout transform (blackout_3day etc.).
    # Drops halt-window bars + gaps the first post-halt bar.
    if reg.halts:
        market = apply_halts(market, reg.halts,
                             gap_open_pct=reg.gap_open_pct or 0.0)
    # Synthetic shock transform (stacked_2x etc.) — single-day
    # permanent equity gap with no halt period.
    if reg.shocks:
        market = apply_shocks(market, reg.shocks)
    # Price scaler for old regimes (stagflation_70s) so nominal $
    # levels match the $4M NLV scale. Returns unchanged.
    if reg.price_multiplier and reg.price_multiplier != 1.0:
        mult = float(reg.price_multiplier)
        market = {
            sym: [(b[0], b[1] * mult, b[2], *([b[3] * mult] if len(b) > 3 and b[3] else [])) for b in bars]
            for sym, bars in market.items()
        }
    earnings = mw_data.load_earnings(eff_universe)
    res = run_regime(reg.id, reg.name, reg.category, reg.rank,
                     eff_universe, market, params, earnings=earnings,
                     cash_yield_annual=reg.cash_yield_annual,
                     universe_schedule=universe_schedule)
    if res:
        carried = _replace_prior(reg.id, params)
        save_run(res)
        if carried and not band_draws:
            _carry_band(reg.id, carried)
        log.info("marswalk_run_done", regime=reg.id,
                 final=res["final_return_pct"], target=res["target_return_pct"])
        if band_draws > 0 and getattr(params, "selection_mode", "") == "random":
            finals = [res["final_return_pct"]]
            dds = [res["max_drawdown_pct"]]
            for k in range(1, band_draws + 1):
                if state is not None:
                    state["msg"] = f"running {reg.id} — luck draw {k}/{band_draws}"
                r2 = run_regime(reg.id, reg.name, reg.category, reg.rank, eff_universe, market,
                                _replace(params, selection_seed=k), earnings=earnings,
                                cash_yield_annual=reg.cash_yield_annual, universe_schedule=universe_schedule)
                if r2:
                    finals.append(r2["final_return_pct"])
                    dds.append(r2["max_drawdown_pct"])
            _attach_band(reg.id, finals, dds)
            lo, hi, med, n = band_stats(finals)
            log.info("marswalk_luck_band", regime=reg.id, lo=round(lo, 1), hi=round(hi, 1), med=round(med, 1), n=n)
    return res


def run_all_regimes(params: Params, fetch: bool = True, band_draws: int = 0):
    """Synchronous sweep over all regimes under one param set. `band_draws` > 0 (random selection mode only)
    re-runs each regime under seeds 1..n and stores the luck band (lo/hi/median of the final return) on the
    saved run — the Sunday sweep does this; the Run button runs a single draw (2026-12-11, selection bias)."""
    if _state["active"]:
        log.info("marswalk_sweep_already_running")
        return
    universe, regimes = load_config()
    _state.update(active=True, msg="starting", done=0, total=len(regimes))
    try:
        for reg in regimes:
            _state["msg"] = f"running {reg.id}"
            try:
                run_one_regime(reg, universe, params, fetch, band_draws, _state)
            except Exception as e:
                log.warning("marswalk_regime_failed", regime=reg.id, error=str(e))
            _state["done"] += 1
        _state["msg"] = "done"
    finally:
        _state["active"] = False
        _state["finished_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        _drain_pending()


def _drain_pending() -> bool:
    """Start the queued sweep, if any. True when one was started."""
    if not _pending or _state["active"]:
        return False
    params, fetch, band = _pending.pop()
    _pending.clear()
    _state["queued"] = False
    log.info("marswalk_sweep_dequeued")
    run_all_async(params, fetch, band)
    return True


def run_all_async(params: Params, fetch: bool = True, band_draws: int = 0):
    if _state["active"]:
        _pending[:] = [(params, fetch, band_draws)]          # latest request wins
        _state["queued"] = True
        log.info("marswalk_sweep_queued")
        return
    threading.Thread(target=run_all_regimes, args=(params, fetch, band_draws), daemon=True).start()
