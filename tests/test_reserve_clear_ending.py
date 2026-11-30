"""Rain, 2026-11-30, after the -10% tranche's cash was spent at -6% drawdown:

1. a crash release has a clear ENDING — the fired tranche's third counts in the sizing only while the
   drawdown is still at/over the line; inside it, only the slow backstop remains;
2. frozen drop-outs are INSIDE the budget — the members share live_invest LESS the frozen capital,
   so the target total can never exceed the investable capital;
3. "it should not have touched the tier-2 reserve at all" — no park sale, parker refill or
   just-in-time un-park, ever goes below the un-released reserve."""
from types import SimpleNamespace

import pytest

from src.portfolio import compounder as cmp
from src.portfolio.config import PortfolioConfig

CC = PortfolioConfig().compounder
TIER_ALLOC = {"breakthrough": CC.tier_breakthrough, "dividend": CC.tier_dividend, "growth": CC.tier_growth}
NLV = 10_731_820.0


# ── 1. clear ending ──────────────────────────────────────────────────────────────────────────────
def test_released_third_counts_only_while_the_crash_switch_is_on():
    third = 1 / 3
    assert cmp.sizing_release(third, 0.206, crash_active=True) == pytest.approx(third)
    assert cmp.sizing_release(third, 0.206, crash_active=False) == pytest.approx(0.206)   # 2026-11-30 live case
    assert cmp.sizing_release(third, 0.0, crash_active=False) == 0.0
    assert cmp.sizing_release(0.0, 0.0, crash_active=False) == 0.0


def test_backstop_above_the_release_wins_either_way():
    assert cmp.sizing_release(1 / 3, 0.5, crash_active=True) == 0.5
    assert cmp.sizing_release(1 / 3, 0.5, crash_active=False) == 0.5


def test_ring_fence_grows_back_when_the_crash_ends():
    investable = NLV * 0.97
    on = cmp.unreleased_reserve(investable, CC.base_pct, cmp.sizing_release(1 / 3, 0.0, True))
    off = cmp.unreleased_reserve(investable, CC.base_pct, cmp.sizing_release(1 / 3, 0.0, False))
    assert off > on and off == pytest.approx(investable * (1 - CC.base_pct))


# ── 2. frozen inside the budget ──────────────────────────────────────────────────────────────────
def test_member_invest_is_the_sleeve_less_frozen_capital():
    assert cmp.member_invest(9_720_000.0, 1_900_000.0) == pytest.approx(7_820_000.0)
    assert cmp.member_invest(9_720_000.0, 0.0) == 9_720_000.0
    assert cmp.member_invest(1_000_000.0, 2_000_000.0) == 0.0


def _row(symbol, *, score=70.0, price=100.0, tier="growth", sector="Technology", pending_removal=False):
    return SimpleNamespace(
        symbol=symbol, tier=tier, sector=sector, currency="USD", current_price=price,
        growth_score=score, forward_growth_score=score, quality_score=score,
        valuation_score=score, dividend_total_return_score=score, risk_total_penalty=0.0,
        sma_200=price * 1.1, high_52w=price * 1.5, momentum_12_1=0.2,
        pending_removal=pending_removal, category="growth")


def test_dashboard_twin_target_total_never_exceeds_the_live_sleeve():
    sectors = ["Technology", "Financial", "Industrial", "Energy", "Healthcare"]
    rows = [_row(f"S{i:02d}", score=90 - i, sector=sectors[i % 5]) for i in range(40)]
    # Six frozen drop-outs still held — EUR 1.9M between them, like the live book.
    frozen = [_row(f"F{i}", score=40, sector=sectors[i % 5], pending_removal=True) for i in range(6)]
    held = {f.symbol: 316_000.0 for f in frozen}
    out = cmp.build_signals_from_watchlist(rows + frozen, held, NLV, CC, TIER_ALLOC, unlocked=0.0)
    targets = {s["symbol"]: s["target"] for s in out}
    live_invest = NLV * (1 - CC.cash_buffer_pct) * CC.base_pct
    frozen_capital = sum(held.values())
    members = sum(v for k, v in targets.items() if not k.startswith("F"))
    assert all(targets[f.symbol] == pytest.approx(316_000.0) for f in frozen)   # pinned, "hold"
    assert members <= live_invest - frozen_capital + 1.0
    assert sum(targets.values()) <= live_invest + 1.0


def test_dashboard_twin_without_frozen_names_is_unchanged():
    rows = [_row(f"S{i:02d}", score=90 - i, sector=["A", "B", "C", "D", "E"][i % 5]) for i in range(40)]
    out = cmp.build_signals_from_watchlist(rows, {}, NLV, CC, TIER_ALLOC, unlocked=0.0)
    live_invest = NLV * (1 - CC.cash_buffer_pct) * CC.base_pct
    assert sum(s["target"] for s in out) <= live_invest + 1.0
    assert sum(s["target"] for s in out) > live_invest * 0.5


# ── 3. the park floor ────────────────────────────────────────────────────────────────────────────
def test_park_sellable_value_and_shares():
    assert cmp.park_sellable(650_000.0, 694_000.0) == 0.0
    assert cmp.park_sellable(900_000.0, 694_000.0) == pytest.approx(206_000.0)
    assert cmp.park_sellable_shares(4308, 150.9, 694_000.0) == 0
    assert cmp.park_sellable_shares(6000, 150.0, 694_000.0) == 6000 - 4627
    assert cmp.park_sellable_shares(6000, 150.0, 0.0) == 6000
    assert cmp.park_sellable_shares(0, 150.0, 0.0) == 0


def _parker(monkeypatch, cash):
    import src.portfolio.buyer as B
    b = B.PortfolioBuyer.__new__(B.PortfolioBuyer)
    b.cfg = SimpleNamespace(cash_yield_enabled=True, readonly=False, base_currency="EUR",
                            cash_yield_symbol="XEON",
                            compounder=SimpleNamespace(cash_buffer_pct=0.03, cash_park_min=5000.0))
    b.ib = object()
    b._open_buy_map = lambda: {}
    b._pending_buy_suggestion_map = lambda: {}
    b._park_cash = lambda amount: pytest.fail("must not park")
    monkeypatch.setattr(B, "_ccy_cash", lambda ib, ccy: cash)
    monkeypatch.setattr(B, "_market_open", lambda ccy: True)
    sells = []
    monkeypatch.setattr(B, "_unpark_yield", lambda ib, cfg, target, settle_ccy=None, reserve_floor=None:
                        sells.append((target, reserve_floor)) or True)
    events = []
    monkeypatch.setattr(B.log, "info", lambda ev, **kw: events.append((ev, kw)))
    return b, sells, events


def test_parker_refill_is_blocked_when_the_park_is_at_the_reserve_floor(monkeypatch):
    # 2026-11-30 live: cash 394k, buffer 322k, day budget 204k → runway 526k, short 132k; park 650k
    # against a 694k floor → nothing sellable → no refill, cash stays at the buffer.
    b, sells, events = _parker(monkeypatch, cash=394_000.0)
    b._park_compounder_excess(NLV, 0.0, day_budget=204_000.0, crash_active=False,
                              parked=650_000.0, reserve_floor=694_000.0)
    assert sells == []
    assert any(ev == "compounder_runway_restore_blocked_reserve" for ev, _ in events)


def test_parker_refill_is_capped_at_the_sellable_part_of_the_park(monkeypatch):
    b, sells, events = _parker(monkeypatch, cash=394_000.0)
    b._park_compounder_excess(NLV, 0.0, day_budget=204_000.0, crash_active=False,
                              parked=744_000.0, reserve_floor=694_000.0)   # 50k above the floor
    assert len(sells) == 1
    target, floor = sells[0]
    assert target == pytest.approx(394_000.0 + 50_000.0) and floor == 694_000.0
    restore = next(kw for ev, kw in events if ev == "compounder_runway_restore")
    assert restore["restore"] == 50_000 and restore["short"] > 50_000


def test_parker_refill_unchanged_when_no_floor(monkeypatch):
    b, sells, events = _parker(monkeypatch, cash=394_000.0)
    b._park_compounder_excess(NLV, 0.0, day_budget=204_000.0, crash_active=False,
                              parked=650_000.0, reserve_floor=0.0)
    assert len(sells) == 1 and sells[0][0] > 394_000.0


class _IB:
    def __init__(self, shares, price):
        self.shares, self.price, self.orders = shares, price, []

    def positions(self):
        return [SimpleNamespace(contract=SimpleNamespace(symbol="XEON", secType="STK", exchange="IBIS",
                                                         currency="EUR", localSymbol="XEON"),
                                position=self.shares)]

    def qualifyContracts(self, c):
        return [c]

    def reqHistoricalData(self, *a, **k):
        return [SimpleNamespace(close=self.price)]

    def placeOrder(self, contract, order):
        self.orders.append(order)
        return SimpleNamespace(order=order)


def _jit(monkeypatch, shares, price, cash):
    import src.portfolio.buyer as B
    ib = _IB(shares, price)
    cfg = SimpleNamespace(cash_yield_enabled=True, readonly=False, cash_yield_symbol="XEON",
                          cash_yield_currency="EUR", cash_yield_exchange="IBIS", base_currency="EUR")
    monkeypatch.setattr(B, "_ccy_cash", lambda ib_, ccy: cash)
    monkeypatch.setattr(B, "_market_open", lambda ccy: True)
    monkeypatch.setattr(B, "internal_symbol", lambda c: c.symbol)
    monkeypatch.setattr(B, "_effective_tick", lambda *a, **k: 0.01)
    monkeypatch.setattr(B, "_await_order_outcome", lambda ib_, trade, shares_: ("Filled", shares_))
    events = []
    monkeypatch.setattr(B.log, "info", lambda ev, **kw: events.append((ev, kw)))
    return B, ib, cfg, events


def test_just_in_time_unpark_never_sells_below_the_floor(monkeypatch):
    B, ib, cfg, events = _jit(monkeypatch, shares=4308, price=150.9, cash=10_000.0)
    ok = B._unpark_yield(ib, cfg, 100_000.0, settle_ccy="EUR", reserve_floor=694_000.0)
    assert ib.orders == [] and ok is False            # EUR buy, park is the funding path → skip, no margin
    assert any(ev == "portfolio_unpark_blocked_reserve_floor" for ev, _ in events)


def test_just_in_time_unpark_is_capped_at_the_floor(monkeypatch):
    B, ib, cfg, events = _jit(monkeypatch, shares=6000, price=150.0, cash=10_000.0)
    ok = B._unpark_yield(ib, cfg, 400_000.0, settle_ccy="EUR", reserve_floor=694_000.0)
    assert ok is True and len(ib.orders) == 1
    assert ib.orders[0].totalQuantity == 6000 - 4627     # keeps ceil(694k/150) = 4627 shares parked
    assert any(ev == "portfolio_unpark_capped_reserve_floor" for ev, _ in events)


def test_just_in_time_unpark_reads_the_floor_from_state_when_not_given(monkeypatch):
    B, ib, cfg, events = _jit(monkeypatch, shares=4308, price=150.9, cash=10_000.0)
    monkeypatch.setattr(B, "_reserve_floor_from_state", lambda: 694_000.0)
    assert B._unpark_yield(ib, cfg, 100_000.0, settle_ccy="EUR") is False and ib.orders == []
    monkeypatch.setattr(B, "_reserve_floor_from_state", lambda: 0.0)
    assert B._unpark_yield(ib, cfg, 100_000.0, settle_ccy="EUR") is True and len(ib.orders) == 1
