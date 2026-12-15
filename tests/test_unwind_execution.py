"""2026-12-15 (Rain): the package unwind is WORKED for price and judged on a real-time stock quote.

THC 290C Jan-15 on a 278.46 lot: the rule's package sat on its 0.5% line while the code read IBKR's
15-minute delayed stock bid and would have paid the call's full ask (9.10 / 11.60 market). By hand
Rain works the mid. Tests: the price ladder, the order walker, the quote preference, the sale start."""
from types import SimpleNamespace as N

from src.strategy.lot_sale import work_ladder, sale_limit


def test_buy_ladder_walks_from_the_mid_up_to_the_gate_limit():
    lad = work_ladder(9.10, 11.60, "BUY", final=11.65, steps=4)
    assert lad[0] == 10.35 and lad[-1] == 11.65 and lad == sorted(lad)
    assert len(lad) == 5 and all(b > a for a, b in zip(lad, lad[1:]))


def test_sell_ladder_walks_from_the_mid_down_to_the_marketable_bid():
    final = sale_limit(284.81, 0.0005)
    lad = work_ladder(284.81, 285.21, "SELL", final=final, steps=4)
    assert lad[0] == 285.01 and lad[-1] == final and lad == sorted(lad, reverse=True)


def test_ladder_degenerates_to_the_one_shot_limit():
    assert work_ladder(None, 11.60, "BUY", final=11.65) == [11.65]          # no bid → old behaviour
    assert work_ladder(11.70, 11.60, "BUY", final=11.65) == [11.65]         # crossed
    assert work_ladder(11.64, 11.66, "BUY", final=11.65) == [11.65]         # mid already at the cap
    assert work_ladder(0.01, 0.02, "BUY", final=0.07, steps=4)[0] == 0.02   # ceil to the tick


def test_work_limit_order_reprices_until_filled(monkeypatch):
    import src.strategy.profit_taker as pt
    calls = []
    st = {"status": "Submitted", "n": 0}

    def fake_wait(ib, trade, secs):
        st["n"] += 1
        if st["n"] == 2:
            trade.orderStatus.status = "Filled"
        return trade.orderStatus.status, 0.0
    monkeypatch.setattr("src.strategy.fx_treasury._wait_fill", fake_wait)
    monkeypatch.setattr("src.broker.orders.modify_limit_price", lambda t, p: calls.append(p))
    trade = N(orderStatus=N(status="Submitted"), contract=N(symbol="THC"))
    out = pt.work_limit_order(None, trade, [10.68, 11.00, 11.33, 11.65], 0.0)
    assert out == "Filled" and calls == [10.68]                  # one re-price, then filled at the 2nd rung


def test_work_limit_order_walks_every_rung_when_nothing_fills(monkeypatch):
    import src.strategy.profit_taker as pt
    calls = []
    monkeypatch.setattr("src.strategy.fx_treasury._wait_fill", lambda ib, t, s: ("Submitted", 0.0))
    monkeypatch.setattr("src.broker.orders.modify_limit_price", lambda t, p: calls.append(p))
    trade = N(orderStatus=N(status="Submitted"), contract=N(symbol="THC"))
    assert pt.work_limit_order(None, trade, [10.68, 11.00, 11.33, 11.65], 0.0) == "Submitted"
    assert calls == [10.68, 11.00, 11.33, 11.65]                 # ends at the gate's limit, never above


def test_stock_quote_prefers_fmp_realtime_and_falls_back_to_ibkr(monkeypatch):
    import src.broker.market_data as md
    monkeypatch.setattr("src.portfolio.fmp._get", lambda ep, sym, params={}: (
        [{"bidPrice": 284.81, "askPrice": 285.21}] if ep == "aftermarket-quote" else [{"price": 285.01}]))
    monkeypatch.setattr(md, "_ibkr_stock_quote", lambda *a, **k: (284.15, 285.0, 284.81))
    monkeypatch.setattr(md, "_in_us_rth", lambda now=None: True)
    assert md.get_stock_live_quote("THC") == (284.81, 285.21, 285.01)
    # FMP has no book → IBKR (delayed) quote
    monkeypatch.setattr("src.portfolio.fmp._get", lambda ep, sym, params={}: [] if ep == "aftermarket-quote" else [{"price": 285.01}])
    assert md.get_stock_live_quote("THC") == (284.15, 285.0, 284.81)
    # foreign names never ask FMP
    monkeypatch.setattr("src.portfolio.fmp._get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked FMP")))
    assert md.get_stock_live_quote("INGA", "SMART", "EUR") == (284.15, 285.0, 284.81)


def test_fmp_stock_quote_fails_closed_on_bad_books(monkeypatch):
    import src.broker.market_data as md
    monkeypatch.setattr(md, "_in_us_rth", lambda now=None: True)
    def feed(bid, ask, last):
        monkeypatch.setattr("src.portfolio.fmp._get", lambda ep, sym, params={}: (
            [{"bidPrice": bid, "askPrice": ask}] if ep == "aftermarket-quote" else [{"price": last}]))
    feed(285.2, 284.8, 285.0);   assert md._fmp_stock_quote("THC") is None       # crossed
    feed(280.0, 290.0, 285.0);   assert md._fmp_stock_quote("THC") is None       # ≥ 2% wide
    feed(290.0, 290.4, 285.0);   assert md._fmp_stock_quote("THC") is None       # stale book vs last in RTH
    feed(0, 285.2, 285.0);       assert md._fmp_stock_quote("THC") is None       # one-sided
    feed(284.8, 285.2, 285.0);   assert md._fmp_stock_quote("THC") == (284.8, 285.2, 285.0)
    monkeypatch.setattr(md, "_in_us_rth", lambda now=None: False)
    feed(290.0, 290.4, 285.0);   assert md._fmp_stock_quote("THC") == (290.0, 290.4, 285.0)   # pre-market may differ from last


def test_sell_lot_direct_can_start_above_the_marketable_limit(monkeypatch):
    import src.strategy.wheel as w
    placed = []
    monkeypatch.setattr("src.broker.orders.sell_stock", lambda symbol, shares, limit_price=None, currency="USD": (
        placed.append(limit_price) or N(order=N(orderId=7))))
    class DB:
        def add(self, *a): pass
        def commit(self): pass
    w._sell_lot_direct(DB(), "THC", 100, 284.81, source="wheel_unwind", rationale="r", signal="s",
                       current_price=285.0, start_limit=285.01)
    w._sell_lot_direct(DB(), "THC", 100, 284.81, source="wheel_stop", rationale="r", signal="s", current_price=285.0)
    assert placed == [285.01, sale_limit(284.81, 0.0005)]
