#!/usr/bin/env python3
"""Scottish Looser pre-flight (READ-ONLY, no orders): connects with the Scottish client id,
prints the accounts under the login, the configured account's numbers, a SPY quote, and a what-if
margin preview for a 1-share SPY buy on that account — proving the account exists, is funded and
accepts orders through this login. Run: .venv/bin/python scripts/scottish_probe.py"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.config import get_settings
from src.core.logger import setup_logging
from src.scottish.broker import ScottishBroker
from src.scottish.config import account_clash


def main() -> int:
    s = get_settings()
    cfg = s.scottish
    setup_logging("WARNING", log_file="scottish-probe.log")
    print(f"scottish: enabled={cfg.enabled} account={cfg.account or '(empty)'} client_id={cfg.client_id} port={cfg.port} dry_run={cfg.dry_run}")
    print(f"rails: per-position {cfg.rails.per_position_max_loss_pct:.0%}, day {cfg.rails.daily_loss_halt_pct:.0%}, drawdown {cfg.rails.drawdown_halt_pct:.0%}")
    if account_clash(cfg, s.ibkr.account):
        print("FATAL: scottish.account equals the options account"); return 3
    b = ScottishBroker(cfg)
    if not b.port_open():
        print(f"gateway {cfg.host}:{cfg.port} not reachable"); return 1
    ib = b.connect(max_retries=1)
    managed = b.managed_accounts()
    print(f"accounts under this login: {managed}")
    if not cfg.account:
        print("scottish.account is empty — set it to the NEW account id (one of the list above that is not the options account)")
        b.disconnect(); return 2
    if cfg.account not in managed:
        print(f"account {cfg.account} is NOT under this login"); b.disconnect(); return 2
    n = b.account_numbers()
    print(f"{cfg.account}: NLV {n.nlv:,.2f} {n.currency} · cash {n.cash:,.2f} · BP {n.buying_power:,.2f} · maint {n.maint_margin:,.2f} · excess liq {n.excess_liquidity:,.2f}")
    print(f"positions: {[(h.key, h.quantity) for h in b.holdings()] or 'flat'}")
    print(f"open orders: {b.open_orders() or 'none'}")
    q = b.snapshot_quote(b._contract("SPY"))
    print(f"SPY quote: bid {q.bid} ask {q.ask} last {q.last}")
    try:
        from ib_insync import LimitOrder, Stock
        c = Stock("SPY", "SMART", "USD")
        with b.lock:
            ib.qualifyContracts(c)
            o = LimitOrder("BUY", 1, round((q.ask or q.last or 600) * 0.9, 2)); o.account = cfg.account
            st = ib.whatIfOrder(c, o)
        print(f"what-if BUY 1 SPY on {cfg.account}: init margin {getattr(st, 'initMarginChange', '?')} · maint {getattr(st, 'maintMarginChange', '?')} · commission {getattr(st, 'commission', '?')}")
    except Exception as e:
        print(f"what-if failed: {e}")
    vix = b.index_level("VIX")
    print(f"VIX: {vix}")
    b.disconnect()
    print("probe OK — nothing was sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
