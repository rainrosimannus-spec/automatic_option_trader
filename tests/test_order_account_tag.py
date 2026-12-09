"""2026-12-09: IBKR rejects an order without Order.account on a login with more than one account
(the Scottish Looser partition joins the options login). Every options-side order and what-if must
carry settings.ibkr.account; a caller that sets its own account wins; unset account = no wrapper."""
from types import SimpleNamespace as NS

import src.broker.connection as conn


class _FakeIB:
    def __init__(self):
        self.placed, self.whatifs = [], []

    def placeOrder(self, contract, order):
        self.placed.append(order); return "trade"

    def whatIfOrder(self, contract, order):
        self.whatifs.append(order); return "state"


def test_untagged_orders_get_our_account():
    ib = _FakeIB()
    conn._install_order_account_tag(ib, "U111")
    o = NS(account="")
    assert ib.placeOrder("c", o) == "trade" and o.account == "U111"
    w = NS(account="")
    assert ib.whatIfOrder("c", w) == "state" and w.account == "U111"
    assert ib.placed == [o] and ib.whatifs == [w]


def test_explicit_account_is_kept():
    ib = _FakeIB()
    conn._install_order_account_tag(ib, "U111")
    o = NS(account="U999")
    ib.placeOrder("c", o)
    assert o.account == "U999"


def test_unset_account_installs_nothing_and_second_install_is_noop():
    ib = _FakeIB()
    orig = ib.placeOrder
    conn._install_order_account_tag(ib, "")
    assert ib.placeOrder == orig
    conn._install_order_account_tag(ib, "U111")
    first = ib.placeOrder
    conn._install_order_account_tag(ib, "U222")        # must not re-wrap or change the account
    assert ib.placeOrder is first
    o = NS(account="")
    ib.placeOrder("c", o)
    assert o.account == "U111"


def test_live_settings_name_the_options_account():
    import yaml
    acct = (yaml.safe_load(open("config/settings.yaml"))["ibkr"].get("account") or "").strip()
    assert acct.startswith("U") and len(acct) >= 8
