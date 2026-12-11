"""Records batch 2 (2026-12-11): EDGAR full-text, scoop headlines, openFDA CRLs, IBKR stock loan, Reg SHO threshold lists."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

import src.rumor.records as rec
from src.rumor.classify import CLASSES, SHORT_SELLER_SOURCES, by_rules
from src.rumor.impact import PRIORS
from src.rumor.sources import RSS_FEEDS, rss
from src.rumor.trader import MAX_AGE_MIN


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(rec, "_STATE", tmp_path / "records.json")
    monkeypatch.setattr(rec, "_name_to_symbol", lambda name, cache: {"Lionsgate": "LION", "Ashland": "ASH", "AtaiBeckley": "ATAI", "Warner Bros Discovery": "WBD",
                                                                      "Summit Therapeutics Inc.": "SMMT", "Capricor, Inc.": "CAPR"}.get(name, ""))


def test_new_classes_are_wired_everywhere():
    for k in ("takeover_rumor", "accounting_flag", "listing_deficiency", "cyber_incident", "debt_default", "late_filing", "borrow_squeeze", "threshold_list"):
        assert k in CLASSES and k in PRIORS and k in MAX_AGE_MIN
    for _name, _q, _forms, _item, klass, d, _conf, _label in rec.EFTS_QUERIES:
        assert CLASSES[klass] == d


# ── EDGAR full-text ────────────────────────────────────────────────────────────
def _hit(adsh, name, form="8-K", items=(), doc="a.htm", file_date="2026-12-11"):
    return {"_id": f"{adsh}:{doc}", "_source": {"adsh": adsh, "form": form, "file_date": file_date, "items": list(items), "display_names": [name]}}


def test_efts_parse_dedupes_filings_and_requires_item():
    hits = [_hit("0001-26-1", "CervoMed Inc.  (CRVO)  (CIK 0001053691)", items=("4.02", "9.01")),
            _hit("0001-26-1", "CervoMed Inc.  (CRVO)  (CIK 0001053691)", items=("4.02", "9.01"), doc="ex99.htm"),      # second exhibit, same filing
            _hit("0001-26-2", "AAON, INC.  (AAON)  (CIK 0000824142)", items=("8.01", "9.01")),                           # mentions the words, wrong item
            _hit("0001-26-3", "Nuburu, Inc.  (BURU, BURUW)  (CIK 0001814215)", items=("3.01", "4.01")),
            _hit("0001-26-4", "No Ticker Corp  (CIK 0000000001)", items=("4.02",))]
    rows = rec.parse_efts_hits(hits, "4.02")
    assert [r["symbol"] for r in rows] == ["CRVO"]
    assert rows[0]["url"] == "https://www.sec.gov/Archives/edgar/data/1053691/0001261/" and rows[0]["company"] == "CervoMed Inc."
    assert [r["symbol"] for r in rec.parse_efts_hits(hits, "3.01")] == ["BURU"]
    assert len(rec.parse_efts_hits(hits, "")) == 3                                                                    # no item filter: every filing with a ticker


def test_edgar_fulltext_items_pre_judged_and_deduped_across_polls():
    calls = []

    def fetch(url, params=None, headers=None):
        calls.append(params["forms"])
        if params["forms"] == "8-K" and "non-reliance" in params["q"]:
            return {"hits": {"total": {"value": 1}, "hits": [_hit("0001-26-1", "CervoMed Inc.  (CRVO)  (CIK 0001053691)", items=("4.02",))]}}
        if params["forms"] == "424B5":
            return {"hits": {"total": {"value": 1}, "hits": [_hit("0001-26-9", "Celldex Therapeutics, Inc.  (CLDX)  (CIK 0000744218)", form="424B5")]}}
        return {"hits": {"total": {"value": 0}, "hits": []}}
    out = rec.edgar_fulltext(fetch=fetch, today=date(2026, 12, 11))
    assert {(i.symbol, i.extra["verdict"].klass, i.extra["verdict"].direction) for i in out} == {("CRVO", "accounting_flag", -1), ("CLDX", "offering", -1)}
    assert all(i.extra["verdict"].by == "footprint" for i in out) and out[0].source == "edgar_fts"
    assert len(calls) == len(rec.EFTS_QUERIES)
    assert rec.edgar_fulltext(fetch=fetch, today=date(2026, 12, 11)) == []


# ── scoops ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("title,target", [
    ("EXCLUSIVE: Mediawan in talks with 'Hunger Games' maker Lionsgate over possible merger, sources say - Reuters", "Lionsgate"),
    ("Clariant and CD&R in Talks to Acquire Ashland - Global Cosmetics News", "Ashland"),
    ("Lilly Said to Near Deal for Psychedelic Drugmaker AtaiBeckley - Bloomberg.com", "AtaiBeckley"),
    ("KKR nears deal to buy Ivirma Global: Bloomberg - PEI Private Equity", "Ivirma Global"),
    ("Warner Bros Discovery exploring sale after receiving interest, sources say - Reuters", "Warner Bros Discovery"),
    ("Salesforce in talks to buy AI cybersecurity startup Noma Security for $1.7 bn - Beinsure", "Noma Security"),
    ("Magnum Ice Cream Attracts Takeover Interest From Blackstone, CD&R - marketscreener.com", "Magnum Ice Cream"),
    ("Magnum Ice Cream gains on report of takeover interest (MICC:NYSE) - Seeking Alpha", "Magnum Ice Cream"),
    ("Greenlane Holdings, Inc. (GNLN) Begins Strategic Alternatives Review - TradingView", "Greenlane"),
    ("TKO, owner of UFC and WWE, reportedly in talks to acquire Formula 1 - Awful Announcing", ""),
    ("US Senate nears deal on spending bill to avert government shutdown - Roanoke Times", ""),
    ("Shell Eyes Revival of Idled Louisiana Oil Refinery - OilPrice.com", ""),
    ("Spain calls on EU to postpone decision to lift sanctions - Reuters", ""),
])
def test_scoop_target_extraction(title, target):
    assert rec.scoop_target(title) == target


def test_scoop_headlines_resolve_target_filter_outlet_and_dedupe():
    now = datetime(2026, 12, 11, 20, 0)
    feed = ('<rss><channel>'
            '<item><title>EXCLUSIVE: Mediawan in talks with \'Hunger Games\' maker Lionsgate over possible merger, sources say - Reuters</title><link>http://r/1</link><pubDate>Fri, 11 Dec 2026 16:44:20 GMT</pubDate></item>'
            '<item><title>Clariant and CD&amp;R in Talks to Acquire Ashland - Global Cosmetics News</title><link>http://r/2</link><pubDate>Fri, 11 Dec 2026 16:00:00 GMT</pubDate></item>'
            '<item><title>Lilly Said to Near Deal for Psychedelic Drugmaker AtaiBeckley - Bloomberg.com</title><link>http://r/3</link><pubDate>Thu, 16 Jul 2026 07:00:00 GMT</pubDate></item>'
            '<item><title>Magnum Ice Cream gains on report of takeover interest (MICC:NYSE) - Seeking Alpha</title><link>http://r/4</link><pubDate>Fri, 11 Dec 2026 14:01:00 GMT</pubDate></item>'
            '</channel></rss>')
    out = rec.scoop_headlines(fetch=lambda url, params=None, headers=None: feed, now=now)
    assert [i.symbol for i in out] == ["LION", "ASH", "MICC"]        # Atai: 5 months old; MICC straight from the title
    v = out[0].extra["verdict"]
    assert v.klass == "takeover_rumor" and v.direction == 1 and v.by == "footprint" and out[0].extra["outlet"] == "reuters"
    assert out[0].extra["tier1"] is True and out[1].extra["tier1"] is False
    assert rec.scoop_headlines(fetch=lambda url, params=None, headers=None: feed, now=now) == []


# ── openFDA CRLs ───────────────────────────────────────────────────────────────
def test_fda_crls_only_fresh_letters_fire():
    rows = {"results": [{"letter_date": "11/13/2026", "company_name": "Summit Therapeutics Inc.", "file_name": "a.pdf", "application_number": ["BLA 1"]},
                        {"letter_date": "11/20/2026", "company_name": "Capricor, Inc.", "file_name": "b.pdf", "application_number": ["BLA 2"]},
                        {"letter_date": "11/20/2026", "company_name": "Private GmbH", "file_name": "c.pdf", "application_number": ["NDA 3"]}]}
    out = rec.fda_crls(fetch=lambda url, params=None, headers=None: rows, today=date(2026, 11, 21))
    assert [i.symbol for i in out] == ["CAPR"] and out[0].extra["verdict"].klass == "fda_negative" and out[0].extra["verdict"].direction == -1
    assert rec.fda_crls(fetch=lambda url, params=None, headers=None: rows, today=date(2026, 11, 21)) == []
    assert rec.fda_crls(fetch=lambda url, params=None, headers=None: rows, today=date(2026, 12, 11)) == []       # a week late is not a signal


# ── IBKR stock loan ────────────────────────────────────────────────────────────
def _loan(fee_oklo, avail_oklo):
    return ("#BOF|2026.12.11|17:17:36\n#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|\n"
            "049323AB4|USD|CB ATLAS|557991763|X|3.88|0.25|300000|B|\n"
            "0GT1|EUR|ARIAN|149640112|X|2.04|0.40|1000|B|\n"
            "ADBE|USD|ADOBE INC|265768|X|3.85|0.2782|6100000|B|\n"
            f"OKLO|USD|OKLO INC|500073396|X|3.47|{fee_oklo}|{avail_oklo}|B|\n"
            "BMNR|USD|BITMINE|785071865|X|3.79|0.3433|>10000000|B|\n")


def test_loan_file_parse_and_squeeze_detection():
    rows = rec.parse_loan_file(_loan(12.0, 800000))
    assert set(rows) == {"ADBE", "OKLO", "BMNR"} and rows["BMNR"] == (0.3433, 10_000_000.0)
    for _ in range(4):
        assert rec.borrow_squeeze(fetch=lambda: _loan(12.0, 800000), today=date(2026, 12, 11)) == []           # baseline builds, nothing fires
    out = rec.borrow_squeeze(fetch=lambda: _loan(30.0, 150000), today=date(2026, 12, 11))                      # fee 2.5×, availability −81%
    assert [i.symbol for i in out] == ["OKLO"] and out[0].extra["verdict"].klass == "borrow_squeeze" and out[0].extra["fee"] == 30.0
    assert rec.borrow_squeeze(fetch=lambda: _loan(31.0, 140000), today=date(2026, 12, 11)) == []              # once a day per name
    assert "ADBE" not in rec._load()["borrow_hist"]                                                           # cheap borrow is not tracked


# ── threshold lists ────────────────────────────────────────────────────────────
def test_threshold_lists_new_entrants_only_after_baseline():
    nq = {"20261210": "Symbol|Security Name|Market Category|Reg SHO Threshold Flag|Rule 3210|Filler\nADBG|THEMES ETF|G|Y|N|\nAGLT|AGILITY|G|Y|N|\n",
          "20261211": "Symbol|Security Name|Market Category|Reg SHO Threshold Flag|Rule 3210|Filler\nADBG|THEMES ETF|G|Y|N|\nAGLT|AGILITY|G|Y|N|\nNEWX|NEW ONE|G|Y|N|\n"}
    ny = {"2026-12-10": "Symbol|Security Name|Market Category|Reg SHO Threshold Flag|Filler|Filler\nASHR|Xtrackers|NYSE Arca|Y||\n",
          "2026-12-11": "Symbol|Security Name|Market Category|Reg SHO Threshold Flag|Filler|Filler\n20261211210500\n"}             # stub: not published yet

    def get(url, params=None, headers=None):
        if "nasdaqtrader" in url:
            return nq.get(url[-12:-4])
        return ny.get((params or {}).get("selectedDate"))
    assert rec.parse_threshold(ny["2026-12-11"]) == set()
    assert rec.threshold_lists(fetch=get, today=date(2026, 12, 11)) == []                                      # 12-11 incomplete → 12-10 sets the baseline
    assert rec._load()["thr_prev"] == ["ADBG", "AGLT", "ASHR"]
    ny["2026-12-11"] = ny["2026-12-10"]
    out = rec.threshold_lists(fetch=get, today=date(2026, 12, 11))
    assert [i.symbol for i in out] == ["NEWX"] and out[0].extra["verdict"].klass == "threshold_list"
    assert rec.threshold_lists(fetch=get, today=date(2026, 12, 11)) == []


# ── short-seller feeds replace Hindenburg ──────────────────────────────────────
def test_short_seller_feeds_and_classification(monkeypatch):
    assert "hindenburg" not in RSS_FEEDS and SHORT_SELLER_SOURCES <= set(RSS_FEEDS)
    import src.rumor.sources as src_mod
    feed = ("<rss><channel><item><title>Problems at Toast (TOST)</title><link>http://b/1</link><pubDate>Sun, 06 Dec 2026 15:30:56 GMT</pubDate></item>"
            "<item><title>The Bear Cave's Weekly Reading List</title><link>http://b/2</link><pubDate>Sun, 06 Dec 2026 15:30:56 GMT</pubDate></item></channel></rss>")
    monkeypatch.setattr(src_mod, "_get_text", lambda url, params=None, headers=None: feed)
    items = rss("bearcave")
    assert items[0].symbol == "TOST" and by_rules(items[0].title, source="bearcave", extra=items[0].extra).klass == "short_report"
    assert items[1].extra.get("digest") and by_rules(items[1].title, source="bearcave", extra=items[1].extra).klass == "other"
    assert by_rules("Grizzly Research is short XYZ (NASDAQ: XYZ)", source="grizzly", extra={}).direction == -1


def test_records_module_is_isolated():
    import ast, pathlib, re
    banned = re.compile(r"^src\.(strategy|scheduler|broker|core\.(database|models)|marswalk|portfolio|scottish)")
    tree = ast.parse(pathlib.Path("src/rumor/records.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not banned.match(node.module), node.module
