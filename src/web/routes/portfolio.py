"""
Portfolio dashboard route — track long-term holdings, buy signals, and performance.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.web.template_engine import templates
from src.core.quote_units import CCY_SYMBOLS, ccy_symbol
from src.core.database import get_db
from src.portfolio.models import (
    PortfolioHolding, PortfolioTransaction, PortfolioWatchlist, PortfolioState,
    PortfolioPutEntry,
)
from src.core.logger import get_logger

log = get_logger(__name__)

router = APIRouter()


# Native currency symbols for figures shown in a holding's or a fill's own currency (shared map).
_CCY_SYM = CCY_SYMBOLS


# Drop-out triangle: a flagged holding ranked within these depths of its tier's candidate list
# in the last screen is a near miss, not a drop-out, and shows no warning (Rain, 2026-11-04).
# Slots are growth 60 / dividend 15 / breakthrough ~25 (config/screened_universe.yaml), so 100 / 25 / 40
# is already the same ~1.6x near-miss buffer on every tier. 2026-12-08: briefly 40 for dividend on a
# wrong premise (I had dividend at 25 slots); reverted the same morning. Display only — every dropped
# name stays frozen in the buyer regardless.
TIER_REACH = {"growth": 100, "dividend": 25, "breakthrough": 40}


def _load_tier_rankings() -> dict:
    """Per-tier ranked candidate lists [[symbol, score], ...] from the last screen's run log."""
    try:
        import json
        from pathlib import Path
        data = json.loads(Path("data/screener_last_run.json").read_text())
        rankings = data.get("tier_rankings") if isinstance(data, dict) else None
        return rankings if isinstance(rankings, dict) else {}
    except Exception:
        return {}


def _within_tier_reach(symbol: str, tier: str | None, rankings: dict) -> bool:
    """True when the last screen ranked `symbol` within TIER_REACH of its tier. Unknown tier,
    missing rankings (run log predates them) or a symbol absent from the list → False (triangle)."""
    depth = TIER_REACH.get(tier or "")
    rows = rankings.get(tier or "") if rankings else None
    if not depth or not rows:
        return False
    for rank, row in enumerate(rows, start=1):
        if rank > depth:
            return False
        if (row[0] if isinstance(row, (list, tuple)) else row) == symbol:
            return True
    return False


def _ccy_symbol(currency: str | None) -> str:
    return ccy_symbol(currency)


def _get_state(key: str) -> str:
    try:
        with get_db() as db:
            s = db.query(PortfolioState).filter(PortfolioState.key == key).first()
            return s.value if s else ""
    except Exception:
        return ""


def _is_auto_approve_on(source: str) -> bool:
    """True when the runtime auto-execute toggle is ON for a source (options/portfolio)."""
    try:
        from src.core.models import SystemState
        with get_db() as db:
            s = db.query(SystemState).filter(SystemState.key == f"auto_approve_{source}").first()
            return s is not None and s.value == "true"
    except Exception:
        return False


def _build_portfolio_performance() -> dict:
    """
    Graph starts today at 0% and grows forward from there.
    Formula: (NLV / total_invested_usd - 1) * 100, anchored to first point = 0%.
    BRK-B benchmark anchored the same way.
    """
    from src.core.models import AccountSnapshot, SystemState
    from src.portfolio.capital_injections import get_total_invested_base
    from src.core.config import get_settings
    from datetime import date as date_type

    _pacct = getattr(get_settings().portfolio, "ibkr_account", "") or None
    # base-currency (EUR) invested so the return % matches the EUR NLV in the snapshots
    total_invested_usd = get_total_invested_base(account_id=_pacct)
    today_str = str(date_type.today())

    with get_db() as db:
        # Store today as graph start date if not already set
        start_row = db.query(SystemState).filter(
            SystemState.key == "graph_start_date"
        ).first()
        if not start_row:
            db.add(SystemState(key="graph_start_date", value=today_str))
            db.commit()
            start_date = today_str
        else:
            start_date = start_row.value

        snapshots = (
            db.query(AccountSnapshot)
            .filter(AccountSnapshot.date >= start_date)
            .order_by(AccountSnapshot.date.asc())
            .all()
        )

    # Per-date invested base: divide each snapshot's NLV by the capital that was actually in the
    # account AS OF that date (cumulative net deposits), not by a single current total. Otherwise a
    # mid-series deposit makes every older (smaller-NLV) snapshot divide by the new, larger invested
    # base — dragging the anchor down so the deposit shows up as fake growth (e.g. a 10k→20k deposit
    # reading as +50%). With the per-date base, a deposit raises NLV and the invested base together
    # and the return dilutes to ~flat. Ledger empty / dates before the first deposit → fall back to
    # the latest scalar so behaviour is unchanged until the deposit ledger is populated.
    from src.portfolio.capital_injections import get_capital_ledger_base
    from datetime import date as _date
    ledger = get_capital_ledger_base(account_id=_pacct)
    _DEPOSIT_GRACE_DAYS = 7   # settlement/value-date slack: Flex stamps a deposit a day or two after
                              # the cash actually lands in NLV; without slack the deposit reads as a
                              # one-day return spike (NLV up, base not yet — the 6/23 +100% artifact).

    def _invested_asof(day: str, nlv: float) -> float:
        """Cumulative net deposits in effect on `day`, recognised into the invested base only when
        this day's NLV actually reflects the cash — in BOTH directions:
          • a deposit dated up to _DEPOSIT_GRACE_DAYS in the FUTURE is pulled in early once NLV
            already holds it (settle-date lag);
          • a deposit dated on/just before `day` is HELD BACK while it is still inside the settlement
            window AND this day's NLV has not yet caught up — e.g. a weekend deposit measured against a
            Friday-frozen snapshot. Without this a €2M Saturday deposit divided a stale Friday NLV and
            printed a fake −30/−47% one-weekend dip.
        Deposits OLDER than the grace window are always counted, so a genuine later drawdown (NLV
        legitimately below invested) still shows in full and is never clipped."""
        base = 0.0
        for d, cum in ledger:
            try:
                if d <= day:
                    gap_past = (_date.fromisoformat(day) - _date.fromisoformat(d)).days
                    if gap_past > _DEPOSIT_GRACE_DAYS or nlv >= cum * 0.98:
                        base = cum      # settled long ago, or NLV already reflects this deposit
                        continue
                    break               # recent deposit not yet in this day's NLV → hold the base
                gap = (_date.fromisoformat(d) - _date.fromisoformat(day)).days
            except Exception:
                break
            if 0 < gap <= _DEPOSIT_GRACE_DAYS and nlv >= cum * 0.98:
                base = cum          # NLV already holds this near-future deposit → recognise it now
            else:
                break
        return base

    labels = []
    raw_returns = []
    for snap in snapshots:
        nlv = snap.portfolio_nlv if snap.portfolio_nlv and snap.portfolio_nlv > 0 else None
        if not nlv or nlv <= 0:
            continue
        day = str(snap.date)[:10]
        invested = _invested_asof(day, nlv) or total_invested_usd
        if not invested or invested <= 0:
            continue
        labels.append(day)
        raw_returns.append((nlv / invested - 1.0) * 100.0)

    if not raw_returns:
        return {
            "labels": [today_str],
            "portfolio_data": [0.0],
            "brkb_data": [0.0],
            "total_invested_usd": total_invested_usd,
            "current_return_pct": 0.0,
        }

    # Anchor first point to 0% — graph grows forward from today
    anchor = raw_returns[0]
    portfolio_data = [round(r - anchor, 4) for r in raw_returns]
    current_return_pct = round(raw_returns[-1], 2)

    brkb_data = []  # loaded async via /portfolio/brkb-data

    return {
        "labels": labels,
        "portfolio_data": portfolio_data,
        "brkb_data": brkb_data,
        "total_invested_usd": total_invested_usd,
        "current_return_pct": current_return_pct,
    }






def _benchmark_return_series(history: dict, labels: list) -> list:
    """Anchor a {date: close} history to the chart's labels: return % since the
    first label, forward-filling weekends/holidays from the last prior close.
    Empty list when the history has no usable anchor price."""
    if not history or not labels:
        return []
    sorted_dates = sorted(history.keys())
    prices = []
    for label in labels:
        p = history.get(label)
        if p is None:
            for d in reversed(sorted_dates):
                if d <= label:
                    p = history[d]
                    break
        prices.append(p)
    if not prices or not prices[0]:
        return []
    anchor = prices[0]
    return [round((p / anchor - 1.0) * 100.0, 4) if p else None for p in prices]


@router.get("/portfolio/brkb-data")
async def brkb_data_endpoint(request: Request):
    """Return the benchmark series (BRK-B and SPY) as JSON for async chart loading.
    Each series is anchored to 0% at the chart's first label."""
    from fastapi.responses import JSONResponse
    import json
    # Read from cache file directly (populated at startup + daily by scheduler)
    try:
        cache_file = "data/portfolio_account_cache.json"
        with open(cache_file) as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    perf = _build_portfolio_performance()
    labels = perf.get("labels", [])
    return JSONResponse({
        "labels": labels,
        "brkb": _benchmark_return_series(cache.get("brkb_history", {}), labels),
        "spy": _benchmark_return_series(cache.get("spy_history", {}), labels),
    })

# FX rate cache — refreshed once per page load
_fx_cache: dict = {}
_fx_cache_time: float = 0.0
_FX_CACHE_TTL = 300  # seconds

def _get_fx_rates(currencies: list) -> dict:
    """Get FX rates from IBKR cache file (populated hourly by scheduler)."""
    import json
    global _fx_cache, _fx_cache_time
    import time
    now = time.time()
    if _fx_cache and (now - _fx_cache_time) < _FX_CACHE_TTL:
        return _fx_cache
    try:
        with open("data/portfolio_account_cache.json") as f:
            cache = json.load(f)
        rates = cache.get("fx_rates", {})
        if rates:
            _fx_cache = rates
            _fx_cache_time = now
        return rates
    except Exception:
        return _fx_cache

def _portfolio_base_ccy(fx_rates: dict = None) -> str:
    """Account BASE currency = the one IBKR reports with ExchangeRate == 1.0 (EUR for U26413485).
    Falls back to USD if the cache has no rates yet."""
    rates = fx_rates if fx_rates is not None else _fx_cache
    for c, r in (rates or {}).items():
        try:
            if abs(float(r) - 1.0) < 1e-9:
                return c
        except Exception:
            pass
    return "USD"


def _to_base(amount: float, currency: str, fx_rates: dict = None, base_ccy: str = None) -> float:
    """Convert an amount in `currency` to the account BASE currency using IBKR's per-currency
    ExchangeRate (which is quoted currency→base). USD is NOT passed through — for a euro-base
    account a USD holding is converted to EUR like any other foreign currency."""
    if not amount:
        return 0.0
    rates = fx_rates if fx_rates is not None else _fx_cache
    base = base_ccy or _portfolio_base_ccy(rates)
    if currency in (base, "BASE", None):
        return amount
    rate = (rates or {}).get(currency)
    return amount * rate if rate else amount

def _build_tier_breakdown(holdings, fx_rates=None, tier_of: dict | None = None) -> dict:
    """Build tier allocation data for pie/bar chart. The cash-yield ETF (the parked cash reserve, e.g.
    XEON, which carries tier='growth') is bucketed as 'cash' — it's not a compounder tier holding, so it
    must not inflate the Growth slice.

    `tier_of` = {symbol: tier} from the WATCHLIST. A holding row gets its tier once, on the first buy,
    and nothing rewrites it; the monthly screen moves names between tiers on the watchlist row only.
    On 2026-10-06 it graduated VRT/NU/6920/6146 (EUR 784k) breakthrough→growth, so this page said
    Breakthrough 20% while /watchlist (and the buyer, which allocates off the watchlist) said 13%.
    The watchlist tier is the one the capital is actually managed under, so it wins here; the
    holding tier is only the fallback for a name that has left the watchlist."""
    # Everything in the account BASE currency (EUR). The old helper here was named _to_usd but fed
    # with IBKR's local→BASE rates, so non-USD names became euros while USD names passed through at
    # face value — a €/$ mix that summed ~€520k above Market Value (2026-10-07) and skewed the slices.
    return {tier: b["value"] for tier, b in _tier_buckets(holdings, fx_rates, tier_of).items()}


def _build_tier_returns(holdings, fx_rates=None, tier_of: dict | None = None) -> dict:
    """{tier: return % on cost basis} for the Tier Allocation legend — the same definition the
    sector / home-country pies use (value / basis − 1, both legs in BASE currency), so a tier that
    holds one name agrees with that name's P&L% column. A tier with no cost basis maps to None and
    the template prints nothing for it. Same watchlist-tier-first bucketing as the slices."""
    out = {}
    for tier, b in _tier_buckets(holdings, fx_rates, tier_of).items():
        out[tier] = ((b["value"] / b["basis"] - 1) * 100) if b["basis"] > 0 else None
    return out


def _tier_buckets(holdings, fx_rates=None, tier_of: dict | None = None) -> dict:
    """{tier: {"value", "basis"}} in BASE currency; park ETF → "cash". Shared by the slice sums
    and the per-tier return so the two can never disagree on which name sits in which tier."""
    from src.core.config import get_settings
    _park = getattr(get_settings().portfolio, "cash_yield_symbol", None)
    _base = _portfolio_base_ccy(fx_rates)
    buckets = {t: {"value": 0.0, "basis": 0.0} for t in ("dividend", "growth", "breakthrough", "cash")}
    for h in holdings:
        if _park and h.symbol == _park:
            tier = "cash"
        else:
            tier = (tier_of or {}).get(h.symbol) or h.tier or "growth"
        b = buckets.setdefault(tier, {"value": 0.0, "basis": 0.0})
        b["value"] += _to_base(h.market_value or 0, h.currency, fx_rates, _base)
        b["basis"] += _to_base(getattr(h, "total_invested", 0) or 0, h.currency, fx_rates, _base)
    return buckets


# Categorical palette for the composition doughnuts. Six hues, validated for colour-blind
# separation and >=3:1 contrast against this page's surface (#111827); the seventh entry is a
# deliberate low-chroma neutral for the folded tail, which should read as recessive rather than as
# a seventh category. Slices are drawn in this order, so the ring's wrap pair (tail -> first) was
# checked too. Six is the cap because the seventh saturated hue no longer separates from the
# neutral — past that, fold.
_COMPOSITION_COLORS = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300"]
_COMPOSITION_OTHER_COLOR = "#94a3b8"
_COMPOSITION_MAX_SLICES = 6


def _build_composition(holdings, key_fn, fx_rates=None, base_ccy=None,
                       park_symbol=None) -> list[dict]:
    """Group holdings into value slices with a return % each, in the account BASE currency.

    STOCKS ONLY — the parked cash-yield ETF is excluded. It is ~3x the whole invested book, so a
    cash slice would leave every real category as an unreadable fringe.

    FX matters twice over: market_value and total_invested are both in the holding's NATIVE
    currency, so a raw sum would mix yen into euros AND the return % would come out of two
    different scales. Both legs convert before they are added.

    Returns slices already sorted by value, largest first, with everything past
    _COMPOSITION_MAX_SLICES folded into a trailing "Other" that names its members.
    """
    buckets: dict[str, dict] = {}
    for h in holdings:
        if park_symbol and h.symbol == park_symbol:
            continue
        value = _to_base(h.market_value or 0, h.currency, fx_rates, base_ccy)
        basis = _to_base(h.total_invested or 0, h.currency, fx_rates, base_ccy)
        if value <= 0 and basis <= 0:
            continue
        b = buckets.setdefault(key_fn(h), {"value": 0.0, "basis": 0.0, "members": []})
        b["value"] += value
        b["basis"] += basis
        b["members"].append(h.symbol)

    ranked = sorted(buckets.items(), key=lambda kv: kv[1]["value"], reverse=True)
    head, tail = ranked[:_COMPOSITION_MAX_SLICES], ranked[_COMPOSITION_MAX_SLICES:]
    total = sum(b["value"] for _, b in ranked)

    def _slice(label, b, color):
        return {
            "label": label,
            "value": b["value"],
            "basis": b["basis"],
            "pnl": b["value"] - b["basis"],
            "pct": (b["value"] / total * 100) if total > 0 else 0.0,
            # Return on what was actually put in, not on today's value — same definition as the
            # per-holding P&L% column, so the two agree when a slice holds one name.
            "return_pct": ((b["value"] / b["basis"] - 1) * 100) if b["basis"] > 0 else 0.0,
            "members": sorted(b["members"]),
            "color": color,
        }

    out = [_slice(label, b, _COMPOSITION_COLORS[i]) for i, (label, b) in enumerate(head)]
    if tail:
        merged = {"value": sum(b["value"] for _, b in tail),
                  "basis": sum(b["basis"] for _, b in tail),
                  "members": [lbl for lbl, _ in tail]}
        out.append(_slice("Other", merged, _COMPOSITION_OTHER_COLOR))
    return out


def summarise_call_premium(rows, fx_rates=None, base_ccy=None) -> dict:
    """Covered-call premium the PORTFOLIO account has collected, in BASE currency.

    Rows are PortfolioTransaction fills written by the IBKR sync: a written call is action
    "sell_call" with the gross premium (price x contracts x multiplier) as `amount` and the fee in
    `commission`; a buyback is "buy_call" with the premium paid back as `amount`. "call_expired"
    carries no money and "call_assigned" carries the STOCK delivery (strike x shares), so neither
    is premium — they are counted only as closed contracts. Net = premium taken in − premium paid
    back − fees on both legs, each fill converted at its own currency's rate (AZN in GBP, XRO in
    AUD, 3690 in HKD sit beside the USD names). Same sign convention as the options dashboard."""
    gross = paid_back = fees = 0.0
    written = bought = 0
    names: set[str] = set()
    for t in rows:
        if t.action == "sell_call":
            gross += _to_base(t.amount or 0, t.currency, fx_rates, base_ccy)
            fees += _to_base(t.commission or 0, t.currency, fx_rates, base_ccy)
            written += 1
            names.add(t.symbol)
        elif t.action == "buy_call":
            paid_back += _to_base(t.amount or 0, t.currency, fx_rates, base_ccy)
            fees += _to_base(t.commission or 0, t.currency, fx_rates, base_ccy)
            bought += 1
    return {"net": gross - paid_back - fees, "gross": gross, "paid_back": paid_back, "fees": fees,
            "written": written, "bought_back": bought, "names": len(names)}


def summarise_stock_sales(rows, fx_rates=None, base_ccy=None, park_symbol=None) -> dict:
    """Realised P&L on the PORTFOLIO account's STOCK sales, in BASE currency (Rain, 2026-12-08).

    Rows are the ledger's "buy" and "sell" fills for every symbol that has ever been sold, oldest
    first. The basis is the running AVERAGE cost of the shares held at the moment of each sale
    (buy amount plus buy commission), so a full liquidation (MKTX, UNP, EW, TT, VER, 6920, AZN)
    equals IBKR's FIFO exactly and a partial sale (NU) differs from FIFO only by the lot order.
    Realised per sale = proceeds − sell commission − shares × average cost, converted at the sale
    currency's rate (JPY, GBP, EUR and USD names sit side by side). The park ETF has its own card
    (IBKR FIFO from the Flex statement) and is excluded here. A sale with no recorded buys behind it
    (ledger gap) is counted in `unmatched` and contributes nothing, never a fake gain."""
    held: dict[str, list] = {}          # symbol -> [shares, cost_total in LOCAL]
    realized = proceeds = 0.0
    sells = unmatched = 0
    names: set[str] = set()
    for t in sorted(rows, key=lambda r: (r.created_at or datetime.min, r.id or 0)):
        if park_symbol and t.symbol == park_symbol:
            continue
        pos = held.setdefault(t.symbol, [0, 0.0])
        n = int(t.shares or 0)
        if t.action == "buy" and n > 0:
            pos[0] += n
            pos[1] += float(t.amount or 0) + float(t.commission or 0)
        elif t.action == "sell" and n > 0:
            sells += 1
            names.add(t.symbol)
            proceeds += _to_base(float(t.amount or 0), t.currency, fx_rates, base_ccy)
            if pos[0] <= 0:
                unmatched += 1
                continue
            avg = pos[1] / pos[0]
            sold = min(n, pos[0])
            if sold < n:
                unmatched += 1          # oversold vs the ledger: basis only for the recorded shares
            gain_local = float(t.amount or 0) * (sold / n) - float(t.commission or 0) - sold * avg
            realized += _to_base(gain_local, t.currency, fx_rates, base_ccy)
            pos[0] -= sold
            pos[1] -= sold * avg
    return {"realized": realized, "proceeds": proceeds, "sells": sells, "names": len(names),
            "unmatched": unmatched}


def _build_top_performers(holdings) -> list[dict]:
    """Top and bottom performers by unrealized P&L %."""
    performers = []
    for h in holdings:
        if h.total_invested and h.total_invested > 0:
            pnl_pct = ((h.market_value or 0) - h.total_invested) / h.total_invested * 100
            performers.append({
                "symbol": h.symbol,
                "name": h.name or "",
                "pnl_pct": pnl_pct,
                "pnl_abs": (h.market_value or 0) - h.total_invested,   # NATIVE currency
                "ccy_symbol": _ccy_symbol(h.currency),
                "tier": h.tier or "growth",
            })
    performers.sort(key=lambda x: x["pnl_pct"], reverse=True)
    return performers


@router.get("/portfolio", response_class=HTMLResponse)
async def portfolio_page(request: Request):
    """Main portfolio dashboard."""
    with get_db() as db:
        holdings = db.query(PortfolioHolding).filter(
            PortfolioHolding.shares > 0
        ).order_by(PortfolioHolding.market_value.desc()).all()

        watchlist = db.query(PortfolioWatchlist).order_by(
            PortfolioWatchlist.buy_signal.desc(),
            PortfolioWatchlist.composite_score.desc(),
            PortfolioWatchlist.compound_quality_pct.desc(),
        ).all()

        transactions = db.query(PortfolioTransaction).order_by(
            PortfolioTransaction.created_at.desc()
        ).limit(20).all()

        put_entries = db.query(PortfolioPutEntry).filter(
            PortfolioPutEntry.status == "open"
        ).order_by(PortfolioPutEntry.expiry.asc()).all()

    # FX conversion: convert non-USD holdings to USD for display


    # Total invested = net capital deposited (deposits − withdrawals, from injections
    # table scoped to the portfolio account; not cost basis)
    from src.portfolio.capital_injections import get_total_invested_base
    from src.core.config import get_settings
    # Pre-fetch all FX rates in one API call
    currencies = list(set(h.currency for h in holdings if h.currency not in ("USD", None)))
    fx_rates = _get_fx_rates(currencies)
    _pacct = getattr(get_settings().portfolio, "ibkr_account", "") or None
    # Total Invested + Total Value reported in the account BASE currency (EUR for U26413485) so the
    # top cards match the IBKR EUR figures — not a USD mix. Per-stock rows are left in native USD.
    _base_ccy = _portfolio_base_ccy(fx_rates)
    total_invested = get_total_invested_base(account_id=_pacct)
    total_value = sum(_to_base(h.market_value or 0, h.currency, fx_rates, _base_ccy) for h in holdings)

    # Rank + label holdings by a COMPARABLE base-currency value. The raw market_value is in each
    # name's NATIVE currency, so the DB `order_by(market_value)` and the template's hard-coded "$"
    # treated ¥/£/etc. as dollars — a single Tokyo lot (¥-millions) then sorted to the top and dwarfed
    # every USD/EUR row. Attach the base-converted value (for ranking + a comparable column) and the
    # native currency symbol (so the native figure is labelled correctly), then re-sort in Python.
    _ccy_sym = _CCY_SYM
    for _h in holdings:
        _h.ccy_symbol = _ccy_symbol(_h.currency)
    for _t in transactions:
        _t.ccy_symbol = _ccy_symbol(_t.currency)     # Recent Transactions in each fill's own currency
    for _h in holdings:
        _h.market_value_base = _to_base(_h.market_value or 0, _h.currency, fx_rates, _base_ccy)
        _h.ccy_symbol = _ccy_sym.get((_h.currency or "USD").upper(), ((_h.currency or "") + " "))
    holdings.sort(key=lambda _h: _h.market_value_base or 0, reverse=True)
    base_ccy_symbol = _ccy_sym.get((_base_ccy or "USD").upper(), (_base_ccy or "") + " ")

    # Tier colour on each holding's name — same palette as the watchlist/suggestion badges on this page
    # (dividend blue, growth emerald, breakthrough purple). Tier comes from the WATCHLIST row when it has
    # one (a holding row keeps the tier of its first buy; the screen can since have re-tiered the name),
    # else the holding's own, else growth — the same precedence _build_tier_breakdown uses.
    # The cash-park ETF (XEON) is not a tier at all — it is parked cash — so it gets yellow instead.
    _tier_of = {w.symbol: w.tier for w in watchlist if w.tier}
    _tier_cls = {"dividend": "text-blue-300", "breakthrough": "text-purple-300", "growth": "text-emerald-300"}
    _park_sym_for_colour = getattr(get_settings().portfolio, "cash_yield_symbol", "XEON")
    for _h in holdings:
        if _h.symbol == _park_sym_for_colour:
            _h.tier_shown, _h.tier_cls = "cash parking", "text-yellow-300"
            continue
        _h.tier_shown = _tier_of.get(_h.symbol) or _h.tier or "growth"
        _h.tier_cls = _tier_cls.get(_h.tier_shown, "text-emerald-300")

    # Red "!" beside a holding the LAST monthly screen dropped but could not remove because the position
    # is open ("FLAGGED — OPEN POSITION BLOCKING REMOVAL" in the screener report). Source of truth is the
    # watchlist row's `pending_removal` flag, set on drop and CLEARED on re-admit (scheduler.py), so the
    # marker disappears by itself when a name re-qualifies. Reason text goes into the hover title.
    flagged_removal = {
        w.symbol: (w.pending_removal_reason or "Dropped by the last screen; open position blocks removal.")
        for w in watchlist if getattr(w, "pending_removal", False)
    }
    # Rain, 2026-11-04: the triangle only for a REAL drop-out — a held name the last screen ranked
    # beyond reach of its tier (growth past rank 100, dividend past 25, breakthrough outside the
    # scored pool's top 40) or did not rank at all (gate failure, no data). A name that merely
    # missed the 60/15/25 cut stays frozen in the buyer but carries no warning on this page.
    flagged_removal = {sym: why for sym, why in flagged_removal.items()
                       if not _within_tier_reach(sym, _tier_of.get(sym), _load_tier_rankings())}

    # Parked-cash card (top of page): idle cash swept into the money-market ETF (XEON) for ~€STR yield.
    # Amount is the ETF holding's market value in BASE ccy (0 when nothing is parked); the annual % is the
    # configured displayed rate. Reads the holdings already loaded — no IBKR call.
    _pcfg = get_settings().portfolio
    _park_symbol = getattr(_pcfg, "cash_yield_symbol", "XEON")
    _park_annual_pct = float(getattr(_pcfg, "cash_yield_annual_pct", 0.0) or 0.0)
    _park_h = next((h for h in holdings if h.symbol == _park_symbol), None)
    parked_amount = _to_base(_park_h.market_value or 0, _park_h.currency, fx_rates, _base_ccy) if _park_h else 0.0
    parked_base_sym = {"EUR": "€", "USD": "$", "GBP": "£"}.get(_base_ccy, "")

    # Park Realised card (Rain, 2026-11-10): IBKR's FIFO realised P&L on XEON sales, read from the
    # daily Flex statement via the account cache (parse_park_realized). None until the first
    # statement with a Trades section has been synced.
    try:
        from src.portfolio.connection import get_cached_portfolio_account as _gcpa
        park_realized = (_gcpa() or {}).get("park_realized")
    except Exception:
        park_realized = None

    # Covered-call premium card (Rain, 2026-11-10): what the exit-call and "Sell call" cards have
    # actually earned. Sums the sync's call fills, never touches the options account's books.
    try:
        with get_db() as _db:
            _call_rows = _db.query(PortfolioTransaction).filter(
                PortfolioTransaction.action.in_(("sell_call", "buy_call"))).all()
        call_premium = summarise_call_premium(_call_rows, fx_rates, _base_ccy)
    except Exception as e:
        log.warning("portfolio_call_premium_failed", error=str(e))
        call_premium = summarise_call_premium([], fx_rates, _base_ccy)

    # Holdings card sub-line (Rain, 2026-12-08): realised P&L from stock sales — review-card sells,
    # drop-out liquidations, call-aways. Basis from the ledger's own buy fills; park ETF excluded.
    try:
        with get_db() as _db:
            _sold_syms = [r[0] for r in _db.query(PortfolioTransaction.symbol).filter(
                PortfolioTransaction.action == "sell").distinct().all()]
            _sale_rows = _db.query(PortfolioTransaction).filter(
                PortfolioTransaction.symbol.in_(_sold_syms),
                PortfolioTransaction.action.in_(("buy", "sell"))).all() if _sold_syms else []
        stock_sales = summarise_stock_sales(_sale_rows, fx_rates, _base_ccy, park_symbol=_park_symbol)
    except Exception as e:
        log.warning("portfolio_stock_sales_failed", error=str(e))
        stock_sales = summarise_stock_sales([], fx_rates, _base_ccy)
    ibkr_unrealized_pnl = None
    try:
        from src.portfolio.connection import get_cached_portfolio_account
        _acct = get_cached_portfolio_account()
        ibkr_unrealized_pnl = _acct.get("unrealized_pnl")
    except Exception:
        pass

    if ibkr_unrealized_pnl is not None:
        total_pnl = ibkr_unrealized_pnl
        total_pnl_pct = (total_pnl / total_invested * 100) if total_invested > 0 else 0
    else:
        total_pnl = total_value - total_invested
        total_pnl_pct = (total_pnl / total_invested * 100) if total_invested > 0 else 0

    # Dividend income — from IBKR cache (populated by Flex Query)
    dividends_accrued = 0.0
    total_dividends = 0.0
    try:
        from src.portfolio.connection import get_cached_portfolio_account
        _div_cache = get_cached_portfolio_account()
        dividends_accrued = _div_cache.get("accrued_dividends", 0.0)
        total_dividends = _div_cache.get("dividends_ytd", 0.0)
    except Exception:
        pass

    # Dividend yield YTD — dividend-tier holdings only
    dividends_yield_pct = 0.0
    try:
        from src.portfolio.models import PortfolioHolding as _PH
        with get_db() as db:
            div_holdings = db.query(_PH).filter(
                _PH.tier == "dividend",
                _PH.shares > 0
            ).all()
        div_cost_basis = sum(h.total_invested for h in div_holdings)
        if div_cost_basis > 0:
            dividends_yield_pct = ((total_dividends + dividends_accrued) / div_cost_basis) * 100
    except Exception:
        pass

    market_status = _get_state("market_status") or "unknown"
    market_pct = _get_state("market_pct_above_sma") or ""

    # Performance data
    perf = _build_portfolio_performance()
    _tier_of = {w.symbol: w.tier for w in watchlist if w.tier}
    tiers = _build_tier_breakdown(holdings, fx_rates, tier_of=_tier_of)
    tier_returns = _build_tier_returns(holdings, fx_rates, tier_of=_tier_of)
    performers = _build_top_performers(holdings)

    # Composition doughnuts — where the invested book actually sits, by sector and by the
    # company's home country. Stocks only (the park ETF is excluded inside _build_composition).
    # Country is DERIVED — see src.portfolio.geography for why, and for the override list that
    # keeps a US-listed foreign name from reading as American.
    from src.portfolio.geography import home_country as _home_country, unmapped_symbols as _unmapped
    sector_mix = _build_composition(
        holdings, lambda h: (h.sector or "").strip() or "Unclassified",
        fx_rates, _base_ccy, _park_symbol)
    country_mix = _build_composition(
        holdings, lambda h: _home_country(h.symbol, h.exchange, h.currency),
        fx_rates, _base_ccy, _park_symbol)
    # A venue code the map has never seen resolves by currency, which is a guess. Say so once per
    # page load rather than letting the pie assert a country it does not actually know.
    _unmapped_country = [s_ for s_ in _unmapped([h for h in holdings if h.symbol != _park_symbol])]
    if _unmapped_country:
        log.info("portfolio_country_unmapped", symbols=_unmapped_country)

    # Get portfolio account data from cache (populated hourly by scheduler)
    portfolio_margin_pct = 0.0
    portfolio_maintenance_margin = 0.0
    portfolio_nlv = 0.0
    portfolio_buying_power = 0.0
    portfolio_loans = 0.0
    portfolio_accrued_interest = 0.0
    try:
        from src.portfolio.connection import get_cached_portfolio_account
        cached = get_cached_portfolio_account()
        portfolio_nlv = cached.get("nlv", 0.0)
        portfolio_maintenance_margin = cached.get("margin", 0.0)
        portfolio_buying_power = cached.get("buying_power", 0.0)
        portfolio_margin_pct = cached.get("margin_pct", 0.0)
        # LOANS card = actual IBKR margin loan (amount borrowed), not the signed cash balance.
        # cached["loans"] is TotalCashBalance (signed: +cash / -debit); borrowed = max(0, -that),
        # so a cash-positive account shows 0 instead of mislabeling its cash as a loan.
        portfolio_loans = max(0.0, -cached.get("loans", 0.0))
        portfolio_accrued_interest = cached.get("accrued_interest", 0.0)
    except Exception:
        pass

    # Compute adaptive cap values for risk panel display
    _nlv = portfolio_nlv or 0.0
    try:
        from src.core.config import get_settings
        _pcfg = get_settings().portfolio
        position_cap = round(min(_nlv * _pcfg.position_cap_pct, _pcfg.position_cap_max_usd), 0)
        total_exposure_cap = round(min(_nlv * _pcfg.total_exposure_pct, _pcfg.total_exposure_max_usd), 0)
        daily_deployment_cap = round(min(_nlv * _pcfg.daily_deployment_pct, _pcfg.daily_deployment_max_usd), 0)
    except Exception:
        position_cap = 0.0
        total_exposure_cap = 0.0
        daily_deployment_cap = 0.0

    # Open orders from portfolio IBKR (cached, non-blocking)
    portfolio_open_orders = []
    try:
        from src.portfolio.connection import get_cached_portfolio_open_orders
        portfolio_open_orders = get_cached_portfolio_open_orders()
    except Exception:
        pass

    portfolio_pending_orders = []
    try:
        from src.portfolio.connection import get_cached_portfolio_pending_orders
        portfolio_pending_orders = get_cached_portfolio_pending_orders()
    except Exception:
        pass

    # Compounder signal table — computed live from the (freshly-priced) watchlist rows so the
    # full ranked universe always shows, independent of whether a trading scan ran.
    _compounder_signals = []
    if _get_state("strategy") == "compounder":
        try:
            from src.portfolio import compounder as _cmp
            from src.core.config import get_settings as _gs
            _pcfg = _gs().portfolio
            _cc = _pcfg.compounder
            _tier_alloc = {
                "breakthrough": _cc.tier_breakthrough,
                "dividend": _cc.tier_dividend,
                "growth": _cc.tier_growth,
            }
            # FX-normalise holdings to the account BASE currency before comparing to base-ccy targets —
            # a £-priced LSE holding measured against a €-target without conversion mis-sizes it by the
            # FX rate (matches the live engine's _get_holdings_map). nlv is already base.
            _held = {h.symbol: _to_base(h.market_value or h.total_invested or 0, h.currency,
                                        fx_rates, _base_ccy) for h in holdings}
            # Unlocked crash-reserve FRACTION (the state key is a percent) — without it the
            # targets here allocate reserve the buyer keeps back. See build_signals_from_watchlist.
            # The SIZING fraction (released share counts only while the crash switch is on, 2026-11-30);
            # falls back to the tranche release until the buyer has written the new key.
            _unlocked = float(_get_state("compounder_sizing_unlocked_pct")
                              or _get_state("compounder_reserve_unlocked_pct") or 0) / 100.0
            # Laggard re-fill gate inputs — mirror the buyer (avg cost in LOCAL ccy, same unit as
            # the row price; the buyer's own reached-target map; crash lifts the gate).
            _avg_cost = {h.symbol: float(h.avg_cost or 0) for h in holdings}
            _reached = _cmp.parse_target_reached(_get_state("compounder_target_reached"))
            # Names sold on an approved review card are not re-bought — not "active" buy signals.
            try:
                from src.portfolio.review_orders import review_sale_blocks as _rsb
                _review_sold = _rsb()
            except Exception:
                _review_sold = {}
            _compounder_signals = _cmp.build_signals_from_watchlist(
                watchlist, _held, portfolio_nlv or 0, _cc, _tier_alloc, unlocked=_unlocked,
                avg_cost=_avg_cost, reached=_reached,
                crash_active=(_get_state("market_status") == "crash"),
                review_sold=_review_sold)
        except Exception as _e:
            log.warning("compounder_dashboard_signals_failed", error=str(_e))

    # Pending portfolio suggestions — chip moved here from the options dashboard header
    pending_portfolio = 0
    try:
        from src.core.suggestions import TradeSuggestion
        with get_db() as _db:
            pending_portfolio = _db.query(TradeSuggestion).filter(
                TradeSuggestion.status.in_(["pending", "submitted", "approved", "queued"]),
                TradeSuggestion.source == "portfolio",
            ).count()
    except Exception as _e:
        log.warning("portfolio_pending_count_failed", error=str(_e))

    # Live daily budget: the scan's per-DAY pace minus capital already committed TODAY (filled buys +
    # still-working BUY orders). Computed every page load so the budget card moves with the buys, instead
    # of only refreshing at the 2-hourly scan (which left it showing the full budget right after several
    # fills). CRITICAL: this MUST use the same pace math as the scan (compounder.base_daily_pace) — the
    # lump-defusal horizon stretch AND the froth throttle — or the card overstates the budget. A naive
    # investable*base_pct/dca_horizon ignored both and showed ~$15k when the real deployable pace was
    # ~$6k (lump-stretched to ~45d) throttled to ~$1.4k after today's fills — "shows 10k, buys nothing".
    _live_daily_budget = float(_get_state("compounder_daily_budget") or 0)
    try:
        from datetime import datetime as _dt_t
        from sqlalchemy import func as _func2
        from src.core.config import get_settings as _get_settings
        from src.portfolio.config import CompounderConfig as _CC
        from src.portfolio.compounder import base_daily_pace as _base_daily_pace
        from src.portfolio.connection import get_cached_portfolio_pending_orders as _gp
        _investable = float(_get_state("compounder_investable") or 0)
        if _investable > 0:
            # LIVE config, not a fresh CompounderConfig() — a settings.yaml override of base_pct /
            # dca_horizon_days / lump_horizon_days would otherwise be invisible here and the card would
            # quote a pace the scan never uses. Defaults only as a fallback if settings can't be read.
            try:
                _ccfg = _get_settings().portfolio.compounder
            except Exception:
                _ccfg = _CC()
            _throttle = float(_get_state("compounder_pace_throttle") or 1.0)
            # UTC boundary — match the scan's throttle (buyer.py uses datetime.utcnow) and the UTC
            # created_at storage, so the live budget card and the actual per-day cap agree on "today".
            _start = _dt_t.utcnow().strftime("%Y-%m-%d") + " 00:00:00"
            with get_db() as _bdb:
                # amount is in each fill's LOCAL currency — group by currency and FX-normalise to base
                # (a raw SUM mixes £/$/€); base must match the base-ccy pace below (see src.portfolio.fx).
                _fills_rows = _bdb.query(
                    PortfolioTransaction.currency,
                    _func2.coalesce(_func2.sum(PortfolioTransaction.amount), 0.0),
                ).filter(PortfolioTransaction.action == "buy",
                         PortfolioTransaction.created_at >= _start,
                         # Parking cash into the yield ETF isn't deployment — exclude it (mirrors the
                         # engine's _fills_today) so a ~€400k park doesn't zero the displayed budget.
                         PortfolioTransaction.symbol != _park_symbol,
                         ).group_by(PortfolioTransaction.currency).all()
                _fills_today = sum(_to_base(_amt, _ccy, fx_rates, _base_ccy)
                                   for _ccy, _amt in _fills_rows)
            _open_buy_notional = 0.0
            for _o in _gp() or []:
                if _o.get("sec_type") == "STK" and _o.get("action") == "BUY":
                    _px = float(_o.get("limit_price") or 0)
                    _occy = str(_o.get("currency") or "").upper()
                    # GBP/LSE limit prices are in PENCE — to pounds first, then FX-normalise local→base.
                    from src.core import quote_units as _qu
                    _px = _qu.quote_to_major(_px, _occy)     # any minor-unit venue (LSE, TASE)
                    _open_buy_notional += _to_base(float(_o.get("remaining") or 0) * _px,
                                                   _occy, fx_rates, _base_ccy)
            # Replicate the scan's daily_deploy_budget non-crash branch: start-of-day gap drives the
            # lump-stretched horizon, throttle slows the pace, then subtract what's gone out today.
            _live_target = float(_get_state("compounder_live_target") or 0)
            _deployed = float(_get_state("compounder_deployed") or 0)
            _remaining_gap = max(0.0, _live_target - _deployed - _open_buy_notional)
            _deployed_today = _fills_today + _open_buy_notional
            _base_pace = _base_daily_pace(_investable, _ccfg.base_pct, _ccfg.dca_horizon_days,
                                          _remaining_gap, _deployed_today,
                                          _ccfg.lump_horizon_days, _throttle)
            # In a crash the engine adds the released-but-unspent reserve on top of the base pace
            # (compounder.daily_deploy_budget reserve_room, persisted by the scan) — mirror it.
            _room = (float(_get_state("compounder_reserve_room") or 0)
                     if _get_state("market_status") == "crash" else 0.0)
            _live_daily_budget = max(0.0, min(_remaining_gap, _base_pace - _deployed_today + _room))
            # Burn-in clamp — the scan's FINAL ceiling (buyer._compounder_burn_in_cap) caps TOTAL
            # committed capital, so while it binds the real budget is the room left under the cap, not
            # the DCA pace. Without this the card kept quoting the full pace during the burn-in while the
            # engine bought nothing. Same precedence as the engine: a manual burn_in_max_deployed always
            # wins (it arms no date and publishes no state key), otherwise the auto-arm ramp — and that
            # one is keyed off the ARMED DATE, never the cap value alone, because a disarmed burn-in can
            # leave a stale ramp figure behind and it would read as a still-binding ceiling forever.
            _manual_cap = float(getattr(_ccfg, "burn_in_max_deployed", 0.0) or 0.0)
            if _manual_cap > 0:
                _burn_cap = _manual_cap
            elif (_get_state("compounder_burn_in_armed_date") or "").strip():
                _burn_cap = float(_get_state("compounder_burn_in_cap") or 0)
            else:
                _burn_cap = 0.0
            if _burn_cap > 0:
                _committed = _deployed + _open_buy_notional
                _live_daily_budget = min(_live_daily_budget, max(0.0, _burn_cap - _committed))
    except Exception as _e:
        log.warning("compounder_live_budget_failed", error=str(_e))

    # Stale-invested guard: a silent Flex failure must never again let an unbooked deposit read as
    # return. Flag when the deposit sync hasn't succeeded in >36h (nightly success keeps it <24h) AND
    # there's a >2% NLV-over-invested gap that an unbooked deposit could explain. Self-clears once Flex
    # syncs or the gap closes; the wording tells the operator the invested base may be missing deposits.
    flex_stale = False
    flex_stale_msg = ""
    try:
        from datetime import datetime as _dts
        _last = _get_state(f"flex_last_success_{_pacct}") if _pacct else ""
        _age_h = None
        if _last:
            try:
                _age_h = (_dts.utcnow() - _dts.fromisoformat(_last)).total_seconds() / 3600.0
            except Exception:
                _age_h = None
        _gap = (portfolio_nlv or 0) - (total_invested or 0)
        if _gap > max(2000.0, 0.02 * (total_invested or 0)) and (_age_h is None or _age_h > 36):
            flex_stale = True
            _ago = "never" if _age_h is None else f"{_age_h:.0f}h ago"
            flex_stale_msg = (
                f"Deposit sync (Flex) last succeeded {_ago}. The invested base may be missing a recent "
                f"deposit (~{_gap:,.0f} {_base_ccy} gap), which would read as return until it syncs.")
    except Exception as _e:
        log.warning("flex_stale_check_failed", error=str(_e))

    # Tier target %s for the pie caption — read live from the ACTIVE strategy's config so the caption
    # never drifts from the engine. Compounder trimmed dividend (5/65/30) vs the classic TierAllocation
    # (15/60/25); pick whichever is driving the book.
    try:
        from src.core.config import get_settings as _gs2
        _pc = _gs2().portfolio
        if _get_state("strategy") == "compounder":
            _cc2 = _pc.compounder
            tier_targets = {"dividend": _cc2.tier_dividend, "growth": _cc2.tier_growth,
                            "breakthrough": _cc2.tier_breakthrough}
        else:
            _ta = _pc.tier_allocation
            tier_targets = {"dividend": _ta.dividend, "growth": _ta.growth,
                            "breakthrough": _ta.breakthrough}
    except Exception as _e:
        log.warning("tier_targets_failed", error=str(_e))
        tier_targets = {"dividend": 0.05, "growth": 0.65, "breakthrough": 0.30}

    from src.portfolio.review_orders import CALL_CURRENCIES as _call_ccys
    return templates.TemplateResponse("portfolio.html", {
        "flash_msg": request.query_params.get("msg", ""),
        "call_currencies": sorted(_call_ccys),
        "tier_targets": tier_targets,
        "flex_stale": flex_stale,
        "flex_stale_msg": flex_stale_msg,
        "request": request,
        "pending_portfolio": pending_portfolio,
        "holdings": holdings,
        "flagged_removal": flagged_removal,
        "watchlist": watchlist,
        "transactions": transactions,
        "put_entries": put_entries,
        "base_ccy_symbol": base_ccy_symbol,
        "total_invested": total_invested,
        "total_value": total_value,
        "total_pnl": total_pnl,
        "total_pnl_pct": total_pnl_pct,
        "total_dividends": total_dividends,
        "dividends_accrued": dividends_accrued,
        "dividends_yield_pct": dividends_yield_pct,
        "num_holdings": len(holdings),
        "portfolio_margin_pct": portfolio_margin_pct,
        "portfolio_maintenance_margin": portfolio_maintenance_margin,
        "portfolio_nlv": portfolio_nlv,
        "portfolio_buying_power": portfolio_buying_power,
        "portfolio_loans": portfolio_loans,
        "portfolio_accrued_interest": portfolio_accrued_interest,
        "market_status": market_status,
        "market_pct": market_pct,
        # Performance chart
        "perf_labels": perf["labels"],
        "perf_portfolio": perf["portfolio_data"],
        "perf_brkb": perf["brkb_data"],
        "current_return_pct": perf.get("current_return_pct", 0.0),
        "total_invested_usd": perf.get("total_invested_usd", 0.0),
        # Composition doughnuts (sector / home country), invested stocks only
        "sector_mix": sector_mix,
        "country_mix": country_mix,
        "country_unmapped": _unmapped_country,
        # Tier breakdown
        "tier_dividend": tiers.get("dividend", 0),
        "tier_growth": tiers.get("growth", 0),
        "tier_breakthrough": tiers.get("breakthrough", 0),
        "tier_cash": tiers.get("cash", 0),
        "tier_returns": tier_returns,     # {tier: return % on cost basis | None}
        # Top performers (gainers) vs underperformers (losers), split by SIGN — not a fixed
        # top-5/bottom-5 slice (which hid the losers card entirely with <=5 holdings and could show
        # a name that's actually down as a "top performer"). `performers` is sorted P&L%-desc.
        "top_performers": [p for p in performers if p["pnl_pct"] >= 0][:5],
        "bottom_performers": sorted([p for p in performers if p["pnl_pct"] < 0],
                                    key=lambda x: x["pnl_pct"])[:5],
        "portfolio_open_orders": portfolio_open_orders,
        "portfolio_pending_orders": portfolio_pending_orders,
        "position_cap": position_cap,
        "total_exposure_cap": total_exposure_cap,
        # Chronos guard chip (parity with the live flag in PortfolioConfig)
        "chronos_guard_enabled": bool(getattr(get_settings().portfolio, "chronos_guard_enabled", False)),
        "daily_deployment_cap": daily_deployment_cap,
        # Execution mode card — reflect the real runtime auto-execute toggle
        "portfolio_auto_approve": _is_auto_approve_on("portfolio"),
        # Compounder strategy reserve state (cards shown only when active)
        "is_compounder": (_get_state("strategy") == "compounder"),
        "compounder": {
            # Live deployed = current market value of holdings (base ccy). Was read from the persisted
            # compounder_deployed state, which only the periodic scan refreshes — so it lagged behind
            # fills/price updates. total_value is recomputed every page load from the holdings table.
            "deployed": total_value - parked_amount,   # parked cash-yield ETF is a reserve, not deployed stock
            "live_target": float(_get_state("compounder_live_target") or 0),
            "investable": float(_get_state("compounder_investable") or 0),
            "daily_budget": _live_daily_budget,
            "drawdown_pct": float(_get_state("compounder_drawdown_pct") or 0),
            "tranches_fired": int(float(_get_state("compounder_tranches_fired") or 0)),
            "unlocked_pct": float(_get_state("compounder_reserve_unlocked_pct") or 0),
            "reserve_peak": float(_get_state("compounder_reserve_peak") or 0),
            # Last successful SPY read; stale = the scan has been carrying the last known drawdown
            "gauge_at": _get_state("compounder_gauge_at") or "",
            "gauge_stale": __import__("src.portfolio.compounder", fromlist=["gauge_is_stale"]).gauge_is_stale(_get_state("compounder_gauge_at") or ""),
        },
        "compounder_signals_list": _compounder_signals,
        "wl_map": {w.symbol: w for w in watchlist},
        "compounder_active_signals": sum(1 for s in _compounder_signals if s.get("action") in ("direct", "put")),
        # Slots = target names already held / total target names (accumulation progress)
        "compounder_slots_allowed": sum(1 for s in _compounder_signals if (s.get("target") or 0) > 0),
        "compounder_slots_filled": sum(1 for s in _compounder_signals if (s.get("target") or 0) > 0 and (s.get("current") or 0) > 0),
        # Parked cash (money-market ETF reserve) — top-of-page card
        "parked_symbol": _park_symbol,
        "parked_amount": parked_amount,
        "parked_annual_pct": _park_annual_pct,
        "parked_base_sym": parked_base_sym,
        "call_premium": call_premium,      # summarise_call_premium(): net/gross/fees/written/names, BASE ccy
        "stock_sales": stock_sales,        # summarise_stock_sales(): realized/proceeds/sells/names/unmatched, BASE ccy
        "park_realized": park_realized,    # parse_park_realized() dict from the daily Flex statement, or None
    })


@router.post("/portfolio/holdings/{symbol}/sell-call")
def holdings_sell_call(symbol: str, request: Request, contracts: str = Form("")):
    """The "Sell call" button on a holdings row: a covered call on this name, quantity typed by
    the user, strike at or above the purchase price, good till cancelled. The click is the
    approval; the portfolio review executor sends the order. Never more contracts than the live
    free shares cover (checked here and again at sending).

    A plain (sync) route on purpose: it talks to the broker (position, option chain), and a
    synchronous ib_insync request drives the portfolio connection's loop — impossible from a
    coroutine on the web server's running loop ("Cannot run the event loop while another loop
    is running", IREN 2026-10-14, reported as "no option this position can cover"). FastAPI
    runs a sync route in a worker thread, like the Cancel route on /suggestions."""
    from src.portfolio.review_orders import request_holding_call
    try:
        ok, msg = request_holding_call(symbol.upper().strip(), contracts)
    except Exception as e:
        log.error("holdings_sell_call_failed", symbol=symbol, error=str(e))
        ok, msg = False, f"{symbol}: failed — {e}"
    log.info("holdings_sell_call", symbol=symbol, contracts=contracts, ok=ok, msg=msg)
    return RedirectResponse(url="/portfolio?msg=" + quote(("✓ " if ok else "✗ ") + msg), status_code=303)


@router.post("/portfolio/holdings/{symbol}/direct-sell")
def holdings_direct_sell(symbol: str, request: Request, shares: str = Form("")):
    """The "Sell" button on a holdings row: sell shares of this name by hand, above cost.

    Deliberately the same shape as holdings_sell_call — type the quantity, click, the click is the
    approval, the portfolio review executor sends it. Everything else is decided behind the button:
    the limit rests 0.50% above the last trade but never below the purchase price net of costs, good
    for 3 sessions. Refuses rather than selling less than asked, and cannot touch shares pledged to a
    written call or already in a working sell (read_book.free_shares, from the broker not the DB).

    Sync, for the same reason as the call route: it talks to the broker, and a synchronous ib_insync
    request drives the portfolio connection's loop, which is impossible from a coroutine on the web
    server's running loop."""
    from src.portfolio.review_orders import request_holding_sell
    try:
        ok, msg = request_holding_sell(symbol.upper().strip(), shares)
    except Exception as e:
        log.error("holdings_direct_sell_failed", symbol=symbol, error=str(e))
        ok, msg = False, f"{symbol}: failed — {e}"
    log.info("holdings_direct_sell", symbol=symbol, shares=shares, ok=ok, msg=msg)
    return RedirectResponse(url="/portfolio?msg=" + quote(("✓ " if ok else "✗ ") + msg), status_code=303)


@router.get("/portfolio/trades", response_class=HTMLResponse)
async def portfolio_trades_page(request: Request):
    """Full trade history for long-term portfolio."""
    with get_db() as db:
        # All transactions, most recent first
        transactions = db.query(PortfolioTransaction).order_by(
            PortfolioTransaction.created_at.desc()
        ).all()
        # Recent Transactions printed every amount with "$": a won fill of 774,000 KRW (~EUR 514)
        # read as $774,000. Label each row in its own currency.
        for _t in transactions:
            _t.ccy_symbol = _ccy_symbol(_t.currency)

        # Summary stats
        buys = [t for t in transactions if t.action == "buy"]
        sells = [t for t in transactions if t.action == "sell"]
        dividends = [t for t in transactions if t.action == "dividend"]
        put_entries = [t for t in transactions if t.action in ("sell_put", "buy_put", "put_assigned", "put_expired")]
        call_entries = [t for t in transactions if t.action in ("sell_call", "buy_call", "call_expired", "call_assigned")]
        option_entries = put_entries + call_entries

        total_bought = sum(t.amount for t in buys)
        total_sold = sum(t.amount for t in sells)
        total_dividends = sum(t.amount for t in dividends)
        total_premium = sum(t.premium_collected or 0 for t in option_entries)

        # Per-symbol summary
        from collections import defaultdict
        symbol_stats: dict[str, dict] = defaultdict(lambda: {
            "buys": 0, "sells": 0, "dividends": 0, "shares_bought": 0,
            "shares_sold": 0, "avg_buy": 0.0, "total_invested": 0.0,
        })
        for t in transactions:
            s = symbol_stats[t.symbol]
            if t.action == "buy":
                s["buys"] += 1
                s["shares_bought"] += t.shares
                s["total_invested"] += t.amount
            elif t.action == "sell":
                s["sells"] += 1
                s["shares_sold"] += t.shares
            elif t.action == "dividend":
                s["dividends"] += t.amount

        for sym, s in symbol_stats.items():
            if s["shares_bought"] > 0:
                s["avg_buy"] = s["total_invested"] / s["shares_bought"]

        # Sort by total invested descending
        symbol_summary = sorted(
            symbol_stats.items(),
            key=lambda x: x[1]["total_invested"],
            reverse=True,
        )

    return templates.TemplateResponse("portfolio_trades.html", {
        "request": request,
        "transactions": transactions,
        "total_count": len(transactions),
        "buy_count": len(buys),
        "sell_count": len(sells),
        "dividend_count": len(dividends),
        "put_entry_count": len(put_entries),
        "total_bought": total_bought,
        "total_sold": total_sold,
        "total_dividends": total_dividends,
        "total_premium": total_premium,
        "symbol_summary": symbol_summary,
    })


@router.post("/portfolio/trades/sync")
async def sync_portfolio_trades():
    """Manually trigger IBKR trade sync for portfolio — fires in background, returns immediately."""
    import threading
    from fastapi.responses import RedirectResponse
    from src.core.config import get_settings

    def _run_sync():
        try:
            from src.portfolio.scheduler import job_portfolio_sync_trades
            pcfg = get_settings().portfolio
            job_portfolio_sync_trades(pcfg)
        except Exception:
            import traceback
            traceback.print_exc()

    threading.Thread(target=_run_sync, daemon=True).start()
    return RedirectResponse(url="/portfolio/trades", status_code=303)


@router.post("/api/portfolio/sync-injections")
async def sync_capital_injections():
    """Sync deposit history from IBKR Flex Web Service."""
    try:
        from src.portfolio.capital_injections import sync_injections_from_ibkr
        added = sync_injections_from_ibkr(include_withdrawals=True)
        return {"status": "ok", "added": added,
                "message": f"Synced {added} new deposit/withdrawal row(s) from IBKR"}
    except ValueError as e:
        return {"status": "setup_needed", "message": str(e)}
    except Exception as e:
        log.error("sync_injections_error", error=str(e))
        return {"status": "error", "message": str(e)}
