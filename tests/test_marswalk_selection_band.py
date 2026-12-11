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
    assert "format(hl_raw)" in tpl and "format(hl_dd)" in tpl and "worst of {{ c.run.band_n }} scan-order draws" in tpl


def test_rerun_with_identical_params_keeps_the_luck_band(tmp_path, monkeypatch):
    """Run button after a Sunday sweep: same params → the band is carried onto the new run; changed params → gone."""
    import json
    from dataclasses import asdict
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from contextlib import contextmanager
    from src.marswalk import models, service
    from src.marswalk.engine import Params
    eng = create_engine(f"sqlite:///{tmp_path}/mw.db"); models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)

    @contextmanager
    def _db():
        s = S()
        try:
            yield s; s.commit()
        finally:
            s.close()
    monkeypatch.setattr(service, "get_mw_db", _db)
    p = Params(selection_mode="random")
    with _db() as db:
        db.add(models.Run(regime_id="r1", regime_name="n", category="c", rank=1, dte_min=p.dte_min, dte_max=p.dte_max,
                          delta_min=p.delta_min, delta_max=p.delta_max, params_json=json.dumps(asdict(p)),
                          start_capital=1, final_nlv=1, final_return_pct=5.0, target_return_pct=1, max_drawdown_pct=1,
                          n_trades=0, n_assignments=0, status="done",
                          band_lo=1.0, band_hi=9.0, band_med=5.0, band_n=5, band_dd_hi=12.0))
    carried = service._replace_prior("r1", p)
    assert carried == dict(band_lo=1.0, band_hi=9.0, band_med=5.0, band_n=5, band_dd_hi=12.0)
    with _db() as db:
        assert db.query(models.Run).count() == 0
        db.add(models.Run(regime_id="r1", regime_name="n", category="c", rank=1, dte_min=p.dte_min, dte_max=p.dte_max,
                          delta_min=p.delta_min, delta_max=p.delta_max, params_json=json.dumps(asdict(p)),
                          start_capital=1, final_nlv=1, final_return_pct=5.0, target_return_pct=1, max_drawdown_pct=1,
                          n_trades=0, n_assignments=0, status="done"))
    service._carry_band("r1", carried)
    with _db() as db:
        r = db.query(models.Run).one(); assert (r.band_lo, r.band_hi, r.band_n, r.band_dd_hi) == (1.0, 9.0, 5, 12.0)
    # changed params → no carry
    assert service._replace_prior("r1", Params(selection_mode="random", selection_seed=7)) is None
