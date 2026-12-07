"""
Portfolio-specific configuration — three-tier long-term portfolio.

Tiers:
  - dividend:     15% — established dividend growers, best 15yr total return
  - breakthrough: 25% — frontier tech, may not be profitable yet
  - growth:       60% — proven track record, expanding TAM
"""
from __future__ import annotations

from pydantic import BaseModel


class TierAllocation(BaseModel):
    """Configurable tier proportions. Must sum to 1.0."""
    dividend: float = 0.15
    breakthrough: float = 0.25
    growth: float = 0.60


class PutEntryConfig(BaseModel):
    """Configuration for put-selling as entry mechanism."""
    enabled: bool = True
    # If current price is within X% of target, buy directly instead
    direct_buy_threshold_pct: float = 2.0
    # Put strike = target buy price (% below current price)
    target_discount_pct: float = 5.0
    # DTE range for entry puts (longer than options trader — we want assignment)
    min_dte: int = 14
    max_dte: int = 45
    # Max contracts per stock for entry
    max_contracts: int = 1
    # If a put expires worthless, re-sell at same or lower strike
    auto_resell: bool = True


class CompounderConfig(BaseModel):
    """Knobs for the long-horizon 'compounder accumulation' strategy."""
    # Ranking: 10x fundamental score blended with 12-1 momentum percentile
    rank_fund_weight: float = 0.70
    rank_mom_weight: float = 0.30
    # Target weights
    per_name_cap_pct: float = 0.06     # cap a normal name at 6% of the portfolio
    cash_buffer_pct: float = 0.03      # keep ~3% uninvested operational cash
    # Conviction steepness for target sizing: within a tier, weight ∝ rank_score ** conviction_power.
    # 1.0 = near-flat (effective ~100 names); >1 concentrates dollars in the top-ranked names up to
    # the per-name caps (which remain the hard ceiling, so it self-limits). We trust the ranking's
    # ordering, so lean the book a little more toward the top names it surfaces.
    conviction_power: float = 1.75
    # Screener drop-out handling. When the monthly screener drops a name we still HOLD, it is retained
    # (not force-sold — tax/churn) but it dropped for a REASON, so we stop pouring NEW capital in: the
    # held drop-out is FROZEN — target pinned to what's already invested, never bought up, never sold —
    # and its would-be budget REDISTRIBUTES to current members. A drop-out = a watchlist name the screen
    # flagged `pending_removal` (set on drop, CLEARED on re-admit — so a returning name auto-unfreezes).
    # TOP-K conviction buffer: a drop-out
    # still ranking in the top-`freeze_buffer_topk` on the LIVE rank is NOT frozen (spare a name that's
    # still genuinely elite / likely re-admitted next screen); freeze_buffer_topk=0 = TOTAL freeze (no
    # exception — the default, since a drop-out ranks below the members by construction and the screener's
    # fundamental veto shouldn't be overridden by momentum rank). A/B (scripts/compounder_freeze_ab.py) at
    # the LIVE universe shape (~90% members, low churn) is a near-tie freeze-vs-keep — the backtest scores
    # STATIC fundamentals so it can't see WHY a name dropped, which is exactly the case for freezing; given
    # the tie we respect the screen's drop. Never touches the crash-reserve deployment path. Set
    # freeze_dropped_names=False for pre-2026-08 behaviour (a held drop-out keeps a full target).
    freeze_dropped_names: bool = True
    freeze_buffer_topk: int = 0        # >0: keep buying a drop-out still in the top-K live rank; 0 = total freeze
    # Laggard re-fill gate (Rain, 2026-09-15). Targets are a % of NLV, so a name that was once bought
    # to 100% of target drifts back under it whenever its price lags the book — and the gap-filler
    # would top it up again and again ("continuous gap-filling"). For names ranked BELOW
    # laggard_refill_rank_min that have ALREADY reached target once, that re-fill is SKIPPED unless
    # the price is at least laggard_refill_drop_pct below the position's average purchase price —
    # i.e. only a real pullback earns a low-conviction name more capital. Names never yet filled,
    # and names ranked at/above the cutoff, are unaffected. A live crash tranche BYPASSES it exactly
    # as it bypasses the late-session / green-before-yellow gates (the crash regime and its
    # exceptions are untouched — urgent deploy stays urgent). The "reached target" flag is remembered in portfolio_state (compounder_target_reached) and clears
    # when the position is closed. 0 disables the gate.
    laggard_refill_rank_min: int = 50       # applies to names ranked strictly below this (rank > 50)
    laggard_refill_drop_pct: float = 0.15   # re-fill allowed only when price <= avg_cost × (1 − 15%)
    # Conviction: the top fraction of the ranked universe are "leaders" — they get a higher
    # per-name cap AND are always bought directly (never routed to put-selling), so the engine
    # never under-accumulates or caps the upside of the names most likely to deliver the 10x.
    leader_top_frac: float = 0.20      # top 20% of the ranked universe = leaders
    leader_cap_pct: float = 0.10       # leaders may start at up to 10% of the portfolio
    # Tier budgets for the compounder (kept separate from the global TierAllocation so the
    # universe screener / classic strategy are untouched). Trimmed dividend → growth/breakthrough
    # to lean into the 10x engine; must sum to 1.0.
    tier_growth: float = 0.65
    tier_breakthrough: float = 0.30
    tier_dividend: float = 0.05
    # Durability picks (Rain, 2026-10-24): five growth-tier slots are reserved for the names whose
    # product is SCARCE HUMAN LABOUR — work AI and robots will not do in 10-15 years, few people
    # willing or able to do it, and the company sets the price or owns the asset (Cintas, WM,
    # Welltower, HCA, APi type). The screen scores every growth candidate on a durability index and
    # guarantees the top `tier_count_durability_picks` a place in the 60 (see PortfolioConfig).
    # They stay ORDINARY growth rows for the buyer — same green/yellow gate, ladder and timing.
    # The one sizing exception: the raw rank formula (growth-heavy) would size a 5%-grower at
    # ~0.3-0.5% of the book, so a pick's rank score is lifted to at least this quantile of the
    # growth tier's rank scores before conviction weighting (0.50 = the tier median → ~1% target,
    # roughly a mid growth position). Applies to picks only; every other name is sized as before.
    durability_rank_floor_quantile: float = 0.50
    # Base + crash reserve deployment — deploy the bulk within ~1 trading month, keep a small
    # crash hedge that bleeds in fast if no drawdown materializes.
    base_pct: float = 0.90             # deploy 90% as the fast-DCA'd base (10% parked crash reserve)
    dca_horizon_days: int = 21         # routine top-ups deploy over ≈1 month of trading days
    # Lump defusal: the DCA horizon STRETCHES with the size of the undeployed gap, so a big new deposit
    # (gap ≈ the whole base) averages in over ~lump_horizon_days instead of ~1 month — you're never
    # fully deployed right before a crash. Small routine top-ups still deploy over dca_horizon_days.
    lump_horizon_days: int = 126       # ≈6 months — full-lump deployment horizon
    # Froth throttle: slow base deployment when SPY is extended above its 200-day trend (deploy slower
    # into euphoria, full speed once at/below trend). Never throttles the crash dump. floor > 0 so a
    # persistent melt-up never fully stalls deployment (stagnation-aversion); set floor 0 for a hard pause.
    deploy_throttle_start_pct: float = 5.0    # SPY % over 200-DMA where slowing begins
    deploy_throttle_full_pct: float = 15.0    # …where the throttle hits its floor (matches overbought guard)
    deploy_throttle_floor: float = 0.25       # min pace fraction at extreme froth (never fully stop)
    # Buy-ordering policy: PRIORITY first, timing second (timing must never invert the priority).
    #   GREEN (at/below fair) — bought by rank/underweight, but only in the last `late_session_minutes` of
    #     each name's OWN session. These pulling-back names drift DOWN intraday: measured ≈ −1.8% close-vs-open
    #     and ≈ −1.0% close-vs-actual-fill over the 29 real compounder buys, confirmed on a 5-regime OHLC
    #     backtest whose winning variant filled AT THE CLOSE. So a late entry is materially cheaper than
    #     firing on the first post-open scan — and "late" means near the bell, not two hours before it.
    #   YELLOW (above fair, extended) — bought ONLY once the ENTIRE green list has reached target, and then
    #     with no late gate (fills early in the day). A yellow must never take budget that a still-underweight
    #     green has a claim on: yellow is the last resort, after every good-priced name is done.
    # Crash tranches bypass both gates (urgent deploy). With the 2h buy-scan cadence a 120-min window catches
    # exactly one in-window pass per market per day. late_session_only_green=False restores all-day buying with
    # the plain green-before-yellow queue order (the pre-2026-07-15 behaviour).
    late_session_only_green: bool = True
    # Amendment (Rain, 2026-09-18): a yellow is unblocked as soon as every green has been filled to target
    # AT LEAST ONCE (the compounder_target_reached map, same one the laggard gate uses) — not every scan
    # that a once-full green shows a marginal re-opened gap (targets move with NLV/price, so those gaps
    # re-open continuously). And the queue then PREFERS yellows over those marginal green re-fills:
    # never-filled greens → yellows → once-filled greens' re-fills. Only never-filled greens block
    # yellows. Crash regime untouched: a live crash tranche keeps the plain green-first order and its
    # gate bypass. False restores "any underweight green blocks every yellow".
    yellow_after_greens_once_full: bool = True
    # 2026-10-19 (Rain): 120 → 40. The 120 was never a measured entry point — it was the 2h scan grid's
    # period, chosen so the grid admitted exactly one scan per window, and WHERE in those two hours the
    # buy landed was the grid's phase. Once the window-open pass (below) pinned it to the first tick,
    # every marketable green bought ~110 min before the close (ESLT 2026-10-19 at 14:36 against a 16:25
    # close) and gave up the drift the window exists to capture. 40 = the 15-min runway floor + a 25-min
    # band the 5-min sub-grid cannot miss, even when the :30 price update holds the lock for a while
    # (Singapore closes 09:16 UTC, so its band 08:36-09:01 is cut by one tick when that update runs long). Low-urgency bids still
    # rest under the market for the band's duration; the after-market hour on the US is unchanged.
    late_session_minutes: int = 40
    # RUNWAY FLOOR — built 2026-09-22, MEASURED, and shipped OFF. Keep it that way without new data.
    #
    # The theory was that a green buy placed seconds before the bell cannot fill: on 09-21 and 09-22 the
    # 2h scan grid landed at 05:58 UTC against an 06:00 UTC Tokyo/Sydney close and four cards died with
    # 38-55 seconds of runway. The theory is WRONG. Over the 85 filled orders since 2026-06-25, the
    # sub-5-minute zone holds 5 FILLS against those 4 deaths, and the runways interleave completely:
    #
    #     XRO  0.5 min -> FILLED (09-17)      XRO  0.5 min -> died (09-21)
    #     MA   0.6 min -> FILLED  $97,880     XRO  0.6 min -> died (09-22)
    #     BKNG 1.0 min -> FILLED  $95,528     6146 1.0 min -> died (09-21)
    #     POWL 1.9 min -> FILLED  $69,165     6146 0.9 min -> died (09-22)
    #     6920 2.5 min -> FILLED  JPY 8.7M
    #
    # The same symbol at the same runway filled one day and died the next, so time-to-close carries no
    # signal — almost certainly because the final minute is the CLOSING AUCTION, the deepest liquidity
    # of the session rather than the thinnest. A 5-minute floor would have refused ~EUR 310k of real
    # fills in three months to avoid four dead cards whose only cost was churn. That is a bad trade.
    #
    # The mechanism stays (tested, and _late_session takes min_runway) because a value MIGHT earn its
    # keep on a venue with no closing auction. Do not raise it above 0 without fill data that separates
    # the two populations — this comment exists because the obvious story was the wrong one.
    #
    # 2026-10-16 (Rain: "agreed, build all three"): raised to 10 for venues WITHOUT an after-hours
    # rescue only — buyer._runway_floor returns 0 wherever _outside_rth_ok (US only since later the
    # same day: Europe/Canada have no extended session either, per IBKR contract hours), so the
    # September evidence above (US closing-auction fills) is untouched. The new data is Asian: the
    # 2h grid slipped 14 min behind a slow hourly price update and Tencent/Pop Mart reached Hong Kong
    # with 3-4 minutes left, bid 1.4% under (low urgency) — unreachable, and with no after-market
    # there the day's slot was simply burnt. Over 30 days every Asian fill came from a scan with
    # ≥20 min to run; every miss from a late or mispriced one.
    # 2026-10-16 later (Rain: "set it to 15"): the venue table became minute-exact and the close now
    # means the END of the closing auction, so 10 min put an order INSIDE the auction on Hong Kong and
    # Sydney. 15 leaves roughly five minutes of continuous trading everywhere (Singapore tightest); more
    # would eat the window for nothing — the grid scans at :10 and the late-session pass every 5 min.
    late_session_min_runway_minutes: int = 15
    # Extra late-session scan pass — also OFF, and dependent on the floor above. The 2h scan grid is an
    # IntervalTrigger anchored to process start, so against a 120-min window it admits exactly ONE pass
    # at a phase the last restart chose; job_portfolio_late_session_fill samples the window's opening
    # instead. That only matters if the grid's phase is harmful, and the fill record says it is not —
    # fills land right across the window (32 in the 60-120 min band, 15 in 15-60, 3 in 5-15, 5 under 5).
    # Turning it on also buys one extra cancel/re-price sweep per venue per day, since every scan
    # re-prices every resting order. Enable only alongside a floor that has been shown to pay.
    # 2026-10-16: ON, with the 10-min floor above. The grid's phase DID prove harmful once the price
    # update started taking 16 min (history-farm outage mornings): the scan waited on the lock and
    # Hong Kong's only in-window pass landed 4 minutes before the close. The window-open pass makes
    # the phase irrelevant; the 2h grid (now a fixed UTC cron, see scheduler/jobs.py) stays as the
    # re-price backstop. 2026-10-19: the window itself is now 40 min (above) and the sub-grid 5 min,
    # so "the window's opening" IS the pre-close band — the pass fires 25-40 min before the bell.
    late_session_fill_pass: bool = True
    # After-hours fallback: if a green buy's budget did NOT fill by the close, keep the name buyable for
    # this many minutes AFTER the close (the US after-market). Only outside-RTH-capable venues (US/CA/
    # EU/UK) — orders already carry outsideRth, and Asia/AU/ZA reject out-of-hours. So a limit the market
    # ran past intraday gets another chance to fill in the after-market instead of the budget rolling to
    # tomorrow. Runs on the same 15-min reprice sub-grid, extended past the bell. 0 disables. See
    # buyer._aftermarket. This is the "fill before close, else fill in the 60 min after" behaviour.
    aftermarket_deploy_minutes: int = 60
    # ── CRASH LEVERAGE (2026-10-22, Rain: "if there's a real crash we borrow to buy — the only time
    # to use leverage with wisdom"). SHIPS OFF. Enable only with the A/B in front of you.
    #
    # The bug it fixes: the margin sleeve below was never reachable. Targets are a share of NLV, so a
    # falling market deflates holdings and targets TOGETHER and no gap opens. Measured on the live book
    # 2026-10-22: a -30% crash on a fully deployed book buys ~EUR 96k (1.2% of NLV) and leaves
    # EUR 1.17M of crash margin untouched. The gap binds, never the funding.
    #
    # The fix raises the TARGET while a deep drawdown is live:
    #     live_invest = investable x (base_pct + (1-base_pct)*unlocked) x (1 + crash_leverage)
    # DO NOT implement this by inflating nlv instead. nlv is the denominator of BOTH safety gates
    # (loan_pct = borrowed/nlv, margin_pct = maint/nlv) plus the sector cap, the cash buffer, the
    # order bounds and crash_margin itself. Inflating it by 15% would make a real 15% loan read as
    # 13%, fire the hard stops late, loosen the sector cap to 34.5% and compute the margin sleeve on
    # inflated equity — leverage on leverage, brakes off, at the worst possible moment.
    #
    # LADDER, not all-at-once, and keyed to the LIVE drawdown (never to tranches_fired, which is
    # monotonic and would leave the book permanently levered after its first crash). Evidence from
    # scripts/compounder_crash_leverage_ab.py over imposed multi-leg paths, fully invested, 5% carry:
    #   bear_2008 (-50%, full recovery) : ladder +83.3% | all30 +81.7% | off +80.3%
    #       all30 put ALL EUR 1.67M in at -30/-40 and had NOTHING below -40; the ladder deployed
    #       EUR 0.37M deeper, at lower drawdown and ~half the interest.
    #   bear_2000 (-49%, recovery to 0.75): off +18.7% BEATS all30 +16.5% and ladder +17.7%
    #       -> leverage LOSES outright when the market does not come back.
    #   recovery sweep: break-even is ~80-85% recovery; the ladder beats all30 at EVERY level.
    #   fast V: all30 +2.0pp over the ladder — its only win, in a shape where every arm profits.
    # Cost either way: +3-5pp of max drawdown on top of an already deep crash.
    #
    # Each step is (drawdown_fraction, extra_leverage). Checked deepest-first. The top step is bounded
    # in practice by the loan gate: borrowing to 15% of NLV survives another -50% (loan/NLV 15 -> 30,
    # exactly the crash hard stop), which is why 15% sits mid-way between loan_soft_floor_pct 10 and
    # loan_hard_limit_crash_pct 30. Raising it means raising those gates, i.e. spending the
    # survivability margin — do not do that without re-running the A/B.
    crash_leverage_enabled: bool = False
    # TWO steps, A/B'd 2026-10-22 across tariff_2025 / v_covid / bear_2022 / bear_2008 / bear_2000:
    #   the -40% step EARNS ITS KEEP: +1.3pp (bear_2008) and +1.2pp (bear_2000) over a -30%-only arm
    #   with the same first step, and zero cost elsewhere because -40% is never reached in the shallow
    #   shapes. So -30% alone leaves money on the table.
    #   the -50% step was DROPPED: it fired once in 30 years of SPY and for one day in bear_2008.
    #   a VELOCITY tier (15% at -18% when the fall took <=45 days) was REJECTED: it LOST 0.5pp in the
    #   2025 tariff shock it was designed for, won only in COVID which -30% already catches, and was
    #   identical to this ladder in both deep bears — not worth adding a peak DATE to ReserveState.
    # Residual, irreducible: when the recovery is incomplete (bear_2000, back to 0.75) leverage is
    # net-negative — off +19.7% beats this ladder +18.0%. The ladder's job is to lose 1.7pp there
    # instead of all-at-30%'s 4.1pp. That is the trade; no trigger design removes it.
    crash_leverage_ladder: list[tuple[float, float]] = [(0.40, 0.1125), (0.30, 0.075)]
    drawdown_tranches: list[float] = [0.10, 0.20, 0.30]  # 20% reserve fires at these SPY drawdowns
    # Cumulative share of the crash RESERVE released once N tranches have fired (index N-1). Rain,
    # 2026-11-20: a -10% drawdown may spend one third of the reserve, -20% the rest, and at -30% the
    # reserve is gone and the margin basket (crash_margin_pct, capitulation-gated) is what opens. The
    # unreleased remainder stays parked and is ring-fenced from the budget gate, so the first leg can
    # never spend the deeper legs' powder — on 11-20 the first leg sized itself at the WHOLE park
    # (EUR 1.96M: the undeployed base plus all three legs of reserve) because the crash branch deployed
    # the full remaining gap capped only by cash on hand. The base keeps its normal DCA pace in a crash;
    # only the released reserve goes in fast.
    reserve_release_schedule: list[float] = [1.0 / 3.0, 1.0, 1.0]
    # Rain, 2026-11-30 ("xeon can be sold only in European hours; when there is a crash in the US
    # after this, there is nothing unparked to use"): the NEXT tranche's money is kept in liquid
    # base-currency cash, never in the park ETF — the first third before any tranche, the rest after
    # the first has fired — so a leg that fires in the US afternoon or in Asia can be spent at once.
    # Ring-fenced from the budget (cmp.protected_liquid) until its tranche fires; the parker tops it
    # up at every Xetra session. Cost: the park ETF's yield minus the broker's interest on idle cash,
    # a fraction of a percent a year on the staged amount. False = everything parked (pre-11-30).
    reserve_stage_next_leg_liquid: bool = True
    # A new SPY high ends the cycle: tranches re-arm at 0 and the spent counter resets, so the next
    # -10% fires a fresh first leg of whatever reserve is left (cmp.reserve_update).
    reserve_rearm_on_new_high: bool = True
    # Rain, 2026-11-23: after a tranche has fired, cash raised from the park is not re-parked until the
    # drawdown has stayed under the first tranche line for this many consecutive calendar days. The
    # crash switch has no hysteresis (live gauge, per scan); without this the parker sold EUR 690k of
    # XEON at 08:10 and bought EUR 183k back at 10:10 when SPY pre-market crossed back over -10%.
    # Un-parking (runway top-ups) is never held. 0 = off.
    park_hold_days_after_crash: int = 10
    # ── Yellow patience (Rain, 2026-11-30) ─────────────────────────────────────────────────────────
    # Ten of the strongest names in the universe were never bought: the fair-price gate kept them
    # "yellow" (above trend) for five months, and a crash does not make them cheap — six of eight ROSE
    # through the -11.5% SPY drawdown. The gate was measured return-neutral, so all it decided was
    # which 9% of the plan is never owned. Rule: a yellow name may be bought up to HALF its target
    # from day 0 and the OTHER HALF once it has been yellow-and-in-the-universe for yellow_stage_days
    # trading days. The clock starts at yellow_clock_start_date (the day the EUR 10.96M deposit was
    # complete) for every name already in the universe then, and at first_seen_at for later entrants.
    # Yellows are filled after greens, in rank order, but yellow_budget_share of the daily budget is
    # RESERVED for them while any has a gap — without it the "after greens" rule never reached them.
    # Pricing is unchanged (low-urgency bids). A crash lifts the gate as before.
    yellow_patience_enabled: bool = True
    yellow_clock_start_date: str = "2026-07-07"
    yellow_stage_days: int = 60              # trading days; half the target before, the whole after
    yellow_budget_share: float = 0.25        # of the day's budget, reserved for yellows with a gap
    # Rain, 2026-12-07: the quarter alone never clears the min-order floor at normal budgets (19k → 4.7k
    # vs a 44k floor), so each day's unspent share is BANKED and the biggest-gap yellow is bought once the
    # bank holds a whole brick. Greens never draw on it; a crash neither accrues nor spends it.
    yellow_bank_enabled: bool = True
    # Rain, 2026-11-30: "stop the after-90-days reserve spending". The calendar backstop below used to
    # bleed the crash reserve into the base from day 90 after compounder_start_date (2026-06-20) whether
    # or not a crash had come, and kept bleeding after one had. OFF: the reserve is spent by tranches only.
    backstop_enabled: bool = False
    backstop_start_days: int = 90      # if no crash within ~3mo, start bleeding the reserve in
    backstop_bleed_days: int = 180     # ...fully deployed over the following ~6mo (never idle long)
    # Entry-mode intensity thresholds
    direct_threshold: float = 0.0      # attractiveness >= this -> direct buy, else put-sell
    urgent_underweight: float = 0.5    # if >=50% below target, buy directly regardless of price
    put_target_discount_pct: float = 5.0  # CSP strike ~ this far below price when waiting
    # Per-trade sizing — bounds SCALE with this account's NLV (see single_buy_bounds()). The portfolio
    # account grows ~$50k → $11M+; each order is sized as a % of CURRENT NLV: min 0.1% (clamped to
    # [$3,000 HARD floor, $5k cap]) and max 2%. The $3,000 floor is a hard minimum — NO order is ever
    # placed below it (a green name whose conviction-weighted target gap is < $3,000 is skipped until
    # its target grows with NLV), so the deployment concentrates into meaningful sizes and broadens as
    # the account compounds. The minimum stops growing above ~$5M (small-target tail still deploys).
    max_single_buy: float = 100000.0      # legacy/classic-path reference (compounder uses the pcts below)
    min_single_buy: float = 5000.0        # _execute_compounder_buy fallback floor only (bounds are uncapped)
    min_single_buy_pct: float = 0.004     # min order scales at 0.4% of NLV → equals the $2k floor at $500k
    max_single_buy_pct: float = 0.02      # max order = 2%   of NLV
    min_single_buy_floor: float = 2000.0  # HARD per-order floor — flat below ~$500k, then 0.4% scales above
    # Conviction-scaled DAY limit-ladder entries. Replaces the flat 0.2% under-bid in _execute_buy.
    # Core rung bids near market for HIGH-urgency names (underweight/leader/crash) so the position
    # actually fills; LOW-urgency names bid deeper to lower cost (OK to miss). Leaders also get extra
    # additive dip-adder rungs below the core, funded from the crash reserve. DAY tif → rungs expire
    # at the close and are re-evaluated next day (no GTC/cancellation; portfolio conn can't cancel).
    # In suggestion_mode the ladder collapses to a single core-rung suggestion card.
    ladder_enabled: bool = True
    entry_base_discount_pct: float = 0.2    # legacy: bid below last when the ladder is DISABLED
    # Core-rung pricing slides with urgency from a capped marketable PREMIUM (fills now) at full
    # urgency to a deep DISCOUNT (fine to miss) at zero urgency — but NEVER bids above fair value.
    entry_marketable_premium_pct: float = 0.5   # max % ABOVE last for an urgent fill (a marketable
                                                # limit, capped — fills at the ask, won't chase higher)
    entry_max_discount_pct: float = 1.5     # core-rung bid for LOW-urgency names (deep, fine to miss)
    # 2026-10-21 (Rain: "I want it to definitely fill with high urgency companies"): the cap above sits
    # on a price that is 10-21 minutes old on every venue this login has no real-time feed for (all but
    # the US), and a 20-minute move beats +0.5% about one time in ten on the Tokyo names (p90 +0.5-0.6%,
    # p99 +1.4-1.9%; HK/SGX p99 ≈ +0.8%). A leader order placed below the real market rests and misses.
    # This wider cap applies ONLY at urgency 1.0 (the queue leader and crash buys) and ONLY on delayed-
    # quote venues; it is still a cap on a marketable limit, so the fill is the ask, not the cap, and
    # the extra is paid only when the tape has run in the stale window. The fair-value cap still wins.
    entry_leader_premium_delayed_pct: float = 1.5
    ladder_rungs: int = 2                   # extra dip-adder rungs below the core (0 = single order)
    ladder_step_pct: float = 1.0            # spacing between dip rungs, % of price
    ladder_rung_frac: float = 0.25          # each dip rung sized at frac x core brick
    ladder_leader_only_dips: bool = True    # only leaders get dip rungs; others get core only
    # ── Leverage posture (margin account) ────────────────────────────────────────────────
    # Cash-FIRST: normal regimes deploy genuine SETTLED cash only (TotalCashValue, not the broker's
    # AvailableFunds, which already includes margin buying power and silently levered us in calm
    # markets). Margin is used ONLY when a crash drawdown-tranche has fired, and even then it is
    # bounded by crash_margin_pct and hard-stopped by the maint-margin gate below.
    crash_margin_pct: float = 0.15          # in a fired tranche, borrow up to 15% of NLV on top of cash
    # Margin is a LAST-RESORT supplement, not the primary reserve: borrowing to catch a falling knife
    # re-introduces forced-liquidation risk (the one terminal outcome a long-horizon holder must avoid),
    # which a parked CASH reserve never carries. So the facility is gated to the DEEPEST drawdown tranche
    # (true capitulation) only — not every -10% dip. The parked bill-ETF reserve is the primary dry powder.
    margin_capitulation_only: bool = True   # crash-margin only in the deepest tranche (capitulation), not any dip
    cash_park_min: float = 5000.0           # only park idle cash into the bill ETF above this (avoid churn)
    park_reserve_days: int = 10             # keep this many days of deploy budget UN-parked as cash, so
                                            # routine buys fund from cash (no ETF sale) and the ETF is only
                                            # sold once it's aged past its entry spread (no realised loss)
    # TWO independent brakes, and the deployment de-rate is the MIN of both (see buyer._leverage_gate):
    #
    #  (a) LOAN gate — the actual leverage. Measured as borrowed/NLV, i.e. max(0, -TotalCashValue)/NLV.
    #      This is the one that expresses the posture above: normal regimes borrow nothing, a fired
    #      capitulation tranche may borrow up to crash_margin_pct (15%). The limits sit above that so a
    #      falling NLV (which inflates the ratio on an unchanged loan) de-rates before it hard-stops.
    #
    #  (b) MAINTENANCE-CUSHION gate — solvency, NOT leverage. maint/NLV rises toward 100% as the equity
    #      cushion is consumed; a margin call fires when it reaches it. This was previously the ONLY gate,
    #      at 40%/25% — but maint/NLV rises simply by being INVESTED (a 100% cash-funded equity book
    #      carries ~25-30% maintenance, and this account already read 23.0% at 17.6% deployed). So the old
    #      thresholds would have braked, then blocked, the tail of a completely unlevered deployment.
    #      Re-based on the cushion that actually matters: block with ~20% of NLV still in reserve, de-rate
    #      from ~35%. At full capitulation leverage this book prices out near ~35% maint/NLV, so these are
    #      a genuine emergency backstop rather than a routine brake.
    loan_hard_limit_pct: float = 20.0       # block ALL new compounder buys above this borrowed/NLV
    loan_hard_limit_crash_pct: float = 30.0 # relaxed cap while the deepest (capitulation) tranche is live
    loan_soft_floor_pct: float = 10.0       # above this borrowed/NLV, linearly de-rate deployment
    maint_hard_limit_pct: float = 80.0      # block ALL new compounder buys above this maint-margin/NLV
    maint_hard_limit_crash_pct: float = 88.0   # relaxed cap while the deepest tranche is live
    maint_soft_floor_pct: float = 65.0      # above this maint-margin level, linearly de-rate deployment
    # ── Concentration caps on NEW target sizing (winners still run untrimmed — these gate buys only) ──
    per_name_abs_ceiling: float = 750000.0  # hard $ ceiling per name on top of the 6%/10% pct caps
    sector_cap_pct: float = 0.30            # max 30% of NLV targeted into any single sector
    # ── Burn-in deployment cap (software-trust gate, NOT market timing) ───────────────────────────
    # Hard ceiling on TOTAL committed capital (filled holdings + working orders + pending suggestions).
    # While bound, the scan deploys nothing new (parking/treasury still runs). Purpose: before trusting
    # the live FX / cash-unpark / order-placement paths with a large incoming lump, cap real exposure and
    # let the funding paths prove out on real fills first. Crash dump is NOT exempt (don't lever into a
    # half-validated path). Two ways to engage — the manual flat cap always wins when set:
    #   • burn_in_max_deployed > 0  — explicit flat ceiling you arm/lift by hand (0 = off).
    #   • burn_in_auto_arm          — SELF-arming: when cumulative deposits jump by >= burn_in_trigger_
    #     deposit (a large lump starting to land, e.g. $1M/day toward $11M), hold deployment to
    #     burn_in_floor and ramp the ceiling linearly to full over burn_in_ramp_days, then auto-disarm.
    #     The small pre-deposit account (no big deposit) is NEVER throttled. IMPORTANT: deploy/restart
    #     this BEFORE the transfers begin so the arrival registers as a jump — a lump already sitting in
    #     the account on the first scan is taken as the baseline and won't arm.
    burn_in_max_deployed: float = 0.0          # manual flat ceiling (0 = off); overrides auto-arm when > 0
    burn_in_auto_arm: bool = True              # self-arm the burn-in when a large deposit lands
    burn_in_trigger_deposit: float = 500000.0  # cumulative new-deposit jump (USD) that arms the burn-in
    burn_in_floor: float = 250000.0            # day-0 deployment ceiling while armed
    burn_in_ramp_days: int = 21                # ramp the ceiling floor→full over this many days, then disarm


class PermanentMember(BaseModel):
    """One hand-pinned universe member — see PortfolioConfig.permanent_members."""
    symbol: str                     # internal symbol, IBKR spelling (share class with a space: "BRK B")
    name: str = ""
    exchange: str = "SMART"
    currency: str = "USD"
    reason: str = ""                # shown on the watchlist row after "Permanent member — "


class PortfolioConfig(BaseModel):
    enabled: bool = True

    # Stock-formation strategy: "compounder" (10x accumulation) or "classic" (legacy dip-buyer)
    strategy: str = "compounder"
    compounder: CompounderConfig = CompounderConfig()
    # Chronos nightly forecast (17:30 ET, every watchlist name) is ALWAYS computed and stored.
    # This flag decides whether anything ACTS on it: the buyer skips a name whose 10-day
    # forecast is "down" with a tight band (confidence < 0.05), and the monthly review
    # suppresses sell/reduce cards for names forecast "up". OFF = observe only. The guard
    # had never been live (the job crashed nightly 2026-04-05 → 2026-10-07), so it ships
    # OFF rather than silently switching on an untested buy gate.
    chronos_guard_enabled: bool = False

    # Safety mode: suggest trades instead of placing orders
    # When true, all trades go to Approve/Reject queue on dashboard
    # When false, trades execute automatically (only for dedicated account)
    suggestion_mode: bool = True
    readonly: bool = True  # connect to IBKR in read-only mode

    # IBKR connection — separate account from options trader
    ibkr_host: str = "127.0.0.1"
    ibkr_port: int = 7496
    ibkr_client_id: int = 99
    ibkr_account: str = ""
    base_currency: str = "EUR"  # account base ccy — foreign buys auto-convert into the stock's ccy via FX

    # Foreign-currency FX funding (auto-convert base→stock ccy BEFORE a foreign buy so no margin loan
    # accrues). IBKR defines only ONE direction per cash pair (e.g. EUR.HKD, never HKD.EUR), so the
    # funding code qualifies the canonical pair and derives BUY/SELL + qty from it. Below
    # fx_idealpro_min_base (the leg's value in base ccy) the conversion is under IDEALPRO's per-order
    # minimum, so we let IBKR auto-FX the buy at settlement (negligible, self-curing) rather than fire
    # a doomed order; at/above it we place a real IDEALPRO conversion and verify the fill (fail-closed).
    fx_idealpro_min_base: float = 22000.0   # ≈ USD 25k IDEALPRO minimum, expressed in base ccy
    fx_fill_wait_secs: float = 12.0         # poll this long for the FX conversion to fill before failing
    fx_funding_max_attempts: int = 6        # expire+alert an approved buy after this many failed FX tries

    # Standing foreign-DEBIT auto-close (2026-07-06): the pre-buy funder above prevents most loans, but
    # sub-IDEALPRO-min / unpriceable / no-permission legs still fall into a foreign margin loan nothing
    # sweeps. This daily pass converts base→ccy to bring any non-base debit back to a small buffer
    # (one-directional, never ccy→base) so we don't pay FX-loan interest on a CAD/GBP/etc. balance.
    # Mirrors src.strategy.fx_treasury (options account). Double-gated: no-op unless enabled; places NO
    # orders while dry_run (burn-in — logs+alerts exactly what it WOULD convert). Acts on largest debit/pass.
    fx_treasury_enabled: bool = True             # compute + act (still respects dry_run)
    fx_treasury_dry_run: bool = False            # ARMED (parity with the options acct); True = log/alert only, no orders
    fx_debit_close_threshold_pct: float = 0.005  # act only when a ccy debit exceeds this % of NLV (skip dust)
    fx_settlement_buffer_pct: float = 0.005      # after a close, leave the ccy at a small positive cushion

    # Tier allocation (must sum to 1.0)
    tier_allocation: TierAllocation = TierAllocation()

    # Target stock counts per tier
    tier_count_dividend: int = 15
    tier_count_breakthrough: int = 25
    tier_count_growth: int = 60
    # Options pool (Rain 2026-12-02). The options side used to receive only names from inside the
    # compounder's 100, cut to 50/60/75 by NLV; its own quality filter then left 12 tradeable names.
    # Now every scored name that passed the growth gate (plus the dividend candidates and the selected
    # breakthrough names) is handed over, ranked by options_score, cut here. The options-side filter
    # (vol/drawdown/gap/breach/price/weekly expiries) does the quality cut, so a longer list only
    # adds names that pass the same rules. 0 = no cut.
    options_pool_count: int = 0
    # Durability picks inside the growth tier (CompounderConfig.durability_rank_floor_quantile has
    # the thesis). The screen's AI pass scores every growth candidate 0-100 on durability; the top
    # `tier_count_durability_picks` are guaranteed a growth slot, displacing the lowest-scored
    # ordinary members when needed. A pick must still clear quality >= 50 (growth_gate.QUALITY_FLOOR)
    # but only `durability_growth_floor_pct` of durable growth instead of the tier's 8%, and must be
    # a large, established business (`durability_min_market_cap_usd`). Pass-through labour
    # (staffing, collision repair, childcare) and AI-capex contractors are excluded in the prompt:
    # scarce labour pays shareholders only when the company sets the price (Boyd Group, -51% in
    # three years, is the counterexample), and the book already carries the AI-capex correlation.
    tier_count_durability_picks: int = 5
    durability_growth_floor_pct: float = 3.0
    durability_min_market_cap_usd: float = 5e9
    # Permanent members (Rain, 2026-11-22): names put in the book BY HAND that every monthly screen
    # keeps in the growth tier regardless of score or gate, never deletes and never flags for
    # removal; the review's growth drop-off rules do not judge them. Carried on the durability-pick
    # rail (durability_pick=True on the row): sized at the growth tier's median rank like a
    # durability pick (~1% of the book), ordinary growth row for everything else (green/yellow
    # gate, ladder, timing). The buyer inserts the watchlist row at its next scan if it is missing,
    # so a new entry is in the book after one restart. src/portfolio/permanent.py has the rules.
    # First member: Berkshire Hathaway class B as the resilience pick after the November 2026 AI
    # unwind — cash-rich, diversified, the ballast a 57%-AI book lacks. Override in settings.yaml.
    permanent_members: list[PermanentMember] = [
        PermanentMember(symbol="BRK B", name="Berkshire Hathaway B", exchange="SMART", currency="USD",
                        reason="resilience pick: cash-rich diversified holding company, ballast against the AI-heavy book"),
    ]

    # Put-entry mechanism
    put_entry: PutEntryConfig = PutEntryConfig()

    # Buy criteria
    max_single_buy_eur: float = 100000.0
    min_single_buy_eur: float = 5000.0
    # $5M+ adaptive scaling safeguards — apply to ALL capital deployment (buys + puts + calls)
    # Per-position cap: min(NLV × 5%, $200K) — prevents single stock from dominating
    position_cap_pct: float = 0.05           # 5% of NLV per position
    position_cap_max_usd: float = 200000.0   # hard ceiling regardless of NLV
    # Total exposure cap: min(NLV × 25%, $3M) — portfolio-level ceiling
    total_exposure_pct: float = 0.25         # 25% of NLV total deployed
    total_exposure_max_usd: float = 3000000.0 # hard ceiling
    # Daily deployment limit: min(NLV × 10%, $1M) — no single-day blowout
    daily_deployment_pct: float = 0.10       # 10% of NLV per day
    daily_deployment_max_usd: float = 1000000.0 # hard ceiling
    min_discount_pct: float = 5.0
    sma_period: int = 200
    rsi_period: int = 14
    rsi_oversold: float = 30.0
    max_portfolio_pct: float = 0.10
    cash_reserve_pct: float = 0.05

    # Margin / cash override policy
    margin_max_pct: float = 0.15              # max 15% of NLV in margin
    margin_enabled: bool = True               # allow margin in extreme conditions
    reserve_override_min_vix: float = 35.0    # VIX to unlock cash reserve
    reserve_override_min_score: float = 60.0  # min signal score to unlock reserve

    # Tier-specific buy criteria overrides
    breakthrough_min_discount_pct: float = 3.0
    breakthrough_rsi_oversold: float = 35.0
    dividend_min_discount_pct: float = 7.0
    dividend_rsi_oversold: float = 25.0

    # Market overvaluation detection
    market_overbought_pct: float = 15.0

    # Annual rescreen — December 1st
    rescreen_month: int = 12
    rescreen_day: int = 1
    rescreen_regions: str = ""
    rescreen_top_n: int = 50
    rescreen_min_market_cap: float = 1e9  # $1B minimum market cap

    # Dividend reinvestment
    reinvest_dividends: bool = True
    min_dividend_reinvest: float = 50.0

    # Cash yield — park idle EUR in an overnight money-market ETF for ~€STR yield, sellable T+1.
    # MUST be EU-UCITS (KID-eligible): the account is EUR-base and EU-domiciled, so US ETFs like SGOV
    # are rejected by IBKR (Error 201, PRIIPs — "no KID in an approved language"). XEON = Xtrackers II
    # EUR Overnight Rate Swap UCITS ETF 1C (Xetra/IBIS, EUR, accumulating, ~flat NAV). Swap CSH2 or
    # iShares ERNE here if preferred — same plumbing, just change the symbol/exchange/currency.
    cash_yield_enabled: bool = True
    cash_yield_symbol: str = "XEON"
    cash_yield_exchange: str = "IBIS"
    cash_yield_currency: str = "EUR"
    cash_yield_annual_pct: float = 2.0      # displayed annual yield of the park ETF (~€STR / ECB
                                            # deposit rate); shown on the Portfolio parked-cash card.
                                            # Set to the current overnight rate XEON tracks.

    # IPO watchlist — tickers to monitor for public listing
    ipo_watchlist: list[str] = []
    ipo_settling_days: int = 60

    # Flex Query (for deposit sync and interest data)
    flex_token: str = ""
    flex_query_id: str = ""
    # Optional SECOND Flex query for /reports — long-period (e.g. "Year to Date")
    # with Open Positions included, so account statements can cover a whole tax
    # year. Falls back to flex_query_id when unset.
    report_flex_query_id: str = ""

    # Schedule
    check_interval_hours: int = 2   # buy-scan cadence; re-prices resting orders to the current market
    scan_hour: int = 10
    scan_minute: int = 30

    # Scan liveness: alert if no portfolio buy-scan has COMPLETED within this many hours. The scan job
    # already catches its own exceptions (logs portfolio_scan_job_error) so a crash won't take down the
    # scheduler — but nothing noticed if it silently stopped deploying. The health check (every 5 min)
    # compares now() against the last successful scan and pages once it goes stale. Set comfortably above
    # check_interval_hours so a normal idle gap (off-hours) doesn't false-alarm.
    scan_staleness_alert_hours: float = 6.0
