"""Afternoon XSP scan selling the 2-DTE expiry (Rain 2026-12-01: "run the latter").

  .venv/bin/python scripts/xsp_afternoon_dte2_model.py

Two scans a day on real SPY OHLC 2005-2026 (flat-VIX BSM, same pricing as xsp_stop_rule_model.py):
morning at the open, 1 DTE (as live); afternoon at the close (proxy for 14:10 ET), 1 DTE (live today)
or 2 DTE (the variant). Live rules: 2-sigma*sqrt(dte) strike, 3% wing, short-leg bid >= 0.15 (XSP scale),
max_open ladder with expired spreads booked the next morning, tiered 5-day sell-off cut (x0.5 at -3%,
none at -5%), fixed NLV 200k, no stop. The chain log (data/xsp_chain.jsonl) calibrates the model's
effective time-to-expiry for the morning and the afternoon quotes."""
import json, math, sys, statistics as st
S = "data"; src = open("scripts/xsp_stop_rule_model.py").read().split("WINDOWS = [")[0]; sys.argv = ["x", S]; g = {}; exec(src, g)
days, ohlc, vix, put = g["days"], g["ohlc"], g["vix"], g["put"]
NLV, COMM, VIXMAX, FLOOR, WIDTH, MINBID = 200_000.0, 0.87, 35.0, 0.015, 0.03, 0.15
closes = {d: ohlc[d][3] for d in days}

# ---- calibration: implied T (trading days) that reproduces the logged bids 3-5% OTM, per scan hour
def implied_T(Sp, K, iv, bid):
    lo, hi = 0.01 / 252, 10 / 252
    for _ in range(60):
        mid = (lo + hi) / 2
        if put(Sp, K, iv, mid) < bid: lo = mid
        else: hi = mid
    return (lo + hi) / 2 * 252
cal = {"15:10": [], "19:10": []}
for line in open(S + "/xsp_chain.jsonl"):
    r = json.loads(line)
    if r.get("type") != "chain" or not r.get("quotes") or not r.get("spot") or not r.get("vix"): continue
    hr = r["ts"][11:16]
    if hr not in cal: continue
    for q in r["quotes"]:
        if q.get("bid") and 3.0 <= q["otm_pct"] <= 5.0 and q["bid"] >= 0.05:
            cal[hr].append(implied_T(r["spot"], q["strike"], r["vix"] / 100, q["bid"]))
T_AM1 = 1.9 / 252                                     # the base model's calibrated morning 1-DTE
real = {"AM1": 1.9, "PM1": 1.28, "PM2": 2.28}         # trading-day time left at 10:10 / 14:10 ET
f_am = st.median(cal["15:10"]) / real["AM1"] if cal["15:10"] else 1.0
f_pm = st.median(cal["19:10"]) / real["PM1"] if cal["19:10"] else f_am
print(f"calibration from the chain log: morning implied T {st.median(cal['15:10']):.2f} d (n={len(cal['15:10'])}, x{f_am:.2f} of real 1.9) | "
      f"afternoon implied T {st.median(cal['19:10']):.2f} d (n={len(cal['19:10'])}, x{f_pm:.2f} of real 1.28)")
T_PM1 = real["PM1"] * f_pm / 252; T_PM2 = real["PM2"] * f_pm / 252
print(f"model times used: AM 1-DTE {T_AM1*252:.2f} d, PM 1-DTE {T_PM1*252:.2f} d, PM 2-DTE {T_PM2*252:.2f} d\n")

def sig20(i):           # realised daily sigma from the 20 closes before day i
    cl = [closes[days[j]] for j in range(i - 20, i)]
    return st.pstdev([math.log(cl[j] / cl[j - 1]) for j in range(1, 20)])
def cut(i_last):        # tiered sell-off cut on the 5-day change up to close i_last
    ch = closes[days[i_last]] / closes[days[i_last - 5]] - 1
    return 0.0 if ch < -0.05 else 0.5 if ch < -0.03 else 1.0

def price(Sp, K, W, iv, T):
    bid = put(Sp, K, iv, T) * 0.97
    credit = bid - put(Sp, W, iv, T) * 1.8 * 1.03
    return bid, credit

def run(d0, d1, pm_dte, max_open, m, am=True, pm=True, am_dte=1, tf=None):
    tfac = f_pm if tf is None else tf
    t_pm = real['PM2' if pm_dte == 2 else 'PM1'] * tfac / 252
    t_am = T_AM1 if am_dte == 1 else 2.9 * f_am / 252
    idx = [i for i, d in enumerate(days) if d0 <= d <= d1 and i >= 21 and i + 2 < len(days)]
    open_pos = []            # (expiry_i, loss_on_settle_fn) ; settled when day > expiry
    pnl_by_day = {}
    n_am = n_pm = pm_floor = am_floor = am_ladder = pm_ladder = 0; max_exposure = 0.0
    def book(i_exp, K, W, credit, qty):
        c1 = closes[days[i_exp]]
        settle = max(K - c1, 0) - max(W - c1, 0)
        pnl_by_day[i_exp] = pnl_by_day.get(i_exp, 0.0) + (credit - settle) * 100 * qty - COMM * 2 * qty
        return (i_exp, (W and (K - W - credit) * 100 * qty))
    for i in idx:
        d = days[i]
        # morning: expired spreads were booked at 09:45
        open_pos = [p for p in open_pos if p[0] >= i]
        v_prev = vix[days[i - 1]]
        if am and v_prev <= VIXMAX:
            if len(open_pos) >= max_open: am_ladder += 1
            else:
                Sp = ohlc[d][0]; sg = sig20(i)
                K = Sp * (1 - max(FLOOR, 2.0 * sg * math.sqrt(am_dte))); W = K * (1 - WIDTH); width = K - W
                bid, credit = price(Sp, K, W, v_prev / 100, t_am)
                if bid < MINBID * Sp / 730: am_floor += 1
                else:
                    qty = int(m * cut(i - 1) * NLV / ((width - credit) * 100))
                    if qty >= 1:
                        n_am += 1; open_pos.append(book(i + am_dte, K, W, credit, qty))
        # afternoon (close of day d as the 14:10 proxy): everything expiring today is still open
        v_d = vix[d]
        if pm and v_d <= VIXMAX:
            if len(open_pos) >= max_open: pm_ladder += 1
            else:
                Sp = ohlc[d][3]; sg = sig20(i + 1)
                K = Sp * (1 - max(FLOOR, 2.0 * sg * math.sqrt(pm_dte))); W = K * (1 - WIDTH); width = K - W
                bid, credit = price(Sp, K, W, v_d / 100, t_pm)
                if bid < MINBID * Sp / 730: pm_floor += 1
                else:
                    qty = int(m * cut(i) * NLV / ((width - credit) * 100))
                    if qty >= 1:
                        n_pm += 1; open_pos.append(book(i + pm_dte, K, W, credit, qty))
        max_exposure = max(max_exposure, sum(p[1] for p in open_pos))
    eq = peak = dd = 0.0; pnl = 0.0
    for i in sorted(pnl_by_day):
        if i > idx[-1] + 2: break
        pnl += pnl_by_day[i]; eq += pnl_by_day[i]; peak = max(peak, eq); dd = max(dd, peak - eq)
    yrs = len(idx) / 252
    return dict(ret=pnl / NLV * 100 / yrs, dd=dd / NLV * 100, am=n_am, pm=n_pm, pmf=pm_floor, amf=am_floor,
                aml=am_ladder, pml=pm_ladder, days=len(idx), expo=max_exposure / NLV * 100)

V = {
  "AM1 only, 5%/spread":                    dict(pm_dte=1, max_open=2, m=0.05, pm=False),
  "LIVE: AM1 + PM1, max_open 2, 5%":        dict(pm_dte=1, max_open=2, m=0.05),
  "AM1 + PM2, max_open 2, 5%":              dict(pm_dte=2, max_open=2, m=0.05),
  "AM1 + PM2, max_open 3, 5% (15% total)":  dict(pm_dte=2, max_open=3, m=0.05),
  "AM1 + PM2, max_open 3, 3.33% (10% tot)": dict(pm_dte=2, max_open=3, m=0.10 / 3),
  "PM2 only, max_open 2, 5%":               dict(pm_dte=2, max_open=2, m=0.05, am=False),
  "PM2 only, max_open 3, 3.33%":            dict(pm_dte=2, max_open=3, m=0.10 / 3, am=False),
  "PM2 only, mo2, 5%, morning skew x1.08":  dict(pm_dte=2, max_open=2, m=0.05, am=False, tf=f_am),
  "PM1 only, max_open 2, 5%":               dict(pm_dte=1, max_open=2, m=0.05, am=False),
  "AM2 only (morning 2-DTE), mo2, 5%":      dict(pm_dte=2, max_open=2, m=0.05, pm=False, am_dte=2),
  "AM2 only, max_open 3, 3.33%":            dict(pm_dte=2, max_open=3, m=0.10 / 3, pm=False, am_dte=2),
}
WINDOWS = [("all", "2005-11-01", "2026-11-27"), ("gfc08", "2008-09-01", "2008-12-31"), ("volm18", "2018-01-20", "2018-03-10"),
           ("q4-18", "2018-10-01", "2018-12-31"), ("covid", "2020-02-15", "2020-04-30"), ("bear22", "2022-01-01", "2022-12-31"),
           ("tariff25", "2025-03-01", "2025-04-30"), ("bull21", "2021-01-01", "2021-12-31"), ("2024", "2024-01-01", "2024-12-31"),
           ("nov26", "2026-11-09", "2026-11-27")]
R = {w: {name: run(a, b, **kw) for name, kw in V.items()} for w, a, b in WINDOWS}
print(f"{'%/yr of NLV':40s}" + "".join(f"{w:>9s}" for w in R) + " | maxDD  expo")
for name in V:
    print(f"{name:40s}" + "".join(f"{R[w][name]['ret']:9.1f}" for w in R) + f" | {R['all'][name]['dd']:5.1f} {R['all'][name]['expo']:5.1f}")
print("\nall-window cadence (per year): AM sold / PM sold | PM skipped: bid<0.15 / ladder full | AM skipped: bid / ladder")
for name in V:
    r = R["all"][name]; y = r["days"] / 252
    print(f"{name:40s} {r['am']/y:6.0f} {r['pm']/y:6.0f} | {r['pmf']/y:6.0f} {r['pml']/y:6.0f} | {r['amf']/y:6.0f} {r['aml']/y:6.0f}")
