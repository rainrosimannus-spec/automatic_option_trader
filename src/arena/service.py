"""Arena service: take NLV snapshots from the three sources and assemble the page data."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select

from src.arena import scoring
from src.arena.config import ArenaConfig, get_arena_config
from src.arena.db import Flow, Snapshot, arena_session
from src.core.logger import get_logger

log = get_logger(__name__)


def _ro_last_nlv(path: str, table: str) -> tuple[float, str] | None:
    """Last (nlv, ts) row of an external sqlite snapshot table, opened read-only (no import of the
    contestant's code)."""
    p = Path(path)
    if not p.exists():
        return None
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
    try:
        row = con.execute(f"select nlv, ts from {table} order by id desc limit 1").fetchone()
    finally:
        con.close()
    return (float(row[0]), str(row[1])) if row else None


def usd_per(currency: str, rates: dict | None = None) -> float | None:
    """USD per 1 unit of `currency` from IBKR's hourly ExchangeRate cache (LOCAL→BASE, EUR base = 1.0):
    USD per X = rate[X] / rate[USD]. 1.0 for USD; None when the cache cannot answer."""
    if not currency or currency.upper() == "USD":
        return 1.0
    try:
        if rates is None:
            from src.portfolio.fx import load_fx_rates
            rates = load_fx_rates()
        usd = float((rates or {}).get("USD") or 0.0)
        cur = float((rates or {}).get(currency.upper()) or 0.0)
        return (cur / usd) if usd > 0 and cur > 0 else None
    except Exception:
        return None


def read_sources(cfg: ArenaConfig | None = None, trader_nlv_usd=None, rates: dict | None = None) -> dict[str, tuple[float, str]]:
    """{contestant: (nlv_usd, source_ts)} for every source that answers. `trader_nlv_usd` is a callable
    (injected so the web tests never touch IBKR); default = the options account's USD NLV. Scottish and
    Rumor snapshot tables are in their own currency (cfg.*_currency) and converted to USD here; a source
    whose rate is unknown is SKIPPED for this snapshot rather than recorded in the wrong currency
    (Rain 2026-12-14: the Scottish NLV was shown in USD but read in EUR)."""
    cfg = cfg or get_arena_config()
    out: dict[str, tuple[float, str]] = {}
    if trader_nlv_usd is None:
        def trader_nlv_usd():
            from src.broker.account import get_account_summary, nlv_usd
            v = nlv_usd(get_account_summary())
            return (v, datetime.utcnow().isoformat(timespec="seconds")) if v > 0 else None
    for key, fn, currency in (("trader", trader_nlv_usd, "USD"),
                              ("scottish", lambda: _ro_last_nlv(cfg.scottish_db_path, "scot_snapshots"), cfg.scottish_currency),
                              ("rumor", lambda: _ro_last_nlv(cfg.rumor_db_path, "rum_snapshots"), cfg.rumor_currency)):
        if key not in cfg.contestants:
            continue
        try:
            r = fn()
            if not r:
                continue
            fx = usd_per(currency, rates)
            if fx is None:
                log.warning("arena_source_fx_unknown", contestant=key, currency=currency)
                continue
            out[key] = (round(float(r[0]) * fx, 2), r[1])
        except Exception as e:
            log.warning("arena_source_failed", contestant=key, error=str(e))
    return out


def take_snapshots(cfg: ArenaConfig | None = None, trader_nlv_usd=None, now: datetime | None = None) -> int:
    cfg = cfg or get_arena_config()
    now = now or datetime.utcnow()
    vals = read_sources(cfg, trader_nlv_usd)
    with arena_session() as s:
        for c, (nlv, src_ts) in vals.items():
            s.add(Snapshot(ts=now, day=now.strftime("%Y-%m-%d"), contestant=c, nlv=nlv, source_ts=src_ts))
    log.info("arena_snapshot", n=len(vals), values={k: round(v[0], 2) for k, v in vals.items()})
    return len(vals)


def daily_series(cfg: ArenaConfig) -> dict[str, list[tuple[str, float]]]:
    """One point per contestant per UTC day: the day's last snapshot."""
    out: dict[str, dict[str, float]] = {c: {} for c in cfg.contestants}
    with arena_session() as s:
        for snap in s.scalars(select(Snapshot).order_by(Snapshot.ts)):
            out.setdefault(snap.contestant, {})[snap.day] = snap.nlv
    return {c: sorted(days.items()) for c, days in out.items()}


def flows_list() -> list[tuple[str, str, str, float]]:
    with arena_session() as s:
        return [(f.day, f.contestant, f.kind, float(f.amount)) for f in s.scalars(select(Flow).order_by(Flow.day, Flow.id))]


def add_flow(day: str, contestant: str, kind: str, amount: float, note: str = "") -> None:
    date.fromisoformat(day)
    if kind not in ("stake", "prize", "repay", "adjust"):
        raise ValueError("kind")
    if kind == "repay" and amount > 0:
        amount = -amount
    with arena_session() as s:
        s.add(Flow(day=day, contestant=contestant, kind=kind, amount=float(amount), note=note or ""))


def page_data(cfg: ArenaConfig | None = None, today: date | None = None) -> dict:
    cfg = cfg or get_arena_config()
    today = today or date.today()
    series = daily_series(cfg)
    flows = flows_list()
    months = scoring.score_all(series, flows, cfg, today)
    start = date.fromisoformat(cfg.start_date)
    latest = {}
    with arena_session() as s:
        for c in cfg.contestants:
            snap = s.scalars(select(Snapshot).where(Snapshot.contestant == c).order_by(Snapshot.id.desc())).first()
            if snap:
                latest[c] = dict(nlv=snap.nlv, ts=snap.ts, source_ts=snap.source_ts)
    rows = []
    with arena_session() as s:
        for f in s.scalars(select(Flow).order_by(Flow.day.desc(), Flow.id.desc())).all()[:60]:
            rows.append(dict(id=f.id, day=f.day, contestant=f.contestant, name=cfg.contestants.get(f.contestant, f.contestant),
                             kind=f.kind, amount=f.amount, note=f.note))
    return dict(cfg=cfg, today=today, started=today >= start, start=start, days_to_start=(start - today).days,
                months=list(reversed(months)), standings=scoring.standings(series, flows, months, cfg),
                latest=latest, flows=rows, n_snapshots=sum(len(v) for v in series.values()))
