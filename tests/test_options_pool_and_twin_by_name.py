"""Rain 2026-12-02: (1) the options pool handed to the options side is every growth-gate passer +
dividend candidate (+ selected breakthrough), not a slice of the compounder's 100; (2) the US-twin
reroute matches the COMPANY NAME (DG 'VINCI SA' must not become Dollar General)."""
from types import SimpleNamespace

import tools.screen_universe as su


def _desc(sym, name, exch="NYSE", cur="USD", sec="STK"):
    return SimpleNamespace(contract=SimpleNamespace(symbol=sym, description=name, primaryExchange=exch, currency=cur, secType=sec))


class _IB:
    def __init__(self, matches):
        self.matches = matches
    def reqMatchingSymbols(self, pattern):
        return self.matches
    def qualifyContracts(self, stk):
        stk.conId = 1; stk.primaryExchange = "NYSE"; return [stk]
    def reqSecDefOptParams(self, *a):
        return [SimpleNamespace(expirations={"20261218"})]


def test_dg_vinci_is_not_rerouted_to_dollar_general(monkeypatch):
    monkeypatch.setattr(su.time, "sleep", lambda *_: None)
    ib = _IB([_desc("DG", "DOLLAR GENERAL CORP")])
    assert su.resolve_us_twin(ib, "DG", "VINCI SA") is None
    s = su.StockScore(symbol="DG", name="VINCI SA", exchange="SBF", currency="EUR")
    su.substitute_us_twins([s], ib)
    assert (s.symbol, s.exchange, s.currency) == ("DG", "SBF", "EUR")


def test_same_company_twin_is_rerouted_and_may_change_ticker(monkeypatch):
    monkeypatch.setattr(su.time, "sleep", lambda *_: None)
    ib = _IB([_desc("ASML", "ASML HOLDING NV", "NASDAQ"), _desc("ASMLF", "ASML HOLDING NV", "PINK")])
    assert su.resolve_us_twin(ib, "ASML", "ASML HOLDING NV") == ("ASML", "NASDAQ")
    ib = _IB([_desc("SPOT", "SPOTIFY TECHNOLOGY SA", "NYSE")])
    s = su.StockScore(symbol="SPOT.X", name="SPOTIFY TECHNOLOGY SA", exchange="XETRA", currency="EUR")
    su.substitute_us_twins([s], ib)
    assert (s.symbol, s.exchange, s.currency) == ("SPOT", "SMART", "USD")


def test_twin_lookup_refuses_without_a_company_name(monkeypatch):
    monkeypatch.setattr(su.time, "sleep", lambda *_: None)
    assert su.resolve_us_twin(_IB([_desc("DG", "DOLLAR GENERAL CORP")]), "DG", "") is None
