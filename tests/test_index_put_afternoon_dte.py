"""Rain 2026-12-01: the afternoon XSP scan sells the 2-DTE expiry (afternoon_dte), the morning keeps dte.
The 14:10 ET 1-DTE bid was ~¼ of the morning's (under min_bid) and at max_open 2 the slot was taken anyway."""
from datetime import datetime, date, timedelta
from contextlib import contextmanager

import pytz

from src.core.config import IndexPutConfig
from src.strategy import index_puts as ip

ET = pytz.timezone("US/Eastern")


def _seller(**kw):
    s = ip.IndexPutSeller.__new__(ip.IndexPutSeller)
    s.cfg = IndexPutConfig(enabled=True, dry_run=False, **kw)
    s.risk = None
    return s


def _at(h, m):
    return ET.localize(datetime(2026, 12, 1, h, m))


def test_default_is_one_dte_for_every_scan():
    s = _seller()
    assert s.cfg.afternoon_dte == 0
    assert s.dte_for(_at(10, 10)) == 1 and s.dte_for(_at(14, 10)) == 1


def test_afternoon_dte_applies_from_noon_et():
    s = _seller(afternoon_dte=2)
    assert s.dte_for(_at(10, 10)) == 1
    assert s.dte_for(_at(11, 59)) == 1
    assert s.dte_for(_at(12, 0)) == 2
    assert s.dte_for(_at(14, 10)) == 2


def test_live_settings_shape_three_spreads_at_a_third_each():
    """max_open 3 at 10% total = 3.33% per spread; the sleeve total does not grow."""
    assert abs(ip.per_position_max_loss_pct(0.10, 3) - 0.10 / 3) < 1e-12


def test_scan_prices_the_afternoon_expiry_and_widens_the_strike(monkeypatch):
    """The scan must hand its own dte to pick_expiry AND to the σ√dte strike rule."""
    import src.broker.market_data as md
    import src.portfolio.fmp as fmp
    today = date.today()                                   # scan() uses date.today() itself
    exps = [(today + timedelta(days=i)).strftime("%Y%m%d") for i in range(0, 10)]
    seen = {}

    @contextmanager
    def fake_db():
        yield object()

    s = _seller(afternoon_dte=2, max_open=3)
    monkeypatch.setattr(s, "_gates", lambda: (True, ""))
    monkeypatch.setattr(s, "_open_positions", lambda db: [])
    monkeypatch.setattr(s, "_log_chain", lambda *a, **k: None)
    monkeypatch.setattr(s, "dte_for", lambda now_et=None: 2)       # it is the afternoon
    monkeypatch.setattr(ip, "get_db", fake_db)
    monkeypatch.setattr(md, "get_index_spot", lambda *a, **k: 700.0)
    monkeypatch.setattr(md, "get_index_option_params", lambda *a, **k: (exps, [float(k) for k in range(600, 701)], 1))
    monkeypatch.setattr(fmp, "get_price_history", lambda *a, **k: [100.0 * (1.01 if i % 2 else 0.99) for i in range(60)])
    monkeypatch.setattr(ip, "daily_sigma", lambda closes, n: 0.01)

    def quote(sym, expiry, strike, right, *a, **k):
        seen["expiry"], seen["strike"] = expiry, strike
        return 0.01, 0.02, 1                               # under min_bid → scan stops right after
    monkeypatch.setattr(md, "get_index_option_quote", quote)

    assert s.scan() is None
    assert seen["expiry"] == ip.pick_expiry(exps, today, 2) != ip.pick_expiry(exps, today, 1)   # 2 trading days out, not tomorrow
    want = ip.index_put_strike(700.0, 0.01, dte=2, sigma_k=2.0, otm_floor=0.01)   # 2σ√2 ≈ 2.83% → 680
    assert seen["strike"] == want == 680.0
    assert seen["strike"] < ip.index_put_strike(700.0, 0.01, dte=1, sigma_k=2.0, otm_floor=0.01)
