"""Arena (2026-12-11): the competition between the current trader, the Scottish Looser and Rumor.

Read-only towards the contestants: it snapshots their net liquidation values (own IBKR summary for the
trader; the Scottish and Rumor sqlite files opened read-only), scores calendar months, and keeps the
funding ledger. Nothing here is imported by any contestant — the Scottish briefing must never know
about the prize (tournament payoffs reward variance)."""
