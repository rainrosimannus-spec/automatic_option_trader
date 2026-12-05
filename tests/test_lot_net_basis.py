"""Rain 2026-12-05: the dashboard shows each assigned lot's CURRENT net purchase price —
assignment strike − put premium − realized covered-call premium — next to the cost basis,
with an open call's premium shown separately (it counts only once that call is closed)."""
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.models import Base, Position, PositionStatus, Trade, TradeType, OrderStatus
from src.strategy.wheel import lot_net_basis


def _session():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def _lot(db, sym="THC", strike=280.0, put_prem=1.54, qty=100, t0=None):
    t0 = t0 or datetime(2026, 11, 20, 14, 0)
    db.add(Trade(symbol=sym, trade_type=TradeType.ASSIGNMENT, order_status=OrderStatus.FILLED, expiry="", fill_price=0.0, commission=0,
                 strike=strike, quantity=qty // 100, premium=0.0, created_at=t0))
    sp = Position(symbol=sym, position_type="stock", status=PositionStatus.OPEN,
                  cost_basis=strike - put_prem, quantity=qty, is_wheel=True, opened_at=t0)
    db.add(sp); db.commit()
    return sp, t0


def test_fresh_lot_net_is_cost_basis():
    db = _session(); sp, _ = _lot(db)
    r = lot_net_basis(db, sp)
    assert r["assign_strike"] == 280.0 and r["put_premium"] == 1.54
    assert r["net"] == 278.46 and r["cc_realized"] == 0.0 and r["n_cc_open"] == 0
    assert r["net_incl_open"] == 278.46


def test_realized_calls_lower_the_net_and_open_call_shown_apart():
    db = _session(); sp, t0 = _lot(db)
    db.add(Position(symbol="THC", position_type="covered_call", status=PositionStatus.EXPIRED,
                    strike=285.0, entry_premium=2.0, quantity=1, realized_pnl=200.0,
                    opened_at=t0 + timedelta(days=1), closed_at=t0 + timedelta(days=5)))
    db.add(Position(symbol="THC", position_type="covered_call", status=PositionStatus.CLOSED,
                    strike=290.0, entry_premium=3.0, quantity=1, realized_pnl=150.0,  # bought back for 1.50
                    opened_at=t0 + timedelta(days=6), closed_at=t0 + timedelta(days=9)))
    db.add(Position(symbol="THC", position_type="covered_call", status=PositionStatus.OPEN,
                    strike=290.0, entry_premium=7.44, quantity=1, opened_at=t0 + timedelta(days=10)))
    # a call from BEFORE this lot (an earlier THC wheel) must not count
    db.add(Position(symbol="THC", position_type="covered_call", status=PositionStatus.EXPIRED,
                    strike=270.0, entry_premium=9.0, quantity=1, realized_pnl=900.0,
                    opened_at=t0 - timedelta(days=30), closed_at=t0 - timedelta(days=20)))
    db.commit()
    r = lot_net_basis(db, sp)
    assert r["cc_realized"] == 3.5            # (200 + 150) / 100 sh
    assert r["net"] == 274.96                 # 278.46 − 3.50
    assert r["n_cc_open"] == 1 and r["cc_open"] == 7.44
    assert r["net_incl_open"] == 267.52


def test_blended_two_lot_uses_share_weighted_strike():
    db = _session()
    t0 = datetime(2026, 11, 1, 14, 0)
    db.add(Trade(symbol="X", trade_type=TradeType.ASSIGNMENT, order_status=OrderStatus.FILLED, expiry="", fill_price=0.0, commission=0,
                 strike=100.0, quantity=1, premium=0.0, created_at=t0))
    db.add(Trade(symbol="X", trade_type=TradeType.ASSIGNMENT, order_status=OrderStatus.FILLED, expiry="", fill_price=0.0, commission=0,
                 strike=90.0, quantity=1, premium=0.0, created_at=t0 + timedelta(days=3)))
    sp = Position(symbol="X", position_type="stock", status=PositionStatus.OPEN,
                  cost_basis=94.0, quantity=200, is_wheel=True, opened_at=t0)
    db.add(sp); db.commit()
    r = lot_net_basis(db, sp)
    assert r["assign_strike"] == 95.0 and r["put_premium"] == 1.0 and r["net"] == 94.0


def test_dashboard_template_renders_net_line():
    html = open("src/web/templates/dashboard.html").read()
    assert "lot_basis.get(p.id)" in html and "lb.net_incl_open if lb.n_cc_open else lb.net" in html
