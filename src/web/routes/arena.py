"""/arena — the competition scoreboard (2026-12-11). Reads arena.db only; the funding ledger is hand-entered
by Rain when he moves money between the accounts."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from src.arena import service
from src.arena.config import get_arena_config
from src.core.logger import get_logger
from src.web.template_engine import templates

log = get_logger(__name__)
router = APIRouter()


@router.get("/arena", response_class=HTMLResponse)
async def arena_page(request: Request):
    data = service.page_data(get_arena_config())
    return templates.TemplateResponse("arena.html", {"request": request, **data})


@router.get("/arena/api/standings")
async def arena_standings():
    d = service.page_data(get_arena_config())
    return JSONResponse({"started": d["started"], "start": d["start"].isoformat(), "standings": d["standings"],
                         "months": [{"key": m.key, "closed": m.closed, "winner": m.winner, "prize": m.prize,
                                     "lines": {c: {"ret_pct": ln.ret_pct, "max_dd_pct": ln.max_dd_pct, "eligible": ln.eligible,
                                                   "reason": ln.reason, "repay_due": ln.repay_due} for c, ln in m.lines.items()}}
                                    for m in d["months"]]})


@router.post("/arena/snapshot")
async def arena_snapshot_now():
    try:
        n = service.take_snapshots(get_arena_config())
        log.info("arena_snapshot_manual", n=n)
    except Exception as e:
        log.warning("arena_snapshot_manual_failed", error=str(e))
    return RedirectResponse("/arena", status_code=303)


@router.post("/arena/flow")
async def arena_add_flow(day: str = Form(...), contestant: str = Form(...), kind: str = Form(...),
                         amount: float = Form(...), note: str = Form("")):
    cfg = get_arena_config()
    if contestant in cfg.contestants:
        try:
            service.add_flow(day or date.today().isoformat(), contestant, kind, amount, note)
            log.info("arena_flow_added", day=day, contestant=contestant, kind=kind, amount=amount)
        except Exception as e:
            log.warning("arena_flow_rejected", error=str(e))
    return RedirectResponse("/arena", status_code=303)
