"""/rumor — the Rumor system's own page. Reads data/rumor.db only. Controls write State rows the process polls
(pause / resume / flatten now). Nothing here touches the options, compounder or Scottish ledgers."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select

from src.core.logger import get_logger
from src.rumor import db as rdb
from src.rumor.config import get_rumor_config
from src.web.template_engine import templates

log = get_logger(__name__)
router = APIRouter()


def perf_series(points, start_nlv: float | None = None) -> dict:
    """Return in % from the paper start, as a line the eye can read: the first point is the
    start itself (0%, labelled "start"), then one point per day at that day's last snapshot.
    Without the explicit start the first point was already the first day's close, so a
    -4.8% -> -4.5% series drew as a rising line. points = (ts, nlv) ascending."""
    by_day: dict[str, float] = {}
    first_ts = None
    for ts, nlv in points:
        if nlv and nlv > 0:
            if first_ts is None:
                first_ts = ts
                if start_nlv is None:
                    start_nlv = float(nlv)
            by_day[ts.strftime("%Y-%m-%d")] = float(nlv)
    days = sorted(by_day)
    if not days or not start_nlv:
        return {"labels": [], "actual": [], "start": None, "start_nlv": start_nlv}
    base = float(start_nlv)
    labels = ["start"] + days
    actual = [0.0] + [round((by_day[d] / base - 1) * 100, 2) for d in days]
    return {"labels": labels, "actual": actual,
            "start": first_ts.strftime("%Y-%m-%d %H:%M") if first_ts else days[0], "start_nlv": base}


def class_table(bets) -> list[dict]:
    by: dict[str, dict] = {}
    for b in bets:
        r = by.setdefault(b.klass or "other", {"klass": b.klass or "other", "n": 0, "wins": 0, "pnl": 0.0, "fees": 0.0})
        r["n"] += 1
        r["wins"] += 1 if b.pnl > 0 else 0
        r["pnl"] += b.pnl
        r["fees"] += b.fees
    out = sorted(by.values(), key=lambda r: -r["pnl"])
    for r in out:
        r["hit"] = r["wins"] / r["n"] if r["n"] else 0.0
    return out


def _page_data() -> dict:
    cfg = get_rumor_config()
    rdb.get_rum_engine(cfg.db_path)
    with rdb.rum_session() as s:
        snaps = list(s.scalars(select(rdb.Snapshot).order_by(rdb.Snapshot.id.desc()).limit(1)).all())
        last = snaps[0] if snaps else None
        pts = list(s.execute(select(rdb.Snapshot.ts, rdb.Snapshot.nlv).order_by(rdb.Snapshot.id.asc())).all())
        open_bets = list(s.scalars(select(rdb.Bet).where(rdb.Bet.status == "open").order_by(rdb.Bet.id.desc())).all())
        closed = list(s.scalars(select(rdb.Bet).where(rdb.Bet.status == "closed").order_by(rdb.Bet.id.desc())).all())
        since = datetime.utcnow() - timedelta(hours=36)
        signals = list(s.scalars(select(rdb.Signal).where(rdb.Signal.seen_at >= since, rdb.Signal.in_universe.is_(True), rdb.Signal.direction != 0)
                                 .order_by(rdb.Signal.score.desc(), rdb.Signal.id.desc()).limit(40)).all())
        n_signals_total = s.scalar(select(func.count(rdb.Signal.id))) or 0
        n_signals_24h = s.scalar(select(func.count(rdb.Signal.id)).where(rdb.Signal.seen_at >= datetime.utcnow() - timedelta(hours=24))) or 0
        stats = list(s.scalars(select(rdb.ClassStat).order_by(rdb.ClassStat.mean_signed_30m.desc())).all())
        journal = list(s.scalars(select(rdb.Journal).order_by(rdb.Journal.id.desc()).limit(80)).all())
        strategies = list(s.scalars(select(rdb.StrategyRow).order_by(rdb.StrategyRow.edge_bp.desc(), rdb.StrategyRow.klass.asc())).all())
        state = {k: rdb.get_state(s, k) for k in ("paused", "day", "day_start_nlv", "cash", "halt_day", "request_flatten", "quotes_link", "exec_watched")}
        try:
            book = json.loads(rdb.get_state(s, "book_exposure", "") or "null")
        except Exception:
            book = None
        first = s.scalars(select(rdb.Snapshot).order_by(rdb.Snapshot.id.asc()).limit(1)).first()
        # 2026-12-20 feedback loop + heartbeat
        from src.rumor import heartbeat as hb
        from src.rumor.review import account_curve, calibration, factors
        reviews = list(s.scalars(select(rdb.Review).order_by(rdb.Review.id.desc()).limit(40)).all())
        all_reviews = list(s.scalars(select(rdb.Review)).all())
        hb_state = {k: rdb.get_state(s, k, "") for k in (hb.KEY_LAST, hb.KEY_DOWN_SINCE, hb.KEY_LAST_ALERT)}
        heartbeat = hb.status(hb_state, datetime.utcnow())
        calib = calibration(all_reviews)
        sizing = sorted(factors(all_reviews).items(), key=lambda kv: (-kv[1]["factor"], kv[0]))
        curve = account_curve(s.scalars(select(rdb.Snapshot).order_by(rdb.Snapshot.id.asc())).all())
        from src.rumor.earned import earned_risk
        earned = earned_risk(all_reviews, cfg.rails.risk_per_bet_pct)
        from pathlib import Path as _Path
        from src.rumor import exchange as _xchg
        colleague = _xchg.read(str(_Path(cfg.exchange_dir) / _xchg.SCOTTISH_FILE))
    nlv = last.nlv if last else float(state.get("cash") or cfg.paper_capital)
    start_nlv = first.nlv if first else cfg.paper_capital
    day0 = float(state.get("day_start_nlv") or 0) or nlv
    today_et = datetime.utcnow().strftime("%Y-%m-%d")
    closed_today = [b for b in closed if b.exit_time and b.exit_time >= datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5)]
    return {
        "cfg": cfg, "armed": cfg.armed, "last": last, "nlv": nlv, "start_nlv": start_nlv, "day0": day0,
        "ret_total": (nlv / start_nlv - 1) if start_nlv else 0.0, "ret_day": (nlv / day0 - 1) if day0 else 0.0,
        "perf": perf_series(pts, start_nlv=float(cfg.paper_capital) if cfg.dry_run else None),
        "exec": {"mode": rdb.get_state(s, "exec_mode", "paper") or "paper", "nlv": float(rdb.get_state(s, "broker_nlv", "0") or 0),
                 "cash": float(rdb.get_state(s, "broker_cash", "0") or 0), "account": rdb.get_state(s, "broker_account", "") or cfg.account,
                 "mismatch": rdb.get_state(s, "reconcile_last", "")}, "open_bets": open_bets, "closed": closed[:60], "n_closed": len(closed),
        "pnl_total": sum(b.pnl for b in closed), "fees_total": sum(b.fees for b in closed),
        "wins": sum(1 for b in closed if b.pnl > 0), "pnl_today": sum(b.pnl for b in closed_today), "n_today": len(closed_today),
        "signals": signals, "n_signals_total": n_signals_total, "n_signals_24h": n_signals_24h,
        "by_class": class_table(closed), "stats": stats, "journal": journal, "state": state, "strategies": strategies,
        "halted_today": state.get("halt_day") == today_et, "now": datetime.utcnow(),
        "reviews": reviews, "calibration": calib, "sizing": sizing, "heartbeat": heartbeat, "curve": curve, "book": book, "earned": earned, "colleague": colleague,
    }


@router.get("/rumor", response_class=HTMLResponse)
async def rumor_page(request: Request):
    try:
        data = _page_data()
    except Exception as e:
        log.error("rumor_page_failed", error=str(e))
        cfg = get_rumor_config()
        data = {"error": str(e), "cfg": cfg, "armed": cfg.armed, "last": None, "nlv": 0, "start_nlv": 0, "day0": 0, "ret_total": 0, "ret_day": 0,
                "perf": {"labels": [], "actual": []}, "open_bets": [], "closed": [], "n_closed": 0, "pnl_total": 0, "fees_total": 0, "wins": 0,
                "pnl_today": 0, "n_today": 0, "signals": [], "n_signals_total": 0, "n_signals_24h": 0, "by_class": [], "stats": [], "journal": [], "strategies": [],
                "state": {}, "halted_today": False, "now": datetime.utcnow(),
                "reviews": [], "calibration": {"n": 0}, "sizing": [], "heartbeat": {"alive": False, "gateway_connected": False, "down_min": 0, "heartbeat_age_min": None, "last_heartbeat": None}, "curve": None, "book": None, "earned": None, "colleague": None}
    return templates.TemplateResponse("rumor.html", {"request": request, **data})


@router.get("/rumor/api/status")
async def rumor_status():
    try:
        d = _page_data()
        return JSONResponse({"armed": d["armed"], "dry_run": d["cfg"].dry_run, "nlv": d["nlv"], "ret_total": d["ret_total"], "open_bets": len(d["open_bets"]),
                             "closed": d["n_closed"], "pnl_total": d["pnl_total"], "signals_24h": d["n_signals_24h"],
                             "paused": d["state"].get("paused") == "1", "last_snapshot": d["last"].ts.isoformat() if d["last"] else None})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _set(key: str, value: str, note: str):
    cfg = get_rumor_config()
    rdb.get_rum_engine(cfg.db_path)
    with rdb.rum_session() as s:
        rdb.set_state(s, key, value)
        rdb.journal(s, "control", note)


@router.post("/rumor/pause")
async def rumor_pause():
    _set("paused", "1", "paused by Rain on /rumor (no new bets; exits and the close still run)")
    return RedirectResponse("/rumor", status_code=303)


@router.post("/rumor/resume")
async def rumor_resume():
    _set("paused", "0", "resumed by Rain on /rumor")
    return RedirectResponse("/rumor", status_code=303)


@router.post("/rumor/flatten")
async def rumor_flatten():
    _set("request_flatten", "1", "flatten requested by Rain on /rumor (runs within 15 s)")
    return RedirectResponse("/rumor", status_code=303)
