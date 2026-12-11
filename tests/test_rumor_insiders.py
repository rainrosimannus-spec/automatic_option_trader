"""Insiders in context: routine vs opportunistic, clusters, unusual sales (2026-12-12)."""
from __future__ import annotations

from datetime import date

import pytest

import src.rumor.insiders as ins
from src.rumor.classify import CLASSES, by_rules
from src.rumor.impact import PRIORS
from src.rumor.sources import Item
from src.rumor.trader import MAX_AGE_MIN


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "_CACHE", tmp_path / "ins.json")


def _row(name, kind, d, shares=10_000, price=50.0, owner="director", ad=None):
    return {"name": name, "type": kind, "ad": ad or ("A" if kind == "P" else "D"), "date": d, "shares": shares, "price": price, "owner": owner}


def test_classes_wired():
    for k in ("insider_cluster", "insider_sell_unusual"):
        assert k in CLASSES and k in PRIORS and k in MAX_AGE_MIN


def test_routine_vs_opportunistic_and_role():
    hist = [_row("SMITH J", "P", "2025-12-05"), _row("SMITH J", "P", "2024-12-03"), _row("SMITH J", "P", "2023-12-10")]
    assert ins.is_routine("SMITH J", "P", date(2026, 12, 8), hist)                      # every December for three years
    assert not ins.is_routine("SMITH J", "P", date(2026, 6, 8), hist)                   # a June buy breaks the pattern
    assert not ins.is_routine("DOE A", "P", date(2026, 12, 8), hist)
    r = ins.judge("X", "SMITH J", "director", "P", 500_000, date(2026, 12, 8), hist)
    o = ins.judge("X", "SMITH J", "director", "P", 500_000, date(2026, 6, 8), hist)
    assert r.klass == o.klass == "insider_buy" and r.confidence < 0.6 <= o.confidence   # routine is not tradable, opportunistic is
    ceo = ins.judge("X", "DOE A", "officer: CEO", "P", 1_500_000, date(2026, 6, 8), hist, ret20=-0.15)
    assert ceo.confidence > o.confidence and "after a -15% 20-day move" in ceo.reason
    assert ins.judge("X", "DOE A", "officer: CEO", "P", 50_000, date(2026, 6, 8), hist).klass == "other"
    assert ins.role_weight("officer: Chief Executive Officer") == 1.0 and ins.role_weight("10% owner") == 0.5 and ins.role_weight("") == 0.4


def test_cluster_and_unusual_sale():
    hist = [_row("A", "P", "2026-12-01", 2_000, 50.0), _row("B", "P", "2026-12-04", 3_000, 50.0), _row("C", "A", "2026-12-05", 50_000, 0.0, ad="A"),
            _row("D", "P", "2025-12-04", 3_000, 50.0)]                                   # C is an award, D is a year old
    assert ins.cluster_size(date(2026, 12, 8), hist, "E") == 3                           # A, B + the new filer E
    v = ins.judge("X", "E", "director", "P", 150_000, date(2026, 12, 8), hist)
    assert v.klass == "insider_cluster" and v.direction == 1 and v.confidence >= 0.7
    sale_hist = [_row("CEO K", "S", "2025-03-01", 100_000, 40.0, "officer: CEO")]
    first = ins.judge("X", "CEO K", "officer: CEO", "S", 5_000_000, date(2026, 12, 8), sale_hist)
    assert first.klass == "insider_sell_unusual" and first.direction == -1 and first.confidence >= 0.6
    repeat = ins.judge("X", "CEO K", "officer: CEO", "S", 5_000_000, date(2026, 12, 8), sale_hist + [_row("CEO K", "S", "2026-09-01", 50_000, 45.0, "officer: CEO")])
    assert repeat.klass == "other"                                                        # sold three months ago: a seller, not news
    assert ins.judge("X", "VP Q", "officer: VP", "S", 5_000_000, date(2026, 12, 8), []).klass == "other"   # role too junior
    assert ins.judge("X", "CEO K", "officer: CEO", "S", 500_000, date(2026, 12, 8), []).klass == "other"    # too small


def test_enrich_sets_verdicts_and_falls_back(monkeypatch):
    hist = {"X": [{"reportingName": "A", "transactionType": "P-Purchase", "acquisitionOrDisposition": "A", "transactionDate": "2026-12-01", "securitiesTransacted": 2000, "price": 50},
                  {"reportingName": "B", "transactionType": "P-Purchase", "acquisitionOrDisposition": "A", "transactionDate": "2026-12-03", "securitiesTransacted": 3000, "price": 50}]}
    items = [Item("fmp_insider", "X", "Insider buy: E", extra={"value": 200_000, "owner": "director", "name": "E", "txn_date": "2026-12-08", "kind": "P"}),
             Item("fmp_insider", "Y", "Insider sale: Z", extra={"value": 3_000_000, "owner": "officer: CFO", "name": "Z", "txn_date": "2026-12-08", "kind": "S"}),
             Item("fmp_news", "X", "unrelated")]
    ins.enrich(items, fetch=lambda sym: hist.get(sym, []))
    assert items[0].extra["verdict"].klass == "insider_cluster"
    assert items[1].extra["verdict"].klass == "insider_sell_unusual"                     # no history → first sale in a year
    assert "verdict" not in items[2].extra
    assert by_rules(items[0].title, source="fmp_insider", extra=items[0].extra).klass == "insider_cluster"
    assert by_rules("x", source="fmp_insider", extra={"value": 3e6, "owner": "officer: CFO", "kind": "S"}).klass == "other"    # no verdict → flat rule ignores sales
    assert by_rules("x", source="fmp_insider", extra={"value": 3e5, "owner": "officer: CFO", "kind": "P"}).klass == "insider_buy"
    assert ins.fetch_history("X", fetch=lambda sym: hist["X"]) and ins.fetch_history("X", fetch=lambda sym: (_ for _ in ()).throw(RuntimeError()))  # cached
