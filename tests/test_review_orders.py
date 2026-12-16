"""Review cards (sell / reduce / covered call from the monthly review) send a real order on the
PORTFOLIO account — but only after a manual approval, and only for what IBKR shows is free to sell.

Three things are pinned here:
  * manual only — no auto-approve switch, bare status change or non-dashboard note sells anything;
  * the broker's position sizes the order — shares under short calls or already in sell orders are
    never sold twice, and an unreadable position sends nothing;
  * the loss-call rule — strike at the break-even or 5% above the price, whichever is higher, and
    the strike actually sent is never below the broker's average cost.
"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import src.core.database as db_mod
import src.portfolio.models  # noqa: F401 (registers the holdings table)
from src.core.models import Base, SystemState
from src.core.suggestions import (REVIEW_MANUAL_APPROVAL_NOTE, TradeSuggestion, approve_suggestion,
                                  create_suggestion)
from src.portfolio import review_orders as ro

MANUAL = REVIEW_MANUAL_APPROVAL_NOTE


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path/'t.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    src.portfolio.models.Base.metadata.create_all(eng)
    monkeypatch.setattr(db_mod, "_engine", eng)
    monkeypatch.setattr(db_mod, "_SessionLocal", sessionmaker(bind=eng))
    return eng


def _stk(symbol="ACME", qty=0, avg=100.0):
    return SimpleNamespace(account="", position=qty, avgCost=avg,
                           contract=SimpleNamespace(secType="STK", symbol=symbol, currency="USD", conId=111))


def _short_call(symbol="ACME", contracts=1):
    return SimpleNamespace(account="", position=-contracts, avgCost=0.0,
                           contract=SimpleNamespace(secType="OPT", symbol=symbol, right="C",
                                                    multiplier="100", currency="USD", conId=333))


def _working(sec="STK", action="SELL", qty=100, symbol="ACME", right=""):
    return SimpleNamespace(
        contract=SimpleNamespace(secType=sec, symbol=symbol, right=right, multiplier="100",
                                 currency="USD", conId=111),
        order=SimpleNamespace(action=action, totalQuantity=qty),
        orderStatus=SimpleNamespace(status="Submitted", remaining=qty))


class FakeIB:
    def __init__(self, positions, open_trades=(), close=100.0, bid=1.00, ask=1.20,
                 strikes=(90, 95, 100, 105, 110, 115, 120), order_status="Submitted",
                 chains=None, listed_strikes=None):
        self._positions, self._open = list(positions), list(open_trades)
        self.close, self.bid, self.ask, self.strikes = close, bid, ask, strikes
        self.order_status = order_status
        self.chains = chains                  # None -> one SMART chain, 100 shares a contract
        self.listed_strikes = listed_strikes  # strikes the broker really lists (default: the chain's)
        self.placed = []

    def positions(self):
        return list(self._positions)

    def openTrades(self):
        return list(self._open)

    def qualifyContracts(self, c):
        if getattr(c, "secType", "") == "OPT" and c.conId and not c.strike:
            # by conId alone, like the broker: fill in the real fields (strike in MAJOR units)
            for ch in self.reqSecDefOptParams():
                for k in (self.listed_strikes or self.strikes):
                    if 5000 + int(k * 10) == c.conId:
                        c.strike = k; c.symbol = "X"; c.right = "C"          # as reported (London: pence)
                        c.multiplier = ch.multiplier; c.tradingClass = ch.tradingClass
                        c.lastTradeDateOrContractMonth = ch.expirations[-1]
                        return [c]
            return []
        c.conId = c.conId or (222 if getattr(c, "secType", "") == "OPT" else 111)
        return [c]

    def reqContractDetails(self, c):
        if getattr(c, "secType", "") == "OPT":
            # the broker's concrete contracts for this expiry/right, like reqContractDetails returns
            exch, tc = c.exchange, c.tradingClass
            return [SimpleNamespace(contract=SimpleNamespace(
                        strike=float(k), conId=5000 + int(k * 10), multiplier=self._mult(exch),
                        tradingClass=tc or "X", lastTradeDateOrContractMonth=c.lastTradeDateOrContractMonth))
                    for k in (self.listed_strikes or self.strikes)]
        return [SimpleNamespace(validExchanges="SMART", minTick=0.01, marketRuleIds="")]

    def _mult(self, exch):
        for ch in self.reqSecDefOptParams():
            if ch.exchange == exch:
                return ch.multiplier
        return "100"

    def reqHistoricalData(self, *a, **k):
        return [SimpleNamespace(close=self.close)]

    def reqSecDefOptParams(self, *a):
        exp = (date.today() + timedelta(days=40)).strftime("%Y%m%d")
        soon = (date.today() + timedelta(days=5)).strftime("%Y%m%d")
        if self.chains is not None:
            return [SimpleNamespace(exchange=ex, tradingClass=tc, multiplier=str(m), expirations=[soon, exp],
                                    strikes=list(self.strikes)) for ex, tc, m in self.chains]
        return [SimpleNamespace(exchange="SMART", tradingClass="X", multiplier="100",
                                expirations=[soon, exp], strikes=list(self.strikes))]

    def reqMktData(self, *a):
        return SimpleNamespace(bid=self.bid, ask=self.ask)

    def cancelMktData(self, *a):
        pass

    def sleep(self, *a):
        pass

    def placeOrder(self, contract, order):
        self.placed.append((contract, order))
        return SimpleNamespace(contract=contract, order=order, log=[],
                               orderStatus=SimpleNamespace(status=self.order_status, filled=0, permId=9))


@pytest.fixture
def wired(temp_db, monkeypatch):
    """Portfolio connection replaced by a fake; markets open; account writable."""
    import src.portfolio.buyer as buyer
    import src.portfolio.connection as conn
    from src.core.config import get_settings
    holder = {}
    monkeypatch.setattr(conn, "get_portfolio_ib", lambda: holder["ib"])
    monkeypatch.setattr(conn, "is_portfolio_connected", lambda: True)
    monkeypatch.setattr(conn, "_ensure_event_loop", lambda: None)
    monkeypatch.setattr(conn, "refresh_portfolio_pending_orders_cache", lambda: None)
    monkeypatch.setattr(buyer, "_market_open", lambda ccy: True)
    monkeypatch.setattr(ro, "_us_options_open", lambda now=None: True)
    monkeypatch.setattr(ro, "premium_ok", lambda bid, lot, ccy: bool(bid and bid == bid and bid >= 0.20))
    monkeypatch.setattr(get_settings().portfolio, "readonly", False)
    monkeypatch.setattr(get_settings().portfolio, "ibkr_account", "")
    buyer._MIN_TICK_CACHE.clear()
    return holder


def _card(action="sell_stock_review", qty=500, status="approved", note=MANUAL, symbol="ACME", **kw):
    with db_mod.get_db() as db:
        s = TradeSuggestion(symbol=symbol, action=action, status=status, source="rescreen",
                            quantity=qty, review_note=note, reviewed_at=datetime.utcnow(), **kw)
        db.add(s)
        db.flush()
        return s.id


def _get(sid):
    with db_mod.get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == sid).first()
        return SimpleNamespace(status=s.status, note=s.review_note or "", quantity=s.quantity,
                               strike=s.strike, limit_price=s.limit_price)


# ── The rules themselves ───────────────────────────────────────────────────────────────────

def test_loss_call_strike_is_break_even_or_five_percent_whichever_is_higher():
    assert ro.loss_call_strike(avg_cost=100, price=90) == 100          # break-even wins
    assert ro.loss_call_strike(avg_cost=100, price=99) == pytest.approx(103.95)   # 5% wins


def test_loss_call_gets_no_card_when_the_break_even_is_out_of_reach():
    assert ro.loss_call_worth_a_card(avg_cost=100, price=85)
    assert not ro.loss_call_worth_a_card(avg_cost=100, price=70)       # 43% away: no bid there


def test_strike_is_never_picked_below_the_floor():
    assert ro.pick_strike([90, 95, 100, 105], 97.5) == 100
    assert ro.pick_strike([90, 95], 97.5) is None


def test_expiry_keeps_clear_of_the_next_two_weeks():
    today = date(2026, 10, 6)
    assert ro.pick_expiry(["20261009", "20261120", "20261218"], "20261120", today) == "20261120"
    assert ro.pick_expiry(["20261009"], "20261009", today) is None


def test_free_shares_exclude_short_calls_and_working_sells():
    book = ro.Book(long_shares=500, short_call_shares=200, working_stock_sells=100)
    assert book.free_shares == 200
    assert ro.sale_size(500, book) == 200
    assert ro.call_size(5, book) == 2
    assert ro.sale_size(500, ro.Book(long_shares=454), lot=100) == 400


# ── Manual only ────────────────────────────────────────────────────────────────────────────

def test_review_card_is_never_auto_approved_and_lives_thirty_days(temp_db):
    with db_mod.get_db() as db:
        db.add(SystemState(key="auto_approve_rescreen", value="true"))
    create_suggestion(symbol="ACME", action="sell_stock_review", quantity=10, limit_price=99.0,
                      source="rescreen", tier="growth", rationale="x", rank=1, expires_hours=720)
    with db_mod.get_db() as db:
        row = db.query(TradeSuggestion).filter(TradeSuggestion.symbol == "ACME").one()
        assert row.status == "pending"
        assert row.expires_at > datetime.utcnow() + timedelta(days=29)


def test_only_the_dashboard_note_approves_a_review_card(temp_db):
    sid = _card(status="pending", note=None)
    assert approve_suggestion(sid, note="auto-approved") is False
    assert approve_suggestion(sid, note="") is False
    assert _get(sid).status == "pending"
    assert approve_suggestion(sid, note=MANUAL) is True
    assert _get(sid).status == "approved"


def test_approved_without_the_manual_marker_sells_nothing(wired):
    wired["ib"] = FakeIB([_stk(qty=500)])
    for note in ("auto-approved", "auto-approved (portfolio auto-execute)", "", None):
        sid = _card(note=note)
        assert ro.execute_review_stock_sale(sid) == "skip"
        assert ro.execute_review_covered_call(_card(action="sell_covered_call_review", qty=1, note=note)) == "skip"
    assert ro.approved_review_cards() == []
    assert wired["ib"].placed == []


def test_pending_card_sells_nothing(wired):
    wired["ib"] = FakeIB([_stk(qty=500)])
    assert ro.execute_review_stock_sale(_card(status="pending", note=MANUAL)) == "skip"
    assert wired["ib"].placed == []


# ── Stock sale ─────────────────────────────────────────────────────────────────────────────

def test_sale_is_clamped_to_what_the_broker_shows_free(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=300), _short_call(contracts=1)], close=100.0)
    sid = _card(qty=500)                       # card is a month old and says 500
    assert ro.execute_review_stock_sale(sid) == "submitted"
    (contract, order), = ib.placed
    assert (order.action, order.totalQuantity, order.tif) == ("SELL", 200, "DAY")
    assert order.lmtPrice == pytest.approx(99.80)          # last trade less 0.2%
    card = _get(sid)
    assert card.quantity == 200 and "position before 300" in card.note


def test_working_sell_order_is_not_sold_again(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=300)], open_trades=[_working(qty=300)])
    sid = _card(qty=300)
    assert ro.execute_review_stock_sale(sid) == "rejected"
    assert ib.placed == [] and "already in sell orders" in _get(sid).note


def test_no_position_at_the_broker_sends_nothing(wired):
    ib = wired["ib"] = FakeIB([_stk(symbol="OTHER", qty=50)])
    sid = _card()
    assert ro.execute_review_stock_sale(sid) == "rejected"
    assert ib.placed == []


def test_unreadable_positions_send_nothing_and_stay_manual(wired):
    ib = wired["ib"] = FakeIB([])              # positions not loaded
    sid = _card()
    assert ro.execute_review_stock_sale(sid) == "approved"
    assert ib.placed == []
    assert _get(sid).note.startswith(MANUAL)   # still a hand approval on the retry


def test_market_shut_waits_without_sending(wired, monkeypatch):
    import src.portfolio.buyer as buyer
    monkeypatch.setattr(buyer, "_market_open", lambda ccy: False)
    ib = wired["ib"] = FakeIB([_stk(qty=300)])
    sid = _card()
    assert ro.execute_review_stock_sale(sid) == "approved"
    assert ib.placed == [] and "market opens" in _get(sid).note


def test_order_the_broker_refuses_returns_the_card_for_a_new_approval(wired):
    wired["ib"] = FakeIB([_stk(qty=300)], order_status="Inactive")
    sid = _card(qty=300)
    assert ro.execute_review_stock_sale(sid) == "pending"
    assert ro.approved_review_cards() == []          # never retried on its own


# ── Covered call ───────────────────────────────────────────────────────────────────────────

def test_call_strike_is_never_below_the_brokers_average_cost(wired):
    # Card said 100 a month ago; the broker's average cost is 108; price 95.
    ib = wired["ib"] = FakeIB([_stk(qty=250, avg=108.0)], close=95.0, bid=1.00, ask=1.20)
    sid = _card(action="sell_covered_call_review", qty=3, strike=100.0,
                expiry=(date.today() + timedelta(days=40)).strftime("%Y%m%d"), right="C")
    assert ro.execute_review_covered_call(sid) == "submitted"
    (opt, order), = ib.placed
    assert opt.strike == 110 and opt.right == "C"           # first listed strike at/above 108
    assert (order.action, order.totalQuantity) == ("SELL", 2)   # 250 shares cover two, not three
    assert order.lmtPrice == 1.00                           # at the bid, like the option side
    assert _get(sid).strike == 110


def test_call_keeps_five_percent_above_todays_price(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=100, avg=50.0)], close=100.0)
    sid = _card(action="sell_covered_call_review", qty=1, strike=90.0, right="C")
    assert ro.execute_review_covered_call(sid) == "submitted"
    assert ib.placed[0][0].strike == 105


def test_shares_already_under_a_call_get_no_second_call(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=100), _short_call(contracts=1)])
    sid = _card(action="sell_covered_call_review", qty=1, strike=110.0, right="C")
    assert ro.execute_review_covered_call(sid) == "rejected"
    assert ib.placed == []


def test_sale_and_call_approved_together_cannot_both_take_the_shares(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=100)], open_trades=[_working(qty=100)])   # the sale is working
    sid = _card(action="sell_covered_call_review", qty=1, strike=110.0, right="C")
    assert ro.execute_review_covered_call(sid) == "rejected"
    assert ib.placed == []


def test_call_without_a_bid_is_not_sent(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=100)], bid=0.15, ask=0.30)      # under the $0.20 floor
    sid = _card(action="sell_covered_call_review", qty=1, strike=110.0, right="C")
    assert ro.execute_review_covered_call(sid) == "approved"
    assert ib.placed == [] and "no worthwhile bid" in _get(sid).note


def test_listing_without_an_option_market_gets_no_call(wired):
    from src.portfolio.models import PortfolioHolding
    with db_mod.get_db() as db:
        db.add(PortfolioHolding(symbol="035420", exchange="KRX", currency="KRW", shares=500))
    ib = wired["ib"] = FakeIB([_stk(symbol="035420", qty=500)])
    sid = _card(action="sell_covered_call_review", qty=5, strike=110.0, right="C", symbol="035420")
    assert ro.execute_review_covered_call(sid) == "rejected"
    assert ib.placed == []


def test_hong_kong_call_uses_the_brokers_500_share_contract(wired):
    from src.portfolio.models import PortfolioHolding
    with db_mod.get_db() as db:
        db.add(PortfolioHolding(symbol="3690", exchange="SEHK", currency="HKD", shares=1200))
    ib = wired["ib"] = FakeIB([_stk(symbol="3690", qty=1200, avg=74.9)], close=70.85,
                              chains=[("SEHK", "MET", 500)], strikes=(70, 72.5, 75, 77, 80, 85))
    sid = _card(action="sell_covered_call_review", qty=12, strike=77.0, right="C", symbol="3690")
    assert ro.execute_review_covered_call(sid) == "submitted"
    (opt, order), = ib.placed
    assert order.totalQuantity == 2                       # 1200 shares cover two 500-share contracts, not 12
    assert opt.exchange == "SEHK" and opt.tradingClass == "MET" and opt.multiplier == "500"
    assert opt.strike == 77.0 and opt.conId > 0           # the broker's own contract, not a guess
    assert "500 sh/contract" in _get(sid).note


def test_chain_choice_skips_a_class_the_position_cannot_cover():
    azn = [SimpleNamespace(exchange="ICEEU", tradingClass="AZA", multiplier="1000", expirations=list(range(60))),
           SimpleNamespace(exchange="ICEEU", tradingClass="8ZA", multiplier="100", expirations=list(range(6)))]
    assert ro.pick_chain(azn, 815, "GBP").tradingClass == "8ZA"        # 1,000-share class useless for 815
    asml = [SimpleNamespace(exchange="EUREX", tradingClass="ASM", multiplier="100", expirations=list(range(17))),
            SimpleNamespace(exchange="FTA", tradingClass="AS9C", multiplier="100", expirations=list(range(7))),
            SimpleNamespace(exchange="EUREX", tradingClass="ASM2", multiplier="10", expirations=list(range(17)))]
    assert ro.pick_chain(asml, 100, "EUR").tradingClass == "ASM"        # deepest full-size class
    us = [SimpleNamespace(exchange="CBOE", multiplier="100", expirations=[]),
          SimpleNamespace(exchange="SMART", multiplier="100", expirations=[])]
    assert ro.pick_chain(us, 100, "USD").exchange == "SMART"
    assert ro.pick_chain(azn, 50, "GBP") is None


def test_premium_floor_is_judged_in_base_currency(monkeypatch):
    import src.portfolio.fx as fx
    monkeypatch.setattr(fx, "load_fx_rates", lambda: {"EUR": 1.0, "USD": 0.89, "GBP": 1.18, "HKD": 0.114})
    # Floor EUR 90 a contract (~USD 100, Rain 2026-12-16)
    assert ro.premium_ok(1.10, 100, "USD")                 # $110 a contract ~ EUR 98
    assert not ro.premium_ok(0.90, 100, "USD")             # $90 ~ EUR 80
    assert ro.premium_ok(2.00, 500, "HKD")                 # HK$1000 ~ EUR 109
    assert not ro.premium_ok(1.00, 500, "HKD")
    assert ro.premium_ok(80.0, 100, "GBP")                 # 80 PENCE x 100 = GBP 80 ~ EUR 94
    assert not ro.premium_ok(0.0, 100, "USD") and not ro.premium_ok(float("nan"), 100, "USD")


# ── After the order ────────────────────────────────────────────────────────────────────────

def _sent(note, qty=300, action="sell_stock_review"):
    with db_mod.get_db() as db:
        s = TradeSuggestion(symbol="ACME", action=action, status="submitted", source="rescreen",
                            quantity=qty, review_note=note,
                            reviewed_at=datetime.utcnow() - timedelta(minutes=10))
        db.add(s)
        db.flush()
        return s.id


def test_unfilled_order_returns_to_pending_and_is_not_resent(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=300)])
    sid = _sent("Sent to IBKR: SELL 300 @ 99.8, good for today (order 7; position before 300)")
    ro.reconcile_review_orders()
    assert _get(sid).status == "pending"
    assert ro.approved_review_cards() == [] and ib.placed == []


def test_filled_order_is_marked_executed(wired):
    wired["ib"] = FakeIB([_stk(symbol="OTHER", qty=10)])       # ACME gone from the account
    sid = _sent("Sent to IBKR: SELL 300 @ 99.8, good for today (order 7; position before 300)")
    ro.reconcile_review_orders()
    assert _get(sid).status == "executed"


def test_partly_filled_order_asks_again_for_the_rest_only(wired):
    wired["ib"] = FakeIB([_stk(qty=180)])
    sid = _sent("Sent to IBKR: SELL 300 @ 99.8, good for today (order 7; position before 300)")
    ro.reconcile_review_orders()
    card = _get(sid)
    assert card.status == "pending" and card.quantity == 180 and card.note.startswith("Partly filled")


def test_order_still_working_is_left_alone(wired):
    wired["ib"] = FakeIB([_stk(qty=300)], open_trades=[_working(qty=300)])
    sid = _sent("Sent to IBKR: SELL 300 @ 99.8, good for today (order 7; position before 300)")
    ro.reconcile_review_orders()
    assert _get(sid).status == "submitted"


def test_sold_names_are_not_bought_back(temp_db):
    now = datetime.utcnow()
    with db_mod.get_db() as db:
        def add(sym, status, note="", when=now, action="sell_stock_review"):
            db.add(TradeSuggestion(symbol=sym, action=action, status=status, source="rescreen",
                                   quantity=1, review_note=note, reviewed_at=when))
        add("SOLD", "executed", "Filled: sold 1")
        add("OLD", "executed", "Filled: sold 1", when=now - timedelta(days=120))
        add("WORKING", "submitted")
        add("APPROVED", "approved", MANUAL)
        add("PARTLY", "pending", "Partly filled: sold 1 of 2 shares")
        add("JUSTACARD", "pending")
        add("NOTED", "approved", "")                      # old-style acknowledgement, not a sale
        add("CALL", "executed", action="sell_covered_call_review")
    assert ro.review_sale_blocked_symbols() == {"SOLD", "WORKING", "APPROVED", "PARTLY"}


# ── The card the monthly review writes ─────────────────────────────────────────────────────

def _facts(**over):
    base = {"shares": 300, "avg_cost": 100.0, "price": 92.0, "tier": "growth", "currency": "USD", "sma_200": 95.0}
    base.update(over)
    return base


def test_exit_call_plan_has_three_tiers():
    today = date(2026, 10, 7)
    gain = ro.exit_call_plan(100.0, 120.0, today)
    assert gain["tier"] == "profit" and gain["strike"] == 130                 # ceil(120 x 1.08)
    near = ro.exit_call_plan(100.0, 99.0, today)
    assert near["tier"] == "breakeven" and near["strike"] == 104              # 5% up beats break-even
    loss = ro.exit_call_plan(100.0, 92.0, today)
    assert loss["tier"] == "breakeven" and loss["strike"] == 100              # break-even within 20%
    deep = ro.exit_call_plan(100.0, 60.0, today)
    assert deep["tier"] == "deep" and deep["strike"] == 100                   # at cost — never below (2026-12-16)
    assert deep["called_pnl_pct"] == pytest.approx(0.0) and deep["pnl_pct"] == pytest.approx(-40.0)
    assert deep["expiry"] == loss["expiry"]                                   # card names the near expiry...
    assert (deep["horizon"] - today).days >= 170 and loss["horizon"] is None # ...the executor walks to the horizon
    assert ro.exit_call_plan(0, 50.0, today) is None
    assert ro.exit_call_plan(100.0, float("nan"), today) is None              # a shut market quotes NaN


def test_review_writes_a_call_card_beside_every_sell_or_reduce_card(monkeypatch):
    import src.core.suggestions as sugg
    from src.portfolio.scheduler import _exit_call_cards
    made = []
    monkeypatch.setattr(sugg, "create_suggestion", lambda **kw: made.append(kw))
    facts = {
        "LOSS": _facts(shares=250),                       # break-even within reach
        "NEAR": _facts(shares=100, price=99.0),
        "GAIN": _facts(price=120.0),
        "DEEP": _facts(price=60.0),                       # break-even out of reach -> deep tier
        "TRIM": _facts(shares=1000, price=130.0),         # REDUCE card trimming 400 shares
        "ODD":  _facts(shares=60),                        # under one contract
        "XRO":  _facts(shares=500, currency="AUD", exchange="ASX"),   # Australian options exist
        "HASCC": _facts(shares=500),                      # call card already open
        "UNFLAGGED": _facts(shares=500),
    }
    facts["MEIT"] = _facts(shares=1200, price=70.0, avg_cost=75.0, currency="HKD", exchange="SEHK")   # 500-share lots
    facts["NAVER"] = _facts(shares=500, currency="KRW", exchange="KRX")                             # no option market
    monkeypatch.setattr(ro, "option_lot", lambda ib, sym, ex, ccy, shares: 500 if ccy == "HKD" else 100)
    flagged = [{"symbol": s, "action": "CONSIDER SELL"} for s in facts if s not in ("UNFLAGGED", "TRIM")]
    flagged.append({"symbol": "TRIM", "action": "REDUCE", "shares": 400})
    out = _exit_call_cards(flagged, facts, open_cc_symbols={"HASCC"}, ib=object())

    by = {kw["symbol"]: kw for kw in made}
    assert set(by) == {"LOSS", "NEAR", "GAIN", "DEEP", "TRIM", "XRO", "MEIT"}       # Australia and Hong Kong now included
    assert by["MEIT"]["quantity"] == 2                                              # 1200 shares / 500 a contract
    assert by["XRO"]["quantity"] == 5
    assert by["LOSS"]["strike"] == 100 and by["LOSS"]["quantity"] == 2 and by["LOSS"]["signal"] == "monthly_exit_call_breakeven"
    assert by["NEAR"]["strike"] == 104
    assert by["GAIN"]["strike"] == 130 and by["GAIN"]["signal"] == "monthly_exit_call_profit"
    assert by["DEEP"]["strike"] == 100 and by["DEEP"]["signal"] == ro.EXIT_CALL_DEEP_SIGNAL   # at cost, never below (2026-12-16)
    assert "never below the purchase price" in by["DEEP"]["rationale"] and "premium floor" in by["DEEP"]["rationale"]
    assert by["TRIM"]["quantity"] == 4                                        # covers the trim, not the lot
    assert all(kw["action"] == "sell_covered_call_review" and kw["source"] == "rescreen" for kw in made)
    assert {o["symbol"] for o in out} == set(by)


def test_deep_tier_card_is_raised_to_the_average_cost_too(wired):
    # Cost 100, price 60. Until 2026-12-16 a deep card at 68 went out below cost on purpose; the XRO
    # 63 call then capped a recovery (81.85 on a 74.61 cost). Now EVERY card — an old deep card
    # still in the queue included — is lifted to the broker's average cost.
    ib = wired["ib"] = FakeIB([_stk(qty=300, avg=100.0)], close=60.0, strikes=(60, 65, 70, 75, 100, 105))
    sid = _card(action="sell_covered_call_review", qty=3, strike=68.0, right="C", signal=ro.EXIT_CALL_DEEP_SIGNAL)
    assert ro.execute_review_covered_call(sid) == "submitted"
    assert ib.placed[0][0].strike == 100                                      # never below cost
    # The same position on a break-even card IS lifted to cost.
    ib = wired["ib"] = FakeIB([_stk(qty=300, avg=100.0)], close=60.0, strikes=(60, 65, 70, 75, 100, 105))
    sid = _card(action="sell_covered_call_review", qty=3, strike=68.0, right="C", signal="monthly_exit_call_breakeven")
    assert ro.execute_review_covered_call(sid) == "submitted"
    assert ib.placed[0][0].strike == 100


def test_one_pass_sends_one_order_per_name_and_skips_cards_that_must_wait(wired, monkeypatch):
    import src.portfolio.buyer as buyer
    from src.portfolio.models import PortfolioHolding
    with db_mod.get_db() as db:
        db.add(PortfolioHolding(symbol="6920", exchange="TSEJ", currency="JPY", shares=100))
    monkeypatch.setattr(buyer, "_market_open", lambda ccy: ccy == "USD")     # Tokyo shut
    ib = wired["ib"] = FakeIB([_stk(qty=100), _stk(symbol="6920", qty=100)])
    tokyo = _card(symbol="6920", qty=100)                                   # oldest, must wait
    sale = _card(qty=100)
    call = _card(action="sell_covered_call_review", qty=1, strike=110.0, right="C")
    ro.run_review_orders()
    assert _get(tokyo).status == "approved"                                 # waiting, not blocking
    assert _get(sale).status == "submitted"
    assert _get(call).status == "approved"                                  # same name: next pass
    assert len(ib.placed) == 1 and ib.placed[0][1].totalQuantity == 100


def test_watchlist_labels_a_sold_name_instead_of_buy(temp_db):
    """The page must say what the buyer does: a name sold on review is skipped, not a "buy"."""
    from src.portfolio import compounder as cmp
    from src.portfolio.config import PortfolioConfig
    CC = PortfolioConfig().compounder
    NLV = 10_000_000.0
    TIER_ALLOC = {"breakthrough": CC.tier_breakthrough, "dividend": CC.tier_dividend,
                  "growth": CC.tier_growth}

    def _row(symbol, sector):
        return SimpleNamespace(
            symbol=symbol, tier="growth", sector=sector, currency="USD", current_price=100.0,
            growth_score=70.0, forward_growth_score=70.0, quality_score=70.0, valuation_score=70.0,
            dividend_total_return_score=70.0, risk_total_penalty=0.0, sma_200=110.0, high_52w=150.0,
            momentum_12_1=0.2, pending_removal=False, category="growth")
    rows = [_row("AAA", "Technology"), _row("BBB", "Healthcare")]
    plain = {s["symbol"]: s for s in cmp.build_signals_from_watchlist(rows, {}, NLV, CC, TIER_ALLOC)}
    assert plain["AAA"]["action"] in ("direct", "fill")
    sold = {s["symbol"]: s for s in cmp.build_signals_from_watchlist(
        rows, {}, NLV, CC, TIER_ALLOC, review_sold={"AAA": "Sold on a review card"})}
    assert sold["AAA"]["action"] == "review_sold" and sold["AAA"]["action_note"] == "Sold on a review card"
    assert sold["AAA"]["target"] == plain["AAA"]["target"]            # label only — targets untouched
    assert sold["BBB"]["action"] == plain["BBB"]["action"] and "action_note" not in sold["BBB"]


def test_block_reasons_say_until_when(temp_db):
    when = datetime(2026, 10, 6, 14, 0)
    with db_mod.get_db() as db:
        db.add(TradeSuggestion(symbol="SOLD", action="sell_stock_review", status="executed",
                               source="rescreen", quantity=1, review_note="Filled", reviewed_at=when))
    blocks = ro.review_sale_blocks(days=36500)
    assert "2026-10-06" in blocks["SOLD"]


def test_london_call_strikes_reported_in_pence_are_compared_in_pounds(wired):
    """The broker lists AstraZeneca's strikes as 10500, 13600 ... (pence) while the contracts are
    GBP 105, 136. Compared raw against a GBP 136 floor, 10500 "clears" it and the deep
    in-the-money 105 call is picked — nearly sold live on 2026-10-07 (the broker refused the order)."""
    from src.portfolio.models import PortfolioHolding
    with db_mod.get_db() as db:
        db.add(PortfolioHolding(symbol="AZN", exchange="LSE", currency="GBP", shares=815))
    ib = wired["ib"] = FakeIB([_stk(symbol="AZN", qty=815, avg=135.75)], close=11984.0,   # pence quote
                              chains=[("ICEEU", "8ZA", 100)], strikes=(10500, 12000, 13000, 13600, 14000), bid=70.0, ask=80.0)
    sid = _card(action="sell_covered_call_review", qty=8, strike=136.0, right="C", symbol="AZN")
    assert ro.execute_review_covered_call(sid) == "submitted"
    (opt, order), = ib.placed
    assert opt.conId == 5000 + 136000 and opt.strike == 136.0                               # the GBP 136 call, strike sent in pounds
    assert order.totalQuantity == 8 and order.lmtPrice == 70.0
    assert _get(sid).strike == 136.0                                                       # the card records pounds


def test_strike_unit_is_told_by_magnitude():
    assert ro.strike_in_major(13750, 119.8) == 137.5          # ICE London: pence
    assert ro.strike_in_major(137.5, 119.8) == 137.5          # a class that reports pounds
    assert ro.strike_in_major(280.0, 253.0) == 280.0          # US
    assert ro.strike_in_major(75.0, 70.85) == 75.0            # Hong Kong
    assert ro.strike_in_major(50000.0, 46100.0) == 50000.0    # Japan: big numbers, but not 20x the price


# ── The "Sell call" button on a holdings row ───────────────────────────────────────────────

def _holding(symbol="ACME", shares=500, avg=100.0, price=92.0, ccy="USD", exch="SMART"):
    from src.portfolio.models import PortfolioHolding
    with db_mod.get_db() as db:
        db.add(PortfolioHolding(symbol=symbol, exchange=exch, currency=ccy, shares=shares,
                                avg_cost=avg, current_price=price, tier="growth"))


def test_button_plan_is_at_or_above_the_purchase_price():
    today = date(2026, 10, 13)
    assert ro.button_call_plan(100.0, 92.0, today)["strike"] == 100                 # break-even
    assert ro.button_call_plan(100.0, 120.0, today)["strike"] == 126                # 5% above price when in profit
    deep = ro.button_call_plan(100.0, 60.0, today)
    assert deep["strike"] == 100 and deep["far"] and deep["expiry"] == ro.button_call_plan(100.0, 92.0, today)["expiry"]
    assert (deep["horizon"] - today).days >= 170                              # executor walks ~6 months out when far under cost
    assert ro.button_call_plan(100.0, 92.0, today)["horizon"] is None
    assert ro.button_call_plan(100.0, float("nan"), today) is None


def test_button_never_sells_more_calls_than_the_free_shares_cover(wired):
    _holding(shares=500)
    wired["ib"] = FakeIB([_stk(qty=500, avg=100.0), _short_call(contracts=2)])    # 200 already under calls
    ok, msg = ro.request_holding_call("ACME", 4)
    assert not ok and "at most 3" in msg
    assert ro.approved_review_cards() == []                                          # nothing created


def test_button_creates_an_approved_card_and_the_order_rests_gtc(wired):
    _holding(shares=500, avg=100.0, price=92.0)
    ib = wired["ib"] = FakeIB([_stk(qty=500, avg=100.0)], close=92.0)
    ok, msg = ro.request_holding_call("ACME", 3)
    assert ok and "3 call(s) at 100" in msg
    cards = ro.approved_review_cards()
    assert len(cards) == 1 and cards[0][1] == "ACME"
    ro.run_review_orders()
    (opt, order), = ib.placed
    assert (order.action, order.totalQuantity, order.tif) == ("SELL", 3, "GTC")      # no hurry
    assert opt.strike == 100.0
    with db_mod.get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == cards[0][0]).first()
        assert s.status == "submitted" and "good till cancelled" in s.review_note and s.signal == ro.HOLDINGS_CALL_SIGNAL


def test_button_refuses_without_a_quantity_or_a_broker(wired, monkeypatch):
    _holding(shares=500)
    wired["ib"] = FakeIB([_stk(qty=500)])
    assert not ro.request_holding_call("ACME", "")[0]
    assert not ro.request_holding_call("ACME", 0)[0]
    import src.portfolio.connection as conn
    monkeypatch.setattr(conn, "is_portfolio_connected", lambda: False)
    ok, msg = ro.request_holding_call("ACME", 1)
    assert not ok and "connection is down" in msg


def test_button_refuses_a_second_card_while_one_is_open(wired):
    _holding(shares=500)
    wired["ib"] = FakeIB([_stk(qty=500)])
    assert ro.request_holding_call("ACME", 1)[0]
    ok, msg = ro.request_holding_call("ACME", 1)
    assert not ok and "already open" in msg


def test_review_cards_stay_day_orders(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=300, avg=100.0)], close=92.0)
    sid = _card(action="sell_covered_call_review", qty=3, strike=100.0, right="C", signal="monthly_exit_call_breakeven")
    assert ro.execute_review_covered_call(sid) == "submitted"
    assert ib.placed[0][1].tif == "DAY"


def test_holdings_sell_call_route_is_synchronous():
    """The button talks to the broker; a coroutine route runs on uvicorn's loop where a sync
    ib_insync request cannot run ("Cannot run the event loop while another loop is running" —
    IREN 2026-10-14, surfaced as "no option this position can cover"). Sync routes run in a
    worker thread, like the Cancel route."""
    import inspect
    from src.web.routes import portfolio as routes
    assert not inspect.iscoroutinefunction(routes.holdings_sell_call)


# ── Cards a dead send left in "executing" ──────────────────────────────────────────────────
# ASTS 2026-10-20: the executor claimed the call card at the US open, hung on the gateway for an
# hour, and a restart killed it. Nothing looked at "executing" again, so the card sat on "Sending
# to IBKR…" for six days with no button. The broker decides what the card becomes.

def _executing(action="sell_covered_call_review", age_minutes=30, qty=9):
    with db_mod.get_db() as db:
        s = TradeSuggestion(symbol="ACME", action=action, status="executing", source="rescreen",
                            quantity=qty, review_note=MANUAL,
                            reviewed_at=datetime.utcnow() - timedelta(minutes=age_minutes))
        db.add(s)
        db.flush()
        return s.id


def test_stuck_executing_card_with_no_order_at_the_broker_goes_back_to_pending(wired):
    ib = wired["ib"] = FakeIB([_stk(qty=983)])
    sid = _executing()
    assert ro.recover_stuck_executing() == 1
    card = _get(sid)
    assert card.status == "pending" and "interrupted" in card.note
    # nothing was re-sent, and the card is no longer anything the executor would send
    ro.run_review_orders()
    assert ib.placed == [] and _get(sid).status == "pending"


def test_stuck_executing_card_whose_order_did_reach_the_broker_becomes_submitted(wired):
    wired["ib"] = FakeIB([_stk(qty=983), _short_call(contracts=2)],
                         open_trades=[_working(sec="OPT", right="C", qty=9)])
    sid = _executing()
    assert ro.recover_stuck_executing() == 1
    card = _get(sid)
    assert card.status == "submitted"
    assert "short call shares before 200" in card.note     # what reconcile settles from later
    # and the stock variant reads the stock position
    wired["ib"] = FakeIB([_stk(qty=300)], open_trades=[_working(qty=300)])
    sid2 = _executing(action="sell_stock_review", qty=300)
    ro.recover_stuck_executing()
    assert _get(sid2).status == "submitted" and "position before 300" in _get(sid2).note


def test_a_send_in_progress_is_not_touched(wired):
    wired["ib"] = FakeIB([_stk(qty=983)])
    sid = _executing(age_minutes=1)
    assert ro.recover_stuck_executing() == 0
    assert _get(sid).status == "executing"


def test_first_pass_after_a_start_recovers_regardless_of_age(wired, monkeypatch):
    wired["ib"] = FakeIB([_stk(qty=983)])
    sid = _executing(age_minutes=1)                 # young, but the process has just started
    monkeypatch.setattr(ro, "_first_pass", True)
    ro.run_review_orders()
    assert _get(sid).status == "pending"
    assert ro._first_pass is False
    sid2 = _executing(age_minutes=1)                # second pass: a young card is a live send
    ro.run_review_orders()
    assert _get(sid2).status == "executing"


def test_unreadable_broker_leaves_the_stuck_card_for_the_next_pass(wired):
    wired["ib"] = FakeIB([])                          # positions not loaded
    sid = _executing()
    assert ro.recover_stuck_executing() == 0
    assert _get(sid).status == "executing"


def test_claim_stamps_the_time_so_age_is_measured_from_the_claim(wired):
    sid = _card(action="sell_stock_review", qty=300)
    with db_mod.get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == sid).first()
        s.reviewed_at = datetime.utcnow() - timedelta(days=2)       # approved two days ago
    assert ro._claim(sid)
    with db_mod.get_db() as db:
        s = db.query(TradeSuggestion).filter(TradeSuggestion.id == sid).first()
        assert s.status == "executing"
        assert (datetime.utcnow() - s.reviewed_at).total_seconds() < 60


def test_suggestions_page_marks_only_an_old_executing_card_stuck(temp_db, monkeypatch):
    from src.web.routes import suggestions as page
    # the live session keeps rows readable after the session closes; the fixture's does not
    monkeypatch.setattr(db_mod, "_SessionLocal", sessionmaker(bind=temp_db, expire_on_commit=False))
    old = _executing(age_minutes=30)
    young = _executing(age_minutes=1)
    sent = _sent("Sent to IBKR: SELL 300 @ 99.8, good for today (order 7; position before 300)")
    pending, _recent = page._get_suggestions_by_source("portfolio")
    by_id = {s.id: s for s in pending}
    assert by_id[old].stuck is True and by_id[old].stuck_minutes >= 30
    assert by_id[young].stuck is False
    assert by_id[sent].stuck is False                 # submitted cards keep their own Cancel button


# ── Tokyo: the account has no permission for the venue's own price feed ───────────────────────
# DISCO (6146) call card, approved by hand 10-26, 10-27, 10-28 and 10-30: every attempt got
# "No market data permissions for TSEJ STK", ten silent retries, back to "pending". The buy scan
# prices the same names through SMART every two hours. The executor now does the same.

class TokyoIB(FakeIB):
    """Native-exchange bar requests answer nothing; the same request routed SMART answers."""
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.asked = []

    def reqHistoricalData(self, contract, *a, **k):
        self.asked.append(contract.exchange)
        if contract.exchange == "TSEJ":
            return []
        return [SimpleNamespace(close=self.close)]


def test_price_falls_back_to_smart_when_the_native_feed_is_not_permitted():
    ib = TokyoIB([], close=49540.0)
    c = SimpleNamespace(symbol="6146", exchange="TSEJ", currency="JPY")
    assert ro._last_price(ib, c) == 49540.0
    assert ib.asked == ["TSEJ", "TSEJ", "SMART"]           # TRADES, MIDPOINT native, then SMART
    assert c.exchange == "TSEJ"                            # the order contract itself is untouched


def test_price_does_not_ask_smart_when_the_native_feed_answers():
    ib = TokyoIB([], close=100.0)
    assert ro._last_price(ib, SimpleNamespace(symbol="ACME", exchange="SMART", currency="USD")) == 100.0
    assert ib.asked == ["SMART"]


def test_tokyo_call_card_is_sent_with_the_smart_priced_spot(wired):
    from src.portfolio.models import PortfolioHolding
    with db_mod.get_db() as db:
        db.add(PortfolioHolding(symbol="6146", exchange="TSEJ", currency="JPY", shares=400))
    ib = wired["ib"] = TokyoIB([_stk(symbol="6146", qty=400, avg=57954.0)], close=49540.0,
                               chains=[("OSE.JPN", "6146", 100)],
                               strikes=(55000, 57000, 58000, 60000, 62000))
    sid = _card(action="sell_covered_call_review", qty=2, strike=57954.0, right="C", symbol="6146")
    assert ro.execute_review_covered_call(sid) == "submitted"
    (opt, order), = ib.placed
    assert order.totalQuantity == 2 and opt.exchange == "OSE.JPN"
    assert opt.strike == 58000.0                           # first listed strike at or above cost
    assert "SMART" in ib.asked                             # priced via SMART, ordered on OSE.JPN


def test_call_expiry_walk_one_per_month_to_the_horizon():
    today = date(2026, 12, 21)
    exps = ["20261224", "20270115", "20270122", "20270219", "20270319", "20270326", "20270416",
            "20270521", "20270618", "20270716", "20270820", "20270917", "20280121"]
    assert ro.call_expiry_walk(exps, "20270219", today, far=False) == ["20270219", "20270319", "20270326"]
    walk = ro.call_expiry_walk(exps, "20270219", today, far=True)
    assert walk[0] == "20270219" and "20270326" not in walk                    # one per month, nearest the 3rd Friday
    assert walk[-1] <= (today + timedelta(days=ro.DEEP_CALL_HORIZON_DAYS)).strftime("%Y%m%d")
    assert "20280121" not in walk and "20270416" in walk


class _WalkIB(FakeIB):
    """Bids by expiry: the near months at an at-cost strike quote nothing, a far one pays."""
    def __init__(self, *a, bids=None, exps=None, **k):
        super().__init__(*a, **k)
        self._bids, self._exps = bids or {}, exps or []
    def reqSecDefOptParams(self, *a):
        return [SimpleNamespace(exchange="SMART", tradingClass="X", multiplier="100",
                                expirations=list(self._exps), strikes=list(self.strikes))]
    # conId encodes strike AND expiry, as a real conId pins both; qualifying by conId restores them
    def reqContractDetails(self, c):
        if getattr(c, "secType", "") == "OPT":
            i = self._exps.index(c.lastTradeDateOrContractMonth[:8])
            return [SimpleNamespace(contract=SimpleNamespace(
                        strike=float(k), conId=100000 * (i + 1) + 5000 + int(k * 10), multiplier="100",
                        tradingClass="X", lastTradeDateOrContractMonth=c.lastTradeDateOrContractMonth))
                    for k in self.strikes]
        return [SimpleNamespace(validExchanges="SMART", minTick=0.01, marketRuleIds="")]
    def qualifyContracts(self, c):
        if getattr(c, "secType", "") == "OPT" and c.conId and not c.strike:
            i, rest = divmod(c.conId, 100000)
            for k in self.strikes:
                if 5000 + int(k * 10) == rest:
                    c.strike = k; c.symbol = "X"; c.right = "C"; c.multiplier = "100"; c.tradingClass = "X"
                    c.lastTradeDateOrContractMonth = self._exps[i - 1]
                    return [c]
            return []
        c.conId = c.conId or (222 if getattr(c, "secType", "") == "OPT" else 111)
        return [c]
    def reqMktData(self, c, *a):
        b = self._bids.get(getattr(c, "lastTradeDateOrContractMonth", "")[:8], 0.0)
        return SimpleNamespace(bid=b, ask=b + 0.1 if b else 0.0)


def test_far_under_cost_walks_to_the_first_paying_expiry(wired):
    d = lambda n: (date.today() + timedelta(days=n)).strftime("%Y%m%d")
    exps = [d(40), d(70), d(100), d(130), d(400)]
    ib = wired["ib"] = _WalkIB([_stk(qty=300, avg=100.0)], close=60.0, strikes=(60, 70, 100, 110),
                               exps=exps, bids={d(40): 0.0, d(70): 0.0, d(100): 1.20, d(130): 2.50, d(400): 6.0})
    sid = _card(action="sell_covered_call_review", qty=3, strike=100.0, right="C", expiry=d(40),
                signal=ro.HOLDINGS_CALL_SIGNAL)
    assert ro.execute_review_covered_call(sid) == "submitted"
    opt, order = ib.placed[0]
    assert opt.strike == 100 and opt.lastTradeDateOrContractMonth[:8] == d(100)   # first that pays, not the juiciest far one
    assert order.lmtPrice == 1.20                                                 # (no FX table in tests: floor = any bid > 0)
    # nothing pays within the horizon -> nothing sent
    ib = wired["ib"] = _WalkIB([_stk(qty=300, avg=100.0)], close=60.0, strikes=(60, 70, 100, 110),
                               exps=exps, bids={d(400): 6.0})
    sid = _card(action="sell_covered_call_review", qty=3, strike=100.0, right="C", expiry=d(40),
                signal=ro.HOLDINGS_CALL_SIGNAL)
    assert ro.execute_review_covered_call(sid) != "submitted"
    assert ib.placed == []
