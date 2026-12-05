#!/usr/bin/env python3
"""Three XSP-sleeve ideas from Rain's colleague (2026-12-05), tested on the 20-year real-SPY-OHLC model
(scripts/xsp_afternoon_dte2_model.py: flat-VIX BSM, credits calibrated to the live chain log, live rules).
  A. per-spread max loss 0.25 / 0.5 / 1.0 % of NLV vs the live 3.33 %
  B. strike sigma = max(realised, implied) / EWMA(0.94) / VIX / realised vs the live min(realised, implied)
  C. a minimum net-credit / max-loss ratio on top of the 0.15 bid floor
  .venv/bin/python scripts/xsp_colleague_abc_model.py
"""
import sys, math, statistics as st, json
src = open("scripts/xsp_afternoon_dte2_model.py").read().split("\nV = {")[0]
# C needs a hook the base model lacks: a credit / max-loss floor beside the bid floor (both scans)
src = src.replace("if bid < MINBID * Sp / 730: am_floor += 1", "if bid < MINBID * Sp / 730 or (RATIO_AM and credit / (width - credit) < RATIO_AM): am_floor += 1")
src = src.replace("if bid < MINBID * Sp / 730: pm_floor += 1", "if bid < MINBID * Sp / 730 or (RATIO_PM and credit / (width - credit) < RATIO_PM): pm_floor += 1")
assert src.count("RATIO_AM and") == 1 and src.count("RATIO_PM and") == 1
g = {"RATIO_AM": 0.0, "RATIO_PM": 0.0}; sys.argv = ["x"]; exec(src, g)
run, days, closes, vix = g["run"], g["days"], g["closes"], g["vix"]

# B: EWMA sigma (lambda 0.94, RiskMetrics) as an extra mode
_sig20, _ewma_cache = g["sig20"], {}
def ewma(i):
    if i not in _ewma_cache:
        var = _sig20(i) ** 2
        for j in range(i - 60, i):
            if j < 1: continue
            r = math.log(closes[days[j]] / closes[days[j - 1]]); var = 0.94 * var + 0.06 * r * r
        _ewma_cache[i] = math.sqrt(var)
    return _ewma_cache[i]
def sigma_of(i, v, smode):
    sr = _sig20(i); si = v / 100 / math.sqrt(252)
    return {"real": sr, "vix": si, "min": min(sr, si), "max": max(sr, si), "ewma": ewma(i), "avg": (sr + si) / 2}[smode]
g["sigma_of"] = sigma_of

LIVE = dict(pm_dte=2, max_open=3, m=0.10 / 3, smode="min")
WINDOWS = [("all", "2005-11-01", "2026-11-27"), ("gfc08", "2008-09-01", "2008-12-31"), ("volm18", "2018-01-20", "2018-03-10"),
           ("q4-18", "2018-10-01", "2018-12-31"), ("covid", "2020-02-15", "2020-04-30"), ("bear22", "2022-01-01", "2022-12-31"),
           ("tariff25", "2025-03-01", "2025-04-30"), ("bull21", "2021-01-01", "2021-12-31"), ("2024", "2024-01-01", "2024-12-31"),
           ("nov26", "2026-11-09", "2026-11-27")]
def table(title, variants):
    print(f"\n{title}\n{'%/yr of NLV':44s}" + "".join(f"{w:>8s}" for w, *_ in WINDOWS) + " | maxDD  trades/yr")
    for name, (kw, ratio) in variants.items():
        g["RATIO_AM"], g["RATIO_PM"] = (ratio if isinstance(ratio, tuple) else (ratio, ratio))
        R = {w: run(a, b, **kw) for w, a, b in WINDOWS}
        y = R["all"]["days"] / 252
        print(f"{name:44s}" + "".join(f"{R[w]['ret']:8.1f}" for w, *_ in WINDOWS) + f" | {R['all']['dd']:5.1f} {(R['all']['am'] + R['all']['pm']) / y:6.0f}")
    g["RATIO_AM"] = g["RATIO_PM"] = 0.0

table("A. per-spread max loss (AM 1-DTE + PM 2-DTE, max_open 3, sigma min) — NLV 200k, whole spreads only", {
    "0.25% NLV ($500: below one spread's max loss)": ({**LIVE, "m": 0.0025}, 0),
    "0.50% NLV ($1k: still below one spread)":       ({**LIVE, "m": 0.005}, 0),
    "1.00% NLV (~1 spread per scan)":                ({**LIVE, "m": 0.01}, 0),
    "2.00% NLV":                                     ({**LIVE, "m": 0.02}, 0),
    "3.33% NLV (LIVE, 10% sleeve total)":            (LIVE, 0),
})
table("B. strike sigma source (live setup)", {
    "min(realised, implied)  LIVE":  (LIVE, 0),
    "realised sigma20 (pre 12-02)":  ({**LIVE, "smode": "real"}, 0),
    "VIX-implied only":              ({**LIVE, "smode": "vix"}, 0),
    "average of the two":            ({**LIVE, "smode": "avg"}, 0),
    "max(realised, implied)":        ({**LIVE, "smode": "max"}, 0),
    "EWMA(0.94) realised":           ({**LIVE, "smode": "ewma"}, 0),
})
table("C. minimum net credit / max loss (live setup, on top of the 0.15 bid floor)", {
    "no ratio floor  LIVE":  (LIVE, 0),
    "credit >= 0.5% of max loss": (LIVE, 0.005),
    "credit >= 1.0% of max loss": (LIVE, 0.01),
    "credit >= 1.5% of max loss": (LIVE, 0.015),
    "credit >= 2.0% of max loss": (LIVE, 0.02),
    "credit >= 3.0% of max loss": (LIVE, 0.03),
    "AM >= 1.8% / PM >= 1.4% (breakeven x1.25)": (LIVE, (0.018, 0.014)),
    "AM >= 2.0% / PM >= 1.5%":                 (LIVE, (0.02, 0.015)),
})
# what ratio the model's trades actually carry (all window, live setup), for the floor to be read against
g["RATIO_AM"] = g["RATIO_PM"] = 0.0
ratios = []
_price = g["price"]
def price_rec(Sp, K, W, iv, T):
    bid, credit = _price(Sp, K, W, iv, T)
    if bid >= 0.15 * Sp / 730: ratios.append(credit / (K - W - credit))
    return bid, credit
g["price"] = price_rec
run("2005-11-01", "2026-11-27", **LIVE)
q = st.quantiles(ratios, n=10)
print(f"\nmodel credit / max-loss ratio of the trades it sells: median {st.median(ratios):.2%}, p10 {q[0]:.2%}, p90 {q[8]:.2%} (n={len(ratios)})")
print("live fills so far (net credit / max loss): 11-30 0.18/21.8 = 0.8%, 12-03 AM 0.22/21.8 = 1.0%, 12-03 PM 0.18/21.8 = 0.8%, 12-04 0.34/21.7 = 1.6%")
