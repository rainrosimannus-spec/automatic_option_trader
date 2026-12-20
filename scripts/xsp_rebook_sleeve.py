"""Re-book the XSP sleeve's ledger rows from IBKR's fills (one-off repair, 2026-12-18).

Until 2026-12-18 the sleeve's short row held the spread's NET credit while the wing row charged its own
debit again, quotes stood in for fills and commissions were never booked (src/strategy/index_puts.py,
settle_spread docstring). This script recomputes every closed index_put / index_put_wing row the way
the live code now books them — each row its own leg from its FILLED trades inside its fill window, plus
the settlement payoff already on file — and shows old → new. Nothing is written without --apply.

    .venv/bin/python scripts/xsp_rebook_sleeve.py            # dry run, prints the table
    .venv/bin/python scripts/xsp_rebook_sleeve.py --apply    # writes entry_premium / total_premium_collected / realized_pnl

Open rows get their entry premium refreshed from the fills (realized untouched). Rows without any fill
(dry-run bookkeeping) are left alone. Reads/writes the options database the trader itself uses; run it
with the trader stopped or between its jobs (SQLite row updates, a second's work)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.database import get_db                                              # noqa: E402
from src.core.models import Position, Trade, PositionStatus, TradeType, OrderStatus  # noqa: E402
from src.strategy import index_puts as ip                                         # noqa: E402


def _settlement_payoff(db, pos) -> float | None:
    """Dollars the settlement path booked for this leg: the short's intrinsic (BUY_PUT row), the wing's
    payoff (SELL_PUT row). None when the leg has no settlement row (not settled yet)."""
    tt = TradeType.BUY_PUT if pos.position_type == ip.POSITION_TYPE else TradeType.SELL_PUT
    rows = db.query(Trade).filter(Trade.symbol == pos.symbol, Trade.strike == pos.strike, Trade.expiry == pos.expiry,
                                  Trade.trade_type == tt, Trade.order_status == OrderStatus.FILLED,
                                  Trade.notes.like(f"{ip._SETTLEMENT_NOTE}%")).all()
    if not rows:
        return None
    return sum(float(r.premium or 0.0) * 100.0 * int(r.quantity or 0) for r in rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the recomputed values (default: print only)")
    args = ap.parse_args()
    changed = 0
    with get_db() as db:
        rows = db.query(Position).filter(Position.position_type.in_([ip.POSITION_TYPE, ip.WING_TYPE])).order_by(Position.id).all()
        print(f"{'id':>4} {'leg':<5} {'strike':>6} {'expiry':<8} {'qty':>3} {'status':<7} | "
              f"{'prem old':>8} {'prem new':>8} | {'real old':>9} {'real new':>9} {'delta':>7}  note")
        tot_old = tot_new = 0.0
        for p in rows:
            leg = "short" if p.position_type == ip.POSITION_TYPE else "wing"
            qty = max(int(p.quantity or 1), 1)
            fills = ip.leg_fills(db, p.symbol, p.strike, p.expiry, *ip._fill_window(db, p))
            old_prem = float(p.entry_premium or 0.0)
            old_real = float(p.realized_pnl or 0.0)
            if not fills["n"]:
                print(f"{p.id:>4} {leg:<5} {p.strike:>6.0f} {p.expiry:<8} {qty:>3} {p.status.value:<7} | "
                      f"{old_prem:>8.2f} {'':>8} | {old_real:>9.2f} {'':>9} {'':>7}  no fills — left alone")
                tot_old += old_real; tot_new += old_real
                continue
            if leg == "short":
                cash = fills["credit"] - fills["debit"]
                new_prem = round(fills["credit"] / (100.0 * qty), 4) if fills["credit"] else old_prem
            else:
                cash = -(fills["debit"] - fills["credit"])
                new_prem = round(fills["debit"] / (100.0 * qty), 4) if fills["debit"] else old_prem
            note = ""
            if p.status == PositionStatus.OPEN:
                new_real = old_real
                note = "open: premium refreshed only"
            else:
                payoff = _settlement_payoff(db, p)
                if payoff is None:
                    if leg == "wing":
                        payoff = 0.0            # a worthless wing writes no payoff row
                        note = "no payoff row → worthless"
                    else:
                        # closed by trade_sync from IBKR's $0 expiry fill: the fills already hold the outcome
                        payoff = 0.0
                        note = "closed by sync (no settlement row)"
                new_real = round(cash - fills["commission"] + (-payoff if leg == "short" else payoff), 2)
            tot_old += old_real; tot_new += new_real
            flag = "" if abs(new_real - old_real) < 0.005 and abs(new_prem - old_prem) < 1e-9 else "*"
            print(f"{p.id:>4} {leg:<5} {p.strike:>6.0f} {p.expiry:<8} {qty:>3} {p.status.value:<7} | "
                  f"{old_prem:>8.2f} {new_prem:>8.2f} | {old_real:>9.2f} {new_real:>9.2f} {new_real - old_real:>+7.2f}{flag} {note}")
            if args.apply and flag:
                p.entry_premium = new_prem
                if leg == "short":
                    p.total_premium_collected = round(new_prem * 100.0 * qty, 2)
                p.realized_pnl = new_real
                changed += 1
        print(f"\nledger realized: old {tot_old:,.2f} → new {tot_new:,.2f} (Δ {tot_new - tot_old:+,.2f})")
        if args.apply:
            db.commit()
            print(f"applied: {changed} row(s) updated")
        else:
            print("dry run — nothing written (add --apply)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
