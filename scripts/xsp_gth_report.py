#!/usr/bin/env python
"""XSP Global-Trading-Hours quote log → table (Rain 2026-12-08 "start the GTH log").

    .venv/bin/python scripts/xsp_gth_report.py            # all rows
    .venv/bin/python scripts/xsp_gth_report.py --days 14

Per ET date and DTE: the executable credit ratio (short bid − wing ask, over width − credit) at the
02:00 ET (Asia), 07:00 ET (Europe) and 10:12 ET (regular-session reference) checkpoints, the floor
the scan applies, and the short put's quoted spread. The question the two weeks answer: does the
overnight ratio clear the floor on days the regular-session reference does not? Read-only."""
import argparse
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import pytz

PATH = Path("data/xsp_gth_quotes.jsonl")
ORDER = ["asia", "europe", "rth_ref"]


def load(days: int | None):
    rows = []
    if not PATH.exists():
        return rows
    cutoff = datetime.now(pytz.UTC) - timedelta(days=days) if days else None
    for line in PATH.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        ts = datetime.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=pytz.UTC)
        if cutoff and ts < cutoff:
            continue
        r["_ts"] = ts
        r["_date_et"] = ts.astimezone(pytz.timezone("US/Eastern")).date().isoformat()
        rows.append(r)
    return rows


def pct(x):
    return "   –  " if x is None else f"{x * 100:5.2f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None)
    a = ap.parse_args()
    rows = load(a.days)
    if not rows:
        print(f"no rows in {PATH} yet — first checkpoint 02:00 ET after the restart that registered the job")
        return
    by = defaultdict(dict)       # (date, dte) -> label -> row
    for r in rows:
        by[(r["_date_et"], int(r["dte"]))][r["label"]] = r
    print(f"{'date (ET)':<11}{'dte':>4}  {'asia':>8}  {'europe':>8}  {'rth_ref':>8}  {'floor':>6}   spread% (asia/eur/rth)   spot src (asia)")
    tally = {k: {"n": 0, "pass": 0, "ratio": []} for k in ORDER}
    gth_rescues = 0; rth_only = 0
    for (d, dte), labs in sorted(by.items()):
        cells = []
        for k in ORDER:
            r = labs.get(k)
            cells.append(pct(r["ratio_exec"]) if r else "   –  ")
            if r and r.get("ratio_exec") is not None:
                tally[k]["n"] += 1; tally[k]["ratio"].append(r["ratio_exec"])
                if r.get("passes_floor"):
                    tally[k]["pass"] += 1
        floor = next((labs[k]["floor"] for k in ORDER if k in labs), None)
        spreads = "/".join(("–" if not labs.get(k) or labs[k].get("short_spread_pct") is None
                            else f"{labs[k]['short_spread_pct'] * 100:.0f}") for k in ORDER)
        src = labs["asia"]["spot_source"] if "asia" in labs else "–"
        gth_pass = any(labs.get(k, {}).get("passes_floor") for k in ("asia", "europe"))
        rth_pass = labs.get("rth_ref", {}).get("passes_floor")
        if "rth_ref" in labs:
            if gth_pass and not rth_pass:
                gth_rescues += 1
            if rth_pass and not gth_pass:
                rth_only += 1
        print(f"{d:<11}{dte:>4}  {cells[0]:>8}  {cells[1]:>8}  {cells[2]:>8}  {pct(floor):>6}   {spreads:<22}  {src}")
    print()
    for k in ORDER:
        t = tally[k]
        mean = sum(t["ratio"]) / len(t["ratio"]) if t["ratio"] else None
        print(f"{k:<8} quotes {t['n']:>3}  clears floor {t['pass']:>3}  mean ratio {pct(mean)}")
    print(f"\ndays×dte where GTH cleared the floor and the 10:12 reference did not: {gth_rescues}")
    print(f"days×dte where only the 10:12 reference cleared it: {rth_only}")
    print("ratio = (short bid − wing ask) / (width − that credit); the live floor is 1.8% at 1 DTE, 1.4% at 2 DTE.")


if __name__ == "__main__":
    main()
