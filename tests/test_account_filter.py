"""2026-12-05 (Scottish Looser, Phase 0): a second account under the options login makes
ib.accountValues() / ib.positions() carry BOTH books (ib_insync subscribes updates for every
managed account). Every reader on the options side must keep only settings.ibkr.account."""
from contextlib import contextmanager
from types import SimpleNamespace as NS

import src.broker.account as acct
import src.broker.orders as orders


def _vals():
    return [NS(account="U111", tag="NetLiquidation", value="200000", currency="BASE"),
            NS(account="U999", tag="NetLiquidation", value="10000", currency="BASE"),
            NS(account="U999", tag="CashBalance", value="10000", currency="USD"),
            NS(account="U111", tag="CashBalance", value="50000", currency="USD"),
            NS(account="", tag="ExchangeRate", value="1.0", currency="USD")]   # no account → kept


def test_own_values_keeps_only_our_account(monkeypatch):
    monkeypatch.setattr(acct, "own_account_id", lambda: "U111")
    kept = acct.own_values(_vals())
    assert {v.account for v in kept} == {"U111", ""}
    assert all(v.value != "10000" for v in kept)


def test_unset_account_keeps_everything(monkeypatch):
    monkeypatch.setattr(acct, "own_account_id", lambda: "")
    assert len(acct.own_values(_vals())) == 5


def test_own_positions(monkeypatch):
    monkeypatch.setattr(acct, "own_account_id", lambda: "U111")
    ps = [NS(account="U111", position=-1), NS(account="U999", position=-3), NS(position=2)]
    assert [p.position for p in acct.own_positions(ps)] == [-1, 2]


def test_get_account_summary_reads_our_nlv_not_the_other_accounts(monkeypatch):
    @contextmanager
    def _lock():
        yield
    fake_ib = NS(accountValues=lambda: _vals(), reqAccountUpdates=lambda *a: None, sleep=lambda s: None)
    monkeypatch.setattr(acct, "get_ib", lambda: fake_ib)
    monkeypatch.setattr(acct, "get_ib_lock", _lock)
    monkeypatch.setattr(acct, "usd_per_base", lambda: 1.0)
    monkeypatch.setattr(acct, "own_account_id", lambda: "U111")
    s = acct.get_account_summary()
    assert s.net_liquidation == 200000.0 and s.cash_balance == 50000.0
    monkeypatch.setattr(acct, "own_account_id", lambda: "U999")
    s2 = acct.get_account_summary()
    assert s2.net_liquidation == 10000.0


def test_verify_short_position_ignores_the_other_account(monkeypatch):
    c = NS(symbol="XSP", right="P", strike=700.0, lastTradeDateOrContractMonth="20261208", secType="OPT")
    other = NS(account="U999", contract=c, position=-3)
    monkeypatch.setattr(orders, "get_ib", lambda: NS(positions=lambda: [other]))
    monkeypatch.setattr(acct, "own_account_id", lambda: "U111")
    assert orders._verify_short_position("XSP", "20261208", 700.0, "P", 1) is False
    mine = NS(account="U111", contract=c, position=-1)
    monkeypatch.setattr(orders, "get_ib", lambda: NS(positions=lambda: [other, mine]))
    assert orders._verify_short_position("XSP", "20261208", 700.0, "P", 1) is True
