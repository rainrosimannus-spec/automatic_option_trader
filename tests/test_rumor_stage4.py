"""Stage 4 for Rumor (2026-12-20): the file exchange with Scottish — written from its own record, read for the digest and the page."""
import json
from datetime import datetime

from src.rumor import db as rdb
from src.rumor import exchange as xchg
from src.rumor.config import RumorConfig
from test_rumor import fresh_db  # noqa: F401


def test_exchange_roundtrip_and_staleness(tmp_path):
    p = str(tmp_path / xchg.RUMOR_FILE)
    xchg.write(p, {"trader": "rumor", "calibration": {"n": 3}})
    d = xchg.read(p)
    assert d["trader"] == "rumor" and d["calibration"]["n"] == 3 and d["age_hours"] == 0.0
    raw = json.loads(open(p).read()); raw["as_of"] = "2026-01-01T00:00:00Z"; open(p, "w").write(json.dumps(raw))
    assert xchg.read(p) is None and xchg.read(str(tmp_path / "missing.json")) is None
    assert not (tmp_path / "rumor_exchange.tmp").exists()


def test_page_shows_the_colleague_when_fresh(fresh_db, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.web.app import create_app
    import src.web.routes.rumor as route
    cfg = RumorConfig(exchange_dir=str(tmp_path))
    monkeypatch.setattr(route, "get_rumor_config", lambda: cfg)
    client = TestClient(create_app())
    assert "Colleague — Scottish" not in client.get("/rumor").text
    xchg.write(str(tmp_path / xchg.SCOTTISH_FILE), {"trader": "scottish", "calibration": {"n": 4, "thesis_right_pct": 75.0},
                                                      "latest_view": {"underlying": "SPY", "direction": "up", "horizon_days": 3, "confidence": 0.6}, "earned_rail_pct": "0.2000"})
    body = client.get("/rumor").text
    assert "Colleague — Scottish: 4 reviews, thesis right 75.0%" in body and "SPY up over 3 d at 0.6" in body and "information, not a signal" in body


def test_new_modules_respect_isolation():
    import ast, re
    banned = re.compile(r"^src\.(strategy|scheduler|broker\.(connection|orders|account|market_data)|core\.(database|models)|marswalk|portfolio|scottish)")
    for mod in ("src/rumor/exchange.py", "src/rumor/earned.py"):
        for node in ast.walk(ast.parse(open(mod).read())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            assert not any(banned.match(n) for n in names), (mod, names)
    # and Scottish never imports Rumor either: the exchange is file-based both ways
    for mod in ("src/scottish/exchange.py", "src/scottish/experiments.py", "src/scottish/session.py"):
        assert "src.rumor" not in open(mod).read()
