"""/portfolio Holdings card sub-line: realised P&L from stock sales, average-cost basis, base currency."""
from datetime import datetime
from types import SimpleNamespace as NS

from src.web.routes.portfolio import summarise_stock_sales


def _t(i, action, symbol, shares, amount, ccy="USD", commission=0.0, day=1):
    return NS(id=i, action=action, symbol=symbol, shares=shares, amount=amount, currency=ccy,
              commission=commission, created_at=datetime(2026, 10, day))


def test_full_liquidation_equals_proceeds_minus_cost_in_base():
    rates = {"EUR": 1.0, "USD": 0.5, "JPY": 0.01}
    rows = [_t(1, "buy", "UNP", 100, 10000.0, "USD", 1.0),        # cost 10001 USD
            _t(2, "buy", "UNP", 100, 12000.0, "USD", 1.0),        # cost 12001 → avg 110.01
            _t(3, "sell", "UNP", 200, 25000.0, "USD", 2.0, day=5),  # 25000 − 2 − 22002 = +2996 USD = +1498 EUR
            _t(4, "buy", "6920", 700, 28_000_000.0, "JPY", 0.0),
            _t(5, "sell", "6920", 700, 28_665_000.0, "JPY", 22_932.0, day=6),  # +642,068 JPY = +6420.68 EUR
            _t(6, "sell", "XEON", 1000, 150_000.0, "EUR", 5.0, day=7)]   # park: excluded
    out = summarise_stock_sales(rows, rates, "EUR", park_symbol="XEON")
    assert abs(out["realized"] - (1498.0 + 6420.68)) < 1e-6
    assert out["sells"] == 2 and out["names"] == 2 and out["unmatched"] == 0
    assert abs(out["proceeds"] - (12500.0 + 286_650.0)) < 1e-6


def test_partial_sale_uses_average_cost_at_sale_time_and_order_is_by_date():
    rates = {"EUR": 1.0}
    rows = [_t(3, "sell", "NU", 50, 1500.0, "EUR", 0.0, day=3),   # listed first, happens last
            _t(1, "buy", "NU", 100, 1000.0, "EUR", 0.0, day=1),   # avg 10
            _t(2, "buy", "NU", 100, 3000.0, "EUR", 0.0, day=2)]   # avg 20
    out = summarise_stock_sales(rows, rates, "EUR")
    assert out["realized"] == 1500.0 - 50 * 20.0 == 500.0
    assert out["sells"] == 1 and out["unmatched"] == 0


def test_sale_without_recorded_buys_counts_zero_not_a_gain():
    out = summarise_stock_sales([_t(1, "sell", "GHOST", 10, 999.0, "EUR")], {"EUR": 1.0}, "EUR")
    assert out["realized"] == 0.0 and out["unmatched"] == 1 and out["sells"] == 1
    empty = summarise_stock_sales([], {"EUR": 1.0}, "EUR")
    assert empty["sells"] == 0 and empty["realized"] == 0.0
