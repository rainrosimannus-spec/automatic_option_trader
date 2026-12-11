"""
Compounder Accumulation — long-horizon (10–20yr) terminal-wealth portfolio engine.

This replaces the dip-buyer brain. Philosophy (Bessembinder: a few extreme winners
create ~all long-run wealth):

  1. Rank the whole universe by 10x potential = fundamental quality/growth (from the
     periodically-refreshed watchlist scores) blended with 12-1 month momentum.
  2. Build conviction-weighted, per-name-capped target weights to the 25/15/60 tier
     proportions (breakthrough/dividend/growth of capital).
  3. Accumulate the full capital base-then-reserve: a base tranche deployed steadily
     (DCA) for time-in-market, plus a crash reserve held in cash that fires in tranches
     on market drawdowns (dry powder for an AI-bubble burst).
  4. For each underweight name, choose direct-buy (urgent / relatively cheap / crash
     active) vs put-sell (patient, when the name is extended) by price intensity.
  5. Hold — never trim winners; let concentration build as the tail runs.

Everything in this module is PURE (no IBKR/DB) and unit-tested. The orchestration that
touches IBKR/DB lives in PortfolioBuyer.run_compounder_scan().
"""
from __future__ import annotations

from src.portfolio.venues import is_untradable_currency

import math
import bisect
import re
from dataclasses import dataclass


# ── Inputs / outputs ─────────────────────────────────────────
@dataclass
class NameInput:
    """One universe member: refreshed fundamental scores + live technicals."""
    symbol: str
    tier: str
    # fundamental scores (refreshed by the screener; 0–100)
    growth: float
    forward_growth: float
    quality: float
    valuation: float
    dividend_total_return: float
    risk_penalty: float
    # live technicals (from IBKR via the analyzer)
    price: float | None
    sma200: float | None
    high_52w: float | None
    momentum_12_1: float | None
    # One of the growth tier's five protected "durability" slots (scarce-human-labour business the
    # monthly screen guarantees a place; see PortfolioConfig.tier_count_durability_picks). Only
    # effect here: rank_universe lifts its rank score to the tier's median — nothing else changes.
    durability_pick: bool = False


@dataclass
class RankedName:
    symbol: str
    tier: str
    s10x: float          # fundamental 10x score (0–100)
    momentum_pct: float  # momentum percentile within universe (0–1)
    rank_score: float    # blended rank (0–100)
    price: float
    sma200: float | None
    high_52w: float | None
    durability_pick: bool = False
    raw_rank_score: float | None = None   # the rank before the durability floor, when it was lifted


@dataclass
class ReserveState:
    peak: float           # trailing market (SPY) peak
    tranches_fired: int   # how many drawdown tranches have been unlocked (monotonic)


# ── 1. Ranking ───────────────────────────────────────────────
def fundamental_10x(n: NameInput) -> float:
    """Static 10x-potential score from the refreshed fundamental sub-scores."""
    if n.tier == "dividend":
        s = 0.45 * n.dividend_total_return + 0.30 * n.quality + 0.25 * n.growth
    else:  # growth / breakthrough
        s = 0.35 * n.growth + 0.30 * n.forward_growth + 0.25 * n.quality + 0.10 * n.valuation
    return max(0.0, s - (n.risk_penalty or 0.0))


def durability_rank_floor(growth_ranks: list[float], quantile: float) -> float | None:
    """The rank score a durability pick is lifted to: the `quantile` (0.50 = median) of the growth
    tier's OWN rank scores, picks included. None when the tier has no ranked names. Pure, so the
    buyer and the dashboard twin cannot disagree on it."""
    if not growth_ranks:
        return None
    q = min(1.0, max(0.0, float(quantile)))
    xs = sorted(growth_ranks)
    pos = q * (len(xs) - 1)
    lo, hi = int(pos), min(int(pos) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def rank_universe(names: list[NameInput], w_fund: float = 0.70,
                  w_mom: float = 0.30, durability_floor_q: float | None = 0.50) -> list[RankedName]:
    """Blend fundamental 10x score with momentum percentile. Names without a live
    price are dropped (can't be sized); names without momentum get a neutral 0.5.

    Durability picks (NameInput.durability_pick, growth tier only): after every rank is computed
    the way it always was, a pick's rank score is lifted to at least the growth tier's
    `durability_floor_q` quantile (default the median). Rain, 2026-10-24: the picks are
    scarce-human-labour businesses the screen guarantees a slot; sized by the raw growth-heavy
    formula a 5%-grower would land at ~0.3-0.5% of the book, which defeats the purpose. The floor
    sits at the median, never above it, so a pick can never become a leader by this route. Every
    non-pick keeps exactly the rank it had — this is the only place the picks are treated
    differently from any other growth row. `durability_floor_q=None` disables the lift."""
    have = [n for n in names if n.price and n.price > 0]
    moms = sorted(n.momentum_12_1 for n in have if n.momentum_12_1 is not None)

    def mom_pct(v: float | None) -> float:
        if v is None or not moms:
            return 0.5
        return bisect.bisect_right(moms, v) / len(moms)

    out: list[RankedName] = []
    for n in have:
        s10x = fundamental_10x(n)
        mp = mom_pct(n.momentum_12_1)
        rank = w_fund * s10x + w_mom * (mp * 100.0)
        out.append(RankedName(n.symbol, n.tier, round(s10x, 1), round(mp, 3),
                              round(rank, 2), n.price, n.sma200, n.high_52w,
                              durability_pick=bool(getattr(n, "durability_pick", False))))
    if durability_floor_q is not None and any(r.durability_pick and r.tier == "growth" for r in out):
        floor = durability_rank_floor([r.rank_score for r in out if r.tier == "growth"], durability_floor_q)
        if floor is not None:
            for r in out:
                if r.durability_pick and r.tier == "growth" and r.rank_score < floor:
                    r.raw_rank_score = r.rank_score
                    r.rank_score = round(floor, 2)
    out.sort(key=lambda r: -r.rank_score)
    return out


# ── 2. Target weights (conviction-weighted, capped, redistributed) ──
def leader_symbols(ranked: list[RankedName], top_frac: float) -> set[str]:
    """The top `top_frac` of the ranked universe = our highest-conviction 'leaders'.
    These get a higher per-name cap and are always bought directly (never put-sold), so the
    engine never under-accumulates or caps the upside of the likely 10x names."""
    if top_frac <= 0 or not ranked:
        return set()
    n = max(1, int(round(len(ranked) * top_frac)))
    return {r.symbol for r in ranked[:n]}


def _cap_redistribute(weights: dict[str, float], budget: float,
                      caps: dict[str, float]) -> dict[str, float]:
    """Water-filling: allocate `budget` ∝ weights; any name exceeding its own cap (caps[s])
    is capped and its overflow redistributed to the rest. Leftover (if all capped) stays
    unallocated. `caps` is per-symbol so leaders can carry a higher cap than the rest."""
    syms = [s for s, w in weights.items() if w > 0]
    if not syms or budget <= 0:
        return {}
    alloc = {s: 0.0 for s in syms}
    capped: set[str] = set()
    for _ in range(len(syms) + 2):
        active = [s for s in syms if s not in capped]
        if not active:
            break
        budget_left = budget - sum(caps[s] for s in capped)
        if budget_left <= 0:
            break
        wsum = sum(weights[s] for s in active)
        if wsum <= 0:
            break
        prop = {s: budget_left * weights[s] / wsum for s in active}
        over = [s for s in active if prop[s] > caps[s]]
        if not over:
            for s in active:
                alloc[s] = prop[s]
            break
        capped.update(over)
    for s in capped:
        alloc[s] = caps[s]
    return alloc


def target_weights(ranked: list[RankedName], tier_budgets: dict[str, float],
                   investable: float, per_name_cap_pct: float = 0.06,
                   max_names: dict[str, int] | None = None,
                   leader_syms: set[str] | None = None,
                   leader_cap_pct: float | None = None,
                   conviction_power: float = 1.0,
                   abs_ceiling: float | None = None) -> dict[str, float]:
    """Target dollars per name. Within each tier, target ∝ rank_score ** conviction_power,
    normalized to the tier's capital budget, capped per name. `conviction_power` > 1 concentrates
    the budget into the top-ranked names (up to the caps); 1.0 = the original near-flat weighting.
    Leaders (in `leader_syms`) carry the higher `leader_cap_pct`; everyone else is capped at
    `per_name_cap_pct`. `abs_ceiling` (if set) is a HARD $ ceiling applied to every name on top of
    the percentage caps — it binds only at large NLV (e.g. 10% of an $11M book > $750k) and stops any
    one name from dominating regardless of how high the pct cap scales."""
    ceil = abs_ceiling if (abs_ceiling and abs_ceiling > 0) else float("inf")
    base_cap = min(per_name_cap_pct * investable, ceil)
    lead_cap = min((leader_cap_pct if leader_cap_pct is not None else per_name_cap_pct) * investable, ceil)
    leaders = leader_syms or set()
    by_tier: dict[str, list[RankedName]] = {}
    for r in ranked:
        by_tier.setdefault(r.tier, []).append(r)

    targets: dict[str, float] = {}
    for tier, budget_frac in tier_budgets.items():
        members = by_tier.get(tier, [])
        if max_names and tier in max_names:
            members = members[:max_names[tier]]
        if not members:
            continue
        weights = {r.symbol: max(0.0, r.rank_score) ** conviction_power for r in members}
        caps = {r.symbol: (lead_cap if r.symbol in leaders else base_cap) for r in members}
        alloc = _cap_redistribute(weights, budget_frac * investable, caps)
        targets.update(alloc)
    return targets


def apply_sector_caps(targets: dict[str, float], sectors: dict[str, str],
                      cap_dollars: float) -> dict[str, float]:
    """Cap the dollars TARGETED into any single sector at `cap_dollars` (e.g. 30% of NLV).

    The per-tier weighting and per-name caps are blind to sector, so a momentum-led growth book can
    pile the top names into one sector (AI/semis). This scales an over-cap sector's names down
    proportionally; freed budget is left UNDEPLOYED (conservative — we don't force capital into
    lower-conviction names just to fill a quota). Names with an unknown ("") sector are not capped
    (we can't attribute them). Caps NEW accumulation only — held winners are never trimmed."""
    if cap_dollars <= 0:
        return dict(targets)
    by_sec: dict[str, list[str]] = {}
    for sym in targets:
        sec = sectors.get(sym) or ""
        by_sec.setdefault(sec, []).append(sym)
    out = dict(targets)
    for sec, syms in by_sec.items():
        if not sec:
            continue
        tot = sum(targets[s] for s in syms)
        if tot > cap_dollars and tot > 0:
            scale = cap_dollars / tot
            for s in syms:
                out[s] = targets[s] * scale
    return out


# ── 3. Crash reserve (drawdown tranches) ─────────────────────
def crash_leverage(dd: float, ladder, enabled: bool = False) -> float:
    """Extra leverage to put on the TARGET at a live drawdown of `dd`. 0.0 unless enabled.

    Keyed to the LIVE drawdown on purpose. `tranches_fired` is monotonic and never resets, so keying
    leverage to it would leave the book permanently levered after its first 30% drawdown; `dd` falls
    back below the step as the market recovers and the leverage disarms itself. Deepest step wins, so
    the ladder can be given in any order. A malformed step is skipped rather than raising — this sits
    in the scan's hot path and a bad config must not stop the book from buying.
    """
    if not enabled or not ladder:
        return 0.0
    best = 0.0
    for step in ladder:
        try:
            thresh, lev = float(step[0]), float(step[1])
        except (TypeError, ValueError, IndexError):
            continue
        if dd >= thresh and lev > best:
            best = lev
    return max(0.0, best)


def reserve_update(state: ReserveState, market_price: float,
                   thresholds: tuple[float, ...] = (0.10, 0.20, 0.30),
                   rearm_on_new_high: bool = True) -> tuple[ReserveState, float]:
    """Update trailing peak and fire tranches as drawdown crosses thresholds. Monotonic inside a
    cycle: tranches never un-fire while the drawdown lasts (we don't re-lock dry powder mid-crash).

    Rain, 2026-11-30 ("make it work in each case"): a cycle ENDS when the market makes a new high —
    the tranches re-arm at 0 so the next -10% fires a fresh first leg of whatever reserve is left.
    Without this the first -10% after a full recovery would find tranche 1 already "fired", its
    spent counter still charged, and release nothing. `rearm_on_new_high=False` keeps the old
    once-only behaviour."""
    prev_peak = state.peak or 0.0
    peak = max(prev_peak, market_price) if prev_peak else market_price
    dd = (peak - market_price) / peak if peak > 0 else 0.0
    should_fire = sum(1 for t in thresholds if dd >= t)
    if rearm_on_new_high and prev_peak and market_price >= prev_peak and state.tranches_fired > 0:
        return ReserveState(peak, should_fire), dd          # new high → new cycle (should_fire is 0)
    fired = max(state.tranches_fired, should_fire)
    return ReserveState(peak, fired), dd


def gauge_drawdown_fallback(stored_pct) -> float:
    """Drawdown FRACTION to use when the market gauge (SPY) can't be priced this scan: the last
    persisted compounder_drawdown_pct (a PERCENT string), else 0.0. Never raises."""
    try:
        v = float(stored_pct or 0.0) / 100.0
        return v if v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def gauge_is_stale(gauge_at_iso, now=None, max_age_hours: float = 3.0) -> bool:
    """True when the last successful SPY gauge read is older than max_age_hours (or unknown).
    Scans run every ~2h, so 3h = at least one missed read."""
    from datetime import datetime as _dt, timedelta as _td
    if not gauge_at_iso:
        return True
    try:
        at = _dt.fromisoformat(str(gauge_at_iso))
    except ValueError:
        return True
    now = now or _dt.utcnow()
    return (now - at) > _td(hours=max_age_hours)


def reserve_unlocked_fraction(fired: int, n_tranches: int = 3) -> float:
    return min(1.0, fired / n_tranches) if n_tranches > 0 else 0.0


def reserve_released_fraction(fired: int, schedule=None, n_tranches: int = 3) -> float:
    """Cumulative fraction of the crash reserve released after `fired` drawdown tranches.

    `schedule[i]` is the fraction released once tranche i+1 has fired (cumulative, so it should be
    non-decreasing). Rain, 2026-11-20: -10% → one third, -20% → the rest, -30% → the reserve is spent
    and the margin basket opens. Without a schedule this is the old linear fired/n."""
    if fired <= 0:
        return 0.0
    if schedule:
        idx = min(int(fired), len(schedule)) - 1
        try:
            return max(0.0, min(1.0, float(schedule[idx])))
        except (TypeError, ValueError):
            pass
    return reserve_unlocked_fraction(fired, n_tranches)


def reserve_total(investable: float, base_pct: float) -> float:
    """The crash reserve in base currency: the (1 - base_pct) share of investable capital."""
    return max(0.0, investable) * max(0.0, 1.0 - base_pct)


def reserve_room(investable: float, base_pct: float, released_frac: float, spent: float) -> float:
    """Released-but-unspent reserve: what a live tranche may deploy ON TOP of the base pace.

    `spent` is the cumulative reserve spend (today's spend is deployed_today above the base pace, see
    reserve_spend_today; earlier days roll into a persisted counter). Monotonic like the tranches: a
    new tranche enlarges the room, nothing ever re-locks what was spent."""
    return max(0.0, reserve_total(investable, base_pct) * max(0.0, min(1.0, released_frac))
               - max(0.0, spent))


def park_hold_after_crash(tranches_fired: int, dd: float, first_tranche: float,
                          below_since: str | None, today: str, hold_days: int) -> tuple[bool, str | None]:
    """Rain, 2026-11-23: once a crash tranche has fired, cash raised from the park is NOT re-parked until
    the drawdown has stayed under the first tranche line for `hold_days` consecutive calendar days.

    The switch (crash_active) is evaluated per scan against the live gauge with no hysteresis: on
    2026-11-23 the 08:10 scan saw -10.7%, sold EUR 690k of XEON for the released reserve, and the 10:10
    scan saw -9.4% (SPY pre-market) and bought EUR 183k straight back. Returns (hold, new_below_since):
      * no tranche ever fired -> (False, None): ordinary parking, nothing to hold;
      * dd at/over the line  -> (True, None): crash mode, the park leg is suspended anyway; the
        below-the-line clock is reset;
      * dd under the line    -> clock starts at `today` if not running; hold while fewer than
        `hold_days` days have elapsed since it started.
    `below_since`/`today` are ISO dates (YYYY-MM-DD). Pure; the buyer persists `new_below_since`."""
    if int(tranches_fired or 0) <= 0:
        return False, None
    if dd >= first_tranche:
        return True, None
    since = below_since or today
    try:
        y0, m0, d0 = (int(x) for x in since[:10].split("-"))
        y1, m1, d1 = (int(x) for x in today[:10].split("-"))
        from datetime import date as _date
        elapsed = (_date(y1, m1, d1) - _date(y0, m0, d0)).days
    except Exception:
        since, elapsed = today, 0
    return elapsed < int(hold_days), since


def unreleased_reserve(investable: float, base_pct: float, released_frac: float) -> float:
    """The part of the reserve the current drawdown has NOT released — ring-fenced in the park."""
    return reserve_total(investable, base_pct) * max(0.0, 1.0 - max(0.0, min(1.0, released_frac)))


def sizing_release(unlocked_dd: float, backstop: float, crash_active: bool) -> float:
    """The reserve fraction the SIZING may count (targets, ring-fence, budget).

    Rain, 2026-11-30: a crash release has a clear ending. The fired tranche's share counts only while
    the drawdown is still at or over the first line (`crash_active`); back inside it, only the slow
    backstop remains. The tranche stays fired, so the same share re-opens if the line is crossed again."""
    bs = max(0.0, min(1.0, backstop))
    return max(bs, max(0.0, min(1.0, unlocked_dd))) if crash_active else bs


def member_invest(live_invest: float, frozen_capital: float) -> float:
    """Capital the current members share: the live sleeve LESS what frozen drop-outs still hold.

    Rain, 2026-11-30: frozen names are inside the budget — they stay invested until Rain sells, so
    their capital cannot also be handed to the members on top. Without this the target total exceeded
    the investable capital and the daily pace never stopped."""
    return max(0.0, live_invest - max(0.0, frozen_capital))


def next_leg_fraction(fired: int, schedule=None, n_tranches: int = 3) -> float:
    """Share of the reserve the NEXT tranche would release on top of what is released now.
    0 once every tranche has fired (nothing left to stage)."""
    n = len(schedule) if schedule else int(n_tranches)
    f = max(0, int(fired or 0))
    if f >= n:
        return 0.0
    now = reserve_released_fraction(f, schedule, n_tranches)
    nxt = reserve_released_fraction(f + 1, schedule, n_tranches)
    return max(0.0, nxt - now)


def reserve_staging(reserve_total_amt: float, fired: int, schedule=None, n_tranches: int = 3,
                    enabled: bool = True) -> float:
    """Base-currency reserve kept LIQUID (not in the park ETF) so the next tranche can be spent the
    moment it fires, whatever the hour.

    Rain, 2026-11-30: XEON trades on Xetra only (08:00-16:30 UTC). A tranche that fires in the US
    afternoon or in Asia found the whole reserve parked and unsellable — 2026-11-20: 53 US cards,
    nothing bought. So the NEXT leg's money sits in cash at all times: before any tranche the first
    third; after the first tranche the rest (the -20% leg releases everything that remains). The cost
    is the yield gap between the park ETF and the broker's interest on idle base-currency cash — a
    fraction of a percent a year on the staged amount. It is NOT spendable outside its tranche: the
    budget gate protects it as `protected_liquid`. `enabled=False` → nothing staged (pre-11-30)."""
    if not enabled:
        return 0.0
    return max(0.0, reserve_total_amt) * next_leg_fraction(fired, schedule, n_tranches)


def park_floor(reserve_total_amt: float, fired: int, schedule=None, n_tranches: int = 3,
               unreleased: float = 0.0, staging_enabled: bool = True) -> float:
    """Base-currency value the park ETF must never be sold below: the legs BEYOND the next one
    (those may stay parked and earn yield). With staging off this is the whole un-released reserve."""
    if not staging_enabled:
        return max(0.0, unreleased)
    n = len(schedule) if schedule else int(n_tranches)
    f = max(0, int(fired or 0))
    nxt_released = reserve_released_fraction(min(f + 1, n), schedule, n_tranches) if f < n else 1.0
    return max(0.0, reserve_total_amt) * max(0.0, 1.0 - nxt_released)


def protected_liquid(unreleased: float, parked: float) -> float:
    """The un-released reserve that is NOT in the park ETF and therefore sits in liquid cash — the
    budget gate must treat it as spoken for, or the base pace would quietly spend the staged leg."""
    return max(0.0, max(0.0, unreleased) - max(0.0, parked))


def park_sellable(parked: float, reserve_floor: float) -> float:
    """Base-currency value of the park that may be sold without breaching the un-released reserve."""
    return max(0.0, max(0.0, parked) - max(0.0, reserve_floor))


def park_sellable_shares(held_shares: int, price: float, reserve_floor: float) -> int:
    """Shares of the park ETF that may be sold while keeping >= reserve_floor of value parked."""
    if held_shares <= 0 or not price or price <= 0:
        return 0
    keep = int(math.ceil(max(0.0, reserve_floor) / price))
    return max(0, int(held_shares) - keep)


def reserve_spend_today(deployed_today: float, base_pace: float) -> float:
    """Today's deployment above the base allowance is, by construction, reserve money."""
    return max(0.0, max(0.0, deployed_today) - max(0.0, base_pace))


def reserve_spend_today_carry(saved_today: float, deployed_today: float, base_pace: float,
                              tranches_fired: int) -> float:
    """Today's reserve spend to persist: monotonic within the day and independent of whether the
    crash flag is still on. 2026-12-11: tier 1 fired at 15:23 UTC and bought ~EUR 251k above pace; SPY
    bounced to −9.7% by the 15:43 scan, crash_active went False and the old `... if crash_active else 0`
    wrote spend_today = 0 — the next day's roll would have added 0 and the whole tranche would have
    read as unspent again (room 353k instead of ~102k, i.e. tier-2 cash spent as tier 1). Zero only
    while no tranche is fired (nothing above pace can be reserve money then; a re-arm resets anyway)."""
    if int(tranches_fired or 0) <= 0:
        return 0.0
    return max(max(0.0, saved_today), reserve_spend_today(deployed_today, base_pace))


def fundable_cash(deployable_cash: float, parked: float, park_open: bool,
                  unreleased: float, crash_margin: float = 0.0, soft_scale: float = 1.0,
                  protected_liquid: float = 0.0) -> float:
    """Cash a scan may commit THIS session.

    Liquid cash above the operational buffer always counts. The park ETF counts ONLY while its venue
    is open — a just-in-time sale during Tokyo, Sydney or the US afternoon cannot fill, so cards
    written against the park then die at the FX leg (2026-11-20: 53 cards, EUR 3.2M, 53 alerts, nothing
    bought — the tranche fired after Xetra had closed). The ring-fenced unreleased reserve is taken
    out of the park's contribution, so the base pace and the first leg can never reach the deeper
    legs' powder. Crash margin (capitulation-gated by the caller) is added last; soft_scale is the
    leverage de-rate."""
    park_avail = max(0.0, max(0.0, parked) - max(0.0, unreleased)) if park_open else 0.0
    # `protected_liquid` (2026-11-30): un-released reserve held in CASH (the staged next leg) is not
    # the scan's to spend — it is subtracted from the liquid line exactly as the park's share is.
    liquid = max(0.0, max(0.0, deployable_cash) - max(0.0, protected_liquid))
    return (liquid + park_avail + max(0.0, crash_margin)) * max(0.0, soft_scale)


def burn_in_ceiling(armed_days: int, ramp_days: int, floor: float, investable: float) -> float:
    """Deployment ceiling during the self-arming burn-in: hold at `floor` on day 0 and ramp linearly to
    the full `investable` over `ramp_days`, returning 0.0 once the window has elapsed (the caller then
    disarms). This is a HARD cap on TOTAL committed capital — separate from, and usually looser than, the
    lump-defusal pace. Its job is to bound real exposure while the freshly-live FX / unpark / order paths
    prove out, including capping a crash dump, for the first ramp_days of operation after a big deposit."""
    ramp_days = max(1, int(ramp_days))
    if armed_days >= ramp_days:
        return 0.0
    frac = max(0.0, armed_days) / ramp_days
    return floor + frac * max(0.0, investable - floor)


def leverage_derate(value_pct: float, soft_floor_pct: float, hard_limit_pct: float) -> float:
    """Linear de-rate factor for a risk ratio: 1.0 at/below `soft_floor_pct`, sliding to 0.0 at
    `hard_limit_pct`. Pure so the LOAN gate (borrowed/NLV) and the MAINTENANCE-CUSHION gate
    (maint/NLV) share one curve — the buyer applies the MIN of the two, so whichever brake is
    tighter wins. A non-positive span means the two thresholds collapsed: treat anything above the
    floor as fully braked (fail-closed) rather than dividing by zero."""
    if value_pct <= soft_floor_pct:
        return 1.0
    span = hard_limit_pct - soft_floor_pct
    if span <= 0:
        return 0.0
    return max(0.0, min(1.0, (hard_limit_pct - value_pct) / span))


def backstop_unlocked_fraction(days_since_start: int, start_days: int = 365,
                               bleed_days: int = 365) -> float:
    """Calendar-only backstop unlock (SUPERSEDED in the live path by the froth-gated pair
    backstop_bleed_step + backstop_accrued_fraction; kept for reference/back-compat). If no crash
    tranche has fired by `start_days`, deploy the reserve slowly over `bleed_days` so the portfolio
    is never permanently under-invested. The flaw this had: it bled on the calendar regardless of
    valuation, so a melt-up that ran > start_days before a crash force-deployed the whole reserve into
    the top, leaving no dry powder for the drawdown (2021-22 backtest). Combine with the drawdown
    unlock via max()."""
    if bleed_days <= 0 or days_since_start <= start_days:
        return 0.0
    return min(1.0, (days_since_start - start_days) / bleed_days)


def backstop_bleed_step(prior_eff_days: float, days_step: int, past_start: bool,
                        market_extended: bool) -> float:
    """Accumulate FROTH-GATED backstop bleed-days (monotonic). Adds `days_step` calendar days to the
    running total ONLY once past the start delay (`past_start`) and ONLY while the market is NOT
    extended above its 200-day trend (`market_extended` False). Froth pauses the accrual so the reserve
    is never force-deployed into a melt-up top — the 2021-22 lesson: the calendar backstop bled the
    whole reserve in before the crash, leaving $0 dry powder; froth-gating held it and deployed into the
    drawdown instead (+~3.5pp full-cycle in backtest). Never decreases — an already-bled reserve is not
    re-locked (the compounder never sells). Pure/stateless for testability."""
    prior = max(0.0, prior_eff_days)
    if past_start and not market_extended and days_step > 0:
        return prior + float(days_step)
    return prior


def backstop_accrued_fraction(eff_bleed_days: float, bleed_days: int = 180) -> float:
    """Map accumulated froth-gated bleed-days (from backstop_bleed_step) to a 0..1 reserve-unlock over
    `bleed_days`. Companion to backstop_bleed_step; together they replace the calendar-only
    backstop_unlocked_fraction in the live path so the reserve bleeds in during calm/cheap stretches but
    pauses in froth. Combine with the drawdown unlock via max()."""
    if bleed_days <= 0 or eff_bleed_days <= 0:
        return 0.0
    return min(1.0, eff_bleed_days / bleed_days)


# ── 4. Fair-price signal + entry-mode choice ─────────────────
def fair_price_attractiveness(price: float, sma200: float | None,
                              high_52w: float | None) -> float:
    """Blend of (below own 200-day trend) and (pullback from 52-week high).
    Higher = relatively cheaper / better entry. 0 ≈ at trend / no pullback;
    positive = cheap; negative = extended above trend."""
    parts: list[float] = []
    if sma200 and sma200 > 0:
        parts.append(-(price / sma200 - 1.0))          # cheaper vs own trend → higher
    if high_52w and high_52w > 0:
        parts.append((high_52w - price) / high_52w)     # bigger pullback → higher
    if not parts:
        return 0.0
    return sum(parts) / len(parts)


def choose_entry_mode(attractiveness: float, underweight_frac: float, crash_active: bool,
                      direct_threshold: float = 0.0, urgent_underweight: float = 0.5,
                      is_leader: bool = False) -> str:
    """Direct buy when leader/urgent/relatively cheap/crash; put-sell (get paid to wait) only
    for non-leaders that are extended above fair price and not urgent. Leaders are always bought
    directly — never cap the upside of the names most likely to deliver the 10x."""
    if is_leader:
        return "direct"
    if crash_active:
        return "direct"
    if attractiveness >= direct_threshold:
        return "direct"
    if underweight_frac >= urgent_underweight:
        return "direct"
    return "put"


# ── 5. Daily deploy budget (base DCA + crash dump) ───────────
def frozen_dropouts(rows, rank_idx: dict, topk: int) -> set:
    """Held screener drop-outs to FREEZE — SINGLE SOURCE OF TRUTH for both the buy path
    (buyer.run_compounder) and the dashboard display (build_signals_from_watchlist), so the
    two never drift.

    A drop-out iff the monthly screen flagged it `pending_removal` (set on drop, CLEARED on
    re-admit — so a returning name auto-unfreezes). NOT category=='existing_holding' (the screen
    never clears that on re-admit, and a never-screened holding isn't a drop-out). A drop-out is
    frozen UNLESS it still ranks in the TOP-`topk` on the live rank; topk<=0 = TOTAL freeze. An
    unranked drop-out (no price this scan) is always frozen. Pure/stateless for testability."""
    legacy = {r.symbol for r in rows if getattr(r, "pending_removal", False)}
    frozen = set()
    for sym in legacy:
        rk = rank_idx.get(sym)            # 1-based live rank; None if unpriced this scan
        if topk <= 0 or rk is None or rk > topk:
            frozen.add(sym)
    return frozen


# ── Laggard re-fill gate ─────────────────────────────────────
# SINGLE SOURCE OF TRUTH for the buy path (buyer.run_compounder) and the dashboard
# (build_signals_from_watchlist) — the two must agree on which names are held back.
TARGET_FULL_FRAC = 0.98   # the buyer's own "at target" threshold (cur >= tgt * 0.98 → hold)


def update_target_reached(reached: dict, symbol: str, held_value: float, tgt: float,
                          today_iso: str, full_frac: float = TARGET_FULL_FRAC) -> dict:
    """Remember that `symbol` has reached its target at least once (FILLED holdings only — a resting
    order is not a fill). Records the first date it was seen full; a CLOSED position (held_value<=0)
    forgets it, so a name sold out and later re-bought starts fresh. Never un-flags on a price drift
    below target — that drift is exactly the re-fill the gate exists to judge. Pure: returns a new dict."""
    out = dict(reached or {})
    if held_value <= 0:
        out.pop(symbol, None)
        return out
    if tgt > 0 and held_value >= tgt * full_frac and symbol not in out:
        out[symbol] = today_iso
    return out


def laggard_refill_blocked(rank: int | None, rank_min: int, reached_target: bool,
                           price: float, avg_cost: float | None, drop_pct: float) -> bool:
    """True when a re-fill of this name must be SKIPPED under the laggard rule:
    ranked strictly below `rank_min` (1-based), already reached target once, and the price has
    NOT fallen at least `drop_pct` below the average purchase price. rank_min<=0 disables. An
    unranked name (no price this scan) can't be bought anyway → not blocked. A flagged name with
    no usable avg_cost/price FAILS CLOSED (blocked): the −drop_pct condition is unproven, and the
    name has already had its full allocation once."""
    if rank_min <= 0 or rank is None or rank <= rank_min or not reached_target:
        return False
    if not avg_cost or avg_cost <= 0 or not price or price <= 0:
        return True
    return price > avg_cost * (1.0 - drop_pct)


_BUY_CARD_RE = re.compile(r"Direct buy \$([\d,]+) toward target \$([\d,]+) \(now \$([\d,]+)")


def seed_target_reached_from_history(cards, held_syms: set) -> dict:
    """One-time backfill of the reached-target map from EXECUTED compounder buy cards, for names
    filled before the gate existed. `cards` = (symbol, created_iso, rationale) in time order; the
    rationale carries "Direct buy $B toward target $T (now $C" — the name reached target on that
    card iff C + B >= 98% of T. Only names still held count (a closed position starts fresh).
    Pure; tolerant of cards without the phrase."""
    out: dict = {}
    for sym, created, rat in cards:
        if sym in out or sym not in held_syms:
            continue
        m = _BUY_CARD_RE.search(rat or "")
        if not m:
            continue
        brick, tgt, now = (float(x.replace(",", "")) for x in m.groups())
        if tgt > 0 and now + brick >= tgt * TARGET_FULL_FRAC:
            out[sym] = (created or "")[:10]
    return out


def queue_band(attractiveness: float, once_full: bool, prefer_yellow_over_refill: bool) -> int:
    """Buy-queue band (lower sorts first). Default order: green (0) before yellow (1). With
    `prefer_yellow_over_refill` (cc.yellow_after_greens_once_full, never in a crash): a green that has
    ALREADY been filled to target once drops BEHIND the yellows (2) — its re-opened gap is marginal
    top-up money, and a never-filled yellow has the stronger claim. Never-filled greens stay first."""
    green = attractiveness >= 0
    if not green:
        return 1
    return 2 if (prefer_yellow_over_refill and once_full) else 0


def weekdays_between(d0, d1) -> int:
    """Mon-Fri days from d0 (exclusive) to d1 (inclusive); 0 when d1 <= d0. Holidays ignored."""
    import datetime as _dt
    if isinstance(d0, _dt.datetime): d0 = d0.date()
    if isinstance(d1, _dt.datetime): d1 = d1.date()
    if d1 <= d0:
        return 0
    days = (d1 - d0).days
    full_weeks, rem = divmod(days, 7)
    n = full_weeks * 5
    wd = d0.weekday()
    for i in range(1, rem + 1):
        if (wd + i) % 7 < 5:
            n += 1
    return n


def yellow_age_days(first_seen, clock_start: str | None, today) -> int:
    """Trading days a name has been in the universe for the yellow-patience rule.

    Rain, 2026-11-30: the clock counts from the day the EUR 10.96M deposit was complete
    (`clock_start`) for every name already in the universe then; a later entrant counts from its own
    first_seen_at. So: start = max(first_seen, clock_start); first_seen None → clock_start."""
    import datetime as _dt
    start = None
    if clock_start:
        try:
            start = _dt.date.fromisoformat(str(clock_start)[:10])
        except Exception:
            start = None
    fs = first_seen.date() if isinstance(first_seen, _dt.datetime) else first_seen
    if fs is not None and (start is None or fs > start):
        start = fs
    if start is None:
        return 0
    return weekdays_between(start, today)


def yellow_target_frac(age_days: int, stage_days: int, enabled: bool = True) -> float:
    """Share of a YELLOW name's target that may be bought: half until `stage_days` trading days have
    passed, all of it after. Disabled → 0.0 (the pre-2026-11-30 rule: yellows only after every green)."""
    if not enabled:
        return 0.0
    return 1.0 if int(age_days) >= int(stage_days) else 0.5


def yellow_target_cap(target: float, attractiveness: float, age_days: int, stage_days: int,
                      enabled: bool = True) -> float:
    """A green name keeps its target; a yellow one is capped at yellow_target_frac × target. With the
    rule disabled the target is returned unchanged (the old gate decides who is buyable)."""
    if not enabled or attractiveness >= 0:
        return max(0.0, target)
    return max(0.0, target) * yellow_target_frac(age_days, stage_days, True)


def yellow_reserved_budget(budget: float, share: float, yellow_gap_total: float,
                           crash_active: bool, greens_outstanding: bool, enabled: bool = True,
                           hard_floor: float = 0.0) -> float:
    """Part of today's budget held back from the greens for yellows with a gap. 0 when the rule is
    off, in a crash (every gate is lifted), when no green is outstanding (yellows get the rest
    anyway), when no yellow has a gap, or when the share would be under the absolute order floor."""
    if not enabled or crash_active or not greens_outstanding:
        return 0.0
    r = min(max(0.0, budget) * max(0.0, min(1.0, share)), max(0.0, yellow_gap_total))
    return r if r >= max(0.0, hard_floor) else 0.0


@dataclass
class YellowBank:
    """Rain, 2026-12-07: the yellows' quarter of the daily budget, carried across days.

    The quarter alone almost never clears the min-order floor (budget 19k → 4.7k for yellows vs a 44k
    floor), so under the 11-30 rule the yellows were never actually bought. Each day's UNSPENT share
    goes into this bank; once it holds a whole brick the biggest-gap yellow is bought with it. The
    bank is the yellows' money: greens never draw on it, and a crash never accrues or spends it (crash
    deployment above the base pace is booked as reserve spend, which the bank is not)."""
    banked: float = 0.0          # unspent shares of earlier days, net of what the bank has paid out
    today_reserved: float = 0.0  # today's reserved share (the max seen today — the budget drifts intraday)
    today_spent: float = 0.0     # today's yellow spend charged against today's share (not the bank)
    date: str = ""               # the day today_* refer to


def yellow_bank_parse(raw: str | None) -> YellowBank:
    if not raw:
        return YellowBank()
    try:
        import json
        d = json.loads(raw)
        return YellowBank(float(d.get("banked", 0.0) or 0.0), float(d.get("today_reserved", 0.0) or 0.0),
                          float(d.get("today_spent", 0.0) or 0.0), str(d.get("date", "") or ""))
    except Exception:
        return YellowBank()


def yellow_bank_dump(bank: YellowBank) -> str:
    import json
    return json.dumps({"banked": round(max(0.0, bank.banked), 2), "today_reserved": round(bank.today_reserved, 2),
                       "today_spent": round(bank.today_spent, 2), "date": bank.date})


def yellow_bank_roll(bank: YellowBank, today: str) -> YellowBank:
    """First scan of a new day: yesterday's unspent share is final and joins the bank."""
    if bank.date == today:
        return bank
    carry = max(0.0, bank.today_reserved - bank.today_spent) if bank.date else 0.0
    return YellowBank(max(0.0, bank.banked) + carry, 0.0, 0.0, today)


def yellow_bank_accrue(bank: YellowBank, reserved_now: float) -> YellowBank:
    """Record today's reserved share (the day's maximum; the budget is re-derived every scan)."""
    return YellowBank(bank.banked, max(bank.today_reserved, max(0.0, reserved_now)), bank.today_spent, bank.date)


def yellow_bank_available(bank: YellowBank, yellow_gap_total: float, crash_active: bool,
                          enabled: bool = True) -> float:
    """What the bank may pay out this scan: nothing when off or in a crash, never more than the yellows'
    open gap (a bank with nobody to buy is not a claim on anything)."""
    if not enabled or crash_active:
        return 0.0
    return max(0.0, min(bank.banked, max(0.0, yellow_gap_total)))


def yellow_bank_charge(bank: YellowBank, core_placed: float) -> tuple[YellowBank, float]:
    """A yellow fill is charged to today's share first, the remainder to the bank. Returns the new
    bank and the part the bank paid."""
    amt = max(0.0, core_placed)
    share_room = max(0.0, bank.today_reserved - bank.today_spent)
    from_share = min(amt, share_room)
    from_bank = min(max(0.0, amt - from_share), max(0.0, bank.banked))
    return (YellowBank(bank.banked - from_bank, bank.today_reserved, bank.today_spent + from_share, bank.date),
            from_bank)


def green_blocks_yellow(attractiveness: float, cur: float, tgt: float, once_full: bool,
                        prefer_yellow_over_refill: bool, full_frac: float = TARGET_FULL_FRAC) -> bool:
    """Does this name, as an outstanding green, block every yellow buy? True only for an underweight
    green; with `prefer_yellow_over_refill` a green that has already been filled once does NOT block
    (its marginal re-fill sorts after the yellows instead). Callers exclude names that can never fill."""
    if tgt <= 0 or cur >= tgt * full_frac or attractiveness < 0:
        return False
    return not (prefer_yellow_over_refill and once_full)


def parse_target_reached(raw: str | None) -> dict:
    """portfolio_state `compounder_target_reached` JSON → {symbol: first-full ISO date}; tolerant."""
    import json as _json
    try:
        d = _json.loads(raw) if raw else {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def signal_parity_drift(dashboard: list[dict], snapshot: list[dict],
                        tol: float = 0.03, min_names: int = 10) -> dict | None:
    """Compare the displayed allocation against the buyer's own persisted one.

    `build_signals_from_watchlist` is a second implementation of the compounder allocation, and on
    2026-09-02 it was found to have drifted four ways at once — every target on the page was ~11%
    high because it allocated the crash reserve the buyer holds back, and ASML rendered as a 6%
    underweight BUY while the buyer was holding it at 110% of target. Nothing detected that; Rain
    did, by eye, weeks later.

    Both sides live in portfolio_state, so the check costs one read: the buyer writes
    compounder_signals every scan, and this page recomputes the same numbers. Returns None when
    they agree, else a dict describing the drift for the caller to log.

    The statistic is the MEDIAN of snapshot/dashboard target ratios, which is what makes this
    usable: individual names drift ~1% because the snapshot is a moment older than the recompute,
    and a name filled since the snapshot legitimately flips its action — but a FORMULA difference
    moves every name at once, so the median lands on the missing factor. When this was broken the
    median was 0.900, exactly `base_pct`; after the fix, 1.000.

    Pure — the caller supplies both lists and decides what to do with the verdict."""
    snap = {r.get("symbol"): r for r in snapshot or []}
    ratios, worst = [], []
    for d in dashboard or []:
        dt = d.get("target") or 0.0
        s = snap.get(d.get("symbol"))
        st = (s or {}).get("target") or 0.0
        if dt <= 0 or st <= 0:
            continue
        ratios.append(st / dt)
        worst.append((abs(st / dt - 1.0), d.get("symbol"), round(dt), round(st)))
    if len(ratios) < min_names:
        return None                       # too thin to be evidence of anything
    ratios.sort()
    median = ratios[len(ratios) // 2]
    if abs(median - 1.0) <= tol:
        return None
    worst.sort(reverse=True)
    return {"median_ratio": round(median, 4), "names": len(ratios),
            "min_ratio": round(ratios[0], 4), "max_ratio": round(ratios[-1], 4),
            "worst": [{"symbol": w[1], "dashboard": w[2], "buyer": w[3]} for w in worst[:5]]}


def build_signals_from_watchlist(rows, held: dict, nlv: float, cc, tier_alloc: dict,
                                 unlocked: float = 0.0, avg_cost: dict | None = None,
                                 reached: dict | None = None,
                                 crash_active: bool = False,
                                 review_sold: dict | None = None) -> list[dict]:
    """Compute the dashboard signal table directly from watchlist DB rows (each with the
    fundamental scores + freshly-updated current_price/sma_200/high_52w/momentum_12_1).
    This makes the /watchlist + Portfolio views show the FULL ranked universe every page
    load, independent of whether a trading scan has persisted signals. `held` = symbol→
    current market value. `cc` = CompounderConfig; `tier_alloc` = {tier: budget fraction};
    `unlocked` = the FRACTION (0-1) of the crash reserve currently released — note the
    state key that carries it, compounder_reserve_unlocked_pct, is a PERCENT, so callers
    divide by 100. `avg_cost` = symbol→average purchase price (LOCAL ccy, same unit as the
    row's current_price) and `reached` = the buyer's compounder_target_reached map; together
    they let the page show the laggard re-fill gate ("held_back") exactly as the buyer applies it;
    `crash_active` (state market_status == "crash") lifts it, as every gate is lifted in a crash.
    `review_sold` = symbol→reason for names sold on a hand-approved review card
    (review_orders.review_sale_blocks); the buyer skips them, so the page says so instead of "buy".

    This is the second implementation of the allocation, and it must track buyer.run_compounder
    step for step. It had drifted in three places, all of which made the page overstate every
    target — on 2026-09-02 ASML showed "€174,496 target / €164,166 held / 6% underweight / buy"
    while the buyer held it at 110% of a €148,463 target:

      * the allocation base ignored base_pct, so the page allocated the 10% crash reserve that
        the buyer keeps back — inflating EVERY target by 1/base_pct, ~11%;
      * abs_ceiling was not passed, so the €750k per-name ceiling never bound;
      * apply_sector_caps was never called, so an over-concentrated sector read full size.

    Measured across the live 104-name book before the fix: buyer/dashboard target ratio ran
    0.848-1.033 with a median of exactly 0.900 (= base_pct), and two names, ASML and XRO,
    disagreed on the ACTION itself."""
    names = []
    for w in rows:
        price = getattr(w, "current_price", None)
        if not price or price <= 0:
            continue
        tier = getattr(w, "tier", "growth") or "growth"
        names.append(NameInput(
            symbol=w.symbol, tier=(tier if tier in tier_alloc else "growth"),
            growth=getattr(w, "growth_score", 0) or 0.0,
            forward_growth=getattr(w, "forward_growth_score", 0) or 0.0,
            quality=getattr(w, "quality_score", 0) or 0.0,
            valuation=getattr(w, "valuation_score", 0) or 0.0,
            dividend_total_return=getattr(w, "dividend_total_return_score", 0) or 0.0,
            risk_penalty=getattr(w, "risk_total_penalty", 0) or 0.0,
            price=price, sma200=getattr(w, "sma_200", None),
            high_52w=getattr(w, "high_52w", None),
            momentum_12_1=getattr(w, "momentum_12_1", None),
            durability_pick=bool(getattr(w, "durability_pick", False)),
        ))
    mom_known = {getattr(w, "symbol", None) for w in rows
                 if getattr(w, "momentum_12_1", None) is not None}
    ranked = rank_universe(names, cc.rank_fund_weight, cc.rank_mom_weight,
                           durability_floor_q=getattr(cc, "durability_rank_floor_quantile", 0.50))
    rank_idx = {r.symbol: i + 1 for i, r in enumerate(ranked)}
    investable = max(0.0, nlv) * (1 - cc.cash_buffer_pct)
    # Targets are sized to the base sleeve plus whatever share of the crash reserve has actually
    # unlocked — the full reserve is NOT available to allocate. Mirrors buyer.run_compounder's
    # `live_invest`; without it the page allocates money the buyer will not spend.
    live_invest = investable * (cc.base_pct + (1 - cc.base_pct) * max(0.0, min(1.0, unlocked)))
    # Screener drop-out freeze — mirror the buy path so the tab shows the SAME frozen targets the
    # buyer acts on (else the display drifts, showing full targets on names the buyer won't buy).
    # Exclude frozen drop-outs from the fresh allocation (their budget redistributes to members),
    # then pin each to its invested value below so it reads target==current / action "hold".
    frozen = (frozen_dropouts(rows, rank_idx, getattr(cc, "freeze_buffer_topk", 0))
              if getattr(cc, "freeze_dropped_names", False) else set())
    # Names on a venue this account cannot trade get NO target, exactly as in the buy path
    # (buyer.run_compounder partitions them out of `watch` before ranking). They stay in `ranked`
    # so the table still lists them — with target 0 and action "—" — but they must not absorb
    # tier budget the buyer will never spend on them: FSR and SBK were quietly holding two of the
    # dividend tier's fifteen slots, shrinking every real dividend name's target by ~14%.
    _blocked = {getattr(w, "symbol", "") for w in rows
                if is_untradable_currency(getattr(w, "currency", None))}
    alloc = [r for r in ranked if r.symbol not in frozen and r.symbol not in _blocked]
    leaders = leader_symbols(alloc, getattr(cc, "leader_top_frac", 0.0))
    # Frozen drop-outs are INSIDE the budget (Rain, 2026-11-30): the members share the live sleeve
    # less the frozen names' invested value — mirrors buyer.run_compounder's member_invest.
    _member_invest = member_invest(live_invest, sum(held.get(_s, 0.0) for _s in frozen))
    targets = target_weights(alloc, tier_alloc, _member_invest, cc.per_name_cap_pct,
                             leader_syms=leaders,
                             leader_cap_pct=getattr(cc, "leader_cap_pct", None),
                             conviction_power=getattr(cc, "conviction_power", 1.0),
                             abs_ceiling=getattr(cc, "per_name_abs_ceiling", None))
    # Sector cap, applied BEFORE the frozen pin exactly as the buy path orders it — a frozen
    # name's target is its invested value and must not then be scaled by a sector cap.
    _sectors = {getattr(w, "symbol", ""): (getattr(w, "sector", "") or "") for w in rows}
    targets = apply_sector_caps(targets, _sectors,
                                getattr(cc, "sector_cap_pct", 0.0) * max(0.0, nlv))
    for _s in frozen:
        targets[_s] = held.get(_s, 0.0)   # pin to invested MV → target==current, "hold"
    # Yellow patience (2026-11-30) — mirror the buy path: a yellow name's target is capped at half
    # until it has been in the universe yellow_stage_days trading days, then whole.
    if getattr(cc, "yellow_patience_enabled", False):
        import datetime as _dt
        _today = _dt.date.today()
        _fs = {getattr(w, "symbol", ""): getattr(w, "first_seen_at", None) for w in rows}
        for r in ranked:
            if r.symbol in frozen or targets.get(r.symbol, 0.0) <= 0:
                continue
            _age = yellow_age_days(_fs.get(r.symbol), getattr(cc, "yellow_clock_start_date", None), _today)
            targets[r.symbol] = yellow_target_cap(
                targets[r.symbol], fair_price_attractiveness(r.price, r.sma200, r.high_52w),
                _age, getattr(cc, "yellow_stage_days", 60), True)
    avg_cost = avg_cost or {}
    reached = reached or {}
    review_sold = review_sold or {}
    out = []
    for r in ranked:
        tgt = targets.get(r.symbol, 0.0)
        cur = held.get(r.symbol, 0.0)
        att = fair_price_attractiveness(r.price, r.sma200, r.high_52w)
        uw = (tgt - cur) / tgt if tgt > 0 else 0.0
        if tgt <= 0:
            action = "—"
        elif cur >= tgt * TARGET_FULL_FRAC:
            action = "hold"
        elif r.symbol in review_sold:
            action = "review_sold"   # sold on an approved review card — the buyer does not re-buy
        elif not crash_active and laggard_refill_blocked(
                rank_idx[r.symbol], getattr(cc, "laggard_refill_rank_min", 0),
                                    r.symbol in reached, r.price, avg_cost.get(r.symbol),
                                    getattr(cc, "laggard_refill_drop_pct", 0.0)):
            action = "held_back"   # low-rank re-fill: already filled once, not −15% vs avg cost
        elif att < 0:
            action = "fill"      # yellow — above fair price; filled after greens, in rank order
        else:
            action = "direct"    # green & underweight — buy first, in quality-rank order
        out.append({
            "symbol": r.symbol, "tier": r.tier, "rank": rank_idx[r.symbol],
            "rank_score": round(r.rank_score, 1), "s10x": round(r.s10x, 1),
            "mom_pct": (round(r.momentum_pct * 100, 0) if r.symbol in mom_known else None),
            "price": round(r.price, 2), "target": round(tgt), "current": round(cur),
            "underweight_pct": round(uw * 100, 0), "attractiveness": round(att, 3),
            "action": action,
            **({"action_note": review_sold[r.symbol]} if action == "review_sold" else {}),
            **({"durability_pick": True,
                "raw_rank_score": (round(r.raw_rank_score, 1) if r.raw_rank_score is not None else None)}
               if r.durability_pick else {}),
        })
    return out


def daily_deploy_budget(investable: float, base_pct: float, dca_horizon_days: int,
                        unlocked_fraction: float, deployed: float, target_total: float,
                        crash_active: bool, free_cash: float,
                        deployed_today: float = 0.0,
                        lump_horizon_days: int = 126, pace_throttle: float = 1.0,
                        reserve_room: float = 0.0) -> float:
    """How much new capital to put to work in THIS scan.

    - Base tranche (base_pct of investable) is DCA'd; subtract what's already deployed TODAY
      (`deployed_today`) so the per-DAY pace isn't applied per-scan (the whole base could otherwise
      deploy in 2-3 days — timing risk both ways).
    - LUMP DEFUSAL: the DCA horizon STRETCHES with the size of the undeployed gap. A small routine
      top-up deploys over ~dca_horizon_days; a big new lump (gap ≈ the whole base, e.g. a large
      deposit relative to NLV) stretches toward lump_horizon_days, so the lump averages in over months
      instead of ~1 month — you're never fully deployed right before a crash. Horizon is set from the
      START-OF-DAY gap so the daily pace is stable intraday.
    - FROTH THROTTLE: `pace_throttle` (0..1, set by the caller from SPY vs its 200-day trend) slows the
      base pace when the market is extended above trend (deploy slower into froth, faster after it
      falls). It never throttles the crash dump.
    - When a drawdown tranche is active, the base keeps its normal daily pace and the RELEASED
      reserve (`reserve_room`, see reserve_room()) goes in on top of it, fast and un-throttled —
      dry powder doing its job. The old branch deployed the whole remaining gap capped only by cash:
      on 2026-11-20 that sized the first (-10%) leg at EUR 1.96M — the undeployed base plus all three
      legs of reserve — instead of the one third Rain's design releases there.
    Always bounded by the remaining gap to target and by free cash on hand.
    """
    remaining_gap = max(0.0, target_total - deployed)
    base_pace = base_daily_pace(investable, base_pct, dca_horizon_days, remaining_gap,
                                deployed_today, lump_horizon_days, pace_throttle)
    daily_room = max(0.0, base_pace - max(0.0, deployed_today))      # cap NEW deployment per DAY
    if crash_active:
        budget = min(remaining_gap, daily_room + max(0.0, reserve_room))
    else:
        budget = min(remaining_gap, daily_room)
    return max(0.0, min(budget, free_cash))


def base_daily_pace(investable: float, base_pct: float, dca_horizon_days: int,
                    remaining_gap: float, deployed_today: float = 0.0,
                    lump_horizon_days: int = 126, pace_throttle: float = 1.0) -> float:
    """The non-crash per-DAY base deployment rate (lump-stretched horizon × froth throttle).

    Exposed separately from daily_deploy_budget so the caller can size an ACCRUAL WINDOW when this
    rate falls below the minimum order size: on a large account a throttled/lump-stretched pace (e.g.
    ~$19k/day) can be below min_buy (e.g. $44k at $11M NLV), which would stall deployment entirely
    (every brick < min_buy). The caller banks this pace over ceil(min_buy / pace) days and deploys one
    fee-efficient ~min_buy chunk when the bank clears the floor — average pace stays at base_pace."""
    base_target = max(1.0, investable * base_pct)
    start_gap = max(0.0, remaining_gap) + max(0.0, deployed_today)  # gap as of start-of-day
    gap_frac = max(0.0, min(1.0, start_gap / base_target))          # 1 = fresh full lump, ~0 = topped up
    horizon = dca_horizon_days + max(0, lump_horizon_days - dca_horizon_days) * gap_frac
    return (investable * base_pct / max(1.0, horizon)) * max(0.0, min(1.0, pace_throttle))


def single_buy_bounds(nlv: float, cc) -> tuple[float, float]:
    """NLV-scaled (min, max) per-name order size for the compounder.

    The portfolio account spans ~$50k → $11M+. Flat $5k/$100k bounds blocked all deployment below
    ~$4M (per-name targets stay under $5k), so each order is sized as a % of CURRENT NLV:
      eff_min = clamp(NLV * min_single_buy_pct, min_single_buy_floor, min_single_buy)  # 0.4%, floor $2k
      eff_max = max(  NLV * max_single_buy_pct, eff_min)                               # 2%
    eff_min is a HARD $2,000 floor that holds flat up to ~$500k NLV, then SCALES UP with NLV
    (min_single_buy_pct = 0.4%, so 0.4% × $500k = $2,000) — uncapped, like eff_max. No order is ever
    smaller than eff_min; a name whose target gap is below it is skipped until its target grows. So:
      eff_min = max(NLV * 0.4%, $2,000)   # flat $2k <= $500k, then 0.4% of NLV
      eff_max = max(NLV * 2%,  eff_min)   # 2% of NLV
    Below ~$100k NLV eff_min == eff_max == $2k (every order exactly the floor). min stays ~20% of max
    once both scale.
    """
    lo = max(nlv * cc.min_single_buy_pct, cc.min_single_buy_floor)
    hi = max(nlv * cc.max_single_buy_pct, lo)
    return lo, hi


def floor_verdict(brick: float, eff_floor: float, budget_left: float) -> str:
    """What the deploy loop does with a name whose order would come in under its floor.

    "buy"  — the order clears the floor.
    "skip" — the NAME is the problem: its whole remaining gap is dust, under the absolute
             min_single_buy_floor. Pass over it and keep scanning; names further down the queue
             are unaffected by it, and this is what lets a foreign name in its own session window
             still be reached after the US greens ahead of it are deferred to theirs.
    "stop" — the BUDGET is the problem: what is left of today's allowance cannot fund even this
             name's floor. Every name behind it in the queue has a SMALLER gap (the queue sorts
             greens by gap, biggest first), so the only orders that could still be placed are
             smaller ones, lower down — i.e. today's remainder would go to a lower-priority name
             precisely because the leader is too big to afford. Stop the scan instead. The
             allowance is not lost: it banks, and daily_deploy_budget's accrual branch releases
             it as one properly-sized order for the leader within a day or two.

    Why this exists: on 2026-09-02 the buyer skipped RKLB (rank 31, $103k gap, floor = min_buy
    $43,346) on a scan whose budget was $24,943, then walked 62 names down the queue and bought
    OKLO — rank 104 of 104 — because OKLO's entire $19,393 gap fitted inside that short budget.
    All five of that day's buys were bottom-of-queue names. Worse, each one inflated the trailing
    `deployed_window` that the accrual subtracts, so the leader's properly-sized order could never
    accumulate: the inversion fed itself.

    The loop USED to no-op on a short-budget day — the comment at the `compounder_no_budget_today`
    log still says so — but only by accident, because the gap-closing escape hatch was rejecting
    every order it allowed (fixed in bc01edd). This makes that behaviour deliberate.
    """
    if brick >= eff_floor:
        return "buy"
    return "stop" if budget_left < eff_floor else "skip"


def fair_value_price(sma200: float | None, high_52w: float | None) -> float | None:
    """The price at which fair_price_attractiveness == 0 — the GREEN/YELLOW boundary.

    Below it the name is green (a 'good buy'); above it it's yellow (extended). Solving
    attractiveness(P)=0 for the available terms gives the (anti-harmonic) blend P = n / Σ(1/x):
    both terms → 2/(1/sma + 1/high); one term → that level (sma, or the 52w-high). Returns None
    when neither input is available (→ caller applies no fair-value cap)."""
    inv, n = 0.0, 0
    if sma200 and sma200 > 0:
        inv += 1.0 / sma200; n += 1
    if high_52w and high_52w > 0:
        inv += 1.0 / high_52w; n += 1
    return (n / inv) if (n and inv > 0) else None


def ladder_plan(core_price: float, urgency: float, is_leader: bool,
                cc, sma200: float | None = None, high_52w: float | None = None,
                delayed_quote: bool = False) -> list[tuple[float, float]]:
    """Conviction-scaled DAY limit-ladder for one direct buy (pure).

    Returns a list of (limit_price, size_frac) rungs whose size_frac sum to the total
    bricks to deploy for this name:
      - The core rung price slides with urgency from a CAPPED MARKETABLE PREMIUM (last ×
        (1+entry_marketable_premium_pct), at urgency→1) so an urgent green buy crosses the spread
        and actually fills this scan — instead of resting just under the last price and missing on
        any uptick, then blocking the day's budget and possibly drifting green→yellow before the
        next 4-hourly scan — DOWN to a deep DISCOUNT (last × (1−entry_max_discount_pct), at
        urgency→0) where missing is fine. The premium is a marketable limit (fills at the ask, won't
        chase past the cap). Core size_frac is 1.0.
      - The core is NEVER priced above fair value (fair_value_price): a marketable chase must not pay
        into 'yellow' — "a good buy at 323 may not be at 324". For a green name fair value is above
        the market so the premium binds; for a yellow name the core is bid down to fair (patient).
      - Leaders (or, if ladder_leader_only_dips is False, every name) additionally get
        `ladder_rungs` dip-adder rungs stepped `ladder_step_pct` apart below the core, each
        sized `ladder_rung_frac` of the brick. These are *additive* — they raise the total
        deployed for the name above the core brick, and the caller funds them from reserve.

    urgency is clamped to [0, 1]. If ladder is disabled, returns a single rung at the legacy base
    discount (preserving the old flat-under-bid behavior).

    `delayed_quote`: `core_price` is a delayed print (10-21 min on non-US venues for this login). At
    urgency 1.0 ONLY — the queue leader and crash buys, which must fill — the premium cap widens to
    cc.entry_leader_premium_delayed_pct so a tape that ran in the stale window does not leave the
    order resting below the real market. Every other urgency is priced exactly as before.
    """
    if core_price <= 0:
        return []
    u = max(0.0, min(1.0, urgency))
    if not getattr(cc, "ladder_enabled", True):
        return [(round(core_price * (1 - cc.entry_base_discount_pct / 100.0), 2), 1.0)]

    prem = getattr(cc, "entry_marketable_premium_pct", 0.5)
    if delayed_quote and u >= 1.0:
        prem = max(prem, float(getattr(cc, "entry_leader_premium_delayed_pct", prem) or prem))
    maxd = cc.entry_max_discount_pct
    core_pct = prem * u - maxd * (1.0 - u)                     # +prem at u=1 → −maxd at u=0 (% of last)
    core_raw = core_price * (1.0 + core_pct / 100.0)
    fair = fair_value_price(sma200, high_52w)                 # never bid above fair value (green line)
    if fair is not None and core_raw > fair:
        core_raw = fair
    core = round(core_raw, 2)
    rungs: list[tuple[float, float]] = [(core, 1.0)]

    wants_dips = is_leader or not getattr(cc, "ladder_leader_only_dips", True)
    if wants_dips and cc.ladder_rungs > 0 and cc.ladder_rung_frac > 0:
        for k in range(1, cc.ladder_rungs + 1):
            price = round(core * (1 - k * cc.ladder_step_pct / 100.0), 2)
            if price > 0:
                rungs.append((price, cc.ladder_rung_frac))
    return rungs
