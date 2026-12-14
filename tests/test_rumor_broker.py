"""Rumor live broker (src/rumor/broker.py) + the engine's execution step (Rain 2026-12-12: "build the rumor live
broker now, dry run until the account arrives"). Fakes only — no gateway."""
from __future__ import annotations

import ast
import pathlib
import re
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_rumor import FakeQuotes, fresh_db  # noqa: F401,E402

from src.rumor import db as rdb
from src.rumor.broker import Fill, RumorBroker, parse_account_values
from src.rumor.config import RumorConfig
from src.rumor.trader import RumorEngine


def _av(tag, value, currency="USD", account="UR"):
    return SimpleNamespace(tag=tag, value=value, currency=currency, account=account)


def test_parse_account_values_prefers_base_currency_rows():
    n = parse_account_values([_av("NetLiquidation", "10100", "USD"), _av("NetLiquidation", "9300", "BASE"),
                              _av("TotalCashValue", "4000"), _av("BuyingPower", "16000"), _av("UnrealizedPnL", "nan")])
    assert n.nlv == 9300 and n.cash == 4000 and n.buying_power == 16000 and n.currency == "USD"


def test_own_filters_rows_to_the_rumor_account():
    b = RumorBroker(RumorConfig(account="UR"))
    rows = [_av("NetLiquidation", "1", account="UR"), _av("NetLiquidation", "2", account="UOPT")]
    assert [r.value for r in b._own(rows)] == ["1"]


def test_execute_refuses_without_account_or_connection():
    b = RumorBroker(RumorConfig(account=""))
    assert b.execute("AAPL", "BUY", 1, 100.0).status == "Blocked"
    b2 = RumorBroker(RumorConfig(account="UR"))
    b2._stock_type["AAPL"] = "COMMON"
    f = b2.execute("AAPL", "BUY", 1, 100.0)
    assert f.status == "Error" and not f.ok
    assert b2.execute("AAPL", "HOLD", 1, 100.0).status == "Blocked"


def test_etf_shares_are_blocked():
    b = RumorBroker(RumorConfig(account="UR"))
    b._stock_type["SPY"] = "ETF"
    assert "PRIIPs" in b.block_reason("SPY")
    assert b.execute("SPY", "SELL", 5, 600.0).status == "Blocked"


class _Trade:
    def __init__(self, order, status, filled, avg):
        self.order = order
        self.orderStatus = SimpleNamespace(status=status, filled=filled, avgFillPrice=avg)
        self.fills = [SimpleNamespace(commissionReport=SimpleNamespace(commission=1.05))] if filled else []
        self.log = []


class _IB:
    """Just enough of ib_insync.IB for RumorBroker.execute: records the order, fills per `plan`."""
    def __init__(self, plan):
        self.plan = plan            # (status, filled, avg)
        self.placed = []
        self.cancelled = []
        self.RequestTimeout = 20
    def isConnected(self): return True
    def qualifyContracts(self, c): return [c]
    def placeOrder(self, c, o):
        o.orderId = 77
        self.placed.append((c, o))
        st, filled, avg = self.plan
        return _Trade(o, st, filled, avg)
    def cancelOrder(self, o): self.cancelled.append(o.orderId)
    def sleep(self, *_): pass


def _broker(plan):
    b = RumorBroker(RumorConfig(account="UR", fill_wait_secs=0.0))
    b.ib = _IB(plan)
    b._stock_type["ACME"] = "COMMON"
    import contextlib
    b.lock = contextlib.nullcontext()
    return b


def test_execute_stamps_account_and_reports_the_fill():
    b = _broker(("Filled", 10, 50.02))
    f = b.execute("ACME", "BUY", 10, 50.05)
    assert f.ok and f.status == "Filled" and f.filled == 10 and f.avg_price == 50.02 and f.commission == 1.05 and f.order_ids == [77]
    c, o = b.ib.placed[0]
    assert o.account == "UR" and o.tif == "DAY" and o.outsideRth is False and o.lmtPrice == 50.05 and o.action == "BUY"


def test_execute_partial_cancels_remainder_and_unfilled_reports_zero():
    b = _broker(("Submitted", 4, 50.0))
    f = b.execute("ACME", "BUY", 10, 50.05, wait=0.0)
    assert f.status == "Partial" and f.filled == 4 and b.ib.cancelled == [77]
    b = _broker(("Submitted", 0, 0.0))
    f = b.execute("ACME", "SELL", 10, 50.0, wait=0.0)
    assert f.status == "Unfilled" and not f.ok and b.ib.cancelled == [77]


# ── engine execution step ──────────────────────────────────────────────────────────────────
class FakeBroker:
    def __init__(self, connected=True, plan=None, nlv=12000.0, cash=7000.0, positions=None):
        self._connected = connected
        self.plan = plan or {}           # symbol → Fill
        self.calls = []
        self.n = SimpleNamespace(nlv=nlv, cash=cash)
        self._positions = positions or []
    def is_connected(self): return self._connected
    def ensure_trading(self): return self._connected
    def account_numbers(self, max_age=20.0): return self.n if self._connected else None
    def block_reason(self, symbol): return "SPY is an ETF: shares not tradable on this account (EU PRIIPs/KID)" if symbol == "SPY" else ""
    def execute(self, symbol, action, qty, limit, wait=20.0):
        self.calls.append((symbol, action, qty, round(limit, 2)))
        return self.plan.get(symbol, Fill("Filled", qty, limit, 1.0, [1]))
    def positions(self): return self._positions


def _sig(s, sym="ACME", klass="gov_contract", direction=1):
    sig = rdb.Signal(source="t", symbol=sym, title="x", klass=klass, direction=direction, confidence=0.8, seen_at=datetime.utcnow(),
                     in_universe=True, score=1.0, price_at_seen=50.0, dedupe_key=f"t:{sym}:{klass}:{datetime.utcnow().timestamp()}")
    s.add(sig); s.flush()
    return sig


def _eng(broker, dry_run, allow_short=False):
    cfg = RumorConfig(dry_run=dry_run, account="UR", paper_capital=10000.0, rails={"max_concurrent": 2, "sizing_mode": "equal", "hedge_multiday": True, "allow_short": allow_short})
    q = FakeQuotes(); q.set("ACME", 49.95, 50.05); q.set("SPY", 599.0, 601.0)
    return RumorEngine(cfg, q, broker=broker), q


def test_exec_mode_paper_shadow_live(fresh_db):
    e, _ = _eng(None, True); assert e.exec_mode() == "paper"
    e, _ = _eng(FakeBroker(connected=False), False); assert e.exec_mode() == "paper"
    e, _ = _eng(FakeBroker(), True); assert e.exec_mode() == "shadow"
    e, _ = _eng(FakeBroker(), False); assert e.exec_mode() == "live" and e.is_live()


def test_shadow_mode_journals_would_send_and_keeps_paper_fills(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda *a, **k: {"beta": 1.0, "sigma": 0.02})
    fb = FakeBroker()
    e, q = _eng(fb, True)
    with rdb.rum_session() as s:
        sig = _sig(s)
        from src.rumor.strategies import Strategy
        b = e._enter(s, sig, q.quote("ACME"), 2000.0, Strategy("gov_contract", "with", "open", 5, 0.05, 273))
        assert b is not None and b.dry is True and b.quantity == 39
    assert fb.calls == []                                                   # nothing sent in shadow
    with rdb.rum_session() as s:
        texts = [j.text for j in s.query(rdb.Journal).all()]
        assert any(t.startswith("would send BUY 39 ACME") and "on UR" in t for t in texts)
        assert any(t.startswith("would send SELL") and "SPY" in t for t in texts)   # the hedge leg is journaled too
        assert e.cash(s) == pytest.approx(10000 - 39 * 50.05 * (1 + 10 / 1e4) - 1.0 + 3 * 599 * (1 - 10 / 1e4) - e.fees(3, 599 * (1 - 10 / 1e4), True), abs=0.05)


def test_live_entry_books_the_real_fill_and_skips_the_etf_hedge(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda *a, **k: {"beta": 1.0, "sigma": 0.02})
    fb = FakeBroker(plan={"ACME": Fill("Partial", 30, 50.03, 1.25, [901])})
    e, q = _eng(fb, False)
    with rdb.rum_session() as s:
        sig = _sig(s)
        from src.rumor.strategies import Strategy
        b = e._enter(s, sig, q.quote("ACME"), 2000.0, Strategy("gov_contract", "with", "open", 5, 0.05, 273))
        assert b is not None and b.dry is False and b.quantity == 30 and b.entry_price == 50.03 and b.fees == 1.25 and b.ibkr_order_ids == "[901]"
        hedges = s.query(rdb.Bet).filter(rdb.Bet.strategy == "hedge").all()
        assert hedges == []                                                 # SPY shares blocked → no live hedge leg
        texts = [j.text for j in s.query(rdb.Journal).all()]
        assert any("NOT placed live" in t and "PRIIPs" in t for t in texts)
        assert any(t.startswith("entry gov_contract: partial fill 30/39") for t in texts)
        assert e.nlv(s) == 12000.0 and e.cash(s) == 7000.0               # live numbers come from the account
    assert fb.calls == [("ACME", "BUY", 39, 50.1)]


def test_live_unfilled_entry_makes_no_bet_and_unfilled_exit_keeps_it_open(fresh_db, monkeypatch):
    import src.rumor.trader as tr
    monkeypatch.setattr(tr, "vol_beta", lambda *a, **k: {"beta": 1.0, "sigma": 0.02})
    fb = FakeBroker(plan={"ACME": Fill("Unfilled", 0, 0.0, 0.0, [5], reason="no fill")})
    e, q = _eng(fb, False)
    e.cfg.rails.hedge_multiday = False
    with rdb.rum_session() as s:
        sig = _sig(s)
        assert e._enter(s, sig, q.quote("ACME"), 2000.0) is None
        assert s.query(rdb.Bet).count() == 0 and "entry not filled" in sig.note
        # an open live bet whose exit does not fill stays open, limit widens next pass
        b = rdb.Bet(signal_id=sig.id, symbol="ACME", side="LONG", klass="gov_contract", quantity=10, entry_time=datetime.utcnow(), entry_price=50.0,
                    target_price=51.0, high_water=50.0, status="open", strategy="with", dry=False, note="n")
        s.add(b); s.flush()
        e._exit(s, b, q.quote("ACME"), "stop")
        assert b.status == "open" and "exit stop unfilled x1" in b.note and e._exit_tries[b.id] == 1
        e._exit(s, b, q.quote("ACME"), "stop")
        assert e._exit_tries[b.id] == 2
    first, second = fb.calls[-2][3], fb.calls[-1][3]
    assert second < first                                                   # SELL limit widened downward on the retry
    # now it fills partially: 6 of 10 → the bet closes for 6, the 4 stay open as a new row
    fb.plan["ACME"] = Fill("Partial", 6, 49.9, 1.0, [6])
    with rdb.rum_session() as s:
        b = s.query(rdb.Bet).filter(rdb.Bet.status == "open").one()
        e._exit(s, b, q.quote("ACME"), "stop")
        s.flush()
        closed = s.query(rdb.Bet).filter(rdb.Bet.status == "closed").one()
        rest = s.query(rdb.Bet).filter(rdb.Bet.status == "open").one()
        assert closed.quantity == 6 and closed.exit_price == 49.9 and closed.pnl == pytest.approx((49.9 - 50.0) * 6 - 1.0, abs=0.01)
        assert rest.quantity == 4 and "remainder of bet" in rest.note and rest.dry is False


def test_reconcile_flags_a_mismatch_once(fresh_db):
    fb = FakeBroker(positions=[SimpleNamespace(symbol="ACME", quantity=10), SimpleNamespace(symbol="ZZZ", quantity=-3)])
    e, _ = _eng(fb, False)
    with rdb.rum_session() as s:
        s.add(rdb.Bet(symbol="ACME", side="LONG", klass="k", quantity=10, entry_time=datetime.utcnow(), entry_price=1.0, status="open", strategy="with", dry=False))
    r = e.reconcile()
    assert r["diffs"] == {"ZZZ": (0, -3)}
    e.reconcile()
    with rdb.rum_session() as s:
        texts = [j.text for j in s.query(rdb.Journal).all() if j.kind == "reconcile"]
        assert len(texts) == 1 and texts[0].startswith("MISMATCH ZZZ: ledger +0 vs account -3")
        assert rdb.get_state(s, "exec_mode") == "live" and float(rdb.get_state(s, "broker_nlv")) == 12000.0


def test_paper_mode_unchanged_without_a_broker(fresh_db):
    e, q = _eng(None, True)
    e.cfg.rails.hedge_multiday = False
    with rdb.rum_session() as s:
        sig = _sig(s)
        b = e._enter(s, sig, q.quote("ACME"), 2000.0)
        assert b is not None and b.dry is True and b.ibkr_order_ids == "[]" and b.quantity == 39
        assert e.exec_mode() == "paper"


def test_broker_module_isolation_and_main_wiring():
    banned = re.compile(r"^src\.(strategy|scheduler|broker\.(connection|orders|account|market_data)|core\.(database|models)|marswalk|portfolio|scottish)")
    tree = ast.parse(pathlib.Path("src/rumor/broker.py").read_text())
    for node in ast.walk(tree):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
        for n in names:
            assert not banned.match(n), n
    main = pathlib.Path("src/rumor/main.py").read_text()
    assert "RumorBroker(cfg)" in main and "broker=broker" in main and "exec_health" in main and "broker.disconnect()" in main
    assert "refusing to start live" in main                                 # live without an account id never starts
    assert pathlib.Path("scripts/rumor_probe.py").exists()


def test_paper_nlv_marks_a_short_leg_as_a_liability(fresh_db):
    """A short's proceeds are credited to cash at entry, so NLV = cash + longs − cost to cover. The old 2·entry − mark formula
    counted each short leg ~2× its notional too high (the 12-10 27k spike and the 12-14 SPY hedge legs at 13.7k)."""
    e, q = _eng(None, True, allow_short=True)
    with rdb.rum_session() as s:
        sig = _sig(s, "ACME", direction=-1)
        b = e._enter(s, sig, q.quote("ACME"), 5000.0)
        assert b is not None and b.side == "SHORT"
        cash = e.cash(s)
        assert cash > 10000.0                                               # proceeds credited
        # unchanged mark → NLV is the start capital less the entry fee, not start + notional
        assert abs(e.nlv(s, {"ACME": b.entry_price}) - (10000.0 - b.fees)) < 0.01
        # the price falls 1% → the short gains 1% of its notional
        assert abs(e.nlv(s, {"ACME": b.entry_price * 0.99}) - (10000.0 - b.fees + 0.01 * b.quantity * b.entry_price)) < 0.01
