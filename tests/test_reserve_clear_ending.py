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


# ── 4. staging: the next leg is liquid, whatever the hour ────────────────────────────────────────
SCHED = [1 / 3, 1.0, 1.0]
R = 1_041_000.0


def test_next_leg_fraction_walks_the_schedule():
    assert cmp.next_leg_fraction(0, SCHED) == pytest.approx(1 / 3)
    assert cmp.next_leg_fraction(1, SCHED) == pytest.approx(2 / 3)
    assert cmp.next_leg_fraction(2, SCHED) == 0.0
    assert cmp.next_leg_fraction(3, SCHED) == 0.0


def test_staging_and_park_floor_before_and_after_the_first_tranche():
    assert cmp.reserve_staging(R, 0, SCHED) == pytest.approx(R / 3)          # first third liquid
    assert cmp.park_floor(R, 0, SCHED) == pytest.approx(2 * R / 3)           # the rest may stay in XEON
    assert cmp.reserve_staging(R, 1, SCHED) == pytest.approx(2 * R / 3)      # the rest is the next leg
    assert cmp.park_floor(R, 1, SCHED) == 0.0                                 # nothing beyond it
    assert cmp.reserve_staging(R, 2, SCHED) == 0.0 and cmp.park_floor(R, 2, SCHED) == 0.0
    assert cmp.reserve_staging(R, 0, SCHED, enabled=False) == 0.0
    assert cmp.park_floor(R, 0, SCHED, unreleased=R * 0.8, staging_enabled=False) == pytest.approx(R * 0.8)


def test_protected_liquid_is_the_unparked_part_of_the_ring_fence():
    assert cmp.protected_liquid(827_000.0, 650_000.0) == pytest.approx(177_000.0)
    assert cmp.protected_liquid(827_000.0, 900_000.0) == 0.0
    assert cmp.protected_liquid(0.0, 650_000.0) == 0.0


def test_us_hours_crash_can_spend_the_staged_leg_but_never_the_protected_cash():
    # Xetra shut: the park counts for nothing. Liquid above the buffer is 400k, of which 300k is the
    # un-released reserve sitting in cash → only 100k is the scan's to spend.
    assert cmp.fundable_cash(400_000.0, 650_000.0, park_open=False, unreleased=950_000.0,
                             protected_liquid=300_000.0) == pytest.approx(100_000.0)
    # Tranche fired, the staged third is released (protected 0): the whole 400k is spendable at once.
    assert cmp.fundable_cash(400_000.0, 650_000.0, park_open=False, unreleased=650_000.0,
                             protected_liquid=0.0) == pytest.approx(400_000.0)
    # Old call shape still works (protected defaults to 0).
    assert cmp.fundable_cash(100_000.0, 0.0, False, 0.0) == 100_000.0


def test_tranches_rearm_on_a_new_high_and_not_before():
    st = cmp.ReserveState(781.28, 1)
    still, dd = cmp.reserve_update(st, 740.0, (0.10, 0.20, 0.30))
    assert still.tranches_fired == 1 and dd == pytest.approx((781.28 - 740) / 781.28)
    fresh, dd = cmp.reserve_update(st, 790.0, (0.10, 0.20, 0.30))
    assert fresh.tranches_fired == 0 and fresh.peak == 790.0 and dd == 0.0
    kept, _ = cmp.reserve_update(st, 790.0, (0.10, 0.20, 0.30), rearm_on_new_high=False)
    assert kept.tranches_fired == 1 and kept.peak == 790.0
    deeper, _ = cmp.reserve_update(cmp.ReserveState(781.28, 1), 600.0, (0.10, 0.20, 0.30))
    assert deeper.tranches_fired == 2                     # -23%: second leg fires inside the cycle


def test_parker_keeps_the_staged_leg_liquid(monkeypatch):
    # No tranche fired: runway = buffer 322k + budget 100k + staged third 347k = 769k. Cash 500k is
    # short by 269k; the park (900k) may be sold down to the 694k floor → 206k restored, not 269k.
    b, sells, events = _parker(monkeypatch, cash=500_000.0)
    b._park_compounder_excess(NLV, 0.0, day_budget=100_000.0, crash_active=False,
                              parked=900_000.0, reserve_floor=694_000.0, staging=347_000.0)
    assert len(sells) == 1 and sells[0][0] == pytest.approx(500_000.0 + 206_000.0)


def test_parker_does_not_park_the_staged_leg(monkeypatch):
    import src.portfolio.buyer as B
    b, sells, events = _parker(monkeypatch, cash=760_000.0)
    parked = []
    b._park_cash = lambda amount: parked.append(amount)
    # runway 322k + 100k + 347k = 769k > cash → nothing to park, and the 9k gap is under park_min.
    b._park_compounder_excess(NLV, 0.0, day_budget=100_000.0, crash_active=False,
                              parked=694_000.0, reserve_floor=694_000.0, staging=347_000.0)
    assert parked == [] and sells == []
