"""Rumor backtest — replay the last N days of public headlines (FMP stock news + press releases for the S&P 500 ∪
Nasdaq-100) through the rule classifier and the paper engine's entry/exit rules on 1-minute bars (extended hours).

Prints per-class impact (signed move at 5/30/60 min and close, hit rate, P(+50 bp)) and the strategy's simulated
P&L per bet, and with --write-stats seeds data/rumor.db ClassStat rows (source "backtest") for classes with ≥ 20 signals.
Read-only on everything else. Usage: .venv/bin/python scripts/rumor_backtest.py [--days 60] [--max-bars 600] [--write-stats]"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import pytz
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.core.config import get_settings  # noqa: E402
from src.rumor.classify import by_rules  # noqa: E402
from src.rumor.config import RumorConfig  # noqa: E402
from src.rumor.impact import minute_bars, realized_moves  # noqa: E402
from src.rumor.sources import Item, _et_to_utc  # noqa: E402

ET = pytz.timezone("US/Eastern")
FMP = "https://financialmodelingprep.com/stable/"
KEY = (get_settings().raw.get("fmp", {}) or {}).get("api_key", "")
CACHE = Path("data/rumor_backtest_bars"); CACHE.mkdir(parents=True, exist_ok=True)


def get(path, **params):
    for attempt in range(3):
        try:
            r = requests.get(FMP + path, params={**params, "apikey": KEY}, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                time.sleep(2 + attempt * 3)
                continue
            return []
        except Exception:
            time.sleep(1)
    return []


def universe() -> dict[str, dict]:
    rows = (get("sp500-constituent") or []) + (get("nasdaq-constituent") or [])
    return {r["symbol"]: r for r in rows if r.get("symbol")}


def headlines(symbols: list[str], start: str, end: str, max_pages: int = 12) -> list[Item]:
    out = []
    for path, src in (("news/stock", "fmp_news"), ("news/press-releases", "fmp_pr")):
        for i in range(0, len(symbols), 40):
            batch = ",".join(symbols[i:i + 40])
            for page in range(max_pages):
                rows = get(path, symbols=batch, **{"from": start, "to": end}, page=page, limit=250)
                if not rows:
                    break
                for r in rows:
                    out.append(Item(src, (r.get("symbol") or "").upper(), r.get("title") or "", r.get("text") or "", r.get("url") or "", _et_to_utc(r.get("publishedDate"))))
                if len(rows) < 250:
                    break
    return out


def cached_bars(symbol: str, day) -> list[dict]:
    f = CACHE / f"{symbol}_{day.isoformat()}.json"
    if f.exists():
        return json.loads(f.read_text())
    bars = minute_bars(symbol, day)
    f.write_text(json.dumps(bars))
    return bars


def simulate(bars: list[dict], pub_utc: datetime, direction: int, cfg: RumorConfig, notional: float = 2500.0) -> dict | None:
    """Entry on the first `trigger_bp` move in direction after publication (bar closes), then target → trail, disaster, EOD."""
    pub_et = pytz.UTC.localize(pub_utc).astimezone(ET).replace(tzinfo=None)
    t = lambda b: datetime.strptime(b["date"], "%Y-%m-%d %H:%M:%S")
    after = [b for b in bars if t(b) >= pub_et and t(b).time() <= datetime.strptime("15:55:00", "%H:%M:%S").time()]
    if len(after) < 3:
        return None
    ref = float(after[0]["open"]); sgn = 1 if direction > 0 else -1
    entry = None; entry_i = None
    end_entry = datetime.strptime(cfg.entry_end_et, "%H:%M").time()
    for i, b in enumerate(after):
        if t(b).time() >= end_entry:
            break
        if (float(b["close"]) / ref - 1) * 1e4 * sgn >= cfg.trigger_bp:
            entry = float(b["close"]) * (1 + sgn * cfg.limit_slip_bp / 1e4); entry_i = i
            break
    if entry is None:
        return {"traded": False}
    qty = max(1, int(notional // entry))
    fee_in = max(cfg.commission_min, cfg.commission_per_share * qty)
    fee_out = max(cfg.commission_min, cfg.commission_per_share * qty) + cfg.sec_fee_rate * qty * entry + min(cfg.finra_taf_per_share * qty, cfg.finra_taf_cap)
    tgt_dist = cfg.target_net_pct + (fee_in + fee_out) / (qty * entry)
    target = entry * (1 + sgn * tgt_dist)
    hw = entry; armed = False; trail = None; exit_px = None; reason = ""
    for b in after[entry_i + 1:]:
        hi, lo, cl = float(b["high"]), float(b["low"]), float(b["close"])
        fav = hi if sgn > 0 else lo
        adv = lo if sgn > 0 else hi
        if cfg.rails.disaster_stop_pct > 0 and (adv / entry - 1) * sgn <= -cfg.rails.disaster_stop_pct:
            exit_px = entry * (1 - sgn * cfg.rails.disaster_stop_pct) * (1 - sgn * cfg.limit_slip_bp / 1e4); reason = "disaster"; break
        if sgn > 0:
            hw = max(hw, fav)
        else:
            hw = min(hw, fav)
        if not armed and (fav / target - 1) * sgn >= 0:
            armed = True
            trail = hw * (1 - sgn * cfg.trail_pct)
            continue
        if armed:
            trail = max(trail, hw * (1 - cfg.trail_pct)) if sgn > 0 else min(trail, hw * (1 + cfg.trail_pct))
            if (adv / trail - 1) * sgn <= 0:
                exit_px = trail * (1 - sgn * cfg.limit_slip_bp / 1e4); reason = "target_trail"; break
    if exit_px is None:
        exit_px = float(after[-1]["close"]) * (1 - sgn * cfg.limit_slip_bp / 1e4); reason = "eod"
    gross = (exit_px - entry) * qty * sgn
    net = gross - fee_in - fee_out
    return {"traded": True, "entry": entry, "exit": exit_px, "reason": reason, "net": net, "net_bp": net / (qty * entry) * 1e4,
            "minutes_to_entry": entry_i}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--max-bars", type=int, default=600)
    ap.add_argument("--write-stats", action="store_true")
    a = ap.parse_args()
    cfg = RumorConfig()
    end = datetime.utcnow().date() - timedelta(days=1)
    start = end - timedelta(days=a.days)
    uni = universe()
    syms = sorted(uni)
    print(f"universe {len(syms)} names; headlines {start} → {end}")
    items = headlines(syms, start.isoformat(), end.isoformat())
    print(f"headlines fetched: {len(items)}")
    seen = set(); sigs = []
    for it in items:
        if not it.symbol or it.published_at is None or it.dedupe_key in seen:
            continue
        seen.add(it.dedupe_key)
        v = by_rules(it.title, it.text, it.source)
        if v.klass == "other" or v.direction == 0 or v.confidence < 0.6:
            continue
        pub_et = pytz.UTC.localize(it.published_at).astimezone(ET)
        if pub_et.weekday() >= 5 or not (datetime.strptime("04:00", "%H:%M").time() <= pub_et.time() <= datetime.strptime("15:30", "%H:%M").time()):
            continue
        sigs.append((it, v, pub_et))
    print(f"tradeable-window signals after rules: {len(sigs)} (by class: {dict(sorted(((k, sum(1 for s in sigs if s[1].klass == k)) for k in {s[1].klass for s in sigs}), key=lambda kv: -kv[1]))})")
    sigs.sort(key=lambda s: -s[1].confidence)
    per_class = defaultdict(lambda: {"n": 0, "m5": [], "m30": [], "m60": [], "mc": [], "touch": 0, "trades": [], "entered": 0})
    rows = []
    n_bars = 0
    for it, v, pub_et in sigs:
        if n_bars >= a.max_bars:
            break
        bars = cached_bars(it.symbol, pub_et.date()); n_bars += 1
        mv = realized_moves(bars, it.published_at, v.direction)
        if not mv:
            continue
        pc = per_class[v.klass]; pc["n"] += 1
        for k, kk in (("move_5m", "m5"), ("move_30m", "m30"), ("move_60m", "m60"), ("move_close", "mc")):
            if mv[k] is not None:
                pc[kk].append(mv[k])
        pc["touch"] += 1 if mv["touched_target"] else 0
        sim = simulate(bars, it.published_at, v.direction, cfg)
        if sim and sim.get("traded"):
            pc["entered"] += 1; pc["trades"].append(sim["net_bp"])
        rows.append({"symbol": it.symbol, "klass": v.klass, "dir": v.direction, "conf": v.confidence, "pub_et": pub_et.strftime("%Y-%m-%d %H:%M"), "title": it.title[:140], **{k: mv[k] for k in ("move_5m", "move_30m", "move_60m", "move_close", "touched_target")}, "sim": sim})
    print(f"\nscored {len(rows)} signals against 1-minute bars ({n_bars} symbol-days fetched)\n")
    print(f"{'class':14s} {'n':>4s} {'5m':>7s} {'30m':>7s} {'60m':>7s} {'close':>7s} {'hit30':>6s} {'P+50':>6s} | {'entered':>7s} {'win':>5s} {'net bp/bet':>10s} {'Σ bp':>8s}")
    summary = {}
    for k, pc in sorted(per_class.items(), key=lambda kv: -len(kv[1]["m30"])):
        avg = lambda l: sum(l) / len(l) if l else float("nan")
        hit = sum(1 for x in pc["m30"] if x >= 10) / len(pc["m30"]) if pc["m30"] else float("nan")
        tr = pc["trades"]
        win = sum(1 for x in tr if x > 0) / len(tr) if tr else float("nan")
        print(f"{k:14s} {pc['n']:4d} {avg(pc['m5']):7.0f} {avg(pc['m30']):7.0f} {avg(pc['m60']):7.0f} {avg(pc['mc']):7.0f} {hit:6.2f} {pc['touch']/pc['n']:6.2f} | {pc['entered']:7d} {win:5.2f} {avg(tr):10.0f} {sum(tr):8.0f}")
        summary[k] = {"n": pc["n"], "mean_abs_5m": avg([abs(x) for x in pc["m5"]]), "mean_abs_30m": avg([abs(x) for x in pc["m30"]]), "mean_abs_60m": avg([abs(x) for x in pc["m60"]]),
                      "mean_signed_30m": avg(pc["m30"]), "mean_signed_close": avg(pc["mc"]), "hit_rate_30m": hit, "p_target": pc["touch"] / pc["n"],
                      "entered": pc["entered"], "win_rate": win, "net_bp_per_bet": avg(tr), "sum_bp": sum(tr)}
    all_tr = [x for pc in per_class.values() for x in pc["trades"]]
    if all_tr:
        print(f"\nALL bets: {len(all_tr)} entered of {len(rows)} signals; win {sum(1 for x in all_tr if x > 0)/len(all_tr):.2f}; mean {sum(all_tr)/len(all_tr):+.0f} bp/bet; "
              f"at 4 equal slots on $10k ≈ ${sum(all_tr)/1e4*2500:+.0f} over the window")
    out = Path(f"data/rumor_backtest_{end.isoformat()}.json")
    out.write_text(json.dumps({"start": start.isoformat(), "end": end.isoformat(), "n_headlines": len(items), "n_signals": len(sigs), "scored": len(rows), "summary": summary, "rows": rows}, indent=1, default=str))
    print(f"saved {out}")
    if a.write_stats:
        from src.rumor import db as rdb
        rdb.get_rum_engine(cfg.db_path)
        n = 0
        with rdb.rum_session() as s:
            for k, v in summary.items():
                if v["n"] < 20:
                    continue
                st = s.get(rdb.ClassStat, k) or rdb.ClassStat(klass=k)
                for f in ("n", "mean_abs_5m", "mean_abs_30m", "mean_abs_60m", "mean_signed_30m", "mean_signed_close", "hit_rate_30m", "p_target"):
                    setattr(st, f, float(v[f]))
                st.source = "backtest"; st.updated_at = datetime.utcnow(); s.add(st); n += 1
            rdb.journal(s, "stats", f"backtest {start}→{end}: {len(rows)} signals scored; {n} classes seeded from history")
        print(f"ClassStat seeded for {n} classes")


if __name__ == "__main__":
    main()
