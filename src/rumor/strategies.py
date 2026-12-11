"""Per-class strategies — Rain 2026-12-11: "rebuild the system to the direction it actually earns on rumors/pre-news …
a separate strategy for every signal if needed … decide how quickly to go in and how slowly to get out."

Seeded from scripts/rumor_horizon_study.py (60 d, market-adjusted vs SPY, entry at the first reachable open, daily closes):
  gov_contract      WITH  open → close d5   +273 bp  t 4.4  76% hits   (n 54)   DoD award list → the stock drifts up for a week
  short_pressure    FADE  open → close d5   +209 bp  t 3.1  65%        (n 75)   heavy FINRA short volume → mean reversion UP
  trial_terminated  FADE  open → close d5   +244 bp  t 3.6  70%        (n 47)   terminated trials of large sponsors → noise sold off, recovers
  earnings_beat     WITH  open → close d5    +96 bp  t 3.4  54% (stop 3%, n 385) classic post-earnings drift, small; filler only
Intraday (same-day) structures lost on every class both WITH and INVERTED (scripts/rumor_exit_variants.py), so no class trades intraday.
Every other class is OFF = scored only; the nightly refit (impact.refit_strategies) promotes a class when its LIVE 5-day excess move
has n ≥ 30 and |t| ≥ 2.5, and demotes a seeded one when live evidence (n ≥ 30) disagrees. settings.yaml `rumor.strategies` overrides."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time as dtime, timedelta
from typing import Optional

import pytz

ET = pytz.timezone("US/Eastern")
NYSE_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
    date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31),
    date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
EARLY_CLOSE = {date(2026, 11, 27): dtime(13, 0), date(2026, 12, 24): dtime(13, 0), date(2027, 11, 26): dtime(13, 0)}
OPEN_ENTRY_FROM = dtime(9, 31)        # first RTH quote after the opening cross
OPEN_ENTRY_UNTIL = dtime(10, 30)      # an "open" entry missed by then is skipped (the drift was measured from the open)
EXIT_BEFORE_CLOSE_MIN = 10            # multi-day bets leave 10 min before the close of their last day
LIVE_PROMOTE_N, LIVE_PROMOTE_T, LIVE_DEMOTE_N = 30, 2.5, 30


@dataclass(frozen=True)
class Strategy:
    klass: str
    mode: str = "off"            # with | fade | off
    entry: str = "open"          # open (first RTH quote on the trade day) | now (intraday engine: trigger, target, trail, flat at the close)
    hold_days: int = 5           # trading days held, exit near the close of the last one; 0 = intraday
    stop_pct: float = 0.05       # exit when the position is this far against us (0 = none)
    edge_bp: float = 0.0         # expected market-adjusted bp over the hold (ranking)
    source: str = "seed"         # seed | live | settings
    note: str = ""
    max_open: int = 0            # bets of this class open at once (0 = only the slot count limits it); fillers get a cap

    @property
    def active(self) -> bool:
        return self.mode in ("with", "fade")

    def side_for(self, direction: int) -> str:
        d = direction if self.mode == "with" else -direction
        return "LONG" if d > 0 else "SHORT"


SEED: dict[str, Strategy] = {
    "gov_contract":     Strategy("gov_contract", "with", "open", 5, 0.05, 273, "seed", "DoD award list; +273 bp/5 d vs SPY, t 4.4, 76% (n 54)"),
    "short_pressure":   Strategy("short_pressure", "fade", "open", 5, 0.05, 209, "seed", "FINRA short-volume spike fades: +209 bp/5 d, t 3.1, 65% (n 75)"),
    "trial_terminated": Strategy("trial_terminated", "fade", "open", 5, 0.05, 244, "seed", "terminated-trial listings fade: +244 bp/5 d, t 3.6, 70% (n 47)"),
    "earnings_beat":    Strategy("earnings_beat", "with", "open", 5, 0.03, 96, "seed", "post-earnings drift, filler: +96 bp/5 d with a 3% stop, t 3.4 (n 385)", max_open=2),
    "stacked":          Strategy("stacked", "with", "open", 5, 0.05, 150, "seed", "≥ 2 independent classes agree on one name within a week (evidence.py); paper-traded to measure it", max_open=2),
}


def resolve(overrides: dict | None = None, live: dict[str, Strategy] | None = None) -> dict[str, Strategy]:
    """Seed ← live refit ← settings.yaml overrides (Rain's hand wins)."""
    table = dict(SEED)
    for k, st in (live or {}).items():
        table[k] = st
    for k, o in (overrides or {}).items():
        base = table.get(k) or Strategy(k)
        fields = {f: o[f] for f in ("mode", "entry", "hold_days", "stop_pct", "edge_bp", "max_open") if f in o}
        table[k] = replace(base, source="settings", note=(o.get("note") or base.note), **fields)
    return table


def is_session_day(d: date) -> bool:
    return d.weekday() < 5 and d not in NYSE_HOLIDAYS


def next_session(d: date) -> date:
    d = d + timedelta(days=1)
    while not is_session_day(d):
        d += timedelta(days=1)
    return d


def add_sessions(d: date, n: int) -> date:
    for _ in range(n):
        d = next_session(d)
    return d


def close_time(d: date) -> dtime:
    return EARLY_CLOSE.get(d, dtime(16, 0))


def trade_day(seen_utc: datetime) -> date:
    """The session whose OPEN the bet is taken at: today if the signal arrived before 09:25 ET on a session day, else the next session."""
    t = pytz.UTC.localize(seen_utc).astimezone(ET)
    d = t.date()
    if is_session_day(d) and t.time() < dtime(9, 25):
        return d
    return next_session(d)


def in_open_entry_window(now_et: datetime, day: date) -> bool:
    return now_et.date() == day and OPEN_ENTRY_FROM <= now_et.time() < OPEN_ENTRY_UNTIL


def hold_until(day: date, hold_days: int) -> date:
    return add_sessions(day, max(0, hold_days - 1)) if hold_days > 0 else day


def exit_due(now_et: datetime, until: date) -> bool:
    if now_et.date() > until:
        return True
    if now_et.date() < until:
        return False
    ct = close_time(until)
    return now_et.time() >= (datetime.combine(until, ct) - timedelta(minutes=EXIT_BEFORE_CLOSE_MIN)).time()
