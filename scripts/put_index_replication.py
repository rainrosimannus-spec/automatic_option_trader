"""PUT-style sleeve in MarsWalk against the REAL CBOE PUT index (Rain, 2026-12-04).

Runs the MarsWalk engine's index-put leg as the PUT methodology — one at-the-money SPX put per
month, rolled on the 3rd Friday, fully cash-collateralised, collateral earning the 13-week T-bill
(^IRX) — on ^GSPC closes with VIX pricing, and compares it with the published ^PUT index month by
month. Then layers the live sleeve's risk rules (stop, wing, VIX ceiling, sell-off cut, weekly roll)
on the SAME engine so each rule's cost is read on thirty years of real index prices.

Read-only: nothing here touches live trading. Yahoo daily closes are cached in
data/put_index_replication_cache.json. Index priced at SPX/10 (XSP scale, 1-point grid) so the
220k account rounds to whole contracts.

    .venv/bin/python scripts/put_index_replication.py            # 1996-08 → today
    .venv/bin/python scripts/put_index_replication.py 2010-01-04 # later start
"""
from __future__ import annotations
import json, math, sys, urllib.request, urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
CACHE = ROOT / "data" / "put_index_replication_cache.json"
START = sys.argv[1] if len(sys.argv) > 1 else "1996-08-02"
END = date.today().isoformat()


def yahoo(sym: str) -> dict[str, float]:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           f"?period1=0&period2=4000000000&interval=1d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    r = json.loads(urllib.request.urlopen(req, timeout=30).read())["chart"]["result"][0]
    out = {}
    for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        if c is not None:
            out[datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")] = float(c)
    return out


def load_series() -> dict[str, dict[str, float]]:
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    stale = (not cache) or max(cache.get("^GSPC", {"0": 0})) < (date.today() - timedelta(days=3)).isoformat()
    if stale:
        for s in ("^GSPC", "^VIX", "^IRX", "^PUT"):
            cache[s] = yahoo(s)
        CACHE.write_text(json.dumps(cache))
    return cache


def cboe_history(sym: str) -> dict[str, float]:
    """CBOE's own daily index history (DATE,VALUE csv), cached beside the Yahoo series. {} on failure."""
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    key = f"cboe:{sym}"
    if key in cache and max(cache[key]) >= (date.today() - timedelta(days=7)).isoformat():
        return cache[key]
    url = f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{sym}_History.csv"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        body = urllib.request.urlopen(req, timeout=30).read().decode()
    except Exception as e:  # offline → skip the section
        print(f"   (CBOE {sym} history unavailable: {e})")
        return cache.get(key, {})
    out = {}
    for line in body.splitlines()[1:]:
        try:
            d, v = line.split(",")[:2]
            out[datetime.strptime(d.strip(), "%m/%d/%Y").strftime("%Y-%m-%d")] = float(v)
        except ValueError:
            continue
    cache[key] = out
    CACHE.write_text(json.dumps(cache))
    return out


def build_market(S, start, end):
    """Engine market dict: ^IDX = SPX/10 closes, ^SPY = same (MA gates), ^VIX, ^IRX — on SPX dates."""
    spx_days = [d for d in sorted(S["^GSPC"]) if start <= d <= end]
    warm = [d for d in sorted(S["^GSPC"]) if d < start][-260:]           # σ / MA200 warm-up
    def bars(sym, scale=1.0, days=spx_days, fill=False):
        out, last = [], None
        for d in days:
            v = S[sym].get(d)
            if v is None and fill:
                v = last
            if v is None:
                continue
            last = v
            out.append((date.fromisoformat(d), v * scale, 0.0))
        return out
    m = {"^IDX": bars("^GSPC", 0.1), "^SPY": bars("^GSPC", 0.1),
         "^VIX": bars("^VIX", fill=True), "^IRX": bars("^IRX", fill=True)}
    m["_pre:^IDX"] = bars("^GSPC", 0.1, days=warm)
    return m


def base_params(**kw):
    from src.marswalk.engine import Params
    p = dict(index_put_enabled=True, index_put_only=True, index_put_expiry_mode="monthly",
             index_put_strike_mode="atm", index_put_strike_step=1.0, index_put_sizing="cash_secured",
             index_put_notional_mult=1.0, index_put_max_open=1, index_put_iv_mult=1.0,
             index_put_vix_max=999.0, vix_halt=999.0, index_put_stop_mult=0.0,
             index_put_spread_enabled=False, index_put_selloff_cut_pct=0.0, index_put_selloff_pause_pct=0.0,
             worst_case_cap_pct=0.0, daily_cb_pct=9.0, cash_yield_from_irx=True,
             index_put_commission=1.0, start_capital=220_000.0, universe_mode="static")
    p.update(kw)
    return Params(**p)


def run(market, params, label):
    from src.marswalk.engine import run_regime
    res = run_regime("put_index", "PUT replication", "analysis", 0, [], market, params)
    pts = res["points"]
    nlv = {p[0]: p[1] for p in pts}
    return label, res, nlv


def stats(nlv: dict[str, float]):
    ks = sorted(nlv); v = [nlv[k] for k in ks]
    yrs = (date.fromisoformat(ks[-1]) - date.fromisoformat(ks[0])).days / 365.25
    cagr = (v[-1] / v[0]) ** (1 / yrs) - 1
    peak, mdd = v[0], 0.0
    for x in v:
        peak = max(peak, x); mdd = min(mdd, x / peak - 1)
    by_year = {}
    for k, x in zip(ks, v):
        by_year.setdefault(k[:4], [x, x])[1] = x
    ys = {y: b / a - 1 for y, (a, b) in by_year.items()}
    worst = min(ys.items(), key=lambda kv: kv[1])
    return cagr, mdd, worst, sum(1 for r in ys.values() if r < 0), len(ys), ys


def monthly(nlv: dict[str, float], rolls: list[str]):
    ks = sorted(nlv)
    def at(d):
        import bisect
        i = bisect.bisect_right(ks, d) - 1
        return nlv[ks[i]] if i >= 0 else None
    out = []
    for a, b in zip(rolls, rolls[1:]):
        va, vb = at(a), at(b)
        if va and vb:
            out.append(vb / va - 1)
    return out


def main():
    S = load_series()
    market = build_market(S, START, END)
    put = {k: v for k, v in S["^PUT"].items() if START <= k <= END}
    first = min(d for d in put if d >= market["^IDX"][0][0].isoformat())
    put_nlv = {k: v / put[first] * 220_000 for k, v in put.items() if k >= first}
    # third-Friday rolls on the SPX calendar
    spx_days = sorted(k for k in S["^GSPC"] if START <= k <= END)
    rolls = []
    for y in range(int(START[:4]), int(END[:4]) + 1):
        for m in range(1, 13):
            d0 = date(y, m, 1); tf = (d0 + timedelta(days=(4 - d0.weekday()) % 7 + 14)).isoformat()
            r = max((x for x in spx_days if x <= tf), default=None)
            if r and r >= first and r not in rolls:
                rolls.append(r)
    rolls.sort()
    print(f"window {first} → {END}, 220k start, SPX/10 scale\n")

    # ── 1. calibration: which flat IV multiple reproduces the real index ──
    print("1. REPLICATION — engine's monthly ATM cash-secured put vs the published PUT index")
    print(f"{'run':44} {'CAGR':>6} {'maxDD':>7} {'worst year':>14} {'neg yrs':>8} {'corr(m)':>8} {'puts':>5} {'ITM':>4}")
    c, dd, w, n, N, ys_put = stats(put_nlv)
    pm = monthly(put_nlv, rolls)
    print(f"{'^PUT published':44} {c*100:5.1f}% {dd*100:6.1f}% {w[0]:>6} {w[1]*100:6.1f}% {n:>3}/{N:<3} {'—':>8}")
    best = None
    for mult in (0.80, 0.85, 0.90, 0.95, 1.00):
        label, res, nlv = run(market, base_params(index_put_iv_mult=mult), f"engine iv_mult {mult:.2f}")
        c2, dd2, w2, n2, N2, ys = stats(nlv)
        em = monthly(nlv, rolls)
        k = min(len(pm), len(em)); x, y = pm[:k], em[:k]
        mx, my = sum(x) / k, sum(y) / k
        corr = sum((a - mx) * (b - my) for a, b in zip(x, y)) / math.sqrt(
            sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y))
        print(f"{label:44} {c2*100:5.1f}% {dd2*100:6.1f}% {w2[0]:>6} {w2[1]*100:6.1f}% {n2:>3}/{N2:<3} {corr:8.3f} "
              f"{res['n_index_puts']:5} {res['n_index_itm']:4}")
        if best is None or abs(c2 - c) < abs(best[1] - c):
            best = (mult, c2, ys)
    mult = best[0]
    print(f"\n   calibrated iv_mult = {mult:.2f} (flat BSM at VIX × {mult:.2f} reproduces the index CAGR)")
    print("   year by year, published vs engine:")
    for y in sorted(ys_put):
        if y in best[2]:
            print(f"     {y}  PUT {ys_put[y]*100:+6.1f}%   engine {best[2][y]*100:+6.1f}%")

    # ── 2. the live rules on the same engine ──
    print("\n2. THE LIVE SLEEVE'S RULES on the calibrated engine (same 30 years, same ATM monthly put)")
    print(f"{'rule set':52} {'CAGR':>6} {'maxDD':>7} {'worst year':>14} {'neg':>6} {'puts':>5} {'stops':>5} {'wing$':>9}")
    variants = [
        ("replication, no rules", {}),
        ("+ stop at 3× credit (old live stop)", dict(index_put_stop_mult=3.0)),
        ("+ stop at 5× credit", dict(index_put_stop_mult=5.0)),
        ("+ 3% wing, same contracts (defined risk)", dict(index_put_spread_enabled=True, index_put_spread_width_pct=0.03,
                                                          index_put_min_net_credit=0.0)),
        ("+ 5% wing, same contracts", dict(index_put_spread_enabled=True, index_put_spread_width_pct=0.05,
                                           index_put_min_net_credit=0.0)),
        ("+ VIX > 35: no new put (live ceiling)", dict(index_put_vix_max=35.0)),
        ("+ 5-day −3% half / −5% none (live cut)", dict(index_put_selloff_cut_pct=0.03, index_put_selloff_pause_pct=0.05)),
        ("+ VIX 35 + cut + 3% wing (all live rules)", dict(index_put_vix_max=35.0, index_put_selloff_cut_pct=0.03,
                                                           index_put_selloff_pause_pct=0.05, index_put_spread_enabled=True,
                                                           index_put_spread_width_pct=0.03, index_put_min_net_credit=0.0)),
        ("weekly roll instead of monthly (WPUT-style)", dict(index_put_expiry_mode="weekly")),
        ("weekly + 3% wing", dict(index_put_expiry_mode="weekly", index_put_spread_enabled=True,
                                  index_put_spread_width_pct=0.03, index_put_min_net_credit=0.0)),
        ("2% OTM instead of ATM, monthly", dict(index_put_strike_mode="sigma", index_put_sigma_k=0.0, index_put_otm_floor=0.02)),
        ("5% OTM, monthly", dict(index_put_strike_mode="sigma", index_put_sigma_k=0.0, index_put_otm_floor=0.05)),
        ("ATM monthly at 1.5× notional (margin)", dict(index_put_notional_mult=1.5)),
    ]
    for name, kw in variants:
        label, res, nlv = run(market, base_params(index_put_iv_mult=mult, **kw), name)
        c2, dd2, w2, n2, N2, _ = stats(nlv)
        print(f"{name:52} {c2*100:5.1f}% {dd2*100:6.1f}% {w2[0]:>6} {w2[1]*100:6.1f}% {n2:>3}/{N2:<3} "
              f"{res['n_index_puts']:5} {res['n_index_stops']:5} {res['index_wing_cost_sum']-res['index_wing_payoff_sum']:9.0f}")
    # ── 3. the short-dated check: real WPUT (weekly) vs the engine's weekly / 2-DTE rows ──
    wput = cboe_history("WPUT")
    if wput:
        w0 = max("2006-01-31", first)
        print("\n3. SHORT-DATED CHECK — CBOE's real weekly index (WPUT) vs the engine at the same tenor, from", w0)
        print(f"{'run':52} {'CAGR':>6} {'maxDD':>7} {'worst year':>14} {'neg':>6} {'puts':>5}")
        c3, dd3, w3, n3, N3, _ = stats({k: v for k, v in wput.items() if w0 <= k <= END})
        print(f"{'WPUT published (weekly ATM, cash-secured)':52} {c3*100:5.1f}% {dd3*100:6.1f}% {w3[0]:>6} {w3[1]*100:6.1f}% {n3:>3}/{N3:<3}")
        c3, dd3, w3, n3, N3, _ = stats({k: v for k, v in put_nlv.items() if k >= w0})
        print(f"{'PUT published (monthly), same window':52} {c3*100:5.1f}% {dd3*100:6.1f}% {w3[0]:>6} {w3[1]*100:6.1f}% {n3:>3}/{N3:<3}")
        m3 = build_market(S, w0, END)
        for name, kw in [("engine weekly ATM, iv_mult %.2f" % mult, dict(index_put_expiry_mode="weekly")),
                         ("engine monthly ATM, same window", {}),
                         ("engine 2-DTE ATM (the live sleeve's tenor)", dict(index_put_expiry_mode="trading_days", index_put_dte=2))]:
            label, res, nlv = run(m3, base_params(index_put_iv_mult=mult, **kw), name)
            c3, dd3, w3, n3, N3, _ = stats(nlv)
            print(f"{name:52} {c3*100:5.1f}% {dd3*100:6.1f}% {w3[0]:>6} {w3[1]*100:6.1f}% {n3:>3}/{N3:<3} {res['n_index_puts']:5}")
        print("   2026-12-11: the engine now haircuts short-dated index TIME VALUE (Params.index_put_haircut_short 0.84 at\n"
              "   ≤ 7 days, ramping to 1.0 at 25 days; Rain: permanent). Calibrated so the weekly row lands on real WPUT\n"
              "   (4.6 %/yr): before the haircut the engine printed weekly 13.1 %, 2-DTE 15.5 %. Crash years stay harsher\n"
              "   than WPUT's (2008 −25 vs −15 weekly), so the sim is now fair on average and pessimistic in crashes.")

    print("\nCaveats: flat-VIX BSM (no skew) — the wing and OTM rows are priced too cheap, so their net credit is\n"
          "overstated; settlement at the Friday close, not the SET opening print; one roll a month means the\n"
          "stop is tested on daily closes only. The replication row is the engine's error bar for everything below it.")


if __name__ == "__main__":
    main()
