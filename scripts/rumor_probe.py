#!/usr/bin/env python3
"""Rumor execution pre-flight (READ-ONLY, no orders): connects to the Rumor gateway (rumor.port) with the
PROBE client id, prints the accounts under that login, the configured account's numbers, positions and
open orders, and runs two what-if previews on that account — a 1-share common-stock buy (trading
permission) and a 1-share SPY buy (expected to be blocked: ETF shares, EU PRIIPs — the beta hedge cannot
be SPY shares). Run: .venv/bin/python scripts/rumor_probe.py"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.config import get_settings
from src.core.logger import setup_logging
from src.rumor.broker import RumorBroker


def main() -> int:
    s = get_settings()
    cfg = s.rumor
    setup_logging("WARNING", log_file="rumor-probe.log")
    print(f"rumor: enabled={cfg.enabled} account={cfg.account or '(empty)'} client_id={cfg.client_id} port={cfg.port} dry_run={cfg.dry_run}")
    if not cfg.account.strip():
        print("rumor.account is empty — set it to the NEW sub-account id when IBKR confirms it; until then the engine stays paper")
        return 2
    if cfg.account.strip() in (s.ibkr.account, getattr(getattr(s, "scottish", None), "account", "")):
        print("FATAL: rumor.account equals the options or the Scottish account")
        return 3
    b = RumorBroker(cfg.model_copy(update={"client_id": cfg.probe_client_id}))
    if not b.port_open():
        print(f"gateway {cfg.host}:{cfg.port} not reachable — the Rumor user's gateway is not running")
        return 1
    ib = b.connect(max_retries=1)
    managed = b.managed_accounts()
    print(f"accounts under this login: {managed}")
    if cfg.account not in managed:
        print(f"account {cfg.account} is NOT under this login")
        b.disconnect()
        return 2
    n = b.account_numbers(max_age=0)
    if n:
        print(f"{cfg.account}: NLV {n.nlv:,.2f} {n.currency} · cash {n.cash:,.2f} · BP {n.buying_power:,.2f} · excess liq {n.excess_liquidity:,.2f}")
    print(f"positions: {[(p.symbol, p.quantity) for p in b.positions()] or 'flat'}")
    print(f"open orders: {b.open_orders() or 'none'}")
    from ib_insync import LimitOrder, Stock
    errs: list[tuple[int, str]] = []
    ib.errorEvent += lambda reqId, code, msg, c: errs.append((code, msg))

    def whatif(symbol: str, label: str) -> None:
        before = len(errs)
        try:
            with b.lock:
                c = Stock(symbol, "SMART", "USD")
                if not ib.qualifyContracts(c):
                    print(f"{label}: {symbol} did not qualify")
                    return
                o = LimitOrder("BUY", 1, 1.00)
                o.account = cfg.account
                o.whatIf = True
                ib.whatIfOrder(c, o)
                ib.sleep(1.5)
        except Exception as e:
            print(f"{label}: what-if raised {str(e)[:120]}")
        bad = [(code, msg) for code, msg in errs[before:] if code not in (10349, 399, 10147)]
        print(f"{label} ({symbol}, stockType {b.stock_type(symbol) or '?'}): " + ("OK — no permission error" if not bad else "; ".join(f"Error {c}: {m[:90]}" for c, m in bad)))

    whatif("AAPL", "common-stock buy permission")
    whatif("SPY", "ETF shares (expected blocked: PRIIPs)")
    b.disconnect()
    print("probe done — no orders were placed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
