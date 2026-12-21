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


def perf_series(points, *, target_annual: float = 0.12, peak_nlv: float = 0.0, halt_pct: float = 0.0) -> dict:
    """Return-% chart like the options dashboard's (Rain 2026-12-07: "build a graph for Scottish looser
    return, too, similar to current options live account"). `points` = (ts, nlv[, spy]) ascending.
    The first point is the START itself (the first snapshot = the funding, 0%, labelled "start"), then
    one point per UTC day at the day's LAST snapshot — so a move inside the first day is drawn, not
    hidden in the base (Rain 2026-12-12, after the /rumor chart drew a loss as a rising line).
    actual = NLV / first-snapshot NLV − 1 in %; target = 12%/yr compounded daily from the start day;
    halt = where the sticky −halt_pct-from-peak rail sits, as a return.
    No deposit adjustment: the account is funded once — a later top-up needs a new baseline."""
    by_day: dict[str, float] = {}
    spy_day: dict[str, float] = {}
    first_ts, base = None, 0.0
    for row in points:
        ts, nlv = row[0], row[1]
        spy = float(row[2] or 0.0) if len(row) > 2 else 0.0
        if nlv and nlv > 0:
            if first_ts is None:
                first_ts, base = ts, float(nlv)
            by_day[ts.strftime("%Y-%m-%d")] = float(nlv)
            if spy > 0:
                spy_day[ts.strftime("%Y-%m-%d")] = spy
    days = sorted(by_day)
    if not days or not base:
        return {"labels": [], "actual": [], "target": [], "halt": None, "spy": [], "start": None, "start_nlv": None}
    d0 = datetime.strptime(days[0], "%Y-%m-%d")
    daily = (1.0 + target_annual) ** (1.0 / 365.0) - 1.0
    labels, actual, target, spy_ret = ["start"], [0.0], [0.0], [None]
    spy_base = next((spy_day[d] for d in days if d in spy_day), None)     # SPY line starts where the level was first recorded
    for d in days:
        n = (datetime.strptime(d, "%Y-%m-%d") - d0).days
        labels.append(d)
        actual.append(round((by_day[d] / base - 1.0) * 100.0, 2))
        target.append(round(((1.0 + daily) ** n - 1.0) * 100.0, 2))
        spy_ret.append(round((spy_day[d] / spy_base - 1.0) * 100.0, 2) if (spy_base and d in spy_day) else None)
    halt = round((float(peak_nlv) * (1.0 - float(halt_pct)) / base - 1.0) * 100.0, 2) if (peak_nlv and halt_pct) else None
    return {"labels": labels, "actual": actual, "target": target, "halt": halt,
            "spy": spy_ret if any(v is not None for v in spy_ret) else [],
            "start": first_ts.strftime("%Y-%m-%d %H:%M"), "start_nlv": base}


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
        all_pts = list(s.execute(select(sdb.Snapshot.ts, sdb.Snapshot.nlv, sdb.Snapshot.spy).order_by(sdb.Snapshot.id.asc())).all())
        all_fills = list(s.scalars(select(sdb.Order).where(sdb.Order.status.in_(("filled", "partial")))).all())
        all_decisions = list(s.execute(select(sdb.Decision.id, sdb.Decision.tactic)).all())
        all_snaps = list(s.execute(select(sdb.Snapshot.ts, sdb.Snapshot.nlv, sdb.Snapshot.spy, sdb.Snapshot.delta_usd).order_by(sdb.Snapshot.id.asc())).all())
        # 2026-12-20 feedback loop + heartbeat
        reviews = list(s.scalars(select(sdb.Review).order_by(sdb.Review.id.desc()).limit(30)).all())
        all_reviews = list(s.scalars(select(sdb.Review)).all())
        principles = sdb.active_principles(s)
        playbook = sdb.current_playbook(s)
        experiments = s.query(sdb.Experiment).order_by(sdb.Experiment.id.desc()).limit(8).all()
        knob_over = sdb.knob_overrides(s)
        earned_pct = float(sdb.get_state(s, "earned_rail_pct", "") or cfg.rails.per_position_max_loss_pct)
        hb_state = {k: sdb.get_state(s, k, "") for k in ("last_heartbeat", "gateway_down_since", "gateway_alert_at")}
        review_theses = {d.id: d for d in s.query(sdb.Decision).filter(sdb.Decision.id.in_([r.decision_id for r in reviews])).all()} if reviews else {}
    from src.scottish import heartbeat as hb
    from src.scottish.review import calibration, account_curve
    from src.scottish import credibility as cred
    from src.scottish.brain import TACTICS
    series = [{"t": sn.ts.strftime("%m-%d %H:%M"), "nlv": sn.nlv} for sn in reversed(snaps)]
    dec_rows = []
    for d in decisions:
        dec_rows.append({"d": d, "plan": _j(d.plan_json, {}), "rails": _j(d.rails_json, []), "transcript": _j(d.transcript_json, [])})
    nlv = last.nlv if last else 0.0
    peak = float(state["peak_nlv"] or 0) or nlv
    day0 = float(state["day_start_nlv"] or 0) or nlv
    start_nlv = first.nlv if first else nlv
    perf = perf_series(all_pts, peak_nlv=peak, halt_pct=cfg.rails.drawdown_halt_pct)
    fills = [o for o in orders if o.status in ("filled", "partial")]
    realized_comm = sum(o.commission for o in fills)
    from types import SimpleNamespace as _NS
    from src.scottish.scorecard import realized_by_tactic, vs_spy
    scorecard = realized_by_tactic(all_fills, [_NS(id=i, tactic=t) for i, t in all_decisions])
    bench = vs_spy([_NS(ts=t, nlv=n, spy=sp, delta_usd=du) for t, n, sp, du in all_snaps])
    return {
        "cfg": cfg, "armed": cfg.armed, "last": last, "positions": _j(last.positions_json, []) if last else [],
        "series": series, "perf": perf, "decisions": dec_rows, "orders": orders, "rules": rules, "journal": journal, "state": state,
        "nlv": nlv, "peak": peak, "day0": day0, "start_nlv": start_nlv,
        "ret_total": (nlv / start_nlv - 1) if start_nlv else 0.0,
        "dd_peak": (nlv / peak - 1) if peak else 0.0, "dd_day": (nlv / day0 - 1) if day0 else 0.0,
        "halt_line": peak * (1 - cfg.rails.drawdown_halt_pct), "day_halt_line": day0 * (1 - cfg.rails.daily_loss_halt_pct),
        "per_pos_cap": nlv * earned_pct, "earned_pct": earned_pct, "playbook": playbook, "experiments": experiments, "knob_over": knob_over, "commissions": realized_comm,
        "tokens_in": sum(d.input_tokens for d in decisions), "tokens_out": sum(d.output_tokens for d in decisions),
        "scorecard": sorted(scorecard.items(), key=lambda kv: -kv[1]["pnl"]), "bench": bench,
        "reviews": [(r, review_theses.get(r.decision_id)) for r in reviews], "calibration": calibration(all_reviews),
        "principles": principles, "heartbeat": hb.status(hb_state, datetime.utcnow()),
        "sizing": sorted(((t, f) for t, f in cred.factors(all_reviews, TACTICS).items()), key=lambda kv: (-kv[1]["factor"], kv[0])),
        "curve": account_curve([_NS(ts=t, nlv=n) for t, n, _sp, _du in all_snaps]),
        "now": datetime.utcnow(),
    }


@router.get("/scottish", response_class=HTMLResponse)
async def scottish_page(request: Request):
    try:
        data = _page_data()
    except Exception as e:
        log.error("scottish_page_failed", error=str(e))
        data = {"error": str(e), "cfg": get_scottish_config(), "armed": False, "last": None, "positions": [], "series": [],
                "perf": {"labels": [], "actual": [], "target": [], "halt": None},
                "decisions": [], "orders": [], "rules": [], "journal": [], "state": {}, "nlv": 0, "peak": 0, "day0": 0,
                "start_nlv": 0, "ret_total": 0, "dd_peak": 0, "dd_day": 0, "halt_line": 0, "day_halt_line": 0,
                "per_pos_cap": 0, "earned_pct": 0.20, "playbook": None, "experiments": [], "knob_over": {}, "commissions": 0, "tokens_in": 0, "tokens_out": 0, "now": datetime.utcnow(),
                "reviews": [], "calibration": {"n": 0}, "principles": [], "heartbeat": {"alive": False, "gateway_connected": False, "down_min": 0}, "sizing": [],
                "curve": None}
    return templates.TemplateResponse("scottish.html", {"request": request, **data})


@router.get("/scottish/api/status")
async def scottish_status():
    try:
        d = _page_data()
        return JSONResponse({"armed": d["armed"], "nlv": d["nlv"], "peak": d["peak"], "dd_peak": d["dd_peak"], "dd_day": d["dd_day"],
                             "heartbeat": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d["heartbeat"].items()},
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
