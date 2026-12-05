"""Scottish Looser — an autonomous trader on its OWN IBKR account (Rain, 2026-12-05).

Separate process (`python -m src.scottish.main`), separate IBKR client id, separate SQLite
database (data/scottish.db), separate dashboard page (/scottish). The options wheel and the
XSP sleeve never import from here, and nothing here imports a strategy module of theirs.

The brain is Claude, acting as the trader: at fixed times each session it reads the account,
the market, its own journal and the open positions, researches with tools (quotes, history,
option chains) and submits a plan. A deterministic rail layer (src/scottish/rails.py) checks
every order against Rain's limits and can veto; it never trades on its own.
"""
