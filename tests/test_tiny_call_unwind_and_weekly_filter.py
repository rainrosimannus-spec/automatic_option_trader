"""Rain 2026-12-02: (1) a token call asking ≤ 10¢ never blocks the package unwind; (2) the options
universe filter requires weekly expiries (≥3 expirations inside 21 days)."""
from datetime import date
from types import SimpleNamespace

from src.core.config import RiskConfig, OptionsUniverseFilterConfig
from src.strategy.wheel_rules import package_unwind_dte_ok
from src.strategy import universe_filter as uf


def test_tiny_call_bypasses_the_dte_rule():
    assert not package_unwind_dte_ok(3, 7)                                   # weekly call, no bypass
    assert package_unwind_dte_ok(3, 7, call_ask=0.05, tiny_ask=0.10)         # token call → unwind allowed
    assert package_unwind_dte_ok(3, 7, call_ask=0.10, tiny_ask=0.10)
    assert not package_unwind_dte_ok(3, 7, call_ask=0.11, tiny_ask=0.10)
    assert not package_unwind_dte_ok(3, 7, call_ask=0.05, tiny_ask=0.0)      # knob off
    assert not package_unwind_dte_ok(3, 7, call_ask=0.0, tiny_ask=0.10)      # no quote fails closed
    assert package_unwind_dte_ok(10, 7, call_ask=2.0, tiny_ask=0.10)         # long call unchanged
    assert RiskConfig().cc_package_unwind_tiny_call_ask == 0.10


def test_count_expiries_in_window():
    today = date(2026, 12, 2)
    monthly = ["20261218", "20270115", "20270219"]
    weekly = ["20261204", "20261211", "20261218", "20261224", "20270115"]
    assert uf.count_expiries_in_window(monthly, today, 21) == 1
    assert uf.count_expiries_in_window(weekly, today, 21) == 3        # 12-24 is day 22 → outside
    assert uf.count_expiries_in_window(["bad", None, "20261204"], today, 21) == 1


def _entry(sym):
    return {"symbol": sym, "currency": "USD", "tier": "growth", "options_score": 50, "rank": 1}


GOOD = dict(ann_vol=0.3, max_dd_1y=0.2, worst_day=-0.05, breach_rate=0.2, last_close=100.0)


def test_judge_drops_monthly_only_names_and_fails_open():
    cfg = OptionsUniverseFilterConfig(enabled=True, usd_only=True)
    assert cfg.require_weekly_expiries and cfg.weekly_min_expiries == 2 and cfg.weekly_window_days == 21
    ok, why = uf.judge(_entry("APH"), dict(GOOD, n_expiries_window=1), cfg)
    assert not ok and why == ["no_weeklies:1<2in21d"]
    ok, _ = uf.judge(_entry("MSFT"), dict(GOOD, n_expiries_window=4), cfg)
    assert ok
    ok, _ = uf.judge(_entry("X"), dict(GOOD, n_expiries_window=None), cfg)      # chain unreadable → kept
    assert ok
    ok, _ = uf.judge(_entry("X"), dict(GOOD), cfg)                               # metric absent → kept
    assert ok
    ok, _ = uf.judge(_entry("APH"), dict(GOOD, n_expiries_window=1), OptionsUniverseFilterConfig(require_weekly_expiries=False))
    assert ok


def test_build_expiry_counts_caches_per_day(tmp_path, monkeypatch):
    cfg = OptionsUniverseFilterConfig(expiry_cache_path=str(tmp_path / "exp.json"), weekly_window_days=21)
    calls = []

    def fake_fetch(sym, cfg_, today):
        calls.append(sym)
        return {"APH": 1, "MSFT": 4}.get(sym)
    monkeypatch.setattr(uf, "_fetch_expiry_count", fake_fetch)
    out = uf.build_expiry_counts(["APH", "MSFT", "ZZZ"], cfg, today="2026-12-02")
    assert out == {"APH": 1, "MSFT": 4, "ZZZ": None}
    out2 = uf.build_expiry_counts(["APH", "MSFT", "ZZZ"], cfg, today="2026-12-02")
    assert out2 == out
    assert calls == ["APH", "MSFT", "ZZZ", "ZZZ"]      # None is not cached → retried; the others came from the file
