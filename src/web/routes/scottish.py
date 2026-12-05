"""/scottish — the Scottish Looser's own page. Reads data/scottish.db only; never the options
ledger. Controls write State rows the agent process polls (pause / resume / re-arm / decide now).
Nothing on this page is shown on the options dashboard and vice versa."""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select

from src.core.logger import get_logger
from src.scottish import db as sdb
from src.scottish.config import get_scottish_config
from src.web.template_engine import templates

log = get_logger(__name__)
router = APIRouter()


def _j(s: str, default):
    try:
        return json.loads(s) if s else default
    except Exception:
        return default


def _page_data() -> dict:
    cfg = get_scottish_config()
    sdb.get_scot_engine(cfg.db_path)
    with sdb.scot_session() as s:
        snaps = list(s.scalars(select(sdb.Snapshot).order_by(sdb.Snapshot.id.desc()).limit(400)).all())
        last = snaps[0] if snaps else None
        decisions = list(s.scalars(select(sdb.Decision).order_by(sdb.Decision.id.desc()).limit(12)).all())
        orders = list(s.scalars(select(sdb.Order).order_by(sdb.Order.id.desc()).limit(40)).all())
        rules = sdb.active_rules(s)
        journal = list(s.scalars(select(sdb.Journal).order_by(sdb.Journal.id.desc()).limit(60)).all())
        state = {k: sdb.get_state(s, k) for k in ("halted", "paused", "peak_nlv", "day_start_nlv", "day_start_date", "request_decision")}
        first = s.scalars(select(sdb.Snapshot).order_by(sdb.Snapshot.id.asc()).limit(1)).first()
    series = [{"t": sn.ts.strftime("%m-%d %H:%M"), "nlv": sn.nlv} for sn in reversed(snaps)]
    dec_rows = []
    for d in decisions:
        dec_rows.append({"d": d, "plan": _j(d.plan_json, {}), "rails": _j(d.rails_json, []), "transcript": _j(d.transcript_json, [])})
    nlv = last.nlv if last else 0.0
    peak = float(state["peak_nlv"] or 0) or nlv
    day0 = float(state["day_start_nlv"] or 0) or nlv
    start_nlv = first.nlv if first else nlv
    fills = [o for o in orders if o.status in ("filled", "partial")]
    realized_comm = sum(o.commission for o in fills)
    return {
        "cfg": cfg, "armed": cfg.armed, "last": last, "positions": _j(last.positions_json, []) if last else [],
        "series": series, "decisions": dec_rows, "orders": orders, "rules": rules, "journal": journal, "state": state,
        "nlv": nlv, "peak": peak, "day0": day0, "start_nlv": start_nlv,
        "ret_total": (nlv / start_nlv - 1) if start_nlv else 0.0,
        "dd_peak": (nlv / peak - 1) if peak else 0.0, "dd_day": (nlv / day0 - 1) if day0 else 0.0,
        "halt_line": peak * (1 - cfg.rails.drawdown_halt_pct), "day_halt_line": day0 * (1 - cfg.rails.daily_loss_halt_pct),
        "per_pos_cap": nlv * cfg.rails.per_position_max_loss_pct, "commissions": realized_comm,
        "tokens_in": sum(d.input_tokens for d in decisions), "tokens_out": sum(d.output_tokens for d in decisions),
        "now": datetime.utcnow(),
    }


@router.get("/scottish", response_class=HTMLResponse)
async def scottish_page(request: Request):
    try:
        data = _page_data()
    except Exception as e:
        log.error("scottish_page_failed", error=str(e))
        data = {"error": str(e), "cfg": get_scottish_config(), "armed": False, "last": None, "positions": [], "series": [],
                "decisions": [], "orders": [], "rules": [], "journal": [], "state": {}, "nlv": 0, "peak": 0, "day0": 0,
                "start_nlv": 0, "ret_total": 0, "dd_peak": 0, "dd_day": 0, "halt_line": 0, "day_halt_line": 0,
                "per_pos_cap": 0, "commissions": 0, "tokens_in": 0, "tokens_out": 0, "now": datetime.utcnow()}
    return templates.TemplateResponse("scottish.html", {"request": request, **data})


@router.get("/scottish/api/status")
async def scottish_status():
    try:
        d = _page_data()
        return JSONResponse({"armed": d["armed"], "nlv": d["nlv"], "peak": d["peak"], "dd_peak": d["dd_peak"], "dd_day": d["dd_day"],
                             "state": d["last"].account_state if d["last"] else "n/a", "halted": d["state"].get("halted") == "1",
                             "paused": d["state"].get("paused") == "1", "last_snapshot": d["last"].ts.isoformat() if d["last"] else None})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _set(key: str, value: str, note: str):
    cfg = get_scottish_config()
    sdb.get_scot_engine(cfg.db_path)
    with sdb.scot_session() as s:
        sdb.set_state(s, key, value)
        sdb.journal(s, "control", note)


@router.post("/scottish/pause")
async def scottish_pause():
    _set("paused", "1", "paused by Rain on /scottish (closing orders and rules still run)")
    return RedirectResponse("/scottish", status_code=303)


@router.post("/scottish/resume")
async def scottish_resume():
    _set("paused", "0", "resumed by Rain on /scottish")
    return RedirectResponse("/scottish", status_code=303)


@router.post("/scottish/rearm")
async def scottish_rearm():
    """Clears the 40% halt. The peak is reset to the current NLV so the rail measures from here."""
    cfg = get_scottish_config()
    sdb.get_scot_engine(cfg.db_path)
    with sdb.scot_session() as s:
        last = s.scalars(select(sdb.Snapshot).order_by(sdb.Snapshot.id.desc()).limit(1)).first()
        sdb.set_state(s, "halted", "0")
        if last is not None and last.nlv > 0:
            sdb.set_state(s, "peak_nlv", last.nlv)
        sdb.journal(s, "control", f"re-armed by Rain on /scottish; peak reset to {last.nlv if last else 'n/a'}")
    return RedirectResponse("/scottish", status_code=303)


@router.post("/scottish/decide")
async def scottish_decide():
    _set("request_decision", "1", "decision requested by Rain on /scottish (runs within 30 s in regular hours)")
    return RedirectResponse("/scottish", status_code=303)
