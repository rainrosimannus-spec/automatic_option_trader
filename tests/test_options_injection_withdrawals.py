"""2026-12-09: money deposited to the options (master) account and moved on to the Scottish
partition must net to zero in the options Total Invested ledger — the options Flex sync has to
read withdrawals, not deposits only."""
from types import SimpleNamespace as NS

import src.portfolio.capital_injections as ci


def test_options_sync_includes_withdrawals(monkeypatch):
    seen = {}

    def fake_sync(**kw):
        seen.update(kw); return 2

    monkeypatch.setattr(ci, "sync_injections_from_ibkr", fake_sync)
    import src.core.config as cfgmod
    monkeypatch.setattr(cfgmod, "get_settings", lambda: NS(ibkr=NS(
        account="U111", flex_token="tok", flex_query_id="q1")))
    assert ci.sync_options_injections_from_ibkr() == 2
    assert seen == {"account_id": "U111", "flex_token": "tok", "flex_query_id": "q1",
                    "include_withdrawals": True}


_XML = """<FlexQueryResponse><FlexStatements><FlexStatement accountId="U111">
<CashTransactions>
<CashTransaction type="Deposits/Withdrawals" currency="EUR" amount="10000" settleDate="20261208"
  description="ELECTRONIC FUND TRANSFER" transactionID="1"/>
<CashTransaction type="Deposits/Withdrawals" currency="EUR" amount="-10000" settleDate="20261209"
  description="INTERNAL TRANSFER TO U999" transactionID="2"/>
<CashTransaction type="Broker Interest Received" currency="USD" amount="12.5" settleDate="20261209"
  transactionID="3"/>
</CashTransactions></FlexStatement></FlexStatements></FlexQueryResponse>"""


def test_pass_through_nets_to_zero_with_withdrawals():
    rows = ci.parse_deposits_from_flex(_XML, include_withdrawals=True)
    assert [(r["date"], r["amount_original"]) for r in rows] == [
        ("2026-12-08", 10000.0), ("2026-12-09", -10000.0)]
    assert sum(r["amount_original"] for r in rows) == 0


def test_deposits_only_would_overstate():
    rows = ci.parse_deposits_from_flex(_XML, include_withdrawals=False)
    assert [r["amount_original"] for r in rows] == [10000.0]


def test_rows_of_another_account_under_the_same_login_are_dropped():
    """2026-12-14 (Rain): the options login's Flex statement carried the 10,000 EUR wired straight into the
    Scottish partition; the sync tagged it as an options deposit (Total Invested 220k -> 230k)."""
    from src.portfolio.capital_injections import parse_deposits_from_flex
    xml = """<FlexQueryResponse><FlexStatements>
<FlexStatement accountId="U111"><CashTransactions>
<CashTransaction accountId="U111" type="Deposits/Withdrawals" currency="EUR" amount="100000" settleDate="20260625" description="WIRE" transactionID="10"/>
</CashTransactions></FlexStatement>
<FlexStatement accountId="U999"><CashTransactions>
<CashTransaction accountId="U999" type="Deposits/Withdrawals" currency="EUR" amount="10000" settleDate="20261209" description="WIRE" transactionID="11"/>
<CashTransaction type="Deposits/Withdrawals" currency="EUR" amount="5000" settleDate="20261210" description="WIRE no row account" transactionID="12"/>
</CashTransactions></FlexStatement>
</FlexStatements></FlexQueryResponse>"""
    mine = parse_deposits_from_flex(xml, include_withdrawals=True, account_id="U111")
    assert [r["transaction_id"] for r in mine] == ["10"]                       # the sub-account's rows (own or statement-level id) are dropped
    theirs = parse_deposits_from_flex(xml, include_withdrawals=True, account_id="U999")
    assert [r["transaction_id"] for r in theirs] == ["11", "12"]
    everything = parse_deposits_from_flex(xml, include_withdrawals=True)         # no account filter = the old behaviour
    assert len(everything) == 3
