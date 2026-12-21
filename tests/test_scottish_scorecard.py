"""2026-12-10 (Rain): the toolbox's reality check — tactic on every plan, realised P&L per tactic from real
fills, account vs SPY since start, additive schema migration for the two new columns."""
from datetime import datetime
from types import SimpleNamespace as NS

from src.scottish.scorecard import realized_by_tactic, vs_spy


def _o(i, did, sym, action, qty, price, *, sec="STK", right="", strike=0.0, exp="", comm=1.0, status="filled", t=0):
    return NS(id=i, decision_id=did, symbol=sym, sec_type=sec, right=right, strike=strike, expiry=exp, action=action,
              filled_qty=qty, fill_price=price, commission=comm, status=status, ts=datetime(2027, 1, 1, 10, t), updated_at=datetime(2027, 1, 1, 10, t))


def test_fifo_pnl_per_tactic_options_times_100_rule_closes_inherit_the_opening_tactic():
    decisions = [NS(id=1, tactic="index_premium"), NS(id=2, tactic="stock"), NS(id=3, tactic="")]
    orders = [
        # XSP put vertical opened by decision 1: sell 690P @ 3.00, buy 685P @ 1.80 → closed later by a rule (decision_id 1)
        _o(1, 1, "XSP", "SELL", 1, 3.00, sec="OPT", right="P", strike=690, exp="20270108", t=0),
        _o(2, 1, "XSP", "BUY", 1, 1.80, sec="OPT", right="P", strike=685, exp="20270108", t=1),
        _o(3, 1, "XSP", "BUY", 1, 1.00, sec="OPT", right="P", strike=690, exp="20270108", t=5),     # buy back short: +200
        _o(4, 1, "XSP", "SELL", 1, 0.40, sec="OPT", right="P", strike=685, exp="20270108", t=6),    # sell wing: −140
        # stock, two buys then one sell of 15 shares (FIFO: 10 @ 100 + 5 @ 104, sold @ 110)
        _o(5, 2, "MSFT", "BUY", 10, 100.0, t=2), _o(6, 2, "MSFT", "BUY", 10, 104.0, t=3), _o(7, 2, "MSFT", "SELL", 15, 110.0, t=7),
        # empty tactic → "other"; still open
        _o(8, 3, "NVDA", "BUY", 5, 130.0, t=4),
        _o(9, 3, "NVDA", "BUY", 5, 131.0, status="cancelled", t=8),                                   # not a fill
    ]
    r = realized_by_tactic(orders, decisions)
    assert r["index_premium"]["trades"] == 2 and r["index_premium"]["wins"] == 1 and r["index_premium"]["losses"] == 1
    assert r["index_premium"]["pnl"] == 200 - 140 - 4 * 1.0 and r["index_premium"]["open_lots"] == 0
    assert r["stock"]["trades"] == 2 and r["stock"]["pnl"] == 10 * 10 + 5 * 6 - 3 * 1.0 and r["stock"]["open_lots"] == 1
    assert r["other"] == {"trades": 0, "wins": 0, "losses": 0, "pnl": -1.0, "open_lots": 1}


def test_vs_spy_uses_the_first_snapshot_with_a_level():
    snaps = [NS(ts=datetime(2027, 1, 4), nlv=10000, spy=0.0), NS(ts=datetime(2027, 1, 5), nlv=10100, spy=700.0),
             NS(ts=datetime(2027, 1, 9), nlv=10300, spy=714.0), NS(ts=datetime(2027, 1, 10), nlv=0.0, spy=720.0)]
    b = vs_spy(snaps)
    assert {k: b[k] for k in ("since", "to", "account_pct", "spy_pct", "diff_pct")} == \
        {"since": "2027-01-05", "to": "2027-01-09", "account_pct": 1.98, "spy_pct": 2.0, "diff_pct": -0.02}
    assert b["beta_spy_pct"] is None            # no measured delta → no beta-matched line (2026-12-21)
    assert vs_spy(snaps[:2]) is None


def test_plan_tactic_is_validated_and_in_the_tool_schema():
    from src.scottish.brain import Plan, TACTICS, TOOLS, SYSTEM_PROMPT
    assert Plan(tactic="Index_Premium").tactic == "index_premium" and Plan(tactic="moon").tactic == "other" and Plan().tactic == "other"
    sp = next(t for t in TOOLS if t["name"] == "submit_plan")
    assert sp["input_schema"]["properties"]["tactic"]["enum"] == list(TACTICS) and "tactic" in sp["input_schema"]["required"]
    assert "track_record" in SYSTEM_PROMPT and "PER TACTIC" in SYSTEM_PROMPT


def test_old_db_gets_the_new_columns(tmp_path):
    import sqlite3
    from src.scottish import db as sdb
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("create table scot_snapshots (id integer primary key autoincrement, ts datetime, nlv float, cash float, buying_power float, "
                "maint_margin float, excess_liquidity float, unrealized float, realized_day float, positions_json text, account_state varchar(16))")
    con.execute("insert into scot_snapshots (ts, nlv, cash, buying_power, maint_margin, excess_liquidity, unrealized, realized_day, positions_json, account_state) "
                "values ('2026-12-09 17:45:00', 10000, 10000, 66666, 0, 10000, 0, 0, '[]', 'ok')")
    con.commit(); con.close()
    sdb.reset_engine_for_tests(str(path))
    with sdb.scot_session() as s:
        sn = s.query(sdb.Snapshot).first()
        assert sn.nlv == 10000 and (sn.spy or 0.0) == 0.0                      # old row readable, new column defaulted
        d = sdb.Decision(trigger="scheduled", tactic="trend"); s.add(d); s.flush()
        assert s.get(sdb.Decision, d.id).tactic == "trend"
    sdb.reset_engine_for_tests(str(tmp_path / "fresh.db"))


def test_briefing_carries_the_track_record(tmp_path):
    import importlib.util, pathlib
    from src.scottish import db as sdb
    from src.scottish.config import ScottishConfig
    from src.scottish.session import ScottishSession
    spec = importlib.util.spec_from_file_location("_scot_sess_tests2", pathlib.Path(__file__).with_name("test_scottish_session.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    sdb.reset_engine_for_tests(str(tmp_path / "s.db"))
    with sdb.scot_session() as s:
        d = sdb.Decision(trigger="scheduled", tactic="stock", status="executed"); s.add(d); s.flush()
        s.add(sdb.Order(decision_id=d.id, symbol="MSFT", action="BUY", quantity=1, filled_qty=1, fill_price=100.0, status="filled", commission=1.0))
        s.add(sdb.Order(decision_id=d.id, symbol="MSFT", action="SELL", quantity=1, filled_qty=1, fill_price=103.0, status="filled", commission=1.0, intent="close"))
    sess = ScottishSession(ScottishConfig(account="U_SCOT", enabled=True), mod.FakeBroker())
    sess.events_fn = lambda: []
    _, _, brief = sess.build_briefing("scheduled")
    assert brief["track_record"]["by_tactic"]["stock"]["pnl"] == 1.0 and brief["track_record"]["by_tactic"]["stock"]["wins"] == 1


def test_page_template_has_the_scorecard_block_and_spy_line():
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "src/web/templates/scottish.html").read_text()
    assert "Track record by tactic" in t and "const spy =" in t and "vs SPY" in t


def test_playbook_is_loaded_into_the_system_prompt(tmp_path):
    from src.scottish import brain
    assert brain.playbook_text(tmp_path / "missing.md") == ""
    text = brain.system_prompt_text()
    assert "=== PLAYBOOK" in text and "Regime map" in text and "index_premium" in text and "Dry-run baseline" in text
    assert text.startswith(brain.SYSTEM_PROMPT)
