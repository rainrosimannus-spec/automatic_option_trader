"""2026-12-04 XSP: the CC pass's order sweep cancelled the index sleeve's short leg one second after it
was placed (wing already filled) → three orphan long wings, no credit. The sweep must leave the index
symbol alone and must never cancel an order younger than CC_SWEEP_MIN_AGE_S."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytz

from src.scheduler.jobs import _cc_sweep_may_cancel, CC_SWEEP_MIN_AGE_S


def _trade(symbol, sec_type="OPT", action="SELL", age_s=None):
    log = []
    if age_s is not None:
        log = [SimpleNamespace(time=datetime.now(pytz.UTC) - timedelta(seconds=age_s))]
    return SimpleNamespace(contract=SimpleNamespace(symbol=symbol, secType=sec_type),
                           order=SimpleNamespace(action=action), log=log)


def test_index_sleeve_orders_are_never_swept():
    assert _cc_sweep_may_cancel(_trade("XSP", age_s=3600)) is False
    assert _cc_sweep_may_cancel(_trade("XSP", age_s=1)) is False


def test_fresh_orders_are_never_swept_but_stale_cc_sells_still_are():
    assert _cc_sweep_may_cancel(_trade("MSFT", age_s=5)) is False
    assert _cc_sweep_may_cancel(_trade("MSFT", age_s=CC_SWEEP_MIN_AGE_S - 1)) is False
    assert _cc_sweep_may_cancel(_trade("MSFT", age_s=CC_SWEEP_MIN_AGE_S + 60)) is True
    assert _cc_sweep_may_cancel(_trade("MSFT")) is True            # unknown age → old behaviour


def test_stock_and_buy_orders_still_protected():
    assert _cc_sweep_may_cancel(_trade("ADSK", sec_type="STK", age_s=3600)) is False
    assert _cc_sweep_may_cancel(_trade("MSFT", action="BUY", age_s=3600)) is False
