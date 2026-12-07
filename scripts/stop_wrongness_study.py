"""Stop wrongness study (Rain 2026-12-07: "integrate the wrongness estimation proactively on stops").

Question: when a wheel lot reaches the 20% stop line, how often is SELLING wrong (the stock is
higher 10 / 20 / 60 trading days later), and does anything observable AT THAT MOMENT separate
the bounces from the breaks? Read-only, on the point-in-time store (S&P 500 ∪ Nasdaq-100
members, daily closes 2016-2026, data/marswalk_pit.db) + SPY OHLC.

Event = a put sold 2.5% OTM on day t0 (weekly sampling, name a member at t0, close ≥ $30), assigned
(close 3 bars later ≤ strike), and the first close within 120 bars ≤ 0.80 × strike = the stop.
One event per name per 60 bars. Features at the stop bar:
  gap      worst single-day close-to-close drop in the 5 bars up to the stop (≥ 8% = news gap)
  speed    bars from assignment to stop (≤ 10 = fast)
  market   SPY drawdown from its 60-bar high at the stop bar (≥ 8% = market sell-off)
  mom12    name's 252-bar return before t0 (≥ +20% = strong)
  below200 name's close below its own 200-bar mean at the stop
Outcome: close at +10/+20/+60 bars vs the stop price. WRONG = higher (holding beat selling).
Also: share that fell ANOTHER 20% within 60 bars (the bag the stop exists to prevent).

Usage: .venv/bin/python scripts/stop_wrongness_study.py [--stop 0.20] [--otm 0.025]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

H = (10, 20, 60)


def load_bars(db: Path) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Delisted/acquired names (series ending before the store's last date) are padded with their
    last close over the store's remaining trading dates, so a bankruptcy in the final 60 bars is an
    event with its real outcome, not a dropped row (survivorship guard)."""
    con = sqlite3.connect(db)
    all_dates = np.array([d for d, in con.execute("select distinct date from pit_bars order by date")])
    out = {}
    PAD = {}
    for sym, in con.execute("select distinct symbol from pit_bars"):
        rows = con.execute("select date, close from pit_bars where symbol=? order by date", (sym,)).fetchall()
        if len(rows) < 400:
            continue
        d = np.array([r[0] for r in rows]); c = np.array([float(r[1]) for r in rows])
        if d[-1] < all_dates[-61]:
            extra = all_dates[all_dates > d[-1]]
            d = np.concatenate([d, extra]); c = np.concatenate([c, np.full(len(extra), c[-1])])
            PAD[sym] = rows[-1][0]
        out[sym] = (d, c)
    load_bars.padded = PAD
    return out


def spy_series(path: Path) -> tuple[np.ndarray, np.ndarray]:
    d = json.loads(path.read_text())
    ds = sorted(d)
    return np.array(ds), np.array([float(d[k][3]) for k in ds])


def _gate_outcome(c, dates, t1, strike, stop, px, spy_idx, spy_dd, gate, hard) -> tuple[float, int]:
    line, hard_line = strike * (1 - stop), strike * (1 - hard)
    last = min(t1 + 60, len(c) - 1)            # same 60-bar window as the hold comparison
    for t in range(t1, last + 1):
        si = spy_idx.get(dates[t])
        in_selloff = si is not None and spy_dd[si] >= gate
        if c[t] <= hard_line:
            return float(c[t] / px - 1), t - t1
        if not in_selloff and c[t] <= line:
            return float(c[t] / px - 1), t - t1   # gate open, lot still at/under the line → the stop sells
    return float(c[last] / px - 1), last - t1    # still held at +60 (the wheel goes on working the lot)


def _hold_outcome(c, t1, line, px) -> float:
    path = c[t1 + 1:t1 + 61]
    hit = np.where(path <= line)[0]
    if len(hit):
        return float(path[int(hit[0])] / px - 1)
    return float(path[-1] / px - 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stop", type=float, default=0.20)
    ap.add_argument("--otm", type=float, default=0.025)
    ap.add_argument("--step", type=int, default=5)
    a = ap.parse_args()
    from src.marswalk.pit_universe import load_constituents, members_asof
    cons = load_constituents()
    bars = load_bars(ROOT / "data/marswalk_pit.db")
    spy_d, spy_c = spy_series(ROOT / "data/spy_ohlc_20y.json")
    spy_idx = {d: i for i, d in enumerate(spy_d)}
    spy_hi60 = np.array([spy_c[max(0, i - 60):i + 1].max() for i in range(len(spy_c))])
    spy_dd = 1.0 - spy_c / spy_hi60

    events = []
    member_cache: dict[str, set] = {}
    for sym, (dates, c) in bars.items():
        n = len(c)
        ma200 = np.convolve(c, np.ones(200) / 200, mode="full")[:n]
        last_event_bar = -10_000
        for t0 in range(252, n - 130, a.step):
            if t0 - last_event_bar < 60 or c[t0] < 30:
                continue
            ym = dates[t0][:7]
            if ym not in member_cache:
                member_cache[ym] = members_asof(cons, dates[t0])
            if sym not in member_cache[ym]:
                continue
            strike = c[t0] * (1 - a.otm)
            if c[t0 + 3] > strike:
                continue                       # put expired OTM, no lot
            t_assign = t0 + 3
            line = strike * (1 - a.stop)
            hit = np.where(c[t_assign:t_assign + 120] <= line)[0]
            if len(hit) == 0:
                continue
            t1 = t_assign + int(hit[0])
            if t1 + 60 >= n:
                continue
            last_event_bar = t1
            px = c[t1]
            rets5 = c[t1 - 5:t1 + 1][1:] / c[t1 - 5:t1 + 1][:-1] - 1
            si = spy_idx.get(dates[t1])
            ev = {
                "sym": sym, "date": dates[t1], "px": px,
                "gap": float(-rets5.min()),
                "speed": t1 - t_assign,
                "market": float(spy_dd[si]) if si is not None else np.nan,
                "mom12": float(c[t0] / c[t0 - 252] - 1),
                "below200": bool(c[t1] < ma200[t1]) if t1 >= 199 else False,
                "fwd": {h: float(c[t1 + h] / px - 1) for h in H},
                "another20": bool(c[t1:t1 + 61].min() <= px * (1 - a.stop)),
                "strike": float(strike),
                # outcome of HOLDING past the 20% line with a deeper hard line L (from the strike):
                # exit at the first close ≤ L within 60 bars, else the +60 close
                "hold": {str(L): _hold_outcome(c, t1, strike * (1 - L), px) for L in (0.30, 0.40, 1.0)},
                # the exact candidate rule: while SPY is ≥ gate below its 60-bar high the lot is HELD;
                # it is sold at the first bar where the market gate is open AND the close is still ≤ the
                # 20% line; a hard line (from the strike) always sells; max 120 bars then sold at close
                "gate": {f"{g:.2f}/{hard:.2f}": _gate_outcome(c, dates, t1, strike, a.stop, px, spy_idx, spy_dd, g, hard)
                         for g in (0.05, 0.08, 0.10) for hard in (0.35, 0.40, 0.50)},
            }
            events.append(ev)

    events.sort(key=lambda e: e["date"])
    pad = getattr(load_bars, "padded", {})
    n_pad = sum(1 for e in events if e["sym"] in pad and e["date"] >= pad[e["sym"]][:0] and e["date"] > sorted(pad.values())[0][:0])
    print(f"delisted/acquired names padded with their last close: {len(pad)}; events on those names: "
          f"{sum(1 for e in events if e['sym'] in pad)} (held through the delisting: "
          f"{sum(1 for e in events if e['sym'] in pad and e['date'] >= pad[e['sym']][:7])})")
    print(f"events: {len(events)} stop hits (strike {a.otm:.1%} OTM, stop {a.stop:.0%}), "
          f"{len({e['sym'] for e in events})} names, {events[0]['date'] if events else ''} → {events[-1]['date'] if events else ''}\n")

    def table(title, groups: dict[str, list]):
        print(title)
        print(f"  {'group':34} {'n':>5} " + " ".join(f"{'wrong+%d' % h:>9} {'med+%d' % h:>7}" for h in H) + f" {'fell20%':>8}")
        for g, evs in groups.items():
            if not evs:
                continue
            cells = []
            for h in H:
                f = np.array([e["fwd"][h] for e in evs])
                cells.append(f"{(f > 0).mean():9.0%} {np.median(f):+7.1%}")
            a20 = np.mean([e["another20"] for e in evs])
            print(f"  {g:34} {len(evs):5d} " + " ".join(cells) + f" {a20:8.0%}")
        print()

    table("ALL stop hits", {"all": events})
    f60 = np.array([e["fwd"][60] for e in events])
    print(f"+60 distribution if HELD instead of sold: mean {f60.mean():+.1%}  p10 {np.percentile(f60,10):+.1%}  "
          f"p25 {np.percentile(f60,25):+.1%}  share ≤ −30% {(f60 <= -0.30).mean():.0%}  share ≥ +20% {(f60 >= 0.20).mean():.0%}\n")

    def strategies(title, evs):
        """Mean outcome per event, % of the position at the stop price (sell at the line = 0)."""
        if not evs:
            return
        rows = {
            "sell at 20% (live)": np.zeros(len(evs)),
            "hold 60 bars, no line": np.array([e["hold"]["1.0"] for e in evs]),
            "hold, hard line 30% from strike": np.array([e["hold"]["0.3"] for e in evs]),
            "hold, hard line 40% from strike": np.array([e["hold"]["0.4"] for e in evs]),
            "hold only in market sell-off ≥8%, else sell": np.array([e["hold"]["1.0"] if e["market"] >= 0.08 else 0.0 for e in evs]),
            "hold in sell-off (line 40%), else sell": np.array([e["hold"]["0.4"] if e["market"] >= 0.08 else 0.0 for e in evs]),
            "hold unless news gap ≥8% (line 40%)": np.array([0.0 if e["gap"] >= 0.08 else e["hold"]["0.4"] for e in evs]),
        }
        print(f"{title} (n={len(evs)}) — mean / p10 / worst outcome vs selling at the line, before carry (~1.4% per 60 bars)")
        for k, v in rows.items():
            print(f"  {k:46} mean {v.mean():+6.1%}  p10 {np.percentile(v,10):+6.1%}  worst {v.min():+6.1%}  share<−20% {(v < -0.20).mean():4.0%}")
        print()

    def gates(title, evs):
        if not evs:
            return
        print(f"{title} (n={len(evs)}) — market gate: hold while SPY ≥ gate% below its 60-bar high, sell at the first bar with the gate open and the lot still ≤ the 20% line; hard line always sells; else held to +60")
        for k in sorted(evs[0]["gate"]):
            v = np.array([e["gate"][k][0] for e in evs]); d = np.array([e["gate"][k][1] for e in evs])
            held = d > 0
            print(f"  gate {k[:4]} / hard {k[5:]}   mean {v.mean():+6.1%}  p10 {np.percentile(v,10):+6.1%}  worst {v.min():+6.1%}  "
                  f"share<−20% {(v < -0.20).mean():4.0%}  held {held.mean():4.0%} of events, median {int(np.median(d[held])) if held.any() else 0} bars")
        print()

    gates("MARKET-GATE RULE, all events", events)
    gates("MARKET-GATE RULE, 2022", [e for e in events if e["date"][:4] == "2022"])
    gates("MARKET-GATE RULE, 2020", [e for e in events if e["date"][:4] == "2020"])
    gates("MARKET-GATE RULE, 2025", [e for e in events if e["date"][:4] == "2025"])
    gates("MARKET-GATE RULE, 2026", [e for e in events if e["date"][:4] == "2026"])
    print("MARKET-GATE gate 0.08 / hard 0.40 by year — mean vs selling at the line (sell = 0), share<−20%, held share")
    for y in sorted({e["date"][:4] for e in events}):
        evs = [e for e in events if e["date"][:4] == y]
        v = np.array([e["gate"]["0.08/0.40"][0] for e in evs]); d = np.array([e["gate"]["0.08/0.40"][1] for e in evs])
        h = np.array([e["hold"]["1.0"] for e in evs])
        print(f"  {y}  n {len(evs):4d}  gate mean {v.mean():+6.1%}  p10 {np.percentile(v,10):+6.1%}  worst {v.min():+6.1%}  "
              f"<−20% {(v < -0.20).mean():3.0%}  held {(d > 0).mean():3.0%}   | plain hold-60 mean {h.mean():+6.1%}")
    print()
    strategies("STRATEGY COMPARISON, all events", events)
    strategies("STRATEGY COMPARISON, 2022 only (the long bear)", [e for e in events if e["date"][:4] == "2022"])
    strategies("STRATEGY COMPARISON, 2020 only (the V)", [e for e in events if e["date"][:4] == "2020"])
    strategies("STRATEGY COMPARISON, calm market < 3%", [e for e in events if e["market"] < 0.03])
    table("by gap (worst 1-day drop in the last 5 bars)", {
        "news gap ≥ 8%": [e for e in events if e["gap"] >= 0.08],
        "no gap < 8%": [e for e in events if e["gap"] < 0.08]})
    table("by speed (bars assignment → stop)", {
        "fast ≤ 10 bars": [e for e in events if e["speed"] <= 10],
        "slow > 10 bars": [e for e in events if e["speed"] > 10]})
    table("by market (SPY drawdown from 60-bar high at the stop)", {
        "market sell-off ≥ 8%": [e for e in events if e["market"] >= 0.08],
        "market dip 3–8%": [e for e in events if 0.03 <= e["market"] < 0.08],
        "market calm < 3%": [e for e in events if e["market"] < 0.03]})
    table("by 12-month momentum before the put", {
        "strong ≥ +20%": [e for e in events if e["mom12"] >= 0.20],
        "flat −20…+20%": [e for e in events if -0.20 <= e["mom12"] < 0.20],
        "weak < −20%": [e for e in events if e["mom12"] < -0.20]})
    table("by own 200-bar mean at the stop", {
        "below own MA200": [e for e in events if e["below200"]],
        "above own MA200": [e for e in events if not e["below200"]]})
    table("two-way: market × gap", {
        "sell-off ≥8% & no gap": [e for e in events if e["market"] >= 0.08 and e["gap"] < 0.08],
        "sell-off ≥8% & gap": [e for e in events if e["market"] >= 0.08 and e["gap"] >= 0.08],
        "calm/dip & no gap": [e for e in events if e["market"] < 0.08 and e["gap"] < 0.08],
        "calm/dip & gap": [e for e in events if e["market"] < 0.08 and e["gap"] >= 0.08]})
    table("by year", {y: [e for e in events if e["date"][:4] == y] for y in sorted({e["date"][:4] for e in events})})

    out = ROOT / "data/stop_wrongness_events.json"
    out.write_text(json.dumps(events, default=float))
    print(f"events written to {out}")
    print("read: 'wrong' = the stock is higher N bars after the stop (holding beat selling); 'fell20%' = "
          "it dropped another 20% within 60 bars (the bag the stop prevents). A rule is proactive when "
          "a feature observable at the stop bar splits these two columns.")


if __name__ == "__main__":
    main()
