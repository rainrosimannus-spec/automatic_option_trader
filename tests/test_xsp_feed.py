"""XSP quote feed for the second trader on this machine (Rain 2026-12-17): band, expiries, files
replaced whole (self-refreshing), job gating."""
import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from src.strategy import xsp_feed as xf


def test_band_is_ten_percent_under_the_index_up_to_the_index():
    strikes = [float(k) for k in range(600, 760)]
    band = xf.band_strikes(strikes, 696.4, 0.10)
    assert band[0] == 627.0 and band[-1] == 696.0 and len(band) == 70
    assert xf.band_strikes(strikes, 0.0, 0.10) == []


def test_feed_expiries_are_one_and_two_trading_days_out():
    exps = ["20261217", "20261218", "20261221", "20261222"]
    assert xf.feed_expiries(exps, date(2026, 12, 17), [1, 2]) == [("20261218", 1), ("20261221", 2)]
    assert xf.feed_expiries(exps, date(2026, 12, 18), [1, 2]) == [("20261221", 1), ("20261222", 2)]   # Friday → Mon, Tue
    assert xf.feed_expiries(["20261218"], date(2026, 12, 17), [1, 2]) == [("20261218", 1)]            # no second → one


def _payload(spot=696.4, bid=1.10):
    t = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
    return xf.build_payload("XSP", spot, t, 0.10,
                            [("20261218", 1, {690.0: (bid, bid + 0.1, t), 691.0: (None, None, None)}),
                             ("20261221", 2, {690.0: (bid + 1, bid + 1.2, t)})])


def test_publish_writes_json_and_sqlite_and_replaces_them_whole(tmp_path):
    xf.publish(_payload(), tmp_path)
    doc = json.loads((tmp_path / xf.JSON_NAME).read_text())
    assert doc["index"]["level"] == 696.4 and doc["band"] == {"low": 626.76, "high": 696.4, "pct": 0.10}
    assert [e["dte"] for e in doc["expiries"]] == [1, 2] and doc["expiries"][0]["puts"][1]["bid"] is None
    con = sqlite3.connect(str(tmp_path / xf.DB_NAME))
    assert con.execute("select count(*) from put_quotes").fetchone()[0] == 3
    assert con.execute("select level from index_level").fetchone()[0] == 696.4
    con.close()
    assert (tmp_path / xf.README_NAME).exists()
    assert oct((tmp_path / xf.JSON_NAME).stat().st_mode)[-3:] == "644"
    # self-refreshing: the second publish leaves ONLY the new snapshot behind
    xf.publish(_payload(spot=700.0, bid=0.5), tmp_path)
    doc2 = json.loads((tmp_path / xf.JSON_NAME).read_text())
    assert doc2["index"]["level"] == 700.0 and doc2["expiries"][0]["puts"][0]["bid"] == 0.5
    con = sqlite3.connect(str(tmp_path / xf.DB_NAME))
    assert con.execute("select count(*) from index_level").fetchone()[0] == 1
    assert con.execute("select count(*) from put_quotes").fetchone()[0] == 3
    con.close()
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_refresh_uses_cached_chain_and_publishes(tmp_path, monkeypatch):
    from types import SimpleNamespace as N
    import src.broker.market_data as md
    calls = {"params": 0, "ticks": []}
    monkeypatch.setattr(md, "_fmp_index_quote", lambda sym, max_age_secs=120.0: (696.4, datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)))
    monkeypatch.setattr(md, "get_index_spot_quote", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked IBKR for the level")))
    def params(sym, ex):
        calls["params"] += 1
        return (["20261217", "20261218", "20261221"], [float(k) for k in range(600, 760)], 1)
    monkeypatch.setattr(md, "get_index_option_params", params)
    def ticks(sym, exp, strikes, right, ex, tc, settle_secs):
        calls["ticks"].append((exp, len(strikes)))
        return {k: (1.0, 1.1, datetime.now(timezone.utc)) for k in strikes}
    monkeypatch.setattr(md, "get_index_option_chain_ticks", ticks)
    monkeypatch.setattr(xf, "ib_free", lambda timeout: True)
    cfg = N(symbol="XSP", exchange="CBOE", trading_class="XSP", band_pct=0.10, dtes=[1, 2], settle_secs=3.0,
            batch=45, dir=str(tmp_path), lock_wait_secs=0.5)
    feed = xf.XspQuoteFeed(cfg)
    p1 = feed.refresh(today=date(2026, 12, 17)); p2 = feed.refresh(today=date(2026, 12, 17))
    assert calls["params"] == 1                                      # chain looked up once per day
    assert calls["ticks"][:4] == [("20261218", 45), ("20261218", 25), ("20261221", 45), ("20261221", 25)]   # 70 strikes in bursts of 45
    assert p2["expiries"][0]["puts"][0]["strike"] == 627.0 and (tmp_path / xf.JSON_NAME).exists()


def test_job_skips_outside_the_session_and_when_the_dir_is_unwritable(monkeypatch, tmp_path):
    import src.scheduler.jobs as jobs
    from types import SimpleNamespace as N
    ran = []
    monkeypatch.setattr(jobs, "_ensure_event_loop", lambda: None)
    monkeypatch.setattr(jobs, "is_connected", lambda: True)
    cfg = N(enabled=True, dir=str(tmp_path / "feed"), interval_secs=60)
    monkeypatch.setattr("src.core.config.get_settings", lambda: N(xsp_feed=cfg))
    monkeypatch.setattr("src.strategy.index_puts.us_index_session_now", lambda **k: (False, "closed"))
    monkeypatch.setattr("src.strategy.xsp_feed.XspQuoteFeed", lambda c: N(refresh=lambda: ran.append(1)))
    jobs._xsp_feed_singleton = None
    jobs.job_xsp_feed()
    assert ran == []
    monkeypatch.setattr("src.strategy.index_puts.us_index_session_now", lambda **k: (True, "open"))
    jobs.job_xsp_feed()
    assert ran == [1]
    jobs._xsp_feed_singleton = None
    cfg.dir = "/proc/no-such-dir/xsp"
    jobs.job_xsp_feed()
    assert ran == [1]                                               # unwritable → skipped, logged once
    from src.core.config import XspFeedConfig
    assert XspFeedConfig().enabled and XspFeedConfig().dtes == [1, 2] and XspFeedConfig().band_pct == 0.10


def test_feed_yields_when_the_ib_lock_is_busy(tmp_path, monkeypatch):
    from types import SimpleNamespace as N
    import src.broker.market_data as md
    monkeypatch.setattr(md, "_fmp_index_quote", lambda *a, **k: None)
    monkeypatch.setattr(md, "get_index_spot_quote", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked IBKR")))
    monkeypatch.setattr(xf, "ib_free", lambda timeout: False)
    cfg = N(symbol="XSP", exchange="CBOE", trading_class="XSP", band_pct=0.10, dtes=[1, 2], settle_secs=3.0,
            batch=45, dir=str(tmp_path), lock_wait_secs=0.5)
    assert xf.XspQuoteFeed(cfg).refresh(today=date(2026, 12, 17)) is None
    assert not (tmp_path / xf.JSON_NAME).exists()
    # a real lock: free → True, held by another thread → False within the wait
    import threading
    from src.broker.connection import get_ib_lock
    monkeypatch.undo()
    assert xf.ib_free(0.1) is True
    lk = get_ib_lock(); taken = threading.Event(); release = threading.Event()
    def holder():
        lk.acquire(); taken.set(); release.wait(2); lk.release()
    th = threading.Thread(target=holder); th.start(); taken.wait(1)
    try:
        assert xf.ib_free(0.1) is False
    finally:
        release.set(); th.join()


def test_feed_is_quiet_after_scan_times_but_the_scan_publishes_itself(monkeypatch, tmp_path):
    import src.scheduler.jobs as jobs
    from types import SimpleNamespace as N
    import pytz
    et = pytz.timezone("US/Eastern")
    q = jobs._xsp_feed_quiet
    assert q(et.localize(datetime(2026, 12, 17, 10, 10, 5)), ["10:10", "14:10"], 3) is True
    assert q(et.localize(datetime(2026, 12, 17, 10, 12, 59)), ["10:10", "14:10"], 3) is True
    assert q(et.localize(datetime(2026, 12, 17, 10, 13, 0)), ["10:10", "14:10"], 3) is False
    assert q(et.localize(datetime(2026, 12, 17, 10, 9, 30)), ["10:10", "14:10"], 3) is False
    ran = []
    monkeypatch.setattr(jobs, "_ensure_event_loop", lambda: None)
    monkeypatch.setattr(jobs, "is_connected", lambda: True)
    cfg = N(enabled=True, dir=str(tmp_path), interval_secs=60, quiet_after_scan_min=3)
    monkeypatch.setattr("src.core.config.get_settings", lambda: N(xsp_feed=cfg, index_puts=N(scan_times_et=["10:10", "14:10"])))
    monkeypatch.setattr("src.strategy.index_puts.us_index_session_now", lambda **k: (True, "open"))
    monkeypatch.setattr("src.strategy.xsp_feed.XspQuoteFeed", lambda c: N(refresh=lambda: ran.append(1)))
    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return et.localize(datetime(2026, 12, 17, 14, 11, 0)).astimezone(tz) if tz else datetime(2026, 12, 17, 19, 11)
    monkeypatch.setattr(jobs, "datetime", _Now)
    jobs._xsp_feed_singleton = None
    jobs.job_xsp_feed()                      # 14:11 ET: quiet minute → skipped
    assert ran == []
    jobs.job_xsp_feed(after_scan=True)       # called by the scan itself → publishes
    assert ran == [1]


def test_feed_falls_back_to_ibkr_delayed_when_fmp_has_nothing_fresh(tmp_path, monkeypatch):
    """FMP stale/missing → the IBKR delayed tick is used (lock probed first) and labelled as such."""
    from types import SimpleNamespace as N
    import sqlite3
    import src.broker.market_data as md
    monkeypatch.setattr(md, "_fmp_index_quote", lambda *a, **k: None)
    seen = {}
    def ibkr(sym, ex, waits=None, fmp=True):
        seen["fmp"] = fmp
        return (701.2, datetime(2026, 12, 17, 15, 1, tzinfo=timezone.utc), "ibkr_delayed")
    monkeypatch.setattr(md, "get_index_spot_quote", ibkr)
    monkeypatch.setattr(md, "get_index_option_params",
                        lambda sym, ex: (["20261218", "20261221"], [float(k) for k in range(600, 760)], 1))
    monkeypatch.setattr(md, "get_index_option_chain_ticks",
                        lambda sym, exp, strikes, right, ex, tc, settle_secs: {k: (1.0, 1.1, None) for k in strikes})
    monkeypatch.setattr(xf, "ib_free", lambda timeout: True)
    cfg = N(symbol="XSP", exchange="CBOE", trading_class="XSP", band_pct=0.10, dtes=[1, 2], settle_secs=3.0,
            batch=45, dir=str(tmp_path), lock_wait_secs=0.5)
    out = xf.XspQuoteFeed(cfg).refresh(today=date(2026, 12, 17))
    assert seen["fmp"] is False                      # the feed asked IBKR only as the backup
    assert out["index"] == {"level": 701.2, "time": "2026-12-17T15:01:00+00:00", "source": "ibkr_delayed"}
    con = sqlite3.connect(tmp_path / xf.DB_NAME)
    assert con.execute("SELECT level, source FROM index_level").fetchone() == (701.2, "ibkr_delayed")
    con.close()


def test_feed_publishes_fmp_level_with_its_print_time(tmp_path, monkeypatch):
    from types import SimpleNamespace as N
    import src.broker.market_data as md
    monkeypatch.setattr(md, "_fmp_index_quote",
                        lambda sym, max_age_secs=120.0: (713.18, datetime(2026, 12, 17, 15, 18, 37, tzinfo=timezone.utc)))
    monkeypatch.setattr(md, "get_index_spot_quote", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked IBKR")))
    monkeypatch.setattr(md, "get_index_option_params",
                        lambda sym, ex: (["20261218", "20261221"], [float(k) for k in range(600, 760)], 1))
    monkeypatch.setattr(md, "get_index_option_chain_ticks",
                        lambda sym, exp, strikes, right, ex, tc, settle_secs: {k: (1.0, 1.1, None) for k in strikes})
    monkeypatch.setattr(xf, "ib_free", lambda timeout: (_ for _ in ()).throw(AssertionError("probed the lock for the level")))
    cfg = N(symbol="XSP", exchange="CBOE", trading_class="XSP", band_pct=0.10, dtes=[1, 2], settle_secs=3.0,
            batch=1000, dir=str(tmp_path), lock_wait_secs=0.5)
    # batch 1000 → one burst per expiry; the lock IS probed before each burst, so allow it there
    monkeypatch.setattr(xf, "ib_free", lambda timeout: True)
    out = xf.XspQuoteFeed(cfg).refresh(today=date(2026, 12, 17))
    assert out["index"] == {"level": 713.18, "time": "2026-12-17T15:18:37+00:00", "source": "fmp"}
