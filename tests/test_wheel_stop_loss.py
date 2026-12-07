"""Assigned-lot stop (Rain, 2026-11-04): a wheel lot is sold outright once its mark is
wheel_stop_loss_pct (8%) below the share-weighted assignment strike.

Evidence: over the account's first 36 assignments, holding the bags cost $37k more than
selling the next day; a −8% daily-close stop would have cut the stock loss from −$86k to
−$51k. The predicate is shared with the MarsWalk engine (section 2e); the live path buys
back any covered call first and sells only after that fill shows Filled.
"""
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.models import Base, Trade, TradeType, OrderStatus
from src.core.config import RiskConfig
from src.strategy.wheel_rules import stop_loss_triggered
from src.strategy.wheel import _assignment_strike, _liquidation_in_flight
from src.core.suggestions import TradeSuggestion


def _session():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    TradeSuggestion.__table__.create(eng, checkfirst=True)
    return sessionmaker(bind=eng)()


def test_predicate_boundaries():
    # exactly −8% fires; −7.9% does not; stop is "at or below"
    assert stop_loss_triggered(92.0, 100.0, 0.08) is True
    assert stop_loss_triggered(92.1, 100.0, 0.08) is False
    assert stop_loss_triggered(80.0, 100.0, 0.08) is True


def test_predicate_fails_closed_on_missing_data():
    assert stop_loss_triggered(None, 100.0, 0.08) is False
    assert stop_loss_triggered(0.0, 100.0, 0.08) is False
    assert stop_loss_triggered(50.0, None, 0.08) is False
    assert stop_loss_triggered(50.0, 100.0, 0.0) is False   # disabled pct never fires


def test_live_defaults_are_on_at_eight_percent():
    rc = RiskConfig()
    assert rc.wheel_stop_loss_enabled is True
    assert rc.wheel_stop_loss_pct == 0.08


def test_assignment_strike_is_share_weighted_over_held_lots():
    db = _session()
    now = datetime.utcnow()
    # older 2 lots at 215, newest 1 lot at 105 → holding 3 lots: (215*2 + 105) / 3
    db.add(Trade(symbol="X", trade_type=TradeType.ASSIGNMENT, strike=215.0, expiry="20260801",
                 premium=0, quantity=2, fill_price=215.0, commission=0,
                 order_status=OrderStatus.FILLED, created_at=now - timedelta(days=10)))
    db.add(Trade(symbol="X", trade_type=TradeType.ASSIGNMENT, strike=105.0, expiry="20260815",
                 premium=0, quantity=1, fill_price=105.0, commission=0,
                 order_status=OrderStatus.FILLED, created_at=now - timedelta(days=1)))
    db.flush()
    assert _assignment_strike(db, "X", 3) == round((215 * 2 + 105) / 3, 2)
    # only the newest lot is still held → its strike alone
    assert _assignment_strike(db, "X", 1) == 105.0
    assert _assignment_strike(db, "NOPE", 1) is None


def test_liquidation_in_flight_blocks_new_calls():
    db = _session()
    assert _liquidation_in_flight(db, "X") is False
    db.add(TradeSuggestion(symbol="X", action="sell_stock", source="wheel_stop", status="submitted",
                           quantity=100, rank=1, rank_score=1.0))
    db.flush()
    assert _liquidation_in_flight(db, "X") is True
    # a plain wheel_exit suggestion is not a liquidation marker
    db2 = _session()
    db2.add(TradeSuggestion(symbol="Y", action="sell_stock", source="wheel_exit", status="submitted",
                            quantity=100, rank=1, rank_score=1.0))
    db2.flush()
    assert _liquidation_in_flight(db2, "Y") is False


def test_stale_liquidation_markers_are_reconciled_and_do_not_block():
    """2026-11-04: FTNT's unfilled DAY sale marker must not block the next day's retry or a
    covered call; a filled one flips to 'filled'."""
    from datetime import date as _date
    from src.strategy.wheel import _reconcile_liquidation_suggestions
    db = _session()
    yesterday = datetime.combine(_date.today(), datetime.min.time()) - timedelta(hours=3)
    # FTNT: marker from yesterday, no fill → expired, no longer in flight
    db.add(TradeSuggestion(symbol="FTNT", action="sell_stock", source="wheel_stop", status="submitted",
                           quantity=200, rank=1, rank_score=1.0, created_at=yesterday))
    # FTAI: marker from yesterday with a FILLED SELL_STOCK after it → filled
    db.add(TradeSuggestion(symbol="FTAI", action="sell_stock", source="wheel_stop", status="submitted",
                           quantity=300, rank=1, rank_score=1.0, created_at=yesterday))
    db.add(Trade(symbol="FTAI", trade_type=TradeType.SELL_STOCK, strike=0, expiry="", premium=0,
                 quantity=300, fill_price=181.01, commission=0, order_status=OrderStatus.FILLED,
                 created_at=yesterday + timedelta(minutes=5)))
    # CIEN: marker placed today, no fill yet → still in flight
    db.add(TradeSuggestion(symbol="CIEN", action="sell_stock", source="wheel_stop", status="submitted",
                           quantity=300, rank=1, rank_score=1.0, created_at=datetime.utcnow()))
    db.flush()
    assert _reconcile_liquidation_suggestions(db) == 2
    rows = {s.symbol: s.status for s in db.query(TradeSuggestion).all()}
    assert rows == {"FTNT": "expired", "FTAI": "filled", "CIEN": "submitted"}
    assert _liquidation_in_flight(db, "FTNT") is False
    assert _liquidation_in_flight(db, "FTAI") is False
    assert _liquidation_in_flight(db, "CIEN") is True


def test_armed_stop_decision_two_stage():
    from src.strategy.wheel_rules import armed_stop_decision as dec
    K = 100.0
    kw = dict(stop_pct=0.20, arm_pct=0.17, confirm_days=3)
    # hard stop fires at once, armed or not
    assert dec(79.9, K, state=None, day_idx=0, **kw)[0] is True
    # -17% arms, no sale
    sell, st = dec(83.0, K, state=None, day_idx=10, **kw)
    assert sell is False and st["arm_mark"] == 83.0 and st["arm_day"] == 10
    # inside the window nothing happens
    sell, st = dec(82.0, K, state=st, day_idx=12, **kw)
    assert sell is False and "arm_mark" in st
    # day 3: lower than the arming mark -> sell
    assert dec(82.5, K, state=st, day_idx=13, **kw)[0] is True
    # day 3: higher than the arming mark -> stand down, needs a fresh crossing
    sell, st2 = dec(84.0, K, state=st, day_idx=13, **kw)
    assert sell is False and st2.get("need_reset") and "arm_mark" not in st2
    sell, st3 = dec(82.0, K, state=st2, day_idx=14, **kw)      # still below the line: not re-armed
    assert sell is False and "arm_mark" not in st3
    sell, st4 = dec(85.0, K, state=st3, day_idx=15, **kw)      # back above the line resets
    sell, st5 = dec(82.0, K, state=st4, day_idx=16, **kw)      # crosses again -> re-armed
    assert "arm_mark" in st5
    # no data / arm >= stop -> plain behaviour, no sale
    assert dec(None, K, state=None, day_idx=0, **kw) == (False, {})
    assert dec(83.0, K, state=None, day_idx=0, stop_pct=0.20, arm_pct=0.25, confirm_days=3)[0] is False



# ── 2026-11-26 (Rain): 10% stop while the S&P 500 closes below its 200-day, 20% otherwise ──

def test_effective_stop_pct_follows_the_index_regime():
    from src.strategy.wheel_rules import effective_stop_pct
    assert effective_stop_pct(0.20, 0.10, True) == 0.10
    assert effective_stop_pct(0.20, 0.10, False) == 0.20
    assert effective_stop_pct(0.20, 0.10, None) == 0.20          # unknown index state → base
    assert effective_stop_pct(0.20, 0.10, True, enabled=False) == 0.20
    assert effective_stop_pct(0.20, 0.0, True) == 0.20           # bear pct 0 = off


def test_live_bear_stop_config_defaults_and_yaml():
    """2026-12-07 (Rain "Go"): the 10%-under-MA200 bear stop and the 30-min intraday pass are OFF
    in the live yaml — both fired on fresh lots that reversed within days (MSFT 12-04, VRT 11-20).
    The code defaults keep the knobs; the live file carries the decision."""
    from pathlib import Path
    import yaml
    from src.core.config import RiskConfig
    r = RiskConfig()
    assert r.wheel_stop_bear_pct == 0.10
    p = Path(__file__).resolve().parents[1] / "config/settings.yaml"
    if not p.exists():          # gitignored; absent on a fresh clone
        return
    y = yaml.safe_load(p.read_text())
    assert y["risk"]["wheel_stop_bear_enabled"] is False
    assert y["risk"]["wheel_stop_intraday_enabled"] is False
    assert y["risk"]["wheel_stop_loss_enabled"] is True and y["risk"]["wheel_stop_loss_pct"] == 0.20


def test_stop_check_reads_the_spy_regime_from_the_risk_module():
    from types import SimpleNamespace
    from src.strategy.wheel import WheelManager
    wm = WheelManager.__new__(WheelManager)
    wm.risk = SimpleNamespace(get_regime=lambda: SimpleNamespace(spy_distance_below_ma200_close=0.022, spy_distance_below_ma200=-0.1))
    assert wm._spy_below_ma200() is True
    wm.risk = SimpleNamespace(get_regime=lambda: SimpleNamespace(spy_distance_below_ma200_close=-0.05, spy_distance_below_ma200=0.1))
    assert wm._spy_below_ma200() is False
    wm.risk = SimpleNamespace(get_regime=lambda: SimpleNamespace(spy_distance_below_ma200_close=None, spy_distance_below_ma200=0.1))
    assert wm._spy_below_ma200() is None
    wm.risk = None
    assert wm._spy_below_ma200() is None
    def boom():
        raise RuntimeError("no gateway")
    wm.risk = SimpleNamespace(get_regime=boom)
    assert wm._spy_below_ma200() is None


def test_hold_clock_predicate():
    from datetime import date, datetime
    from src.strategy.wheel_rules import hold_clock_triggered
    assert hold_clock_triggered(date(2026, 11, 20), date(2026, 12, 4), 14)         # exactly 14 d → sell
    assert not hold_clock_triggered(date(2026, 11, 20), date(2026, 12, 3), 14)     # 13 d → hold
    assert hold_clock_triggered(datetime(2026, 11, 20, 15, 6), datetime(2026, 12, 7, 9, 35), 14)
    assert not hold_clock_triggered(None, date(2026, 12, 4), 14)                   # fail closed
    assert not hold_clock_triggered(date(2026, 1, 1), date(2026, 12, 4), 0)        # 0 = off


def test_hold_clock_live_defaults_yaml_and_sim_parity():
    import yaml
    from pathlib import Path
    from src.core.config import RiskConfig
    r = RiskConfig()
    assert r.wheel_hold_clock_enabled is True and r.wheel_max_hold_days == 14
    y = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/settings.yaml").read_text())
    assert y["risk"]["wheel_hold_clock_enabled"] is True and y["risk"]["wheel_max_hold_days"] == 14
    from src.web.routes.marswalk import _build_params, _form_defaults
    assert _build_params(_form_defaults()).wheel_max_hold_days == 14


def test_stop_pending_true_on_an_aged_lot_without_a_quote(monkeypatch):
    """The CC writer must skip a lot the clock will sell this morning, quote or no quote."""
    from types import SimpleNamespace
    from datetime import datetime, timedelta
    from src.strategy.wheel import WheelManager
    wm = WheelManager.__new__(WheelManager)
    wm.universe = SimpleNamespace(get_currency=lambda s: "USD")
    import src.strategy.wheel as wmod
    monkeypatch.setattr(wmod, "_first_assigned_at", lambda db, sym: datetime.utcnow() - timedelta(days=15))
    rc = SimpleNamespace(wheel_hold_clock_enabled=True, wheel_max_hold_days=14, wheel_stop_loss_enabled=False, wheel_hold_clock_since="2026-11-01")
    assert wm._stop_pending(None, "THC", 1, rc) is True
    rc.wheel_max_hold_days = 30
    assert wm._stop_pending(None, "THC", 1, rc) is False


def test_writer_caps_call_dte_at_the_hold_clock(monkeypatch):
    """Day 10 of a 14-day clock: the 1–7 DTE band is capped at 4 so no call outlives the sale."""
    from types import SimpleNamespace
    from datetime import datetime, timedelta
    from src.strategy import wheel as wheel_mod
    from src.strategy.wheel import WheelManager
    seen = {}
    def fake_screen_calls(symbol, **kw):
        seen.update(kw); return None
    monkeypatch.setattr(wheel_mod, "screen_calls", fake_screen_calls)
    monkeypatch.setattr(wheel_mod, "_first_assigned_at", lambda db, sym: datetime.utcnow() - timedelta(days=10))
    wm = WheelManager.__new__(WheelManager)
    wm.cfg = SimpleNamespace(cc_dte_min=1, cc_dte_max=7, cc_delta_min=0.2, cc_delta_max=0.4, cc_above_cost_basis=True,
                             wheel_exit_velocity_enabled=False, wheel_exit_velocity_delta_min=0.8, wheel_exit_velocity_delta_max=0.95,
                             wheel_enabled=True)
    wm.universe = SimpleNamespace(get_exchange=lambda s: "SMART", get_currency=lambda s: "USD", get_contract_size=lambda s: 100,
                                  get_stock=lambda s: None)
    wm.risk = None
    pos = SimpleNamespace(symbol="THC", cost_basis=278.46, quantity=100, opened_at=datetime.utcnow() - timedelta(days=10),
                          wheel_exit_mode=1, id=1, expiry=None)
    import src.strategy.wheel as w
    import src.broker.market_data as md
    import src.core.config as cfgmod
    # drive only the band-selection part: stub the price, the DB helper and the settings the method imports locally
    monkeypatch.setattr(md, "get_stock_price", lambda *a, **k: 281.0)
    monkeypatch.setattr(w, "_realized_cc_premium_per_share", lambda db, pos: 0.0)
    monkeypatch.setattr(cfgmod, "get_settings", lambda: SimpleNamespace(risk=SimpleNamespace(
        cc_rescue_threshold=0.97, cc_rescue_repair_enabled=False, cc_crash_bolster_enabled=False, cc_exit_loss_tolerance_pct=0.0,
        wheel_hold_clock_enabled=True, wheel_max_hold_days=14, wheel_hold_clock_since="2026-11-01", cc_token_rescue_enabled=False, cc_below_breakeven_enabled=False,
        cc_crash_delta_min=0.1, cc_crash_delta_max=0.3, cc_crash_dte_max=21, cc_rescue_repair_dte_min=30, cc_rescue_repair_dte_max=60),
        strategy=wm.cfg))
    try:
        wm._write_call(None, pos, contracts=1, crash_active=False)
    except Exception:
        pass  # anything after the screener call (quotes, DB) is out of scope here
    assert seen.get("max_dte_override") == 4, seen


def test_hold_clock_grandfathers_lots_assigned_before_the_rule():
    from datetime import date
    from src.strategy.wheel_rules import hold_clock_triggered
    thc = date(2026, 11, 20)
    assert not hold_clock_triggered(thc, date(2026, 12, 7), 14, since="2026-12-05")      # exempt
    assert hold_clock_triggered(thc, date(2026, 12, 7), 14)                              # no since → sells
    assert hold_clock_triggered(date(2026, 12, 5), date(2026, 12, 19), 14, since="2026-12-05")
    from src.core.config import RiskConfig
    assert RiskConfig().wheel_hold_clock_since == "2026-12-05"
    import yaml
    from pathlib import Path
    y = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/settings.yaml").read_text())
    assert y["risk"]["wheel_hold_clock_since"] == "2026-12-05"


# ── 2026-12-07 MARKET GATE (Rain: "integrate the wrongness estimation proactively on stops") ──

def test_market_gate_holds_the_stop_in_a_market_selloff():
    from src.strategy.wheel_rules import stop_decision
    # lot 22% under its strike, SPY 9% below its 60-day high → held, not sold
    assert stop_decision(78.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.09,
                         gate_pct=0.08, gate_enabled=True) == (False, "held_market_gate")
    # same lot, market calm (SPY 2% off its high) → the stop sells
    assert stop_decision(78.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.02,
                         gate_pct=0.08, gate_enabled=True) == (True, "stop_loss")
    # gate exactly at the threshold holds (≥)
    assert stop_decision(78.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.08,
                         gate_pct=0.08, gate_enabled=True)[1] == "held_market_gate"


def test_hard_line_sells_through_the_gate():
    from src.strategy.wheel_rules import stop_decision
    assert stop_decision(59.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.15,
                         gate_pct=0.08, gate_enabled=True) == (True, "hard_stop")
    # hard line off (0) → the gate holds even deep under water
    assert stop_decision(59.0, 100.0, stop_pct=0.20, hard_pct=0.0, market_dd=0.15,
                         gate_pct=0.08, gate_enabled=True) == (False, "held_market_gate")


def test_unknown_market_state_leaves_the_plain_stop_in_force():
    from src.strategy.wheel_rules import stop_decision
    # the gate only HOLDS when it positively knows SPY is in a sell-off
    assert stop_decision(78.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=None,
                         gate_pct=0.08, gate_enabled=True) == (True, "stop_loss")
    # gate disabled → ignores the market entirely
    assert stop_decision(78.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.20,
                         gate_pct=0.08, gate_enabled=False) == (True, "stop_loss")
    # above the stop line nothing happens whatever the market
    assert stop_decision(85.0, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.20,
                         gate_pct=0.08, gate_enabled=True) == (False, "")
    # fails closed on missing data
    assert stop_decision(None, 100.0, stop_pct=0.20, hard_pct=0.40, market_dd=0.2, gate_pct=0.08, gate_enabled=True) == (False, "")


def test_drawdown_from_high_uses_the_lookback_window_only():
    from src.strategy.wheel_rules import drawdown_from_high
    closes = [100.0] * 50 + [120.0] + [110.0] * 10          # the 120 high sits inside a 60-bar window …
    assert abs(drawdown_from_high(closes, 60) - (1 - 110 / 120)) < 1e-9
    assert drawdown_from_high(closes, 10) == 0.0             # … but not inside a 10-bar window
    assert drawdown_from_high([100.0, 99.0], 60) is None     # too short
    assert drawdown_from_high([], 60) is None


def test_live_market_gate_config_and_yaml():
    from pathlib import Path
    import yaml
    from src.core.config import RiskConfig
    r = RiskConfig()
    assert r.wheel_stop_market_gate_enabled is True and r.wheel_stop_market_gate_dd == 0.08
    assert r.wheel_stop_market_gate_lookback == 60 and r.wheel_stop_hard_pct == 0.40
    p = Path(__file__).resolve().parents[1] / "config/settings.yaml"
    if p.exists():
        y = yaml.safe_load(p.read_text())["risk"]
        assert y["wheel_stop_market_gate_enabled"] is True and y["wheel_stop_market_gate_dd"] == 0.08
        assert y["wheel_stop_hard_pct"] == 0.40


def test_cc_writer_keeps_writing_on_a_lot_held_by_the_gate(monkeypatch):
    """A lot at/under its stop line that the market gate HOLDS is not 'stop pending' — the CC writer
    must keep covering it (the hold is a hold, not a sale queued for later)."""
    from types import SimpleNamespace
    from src.strategy.wheel import WheelManager
    import src.strategy.wheel as W
    wm = WheelManager.__new__(WheelManager)
    wm.universe = SimpleNamespace(get_currency=lambda s: "USD")
    wm.risk = SimpleNamespace(get_regime=lambda: SimpleNamespace(spy_distance_below_ma200_close=0.02))
    wm._spy_dd_cache = ("2099-01-01", 0.12)       # pretend: SPY 12% off its high, cached "today"
    monkeypatch.setattr(W, "_hold_clock_days", lambda rc: 0)
    monkeypatch.setattr(W, "_assignment_strike", lambda db, s, n: 100.0)
    import src.broker.market_data as MD
    monkeypatch.setattr(MD, "get_stock_live_quote", lambda *a, **k: (77.9, 78.1, 78.0))
    rc = SimpleNamespace(wheel_stop_loss_enabled=True, wheel_stop_loss_pct=0.20, wheel_stop_bear_pct=0.10,
                         wheel_stop_bear_enabled=False, wheel_stop_market_gate_enabled=True,
                         wheel_stop_market_gate_dd=0.08, wheel_stop_market_gate_lookback=60, wheel_stop_hard_pct=0.40)
    from datetime import datetime as _dt
    wm._spy_dd_cache = (_dt.utcnow().date().isoformat(), 0.12)
    assert wm._stop_pending(None, "X", 1, rc) is False          # held by the gate → keep writing calls
    wm._spy_dd_cache = (_dt.utcnow().date().isoformat(), 0.01)
    assert wm._stop_pending(None, "X", 1, rc) is True           # calm market → the stop pass will sell
