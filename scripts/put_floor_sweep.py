"""Strike-floor variants for the single-name put sleeve (Rain 2026-12-02: "run the analysis on nr 2").

  .venv/bin/python scripts/put_floor_sweep.py

Live rules throughout (PIT universe, 220k, stop 20% / 10% under the SPY 200-day, package unwind, cap 15% /
one lot 35%, realised floor k 1.0, $0.50 put premium floor from settings.yaml, 0-3 DTE). Variants change only
the strike floor or the DTE window. Context: on 2026-12-02 the realised floors (ABNB 3.1%, BKNG 4.0%,
GOOG 4.9%; 60-day window still holding the Nov crash) left no 2-DTE put worth $0.50 → zero candidates."""
import json, os, sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path
sys.path.insert(0, "src"); sys.path.insert(0, ".")
import scripts.wheel_rules_sweep as W   # noqa: E402  (harness: run_one, regimes, live window)

LIVE_RULES = dict(wheel_stop_loss_enabled=True, wheel_stop_loss_pct=0.20,
                  selloff_mode_enabled=True, selloff_ma_days=200, selloff_off_high_pct=0.0, selloff_on_days=1,
                  selloff_exit_days=1, selloff_action="none", selloff_stop_pct=0.10,
                  cc_package_unwind_enabled=True, max_single_name_notional_pct=0.15, max_single_name_one_lot_pct=0.35,
                  put_otm_floor_mode="realized", put_otm_realized_k=1.0, universe_mode="pit", start_capital=220_000.0)
V = {
  "live: realised k1.0, 0-3 DTE":        {},
  "realised k0.8":                       dict(put_otm_realized_k=0.8),
  "realised, floor capped 3%":           dict(put_otm_floor_max=0.03),
  "realised, floor capped 2.5%":         dict(put_otm_floor_max=0.025),
  "flat 2.5%":                           dict(put_otm_floor_mode="flat", put_otm_floor=0.025),
  "flat 2.0% (pre-11-04)":               dict(put_otm_floor_mode="flat", put_otm_floor=0.02),
  "realised k1.0, DTE 0-5":              dict(dte_max=5, bull_regime_dte_max=5),
  "realised k1.0, DTE 0-7":              dict(dte_max=7, bull_regime_dte_max=7),
  "floor capped 3%, DTE 0-5":            dict(put_otm_floor_max=0.03, dte_max=5, bull_regime_dte_max=5),
}
REGIMES = [W.REPLAY, W.LIVE, "bear_2022", "q4_2018", "volmageddon_2018", "covid_2020", "tariff_2025",
           "bull_2021", "grind_2024h1"]
W.CONFIGS.clear()
for name, kw in V.items():
    W.CONFIGS[name] = {**LIVE_RULES, **kw}

def main():
    out = Path("data") / f"put_floor_sweep_{date.today().strftime('%Y%m%d')}.jsonl"
    jobs = [(rid, c) for rid in REGIMES for c in V]
    rows = []
    with ProcessPoolExecutor(max_workers=min(16, os.cpu_count() or 8)) as ex:
        futs = {ex.submit(W._job, j): j for j in jobs}
        for n, fut in enumerate(as_completed(futs), 1):
            try:
                r = fut.result()
            except Exception as e:
                print(f"  JOB FAILED {futs[fut]}: {e}", flush=True); continue
            rows.append(r)
            with out.open("a") as fh:
                fh.write(json.dumps(r) + "\n")
            if n % 9 == 0:
                print(f"  …{n}/{len(jobs)}", flush=True)
    R = {(r["regime"], r["config"]): r for r in rows}
    short = {W.REPLAY: "replay6y", W.LIVE: "live26"}
    print(f"\n{'final return %':34s}" + "".join(f"{short.get(g, g)[:9]:>10s}" for g in REGIMES) + " | DD(live) puts assign%")
    for name in V:
        cells = []
        for g in REGIMES:
            r = R.get((g, name)); cells.append(f"{r['final_return_pct']:10.1f}" if r and r.get("final_return_pct") is not None else f"{'-':>10s}")
        l = R.get((W.LIVE, name)) or {}
        ar = l.get("put_assign_rate"); print(f"{name:34s}" + "".join(cells) +
              f" | {l.get('max_drawdown_pct', 0) or 0:6.1f} {l.get('n_puts_sold', 0):5d} {100 * ar if ar else 0:6.0f}")
    print("\nputs sold per regime (cadence):")
    for name in V:
        print(f"{name:34s}" + "".join(f"{(R.get((g, name)) or {}).get('n_puts_sold', 0):10d}" for g in REGIMES))
    print(f"\nwrote {out}")

if __name__ == "__main__":
    main()
