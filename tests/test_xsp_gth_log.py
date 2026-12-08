"""Read-only GTH quote log for the XSP sleeve (Rain 2026-12-08 "start the GTH log")."""
from datetime import date

from src.strategy import xsp_gth_log as g


def test_reference_spot_scales_last_xsp_by_spy_overnight_move():
    v, src = g.reference_spot(720.0, 644.0, 640.0, "mid")
    assert abs(v - 720.0 * 644.0 / 640.0) < 1e-9 and src == "xsp_x_spy_mid"
    assert g.reference_spot(720.0, None, 640.0) == (720.0, "xsp_last_stale")
    assert g.reference_spot(None, 644.0, 640.0) == (None, "none")


def test_row_uses_executable_credit_and_judges_the_floor():
    row = g.build_row(label="asia", dte=1, expiry="20261210", ref_spot=720.0, spot_source="xsp_x_spy_mid",
                      spy_now=644.0, spy_close=640.0, xsp_last=716.0, vix=21.0, sigma=0.0137,
                      strike=700.0, wing=679.0, short_q=(0.60, 0.80), wing_q=(0.15, 0.25), floor=0.018)
    assert row["net_credit_exec"] == 0.35               # short bid − wing ask
    assert row["net_credit_mid"] == 0.50
    assert abs(row["ratio_exec"] - 0.35 / (21 - 0.35)) < 1e-4
    assert row["passes_floor"] is False                 # 1.69% < 1.8%
    assert abs(row["short_spread_pct"] - 0.2 / 0.7) < 1e-3
    row2 = g.build_row(label="asia", dte=2, expiry="20261211", ref_spot=720.0, spot_source="x",
                       spy_now=None, spy_close=None, xsp_last=716.0, vix=None, sigma=0.0137,
                       strike=696.0, wing=675.0, short_q=(0.60, 0.70), wing_q=(0.20, 0.25), floor=0.014)
    assert row2["passes_floor"] is True                 # 0.35 / 20.65 = 1.69% ≥ 1.4%


def test_row_without_quotes_has_no_ratio_and_no_verdict():
    row = g.build_row(label="asia", dte=1, expiry="20261210", ref_spot=720.0, spot_source="x",
                      spy_now=None, spy_close=None, xsp_last=None, vix=None, sigma=0.01,
                      strike=700.0, wing=679.0, short_q=(None, None), wing_q=(None, None), floor=0.018)
    assert row["ratio_exec"] is None and row["passes_floor"] is None


def test_snapshot_quotes_both_dtes_with_the_scan_geometry_and_appends(monkeypatch, tmp_path):
    from src.core.config import IndexPutConfig
    cfg = IndexPutConfig(min_credit_ratio=0.018, min_credit_ratio_afternoon=0.014,
                         sigma_source="min_implied", gth_log_path=str(tmp_path / "gth.jsonl"))
    import src.broker.market_data as md
    import src.portfolio.fmp as fmp
    closes = [640.0 + (i % 3) for i in range(40)]
    monkeypatch.setattr(fmp, "get_price_history", lambda sym, days: closes)
    monkeypatch.setattr(md, "_index_spot_once", lambda sym, ex, w: 20.0 if sym == "VIX" else None)
    monkeypatch.setattr(md, "get_index_spot", lambda sym, ex: 720.0)
    monkeypatch.setattr(g, "spy_quote_now", lambda: (closes[-1] * 1.01, "mid"))
    strikes = [float(k) for k in range(600, 760)]
    monkeypatch.setattr(md, "get_index_option_params", lambda sym, ex: (["20261209", "20261210", "20261211"], strikes, 1))
    asked = []

    def chain(sym, expiry, ks, right, ex, tc):
        asked.append((expiry, tuple(ks)))
        return {k: (0.50, 0.60) if k == max(ks) else (0.10, 0.15) for k in ks}

    monkeypatch.setattr(md, "get_index_option_chain_quotes", chain)
    rows = g.snapshot("asia", cfg, today_et=date(2026, 12, 9))
    assert [r["dte"] for r in rows] == [1, 2]
    assert [a[0] for a in asked] == ["20261210", "20261211"]
    assert rows[0]["spot_source"] == "xsp_x_spy_mid" and abs(rows[0]["ref_spot"] - 720.0 * 1.01) < 0.01
    assert rows[0]["floor"] == 0.018 and rows[1]["floor"] == 0.014
    for r in rows:
        assert r["wing"] < r["strike"] < r["ref_spot"]
        assert r["net_credit_exec"] == 0.35
    assert len((tmp_path / "gth.jsonl").read_text().splitlines()) == 2


def test_label_map():
    assert g.label_for("02:00") == "asia" and g.label_for("07:00") == "europe" and g.label_for("10:12") == "rth_ref"
    assert g.label_for("21:00") == "t2100"


def test_ships_off_by_default_and_live_yaml_turns_it_on():
    from pathlib import Path
    import yaml
    from src.core.config import IndexPutConfig
    assert IndexPutConfig().gth_log_enabled is False
    p = Path(__file__).resolve().parents[1] / "config/settings.yaml"
    if p.exists():
        assert yaml.safe_load(p.read_text())["index_puts"]["gth_log_enabled"] is True
