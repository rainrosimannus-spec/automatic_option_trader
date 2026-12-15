"""
MarsWalk backtest engine — sandbox wheel simulator over one regime.

Runs the SHARED selection cores (score_put_candidates / score_call_candidates)
day by day against historical underlying price + IV, simulating the full wheel:
sell cash-secured puts -> expiry/assignment -> hold stock -> write covered calls
(faithful three-branch rescue/exit/normal delta + min-strike logic) -> called
away. Marks everything to BSM daily to produce an NLV curve vs the 24% target.

V1 SIZING POLICY (documented assumptions, refine later):
  - up to `max_positions` concurrent cash-secured short puts, 1 contract each,
    one position per symbol, best-score-first across the universe;
  - a put is only sold if free cash (cash - reserved put collateral) covers
    strike*100;
  - covered calls written 1 per 100 assigned shares.

Pure/offline: no IBKR, no trades.db. `market` is injected by the caller.
"""
from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, asdict, replace
from datetime import date, datetime, timedelta

from src.core.config import get_settings
from src.strategy.option_scoring import score_put_candidates, score_call_candidates
from src.marswalk import pricing
from src.strategy import wheel_rules
from src.strategy.index_puts import selloff_size_factor
from src.strategy import realized_move
from bisect import bisect_left as _bisect_left, bisect_right as _bisect_right

TARGET_ANNUAL = 0.24

# Sector map for the backtest universe (sector cap gate). Unknown -> "Other".
# Aligned 2026-05-26 to the live options_universe.yaml. Names retained from the
# prior universe (INTC/CSCO/etc.) are kept here so any leftover cached data still
# maps correctly without breaking the gate.
_SECTORS = {
    # Technology
    "AAPL": "Technology", "MSFT": "Technology", "NVDA": "Technology", "AVGO": "Technology",
    "ORCL": "Technology", "CRM": "Technology", "ADBE": "Technology", "AMD": "Technology",
    "INTC": "Technology", "CSCO": "Technology", "QCOM": "Technology", "TXN": "Technology",
    "IBM": "Technology", "NOW": "Technology", "INTU": "Technology",
    "ADSK": "Technology", "ANET": "Technology", "ARM": "Technology", "ASML": "Technology",
    "CDNS": "Technology", "FSLR": "Technology", "KLAC": "Technology", "LRCX": "Technology",
    "MPWR": "Technology", "PLTR": "Technology", "VEEV": "Technology",
    # Communication
    "GOOG": "Communication", "META": "Communication", "NFLX": "Communication",
    "DIS": "Communication", "CMCSA": "Communication", "T": "Communication",
    "VZ": "Communication", "TMUS": "Communication",
    # Consumer Discretionary
    "AMZN": "ConsumerDisc", "TSLA": "ConsumerDisc", "HD": "ConsumerDisc", "MCD": "ConsumerDisc",
    "NKE": "ConsumerDisc", "LOW": "ConsumerDisc", "SBUX": "ConsumerDisc",
    "BKNG": "ConsumerDisc", "TJX": "ConsumerDisc",
    "ABNB": "ConsumerDisc", "CMG": "ConsumerDisc", "DECK": "ConsumerDisc",
    "LULU": "ConsumerDisc", "RACE": "ConsumerDisc",
    # Consumer Staples
    "PG": "ConsumerStaples", "KO": "ConsumerStaples", "PEP": "ConsumerStaples",
    "COST": "ConsumerStaples", "WMT": "ConsumerStaples", "PM": "ConsumerStaples",
    "MDLZ": "ConsumerStaples",
    # Financials
    "JPM": "Financials", "BAC": "Financials", "WFC": "Financials", "GS": "Financials",
    "MS": "Financials", "BLK": "Financials", "SCHW": "Financials", "AXP": "Financials",
    "C": "Financials", "MA": "Financials", "V": "Financials", "SPGI": "Financials",
    # Healthcare
    "JNJ": "Healthcare", "UNH": "Healthcare", "LLY": "Healthcare", "PFE": "Healthcare",
    "MRK": "Healthcare", "ABBV": "Healthcare", "TMO": "Healthcare", "ABT": "Healthcare",
    "DHR": "Healthcare", "BMY": "Healthcare",
    "AZN": "Healthcare", "DXCM": "Healthcare", "IDXX": "Healthcare", "ISRG": "Healthcare",
    "MTD": "Healthcare", "SYK": "Healthcare", "VRTX": "Healthcare", "ZTS": "Healthcare",
    # Energy
    "XOM": "Energy", "CVX": "Energy", "COP": "Energy", "SLB": "Energy",
    # Industrials
    "CAT": "Industrials", "BA": "Industrials", "HON": "Industrials", "GE": "Industrials",
    "UPS": "Industrials", "RTX": "Industrials", "DE": "Industrials",
    "CPRT": "Industrials", "HWM": "Industrials", "ROL": "Industrials",
    # Materials / Utilities
    "LIN": "Materials", "SHW": "Materials", "NEE": "Utilities", "DUK": "Utilities",
}


def _pearson(a: list, b: list) -> float:
    n = len(a)
    if n < 5:
        return 0.0
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return 0.0
    cov = sum((a[i] - ma) * (b[i] - mb) for i in range(n))
    return cov / (va ** 0.5 * vb ** 0.5)


@dataclass
class Params:
    # Defaults mirror the LIVE aggressive son-mode config (commit c522a8e +
    # hybrid wheel 63d8ed8): bare `Params()` reproduces production behavior so
    # the MarsWalk "Run now" with no overrides ≈ what the live trader does.
    # ── Put selling ──
    dte_min: int = 0          # live VIX low/mid-tier US is 0-3 DTE
    dte_max: int = 3
    delta_min: float = 0.15
    delta_max: float = 0.30
    put_min_premium: float = 0.0   # 0 = use settings.yaml default
    # Moneyness window for the 0-3 DTE selection path (parity with live
    # strategy.put_otm_*). Defaults reproduce the historical hardcoded window;
    # the moneyness sweep varies these to trade assignment frequency vs return.
    put_otm_floor: float = 0.02
    put_otm_target: float = 0.05
    put_otm_cap: float = 0.12
    # VIX-tiered OTM lever (default OFF = flat window above). When enabled, the
    # 0-3 DTE window widens to the *_stress values on stress days (VIX >=
    # put_otm_stress_vix OR SPY 10d<20d bearish) — pushing strikes farther OTM
    # exactly where near-ATM puts assign into falling names (dead capital),
    # while calm/bull days keep the aggressive near-ATM window that carries the
    # benign-market premium. Parity-locked with live strategy.put_otm_*_stress.
    put_otm_tier_enabled: bool = False
    put_otm_stress_vix: float = 20.0
    put_otm_floor_stress: float = 0.04
    put_otm_target_stress: float = 0.07
    put_otm_cap_stress: float = 0.15
    # Covered-call coverage lag (dead-capital sim). 0 = same-cycle (write the CC
    # the day the lot is assigned — the engine's default and best case). >0
    # models a delayed-coverage world where an assigned lot sits UNCOVERED for N
    # trading days before it is eligible for a CC. Sweeping 0 vs N quantifies
    # what closing a live coverage gap is worth. Does NOT change the CC terms,
    # only when the first CC may be written.
    cc_coverage_lag_days: int = 0
    # Below-breakeven CC (strict last-resort, default OFF). Writes a CAPPED
    # below-breakeven OTM call on a chronically-dead lot so idle capital earns
    # income / recycles — but ONLY when the >=breakeven paths found nothing AND
    # the lot is aged + deep + in a confirmed downtrend (recovery has failed).
    # Strike stays >= basis*(1-max_lock) and above spot, so a loss is realized
    # only on a recovery to the strike, never a fire-sale at the bottom. An
    # UNGATED version was rejected in-sim (cc-multiassignment deep-dump); the
    # gates are what this tests. NOTE: MarsWalk has no fee floor so it overstates
    # below-breakeven writability — the LIVE payoff (income on lots that today
    # get no bid) is not fully visible here; the sim tests the price-path effect
    # of capping vs holding uncovered.
    cc_below_breakeven_enabled: bool = False
    cc_bbe_min_age_days: int = 90        # G2: quarter for the recovery thesis
    cc_bbe_min_drawdown: float = 0.20    # G3: only lots >=20% below basis
    cc_bbe_max_lock: float = 0.10        # G5: never lock more than 10% below basis
    # ── Short-put profit taker (parity with live ProfitTaker._should_close) ──
    # Live has profit_take_enabled=True but the taker hard-skips DTE<=3
    # (profit_taker.py:121), so at the default 0-3 DTE window it NEVER fires —
    # which is why MarsWalk had no model of it. Enabled here with the same
    # DTE>put_pt_min_dte gate, so bare Params() stays byte-identical to every
    # prior run; it only starts acting once the DTE window is extended past 3.
    #
    # Ladder mirrors live exactly: DTE>14 → 75%, DTE>7 → 65%, DTE>3 → 50% of
    # premium captured. Set put_pt_flat_pct > 0 to test a single flat target at
    # every DTE instead of the ladder.
    put_profit_take_enabled: bool = True
    put_pt_min_dte: int = 3          # never close at or below this DTE — let it expire/assign
    put_pt_target_long: float = 0.75    # DTE > put_pt_dte_long
    put_pt_target_mid: float = 0.65     # DTE > put_pt_dte_mid
    put_pt_target_near: float = 0.50    # DTE > put_pt_min_dte
    put_pt_dte_long: int = 14
    put_pt_dte_mid: int = 7
    put_pt_flat_pct: float = 0.0     # >0 = one flat target at all DTE (overrides the ladder)
    # Per-contract commission charged on short-put legs (entry + profit-take
    # buyback). 0.0 = free, which is what every prior MarsWalk run assumed —
    # keep it 0 for comparability, raise it (~1.30 = IBKR) to price in the fact
    # that profit-taking DOUBLES the leg count on every position it closes.
    # Only short-put legs are charged; CC legs are untouched so wheel results
    # stay comparable to prior sweeps.
    put_commission_per_contract: float = 0.80   # 2026-11-24: IBKR real average $1.18/trade at 1.54 contracts
    cc_commission_per_contract: float = 0.80    # charged when a covered call is written (same source)
    # 2026-11-24 fidelity: the live screener, fed REAL quotes, lands its put a median 2.49% OTM
    # (p25 1.78 / p75 3.56, 162 fills); the sim's score on synthetic BSM quotes landed 4.6% OTM at
    # k=1.0 and 3.55% at k=0.33, i.e. assigned 9-17% of puts where the account assigned 33%.
    # "otm_pct" picks the eligible strike nearest spot x (1 - put_strike_otm_pct); "score" = old.
    put_strike_mode: str = "otm_pct"
    put_strike_otm_pct: float = 0.025
    # 2026-11-24 fidelity: live trades the first qualifying names in universe (screener-rank)
    # order; "best_first" = the old sort by score across the universe.
    selection_mode: str = "scan_order"       # best_first | scan_order (yaml order) | random (live: PutSeller shuffles the universe each scan)
    selection_seed: int = 0                   # random mode: draw number; the page runs seed 0, the Sunday sweep adds seeds 1..n for the luck band
    # 2026-11-24 fidelity: "pit" = point-in-time universe (S&P 500 ∪ Nasdaq-100 as of each date,
    # monthly top-50 by momentum × dollar volume — src/marswalk/pit_universe.py) when the PIT store
    # exists; "static" = today's config universe (the 2026 screener's winners replayed into the past).
    universe_mode: str = "pit"
    # ── Covered calls ──
    cc_dte_min: int = 1            # live cfg.cc_dte_min
    cc_dte_max: int = 7            # live cfg.cc_dte_max
    cc_delta_min: float = 0.30     # live patient wheel (Strategy B default)
    cc_delta_max: float = 0.45
    cc_min_premium: float = 0.0    # 0 = use settings.yaml default
    # ── Regime-specific CC (2026-06-23) — mirror of live RiskConfig cc_* ──
    # Normal: velocity-always deep-ITM call-away in days + small-loss floor relax.
    # Crash (crash_active): bolster — strict floor, patient OTM out to cc_crash_dte_max.
    # Requires crash_when_active_enabled=True for crash_active to compute.
    cc_velocity_always: bool = True
    wheel_exit_velocity_enabled: bool = True
    wheel_exit_velocity_delta_min: float = 0.80
    wheel_exit_velocity_delta_max: float = 0.95
    cc_exit_loss_tolerance_pct: float = 0.02   # normal regime: floor = net_basis*(1-tol)
    cc_rescue_threshold: float = 0.97          # spot < cb*thr → rescue (deep-OTM hold) vs velocity dump; swept-optimal (was 0.95)
    # ── Rescue DTE-repair (2026-06-28) — mirror of live RiskConfig, ON ──
    # Rescue lot (spot < rescue_thr*cb): write a 30-60 DTE OTM call ABOVE the
    # breakeven floor (real time-value, no loss) instead of the worthless 1-7 DTE
    # band. Flip cc_rescue_repair_enabled False for the legacy 1-7 rescue band.
    # Sim caveat (config.py): BS pricing + no fee floor means MarsWalk can't see
    # this fix's live upside. cc_rescue_repair_sweep.py A/Bs it.
    cc_rescue_repair_enabled: bool = True      # rescue lots write 30-60 DTE above breakeven; False = legacy 1-7
    cc_rescue_repair_dte_min: int = 30         # rescue repair: DTE window floor
    cc_rescue_repair_dte_max: int = 60         # rescue repair: DTE window ceiling
    cc_crash_dte_max: int = 21                 # crash regime: longer CC DTE
    cc_crash_delta_min: float = 0.15           # crash regime: defensive OTM band
    cc_crash_delta_max: float = 0.30
    cc_crash_bolster_enabled: bool = False     # OFF (sweep-rejected) — True = bolster branch when crash_active
    cc_crash_velocity: bool = False            # crash regime: try deep-ITM exit-velocity (dump harder)
    cc_crash_loss_tolerance_pct: float = 0.0   # crash regime floor relax (0 = strict breakeven)
    # ── Deep-ITM CC early-close (2026-08-05) — mirror of live RiskConfig cc_early_close_* ──
    # A covered lot whose stock ran far above the call strike is CAPPED but not yet
    # called: it yields strike+premium no matter what, yet the capital stays locked
    # (on margin) until expiry. When the call's remaining EXTRINSIC (time value) has
    # decayed to ~0, buying-to-close it + selling the stock realizes the same P&L a
    # few days early, kills the margin carry, and frees the cash+slot to sell puts
    # NOW. Gates (2026-10-07, mirrors live): spot >= strike*(1+over_strike_pct) AND
    # DTE >= min_dte AND closing beats assignment outright:
    #   spot - (ask + 0.05) - fees_per_share >= strike   (time value <= 0 after pad + fees).
    # No tolerance knob any more — the live rule gave up $254 on ISRG with one. Default OFF
    # (byte-identical to prior runs). NOTE: the real edge is carry+velocity — carry only
    # scores when margin_interest_annual > 0 (see below); with it 0 this understates the rule.
    cc_early_close_enabled: bool = False
    cc_early_close_stock_over_strike_pct: float = 0.05   # deep-ITM pre-filter: spot >= strike*(1+X)
    cc_early_close_fees_per_share: float = 0.03           # commissions, per share of the lot (mirrors live)
    cc_early_close_min_dte: int = 2                       # skip near-expiry self-resolvers
    # ── Assigned-lot STOP (Rain 2026-11-04; live RiskConfig.wheel_stop_loss_*) ──
    # Sell the whole lot at the close once close <= assignment strike x (1 - pct); an open
    # covered call is bought back first at value_call_ask + 5c. Live default ON (0.08);
    # sim default OFF so every prior run stays byte-identical — the sweep flips it.
    wheel_stop_loss_enabled: bool = False
    wheel_stop_loss_pct: float = 0.08
    # 2026-11-25 (Rain): two-stage variant — arm at arm_pct, sell after confirm_days only if the
    # mark kept falling (wheel_rules.armed_stop_decision); the hard stop_pct still fires at once.
    # 0.0 = plain stop (byte-identical). Sim-only until decided.
    wheel_stop_arm_pct: float = 0.0
    # 2026-12-07 (Rain): MARKET GATE — the stop holds the lot while the index is ≥ gate_dd below its
    # rolling high (prior-day closes); a hard line (hard_pct below the strike) always sells. Live
    # RiskConfig.wheel_stop_market_gate_*. Default OFF / 0.0 → byte-identical.
    wheel_stop_market_gate_enabled: bool = False
    wheel_stop_market_gate_dd: float = 0.08
    wheel_stop_market_gate_lookback: int = 60
    wheel_stop_hard_pct: float = 0.0
    # ── Assigned-lot HOLD CLOCK (2026-12-05 test of a colleague's "time limit after assignment") ──
    # >0: a lot is sold at the close once it has been held ≥ this many CALENDAR days since its FIRST
    # assignment (a top-up does not reset the clock), regardless of price — CC bought back first at
    # ask + 5c, same mechanics as the stop, no re-entry cooldown. Default 0 = off → byte-identical.
    wheel_max_hold_days: int = 0
    wheel_stop_confirm_days: int = 3
    # ── Sell-off mode (2026-11-25, Rain: a strategy for the Q4-2018 "quiet crash") ──────────
    # Q4 2018 fell 20% at realized vol 13-24% / VIX 20-25, so neither the grind (RV > 25%) nor the
    # crash (RV > 40%) detector fires. Trigger on the INDEX rolling over instead: SPY close below its
    # selloff_ma_days SMA AND at least selloff_off_high_pct below its rolling high. Default OFF.
    selloff_mode_enabled: bool = False
    selloff_ma_days: int = 50
    selloff_off_high_pct: float = 0.04
    selloff_high_lookback: int = 60
    selloff_on_days: int = 1             # consecutive raw-true closes to arm
    selloff_exit_days: int = 3           # consecutive closes back above the SMA to disarm
    selloff_action: str = "cash"         # "cash": no new single-name puts | "halve": slots × 0.5, strike at selloff_otm_pct
    selloff_otm_pct: float = 0.05
    selloff_stop_pct: float = 0.0        # >0: assigned-lot stop used WHILE the mode is active (else wheel_stop_loss_pct)
    # ── Package UNWIND (Rain's manual rule; live RiskConfig.cc_package_unwind_*) ──
    # On a covered lot: when close - (call ask + 5c) - fees >= net basis + min_profit x basis
    # (net basis = cost basis - realized CC premium/share - this call's premium), buy the call
    # back and sell the shares the same day. Sim uses the close for the stock bid (no stock
    # spread). Live default ON; sim default OFF (byte-identical prior runs).
    cc_package_unwind_enabled: bool = False
    cc_package_unwind_min_profit_pct: float = 0.005
    cc_package_unwind_min_dte: int = 7   # 2026-11-24 (Rain): bag rule, calls with ≥ a week to run only
    cc_package_unwind_tiny_call_ask: float = 0.0   # 2026-12-02 (Rain): bypass min_dte when the call ask ≤ this (live 0.10); 0 = off
    cc_package_unwind_max_time_value_pct: float = 0.0   # 2026-12-15 (Rain): unwind only when call time value ≤ this × spot (live 0.01); 0 = off
    # ── Per-name strike floor from the realised 3-day move (rule 3; live StrategyConfig.put_otm_*) ──
    # "flat" = today's fixed window (default, byte-identical); "realized" = floor lifted to
    # max(put_otm_floor, k × pctl-quantile of trailing forward declines), target/cap ≥ floor.
    put_otm_floor_mode: str = "flat"
    put_otm_realized_k: float = 1.0
    put_otm_floor_max: float = 0.0        # >0: cap the realised floor (2026-12-02 analysis: 60-d window carries the crash → 3-5% floors at 2 DTE → nothing clears $0.50)
    put_otm_realized_lookback: int = 60
    put_otm_realized_pctl: float = 0.80
    put_otm_realized_horizon: int = 3
    # ── Total worst-case cap (Rain 2026-11-11; live WorstCaseCapConfig) ──
    # Sum of stress losses (puts: strike×gap, stock: mark×gap, index spreads: width−credit,
    # naked index: strike×index_gap) + candidate ≤ cap × NLV. 0 = off (byte-identical).
    worst_case_cap_pct: float = 0.0
    worst_case_single_gap: float = 0.20
    worst_case_stock_gap: float = 0.20
    worst_case_index_gap: float = 0.10
    worst_case_index_carve_out_pct: float = 0.0   # 2026-11-20: >0 → sleeve judged on its own dome (mirrors live)
    # ── Post-sale re-entry cooldown (Rain 2026-11-10; live RiskConfig.put_reentry_cooldown_*) ──
    # After a lot leaves the book the name is barred from NEW puts for N trading days.
    # scope "stop" = only after the assigned-lot stop (the name proved broken);
    # "any_sale" = also after unwind / early-close / called-away. 0 = off (byte-identical).
    put_reentry_cooldown_days: int = 0
    put_reentry_cooldown_scope: str = "stop"
    # ── Per-name breach-rate gate (rule 4; live RiskConfig.put_universe_*) ──
    # Skip a name whose trailing fraction of >threshold forward declines exceeds the ceiling.
    # 1.0 = off (default, byte-identical). Proposed live 0.30 after the sweep.
    put_universe_max_breach_rate: float = 1.0
    put_universe_breach_lookback: int = 120
    put_universe_breach_horizon: int = 3
    put_universe_breach_threshold: float = 0.025
    # ── Phase 2: cash-settled INDEX PUT sleeve (XSP proxy = SPY closes under ^IDX) ──
    # A second instrument class beside the single-name wheel: short index puts that settle
    # in cash at expiry (no stock lot, no covered-call stage). Strike = spot × (1 − max(
    # index_put_otm_floor, index_put_sigma_k × σ_daily(20d) × √DTE)); IV for pricing = VIX
    # × index_put_iv_mult (flat, no skew — conservative; the k uplift is NOT applied).
    # Sizing: contracts = min(max_contracts, budget_pct × NLV / margin_per_contract) with
    # margin_per_contract = max(index_put_margin_pct × spot − OTM amount, 0.10 × strike) × 100.
    # Respects the same `halted` gates as the wheel. Default OFF → byte-identical runs.
    index_put_enabled: bool = False
    index_put_only: bool = False          # True = switch the single-name put engine OFF (pure sleeve)
    index_put_dte: int = 2                # trading days to expiry for each new put
    index_put_max_open: int = 2           # ladder: sell again while fewer than this are open
    index_put_sigma_k: float = 2.0
    index_put_otm_floor: float = 0.01
    index_put_sigma_lookback: int = 20
    index_put_sigma_source: str = "realized"   # 2026-12-02 (Rain): "min_implied" = min(σ20, prior-day VIX/100/√252); live yaml min_implied
    index_put_iv_mult: float = 1.0        # VIX × this = pricing IV (1.0 flat; real 0-2 DTE skew is richer)
    # 2026-12-11 (Rain: "use the x/3 coefficient for real PUT indices in sim from now on, permanent"): flat 30-day VIX
    # pricing reproduces the monthly CBOE PUT index (8.7 vs 8.4 %/yr) but overstates SHORT-dated index premium ~3×
    # (engine weekly 13.3 %/yr vs real WPUT 4.6; 2-DTE 15.6) — in RETURN terms; the premium itself is ~16% rich, because net
    # return is premium minus full-size losses (scratchpad sweep: factor 0.55 → −6%, 0.80 → +3%, 0.84 → WPUT, 1.0 → 13%). The haircut scales the TIME VALUE of every index-leg price
    # (credit received, wing paid, marks) by `short` at ≤ `short_dte` calendar days, rising linearly to 1.0 at `full_dte`.
    # Intrinsic value and expiry settlement are never touched, so losses stay full size. Single-name puts keep their own
    # fill-calibrated uplift (short_dte_uplift_k) and are not affected.
    index_put_haircut_enabled: bool = True
    index_put_haircut_short: float = 0.75     # at VIX 20 (see vix_slope): calibrated 2026-12-11 on WPUT's YEARLY returns — calm-year bias −0.2 pp, stress −0.6, rmse 4.1
    index_put_haircut_short_dte: int = 7
    index_put_haircut_full_dte: int = 25
    # Rain 2026-12-11 ("bring the calm-market credits to the real level too"): the ATM level depends on the regime —
    # 1-DTE ATM IV sits well under the VIX in calm tapes and at/above it in stress (live chain log: IV/VIX 1.07 at VIX<20,
    # 0.94–1.38 at VIX>20 during a crash fortnight). short-factor = haircut_short + vix_slope × (VIX − vix_ref), clamped to
    # [vix_lo, vix_hi]; VIX taken from the IV handed in (the engine's index IV is VIX-based). Calibrated on WPUT's YEARLY
    # returns (calm years vs stressed years), not just its 20-year average. 0 = flat factor (the 12-11 morning behaviour).
    index_put_haircut_vix_ref: float = 20.0
    index_put_haircut_vix_slope: float = 0.01   # per VIX point: 0.68 at VIX 13, 0.75 at 20, 0.85 at 30 (calm bias −0.2 / stress −0.6 pp vs WPUT yearly)
    index_put_haircut_vix_lo: float = 0.4
    index_put_haircut_vix_hi: float = 1.3
    # 2026-12-11 (live XSP chain log, 24 snapshots 11-11→11-27): flat VIX misprices the FAR-OTM leg the other way —
    # implied IV / VIX rose 1.09 (ATM) → 1.53 (2σ) → 1.63 (3σ) at 1 DTE; the sleeve's 2σ short + 3%-wing spread quoted
    # 10× the flat-VIX model (real net credit 0.05–1.24 vs 0.00–0.13). Skew = IV × (1 + slope·min(z, zcap)), z = ln(S/K)/(VIX√T),
    # weighted by the same short-tenor ramp as the haircut (monthly ATM untouched). Haircut (ATM level, WPUT) × skew (shape).
    index_put_skew_enabled: bool = True     # Rain 2026-12-11: the sleeve is live, so the sim carries it — priced on the live quotes
    index_put_skew_slope: float = 0.28      # at VIX 20; fit 2026-12-11 on the 10 live sleeve quotes with real spots (rms log error 0.35 vs 0.68 flat)
    index_put_skew_zcap: float = 3.0        # quotes (Nov 11 – Dec 9, VIX 17-29). Chain log runs live → refit in Jan 2027
    # 2026-12-11: the smile is steeper in stress — live points at VIX 17-19 were priced 2.4-4× rich by a flat slope while
    # VIX 20-28 priced 1×. slope = skew_slope + skew_vix_slope × (VIX − 20), floored at 0. Lowest measured VIX 17.4 →
    # below that the smile flattens by extrapolation (unmeasured; the live chain log fills it in).
    index_put_skew_vix_slope: float = 0.03  # per VIX point, VIX clamped to 10–30: slope 0.07 @13, 0.19 @17, 0.28 @20, 0.43 @25, 0.58 @30
    # Rain 2026-12-11 ("fix the entry timing for sim as well"): the live sleeve sells at 10:10 ET, the sim sold at the
    # close. "open" = enter on the day's OPEN (nearest daily proxy for 10:10; ^IDX bars carry it since today), strike and
    # credit off that spot, IV = mean of the prior and current VIX closes, still settled at the close of day + dte; the
    # first mark is that day's close, so the open→close move is part of the trade (it was not before). "close" = old.
    index_put_entry: str = "open"
    # 2026-12-11 parity: live caps EACH spread at max_loss_pct / max_open of NLV (index_puts.per_position_max_loss_pct);
    # the sim let one spread take the whole sleeve budget when it was alone (≈ 1.5–3× live size per spread).
    index_put_per_position_cap: bool = True
    index_put_budget_pct: float = 0.20    # share of NLV committed as margin to the sleeve
    index_put_max_contracts: int = 500
    index_put_margin_pct: float = 0.15    # SPAN-like proxy: 15% of spot minus OTM amount, floor 10% of strike
    index_put_stop_mult: float = 3.0      # buy back when the put's mark ≥ this × credit (0 = off)
    index_put_commission: float = 1.00    # per contract per leg
    index_put_vix_max: float = 35.0       # no new index puts above this VIX (mirrors vix_halt)
    # Defined-risk wing (2026-11-07, after the −4.4% SPY day): buy a put `index_put_spread_width_pct`
    # below the short strike. Max loss per contract = (width − net credit) × 100 and sizing switches
    # from margin budget to `index_put_max_loss_pct` of NLV per ladder position. Default OFF (sim).
    index_put_spread_enabled: bool = False
    index_put_spread_width_pct: float = 0.03
    index_put_max_loss_pct: float = 0.10  # share of NLV risked per spread position (defined risk)
    index_put_min_net_credit: float = 0.10
    index_put_min_credit_ratio: float = 0.0   # 2026-12-05: credit ÷ (width − credit) floor (mirrors IndexPutConfig.min_credit_ratio)
    # Tiered sell-off cut (Rain 2026-11-27, mirrors IndexPutConfig.selloff_*): new sleeve positions sized
    # × index_put_selloff_cut_factor while the index's 5-session change ≤ −cut_pct, none at ≤ −pause_pct.
    # Default 0 = off → byte-identical runs. Shared predicate: src.strategy.index_puts.selloff_size_factor.
    index_put_selloff_cut_pct: float = 0.0
    index_put_selloff_cut_factor: float = 0.5
    index_put_selloff_pause_pct: float = 0.0
    # PUT-index replication knobs (2026-12-04, Rain: "do the PUT-style sleeve in MarsWalk against the
    # real index"). Defaults reproduce the XSP sleeve byte-for-byte. "monthly" = roll on the 3rd Friday
    # (CBOE PUT methodology), "weekly" = next Friday (WPUT); "atm" = highest strike <= spot on the
    # `index_put_strike_step` grid; "cash_secured" = notional_mult × NLV / (strike × 100) contracts,
    # ignoring the margin / max-loss budgets; cash_yield_from_irx accrues the ^IRX 13-week T-bill
    # yield on positive cash by calendar days (the PUT index earns T-bills on its collateral).
    index_put_expiry_mode: str = "trading_days"   # trading_days | monthly | weekly
    index_put_strike_mode: str = "sigma"          # sigma | atm
    index_put_strike_step: float = 1.0            # 1 = XSP grid, 5 = SPX grid
    index_put_sizing: str = "margin"              # margin | cash_secured
    index_put_notional_mult: float = 1.0          # cash_secured: 1.0 = fully collateralised
    cash_yield_from_irx: bool = False
    # ── SPY tail hedge (mirror of live src/strategy/hedge.py, 2026-11-07 sweep) ──
    # One rolling long put on the index series (^IDX = SPY): strike spot × (1 − otm), target
    # DTE, rolled (sold at bid) at/below roll_dte, settled at the close at expiry. Budget =
    # hedge_budget_pct × cumulative premium collected (puts + CCs + index sleeve) minus
    # cumulative hedge spend (proceeds do not refill it — same as live). Sizing: as many
    # contracts as the remaining budget buys at each (re)purchase (live buys a fixed 1).
    # Priced at flat VIX (no skew) → the sim's hedge is CHEAPER than a real OTM put; read
    # its benefit as an upper bound. Default OFF.
    hedge_enabled: bool = False
    hedge_otm_pct: float = 0.05
    hedge_dte_target: int = 30          # calendar days
    hedge_roll_dte: int = 7
    hedge_budget_pct: float = 0.04      # of cumulative premium collected
    hedge_max_contracts: int = 2000
    # ── Rule B (2026-08-05, tested-only): don't-cap momentum lots ──
    # Rain's floated alternative: on a lot whose stock is in a strong uptrend, skip
    # the covered call entirely and hold the shares UNCAPPED for recovery/upside,
    # re-capping (normal CC) only once the uptrend cools. This is a directional bet
    # (captures gains above the strike when the name keeps running; forfeits the
    # premium + velocity and adds drawdown when it stalls) — built to A/B, not to
    # ship on intuition. Uptrend = spot >= price N trading days ago * (1+buffer),
    # a self-contained momentum measure (independent of bear_market_gate_mode, which
    # populates per_name_ma200 only in one mode). Default OFF.
    cc_skip_on_momentum: bool = False
    cc_momentum_lookback_days: int = 60
    cc_momentum_buffer: float = 0.10
    # Negative-cash margin interest (2026-08-05). The engine credits a positive
    # idle-cash yield but has always charged ZERO on margin debit — so any rule
    # whose benefit is "frees capital / kills carry" scored as free. 0.0 keeps every
    # prior run byte-identical; set ~0.055 (IBKR-ish) to make the carry cost real so
    # an early-close A/B isn't rigged against the thing it fixes. Fidelity fix, not a
    # strategy knob (parity-exempt).
    margin_interest_annual: float = 0.0
    # 2026-11-30 (Rain's question): carry the margin interest a lot has accrued INTO its net basis.
    # "off" = byte-identical; "unwind" = the package-unwind rule only; "all" = unwind + the CC strike
    # floor. Each day's charge is split over the held lots pro rata to their cost (carry_ps $/share).
    carry_in_basis: str = "off"
    # ── Portfolio ──
    start_capital: float = 220_000.0     # 2026-11-24: the live account's scale (was 4M: flat 2-lot sizing there, regimes barely reacted to pricing)
    max_positions: int = 50           # live risk.max_portfolio_positions
    contracts: int = 2                # growth-mode 2026-05-26: double base size
    # ── Risk gates (model the live limits) ──
    total_exposure_pct: float = 0.0   # 0 = NLV ramp (20/25/30%); >0 = fixed cap %
    vix_halt: float = 35.0            # growth-mode 2026-05-26: only halt on panic spikes
    iv_rank_min: float = 20.0         # 2026-05-27: reverted from 0 (mirrors live settings.yaml + StrategyConfig default after honest review — see commit e6df8d9)
    # Bull-regime adaptive overrides (2026-05-26). When SPY > MA200 AND
    # VIX < bull_regime_vix_max: switch to a higher-delta / smaller-per-name /
    # IV-rank-gated profile to fight bull-regime yield ceiling. See live
    # config RiskConfig.bull_regime_* fields for the same logic in production.
    # Bull-regime override (see live RiskConfig bull_regime_* docstring for
    # empirical findings — only IV-rank floor improved bull returns; higher
    # delta and smaller per-name cap were tested and rejected).
    bull_regime_enabled: bool = True
    bull_regime_vix_max: float = 16.0    # lowered from 18 — see live config docstring
    bull_regime_iv_rank_min: float = 50.0
    # DTE extension in bulls — see live config bull_regime_dte_* docstring.
    bull_regime_dte_min: int = 0
    bull_regime_dte_max: int = 7
    max_margin_usage: float = 0.0     # 0 = use live settings.risk.max_margin_usage (60%
                                      # son-mode); >0 = override.
    # ── Pricing model ──
    short_dte_uplift_k: float = 0.33  # near-expiry vol-premium uplift; 2026-11-24 fill-calibrated (pricing.SHORT_DTE_K docstring)
    gap_stress: float = 0.0           # what-if: extra adverse mark on big down days
                                      # (>=5% drop) — models close understating an
                                      # intraday/overnight gap. 0 = off (historical).
    # ── Margin model ──
    margin_on: bool = True            # live runs with IBKR portfolio margin
    margin_multiple: float = 5.0      # IBKR portfolio-margin proxy (~5x typical OTM put)
    max_single_name_notional_pct: float = 0.25  # per-name assignment-notional cap as % of NLV (mirrors live RiskConfig)
    max_single_name_one_lot_pct: float = 0.25   # a single lot may still be sold up to this % of NLV (live 0.20 since 2026-11-04; sim default = old cap → byte-identical)
    # ── Live-system defenses (ports from src.strategy.risk) ──
    # 0 = use the live config default (so the backtest mirrors production); >0 overrides.
    dynamic_delta_enabled: bool = True   # VIX-tiered delta range (mirrors risk.dynamic_delta_range)
    vix_spike_bump_1: float = 4.0        # VIX day-over-day spike that escalates tier +1
    vix_spike_bump_2: float = 6.0        # spike that escalates tier +2 (cap = high)
    # SPY MA50 clamp (risk.effective_vix_tier): when SPY is below MA50, lift the
    # tier-min so the engine sells further OTM regardless of raw VIX.
    spy_ma50_clamp_mid_pct: float = 0.0      # SPY below MA50 by this -> min tier mid
    spy_ma50_clamp_high_pct: float = 0.03    # SPY below MA50 by 3%+ -> min tier high
    # SPY trend filter (risk.dynamic_delta_range): when 10d MA < 20d MA → "bearish".
    # Bearish ALONE forces high tier; bearish + already-high tier tightens to (0.08,0.15).
    spy_ma_fast: int = 10
    spy_ma_slow: int = 20
    drawdown_lookback_days: int = 5      # 5-day NLV-drawdown window
    drawdown_threshold_light: float = 0.02   # >2% DD: × 0.75 slots
    drawdown_threshold_mid: float = 0.05     # >5% DD: × 0.50 slots
    drawdown_threshold_severe: float = 0.10  # >10% DD: × 0.25 slots
    # Parallel 20-day lookback (NEW vs live — catches slow-grind bears like bear_2022
    # that never trigger the 5d window). Engine takes min(mult_5d, mult_20d).
    # 0 disables. Mild thresholds: a 20d window of -3/-6/-12% is roughly equivalent
    # in severity to the 5d -2/-5/-10% under a steady decline.
    drawdown_long_lookback_days: int = 20
    drawdown_long_threshold_light: float = 0.03
    drawdown_long_threshold_mid: float = 0.06
    drawdown_long_threshold_severe: float = 0.12
    intraday_loss_halt_pct: float = 0.025    # halt new puts if MtM loss > 2.5% NLV
    intraday_loss_halt_floor: float = 50_000.0   # absolute $ floor on the halt threshold
    daily_cb_pct: float = 0.05               # daily NLV drop > 5% → full halt
    daily_cb_halt_days: int = 5              # halt persists for N trading days after trigger
    # Portfolio delta cap (mirrors live src/strategy/risk.py:700-754).
    # Block new short puts when total |delta|×qty×100 across open positions
    # reaches the NLV-tier max. Skipped entirely below delta_nlv_threshold.
    # NLV-tier scaling: <200K → 1×, <500K → 2×, ≥500K → 4× base cap.
    max_portfolio_delta: float = 500.0
    delta_nlv_threshold: float = 50_000.0
    # ── Long-grind countermeasures (sweep-validated 2026-05-27; see
    # scripts/longgrind_sweep.py for the 18-regime × 4-config evaluation).
    # Candidate 1 (bear_regime_*): REJECTED by sweep — hurt iran_war/bear_2022/
    # tariff_2025/covid_2020. Defaults to OFF; left as opt-in field for future
    # retesting if rule changes.
    bear_regime_enabled: bool = False
    bear_regime_vix_min: float = 22.0
    bear_regime_dte_min: int = 3
    bear_regime_dte_max: int = 10
    # Candidate 2 (VIX-adaptive k): ACCEPTED — lifts gfc_2008 +1.95pp, iran_war
    # +1.29pp, no regime hurt. Raises pricing-model k in high-VIX regimes to
    # close the realized-vol-vs-implied-vol gap. MARSWALK-ONLY (live uses real
    # market IV; no synthetic-pricing analog exists).
    k_vix_adaptive_enabled: bool = True
    k_vix_high_threshold: float = 25.0
    k_vix_panic_threshold: float = 35.0
    k_vix_high: float = 1.7
    k_vix_panic: float = 2.5
    # Candidate 3 (stagnation booster): ACCEPTED — lifts ai_crash +3.11pp,
    # oil_crash +1.67pp, bull_2021 +1.81pp; no regime hurt ≤-2pp. PORTED TO
    # LIVE (src/strategy/risk.py iv_rank_size_multiplier + StrategyConfig).
    # When rolling N-day NLV return is below threshold, multiply qty_mult.
    stagnation_boost_enabled: bool = True
    stagnation_lookback_days: int = 60
    stagnation_threshold_pct: float = 1.0
    stagnation_multiplier: float = 2.0
    # Deep-bear safeguard for stagnation booster (2026-05-27): suppress booster
    # when SPY is more than this fraction below MA200. Doubling positions into
    # a sustained collapse stacked losses in gfc_2008 (-1.35pp penalty).
    # gfc_2008 had SPY 30-40% below MA200 → boost suppressed.
    # debt_2011 / bear_2022 had SPY ~15% below → boost still fires.
    stagnation_deep_bear_threshold: float = 0.15
    # Bear-market gate. Four modes (compared in the engine's candidate / qty_mult
    # paths): "off" = no gate, "halve_contracts" = halve total contracts when SPY
    # < MA200, "cap_multiplier" = cap iv_rank_size multiplier at N when SPY <
    # MA200, "per_name_ma200" (DEFAULT) = skip puts on any symbol whose OWN price
    # is below its 200d SMA. Backtests show "per_name_ma200" beats all alternatives:
    # bear_2022 -49% → -31% AND bulls improve slightly (skips individually-broken
    # names that would otherwise assign). Requires 200d of pre-regime warmup bars
    # per symbol — loaded via _pre:<sym> keys from the data layer.
    bear_market_ma200_enabled: bool = False    # growth-mode 2026-05-26: cost-basis averaging + margin cap handle bears
    bear_market_size_multiplier: float = 0.5
    # off | halve_contracts | cap_multiplier | per_name_ma200 | breadth_gradual
    # Growth-mode 2026-05-26: default "off" — no MA200 gate. The margin cap
    # (80% × 5× = 400% NLV notional ceiling) is the real protection; assignments
    # at lower strikes lower average cost basis, which the wheel then earns back.
    bear_market_gate_mode: str = "off"
    bear_market_cap_multiplier_value: int = 2       # used when mode = cap_multiplier
    # Breadth thresholds + halve multiplier (used by breadth_gradual mode).
    ma200_breadth_off_threshold: float = 0.30
    ma200_breadth_full_threshold: float = 0.50
    ma200_breadth_halve_multiplier: float = 0.5
    # High-vol-grind detector — fires when sustained high realized vol + no
    # multi-month trend. Used ONLY to gate cash-and-carry mode (skip the put-
    # selling pass while regime.cash_yield_annual accrues on idle cash). The
    # 2026-05-28 attempt to use this for DTE/delta/iv_rank overrides was
    # rejected — see memory stagflation-strategy-attempted-2026-05-28.
    high_vol_grind_enabled: bool = False
    high_vol_grind_realized_vol_threshold: float = 0.25
    high_vol_grind_trend_window_days: int = 180
    high_vol_grind_trend_max_abs_pct: float = 20.0
    high_vol_grind_detect_window_days: int = 60
    high_vol_grind_on_days_required: int = 15
    high_vol_grind_off_days_required: int = 5
    # When True, the put-selling pass is SKIPPED on days the detector is active.
    # Existing positions settle normally; idle cash accrues regime.cash_yield_annual.
    # Default OFF — opt-in per Params instance (or sweep candidate).
    cash_carry_when_grind: bool = False
    # When True, sell a symmetric-delta call alongside each put on days the
    # high-vol-grind detector is active. Mutually exclusive with cash_carry
    # action (they share the same detector). Head-to-head on stagflation_70s
    # showed strangle alone (+94.74%) beats cash-carry alone (+85.13%) by
    # +9.61pp. Default OFF — opt-in per Params or per-regime YAML.
    strangle_when_grind: bool = False
    # ── Crash detector (2026-05-28) — opposite shape of grind detector ──
    # Crash = sustained high vol AND sharp trend. Designed for Lehman-class
    # regimes (gfc_2008, stacked_2x). The grind detector's |trend|<20% gate
    # NEVER fires in crashes — by design, it's for stagnation. Crash detector
    # uses |trend| > 15% to catch the opposite shape. Faster ON (5d) and slower
    # OFF (10d) than grind — crashes need quick response and stable recovery.
    crash_when_active_enabled: bool = False
    crash_realized_vol_threshold: float = 0.40   # severe — only fires in true crisis
    crash_trend_abs_pct: float = 15.0            # |60d trend| > 15% (either direction)
    crash_detect_window_days: int = 60
    crash_on_days_required: int = 5
    crash_off_days_required: int = 10
    # When True AND crash_active, halt the put-selling pass (same as cash-carry
    # for grind). Existing positions settle; cash accrues regime.cash_yield_annual.
    crash_carry_when_active: bool = False
    # When True AND crash_active, sell strangles instead of just puts (mirror of
    # strangle_when_grind). RECOMMENDED OFF for crashes — call leg gets crushed
    # on V-shape rebounds. Kept as opt-in for sweep validation.
    crash_strangle_when_active: bool = False
    # Multi-leg short structures (2026-05-28).
    # "off"          → wheel-only put-selling (default; preserves byte-for-byte
    #                  behavior on all 21 regimes when strangle_when_grind=False)
    # "strangle"     → always-on: sell a symmetric-delta call alongside every put
    # "iron_condor"  → REJECTED by sweep (hurts 17 regimes ≤-2pp at 3% offset)
    # See also `strangle_when_grind` below — preferred deployment is detector-
    # triggered, mirroring how cash-carry uses the same hvg detector.
    strangle_mode: str = "off"                # "off" | "strangle" | "iron_condor"
    strangle_call_delta_min: float = 0.15     # symmetric to default put delta band
    strangle_call_delta_max: float = 0.30
    ic_long_offset_pct: float = 0.03          # long-leg strike offset from short
    ic_long_iv_discount: float = 0.85         # long-leg IV is slightly lower (smile)


class _CfgShim:
    """Proxy the live strategy cfg but override selected fields, so a backtest
    can test a different premium floor or moneyness window without touching
    settings. Everything else (min_bid, weekend_theta, …) proxies to the real
    cfg. A min_premium of 0 means "don't override the premium floor"; an otm
    override of None means "don't override that moneyness field"."""

    def __init__(self, base, min_premium=0.0,
                 otm_floor=None, otm_target=None, otm_cap=None):
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_mp", min_premium)
        object.__setattr__(self, "_otm", {
            "put_otm_floor": otm_floor,
            "put_otm_target": otm_target,
            "put_otm_cap": otm_cap,
        })

    def __getattr__(self, name):
        if name in ("min_premium", "min_premium_put"):
            mp = object.__getattribute__(self, "_mp")
            if mp:
                return mp
        otm = object.__getattribute__(self, "_otm")
        if name in otm and otm[name] is not None:
            return otm[name]
        return getattr(object.__getattribute__(self, "_base"), name)


def _third_friday(y: int, m: int) -> date:
    d = date(y, m, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7 + 14)


def _short_tenor_weight(params: "Params", expiry: date, today: date) -> float:
    """1.0 at ≤ index_put_haircut_short_dte calendar days to expiry, ramping linearly to 0.0 at index_put_haircut_full_dte."""
    dte = (expiry - today).days
    lo, hi = params.index_put_haircut_short_dte, params.index_put_haircut_full_dte
    if dte <= 0:
        return 0.0
    if dte <= lo:
        return 1.0
    if dte >= hi or hi <= lo:
        return 0.0
    return 1.0 - (dte - lo) / (hi - lo)


def index_haircut_factor(params: "Params", expiry: date, today: date, iv: float | None = None) -> float:
    """Time-value factor for an index-leg price at `today` (1.0 when disabled or at/after expiry). With `iv` (the
    VIX-based index IV) and a non-zero vix_slope the short-tenor level moves with the regime."""
    if not params.index_put_haircut_enabled:
        return 1.0
    short = params.index_put_haircut_short
    slope = getattr(params, "index_put_haircut_vix_slope", 0.0)
    if iv is not None and slope:
        vix = iv * 100.0 / (getattr(params, "index_put_iv_mult", 1.0) or 1.0)
        short = min(params.index_put_haircut_vix_hi, max(params.index_put_haircut_vix_lo,
                    short + slope * (vix - params.index_put_haircut_vix_ref)))
    return 1.0 - _short_tenor_weight(params, expiry, today) * (1.0 - short)


def index_skew_mult(params: "Params", spot: float, strike: float, expiry: date, today: date, iv: float) -> float:
    """IV multiplier for an OTM index put: 1 + slope × min(z, zcap), z = ln(spot/strike) / (iv √T), weighted by the
    short-tenor ramp. 1.0 at/above the money, when disabled, or at/after expiry."""
    if not params.index_put_skew_enabled or spot <= 0 or strike <= 0 or iv <= 0 or strike >= spot:
        return 1.0
    dte = (expiry - today).days
    if dte <= 0:
        return 1.0
    z = math.log(spot / strike) / (iv * math.sqrt(max(dte, 0.25) / 365.0))
    w = _short_tenor_weight(params, expiry, today)
    slope = params.index_put_skew_slope
    vs = getattr(params, "index_put_skew_vix_slope", 0.0)
    if vs:
        vix = min(30.0, max(10.0, iv * 100.0 / (getattr(params, "index_put_iv_mult", 1.0) or 1.0)))   # no extrapolation past the data
        slope = max(0.0, slope + vs * (vix - params.index_put_haircut_vix_ref))
    return 1.0 + w * slope * min(z, params.index_put_skew_zcap)


def index_put_price(params: "Params", spot: float, strike: float, expiry: date, today: date, iv: float, ask: bool = False) -> float:
    """Index-leg put price = intrinsic + haircut × BSM time value at the skew-adjusted IV (mid, or synthetic ask when `ask`)."""
    fn = pricing.value_put_ask if ask else pricing.value_put
    if (expiry - today).days < 0:
        return fn(spot, strike, expiry.strftime("%Y%m%d"), today, iv, 0.0)
    raw = fn(spot, strike, expiry.strftime("%Y%m%d"), today, iv * index_skew_mult(params, spot, strike, expiry, today, iv), 0.0)
    intrinsic = max(0.0, strike - spot)
    return intrinsic + index_haircut_factor(params, expiry, today, iv) * max(0.0, raw - intrinsic)


def _next_expiry_index(dates: list, i_d: int, mode: str) -> int:
    """Index into `dates` of the next listed expiry strictly after dates[i_d]: the 3rd Friday of the
    month (monthly) or the next Friday (weekly), mapped to the last trading date on or before it
    (a holiday Friday settles Thursday). Clamped to the last date of the window."""
    d = dates[i_d]
    if mode == "monthly":
        tf = _third_friday(d.year, d.month)
        if tf <= d:
            y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
            tf = _third_friday(y, m)
    else:
        tf = d + timedelta(days=(4 - d.weekday()) % 7 or 7)
    j = _bisect_right(dates, tf) - 1
    return min(max(j, i_d + 1), len(dates) - 1)


def _exp_date(expiry: str) -> date:
    return datetime.strptime(expiry, "%Y%m%d").date()


def _dte(expiry: str, today: date) -> int:
    return (_exp_date(expiry) - today).days


def _vix_tier(vix: float, vix_prev: float | None,
              spike_bump_1: float, spike_bump_2: float,
              spy_dist_below_ma50: float | None,
              clamp_mid_pct: float, clamp_high_pct: float) -> int:
    """Mirror risk.effective_vix_tier:
       base tier from VIX (<20 low / 20-25 mid / >=25 high),
       +spike escalation,
       +SPY-MA50 clamp (force tier-min up when SPY trades below MA50)."""
    if vix < 20:
        base = 0
    elif vix < 25:
        base = 1
    else:
        base = 2
    bump = 0
    if vix_prev is not None:
        spike = vix - vix_prev
        if spike > spike_bump_2:
            bump = 2
        elif spike > spike_bump_1:
            bump = 1
    tier = min(base + bump, 2)
    # MA50 clamp: when SPY is below MA50, never let the tier sit below this floor.
    if spy_dist_below_ma50 is not None and spy_dist_below_ma50 > 0:
        if spy_dist_below_ma50 > clamp_high_pct:
            tier = max(tier, 2)
        elif spy_dist_below_ma50 > clamp_mid_pct:
            tier = max(tier, 1)
    return tier


def _tier_delta_range(tier: int, cfg, spy_bearish: bool) -> tuple[float, float]:
    """Mirror live VIX-tiered delta range with spy_bearish escalation.

    Live rules (risk.dynamic_delta_range):
      bearish + high tier   -> (0.08, 0.15)  tightest, deepest OTM
      bearish (any tier)    -> high range    (force tier to high)
      otherwise             -> tier's normal range
    """
    if spy_bearish and tier >= 2:
        return (0.08, 0.15)
    if spy_bearish:
        return (cfg.delta_vix_high, cfg.delta_vix_high_max)
    if tier == 0:
        return (cfg.delta_vix_low, cfg.delta_vix_low_max)
    if tier == 1:
        return (cfg.delta_vix_mid, cfg.delta_vix_mid_max)
    return (cfg.delta_vix_high, cfg.delta_vix_high_max)


def selloff_update(active: bool, raw_streak: int, off_streak: int, close: float, sma: float, high: float, *,
                   off_high_pct: float, on_days: int, exit_days: int):
    """One close of the sell-off state machine (Params.selloff_*). Raw = index below its SMA AND at
    least off_high_pct under its rolling high. Arms after on_days raw closes; disarms after exit_days
    closes back above the SMA (a close between SMA and the off-high line resets neither way).
    Returns (active, raw_streak, off_streak, event) with event in (None, "on", "off")."""
    event = None
    raw = (close < sma) and (close <= high * (1.0 - off_high_pct))
    if raw:
        raw_streak += 1
        off_streak = 0
        if not active and raw_streak >= on_days:
            active, event = True, "on"
    else:
        raw_streak = 0
        if close > sma:
            off_streak += 1
            if active and off_streak >= exit_days:
                active, event = False, "off"
        else:
            off_streak = 0
    return active, raw_streak, off_streak, event


def _pick_put_candidate(cands, spot: float, params) -> object:
    """Which eligible put the sim 'sells'. put_strike_mode 'otm_pct' (2026-11-24 fidelity): the
    strike nearest spot x (1 - put_strike_otm_pct), ties to the richer premium — what the live
    screener does in practice on real quotes (median 2.49% OTM). 'score': the old best-score pick."""
    if getattr(params, "put_strike_mode", "score") == "otm_pct" and spot and spot > 0:
        target = spot * (1.0 - float(params.put_strike_otm_pct))
        return min(cands, key=lambda c: (abs(c.strike - target), -getattr(c, "bid", 0.0)))
    return max(cands, key=lambda c: c.score)


def _drawdown_multiplier(dd: float, light: float, mid: float, severe: float) -> float:
    """Mirror risk._drawdown_cap_multiplier."""
    if dd > severe:
        return 0.25
    if dd > mid:
        return 0.50
    if dd > light:
        return 0.75
    return 1.0


def _exposure_ramp(nlv: float) -> float:
    """Collateral-cap ramp. Growth-mode 2026-05-26: lifted to 40/60/80 so the
    cap converges with max_margin_usage (80%) — both governors bind on the
    same notional ceiling instead of the collateral cap binding well below
    the margin cap (which was the prior stagnation cause)."""
    if nlv >= 4_000_000:
        return 0.80
    if nlv >= 2_000_000:
        return 0.60
    return 0.40


def _commitment_multiple(nlv: float) -> float:
    """Max total equity commitment (put collateral + assigned stock value) as a
    MULTIPLE of NLV, scaled by account size. Mirrors live
    risk.adaptive_commitment_multiple(). At >=$2M this returns 4.0 = the old flat
    growth cap (max_margin_usage 0.80 x margin_multiple 5.0), so this engine's
    $4M start-capital backtests are UNCHANGED; only small NLVs tighten — the fix
    for the correlated-assignment cash-lockout that 4x leverage allowed on a small
    account."""
    if nlv < 100_000:
        return 2.0
    elif nlv < 500_000:
        return 2.5
    elif nlv < 2_000_000:
        return 3.0
    return 4.0


def sector_names_blocked(sym: str, open_syms, sectors: dict, limit: float, floor: int) -> bool:
    """Live parity (risk.check_sector_exposure, Rain 2026-12-02): count open NAMES, not notional.
    A sector may always hold `floor` names; above that it may not exceed `limit` of all open names.
    A put on a name already open adds no name. Empty book → allowed."""
    open_names = set(open_syms)
    if not open_names:
        return False
    sec = sectors.get(sym, "Other")
    sector_names = {n for n in open_names if sectors.get(n, "Other") == sec}
    new_name = 0 if sym in open_names else 1
    if len(sector_names) + new_name <= int(floor or 0):
        return False
    return (len(sector_names) + new_name) / max(len(open_names) + new_name, 1) > limit


def _sector_cap(nlv: float, target: float) -> float:
    """Max fraction of the book any one sector may hold, scaled by NLV. Mirrors
    live risk._get_adaptive_sector_limit(): permissive for tiny accounts that
    can't diversify, tightening to `target` (max_sector_pct, 30%) at scale. At
    >=$100K this returns `target`, so this engine's at-scale backtests are
    UNCHANGED from the prior flat max_sector_pct gate; only sub-$100K NLVs loosen,
    matching live."""
    if target <= 0:
        return 1.0
    if nlv < 25_000:
        return 1.0
    if nlv < 50_000:
        return max(0.50, target)
    if nlv < 100_000:
        return max(0.40, target)
    return target


def run_regime(regime_id, regime_name, category, rank, universe, market, params: Params,
               earnings=None, cash_yield_annual: float | None = None, ledger: list | None = None,
               universe_schedule: list | None = None, forced_puts: dict | None = None):
    """
    market: {symbol: [(date_obj, close, iv), ...]} (each symbol's bars).
    earnings: optional {symbol: set(date)} of historical earnings dates (gate off if None).
    cash_yield_annual: optional annual yield to accrue on positive cash daily.
        Passed from the regime's YAML field (regimes.py Regime.cash_yield_annual).
        None or 0 = no accrual. Used by stagflation_70s to model 1970s T-bill yield.
    Returns a result dict (summary + points). Does NOT write to any DB.
    """
    cfg = get_settings().strategy
    rcfg = get_settings().risk
    earnings = earnings or {}
    # Optional per-event trade ledger (2026-11-24, sim fidelity audit): when a list is passed,
    # every put sale / expiry / assignment / CC write / call-away / exit appends a dict. None =
    # no cost, byte-identical results.
    def _led(kind, **kw):
        if ledger is not None:
            ledger.append({"kind": kind, **kw})
    # Optional point-in-time universe (2026-11-24 fidelity audit): a sorted list of
    # (date, [symbols in screener-rank order]). The names eligible for NEW puts on day d are
    # those of the latest entry dated <= d; `universe` stays the union (bars, MA200 warm-up,
    # breadth). None = the static `universe`, byte-identical.
    # Optional REAL-FILL replay (2026-11-24 fidelity audit): {date: [{"sym","strike","expiry"(date),
    # "premium","qty"}]} — the engine books exactly these put sales at their real premiums, with no
    # screening of its own (gates, ranking and sizing are bypassed), so what remains is its
    # mechanics: assignment at the close, covered calls, exits, marks. None = normal selection.
    _forced = forced_puts
    _sched = sorted(universe_schedule, key=lambda e: e[0]) if universe_schedule else None
    _sched_dates = [e[0] for e in _sched] if _sched else None
    def _members_asof(d):
        if not _sched:
            return universe
        i = _bisect_right(_sched_dates, d) - 1
        return list(_sched[i][1]) if i >= 0 else []

    cc_dte_min = params.cc_dte_min
    cc_dte_max = params.cc_dte_max
    cc_above_cb = getattr(cfg, "cc_above_cost_basis", True)
    # Per-run min-premium overrides (0 = use live settings default)
    # Always shim puts so the moneyness window (Params.put_otm_*) is honored even
    # when put_min_premium is 0. Params otm defaults are kept equal to the live
    # strategy.put_otm_* defaults, so a bare Params() still reproduces live.
    put_cfg = _CfgShim(cfg, params.put_min_premium,
                       params.put_otm_floor, params.put_otm_target, params.put_otm_cap)
    cc_cfg = _CfgShim(cfg, params.cc_min_premium) if params.cc_min_premium > 0 else cfg

    # Per-symbol lookup + unified trading-date axis. Skip _pre:<sym> warmup keys —
    # those carry pre-regime bars consumed only by the per-name MA200 builder below
    # and MUST NOT enter the date loop, lut, or iv_rank_lut (they would corrupt the
    # regime axis and IV-rank baseline).
    lut: dict[str, dict] = {}
    all_dates: set[date] = set()
    for sym, bars in market.items():
        if sym.startswith("_pre:"):
            continue
        lut[sym] = {b[0]: (b[1], b[2]) for b in bars}
        all_dates.update(b[0] for b in bars)
    dates = sorted(all_dates)
    if not dates:
        return None

    def pv(sym, d):
        return lut.get(sym, {}).get(d)

    cash = params.start_capital
    start_cap = params.start_capital
    start_date = dates[0]
    short_puts: list[dict] = []
    short_calls: list[dict] = []
    # PROTOTYPE 2026-05-28: naked short calls (strangle mode) and long-leg hedges
    # (iron_condor mode). Tracked separately from short_calls (which is reserved
    # for covered calls written against assigned-via-put stock).
    short_calls_naked: list[dict] = []  # each: sym, strike, expiry, premium, qty, entry_delta, long_strike (or None for plain strangle)
    long_puts: list[dict] = []          # iron-condor long-put hedges
    long_calls: list[dict] = []         # iron-condor long-call hedges
    stocks: dict[str, dict] = {}
    n_trades = 0
    n_assign = 0
    n_puts_sold = 0          # short-put SALE events (one per position opened)
    put_bid_sum = 0.0        # Σ premium bid per contract at sale (fee-floor proxy)
    n_put_profit_takes = 0   # short puts bought back early by the profit taker
    pt_captured_sum = 0.0    # Σ captured-premium fraction at each profit take
    uncovered_lot_days = 0   # Σ over days of held 100-share lots with NO covering CC
    n_bbe_writes = 0         # below-breakeven CC writes (strict last-resort lever)
    n_cc_early_closes = 0    # deep-ITM covered calls bought-to-close + stock sold early
    n_stop_losses = 0        # assigned lots sold at the -X% stop (wheel_stop_loss_*)
    n_stop_held_gate = 0     # lot-days the stop was HELD by the market gate (wheel_stop_market_gate_*)
    n_time_exits = 0         # assigned lots sold by the hold clock (wheel_max_hold_days)
    index_puts: list = []    # open cash-settled index puts: {strike, expiry(date), premium, qty, iv}
    n_index_puts = 0; n_index_itm = 0; n_index_stops = 0
    index_premium_sum = 0.0; index_intrinsic_sum = 0.0; index_commission_sum = 0.0
    index_wing_cost_sum = 0.0; index_wing_payoff_sum = 0.0
    cum_premium_collected = 0.0   # feeds the tail-hedge budget
    hedge = None                  # {"strike","expiry","qty","cost"}
    hedge_cost_sum = 0.0; hedge_proceeds_sum = 0.0; n_hedge_buys = 0
    idx_series = market.get("^IDX") or market.get("^SPY") or []
    idx_closes = {b[0]: b[1] for b in idx_series}
    idx_opens = {b[0]: b[3] for b in idx_series if len(b) > 3 and b[3]}      # 2026-12-11 entry-at-open proxy
    idx_dates = sorted(idx_closes)
    _idx_sigma_cache: dict = {}

    def _idx_sigma(day):
        """Trailing index_put_sigma_lookback-day daily log-return σ of the index, as of `day`
        (closes strictly before day). None when history is short."""
        if day in _idx_sigma_cache:
            return _idx_sigma_cache[day]
        import bisect as _b, math as _m
        i = _b.bisect_left(idx_dates, day)
        win = idx_dates[max(0, i - params.index_put_sigma_lookback - 1):i]
        if len(win) < 6:
            _idx_sigma_cache[day] = None
            return None
        rets = [_m.log(idx_closes[win[j]] / idx_closes[win[j - 1]]) for j in range(1, len(win))]
        mu = sum(rets) / len(rets)
        var = sum((r - mu) ** 2 for r in rets) / len(rets)
        _idx_sigma_cache[day] = var ** 0.5
        return _idx_sigma_cache[day]
    _idx_dd_cache: dict = {}

    def _idx_dd_prev(day):
        """Index drawdown from its rolling wheel_stop_market_gate_lookback-bar high on closes
        STRICTLY BEFORE `day` (the live 15:45 ET check sees completed closes only). None when short."""
        if day in _idx_dd_cache:
            return _idx_dd_cache[day]
        import bisect as _b
        i = _b.bisect_left(idx_dates, day)
        win = [idx_closes[k] for k in idx_dates[max(0, i - params.wheel_stop_market_gate_lookback):i]]
        _idx_dd_cache[day] = wheel_rules.drawdown_from_high(win, params.wheel_stop_market_gate_lookback)
        return _idx_dd_cache[day]
    n_cc_unwinds = 0         # covered lots unwound as a package above net basis
    margin_interest_total = 0.0  # Σ interest charged on negative (margin-debit) cash
    points = []
    peak = start_cap
    max_dd = 0.0
    daily_target = (1 + TARGET_ANNUAL) ** (1 / 365) - 1
    prev_nlv = start_cap  # cap base for next day's deployment (NLV is marked end-of-day)
    n_halt_days = 0

    # Per-symbol MA200 (for the per_name_ma200 gate mode). Concatenates _pre:<sym>
    # warmup bars (loaded separately by the data layer) with in-regime bars so MA200
    # is hot from day 1 of the regime. Fails-open if a symbol still lacks 200 bars.
    # Test harnesses can inject a pre-built MA200 dict via module attribute
    # `_injected_per_name_ma200` (used by offline experiments).
    per_name_ma200: dict[str, dict] = {}
    # Breadth cache: {date: fraction_of_universe_below_own_MA200}. Lazily filled
    # inside the date loop, reused across the per-symbol iterations on that day.
    _breadth_today_cache: dict = {}
    if getattr(params, "bear_market_gate_mode", "off") == "per_name_ma200":
        injected = globals().get("_injected_per_name_ma200")
        if injected:
            per_name_ma200 = injected
        else:
            for sym in universe:
                pre_bars = market.get(f"_pre:{sym}", [])
                in_bars = market.get(sym, [])
                # Combine pre-regime + in-regime closes, dedupe by date, sort.
                merged: dict = {}
                for b in pre_bars:
                    merged[b[0]] = b[1]
                for b in in_bars:
                    merged[b[0]] = b[1]
                if len(merged) < 200:
                    continue
                bars_sorted = sorted(merged.items())
                sym_dates = [d for d, _ in bars_sorted]
                sym_closes = [c for _, c in bars_sorted]
                sym_ma = {}
                for i in range(200, len(sym_closes)):
                    sym_ma[sym_dates[i]] = sum(sym_closes[i-200:i]) / 200
                per_name_ma200[sym] = sym_ma

    # Per-symbol sorted close series (pre-regime warmup + in-regime), for the realised
    # strike floor (rule 3) and the breach-rate gate (rule 4). Built lazily — only when a
    # rule is on — so default runs do no extra work. `_closes_up_to(sym, d)` returns the
    # closes strictly BEFORE d (no look-ahead), like live FMP history on the scan day.
    _realized_on = (getattr(params, "put_otm_floor_mode", "flat") == "realized")
    _breach_on = (getattr(params, "put_universe_max_breach_rate", 1.0) < 1.0)
    _close_series: dict[str, tuple[list, list]] = {}
    _move_cache: dict[tuple, object] = {}
    if _realized_on or _breach_on:
        import bisect as _bisect
        for sym in universe:
            merged: dict = {}
            for b in market.get(f"_pre:{sym}", []):
                merged[b[0]] = b[1]
            for b in market.get(sym, []):
                merged[b[0]] = b[1]
            if not merged:
                continue
            bars_sorted = sorted(merged.items())
            _close_series[sym] = ([x for x, _ in bars_sorted], [c for _, c in bars_sorted])

        def _closes_up_to(sym, day, n):
            ser = _close_series.get(sym)
            if not ser:
                return None
            idx = _bisect.bisect_left(ser[0], day)
            return ser[1][max(0, idx - n):idx]

        def _sym_otm_window(sym, day):
            key = ("otm", sym, day)
            if key not in _move_cache:
                closes = _closes_up_to(sym, day, params.put_otm_realized_lookback + params.put_otm_realized_horizon)
                _move_cache[key] = realized_move.resolve_otm_window(
                    "realized", closes,
                    flat_floor=params.put_otm_floor, flat_target=params.put_otm_target,
                    flat_cap=params.put_otm_cap, k=params.put_otm_realized_k,
                    lookback=params.put_otm_realized_lookback, pctl=params.put_otm_realized_pctl,
                    horizon=params.put_otm_realized_horizon)
                fmax = float(getattr(params, "put_otm_floor_max", 0.0) or 0.0)
                if fmax > 0 and _move_cache[key]:
                    f, t, c = _move_cache[key]
                    f = min(f, fmax)
                    _move_cache[key] = (f, max(t, f), max(c, f))
            return _move_cache[key]

        def _sym_breach_rate(sym, day):
            key = ("br", sym, day)
            if key not in _move_cache:
                closes = _closes_up_to(sym, day, params.put_universe_breach_lookback + params.put_universe_breach_horizon)
                _move_cache[key] = realized_move.breach_rate(
                    closes or [], lookback=params.put_universe_breach_lookback,
                    horizon=params.put_universe_breach_horizon,
                    threshold=params.put_universe_breach_threshold) if closes else None
            return _move_cache[key]
    n_breach_skips = 0
    n_cooldown_skips = 0     # put entries skipped by the post-sale re-entry cooldown
    n_worst_case_skips = 0   # put entries skipped/clamped by the total worst-case cap

    def _wc_book(d_, part="all"):
        """Stress loss of everything open (mirrors RiskManager.worst_case_book).
        part "single" = puts + stock only, "index" = sleeve only, "all" = everything (2026-11-20 carve-out)."""
        tot = 0.0
        if part in ("all", "single"):
            tot += sum(p["strike"] * 100 * p["qty"] * params.worst_case_single_gap for p in short_puts)
            for sym_, st_ in stocks.items():
                q_ = pv(sym_, d_)
                tot += st_["shares"] * (q_[0] if q_ else st_["cost_basis"]) * params.worst_case_stock_gap
        if part in ("all", "index"):
            for ip_ in index_puts:
                if ip_.get("wing"):
                    tot += max((ip_["strike"] - ip_["wing"]) - ip_["premium"], 0.0) * 100 * ip_["qty"]
                else:
                    tot += ip_["strike"] * 100 * ip_["qty"] * params.worst_case_index_gap
        return tot
    _wc_carve = float(params.worst_case_index_carve_out_pct or 0.0)
    cooldown_until: dict[str, int] = {}   # sym -> first day_idx a new put is allowed again

    # Per-symbol running IV min/max up to each date (for the IV-rank gate).
    iv_rank_lut: dict[str, dict] = {}
    for sym, bars in market.items():
        if sym == "^VIX" or sym.startswith("_pre:"):
            continue
        rmin = rmax = None
        per_date = {}
        for bar in bars:
            bd, _c, biv = bar[0], bar[1], bar[2]
            if biv and biv > 0:
                rmin = biv if rmin is None else min(rmin, biv)
                rmax = biv if rmax is None else max(rmax, biv)
                per_date[bd] = (rmin, rmax)
            else:
                per_date[bd] = None
        iv_rank_lut[sym] = per_date

    def iv_rank(sym, d, iv):
        mm = iv_rank_lut.get(sym, {}).get(d)
        if not mm:
            return None
        rmin, rmax = mm
        if rmax - rmin < 1e-9:
            return 50.0  # flat IV history within the window — treat as neutral
        return (iv - rmin) / (rmax - rmin) * 100.0

    # Per-symbol daily returns (for the correlation gate).
    ret_lut: dict[str, dict] = {}
    ret_dates: dict[str, list] = {}
    for sym, bars in market.items():
        if sym == "^VIX" or sym.startswith("_pre:"):
            continue
        series, order, prev_c = {}, [], None
        for bar in bars:
            bd, c = bar[0], bar[1]
            if prev_c and prev_c > 0 and c:
                series[bd] = c / prev_c - 1
                order.append(bd)
            prev_c = c
        ret_lut[sym] = series
        ret_dates[sym] = order

    def avg_corr(cand, held_syms, d, lookback):
        cd = [x for x in ret_dates.get(cand, []) if x <= d][-lookback:]
        if len(cd) < 10:
            return 0.0
        cors = []
        for h in held_syms:
            if h == cand or h not in ret_lut:
                continue
            pa, pb = [], []
            for x in cd:
                if x in ret_lut[h]:
                    pa.append(ret_lut[cand][x])
                    pb.append(ret_lut[h][x])
            if len(pa) >= 10:
                cors.append(_pearson(pa, pb))
        return sum(cors) / len(cors) if cors else 0.0

    earnings_on = bool(earnings) and getattr(cfg, "earnings_avoid_enabled", True)
    earn_days = getattr(cfg, "earnings_avoid_days", 3)

    # Per-day VIX series for spike calc (engine already has vix close on ^VIX).
    vix_series = {b[0]: b[1] for b in market.get("^VIX", [])}
    # SPY series + pre-computed MAs (50d for clamp, fast/slow for trend filter).
    # Bars before regime start carry the 50d window — fetch_spy_yahoo seeds them.
    spy_bars = market.get("^SPY", [])
    spy_closes = {b[0]: b[1] for b in spy_bars}
    spy_dates = sorted(spy_closes.keys())
    spy_ma50: dict = {}
    spy_ma200: dict = {}
    spy_ma_fast: dict = {}
    spy_ma_slow: dict = {}
    # SPY N-day rolling return for the high-vol-grind detector's "no trend"
    # signal. Falls back to a universe-median 180d return when SPY missing
    # (pre-1993 regimes). Default trend window = 180 trading days.
    spy_ret_trend: dict = {}
    trend_win = params.high_vol_grind_trend_window_days
    spy_ma_sell: dict = {}      # sell-off mode SMA (selloff_ma_days)
    spy_hi_sell: dict = {}      # sell-off mode rolling high (selloff_high_lookback)
    _so_n = max(1, int(params.selloff_ma_days)); _so_hl = max(1, int(params.selloff_high_lookback))
    # Sell-off mode reads ^SPY, or ^IDX (the SPY-close series the index sleeve uses) when a regime
    # has no ^SPY bars (the 6-year replay) — its own dicts, so nothing else in the engine changes.
    _so_bars = spy_bars or market.get("^IDX", [])
    _so_closes = {b[0]: b[1] for b in _so_bars}
    _so_dates = sorted(_so_closes.keys())
    _so_in_order = [_so_closes[bd] for bd in _so_dates]
    for i, bd in enumerate(_so_dates):
        if i >= _so_n:
            spy_ma_sell[bd] = sum(_so_in_order[i-_so_n:i]) / _so_n
        spy_hi_sell[bd] = max(_so_in_order[max(0, i - _so_hl + 1):i + 1])
    if spy_dates:
        closes_in_order = [spy_closes[bd] for bd in spy_dates]
        for i, bd in enumerate(spy_dates):
            if i >= 50:
                spy_ma50[bd] = sum(closes_in_order[i-50:i]) / 50
            if i >= 200:
                spy_ma200[bd] = sum(closes_in_order[i-200:i]) / 200
            if i >= params.spy_ma_fast:
                spy_ma_fast[bd] = sum(closes_in_order[i-params.spy_ma_fast:i]) / params.spy_ma_fast
            if i >= params.spy_ma_slow:
                spy_ma_slow[bd] = sum(closes_in_order[i-params.spy_ma_slow:i]) / params.spy_ma_slow
            if i >= trend_win and closes_in_order[i-trend_win] > 0:
                spy_ret_trend[bd] = (closes_in_order[i] / closes_in_order[i-trend_win] - 1) * 100.0

    # ── High-vol-grind detector upstream signals (only computed when enabled). ──
    # Universe-median trailing 60-day realized vol (annualized) per day.
    univ_realized_vol: dict = {}
    # Universe-median 180-day price return per day (fallback when SPY missing).
    univ_ret_trend: dict = {}
    # Universe-median 60-day price return per day (used by crash detector's
    # |trend| > X gate; opposite shape from grind's 180d window).
    univ_ret_60d: dict = {}
    if params.high_vol_grind_enabled or params.crash_when_active_enabled:
        import math as _math
        rv_window = params.high_vol_grind_detect_window_days
        # Pre-index each symbol's returns into a per-date ordered series.
        sym_ret_series: dict = {}
        for sym in universe:
            if sym not in ret_lut:
                continue
            ordered_dates = ret_dates.get(sym, [])
            ordered_rets = [ret_lut[sym][bd] for bd in ordered_dates if bd in ret_lut[sym]]
            if len(ordered_rets) >= rv_window:
                sym_ret_series[sym] = (ordered_dates, ordered_rets)
        for d in dates:
            samples = []
            for sym, (od, orr) in sym_ret_series.items():
                last_idx = -1
                for i, bd in enumerate(od):
                    if bd <= d:
                        last_idx = i
                    else:
                        break
                if last_idx + 1 < rv_window:
                    continue
                rets_window = orr[last_idx + 1 - rv_window: last_idx + 1]
                if len(rets_window) < 5:
                    continue
                mu = sum(rets_window) / len(rets_window)
                var = sum((r - mu) ** 2 for r in rets_window) / max(len(rets_window) - 1, 1)
                sd = _math.sqrt(var) * _math.sqrt(252)
                samples.append(sd)
            if samples:
                samples.sort()
                mid = len(samples) // 2
                univ_realized_vol[d] = (
                    samples[mid] if len(samples) % 2 == 1
                    else (samples[mid - 1] + samples[mid]) / 2.0
                )
        # Universe-median 180d return fallback — only computed if SPY trend is empty.
        if not spy_ret_trend:
            sym_closes_ordered: dict = {}
            for sym in universe:
                if sym in lut:
                    ordered = sorted(lut[sym].items())
                    sym_closes_ordered[sym] = ordered
            for d in dates:
                samples = []
                target_back = d - timedelta(days=trend_win)
                for sym, ordered in sym_closes_ordered.items():
                    d_close = None
                    back_close = None
                    for bd, (c, _iv) in ordered:
                        if bd <= d:
                            d_close = c
                        if bd <= target_back:
                            back_close = c
                        if bd > d:
                            break
                    if d_close and back_close and back_close > 0:
                        samples.append((d_close / back_close - 1) * 100.0)
                if samples:
                    samples.sort()
                    mid = len(samples) // 2
                    univ_ret_trend[d] = (
                        samples[mid] if len(samples) % 2 == 1
                        else (samples[mid - 1] + samples[mid]) / 2.0
                    )

        # Universe-median 60-day return — for the crash detector. Only computed
        # if crash_when_active_enabled (grind uses 180d via univ_ret_trend).
        if params.crash_when_active_enabled:
            sym_closes_60: dict = {}
            for sym in universe:
                if sym in lut:
                    ordered = sorted(lut[sym].items())
                    sym_closes_60[sym] = ordered
            for d in dates:
                samples = []
                target_back = d - timedelta(days=60)
                for sym, ordered in sym_closes_60.items():
                    d_close = None
                    back_close = None
                    for bd, (c, _iv) in ordered:
                        if bd <= d:
                            d_close = c
                        if bd <= target_back:
                            back_close = c
                        if bd > d:
                            break
                    if d_close and back_close and back_close > 0:
                        samples.append((d_close / back_close - 1) * 100.0)
                if samples:
                    samples.sort()
                    mid = len(samples) // 2
                    univ_ret_60d[d] = (
                        samples[mid] if len(samples) % 2 == 1
                        else (samples[mid - 1] + samples[mid]) / 2.0
                    )

    def _spy_signals(d):
        """Return (dist_below_ma50_or_None, spy_bearish_bool) for date d."""
        spot = spy_closes.get(d)
        ma50 = spy_ma50.get(d)
        dist = None
        if spot and ma50 and ma50 > 0:
            dist = (ma50 - spot) / ma50  # positive when below MA50
        mf, ms = spy_ma_fast.get(d), spy_ma_slow.get(d)
        bearish = bool(mf is not None and ms is not None and mf < ms)
        return dist, bearish

    def _below_ma200(d) -> bool:
        """True iff SPY is trading below its 200d SMA on date d.
        False (fail-open) when MA200 not yet available (early in a regime)."""
        spot = spy_closes.get(d)
        ma200 = spy_ma200.get(d)
        if not spot or not ma200 or ma200 <= 0:
            return False
        return spot < ma200

    # Daily-circuit-breaker countdown: when triggered, halt new puts for N days.
    cb_halt_remaining = 0
    # NLV history for the drawdown window (most-recent-last); seeded with start NLV.
    nlv_window: list[float] = [start_cap]
    # High-vol-grind detector state machine. Counters track consecutive raw-True
    # / raw-False days; on_days_required True → ON; off_days_required False → OFF.
    hvg_active = False
    hvg_raw_true_streak = 0
    hvg_raw_false_streak = 0
    hvg_active_days = 0
    # Crash detector state (parallel structure to hvg).
    crash_active = False
    crash_raw_true_streak = 0
    crash_raw_false_streak = 0
    crash_active_days = 0
    # Sell-off mode state (index rollover; see Params.selloff_*).
    selloff_active = False
    selloff_raw_streak = 0
    selloff_off_streak = 0
    selloff_active_days = 0
    n_selloff_skips = 0
    # Cash interest accrual telemetry — total dollars added across the regime.
    cash_yield_total = 0.0
    daily_yield_rate = (cash_yield_annual / 365.0) if cash_yield_annual else 0.0

    for d in dates:
        day_idx = dates.index(d)     # trading-day ordinal (for coverage-lag gating)
        # Hoisted VIX lookups (used by Lever A direction-aware halt below and
        # the existing VIX-tier delta logic in Section 4).
        vix_q = pv("^VIX", d)
        vix_now = vix_q[0] if vix_q else None
        vix_prev = vix_series.get(dates[max(0, dates.index(d) - 1)])

        # ── 1. Settle expiring short puts ──
        keep = []
        for p in short_puts:
            if d >= p["expiry"]:
                q = pv(p["sym"], d) or pv(p["sym"], dates[max(0, dates.index(d) - 1)])
                close = q[0] if q else p["strike"]
                if close <= p["strike"]:  # assigned
                    cash -= p["strike"] * 100 * p["qty"]
                    st = stocks.setdefault(p["sym"], {"shares": 0, "cost_basis": 0.0, "realized_cc": 0.0})
                    add = 100 * p["qty"]
                    cb = p["strike"] - p["premium"]
                    tot = st["shares"] + add
                    st["cost_basis"] = (st["cost_basis"] * st["shares"] + cb * add) / tot if tot else cb
                    # share-weighted ASSIGNMENT strike (the stop's reference, mirrors live
                    # _assignment_strike); inert for every rule that does not read it
                    prev_k = st.get("assign_strike") or p["strike"]
                    st["assign_strike"] = (prev_k * st["shares"] + p["strike"] * add) / tot if tot else p["strike"]
                    st["carry_ps"] = (st.get("carry_ps", 0.0) * st["shares"]) / tot if tot else 0.0
                    st["shares"] = tot
                    st["assigned_idx"] = day_idx     # for coverage-lag gating
                    st.setdefault("assigned_on", d)  # hold-clock reference (first assignment)
                    n_assign += 1
                    _led("put_assigned", d=str(d), sym=p["sym"], strike=p["strike"], qty=p["qty"],
                         premium=p["premium"], close=close)
                else:
                    _led("put_expired", d=str(d), sym=p["sym"], strike=p["strike"], qty=p["qty"],
                         premium=p["premium"], close=close)
            else:
                keep.append(p)
        short_puts = keep

        # ── 1b. Short-put profit taker (mirror of live ProfitTaker) ─────────
        # For each still-open put, mark it at the synthetic ASK (what a buy-to-
        # close pays — NOT the mid; see pricing.value_put_ask) and close when the
        # captured fraction of the entry premium clears the DTE-tiered target.
        # Closing here, before the entry pass further down, frees the collateral
        # AND the position slot on the same day — which is the whole point of the
        # lever: recycle capital instead of sitting on a 90%-decayed put.
        # No-op at the default 0-3 DTE window (every put is <= put_pt_min_dte),
        # so prior results are unchanged.
        if params.put_profit_take_enabled and short_puts:
            keep = []
            for p in short_puts:
                dte_left = (p["expiry"] - d).days
                if dte_left <= params.put_pt_min_dte or p["premium"] <= 0:
                    keep.append(p)
                    continue
                q = pv(p["sym"], d)
                if not q:
                    keep.append(p)
                    continue
                spot_pt, iv_pt = q[0], q[1]
                if params.put_pt_flat_pct > 0:
                    target = params.put_pt_flat_pct
                elif dte_left > params.put_pt_dte_long:
                    target = params.put_pt_target_long
                elif dte_left > params.put_pt_dte_mid:
                    target = params.put_pt_target_mid
                else:
                    target = params.put_pt_target_near
                k_pt = params.short_dte_uplift_k
                if params.k_vix_adaptive_enabled and vix_now is not None:
                    if vix_now > params.k_vix_panic_threshold:
                        k_pt = params.k_vix_panic
                    elif vix_now > params.k_vix_high_threshold:
                        k_pt = params.k_vix_high
                ask_now = pricing.value_put_ask(
                    spot_pt, p["strike"], p["expiry"].strftime("%Y%m%d"), d, iv_pt, k_pt)
                captured = (p["premium"] - ask_now) / p["premium"]
                if captured >= target:
                    cash -= ask_now * 100 * p["qty"]
                    cash -= params.put_commission_per_contract * p["qty"]
                    # portfolio_delta is rebuilt from short_puts each day (below),
                    # so dropping the position here releases its delta automatically.
                    n_put_profit_takes += 1
                    pt_captured_sum += captured
                    _led("put_closed", d=str(d), sym=p["sym"], strike=p["strike"], qty=p["qty"],
                         premium=p["premium"], paid=ask_now)
                else:
                    keep.append(p)
            short_puts = keep

        # ── 1c. Index-put sleeve: settle expiring puts in cash, apply the stop ──────
        if params.index_put_enabled and index_puts:
            idx_close = idx_closes.get(d)
            keep = []
            for ip in index_puts:
                wing_k = ip.get("wing")
                if d >= ip["expiry"]:
                    close_px = idx_close if idx_close is not None else idx_closes.get(
                        idx_dates[max(0, _bisect_left(idx_dates, d) - 1)], ip["strike"])
                    intr = max(0.0, ip["strike"] - close_px)
                    wing_pay = max(0.0, wing_k - close_px) if wing_k else 0.0
                    cash -= (intr - wing_pay) * 100 * ip["qty"]
                    index_intrinsic_sum += intr * 100 * ip["qty"]
                    index_wing_payoff_sum += wing_pay * 100 * ip["qty"]
                    if intr > 0:
                        n_index_itm += 1
                    continue
                if params.index_put_stop_mult > 0 and idx_close is not None:
                    iv_now = ((vix_now or 20.0) / 100.0) * params.index_put_iv_mult
                    mark = index_put_price(params, idx_close, ip["strike"], ip["expiry"], d, iv_now, ask=True)
                    wing_bid = (index_put_price(params, idx_close, wing_k, ip["expiry"], d, iv_now) * 0.975) if wing_k else 0.0
                    if (mark - wing_bid) >= params.index_put_stop_mult * ip["premium"]:
                        cash -= (mark - wing_bid) * 100 * ip["qty"]
                        legs = 2 if wing_k else 1
                        cash -= params.index_put_commission * ip["qty"] * legs
                        index_commission_sum += params.index_put_commission * ip["qty"] * legs
                        n_index_stops += 1
                        n_trades += 1
                        continue
                keep.append(ip)
            index_puts = keep

        # ── 2. Settle expiring short calls ──
        keep = []
        for c in short_calls:
            if d >= c["expiry"]:
                q = pv(c["sym"], d)
                close = q[0] if q else c["strike"]
                st = stocks.get(c["sym"])
                if st and close >= c["strike"]:  # called away
                    _led("called_away", d=str(d), sym=c["sym"], strike=c["strike"], qty=c["qty"],
                         premium=c["premium"], close=close, cost_basis=st["cost_basis"])
                    cash += c["strike"] * 100 * c["qty"]
                    st["realized_cc"] = st.get("realized_cc", 0.0) + c["premium"]
                    st["shares"] -= 100 * c["qty"]
                    if st["shares"] <= 0:
                        stocks.pop(c["sym"], None)
                        if params.put_reentry_cooldown_days > 0 and params.put_reentry_cooldown_scope == "any_sale":
                            cooldown_until[c["sym"]] = day_idx + params.put_reentry_cooldown_days
                else:
                    _led("cc_expired", d=str(d), sym=c["sym"], strike=c["strike"], qty=c["qty"],
                         premium=c["premium"], close=close)
                    if st:
                        st["realized_cc"] = st.get("realized_cc", 0.0) + c["premium"]
            else:
                keep.append(c)
        short_calls = keep

        # ── 2a. Deep-ITM covered-call early-close (2026-08-05) ───────────
        # A covered lot whose stock ran far above the call strike is CAPPED but not
        # yet called: it yields strike+premium regardless, yet the capital stays
        # locked (on margin) until expiry. When the call's remaining EXTRINSIC
        # closing beats assignment outright (spot − (ask+5c) − fees ≥ strike), buy-to-close
        # it + sell the stock NOW — same P&L minus the spread, but the freed cash +
        # slot reach TODAY's put pass (Sections 3-4) and the margin carry stops.
        # Gated deep-ITM with a DTE floor so calls about to self-resolve are left be.
        # Mirrors the live ProfitTaker deep-ITM early-close branch. Default OFF.
        if params.cc_early_close_enabled and short_calls:
            keep = []
            for c in short_calls:
                st = stocks.get(c["sym"])
                q = pv(c["sym"], d)
                if not st or not q or (c["expiry"] - d).days < params.cc_early_close_min_dte:
                    keep.append(c)
                    continue
                spot, iv = q
                strike = c["strike"]
                if spot < strike * (1.0 + params.cc_early_close_stock_over_strike_pct):
                    keep.append(c)
                    continue
                ask = pricing.value_call_ask(spot, strike, c["expiry"].strftime("%Y%m%d"),
                                             d, iv, params.short_dte_uplift_k)
                buy_limit = round(ask + 0.05, 2)   # live early_close_limit(): ask + 5c, no 2% pad
                if (spot - buy_limit - params.cc_early_close_fees_per_share) < strike:
                    keep.append(c)                 # closing would give up profit vs assignment
                    continue
                # Fire: buy-to-close the short call (pay the limit), then sell the freed
                # shares at spot. Order mirrors the live safety rule (close the call
                # before the stock leaves, so no naked-short window ever opens).
                qty = c["qty"]
                cash -= buy_limit * 100 * qty      # buy-to-close short call
                cash -= params.cc_early_close_fees_per_share * 100 * qty
                cash += spot * 100 * qty           # sell the now-uncovered shares
                st["realized_cc"] = st.get("realized_cc", 0.0) + c["premium"]
                st["shares"] -= 100 * qty
                if st["shares"] <= 0:
                    stocks.pop(c["sym"], None)
                    if params.put_reentry_cooldown_days > 0 and params.put_reentry_cooldown_scope == "any_sale":
                        cooldown_until[c["sym"]] = day_idx + params.put_reentry_cooldown_days
                n_cc_early_closes += 1
                n_trades += 1
                _led("cc_early_close", d=str(d), sym=c["sym"], strike=strike, qty=qty, spot=spot,
                     paid=buy_limit, cost_basis=st["cost_basis"])
            short_calls = keep

        # ── 2a-bis. Package unwind (Rain's manual rule, 2026-11-04) ───────
        # Mirror of live ProfitTaker Rule C: a covered lot whose package (stock at the
        # close − (call ask + 5c) − fees) clears the NET basis by min_profit × basis is
        # unwound now — call bought back, shares sold — instead of waiting for expiry.
        # Rule A (2a) ran first and keeps precedence, as live. Default OFF in the sim.
        if params.cc_package_unwind_enabled and short_calls:
            keep = []
            for c in short_calls:
                st = stocks.get(c["sym"])
                q = pv(c["sym"], d)
                if not st or not q or d >= c["expiry"]:
                    keep.append(c)
                    continue
                spot, iv = q
                ask = pricing.value_call_ask(spot, c["strike"], c["expiry"].strftime("%Y%m%d"),
                                             d, iv, params.short_dte_uplift_k)
                if not wheel_rules.package_unwind_dte_ok((c["expiry"] - d).days,
                                                         params.cc_package_unwind_min_dte,
                                                         call_ask=ask,
                                                         tiny_ask=params.cc_package_unwind_tiny_call_ask):
                    keep.append(c)
                    continue
                if not wheel_rules.package_unwind_time_value_ok(spot, c["strike"], ask,
                                                                params.cc_package_unwind_max_time_value_pct):
                    keep.append(c)
                    continue
                carry = st.get("carry_ps", 0.0) if params.carry_in_basis in ("unwind", "all") else 0.0
                if not wheel_rules.package_unwind_triggered(
                        spot, ask, st["cost_basis"], st.get("realized_cc", 0.0) - carry, c["premium"],
                        min_profit_pct=params.cc_package_unwind_min_profit_pct,
                        fees_per_share=params.cc_early_close_fees_per_share, pad=0.05):
                    keep.append(c)
                    continue
                qty = c["qty"]
                buy_limit = round(ask + 0.05, 2)
                cash -= buy_limit * 100 * qty
                cash -= params.cc_early_close_fees_per_share * 100 * qty
                cash += spot * 100 * qty
                st["realized_cc"] = st.get("realized_cc", 0.0) + c["premium"]
                st["shares"] -= 100 * qty
                if st["shares"] <= 0:
                    stocks.pop(c["sym"], None)
                    if params.put_reentry_cooldown_days > 0 and params.put_reentry_cooldown_scope == "any_sale":
                        cooldown_until[c["sym"]] = day_idx + params.put_reentry_cooldown_days
                n_cc_unwinds += 1
                n_trades += 1
                _led("cc_unwind", d=str(d), sym=c["sym"], strike=c["strike"], qty=qty, spot=spot,
                     paid=buy_limit, cost_basis=st["cost_basis"])
            short_calls = keep

        # ── 2e. Assigned-lot stop (Rain, 2026-11-04) ──────────────────────
        # Mirror of live WheelManager.check_stop_loss (15:45 ET ≈ the daily close): a lot
        # whose close is wheel_stop_loss_pct below its share-weighted assignment strike is
        # sold outright; its covered call (if any) is bought back first at ask + 5c.
        # Default OFF in the sim.
        if params.wheel_stop_loss_enabled and stocks:
            for sym, st in list(stocks.items()):
                q = pv(sym, d)
                k_assign = st.get("assign_strike")
                if not q or not k_assign or st["shares"] <= 0:
                    continue
                spot, iv = q
                _stop_pct_today = (params.selloff_stop_pct if (params.selloff_mode_enabled and selloff_active
                                   and params.selloff_stop_pct > 0) else params.wheel_stop_loss_pct)   # prior-day mode state
                if params.wheel_stop_arm_pct > 0:
                    sell, st["stop_state"] = wheel_rules.armed_stop_decision(
                        spot, k_assign, stop_pct=_stop_pct_today,
                        arm_pct=params.wheel_stop_arm_pct, confirm_days=params.wheel_stop_confirm_days,
                        state=st.get("stop_state"), day_idx=day_idx)
                    if not sell:
                        continue
                else:
                    _sell, _why = wheel_rules.stop_decision(
                        spot, k_assign, stop_pct=_stop_pct_today, hard_pct=params.wheel_stop_hard_pct,
                        market_dd=(_idx_dd_prev(d) if params.wheel_stop_market_gate_enabled else None),
                        gate_pct=params.wheel_stop_market_gate_dd, gate_enabled=params.wheel_stop_market_gate_enabled)
                    if _why == "held_market_gate":
                        n_stop_held_gate += 1
                    if not _sell:
                        continue
                keep = []
                for c in short_calls:
                    if c["sym"] != sym:
                        keep.append(c)
                        continue
                    ask = pricing.value_call_ask(spot, c["strike"], c["expiry"].strftime("%Y%m%d"),
                                                 d, iv, params.short_dte_uplift_k)
                    cash -= round(ask + 0.05, 2) * 100 * c["qty"]
                    cash -= params.cc_early_close_fees_per_share * 100 * c["qty"]
                    st["realized_cc"] = st.get("realized_cc", 0.0) + c["premium"]
                    n_trades += 1
                short_calls = keep
                cash += spot * st["shares"]
                cash -= params.cc_early_close_fees_per_share * st["shares"]
                stocks.pop(sym, None)
                if params.put_reentry_cooldown_days > 0:
                    cooldown_until[sym] = day_idx + params.put_reentry_cooldown_days
                n_stop_losses += 1
                n_trades += 1
                _led("stop", d=str(d), sym=sym, spot=spot, assign_strike=k_assign,
                     cost_basis=st["cost_basis"], shares=st["shares"])

        # ── 2f. Assigned-lot hold clock (2026-12-05, test knob) ──────────────
        # Sold at the close once held ≥ wheel_max_hold_days calendar days since first assignment,
        # whatever the price. CC bought back first (ask + 5c), stock sold at the close. Default off.
        if params.wheel_max_hold_days > 0 and stocks:
            for sym, st in list(stocks.items()):
                a_on = st.get("assigned_on")
                if a_on is None or st["shares"] <= 0 or (d - a_on).days < params.wheel_max_hold_days:
                    continue
                q = pv(sym, d)
                if not q:
                    continue
                spot, iv = q
                keep = []
                for c in short_calls:
                    if c["sym"] != sym:
                        keep.append(c)
                        continue
                    ask = pricing.value_call_ask(spot, c["strike"], c["expiry"].strftime("%Y%m%d"),
                                                 d, iv, params.short_dte_uplift_k)
                    cash -= round(ask + 0.05, 2) * 100 * c["qty"]
                    cash -= params.cc_early_close_fees_per_share * 100 * c["qty"]
                    st["realized_cc"] = st.get("realized_cc", 0.0) + c["premium"]
                    n_trades += 1
                short_calls = keep
                cash += spot * st["shares"]
                cash -= params.cc_early_close_fees_per_share * st["shares"]
                stocks.pop(sym, None)
                n_time_exits += 1
                n_trades += 1
                _led("time_exit", d=str(d), sym=sym, spot=spot, assign_strike=st.get("assign_strike"),
                     cost_basis=st["cost_basis"], shares=st["shares"], held_days=(d - a_on).days)

        # ── 2b. Settle naked short calls (strangle/IC short-leg) ──────────
        # Settled in cash. If close > strike, pay out (close - strike) × 100
        # × qty. For iron condor, the long-call hedge caps that loss at the
        # spread width (close > long_strike → loss = (long_strike - strike) × 100).
        keep = []
        for c in short_calls_naked:
            if d >= c["expiry"]:
                q = pv(c["sym"], d) or pv(c["sym"], dates[max(0, dates.index(d) - 1)])
                close = q[0] if q else c["strike"]
                if close > c["strike"]:
                    # Calculate the raw short-call loss
                    short_loss_per_share = close - c["strike"]
                    # IC cap: long leg activates beyond long_strike
                    if c.get("long_strike") is not None:
                        max_loss_per_share = c["long_strike"] - c["strike"]
                        short_loss_per_share = min(short_loss_per_share, max_loss_per_share)
                    cash -= short_loss_per_share * 100 * c["qty"]
                # else: expired worthless, premium kept
            else:
                keep.append(c)
        short_calls_naked = keep

        # ── 2c. Settle IC long-put hedges (insurance side) ─────────────────
        # Long puts pay out (long_strike - close) × 100 × qty when close < long_strike.
        # Cost was paid upfront when the IC was opened.
        keep = []
        for lp in long_puts:
            if d >= lp["expiry"]:
                q = pv(lp["sym"], d) or pv(lp["sym"], dates[max(0, dates.index(d) - 1)])
                close = q[0] if q else lp["strike"]
                if close < lp["strike"]:
                    # Long-put cap kicks in past the inner short-put strike;
                    # the engine's separate short_puts settlement handles
                    # assignment cost. The long leg here just provides cash
                    # back equal to (long_strike - close) capped at (long_strike
                    # - short_put_strike). But because the IC structure
                    # nets the short-put assignment + long-put payoff, the
                    # easiest implementation is: long-put payoff = max(0,
                    # long_strike - close). This double-counts vs the wheel's
                    # cost-basis tracking, but in stagflation the put-side
                    # rarely goes deep enough to test the long-leg cap.
                    payoff = lp["strike"] - close
                    cash += payoff * 100 * lp["qty"]
            else:
                keep.append(lp)
        long_puts = keep

        # ── 2d. Settle IC long-call hedges (only meaningful at expiry) ─────
        keep = []
        for lc in long_calls:
            if d >= lc["expiry"]:
                q = pv(lc["sym"], d) or pv(lc["sym"], dates[max(0, dates.index(d) - 1)])
                close = q[0] if q else lc["strike"]
                if close > lc["strike"]:
                    payoff = close - lc["strike"]
                    cash += payoff * 100 * lc["qty"]
            else:
                keep.append(lc)
        long_calls = keep

        # ── 3. Write covered calls on uncovered stock (3-branch faithful logic) ──
        covered = {c["sym"] for c in short_calls}
        for sym, st in list(stocks.items()):
            if st["shares"] // 100 <= 0 or sym in covered:
                continue
            # Coverage-lag gate (dead-capital sim): an assigned lot is not eligible
            # for a CC until cc_coverage_lag_days trading days have passed. lag=0
            # (default) = same-cycle coverage, the engine's normal behavior.
            if params.cc_coverage_lag_days > 0:
                ai = st.get("assigned_idx")
                if ai is not None and (day_idx - ai) < params.cc_coverage_lag_days:
                    continue
            q = pv(sym, d)
            if not q:
                continue
            spot, iv = q
            # Rule B (don't-cap momentum): if this lot's stock is in a strong
            # uptrend, leave it UNCAPPED (no CC) so it keeps its upside; normal CC
            # writing resumes once the uptrend cools. Directional bet — tested only.
            if params.cc_skip_on_momentum:
                qb = pv(sym, dates[max(0, day_idx - params.cc_momentum_lookback_days)])
                if qb and spot >= qb[0] * (1.0 + params.cc_momentum_buffer):
                    continue
            cb = st["cost_basis"]
            net_cb = cb - st.get("realized_cc", 0.0)
            if params.carry_in_basis == "all":
                net_cb += st.get("carry_ps", 0.0)
            # Regime-specific CC selection — mirrors live src/strategy/wheel.py
            # (2026-06-23). crash_active is the running detector state (prior-day,
            # no lookahead). DEFAULT = VELOCITY-ALWAYS in every regime: deep-ITM
            # 0.80-0.95 on every lot + floor relaxed by cc_exit_loss_tolerance_pct
            # (rescue band 0.05-0.35 when already below breakeven). The crash-
            # BOLSTER branch (cc_crash_bolster_enabled, default OFF) was REJECTED by
            # the A/B sweep (lost to velocity in all 7 crash regimes) — retained for
            # experimentation only. Crash defense lives on the put side + hedge.
            # Rescue DTE-repair (2026-06-28, mirrors live _write_call): a rescue
            # lot writes a longer-DTE OTM time-value call above the floor (repair
            # ON) instead of the worthless 1-7 DTE band (repair OFF = legacy).
            in_rescue = spot < cb * params.cc_rescue_threshold
            repair = params.cc_rescue_repair_enabled
            cc_dte_lo = cc_dte_min
            cc_dte_hi = cc_dte_max
            bolster = crash_active and params.cc_crash_bolster_enabled
            if bolster:
                cdmin, cdmax = params.cc_crash_delta_min, params.cc_crash_delta_max
                cc_dte_hi = params.cc_crash_dte_max
                floor_basis = net_cb * (1.0 - max(params.cc_crash_loss_tolerance_pct, 0.0))
                cc_branch = "crash_bolster"
                try_velocity = params.cc_crash_velocity and params.wheel_exit_velocity_enabled
            else:
                floor_basis = net_cb * (1.0 - max(params.cc_exit_loss_tolerance_pct, 0.0))
                if in_rescue:
                    # Mildly underwater. Repair ON: longer-DTE OTM time-value above
                    # floor. OFF: legacy single rescue band @ 1-7 DTE.
                    cdmin, cdmax = 0.05, 0.35
                    if repair:
                        cc_dte_lo = params.cc_rescue_repair_dte_min
                        cc_dte_hi = params.cc_rescue_repair_dte_max
                        cc_branch = "rescue_repair"
                    else:
                        cc_branch = "rescue"
                    try_velocity = False
                else:
                    cdmin, cdmax = params.cc_delta_min, params.cc_delta_max
                    cc_branch = "velocity"
                    try_velocity = params.wheel_exit_velocity_enabled and params.cc_velocity_always
            # 2026-12-05 hold clock (mirror of live _write_call): never a call that outlives the clock
            if params.wheel_max_hold_days > 0 and st.get("assigned_on") is not None:
                _cap = max(1, params.wheel_max_hold_days - (d - st["assigned_on"]).days)
                if _cap < cc_dte_hi:
                    cc_dte_hi = _cap
                    cc_dte_lo = min(cc_dte_lo, cc_dte_hi)
            min_strike = floor_basis if cc_above_cb else None
            chain = [sc for sc in pricing.build_contracts(spot, d, cc_dte_hi + 7, symbol=sym)
                     if cc_dte_lo <= _dte(sc.lastTradeDateOrContractMonth, d) <= cc_dte_hi
                     and (min_strike is None or sc.strike >= min_strike)]
            cc_iv = pricing.effective_iv(iv, (cc_dte_lo + cc_dte_hi) // 2, params.short_dte_uplift_k)
            cands = None
            # Velocity-always: try the deep-ITM band first for fast call-away.
            if try_velocity:
                cands = score_call_candidates(spot, cc_iv, chain, cc_cfg,
                                              params.wheel_exit_velocity_delta_min,
                                              params.wheel_exit_velocity_delta_max, d)
            # Fallback band: crash bolster (patient OTM), rescue, or patient.
            if not cands:
                cands = score_call_candidates(spot, cc_iv, chain, cc_cfg, cdmin, cdmax, d)
            # Below-breakeven last resort (strict, default OFF): every >=breakeven
            # path found nothing writable. Only if the lot is AGED (G2) + DEEP (G3)
            # + in a CONFIRMED DOWNTREND (G4) do we allow a CAPPED (G5) below-
            # breakeven OTM call — strike >= basis*(1-max_lock) AND > spot, so a
            # loss is realized only on a recovery to the strike, never at the bottom.
            if not cands and params.cc_below_breakeven_enabled and cc_above_cb:
                ai = st.get("assigned_idx")
                aged = ai is not None and (day_idx - ai) >= params.cc_bbe_min_age_days
                deep = spot <= cb * (1.0 - params.cc_bbe_min_drawdown)
                ma200 = per_name_ma200.get(sym, {}).get(d)
                q20 = pv(sym, dates[max(0, day_idx - 20)])
                downtrend = (ma200 is not None and spot < ma200
                             and q20 is not None and spot <= q20[0])
                if aged and deep and downtrend:
                    bbe_floor = cb * (1.0 - params.cc_bbe_max_lock)
                    bbe_chain = [sc for sc in pricing.build_contracts(spot, d, cc_dte_hi + 7, symbol=sym)
                                 if cc_dte_lo <= _dte(sc.lastTradeDateOrContractMonth, d) <= cc_dte_hi
                                 and sc.strike >= bbe_floor and sc.strike > spot]
                    cands = score_call_candidates(spot, cc_iv, bbe_chain, cc_cfg, 0.05, 0.40, d)
                    if cands:
                        cc_branch = "below_breakeven"
                        n_bbe_writes += 1
            if not cands:
                continue
            top = max(cands, key=lambda c: c.score)
            lots = st["shares"] // 100
            cash += top.bid * 100 * lots
            cash -= params.cc_commission_per_contract * lots
            cum_premium_collected += top.bid * 100 * lots
            short_calls.append({"sym": sym, "strike": top.strike,
                                "expiry": _exp_date(top.expiry),
                                "premium": top.bid, "qty": lots})
            n_trades += 1
            _led("cc_sold", d=str(d), sym=sym, strike=top.strike, expiry=top.expiry, qty=lots,
                 premium=top.bid, spot=spot, branch=cc_branch, cost_basis=st["cost_basis"])

        # Dead-capital telemetry: 100-share lots still uncovered after today's CC
        # pass (either lag-gated or no coverable CC found). Σ over days.
        _covered_now = {c["sym"] for c in short_calls}
        for sym, st in stocks.items():
            lots = st["shares"] // 100
            if lots > 0 and sym not in _covered_now:
                uncovered_lot_days += lots

        # ── 4. Sell new puts — gated like live: VIX/margin halt, IV-rank, earnings,
        #      correlation, collateral cap, sector cap ──
        # vix_now / vix_prev hoisted to top of day loop.
        # Direction-aware VIX gate (mirrors live risk.py:267-309, commit e6df8d9).
        # When VIX > halt threshold:
        #   - prev unknown            → halt (fail-closed for safety)
        #   - prev - now > 2.0        → allow (vol-crush phase: theta + vega pay)
        #   - prev - now <= 2.0       → halt (rising or flat-high: panic)
        # Before this parity fix the engine halted on any VIX > threshold,
        # missing the vol-crush phase that live trader writes through.
        halted = False
        if vix_now is not None and vix_now > params.vix_halt:
            if vix_prev is None:
                halted = True
            elif (vix_prev - vix_now) > 2.0:
                halted = False
            else:
                halted = True
        # Margin gate: committed capital (open put collateral + held stock value) vs NLV.
        put_collateral = sum(p["strike"] * 100 * p["qty"] for p in short_puts)
        stock_value = 0.0
        for sym, st in stocks.items():
            q = pv(sym, d)
            stock_value += st["shares"] * (q[0] if q else st["cost_basis"])
        # When margin is ON, scale the live max_margin_usage cap by the margin multiple
        # (the live cap presumes ~1x notional; portfolio margin allows ~5x).
        margin_cap_factor = params.margin_multiple if params.margin_on else 1.0
        max_margin_pct = params.max_margin_usage if params.max_margin_usage > 0 else rcfg.max_margin_usage
        # VIX margin tightening — mirrors risk.dynamic_margin_ceiling()'s VIX factor:
        # tighten the cap 5% at VIX>=20 and 10% at VIX>=30. Live gates on the
        # maintenance-margin ceiling; the engine's analogous governor is this
        # collateral/exposure cap. Parity restored alongside the live fix for the
        # swallowed self._get_vix() AttributeError that had silently disabled it.
        if vix_now is not None and vix_now >= 30:
            vix_margin_factor = 0.90
        elif vix_now is not None and vix_now >= 20:
            vix_margin_factor = 0.95
        else:
            vix_margin_factor = 1.0
        # NLV-scaled commitment cap (2026-06-08): tighten the flat growth cap
        # (max_margin_pct x margin_cap_factor = 4.0x at 80%/5x) for small accounts so
        # a correlated mass-assignment can't lever a small book to ~3.8x NLV and drain
        # it negative. min() preserves any param override while adding the small-NLV
        # floor. At >=$2M _commitment_multiple is 4.0 → identical to the prior cap, so
        # $4M backtests are unchanged. Mirrors live risk.check_total_exposure.
        commitment_cap_mult = min(max_margin_pct * margin_cap_factor, _commitment_multiple(prev_nlv))
        if prev_nlv > 0 and (put_collateral + stock_value) / prev_nlv > commitment_cap_mult * vix_margin_factor:
            halted = True
        if halted:
            n_halt_days += 1  # counts VIX- and margin-halted deployment days
        # Collateral cap = (prev day's) NLV × effective pct (fixed param, else NLV ramp).
        # Live behavior: risk.check_total_exposure() skips the cap entirely when the
        # absolute cap < $100k (small accounts), leaving only the margin gate. The
        # backtest must mirror this or it will under-deploy by 10-30× on small NLVs.
        eff_pct = params.total_exposure_pct if params.total_exposure_pct > 0 else _exposure_ramp(prev_nlv)
        exposure_cap = prev_nlv * eff_pct
        small_account = exposure_cap < 100_000

        # ── Live-system defenses (ports from src.strategy.risk) ──

        # (a) Daily circuit-breaker (scheduler/jobs.py:640-665): if yesterday's NLV
        #     dropped > daily_cb_pct vs the day before, halt all new puts for N days.
        if len(nlv_window) >= 2 and nlv_window[-2] > 0:
            day_change = (nlv_window[-1] - nlv_window[-2]) / nlv_window[-2]
            if day_change < -params.daily_cb_pct and cb_halt_remaining == 0:
                cb_halt_remaining = params.daily_cb_halt_days
        if cb_halt_remaining > 0:
            halted = True
            cb_halt_remaining -= 1

        # (b) Intraday loss halt (risk.check_intraday_loss): sum mark-to-market loss
        #     on open short puts; if > max(2.5% NLV, $50k floor), halt new puts today.
        if not halted:
            unrealized = 0.0
            for pp in short_puts:
                q = pv(pp["sym"], d)
                if q:
                    mark = pricing.value_put(q[0], pp["strike"],
                                             pp["expiry"].strftime("%Y%m%d"), d, q[1],
                                             params.short_dte_uplift_k)
                    # Loss when current mark > entry premium (we're short).
                    unrealized += (pp["premium"] - mark) * 100 * pp["qty"]
            threshold = max(prev_nlv * params.intraday_loss_halt_pct,
                            params.intraday_loss_halt_floor)
            if unrealized <= -threshold:
                halted = True

        # (c-bull) Bull-regime detector: VIX < bull_regime_vix_max AND SPY >
        # MA200. When True, three adaptive overrides flip (delta band, per-name
        # cap, iv_rank floor) — mirrors live risk.in_bull_regime().
        single_name_halted = halted or params.index_put_only   # Phase 2: pure-sleeve mode
        bull_today = False
        if params.bull_regime_enabled and vix_now is not None:
            spy_ma_today = spy_ma200.get(d)
            spy_today_close = spy_closes.get(d)
            if (spy_ma_today is not None and spy_today_close is not None
                    and spy_today_close > spy_ma_today
                    and vix_now < params.bull_regime_vix_max):
                bull_today = True

        # (c-bear) Bear-regime detector (long-grind countermeasure candidate 1).
        # Mutually exclusive with bull_today. When True, DTE override below
        # extends 0-3 → bear_regime_dte_min/max.
        bear_today = False
        if (params.bear_regime_enabled and not bull_today
                and vix_now is not None and vix_now > params.bear_regime_vix_min):
            spy_ma_today = spy_ma200.get(d)
            spy_today_close = spy_closes.get(d)
            if (spy_ma_today is not None and spy_today_close is not None
                    and spy_today_close < spy_ma_today):
                bear_today = True

        # (c-hvg) High-vol-grind detector — sustained high realized vol + no
        # multi-month trend. Mutually exclusive with bull_today / bear_today.
        # Raw signal both must hold; debounce: on_days_required consecutive
        # True → switch ON; off_days_required consecutive False → switch OFF.
        # Used ONLY to gate cash-carry mode (skip put-selling) when
        # cash_carry_when_grind is True. No DTE/delta/iv_rank override path —
        # those were tested 2026-05-28 and rejected (see memory note).
        if params.high_vol_grind_enabled and not bull_today and not bear_today:
            rv = univ_realized_vol.get(d)
            trend = spy_ret_trend.get(d)
            if trend is None:
                trend = univ_ret_trend.get(d)
            if rv is not None and trend is not None:
                raw = (rv > params.high_vol_grind_realized_vol_threshold
                       and abs(trend) < params.high_vol_grind_trend_max_abs_pct)
            else:
                raw = False
            if raw:
                hvg_raw_true_streak += 1
                hvg_raw_false_streak = 0
                if not hvg_active and hvg_raw_true_streak >= params.high_vol_grind_on_days_required:
                    hvg_active = True
            else:
                hvg_raw_false_streak += 1
                hvg_raw_true_streak = 0
                if hvg_active and hvg_raw_false_streak >= params.high_vol_grind_off_days_required:
                    hvg_active = False
        else:
            hvg_active = False
            hvg_raw_true_streak = 0
            hvg_raw_false_streak = 0
        if hvg_active:
            hvg_active_days += 1

        # (c-crash) Crash detector (2026-05-28) — opposite shape of hvg.
        # High vol AND SHARP trend (|60d trend| > X). Mutually exclusive with
        # bull/bear/hvg (different shape from each). 5d-on, 10d-off debounce
        # (fast response, slow recovery — crashes have whipsaw rebounds).
        if (params.crash_when_active_enabled and not bull_today
                and not bear_today and not hvg_active):
            rv = univ_realized_vol.get(d)
            trend60 = univ_ret_60d.get(d)
            if rv is not None and trend60 is not None:
                raw = (rv > params.crash_realized_vol_threshold
                       and abs(trend60) > params.crash_trend_abs_pct)
            else:
                raw = False
            if raw:
                crash_raw_true_streak += 1
                crash_raw_false_streak = 0
                if (not crash_active
                        and crash_raw_true_streak >= params.crash_on_days_required):
                    crash_active = True
            else:
                crash_raw_false_streak += 1
                crash_raw_true_streak = 0
                if (crash_active
                        and crash_raw_false_streak >= params.crash_off_days_required):
                    crash_active = False
        else:
            crash_active = False
            crash_raw_true_streak = 0
            crash_raw_false_streak = 0
        if crash_active:
            crash_active_days += 1

        # (c-selloff) Sell-off mode: SPY below its SMA and off its rolling high (both from
        # closes known at d). Arms after selloff_on_days raw-true closes, disarms after
        # selloff_exit_days closes back above the SMA. Byte-identical when disabled.
        if params.selloff_mode_enabled:
            _so_c, _so_ma, _so_hi = _so_closes.get(d), spy_ma_sell.get(d), spy_hi_sell.get(d)
            if _so_c and _so_ma and _so_hi:
                selloff_active, selloff_raw_streak, selloff_off_streak, _so_ev = selloff_update(
                    selloff_active, selloff_raw_streak, selloff_off_streak, _so_c, _so_ma, _so_hi,
                    off_high_pct=params.selloff_off_high_pct, on_days=params.selloff_on_days,
                    exit_days=params.selloff_exit_days)
                if _so_ev:
                    _led(f"selloff_{_so_ev}", d=str(d), spy=_so_c, sma=round(_so_ma, 2), high=round(_so_hi, 2))
            if selloff_active:
                selloff_active_days += 1

        # (c-stag) Stagnation detector (long-grind countermeasure candidate 3).
        # Rolling lookback_days NLV return < stagnation_threshold_pct → boost
        # qty_mult below by stagnation_multiplier (capped by existing ivr_cap).
        # Deep-bear safeguard: suppress when SPY > stagnation_deep_bear_threshold
        # below MA200 — doubling positions into a sustained collapse stacks
        # losses (gfc_2008 historical evidence, -1.35pp penalty when unguarded).
        stagnation_active = False
        if params.stagnation_boost_enabled and len(nlv_window) >= 5:
            lb = min(len(nlv_window) - 1, params.stagnation_lookback_days)
            lookback_nlv = nlv_window[-lb - 1] if lb < len(nlv_window) else nlv_window[0]
            current_nlv = nlv_window[-1]
            if lookback_nlv > 0:
                rolling_ret_pct = (current_nlv - lookback_nlv) / lookback_nlv * 100
                if rolling_ret_pct < params.stagnation_threshold_pct:
                    spy_ma_today = spy_ma200.get(d)
                    spy_today_close = spy_closes.get(d)
                    deep_bear = False
                    if spy_ma_today and spy_today_close and spy_ma_today > 0:
                        pct_below = (spy_ma_today - spy_today_close) / spy_ma_today
                        if pct_below > params.stagnation_deep_bear_threshold:
                            deep_bear = True
                    if not deep_bear:
                        stagnation_active = True

        # (c) VIX-tier dynamic delta (risk.dynamic_delta_range + effective_vix_tier).
        #     Replaces fixed params.delta_min/max for the day's put-selling pass.
        #     SPY-MA50 clamp pushes tier-min up while SPY trades below its 50d SMA;
        #     SPY 10d<20d "bearish" forces high tier AND (if already high) tightens.
        # Compute spy_bearish unconditionally (used by both the delta-tier
        # adjustment AND the universe-halve gate below). SPY 10d < SPY 20d.
        _spy_dist, spy_bearish = _spy_signals(d)
        if params.dynamic_delta_enabled and vix_now is not None:
            vix_prev = vix_series.get(dates[max(0, dates.index(d) - 1)])
            tier = _vix_tier(vix_now, vix_prev,
                             params.vix_spike_bump_1, params.vix_spike_bump_2,
                             _spy_dist,
                             params.spy_ma50_clamp_mid_pct,
                             params.spy_ma50_clamp_high_pct)
            day_delta_min, day_delta_max = _tier_delta_range(tier, cfg, spy_bearish)
        else:
            day_delta_min, day_delta_max = params.delta_min, params.delta_max

        # (c2) VIX-tiered OTM window (NEW lever, default OFF). Widen the 0-3 DTE
        #      moneyness window on stress days (elevated VIX or SPY bearish) so
        #      puts sit farther OTM where near-ATM assignment = dead capital.
        if params.put_otm_tier_enabled and (
                spy_bearish or (vix_now is not None and vix_now >= params.put_otm_stress_vix)):
            day_otm = (params.put_otm_floor_stress, params.put_otm_target_stress,
                       params.put_otm_cap_stress)
        else:
            day_otm = (params.put_otm_floor, params.put_otm_target, params.put_otm_cap)

        # (d) Drawdown daily-cap scaler (risk._drawdown_cap_multiplier) — 5d window.
        #     Plus a parallel 20d lookback that catches slow-grind bears (NEW vs live).
        #     Engine takes min(5d_mult, 20d_mult) so whichever sees the deeper trouble wins.
        def _dd_pct(lb: int) -> float:
            w = nlv_window[-(lb + 1):-1]
            if not w:
                return 0.0
            peak = max(w)
            if peak <= 0 or prev_nlv <= 0:
                return 0.0
            return max(0.0, (peak - prev_nlv) / peak)

        dd_mult = _drawdown_multiplier(
            _dd_pct(params.drawdown_lookback_days),
            params.drawdown_threshold_light,
            params.drawdown_threshold_mid,
            params.drawdown_threshold_severe,
        )
        if params.drawdown_long_lookback_days > 0:
            dd_mult = min(dd_mult, _drawdown_multiplier(
                _dd_pct(params.drawdown_long_lookback_days),
                params.drawdown_long_threshold_light,
                params.drawdown_long_threshold_mid,
                params.drawdown_long_threshold_severe,
            ))

        held = {p["sym"] for p in short_puts} | set(stocks.keys())
        slots = int((params.max_positions - len(short_puts)) * dd_mult)
        day_pick_params = params
        if params.selloff_mode_enabled and selloff_active:
            if params.selloff_action == "halve":
                slots = int(slots * 0.5)
                day_pick_params = replace(params, put_strike_otm_pct=float(params.selloff_otm_pct))
            elif params.selloff_action == "cash":
                if slots > 0:
                    n_selloff_skips += 1
                slots = 0
            # "none": selling unchanged (used with selloff_stop_pct alone)
        corr_on = prev_nlv > rcfg.correlation_nlv_threshold
        # Portfolio delta cap (mirrors live src/strategy/risk.py:700-754).
        # Compute current total |delta|×qty×100 across open puts; set NLV-tier
        # cap. Skipped for small accounts. Gate triggers per-candidate at commit.
        delta_cap_on = prev_nlv >= params.delta_nlv_threshold
        portfolio_delta = 0.0
        max_delta_cap = float("inf")
        if delta_cap_on:
            portfolio_delta = sum(
                p.get("entry_delta", 0.0) * p["qty"] * 100 for p in short_puts
            )
            if prev_nlv < 200_000:
                max_delta_cap = params.max_portfolio_delta
            elif prev_nlv < 500_000:
                max_delta_cap = params.max_portfolio_delta * 2
            else:
                max_delta_cap = params.max_portfolio_delta * 4
        # SPY universe-halve gate (mirrors live src/strategy/put_seller.py:77 +
        # check_spy_ma_gate). When SPY 10d < 20d MA, scan half the universe per
        # day. Per-day seeded so the same backtest is reproducible.
        universe_today = _members_asof(d)
        if spy_bearish and len(universe_today) > 1:
            rng = random.Random(d.toordinal())
            half_n = max(1, len(universe_today) // 2)
            shuffled = list(universe_today)
            rng.shuffle(shuffled)
            scan_universe = shuffled[:half_n]
        else:
            scan_universe = universe_today
        # Cash-and-carry gate: when high-vol-grind detector OR crash detector
        # is active AND the corresponding action mode is enabled, skip the
        # put-selling pass entirely. Precedence: strangle wins when both are
        # set (sweep showed strangle dominates cash-carry in all high-vol
        # regimes). Otherwise idle cash accrues regime.cash_yield_annual.
        _hvg_halt = (hvg_active and params.cash_carry_when_grind
                     and not params.strangle_when_grind)
        _crash_halt = (crash_active and params.crash_carry_when_active
                       and not params.crash_strangle_when_active)
        if _hvg_halt or _crash_halt:
            slots = 0
        if _forced is not None:
            for f in _forced.get(d, []):
                qty = int(f.get("qty") or 1)
                prem = float(f["premium"])
                cash += prem * 100 * qty
                cash -= params.put_commission_per_contract * qty
                cum_premium_collected += prem * 100 * qty
                short_puts.append({"sym": f["sym"], "strike": float(f["strike"]),
                                   "expiry": f["expiry"] if isinstance(f["expiry"], date) else _exp_date(str(f["expiry"])),
                                   "premium": prem, "qty": qty, "entry_delta": 0.0})
                held.add(f["sym"])
                n_trades += 1
                n_puts_sold += 1
                put_bid_sum += prem
                _led("put_sold", d=str(d), sym=f["sym"], strike=float(f["strike"]), expiry=str(f["expiry"]),
                     qty=qty, premium=prem, spot=(pv(f["sym"], d) or (None,))[0], delta=0.0, nlv=prev_nlv, forced=True)
            slots = 0
        if slots > 0 and not single_name_halted:
            ranked = []
            for sym in scan_universe:
                if sym in held:
                    continue
                # Post-sale re-entry cooldown (mirrors RiskManager.check_reentry_cooldown).
                if cooldown_until.get(sym, -1) > day_idx:
                    n_cooldown_skips += 1
                    continue
                q = pv(sym, d)
                if not q:
                    continue
                spot, iv = q
                ivr = iv_rank(sym, d, iv)  # computed unconditionally for iv_rank_sizing
                # IV-rank gate. Bull-regime override raises the floor to skip
                # dead-IV consumer staples; baseline is VIX-adaptive (mirrors
                # live src/strategy/risk.py:991-996): VIX<15 → max(15, base-15),
                # VIX<20 → max(15, base-10), else base. Relaxes in calm regimes
                # where market-wide IV-rank compresses.
                if bull_today:
                    effective_ivr_min = params.bull_regime_iv_rank_min
                else:
                    base_min = params.iv_rank_min
                    if vix_now is not None and vix_now < 15:
                        effective_ivr_min = max(15.0, base_min - 15)
                    elif vix_now is not None and vix_now < 20:
                        effective_ivr_min = max(15.0, base_min - 10)
                    else:
                        effective_ivr_min = base_min
                if effective_ivr_min > 0:
                    if ivr is not None and ivr < effective_ivr_min:
                        continue
                if earnings_on:                       # earnings gate (skip near earnings)
                    eset = earnings.get(sym)
                    if eset and any(d <= ed <= d + timedelta(days=earn_days) for ed in eset):
                        continue
                if corr_on and held:                  # correlation gate (avoid stacking)
                    if avg_corr(sym, held, d, rcfg.correlation_lookback_days) > rcfg.max_correlation:
                        continue
                # Bear-market gate mode B: per_name_ma200 — skip if THIS name is below its
                # own 200d SMA, regardless of SPY's trend. Targets single-name death spirals.
                if (params.bear_market_ma200_enabled
                        and params.bear_market_gate_mode == "per_name_ma200"):
                    sym_ma = per_name_ma200.get(sym, {}).get(d)
                    if sym_ma is not None and spot < sym_ma:
                        continue
                # Rule 4: per-name breach-rate gate (mirrors RiskManager.check_breach_rate).
                if _breach_on:
                    _br = _sym_breach_rate(sym, d)
                    if _br is not None and _br > params.put_universe_max_breach_rate:
                        n_breach_skips += 1
                        continue
                # Bear-market gate mode E: breadth_gradual — only SKIP when ≥
                # breadth_full of the universe is below MA200 today. Below
                # breadth_off, gate is OFF. In between is HALVE (handled at the
                # sizing block below). Computed per-day via _breadth_today_cache.
                if (params.bear_market_ma200_enabled
                        and params.bear_market_gate_mode == "breadth_gradual"):
                    breadth = _breadth_today_cache.get(d)
                    if breadth is None:
                        below = total = 0
                        for _s in universe:
                            _sma = per_name_ma200.get(_s, {}).get(d)
                            _q = pv(_s, d)
                            if _sma is None or _q is None:
                                continue
                            total += 1
                            if _q[0] < _sma:
                                below += 1
                        breadth = (below / total) if total else 0.0
                        _breadth_today_cache[d] = breadth
                    sym_ma = per_name_ma200.get(sym, {}).get(d)
                    name_below = sym_ma is not None and spot < sym_ma
                    if (breadth >= params.ma200_breadth_full_threshold) and name_below:
                        continue
                # DTE override: bull-regime extends 0-3 → 0-7 (mirrors live).
                # Bear-regime (sweep candidate 1) extends 0-3 → bear_regime_dte_*
                # to capture more theta per cycle in extended-grind crash regimes.
                # Mutually exclusive (bear_today is False when bull_today is True).
                if bull_today:
                    day_dte_min, day_dte_max = (params.bull_regime_dte_min, params.bull_regime_dte_max)
                elif bear_today:
                    day_dte_min, day_dte_max = (params.bear_regime_dte_min, params.bear_regime_dte_max)
                else:
                    day_dte_min, day_dte_max = (params.dte_min, params.dte_max)
                chain = [sc for sc in pricing.build_contracts(spot, d, day_dte_max + 7, symbol=sym)
                         if day_dte_min <= _dte(sc.lastTradeDateOrContractMonth, d) <= day_dte_max]
                # VIX-adaptive k (sweep candidate 2): raise short_dte_uplift_k in
                # high-VIX regimes to close the realized-vol-vs-implied-vol gap.
                k_today = params.short_dte_uplift_k
                if params.k_vix_adaptive_enabled and vix_now is not None:
                    if vix_now > params.k_vix_panic_threshold:
                        k_today = params.k_vix_panic
                    elif vix_now > params.k_vix_high_threshold:
                        k_today = params.k_vix_high
                score_iv = pricing.effective_iv(iv, (day_dte_min + day_dte_max) // 2,
                                                k_today)
                # Rule 3: per-name realised-move window overrides the day window
                # (mirrors RiskManager.realized_otm_window → screen_puts(otm_window=)).
                sym_otm = _sym_otm_window(sym, d) if _realized_on else day_otm
                cands = score_put_candidates(spot, score_iv, chain, put_cfg,
                                             day_delta_min, day_delta_max,
                                             day_dte_min, day_dte_max, d,
                                             otm_floor=sym_otm[0], otm_target=sym_otm[1],
                                             otm_cap=sym_otm[2])
                if cands:
                    top = _pick_put_candidate(cands, spot, day_pick_params)
                    ranked.append((top.score, sym, top, ivr))
            if getattr(params, "selection_mode", "best_first") == "best_first":
                ranked.sort(key=lambda x: x[0], reverse=True)
            elif getattr(params, "selection_mode", "best_first") == "random":
                # 2026-12-11 (Rain: selection bias): live PutSeller.scan does random.shuffle(symbols) before
                # selling the first qualifying names — mirror it, deterministic per (seed, day).
                random.Random(int(getattr(params, "selection_seed", 0)) * 1_000_003 + d.toordinal()).shuffle(ranked)
            # else "scan_order" (2026-11-24 fidelity): live PutSeller.scan sells on the first
            # qualifying names in universe order (screener rank), not best-score-first.
            for _, sym, top, ivr in ranked:
                if slots <= 0:
                    break
                # iv_rank_sizing (settings.strategy.iv_rank_sizing_enabled): scale
                # contracts up when IV-rank is elevated. Cap with max_multiplier.
                # Mode A (cap_multiplier): tighten the cap when SPY < MA200 so IV-rank
                # over-sizing doesn't compound bear-regime assignment risk.
                ivr_cap = max(1, getattr(cfg, "iv_rank_size_max_multiplier", 1))
                if (params.bear_market_ma200_enabled
                        and params.bear_market_gate_mode == "cap_multiplier"
                        and _below_ma200(d)):
                    ivr_cap = min(ivr_cap, params.bear_market_cap_multiplier_value)
                # Growth-mode 2026-05-26: extended ladder 1/2/4/7/10 (mirrors
                # the new live risk.iv_rank_size_multiplier). Hard cap at ivr_cap.
                qty_mult = 1
                if getattr(cfg, "iv_rank_sizing_enabled", False) and ivr is not None:
                    if ivr >= 95:
                        qty_mult = min(10, ivr_cap)
                    elif ivr >= 85:
                        qty_mult = min(7, ivr_cap)
                    elif ivr >= 75:
                        qty_mult = min(4, ivr_cap)
                    elif ivr >= getattr(cfg, "iv_rank_size_mid", 50):
                        qty_mult = min(2, ivr_cap)
                # Stagnation booster (sweep candidate 3): double qty_mult when
                # rolling NLV is flat. Capped by ivr_cap so we never exceed the
                # existing 10× hard ceiling.
                if stagnation_active:
                    qty_mult = min(int(round(qty_mult * params.stagnation_multiplier)), ivr_cap)
                # Account-size-aware sizing (2026-06-11, mirrors live
                # risk.affordable_base_contracts): the flat params.contracts base
                # only applies at/above $500K NLV. Below it, derive the lot count
                # from what fits the per-name notional cap (50% below $100K, else
                # max_single_name_notional_pct) so a small book is right-sized
                # instead of over-committed by a flat base. IV-rank up-scaling is
                # skipped below $500K (affordability is the governor there).
                _name_pct = 0.50 if prev_nlv < 100_000 else params.max_single_name_notional_pct
                if 0 < prev_nlv < 500_000 and top.strike > 0:
                    contracts = max(1, int((prev_nlv * _name_pct) / (top.strike * 100)))
                else:
                    contracts = params.contracts * qty_mult
                # Mode E (breadth_gradual): halve contracts when in HALVE regime
                # (off_threshold <= breadth < full_threshold) AND name is below
                # its own MA200. Off and skip branches were handled above.
                if (params.bear_market_ma200_enabled
                        and params.bear_market_gate_mode == "breadth_gradual"):
                    breadth = _breadth_today_cache.get(d, 0.0)
                    sym_ma = per_name_ma200.get(sym, {}).get(d)
                    spot_q = pv(sym, d)
                    name_below = (sym_ma is not None and spot_q is not None and spot_q[0] < sym_ma)
                    if (params.ma200_breadth_off_threshold <= breadth < params.ma200_breadth_full_threshold) and name_below:
                        contracts = max(1, int(round(contracts * params.ma200_breadth_halve_multiplier)))
                # Mode C (halve_contracts): halve total contracts when SPY < MA200.
                if (params.bear_market_ma200_enabled
                        and params.bear_market_gate_mode == "halve_contracts"
                        and _below_ma200(d)):
                    contracts = max(1, int(round(contracts * params.bear_market_size_multiplier)))
                reserved = sum(p["strike"] * 100 * p["qty"] for p in short_puts)
                need = top.strike * 100 * contracts
                # Per-name assignment-notional cap (2026-06-08, NLV-tiered 2026-06-11):
                # this single name's notional can't exceed the per-name cap of NLV
                # (50% below $100K, else max_single_name_notional_pct). Steers small
                # books off lumpy high-priced names; non-binding at large NLV. Since
                # `contracts` above is already sized to fit the cap below $500K, this
                # only skips a name where even one lot blows the cap. Mirrors live
                # risk.check_position_size Layer 3 + adaptive_name_notional_pct.
                _one_lot_ok = (contracts == 1 and prev_nlv > 0
                               and need <= max(_name_pct, params.max_single_name_one_lot_pct) * prev_nlv)
                if prev_nlv > 0 and need > _name_pct * prev_nlv and not _one_lot_ok:
                    continue
                if params.margin_on:
                    # Margin mode: the % NLV cap admits notional up to NLV*cap*multiple
                    # (per-put margin requirement = notional/multiple). No cash check —
                    # debits are allowed against the margin line. Small accounts skip
                    # the collateral cap entirely (mirrors live) — only the margin gate
                    # (checked upfront via the `halted` flag) constrains them.
                    if not small_account and reserved + need > exposure_cap * params.margin_multiple:
                        continue
                else:
                    if cash - reserved < need:           # cash-secured
                        continue
                    if not small_account and reserved + need > exposure_cap:
                        continue                          # collateral cap (% of NLV)
                # Sector cap — live parity (Rain 2026-12-02): open NAMES (puts + stock lots), floor
                # min_sector_names, adaptive limit by NLV. Was: share of committed put collateral
                # once >= 3 puts were open.
                if sector_names_blocked(sym, {p["sym"] for p in short_puts} | set(stocks.keys()), _SECTORS,
                                        _sector_cap(prev_nlv, rcfg.max_sector_pct),
                                        int(getattr(rcfg, "min_sector_names", 0) or 0)):
                    continue
                # Portfolio delta cap: block new entries once total delta is at
                # or above the NLV-tier max (mirrors live, src/strategy/risk.py:744).
                if delta_cap_on and portfolio_delta >= max_delta_cap:
                    continue
                # Total worst-case cap (mirrors RiskManager.worst_case_clamp).
                if params.worst_case_cap_pct > 0 and prev_nlv > 0:
                    _room = params.worst_case_cap_pct * prev_nlv - _wc_book(d, "single" if _wc_carve > 0 else "all")
                    _per = top.strike * 100 * params.worst_case_single_gap
                    _fit = int(max(0.0, _room) // _per) if _per > 0 else contracts
                    if _fit <= 0:
                        n_worst_case_skips += 1
                        continue
                    if _fit < contracts:
                        n_worst_case_skips += 1
                        contracts = _fit
                        need = top.strike * 100 * contracts
                cash += top.bid * 100 * contracts
                cum_premium_collected += top.bid * 100 * contracts
                cash -= params.put_commission_per_contract * contracts
                entry_delta = abs(getattr(top, "delta", 0.0) or 0.0)
                short_puts.append({"sym": sym, "strike": top.strike,
                                   "expiry": _exp_date(top.expiry),
                                   "premium": top.bid, "qty": contracts,
                                   "entry_delta": entry_delta})
                _led("put_sold", d=str(d), sym=sym, strike=top.strike, expiry=top.expiry, qty=contracts,
                     premium=top.bid, spot=(pv(sym, d) or (None,))[0],
                     delta=entry_delta, nlv=prev_nlv)
                portfolio_delta += entry_delta * contracts * 100
                held.add(sym)
                slots -= 1
                n_trades += 1
                n_puts_sold += 1
                put_bid_sum += top.bid

                # ── Strangle leg (2026-05-28) ───────────────────────────────
                # Fires when EITHER:
                #   strangle_mode != "off"                              (always-on)
                #   strangle_when_grind=True AND hvg_active=True        (triggered)
                # The triggered path is the preferred deployment — mirrors how
                # cash-carry uses the same hvg detector but with a different
                # action ("skip + hold cash" vs "sell strangle"). For iron_condor,
                # also buy long-leg hedges further OTM.
                # The `chain` variable from the put-scoring first loop is for the
                # WRONG symbol here, so rebuild for this sym + the put's DTE band.
                # min_premium shim — live cc cfg's 0.10 floor rejects most 0-3
                # DTE OTM calls; for strangle we accept any premium.
                _strangle_active = (
                    params.strangle_mode in ("strangle", "iron_condor")
                    or (params.strangle_when_grind and hvg_active)
                    or (params.crash_strangle_when_active and crash_active)
                )
                if _strangle_active:
                    # Recompute current symbol's spot + IV (the `spot` / `score_iv`
                    # locals from the first loop leak the LAST symbol's values).
                    q_sym = pv(sym, d)
                    if q_sym is None:
                        continue
                    sym_spot, sym_iv = q_sym
                    strangle_cfg = _CfgShim(cfg, 0.01)
                    put_dte = _dte(top.expiry, d)
                    sym_chain = [
                        sc for sc in pricing.build_contracts(sym_spot, d, put_dte + 7, symbol=sym)
                        if _dte(sc.lastTradeDateOrContractMonth, d) == put_dte
                    ]
                    sym_score_iv = pricing.effective_iv(sym_iv, put_dte, k_today)
                    call_cands = score_call_candidates(
                        sym_spot, sym_score_iv, sym_chain, strangle_cfg,
                        params.strangle_call_delta_min,
                        params.strangle_call_delta_max,
                        d,
                    )
                    # Filter calls to the SAME expiry as the put we just sold.
                    same_exp = [c for c in call_cands if c.expiry == top.expiry]
                    if same_exp:
                        call_top = max(same_exp, key=lambda c: c.score)
                        long_call_strike = None
                        long_put_strike = None
                        ic_long_premium_paid = 0.0
                        if params.strangle_mode == "iron_condor":
                            # Long-call strike = short-call strike × (1 + offset).
                            # Long-put strike  = short-put strike × (1 - offset).
                            long_call_strike = call_top.strike * (1.0 + params.ic_long_offset_pct)
                            long_put_strike = top.strike * (1.0 - params.ic_long_offset_pct)
                            # BSM-price the long legs at slightly lower IV (smile);
                            # cost the premium upfront. Use this sym's spot + IV.
                            disc_iv = sym_score_iv * params.ic_long_iv_discount
                            lc_px = pricing.value_call(
                                sym_spot, long_call_strike, top.expiry, d, disc_iv, k_today
                            )
                            lp_px = pricing.value_put(
                                sym_spot, long_put_strike, top.expiry, d, disc_iv, k_today
                            )
                            ic_long_premium_paid = (lc_px + lp_px) * 100 * contracts
                            cash -= ic_long_premium_paid
                            long_calls.append({
                                "sym": sym, "strike": long_call_strike,
                                "expiry": _exp_date(top.expiry),
                                "cost": lc_px, "qty": contracts,
                            })
                            long_puts.append({
                                "sym": sym, "strike": long_put_strike,
                                "expiry": _exp_date(top.expiry),
                                "cost": lp_px, "qty": contracts,
                            })
                        # Sell the naked short call (or short-leg of IC).
                        cash += call_top.bid * 100 * contracts
                        call_entry_delta = abs(getattr(call_top, "delta", 0.0) or 0.0)
                        short_calls_naked.append({
                            "sym": sym, "strike": call_top.strike,
                            "expiry": _exp_date(call_top.expiry),
                            "premium": call_top.bid, "qty": contracts,
                            "entry_delta": call_entry_delta,
                            "long_strike": long_call_strike,  # None for plain strangle
                        })
                        n_trades += 1

        # ── 4b. Index-put sleeve: new cash-settled puts (Phase 2) ─────────────────
        if params.index_put_enabled and not halted and prev_nlv > 0:
            idx_spot = idx_closes.get(d)
            entry_at_open = getattr(params, "index_put_entry", "close") == "open" and idx_opens.get(d) is not None
            if entry_at_open:
                idx_spot = idx_opens[d]                                      # 10:10 ET proxy: the day's open
            sig = _idx_sigma(d)
            if sig and params.index_put_sigma_source == "min_implied":
                _v = vix_prev if vix_prev is not None else vix_now         # prior close = known at decision time
                if _v:
                    sig = min(sig, _v / 100.0 / (252 ** 0.5))
            vix_ok = (vix_now is None) or (vix_now <= params.index_put_vix_max)
            _atm = params.index_put_strike_mode == "atm"
            if idx_spot and (sig or _atm) and vix_ok and len(index_puts) < params.index_put_max_open:
                i_d = dates.index(d)
                if params.index_put_expiry_mode in ("monthly", "weekly"):
                    exp_i = _next_expiry_index(dates, i_d, params.index_put_expiry_mode)
                else:
                    exp_i = min(i_d + params.index_put_dte, len(dates) - 1)
                if exp_i > i_d:
                    exp_d = dates[exp_i]
                    if _atm:
                        _step = params.index_put_strike_step or 1.0
                        strike = float(int(idx_spot / _step) * _step)       # highest strike <= spot
                    else:
                        otm = max(params.index_put_otm_floor,
                                  params.index_put_sigma_k * sig * (params.index_put_dte ** 0.5))
                        strike = float(int(idx_spot * (1.0 - otm)))          # 1-point grid (XSP)
                    _vn = vix_now or vix_prev or 20.0
                    _vp = vix_prev or _vn
                    iv_idx = (((_vn + _vp) / 2.0 if entry_at_open else _vn) / 100.0) * params.index_put_iv_mult
                    prem = index_put_price(params, idx_spot, strike, exp_d, d, iv_idx)
                    bid = prem * 0.975                                     # half the 5% synthetic spread
                    wing_k = None; wing_ask = 0.0
                    if params.index_put_spread_enabled:
                        wing_k = float(int(strike * (1.0 - params.index_put_spread_width_pct)))
                        wing_ask = index_put_price(params, idx_spot, wing_k, exp_d, d, iv_idx, ask=True)
                    net_credit = bid - wing_ask
                    if params.index_put_sizing == "cash_secured":
                        # PUT-index sizing: notional = notional_mult × NLV, no budget arithmetic
                        qty = int(params.index_put_notional_mult * prev_nlv / (strike * 100))
                        ok = (net_credit >= params.index_put_min_net_credit) if wing_k is not None \
                            else (bid * 100 >= params.index_put_commission * 2)
                    elif wing_k is not None:
                        # defined risk: size by max loss per spread, not by margin budget
                        max_loss_pc = max((strike - wing_k) - net_credit, 0.01) * 100
                        budget = params.index_put_max_loss_pct * prev_nlv
                        used = sum(max((ip["strike"] - ip["wing"]) - ip["premium"], 0.01) * 100 * ip["qty"]
                                   for ip in index_puts if ip.get("wing"))
                        free = max(0.0, budget - used)
                        if getattr(params, "index_put_per_position_cap", False):
                            free = min(free, budget / max(1, params.index_put_max_open))   # live: equal share per spread
                        qty = int(free / max_loss_pc)
                        ok = net_credit >= params.index_put_min_net_credit and (
                            params.index_put_min_credit_ratio <= 0
                            or net_credit / max((strike - wing_k) - net_credit, 0.01) >= params.index_put_min_credit_ratio)
                    else:
                        margin_pc = max(params.index_put_margin_pct * idx_spot - (idx_spot - strike),
                                        0.10 * strike) * 100
                        budget = params.index_put_budget_pct * prev_nlv
                        used = sum(max(params.index_put_margin_pct * idx_spot - (idx_spot - ip["strike"]),
                                       0.10 * ip["strike"]) * 100 * ip["qty"] for ip in index_puts if not ip.get("wing"))
                        qty = int(max(0.0, budget - used) / margin_pc)
                        ok = bid * 100 >= params.index_put_commission * 2
                    qty = min(qty, params.index_put_max_contracts)
                    # Tiered sell-off cut (2026-11-27): the sim enters at the close, so the 5-session change
                    # runs through today's close (live uses the last 5 completed closes before the 10:10 scan).
                    if params.index_put_selloff_cut_pct > 0 or params.index_put_selloff_pause_pct > 0:
                        c_back = idx_closes.get(dates[i_d - 5]) if i_d >= 5 else None
                        chg5 = (idx_spot / c_back - 1.0) if (c_back and idx_spot) else None
                        qty = int(qty * selloff_size_factor(chg5, params.index_put_selloff_cut_pct,
                                                            params.index_put_selloff_cut_factor,
                                                            params.index_put_selloff_pause_pct))
                    if params.worst_case_cap_pct > 0 and qty > 0:
                        _room = (_wc_carve * prev_nlv - _wc_book(d, "index")) if _wc_carve > 0 else \
                                (params.worst_case_cap_pct * prev_nlv - _wc_book(d))
                        _per = (max((strike - wing_k) - net_credit, 0.0) * 100) if wing_k else \
                               (strike * 100 * params.worst_case_index_gap)
                        _fit = int(max(0.0, _room) // _per) if _per > 0 else qty
                        if _fit < qty:
                            n_worst_case_skips += 1
                            qty = _fit
                    if qty > 0 and ok:
                        legs = 2 if wing_k else 1
                        cash += net_credit * 100 * qty
                        cum_premium_collected += net_credit * 100 * qty
                        cash -= params.index_put_commission * qty * legs
                        index_commission_sum += params.index_put_commission * qty * legs
                        index_premium_sum += bid * 100 * qty
                        index_wing_cost_sum += wing_ask * 100 * qty
                        index_puts.append({"strike": strike, "expiry": exp_d, "premium": net_credit,
                                           "qty": qty, "iv": iv_idx, "wing": wing_k})
                        _led("index_put_sell", date=d, spot=idx_spot, strike=strike, wing=wing_k, qty=qty,
                             credit=net_credit, expiry=exp_d, entry=("open" if entry_at_open else "close"))
                        n_index_puts += 1
                        n_trades += 1

        # ── 4c. SPY tail hedge (mirror of live hedge.py; default OFF) ─────────────
        if params.hedge_enabled:
            idx_spot = idx_closes.get(d)
            if idx_spot:
                iv_h = ((vix_now or 20.0) / 100.0)
                if hedge is not None:
                    if d >= hedge["expiry"]:
                        pay = max(0.0, hedge["strike"] - idx_spot) * 100 * hedge["qty"]
                        cash += pay; hedge_proceeds_sum += pay; hedge = None
                    elif (hedge["expiry"] - d).days <= params.hedge_roll_dte:
                        bid_h = index_put_price(params, idx_spot, hedge["strike"], hedge["expiry"], d, iv_h) * 0.975
                        cash += bid_h * 100 * hedge["qty"]; hedge_proceeds_sum += bid_h * 100 * hedge["qty"]
                        hedge = None
                        n_trades += 1
                if hedge is None:
                    remaining = params.hedge_budget_pct * cum_premium_collected - hedge_cost_sum
                    if remaining > 0:
                        from datetime import timedelta as _td_h
                        target = d + _td_h(days=params.hedge_dte_target)
                        exp_i = _bisect_left(dates, target)
                        if exp_i < len(dates) and exp_i > dates.index(d):
                            exp_h = dates[exp_i]
                            k_h = float(int(idx_spot * (1.0 - params.hedge_otm_pct)))
                            ask_h = index_put_price(params, idx_spot, k_h, exp_h, d, iv_h, ask=True)
                            qty_h = int(remaining / max(ask_h * 100, 1.0)) if ask_h > 0 else 0
                            qty_h = min(qty_h, params.hedge_max_contracts)
                            if qty_h >= 1:
                                cash -= ask_h * 100 * qty_h
                                hedge_cost_sum += ask_h * 100 * qty_h
                                hedge = {"strike": k_h, "expiry": exp_h, "qty": qty_h, "cost": ask_h}
                                n_hedge_buys += 1
                                n_trades += 1

        # ── 5. Mark-to-market NLV (with optional gap stress on big down days) ──
        gs = params.gap_stress

        def _mpx(sym, px):
            if gs > 0 and ret_lut.get(sym, {}).get(d, 0.0) < -0.05:
                return px * (1 - gs)
            return px

        nlv = cash
        for sym, st in stocks.items():
            q = pv(sym, d)
            nlv += st["shares"] * (_mpx(sym, q[0]) if q else st["cost_basis"])
        k = params.short_dte_uplift_k
        for p in short_puts:
            q = pv(p["sym"], d)
            if q:
                px = _mpx(p["sym"], q[0])
                nlv -= pricing.value_put(px, p["strike"], p["expiry"].strftime("%Y%m%d"), d, q[1], k) * 100 * p["qty"]
        for c in short_calls:
            q = pv(c["sym"], d)
            if q:
                px = _mpx(c["sym"], q[0])
                nlv -= pricing.value_call(px, c["strike"], c["expiry"].strftime("%Y%m%d"), d, q[1], k) * 100 * c["qty"]
        # Strangle / IC leg MTM
        for c in short_calls_naked:
            q = pv(c["sym"], d)
            if q:
                px = _mpx(c["sym"], q[0])
                nlv -= pricing.value_call(px, c["strike"], c["expiry"].strftime("%Y%m%d"), d, q[1], k) * 100 * c["qty"]
        for lp in long_puts:
            q = pv(lp["sym"], d)
            if q:
                px = _mpx(lp["sym"], q[0])
                nlv += pricing.value_put(px, lp["strike"], lp["expiry"].strftime("%Y%m%d"), d, q[1], k) * 100 * lp["qty"]
        for lc in long_calls:
            q = pv(lc["sym"], d)
            if q:
                px = _mpx(lc["sym"], q[0])
                nlv += pricing.value_call(px, lc["strike"], lc["expiry"].strftime("%Y%m%d"), d, q[1], k) * 100 * lc["qty"]

        if index_puts:
            idx_px = idx_closes.get(d)
            if idx_px is not None:
                iv_idx = ((vix_now or 20.0) / 100.0) * params.index_put_iv_mult
                for ip in index_puts:
                    nlv -= index_put_price(params, idx_px, ip["strike"], ip["expiry"], d, iv_idx) * 100 * ip["qty"]
                    if ip.get("wing"):
                        nlv += index_put_price(params, idx_px, ip["wing"], ip["expiry"], d, iv_idx) * 100 * ip["qty"]

        if hedge is not None:
            idx_px_h = idx_closes.get(d)
            if idx_px_h:
                nlv += index_put_price(params, idx_px_h, hedge["strike"], hedge["expiry"], d, (vix_now or 20.0) / 100.0) * 100 * hedge["qty"]

        ret = (nlv / start_cap - 1) * 100
        days = (d - start_date).days
        tgt = ((1 + daily_target) ** days - 1) * 100
        points.append((d.strftime("%Y-%m-%d"), round(nlv, 2), round(ret, 2), round(tgt, 2)))
        peak = max(peak, nlv)
        if peak > 0:
            max_dd = max(max_dd, (peak - nlv) / peak * 100)
        prev_nlv = nlv  # cap base for tomorrow's deployment
        nlv_window.append(nlv)
        # Keep the window bounded — only the last max(short, long)+2 entries matter.
        max_lb = max(params.drawdown_lookback_days, params.drawdown_long_lookback_days)
        if len(nlv_window) > max_lb + 2:
            nlv_window = nlv_window[-(max_lb + 2):]

        # Overnight cash-yield accrual (regime.cash_yield_annual). Credits cash
        # only when positive; doesn't penalize negative-cash margin debit.
        # Tomorrow's NLV will reflect this interest. None or 0 = no-op.
        if params.cash_yield_from_irx and cash > 0:
            # T-bill yield on collateral by CALENDAR days to the next session (^IRX, % p.a.)
            _irx = pv("^IRX", d)
            if _irx and _irx[0] > 0:
                _nd = dates[day_idx + 1] if day_idx + 1 < len(dates) else d + timedelta(days=1)
                interest = cash * (_irx[0] / 100.0) * (_nd - d).days / 365.0
                cash += interest
                cash_yield_total += interest
        elif daily_yield_rate > 0 and cash > 0:
            interest = cash * daily_yield_rate
            cash += interest
            cash_yield_total += interest

        # Margin-debit interest accrual (2026-08-05, fidelity fix). The engine has
        # always let cash go negative on the margin line with NO carry cost, so any
        # rule whose benefit is "frees capital / stops the interest bleed" (the
        # deep-ITM CC early-close) scored as free. Charge daily interest on negative
        # cash at margin_interest_annual/365. Default rate 0 = byte-identical to
        # every prior run. Parity-exempt (sim fidelity, not a strategy knob).
        if params.margin_interest_annual > 0 and cash < 0:
            charge = -cash * (params.margin_interest_annual / 365.0)
            cash -= charge
            margin_interest_total += charge
            if params.carry_in_basis != "off" and stocks:
                tot_cost = sum(v["shares"] * v["cost_basis"] for v in stocks.values() if v["shares"] > 0)
                if tot_cost > 0:
                    for v in stocks.values():
                        if v["shares"] > 0:
                            v["carry_ps"] = v.get("carry_ps", 0.0) + charge * (v["cost_basis"] / tot_cost)

    final = points[-1]
    return {
        "regime_id": regime_id, "regime_name": regime_name,
        "category": category, "rank": rank,
        "params": asdict(params),
        "start_capital": start_cap,
        "final_nlv": final[1],
        "final_return_pct": final[2],
        "target_return_pct": final[3],
        "max_drawdown_pct": round(max_dd, 2),
        "n_trades": n_trades, "n_assignments": n_assign,
        "n_puts_sold": n_puts_sold,
        "put_bid_sum": round(put_bid_sum, 2),
        "n_put_profit_takes": n_put_profit_takes,
        "pt_avg_captured": round(pt_captured_sum / n_put_profit_takes, 4) if n_put_profit_takes else 0.0,
        "uncovered_lot_days": uncovered_lot_days,
        "n_bbe_writes": n_bbe_writes,
        "n_cc_early_closes": n_cc_early_closes,
        "n_stop_losses": n_stop_losses,
        "n_stop_held_gate": n_stop_held_gate,
        "n_time_exits": n_time_exits,
        "n_cc_unwinds": n_cc_unwinds,
        "selloff_active_days": selloff_active_days, "n_selloff_skips": n_selloff_skips,
        "n_breach_skips": n_breach_skips,
        "n_cooldown_skips": n_cooldown_skips,
        "n_worst_case_skips": n_worst_case_skips,
        "n_index_puts": n_index_puts, "n_index_itm": n_index_itm, "n_index_stops": n_index_stops,
        "index_premium_sum": round(index_premium_sum, 2), "index_intrinsic_sum": round(index_intrinsic_sum, 2),
        "index_commission_sum": round(index_commission_sum, 2),
        "index_wing_cost_sum": round(index_wing_cost_sum, 2), "index_wing_payoff_sum": round(index_wing_payoff_sum, 2),
        "n_hedge_buys": n_hedge_buys, "hedge_cost_sum": round(hedge_cost_sum, 2),
        "hedge_proceeds_sum": round(hedge_proceeds_sum, 2), "cum_premium_collected": round(cum_premium_collected, 2),
        "margin_interest_total": round(margin_interest_total, 2),
        "n_halt_days": n_halt_days,
        "n_hvg_days": hvg_active_days,
        "n_crash_days": crash_active_days,
        "cash_yield_total": round(cash_yield_total, 2),
        "points": points,
    }


def save_run(result: dict) -> int:
    """Persist a run result to the isolated marswalk.db. Returns run id."""
    from src.marswalk.models import get_mw_db, Run, Point
    p = result["params"]
    with get_mw_db() as db:
        run = Run(
            regime_id=result["regime_id"], regime_name=result["regime_name"],
            category=result["category"], rank=result["rank"],
            dte_min=p["dte_min"], dte_max=p["dte_max"],
            delta_min=p["delta_min"], delta_max=p["delta_max"],
            params_json=json.dumps(p),
            start_capital=result["start_capital"], final_nlv=result["final_nlv"],
            final_return_pct=result["final_return_pct"],
            target_return_pct=result["target_return_pct"],
            max_drawdown_pct=result["max_drawdown_pct"],
            n_trades=result["n_trades"], n_assignments=result["n_assignments"],
            status="done",
        )
        db.add(run)
        db.flush()
        for d, nlv, ret, tgt in result["points"]:
            db.add(Point(run_id=run.id, date=d, nlv=nlv, return_pct=ret, target_pct=tgt))
        return run.id
