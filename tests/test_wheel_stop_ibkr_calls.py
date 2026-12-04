"""2026-12-04 MSFT: the stop sold the lot 5 min after a fresh 487.5C was written; the DB covered_call
row only appears at the 15-min sync, so the stop saw no call and left it naked. The stop now reads
IBKR's short calls (fail closed) and the CC writer skips a lot already at its stop line."""
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.models import Base, Position, PositionStatus
from src.core.suggestions import TradeSuggestion
from src.strategy.wheel_rules import cc_write_blocked_by_stop
from src.strategy import wheel as W


def _session():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    TradeSuggestion.__table__.create(eng, checkfirst=True)
    return sessionmaker(bind=eng)()


def _cc(db, strike, expiry):
    p = Position(symbol="MSFT", status=PositionStatus.OPEN, position_type="covered_call", strike=strike,
                 expiry=expiry, entry_premium=1.0, quantity=1, total_premium_collected=100.0, is_wheel=True,
                 opened_at=datetime.utcnow())
    db.add(p); db.flush()
    return p


def test_reconcile_fails_closed_when_ibkr_unreadable():
    db = _session()
    assert W.reconcile_short_calls(db, "MSFT", [], None) is None


def test_reconcile_books_the_unsynced_ibkr_call():
    db = _session()
    ibkr = [{"expiry": "20261211", "strike": 487.5, "qty": 1, "avg_cost": 104.98}]
    out = W.reconcile_short_calls(db, "MSFT", [], ibkr)
    assert len(out) == 1 and out[0].strike == 487.5 and out[0].expiry == "20261211"
    rows = db.query(Position).filter(Position.position_type == "covered_call").all()
    assert len(rows) == 1 and rows[0].status == PositionStatus.OPEN and abs(rows[0].entry_premium - 1.0498) < 1e-6


def test_reconcile_does_not_duplicate_a_synced_call():
    db = _session()
    existing = _cc(db, 487.5, "20261211")
    ibkr = [{"expiry": "20261211", "strike": 487.5, "qty": 1, "avg_cost": 97.0}]
    out = W.reconcile_short_calls(db, "MSFT", [existing], ibkr)
    assert out == [existing]
    assert db.query(Position).count() == 1


def test_ibkr_short_calls_parses_only_short_calls_on_the_name(monkeypatch):
    def _item(sym, right, pos, strike, exp):
        return SimpleNamespace(contract=SimpleNamespace(symbol=sym, right=right, strike=strike,
                                                        lastTradeDateOrContractMonth=exp),
                               position=pos, averageCost=104.98)
    items = [_item("MSFT", "C", -1, 487.5, "20261211"), _item("MSFT", "P", -1, 440.0, "20261207"),
             _item("MSFT", "C", 1, 500.0, "20261211"), _item("THC", "C", -1, 290.0, "20270115")]
    import src.broker.account as acct
    monkeypatch.setattr(acct, "get_option_positions", lambda: items)
    assert W._ibkr_short_calls("MSFT") == [{"expiry": "20261211", "strike": 487.5, "qty": 1, "avg_cost": 104.98}]

    def _boom():
        raise RuntimeError("gateway down")
    monkeypatch.setattr(acct, "get_option_positions", _boom)
    assert W._ibkr_short_calls("MSFT") is None


def test_cc_writer_blocked_while_the_stop_already_holds():
    # the 10:00 ET MSFT write: mid 455.78 vs assignment 507.5, bear stop 10% → blocked
    assert cc_write_blocked_by_stop(455.78, 507.5, 0.10) is True
    assert cc_write_blocked_by_stop(470.0, 507.5, 0.10) is False      # above the line → write
    assert cc_write_blocked_by_stop(455.78, 507.5, 0.20) is False     # 20% line not reached
    assert cc_write_blocked_by_stop(455.78, 507.5, 0.10, enabled=False) is False
    assert cc_write_blocked_by_stop(None, 507.5, 0.10) is False       # no quote → fail open


def test_stop_check_source_reads_ibkr_before_selling():
    import inspect
    src = inspect.getsource(W.WheelManager.check_stop_loss)
    assert "reconcile_short_calls(db, symbol, open_calls, _ibkr_short_calls(symbol))" in src
    assert "wheel_stop_skip_calls_unverified" in src
    wsrc = inspect.getsource(W.WheelManager.write_covered_calls)
    assert "_stop_pending(db, symbol, lots_needed, risk_cfg)" in wsrc
