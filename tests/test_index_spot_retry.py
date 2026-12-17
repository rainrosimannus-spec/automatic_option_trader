"""get_index_spot: FMP real-time first (2026-12-17), IBKR delayed retried behind it (2026-12-01: one
Error 354 cost the 10:10 ET scan)."""
from datetime import datetime, timedelta, timezone

import pytest

from src.broker import market_data as md


@pytest.fixture
def no_fmp(monkeypatch):
    monkeypatch.setattr(md, "_fmp_index_quote", lambda *a, **k: None)


def test_index_spot_retries_then_succeeds(monkeypatch, no_fmp):
    calls = []

    def fake_once(sym, exchange, wait):
        calls.append((sym, wait))
        return 7397.3 if (len(calls) >= 5 and sym == "SPX") else None   # attempt 3, via SPX/10

    monkeypatch.setattr(md, "_index_spot_once", fake_once)
    assert md.get_index_spot("XSP", "CBOE", waits=(3.0, 5.0, 8.0)) == 739.73
    assert calls == [("XSP", 3.0), ("SPX", 3.0), ("XSP", 5.0), ("SPX", 5.0), ("XSP", 8.0), ("SPX", 8.0)]


def test_index_spot_first_try_short_circuits(monkeypatch, no_fmp):
    calls = []
    monkeypatch.setattr(md, "_index_spot_once", lambda s, e, w: calls.append(s) or 740.1)
    assert md.get_index_spot("XSP", "CBOE") == 740.1
    assert calls == ["XSP"]


def test_index_spot_gives_up_after_all_waits(monkeypatch, no_fmp):
    calls = []
    monkeypatch.setattr(md, "_index_spot_once", lambda s, e, w: calls.append(s))
    assert md.get_index_spot("SPX", "CBOE", waits=(1.0, 2.0)) is None
    assert calls == ["SPX", "SPX"]           # no SPX/10 fallback for SPX itself


def test_index_spot_prefers_a_fresh_fmp_print(monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(md, "_fmp_index_quote", lambda sym, max_age_secs=120.0: (713.18, now))
    monkeypatch.setattr(md, "_index_spot_once", lambda s, e, w: (_ for _ in ()).throw(AssertionError("asked IBKR")))
    assert md.get_index_spot_quote("XSP", "CBOE") == (713.18, now, "fmp")
    assert md.get_index_spot("XSP", "CBOE") == 713.18


def test_index_spot_fmp_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(md, "_fmp_index_quote", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked FMP")))
    monkeypatch.setattr(md, "_index_spot_once", lambda s, e, w: 711.5)
    level, _t, source = md.get_index_spot_quote("XSP", "CBOE", fmp=False)
    assert (level, source) == (711.5, "ibkr_delayed")


def _fake_get(table):
    def _get(endpoint, sym):
        assert endpoint == "quote"
        return table.get(sym)
    return _get


def test_fmp_index_quote_uses_xsp_itself_when_fresh(monkeypatch):
    import src.portfolio.fmp as fmp
    ts = int(datetime.now(timezone.utc).timestamp()) - 3
    monkeypatch.setattr(fmp, "_get", _fake_get({"^XSP": [{"symbol": "^XSP", "price": 713.18, "timestamp": ts}]}))
    level, qt = md._fmp_index_quote("XSP")
    assert level == 713.18 and int(qt.timestamp()) == ts


def test_fmp_index_quote_scales_spx_when_xsp_is_missing(monkeypatch):
    import src.portfolio.fmp as fmp
    ts = int(datetime.now(timezone.utc).timestamp()) - 3
    monkeypatch.setattr(fmp, "_get", _fake_get({"^XSP": [], "^SPX": [{"price": 7132.23, "timestamp": ts}]}))
    level, _qt = md._fmp_index_quote("XSP")
    assert round(level, 3) == 713.223


def test_fmp_index_quote_rejects_a_stale_print(monkeypatch):
    """After 16:15 ET the index stops printing: a 20-minute-old level must NOT pass as live."""
    import src.portfolio.fmp as fmp
    ts = int((datetime.now(timezone.utc) - timedelta(minutes=20)).timestamp())
    monkeypatch.setattr(fmp, "_get", _fake_get({"^XSP": [{"price": 713.18, "timestamp": ts}],
                                                "^SPX": [{"price": 7132.23, "timestamp": ts}],
                                                "^GSPC": [{"price": 7131.63, "timestamp": ts}]}))
    assert md._fmp_index_quote("XSP") is None


def test_fmp_index_quote_survives_a_broken_client(monkeypatch):
    import src.portfolio.fmp as fmp
    monkeypatch.setattr(fmp, "_get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert md._fmp_index_quote("XSP") is None
