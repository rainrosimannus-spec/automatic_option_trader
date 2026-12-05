#!/usr/bin/env python3
"""Hold clock + short-put profit-take sweep (2026-12-05, Rain: "test these 3 ideas").

  .venv/bin/python scripts/hold_clock_pt_sweep.py            # all regimes + the real-fills replay
  .venv/bin/python scripts/hold_clock_pt_sweep.py --quick    # skip the 6-year replay

Base = the dashboard's canonical live mirror (_build_params(_form_defaults()): PIT universe, scan-order
selection, stop 20% / 10% under the MA200, unwind, cap 15%, worst-case cap, 0-3 DTE, k 0.33, commissions).
  hold_N   : + wheel_max_hold_days N  (sell the lot at the close after N calendar days, any price)
  pt_mM_tT : + put profit taker allowed down to M DTE left (live hard-skips DTE<=3 → never fires at 0-3 DTE),
             flat target T of the entry premium captured.
Read-only; writes data/hold_clock_pt_sweep_<date>.jsonl. Sim numbers are upper bounds (bags recover more
in the sim than in the account), so the hold clock is UNDERVALUED here exactly as the stop was.
"""
import sys, os, json, collections, sqlite3, dataclasses, importlib.util
from datetime import date, datetime
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor, as_completed
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
spec = importlib.util.spec_from_file_location("sweep", str(ROOT / "scripts" / "wheel_rules_sweep.py"))
sweep = importlib.util.module_from_spec(spec); spec.loader.exec_module(sweep)
from marswalk.engine import run_regime
from marswalk.data import load_market, load_earnings
from marswalk.regimes import load_config
from marswalk import pit_universe as pit

CONFIGS: dict[str, dict] = {"base": {}}
for n in (14, 30, 45, 60, 90, 180):
    CONFIGS[f"hold_{n}"] = {"wheel_max_hold_days": n}
for m in (0, 1):
    for t in (0.5, 0.65, 0.75, 0.9):
        CONFIGS[f"pt_m{m}_t{t}"] = {"put_pt_min_dte": m, "put_pt_flat_pct": t}
REGIMES = ["live_acct_2026b", "volmageddon_2018", "q4_2018", "bear_2022", "covid_2020", "tariff_2025",
           "bull_2021", "grind_2024h1", "live_replay_2020"]

_C: dict = {}
def _base_params():
    if "p" not in _C:
        from src.web.routes.marswalk import _build_params, _form_defaults
        _C["p"] = _build_params(_form_defaults())
    return _C["p"]

def _inputs(rid):
    if "cfg" not in _C:
        base_universe, regimes = load_config()
        _C["cfg"] = (base_universe, {r.id: r for r in regimes})
    base_universe, by_id = _C["cfg"]
    reg = sweep.LIVE_REGIME if rid == sweep.LIVE else by_id[rid]
    uni = base_universe
    market = load_market(reg, uni)
    schedule = None
    if pit.pit_available():
        names, pm, schedule = pit.regime_inputs(reg)
        if names and schedule:
            pm.update({k: v for k, v in market.items() if k.startswith("^")}); market, uni = pm, names
    return reg, uni, market, load_earnings(uni), schedule

def _job(spec):
    rid, cname = spec
    reg, uni, market, earn, schedule = _inputs(rid)
    params = dataclasses.replace(_base_params(), **CONFIGS[cname])
    led = []
    res = run_regime(reg.id, reg.name, reg.category, reg.rank, uni, market, params, earnings=earn,
                     cash_yield_annual=getattr(reg, "cash_yield_annual", None), universe_schedule=schedule, ledger=led)
    return {"regime": rid, "config": cname, **_summ(res, led, reg)}

def _summ(res, led, reg):
    asg = [e for e in led if e["kind"] == "put_assigned"]
    exits = [e for e in led if e["kind"] in ("time_exit", "stop", "called_away", "unwind", "lot_sold")]
    held = [e.get("held_days") for e in led if e["kind"] == "time_exit"]
    days = (sweep._as_date(reg.end) - sweep._as_date(reg.start)).days
    return {"final_return_pct": res["final_return_pct"], "annualized_pct": sweep._annualized(res["final_return_pct"], days),
            "max_drawdown_pct": res.get("max_drawdown_pct", 0), "n_puts_sold": res.get("n_puts_sold", 0),
            "n_assignments": res["n_assignments"], "n_stop_losses": res.get("n_stop_losses", 0),
            "n_time_exits": res.get("n_time_exits", 0), "n_cc_unwinds": res.get("n_cc_unwinds", 0),
            "n_put_profit_takes": res.get("n_put_profit_takes", 0), "pt_avg_captured": res.get("pt_avg_captured", 0.0),
            "uncovered_lot_days": res.get("uncovered_lot_days", 0)}

def _real_fills():
    """The account's real SELL_PUT orders as forced puts (same query as marswalk_replay_real_fills.py)."""
    c = sqlite3.connect(f"file:{ROOT}/data/options.db?mode=ro", uri=True)
    rows = c.execute("""select symbol, strike, expiry, substr(created_at,1,10) d, sum(quantity), sum(fill_price*quantity)/sum(quantity)
      from trades where trade_type='SELL_PUT' and date(created_at)>='2026-06-11' and date(created_at)<='2026-11-03' and strike>0 and expiry!=''
      group by symbol, strike, expiry, d""").fetchall()
    forced = collections.defaultdict(list)
    for sym, K, exp, d, q, px in rows:
        if sym == "WKL": continue
        forced[datetime.strptime(d, "%Y-%m-%d").date()].append({"sym": sym, "strike": K, "expiry": datetime.strptime(exp, "%Y%m%d").date(), "premium": px, "qty": int(q)})
    return forced

def _replay_job(cname):
    reg = sweep.LIVE_REGIME
    forced = _real_fills()
    uni = sorted({f["sym"] for fs in forced.values() for f in fs})
    market = load_market(reg, uni); earn = load_earnings(uni)
    params = dataclasses.replace(_base_params(), **CONFIGS[cname], universe_mode="static", start_capital=220_000.0)
    led = []
    res = run_regime(reg.id, reg.name, reg.category, reg.rank, uni, market, params, earnings=earn, ledger=led, forced_puts=dict(forced))
    return {"regime": "REAL_FILLS_replayed", "config": cname, **_summ(res, led, reg)}

def main():
    quick = "--quick" in sys.argv
    regs = [r for r in REGIMES if not (quick and r == "live_replay_2020")]
    out = Path("data") / f"hold_clock_pt_sweep_{date.today().strftime('%Y%m%d')}.jsonl"
    jobs = [(r, c) for r in regs for c in CONFIGS]
    rows = []
    with ProcessPoolExecutor(max_workers=min(16, os.cpu_count() or 8)) as ex:
        futs = {ex.submit(_job, j): j for j in jobs}
        futs.update({ex.submit(_replay_job, c): ("REAL", c) for c in CONFIGS})
        for n, fut in enumerate(as_completed(futs), 1):
            try: r = fut.result()
            except Exception as e:
                print(f"  JOB FAILED {futs[fut]}: {e}"); continue
            rows.append(r)
            with out.open("a") as fh: fh.write(json.dumps(r) + "\n")
            if n % 10 == 0: print(f"  …{n}/{len(futs)}", flush=True)
    report(rows); print(f"\nwrote {out}")

def report(rows):
    order = list(CONFIGS)
    for rid in ["REAL_FILLS_replayed"] + REGIMES:
        rr = [r for r in rows if r["regime"] == rid]
        if not rr: continue
        base = next((r for r in rr if r["config"] == "base"), None)
        print(f"\n  {rid}")
        print(f"    {'config':14} {'return':>8} {'maxDD':>6} {'puts':>5} {'asgn':>5} {'stops':>5} {'time':>5} {'unw':>4} {'ptk':>5} {'capt':>5} {'Δ vs base':>10}")
        for r in sorted(rr, key=lambda x: order.index(x["config"])):
            d = r["final_return_pct"] - base["final_return_pct"] if base else 0.0
            print(f"    {r['config']:14} {r['final_return_pct']:>+7.1f}% {r['max_drawdown_pct']:>5.1f}% {r['n_puts_sold']:>5d} {r['n_assignments']:>5d} "
                  f"{r['n_stop_losses']:>5d} {r['n_time_exits']:>5d} {r['n_cc_unwinds']:>4d} {r['n_put_profit_takes']:>5d} {r['pt_avg_captured']:>5.2f} {d:>+9.1f}pp")

if __name__ == "__main__":
    if "--report" in sys.argv:
        f = sorted(Path("data").glob("hold_clock_pt_sweep_*.jsonl"))[-1]
        report([json.loads(l) for l in f.open()])
    else:
        main()
