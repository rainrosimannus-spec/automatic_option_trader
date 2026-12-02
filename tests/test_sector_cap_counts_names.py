"""Rain 2026-12-02: the sector cap counts open NAMES, not position rows (a lot + its covered call = one)."""
from contextlib import contextmanager
from types import SimpleNamespace

from src.core.config import RiskConfig
from src.strategy import risk as rk


class _Q:
    def __init__(self, rows): self._rows = rows
    def filter(self, *a, **k): return self
    def all(self): return [r for r in self._rows if r.position_type not in ("index_put", "index_put_wing")]  # the notin_ filter


class _DB:
    def __init__(self, rows): self.rows = rows
    def query(self, *a, **k): return _Q(self.rows)


def _rm(monkeypatch, rows, sectors, max_sector_pct=0.30, nlv=186_000.0):
    rm = rk.RiskManager.__new__(rk.RiskManager)
    rm.cfg = RiskConfig(max_sector_pct=max_sector_pct)
    rm.universe = SimpleNamespace(
        get_sector=lambda s: sectors.get(s),
        symbols_in_sector=lambda sec: [s for s, v in sectors.items() if v == sec])

    @contextmanager
    def fake_db():
        yield _DB(rows)
    monkeypatch.setattr(rk, "get_db", fake_db)
    monkeypatch.setattr(rk, "get_account_summary", lambda: {"nlv": nlv})
    monkeypatch.setattr(rk, "nlv_usd", lambda summary: nlv)
    return rm


def _row(sym, ptype="short_put"):
    return SimpleNamespace(symbol=sym, position_type=ptype)


BOOK = [_row("MSFT", "stock"), _row("MSFT", "covered_call"), _row("THC", "stock"), _row("THC", "covered_call"),
        _row("V", "short_put"), _row("META", "short_put"), _row("XSP", "index_put"), _row("XSP", "index_put_wing")]
SECTORS = {"MSFT": "Technology", "ADSK": "Technology", "THC": "Consumer, Non-cyclical", "HCA": "Consumer, Non-cyclical",
           "V": "Financial", "META": "Communications", "GOOG": "Communications"}


def test_live_book_counts_four_names_not_six_rows(monkeypatch):
    """12-02 book: the row count said Technology 3 of 7 = 43%; by names a new tech put is 2 of 5 = 40%."""
    rm = _rm(monkeypatch, BOOK, SECTORS)
    chk = rm.check_sector_exposure("ADSK")
    assert not chk.allowed and "2 of 5 names" in chk.reason


def test_at_fifty_percent_a_second_name_per_sector_passes(monkeypatch):
    rm = _rm(monkeypatch, BOOK, SECTORS, max_sector_pct=0.50)
    assert rm.check_sector_exposure("ADSK").allowed            # 2 of 5 = 40% ≤ 50%
    assert rm.check_sector_exposure("HCA").allowed


def test_xsp_sleeve_is_not_a_name_and_held_name_adds_nothing(monkeypatch):
    rm = _rm(monkeypatch, BOOK, SECTORS, max_sector_pct=0.50)
    # a put on MSFT (already held) is 1 of 4 names = 25%
    assert rm.check_sector_exposure("MSFT").allowed
    # only index rows open → no names → gate passes
    rm2 = _rm(monkeypatch, [_row("XSP", "index_put"), _row("XSP", "index_put_wing")], SECTORS)
    assert rm2.check_sector_exposure("ADSK").allowed


def test_inflight_symbols_count_once(monkeypatch):
    rm = _rm(monkeypatch, BOOK, SECTORS, max_sector_pct=0.50)
    # ADSK working order in flight → a second new tech name GOOG... GOOG is Communications: META+GOOG = 2 of 6
    assert rm.check_sector_exposure("GOOG", extra_open_symbols=["ADSK", "ADSK"]).allowed
    # third tech name with ADSK in flight: MSFT, ADSK, +1 = 3 of 6 = 50% → not > 50% → passes; at 0.30 blocked
    rm30 = _rm(monkeypatch, BOOK, SECTORS, max_sector_pct=0.30)
    assert not rm30.check_sector_exposure("ADSK", extra_open_symbols=["HCA"]).allowed
