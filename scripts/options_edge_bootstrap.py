#!/usr/bin/env python3
"""Is the options account's result distinguishable from zero? (Rain 2026-12-05, "do both")

  .venv/bin/python scripts/options_edge_bootstrap.py

Two views, both read-only:
  1. ACCOUNT level — daily NLV from account_snapshots (EUR base), converted to USD at the FMP EURUSD close
     (the February rule is judged in USD). Stationary block bootstrap (mean block 5 days, 20,000 resamples)
     of the daily log-returns → confidence interval of the window return, the p-value of the observed return
     under "no edge" (returns re-centred to zero), and the edge the February test can resolve.
  2. TRADE level — the 162 real put fills 06-15…11-03 (data/replay_real_puts_20261104.json): premium minus
     intrinsic at expiry per contract (cash-settled view, no CC income, no stock leg). Ordinary bootstrap of the
     per-contract P&L → CI of the total and of the mean per contract.
"""
import json, math, random, sqlite3, statistics as st, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
random.seed(20261205)
ROOT = Path(__file__).resolve().parents[1]

# ---- 1. account level ----
m = sqlite3.connect(f"file:{ROOT}/data/trades.db?mode=ro", uri=True)
snaps = [(d, v) for d, v in m.execute("select date, net_liquidation from account_snapshots where net_liquidation>0 order by date")]
try:
    from src.portfolio.fmp import _get
    fx = {r["date"]: float(r["close"]) for r in _get("historical-price-eod/full", "EURUSD", {"from": "2026-06-01", "to": "2026-12-31"})}
except Exception as e:
    fx = {}; print(f"(EURUSD series unavailable: {e} — EUR view only)")
def fx_on(d):
    for k in range(0, 5):
        dd = (__import__("datetime").date.fromisoformat(d) - __import__("datetime").timedelta(days=k)).isoformat()
        if dd in fx: return fx[dd]
    return None
usd = [(d, v * fx_on(d)) for d, v in snaps if fx_on(d)]
series = usd if usd else snaps
label = "USD (EUR NLV × EURUSD close)" if usd else "EUR"
# deposits: the ledger is EUR 220k deposited in tranches; use the window where no deposit moved NLV (from the
# dashboard's Total Invested logic the deposits were done by late June) — start at the first snapshot >= 2026-07-01
series = [(d, v) for d, v in series if d >= "2026-07-02"]       # 07-01 = the EUR 200k deposit day
rets = [math.log(series[i][1] / series[i - 1][1]) for i in range(1, len(series))]
# snapshot artefacts: a ≥6% move that fully reverses the next day (07-29 −8.7% / 07-30 +10.0%) is a stale
# or partial midnight read, not a return — both days are zeroed and listed
glitch = [i for i in range(len(rets) - 1) if abs(rets[i]) > 0.06 and abs(rets[i + 1]) > 0.06 and rets[i] * rets[i + 1] < 0]
for i in glitch:
    print(f"  snapshot artefact removed: {series[i+1][0]} {rets[i]:+.1%} then {series[i+2][0]} {rets[i+1]:+.1%}")
    rets[i] = rets[i + 1] = 0.0
n = len(rets); obs = series[-1][1] / series[0][1] - 1
mu, sd = st.mean(rets), st.pstdev(rets)
print(f"ACCOUNT ({label}): {series[0][0]} → {series[-1][0]}, {n} daily returns, window return {obs:+.2%}, "
      f"daily σ {sd:.3%} (≈ {sd*math.sqrt(252):.1%} annualised), mean {mu:+.4%}/day")
def block_boot(r, nres=20000, mean_block=5):
    out = []
    L = len(r)
    for _ in range(nres):
        tot = 0.0; i = random.randrange(L); k = 0
        while k < L:
            if random.random() < 1.0 / mean_block: i = random.randrange(L)
            tot += r[i]; i = (i + 1) % L; k += 1
        out.append(tot)
    return out
bs = block_boot(rets)
ci = (sorted(bs)[int(0.025 * len(bs))], sorted(bs)[int(0.975 * len(bs))])
print(f"  95% CI of the window return (block bootstrap): {math.exp(ci[0])-1:+.1%} … {math.exp(ci[1])-1:+.1%}")
zero = block_boot([x - mu for x in rets])
p_lo = sum(1 for z in zero if z <= sum(rets)) / len(zero)
print(f"  under NO edge (returns re-centred): P(window return ≤ observed) = {p_lo:.2f}  → "
      f"{'indistinguishable from zero' if 0.05 < p_lo < 0.95 else 'distinguishable'}")
se_month = sd * math.sqrt(21)
for months in (3, 6, 12, 24):
    se = sd * math.sqrt(21 * months)
    print(f"  with {months:2d} months of this volatility, a true edge must be ≥ {1.96*se/ (months/12):+.1%}/yr to be read at 95% (one-sided ~{1.64*se/(months/12):+.1%}/yr)")
feb_days = 21 * 2.7
se_feb = sd * math.sqrt(n + feb_days)
print(f"  February review (≈{n + feb_days:.0f} daily returns in total): 95% band on the full-window return ±{1.96*se_feb:.1%} "
      f"— the $203,400 hurdle (+0.75% over 2.7 months) sits well inside the noise")

# ---- 2. trade level ----
rows = json.load(open(ROOT / "data/replay_real_puts_20261104.json"))
# prem_usd and intrinsic are already in dollars for the whole fill (qty included)
pnl = [float(r["prem_usd"]) - float(r.get("intrinsic") or 0.0) for r in rows]
N = len(pnl); tot = sum(pnl); ctr = sum(int(r.get("qty") or 1) for r in rows)
boot = [sum(random.choices(pnl, k=N)) for _ in range(20000)]
boot.sort()
print(f"\nTRADES: {N} fills / {ctr} contracts 06-15…11-03, premium − intrinsic at expiry = ${tot:+,.0f} "
      f"(mean ${tot/N:+.0f}/fill, median ${st.median(pnl):+.0f}, worst ${min(pnl):+,.0f}, {sum(1 for p in pnl if p<0)/N:.0%} of fills negative)")
print(f"  95% CI of the total (bootstrap): ${boot[int(0.025*len(boot))]:+,.0f} … ${boot[int(0.975*len(boot))]:+,.0f}; "
      f"P(total ≥ 0) = {sum(1 for b in boot if b >= 0)/len(boot):.2f}")
# what would the same contracts need: the loss is concentrated — share of the total from the 5 worst
worst5 = sum(sorted(pnl)[:5]); print(f"  the 5 worst fills account for ${worst5:+,.0f}; without them the rest made ${tot-worst5:+,.0f}")
