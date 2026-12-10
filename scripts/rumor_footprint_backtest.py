"""Footprint replay — the archived footprint sources over the last N days, traded with the paper engine's rules on
1-minute bars: defense.gov contract lists (published ~17:00 ET → traded from 04:00 ET next session), ClinicalTrials.gov
status flips to TERMINATED/SUSPENDED/WITHDRAWN (posted day D → traded D+1), FTC HSR early terminations (acquired party,
D+1), FINRA daily short-volume spikes (file after the close → D+1). Option flow and halt reopens have no public history.
Usage: .venv/bin/python scripts/rumor_footprint_backtest.py [--days 60] [--max-bars 500]"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import pytz
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from rumor_backtest import cached_bars, simulate, universe  # noqa: E402
from src.rumor.config import RumorConfig  # noqa: E402
from src.rumor.footprints import _name_to_symbol, parse_defense_article  # noqa: E402
from src.rumor.impact import realized_moves  # noqa: E402
from src.rumor.sources import _get_json, _get_text, _rss_items  # noqa: E402
from src.rumor.universe import passes, quote_facts  # noqa: E402

ET = pytz.timezone("US/Eastern")
UA = {"User-Agent": "rumor-detector/1.0 (public-feed reader)"}
NAMES = Path("data/rumor_backtest_names.json")


def next_session(d):
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def pre_open_utc(day) -> datetime:
    return ET.localize(datetime(day.year, day.month, day.day, 4, 0)).astimezone(pytz.UTC).replace(tzinfo=None)


def defense(start, end, cache) -> list[dict]:
    txt = _get_text("https://www.defense.gov/DesktopModules/ArticleCS/RSS.ashx", {"ContentType": 400, "Site": 945, "max": 120})
    out = []
    for it in _rss_items(txt or "", "defense"):
        if "Contracts for" not in it.title or it.published_at is None:
            continue
        pub_day = pytz.UTC.localize(it.published_at).astimezone(ET).date()
        if not (start <= pub_day <= end):
            continue
        page = _get_text(it.url)
        if not page:
            continue
        agg = defaultdict(float)
        for name, value in parse_defense_article(page):
            sym = _name_to_symbol(name, cache)
            if sym:
                agg[sym] += value
        for sym, value in agg.items():
            out.append({"source": "defense", "klass": "gov_contract", "symbol": sym, "direction": 1, "conf": round(0.5 + min(0.35, value / 2e9), 2), "day": next_session(pub_day), "note": f"${value/1e6:,.0f}M {it.title}"})
    return out


def ctgov(start, end, cache) -> list[dict]:
    out = []
    d = start
    while d <= end:
        js = _get_json("https://clinicaltrials.gov/api/v2/studies", {
            "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{d.isoformat()},{d.isoformat()}] AND AREA[Phase](PHASE2 OR PHASE3) AND AREA[LeadSponsorClass]INDUSTRY AND AREA[OverallStatus](TERMINATED OR SUSPENDED OR WITHDRAWN)",
            "pageSize": 100, "fields": "NCTId,BriefTitle,OverallStatus,LeadSponsorName,WhyStopped"}, headers=UA) or {}
        for s in js.get("studies", []) or []:
            try:
                ps = s["protocolSection"]
                why = (ps["statusModule"].get("whyStopped") or "")
                sym = _name_to_symbol(ps["sponsorCollaboratorsModule"]["leadSponsor"]["name"], cache)
                if not sym:
                    continue
                conf = 0.8 if re.search(r"efficac|futility|safety|adverse|did not meet|lack of", why, re.I) else (0.45 if re.search(r"business|strateg|funding|financ|enrol|recruit|sponsor decision|portfolio", why, re.I) else 0.55)
                out.append({"source": "ctgov", "klass": "trial_terminated", "symbol": sym, "direction": -1, "conf": conf, "day": next_session(d), "note": f"{ps['statusModule']['overallStatus']} {why[:60]}"})
            except Exception:
                continue
        d += timedelta(days=1)
    return out


def hsr(start, end, cache) -> list[dict]:
    out = []
    for page in range(0, 12):
        h = _get_text("https://www.ftc.gov/legal-library/browse/early-termination-notices", {"page": page})
        if not h:
            break
        links = re.findall(r'<h3 class="node-title"><a href="(/legal-library/browse/early-termination-notices/[^"]+)"[^>]*>(.*?)</a>', h, re.S)
        if not links:
            break
        oldest = None
        for url, title in links:
            n = _get_text("https://www.ftc.gov" + url)
            if not n:
                continue
            txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", n))
            m = re.search(r"Date (\w+ \d{1,2}, \d{4}) Transaction Number \d+ Acquiring Party (.+?) Acquired Party (.+?) Granting Status", txt)
            if not m:
                continue
            try:
                d = datetime.strptime(m.group(1), "%B %d, %Y").date()
            except ValueError:
                continue
            oldest = d if oldest is None else min(oldest, d)
            if not (start <= d <= end):
                continue
            sym = _name_to_symbol(m.group(3).strip(), cache)
            if sym:
                out.append({"source": "ftc_hsr", "klass": "hsr_clearance", "symbol": sym, "direction": 1, "conf": 0.55, "day": next_session(d), "note": f"{m.group(2).strip()[:40]} / {m.group(3).strip()[:40]}"})
        if oldest and oldest < start:
            break
    return out


def finra(start, end, uni: set) -> list[dict]:
    hist: dict[str, list] = defaultdict(list)
    out = []
    d = start - timedelta(days=16)
    while d <= end:
        if d.weekday() < 5:
            txt = _get_text(f"https://cdn.finra.org/equity/regsho/daily/CNMSshvol{d.strftime('%Y%m%d')}.txt")
            if txt and "ShortVolume" in txt:
                day_sigs = []
                for line in txt.splitlines()[1:]:
                    p = line.split("|")
                    if len(p) < 5 or p[1] not in uni:
                        continue
                    try:
                        sv, tv = float(p[2]), float(p[4])
                    except ValueError:
                        continue
                    h = hist[p[1]]
                    if len(h) >= 5 and tv >= 2e6 and d >= start:
                        avg = sum(x[1] for x in h) / len(h)
                        if sv / tv >= 0.6 and tv >= 2.0 * avg:
                            day_sigs.append((sv / tv * tv / avg, {"source": "finra_short", "klass": "short_pressure", "symbol": p[1], "direction": -1, "conf": 0.5, "day": next_session(d), "note": f"short {sv/tv:.0%} of {tv/1e6:.1f}M ({tv/avg:.1f}× avg)"}))
                    h.append((sv, tv)); del h[:-10]
                out.extend(s for _, s in sorted(day_sigs, key=lambda x: -x[0])[:5])
        d += timedelta(days=1)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--max-bars", type=int, default=500)
    a = ap.parse_args()
    cfg = RumorConfig()
    end = datetime.utcnow().date() - timedelta(days=1)
    start = end - timedelta(days=a.days)
    cache = json.loads(NAMES.read_text()) if NAMES.exists() else {}
    uni = set(universe())
    sigs = []
    for name, fn in (("defense", lambda: defense(start, end, cache)), ("ctgov", lambda: ctgov(start, end, cache)), ("hsr", lambda: hsr(start, end, cache)), ("finra", lambda: finra(start, end, uni))):
        t0 = time.time()
        got = fn()
        sigs.extend(got)
        print(f"{name}: {len(got)} signals in {time.time()-t0:.0f}s")
        NAMES.write_text(json.dumps(cache))
    r = cfg.rails
    kept = []
    for s in sigs:
        f = quote_facts(s["symbol"])
        ok, why = passes(f, min_price=r.min_price, min_market_cap=r.min_market_cap, min_avg_volume=r.min_avg_volume, min_avg_dollar_volume=r.min_avg_dollar_volume)
        s["in_universe"] = ok
        if ok and s["day"] <= end:
            kept.append(s)
    print(f"\n{len(sigs)} footprint signals, {len(kept)} in the liquid universe with a tradeable next session")
    per = defaultdict(lambda: {"n": 0, "m30": [], "mc": [], "touch": 0, "trades": [], "entered": 0})
    rows = []
    for s in kept[:a.max_bars]:
        bars = cached_bars(s["symbol"], s["day"])
        pub = pre_open_utc(s["day"])
        mv = realized_moves(bars, pub, s["direction"])
        if not mv:
            continue
        pc = per[s["klass"]]; pc["n"] += 1
        if mv["move_30m"] is not None: pc["m30"].append(mv["move_30m"])
        if mv["move_close"] is not None: pc["mc"].append(mv["move_close"])
        pc["touch"] += 1 if mv["touched_target"] else 0
        sim = simulate(bars, pub, s["direction"], cfg)
        if sim and sim.get("traded"):
            pc["entered"] += 1; pc["trades"].append(sim["net_bp"])
        rows.append({**s, "day": s["day"].isoformat(), "move_30m": mv["move_30m"], "move_close": mv["move_close"], "touched": mv["touched_target"], "sim": sim})
    avg = lambda l: sum(l) / len(l) if l else float("nan")
    print(f"\n{'class':18s} {'n':>4s} {'30m':>7s} {'close':>7s} {'hit30':>6s} {'P+50':>6s} | {'entered':>7s} {'win':>5s} {'net bp/bet':>10s} {'Σ bp':>8s}")
    summary = {}
    for k, pc in sorted(per.items(), key=lambda kv: -kv[1]["n"]):
        tr = pc["trades"]
        hit = sum(1 for x in pc["m30"] if x >= 10) / len(pc["m30"]) if pc["m30"] else float("nan")
        win = sum(1 for x in tr if x > 0) / len(tr) if tr else float("nan")
        print(f"{k:18s} {pc['n']:4d} {avg(pc['m30']):7.0f} {avg(pc['mc']):7.0f} {hit:6.2f} {pc['touch']/pc['n']:6.2f} | {pc['entered']:7d} {win:5.2f} {avg(tr):10.0f} {sum(tr):8.0f}")
        summary[k] = {"n": pc["n"], "mean_signed_30m": avg(pc["m30"]), "mean_signed_close": avg(pc["mc"]), "hit_rate_30m": hit, "p_target": pc["touch"] / pc["n"], "entered": pc["entered"], "win_rate": win, "net_bp_per_bet": avg(tr), "sum_bp": sum(tr)}
    all_tr = [x for pc in per.values() for x in pc["trades"]]
    if all_tr:
        print(f"\nALL footprint bets: {len(all_tr)} entered of {len(rows)}; win {sum(1 for x in all_tr if x > 0)/len(all_tr):.2f}; mean {avg(all_tr):+.0f} bp/bet; "
              f"at 4 equal slots on $10k ≈ ${sum(all_tr)/1e4*2500:+.0f} over the window")
    out = Path(f"data/rumor_footprint_backtest_{end.isoformat()}.json")
    out.write_text(json.dumps({"start": start.isoformat(), "end": end.isoformat(), "summary": summary, "rows": rows}, indent=1, default=str))
    print(f"saved {out}")


if __name__ == "__main__":
    main()
