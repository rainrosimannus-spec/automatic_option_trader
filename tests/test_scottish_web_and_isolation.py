"""The /scottish page renders and its controls write State; the Scottish code stays isolated from the
options side; the deploy scripts cannot kill the Scottish process by accident."""
import inspect
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path, monkeypatch):
    from src.scottish import db as sdb
    sdb.reset_engine_for_tests(str(tmp_path / "scot.db"))
    from src.web.app import create_app
    from fastapi.testclient import TestClient
    app = create_app()
    yield TestClient(app)
    sdb.reset_engine_for_tests(str(tmp_path / "scot2.db"))


def test_page_renders_empty_and_with_rows(client):
    r = client.get("/scottish")
    # armed/disarmed follows the live settings.yaml (armed since 2026-12-09) — accept either
    assert r.status_code == 200 and "Scottish Looser" in r.text and re.search(r">(armed|disarmed)", r.text)
    from src.scottish import db as sdb
    with sdb.scot_session() as s:
        s.add(sdb.Snapshot(nlv=10_000, account_state="ok", positions_json='[{"key":"SPY","quantity":5,"mark":600,"avg_cost":590}]'))
        s.add(sdb.Decision(trigger="scheduled", status="executed", thesis="buy SPY", regime="calm",
                           rails_json='[{"order":"SPY","action":"BUY","qty":5,"ok":true,"reason":"ok","worst_case":1500}]'))
        s.add(sdb.Order(symbol="SPY", action="BUY", quantity=5, limit_price=600.0, status="filled", filled_qty=5, fill_price=600.0))
        s.add(sdb.Rule(contract_key="SPY", kind="stop_below", level=570.0, note="wrong"))
    r = client.get("/scottish")
    assert r.status_code == 200 and "buy SPY" in r.text and "stop_below" in r.text and "600.00" in r.text
    assert client.get("/scottish/api/status").json()["nlv"] == 10_000


def test_controls_write_state(client):
    from src.scottish import db as sdb
    assert client.post("/scottish/pause", follow_redirects=False).status_code == 303
    assert client.post("/scottish/decide", follow_redirects=False).status_code == 303
    with sdb.scot_session() as s:
        assert sdb.get_state(s, "paused") == "1" and sdb.get_state(s, "request_decision") == "1"
    client.post("/scottish/resume", follow_redirects=False)
    with sdb.scot_session() as s:
        s.add(sdb.Snapshot(nlv=7_000)); sdb.set_state(s, "halted", "1"); sdb.set_state(s, "peak_nlv", "12000")
    client.post("/scottish/rearm", follow_redirects=False)
    with sdb.scot_session() as s:
        assert sdb.get_state(s, "paused") == "0" and sdb.get_state(s, "halted") == "0" and sdb.get_float(s, "peak_nlv") == 7_000


def test_nav_has_the_link_and_options_dashboard_does_not_know_scottish():
    base = (ROOT / "src/web/templates/base.html").read_text()
    assert base.count('href="/scottish"') == 2
    for f in ("src/web/templates/dashboard.html", "src/web/routes/dashboard.py", "src/strategy/wheel.py",
              "src/strategy/index_puts.py", "src/scheduler/jobs.py", "src/main.py", "src/broker/orders.py"):
        assert "scottish" not in (ROOT / f).read_text().lower(), f


def test_scottish_imports_nothing_from_the_options_side():
    forbidden = re.compile(r"^\s*(from|import)\s+src\.(strategy|scheduler|broker\.connection|broker\.orders|broker\.account|broker\.market_data|core\.database|core\.models|marswalk|portfolio)")
    for f in (ROOT / "src/scottish").glob("*.py"):
        for i, line in enumerate(f.read_text().splitlines(), 1):
            assert not forbidden.match(line), f"{f.name}:{i}: {line.strip()}"
    route = (ROOT / "src/web/routes/scottish.py").read_text()
    assert "src.core.database" not in route and "options.db" not in route


def test_own_tables_and_own_file():
    from src.scottish import db as sdb
    names = set(sdb.ScotBase.metadata.tables)
    assert names == {"scot_state", "scot_snapshots", "scot_decisions", "scot_orders", "scot_rules", "scot_journal",
                     "scot_reviews", "scot_principles", "scot_playbook", "scot_experiments"}   # 2026-12-20 feedback loop + stages 3–4
    from src.core.models import Base
    assert not (names & set(Base.metadata.tables))
    from src.scottish.config import ScottishConfig
    assert ScottishConfig().db_path not in ("data/options.db", "data/trades.db")


def test_deploy_scripts_do_not_kill_the_scottish_process():
    ra = (ROOT / "deploy/restart-all.sh").read_text()
    assert 'pkill -f "automatic_option_trader.*python"' not in ra and 'pkill -f "python.*automatic_option_trader"' not in ra
    wd = (ROOT / "deploy/watchdog-trader.sh").read_text()
    assert "src.scottish.main" in wd and "tmux new-session -d -s scottish" in wd
    rs = (ROOT / "deploy/restart-scottish.sh").read_text()
    assert "src.scottish.main" in rs and "kill-session -t trader" not in rs and "src.main" not in rs.replace("src.scottish.main", "")
    assert "scottish-console.log" in (ROOT / "deploy/console-logrotate.conf").read_text()
    gi = (ROOT / ".gitignore").read_text()
    assert "data/scottish.db" in gi and "logs/scottish" in gi


def test_logger_takes_a_file_name():
    from src.core.logger import setup_logging
    assert "log_file" in inspect.signature(setup_logging).parameters
    assert inspect.signature(setup_logging).parameters["log_file"].default == "trader.log"


def test_perf_series_is_the_dashboard_style_return_chart():
    """2026-12-07 (Rain): return-% chart on /scottish like the options dashboard — one point per UTC
    day (the day's last snapshot), 12%/yr target, the −40% HALT rail as a return.
    2026-12-12 (Rain, after the /rumor chart): the series starts at 0% on the FIRST SNAPSHOT (the
    funding), so a move inside the first day is drawn instead of being absorbed into the base."""
    from datetime import datetime
    from src.web.routes.scottish import perf_series
    pts = [(datetime(2027, 1, 4, 15, 0), 10000.0), (datetime(2027, 1, 4, 20, 0), 10100.0),   # same day → last wins
           (datetime(2027, 1, 5, 20, 0), 10300.0), (datetime(2027, 1, 7, 20, 0), 9900.0),
           (datetime(2027, 1, 8, 20, 0), 0.0)]                                                 # zero NLV row dropped
    p = perf_series(pts, target_annual=0.12, peak_nlv=10300.0, halt_pct=0.40)
    assert p["labels"] == ["start", "2027-01-04", "2027-01-05", "2027-01-07"]
    assert p["actual"] == [0.0, 1.0, 3.0, -1.0]                                 # base = 10,000 at the first snapshot
    assert p["target"][:2] == [0.0, 0.0] and 0.08 <= p["target"][3] <= 0.10    # 3 days of 12%/yr ≈ +0.093% (rounded to 2 dp)
    assert p["halt"] == round((10300 * 0.6 / 10000 - 1) * 100, 2)
    assert p["start"] == "2027-01-04 15:00" and p["start_nlv"] == 10000.0
    assert perf_series([]) == {"labels": [], "actual": [], "target": [], "halt": None, "spy": [], "start": None, "start_nlv": None}
    assert p["spy"] == []                                                      # two-tuples → no benchmark line
    # 2026-12-10: SPY line from the first day that recorded a level, as a return % (None where no level)
    pts3 = [(datetime(2027, 1, 4, 20, 0), 10000.0, 0.0), (datetime(2027, 1, 5, 20, 0), 10100.0, 700.0),
            (datetime(2027, 1, 6, 20, 0), 10200.0, 707.0)]
    assert perf_series(pts3)["spy"] == [None, None, 0.0, 1.0]



def test_scottish_page_renders_the_perf_chart_block():
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "src/web/templates/scottish.html").read_text()
    assert 'id="scottishPerfChart"' in t and "Return % vs 12% annual target" in t and "HALT rail" in t
