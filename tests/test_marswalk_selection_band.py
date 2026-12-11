"""Selection bias (Rain 2026-12-11): the page mirrors the live random scan order; the Sunday sweep adds draws → luck band."""
from datetime import date, timedelta
from dataclasses import replace

from src.marswalk.engine import Params, run_regime
from src.marswalk.service import band_stats


def _weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _market(n=60):
    import math
    days = _weekdays(date(2024, 1, 2), n)
    m = {"^VIX": [(d, 18.0, 0.0) for d in days], "^IRX": [(d, 5.0, 0.0) for d in days],
         "^SPY": [(d, 500.0 * (1 + 0.004 * math.sin(i / 3)), 0.0) for i, d in enumerate(days)]}
    for j, sym in enumerate(("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")):
        m[sym] = [(d, 100.0 + 10 * j + 2.0 * math.sin(i / 2 + j), 0.35 + 0.05 * j) for i, d in enumerate(days)]
    return m


def _run(**kw):
    p = Params(universe_mode="static", start_capital=220_000.0, max_positions=2, worst_case_cap_pct=0.0, **kw)
    return run_regime("t", "t", "c", 0, ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"], _market(), p)


def test_random_mode_is_deterministic_per_seed_and_the_page_uses_it():
    from src.web.routes.marswalk import _build_params, _form_defaults
    pg = _build_params(_form_defaults())
    assert pg.selection_mode == "random" and pg.selection_seed == 0
    assert Params().selection_mode == "scan_order"                      # sweeps keep their default
    a = _run(selection_mode="random", selection_seed=0)
    b = _run(selection_mode="random", selection_seed=0)
    assert a["final_return_pct"] == b["final_return_pct"] and a["n_puts_sold"] == b["n_puts_sold"]
    c = _run(selection_mode="random", selection_seed=3)
    assert c["n_puts_sold"] > 0                                          # the draw trades; only the order differs


def test_band_stats():
    assert band_stats([3.0, -1.0, 7.0]) == (-1.0, 7.0, 3.0, 3)
    assert band_stats([4.0, 2.0]) == (2.0, 4.0, 3.0, 2)


def test_run_row_carries_band_columns():
    from src.marswalk.models import Run
    cols = {c.name for c in Run.__table__.columns}
    assert {"band_lo", "band_hi", "band_med", "band_n", "band_dd_hi"} <= cols


def test_card_headline_is_the_worst_draw_when_a_band_exists():
    """Rain 2026-12-11: the card shows the Low of the luck band, not the lucky draw."""
    src = open("src/web/routes/marswalk.py").read()
    assert "headline_raw = run.band_lo" in src and "headline_dd = max(run.max_drawdown_pct or 0.0, run.band_dd_hi)" in src
    tpl = open("src/web/templates/marswalk.html").read()
    assert "format(c.headline_raw)" in tpl and "format(c.headline_dd)" in tpl and "worst of {{ c.run.band_n }} scan-order draws" in tpl
