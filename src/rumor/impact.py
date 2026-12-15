"""Impact vector per catalyst class: expected move (bp) at 5/30/60 minutes and the close, directional hit rate,
half-life, probability of touching the +0.5% target. Fitted from 1-minute bars (FMP, extended hours) around each
signal's publication time; priors from the literature until a class has ≥ 20 scored signals."""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Optional

import pytz
import requests

from src.core.logger import get_logger
from src.rumor import db as rdb

log = get_logger(__name__)
ET = pytz.timezone("US/Eastern")
FMP = "https://financialmodelingprep.com/stable/"

# Priors (bp, signed in the signal's direction) — from the 2026-12-10 evidence sweep (docs/rumor_research_2026-12-10.md):
# what is typically LEFT minutes after publication for a trader that reads the headline a minute late.
PRIORS: dict[str, dict] = {
    "takeover":      {"hit_rate_30m": 0.70, "mean_abs_30m": 430, "mean_signed_30m": 120, "p_target": 0.50, "half_life_min": 180},
    "activist":      {"hit_rate_30m": 0.65, "mean_abs_30m": 300, "mean_signed_30m": 100, "p_target": 0.45, "half_life_min": 300},
    "guidance_up":   {"hit_rate_30m": 0.62, "mean_abs_30m": 400, "mean_signed_30m": 60,  "p_target": 0.45, "half_life_min": 90},
    "guidance_down": {"hit_rate_30m": 0.65, "mean_abs_30m": 500, "mean_signed_30m": 80,  "p_target": 0.45, "half_life_min": 120},
    "fda_positive":  {"hit_rate_30m": 0.52, "mean_abs_30m": 600, "mean_signed_30m": 20,  "p_target": 0.35, "half_life_min": 90},
    "fda_negative":  {"hit_rate_30m": 0.70, "mean_abs_30m": 1200, "mean_signed_30m": 150, "p_target": 0.50, "half_life_min": 120},
    "analyst_up":    {"hit_rate_30m": 0.56, "mean_abs_30m": 150, "mean_signed_30m": 25,  "p_target": 0.35, "half_life_min": 60},
    "analyst_down":  {"hit_rate_30m": 0.56, "mean_abs_30m": 160, "mean_signed_30m": 25,  "p_target": 0.35, "half_life_min": 60},
    "insider_buy":   {"hit_rate_30m": 0.51, "mean_abs_30m": 120, "mean_signed_30m": 5,   "p_target": 0.25, "half_life_min": 240},
    "short_report":  {"hit_rate_30m": 0.73, "mean_abs_30m": 800, "mean_signed_30m": 300, "p_target": 0.60, "half_life_min": 240},
    "index_add":     {"hit_rate_30m": 0.52, "mean_abs_30m": 150, "mean_signed_30m": 10,  "p_target": 0.25, "half_life_min": 240},
    "buyback":       {"hit_rate_30m": 0.54, "mean_abs_30m": 120, "mean_signed_30m": 15,  "p_target": 0.30, "half_life_min": 60},
    "offering":      {"hit_rate_30m": 0.70, "mean_abs_30m": 500, "mean_signed_30m": 150, "p_target": 0.50, "half_life_min": 120},
    "bankruptcy":    {"hit_rate_30m": 0.75, "mean_abs_30m": 2000, "mean_signed_30m": 400, "p_target": 0.60, "half_life_min": 240},
    "contract":      {"hit_rate_30m": 0.55, "mean_abs_30m": 200, "mean_signed_30m": 20,  "p_target": 0.32, "half_life_min": 60},
    "earnings_beat": {"hit_rate_30m": 0.55, "mean_abs_30m": 400, "mean_signed_30m": 30,  "p_target": 0.40, "half_life_min": 120},
    "earnings_miss": {"hit_rate_30m": 0.58, "mean_abs_30m": 450, "mean_signed_30m": 40,  "p_target": 0.40, "half_life_min": 120},
    "exec_change":   {"hit_rate_30m": 0.50, "mean_abs_30m": 200, "mean_signed_30m": 0,   "p_target": 0.25, "half_life_min": 60},
    "halt_news":     {"hit_rate_30m": 0.50, "mean_abs_30m": 900, "mean_signed_30m": 0,   "p_target": 0.40, "half_life_min": 60},
    "other":         {"hit_rate_30m": 0.50, "mean_abs_30m": 80,  "mean_signed_30m": 0,   "p_target": 0.20, "half_life_min": 30},
    "acquirer":      {"hit_rate_30m": 0.55, "mean_abs_30m": 150, "mean_signed_30m": -35, "p_target": 0.30, "half_life_min": 240},   # buyer dips (backtest 2026-12-10: −35 bp at the close)
    # footprints: priors deliberately let them trade on paper so the dry run measures them; refit at n ≥ 20
    "flow_calls":    {"hit_rate_30m": 0.58, "mean_abs_30m": 250, "mean_signed_30m": 45,  "p_target": 0.45, "half_life_min": 240},
    "flow_puts":     {"hit_rate_30m": 0.58, "mean_abs_30m": 250, "mean_signed_30m": 45,  "p_target": 0.45, "half_life_min": 240},
    "gov_contract":  {"hit_rate_30m": 0.56, "mean_abs_30m": 200, "mean_signed_30m": 40,  "p_target": 0.40, "half_life_min": 240},
    "trial_terminated": {"hit_rate_30m": 0.62, "mean_abs_30m": 600, "mean_signed_30m": 80, "p_target": 0.45, "half_life_min": 240},
    "hsr_clearance": {"hit_rate_30m": 0.56, "mean_abs_30m": 150, "mean_signed_30m": 40,  "p_target": 0.40, "half_life_min": 240},
    "court_ruling":  {"hit_rate_30m": 0.56, "mean_abs_30m": 250, "mean_signed_30m": 40,  "p_target": 0.40, "half_life_min": 240},
    "short_pressure": {"hit_rate_30m": 0.50, "mean_abs_30m": 200, "mean_signed_30m": 0,  "p_target": 0.30, "half_life_min": 240},
    "halt_reopen":   {"hit_rate_30m": 0.58, "mean_abs_30m": 900, "mean_signed_30m": 80,  "p_target": 0.50, "half_life_min": 60},
    "odds_jump":     {"hit_rate_30m": 0.55, "mean_abs_30m": 200, "mean_signed_30m": 30,  "p_target": 0.35, "half_life_min": 240},
    # records batch 2 (2026-12-11): all scored only until the refit promotes them
    "takeover_rumor":     {"hit_rate_30m": 0.62, "mean_abs_30m": 400, "mean_signed_30m": 120, "p_target": 0.45, "half_life_min": 240},
    "accounting_flag":    {"hit_rate_30m": 0.65, "mean_abs_30m": 500, "mean_signed_30m": 100, "p_target": 0.45, "half_life_min": 240},
    "listing_deficiency": {"hit_rate_30m": 0.55, "mean_abs_30m": 300, "mean_signed_30m": 40,  "p_target": 0.30, "half_life_min": 240},
    "cyber_incident":     {"hit_rate_30m": 0.55, "mean_abs_30m": 250, "mean_signed_30m": 30,  "p_target": 0.30, "half_life_min": 240},
    "debt_default":       {"hit_rate_30m": 0.65, "mean_abs_30m": 600, "mean_signed_30m": 120, "p_target": 0.45, "half_life_min": 240},
    "late_filing":        {"hit_rate_30m": 0.60, "mean_abs_30m": 400, "mean_signed_30m": 60,  "p_target": 0.40, "half_life_min": 240},
    "borrow_squeeze":     {"hit_rate_30m": 0.50, "mean_abs_30m": 300, "mean_signed_30m": 0,   "p_target": 0.30, "half_life_min": 240},
    "threshold_list":     {"hit_rate_30m": 0.50, "mean_abs_30m": 250, "mean_signed_30m": 0,   "p_target": 0.30, "half_life_min": 240},
    "insider_cluster":    {"hit_rate_30m": 0.56, "mean_abs_30m": 200, "mean_signed_30m": 40,  "p_target": 0.35, "half_life_min": 240},
    "insider_sell_unusual": {"hit_rate_30m": 0.54, "mean_abs_30m": 200, "mean_signed_30m": 30, "p_target": 0.30, "half_life_min": 240},
    "stacked":            {"hit_rate_30m": 0.60, "mean_abs_30m": 300, "mean_signed_30m": 80,  "p_target": 0.45, "half_life_min": 240},
    "earnings_sue_pos":   {"hit_rate_30m": 0.58, "mean_abs_30m": 300, "mean_signed_30m": 60,  "p_target": 0.40, "half_life_min": 240},
    "earnings_sue_neg":   {"hit_rate_30m": 0.58, "mean_abs_30m": 300, "mean_signed_30m": 60,  "p_target": 0.40, "half_life_min": 240},
    "iv_kink":            {"hit_rate_30m": 0.50, "mean_abs_30m": 300, "mean_signed_30m": 0,   "p_target": 0.30, "half_life_min": 240},
    "skew_shift":         {"hit_rate_30m": 0.52, "mean_abs_30m": 200, "mean_signed_30m": 20,  "p_target": 0.30, "half_life_min": 240},
    "attention_spike":    {"hit_rate_30m": 0.50, "mean_abs_30m": 250, "mean_signed_30m": 0,   "p_target": 0.30, "half_life_min": 240},
}
MIN_N_LIVE = 20


def _key() -> str:
    from src.core.config import get_settings
    return (get_settings().raw.get("fmp", {}) or {}).get("api_key", "") or ""


def minute_bars(symbol: str, day: datetime.date, extended: bool = True, fetch=None) -> list[dict]:
    """1-minute bars for one symbol/day (ET wall clock in 'date'), oldest first. [] on failure."""
    try:
        if fetch is not None:
            rows = fetch(symbol, day)
        else:
            r = requests.get(FMP + "historical-chart/1min", params={"symbol": symbol, "from": day.isoformat(), "to": day.isoformat(),
                                                                   "extended": "true" if extended else "false", "apikey": _key()}, timeout=20)
            rows = r.json() if r.status_code == 200 else []
        rows = [b for b in rows if isinstance(b, dict) and b.get("date")]
        rows.sort(key=lambda b: b["date"])
        return rows
    except Exception as e:
        log.debug("rumor_bars_failed", symbol=symbol, error=str(e)[:120])
        return []


def realized_moves(bars: list[dict], published_utc: datetime, direction: int) -> Optional[dict]:
    """Signed moves (bp, in the signal's direction) from the first bar at/after publication to +5/30/60 min and the
    16:00 close; also whether +50 bp from the reference was touched before the close. None if no bar after publication."""
    if not bars or published_utc is None:
        return None
    pub_et = pytz.UTC.localize(published_utc).astimezone(ET).replace(tzinfo=None)
    def t(b):
        return datetime.strptime(b["date"], "%Y-%m-%d %H:%M:%S")
    after = [b for b in bars if t(b) >= pub_et]
    if not after:
        return None
    ref = float(after[0]["open"])
    sgn = 1 if direction >= 0 else -1
    def at(mins):
        target = pub_et + timedelta(minutes=mins)
        cands = [b for b in after if t(b) <= target]
        return (float(cands[-1]["close"]) / ref - 1) * 1e4 * sgn if cands else None
    close_bars = [b for b in bars if t(b).time() <= datetime.strptime("16:00:00", "%H:%M:%S").time()]
    close = (float(close_bars[-1]["close"]) / ref - 1) * 1e4 * sgn if close_bars and t(close_bars[-1]) >= pub_et else None
    touched = any(((float(b["high"]) if sgn > 0 else float(b["low"])) / ref - 1) * 1e4 * sgn >= 50 for b in after if t(b).time() <= datetime.strptime("16:00:00", "%H:%M:%S").time())
    return {"move_5m": at(5), "move_30m": at(30), "move_60m": at(60), "move_close": close, "touched_target": touched, "ref": ref}


def score_pending_signals(s, day_bars_fetch=None, max_n: int = 400) -> int:
    """Nightly: fill realised moves for today's unscored signals that had a symbol and a direction."""
    from sqlalchemy import select
    rows = list(s.scalars(select(rdb.Signal).where(rdb.Signal.scored_at.is_(None), rdb.Signal.symbol != "", rdb.Signal.published_at.isnot(None))
                           .order_by(rdb.Signal.id.desc()).limit(max_n)).all())
    cache: dict[tuple, list] = {}
    n = 0
    for sig in rows:
        day = pytz.UTC.localize(sig.published_at).astimezone(ET).date()
        k = (sig.symbol, day)
        if k not in cache:
            cache[k] = minute_bars(sig.symbol, day, fetch=day_bars_fetch)
        mv = realized_moves(cache[k], sig.published_at, sig.direction or 1)
        sig.scored_at = datetime.utcnow()
        if mv:
            sig.move_5m, sig.move_30m, sig.move_60m, sig.move_close = mv["move_5m"], mv["move_30m"], mv["move_60m"], mv["move_close"]
            sig.note = (sig.note + f" touched50={mv['touched_target']}").strip()
            n += 1
    return n


def refit_class_stats(s) -> dict[str, dict]:
    """ClassStat per class from scored signals (live) — priors stay where n < MIN_N_LIVE. Returns the table used for scoring."""
    from sqlalchemy import select
    rows = list(s.scalars(select(rdb.Signal).where(rdb.Signal.scored_at.isnot(None), rdb.Signal.move_30m.isnot(None), rdb.Signal.direction != 0)).all())
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r.klass or "other", []).append(r)
    out = {}
    for klass, prior in PRIORS.items():
        lst = by.get(klass, [])
        stat = s.get(rdb.ClassStat, klass) or rdb.ClassStat(klass=klass)
        if len(lst) >= MIN_N_LIVE:
            m30 = [r.move_30m for r in lst]
            stat.n = len(lst)
            stat.hit_rate_30m = sum(1 for v in m30 if v >= 10) / len(m30)
            stat.mean_abs_5m = sum(abs(r.move_5m or 0) for r in lst) / len(lst)
            stat.mean_abs_30m = sum(abs(v) for v in m30) / len(m30)
            stat.mean_abs_60m = sum(abs(r.move_60m or 0) for r in lst) / len(lst)
            stat.mean_signed_30m = sum(m30) / len(m30)
            cl = [r.move_close for r in lst if r.move_close is not None]
            stat.mean_signed_close = sum(cl) / len(cl) if cl else 0.0
            stat.p_target = sum(1 for r in lst if "touched50=True" in (r.note or "")) / len(lst)
            stat.source = "live"
        else:
            stat.n = len(lst)
            for k2, v in prior.items():
                setattr(stat, k2, v)
            stat.source = "prior"
        stat.updated_at = datetime.utcnow()
        s.add(stat)
        out[klass] = {"n": stat.n, "hit_rate_30m": stat.hit_rate_30m, "mean_signed_30m": stat.mean_signed_30m, "p_target": stat.p_target,
                      "mean_abs_30m": stat.mean_abs_30m, "half_life_min": stat.half_life_min, "source": stat.source}
    return out


def expected_edge_bp(klass: str, confidence: float, stats: dict[str, dict], cost_bp: float) -> float:
    """Selection score: confidence-weighted expected signed move at 30 min, minus round-trip costs (bp)."""
    st = stats.get(klass) or PRIORS.get(klass) or PRIORS["other"]
    return confidence * float(st.get("mean_signed_30m", 0.0)) - cost_bp


# ── multi-day horizon (Rain 2026-12-11: trade the direction and the horizon the data earn on) ─────────────────────────
def daily_closes(symbol: str, start, end, fetch=None) -> list[dict]:
    """[{d, o, c}] oldest first from FMP historical-price-eod/full ([] on failure)."""
    try:
        if fetch is not None:
            rows = fetch(symbol, start, end)
        else:
            r = requests.get(FMP + "historical-price-eod/full", params={"symbol": symbol, "from": start.isoformat(), "to": end.isoformat(), "apikey": _key()}, timeout=20)
            rows = r.json() if r.status_code == 200 else []
        out = [{"d": str(x["date"])[:10], "o": float(x["open"]), "c": float(x["close"])} for x in rows if isinstance(x, dict) and x.get("close") and x.get("open")]
        return sorted(out, key=lambda x: x["d"])
    except Exception as e:
        log.debug("rumor_daily_failed", symbol=symbol, error=str(e)[:120])
        return []


def score_multiday_signals(s, fetch=None, today=None, max_n: int = 300) -> int:
    """Nightly: for signals whose trade day is ≥ 5 sessions old and still unscored at d5, fill move_d1 / move_d5 (from the
    trade-day open, bp signed in the signal's direction) and xs_d5 (minus SPY over the same window). Traded or not."""
    from sqlalchemy import select
    from src.rumor.strategies import add_sessions, trade_day
    today = today or datetime.now(ET).date()
    rows = list(s.scalars(select(rdb.Signal).where(rdb.Signal.scored_d5_at.is_(None), rdb.Signal.symbol != "", rdb.Signal.direction != 0,
                                                     rdb.Signal.in_universe.is_(True)).order_by(rdb.Signal.id.asc()).limit(max_n)).all())
    cache: dict[str, list[dict]] = {}
    def closes(sym, start):
        if sym not in cache:
            cache[sym] = daily_closes(sym, start - timedelta(days=3), today, fetch=fetch)
        return cache[sym]
    n = 0
    for sig in rows:
        day = trade_day(sig.seen_at)
        if add_sessions(day, 4) >= today:               # d5 close not in yet
            continue
        dl = closes(sig.symbol, day); sp = closes("SPY", day)
        i = next((k for k, r in enumerate(dl) if r["d"] >= day.isoformat()), None)
        j = next((k for k, r in enumerate(sp) if r["d"] >= day.isoformat()), None)
        sig.scored_d5_at = datetime.utcnow()
        if i is None or j is None or i + 4 >= len(dl) or j + 4 >= len(sp) or dl[i]["d"] != day.isoformat():
            continue
        sgn = 1 if sig.direction > 0 else -1
        e, se = dl[i]["o"], sp[j]["o"]
        sig.move_d1 = (dl[i]["c"] / e - 1) * 1e4 * sgn
        sig.move_d5 = (dl[i + 4]["c"] / e - 1) * 1e4 * sgn
        sig.xs_d5 = sig.move_d5 - (sp[j + 4]["c"] / se - 1) * 1e4 * sgn
        n += 1
    return n


FDR_Q = 0.10            # Benjamini–Hochberg false-discovery rate across the classes tested each night
HOLDOUT_SHARE = 0.30    # the most recent share of a class's scored signals must agree in sign with the whole (walk-forward check)
HOLDOUT_MIN_N = 10


def p_two_sided(t: float) -> float:
    import math
    return max(1e-12, math.erfc(abs(t) / math.sqrt(2.0)))


def bh_pass(pvals: dict[str, float], q: float) -> set[str]:
    """Benjamini–Hochberg: sort p ascending; the largest k with p_(k) ≤ k/m·q passes along with everything below it."""
    if not pvals:
        return set()
    items = sorted(pvals.items(), key=lambda kv: kv[1])
    m = len(items)
    k_max = 0
    for k, (_klass, p) in enumerate(items, start=1):
        if p <= k / m * q:
            k_max = k
    return {klass for klass, _p in items[:k_max]}


def holdout_agrees(xs_in_time_order: list[float], full_mean: float) -> tuple[bool, float, int]:
    """The most recent HOLDOUT_SHARE of observations (≥ HOLDOUT_MIN_N) must have the same sign as the full-sample mean."""
    n = len(xs_in_time_order)
    h = max(HOLDOUT_MIN_N, int(round(n * HOLDOUT_SHARE)))
    if n < h + 5:
        return False, 0.0, 0
    tail = xs_in_time_order[-h:]
    hm = sum(tail) / len(tail)
    return (hm > 0) == (full_mean > 0) and hm != 0.0, hm, len(tail)


def refit_strategies(s, overrides: dict | None = None) -> dict:
    """Live evidence per class (mean xs_d5, t) → promote an OFF class when n ≥ 30 and |t| ≥ 2.5 (sign picks with/fade), demote a
    seeded one when live n ≥ 30 and the sign disagrees or |t| < 1. Writes rum_strategies; returns the resolved table."""
    import math
    from sqlalchemy import select
    from src.rumor.strategies import LIVE_DEMOTE_N, LIVE_PROMOTE_N, LIVE_PROMOTE_T, SEED, Strategy, resolve
    rows = list(s.scalars(select(rdb.Signal).where(rdb.Signal.xs_d5.isnot(None), rdb.Signal.direction != 0).order_by(rdb.Signal.seen_at.asc())).all())
    by: dict[str, list[float]] = {}
    for r in rows:
        by.setdefault(r.klass or "other", []).append(float(r.xs_d5))
    live: dict[str, Strategy] = {}
    evidence: dict[str, tuple[int, float, float]] = {}
    tested: dict[str, float] = {}                                   # class → p-value of every class with enough live n (for the FDR step)
    for klass, xs in by.items():
        n = len(xs); m = sum(xs) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / n) or 1.0
        t = m / (sd / math.sqrt(n))
        evidence[klass] = (n, m, t)
        if n >= LIVE_PROMOTE_N:
            tested[klass] = p_two_sided(t)
    passed = bh_pass(tested, FDR_Q)
    for klass, xs in by.items():
        n, m, t = evidence[klass]
        seed = SEED.get(klass)
        if seed is None or not seed.active:
            if n >= LIVE_PROMOTE_N and abs(t) >= LIVE_PROMOTE_T:
                ok_h, hm, hn = holdout_agrees(xs, m)
                if klass in passed and ok_h:
                    live[klass] = Strategy(klass, "with" if m > 0 else "fade", "open", 5, 0.05, abs(m), "live",
                                           f"live promote: xs_d5 {m:+.0f} bp, t {t:.1f}, n {n}; BH q={FDR_Q:.2f} passed, holdout {hm:+.0f} bp (n {hn})")
                else:
                    evidence[klass] = (n, m, t)
                    log.info("rumor_refit_promotion_withheld", klass=klass, n=n, t=round(t, 2), bh=klass in passed, holdout_ok=ok_h, holdout_bp=round(hm))
        else:
            seed_sign = 1 if seed.mode == "with" else -1
            if n >= LIVE_DEMOTE_N and (m * seed_sign <= 0 or abs(t) < 1.0):
                live[klass] = Strategy(klass, "off", seed.entry, seed.hold_days, seed.stop_pct, 0.0, "live", f"live demote: xs_d5 {m:+.0f} bp, t {t:.1f}, n {n} disagrees with the seed")
    table = resolve(overrides, live)
    for klass in set(table) | set(evidence):
        st = table.get(klass) or Strategy(klass)
        row = s.get(rdb.StrategyRow, klass) or rdb.StrategyRow(klass=klass)
        n, m, t = evidence.get(klass, (0, 0.0, 0.0))
        row.mode, row.entry, row.hold_days, row.stop_pct, row.edge_bp, row.source, row.note = st.mode, st.entry, st.hold_days, st.stop_pct, st.edge_bp, st.source, st.note[:400]
        row.live_n, row.live_xs_d5, row.live_t, row.updated_at = n, m, t, datetime.utcnow()
        s.add(row)
    return table
