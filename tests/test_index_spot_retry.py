"""get_index_spot retries a transient empty quote (2026-12-01: one Error 354 cost the 10:10 ET scan)."""
from src.broker import market_data as md


def test_index_spot_retries_then_succeeds(monkeypatch):
    calls = []

    def fake_once(sym, exchange, wait):
        calls.append((sym, wait))
        return 7397.3 if (len(calls) >= 5 and sym == "SPX") else None   # attempt 3, via SPX/10

    monkeypatch.setattr(md, "_index_spot_once", fake_once)
    assert md.get_index_spot("XSP", "CBOE", waits=(3.0, 5.0, 8.0)) == 739.73
    assert calls == [("XSP", 3.0), ("SPX", 3.0), ("XSP", 5.0), ("SPX", 5.0), ("XSP", 8.0), ("SPX", 8.0)]


def test_index_spot_first_try_short_circuits(monkeypatch):
    calls = []
    monkeypatch.setattr(md, "_index_spot_once", lambda s, e, w: calls.append(s) or 740.1)
    assert md.get_index_spot("XSP", "CBOE") == 740.1
    assert calls == ["XSP"]


def test_index_spot_gives_up_after_all_waits(monkeypatch):
    calls = []
    monkeypatch.setattr(md, "_index_spot_once", lambda s, e, w: calls.append(s))
    assert md.get_index_spot("SPX", "CBOE", waits=(1.0, 2.0)) is None
    assert calls == ["SPX", "SPX"]           # no SPX/10 fallback for SPX itself
