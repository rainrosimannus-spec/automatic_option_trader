"""Fail-closed funding guarantees for the compounder buy path (audit fix #2).

_ensure_currency_funding (FX leg) and _unpark_yield (SGOV unpark) must return False when the
AUTHORITATIVE funding path for a buy could not be satisfied, so the caller skips the order rather
than silently opening a margin loan. No-op / already-funded cases must return True (don't block)."""
from types import SimpleNamespace

import pytest

from src.portfolio import buyer as _buyer
from src.portfolio.buyer import _ensure_currency_funding, _unpark_yield


@pytest.fixture(autouse=True)
def no_live_reserve_floor(monkeypatch):
    """_unpark_yield falls back to the LIVE compounder_reserve_floor in trades.db when no floor is passed
    (e1e12d5). These tests pre-date the floor and model an unprotected park; pin it to 0 so they do not
    depend on whatever the last real scan ring-fenced (2026-12-07: 708k after the re-arm → 8 failures)."""
    monkeypatch.setattr(_buyer, "_reserve_floor_from_state", lambda: 0.0)


@pytest.fixture
def park_open(monkeypatch):
    """Pin the park ETF's venue OPEN.

    _unpark_yield refuses to place a sell into a closed venue (a sell that cannot fill frees no cash,
    and unattended retries queued 20 orders that all filled at the next open). Without pinning, every
    unpark test below would pass or fail depending on the wall-clock hour it happened to run at."""
    monkeypatch.setattr(_buyer, "_market_open", lambda ccy: True)


@pytest.fixture
def park_closed(monkeypatch):
    monkeypatch.setattr(_buyer, "_market_open", lambda ccy: False)


class _OrderStatus:
    def __init__(self, status, filled):
        self.status = status
        self.filled = filled


class _Trade:
    def __init__(self, status="Filled", filled=None):
        self.orderStatus = _OrderStatus(status, filled)
        self.order = SimpleNamespace()


class _FxTicker:
    """Minimal ib_insync Ticker stand-in for the FX-rate snapshot."""
    def __init__(self, rate):
        self._rate = rate
        self.last = float("nan")
        self.close = float("nan")

    def midpoint(self):
        return self._rate

    def marketPrice(self):
        return self._rate


class _Bar:
    def __init__(self, close):
        self.close = close


class _Val:
    def __init__(self, tag, currency, value):
        self.tag, self.currency, self.value = tag, currency, value


class _Pos:
    def __init__(self, symbol, position):
        self.contract = SimpleNamespace(symbol=symbol)
        self.position = position


class _DelayedTrade:
    """Order that stays 'Submitted' for `polls` event-loop turns, then fills — the real behaviour of
    a market sell whose fill callback lands a beat after placeOrder returns."""
    def __init__(self, qty, polls):
        self._qty, self._left = qty, polls
        self.orderStatus = _OrderStatus("Submitted", 0.0)
        self.order = SimpleNamespace()

    def tick(self):
        self._left -= 1
        if self._left <= 0:
            self.orderStatus.status = "Filled"
            self.orderStatus.filled = self._qty


class FakeIB:
    """Configurable IB stub. fill_status drives the placed order's resulting status."""
    def __init__(self, cash=None, sgov_shares=0, sgov_price=100.0, fill_status="Filled",
                 fx_rate=1.0, fill_after_polls=0):
        self._cash = cash or []                       # list of (tag, ccy, value)
        self._sgov_shares = sgov_shares
        self._sgov_price = sgov_price
        self._fill_status = fill_status
        self._fx_rate = fx_rate                       # ccy-per-base for the FX-rate snapshot
        self._fill_after_polls = fill_after_polls     # >0 → order fills only after N ib.sleep() turns
        self._live = []                               # delayed trades awaiting their fill
        self.orders_placed = 0
        self.orders_cancelled = 0
        self.polls = 0

    def accountValues(self):
        return [_Val(t, c, v) for (t, c, v) in self._cash]

    def positions(self):
        return [_Pos("SGOV", self._sgov_shares)] if self._sgov_shares else []

    def qualifyContracts(self, *a, **k):
        # The funding path qualifies the canonical FX pair and checks conId — stamp one so the
        # first-tried (base-first) direction resolves, mirroring IBKR's single-direction pairs.
        for c in a:
            try:
                c.conId = 1
            except Exception:
                pass
        return list(a)

    def reqMktData(self, *a, **k):
        return _FxTicker(self._fx_rate)

    def cancelMktData(self, *a, **k):
        return None

    def cancelOrder(self, *a, **k):
        self.orders_cancelled += 1
        return None

    def reqHistoricalData(self, *a, **k):
        return [_Bar(self._sgov_price)]

    def placeOrder(self, contract, order):
        self.orders_placed += 1
        if self._fill_after_polls:
            t = _DelayedTrade(order.totalQuantity, self._fill_after_polls)
            self._live.append(t)
            return t
        filled = order.totalQuantity if self._fill_status == "Filled" else 0.0
        return _Trade(self._fill_status, filled)

    def sleep(self, *a, **k):
        self.polls += 1
        for t in self._live:
            t.tick()
        return None


def _cfg(**over):
    base = dict(cash_yield_enabled=True, readonly=False,
                cash_yield_symbol="SGOV", cash_yield_currency="USD")
    base.update(over)
    return SimpleNamespace(**base)


# ── _ensure_currency_funding (FX leg) ────────────────────────────────────────────────────

def test_fx_same_currency_is_noop_true():
    ib = FakeIB()
    assert _ensure_currency_funding(ib, "EUR", "EUR", 50_000) is True
    assert ib.orders_placed == 0


def test_fx_already_funded_true_no_order():
    ib = FakeIB(cash=[("CashBalance", "USD", 60_000)])
    assert _ensure_currency_funding(ib, "USD", "EUR", 50_000) is True
    assert ib.orders_placed == 0


def test_fx_submin_shortfall_left_to_loan_true():
    # shortfall 500 < min_convert 1000 → acceptable, proceed without an FX order
    ib = FakeIB(cash=[("CashBalance", "USD", 49_500)])
    assert _ensure_currency_funding(ib, "USD", "EUR", 50_000) is True
    assert ib.orders_placed == 0


# The conversion SELLs the base leg, so the account must actually HOLD those euros — see the
# EUR-liquidity precheck in _ensure_currency_funding. Every test that expects an order to be PLACED
# has to fund that side; a fake declaring only the foreign balance reads as EUR 0 and defers before
# ever reaching placeOrder. (That omission is exactly what left these two red: they predate the
# precheck and asserted the pre-precheck behaviour.)
_EUR_LIQUID = ("CashBalance", "EUR", 200_000)


def test_fx_real_shortfall_filled_true():
    ib = FakeIB(cash=[_EUR_LIQUID, ("CashBalance", "USD", 0)], fill_status="Filled")
    assert _ensure_currency_funding(ib, "USD", "EUR", 50_000) is True
    assert ib.orders_placed == 1


def test_fx_real_shortfall_unfilled_is_fatal_false():
    # FX market order did not fill → would open a USD margin loan → must fail-closed
    ib = FakeIB(cash=[_EUR_LIQUID, ("CashBalance", "USD", 0)], fill_status="Submitted")
    assert _ensure_currency_funding(ib, "USD", "EUR", 50_000) is False
    assert ib.orders_placed == 1


def test_fx_defers_when_the_base_leg_is_not_liquid():
    # THE PRECHECK ITSELF (previously untested): euros all parked in XEON, so SELLing EUR.USD would
    # open a negative EUR balance — IBKR Error 201. Defer fail-closed WITHOUT placing the doomed
    # order, rather than spamming rejects until the park can be unwound.
    ib = FakeIB(cash=[("CashBalance", "EUR", 10_000), ("CashBalance", "USD", 0)],
                fill_status="Filled")
    assert _ensure_currency_funding(ib, "USD", "EUR", 50_000) is False
    assert ib.orders_placed == 0


def test_fx_unreadable_base_balance_does_not_defer():
    # _ccy_cash returns None on a read error — an unreadable balance must not be mistaken for zero,
    # or a transient account-data hiccup would silently halt every foreign buy.
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], fill_status="Filled")
    import src.portfolio.buyer as _b
    _orig = _b._ccy_cash
    _b._ccy_cash = lambda *a, **k: None
    try:
        assert _ensure_currency_funding(ib, "USD", "EUR", 50_000) is True
        assert ib.orders_placed == 1
    finally:
        _b._ccy_cash = _orig


# ── _unpark_yield (SGOV unpark) ──────────────────────────────────────────────────────────

def test_unpark_disabled_true():
    ib = FakeIB(sgov_shares=1000)
    assert _unpark_yield(ib, _cfg(cash_yield_enabled=False), 50_000, settle_ccy="USD") is True
    assert ib.orders_placed == 0


def test_unpark_same_ccy_cash_already_covers_true_no_sell(park_open):
    # USD buy, USD cash already covers → no need to sell SGOV
    ib = FakeIB(cash=[("CashBalance", "USD", 60_000)], sgov_shares=1000)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    assert ib.orders_placed == 0


def test_unpark_same_ccy_short_sell_fills_true(park_open):
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Filled")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    assert ib.orders_placed == 1


def test_unpark_same_ccy_short_sell_unfilled_is_fatal_false(park_open):
    # USD buy funded by SGOV proceeds; the sell didn't fill → would draw USD margin → fail-closed
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Submitted")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is False
    assert ib.orders_placed == 1


def test_unpark_foreign_buy_failure_is_nonfatal_true(park_open):
    # GBP buy: the FX leg is the real funding gate, so an SGOV hiccup must NOT block (best-effort)
    ib = FakeIB(sgov_shares=1000, sgov_price=100.0, fill_status="Submitted")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="GBP") is True


def test_unpark_nothing_parked_true(park_open):
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=0)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    assert ib.orders_placed == 0


# ── park venue closed: never place a sell that cannot fill ───────────────────────────────
# Regression: 2026-07-10. Foreign buys retried every ~30s all through the Asian session, each one
# firing an unattended MarketOrder SELL into a shut Xetra. Twenty queued and every one filled at the
# 07:00 UTC open — 7,394 XEON shares (~€1.1M) liquidated for buys that never happened, then re-parked
# an hour later. A sell into a closed venue frees no cash for the buy that asked for it, so don't.

def test_unpark_closed_venue_places_nothing_foreign_buy(park_closed):
    ib = FakeIB(cash=[("CashBalance", "EUR", 3_500)], sgov_shares=1000, sgov_price=100.0)
    # foreign buy → non-fatal, caller proceeds to the FX gate (which fails cleanly on its own)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="GBP") is True
    assert ib.orders_placed == 0


def test_unpark_closed_venue_does_not_block_an_already_funded_buy(park_closed):
    """Cash-first wins over the venue gate: a buy that needs no sale must not be skipped just
    because the park is shut. The closed-venue check sits after the cash-sufficiency return."""
    ib = FakeIB(cash=[("CashBalance", "USD", 60_000)], sgov_shares=1000)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    assert ib.orders_placed == 0


def test_unpark_closed_venue_nothing_parked_does_not_block(park_closed):
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=0)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True


def test_unpark_closed_venue_same_ccy_is_fatal(park_closed):
    # USD buy funded by the park's proceeds, park shut → must fail-closed, not draw margin
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000, sgov_price=100.0)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is False
    assert ib.orders_placed == 0


def test_unpark_closed_venue_retries_never_accumulate(park_closed):
    """The actual failure mode: 18 executor retries -> 18 resting sells. Must stay at zero."""
    ib = FakeIB(cash=[("CashBalance", "EUR", 3_500)], sgov_shares=71_098, sgov_price=149.66)
    for _ in range(18):
        _unpark_yield(ib, _cfg(), 10_912_573.0, settle_ccy="JPY")   # ¥10.9M, the real 4385 notional
    assert ib.orders_placed == 0


def test_unpark_unfilled_sell_is_cancelled(park_open):
    """An unfilled sell must not be left resting — it would fill later against a dead buy."""
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Submitted")
    _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD")
    assert ib.orders_placed == 1
    assert ib.orders_cancelled == 1


def test_unpark_waits_for_a_late_fill_instead_of_cancelling(park_open):
    """Regression 2026-07-10: the sell was judged after ~2s and cancelled while still 'Submitted'.
    Live, the market sell was seconds from trading — so the un-park raised nothing on three
    consecutive scans and the EUR runway never refilled. Poll; don't cancel a fill in flight."""
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_after_polls=3)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    assert ib.orders_placed == 1
    assert ib.orders_cancelled == 0, "cancelled a sell that was about to fill"
    assert ib.polls >= 3, "returned before the fill could land"


def test_unpark_gives_up_only_after_the_full_wait(park_open):
    """A sell that never trades is still cancelled — but only after the poll window, not at 2s."""
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Submitted")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is False
    assert ib.orders_cancelled == 1
    assert ib.polls >= 10, "gave up too early — this is what killed the live fills"


def test_unpark_terminal_state_is_not_cancelled_again(park_open):
    """An order IBKR already rejected/cancelled must not be cancelled a second time (Error 10148)."""
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Inactive")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is False
    assert ib.orders_cancelled == 0


def test_unpark_filled_sell_is_not_cancelled(park_open):
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Filled")
    _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD")
    assert ib.orders_cancelled == 0


def test_unpark_unreadable_cash_line_fails_closed(park_open, monkeypatch):
    """A transient accountValues() error must not read as 'no cash' and liquidate the park."""
    monkeypatch.setattr(_buyer, "_ccy_cash", lambda ib, ccy: None)
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000, sgov_price=100.0)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is False
    assert ib.orders_placed == 0


# ── caller gate selection (authoritative path by currency) ───────────────────────────────

def _funded(ccy, base, fx_ok, unpark_ok):
    """Mirror of the caller's gate: FX for a foreign buy, unpark for a same-currency buy."""
    return fx_ok if (ccy or "").upper() != (base or "EUR").upper() else unpark_ok


def test_gate_picks_fx_for_foreign_buy():
    # foreign buy is gated by FX, not unpark
    assert _funded("USD", "EUR", fx_ok=False, unpark_ok=True) is False
    assert _funded("USD", "EUR", fx_ok=True, unpark_ok=False) is True


def test_gate_picks_unpark_for_same_currency_buy():
    assert _funded("EUR", "EUR", fx_ok=True, unpark_ok=False) is False
    assert _funded("EUR", "EUR", fx_ok=False, unpark_ok=True) is True


# ── order acknowledgement (the AZN/ASML/NICE/4385 ghost-order signature) ─────────────────

def test_ack_wait_returns_as_soon_as_a_resting_order_is_live():
    """A non-marketable limit is SUPPOSED to rest. Acknowledgement (Submitted), not a fill, ends the
    wait — otherwise every resting buy would burn the whole timeout."""
    ib = FakeIB()
    trade = _Trade("Submitted", 0.0)
    until = _buyer._ORDER_DONE_STATES + ("Submitted", "PreSubmitted")
    status, filled = _buyer._await_order_outcome(ib, trade, 100, timeout=8.0, until=until)
    assert status == "Submitted"
    assert ib.polls == 0, "should not have slept at all — it was already live"


def test_ack_wait_times_out_on_a_ghost_order():
    """PendingSubmit forever = IBKR never took the order. The wait must end, not hang."""
    ib = FakeIB()
    trade = _Trade("PendingSubmit", 0.0)
    until = _buyer._ORDER_DONE_STATES + ("Submitted", "PreSubmitted")
    status, _ = _buyer._await_order_outcome(ib, trade, 100, timeout=4.0, until=until)
    assert status == "PendingSubmit"
    assert ib.polls >= 4


def test_order_ack_fields_expose_perm_id():
    trade = _Trade("PendingSubmit", 0.0)
    trade.orderStatus.permId = 0
    trade.orderStatus.whyHeld = ""
    trade.order = SimpleNamespace(orderId=14325)
    trade.contract = SimpleNamespace(conId=909330, exchange="SMART",
                                     primaryExchange="LSE", tradingClass="SET1")
    f = _buyer._order_ack_fields(trade)
    assert f["perm_id"] == 0          # the tell: IBKR never accepted it
    assert f["order_id"] == 14325
    assert f["route"] == "SMART" and f["primary"] == "LSE"


def test_order_ack_fields_on_an_accepted_order():
    trade = _Trade("Submitted", 0.0)
    trade.orderStatus.permId = 1771057849
    trade.orderStatus.whyHeld = ""
    trade.order = SimpleNamespace(orderId=14574)
    trade.contract = SimpleNamespace(conId=1, exchange="IDEALPRO",
                                     primaryExchange="", tradingClass="")
    assert _buyer._order_ack_fields(trade)["perm_id"] == 1771057849


# ── un-park order type (2026-10-30) ──────────────────────────────────────────────────────
# IBKR rejects IOC on Xetra's ETF segment outright ("The time-in-force IOC is invalid for this
# combination of exchange and security type") and only SIMULATES it on SMART, where it came back
# "Cancelled by System" with nothing sold on 45 of 52 attempts 2026-10-16→30. The sell is now a
# marketable DAY limit and the cancel is confirmed rather than fired and forgotten.

class _RecordingIB(FakeIB):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.placed = []

    def placeOrder(self, contract, order):
        self.placed.append((contract, order))
        return super().placeOrder(contract, order)


def test_unpark_sells_with_a_marketable_day_limit_not_ioc(park_open):
    ib = _RecordingIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000, sgov_price=100.0)
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    (_, order), = ib.placed
    assert order.action == "SELL"
    assert order.orderType == "LMT", "a market IOC is not supported on the park venue"
    assert order.tif == "DAY"
    assert order.lmtPrice == pytest.approx(100.0 * (1 - _buyer._UNPARK_LIMIT_DISCOUNT), abs=0.01)
    assert order.lmtPrice < 100.0, "the limit must be marketable — a cap under the last close"


class _FillsOnCancelIB(FakeIB):
    """The order trades in the gap between our cancel and IBKR's acknowledgement."""
    def cancelOrder(self, order, *a, **k):
        self.orders_cancelled += 1
        self._last.orderStatus.status = "Filled"
        self._last.orderStatus.filled = self._last_qty

    def placeOrder(self, contract, order):
        t = super().placeOrder(contract, order)
        self._last, self._last_qty = t, order.totalQuantity
        return t


def test_unpark_counts_a_fill_that_lands_while_cancelling(park_open):
    """2026-07-28 regression: a fire-and-forget cancel let 755 shares fill unseen and the parker
    bought them back. The cancel is now confirmed, and a fill in that gap is a success."""
    ib = _FillsOnCancelIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                          sgov_price=100.0, fill_status="Submitted")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is True
    assert ib.orders_cancelled == 1


def test_unpark_unconfirmed_cancel_is_reported_and_fatal_for_same_ccy(park_open, monkeypatch):
    events = []
    monkeypatch.setattr(_buyer.log, "error", lambda ev, **kw: events.append(ev))
    ib = FakeIB(cash=[("CashBalance", "USD", 0)], sgov_shares=1000,
                sgov_price=100.0, fill_status="Submitted")
    assert _unpark_yield(ib, _cfg(), 50_000, settle_ccy="USD") is False
    assert ib.orders_cancelled == 1
    assert "portfolio_unpark_cancel_unconfirmed" in events


class _FineTickIB(_RecordingIB):
    """IBKR's raw minTick for XEON is 0.0001; the venue's market rule is 0.005. A limit snapped to
    the raw tick (150.3497) is refused with Error 110 and never exists — 2026-10-30, every attempt."""
    def reqContractDetails(self, *a, **k):
        return [SimpleNamespace(minTick=0.0001, priceMagnifier=1, marketRuleIds="")]


def test_unpark_limit_is_snapped_to_a_cent_not_the_raw_min_tick(park_open):
    ib = _FineTickIB(cash=[("CashBalance", "USD", 0)], sgov_shares=5000, sgov_price=150.65)
    assert _unpark_yield(ib, _cfg(), 300_000, settle_ccy="USD") is True
    (_, order), = ib.placed
    assert order.lmtPrice == round(order.lmtPrice, 2), order.lmtPrice      # on the cent grid
    assert abs(order.lmtPrice - 150.35) < 1e-9                              # 150.65 × 0.998 = 150.3487 → SELL rounds UP
