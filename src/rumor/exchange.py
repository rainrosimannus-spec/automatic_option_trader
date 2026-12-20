"""Stage 4 — cross-trader exchange (2026-12-20). Each trader WRITES a small JSON summary of itself and READS the other's.
File-based on purpose: Scottish and Rumor never import each other. What is read is a colleague's record, shown to the
trader as information — never an instruction, and never a sizing input for the rule-based Rumor."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

SCOTTISH_FILE = "scottish_exchange.json"
RUMOR_FILE = "rumor_exchange.json"


def write(path: str, payload: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {**payload, "as_of": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, default=str, indent=1))
    os.replace(tmp, p)


def read(path: str, max_age_hours: float = 72.0) -> Optional[dict]:
    try:
        d = json.loads(Path(path).read_text())
        as_of = datetime.strptime(d.get("as_of", ""), "%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None
    if (datetime.utcnow() - as_of).total_seconds() > max_age_hours * 3600:
        return None
    d["age_hours"] = round((datetime.utcnow() - as_of).total_seconds() / 3600, 1)
    return d
