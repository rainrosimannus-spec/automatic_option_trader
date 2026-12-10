#!/usr/bin/env python
"""Dry run of the Scottish playbook on the last two months of REAL market data (Rain 2026-12-10:
"run the dry run on last 2 months actual market data, to testing your playbook; save it for yourself").

Real: SPY/SPX/VIX daily OHLC (FMP, data/scottish_replay_prices.json), the regime classification from them,
XSP = SPX/10. Modelled: option prices — there is no history of XSP quotes, so every spread is priced with
Black-Scholes at the day's close using the VIX close as 30-day ATM vol plus a put skew of SKEW vol points per
1% OTM, filled at mid less SLIP of the credit, $1/contract/leg commission, marked daily, settled at intrinsic.
Treat the P&L as a mechanics check of the regime → tactic map, not as a return forecast.

Usage: .venv/bin/python scripts/scottish_playbook_replay.py [--from 2026-10-09] [--to 2026-12-09] [--nlv 10000]
Writes data/scottish_playbook_replay_<to>.json and prints the summary tables.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path

PRICES = Path("data/scottish_replay_prices.json")
SKEW = 0.8          # vol points per 1% OTM (SPX 30-day put skew, typical 0.6-1.0)
SLIP = 0.03         # 3% of the credit given up vs mid
COMM = 1.0          # $ per contract per leg
R = 0.04


def _N(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs(spot: float, k: float, t: float, iv: float, right: str) -> float:
    if t <= 0 or iv <= 0:
        return max(0.0, (k - spot) if right == "P" else (spot - k))
    d1 = (math.log(spot / k) + (R + 0.5 * iv * iv) * t) / (iv * math.sqrt(t))
    d2 = d1 - iv * math.sqrt(t)
    if right == "P":
        return k * math.exp(-R * t) * _N(-d2) - spot * _N(-d1)
    return spot * _N(d1) - k * math.exp(-R * t) * _N(d2)


def iv_for(vix: float, spot: float, k: float) -> float:
    otm_pct = max(0.0, (spot - k) / spot * 100.0)
    return (vix + SKEW * otm_pct) / 100.0


def load() -> dict[str, dict[str, dict]]:
    raw = json.loads(PRICES.read_text())
    out = {}
    for sym, rows in raw.items():
        out[sym] = {r["date"]: r for r in rows}
    return out


def regime(spy: list[dict], vix: list[dict], i: int) -> tuple[str, dict]:
    """Classify day i from data up to and including its close (used for decisions at that close)."""
    closes = [r["close"] for r in spy[: i + 1]]
    c = closes[-1]
    ma200 = sum(closes[-200:]) / min(200, len(closes))
    ma200_prev = sum(closes[-220:-20]) / min(200, len(closes[-220:-20])) if len(closes) > 40 else ma200
    hi252 = max(closes[-252:])
    dd = c / hi252 - 1
    v = vix[i]["close"]
    v5 = vix[i - 5]["close"] if i >= 5 else v
    vpeak15 = max(r["close"] for r in vix[max(0, i - 15): i + 1])
    chg5 = c / closes[-6] - 1 if len(closes) > 6 else 0.0
    info = {"close": c, "ma200": round(ma200, 2), "dd": round(dd, 4), "vix": v, "chg5": round(chg5, 4)}
    if v >= 30 and v >= v5:
        return "panic", info
    if vpeak15 >= 30 and v < 0.8 * vpeak15:
        return "post_spike", info
    if c < ma200 and ma200 < ma200_prev:
        return "bear", info
    if dd <= -0.05:
        return "correction", info
    if 20 <= v < 25 or abs(c / ma200 - 1) < 0.015:
        return "choppy", info
    return "calm", info


# tactic policy per regime: (open index_premium?, max open spreads, sigma multiple for the short strike)
POLICY = {
    "calm":        (True, 2, 0.75),      # short strike ~0.75σ30 below (≈ 25-delta): the premium is there in calm tape (Israelov-Nielsen)
    "choppy":      (True, 1, 1.0),
    "correction":  (True, 2, 0.75),
    "post_spike":  (True, 2, 0.75),
    "panic":       (False, 0, 0.0),
    "bear":        (False, 0, 0.0),
}


def run(d0: str, d1: str, nlv0: float) -> dict:
    px = load()
    spy = [px["SPY"][d] for d in sorted(px["SPY"])]
    vix_by = px["^VIX"]; spx_by = px["^SPX"]
    days = [r["date"] for r in spy]
    vix = [vix_by.get(d) or {"close": vix[-1]["close"] if vix else 20.0, "open": 20.0} for d in days] if False else []
    for d in days:
        v = vix_by.get(d)
        vix.append(v if v else (vix[-1] if vix else {"close": 20.0, "open": 20.0}))
    i0 = next(i for i, d in enumerate(days) if d >= d0)
    i1 = max(i for i, d in enumerate(days) if d <= d1)
    cash = nlv0
    spreads: list[dict] = []        # open XSP put verticals
    trades: list[dict] = []
    curve: list[dict] = []
    by_tactic = {"index_premium": {"trades": 0, "wins": 0, "pnl": 0.0, "comm": 0.0},
                 "reversal": {"trades": 0, "wins": 0, "pnl": 0.0, "comm": 0.0}}
    regimes_seen: dict[str, int] = {}
    for i in range(i0, i1 + 1):
        d = days[i]
        s = spy[i]; v = vix[i]
        xsp = (spx_by.get(d) or {"close": s["close"] * 10.03})["close"] / 10.0
        xsp_open = (spx_by.get(d) or {"open": s["open"] * 10.03})["open"] / 10.0
        xsp_high = (spx_by.get(d) or {"high": s["high"] * 10.03})["high"] / 10.0
        reg, info = regime(spy, vix, i)
        regimes_seen[reg] = regimes_seen.get(reg, 0) + 1
        today = date.fromisoformat(d)

        # ── reversal tactic: gap-down > 1% → 0-DTE ATM XSP call at the open, sell at +1% touch, else expire ──
        prev_close = spy[i - 1]["close"]
        if s["open"] < prev_close * 0.99:
            k = round(xsp_open)
            iv0 = v["open"] / 100.0 if v.get("open") else v["close"] / 100.0
            prem = bs(xsp_open, k, 1 / 365, iv0 * 1.1, "C")            # 0-DTE quoted rich vs 30-day vol
            cost = prem * 100 * (1 + SLIP) + COMM
            if cost <= 0.05 * (cash):
                if s["high"] >= s["open"] * 1.01:
                    exit_px = bs(xsp_open * 1.01, k, 0.5 / 365, iv0 * 1.1, "C")
                    proceeds = exit_px * 100 * (1 - SLIP) - COMM
                else:
                    proceeds = max(0.0, xsp - k) * 100 - (COMM if xsp > k else 0.0)
                pnl = proceeds - cost
                cash += pnl
                t = by_tactic["reversal"]; t["trades"] += 1; t["wins"] += pnl > 0; t["pnl"] += pnl; t["comm"] += 2 * COMM
                trades.append({"date": d, "tactic": "reversal", "what": f"0DTE XSP {k}C gap {s['open']/prev_close-1:+.2%}", "pnl": round(pnl, 2)})

        # ── manage open spreads at the close ──
        still = []
        for sp in spreads:
            dte = (sp["expiry"] - today).days
            t = max(dte, 0) / 365
            if dte <= 0:
                value = max(0.0, sp["ks"] - xsp) - max(0.0, sp["kl"] - xsp)
                pnl = (sp["credit"] - value) * 100 * sp["n"]
                cash += sp["credit"] * 100 * sp["n"] - value * 100 * sp["n"]     # credit was not yet booked in cash
                tt = by_tactic["index_premium"]; tt["trades"] += 1; tt["wins"] += pnl > 0; tt["pnl"] += pnl
                trades.append({"date": d, "tactic": "index_premium", "what": f"settle {sp['desc']}", "pnl": round(pnl, 2)})
                continue
            value = bs(xsp, sp["ks"], t, iv_for(v["close"], xsp, sp["ks"]), "P") - bs(xsp, sp["kl"], t, iv_for(v["close"], xsp, sp["kl"]), "P")
            if value <= sp["credit"] * 0.4:                                   # 60% of the credit earned → close
                cost = value * 100 * sp["n"] * (1 + SLIP) + 2 * COMM * sp["n"]
                pnl = sp["credit"] * 100 * sp["n"] - cost
                cash += sp["credit"] * 100 * sp["n"] - cost
                tt = by_tactic["index_premium"]; tt["trades"] += 1; tt["wins"] += pnl > 0; tt["pnl"] += pnl; tt["comm"] += 2 * COMM * sp["n"]
                trades.append({"date": d, "tactic": "index_premium", "what": f"close {sp['desc']} at {value:.2f}", "pnl": round(pnl, 2)})
                continue
            sp["mark"] = value
            still.append(sp)
        spreads = still

        # ── open new spreads per the regime policy ──
        allowed, max_open, sig_k = POLICY[reg]
        nlv_now = cash + sum((sp["credit"] - sp["mark"]) * 100 * sp["n"] for sp in spreads)
        if allowed and len(spreads) < max_open and not any(sp["opened"] == d for sp in spreads):
            sigma30 = v["close"] / 100.0 * math.sqrt(30 / 365)
            ks = math.floor(xsp * (1 - sig_k * sigma30))
            width = max(5, min(round(xsp * 0.02), int(0.10 * nlv_now // 100)))   # ≤ 2% of spot and ≤ 10% of NLV at full loss
            kl = ks - width
            expiry = today + timedelta(days=30)
            credit_mid = bs(xsp, ks, 30 / 365, iv_for(v["close"], xsp, ks), "P") - bs(xsp, kl, 30 / 365, iv_for(v["close"], xsp, kl), "P")
            credit = credit_mid * (1 - SLIP) - 2 * COMM / 100
            max_loss = (width - credit) * 100
            if credit >= 0.08 * width and max_loss <= 0.10 * nlv_now:         # floor: ≥8% of width as credit, ≤10% NLV at risk
                sp = {"opened": d, "expiry": expiry, "ks": ks, "kl": kl, "credit": credit, "n": 1, "mark": credit_mid,
                      "desc": f"XSP {expiry:%m%d} {ks}/{kl}P cr {credit:.2f} ({reg}, VIX {v['close']})"}
                spreads.append(sp)
                by_tactic["index_premium"]["comm"] += 2 * COMM
                trades.append({"date": d, "tactic": "index_premium", "what": f"open {sp['desc']}", "pnl": 0.0})
        nlv_now = cash + sum((sp["credit"] - sp["mark"]) * 100 * sp["n"] for sp in spreads)
        curve.append({"date": d, "regime": reg, "nlv": round(nlv_now, 2), "spy": s["close"], "vix": v["close"], "open_spreads": len(spreads), **info})
    # open spreads at the end: mark-to-market, listed
    open_list = [{"desc": sp["desc"], "mark": round(sp["mark"], 2), "unrl": round((sp["credit"] - sp["mark"]) * 100 * sp["n"], 2)} for sp in spreads]
    nlv_end = curve[-1]["nlv"]
    spy_ret = spy[i1]["close"] / spy[i0 - 1]["close"] - 1
    res = {"window": [days[i0], days[i1]], "nlv0": nlv0, "nlv_end": nlv_end, "ret_pct": round((nlv_end / nlv0 - 1) * 100, 2),
           "spy_ret_pct": round(spy_ret * 100, 2), "max_dd_pct": round(min(0.0, min(c["nlv"] / max(x["nlv"] for x in curve[: j + 1]) - 1 for j, c in enumerate(curve))) * 100, 2),
           "regimes": regimes_seen, "by_tactic": {k: {**t, "pnl": round(t["pnl"], 2), "wins": int(t["wins"])} for k, t in by_tactic.items()},
           "trades": trades, "open_at_end": open_list, "curve": curve,
           "assumptions": {"skew_pts_per_pct_otm": SKEW, "slip": SLIP, "comm_per_leg": COMM, "r": R, "xsp": "SPX/10", "pricing": "Black-Scholes at close, VIX close as 30d ATM vol"}}
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="d0", default="2026-10-09")
    ap.add_argument("--to", dest="d1", default="2026-12-09")
    ap.add_argument("--nlv", type=float, default=10000.0)
    a = ap.parse_args()
    res = run(a.d0, a.d1, a.nlv)
    out = Path(f"data/scottish_playbook_replay_{a.d1}.json")
    out.write_text(json.dumps(res, indent=1, default=str))
    print(f"window {res['window'][0]} → {res['window'][1]}   NLV {res['nlv0']:.0f} → {res['nlv_end']:.0f} ({res['ret_pct']:+.2f}%)   SPY {res['spy_ret_pct']:+.2f}%   max DD {res['max_dd_pct']:.2f}%")
    print("regime days:", res["regimes"])
    for k, t in res["by_tactic"].items():
        print(f"  {k:15s} trades {t['trades']:3d}  wins {t['wins']:3d}  pnl {t['pnl']:+9.2f}  commissions {t['comm']:.0f}")
    print("trades:")
    for t in res["trades"]:
        print(f"  {t['date']} {t['tactic']:14s} {t['pnl']:+8.2f}  {t['what']}")
    if res["open_at_end"]:
        print("open at end:", res["open_at_end"])
    # regime timeline, compressed
    tl, last = [], None
    for c in res["curve"]:
        if c["regime"] != last:
            tl.append(f"{c['date'][5:]} {c['regime']} (SPY {c['spy']:.0f}, VIX {c['vix']:.1f})"); last = c["regime"]
    print("regime timeline:", " → ".join(tl))
    print("saved", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
