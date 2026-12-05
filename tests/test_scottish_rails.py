"""Scottish Looser rail layer (Rain 2026-12-05): 20% per position, 25% day, 40% drawdown, no undefined risk."""
from src.scottish.config import ScottishRails
from src.scottish.rails import (AccountCtx, Holding, ProposedOrder, Quote, account_state, check_order, check_plan,
                                worst_case_loss)

R = ScottishRails()


def ctx(nlv=10_000.0, holdings=None, quotes=None, gross=0.0):
    return AccountCtx(nlv=nlv, peak_nlv=nlv, day_start_nlv=nlv, holdings=holdings or [], quotes=quotes or {}, gross_stock_notional=gross)


def test_account_state_rails():
    assert account_state(10_000, 10_000, 10_000, R) == ("ok", "within rails")
    assert account_state(6_000, 10_000, 9_000, R)[0] == "halt"           # −40% from peak
    assert account_state(7_400, 10_000, 10_000, R)[0] == "day_halt"      # −26% on the day
    assert account_state(7_600, 10_000, 10_000, R)[0] == "ok"            # −24% on the day: still ok
    assert account_state(0, 10_000, 10_000, R)[0] == "halt"              # unknown NLV fails closed


def test_long_stock_worst_case_is_half_notional_and_capped_at_20pct():
    c = ctx(quotes={"AAPL": Quote(bid=199.9, ask=200.1)})
    # 20 shares × 200 × 50% = 2,000 = exactly 20% → ok; 21 shares → veto
    assert check_order(ProposedOrder("AAPL", "BUY", 20, limit_price=200.0), c, R).ok
    v = check_order(ProposedOrder("AAPL", "BUY", 21, limit_price=200.0), c, R)
    assert not v.ok and "VETO" in v.reason


def test_short_stock_and_naked_options_are_undefined_risk():
    c = ctx(quotes={"AAPL": Quote(last=200.0), "AAPL 20261219 P 190": Quote(bid=2.0, ask=2.2)})
    assert not check_order(ProposedOrder("AAPL", "SELL", 10, limit_price=200.0), c, R).ok
    naked = ProposedOrder("AAPL", "SELL", 1, "OPT", "P", 190.0, "20261219", 2.1)
    v = check_order(naked, c, R)
    assert not v.ok and "undefined" in v.reason


def test_vertical_spread_in_one_group_is_width_minus_credit():
    q = {"AAPL 20261219 P 190": Quote(bid=2.0, ask=2.2), "AAPL 20261219 P 180": Quote(bid=0.9, ask=1.1)}
    c = ctx(quotes=q)
    short = ProposedOrder("AAPL", "SELL", 1, "OPT", "P", 190.0, "20261219", 2.1, group="g1")
    long = ProposedOrder("AAPL", "BUY", 1, "OPT", "P", 180.0, "20261219", 1.0, group="g1")
    wc, why = worst_case_loss(short, c, R, group=[short, long])
    assert abs(wc - (10 - 2.1) * 100) < 1e-6
    vs = check_plan([long, short], c, R, "ok")
    assert all(v.ok for v in vs)
    # three spreads = 2,370 > 2,000 cap → the short is vetoed, and so is the long (group withdrawn only for shorts)
    short3 = ProposedOrder("AAPL", "SELL", 3, "OPT", "P", 190.0, "20261219", 2.1, group="g1")
    long3 = ProposedOrder("AAPL", "BUY", 3, "OPT", "P", 180.0, "20261219", 1.0, group="g1")
    vs = check_plan([long3, short3], c, R, "ok")
    assert vs[0].ok and not vs[1].ok


def test_vetoed_long_leg_withdraws_the_short_leg():
    q = {"AAPL 20261219 P 190": Quote(bid=2.0, ask=2.2), "AAPL 20261219 P 180": Quote(bid=0.9, ask=1.1)}
    c = ctx(quotes=q)
    long = ProposedOrder("AAPL", "BUY", 1, "OPT", "P", 180.0, "20261219", limit_price=1.5, group="g")   # 50% off the quote → veto
    short = ProposedOrder("AAPL", "SELL", 1, "OPT", "P", 190.0, "20261219", 2.1, group="g")
    vs = check_plan([long, short], c, R, "ok")
    assert not vs[0].ok and not vs[1].ok and "withdrawn" in vs[1].reason


def test_covered_call_on_held_shares_adds_no_risk():
    c = ctx(holdings=[Holding("AAPL", 100, mark=200.0, avg_cost=190.0)],
            quotes={"AAPL 20261219 C 210": Quote(bid=3.0, ask=3.2)}, gross=20_000)
    cc = ProposedOrder("AAPL", "SELL", 1, "OPT", "C", 210.0, "20261219", 3.1)
    v = check_order(cc, c, R)
    assert v.ok and "covered call" in v.reason
    # two calls on 100 shares → one is naked → veto
    assert not check_order(ProposedOrder("AAPL", "SELL", 2, "OPT", "C", 210.0, "20261219", 3.1), c, R).ok


def test_closing_orders_pass_in_day_halt_but_nothing_opens_in_halt():
    c = ctx(holdings=[Holding("AAPL", 10, mark=200.0, avg_cost=190.0)], quotes={"AAPL": Quote(last=200.0)})
    close = ProposedOrder("AAPL", "SELL", 10, limit_price=200.0, intent="close")
    opn = ProposedOrder("MSFT", "BUY", 1, limit_price=400.0)
    c.quotes["MSFT"] = Quote(last=400.0)
    vs = check_plan([close, opn], c, R, "day_halt")
    assert vs[0].ok and vs[0].is_closing and not vs[1].ok and "day halt" in vs[1].reason
    vs = check_plan([close, opn], c, R, "halt")
    assert not vs[0].ok and not vs[1].ok
    vs = check_plan([close, opn], c, R, "paused")
    assert vs[0].ok and not vs[1].ok


def test_limit_far_from_quote_and_leverage_are_refused():
    c = ctx(quotes={"AAPL": Quote(bid=199.9, ask=200.1)}, gross=9_000)
    assert not check_order(ProposedOrder("AAPL", "BUY", 1, limit_price=189.0), c, R).ok        # 5.5% away
    v = check_order(ProposedOrder("AAPL", "BUY", 10, limit_price=200.0), c, R)                 # 9,000 + 2,000 > NLV
    assert not v.ok and "leverage" in v.reason


def test_adding_to_a_position_is_judged_on_the_total():
    c = ctx(holdings=[Holding("AAPL", 15, mark=200.0, avg_cost=190.0)], quotes={"AAPL": Quote(last=200.0)}, gross=3_000)
    # 1,500 already at risk; +5 shares = 500 → 2,000 ok; +6 → veto
    assert check_order(ProposedOrder("AAPL", "BUY", 5, limit_price=200.0), c, R).ok
    assert not check_order(ProposedOrder("AAPL", "BUY", 6, limit_price=200.0), c, R).ok


def test_plan_size_cap():
    c = ctx(quotes={"AAPL": Quote(last=10.0)})
    orders = [ProposedOrder("AAPL", "BUY", 1, limit_price=10.0) for _ in range(9)]
    vs = check_plan(orders, c, R, "ok")
    assert all(not v.ok for v in vs)
