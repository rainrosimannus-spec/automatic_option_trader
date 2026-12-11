"""Is it the signal or the exit rule? Re-run the paper rules with alternative exit structures on the cached 1-minute bars
of both replays (headlines + footprints). Read-only. Usage: .venv/bin/python scripts/rumor_exit_variants.py"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pytz

sys.path.insert(0, str(Path(__file__).resolve().parent.parent)); sys.path.insert(0, str(Path(__file__).resolve().parent))
from rumor_backtest import cached_bars, simulate  # noqa: E402
from rumor_footprint_backtest import pre_open_utc  # noqa: E402
from src.rumor.config import RumorConfig  # noqa: E402

ET = pytz.timezone("US/Eastern")
VARIANTS = {
    "A baseline: +0.5% → trail 0.3%, stop −2%": {},
    "B no disaster stop": {"rails": {"disaster_stop_pct": 0.0}},
    "C target +1.0%, stop −2%": {"target_net_pct": 0.01},
    "D hold to the close (no target, no stop)": {"target_net_pct": 9.0, "rails": {"disaster_stop_pct": 0.0}},
    "E +0.5% target, no trail, no stop": {"target_net_pct": 0.005, "trail_pct": 0.0, "rails": {"disaster_stop_pct": 0.0}},
    "F enter at once (no 20 bp trigger), baseline exits": {"trigger_bp": 0.0},
    "G stop −1%, target +0.5%": {"rails": {"disaster_stop_pct": 0.01}},
    # Rain 2026-12-11: "one way to look at the bets is that you got just the wrong direction" → fade every signal
    "H INVERTED direction, baseline exits": {"invert": True},
    "I INVERTED direction, hold to the close": {"invert": True, "target_net_pct": 9.0, "rails": {"disaster_stop_pct": 0.0}},
    "J INVERTED direction, +0.5% limit only": {"invert": True, "target_net_pct": 0.005, "trail_pct": 0.0, "rails": {"disaster_stop_pct": 0.0}},
}


def load_rows():
    rows = []
    for f in sorted(Path("data").glob("rumor_backtest_*.json")):
        d = json.loads(f.read_text())
        if not isinstance(d, dict) or "rows" not in d:
            continue                                   # rumor_backtest_names.json is the name cache
        for r in d["rows"]:
            if r.get("sim") and r["sim"].get("traded") is not None:
                pub = ET.localize(datetime.strptime(r["pub_et"], "%Y-%m-%d %H:%M")).astimezone(pytz.UTC).replace(tzinfo=None)
                rows.append(("headline", r["symbol"], r["klass"], r["dir"], pub, datetime.strptime(r["pub_et"][:10], "%Y-%m-%d").date()))
    for f in sorted(Path("data").glob("rumor_footprint_backtest_*.json")):
        d = json.loads(f.read_text())
        for r in d["rows"]:
            day = datetime.strptime(r["day"], "%Y-%m-%d").date()
            rows.append(("footprint", r["symbol"], r["klass"], r["direction"], pre_open_utc(day), day))
    return rows


def main():
    rows = load_rows()
    print(f"{len(rows)} signals with cached bars ({sum(1 for r in rows if r[0]=='headline')} headline, {sum(1 for r in rows if r[0]=='footprint')} footprint)\n")
    print(f"{'variant':52s} {'layer':9s} {'bets':>5s} {'win':>5s} {'mean bp':>8s} {'avg win':>8s} {'avg loss':>9s} {'Σ bp':>8s}")
    for name, over in VARIANTS.items():
        invert = bool(over.get("invert"))
        cfg = RumorConfig(**{k: v for k, v in over.items() if k not in ("rails", "invert")})
        if "rails" in over:
            cfg.rails = cfg.rails.model_copy(update=over["rails"])
        for layer in ("headline", "footprint"):
            res = []
            for ly, sym, klass, d, pub, day in rows:
                if ly != layer:
                    continue
                bars = cached_bars(sym, day)
                s = simulate(bars, pub, -d if invert else d, cfg)
                if s and s.get("traded"):
                    res.append(s["net_bp"])
            if not res:
                continue
            wins = [x for x in res if x > 0]; losses = [x for x in res if x <= 0]
            print(f"{name:52s} {layer:9s} {len(res):5d} {len(wins)/len(res):5.2f} {sum(res)/len(res):8.0f} {sum(wins)/len(wins) if wins else 0:8.0f} {sum(losses)/len(losses) if losses else 0:9.0f} {sum(res):8.0f}")
        print()


if __name__ == "__main__":
    main()
