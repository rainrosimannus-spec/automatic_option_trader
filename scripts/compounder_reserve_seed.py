"""Seed or re-arm the crash-reserve cycle (one-off, Rain runs it; the trader picks it up at the next scan).

2026-11-20: tranche 1 fired and EUR 312k of US buys filled before the tranche accounting existed. The
base allowance that day was ~EUR 144k, so ~EUR 168k of it was reserve money. Without this seed Monday's
first scan would release the full one third (EUR 321k) again instead of the ~153k that is left.

2026-12-02 (--rearm): the reserve was refilled in cash (XEON + AZN sales, deposits) after the tier-2 leak,
but the cycle still said "tranche 1 fired, 167k spent" — so a renewed -10% would have released only the
remainder of that third. Re-arm = tranches_fired 0 + spent 0 with the SPY peak kept, exactly what the
buyer does by itself on a new SPY high (compounder_reserve_rearmed). The park hold after a crash ends
with it (it keys on tranches_fired), so the parker may move cash above the runway line back into XEON
at the next Xetra session — the next leg stays liquid (staging), deeper legs are parked by design.

    .venv/bin/python scripts/compounder_reserve_seed.py            # seeds 168000 for 2026-11-20
    .venv/bin/python scripts/compounder_reserve_seed.py 0          # reset the spend counter (nothing spent)
    .venv/bin/python scripts/compounder_reserve_seed.py --rearm    # new cycle: fired 0, spent 0, peak kept
    .venv/bin/python scripts/compounder_reserve_seed.py --rearm --peak 781.28   # ...with an explicit peak
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.core.database import get_db  # noqa: E402
from src.portfolio.models import PortfolioState  # noqa: E402

RESERVE_KEYS = ("compounder_reserve_state", "compounder_reserve_spent",
                "compounder_reserve_spend_today", "compounder_reserve_spend_date")


def _put(db, key: str, value: str) -> None:
    row = db.query(PortfolioState).filter(PortfolioState.key == key).first()
    if row is None:
        db.add(PortfolioState(key=key, value=value, updated_at=datetime.utcnow()))
    else:
        row.value = value
        row.updated_at = datetime.utcnow()


def _snapshot(db) -> dict:
    return {r.key: r.value for r in db.query(PortfolioState)
            .filter(PortfolioState.key.in_(RESERVE_KEYS)).all()}


def rearm_values(current_state: str | None, peak_override: float | None, today: str) -> dict:
    """The state rows a re-arm writes. Pure: the peak is kept from the stored cycle unless overridden;
    with no stored cycle and no override the peak is 0.0 and the next scan's SPY print becomes the peak."""
    peak = 0.0
    if current_state:
        try:
            peak = float(json.loads(current_state).get("peak", 0.0))
        except Exception:
            peak = 0.0
    if peak_override is not None:
        peak = float(peak_override)
    return {
        "compounder_reserve_state": json.dumps({"peak": peak, "tranches_fired": 0}),
        "compounder_reserve_spent": "0",
        "compounder_reserve_spend_today": "0",
        "compounder_reserve_spend_date": today,
    }


def main(argv: list[str]) -> None:
    if "--rearm" in argv:
        peak_override = None
        if "--peak" in argv:
            peak_override = float(argv[argv.index("--peak") + 1])
        with get_db() as db:
            before = _snapshot(db)
            values = rearm_values(before.get("compounder_reserve_state"), peak_override,
                                  datetime.utcnow().strftime("%Y-%m-%d"))
            for key, value in values.items():
                _put(db, key, value)
            db.commit()
            after = _snapshot(db)
        print("before:", before)
        print("after: ", after)
        print("Re-armed. The next compounder scan should log compounder_state ... tranches=0 "
              "(and no compounder_park_held_after_crash line).")
        return

    spend_today = float(argv[0]) if argv else 168000.0
    spend_date = argv[1] if len(argv) > 1 else "2026-11-20"
    with get_db() as db:
        for key, value in (("compounder_reserve_spent", "0"),
                           ("compounder_reserve_spend_today", str(round(spend_today))),
                           ("compounder_reserve_spend_date", spend_date)):
            _put(db, key, value)
        db.commit()
        print({r.key: r.value for r in db.query(PortfolioState)
               .filter(PortfolioState.key.like("compounder_reserve_spen%")).all()})


if __name__ == "__main__":
    main(sys.argv[1:])
