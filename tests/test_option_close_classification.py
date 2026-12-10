"""Zero-priced option close: expired vs assigned must never be decided by a NaN quote (2026-12-10:
41 expired IBIDEN 9000 calls booked as an assignment of 4,100 shares at the strike)."""
import importlib.util
import math
import os
from types import SimpleNamespace

from src.portfolio import scheduler as sch


def test_first_finite_price_skips_nan_none_and_zero():
    nan = float("nan")
    assert sch._first_finite_price(nan, 5930.0) == 5930.0
    assert sch._first_finite_price(None, nan, 0, -1, "x") == 0.0
    assert sch._first_finite_price(nan, nan) == 0.0
    assert sch._first_finite_price(703.5) == 703.5
    # the old expression is exactly what let NaN through
    assert math.isnan(nan or 5930.0 or 0)


class _FakeIB:
    def __init__(self, last, close, bars):
        self._t = SimpleNamespace(last=last, close=close)
        self._bars = bars
        self.cancelled = 0
    def reqMktData(self, *a, **k): return self._t
    def sleep(self, *a): pass
    def cancelMktData(self, *a): self.cancelled += 1
    def reqHistoricalData(self, *a, **k):
        assert k.get("useRTH") is True
        return self._bars


def test_settlement_price_uses_snapshot_when_real():
    ib = _FakeIB(5930.0, 5900.0, [])
    assert sch._settlement_stock_price(ib, object()) == 5930.0
    assert ib.cancelled == 1


def test_settlement_price_falls_back_to_rth_close_on_nan():
    nan = float("nan")
    ib = _FakeIB(nan, nan, [SimpleNamespace(close=6000.0), SimpleNamespace(close=5930.0)])
    assert sch._settlement_stock_price(ib, object()) == 5930.0     # last bar first


def test_settlement_price_zero_when_nothing_usable_keeps_fail_closed():
    nan = float("nan")
    assert sch._settlement_stock_price(_FakeIB(nan, nan, []), object()) == 0.0
    assert sch._settlement_stock_price(_FakeIB(nan, nan, [SimpleNamespace(close=nan)]), object()) == 0.0


def test_reclassify_script_label():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "portfolio_tx_reclassify.py")
    spec = importlib.util.spec_from_file_location("portfolio_tx_reclassify", path)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    assert m.expired_label("call_assigned") == "call_expired"
    assert m.expired_label("put_assigned") == "put_expired"
    assert m.expired_label("buy") == "buy"
