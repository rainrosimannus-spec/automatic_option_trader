"""Where does a public catalyst actually earn? Signed move per class over 0–10 trading days after the signal, with the signal
and against it, from an immediate entry (first minute bar at/after publication) and from the next open. Read-only; daily
closes cached in data/rumor_horizon_prices.json. Usage: .venv/bin/python scripts/rumor_horizon_study.py [--min-n 10]"""
from __future__ import annotations

import argparse
import json
import math
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import pytz

sys.path.insert(0, str(Path(__file__).resolve().parent.parent)); sys.path.insert(0, str(Path(__file__).resolve().parent))
from rumor_backtest import cached_bars, get  # noqa: E402
from rumor_exit_variants import load_rows  # noqa: E402

ET = pytz.timezone("US/Eastern")
PX = Path("data/rumor_horizon_prices.json")
HORIZONS = [("close d0", 0, "c"), ("open d1", 1, "o"), ("close d1", 1, "c"), ("close d3", 3, "c"), ("close d5", 5, "c"), ("close d10", 10, "c")]


def daily(symbol: str, cache: dict) -> list[dict]:
    if symbol not in cache:
        rows = get("historical-price-eod/full", symbol=symbol, **{"from": "2026-09-15", "to": datetime.now(pytz.UTC).date().isoformat()}) or []
        cache[symbol] = sorted([{"d": r["date"][:10], "o": r["open"], "c": r["close"]} for r in rows if isinstance(r, dict) and r.get("close")], key=lambda r: r["d"])
    return cache[symbol]


def ref_price(symbol, pub_utc, day) -> float | None:
    bars = cached_bars(symbol, day)
    pub_et = pytz.UTC.localize(pub_utc).astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")
    after = [b for b in bars if b["date"] >= pub_et]
    return float(after[0]["open"]) if after else None


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--min-n", type=int, default=10); a = ap.parse_args()
    cache = json.loads(PX.read_text()) if PX.exists() else {}
    rows = load_rows()
    out = defaultdict(lambda: defaultdict(list))        # klass -> horizon label -> signed bp
    nxt = defaultdict(lambda: defaultdict(list))        # from next open
    used = 0
    spy = daily("SPY", cache)
    def spy_move(day_iso, k_from, fld_from, k_to, fld_to):
        i = next((i for i, r in enumerate(spy) if r["d"] >= day_iso), None)
        if i is None or i + max(k_from, k_to) >= len(spy): return None
        return (spy[i + k_to][fld_to] / spy[i + k_from][fld_from] - 1) * 1e4
    adj = defaultdict(lambda: defaultdict(list)); adjn = defaultdict(lambda: defaultdict(list)); month = defaultdict(lambda: defaultdict(list))
    for layer, sym, klass, d, pub, day in rows:
        dl = daily(sym, cache)
        idx = next((i for i, r in enumerate(dl) if r["d"] >= day.isoformat()), None)
        if idx is None or idx + 10 >= len(dl):
            continue
        ref = ref_price(sym, pub, day) if layer == "headline" else dl[idx]["o"]
        if not ref:
            continue
        used += 1
        for label, k, fld in HORIZONS:
            px = dl[idx + k][fld]
            out[klass][label].append(d * (px / ref - 1) * 1e4)
            out["ALL"][label].append(d * (px / ref - 1) * 1e4)
        o1 = dl[idx + 1]["o"]
        for label, k, fld in HORIZONS[2:]:
            px = dl[idx + k][fld]
            raw = d * (px / o1 - 1) * 1e4
            nxt[klass][label].append(raw); nxt["ALL"][label].append(raw)
            sm = spy_move(day.isoformat(), 1, "o", k, fld)
            if sm is not None:
                adjn[klass][label].append(raw - d * sm); adjn["ALL"][label].append(raw - d * sm)
                if label == "close d5":
                    month[klass][day.strftime("%Y-%m")].append(raw - d * sm)
        for label, k, fld in HORIZONS:
            sm = spy_move(day.isoformat(), 0, "o", k, fld)
            if sm is not None:
                adj[klass][label].append(d * (dl[idx + k][fld] / ref - 1) * 1e4 - d * sm); adj["ALL"][label].append(d * (dl[idx + k][fld] / ref - 1) * 1e4 - d * sm)
    PX.write_text(json.dumps(cache))
    print(f"{used} signals with daily prices through d+10\n")
    def table(title, data, labels):
        print(title); print(f"{'class':18s} {'n':>4s} " + " ".join(f"{l:>16s}" for l in labels)); print("  (mean bp / t-stat / % with signal)")
        for klass, h in sorted(data.items(), key=lambda kv: -len(next(iter(kv[1].values())))):
            n = len(next(iter(h.values())))
            if n < a.min_n: continue
            cells = []
            for l in labels:
                v = h[l]; m = st.mean(v); sd = st.pstdev(v) or 1.0; t = m / (sd / math.sqrt(len(v)))
                cells.append(f"{m:6.0f} {t:4.1f} {100*sum(1 for x in v if x>0)/len(v):3.0f}%")
            print(f"{klass:18s} {n:4d} " + " ".join(f"{c:>16s}" for c in cells))
        print()
    table("A. entry at the signal (first bar after publication; footprints: the next open)", out, [l for l, *_ in HORIZONS])
    table("B. entry at the NEXT open (d1), held to:", nxt, [l for l, *_ in HORIZONS[2:]])
    table("C. MARKET-ADJUSTED (minus SPY over the same window), entry at the signal", adj, [l for l, *_ in HORIZONS])
    table("D. MARKET-ADJUSTED, entry at the NEXT open", adjn, [l for l, *_ in HORIZONS[2:]])
    print("E. next-open → close d5, market-adjusted, by signal month (mean bp / n):")
    for klass in ("gov_contract", "short_pressure", "trial_terminated", "earnings_beat", "guidance_up", "takeover"):
        print(f"  {klass:18s} " + "  ".join(f"{m}: {st.mean(v):5.0f}/{len(v):<3d}" for m, v in sorted(month[klass].items())))
    print()
    print("Sign: + = the stock moved in the signal's direction (a FADE earns the negative of these numbers). |t| ≥ 2 ≈ not noise.")


if __name__ == "__main__":
    main()
