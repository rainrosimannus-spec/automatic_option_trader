"""The five 2026-11-04 rules ship in MarsWalk with defaults that leave every prior run
byte-identical (verified on tariff_2025 + svb_2023 against the HEAD engine on 2026-11-04)."""
from src.marswalk.engine import Params


def test_sim_defaults_are_inert():
    p = Params()
    assert p.wheel_stop_loss_enabled is False and p.wheel_stop_loss_pct == 0.08
    assert p.cc_package_unwind_enabled is False and p.cc_package_unwind_min_profit_pct == 0.005
    assert p.put_otm_floor_mode == "flat"
    assert p.put_universe_max_breach_rate == 1.0
    assert p.max_single_name_notional_pct == 0.25   # sim keeps the old cap; sweeps pass 0.10
    # 2026-12-07 market gate ships inert in the sim (live ON)
    assert p.wheel_stop_market_gate_enabled is False and p.wheel_stop_hard_pct == 0.0
    assert p.wheel_stop_market_gate_dd == 0.08 and p.wheel_stop_market_gate_lookback == 60


def test_knobs_accept_overrides():
    p = Params(wheel_stop_loss_enabled=True, cc_package_unwind_enabled=True,
               put_otm_floor_mode="realized", put_universe_max_breach_rate=0.30,
               max_single_name_notional_pct=0.10)
    assert p.wheel_stop_loss_enabled and p.cc_package_unwind_enabled
    assert p.put_otm_floor_mode == "realized" and p.put_universe_max_breach_rate == 0.30


def test_sleeve_wing_and_hedge_defaults_are_inert():
    p = Params()
    assert p.index_put_enabled is False and p.index_put_spread_enabled is False
    assert p.index_put_spread_width_pct == 0.03 and p.index_put_max_loss_pct == 0.10
    assert p.hedge_enabled is False and p.hedge_otm_pct == 0.05 and p.hedge_budget_pct == 0.04


# ── 2026-11-24 fidelity audit (Rain): the sim printed +61% on the account's own window where the
# account did −5% (USD). Defaults now carry the measured corrections. ──

def test_fidelity_defaults_are_fill_calibrated():
    from src.marswalk import pricing
    p = Params()
    assert p.short_dte_uplift_k == 0.33 and pricing.SHORT_DTE_K == 0.33
    assert p.put_commission_per_contract == 0.80 and p.cc_commission_per_contract == 0.80
    assert p.put_strike_mode == "otm_pct" and p.put_strike_otm_pct == 0.025


def test_uplift_matches_measured_implied_over_realized():
    """162 real fills: implied/RV20 1.51 at 0-1 DTE, 1.21 at 2-3, 1.05 at 4-7."""
    from src.marswalk.pricing import effective_iv
    assert abs(effective_iv(1.0, 3) - 1.19) < 0.03
    assert abs(effective_iv(1.0, 0) - 1.33) < 0.01
    assert effective_iv(1.0, 7) == 1.0


def test_pick_put_candidate_otm_mode_and_score_mode():
    from types import SimpleNamespace as NS
    from src.marswalk.engine import _pick_put_candidate
    cands = [NS(strike=95.0, bid=0.60, score=10.0), NS(strike=97.0, bid=1.20, score=30.0),
             NS(strike=97.5, bid=1.40, score=25.0), NS(strike=92.0, bid=0.30, score=5.0)]
    p = Params()                                   # otm_pct 2.5% of 100 → target 97.5
    assert _pick_put_candidate(cands, 100.0, p).strike == 97.5
    p2 = Params(put_strike_otm_pct=0.03)           # target 97.0
    assert _pick_put_candidate(cands, 100.0, p2).strike == 97.0
    p3 = Params(put_strike_mode="score")           # old behaviour: best score
    assert _pick_put_candidate(cands, 100.0, p3).strike == 97.0 and _pick_put_candidate(cands, 100.0, p3).score == 30.0
    assert _pick_put_candidate(cands, 0.0, p).score == 30.0   # no spot → falls back to score


def test_ledger_is_optional_and_records_events():
    import inspect
    from src.marswalk import engine
    assert "ledger: list | None = None" in inspect.getsource(engine.run_regime)
    src = inspect.getsource(engine.run_regime)
    for kind in ("put_sold", "put_assigned", "put_expired", "cc_sold", "called_away", "stop", "cc_unwind"):
        assert f'_led("{kind}"' in src


def test_marswalk_page_start_nlv_is_the_money_put_in(monkeypatch):
    """2026-11-25 (Rain): the page's start capital = net deposits in USD (deposit-date FX), rounded to $1k;
    falls back to 220k while the deposit ledger is empty."""
    from src.web.routes import marswalk as m
    import src.web.routes.dashboard as dash
    monkeypatch.setattr(dash, "_get_total_invested", lambda: {"usd": 251116.7, "base": 220000.0})
    assert m._default_nlv() == 251_000.0
    monkeypatch.setattr(dash, "_get_total_invested", lambda: {"usd": 0.0, "base": 0.0})
    assert m._default_nlv() == 220_000.0
    monkeypatch.setattr(dash, "_get_total_invested", lambda: (_ for _ in ()).throw(RuntimeError("no ledger")))
    assert m._default_nlv() == 220_000.0



# ── 2026-11-25 (Rain: "MarsWalk is doing nothing when pushed to run") ─────────────────────────

def test_run_now_during_a_sweep_is_queued_not_dropped(monkeypatch):
    from src.marswalk import service as svc
    from src.marswalk.engine import Params
    started = []
    class FakeThread:
        def __init__(self, target=None, args=(), daemon=None):
            started.append((target, args))
        def start(self):
            pass
    monkeypatch.setattr(svc.threading, "Thread", FakeThread)
    svc._pending.clear()
    svc._state.update(active=True, queued=False)
    p = Params(start_capital=123_000.0)
    svc.run_all_async(p, fetch=False)
    assert started == [] and svc._pending == [(p, False, 0)] and svc.status()["queued"] is True
    svc._state["active"] = False
    assert svc._drain_pending() is True
    assert started and started[0][0] is svc.run_all_regimes and started[0][1] == (p, False, 0)
    assert svc._pending == [] and svc.status()["queued"] is False
    assert svc._drain_pending() is False


def test_params_note_names_the_settings_that_differ():
    import json
    from src.web.routes.marswalk import _params_note
    canon = json.dumps({"start_capital": 251000.0, "dte_min": 0, "dte_max": 3, "universe_mode": "pit", "x": 1})
    assert _params_note(canon, canon) is None
    other = json.dumps({"start_capital": 4000000.0, "dte_min": 0, "dte_max": 5, "universe_mode": "static", "x": 1})
    note = _params_note(other, canon)
    assert "start_capital 4,000,000 (form 251,000)" in note
    assert "dte_max 5 (form 3)" in note and "universe_mode static (form pit)" in note
    assert _params_note(None, canon) is not None       # empty params: every form key differs
    assert _params_note("not json", canon) is None



# ── 2026-11-25 (Rain): sell-off mode — a trigger for the Q4-2018 "quiet crash" ─────────────────

def test_selloff_mode_defaults_are_inert():
    p = Params()
    assert p.selloff_mode_enabled is False and p.selloff_action == "cash" and p.selloff_stop_pct == 0.0
    assert p.selloff_ma_days == 50 and p.selloff_off_high_pct == 0.04 and p.selloff_exit_days == 3


def test_selloff_state_machine_on_a_q4_2018_shaped_path():
    from src.marswalk.engine import selloff_update
    kw = dict(off_high_pct=0.04, on_days=1, exit_days=3)
    st = (False, 0, 0)
    # Oct 3-9 2018: below the high by <4%, still above/at the SMA → nothing
    for close, sma, high in ((291.7, 287.4, 293.6), (289.4, 287.5, 293.6), (287.4, 287.9, 293.6)):
        *st, ev = selloff_update(*st, close, sma, high, **kw); assert ev is None and st[0] is False
    # Oct 10: 278.3 vs SMA 287.8, high 293.6 → -5.2% → arms the same close
    *st, ev = selloff_update(*st, 278.3, 287.8, 293.6, **kw); assert ev == "on" and st[0] is True
    # a bounce that stays below the SMA keeps it armed and does not count toward the exit
    *st, ev = selloff_update(*st, 276.2, 286.9, 293.6, **kw); assert ev is None and st[0] is True and st[2] == 0
    # three closes back above the SMA → off on the third
    for i, close in enumerate((290.0, 291.0, 292.0)):
        *st, ev = selloff_update(*st, close, 285.0, 293.6, **kw)
        assert (ev == "off") is (i == 2)
    assert st[0] is False
    # on_days 2 needs two raw closes
    st = (False, 0, 0)
    *st, ev = selloff_update(*st, 278.3, 287.8, 293.6, off_high_pct=0.04, on_days=2, exit_days=3); assert ev is None
    *st, ev = selloff_update(*st, 272.2, 287.0, 293.6, off_high_pct=0.04, on_days=2, exit_days=3); assert ev == "on"



def test_marswalk_page_mirrors_the_live_bear_stop(monkeypatch):
    """The dashboard sweep must run the stop the trader enforces: 10% while SPY < MA200."""
    from src.web.routes import marswalk as m
    from src.core.config import get_settings
    r = get_settings().risk
    form = {"dte_min": 0, "dte_max": 3, "delta_min": 0.20, "delta_max": 0.30, "put_min_premium": 0.0,
            "cc_dte_min": 1, "cc_dte_max": 7, "cc_delta_min": 0.30, "cc_delta_max": 0.45, "cc_min_premium": 0.0,
            "start_nlv": 251000.0, "collateral_cap_pct": 30, "uplift_k": 0.33, "gap_stress_pct": 0,
            "margin_on": True, "margin_multiple": 5.0, "max_positions": 15, "iv_rank_min": 20.0,
            "vix_halt": 35.0, "max_margin_usage_pct": 80.0}
    p = m._build_params(form)
    assert p.selloff_mode_enabled is bool(r.wheel_stop_bear_enabled)
    assert p.selloff_ma_days == 200 and p.selloff_off_high_pct == 0.0 and p.selloff_action == "none"
    assert p.selloff_on_days == 1 and p.selloff_exit_days == 1
    assert p.selloff_stop_pct == float(r.wheel_stop_bear_pct)
    assert p.wheel_stop_loss_pct == float(r.wheel_stop_loss_pct)


def test_hold_clock_knob_defaults_off():
    """wheel_max_hold_days ships 0 (= off) so every existing run stays byte-identical."""
    assert Params().wheel_max_hold_days == 0
