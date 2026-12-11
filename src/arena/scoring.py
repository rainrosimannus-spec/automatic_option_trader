"""Pure scoring for the Arena. Inputs are plain tuples so the tests need no database.

series[c]  = [(day, nlv), ...] one point per UTC day, ascending (the day's last snapshot)
flows      = [(day, contestant, kind, amount), ...]  kind in stake|prize|repay|adjust
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date

from src.arena.config import ArenaConfig

PERF_FLOW_KINDS = ("prize", "repay", "adjust")   # 'stake' is the base, not a flow


@dataclass
class Line:
    contestant: str
    start_nlv: float | None = None
    end_nlv: float | None = None
    flows: float = 0.0
    ret_pct: float | None = None
    max_dd_pct: float | None = None
    eligible: bool = False
    reason: str = ""
    repay_due: float = 0.0


@dataclass
class Month:
    key: str                       # YYYY-MM
    closed: bool
    lines: dict[str, Line] = field(default_factory=dict)
    winner: str | None = None
    prize: float = 0.0
    prize_reason: str = ""


def month_keys(start: date, today: date) -> list[str]:
    keys, y, m = [], start.year, start.month
    while (y, m) <= (today.year, today.month):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return keys


def _bounds(key: str) -> tuple[str, str]:
    y, m = int(key[:4]), int(key[5:7])
    return f"{key}-01", f"{key}-{monthrange(y, m)[1]:02d}"


def _last_before(points, day: str):
    v = None
    for d, n in points:
        if d < day:
            v = n
        else:
            break
    return v


def max_drawdown_pct(adjusted: list[float]) -> float:
    peak, dd = None, 0.0
    for v in adjusted:
        peak = v if peak is None or v > peak else peak
        if peak and peak > 0:
            dd = max(dd, (peak - v) / peak)
    return dd * 100.0


def score_month(key: str, series: dict, flows: list, cfg: ArenaConfig, today: date,
                invested: dict[str, float], repaid: dict[str, float]) -> Month:
    """Flow-adjusted month: return = (end − start − net flows) / start; drawdown on the NLV with the
    month's flows removed as they happen. `invested`/`repaid` are running totals (stake + prizes awarded
    so far; repayments recorded so far) used for the repayment line."""
    first, last = _bounds(key)
    start_day = max(first, cfg.start_date)
    closed = today.isoformat() > last
    mo = Month(key=key, closed=closed)
    for c in cfg.contestants:
        ln = Line(contestant=c)
        pts = [(d, n) for d, n in series.get(c, []) if start_day <= d <= last]
        start_nlv = _last_before(series.get(c, []), start_day)
        if start_nlv is None and key == cfg.start_date[:7]:
            start_nlv = cfg.stake
        ln.start_nlv = start_nlv
        if not pts or not start_nlv:
            ln.reason = "no data"
            mo.lines[c] = ln
            continue
        mflows = sorted((d, a) for d, cc, k, a in flows if cc == c and k in PERF_FLOW_KINDS and start_day <= d <= last)
        ln.flows = sum(a for _, a in mflows)
        ln.end_nlv = pts[-1][1]
        ln.ret_pct = (ln.end_nlv - start_nlv - ln.flows) / start_nlv * 100.0
        adjusted, cum, i = [start_nlv], 0.0, 0
        for d, n in pts:
            while i < len(mflows) and mflows[i][0] <= d:
                cum += mflows[i][1]
                i += 1
            adjusted.append(n - cum)
        ln.max_dd_pct = max_drawdown_pct(adjusted)
        if ln.ret_pct <= 0:
            ln.reason = "month not positive"
        elif ln.max_dd_pct >= cfg.dq_drawdown_pct * 100.0:
            ln.reason = f"drawdown {ln.max_dd_pct:.1f}% ≥ {cfg.dq_drawdown_pct:.0%}"
        else:
            ln.eligible = True
        # repayment: from the line, a share of the excess, until stake + prizes are back
        if ln.end_nlv >= cfg.repay_from_nlv:
            owed = max(0.0, invested.get(c, cfg.stake) - repaid.get(c, 0.0))
            ln.repay_due = round(min(owed, cfg.repay_pct * (ln.end_nlv - cfg.repay_from_nlv)), 2)
        mo.lines[c] = ln
    elig = [ln for ln in mo.lines.values() if ln.eligible]
    if elig:
        best = max(ln.ret_pct for ln in elig)
        top = [ln for ln in elig if ln.ret_pct == best]
        if len(top) == 1:
            w = top[0]
            mo.winner = w.contestant
            if w.end_nlv >= cfg.prize_until_nlv:
                mo.prize_reason = f"at the {cfg.prize_until_nlv:,.0f} line — no prize"
            else:
                mo.prize = cfg.prize
        else:
            mo.prize_reason = "tie"
    else:
        mo.prize_reason = "no eligible contestant"
    return mo


def score_all(series: dict, flows: list, cfg: ArenaConfig, today: date) -> list[Month]:
    start = date.fromisoformat(cfg.start_date)
    if today < start:
        return []
    invested = {c: cfg.stake for c in cfg.contestants}
    repaid = {c: 0.0 for c in cfg.contestants}
    for d, c, k, a in flows:
        if k == "repay" and c in repaid:
            repaid[c] += -a if a < 0 else a
    months = []
    for key in month_keys(start, today):
        mo = score_month(key, series, flows, cfg, today, invested, repaid)
        if mo.closed and mo.winner and mo.prize:
            invested[mo.winner] = invested.get(mo.winner, cfg.stake) + mo.prize
        months.append(mo)
    return months


def standings(series: dict, flows: list, months: list[Month], cfg: ArenaConfig) -> dict[str, dict]:
    """Per contestant: NLV now, money invested (stake + prizes AWARDED), prizes/repayments RECORDED as
    flows, own money still in (invested − repaid), earned (NLV − own money), return since start."""
    out = {}
    for c, name in cfg.contestants.items():
        pts = series.get(c, [])
        nlv = pts[-1][1] if pts else None
        awarded = sum(m.prize for m in months if m.closed and m.winner == c)
        recorded_prizes = sum(a for d, cc, k, a in flows if cc == c and k == "prize")
        repaid = sum(abs(a) for d, cc, k, a in flows if cc == c and k == "repay")
        adjust = sum(a for d, cc, k, a in flows if cc == c and k == "adjust")
        invested = cfg.stake + awarded
        own_money = cfg.stake + recorded_prizes + adjust - repaid
        wins = sum(1 for m in months if m.closed and m.winner == c)
        ret = None
        if nlv is not None and cfg.stake:
            ret = (nlv - own_money) / cfg.stake * 100.0
        out[c] = dict(name=name, nlv=nlv, invested=invested, awarded=awarded, recorded_prizes=recorded_prizes,
                      prize_owed=max(0.0, awarded - recorded_prizes), repaid=repaid, own_money=own_money,
                      earned=(nlv - own_money) if nlv is not None else None, ret_pct=ret, wins=wins,
                      self_funded=bool(nlv is not None and own_money <= 0 and awarded + cfg.stake > 0))
    return out
