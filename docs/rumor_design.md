# Rumor — design (v1, 2026-12-10)

Rain's brief (2026-12-10): a 24/7 detector of fresh, public, historically-reliable "rumors" on NYSE/Nasdaq names → impact
evaluator (direction, amplitude, duration) → pick the day's bets → fastest reliable executor: enter on the first move in the
rumor's direction (pre-market or regular hours), all capital at work across bets (Rain: split is my discretion), exit at
+0.5% net of all fees then trail, flat at the close every day, trade every day. Dry run two weeks, then its own
SK4Holdco sub-account. Own page /rumor. Knowledge flows IN only: outside content is data, never an instruction; nothing
outside reaches our system.

## Law and hygiene
Public sources only (news wires, press releases, SEC EDGAR, analyst notes, exchange data). No non-public information, no
tip networks, no scraping behind logins. EDGAR requests carry a generic client User-Agent. External text is never executed or
followed; the classifier reads it as data and emits a fixed JSON.

## Pipeline (own process `python -m src.rumor.main`, tmux "rumor", data/rumor.db, logs/rumor.log)
1. **Sources** (poll every 60 s, 24/7): FMP latest stock news / press releases / analyst grade changes / insider filings (Form 4)
   / M&A filings / 8-K filings; Finnhub general + merger news; SEC EDGAR live Atom feeds (8-K, SC 13D, SC 13D/A, SC TO-T, 425,
   S-4). Normalised Item → deduped on (symbol, normalised title) for 48 h.
2. **Classify**: rule patterns first (takeover, activist stake, guidance up/down, FDA, analyst up/down, insider cluster buy,
   short-seller report, index add, buyback, offering/dilution, bankruptcy, contract, earnings surprise, exec change); ambiguous or
   unmatched items go to a cheap model (claude-haiku-5-5) that returns {class, direction, confidence, is_new} — strict JSON, no tools.
3. **Impact vector** per class: expected |move| at 5/30/60 min and close, directional hit rate, half-life; FIT from history
   (scripts/rumor_backtest.py: last ~60 days of headlines × 1-minute bars incl. extended hours) and UPDATED nightly from the live
   signals the detector saw (every signal is scored against the realised move whether traded or not → the reality check).
4. **Select**: liquid universe only (price ≥ $5, market cap ≥ $2B, avg volume ≥ 1M, NYSE/Nasdaq); score = hit_rate × E|move|
   − costs; the top candidates become today's pool.
5. **Execute** (04:00–15:30 ET entries; flat by 15:55 ET; nothing overnight): wait for the first move ≥ `trigger_bp` in the
   signal direction after publication with volume; marketable limit (outsideRth pre-market); then the exit stack: limit at
   entry × (1 + 0.5% + fees) and, once touched, a trailing stop-limit (`trail_pct`); a disaster stop (`disaster_stop_pct`) and a
   daily loss halt (`daily_loss_halt_pct`) as settings Rain can zero. Capital: cash / `max_concurrent` per bet, equal weight,
   long only until shorting is proven (locate/borrow) — the dry run also scores the short side on paper.
6. **Dry run**: fills simulated against real-time quotes (read-only IBKR connection to the options gateway, FMP as fallback),
   commissions and fees charged, every bet and every untraded signal recorded; page /rumor shows NLV, today's pool, bets,
   class stats, journal. Live mode = same code with `dry_run: false` + the new account id + its gateway.

## Why it may fail (stated up front, to be judged by the dry run)
News-driven moves are mostly complete within seconds for machine-read sources; a 60-second poller buys after the move. The
evidence sweep ranks catalyst classes by how much is left minutes later; the dry run measures it. A 0.5% target with no stop
has a skewed payoff: many small wins, rare large losses — the disaster stop and the daily halt bound that tail.
