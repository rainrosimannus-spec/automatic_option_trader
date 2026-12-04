"""Rain 2026-12-04: the stop's SPY<MA200 flag reads the last COMPLETED close, not today's live bar."""
from datetime import date, time, datetime
from src.strategy.wheel_rules import completed_closes, distance_below_ma


def test_live_bar_dropped_during_the_session_only():
    closes = [100.0] * 199 + [101.0, 95.0]      # 95 = today's live bar
    today = date(2026, 12, 4)
    assert completed_closes(closes, today, today, time(10, 5))[-1] == 101.0     # RTH → drop
    assert completed_closes(closes, today, today, time(16, 0))[-1] == 95.0      # after the close → keep
    assert completed_closes(closes, date(2026, 12, 3), today, time(10, 5))[-1] == 95.0  # pre-market, last bar is yesterday
    assert completed_closes(closes, datetime(2026, 12, 4, 9, 30), today, time(10, 5))[-1] == 101.0  # datetime-dated bar
    assert completed_closes([], today, today, time(10, 5)) == []
    assert completed_closes([95.0], today, today, time(10, 5)) == [95.0]        # never empties a 1-bar series


def test_distance_below_ma_sign_and_length():
    closes = [100.0] * 200
    assert distance_below_ma(closes, 200) == 0.0
    assert distance_below_ma(closes[:-1] + [95.0], 200) > 0          # below → positive
    assert distance_below_ma(closes[:-1] + [105.0], 200) < 0         # above → negative
    assert distance_below_ma(closes[:150], 200) is None


def test_msft_day_reads_the_prior_close():
    # 12-03 close sat ~0.01% ABOVE the average; the 10:05 live bar was 0.56% below.
    base = [734.88] * 199
    prior_close = 734.95
    live = 730.74
    today = date(2026, 12, 4)
    closes = base + [prior_close, live]
    done = completed_closes(closes, today, today, time(10, 5))
    assert distance_below_ma(done, 200) < 0            # prior close above → flag False → 20% line
    assert distance_below_ma(closes, 200) > 0          # the live bar would have said below


def test_wheel_reads_the_close_field():
    import inspect
    from src.strategy.wheel import WheelManager
    assert "spy_distance_below_ma200_close" in inspect.getsource(WheelManager._spy_below_ma200)
