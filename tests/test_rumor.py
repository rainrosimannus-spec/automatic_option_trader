"""Rumor system (2026-12-10): classifier, universe gate, impact scoring, paper engine, page, isolation."""
from __future__ import annotations

import ast
import pathlib
import re
from datetime import datetime, timedelta

import pytest

from src.rumor import db as rdb
from src.rumor.classify import CLASSES, Verdict, by_rules
from src.rumor.config import RumorConfig
from src.rumor.impact import PRIORS, expected_edge_bp, realized_moves, refit_class_stats
from src.rumor.quotes import Q
from src.rumor.sources import Item, _rss_items
from src.rumor.trader import RumorEngine
from src.rumor.universe import passes, symbol_from_text


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    rdb.reset_engine_for_tests(str(tmp_path / "rumor.db"))
    yield
    rdb.reset_engine_for_tests(str(tmp_path / "rumor2.db"))


# ── classifier ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("title,klass,direction", [
    ("Acme agrees to acquire Beta Corp for $45 per share in cash", "takeover", 1),
    ("Elliott builds 9% stake in Zeta Holdings", "activist", 1),
    ("XYZ prices $300 million public offering of common stock", "offering", -1),
    ("FDA approves Omega's drug for rare disease", "fda_positive", 1),
    ("Omega receives complete response letter from FDA", "fda_negative", -1),
    ("Gamma raises full-year guidance after strong quarter", "guidance_up", 1),
    ("Delta cuts 2027 outlook, cites weak demand", "guidance_down", -1),
    ("Hindenburg Research releases short report on Theta", "short_report", -1),
    ("Theta Inc. files for Chapter 11 bankruptcy protection", "bankruptcy", -1),
    ("Stocks to watch: analysts weigh in on tech", "other", 0),
])
def test_rules_classify(title, klass, direction):
    v = by_rules(title)
    assert v.klass == klass and v.direction == direction
    assert klass in CLASSES


def test_rumour_wording_lowers_takeover_confidence():
    firm = by_rules("Acme agrees to acquire Beta for $45 per share in cash")
    soft = by_rules("Acme reportedly in talks to acquire Beta, sources say")
    assert firm.confidence > soft.confidence and soft.klass == "takeover"


def test_structured_sources():
    assert by_rules("x", source="fmp_grades", extra={"action": "upgrade", "firm": "GS"}).klass == "analyst_up"
    assert by_rules("x", source="fmp_grades", extra={"action": "downgrade"}).direction == -1
    big = by_rules("x", source="fmp_insider", extra={"value": 500_000, "owner": "officer: CEO"})
    small = by_rules("x", source="fmp_insider", extra={"value": 5_000, "owner": "officer"})
    assert big.klass == "insider_buy" and small.klass == "other"
    assert by_rules("x", source="nasdaq_halts").klass == "halt_news"


# ── universe ──────────────────────────────────────────────────────────────────
def test_universe_gate_and_symbol_from_text():
    ok, _ = passes({"price": 50, "market_cap": 5e9, "avg_volume": 2e6, "exchange": "NASDAQ"}, min_price=5, min_market_cap=2e9, min_avg_volume=1e6)
    assert ok
    assert not passes({"price": 3, "market_cap": 5e9, "avg_volume": 2e6, "exchange": "NASDAQ"}, min_price=5, min_market_cap=2e9, min_avg_volume=1e6)[0]
    assert not passes({"price": 50, "market_cap": 5e9, "avg_volume": 2e6, "exchange": "LSE"}, min_price=5, min_market_cap=2e9, min_avg_volume=1e6)[0]
    assert not passes(None, min_price=5, min_market_cap=2e9, min_avg_volume=1e6)[0]
    assert symbol_from_text("Acme Corp (NASDAQ: ACME) today announced") == "ACME"
    assert symbol_from_text("General Electric (NYSE:GE) wins order") == "GE"
    assert symbol_from_text("no ticker here") == ""


def test_rss_parser_handles_rss_and_atom():
    rss = "<rss><channel><item><title>A &amp; B</title><link>http://x/1</link><pubDate>Wed, 10 Dec 2026 06:35:00 GMT</pubDate><description>&lt;p&gt;hi&lt;/p&gt;</description></item></channel></rss>"
    items = _rss_items(rss, "wire_prn")
    assert items[0].title == "A & B" and items[0].text == "hi" and items[0].published_at == datetime(2026, 12, 10, 6, 35)
    atom = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>8-K - ACME CORP (0001234567) (Filer)</title><link href="http://sec/x"/><updated>2026-12-10T06:35:00-05:00</updated></entry></feed>'
    items = _rss_items(atom, "edgar")
    assert items[0].title.startswith("8-K") and items[0].published_at == datetime(2026, 12, 10, 11, 35)


def test_dedupe_key_normalises_title():
    a = Item("fmp_news", "ACME", "Acme Agrees To Acquire Beta!")
    b = Item("wire_prn", "acme", "acme agrees to acquire beta")
    assert a.dedupe_key == b.dedupe_key


# ── impact ───────────────────────────────────────────────────────────────────
def _bars(day="2026-12-09", start_px=100.0):
    out = []
    t = datetime(2026, 12, 9, 9, 30)
    px = start_px
    for i in range(0, 390):
        px = start_px * (1 + 0.0002 * i)                 # +2 bp per minute
        out.append({"date": (t + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"), "open": px, "high": px * 1.0003, "low": px * 0.9997, "close": px})
    return out


def test_realized_moves_signed_in_direction():
    pub = datetime(2026, 12, 9, 15, 0)                  # 10:00 ET
    mv = realized_moves(_bars(), pub, +1)
    assert 55 < mv["move_30m"] < 65 and mv["touched_target"] is True
    neg = realized_moves(_bars(), pub, -1)
    assert neg["move_30m"] < 0
    assert realized_moves(_bars(), datetime(2026, 12, 9, 23, 0), 1) is None


def test_refit_uses_priors_until_enough_live(fresh_db):
    with rdb.rum_session() as s:
        for i in range(25):
            s.add(rdb.Signal(source="t", symbol="A", title=str(i), dedupe_key=f"k{i}", klass="takeover", direction=1, confidence=0.8,
                             published_at=datetime.utcnow(), scored_at=datetime.utcnow(), move_5m=10, move_30m=40.0, move_60m=50, move_close=60, note="touched50=True"))
        for i in range(3):
            s.add(rdb.Signal(source="t", symbol="B", title=f"b{i}", dedupe_key=f"b{i}", klass="offering", direction=-1, confidence=0.8,
                             published_at=datetime.utcnow(), scored_at=datetime.utcnow(), move_30m=5.0))
        stats = refit_class_stats(s)
    assert stats["takeover"]["source"] == "live" and stats["takeover"]["mean_signed_30m"] == pytest.approx(40.0) and stats["takeover"]["p_target"] == 1.0
    assert stats["offering"]["source"] == "prior" and stats["offering"]["mean_signed_30m"] == PRIORS["offering"]["mean_signed_30m"]
    assert expected_edge_bp("takeover", 0.5, stats, 10.0) == pytest.approx(10.0)
    assert expected_edge_bp("other", 1.0, stats, 10.0) < 0


# ── engine (paper) ───────────────────────────────────────────────────────────
class FakeQuotes:
    def __init__(self):
        self.px = {}
        self.released = []
    def set(self, sym, bid, ask, last=None):
        self.px[sym] = Q(bid, ask, last or (bid + ask) / 2, 1e6, "fake")
    def quote(self, sym):
        return self.px.get(sym, Q())
    def release(self, sym):
        self.released.append(sym)
    def ensure(self):
        pass


def _engine(cfg=None):
    cfg = cfg or RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 2, "min_market_cap": 1e9})
    return RumorEngine(cfg, FakeQuotes(), alerts=None, llm_client=None)


def test_poll_classifies_gates_and_stores(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "quote_facts", lambda sym: {"price": 50.0, "market_cap": 5e9, "avg_volume": 3e6, "exchange": "NASDAQ"} if sym == "ACME" else None)
    eng = _engine()
    items = [Item("fmp_news", "ACME", "Acme agrees to acquire Beta for $45 per share in cash", published_at=datetime.utcnow()),
             Item("fmp_news", "ACME", "ACME AGREES TO ACQUIRE BETA for $45 per share in cash", published_at=datetime.utcnow()),   # dup
             Item("fmp_news", "ZZZ", "Zeta files for Chapter 11 bankruptcy protection", published_at=datetime.utcnow()),          # not in universe
             Item("fmp_news", "QQQ", "Stocks to watch today", published_at=datetime.utcnow())]                                     # noise
    r = eng.poll(items)
    assert r["new"] == 3 and r["stored"] == 2
    with rdb.rum_session() as s:
        from sqlalchemy import select
        sigs = list(s.scalars(select(rdb.Signal)).all())
        by = {x.symbol: x for x in sigs}
        assert by["ACME"].in_universe and by["ACME"].klass == "takeover" and by["ACME"].score > 0
        assert not by["ZZZ"].in_universe and "gate" in by["ZZZ"].note
        assert len(eng.candidates(s)) == 1


def _seed_signal(eng, sym="ACME", direction=1, price=50.0, klass="takeover"):
    with rdb.rum_session() as s:
        sig = rdb.Signal(source="fmp_news", symbol=sym, title="t", dedupe_key=f"{sym}|t", klass=klass, direction=direction, confidence=0.85,
                         is_new=True, in_universe=True, score=100, price_at_seen=price, published_at=datetime.utcnow())
        s.add(sig)
        s.flush()
        return sig.id


def test_paper_entry_target_trail_and_eod(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    eng = _engine()
    t_open = datetime(2026, 12, 9, 10, 0, tzinfo=tr.ET)
    monkeypatch.setattr(tr, "now_et", lambda: t_open)
    _seed_signal(eng, price=50.0)
    eng.quotes.set("ACME", 50.00, 50.02)           # no move yet → no entry
    assert eng.manage()["entries"] == 0
    eng.quotes.set("ACME", 50.14, 50.16)           # +28 bp → trigger
    out = eng.manage()
    assert out["entries"] == 1 and out["open"] == 1
    with rdb.rum_session() as s:
        b = eng.open_bets(s)[0]
        assert b.side == "LONG" and b.quantity * b.entry_price <= 5000.0 + 1   # half the capital per slot (2 slots)
        assert b.target_price > b.entry_price * 1.005                            # +0.5% plus fees
        target = b.target_price
    eng.quotes.set("ACME", target + 0.30, target + 0.32)                         # through the target → trail armed
    out = eng.manage()
    assert out["exits"] == 0
    with rdb.rum_session() as s:
        b = eng.open_bets(s)[0]
        assert b.trail_armed and b.trail_stop < target + 0.30
    eng.quotes.set("ACME", target + 0.60, target + 0.62)                         # higher → trail ratchets
    eng.manage()
    eng.quotes.set("ACME", target + 0.20, target + 0.22)                         # falls back through the trail → exit
    out = eng.manage()
    assert out["exits"] == 1
    with rdb.rum_session() as s:
        from sqlalchemy import select
        b = s.scalars(select(rdb.Bet)).first()
        assert b.status == "closed" and b.exit_reason == "target_trail" and b.pnl > 0
        assert eng.cash(s) == pytest.approx(10000.0 + b.pnl, abs=0.01)
        assert len(eng.candidates(s)) == 0                                       # signal marked traded


def test_disaster_stop_and_daily_halt(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    eng = _engine()
    monkeypatch.setattr(tr, "now_et", lambda: datetime(2026, 12, 9, 10, 0, tzinfo=tr.ET))
    _seed_signal(eng, price=50.0)
    eng.quotes.set("ACME", 50.14, 50.16)
    assert eng.manage()["entries"] == 1
    eng.quotes.set("ACME", 48.0, 48.02)                                           # −4% → disaster stop (−2%)
    out = eng.manage()
    assert out["exits"] == 1
    with rdb.rum_session() as s:
        from sqlalchemy import select
        b = s.scalars(select(rdb.Bet)).first()
        assert b.exit_reason == "disaster" and b.pnl < 0
    # a second signal would be tradable but the day's loss is only ~2% of NLV (< 3% halt) → still allowed
    _seed_signal(eng, sym="BETA", price=20.0)
    eng.quotes.set("BETA", 20.06, 20.07)
    assert eng.manage()["entries"] == 1
    eng.quotes.set("BETA", 19.0, 19.02)                                           # another −5% → halt reached
    out = eng.manage()
    assert out["exits"] == 1 and out["halt"].startswith("daily loss halt")
    _seed_signal(eng, sym="GAMA", price=30.0)
    eng.quotes.set("GAMA", 30.1, 30.12)
    assert eng.manage()["entries"] == 0                                           # halted: no new bets


def test_eod_flatten_and_window(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    eng = _engine()
    monkeypatch.setattr(tr, "now_et", lambda: datetime(2026, 12, 9, 15, 20, tzinfo=tr.ET))
    _seed_signal(eng, price=50.0)
    eng.quotes.set("ACME", 50.14, 50.16)
    assert eng.manage()["entries"] == 1
    monkeypatch.setattr(tr, "now_et", lambda: datetime(2026, 12, 9, 15, 56, tzinfo=tr.ET))
    out = eng.manage()
    assert out["exits"] == 1
    with rdb.rum_session() as s:
        from sqlalchemy import select
        assert s.scalars(select(rdb.Bet)).first().exit_reason == "eod"
    assert not eng.in_entry_window(datetime(2026, 12, 12, 10, 0, tzinfo=tr.ET))   # Saturday
    assert eng.in_entry_window(datetime(2026, 12, 9, 4, 30, tzinfo=tr.ET))        # pre-market entries allowed
    assert not eng.in_entry_window(datetime(2026, 12, 9, 15, 40, tzinfo=tr.ET))


def test_fees_match_ibkr_fixed_schedule():
    eng = _engine()
    assert eng.fees(100, 50.0, sell=False) == pytest.approx(1.0)                  # min 1.00
    assert eng.fees(500, 20.0, sell=False) == pytest.approx(2.5)
    sell = eng.fees(500, 20.0, sell=True)
    assert sell == pytest.approx(2.5 + 0.0000206 * 10000 + 0.000195 * 500, abs=1e-4)
    assert eng.round_trip_cost_bp(50.0, 100) > 20                                  # fees + 2×10 bp slip


# ── page + isolation ──────────────────────────────────────────────────────────
def test_page_renders_empty_and_with_rows(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient
    import src.web.routes.rumor as route
    monkeypatch.setattr(route, "get_rumor_config", lambda: RumorConfig(enabled=True))
    monkeypatch.setattr(rdb, "get_rum_engine", lambda path=None: None)
    from src.web.app import create_app
    client = TestClient(create_app())
    r = client.get("/rumor")
    assert r.status_code == 200 and "Rumor" in r.text and "DRY RUN" in r.text
    with rdb.rum_session() as s:
        s.add(rdb.Snapshot(nlv=10050.0, cash=10050.0))
        s.add(rdb.Bet(symbol="ACME", side="LONG", klass="takeover", quantity=100, entry_price=50, exit_price=50.4, exit_time=datetime.utcnow(), exit_reason="target_trail", pnl=38.0, fees=2.0, status="closed"))
        s.add(rdb.Signal(source="fmp_news", symbol="ACME", title="Acme to acquire Beta", dedupe_key="k", klass="takeover", direction=1, confidence=0.85, in_universe=True, score=90))
        rdb.journal(s, "start", "hello journal")
    r = client.get("/rumor")
    assert "ACME" in r.text and "target_trail" in r.text and "hello journal" in r.text and "takeover" in r.text
    assert client.get("/rumor/api/status").json()["closed"] == 1
    assert client.post("/rumor/pause", follow_redirects=False).status_code == 303
    with rdb.rum_session() as s:
        assert rdb.get_state(s, "paused") == "1"


def test_rumor_isolation_from_trading_modules():
    """src.rumor must never import the options/portfolio/Scottish trading code (own account, own ledger)."""
    banned = re.compile(r"^src\.(strategy|scheduler|broker\.(connection|orders|account|market_data)|core\.(database|models)|marswalk|portfolio|scottish)")
    for f in pathlib.Path("src/rumor").glob("*.py"):
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                assert not banned.match(n), f"{f.name} imports {n}"


def test_nav_and_settings_wiring():
    base = pathlib.Path("src/web/templates/base.html").read_text()
    assert 'href="/rumor"' in base and "nav_rumor" in base
    from src.core.config import Settings
    assert hasattr(Settings, "model_fields") and "rumor" in Settings.model_fields


def test_acquirer_side_detection():
    from src.rumor.classify import acquirer_side
    assert acquirer_side("Bristol Myers Squibb to Acquire Halia Therapeutics", "Bristol-Myers Squibb Company")
    assert not acquirer_side("Bristol Myers Squibb to Acquire Halia Therapeutics", "Halia Therapeutics")
    assert not acquirer_side("Halia Therapeutics to be acquired by Bristol Myers for $45 per share", "Halia Therapeutics")


# ── footprints ────────────────────────────────────────────────────────────────
def test_defense_article_parser():
    from src.rumor.footprints import parse_defense_article
    txt = ("<p>General Atomics Aeronautical Systems Inc., Poway, California, has been awarded a not-to-exceed $82,432,888 cost-plus-fixed-fee contract. "
           "Lockheed Martin Corp., Fort Worth, Texas, is awarded a $1,200,000,000 modification. Raytheon Co., Tucson, Arizona, was awarded an $8,500,000 firm-fixed-price contract.</p>")
    got = parse_defense_article(txt)
    assert [(n, v) for n, v in got] == [("General Atomics Aeronautical Systems Inc.", 82432888.0), ("Lockheed Martin Corp.", 1.2e9), ("Raytheon Co.", 8.5e6)]
    from src.rumor.footprints import clean_contractor
    assert clean_contractor("ARMY L3Harris Global Communications Inc.") == "L3Harris Global Communications Inc."
    assert clean_contractor("Aberdeen Proving Ground, Maryland, is the contracting activity. General Dynamics Mission Systems Inc.") == "General Dynamics Mission Systems Inc."
    assert clean_contractor("round Maryland is the contracting activity General Dynamics Mission Systems Inc") == "General Dynamics Mission Systems Inc"


def test_footprint_verdict_passes_through_and_ages(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    from src.rumor.footprints import _item
    monkeypatch.setattr(tr, "quote_facts", lambda sym: {"price": 50.0, "market_cap": 5e9, "avg_volume": 3e6, "exchange": "NYSE"})
    eng = _engine()
    it = _item("defense", "LMT", "DoD contract award $1,200M (LMT)", Verdict("gov_contract", +1, 0.8, True, "footprint", "x"), published=datetime.utcnow() - timedelta(hours=14))
    r = eng.poll([it])
    assert r["stored"] == 1
    with rdb.rum_session() as s:
        from sqlalchemy import select
        sig = s.scalars(select(rdb.Signal)).first()
        assert sig.klass == "gov_contract" and sig.classifier == "footprint" and sig.in_universe
        sig.seen_at = datetime.utcnow() - timedelta(hours=14)                        # seen yesterday evening
        s.flush()
        assert [c.symbol for c in eng.candidates(s)] == ["LMT"]                      # still actionable (18 h window)
        sig.klass = "takeover"
        s.flush()
        assert eng.candidates(s) == []                                                # a headline that old is not


def test_flow_scan_needs_baseline_and_rth(monkeypatch, tmp_path):
    import src.rumor.footprints as fp
    monkeypatch.setattr(fp, "_STATE", tmp_path / "fp.json")
    class FakeQ:
        def connected(self): return True
        def scanner(self, code, n=50): return [{"rank": i, "symbol": s} for i, s in enumerate(["NVDA", "ACME", "BETA"])]
        def option_volume_split(self, sym): return (9000.0, 1000.0) if sym == "ACME" else (1000.0, 9000.0)
    rth = datetime(2026, 12, 9, 11, 0, tzinfo=fp.ET)
    class FD(datetime):
        @classmethod
        def now(cls, tz=None): return rth if tz else rth.replace(tzinfo=None)
    monkeypatch.setattr(fp, "datetime", FD)
    for _ in range(29):
        assert fp.flow_scan(FakeQ()) == []                                            # baseline building
    out = fp.flow_scan(FakeQ())
    assert out == []                                                                  # all three listed in 100% of scans → not rare
    st = fp._load(); st["flow_baseline"]["seen"]["ACME"] = 2; st["flow_baseline"]["seen"]["BETA"] = 1; fp._save(st)
    out = fp.flow_scan(FakeQ())
    kinds = {i.symbol: i.extra["verdict"].klass for i in out}
    assert kinds == {"ACME": "flow_calls", "BETA": "flow_puts"} and all(i.extra["verdict"].by == "footprint" for i in out)


def test_hsr_and_trials_parsers(monkeypatch, tmp_path):
    import src.rumor.footprints as fp
    monkeypatch.setattr(fp, "_STATE", tmp_path / "fp.json")
    monkeypatch.setattr(fp, "_name_to_symbol", lambda name, cache: {"Chevron Corporation": "CVX", "Verona Pharma, Inc.": "VRNA"}.get(name, ""))
    page = '<h3 class="node-title"><a href="/legal-library/browse/early-termination-notices/20270239" hreflang="en">20270239: Hess Midstream LP; Chevron Corporation</a></h3>'
    monkeypatch.setattr(fp, "_get_text", lambda url, params=None, headers=None: page)
    out = fp.hsr_notices()
    assert len(out) == 1 and out[0].symbol == "CVX" and out[0].extra["verdict"].klass == "hsr_clearance"
    assert fp.hsr_notices() == []                                                     # deduped
    study = {"studies": [{"protocolSection": {"identificationModule": {"nctId": "NCT1", "briefTitle": "Phase 3 of X"}, "statusModule": {"overallStatus": "TERMINATED", "whyStopped": "Lack of efficacy at interim analysis"},
                                              "sponsorCollaboratorsModule": {"leadSponsor": {"name": "Verona Pharma, Inc."}}}}]}
    monkeypatch.setattr(fp, "_get_json", lambda url, params=None, headers=None: study)
    out = fp.trial_status()
    assert out[0].symbol == "VRNA" and out[0].extra["verdict"].direction == -1 and out[0].extra["verdict"].confidence == 0.8


def test_names_match_rejects_generic_first_word():
    from src.rumor.footprints import _name_words, names_match
    m = lambda a, b: names_match(_name_words(a), _name_words(b))
    assert m("L3Harris Global Communications Inc.", "L3Harris Technologies, Inc.")
    assert m("General Dynamics Land Systems Inc", "General Dynamics Corporation")
    assert not m("General Atomics Aeronautical Systems Inc.", "General Mills, Inc.")
    assert not m("Philip Yocom and Kiran Yocom", "Philip Morris International Inc.")
    assert not m("Central Maine Power", "CBC Holdings")
    assert m("The Boeing Co.", "The Boeing Company")
    assert m("Novo Nordisk A/S", "Novo Nordisk A/S")


def test_court_rulings_parser_judge_and_dedupe(monkeypatch, tmp_path):
    """CourtListener docket search → material entries only, one pre-judged Item per listed party; low confidence = scored
    only (direction 0, judged direction kept); RECAP's impossible dates and procedural entries are dropped; deduped by entry id."""
    import datetime as dt
    import src.rumor.footprints as fp
    monkeypatch.setattr(fp, "_STATE", tmp_path / "fp.json")
    monkeypatch.setattr(fp, "_name_to_symbol", lambda name, cache: {"Sandisk Corporation": "SNDK", "Ramp Business Corp.": "", "Acme Widgets Inc.": "ACME", "Monolithic 3DTM Inc.": ""}.get(name, ""))
    today = dt.date(2026, 12, 11)
    results = [
        {"caseName": "Monolithic 3DTM Inc. v. Sandisk Corporation", "court_id": "ded", "docketNumber": "1:26-cv-01500", "suitNature": "830 Patent",
         "party": ["Monolithic 3DTM Inc.", "Sandisk Corporation"], "docket_absolute_url": "/docket/1/",
         "recap_documents": [
             {"docket_entry_id": 11, "entry_date_filed": "2026-12-10", "short_description": "Memorandum Opinion", "description": "MEMORANDUM OPINION granting defendant's motion for summary judgment of non-infringement. Signed by Judge X.", "absolute_url": "/docket/1/11/"},
             {"docket_entry_id": 12, "entry_date_filed": "2026-12-10", "short_description": "Exhibit", "description": "Exhibit A to the order", "absolute_url": "/docket/1/12/"},
             {"docket_entry_id": 13, "entry_date_filed": "3926-10-30", "short_description": "Order", "description": "ORDER granting motion", "absolute_url": "/docket/1/13/"}]},
        {"caseName": "United States v. Acme Widgets Inc.", "court_id": "nysd", "docketNumber": "1:26-cv-09000", "suitNature": "410 Antitrust",
         "party": ["United States of America", "Acme Widgets Inc."], "docket_absolute_url": "/docket/2/",
         "recap_documents": [{"docket_entry_id": 21, "entry_date_filed": "2026-12-11", "short_description": "Complaint", "description": "COMPLAINT against Acme Widgets Inc. filed by United States of America.", "absolute_url": "/docket/2/21/"}]},
        {"caseName": "Doge LLC v. Ramp Business Corp.", "court_id": "nysd", "docketNumber": "1:26-cv-09001", "suitNature": "820 Copyright",
         "party": ["Doge LLC", "Ramp Business Corp."], "recap_documents": [{"docket_entry_id": 31, "entry_date_filed": "2026-12-10", "short_description": "Complaint", "description": "COMPLAINT against Ramp", "absolute_url": "/d/3/"}]},
    ]
    results += [
        {"caseName": "Phillips v. Phillips", "court_id": "txwd", "party": ["Phillips", "Phillips"],               # people, not Phillips 66
         "recap_documents": [{"docket_entry_id": 41, "entry_date_filed": "2026-12-10", "short_description": "Permanent Injunction", "description": ""}]},
        {"caseName": "United States v. Beta Corp.", "court_id": "txwd", "party": ["United States of America", "Beta Corp."],
         "recap_documents": [{"docket_entry_id": 51, "entry_date_filed": "2026-12-10", "short_description": "Order on Motion to Dismiss Complaint", "description": "ORDER denying motion"}]},
    ]
    cands = fp.parse_court_results(results, today)
    assert [(c["entry_id"], c["kind"]) for c in cands] == [(11, "ruling"), (21, "government_complaint"), (51, "ruling")]   # exhibit, typo date, private complaint, person dropped
    results = results[:3]

    class FakeMsg:
        def __init__(self, text): self.content = [type("B", (), {"text": text})()]
    class FakeClient:
        calls = 0
        class messages:
            @staticmethod
            def create(**kw):
                FakeClient.calls += 1
                if "Sandisk" in kw["messages"][0]["content"]:
                    return FakeMsg('{"parties": [{"symbol": "SNDK", "direction": 1, "confidence": 0.8, "reason": "won summary judgment of non-infringement"}]}')
                return FakeMsg('{"parties": [{"symbol": "ACME", "direction": -1, "confidence": 0.5, "reason": "antitrust complaint, outcome unknown"}]}')
    out = fp.court_rulings(client=FakeClient(), fetch=lambda since: results, today=today)
    assert FakeClient.calls == 2 and [i.symbol for i in out] == ["SNDK", "ACME"]
    v = out[0].extra["verdict"]
    assert v.klass == "court_ruling" and v.direction == 1 and v.confidence == 0.8 and "ded Memorandum Opinion" in v.reason
    v2 = out[1].extra["verdict"]
    assert v2.direction == 0 and out[1].extra["judged_direction"] == -1 and v2.confidence == 0.5          # below COURT_TRADE_CONF → scored only
    assert out[0].source == "courtlistener" and out[0].url.endswith("/docket/1/11/") and out[0].title.startswith("Court: Monolithic")
    assert fp.court_rulings(client=FakeClient(), fetch=lambda since: results, today=today) == []        # deduped by entry id
    # no model: government complaint still gets the rule direction, a ruling stays unjudged
    monkeypatch.setattr(fp, "_STATE", tmp_path / "fp2.json")
    out = fp.court_rulings(client=None, fetch=lambda since: results, today=today)
    assert out[0].extra["verdict"].direction == 0 and out[0].extra["judged_direction"] == 0
    assert out[1].extra["judged_direction"] == -1 and out[1].extra["verdict"].direction == 0 and out[1].extra["verdict"].confidence == 0.5
