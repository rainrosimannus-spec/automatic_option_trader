"""Re-label one portfolio_transactions row (one-off, Rain runs it).

2026-12-10: the trade sync booked the worthless expiry of 41 IBIDEN (4062) 9000 calls as `call_assigned`
(4,100 shares at the strike, ¥36.9M) because the after-hours Tokyo quote came back NaN and slipped past
the fail-closed guard. The shares never moved (IBKR 6,500 = DB 6,500); only the ledger row is wrong.

    .venv/bin/python scripts/portfolio_tx_reclassify.py                   # = --id 1039 --expired
    .venv/bin/python scripts/portfolio_tx_reclassify.py --id 1039 --expired
    .venv/bin/python scripts/portfolio_tx_reclassify.py --id N --action put_expired
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.core.database import get_db  # noqa: E402
from src.portfolio.models import PortfolioTransaction  # noqa: E402


def expired_label(action: str) -> str:
    """call_assigned → call_expired, put_assigned → put_expired; anything else unchanged."""
    return {"call_assigned": "call_expired", "put_assigned": "put_expired"}.get(action, action)


def main(argv: list[str]) -> None:
    if not argv:
        argv = ["--id", "1039", "--expired"]      # the 2026-12-10 IBIDEN row; no arguments = fix that one
        print("no arguments → relabelling row 1039 (IBIDEN 4062 calls expired 2026-12-10)")
    if "--id" not in argv:
        print(__doc__); return
    tx_id = int(argv[argv.index("--id") + 1])
    with get_db() as db:
        row = db.query(PortfolioTransaction).filter(PortfolioTransaction.id == tx_id).first()
        if row is None:
            print(f"no row {tx_id}"); return
        before = (row.action, row.shares, row.price, row.amount)
        if "--action" in argv:
            new_action = argv[argv.index("--action") + 1]
        elif "--expired" in argv:
            new_action = expired_label(row.action)
        else:
            print("give --expired or --action NAME"); return
        if new_action.endswith("_expired"):
            row.price = 0.0
            row.amount = 0.0
            row.shares = 0
        row.action = new_action
        row.notes = (row.notes or "") + f" | relabelled {before[0]}→{new_action} by scripts/portfolio_tx_reclassify.py"
        db.commit()
        print("before:", before)
        print("after: ", (row.action, row.shares, row.price, row.amount))


if __name__ == "__main__":
    main(sys.argv[1:])
