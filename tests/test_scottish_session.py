"""Session logic with a fake broker and a fake brain: dry decisions record verdicts, rules fire closes,
halt is sticky, nothing is sent in dry mode."""
from types import SimpleNamespace as NS

import pytest

from src.scottish import db as sdb
from src.scottish import session as sess_mod
from src.scottish.brain import BrainResult, Plan
from src.scottish.broker import AccountNumbers
from src.scottish.config import ScottishConfig
from src.scottish.rails import Holding, Quote


class FakeBroker:
    def __init__(self, nlv=10_000.0, holdings=None):
        self.nums = AccountNumbers(nlv=nlv, cash=nlv, buying_power=nlv, excess_liquidity=nlv)
        self._holdings = holdings or []
        self.placed = []
        self.cancelled_all = 0
        self.quotes = {"SPY": Quote(bid=600.0, ask=600.2), "AAPL": Quote(bid=199.9, ask=200.1)}
    def is_connected(self): return True
    def account_numbers(self): return self.nums
    def holdings(self): return self._holdings
    def open_orders(self): return []
    def history(self, sym, days=260): return [(f"d{i}", 600.0 + i * 0.1) for i in range(260)]
    def index_level(self, sym="VIX", exchange="CBOE"): return 17.0
    def _contract(self, symbol, sec_type="STK", right="", strike=0.0, expiry=""): return NS(symbol=symbol)
    def snapshot_quote(self, contract, wait=3.0): return self.quotes.get(contract.symbol, Quote())
    def option_quote(self, symbol, expiry, right, strike): return Quote(bid=1.0, ask=1.2)
    def quotes(self, symbols): return {s: {"bid": 1, "ask": 2} for s in symbols}
    def option_chain(self, *a, **k): return {"expirations": []}
    def cancel_all_own(self): self.cancelled_all += 1; return 0
    def place_limit(self, symbol, action, quantity, limit_price, **kw):
        self.placed.append((symbol, action, quantity, limit_price, kw))
        return NS(order=NS(orderId=len(self.placed)), orderStatus=NS(status="Filled", filled=quantity, avgFillPrice=limit_price), fills=[])
    def wait_fill(self, trade, secs): return "Filled", trade.orderStatus.filled, trade.orderStatus.avgFillPrice, 1.0
    def modify_limit(self, t, p): pass
    def cancel(self, t): pass
    # 2026-12-11 connection-loss handling
    alive = True
    def ping(self): return self.alive
    def reconnect(self, max_retries=2): return self.alive
    def ensure_trading(self): return self.alive
    def find_open_order(self, *a, **k): return None


@pytest.fixture
def scot_db(tmp_path):
    sdb.reset_engine_for_tests(str(tmp_path / "scot.db"))
    yield
    sdb.reset_engine_for_tests(str(tmp_path / "scot2.db"))


def plan(**kw):
    base = {"thesis": "t", "regime": "r", "orders": [], "rules": [], "cancel_rule_ids": [], "next_review": ""}
    base.update(kw)
    return Plan.model_validate(base)


def test_dry_decision_records_verdicts_and_sends_nothing(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=True)
    b = FakeBroker()
    s = sess_mod.ScottishSession(cfg, b)
    p = plan(orders=[{"symbol": "SPY", "action": "BUY", "quantity": 4, "limit_price": 600.1},                 # 4×600×50% = 1,200 ≤ 1,500 (75% of the rail: unproven tactic, stage 1)
                     {"symbol": "AAPL", "action": "SELL", "quantity": 10, "limit_price": 200.0}],              # short stock → veto
             rules=[{"contract_key": "SPY", "kind": "stop_below", "level": 570, "note": "wrong"}])
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=p, tool_calls=1, served_by="m"))
    did = s.decide("manual", dry=True)
    assert b.placed == []
    with sdb.scot_session() as db:
        d = db.get(sdb.Decision, did)
        assert d.status == "dry" and "BRIEFING" in d.briefing and d.nlv_at == 10_000
        rows = db.query(sdb.Order).order_by(sdb.Order.id).all()
        assert [r.status for r in rows] == ["dry", "vetoed"]
        assert rows[0].worst_case == pytest.approx(1200.2, abs=0.1) and "undefined" in rows[1].rail_verdict
        assert [r.kind for r in sdb.active_rules(db)] == ["stop_below"]


def test_live_decision_places_approved_orders_in_group_order(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = FakeBroker()
    s = sess_mod.ScottishSession(cfg, b)
    p = plan(orders=[{"symbol": "AAPL", "action": "SELL", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 190, "expiry": "20261219",
                      "limit_price": 1.1, "group": "g"},
                     {"symbol": "AAPL", "action": "BUY", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 180, "expiry": "20261219",
                      "limit_price": 1.1, "group": "g"}])
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=p))
    did = s.decide("scheduled")
    # the long leg (BUY) went first even though the plan listed the short first
    assert [(x[1], x[4]["strike"]) for x in b.placed] == [("BUY", 180.0), ("SELL", 190.0)]
    assert all(x[4]["sec_type"] == "OPT" for x in b.placed)
    with sdb.scot_session() as db:
        assert db.get(sdb.Decision, did).status == "executed"
        assert {r.status for r in db.query(sdb.Order).all()} == {"filled"}


def test_no_action_and_brain_error_paths(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True)
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    monkeypatch.setattr(sess_mod, "run_brain", lambda *a, **k: BrainResult(no_action_reason="no edge"))
    did = s.decide()
    monkeypatch.setattr(sess_mod, "run_brain", lambda *a, **k: BrainResult(error="boom"))
    did2 = s.decide()
    with sdb.scot_session() as db:
        assert db.get(sdb.Decision, did).status == "no_action" and db.get(sdb.Decision, did).thesis == "no edge"
        assert db.get(sdb.Decision, did2).status == "error" and db.get(sdb.Decision, did2).error == "boom"


def test_manage_enforces_a_stop_rule_and_halts_sticky(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = FakeBroker(holdings=[Holding("SPY", 5, mark=600.0, avg_cost=610.0)])
    s = sess_mod.ScottishSession(cfg, b)
    monkeypatch.setattr(sess_mod, "now_et", lambda: __import__("datetime").datetime(2026, 12, 7, 11, 0))   # Monday, RTH
    with sdb.scot_session() as db:
        db.add(sdb.Rule(contract_key="SPY", kind="stop_below", level=605.0, note="test"))
    out = s.manage()
    assert out["rules_fired"] == [1]
    assert b.placed and b.placed[0][:3] == ("SPY", "SELL", 5) and b.placed[0][3] == 600.0      # marketable: at the bid
    with sdb.scot_session() as db:
        r = db.get(sdb.Rule, 1)
        assert r.active is False and r.fired_at is not None
        assert db.query(sdb.Order).filter_by(source="rule").one().status == "filled"
        assert sdb.get_float(db, "peak_nlv") == 10_000 and sdb.get_state(db, "day_start_date") == "2026-12-07"
    # drawdown: NLV falls 45% → halt, orders cancelled, sticky even after recovery
    b.nums.nlv = 5_500
    out = s.manage()
    assert out["state"] == "halt" and b.cancelled_all == 1
    b.nums.nlv = 9_900
    out = s.manage()
    assert out["state"] == "halt" and "re-arm" in out["reason"]
    with sdb.scot_session() as db:
        sdb.set_state(db, "halted", "0")
    assert s.manage()["state"] == "ok"


def test_briefing_contains_rails_positions_and_market(scot_db):
    cfg = ScottishConfig(account="U_SCOT", enabled=True)
    s = sess_mod.ScottishSession(cfg, FakeBroker(holdings=[Holding("SPY", 5, mark=600.0, avg_cost=590.0)]))
    text, ctx, brief = s.build_briefing("manual")
    assert brief["rails"]["per_position_max_loss"] == 2000.0 and brief["rails"]["hard_halt_below_nlv"] == 6000.0
    assert brief["positions"][0]["key"] == "SPY" and brief["positions"][0]["unrl"] == 50.0
    assert "SPY" in brief["market"] and brief["market"]["VIX"] == 17.0 and "vs_ma200" in brief["market"]["SPY"]
    assert ctx.gross_stock_notional == 3000.0 and "submit_plan" in text


def test_per_session_model_override_reaches_the_brain_and_the_row(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, decision_models={"09:45": "claude-fable-5-2"})
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    seen = []
    monkeypatch.setattr(sess_mod, "run_brain", lambda c, brief, tools: seen.append(c.model) or BrainResult(no_action_reason="x"))
    d1 = s.decide("scheduled", model=cfg.decision_models["09:45"])
    d2 = s.decide("event")
    assert seen == ["claude-fable-5-2", "claude-opus-5-5"]
    assert cfg.model == "claude-opus-5-5"            # the override never leaks into the shared config
    with sdb.scot_session() as db:
        assert db.get(sdb.Decision, d1).model == "claude-fable-5-2" and db.get(sdb.Decision, d2).model == "claude-opus-5-5"


def test_unfilled_short_leg_walks_to_the_live_bid_and_retries_once(scot_db, monkeypatch):
    """2026-12-10: the 670P wing filled, the 680P short sat 45 s at a stale limit with 2-cent steps and was cancelled
    twice → a stray long put all day. Now: the limit walks to the LIVE bid inside the window, the short leg gets one
    retry starting at the bid, and the cancel message tells the trader it was our window, not a broker rejection."""
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False, fill_wait_secs=45, reprice_every_secs=15)
    b = FakeBroker()
    modified = []
    def wait_fill(trade, secs):
        sym, action, qty, limit, kw = b.placed[trade.order.orderId - 1]
        if action == "BUY":
            return "Filled", qty, 4.18, 1.0
        return "Submitted", 0, 0.0, 0.0
    b.wait_fill = wait_fill
    b.modify_limit = lambda t, p: modified.append(round(p, 2))
    b.option_quote = lambda symbol, expiry, right, strike: Quote(bid=5.30, ask=5.50) if strike == 680 else Quote(bid=4.15, ask=4.36)   # live 680P sits below the trader's 5.45
    s = sess_mod.ScottishSession(cfg, b)
    with sdb.scot_session() as db:
        db.add(sdb.Snapshot(nlv=10_000.0, cash=10_000.0, account_state="ok", positions_json="[]"))
    p = plan(orders=[{"symbol": "XSP", "action": "SELL", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 680, "expiry": "20270107", "limit_price": 5.45, "group": "g"},
                     {"symbol": "XSP", "action": "BUY", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 670, "expiry": "20270107", "limit_price": 4.32, "group": "g"}])
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=p))
    did = s.decide("scheduled")
    # the first short-leg window laddered from 5.45 toward the live bid and reached it; the retry started AT the bid
    assert modified and modified[-1] == 5.30 and all(modified[i] >= modified[i + 1] for i in range(len(modified) - 1))
    sells = [x for x in b.placed if x[1] == "SELL"]
    assert len(sells) == 2 and sells[1][3] == 5.30                                      # retry placed at the live bid
    with sdb.scot_session() as db:
        rows = db.query(sdb.Order).order_by(sdb.Order.id).all()
        assert [r.status for r in rows] == ["cancelled", "filled", "cancelled"]
        assert "our cancel, not a broker rejection" in rows[0].message and "bid 5.30" in rows[0].message
        assert rows[2].limit_price == 5.30 and "retry at the live bid" in rows[2].rationale
        assert db.get(sdb.Decision, did).status == "executed"                           # the wing filled
    with sdb.scot_session() as db:
        assert db.query(sdb.Order).first().message.startswith("not filled within the 45 s working window")   # the trader reads this "why" in its briefing


def _arm(b):
    """Live-looking option quotes for the 670/660 vertical so the rails pass (the default fake quote is 1.0/1.2)."""
    b.option_quote = lambda symbol, expiry, right, strike: Quote(bid=6.10, ask=6.30) if strike == 670 else Quote(bid=5.00, ask=5.30)
    return b


def _vertical():
    return plan(orders=[{"symbol": "XSP", "action": "SELL", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 670, "expiry": "20270105", "limit_price": 6.19, "group": "g"},
                        {"symbol": "XSP", "action": "BUY", "quantity": 1, "sec_type": "OPT", "right": "P", "strike": 660, "expiry": "20270105", "limit_price": 5.15, "group": "g"}])


def test_connection_loss_at_placement_reconnects_and_retries_the_leg_once(scot_db, monkeypatch):
    """2026-12-11 09:47 ET: 'Socket disconnect' at the first placeOrder killed the job; both rows stayed "new", nothing
    was sent, no alert. Now: reconnect, confirm nothing happened at the gateway, retry once on a fresh quote."""
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = _arm(FakeBroker())
    orig = b.place_limit
    calls = {"n": 0}
    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("Socket disconnect")
        return orig(*a, **k)
    b.place_limit = flaky
    s = sess_mod.ScottishSession(cfg, b)
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=_vertical()))
    did = s.decide("scheduled")
    with sdb.scot_session() as db:
        rows = db.query(sdb.Order).order_by(sdb.Order.id).all()
        assert [r.status for r in rows] == ["filled", "failed", "filled"]           # short leg row, long leg (lost) row, long leg retry row
        assert "connection lost before the order went out" in rows[1].message and "retried once" in rows[1].message
        assert "retry after the connection was restored" in rows[2].rationale
        assert db.get(sdb.Decision, did).status == "executed"
        assert not db.query(sdb.Order).filter_by(status="new").count()
    assert [x[1] for x in b.placed] == ["BUY", "SELL"]                                   # long leg (retry) first, then the short


def test_connection_loss_with_gateway_unreachable_fails_the_plan_loudly(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = _arm(FakeBroker())
    def dead(*a, **k):
        b.alive = False
        raise ConnectionError("Socket disconnect")
    b.place_limit = dead
    s = sess_mod.ScottishSession(cfg, b)
    alerts = []
    s.alert = lambda text, priority="default": alerts.append((priority, text))
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=_vertical()))
    did = s.decide("scheduled")
    with sdb.scot_session() as db:
        rows = db.query(sdb.Order).order_by(sdb.Order.id).all()
        assert [r.status for r in rows] == ["cancelled", "failed"]                      # short withheld (long leg failed), long leg failed
        assert "gateway unreachable" in rows[1].message and not db.query(sdb.Order).filter_by(status="new").count()
        assert db.get(sdb.Decision, did).status == "failed"
    assert any(p == "high" and "not sent" in t for p, t in alerts)


def test_dead_socket_before_the_first_leg_sends_nothing(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = _arm(FakeBroker()); b.alive = False
    s = sess_mod.ScottishSession(cfg, b)
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=_vertical()))
    did = s.decide("scheduled")
    assert b.placed == []
    with sdb.scot_session() as db:
        assert {r.status for r in db.query(sdb.Order).all()} == {"failed"}
        d = db.get(sdb.Decision, did); assert d.status == "failed" and "unreachable" in d.error


def test_fill_that_happened_during_the_loss_is_recovered_from_positions(scot_db, monkeypatch):
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    b = _arm(FakeBroker())
    def lost_after_fill(symbol, action, quantity, limit_price, **kw):
        b._holdings = [Holding("XSP", 1, sec_type="OPT", right="P", strike=660.0, expiry="20270105", mark=5.2, avg_cost=5.15)]
        raise ConnectionError("Socket disconnect")
    b.place_limit = lost_after_fill
    s = sess_mod.ScottishSession(cfg, b)
    monkeypatch.setattr(sess_mod, "run_brain", lambda cfg, brief, tools: BrainResult(plan=_vertical()))
    s.decide("scheduled")
    with sdb.scot_session() as db:
        long_leg = db.query(sdb.Order).filter_by(action="BUY").one()
        assert long_leg.status == "filled" and long_leg.fill_price == 5.15 and "position check" in long_leg.message


def test_reconcile_stale_orders_marks_old_new_rows_failed(scot_db):
    from datetime import datetime, timedelta
    cfg = ScottishConfig(account="U_SCOT", enabled=True, dry_run=False)
    s = sess_mod.ScottishSession(cfg, FakeBroker())
    with sdb.scot_session() as db:
        for age_min, st in ((30, "new"), (1, "new"), (30, "submitted")):
            db.add(sdb.Order(group="g", symbol="XSP", sec_type="OPT", right="P", strike=660, expiry="20270105", action="BUY", quantity=1,
                             intent="open", limit_price=5.0, rationale="", source="brain", rail_verdict="", worst_case=0, status=st,
                             ts=datetime.utcnow() - timedelta(minutes=age_min), ibkr_order_id=77 if st == "submitted" else 0))
    assert s.reconcile_stale_orders(older_than_min=10) == 2
    with sdb.scot_session() as db:
        assert sorted(r.status for r in db.query(sdb.Order).all()) == ["failed", "new", "unknown"]


def test_menu_review_counts_traded_priced_streak_and_never_priced():
    """2026-12-15: the briefing mirror for a menu that shrank to one instrument (7 no_action sessions re-pricing XSP)."""
    from types import SimpleNamespace as N
    from src.scottish.session import ScottishSession
    rows = [N(status="no_action", tactic="index_premium,event_vol"), N(status="no_action", tactic="index_premium"),
            N(status="no_action", tactic=""), N(status="executed", tactic="index_premium"), N(status="vetoed", tactic="index_premium"),
            N(status="no_action", tactic="index_premium")]
    m = ScottishSession.menu_review(rows)
    assert m["no_action_streak"] == 3 and m["tactics_traded"] == {"index_premium": 2}
    assert m["tactics_priced_without_trading"] == {"index_premium": 3, "event_vol": 1}
    assert set(m["tactics_never_priced"]) == {"trend", "reversal", "stock", "hedge"} and m["sessions_reviewed"] == 6
