"""Exit wrongness report (Rain 2026-12-07): "every exit rule gets measured against how often it
would have fired and been wrong".

Read-only. Every FILLED lot sale on the options account (stop, bear stop, hold clock, unwind, hand
sale) is marked against the stock's close 5 / 10 / 20 trading days later and today. An exit was
WRONG at a horizon when the lot would have been worth more held (close > sale price), and the
"cost of being wrong" is (close - sale) x shares. Unwinds and hand sales are listed too, labelled,
so the stop rules can be read on their own.

Usage:  .venv/bin/python scripts/exit_wrongness_report.py [--since 2026-11-01]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta

HORIZONS = (5, 10, 20)


def closes_after(symbol: str, start: date) -> list[tuple[date, float]]:
    from src.portfolio.fmp import _get
    data = _get("historical-price-eod/full", symbol,
                {"from": start.isoformat(), "to": date.today().isoformat()}) or []
    rows = [(date.fromisoformat(r["date"][:10]), float(r["close"])) for r in data
            if isinstance(r, dict) and r.get("close") is not None]
    return sorted(rows)


def label(notes: str, source: str | None, sale_dt: date, basis: float | None, px: float) -> str:
    n = (notes or "") + " " + (source or "")
    if "unwind" in n:
        return "unwind"
    if "hold_clock" in n:
        return "hold clock"
    if "wheel_stop" in n:
        return "stop"
    if basis and px < basis * 0.91:
        return "stop?"          # synced fill ≥9% under basis: the 20% stop, the 10% bear stop (MSFT 12-04) or a hand cleanup
    if basis and px >= basis:
        return "exit ≥ basis"
    return "sale"


def compute(db_path: str = "data/options.db", since: str = "2026-11-01", quiet: bool = False) -> dict:
    """The scorecard as a dict (the weekly scheduler job stores it in data/exit_wrongness.json;
    the dashboard shows it). quiet=True prints nothing."""
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf if quiet else sys.stdout):
        summary = _run(db_path, since)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-01")
    ap.add_argument("--db", default="data/options.db")
    a = ap.parse_args()
    _run(a.db, a.since)


def _run(db_path: str, since: str) -> dict:
    con = sqlite3.connect(db_path)
    sales = con.execute(
        "select symbol, quantity, fill_price, created_at, coalesce(notes,''), source from trades "
        "where trade_type='SELL_STOCK' and order_status='FILLED' and created_at>=? order by created_at",
        (since,)).fetchall()
    # merge same-symbol same-day partial fills into one exit
    merged: dict[tuple[str, str], dict] = {}
    for sym, qty, px, ts, notes, src in sales:
        d = ts[:10]
        m = merged.setdefault((sym, d), {"qty": 0, "notional": 0.0, "notes": notes, "src": src})
        m["qty"] += qty
        m["notional"] += qty * px
        if "wheel_" in (notes or ""):
            m["notes"] = notes
    # cost basis of the lot sold (closed stock position nearest that day)
    basis_rows = con.execute(
        "select symbol, cost_basis, date(closed_at) from positions where position_type='stock' "
        "and status!='OPEN' and closed_at>=?", (since,)).fetchall()
    basis = {(s, d): b for s, b, d in basis_rows}

    print(f"{'date':10} {'name':5} {'rule':12} {'sold':>8} {'basis':>8} "
          + " ".join(f"{'+%dtd' % h:>7}" for h in HORIZONS) + f" {'today':>7}  wrong-at   cost of being wrong ($)")
    tally = defaultdict(lambda: defaultdict(lambda: [0, 0, 0.0]))   # rule -> horizon -> [n, wrong, $]
    for (sym, d), m in sorted(merged.items(), key=lambda kv: kv[0][1]):
        px = m["notional"] / m["qty"]
        sale_dt = date.fromisoformat(d)
        b = basis.get((sym, d))
        rule = label(m["notes"], m["src"], sale_dt, b, px)
        rows = [r for r in closes_after(sym, sale_dt) if r[0] > sale_dt]
        marks = {}
        for h in HORIZONS:
            marks[h] = rows[h - 1][1] if len(rows) >= h else None
        today_px = rows[-1][1] if rows else None
        wrong_at, cost = [], []
        for h in HORIZONS:
            c = marks[h]
            if c is None:
                continue
            t = tally[rule][h]
            t[0] += 1
            if c > px:
                t[1] += 1
                t[2] += (c - px) * m["qty"]
                wrong_at.append(f"+{h}")
                cost.append(f"{(c - px) * m['qty']:,.0f}")
        fmt = lambda v: f"{v:7.2f}" if v is not None else f"{'—':>7}"
        print(f"{d:10} {sym:5} {rule:12} {px:8.2f} {(b or 0):8.2f} "
              + " ".join(fmt(marks[h]) for h in HORIZONS)
              + f" {fmt(today_px)}  {','.join(wrong_at) or '-':9}  {' / '.join(cost) or '-'}")
    print("\nwrongness rate by rule (wrong = the lot would be worth more held):")
    for rule, hs in sorted(tally.items()):
        parts = []
        for h in HORIZONS:
            n, w, usd = hs[h]
            if n:
                parts.append(f"+{h}td {w}/{n} (${usd:,.0f})")
        print(f"  {rule:12} " + "   ".join(parts))
    print("\nread: a rule whose wrongness rate stays above ~50% at +10/+20 td with a large $ column is "
          "selling bounces, not bags. Horizons shorter than the data are shown as '—' and not counted.")
    return {"since": since, "scored_at": datetime.utcnow().isoformat(timespec="seconds"), "n_sales": len(merged),
            "by_rule": {rule: {f"+{h}": {"n": hs[h][0], "wrong": hs[h][1], "usd": round(hs[h][2])} for h in HORIZONS if hs[h][0]}
                        for rule, hs in tally.items()}}


if __name__ == "__main__":
    main()
