"""2026-12-14 execution-quality fixes after the first 7 closed paper bets: sanitised quotes + confirmed stops (3 of 4 stop exits
printed outside the day's range), the sized stop is the executed stop, earnings previews are not results, a headline beat needs
a surprise record, opposite-direction conflicts block, paper mirrors live (no shorts, no SPY hedge leg)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from src.rumor import db as rdb
from src.rumor.classify import by_rules
from src.rumor.config import RumorConfig, RumorRails
from src.rumor.quotes import Q, in_rth, sanitize_quote
from src.rumor.sizing import size_notional
from test_rumor import FakeQuotes, _engine, _no_network_risk, fresh_db  # noqa: F401


def test_sanitize_quote_drops_stale_or_wide_markets():
    assert sanitize_quote(99.9, 100.1, 100.0) == (99.9, 100.1)                      # a live two-sided market
    assert sanitize_quote(117.5, 127.85, 118.0) == (None, None)                     # INCY 12-10: an ask 8% above the tape
    assert sanitize_quote(43.6, 43.7, 46.3) == (None, None)                         # BKR 12-14: pre-market bid/ask lingering into RTH
    assert sanitize_quote(43.6, 43.7, 46.3, rth=False) == (43.6, 43.7)              # outside RTH the tape is the previous close → only the spread counts
    assert sanitize_quote(100.0, 100.5, 100.2) == (None, None)                      # 50 bp spread > 40
    assert sanitize_quote(100.2, 100.0, 100.1) == (None, None)                      # crossed
    assert sanitize_quote(None, 100.1, 100.0) == (None, None)
    assert sanitize_quote(99.9, 100.1, None) == (99.9, 100.1)                       # no tape → spread check only
    import pytz
    et = pytz.timezone("US/Eastern")
    assert in_rth(et.localize(datetime(2026, 12, 14, 9, 31))) and not in_rth(et.localize(datetime(2026, 12, 14, 9, 29)))
    assert not in_rth(et.localize(datetime(2026, 12, 12, 10, 0)))                   # Saturday


def test_multiday_stop_needs_two_passes_and_resets_on_recovery(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda sym, bench="SPY", **kw: {"sigma": 0.02, "beta": 1.0, "ret20": 0.0, "n": 60, "source": "test"})
    eng = _engine(RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 3, "min_market_cap": 1e9}), intraday_all=False)
    eng.cfg.stop_confirm_secs = 0.0
    with rdb.rum_session() as s:
        s.add(rdb.Signal(seen_at=datetime(2026, 12, 10, 22, 0), published_at=datetime(2026, 12, 10, 21, 30), source="dod", symbol="LMT", klass="gov_contract",
                         direction=1, confidence=0.8, in_universe=True, dedupe_key="a"))
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 11, 9, 32)))
    assert eng.manage()["entries"] == 1
    with rdb.rum_session() as s:
        b = eng.open_positions(s)[0]
        # the EXECUTED stop is the sized one: max(5% strategy, 2 × 2% × √5 = 8.9%) → 8.9% below the fill, not 5%
        assert b.stop_price == pytest.approx(b.entry_price * (1 - 2 * 0.02 * 5 ** 0.5), rel=1e-3)
        assert "stop 8.9%" in b.note
        stop = b.stop_price
    eng.quotes.set("LMT", stop * 0.99, stop * 0.99 + 0.02)                           # one pass through the stop → recorded, not exited
    assert eng.manage()["exits"] == 0
    with rdb.rum_session() as s:
        assert "stop level touched" in eng.open_positions(s)[0].note
    eng.quotes.set("LMT", 99.9, 100.1, 100.0)                                        # the phantom print is gone → counter resets
    assert eng.manage()["exits"] == 0
    eng.quotes.set("LMT", stop * 0.99, stop * 0.99 + 0.02)
    assert eng.manage()["exits"] == 0                                                # first touch again
    assert eng.manage()["exits"] == 1                                                # held for a second pass → real
    with rdb.rum_session() as s:
        from sqlalchemy import select
        assert s.scalars(select(rdb.Bet)).first().exit_reason == "stop"


def test_stop_cap_bounds_the_executed_stop():
    wild = size_notional(nlv=10_000, cash=10_000, sigma=0.079, hold_days=5, stop_pct=0.05, edge_bp=100, confidence=1.0,
                         risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100, stop_cap=0.12)
    assert wild.eff_stop == pytest.approx(0.12)                                     # NVDA 12-14: σ 7.9%/d would have sized to a 35% stop
    assert wild.notional == pytest.approx(10_000 * 0.01 / 0.12, abs=1)
    tight = size_notional(nlv=10_000, cash=10_000, sigma=0.01, hold_days=5, stop_pct=0.15, edge_bp=100, confidence=1.0,
                          risk_per_bet_pct=0.01, max_notional_pct=0.25, vol_stop_mult=2.0, edge_ref_bp=100, stop_cap=0.12)
    assert tight.eff_stop == pytest.approx(0.15)                                    # never below the strategy's own stop
    assert RumorRails().max_stop_pct == 0.12 and RumorRails().hedge_multiday is False


@pytest.mark.parametrize("title,klass", [
    ("Will Nike (NKE) Beat Estimates Again in Its Next Earnings Report?", "other"),
    ("Can Adobe top expectations in Q4? What to expect", "other"),
    ("Nike expected to beat estimates when it reports Thursday", "other"),
    ("Nike beats estimates on strong China sales", "earnings_beat"),
    ("Adobe Q4 earnings beat estimates on AI and enterprise strength", "earnings_beat"),
    ("Oracle misses expectations as cloud growth slows", "earnings_miss"),
])
def test_earnings_previews_are_not_results(title, klass):
    v = by_rules(title)
    assert v.klass == klass
    if klass == "other":
        assert v.is_new is False and "preview" in v.reason


def _sig(s, sym, klass, direction, seen, source="fmp_news", conf=0.7, key=""):
    s.add(rdb.Signal(seen_at=seen, published_at=seen, source=source, symbol=sym, klass=klass, direction=direction, confidence=conf,
                     in_universe=True, dedupe_key=key or f"{sym}:{klass}:{seen.isoformat()}"))


def test_candidates_block_conflicts_headline_beats_and_paper_shorts(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    eng = _engine(RumorConfig(dry_run=True, paper_capital=10000.0, rails={"max_concurrent": 5, "min_market_cap": 1e9}), intraday_all=False)
    monkeypatch.setattr(tr, "now_et", lambda: tr.ET.localize(datetime(2026, 12, 11, 9, 32)))
    with rdb.rum_session() as s:
        _sig(s, "ADBE", "earnings_beat", +1, datetime(2026, 12, 10, 22, 0))                 # headline beat …
        _sig(s, "ADBE", "guidance_down", -1, datetime(2026, 12, 10, 13, 0))                 # … after a fresh opposite signal → conflict
        _sig(s, "NKE", "earnings_beat", +1, datetime(2026, 12, 10, 22, 0))                  # headline beat, no surprise record
        _sig(s, "CRM", "earnings_beat", +1, datetime(2026, 12, 10, 22, 0))                  # headline beat WITH a SUE record → ok
        _sig(s, "CRM", "earnings_sue_pos", +1, datetime(2026, 12, 10, 21, 50), source="earnings_sue")
        _sig(s, "LMT", "gov_contract", +1, datetime(2026, 12, 10, 22, 0), source="dod")    # plain long → ok
        _sig(s, "XYZ", "gov_contract", -1, datetime(2026, 12, 10, 22, 0), source="dod")    # a short in dry run → skipped (paper mirrors live)
    with rdb.rum_session() as s:
        got = {r.symbol for r, st in eng.candidates(s)}
        assert got == {"CRM", "LMT"}
        from sqlalchemy import select
        notes = {(r.symbol, r.klass): r.note for r in s.scalars(select(rdb.Signal)).all()}
        assert "conflicting guidance_down" in notes[("ADBE", "earnings_beat")] and "without a surprise record" in notes[("NKE", "earnings_beat")]
    eng.cfg.rails.allow_short = True
    with rdb.rum_session() as s:
        assert "XYZ" in {r.symbol for r, st in eng.candidates(s)}


@pytest.mark.parametrize("title,text,klass", [
    ("These Analysts Cut Their Forecasts On Oracle Following Q2 Results", "… one firm raises its forecast for cloud …", "other"),   # 12-15 miss: body matched, headline is analyst commentary
    ("Carnival may start 2027 with cautious guidance, but UBS sees scope for upside", "", "other"),                                # speculation + broker
    ("Cracker Barrel Raises FY27 Outlook: Is It Time to Buy the Stock?", "", "other"),                                             # opinion piece / question
    ("Cloudflare climbs after landing $8.6B CPU computing deal; raises guidance", "", "guidance_up"),
    ("Puma shares go off track after profit warning", "", "guidance_down"),
    ("Humana Targets $42 in 2028 Earnings as Medicare Advantage Growth Boosts Outlook", "", "guidance_up"),
])
def test_guidance_needs_the_company_as_actor_in_the_headline(title, text, klass):
    v = by_rules(title, text)
    assert v.klass == klass, v
    if klass == "other":
        assert v.confidence < 0.6                                       # (a title no rule matches is also "other", is_new True)


def test_headline_guard_applies_to_llm_verdicts_too():
    from src.rumor.classify import Verdict, headline_guard
    llm = Verdict("guidance_up", 1, 0.8, True, "llm", "raised outlook")
    g = headline_guard(llm, "These Analysts Cut Their Forecasts On Oracle Following Q2 Results")
    assert g.klass == "other" and g.by == "llm" and "analyst" in g.reason
    assert headline_guard(llm, "Oracle raises full-year outlook on cloud demand") is llm
    beat = Verdict("earnings_beat", 1, 0.7, True, "llm", "beat")
    assert headline_guard(beat, "Will Nike (NKE) Beat Estimates Again in Its Next Earnings Report?").klass == "other"


# ── 2026-12-15: AZN booked LONG as the buyer of Rhythm — acquirer side, headline-only matching, one story one vote ──
@pytest.mark.parametrize("title,is_buyer", [
    ("AstraZeneca strikes $11.2bn deal for Rhythm Pharmaceuticals to expand into rare obesity treatments", True),
    ("AstraZeneca to buy rare-obesity drugmaker Rhythm for $10.1B in cash", True),
    ("AstraZeneca in advanced talks to buy Rhythm Pharmaceuticals for about $10B", True),
    ("AstraZeneca agrees to buy Rhythm Pharmaceuticals", True),
    ("Rhythm Pharmaceuticals to be acquired by AstraZeneca for $11.2bn", False),
    ("AstraZeneca FDA approval for Imfinzi in gastric cancer", False),
])
def test_acquirer_side_recognises_deal_headlines(title, is_buyer):
    from src.rumor.classify import acquirer_side
    assert acquirer_side(title, "AstraZeneca PLC") is is_buyer
    assert acquirer_side(title, "Rhythm Pharmaceuticals, Inc.") is False


def test_rule_classes_need_the_headline_not_only_the_body():
    assert by_rules("AstraZeneca strikes $11.2bn deal for Rhythm Pharmaceuticals", "… AstraZeneca agreed to acquire Rhythm for $225 per share in cash …").klass == "other"
    v = by_rules("AstraZeneca to buy rare-obesity drugmaker Rhythm for $10.1B in cash", "… Rhythm's drug won FDA approval in 2024 …")
    assert v.klass == "other" and "body" in v.reason
    assert by_rules("Rhythm Pharmaceuticals to be acquired by AstraZeneca for $225 per share in cash", "").klass == "takeover"


def test_buyer_of_a_deal_is_stored_as_acquirer_minus_one(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    from src.rumor.classify import CLASSES
    from src.rumor.impact import PRIORS
    from src.rumor.sources import Item
    assert CLASSES["acquirer"] == -1 and "acquirer" in PRIORS and "acquirer" in tr.MAX_AGE_MIN
    monkeypatch.setattr(tr, "quote_facts", lambda sym: {"price": 180.0, "market_cap": 2e11, "avg_volume": 5e6, "exchange": "NASDAQ", "name": "AstraZeneca PLC"})
    eng = _engine(intraday_all=False)
    eng.poll([Item("fmp_news", "AZN", "AstraZeneca to buy rare-obesity drugmaker Rhythm for $10.1B in cash", published_at=datetime.utcnow()),
              Item("fmp_news", "AZN", "AstraZeneca strikes $11.2bn deal for Rhythm Pharmaceuticals to expand into rare obesity treatments", published_at=datetime.utcnow())])
    with rdb.rum_session() as s:
        from sqlalchemy import select
        rows = s.scalars(select(rdb.Signal).where(rdb.Signal.symbol == "AZN")).all()
        assert rows and all(r.klass == "acquirer" and r.direction == -1 for r in rows), [(r.klass, r.direction) for r in rows]


def test_one_story_one_vote_and_stale_analyst_grades_do_not_vote():
    from types import SimpleNamespace as N
    from src.rumor.evidence import votes_from_signals, same_story
    now = datetime(2026, 12, 15, 10, 0)
    rows = [N(klass="takeover", direction=1, confidence=0.85, in_universe=True, is_new=True, seen_at=now - timedelta(hours=2),
              title="AstraZeneca strikes $11.2bn deal for Rhythm Pharmaceuticals to expand into rare obesity treatments"),
            N(klass="fda_positive", direction=1, confidence=0.8, in_universe=True, is_new=True, seen_at=now - timedelta(minutes=10),
              title="AstraZeneca to buy rare-obesity drugmaker Rhythm Pharmaceuticals for $10.1B in cash to expand rare obesity treatments"),
            N(klass="analyst_up", direction=1, confidence=0.7, in_universe=True, is_new=True, seen_at=now - timedelta(days=5), title="HSBC upgrade: Hold → Buy (AZN)"),
            N(klass="buyback", direction=1, confidence=0.7, in_universe=True, is_new=True, seen_at=now - timedelta(days=1), title="AstraZeneca announces $5B share buyback")]
    assert same_story(rows[0].title, rows[0].seen_at, rows[1].title, rows[1].seen_at)
    votes = votes_from_signals(rows, now=now)
    assert sorted(v.klass for v in votes) == ["buyback", "takeover"]                      # one Rhythm story, no 5-day-old upgrade
    rows[2].seen_at = now - timedelta(days=1)
    assert sorted(v.klass for v in votes_from_signals(rows, now=now)) == ["analyst_up", "buyback", "takeover"]
