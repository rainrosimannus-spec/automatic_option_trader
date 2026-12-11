#!/usr/bin/env python3
"""Run ONE Scottish Looser decision by hand. Default is a DRY session: the brain researches and
hands in a plan, the rails judge it, everything is written to data/scottish.db and shown on
/scottish — but no order is sent. `--live` sends what the rails pass (only with the account armed).
Run: .venv/bin/python scripts/scottish_session.py [--live] [--brief-only]"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.config import get_settings
from src.core.logger import setup_logging
from src.scottish import db as sdb
from src.scottish.broker import ScottishBroker
from src.scottish.config import account_clash
from src.scottish.session import ScottishSession


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="send the rail-approved orders (default: dry)")
    ap.add_argument("--brief-only", action="store_true", help="print the briefing the trader would see and stop")
    ap.add_argument("--model", default=None, help="model for this session (default scottish.model; e.g. claude-fable-5-2)")
    a = ap.parse_args()
    s = get_settings()
    cfg = s.scottish
    setup_logging("INFO", log_file="scottish-manual.log")
    if account_clash(cfg, s.ibkr.account):
        print("FATAL: scottish.account equals the options account"); return 3
    if not cfg.account:
        print("scottish.account is empty — the brain can still be exercised, but nothing can be sent"); 
    sdb.get_scot_engine(cfg.db_path)
    b = ScottishBroker(cfg.model_copy(update={"client_id": cfg.probe_client_id}))  # never client 21: that kicks the live process off the gateway
    b.connect(max_retries=1)
    sess = ScottishSession(cfg, b, alerts=None)
    if a.brief_only:
        text, ctx, brief = sess.build_briefing("manual")
        print(text); b.disconnect(); return 0
    if a.live and not cfg.armed:
        print("--live refused: scottish.enabled false or account empty"); b.disconnect(); return 2
    did = sess.decide("manual", dry=not a.live, model=a.model)
    with sdb.scot_session() as db:
        d = db.get(sdb.Decision, did)
        print(f"decision #{did}: {d.status} · {d.tool_calls} tool calls · {d.input_tokens}/{d.output_tokens} tokens · {d.seconds}s · served by {d.served_by}")
        print("regime:", d.regime); print("thesis:", d.thesis); 
        if d.error: print("error:", d.error)
        for v in json.loads(d.rails_json or "[]"):
            print(f"  {'OK  ' if v['ok'] else 'VETO'} {v['action']} {v['qty']} {v['order']}  worst {v['worst_case']:.0f}  {v['reason']}")
    b.disconnect()
    print("see /scottish for the full session")
    return 0


if __name__ == "__main__":
    sys.exit(main())
