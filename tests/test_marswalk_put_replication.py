"""PUT-index replication knobs in MarsWalk (Rain 2026-12-04): defaults leave the XSP sleeve byte-identical;
monthly/weekly expiries land on the 3rd Friday / next Friday (holiday → prior session); ATM strike sits on
the grid at or below spot; cash-secured sizing is NLV / (strike × 100); ^IRX accrues by calendar days."""
from datetime import date, timedelta

from dataclasses import replace

from src.marswalk.engine import Params, run_regime, _next_expiry_index, _third_friday


def test_new_knobs_default_to_the_xsp_sleeve():
    p = Params()
    assert p.index_put_expiry_mode == "trading_days" and p.index_put_strike_mode == "sigma"
    assert p.index_put_sizing == "margin" and p.index_put_notional_mult == 1.0
    assert p.index_put_strike_step == 1.0 and p.cash_yield_from_irx is False


def test_third_friday():
    assert _third_friday(2026, 12) == date(2026, 12, 18)
    assert _third_friday(2027, 1) == date(2027, 1, 15)
    assert _third_friday(2026, 5) == date(2026, 5, 15)


def _weekdays(start: date, n: int, skip=()):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5 and d not in skip:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_monthly_expiry_rolls_to_the_next_third_friday_and_skips_holidays():
    # pretend the April 3rd Friday (04-17) is a holiday: the April expiry settles Thursday 04-16
    dates = _weekdays(date(2026, 3, 2), 60, skip={date(2026, 4, 17)})
    i = dates.index(date(2026, 3, 10))
    assert dates[_next_expiry_index(dates, i, "monthly")] == date(2026, 3, 20)
    # on the 3rd Friday itself the new put goes to NEXT month's, which falls on the holiday → Thursday
    i = dates.index(date(2026, 3, 20))
    assert dates[_next_expiry_index(dates, i, "monthly")] == date(2026, 4, 16)
    # weekly: next Friday strictly after today
    i = dates.index(date(2026, 3, 11))
    assert dates[_next_expiry_index(dates, i, "weekly")] == date(2026, 3, 13)
    i = dates.index(date(2026, 3, 13))
    assert dates[_next_expiry_index(dates, i, "weekly")] == date(2026, 3, 20)
    # clamps to the window end
    assert _next_expiry_index(dates, len(dates) - 2, "monthly") == len(dates) - 1


def _market(n=70, spot=680.0, vix=18.0):
    days = _weekdays(date(2024, 1, 2), n)
    return {"^IDX": [(d, spot, 0.0) for d in days], "^VIX": [(d, vix, 0.0) for d in days],
            "^IRX": [(d, 5.0, 0.0) for d in days]}


def _base(**kw):
    p = dict(index_put_enabled=True, index_put_only=True, index_put_max_open=1, vix_halt=999.0,
             index_put_vix_max=999.0, index_put_stop_mult=0.0, worst_case_cap_pct=0.0, daily_cb_pct=9.0,
             start_capital=220_000.0)
    p.update(kw)
    return Params(**p)


def test_atm_cash_secured_books_nlv_over_strike_contracts_on_the_grid():
    m = _market(spot=683.7)
    led = []
    res = run_regime("t", "t", "c", 0, [], m, _base(index_put_expiry_mode="monthly", index_put_strike_mode="atm",
                                                     index_put_strike_step=5.0, index_put_sizing="cash_secured"),
                     ledger=led)
    # flat spot: every monthly put expires worthless, premium is kept
    assert res["n_index_puts"] >= 2 and res["n_index_itm"] == 0
    # 220k / (680 × 100) = 3 contracts at the 5-point grid strike 680
    first_premium_per_contract = res["index_premium_sum"] / 100  # Σ bid × 100 × qty
    assert first_premium_per_contract > 0
    assert res["final_nlv"] > 220_000


def test_explicit_old_values_reproduce_the_default_run():
    m = _market()
    a = run_regime("t", "t", "c", 0, [], m, _base())
    b = run_regime("t", "t", "c", 0, [], m, _base(index_put_expiry_mode="trading_days", index_put_strike_mode="sigma",
                                                   index_put_sizing="margin", cash_yield_from_irx=False))
    assert a["points"] == b["points"] and a["n_index_puts"] == b["n_index_puts"]


def test_irx_accrues_tbill_yield_by_calendar_days():
    m = _market(n=30)
    off = run_regime("t", "t", "c", 0, [], m, _base(index_put_enabled=False))
    on = run_regime("t", "t", "c", 0, [], m, _base(index_put_enabled=False, cash_yield_from_irx=True))
    assert off["cash_yield_total"] == 0.0
    span_days = (m["^IDX"][-1][0] - m["^IDX"][0][0]).days + 1       # includes the weekends
    expect = 220_000 * 0.05 * span_days / 365
    assert abs(on["cash_yield_total"] - expect) < expect * 0.02


def test_index_haircut_scales_time_value_only(monkeypatch):
    """Rain 2026-12-11: short-dated index premium ×0.33 (WPUT calibration), monthly untouched, intrinsic never cut."""
    from src.marswalk.engine import index_haircut_factor, index_put_price
    p = Params()
    assert p.index_put_haircut_enabled and p.index_put_haircut_short == 0.75 and p.index_put_haircut_vix_slope == 0.01
    d = date(2026, 12, 11)
    p = replace(p, index_put_haircut_vix_slope=0.0, index_put_haircut_short=0.84)                   # flat level for the shape checks
    assert index_haircut_factor(p, date(2026, 12, 14), d) == 0.84                     # 3 days
    assert index_haircut_factor(p, date(2026, 12, 18), d) == 0.84                     # 7 days
    assert index_haircut_factor(p, date(2027, 1, 15), d) == 1.0                       # 35 days: monthly PUT index unchanged
    assert 0.84 < index_haircut_factor(p, date(2026, 12, 27), d) < 1.0                # 16 days: on the ramp
    assert index_haircut_factor(replace(p, index_put_haircut_enabled=False), date(2026, 12, 14), d) == 1.0
    from src.marswalk import pricing
    exp = date(2026, 12, 14)
    raw = pricing.value_put(680.0, 670.0, "20261214", d, 0.18, 0.0)                   # OTM: all time value
    assert abs(index_put_price(replace(p, index_put_skew_enabled=False), 680.0, 670.0, exp, d, 0.18) - 0.84 * raw) < 1e-9
    raw_itm = pricing.value_put(650.0, 670.0, "20261214", d, 0.18, 0.0)               # ITM: intrinsic 20 kept whole
    cut = index_put_price(p, 650.0, 670.0, exp, d, 0.18)
    assert cut >= 20.0 and abs(cut - (20.0 + 0.84 * max(0.0, raw_itm - 20.0))) < 1e-9   # the synthetic mid can sit under parity: never below intrinsic
    assert index_put_price(p, 650.0, 670.0, exp, date(2026, 12, 15), 0.18) == 20.0    # after expiry: intrinsic


def test_index_skew_lifts_far_otm_short_dated_only():
    """Live chain log 2026-11: IV/VIX 1.09 ATM → 1.5–1.6 at ≥ 2.5σ for 1-DTE XSP puts; monthly and ATM untouched."""
    from src.marswalk.engine import index_skew_mult, index_put_price
    assert Params().index_put_skew_enabled and Params().index_put_skew_slope == 0.28 and Params().index_put_skew_vix_slope == 0.03
    p = replace(Params(), index_put_skew_slope=0.32, index_put_skew_vix_slope=0.0)       # flat slope for the shape checks
    d = date(2026, 12, 11)
    exp1 = date(2026, 12, 12)
    assert index_skew_mult(p, 700.0, 700.0, exp1, d, 0.18) == 1.0                      # ATM
    assert index_skew_mult(p, 700.0, 710.0, exp1, d, 0.18) == 1.0                      # ITM
    m2 = index_skew_mult(p, 700.0, 700.0 * (1 - 2 * 0.18 / 365 ** 0.5), exp1, d, 0.18)  # exactly 2σ
    assert abs(m2 - 1.64) < 0.02
    assert abs(index_skew_mult(p, 700.0, 600.0, exp1, d, 0.18) - 1.96) < 1e-9        # capped at zcap 3.0
    assert index_skew_mult(p, 700.0, 600.0, date(2027, 1, 20), d, 0.18) == 1.0        # 40 d: ramp weight 0
    assert index_skew_mult(replace(p, index_put_skew_enabled=False), 700.0, 600.0, exp1, d, 0.18) == 1.0
    far = index_put_price(p, 700.0, 680.0, exp1, d, 0.18)
    flat = index_put_price(replace(p, index_put_skew_enabled=False), 700.0, 680.0, exp1, d, 0.18)
    assert far > 3 * flat                                                           # the far-OTM leg is no longer ~free
    assert index_put_price(p, 700.0, 720.0, exp1, d, 0.18) >= 20.0                 # intrinsic kept whole


def test_index_entry_at_open_uses_the_days_open_and_falls_back_to_the_close():
    """Rain 2026-12-11: the live sleeve sells at 10:10 ET; the sim enters on the day's open (4th bar element) when present."""
    from src.marswalk.engine import run_regime
    days = _weekdays(date(2024, 1, 2), 40)
    # closes wiggle ±0.5 % (so σ20 > 0 and the 2σ rule sells); the open sits 1.5 % below each close, so every
    # open-entry strike must land below every close-entry strike
    import math
    closes = [680.0 * (1 + 0.005 * math.sin(i)) for i in range(len(days))]
    m4 = {"^IDX": [(d, c, 0.0, c * 0.985) for d, c in zip(days, closes)], "^VIX": [(d, 18.0, 0.0) for d in days],
          "^IRX": [(d, 5.0, 0.0) for d in days]}
    m3 = {"^IDX": [(d, c, 0.0) for d, c in zip(days, closes)], "^VIX": m4["^VIX"], "^IRX": m4["^IRX"]}
    kw = dict(index_put_spread_enabled=True, index_put_spread_width_pct=0.03, index_put_max_loss_pct=0.10,
              index_put_dte=1, index_put_sigma_k=2.0, index_put_otm_floor=0.01, index_put_min_credit_ratio=0.0)
    assert Params().index_put_entry == "open"
    led_open, led_close, led_fallback = [], [], []
    run_regime("t", "t", "c", 0, [], m4, _base(**kw), ledger=led_open)
    run_regime("t", "t", "c", 0, [], m4, _base(index_put_entry="close", **kw), ledger=led_close)
    run_regime("t", "t", "c", 0, [], m3, _base(**kw), ledger=led_fallback)
    def strikes(led):
        return [e["strike"] for e in led if "index" in str(e.get("kind", "")) and "strike" in e]
    s_open, s_close, s_fb = strikes(led_open), strikes(led_close), strikes(led_fallback)
    assert s_open and s_close and s_fb
    assert max(s_open) < min(s_close)            # every open-entry strike is below every close-entry strike
    assert s_fb == s_close                       # no open in the bars → identical to close entry
    assert {e["entry"] for e in led_open if e.get("kind") == "index_put_sell"} == {"open"}
    assert {e["entry"] for e in led_fallback if e.get("kind") == "index_put_sell"} == {"close"}


def test_index_skew_steepens_with_vix_and_stops_at_the_data_edge():
    from src.marswalk.engine import index_skew_mult
    p = Params(); d = date(2026, 12, 11); exp1 = date(2026, 12, 12)
    def m(vix): return index_skew_mult(p, 700.0, 600.0, exp1, d, vix / 100)        # deep OTM → z capped at 3
    assert abs(m(20) - (1 + 0.28 * 3)) < 1e-9
    assert abs(m(13) - (1 + 0.07 * 3)) < 1e-9 and abs(m(30) - (1 + 0.58 * 3)) < 1e-9
    assert m(35) == m(30) and m(8) == m(10)                                           # clamped to the measured range
    assert m(13) < m(20) < m(28)
