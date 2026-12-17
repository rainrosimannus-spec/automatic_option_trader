"""
Configuration loader — merges settings.yaml + .env + env vars.
"""
from __future__ import annotations

import os
from pathlib import Path
from functools import lru_cache
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from src.scottish.config import ScottishConfig  # own IBKR account; imports nothing from here at module level
from src.rumor.config import RumorConfig  # Rumor (2026-12-10): own process/db; imports nothing from here at module level
from src.arena.config import ArenaConfig  # Arena (2026-12-11): the contest scoreboard; imports nothing from here at module level


_CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"


# ── Sub-models ──────────────────────────────────────────────
class IBKRConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = 12
    timeout: int = 30
    readonly: bool = False
    account: str = ""
    # Flex Web Service creds for the options account — stored for a future
    # options-side deposit/dividend feature; no consumer wired yet.
    flex_token: str = ""
    flex_query_id: str = ""
    # Optional SECOND Flex query for /reports — long-period (e.g. "Year to Date"
    # or a full calendar year) with Open Positions included. flex_query_id above
    # is short-period and shared with the SKXHoldco bookkeeping bridge, so it
    # must not be repointed. Falls back to flex_query_id when unset.
    report_flex_query_id: str = ""


class DteTierLow(BaseModel):
    vix_max: float = 20
    dte_min_usd: int = 0
    dte_max_usd: int = 3
    dte_min_other: int = 0
    dte_max_other: int = 7

class DteTierMid(BaseModel):
    vix_max: float = 30
    dte_min_usd: int = 7
    dte_max_usd: int = 14
    dte_min_other: int = 7
    dte_max_other: int = 14

class DteTiers(BaseModel):
    low_vix: DteTierLow = DteTierLow()
    mid_vix: DteTierMid = DteTierMid()
    high_vix: str = "halt"

class StrategyConfig(BaseModel):
    dte_tiers: DteTiers = DteTiers()
    delta_min: float = 0.20
    delta_max: float = 0.30
    contracts_per_stock: int = 2     # growth-mode 2026-05-26: double base size
    min_premium: float = 0.20          # call minimum ($0.20 for covered calls)
    min_premium_put: float = 0.50       # put minimum ($0.50 for puts)
    # Rain 2026-12-02 (execution review): the 09:30 ET pass sold into $2-6 wide opening quotes (ISRG
    # 0.40/6.30, DG 0.10/2.83, ADSK 2.95/7.00). No option sell in the first `open_skip_minutes` after
    # the US open (the 09:30 scan pass is skipped; 10:00 runs), and a chosen contract is rejected when
    # (ask - bid) / mid exceeds `max_option_spread_pct` (fills still go out at the bid).
    open_skip_minutes: int = 10
    max_option_spread_pct: float = 0.50
    # Short-put moneyness window for the 0-3 DTE selection path (the real
    # assignment-distance knob for USD names). Defaults reproduce the historical
    # hardcoded 2%/5%/12%. Raising put_otm_floor culls the nearest-ATM,
    # most-assignment-prone strikes; must stay parity-locked with MarsWalk
    # Params.put_otm_* and the dashboard rules chip.
    put_otm_floor: float = 0.02         # min OTM distance (skip strikes closer than this)
    put_otm_target: float = 0.05        # preferred OTM distance (scorer peak)
    put_otm_cap: float = 0.12           # max OTM distance (skip farther — no premium)
    # Per-name strike floor from the REALISED 3-day move (Rain, 2026-11-04). "flat" keeps the
    # window above exactly; "realized" lifts the floor to max(put_otm_floor, k × the pctl-quantile
    # of the trailing-lookback forward `horizon`-day declines) and never lets target/cap sit
    # below it. Evidence: 164 live puts at a median 2.5% OTM on names that breach 2.5% within
    # 3 days 35-65% of the time → 33% finished ITM. Mirrored in MarsWalk Params.put_otm_*.
    put_otm_floor_mode: str = "flat"     # "flat" | "realized"
    put_otm_realized_k: float = 1.0
    put_otm_realized_lookback: int = 60   # trading days of history
    put_otm_realized_pctl: float = 0.80   # quantile of the forward declines
    put_otm_realized_horizon: int = 3     # days ≈ the 0-3 DTE holding period
    min_open_interest: int = 10
    min_bid: float = 0.05
    min_net_premium_multiplier: float = 5.0
    min_stock_price: dict = {
        "USD": 5.0, "AUD": 2.0, "GBP": 2.0, "EUR": 2.0,
        "CHF": 5.0, "JPY": 500.0, "NOK": 20.0, "DKK": 15.0, "CAD": 2.0,
    }
    # IV Rank
    iv_rank_enabled: bool = True
    # 2026-05-27: reverted from 0 → 20 after honest review. The growth-mode
    # premise ("write everything, capital must deploy") was contradicted by
    # the same session's bull-regime IV-rank floor of 50 (skip dead-IV names).
    # Low-IV-rank writes have structurally bad premium-to-risk ratio: collect
    # pennies, take full assignment loss in a drawdown. Bull-regime floor of 50
    # remains the layered defense for confirmed bulls.
    iv_rank_min: int = 20
    iv_lookback_days: int = 252
    # Dynamic delta
    dynamic_delta_enabled: bool = True
    delta_vix_low: float = 0.25
    delta_vix_low_max: float = 0.30
    delta_vix_mid: float = 0.18
    delta_vix_mid_max: float = 0.22
    delta_vix_high: float = 0.12
    delta_vix_high_max: float = 0.18
    # Profit taking / rolling
    profit_take_enabled: bool = True
    profit_take_pct: float = 0.55
    roll_enabled: bool = True
    # Earnings avoidance
    earnings_avoid_enabled: bool = True
    earnings_avoid_days: int = 3
    # Wheel
    wheel_enabled: bool = True
    # Rain 2026-12-04: master switch for NEW single-name put sales (the wheel keeps managing lots it
    # already holds). False = the PUT-style index sleeve is the only seller (scripts/switch_options_mode.py).
    put_selling_enabled: bool = True
    cc_dte_min: int = 1
    cc_dte_max: int = 7
    cc_delta_min: float = 0.35
    cc_delta_max: float = 0.45
    cc_above_cost_basis: bool = True
    cc_progressive_strikes: bool = True
    # Hedge
    hedge_enabled: bool = True
    hedge_otm_pct: float = 0.05
    hedge_dte_target: int = 30
    hedge_roll_dte: int = 7
    hedge_budget_pct: float = 0.04
    hedge_contracts: int = 1

    # ── Cash-machine upgrades (changes #1–#4) ──────────────────
    # #1 Exit-velocity: on assigned stock, prefer a deep-ITM covered call that is
    # near-certain to be called away next expiry → fastest return to cash. Falls
    # back to the normal exit-mode delta band when no deep-ITM strike exists at or
    # above breakeven. Revert: wheel_exit_velocity_enabled = false.
    wheel_exit_velocity_enabled: bool = True
    wheel_exit_velocity_delta_min: float = 0.80
    wheel_exit_velocity_delta_max: float = 0.95
    # #3 IV-rank-scaled sizing: sell more contracts when premium is rich.
    # multiplier = 1x (<mid), 2x (>=mid), 3x (>=high), hard-capped by max_multiplier.
    # Existing per-position $ cap + whatif-margin (live) and human review
    # (suggestion mode) remain the backstops. Revert: iv_rank_sizing_enabled = false.
    iv_rank_sizing_enabled: bool = True
    iv_rank_size_mid: int = 50
    iv_rank_size_high: int = 70
    # Growth-mode 2026-05-26: cap raised 5 → 10 to let the IV-rank ladder
    # (1/2/4/7/10 bands in risk.iv_rank_size_multiplier) scale through.
    iv_rank_size_max_multiplier: int = 10
    # Stagnation booster (2026-05-27, ported from MarsWalk longgrind_sweep).
    # When rolling NLV return is flat across stagnation_lookback_days, multiply
    # the IV-rank ladder result by stagnation_multiplier (capped by
    # iv_rank_size_max_multiplier). Lifts ai_crash +3.11pp, oil_crash +1.67pp,
    # bull_2021 +1.81pp in MarsWalk; no regime hurt below -2pp.
    stagnation_boost_enabled: bool = True
    stagnation_lookback_days: int = 60
    stagnation_threshold_pct: float = 1.0
    stagnation_multiplier: float = 2.0
    # Deep-bear safeguard for stagnation booster (2026-05-27): suppress booster
    # when SPY is more than this fraction below MA200. Doubling positions into
    # a sustained collapse stacks losses (gfc_2008 backtest: -1.35pp penalty
    # when unguarded). gfc-class regimes (SPY 30-40% below MA200) → suppressed.
    # debt_2011 / bear_2022 (~15% below) → boost still fires normally.
    stagnation_deep_bear_threshold: float = 0.15
    # #4 Weekend/holiday theta capture: small additive score bonus for contracts
    # that span non-trading (weekend) days — rewards capturing decay without
    # market exposure. weight 0 disables. Revert: weekend_theta_enabled = false.
    weekend_theta_enabled: bool = True
    weekend_theta_weight: float = 0.10
    # #2 Roll tested ~0DTE puts down-and-out instead of taking assignment.
    # DEFAULT OFF — this conflicts with the current explicit design where
    # profit_taker lets DTE<=3 puts expire/assign (profit_taker.py:114). Enable
    # only deliberately. Requires net credit; capped rolls/symbol/day.
    roll_tested_puts_enabled: bool = False
    roll_tested_dte_max: int = 1           # only roll when DTE <= this
    roll_tested_itm_buffer: float = 0.0    # roll when underlying < strike - buffer
    roll_tested_max_per_day: int = 1       # max rolls per symbol per day
    roll_tested_min_credit: float = 0.0    # require net credit >= this (per share)


class RiskConfig(BaseModel):
    vix_pause_threshold: float = 35.0    # growth-mode 2026-05-26: keep capacity through fat-IV days, halt only on panic spikes
    max_portfolio_positions: int = 50
    max_daily_positions: int = 10          # base daily limit (for first 100K)
    max_daily_positions_cap: int = 25      # hard cap regardless of portfolio size
    daily_position_step: float = 100000.0  # +1 trade per this amount above 100K
    max_sector_pct: float = 0.30
    # Rain 2026-12-02: names floor — a sector may always hold up to this many NAMES regardless of the
    # percentage (on a 4-name book 30% = one name per sector; at ≥7 names 30% allows two anyway).
    # Mirrored by MarsWalk's sector gate, which reads this live RiskConfig.
    min_sector_names: int = 2
    max_single_stock_pct: float = 0.05
    max_buying_power_usage: float = 0.80     # growth-mode 2026-05-26
    max_margin_usage: float = 0.80           # growth-mode 2026-05-26: top 33% of margin capacity reclaimed (was 60%)
    min_cash_reserve: float = 10000.0
    # Scaling safeguards ($5M+)
    position_dollar_pct: float = 0.05        # per-position cap as % of NLV (son-mode)
    max_position_dollars: float = 500000.0   # hard ceiling per position
    min_position_dollars: float = 25000.0    # floor — small accounts unaffected below this
    total_exposure_pct: float = 0.20         # total open collateral cap as % of NLV
    max_total_exposure: float = 20000000.0   # hard ceiling — margin-cap is now the binding constraint
    # Aggregate commitment cap (re-enabled 2026-06-08). Bounds total equity commitment
    # — open short-put assignment liability PLUS already-assigned stock — as a multiple
    # of NLV, scaled by adaptive_commitment_multiple(). Prevents the correlated-assignment
    # cash-lockout (maintenance-margin gate alone admits ~3-5x notional). Mirrored in
    # MarsWalk _commitment_multiple(). cash_reserve_pct gates check_buying_power on
    # excess liquidity, not raw cash. max_single_name_notional_pct caps any single
    # underlying's assignment notional as % of NLV (steers small accounts off lumpy
    # high-priced names; non-binding at large NLV).
    cash_reserve_pct: float = 0.15           # reserve floor = max(min_cash_reserve, this * NLV), tested vs excess liquidity
    max_single_name_notional_pct: float = 0.10  # per-name assignment notional cap as % of NLV (0.25 → 0.10 on 2026-11-04: a 25% lot that gapped 35% cost ~9% of NLV; seven such lots sank the account)
    max_single_name_one_lot_pct: float = 0.20   # a SINGLE lot may still be sold up to this % of NLV (keeps $200-400 names tradable at $205k NLV; 2+ lots must fit the 10% cap)
    # Per-name BREACH-RATE gate (Rain, 2026-11-04). Skip a put on a name whose trailing-lookback
    # fraction of days with a >threshold decline over the next `horizon` closes exceeds the
    # ceiling. 1.0 = off (default; the sweep decides the live value, proposed 0.30). Data-driven
    # per name — no hand list. Fail-open on missing history. Mirrored in MarsWalk Params.
    put_universe_max_breach_rate: float = 1.0
    put_universe_breach_lookback: int = 120
    put_universe_breach_horizon: int = 3
    put_universe_breach_threshold: float = 0.025
    # Post-sale RE-ENTRY cooldown (Rain, 2026-11-10). After a lot leaves the book the name is
    # barred from new puts for N weekdays. scope "stop" = only after the assigned-lot stop
    # (the name proved broken); "any_sale" = after every stock sale incl. manual/unwind.
    # Live fills: 4 of 11 same-week re-entries were assigned, two became the CIEN/VRT bags.
    # 0 = off; the sweep (scripts/reentry_cooldown_sweep.py) sets the live value in settings.yaml.
    put_reentry_cooldown_days: int = 0
    put_reentry_cooldown_scope: str = "stop"
    daily_deployment_pct: float = 0.03       # max new collateral per day as % of NLV
    max_daily_deployment: float = 500000.0   # hard ceiling new collateral per day
    intraday_loss_halt_pct: float = 0.025    # halt if unrealized loss > 2.5% of NLV (Option C: max of pct or floor)
    intraday_loss_halt_floor: float = 50000.0  # absolute $ floor; halt = max(pct * NLV, floor)
    # Correlation gate — used ONLY by the MarsWalk resilience sim (src/marswalk/engine.py, which reads
    # get_settings().risk). The live options-side check_correlation was removed as dead code (its FMP
    # price-history source src.data.fmp no longer exists). Keep these so MarsWalk's gate still resolves.
    max_correlation: float = 0.85            # sim: block if avg pairwise correlation > this
    correlation_nlv_threshold: float = 50000.0  # sim: skip below this NLV
    correlation_lookback_days: int = 60      # sim: days of price history for correlation
    # Delta exposure gate (skip if NLV < 50K)
    max_portfolio_delta: float = 500.0   # total abs delta units across all open puts
    delta_nlv_threshold: float = 50000.0
    # SPY MA gate
    spy_ma_enabled: bool = True
    spy_ma_fast: int = 10
    spy_ma_slow: int = 20
    spy_bearish_reduction: float = 0.50
    # VIX rate-of-change (spike) escalation
    vix_spike_bump_1_tier: float = 4.0   # spike > this -> treat VIX as one tier higher
    vix_spike_bump_2_tiers: float = 6.0  # spike > this -> treat as two tiers higher
    # SPY MA50 regime clamp (prevents de-escalation while trend is broken)
    spy_ma50_clamp_mid_pct: float = 0.0     # SPY below MA50 by this -> clamp tier >= mid
    spy_ma50_clamp_high_pct: float = 0.03   # SPY below MA50 by 3%+ -> clamp tier >= high
    # SPY MA200 bear-market size gate — halves per-trade contracts when SPY trades
    # below its 200d SMA. Targets slow-grind bears (e.g. 2022) that the MA10/MA20
    # candidate-halver doesn't dampen enough on its own. Triggers very rarely in
    # bull markets (SPY > MA200 ~99% of bull days) so calm regimes are untouched.
    bear_market_ma200_enabled: bool = True
    bear_market_size_multiplier: float = 0.5
    # Per-name MA200 gate — skip writing puts on any symbol trading below its OWN
    # 200d SMA, even if SPY is fine. MarsWalk backtests across 11 regimes show this
    # beats SPY-MA200: bear_2022 -49% → -31%, bulls slightly improve too (skips
    # individually-broken names that would have assigned). Daily-cached per
    # symbol (1 IBKR call/sym/day). Fails open if data unavailable.
    per_name_ma200_enabled: bool = False   # growth-mode 2026-05-26: rely on cost-basis averaging + margin cap, not skip-on-MA200
    # Breadth-gradual MA200 gate — count universe symbols below their own MA200,
    # then switch the per-name gate by regime breadth: <off% → OFF (write
    # everywhere, ignore individual MA200), [off%, full%) → HALVE contracts on
    # names below their own MA200, ≥full% → SKIP entirely. Lets fat premium in
    # corrections through (cost-basis averaging works) while still stepping
    # aside in real bear regimes. Set ma200_breadth_gate_enabled=False to fall
    # back to the strict per_name_ma200 skip-everywhere behavior.
    ma200_breadth_gate_enabled: bool = False    # growth-mode 2026-05-26: off — accept full deployment in bears too
    ma200_breadth_off_threshold: float = 0.30
    ma200_breadth_full_threshold: float = 0.50
    ma200_breadth_halve_multiplier: float = 0.5
    # Bull-regime adaptive overrides (2026-05-26). When VIX < bull_regime_vix_max
    # AND SPY > MA200 (confirmed bull), three settings flip to fight the
    # bull-regime yield ceiling (premium per trade is structurally tiny in
    # low-IV uptrends). Outside the bull window, baseline values apply.
    # Empirical 2026-05-26 marswalk sweep tested three proposed bull
    # adaptations; only the IV-rank floor improves bull returns. Higher delta
    # had zero effect (low-VIX chains don't quote 0.30+ delta within 0-3 DTE).
    # Smaller per-name cap actively hurt (narrow-leadership bulls want
    # concentration on the few movers, not dilution across 47 names). Both
    # rejected; only the IV-rank floor remains.
    bull_regime_enabled: bool = True
    # Lowered 2026-05-26 from 18 -> 16 after empirical sweep showed vix_max=18
    # caused the detector to fire on some iran_war days (VIX briefly dipped
    # below 18 mid-regime), regressing iran_war from +64 -> +57 %/yr. At
    # vix_max=16 the detector cleanly distinguishes bulls from war/bear regimes.
    bull_regime_vix_max: float = 16.0
    bull_regime_iv_rank_min: float = 50.0     # write only on names with IV rank >= 50 -> skip dead-IV consumer staples
    # DTE extension in bulls — 0-7 instead of the cash-machine 0-3. Phase 2
    # sweep (2026-05-26): adds +3 pp/yr on bull_2021, +24 pp/yr on grind_2024h1,
    # +3.8 pp/yr on ai_2023, zero impact on non-bull regimes. The 4-7 DTE band
    # captures meaningful theta in low-IV bulls where 0-3 DTE quotes pennies.
    bull_regime_dte_min: int = 0
    bull_regime_dte_max: int = 7
    # Drawdown-based daily position sizing (scales max_daily_positions)
    drawdown_lookback_days: int = 5
    drawdown_threshold_light: float = 0.02   # drawdown > this -> 75% of base cap
    drawdown_threshold_mid: float = 0.05     # drawdown > this -> 50% of base cap
    drawdown_threshold_severe: float = 0.10  # drawdown > this -> 25% of base cap
    drawdown_min_cap: int = 2                # floor - never scale below this many trades/day
    # Parallel 20-day drawdown window — catches slow-grind bears (like bear_2022)
    # that the 5d window misses. Final multiplier = min(5d_mult, 20d_mult).
    # Set to 0 to disable. Ported 2026-05-28 from MarsWalk Params.drawdown_long_*.
    # See memory: live-marswalk-parity-rule.
    drawdown_long_lookback_days: int = 20
    drawdown_long_threshold_light: float = 0.03    # 20d dd > 3% -> 75% cap
    drawdown_long_threshold_mid: float = 0.06      # 20d dd > 6% -> 50% cap
    drawdown_long_threshold_severe: float = 0.12   # 20d dd > 12% -> 25% cap
    # Daily circuit breaker — when yesterday's NLV dropped > pct vs day-before,
    # halt all new put writes for halt_days trading days. Catches gap-down
    # scenarios that intraday-loss-halt and VIX gates miss. Ported 2026-05-28
    # from MarsWalk Params.daily_cb_pct / daily_cb_halt_days.
    daily_cb_pct: float = 0.05               # NLV drop > 5% day-over-day -> halt
    daily_cb_halt_days: int = 5              # halt persists for N trading days
    # Wheel exit-ASAP mode (for stocks received via put assignment — prioritize exit over premium)
    wheel_exit_mode_enabled: bool = True          # master switch — when True, new wheel assignments flag as exit mode
    wheel_exit_delta_min: float = 0.35            # closer-to-money than normal 0.30
    wheel_exit_delta_max: float = 0.55            # accepts deeper ITM than normal 0.45
    wheel_exit_margin_rate_annual: float = 0.07   # margin interest rate for surcharge in min_strike
    wheel_cc_profit_threshold: float = 0.80       # close CC when (entry - ask)/entry >= this (80% profit)
    wheel_sell_fee_per_share: float = 0.04        # per-share sell commission used in pre-market exit threshold
    # ── Regime-specific covered calls (2026-06-23) ──────────────────────────
    # DEFAULT = VELOCITY-ALWAYS in every regime: attempt the deep-ITM exit-velocity
    # call (wheel_exit_velocity_delta_*) on EVERY assigned lot (not just below-MA200
    # names) so it is called away in days, and relax the breakeven floor by
    # cc_exit_loss_tolerance_pct so a lot a hair underwater still clears (accept a
    # SMALL loss to recycle capital into the put engine). Replaces the old
    # below-MA200 distressed-exit + interest-surcharge branch.
    #
    # CRASH-BOLSTER (cc_crash_bolster_enabled, default OFF): when the crash detector
    # fires, skip exit-velocity, re-impose the strict net-cost-basis floor, and write
    # defensive patient OTM CCs (cc_crash_delta_*) out to cc_crash_dte_max.
    # REJECTED by the MarsWalk A/B (data/cc_regime_sweep_ab_2026*): every bolster
    # variant — defensive AND aggressive-dump — LOST to velocity-everywhere across
    # all 7 crash regimes (negative CRASH-sum, max-DD unchanged). The CC branch is
    # not a crash lever (crash P&L is dominated by held-stock notional; holding
    # longer forgoes the recycling velocity captures). Crash defense lives on the
    # put-entry side (crash detector → strangle/halt) + hedge module. Flag retained
    # OFF for future experimentation. Mirrored in MarsWalk engine + dashboard chip.
    cc_velocity_always: bool = True               # deep-ITM exit-velocity on ALL assigned lots, every regime
    cc_exit_loss_tolerance_pct: float = 0.02      # allow strike down to net_basis*(1-tol) for a fast small-loss exit
    cc_rescue_threshold: float = 0.97             # spot < cost_basis*thr → rescue (deep-OTM cushion) vs velocity dump; 0.97 swept-optimal (was 0.95)
    cc_sell_above_assignment_enabled: bool = True # before writing a CC, if a LIVE quote shows spot ≥ share-weighted assignment strike + sell fee, sell the stock DIRECTLY instead of writing a deep-ITM call (uses a fresh live price, not the stale daily close the CC screener reads). Live-only guard — MarsWalk-exempt (no live quotes in sim)
    cc_crash_bolster_enabled: bool = False        # OFF — sweep-rejected; True = use bolster branch when crash detector fires
    cc_crash_dte_max: int = 21                    # bolster: longer CC DTE to ride out the move
    cc_crash_delta_min: float = 0.15              # bolster: defensive patient OTM band floor
    cc_crash_delta_max: float = 0.30              # bolster: defensive patient OTM band ceiling
    # ── Rescue DTE-repair (2026-06-28) — MILD-only, ships ON ────────────────────
    # The legacy single rescue band (0.05-0.35Δ at 1-7 DTE) finds ~zero economic
    # premium LIVE: a >10% OTM call at 1-7 DTE has delta <0.05 and premium under
    # the fee floor, so a mildly-underwater lot gets NO covered call at all (naked
    # + idle). Fix = relax only the DTE: for a rescue lot (spot < cc_rescue_thr*cb)
    # search 30-60 DTE instead of 1-7, same 0.05-0.35Δ ABOVE the unchanged
    # breakeven floor → real time-value premium, NO loss ever locked. Flip
    # cc_rescue_repair_enabled False to restore the legacy 1-7 DTE rescue band.
    # NOTE: the cc_rescue_repair_sweep rates this a sim drag, but MarsWalk prices
    # the chain with Black-Scholes and no fee floor so it always writes the
    # short-DTE cushion live can't — it cannot see this fix's live upside; shipped
    # on live reasoning. The price-relaxing DEEP-dump tier was REJECTED (locks
    # losses on names that recover — the one harm the sim CAN see, and real).
    cc_rescue_repair_enabled: bool = True         # rescue lots write 30-60 DTE above breakeven vs nothing; False = legacy 1-7 DTE band
    # Rain 2026-12-02 (his son's rule): no covered call on a lot until it has been through one pre-market exit
    # window (first 09:30 ET open after booking) — the 07:30–09:15 exit checks get to sell it at/above the
    # assignment strike before any call locks it. Live yaml also sets cc_rescue_repair_enabled False: the
    # 30–60 DTE repair wrote a 56-day THC 290C that ate the whole 270 → 287 rally (package never cleared net basis).
    cc_wait_for_premarket_exit: bool = True
    cc_rescue_repair_dte_min: int = 30            # rescue repair: time-value OTM call DTE window floor
    cc_rescue_repair_dte_max: int = 60            # rescue repair: time-value OTM call DTE window ceiling
    cc_token_rescue_enabled: bool = True          # 2026-07-02 (Lever 3a): if a deep lot has no ≥-breakeven call in the 0.05Δ rescue band, retry at 0.01Δ so a far-OTM strike with a real fee-clearing bid still gets written (never below breakeven) instead of leaving the lot uncovered/dead-capital (e.g. IREN −20%)
    # Below-breakeven CC (2026-07-26): STRICT last resort when even token rescue can't
    # cover a chronically dead lot ≥breakeven. Writes a CAPPED below-breakeven OTM call
    # ONLY when the lot is aged (≥cc_bbe_min_age_days) + deep (≥cc_bbe_min_drawdown below
    # basis) + in a confirmed downtrend (below MA200, no 20d momentum), never locking more
    # than cc_bbe_max_lock below basis, strike above spot so a loss realizes only on a
    # recovery — never a fire-sale at the bottom. Live-only ([[live-marswalk-parity-rule]]
    # exempt like Lever 3a: MarsWalk has no fee floor so it can't score it — proven inert
    # in-sim, 0 fires). Turns dead capital into income + recycling on genuine zombies.
    cc_below_breakeven_enabled: bool = True
    cc_bbe_min_age_days: int = 90                 # G2: a full quarter for the recovery thesis first
    cc_bbe_min_drawdown: float = 0.20             # G3: only lots ≥20% below basis
    cc_bbe_max_lock: float = 0.10                 # G5: never lock more than 10% below basis
    # ── Deep-ITM covered-call early-close (2026-08-05) ──
    # Automates the manual "buy-to-close the call + sell the stock" when an assigned
    # lot's stock has run far above the CC strike. The lot is CAPPED (yields
    # strike+premium regardless) but sits on margin until expiry; closing it early
    # once the call's remaining time value ≈ 0 banks the same P&L now, stops the
    # margin carry, and frees capital+slot to sell puts immediately. Rule A only
    # forces the buy-to-close here; the freed lot is sold by the existing
    # _live_exit_opportunity path next cycle (spot ≫ assignment strike → it sells,
    # with the afaa425 IBKR-truth clamp — no new sell code in the naked-short zone).
    # Ships DEFAULT OFF: MarsWalk can't score the real edge (it never runs a margin
    # debit, so the carry benefit is invisible) and price-path is ~neutral/slightly
    # negative in-sim — the case for it is operational (carry, load, shorter
    # naked-short window). Mirrored into MarsWalk Params for the A/B ([[live-marswalk-parity-rule]]).
    cc_early_close_enabled: bool = True   # LIVE on Rain's account 2026-08-05 (son to copy); NOT live till options restart
    cc_early_close_stock_over_strike_pct: float = 0.05   # deep-ITM pre-filter: spot ≥ strike*(1+X)
    # 2026-10-07 (Rain): fire ONLY when closing beats assignment outright —
    #   spot − (ask + 5c) − fees ≥ strike  (time value ≤ 0 after pad + commissions).
    # The previous "time value ≤ 0.5% of strike" tolerance ($1.95 on ISRG 390) let a 2-DTE close
    # through at 24.99 against 22.6 intrinsic: −$254 vs simply being called away. There is no
    # tolerance knob any more; the only parameter is the commission estimate below.
    cc_early_close_fees_per_share: float = 0.03           # ≈ $1 call commission + $2 stock sale per 100 shares
    cc_early_close_min_dte: int = 2                       # skip near-expiry self-resolvers
    # ── Assigned-lot STOP (Rain, 2026-11-04) ──
    # The first four months on the dedicated account: 36 assignments, nine lots still held =
    # 1.5x NLV in stock, -$92k unrealized; holding cost $37k MORE than selling the next day
    # while the covered calls earned $36k back. Rain chose: sell the whole lot the day its
    # live mid is >= wheel_stop_loss_pct below the assignment strike (daily-close basis — one
    # evaluation at 15:45 ET). An open covered call is bought back FIRST (ask + 5c) and the
    # shares leave only after that buyback shows Filled at IBKR, so no naked-call window
    # opens. Above the stop the velocity CC keeps running. Mirrored in MarsWalk Params
    # (wheel_stop_loss_enabled, sim default OFF so prior runs stay byte-identical).
    wheel_stop_loss_enabled: bool = True
    wheel_stop_loss_pct: float = 0.08          # sell when mid <= assignment strike * (1 - this)
    # 2026-11-26 (Rain): tighter stop while the S&P 500 closes below its 200-day average — the one
    # rule that fixed the Q4-2018 "quiet crash" in the sim (−10 → −4%) without touching the calm
    # uptrend (SPY never crosses the line there). 22-regime sweep + 20-year state weighting.
    wheel_stop_bear_enabled: bool = True
    wheel_stop_bear_pct: float = 0.10          # stop used while SPY < MA200; wheel_stop_loss_pct otherwise
    wheel_stop_fill_wait_secs: float = 20.0    # how long to wait for the CC buyback to fill before selling
    # 2026-11-20 (Rain): also check every 30 min during RTH (09:35–15:35 ET), not only at 15:45.
    # VRT went 6.6 pts past the 20% stop on 11-20 because the daily-close check saw it once.
    # Same routine, same buyback-first order, same IBKR-positions guard. MarsWalk judges daily
    # closes only → parity-exempt (documented on the dashboard chip).
    wheel_stop_intraday_enabled: bool = True
    # ── Assigned-lot HOLD CLOCK (Rain 2026-12-05: "add the 1") ──
    # Sold on the next stop pass once held wheel_max_hold_days CALENDAR days since the lot's first
    # assignment, any price — same path as the stop (call bought back first, shares a hair under
    # bid). Sweep 2026-12-05: only 14 d has a signal (bear 2022 +13 pp, real fills +4.8 pp, max DD
    # down in 7 of 9 windows; costs 2–4 pp in V-shaped rebounds); 30–90 d net negative.
    wheel_hold_clock_enabled: bool = True
    wheel_max_hold_days: int = 14
    # Lots first assigned BEFORE this date are exempt (Rain 2026-12-05: "grandfather the THC, as it
    # regularly rises above strike"). ISO date; empty = no exemption.
    wheel_hold_clock_since: str = "2026-12-05"
    # ── Stop MARKET GATE (Rain 2026-12-07: "integrate the wrongness estimation proactively on stops") ──
    # scripts/stop_wrongness_study.py, 2,692 stop hits 2017-2026: selling at the 20% line is wrong
    # 62-68% of the time; when SPY is ≥ gate_dd below its 60-bar high the fall is the market's and
    # holding beats selling in every year (+4.8%/event, never a losing year) — so the stop HOLDS the
    # lot while the market is in a sell-off and sells on the first close check with the gate open and
    # the lot still at/under the line. A hard line (hard_pct below the strike) always sells. Unknown
    # market state → plain stop. Mirrored in MarsWalk Params.wheel_stop_market_gate_* (sim default off).
    wheel_stop_market_gate_enabled: bool = True
    wheel_stop_market_gate_dd: float = 0.08          # SPY drawdown from its rolling high that suspends the stop
    wheel_stop_market_gate_lookback: int = 60        # bars of the rolling high (completed closes)
    wheel_stop_hard_pct: float = 0.40                # sells through the gate: mark ≤ strike × (1 − this)
    # ── Package UNWIND (Rain's manual rule, 2026-11-04) ──
    # On a covered lot, whenever stock bid - (call ask + 5c) - fees clears the lot's NET basis
    # (cost basis - realized CC premium/share - this call's premium) by min_profit_pct of the
    # basis, buy the call back and sell the shares in the SAME 5-min pass — what Rain did by hand
    # on VRT 10-29, CTAS 10-27, ISRG 10-07. Gives up the call's remaining extrinsic, frees the
    # capital weeks before expiry. Rule A (deep-ITM early close) keeps precedence: it never gives
    # up extrinsic. Reuses cc_early_close_fees_per_share. Mirrored in MarsWalk (sim default OFF).
    cc_package_unwind_enabled: bool = True
    cc_package_unwind_min_profit_pct: float = 0.005   # package must beat net basis by 0.5% of cost basis
    cc_package_unwind_fill_wait_secs: float = 20.0    # wait for the buyback before selling the shares
    # 2026-12-15 (Rain: "make the most of closing these situations"): EXECUTION of the unwind. The call
    # buyback no longer hits ask + 5¢ at once — it starts at the mid and is walked to the gate's limit in
    # `work_steps` moves over `work_secs` (then the usual fill wait); the shares start at the mid and walk
    # to the marketable bid over `sale_work_secs`, after which the per-scan re-pricer follows the bid.
    # Stock quotes for every lot-sale decision come from FMP in real time first; IBKR's quote on this
    # login is the 15-minute delayed feed (Error 10091) and is the fallback only. Live-only (execution).
    cc_unwind_work_secs: float = 60.0
    cc_unwind_work_steps: int = 4
    cc_unwind_sale_work_secs: float = 30.0
    # 2026-11-24 (Rain): the unwind is a bag rule for calls with WEEKS to run (VRT 29/36 d, CTAS 24 d
    # by hand); inside the last week the call-away is the exit, so Rule C does not fire (ADSK with
    # 3 days left paid $10.27/share of time value for nothing). Calendar days, fails closed.
    cc_package_unwind_min_dte: int = 7
    # Rain 2026-12-02: a weekly token call (0.01Δ) makes a deep lot 'covered', so the next-morning sale
    # skips it and the ≥7-day unwind rule never fires on it. When the call ask is at or under this,
    # the dte rule is bypassed: the unwind buys the token back and sells the lot. 0 = off.
    cc_package_unwind_tiny_call_ask: float = 0.10
    # Rain 2026-12-15: 58 covered calls finished → 1 called away; the unwind and the deep-ITM close
    # bought the rest back, five of them paying $480–$1,650 of TIME value to leave early (ISRG ×2,
    # ADSK, QCOM, CTAS; THC would have paid $1,160). The unwind now fires only when the call's time
    # value (ask − intrinsic) is ≤ this share of the stock price — Rain's hand unwinds were ~0.2%.
    # Above it the lot is held: called away at the strike or the call expires and the premium stays.
    # Mirrored in MarsWalk (Params.cc_package_unwind_max_time_value_pct, sim default 0 = off). 0 = off.
    cc_package_unwind_max_time_value_pct: float = 0.01
    # 2026-11-24 (Rain): lot-sale EXECUTION. Every stop / unwind / exit sale used to be a DAY limit
    # at one bid snapshot, never touched again (ADSK exit rested unfilled into earnings). Now the
    # limit is a hair under the bid and every CC scan / stop pass re-prices a resting sale to the
    # live bid (an exit sale is cancelled when its condition is gone, never priced under its bar).
    # Live-only — MarsWalk fills at the close and has no quotes.
    wheel_sale_bid_pad_pct: float = 0.0005            # limit = bid × (1 − this), ≥ 1 tick under the bid
    wheel_sale_reprice_enabled: bool = True
    # 2026-11-24: on earnings eve (print within this many days) Rule C may unwind the package FLAT.
    # Shipped ON in the morning, turned OFF the same day by Rain: earnings cut both ways and the
    # eve is when the call's time value is dearest; with the 7-day floor above a short call never
    # unwinds anyway. Kept as an inert knob.
    cc_package_unwind_earnings_eve_enabled: bool = False
    cc_package_unwind_earnings_eve_days: int = 1
    # Sweep (cc_early_close_sweep.py, 2026-08-05): this TIGHT config (over=5%, ext≤0.5%)
    # is return-NEUTRAL on the 6y replay (−0.09pp, +1.2pp DD) and HELPS the bear_2022
    # recovery (+3.2pp, −2.4pp DD); the looser over=8%/ext=1% variant gave up 3pp
    # (closing lots with real time value left, then churning the freed capital into
    # more assignments). The real edge (margin carry + operational load + shorter
    # naked-short window) is INVISIBLE in-sim — MarsWalk never runs a margin debit,
    # so Σ modeled interest was $0. Enable = judgment call, not a backtest win.
    # ── Cash-and-carry mode (high-vol-grind detector + SGOV rotation) ──
    # Ported 2026-05-28 from MarsWalk after the high-vol-grind detector + parameter-
    # override experiment (memory: stagflation-strategy-attempted-2026-05-28) showed
    # the WHEEL itself can't beat T-bills in stagflation-class regimes. Cash-and-carry
    # halts new put writes when the detector fires and rotates idle cash into a
    # short-Treasury ETF (default SGOV) so it earns the prevailing yield. When the
    # detector clears, sells the ETF and resumes the wheel.
    # All flags default OFF so existing live behavior is unchanged until opt-in.
    cash_carry_enabled: bool = False              # master switch for the whole feature
    cash_carry_detector_enabled: bool = False     # compute the detector signal each scan
    cash_carry_ticker: str = "SGOV"               # treasury-ETF symbol used for cash rotation
    cash_carry_realized_vol_threshold: float = 0.25   # universe-median 60d rv (annualized) > this
    cash_carry_trend_window_days: int = 180           # SPY trailing-return window
    cash_carry_trend_max_abs_pct: float = 20.0        # |SPY trailing return| < this
    cash_carry_detect_window_days: int = 60           # realized-vol lookback per symbol
    cash_carry_on_days_required: int = 15             # consecutive raw-True days to flip ON
    cash_carry_off_days_required: int = 5             # consecutive raw-False days to flip OFF
    cash_carry_min_cash_buffer: float = 25_000.0      # don't tie up cash below this in SGOV
    # ── FX treasury: auto-close USD margin debit + two-currency cash parking (2026-07-01) ──
    # The options account is EUR-base but wheels in USD; assignments run it into a USD margin
    # loan (negative carry). A daily job mints JUST-ENOUGH USD to clear the debit — one-directional
    # (never USD→EUR), so the USD float SELF-SIZES to the wheel's footprint at any account size —
    # and parks idle cash per-currency in money-market UCITS ETFs (EUR→XEON, USD→XFFE, both have a
    # KID so they clear the PRIIPs wall that blocks SGOV). ALL knobs are % of NLV (no dollar
    # constants) so it scales when NLV changes. Currency policy: match-the-business, DON'T yield-chase
    # (the USD>EUR rate gap is an FX-risk premium, not free alpha). DOUBLE-GATED and safe: does nothing
    # unless fx_treasury_enabled, and even then places NO orders while fx_treasury_dry_run (burn-in:
    # logs + alerts what it WOULD do). Both default OFF/dry so existing live behavior is unchanged.
    fx_treasury_enabled: bool = False            # master switch (compute + act; still respects dry_run)
    fx_treasury_dry_run: bool = True             # True = log+alert only, place NO orders (burn-in)
    fx_base_currency: str = "EUR"                # options account base currency (confirmed EUR at IBKR)
    fx_debit_close_threshold_pct: float = 0.005  # act only when USD debit exceeds this % of NLV (skip trivial/transient)
    fx_settlement_buffer_pct: float = 0.005      # after a close, leave USD at this small positive % of NLV
    fx_eur_working_pct: float = 0.02             # keep this % of NLV as liquid (unparked) EUR for conversions/settlement
    fx_usd_working_pct: float = 0.01             # keep this % of NLV as liquid (unparked) USD for settlement
    fx_park_eur_symbol: str = "XEON"             # EUR overnight-rate money-market UCITS ETF (accumulating, marginable)
    fx_park_eur_exchange: str = "SMART"
    fx_park_eur_currency: str = "EUR"
    fx_park_eur_primary: str = ""                # XEON SMART-routes without a primaryExchange
    fx_park_usd_enabled: bool = False            # USD park OFF: XFFE needs a live LSEETF data sub to route (sticks PendingSubmit); ~$55/yr < IBKR's own USD credit, so USD stays cash
    fx_park_usd_symbol: str = "XFFE"             # USD overnight-rate money-market UCITS ETF — LSE USD line ONLY
    fx_park_usd_exchange: str = "SMART"          # SMART-route (like AZN) so it fills without an LSE-ETF live-data sub
    fx_park_usd_primary: str = "LSEETF"          # ...disambiguated to the LSE ETF listing; plain SMART/USD won't qualify, direct LSEETF sticks in PendingSubmit
    fx_park_usd_currency: str = "USD"
    fx_idealpro_min_base: float = 22000.0        # IDEALPRO min in base ccy; a smaller leg → let IBKR auto-FX
    fx_min_park_amount: float = 5000.0           # skip an ETF order below this (avoid dust round-trips)
    fx_fill_wait_secs: float = 12.0              # seconds to wait for an FX/ETF order to fill before giving up
    # ── Strangle mode (mirror of MarsWalk Params.strangle_when_grind) ──
    # When True AND the high-vol-grind detector is active, sell a symmetric-
    # delta call alongside each put (naked short call). Mutually exclusive
    # with cash_carry action — they share the hvg detector. Head-to-head on
    # stagflation_70s: strangle (+88.28%/2.85%DD) beats cash-carry
    # (+85.13%/1.68%DD) by +3.15pp triggered, +9.61pp always-on. Default OFF.
    # Naked short calls require IBKR portfolio margin AND a daily check that
    # closes ITM calls before expiry (see scheduler/jobs.py).
    strangle_when_grind: bool = False
    strangle_call_delta_min: float = 0.15         # symmetric to put delta band
    strangle_call_delta_max: float = 0.30
    strangle_itm_close_dte: int = 1               # buy-to-close naked calls when ITM and DTE <= this
    # ── Crash detector (mirror of MarsWalk Params.crash_*) ──
    # Opposite shape from hvg detector: high vol AND SHARP trend (|60d| > 15%
    # either direction). Designed for Lehman-class regimes (gfc_2008, etc).
    # MW sweep showed strangle is the right action (NOT cash-carry — surprising
    # finding, see live-marswalk-parity-rule memo). Both actions kept available
    # via separate flags; user picks via YAML.
    crash_when_active_enabled: bool = False
    crash_realized_vol_threshold: float = 0.40
    crash_trend_abs_pct: float = 15.0
    crash_detect_window_days: int = 60
    crash_on_days_required: int = 5
    crash_off_days_required: int = 10
    crash_carry_when_active: bool = False         # halt + hold cash (opt-in, lower-DD)
    crash_strangle_when_active: bool = False      # sell strangles (recommended per sweep)


class ScheduleConfig(BaseModel):
    market_open: str = "09:30"
    market_close: str = "16:00"
    timezone: str = "US/Eastern"
    scan_interval_minutes: int = 30
    position_check_minutes: int = 5
    enabled_markets: list[str] = []  # empty = all markets; set ["SMART"] to limit to US only


class WebConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    reload: bool = False


class AppConfig(BaseModel):
    name: str = "Options Trader"
    mode: Literal["paper", "live"] = "paper"
    suggestion_mode: bool = False    # true = suggest trades with Approve/Reject
    log_level: str = "INFO"
    db_path: str = "data/trades.db"
    # Option trader's own ledger DB (positions + trades). Routed there via SQLAlchemy
    # binds so the option trader's books are physically separate from the portfolio's,
    # even though both run in one process sharing the overview dashboard. Everything
    # else (portfolio tables, system_state, account_snapshots, suggestions, earnings,
    # ipo_watchlist) stays in db_path.
    options_db_path: str = "data/options.db"
    bruno_run_integrations: bool = False  # gated: True on MesiCap clone, False on Rain dev


# ── Phase 2 (2026-11-04): cash-settled INDEX PUT sleeve ──────────────────────
class XspFeedConfig(BaseModel):
    """XSP quote feed for a second trader on this machine (Rain 2026-12-17): the index level and the
    put bid/ask band (next two expiries, strikes from band_pct under the index to the index) published
    once a minute in US trading hours to world-readable JSON + SQLite files that are REPLACED whole on
    every refresh (no history). Read-only for the consumer. `dir` must be readable by the other Linux
    user: a directory outside this home (e.g. /srv/trader-share/xsp, owned by the trader's user, 0755)."""
    enabled: bool = True
    dir: str = "/srv/trader-share/xsp"
    interval_secs: int = 60
    band_pct: float = 0.10                # strikes from 10% under the index up to the index
    dtes: list[int] = [1, 2]              # trading days out — the consumer sells 1 and 2 days out
    settle_secs: float = 3.0              # one quote burst's wait per batch
    batch: int = 45                       # contracts per burst (IBKR's default line allotment is 100)
    # Never jam the trader's own jobs (Rain): before every IBKR step the feed waits at most this long
    # for the connection lock, else it yields and tries again next minute; and it stays quiet for
    # quiet_after_scan_min after each XSP scan time, the scan job publishing a fresh snapshot itself.
    lock_wait_secs: float = 0.5
    quiet_after_scan_min: int = 3
    symbol: str = "XSP"
    exchange: str = "CBOE"
    trading_class: str = "XSP"


class IndexPutConfig(BaseModel):
    """Short XSP (mini-SPX, cash-settled, European) puts beside the single-name wheel.

    Why: the account's 0-3 DTE single-name puts finished ITM 33% of the time on names that
    move 7-10% in a day; SPY breached a 3-day 2.5% put 1% of the time this year, and a
    cash-settled index put can never become a stock bag. MarsWalk (flat-VIX pricing, no
    skew — conservative): wheel + sleeve k=2.0 / 1 DTE / 30% margin budget ≈ 24%/yr over
    the 6-year replay at 8.8% max DD (sleeve alone 13.5%/yr). Mirrors Params.index_put_*.

    Ships DISABLED and in dry_run: the scan logs the exact contract, quote, whatIf margin
    and size it WOULD sell; flip dry_run after reading a few of those lines."""
    enabled: bool = False
    dry_run: bool = True                 # log the would-be order, place nothing
    # Rain 2026-12-04 — two sleeve shapes, switched with scripts/switch_options_mode.py:
    #   "spread"      the 1-3 DTE 2σ put spread with wing, cut, VIX ceiling (everything below applies)
    #   "monthly_atm" the CBOE PUT-index shape: ONE at-the-money put per month, rolled on the 3rd Friday
    #                 (IBKR: XSP 3rd-Friday contracts trade to the Friday close), fully cash-collateralised
    #                 (contracts = monthly_notional_mult × NLV / (strike × 100)), no wing, no stop, no VIX
    #                 gate, no sell-off cut, sold through every shock. Real record 1996-2026: 8.4%/yr,
    #                 max DD −37%, worst year 2008 −27% (scripts/put_index_replication.py reproduces it).
    mode: str = "spread"
    monthly_notional_mult: float = 1.0   # 1.0 = cash-secured; 1.5 ≈ 10.6%/yr with a −52% drawdown
    monthly_min_dte: int = 7             # roll into NEXT month's 3rd Friday when this month's is closer than this
    symbol: str = "XSP"                  # XSP = SPX/10, $100 multiplier, CBOE, PM-settled
    exchange: str = "CBOE"
    trading_class: str = "XSP"
    dte: int = 1                         # trading days to expiry for each new put
    max_open: int = 1                    # ladder: sell again while fewer than this are open
    # Afternoon expiry (Rain 2026-12-01, scripts/xsp_afternoon_dte2_model.py): scans at/after afternoon_from_et ET
    # sell `afternoon_dte` trading days out instead of `dte` (0 = same as dte). The 14:10 scan's 1-DTE bid is
    # about a quarter of the morning's and under min_bid, and at max_open 2 the slot is taken anyway: the spread
    # expiring TODAY counts as open until the 09:45 settlement next morning. Live: afternoon_dte 2 + max_open 3 →
    # the afternoon sells the 2-DTE expiry about every third day (20-yr model 14.0 → 14.7 %/yr, max DD 10.7 → 9.6,
    # 10% sleeve total unchanged = 3.33% per spread). MarsWalk has ONE daily scan at the close; the afternoon
    # leg lives in that script only.
    afternoon_dte: int = 0
    afternoon_from_et: str = "12:00"
    strike_mode: str = "sigma"           # "sigma" | "delta" (delta = target_delta via BSM)
    sigma_k: float = 2.0
    sigma_lookback: int = 20             # daily closes for σ
    # Rain 2026-12-02 (re-decided after the post-crash idle): "realized" = trailing σ20 (the model's live
    # row); "min_implied" = min(realised σ20, VIX/100/√252), so a calm market after a crash is priced at
    # today's VIX, not at the crash days still inside the 20-day window (sleeve idle 12-01 → ~12-18).
    # scripts/xsp_afternoon_dte2_model.py smode "min": 14.9 %/yr DD 9.8 vs 14.7 / 9.6 realised; 9 vs 15
    # bid-skips a year. Falls back to realised when no VIX reading is available.
    sigma_source: str = "realized"
    otm_floor: float = 0.01
    target_delta: float = 0.10
    budget_pct: float = 0.30             # share of NLV committed as initial margin to the sleeve
    max_contracts: int = 50
    margin_pct_fallback: float = 0.15    # SPAN-like proxy when whatIf margin is unavailable
    min_bid: float = 0.15                # skip when the put's bid is below this (fee floor)
    stop_mult: float = 0.0               # buy back when ask ≥ this × credit (0 = off). Rain 2026-11-27: OFF —
                                         # on 20 yrs of SPY intraday lows the 3× stop made 1.6%/yr vs 13.7 without
                                         # (78% of its fires were whipsaws on spreads that expired worthless); the
                                         # wing is the stop (scripts/xsp_stop_rule_model.py)
    vix_max: float = 35.0                # no new puts above this VIX
    # Tiered sell-off cut (Rain 2026-11-27, scripts/xsp_sleeve_cut_model.py): the first crash day is never
    # flagged in advance, but the follow-through days are. New spreads are sized at selloff_cut_factor while
    # SPY's 5-trading-day change (completed closes, FMP) is ≤ −selloff_cut_5d_pct and NOT sold at all below
    # −selloff_pause_5d_pct. 20 yrs compounded at 2×5%: growth 42.5 → 41.7 (model units), max DD 31 → 21,
    # covid month −28 → −14.5. Switches itself off when the 5-day change recovers. 0 disables a tier.
    # Mirrors Params.index_put_selloff_*.
    selloff_cut_5d_pct: float = 0.03
    selloff_cut_factor: float = 0.5
    selloff_pause_5d_pct: float = 0.05
    scan_times_et: list[str] = ["10:10", "14:10"]   # off the :00/:30 single-name scans, which hold the scan lock for minutes
    settle_time_et: str = "09:45"        # book yesterday's expiries at the official close
    # Defined-risk wing (2026-11-07, after the −4.4% SPY day): buy a put spread_width_pct below the
    # short strike in the same expiry. Max loss per contract = (width − net credit) × 100 and the
    # position is sized by max_loss_pct of NLV instead of margin budget. The wing is bought FIRST
    # and the short put sold second, so no naked window ever exists. Mirrors Params.index_put_spread_*.
    spread_enabled: bool = True
    spread_width_pct: float = 0.03
    max_loss_pct: float = 0.05           # share of NLV at risk for the WHOLE sleeve (defined risk); each of the
                                         # max_open overlapping spreads gets max_loss_pct / max_open. A 1-DTE spread
                                         # sold at 10:10 is still open through the next day's scans, so max_open 1
                                         # trades every second day; Rain 2026-11-25: live max_open 2 at 0.10 = two
                                         # 5% spreads, daily cadence (= the sim's "5%" row, which settles before it sells)
    min_net_credit: float = 0.10         # skip when short bid − wing ask is below this
    # Credit / max-loss floor (colleague's point C, 2026-12-05; scripts/xsp_colleague_abc_model.py):
    # skip the spread when net credit ÷ (width − credit) is under this. Historical breakeven of the live
    # strike rule 1.4% (1 DTE) / 1.05% (2 DTE); 20-yr model at 1.8/1.4: 14.9 → 15.3 %/yr, max DD 9.8 → 9.0,
    # q4-2018 −36 → −22. Live fills so far paid 0.8–1.6%, i.e. mostly below breakeven. 0 = off.
    min_credit_ratio: float = 0.0            # morning / 1-DTE scan
    min_credit_ratio_afternoon: float = 0.0  # afternoon / 2-DTE scan
    # Dry-run chain log (Rain 2026-11-10): every scan quotes EVERY strike from the money down to
    # chain_log_max_otm and appends them to data/xsp_chain.jsonl; manage() appends the settlement
    # price of each expiry the morning after. scripts/xsp_chain_report.py joins them = the strike
    # sweep on REAL premiums (the sim's flat-vol pricer paid $11 for a strike the market pays $5).
    chain_log_enabled: bool = True
    chain_log_max_otm: float = 0.035
    chain_log_path: str = "data/xsp_chain.jsonl"
    # Read-only Global-Trading-Hours quote log (Rain 2026-12-08 "start the GTH log"): at each ET
    # checkpoint quote the 1-DTE and 2-DTE spreads the day's scans would consider and append the
    # executable credit ratio next to the floor — 02:00 (Asia), 07:00 (Europe), 10:12 (regular-session
    # reference, 2 min after the real scan). No orders. src/strategy/xsp_gth_log.py, scripts/xsp_gth_report.py.
    gth_log_enabled: bool = False
    gth_log_times_et: list[str] = ["02:00", "07:00", "10:12"]
    gth_log_path: str = "data/xsp_gth_quotes.jsonl"


# ── Portfolio config ─────────────────────────────────────────
from src.portfolio.config import PortfolioConfig


# ── Root config ─────────────────────────────────────────────
class OptionsUniverseFilterConfig(BaseModel):
    """Options-side read filter over the screener's options_universe.yaml (Rain 2026-11-11).

    The screener is NOT touched: it keeps writing its 75 names monthly from the compounder 100.
    The wheel then keeps the ≤max_names that pass: not in an excluded tier (breakthrough = early
    stage, not a 10-15 year hold), realised risk within bounds on the name's OWN trailing history
    (annualised vol, 1y max drawdown, worst single day, 3-day breach rate), options liquidity
    floor, and a share price under the one-lot ceiling. Ranked by the screener's options_score.
    Ships OFF — Rain reviews the preview (scripts/options_universe_preview.py) first."""
    enabled: bool = False
    max_names: int = 50
    exclude_tiers: list[str] = ["breakthrough"]
    usd_only: bool = False              # Rain 2026-11-11: 86 foreign scans, 0 candidates, 0 trades ever; FMP has no history for them → live true
    max_ann_vol: float = 0.50           # trailing-1y annualised daily vol (IREN ~100%, CRCL ~90%, LRCX ~45%)
    max_drawdown_1y: float = 0.45       # worst peak-to-trough over the history window
    worst_day_floor: float = -0.15      # a single −15% day in the window = gap-prone, out
    max_breach_rate: float = 0.40       # trailing-120d share of days with a >2.5% 3-day decline
    # Rain 2026-12-02: a 0-3 DTE strategy needs weekly (or daily) expiries. APH/GRMN/TEN/ALV logged
    # no_put_contracts ~170x in 3 sessions (monthlies only). Keep a name only if its chain lists at
    # least weekly_min_expiries expirations inside weekly_window_days (monthlies-only names always show
    # exactly 1; weeklies show 3, so 2 is the robust cut). Chain read once per day, cached; fail-open
    # when the chain cannot be read. 12-02: 11 of the 23 kept names were monthlies-only.
    require_weekly_expiries: bool = True
    weekly_window_days: int = 21
    weekly_min_expiries: int = 2
    expiry_cache_path: str = "data/options_universe_expiries.json"
    min_liquidity: float = 50.0         # screener's options_liquidity field
    max_share_price: float = 380.0      # one lot ≤ 20% of ~190k NLV; edit with the account
    history_days: int = 400             # calendar days of FMP history (~270 bars)
    cache_path: str = "data/options_universe_filter.json"


class WorstCaseCapConfig(BaseModel):
    """Total worst-case cap (Rain 2026-11-11): the containment dome over the WHOLE book.
    One stress day: single names gap `single_gap` through their strikes, held stock falls
    `stock_gap`, the index gaps `index_gap` (spreads lose their defined width). The sum of
    all open positions' stress losses plus the candidate must stay ≤ cap_pct × NLV; the
    candidate's size is clamped to what fits. Applies to single-name puts AND the XSP sleeve
    (which must not go live without it). Mirrored in MarsWalk Params.worst_case_*."""
    enabled: bool = False
    cap_pct: float = 0.15
    single_gap: float = 0.20
    stock_gap: float = 0.20
    index_gap: float = 0.10
    # 2026-11-20 (Rain): the XSP sleeve gets its OWN dome instead of sharing this one. With bags on
    # the book the shared headroom was $500–$11k → the sleeve sized 0 contracts on every scan since
    # 11-11. > 0: single names + stock are judged against cap_pct × NLV WITHOUT the index stress,
    # and the index sleeve against index_carve_out_pct × NLV with only its own stress. 0 = shared.
    index_carve_out_pct: float = 0.0


class ShadowSelectorConfig(BaseModel):
    """Dry-run selector (Rain 2026-11-25): what the SIMULATOR's price-only rules would sell today.

    MarsWalk's picks beat the live screener's picks by 17 pp on the account's own 2026 window, but
    its own orderings disagree by 12-30 pp per window, so the only fair test is live: at each scan
    walk the point-in-time momentum × liquidity top-N in rank order, take the first names with a
    real bid at the strike nearest otm_pct below spot in the live DTE window, and book them on
    paper (data/shadow_selector.jsonl, settled at the FMP close on expiry). Never places an order.
    `scripts/shadow_selector_report.py` compares shadow vs the account's real put fills day by day."""
    enabled: bool = True
    universe_n: int = 50
    otm_pct: float = 0.025                 # the live screener's median (2026-06 → 11)
    per_scan: int = 2                      # new names booked per scan
    max_open: int = 10                     # paper puts open at once
    max_names_per_scan: int = 12           # chain lookups per scan (bounds the scan-lock time)
    qty: int = 1
    commission_per_contract: float = 1.18  # IBKR, measured on the account's fills
    scan_times_et: list[str] = ["10:40", "14:40"]   # off the :00/:30 live scans and the :10 XSP scans
    settle_time_et: str = "09:50"
    log_path: str = "data/shadow_selector.jsonl"
    refresh_days: int = 400                # bars refreshed monthly for the current index members
    stale_after_days: int = 10             # warn when the universe store is older than this


class Settings(BaseModel):
    model_config = {"arbitrary_types_allowed": True}

    app: AppConfig = AppConfig()
    ibkr: IBKRConfig = IBKRConfig()
    strategy: StrategyConfig = StrategyConfig()
    risk: RiskConfig = RiskConfig()
    schedule: ScheduleConfig = ScheduleConfig()
    web: WebConfig = WebConfig()
    portfolio: PortfolioConfig = PortfolioConfig()
    index_puts: IndexPutConfig = IndexPutConfig()
    xsp_feed: XspFeedConfig = XspFeedConfig()
    scottish: ScottishConfig = ScottishConfig()   # Scottish Looser (2026-12-05): own module, no import cycle
    rumor: RumorConfig = RumorConfig()            # Rumor (2026-12-10): public-catalyst day trader, ships disarmed + dry run
    arena: ArenaConfig = ArenaConfig()            # Arena (2026-12-11): trader vs Scottish vs Rumor scoreboard, own db, read-only sources
    options_universe_filter: OptionsUniverseFilterConfig = OptionsUniverseFilterConfig()
    worst_case_cap: WorstCaseCapConfig = WorstCaseCapConfig()
    shadow_selector: ShadowSelectorConfig = ShadowSelectorConfig()
    raw: dict = {}  # full YAML dict for sections not modeled (alerts, bridge)


def _load_yaml(path: Path) -> dict:
    if path.exists():
        with open(path) as f:
            return yaml.safe_load(f) or {}
    return {}


def _apply_env_overrides(settings: Settings) -> Settings:
    """Override selected settings from environment variables."""
    env = os.environ
    if v := env.get("IBKR_HOST"):
        settings.ibkr.host = v
    if v := env.get("IBKR_PORT"):
        settings.ibkr.port = int(v)
    if v := env.get("IBKR_CLIENT_ID"):
        settings.ibkr.client_id = int(v)
    if v := env.get("IBKR_ACCOUNT"):
        settings.ibkr.account = v
    if v := env.get("IBKR_FLEX_TOKEN"):
        settings.ibkr.flex_token = v
    if v := env.get("IBKR_FLEX_QUERY_ID"):
        settings.ibkr.flex_query_id = v
    if v := env.get("TRADING_MODE"):
        settings.app.mode = v  # type: ignore[assignment]
    if v := env.get("WEB_HOST"):
        settings.web.host = v
    if v := env.get("WEB_PORT"):
        settings.web.port = int(v)
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load and cache application settings."""
    # Load .env if present
    env_file = _CONFIG_DIR / ".env"
    if env_file.exists():
        from dotenv import load_dotenv
        load_dotenv(env_file)

    raw = _load_yaml(_CONFIG_DIR / "settings.yaml")
    settings = Settings(**raw, raw=raw)
    settings = _apply_env_overrides(settings)
    return settings


# ── Watchlist loader ────────────────────────────────────────
class StockEntry(BaseModel):
    symbol: str
    name: str
    sector: str
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    options_exchange: str | None = None    # derivatives exchange (DTB, ICEEU, OSE, etc.)
    contract_size: int = 100          # options multiplier (100 for US/EU, varies for Japan)
    div_yield: float | None = None
    category: Literal["growth", "dividend"] = "growth"

    @property
    def opt_exchange(self) -> str:
        """Return the options exchange — falls back to stock exchange if not set."""
        return self.options_exchange or self.exchange


@lru_cache(maxsize=1)
def get_watchlist() -> list[StockEntry]:
    """Load the portfolio watchlist (watchlist.yaml)."""
    raw = _load_yaml(_CONFIG_DIR / "watchlist.yaml")
    stocks: list[StockEntry] = []
    for item in raw.get("growth", []):
        item["symbol"] = str(item["symbol"])
        stocks.append(StockEntry(**item, category="growth"))
    for item in raw.get("dividend", []):
        item["symbol"] = str(item["symbol"])
        stocks.append(StockEntry(**item, category="dividend"))
    return stocks


@lru_cache(maxsize=1)
def get_options_universe() -> list[StockEntry]:
    """
    Load the options trading universe (options_universe.yaml).
    This is the top 50 stocks ranked by options_score (fundamentals + liquidity).
    Generated monthly by the screener job running on portfolio port 7496.
    Falls back to watchlist.yaml if options_universe.yaml does not exist yet.
    """
    options_path = _CONFIG_DIR / "options_universe.yaml"
    if not options_path.exists():
        import logging
        logging.getLogger(__name__).warning(
            "options_universe.yaml not found — falling back to watchlist.yaml. "
            "Run the monthly screener to generate it."
        )
        return get_watchlist()

    raw = _load_yaml(options_path)
    stocks: list[StockEntry] = []
    for item in raw.get("stocks", []):
        item["symbol"] = str(item["symbol"])
        # tier field in options_universe maps to category for StockEntry
        tier = item.pop("tier", "growth")
        category = "dividend" if tier == "dividend" else "growth"
        # Remove options-specific fields not in StockEntry
        for key in ["options_score", "options_liquidity", "rank"]:
            item.pop(key, None)
        try:
            stocks.append(StockEntry(**item, category=category))
        except Exception:
            pass
    return stocks

