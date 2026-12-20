"""Rumor heartbeat (2026-12-20, Rain: "apply all the same to the Rumor") — a copy of src/scottish/heartbeat.py (the isolation test forbids importing src.scottish).

On 2026-12-20 the Scottish gateway died at 06:00 UTC behind an IB Key prompt nobody saw; the process retried
every 30 s for thirteen hours and told no one — its exit rules cannot run without the gateway. This module is
the pure state machine the health job drives once a minute: it stamps `last_heartbeat`, notes when the
gateway went away, raises ONE urgent alert after `alert_after_min` minutes down, repeats it every
`repeat_min`, and announces the recovery with the outage length. The /scottish page shows the same state;
the cron watchdog restarts a dead process and pushes a note when it does (deploy/watchdog-trader.sh).
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

KEY_LAST = "last_heartbeat"              # ISO UTC, stamped every health tick while the process is alive
KEY_DOWN_SINCE = "gateway_down_since"    # ISO UTC when the gateway was first unreachable; "" when connected
KEY_LAST_ALERT = "gateway_alert_at"      # ISO UTC of the last outage alert; "" when none outstanding


def _parse(v: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


def tick(state: dict, connected: bool, now: datetime, *, alert_after_min: int = 10, repeat_min: int = 60,
         context: str = "") -> tuple[dict, Optional[tuple[str, str]]]:
    """Advance the heartbeat state. Returns (new_state, alert) where alert = (text, priority) or None.
    `state` holds the three KEY_* strings; `context` is appended to the alert (positions, next session)."""
    st = dict(state)
    st[KEY_LAST] = now.isoformat(timespec="seconds")
    st.setdefault(KEY_DOWN_SINCE, "")
    st.setdefault(KEY_LAST_ALERT, "")
    down_since = _parse(st.get(KEY_DOWN_SINCE, ""))
    last_alert = _parse(st.get(KEY_LAST_ALERT, ""))
    if connected:
        if down_since is None:
            return st, None
        mins = int((now - down_since).total_seconds() // 60)
        st[KEY_DOWN_SINCE] = ""
        st[KEY_LAST_ALERT] = ""
        if last_alert is not None:                     # only announce recoveries that were announced as outages
            return st, (f"gateway back after {mins} min down", "default")
        return st, None
    if down_since is None:
        st[KEY_DOWN_SINCE] = now.isoformat(timespec="seconds")
        return st, None
    mins = int((now - down_since).total_seconds() // 60)
    if mins < alert_after_min:
        return st, None
    if last_alert is not None and (now - last_alert).total_seconds() < repeat_min * 60:
        return st, None
    st[KEY_LAST_ALERT] = now.isoformat(timespec="seconds")
    text = f"gateway unreachable for {mins} min — exit rules and sessions cannot run" + (f"; {context}" if context else "")
    return st, (text, "urgent")


def status(state: dict, now: datetime, stale_after_min: int = 5) -> dict:
    """What the page shows: alive (heartbeat fresh), gateway connected, since when, minutes down."""
    last = _parse(state.get(KEY_LAST, ""))
    down = _parse(state.get(KEY_DOWN_SINCE, ""))
    alive = last is not None and (now - last).total_seconds() <= stale_after_min * 60
    return {"alive": alive, "last_heartbeat": last, "heartbeat_age_min": int((now - last).total_seconds() // 60) if last else None,
            "gateway_connected": alive and down is None, "down_since": down,
            "down_min": int((now - down).total_seconds() // 60) if down else 0}
