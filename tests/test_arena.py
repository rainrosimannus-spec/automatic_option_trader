"""Arena (2026-12-11): scoring rules Rain agreed, read-only sources, page, and isolation from the contestants."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

from src.arena import scoring
from src.arena.config import ArenaConfig

CFG = ArenaConfig(start_date="2027-01-17")


def _series(c, pts):
    return {c: pts}


def test_month_keys_cover_start_to_today():
    assert scoring.month_keys(date(2027, 1, 17), date(2027, 3, 2)) == ["2027-01", "2027-02", "2027-03"]


def test_positive_month_rule_drawdown_rule_and_winner():
    series = {
        "trader":   [("2027-01-20", 101_000), ("2027-01-31", 103_000)],          # +3%, tiny DD
        "scottish": [("2027-01-20", 120_000), ("2027-01-25", 90_000), ("2027-01-31", 125_000)],  # +25% but DD 25%
        "rumor":    [("2027-01-20", 99_000), ("2027-01-31", 98_000)],            # negative
    }
    m = scoring.score_all(series, [], CFG, date(2027, 2, 1))[0]
    assert m.closed and m.winner == "trader" and m.prize == CFG.prize
    assert m.lines["scottish"].eligible is False and m.lines["scottish"].reason.startswith("drawdown")
    assert m.lines["rumor"].eligible is False and m.lines["rumor"].reason == "month not positive"
    assert m.lines["trader"].ret_pct == pytest.approx(3.0)


def test_no_eligible_means_no_winner_and_open_month_is_provisional():
    series = {"trader": [("2027-01-20", 99_000)], "scottish": [("2027-01-20", 98_000)], "rumor": []}
    months = scoring.score_all(series, [], CFG, date(2027, 1, 25))
    assert len(months) == 1 and months[0].closed is False and months[0].winner is None
    assert months[0].prize_reason == "no eligible contestant"
    assert months[0].lines["rumor"].reason == "no data"


def test_flows_are_not_performance():
    # scottish receives the 10k prize on Feb 3: NLV jumps 10k, return must ignore it; the DD series is flow-adjusted too
    series = {"scottish": [("2027-01-31", 100_000), ("2027-02-03", 110_000), ("2027-02-10", 108_000), ("2027-02-28", 112_000)],
              "trader": [("2027-01-31", 100_000), ("2027-02-28", 100_500)], "rumor": []}
    flows = [("2027-02-03", "scottish", "prize", 10_000.0)]
    m = scoring.score_all(series, flows, CFG, date(2027, 3, 1))[1]
    ln = m.lines["scottish"]
    assert ln.flows == 10_000 and ln.ret_pct == pytest.approx(2.0)
    assert ln.max_dd_pct == pytest.approx(2.0)      # 100k→98k adjusted, not 110k→108k
    assert m.winner == "scottish"


def test_prize_stops_at_the_repayment_line_and_repayment_is_five_pct_of_the_excess():
    cfg = ArenaConfig(start_date="2027-01-17")
    series = {"trader": [("2027-01-20", 150_000), ("2027-01-31", 240_000)], "scottish": [], "rumor": []}
    m = scoring.score_all(series, [], cfg, date(2027, 2, 1))[0]
    assert m.winner == "trader" and m.prize == 0 and "no prize" in m.prize_reason
    assert m.lines["trader"].repay_due == pytest.approx(0.05 * 40_000)


def test_repayment_stops_once_the_stake_and_prizes_are_back():
    cfg = ArenaConfig(start_date="2027-01-17")
    series = {"trader": [("2027-01-20", 150_000), ("2027-01-31", 2_400_000)], "scottish": [], "rumor": []}
    flows = [("2027-01-25", "trader", "repay", -99_000.0)]
    m = scoring.score_all(series, flows, cfg, date(2027, 2, 1))[0]
    assert m.lines["trader"].repay_due == pytest.approx(1_000.0)       # 100k invested − 99k repaid


def test_standings_track_awarded_vs_recorded_prizes_and_self_funding():
    series = {"trader": [("2027-01-20", 101_000), ("2027-01-31", 103_000), ("2027-02-05", 104_000)],
              "scottish": [("2027-01-31", 99_000)], "rumor": []}
    months = scoring.score_all(series, [], CFG, date(2027, 2, 6))
    st = scoring.standings(series, [], months, CFG)
    assert st["trader"]["wins"] == 1 and st["trader"]["awarded"] == 10_000 and st["trader"]["prize_owed"] == 10_000
    assert st["trader"]["ret_pct"] == pytest.approx(4.0) and st["trader"]["self_funded"] is False
    flows = [("2027-02-06", "trader", "repay", -100_000.0)]
    st2 = scoring.standings(series, flows, months, CFG)
    assert st2["trader"]["own_money"] == 0 and st2["trader"]["self_funded"] is True


def test_sources_read_external_sqlite_read_only(tmp_path):
    from src.arena import service
    for name, table in (("scot.db", "scot_snapshots"), ("rum.db", "rum_snapshots")):
        con = sqlite3.connect(tmp_path / name)
        con.execute(f"create table {table} (id integer primary key, ts text, nlv float)")
        con.executemany(f"insert into {table} (ts, nlv) values (?, ?)", [("2026-12-11 10:00", 9_900.0), ("2026-12-11 13:00", 10_050.0)])
        con.commit(); con.close()
    cfg = ArenaConfig(scottish_db_path=str(tmp_path / "scot.db"), rumor_db_path=str(tmp_path / "rum.db"))
    rates = {"EUR": 1.0, "USD": 0.925}                                       # IBKR LOCAL→BASE: 1 USD = 0.925 EUR
    vals = service.read_sources(cfg, trader_nlv_usd=lambda: (201_000.0, "now"), rates=rates)
    # 2026-12-14 (Rain): the board is USD — Scottish's EUR table is converted, Rumor's paper USD is not
    assert vals["trader"][0] == 201_000.0 and vals["scottish"][0] == round(10_050.0 / 0.925, 2) and vals["rumor"][0] == 10_050.0
    cfg2 = ArenaConfig(scottish_db_path=str(tmp_path / "missing.db"), rumor_db_path=str(tmp_path / "rum.db"))
    vals2 = service.read_sources(cfg2, trader_nlv_usd=lambda: None, rates=rates)
    assert set(vals2) == {"rumor"}
    # no rate for the source's currency → that source is skipped, never stored unconverted
    vals3 = service.read_sources(cfg, trader_nlv_usd=lambda: (1.0, "now"), rates={"EUR": 1.0})
    assert set(vals3) == {"trader", "rumor"}                                 # USD sources need no rate
    assert service.usd_per("USD") == 1.0 and abs(service.usd_per("EUR", rates) - 1 / 0.925) < 1e-9 and service.usd_per("EUR", {}) is None


@pytest.fixture
def client(tmp_path, monkeypatch):
    from src.arena import db as adb
    adb.reset_engine_for_tests(str(tmp_path / "arena.db"))
    from src.web.app import create_app
    from fastapi.testclient import TestClient
    yield TestClient(create_app())
    adb.reset_engine_for_tests(str(tmp_path / "arena2.db"))


def test_page_renders_before_and_after_start_and_records_flows(client, monkeypatch):
    from src.arena import service
    from src.arena.config import ArenaConfig as _C
    import src.web.routes.arena as route
    # before the start: preview, no month table
    monkeypatch.setattr(route, "get_arena_config", lambda: _C(start_date="2099-01-01"))
    service.take_snapshots(_C(start_date="2099-01-01"), trader_nlv_usd=lambda: (200_000.0, "t"), now=datetime(2026, 12, 11, 14))
    r = client.get("/arena"); assert r.status_code == 200
    assert "Testing period" in r.text and "Months" not in r.text and "200,000" in r.text
    # after the start: month table, ledger form
    monkeypatch.setattr(route, "get_arena_config", lambda: _C(start_date="2026-12-01"))
    r = client.get("/arena"); assert r.status_code == 200 and "Months" in r.text and "2026-12" in r.text
    r = client.post("/arena/flow", data={"day": "2026-12-11", "contestant": "trader", "kind": "repay", "amount": "500", "note": "test"}, follow_redirects=False)
    assert r.status_code == 303
    assert service.flows_list() == [("2026-12-11", "trader", "repay", -500.0)]
    r = client.get("/arena/api/standings"); assert r.status_code == 200 and r.json()["standings"]["trader"]["repaid"] == 500.0


def test_no_account_numbers_and_contestants_never_import_the_arena():
    for p in ["src/arena/config.py", "src/arena/service.py", "src/web/templates/arena.html", "src/web/routes/arena.py"]:
        assert not re.search(r"\bU\d{7,9}\b", Path(p).read_text()), p
    for p in list(Path("src/scottish").glob("*.py")) + list(Path("src/rumor").glob("*.py")):
        assert "arena" not in p.read_text().lower(), p
