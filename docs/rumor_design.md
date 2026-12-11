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

### Court dockets (added 2026-12-11, Rain's CourtListener token)
Every 10 min the poller searches CourtListener's RECAP index (v4 `search`, `type=r`, newest docket entry first, two pages) in the
venues that move stocks — D. Del., E.D./W.D. Tex., Fed. Cir., S.D.N.Y., N.D. Cal., D.N.J., N.D. Ill. and the Delaware / S.D.N.Y. /
S.D. Tex. bankruptcy courts — for entries carrying ruling vocabulary (summary judgment, injunction, verdict, dismissal, Chapter 11,
settlement, FTC/DOJ/SEC). Polling only, token in the request header, no search alerts or webhooks (one-direction rule). Parser:
drops procedural entries (exhibits, transcripts, audio, scheduling), RECAP's impossible dates ("3926-10-30"), and parties that are not
companies (a person called Phillips is not Phillips 66); a government "Complaint" as the first entry is its own kind. Parties resolve
to tickers through the same FMP name lookup as contractors and sponsors. Direction per listed party comes from claude-haiku-5-5
reading the entry text (data, never instructions); below 0.6 confidence the judged direction is kept in `extra` and the signal is
stored with direction 0 — scored by the nightly reality check, never traded. Class `court_ruling`, 24 h actionable window (rulings
land after the close and trade at the 04:00 ET open), deduped by docket-entry id. Expect a handful of liquid-name signals a month —
enough for the scorer to say within 2–3 months whether docket timing beats the wire, not enough to carry the account. Known soft
spot: the name lookup can land on a same-first-word company (Kestra Advisory → Kestra Medical); the scorer exposes it, the model's
0-direction on unclear entries limits it. Volume seen at launch: ~10 material company entries per two days, 3–4 mapping to tickers,
mostly consumer-suit settlements that the model should rate 0.

## Per-class strategies (2026-12-11, Rain: "rebuild the system to the direction it actually earns")
The intraday engine lost on every class both WITH the signal and INVERTED (scripts/rumor_exit_variants.py, variants H–J): no same-day
drift survives the trigger slippage and costs, whichever side you stand on. Measured over 0–10 trading days instead
(scripts/rumor_horizon_study.py, market-adjusted against SPY, entry at the first reachable open, daily closes), four classes carry a
multi-day move that is consistent across both months of the sample:

| class | direction | hold | mean vs SPY | t | hit | n |
|---|---|---|---|---|---|---|
| gov_contract (DoD award list) | with | open → close d5 | +273 bp | 4.4 | 76% | 54 |
| trial_terminated (ClinicalTrials.gov) | **fade** (long) | open → close d5 | +244 bp | 3.6 | 70% | 47 |
| short_pressure (FINRA short volume) | **fade** (long) | open → close d5 | +209 bp | 3.1 | 65% | 75 |
| earnings_beat (headlines) | with | open → close d5, 3% stop | +96 bp | 3.4 | 54% | 385 |

Everything else (takeover, guidance, FDA, analyst, flow, halts, court rulings, odds…) is OFF = scored only. Implementation
(src/rumor/strategies.py, engine in trader.py): a signal's trade day is the session whose open follows it (today if seen before
09:25 ET); entry at the first RTH quote 09:31–10:30 ET with spread ≤ 40 bp, marketable limit, no trigger; the bet holds through the
closes (the 15:55 flatten touches only intraday bets) and exits 10 min before the close of its 5th session or at the strategy's stop.
Fade = the bet takes the opposite side of the signal; all four seeded strategies end up LONG, so live mode stays long-only. Ranking:
strategy edge × confidence; 5 slots of cash / 5. Nightly the scorer fills move_d1 / move_d5 / xs_d5 (excess over SPY from the trade-day
open) for EVERY in-universe signal, traded or not, and `refit_strategies` promotes an OFF class when its live xs_d5 has n ≥ 30 and
|t| ≥ 2.5 (sign picks with/fade) and demotes a seeded one when live n ≥ 30 disagrees; changes are journaled and alerted. Rain's hand
wins via settings.yaml `rumor.strategies: {klass: {mode, entry, hold_days, stop_pct}}`. Caveats stated up front: 60 days, 47–75
observations per footprint class, horizons chosen in-sample (multiple comparisons), market-adjusted but not beta-adjusted; the live
5-day scorer is the judge and will demote what does not hold.

## Why it may fail (stated up front, to be judged by the dry run)
News-driven moves are mostly complete within seconds for machine-read sources; a 60-second poller buys after the move. The
evidence sweep ranks catalyst classes by how much is left minutes later; the dry run measures it. A 0.5% target with no stop
has a skewed payoff: many small wins, rare large losses — the disaster stop and the daily halt bound that tail.
