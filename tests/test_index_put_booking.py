"""2026-12-18: every XSP sleeve ledger row books ITS OWN leg from IBKR's fills — short: premium received −
intrinsic − commissions; wing: payoff − premium paid − commissions. Before, the short row held the spread's
NET credit while the wing row charged its debit again (one wing counted twice), quotes stood in for fills
and commissions were never booked: eight settled spreads, fills +$666, ledger +$574.
Prices below are the first live spread's (4× 705/683 put spread, 2026-11-30); no account identifiers."""
from contextlib import contextmanager
from datetime import datetime, date, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.config import IndexPutConfig
from src.core.models import Base, Position, Trade, PositionStatus, TradeType, OrderStatus
from src.strategy import index_puts as ip

OPENED = datetime(2026, 11, 30, 15, 10, 13)
EXPIRY = "20261201"
EXPIRY_PROCESSING = datetime(2026, 12, 2, 3, 15)      # IBKR's $0 expiry fills, the next morning UTC


def _db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def _fill(db, tt, strike, qty, px, comm, at, notes="IBKR sync"):
    db.add(Trade(symbol="XSP", trade_type=tt, strike=strike, expiry=EXPIRY, quantity=qty, premium=px,
                 fill_price=px, commission=comm, order_status=OrderStatus.FILLED, created_at=at, notes=notes))


def _first_live_spread(db, short_premium=0.21, wing_premium=0.07, with_fills=True):
    """Short 705P ×4 quoted 0.21 bid, wing 683P ×4 quoted 0.07 ask; fills 0.23 / 0.05 with commissions."""
    short = Position(symbol="XSP", status=PositionStatus.OPEN, position_type=ip.POSITION_TYPE, strike=705.0,
                     expiry=EXPIRY, quantity=4, entry_premium=short_premium, cost_basis=683.0, opened_at=OPENED)
    wing = Position(symbol="XSP", status=PositionStatus.OPEN, position_type=ip.WING_TYPE, strike=683.0,
                    expiry=EXPIRY, quantity=4, entry_premium=wing_premium, opened_at=OPENED)
    db.add_all([short, wing])
    if with_fills:
        t = OPENED + timedelta(seconds=5)
        _fill(db, TradeType.BUY_PUT, 683.0, 4, 0.05, 0.96112, t)
        _fill(db, TradeType.SELL_PUT, 705.0, 1, 0.23, 0.74028, t)
        _fill(db, TradeType.SELL_PUT, 705.0, 2, 0.23, 0.43056, t)
        _fill(db, TradeType.SELL_PUT, 705.0, 1, 0.23, 0.39028, t)
        _fill(db, TradeType.BUY_PUT, 705.0, 4, 0.0, 0.0, EXPIRY_PROCESSING)      # IBKR's worthless-expiry fills
        _fill(db, TradeType.SELL_PUT, 683.0, 4, 0.0, 0.0, EXPIRY_PROCESSING)
    db.commit()
    return short, wing


SHORT_CASH = 0.23 * 100 * 4                  # 92.00 received
SHORT_COMM = 0.74028 + 0.43056 + 0.39028     # 1.56
WING_CASH = 0.05 * 100 * 4                   # 20.00 paid
WING_COMM = 0.96112


def test_settle_spread_books_each_leg_from_its_fills():
    db = _db()
    short, wing = _first_live_spread(db)
    logged = []
    intrinsic, wing_pay, realized = ip.settle_spread(db, short, 683.0, 740.42, lambda ev, **kw: logged.append((ev, kw)))
    db.commit()
    assert (intrinsic, wing_pay) == (0.0, 0.0)
    assert short.realized_pnl == pytest.approx(SHORT_CASH - SHORT_COMM, abs=0.01)          # 90.44, its own leg
    assert wing.realized_pnl == pytest.approx(-WING_CASH - WING_COMM, abs=0.01)            # −20.96, its own leg
    assert realized == pytest.approx(SHORT_CASH - WING_CASH - SHORT_COMM - WING_COMM, abs=0.01)   # +69.48 = the fills
    assert short.status == PositionStatus.EXPIRED and wing.status == PositionStatus.EXPIRED
    assert short.closed_at is not None and wing.closed_at is not None
    rows = db.query(Trade).filter(Trade.notes.like("index_put settlement%")).all()
    assert {(r.trade_type, r.strike) for r in rows} == {(TradeType.BUY_PUT, 705.0), (TradeType.SELL_PUT, 683.0)}
    ev, kw = logged[0]
    assert ev == "index_put_settled" and kw["from_fills"] is True and kw["commissions"] == pytest.approx(SHORT_COMM, abs=0.01)
    # the settlement rows themselves never feed a later read of the leg
    again = ip.leg_fills(db, "XSP", 705.0, EXPIRY, *ip._fill_window(db, short))
    assert again["credit"] == pytest.approx(SHORT_CASH) and again["debit"] == 0.0


def test_settle_spread_in_the_money_charges_intrinsic_once_and_pays_the_wing():
    db = _db()
    short, wing = _first_live_spread(db)
    intrinsic, wing_pay, realized = ip.settle_spread(db, short, 683.0, 700.0)
    assert intrinsic == 2000.0 and wing_pay == 0.0
    assert short.realized_pnl == pytest.approx(SHORT_CASH - 2000.0 - SHORT_COMM, abs=0.01)
    assert short.status == PositionStatus.CLOSED
    assert realized == pytest.approx(92 - 20 - 2000 - SHORT_COMM - WING_COMM, abs=0.01)
    # through the wing: loss capped at width − net credit (− commissions)
    db2 = _db()
    s2, w2 = _first_live_spread(db2)
    intrinsic, wing_pay, realized = ip.settle_spread(db2, s2, 683.0, 680.0)
    assert intrinsic == 10000.0 and wing_pay == 1200.0
    assert w2.realized_pnl == pytest.approx(1200.0 - WING_CASH - WING_COMM, abs=0.01) and w2.status == PositionStatus.CLOSED
    assert realized == pytest.approx(-((705 - 683) * 400 - (92 - 20)) - SHORT_COMM - WING_COMM, abs=0.01)


def test_settle_spread_without_fill_rows_uses_each_leg_quote_and_matches_the_old_net_formula():
    db = _db()
    short, wing = _first_live_spread(db, with_fills=False)            # dry-run style ledger: quotes only
    _, _, realized = ip.settle_spread(db, short, 683.0, 740.42)
    assert short.realized_pnl == pytest.approx(0.21 * 400) and wing.realized_pnl == pytest.approx(-0.07 * 400)
    assert realized == pytest.approx(ip.spread_settlement_pnl(0.21 - 0.07, 705.0, 683.0, 740.42, 4)[2])   # 56 once, not 28


def test_orphan_wing_sweep_books_the_fill_and_its_commission():
    """The 2026-12-11 wing whose short never filled: paid 0.13 + $0.72 commission → −13.72, not −13."""
    db = _db()
    opened = datetime(2026, 12, 11, 15, 10, 19)
    db.add(Position(symbol="XSP", status=PositionStatus.OPEN, position_type=ip.WING_TYPE, strike=661.0,
                    expiry="20261214", quantity=1, entry_premium=0.13, opened_at=opened))
    db.add(Trade(symbol="XSP", trade_type=TradeType.BUY_PUT, strike=661.0, expiry="20261214", quantity=1, premium=0.13,
                 fill_price=0.13, commission=0.71528, order_status=OrderStatus.FILLED, created_at=opened + timedelta(seconds=3)))
    db.add(Trade(symbol="XSP", trade_type=TradeType.SELL_PUT, strike=661.0, expiry="20261214", quantity=1, premium=0.0,
                 fill_price=0.0, commission=0.0, order_status=OrderStatus.FILLED, created_at=datetime(2026, 12, 15, 3, 17)))
    db.commit()
    assert ip.settle_orphan_wings(db, "20261215", lambda exp: 706.0) == ["settle wing 661.0"]
    wp = db.query(Position).one()
    assert wp.realized_pnl == pytest.approx(-13.0 - 0.71528, abs=0.01) and wp.status == PositionStatus.EXPIRED


def test_fill_window_splits_two_rows_on_one_contract_and_ignores_expiry_processing():
    db = _db()
    a = Position(symbol="XSP", status=PositionStatus.OPEN, position_type=ip.POSITION_TYPE, strike=705.0, expiry=EXPIRY,
                 quantity=1, entry_premium=0.30, cost_basis=683.0, opened_at=datetime(2026, 11, 30, 15, 10))
    b = Position(symbol="XSP", status=PositionStatus.OPEN, position_type=ip.POSITION_TYPE, strike=705.0, expiry=EXPIRY,
                 quantity=2, entry_premium=0.50, cost_basis=683.0, opened_at=datetime(2026, 11, 30, 19, 10))
    db.add_all([a, b])
    _fill(db, TradeType.SELL_PUT, 705.0, 1, 0.30, 0.7, datetime(2026, 11, 30, 15, 10, 4))
    _fill(db, TradeType.SELL_PUT, 705.0, 2, 0.50, 1.1, datetime(2026, 11, 30, 19, 10, 2))
    # a hypothetical IBKR cash-settlement fill the morning after expiry must not be read as an entry
    _fill(db, TradeType.BUY_PUT, 705.0, 3, 5.00, 0.0, EXPIRY_PROCESSING)
    db.commit()
    fa = ip.leg_fills(db, "XSP", 705.0, EXPIRY, *ip._fill_window(db, a))
    fb = ip.leg_fills(db, "XSP", 705.0, EXPIRY, *ip._fill_window(db, b))
    assert (fa["credit"], fa["commission"], fa["n"]) == (30.0, 0.7, 1)
    assert (fb["credit"], fb["commission"], fb["n"]) == (100.0, 1.1, 1)
    assert fa["debit"] == fb["debit"] == 0.0
    ip.settle_spread(db, a, None, 700.0)
    assert a.realized_pnl == pytest.approx(30.0 - 500.0 - 0.7)       # intrinsic charged once, by the settlement


def test_net_credit_of_is_the_short_less_its_wing():
    db = _db()
    short, wing = _first_live_spread(db, with_fills=False)
    s = ip.IndexPutSeller.__new__(ip.IndexPutSeller)
    s.cfg = IndexPutConfig(enabled=True)
    assert s._net_credit_of(db, short) == pytest.approx(0.21 - 0.07)
    naked = Position(symbol="XSP", status=PositionStatus.OPEN, position_type=ip.POSITION_TYPE, strike=700.0,
                     expiry=EXPIRY, quantity=1, entry_premium=0.40, cost_basis=None, opened_at=OPENED)
    assert s._net_credit_of(db, naked) == pytest.approx(0.40)


def test_live_scan_books_the_short_gross_and_the_wing_at_its_fill(monkeypatch):
    """Scan path end to end with a fake broker: the short row carries its own premium (the bid it was
    offered at), the wing row what the wing actually filled at — not the quoted ask, not the net credit."""
    import src.broker.market_data as md
    import src.broker.orders as orders
    import src.broker.connection as conn
    import src.strategy.fx_treasury as fxt
    import src.portfolio.fmp as fmp
    db = _db()

    @contextmanager
    def fake_db():
        yield db

    class _OS:
        def __init__(self, avg): self.avgFillPrice = avg; self.status = "Filled"; self.filled = 4.0
    class _Order:
        orderId = 7
    class _Trade:
        def __init__(self, avg): self.orderStatus = _OS(avg); self.order = _Order()

    today = date.today()
    exps = [(today + timedelta(days=i)).strftime("%Y%m%d") for i in range(0, 10)]
    s = ip.IndexPutSeller.__new__(ip.IndexPutSeller)
    s.cfg = IndexPutConfig(enabled=True, dry_run=False, min_credit_ratio=0.0, min_credit_ratio_afternoon=0.0,
                           min_net_credit=0.05, max_open=1)
    s.risk = None
    monkeypatch.setattr(s, "_gates", lambda: (True, ""))
    monkeypatch.setattr(s, "_log_chain", lambda *a, **k: None)
    monkeypatch.setattr(s, "_nlv", lambda: 200_000.0)
    monkeypatch.setattr(s, "_spy_change_5d", lambda: 0.0)
    monkeypatch.setattr(s, "dte_for", lambda now_et=None: 1)
    monkeypatch.setattr(ip, "get_db", fake_db)
    monkeypatch.setattr(ip, "daily_sigma", lambda closes, n: 0.01)
    monkeypatch.setattr(md, "get_index_spot", lambda *a, **k: 700.0)
    monkeypatch.setattr(md, "get_index_option_params", lambda *a, **k: (exps, [float(k) for k in range(600, 701)], 1))
    monkeypatch.setattr(fmp, "get_price_history", lambda *a, **k: [100.0] * 60)
    short_strike = ip.index_put_strike(700.0, 0.01, dte=1, sigma_k=2.0, otm_floor=0.01)      # 686
    wing_strike = ip.wing_strike(short_strike, 0.03)

    def quote(sym, expiry, strike, right, *a, **k):
        return (0.21, 0.23, 11) if strike == short_strike else (0.05, 0.07, 12)
    monkeypatch.setattr(md, "get_index_option_quote", quote)
    monkeypatch.setattr(orders, "buy_index_put_open", lambda *a, **k: _Trade(0.05))      # wing filled under the ask
    monkeypatch.setattr(orders, "sell_index_put", lambda *a, **k: _Trade(0.0))
    monkeypatch.setattr(fxt, "_wait_fill", lambda ib, trade, secs: ("Filled", 4.0))
    monkeypatch.setattr(conn, "get_ib", lambda: None)

    decision = s.scan()
    assert decision and decision["net_credit"] == pytest.approx(0.21 - 0.07) and decision["qty"] > 0
    short = db.query(Position).filter(Position.position_type == ip.POSITION_TYPE).one()
    wing = db.query(Position).filter(Position.position_type == ip.WING_TYPE).one()
    assert short.strike == short_strike and short.cost_basis == wing_strike
    assert short.entry_premium == pytest.approx(0.21)                                   # its own leg, gross
    assert short.total_premium_collected == pytest.approx(0.21 * 100 * short.quantity)
    assert wing.entry_premium == pytest.approx(0.05)                                    # the fill, not the 0.07 ask
    wt = db.query(Trade).filter(Trade.trade_type == TradeType.BUY_PUT).one()
    assert wt.premium == pytest.approx(0.05) and wt.fill_price == pytest.approx(0.05)
    assert s._net_credit_of(db, short) == pytest.approx(0.16)                           # sizing/stop see the spread credit
