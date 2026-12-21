"""Reality check from real fills (2026-12-10, Rain: "build the reality check statistics on the go on real fills").

Pure functions over the Scottish ledger: realised P&L per playbook tactic (FIFO per contract key, options × 100,
commissions included) and the account's return against SPY since the first snapshot that carried a SPY level.
Used by the briefing (the trader sees its own record) and by the /scottish page."""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Iterable, Optional


def _key(o) -> str:
    if getattr(o, "sec_type", "STK") == "OPT":
        return f"{o.symbol} {o.expiry} {o.right} {o.strike:g}"
    return o.symbol


def realized_by_tactic(orders: Iterable, decisions: Iterable) -> dict[str, dict]:
    """orders: filled/partial Order rows (any order); decisions: Decision rows (id → tactic).
    Returns {tactic: {trades, wins, losses, pnl, open_lots}} where a 'trade' is one closing fill matched
    FIFO against earlier opening fills of the same contract; P&L = (sell − buy) × qty × multiplier − commissions.
    Closing fills from rules carry the opening decision's id, so they inherit its tactic."""
    tactic_of = {d.id: (getattr(d, "tactic", "") or "other") for d in decisions}
    fills = sorted((o for o in orders if o.status in ("filled", "partial") and (o.filled_qty or 0) > 0),
                   key=lambda o: (o.updated_at or o.ts, o.id))
    lots: dict[str, deque] = defaultdict(deque)          # key → deque of [signed_qty, price, tactic]
    out: dict[str, dict] = defaultdict(lambda: {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0, "open_lots": 0})
    for o in fills:
        k = _key(o)
        mult = 100 if o.sec_type == "OPT" else 1
        qty = int(o.filled_qty)
        signed = qty if o.action == "BUY" else -qty
        price = float(o.fill_price or 0.0)
        tac = tactic_of.get(o.decision_id, "other")
        comm = float(o.commission or 0.0)
        out[tac]["pnl"] -= comm
        q = lots[k]
        remaining = signed
        while remaining and q and (q[0][0] > 0) != (remaining > 0):      # opposite sign → this fill closes
            lot = q[0]
            take = min(abs(lot[0]), abs(remaining))
            if lot[0] > 0:                 # long lot closed by a sell
                pnl = (price - lot[1]) * take * mult
            else:                          # short lot closed by a buy
                pnl = (lot[1] - price) * take * mult
            t = lot[2]
            out[t]["pnl"] += pnl
            out[t]["trades"] += 1
            out[t]["wins" if pnl > 0 else "losses"] += 1
            lot[0] -= take if lot[0] > 0 else -take
            remaining -= take if remaining > 0 else -take
            if lot[0] == 0:
                q.popleft()
        if remaining:
            q.append([remaining, price, tac])
    for k, q in lots.items():
        for lot in q:
            out[lot[2]]["open_lots"] += 1
    return {t: {**v, "pnl": round(v["pnl"], 2)} for t, v in out.items()}


def vs_spy(snapshots: Iterable) -> Optional[dict]:
    """Account return vs SPY from the first snapshot with a SPY level to the last. None when < 2 usable points.

    2026-12-21 (Rain: "you are not beating the spy; just notice"): also the BETA-MATCHED SPY return — what the
    same market exposure would have earned with no selection at all. Each snapshot carries the book's $-delta;
    beta_t = delta_usd_t / nlv_t is held over the interval to the next snapshot, and the benchmark compounds
    beta_t × SPY's move over that interval. Snapshots without a measured delta (NULL, pre-feature) borrow the
    mean of the measured betas; beta_coverage_pct says how much of the window was actually measured.
    alpha_pct = account − beta-matched SPY is the only part that is the trader's own."""
    pts = [(sn.ts, float(sn.nlv), float(sn.spy), getattr(sn, "delta_usd", None)) for sn in snapshots
           if (sn.nlv or 0) > 0 and (getattr(sn, "spy", 0) or 0) > 0]
    if len(pts) < 2:
        return None
    pts.sort(key=lambda x: x[0])
    (t0, n0, s0, _), (t1, n1, s1, _) = pts[0], pts[-1]
    acct = n1 / n0 - 1
    spy = s1 / s0 - 1
    out = {"since": t0.strftime("%Y-%m-%d"), "to": t1.strftime("%Y-%m-%d"), "account_pct": round(acct * 100, 2),
           "spy_pct": round(spy * 100, 2), "diff_pct": round((acct - spy) * 100, 2)}
    betas = [(d / n) for _, n, _, d in pts[:-1] if d is not None and n > 0]
    if not betas:
        out.update({"beta_now": None, "beta_avg": None, "beta_spy_pct": None, "alpha_pct": None, "beta_coverage_pct": 0.0})
        return out
    fill = sum(betas) / len(betas)
    growth, covered = 1.0, 0
    for (_, n, s_a, d), (_, _, s_b, _) in zip(pts[:-1], pts[1:]):
        b = (d / n) if d is not None and n > 0 else fill
        covered += d is not None
        growth *= 1.0 + b * (s_b / s_a - 1.0)
    beta_spy = growth - 1.0
    last_d, last_n = pts[-1][3], pts[-1][1]
    out.update({"beta_now": round(last_d / last_n, 2) if last_d is not None and last_n > 0 else None,
                "beta_avg": round(fill, 2), "beta_spy_pct": round(beta_spy * 100, 2),
                "alpha_pct": round((acct - beta_spy) * 100, 2),
                "beta_coverage_pct": round(100.0 * covered / (len(pts) - 1), 1)})
    return out
