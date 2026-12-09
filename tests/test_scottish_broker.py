"""Account isolation at the broker: reads keep only the Scottish account, orders carry it."""
from types import SimpleNamespace as NS

from src.scottish.broker import ScottishBroker, parse_account_values
from src.scottish.config import ScottishConfig


def av(tag, value, currency="BASE", account="U_SCOT"):
    return NS(tag=tag, value=value, currency=currency, account=account)


def test_parse_account_values_prefers_base_and_keeps_negative_pnl():
    vals = [av("NetLiquidation", "10000"), av("NetLiquidation", "9000", "USD"), av("TotalCashValue", "8000"),
            av("UnrealizedPnL", "-250"), av("RealizedPnL", "-40"), av("BuyingPower", "9500"), av("MaintMarginReq", "nan")]
    n = parse_account_values(vals)
    assert n.nlv == 10000 and n.cash == 8000 and n.unrealized == -250 and n.realized_day == -40
    assert n.buying_power == 9500 and n.maint_margin == 0.0 and n.currency == "USD"


class FakeIB:
    def __init__(self):
        self.placed = []
        self._vals = [av("NetLiquidation", "200000", account="U_OPTIONS"), av("NetLiquidation", "10000", account="U_SCOT")]
        self._pos = [NS(account="U_OPTIONS", position=100, avgCost=280.0, contract=NS(conId=1, symbol="THC", secType="STK")),
                     NS(account="U_SCOT", position=5, avgCost=600.0, contract=NS(conId=2, symbol="SPY", secType="STK")),
                     NS(account="U_SCOT", position=-1, avgCost=210.0, contract=NS(conId=3, symbol="AAPL", secType="OPT", right="P",
                                                                                  strike=190.0, lastTradeDateOrContractMonth="20261219"))]
    def isConnected(self): return True
    def accountValues(self): return self._vals
    def positions(self): return self._pos
    def portfolio(self): return [NS(account="U_SCOT", contract=NS(conId=2), marketPrice=605.0, averageCost=600.0),
                                 NS(account="U_SCOT", contract=NS(conId=3), marketPrice=1.5, averageCost=210.0)]
    def openTrades(self): return [NS(order=NS(orderId=7, account="U_OPTIONS", action="SELL", totalQuantity=1, lmtPrice=1.0),
                                     contract=NS(symbol="MSFT", secType="OPT", right="P", strike=437.5, lastTradeDateOrContractMonth="20261207"),
                                     orderStatus=NS(status="Submitted", filled=0)),
                                  NS(order=NS(orderId=8, account="U_SCOT", action="BUY", totalQuantity=2, lmtPrice=600.0),
                                     contract=NS(symbol="SPY", secType="STK", right="", strike=0, lastTradeDateOrContractMonth=""),
                                     orderStatus=NS(status="Submitted", filled=0))]
    def qualifyContracts(self, *cs):
        for c in cs: c.conId = 99
        return list(cs)
    def reqContractDetails(self, c):
        return [NS(stockType="ETF" if c.symbol in ("SPY", "QQQ") else "COMMON")]
    def placeOrder(self, contract, order):
        self.placed.append((contract, order))
        return NS(order=order, contract=contract, orderStatus=NS(status="Submitted", filled=0, avgFillPrice=0.0), log=[], fills=[])
    def sleep(self, s): return True


def make():
    b = ScottishBroker(ScottishConfig(account="U_SCOT", enabled=True))
    b.ib = FakeIB()
    return b


def test_reads_keep_only_the_scottish_account():
    b = make()
    assert b.account_numbers().nlv == 10000
    h = {x.key: x for x in b.holdings()}
    assert set(h) == {"SPY", "AAPL 20261219 P 190"}
    assert h["SPY"].mark == 605.0 and h["AAPL 20261219 P 190"].avg_cost == 2.10   # per-contract 210 → 2.10
    oo = b.open_orders()
    assert [o["order_id"] for o in oo] == [8]


def test_orders_are_stamped_with_the_account_and_refused_without_one():
    b = make()
    t = b.place_limit("MSFT", "BUY", 2, 600.123)
    c, o = b.ib.placed[-1]
    assert o.account == "U_SCOT" and o.lmtPrice == 600.12 and o.tif == "DAY" and o.outsideRth is False
    assert c.symbol == "MSFT" and t is not None
    t = b.place_limit("AAPL", "BUY", 1, 1.0, sec_type="OPT", right="P", strike=180.0, expiry="20261219")
    c, o = b.ib.placed[-1]
    assert c.secType == "OPT" and c.strike == 180.0 and c.right == "P" and c.multiplier == "100" and o.account == "U_SCOT"
    b2 = ScottishBroker(ScottishConfig(account=""))
    b2.ib = FakeIB()
    try:
        b2.place_limit("MSFT", "BUY", 1, 600.0)
        assert False, "must refuse without an account"
    except RuntimeError as e:
        assert "account is empty" in str(e)


def test_etf_shares_are_refused_before_the_gateway_but_options_on_them_pass():
    """2026-12-09: MiFID retail — US ETF shares have no KID, the gateway rejects the buy (Error 201)."""
    b = make()
    assert b.place_limit("SPY", "BUY", 1, 600.0) is None
    assert "ETF" in b.last_reject_reason and "PRIIPs" in b.last_reject_reason
    assert b.ib.placed == []
    assert b.place_limit("SPY", "BUY", 1, 2.5, sec_type="OPT", right="P", strike=580.0, expiry="20261219") is not None
    assert b.place_limit("MSFT", "BUY", 1, 400.0) is not None
    assert b.place_limit("SPY", "SELL", 1, 600.0) is not None          # closing a (legacy) ETF position is allowed
    assert len(b.ib.placed) == 3


def test_brain_prompt_states_the_etf_rule():
    from src.scottish.brain import SYSTEM_PROMPT
    assert "ETF SHARES" in SYSTEM_PROMPT and "PRIIPs" in SYSTEM_PROMPT and "options on those ETFs are fine" in SYSTEM_PROMPT


# ── 2026-12-09: quotes over a read-only connection to the options gateway, orders on the trading one ──
class FakeMD(FakeIB):
    def __init__(self):
        super().__init__()
        self.ticks = []
    def reqMarketDataType(self, t): self.mdt = t
    def reqMktData(self, c, *a):
        self.ticks.append(c.symbol)
        return NS(bid=100.0, ask=100.2, last=100.1, close=99.0)
    def cancelMktData(self, c): pass


def _split_broker():
    cfg = ScottishConfig(account="U_SCOT", enabled=True, port=4003, quotes_port=4002, quotes_client_id=22)
    b = ScottishBroker(cfg)
    b.ib = FakeIB(); b.md = FakeMD()
    return b


def test_quotes_come_from_the_read_only_connection_and_orders_from_the_trading_one():
    b = _split_broker()
    assert b.quotes_split() and b.quotes_connected()
    q = b.snapshot_quote(b._contract("MSFT"))
    assert q.bid == 100.0 and q.ask == 100.2 and b.md.ticks == ["MSFT"]
    t = b.place_limit("MSFT", "BUY", 1, 100.1)
    assert t is not None and len(b.ib.placed) == 1 and getattr(b.md, "placed", []) == []


def test_quote_connection_down_falls_back_to_the_trading_connection():
    b = _split_broker()
    b.md = None
    b._md_last_try = 10 ** 12          # no reconnect attempt inside the test
    class TradingWithQuotes(FakeMD): pass
    b.ib = TradingWithQuotes()
    q = b.snapshot_quote(b._contract("AAPL"))
    assert q.last == 100.1 and b.ib.ticks == ["AAPL"]


def test_single_connection_when_quotes_port_unset():
    b = ScottishBroker(ScottishConfig(account="U_SCOT", enabled=True, port=4003, quotes_port=0))
    b.ib = FakeMD()
    assert not b.quotes_split()
    ib, lock, live = b._data()
    assert ib is b.ib and lock is b.lock


def test_disconnect_closes_both():
    b = _split_broker()
    closed = []
    b.ib.disconnect = lambda: closed.append("ib"); b.md.disconnect = lambda: closed.append("md")
    b.disconnect()
    assert sorted(closed) == ["ib", "md"]


def test_live_yaml_points_quotes_at_the_options_gateway_and_trading_at_its_own():
    import yaml
    y = yaml.safe_load(open("config/settings.yaml"))
    sc, opt = y["scottish"], y["ibkr"]
    assert sc["quotes_port"] == opt["port"] and sc["port"] != opt["port"]
    assert sc["quotes_client_id"] not in (opt["client_id"], sc["client_id"])
