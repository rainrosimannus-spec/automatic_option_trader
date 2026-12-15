"""Pure wheel exit predicates shared by the live trader and the MarsWalk backtester.

Two rules Rain set on 2026-11-04 after the options account's first four months
(EUR 205k vs EUR 220k deposited; nine assigned lots = 1.5x NLV in stock, -$92k):

* STOP — an assigned lot is sold outright once it trades `stop_pct` below the
  assignment strike. Holding the bags cost $37k more than selling the next day
  over the first 36 assignments; a -8% stop would have cut the stock loss from
  -$86k to -$51k while the velocity covered call still runs on every lot above it.
* PACKAGE UNWIND — Rain's manual rule the code lacked: on a covered lot, as soon as
  the package (stock bid minus the call's ask) is above the lot's net basis, buy the
  call back and sell the shares together. Gives up a little extrinsic, frees the
  capital weeks before expiry (VRT 2026-10-29, CTAS 10-27, ISRG 10-07 by hand).

Both are side-effect-free so live (`wheel.py`, `profit_taker.py`) and the sim
(`marswalk/engine.py`) judge the same arithmetic ([[live-marswalk-parity-rule]]).
"""
from __future__ import annotations
from datetime import time as _time, date as _date, datetime as _datetime


def stop_loss_triggered(mark: float | None, assign_strike: float | None, stop_pct: float) -> bool:
    """True when the lot's mark is at/below assignment strike x (1 - stop_pct).

    Fails CLOSED on a missing/zero mark or strike (never sells on no data)."""
    if not mark or mark <= 0 or not assign_strike or assign_strike <= 0 or stop_pct <= 0:
        return False
    return mark <= assign_strike * (1.0 - stop_pct)


def effective_stop_pct(base_pct: float, bear_pct: float, spy_below_ma200: bool | None,
                       enabled: bool = True) -> float:
    """The assigned-lot stop distance for today (Rain 2026-11-26): `bear_pct` while the S&P 500
    closes below its 200-day average, `base_pct` otherwise. Unknown index state → base (fail-safe:
    never tighter than configured on missing data). Mirrors Params.selloff_* with ma 200 / action
    none in the sim."""
    if enabled and spy_below_ma200 is True and bear_pct and bear_pct > 0:
        return float(bear_pct)
    return float(base_pct)


def drawdown_from_high(closes, lookback: int) -> float | None:
    """1 − last / max over the last `lookback` closes (completed bars, oldest→newest).
    None on < 5 closes. The market input of the stop's market gate."""
    if not closes or len(closes) < 5 or not lookback or lookback <= 0:
        return None
    win = [float(c) for c in list(closes)[-int(lookback):] if c and c > 0]
    if len(win) < 5:
        return None
    hi = max(win)
    return (1.0 - win[-1] / hi) if hi > 0 else None


def stop_decision(mark: float | None, assign_strike: float | None, *, stop_pct: float,
                  hard_pct: float, market_dd: float | None, gate_pct: float,
                  gate_enabled: bool) -> tuple[bool, str]:
    """Assigned-lot stop with the MARKET GATE (Rain 2026-12-07: "integrate the wrongness estimation
    proactively on stops").

    Measured on 2,692 stop hits, S&P 500 ∪ Nasdaq-100 names 2017-2026 (scripts/stop_wrongness_study.py):
    selling at the 20% line is wrong 62-68% of the time (the stock is higher 10/20/60 bars later,
    median +9% at 60). The split that separates bounces from breaks is the MARKET: when SPY is ≥ 8%
    below its 60-bar high the drop is beta and holding beats selling in every year (mean +4.8% per
    event, never a losing year); in a calm market the 20% line is an idiosyncratic break and the
    stop stays. A hard line (40% below the strike) always sells.

    Returns (sell, reason): reason ∈ {"hard_stop", "stop_loss", "held_market_gate", ""}.
    Fails CLOSED on missing mark/strike (no sale); an UNKNOWN market state (None) leaves the plain
    stop in force — the gate only ever HOLDS when it positively knows the market is in a sell-off."""
    if not mark or mark <= 0 or not assign_strike or assign_strike <= 0:
        return False, ""
    if hard_pct and hard_pct > 0 and mark <= assign_strike * (1.0 - float(hard_pct)):
        return True, "hard_stop"
    if not stop_loss_triggered(mark, assign_strike, stop_pct):
        return False, ""
    if gate_enabled and market_dd is not None and gate_pct and gate_pct > 0 and market_dd >= float(gate_pct):
        return False, "held_market_gate"
    return True, "stop_loss"


def armed_stop_decision(mark: float | None, assign_strike: float | None, *, stop_pct: float,
                        arm_pct: float, confirm_days: int, state: dict | None,
                        day_idx: int) -> tuple[bool, dict]:
    """Two-stage assigned-lot stop (Rain 2026-11-25, sim-only until decided).

    Returns (sell, new_state).
    - mark <= strike x (1 - stop_pct): sell at once (the hard stop never waits).
    - arm_pct > 0 and mark <= strike x (1 - arm_pct): ARM (remember mark + day) unless a
      previous confirmation failed and the mark has not yet risen back above the arm line.
    - armed and confirm_days have passed: mark below the arming mark (moving toward the
      stop) -> sell; otherwise stand down and wait for a fresh crossing.
    Fails CLOSED on missing data (no sale, state unchanged)."""
    st = dict(state or {})
    if not mark or mark <= 0 or not assign_strike or assign_strike <= 0 or stop_pct <= 0:
        return False, st
    if mark <= assign_strike * (1.0 - stop_pct):
        return True, st
    if arm_pct <= 0 or arm_pct >= stop_pct:
        return False, st
    arm_line = assign_strike * (1.0 - arm_pct)
    if st.get("need_reset") and mark > arm_line:
        st.pop("need_reset", None)
    if "arm_mark" in st:
        if day_idx - int(st["arm_day"]) >= int(confirm_days):
            if mark < float(st["arm_mark"]):
                return True, st
            st.pop("arm_mark", None); st.pop("arm_day", None); st["need_reset"] = True
        return False, st
    if mark <= arm_line and not st.get("need_reset"):
        st["arm_mark"] = float(mark); st["arm_day"] = int(day_idx)
    return False, st


def package_unwind_net_basis(cost_basis: float, realized_cc_per_share: float,
                             open_cc_premium: float) -> float:
    """Net basis of a covered lot = cost basis (strike - put premium) minus CC
    premium already realized per share minus the open call's own premium (cash in
    hand; counted once here, not again in the package)."""
    return float(cost_basis) - float(realized_cc_per_share or 0.0) - float(open_cc_premium or 0.0)


def package_unwind_triggered(stock_bid: float | None, call_ask: float | None,
                             cost_basis: float | None, realized_cc_per_share: float,
                             open_cc_premium: float, *, min_profit_pct: float,
                             fees_per_share: float, pad: float = 0.05) -> bool:
    """Rain's package rule: fire when selling the shares at `stock_bid` after buying
    the call back at `call_ask + pad` (the order's limit) and paying `fees_per_share`
    clears the lot's net basis by at least `min_profit_pct` of the cost basis.

        stock_bid - (call_ask + pad) - fees - net_basis >= min_profit_pct * cost_basis

    Fails CLOSED on a missing/zero bid, ask or basis."""
    if not stock_bid or stock_bid <= 0 or call_ask is None or call_ask <= 0:
        return False
    if not cost_basis or cost_basis <= 0:
        return False
    net_basis = package_unwind_net_basis(cost_basis, realized_cc_per_share, open_cc_premium)
    package = stock_bid - (call_ask + pad) - fees_per_share
    return (package - net_basis) >= min_profit_pct * cost_basis


def package_unwind_dte_ok(dte, min_dte: int, call_ask: float | None = None, tiny_ask: float = 0.0) -> bool:
    """Rain 2026-11-24: the unwind is a BAG rule — it pays the call's time value to leave a lot
    that is only transiently above net basis while the call still has weeks to run and the stock
    may well fall back under the strike. Inside the last `min_dte` calendar days the call-away
    (or Rule A at parity) is the exit; paying the time value there buys nothing (ADSK 260C with
    3 days left on earnings eve paid $10.27/share). Unknown dte fails CLOSED (no unwind)."""
    # Rain 2026-12-02: a token call worth ≤ tiny_ask never blocks the unwind, whatever its dte.
    if tiny_ask and call_ask is not None and 0 < call_ask <= tiny_ask:
        return True
    if dte is None:
        return False
    try:
        return int(dte) >= int(min_dte)
    except (TypeError, ValueError):
        return False


def package_unwind_time_value_ok(spot: float | None, strike: float | None, call_ask: float | None,
                                 max_tv_pct: float) -> bool:
    """Rain 2026-12-15: the unwind pays the call's TIME value to leave early; by hand he only does it
    when that is small (VRT 10-29: 225C with the stock at 251, ~0.2% of spot). THC 290C at 11.60 with
    the stock at 285 is 4% of spot — hold, let it be called away or expire. OK when the knob is off
    (≤ 0) or time value = ask − max(0, spot − strike) ≤ max_tv_pct × spot. Fails CLOSED on missing
    inputs. The tiny-call bypass needs no special case: a call asking ≤ 10¢ has ≤ 10¢ of time value."""
    if max_tv_pct is None or max_tv_pct <= 0:
        return True
    if not spot or spot <= 0 or strike is None or call_ask is None or call_ask < 0:
        return False
    tv = float(call_ask) - max(0.0, float(spot) - float(strike))
    return tv <= max_tv_pct * float(spot)


def reentry_cooldown_active(sale_date, today, cooldown_days: int) -> bool:
    """True while fewer than `cooldown_days` weekdays have passed since `sale_date`.

    Rain 2026-11-10: after a lot leaves the book (scope decides which exits count) the
    name is barred from NEW puts, so a broken name cannot be re-assigned on the bounce
    and the −8% stop cannot cycle on it. Weekdays stand in for trading days (holidays
    make the bar one day longer, never shorter). 0 days or missing dates = never active.
    Accepts date or datetime for either argument."""
    if not cooldown_days or cooldown_days <= 0 or sale_date is None or today is None:
        return False
    import numpy as np
    sd = sale_date.date() if hasattr(sale_date, "hour") else sale_date
    td = today.date() if hasattr(today, "hour") else today
    if td < sd:
        return True
    return int(np.busday_count(sd, td)) < int(cooldown_days)


def cc_lot_is_fresh(opened_at_utc, now_utc, holidays=None) -> bool:
    """Rain 2026-12-02 (his son's rule): an assigned lot gets NO covered call until it has been through one
    full pre-market exit window — i.e. until the first 09:30 ET session open that follows its booking
    (weekends and `holidays` skipped). The pre-market exit checks (07:30–09:15 ET) sell it at/above the
    assignment strike first; only if that fails does the 09:30 scan write the call. A lot booked mid-session
    (THC 2026-11-20 10:06 ET got a 56-day call seven seconds later) therefore waits for the next morning.
    Unknown opened_at → not fresh (legacy behaviour). `holidays` None = the NYSE list the XSP sleeve keeps."""
    if opened_at_utc is None:
        return False
    if holidays is None:
        from src.strategy.index_puts import US_INDEX_HOLIDAYS as holidays   # the wheel itself never imports the index module
    from datetime import datetime, time, timedelta
    import pytz
    et = pytz.timezone("US/Eastern")
    utc = pytz.utc
    o = opened_at_utc if opened_at_utc.tzinfo else utc.localize(opened_at_utc)
    n = now_utc if now_utc.tzinfo else utc.localize(now_utc)
    o_et = o.astimezone(et)
    d = o_et.date()
    # first session open strictly after the booking instant
    while True:
        cand = et.localize(datetime.combine(d, time(9, 30)))
        if cand > o_et and d.weekday() < 5 and d not in holidays:
            break
        d += timedelta(days=1)
    return n < cand


def spread_too_wide(bid, ask, max_pct: float) -> bool:
    """Rain 2026-12-02: reject an option sell when (ask - bid) / mid > max_pct. 0 = off; a one-sided
    quote (no valid ask) is not judged here."""
    if not max_pct or bid is None or ask is None or bid <= 0 or ask <= bid:
        return False
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid > max_pct


def in_us_opening_window(now_et, minutes: int) -> bool:
    """True from 09:30:00 ET for `minutes` minutes on a weekday — no option sells there (Rain 2026-12-02)."""
    if not minutes or now_et.weekday() >= 5:
        return False
    secs = now_et.hour * 3600 + now_et.minute * 60 + now_et.second
    return 9 * 3600 + 30 * 60 <= secs < 9 * 3600 + 30 * 60 + int(minutes) * 60


def cc_write_blocked_by_stop(mid: float | None, assign_strike: float | None, stop_pct: float,
                             enabled: bool = True) -> bool:
    """2026-12-04 (MSFT): the CC writer wrote a fresh 487.5C at 10:00 on a lot already 10% under its
    assignment strike; the stop sold the lot at 10:05 and left the call naked. Never write a call on a
    lot the stop is going to sell: blocked while the stop predicate already holds. MarsWalk runs its
    stop section (2e) before its CC writes on the same day, so this is the live mirror of that order."""
    if not enabled:
        return False
    return stop_loss_triggered(mid, assign_strike, stop_pct)


def completed_closes(closes: list[float], last_bar_date, today_et, now_et_time) -> list[float]:
    """Daily closes with today's PARTIAL bar removed (Rain 2026-12-04). IBKR's daily history carries the
    live session as its last bar, so a "close vs 200-day" flag read at 10:05 ET moved with every tick:
    SPY read 0.01% above its average at 09:35 and 0.56% below at 10:05, which turned the MSFT stop line
    from 20% to 10% inside half an hour. The rule says "closes below": the last COMPLETED close counts.
    The last bar is dropped only when it is dated today and the session has not closed (before 16:00 ET)."""
    if not closes:
        return []
    try:
        d = last_bar_date.date() if hasattr(last_bar_date, "date") and not hasattr(last_bar_date, "weekday") else last_bar_date
        if hasattr(last_bar_date, "hour"):
            d = last_bar_date.date()
    except Exception:
        d = last_bar_date
    live_bar = (d == today_et) and (now_et_time < _time(16, 0))
    return list(closes[:-1]) if live_bar and len(closes) > 1 else list(closes)


def distance_below_ma(closes: list[float], period: int) -> float | None:
    """(MA − last close) / MA over the last `period` closes; + when below. None when too short."""
    if not closes or len(closes) < period or period <= 0:
        return None
    ma = sum(closes[-period:]) / float(period)
    return (ma - closes[-1]) / ma if ma else None


def hold_clock_triggered(first_assigned, today, max_days: int, since=None) -> bool:
    """Assigned-lot HOLD CLOCK (Rain 2026-12-05, "add the 1"): a wheel lot is sold once it has been held
    >= max_days CALENDAR days since its FIRST assignment, whatever the price. max_days <= 0 = off.
    `since` (ISO date): lots first assigned before it are exempt (Rain 2026-12-05 grandfathered THC).
    Fails CLOSED on a missing date (no sale). Accepts date or datetime on either side. Sweep
    (scripts/hold_clock_pt_sweep.py): only 14 d carries a signal; 30-90 d clocks lose."""
    if not max_days or max_days <= 0 or first_assigned is None or today is None:
        return False
    fa = first_assigned.date() if isinstance(first_assigned, _datetime) else first_assigned
    td = today.date() if isinstance(today, _datetime) else today
    if since:
        try:
            if fa < _date.fromisoformat(str(since)[:10]):
                return False          # grandfathered: assigned before the rule existed
        except ValueError:
            pass
    return (td - fa).days >= int(max_days)
