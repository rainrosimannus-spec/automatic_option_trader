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
    b = ScottishBroker(cfg.model_copy(update={"client_id": cfg.probe_client_id}))  # never client 21: that kicks the live process off the gateway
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
    if b.quotes_split():
        md = b.connect_quotes()
        print(f"quotes: read-only connection to {cfg.quotes_host}:{cfg.quotes_port} client {cfg.quotes_client_id} → {'UP' if md is not None else 'DOWN (falling back to delayed data on the trading login)'}")
    else:
        print("quotes: single connection (quotes_port unset) — this user has no subscriptions, expect delayed data")
    q = b.snapshot_quote(b._contract("SPY"))
    print(f"SPY quote: bid {q.bid} ask {q.ask} last {q.last}  (bid/ask None = delayed data only)")
    print(f"SPY stockType: {b.stock_type('SPY') or '?'} (ETF shares are NOT buyable here — EU PRIIPs/KID; options on them are)")
    # Permission test (2026-12-09): gateway 10.50 answers every what-if with Error 10349 and an empty
    # OrderState, so the margin numbers are useless — but a missing permission still comes back as
    # Error 201 "No Trading Permission". Catch that per what-if.
    from ib_insync import LimitOrder, Option, Stock
    errs: list[tuple[int, str]] = []
    ib.errorEvent += lambda reqId, code, msg, c: errs.append((code, msg))
    def _whatif(contract, action, qty, px, label):
        before = len(errs)
        try:
            with b.lock:
                if not ib.qualifyContracts(contract):
                    print(f"{label}: contract did not qualify"); return
                o = LimitOrder(action, qty, px); o.account = cfg.account
                ib.whatIfOrder(contract, o); ib.sleep(1.0)
        except Exception as e:
            print(f"{label}: what-if raised {e}"); return
        bad = [m for code, m in errs[before:] if code in (201, 10147, 10148) or "permission" in m.lower()]
        print(f"{label}: " + (f"REJECTED — {bad[0][:160]}" if bad else "accepted by the gateway (no permission error)"))
    _whatif(Stock("MSFT", "SMART", "USD"), "BUY", 1, 300.0, "what-if BUY 1 MSFT share")
    try:
        from datetime import date, timedelta
        from ib_insync import Index
        xsp = Index("XSP", "CBOE", "USD")
        with b.lock:
            ib.qualifyContracts(xsp)
            ps = [p for p in ib.reqSecDefOptParams("XSP", "", "IND", xsp.conId) if p.exchange == "CBOE" and p.tradingClass == "XSP"]
        today = date.today().strftime("%Y%m%d")
        exp = sorted(e for e in ps[0].expirations if e > today)[2]
        spot = b.index_level("XSP") or 0.0
        k = max((s for s in ps[0].strikes if s <= (spot or 700) * 0.95), default=sorted(ps[0].strikes)[0])
        opt = Option("XSP", exp, k, "P", "CBOE", multiplier="100", tradingClass="XSP", currency="USD")
        _whatif(opt, "BUY", 1, 0.50, f"what-if BUY 1 XSP {exp} {k:g}P")
        _whatif(opt, "SELL", 1, 5.00, f"what-if SELL 1 XSP {exp} {k:g}P (short option permission)")
    except Exception as e:
        print(f"index option what-if skipped: {e}")
    vix = b.index_level("VIX")
    print(f"VIX: {vix}")
    b.disconnect()
    print("probe OK — nothing was sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
