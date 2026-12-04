"""
Trade history view.
"""
from __future__ import annotations

from fastapi import APIRouter, Request, Query
from fastapi.responses import HTMLResponse, RedirectResponse

from src.web.template_engine import templates
from src.core.database import get_db
from src.core.models import Trade, Position

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def list_trades(request: Request, limit: int = Query(100, ge=1, le=1000)):
    with get_db() as db:
        trade_list = (
            db.query(Trade)
            .order_by(Trade.created_at.desc())
            .limit(limit)
            .all()
        )
        # 2026-12-04 (Rain): the XSP wing BUYs rendered as "Buy Put (Close)" and read like buybacks of
        # the previous day's puts. Key the index sleeve's legs so the page can label them.
        wing_keys = {(p.symbol, p.strike, p.expiry) for p in
                     db.query(Position).filter(Position.position_type == "index_put_wing").all()}
        index_keys = {(p.symbol, p.strike, p.expiry) for p in
                      db.query(Position).filter(Position.position_type == "index_put").all()}
    return templates.TemplateResponse("trades.html", {
        "request": request,
        "trades": trade_list,
        "wing_keys": wing_keys,
        "index_keys": index_keys,
    })


@router.post("/sync")
def sync_trades():
    """Manually trigger IBKR trade + position sync — fires in background, returns immediately."""
    import threading
    def _run_sync():
        try:
            from src.broker.trade_sync import sync_ibkr_trades, sync_ibkr_positions
            sync_ibkr_trades()
            sync_ibkr_positions()
        except Exception:
            import traceback
            traceback.print_exc()
    threading.Thread(target=_run_sync, daemon=True).start()
    return RedirectResponse(url="/trades", status_code=303)
