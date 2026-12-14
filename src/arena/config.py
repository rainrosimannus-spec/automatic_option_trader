"""Arena config block (`arena:` in settings.yaml; every field has a default so the block is optional).

Rules agreed with Rain 2026-12-11:
- three contestants funded equally (100k each) from the start date;
- the winner of a calendar month gets `prize` of extra funding — only a POSITIVE month wins, and a month whose
  drawdown reaches `dq_drawdown_pct` is not eligible; no prize once the winner's month-end NLV is at or above
  the repayment line (so the two rules meet in one number);
- from `repay_from_nlv` a contestant repays `repay_pct` of (month-end NLV − line) each month until the money
  invested in it (stake + prizes) is back, after which it runs on earned money only.
Returns are flow-adjusted: prizes in and repayments out are ledger entries, not performance.
"""
from __future__ import annotations

from pydantic import BaseModel, Field


class ArenaConfig(BaseModel):
    enabled: bool = True
    start_date: str = "2027-01-17"            # first scored day (Rain: testing till 2027-01-15, re-allocation the weekend after)
    stake: float = 100_000.0                  # per contestant at the start
    prize: float = 10_000.0                   # extra funding for the winner of a month
    prize_until_nlv: float = 200_000.0        # no prize when the winner's month-end NLV ≥ this (the repayment line)
    repay_from_nlv: float = 200_000.0         # repayment starts at this month-end NLV
    repay_pct: float = 0.05                   # of (NLV − repay_from_nlv), each month, until stake + prizes are repaid
    dq_drawdown_pct: float = 0.20             # intramonth drawdown ≥ this → the month is not eligible
    contestants: dict[str, str] = Field(default_factory=lambda: {
        "trader": "Current trader", "scottish": "Scottish Looser", "rumor": "Rumor"})
    db_path: str = "data/arena.db"
    scottish_db_path: str = "data/scottish.db"  # read-only source
    rumor_db_path: str = "data/rumor.db"        # read-only source
    # The scoreboard is in USD (the trader's NLV is read in USD). A contestant whose snapshot table is in another
    # currency is converted at IBKR's hourly ExchangeRate (src/portfolio/fx cache) — Scottish is a EUR-base
    # sub-account (Rain 2026-12-14); Rumor's paper book is USD, switch to EUR when its live sub-account is EUR-base.
    scottish_currency: str = "EUR"
    rumor_currency: str = "USD"
    snapshot_every_min: int = 30


def get_arena_config() -> ArenaConfig:
    from src.core.config import get_settings
    return get_settings().arena
