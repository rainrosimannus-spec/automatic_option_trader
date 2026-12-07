"""
Main dashboard — overview of system status, P&L, positions, market regime,
account balances, and AI decision performance chart.
"""
from __future__ import annotations

from datetime import datetime, date, timedelta

from src.core.logger import get_logger
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from src.web.template_engine import templates
from src.core.database import get_db
from src.core.models import Position, Trade, PositionStatus, SystemState, TradeType, OrderStatus
from src.broker.connection import is_connected
from src.strategy.risk import adaptive_max_positions

router = APIRouter()
log = get_logger(__name__)

# ── Dashboard IB reads, decoupled from the scan lock ───────────────────────────
# The options + portfolio scans share ONE IB RLock (src/portfolio/connection.py:37)
# and hold it for SECONDS while probing foreign market data (VSE/EUREX/SEHK/ENEXT
# names with no data subscription — the compounder now scores the FULL global
# universe, commit 669f541). The dashboard's account-summary and cash-parking cards
# read live IB state under that SAME lock, so a page load used to queue behind a scan
# and "almost not load". Fix: a NON-BLOCKING acquire of the options connection's lock — got it →
# read fresh (accountValues()/portfolio() are cheap local in-memory reads) and refresh
# a last-good cache; a scan holds it → serve the cached snapshot instantly. The live
# read still happens only while we HOLD the lock, so we never read wrapper state the
# scan's event loop is mutating. No asyncio, no new threads, shared broker code
# untouched — only this render path changes.
import time as _time

_ACCT_CACHE: dict = {"summary": None, "ts": 0.0}
_PARK_CACHE: dict = {"parking": None, "ts": 0.0}


def _cached_account_summary(max_age: float = 2.0):
    """AccountSummary for the dashboard without ever blocking on a scan. Returns the
    last good summary (or None if none fetched yet — callers already handle that as
    zeros). Re-reads live only when the options connection's lock is free; a scan holding it
    yields the cached value instantly. See the module note above."""
    if _ACCT_CACHE["summary"] is not None and (_time.time() - _ACCT_CACHE["ts"]) < max_age:
        return _ACCT_CACHE["summary"]
    from src.broker.connection import get_ib_lock, is_connected
    from src.broker.account import get_account_summary
    lock = get_ib_lock()
    # Steady state: non-blocking, so a running scan never stalls the page. Cold start (no cached
    # value yet — e.g. right after a restart): briefly BLOCK with a timeout so the FIRST render
    # populates real numbers instead of zeros. A scan holds the lock only in bursts, so a few
    # seconds catches it between cycles. Bounded wait; no asyncio, no new threads.
    cold = _ACCT_CACHE["summary"] is None
    got = False
    try:
        if is_connected():
            got = lock.acquire(timeout=4.0) if cold else lock.acquire(blocking=False)
    except Exception:
        got = False
    if got:
        try:
            s = get_account_summary()  # re-enters the RLock on THIS thread — safe (RLock)
            if s and (s.net_liquidation or 0) > 0:
                _ACCT_CACHE["summary"] = s
                _ACCT_CACHE["ts"] = _time.time()
        finally:
            lock.release()
    return _ACCT_CACHE["summary"]


def _last_snapshot_nlv() -> float:
    """Last persisted options-account NLV from the snapshot table — a cold-start fallback so the
    cards show the real last-known figure instead of zeros while the live summary is still loading
    (e.g. right after a restart, before the IBKR connection/lock yields a fresh read)."""
    try:
        from src.core.models import AccountSnapshot
        from src.core.database import get_db as _get_db
        with _get_db() as db:
            row = (db.query(AccountSnapshot)
                   .filter(AccountSnapshot.net_liquidation.isnot(None),
                           AccountSnapshot.net_liquidation > 0)
                   .order_by(AccountSnapshot.date.desc()).first())
            return float(row.net_liquidation) if row and row.net_liquidation else 0.0
    except Exception:
        return 0.0


def _get_state_val(db, key: str) -> str | None:
    state = db.query(SystemState).filter(SystemState.key == key).first()
    return state.value if state else None


def _exit_score() -> dict | None:
    """data/exit_wrongness.json written weekly by job_exit_wrongness_score (Rain 2026-12-07)."""
    try:
        import json as _json
        from pathlib import Path as _P
        p = _P("data/exit_wrongness.json")
        return _json.loads(p.read_text()) if p.exists() else None
    except Exception:
        return None


def _get_account_data() -> dict:
    """Safely fetch account data — returns zeros if unavailable.
    Reads via the non-blocking cache so a running scan can't stall the page."""
    try:
        summary = _cached_account_summary()
        if summary is None:
            raise ValueError("no cached account summary yet")
        return {
            "net_liquidation": summary.net_liquidation,
            "buying_power": summary.buying_power,
            "excess_liquidity": summary.excess_liquidity,
            "cash_balance": summary.cash_balance,
            "unrealized_pnl": summary.unrealized_pnl,
            "realized_pnl": summary.realized_pnl,
            "maintenance_margin": summary.maintenance_margin,
            "margin_used_pct": (
                summary.maintenance_margin / summary.net_liquidation * 100
                if summary.net_liquidation > 0 else 0
            ),
        }
    except Exception:
        pass
    # Persistent fallback: show the last-known options NLV from the snapshot table rather than a
    # zeroed card while the live summary is still loading (cold start / connection warming up).
    return {
        "net_liquidation": _last_snapshot_nlv(), "buying_power": 0, "excess_liquidity": 0,
        "cash_balance": 0, "unrealized_pnl": 0, "realized_pnl": 0, "maintenance_margin": 0,
        "margin_used_pct": 0,
    }


def _parking_defaults() -> dict:
    """IB-free defaults for the cash-parking card (config only, never touches the lock)."""
    from src.core.config import get_settings
    cfg = get_settings().risk
    base = (getattr(cfg, "fx_base_currency", "EUR") or "EUR").upper()
    eur_sym = getattr(cfg, "fx_park_eur_symbol", "XEON")
    usd_sym = getattr(cfg, "fx_park_usd_symbol", "XFFE")
    return {
        "enabled": bool(getattr(cfg, "fx_treasury_enabled", False)),
        "dry_run": bool(getattr(cfg, "fx_treasury_dry_run", True)),
        "base": base, "eur_symbol": eur_sym, "usd_symbol": usd_sym,
        "eur_annual_pct": 2.0, "usd_annual_pct": 4.5,   # ~€STR / ~SOFR, display only
        "eur_cash": 0.0, "usd_cash": 0.0, "eur_parked": 0.0, "usd_parked": 0.0,
    }


def _get_parking_data() -> dict:
    """Cash-parking card for the EUR-base options account: per-currency cash split (EUR vs USD),
    parked money-market ETF values (XEON/XFFE), and the fx-treasury status. Best-effort — returns
    safe zeros on any IBKR/loop hiccup so the card never breaks the page. See src/strategy/fx_treasury.py.

    Decoupled from the scan lock (see the module note above): a non-blocking acquire of the shared
    IB RLock — free → fresh read + refresh cache; a scan holds it → last-good cache (or defaults)."""
    out = _parking_defaults()
    if _PARK_CACHE["parking"] is not None and (_time.time() - _PARK_CACHE["ts"]) < 2.0:
        return _PARK_CACHE["parking"]
    from src.broker.connection import get_ib, get_ib_lock, is_connected
    lock = get_ib_lock()
    got = False
    try:
        got = is_connected() and lock.acquire(blocking=False)
    except Exception:
        got = False
    if not got:
        return _PARK_CACHE["parking"] or out
    try:
        ib = get_ib()
        from src.broker.account import own_values, own_positions
        vals = own_values(ib.accountValues())
        port = own_positions(ib.portfolio())
        for v in vals:
            if v.tag == "CashBalance" and v.currency:
                cur = v.currency.upper()
                try:
                    if cur == out["base"]:
                        out["eur_cash"] = float(v.value)
                    elif cur == "USD":
                        out["usd_cash"] = float(v.value)
                except (ValueError, TypeError):
                    continue
        for item in port:
            sym = getattr(item.contract, "symbol", "")
            if sym == out["eur_symbol"]:
                out["eur_parked"] += float(getattr(item, "marketValue", 0) or 0)
            elif sym == out["usd_symbol"]:
                out["usd_parked"] += float(getattr(item, "marketValue", 0) or 0)
        _PARK_CACHE["parking"] = out
        _PARK_CACHE["ts"] = _time.time()
    except Exception:
        return _PARK_CACHE["parking"] or out
    finally:
        lock.release()
    return out


def _get_options_start_date() -> str:
    """Inception date for the option-trader performance chart.

    Auto-anchors to *today* the first time the configured options account differs
    from the one the chart was last anchored to — i.e. the 2026-06 split onto the
    dedicated account (U25878705). This makes the graph begin at separation, from
    0%, instead of inheriting the merged account's history (Feb 2026). After that
    first boot the date is stable in SystemState; edit that row to override.
    """
    from src.core.models import SystemState
    from src.core.config import get_settings
    from datetime import datetime

    acct = get_settings().ibkr.account or ""
    today = datetime.utcnow().strftime("%Y-%m-%d")

    with get_db() as db:
        acct_row = db.query(SystemState).filter(
            SystemState.key == "options_perf_account"
        ).first()
        start_row = db.query(SystemState).filter(
            SystemState.key == "options_start_date"
        ).first()

        # First run under a new trading account → (re)anchor inception to today.
        if acct_row is None or acct_row.value != acct:
            if start_row:
                start_row.value = today
            else:
                db.add(SystemState(key="options_start_date", value=today))
            if acct_row:
                acct_row.value = acct
            else:
                db.add(SystemState(key="options_perf_account", value=acct))
            return today

        if start_row:
            return start_row.value
        db.add(SystemState(key="options_start_date", value=today))
        return today


def _get_total_invested() -> dict:
    """Net capital deposited into the OPTIONS account (deposits − withdrawals), from the
    Flex-sourced injection ledger — the same ledger the /portfolio "Total Invested" card
    reads, scoped to the options account_id. Returns both views:
      usd  — each deposit converted at the FX rate of its deposit date (amount_usd),
             the figure to set against the USD NLV shown on this page
      base — the raw deposited amount in the funding currency (EUR, amount_original)
    Both 0.0 (card shows "—") until the options Flex sync has run."""
    try:
        from src.core.config import get_settings
        from src.portfolio.capital_injections import (
            get_total_invested_base, get_total_invested_usd,
        )
        options_account = get_settings().ibkr.account or None
        if not options_account:
            return {"usd": 0.0, "base": 0.0}
        return {
            "usd": float(get_total_invested_usd(account_id=options_account) or 0.0),
            "base": float(get_total_invested_base(account_id=options_account) or 0.0),
        }
    except Exception as e:
        from src.core.logger import get_logger
        get_logger(__name__).warning("options_total_invested_failed", error=str(e))
        return {"usd": 0.0, "base": 0.0}


def _eur_usd_rate() -> float | None:
    """USD per 1 EUR for the Account Overview "$" sub-lines. Source: the hourly IBKR
    ExchangeRate cache (data/portfolio_account_cache.json["fx_rates"], LOCAL→BASE with
    EUR = 1.0), so EUR→USD = 1 / rate["USD"]. None when unavailable → sub-lines hidden."""
    try:
        from src.portfolio.fx import load_fx_rates
        usd_to_eur = float(load_fx_rates().get("USD") or 0.0)
        return (1.0 / usd_to_eur) if usd_to_eur > 0 else None
    except Exception:
        return None


def _get_performance_data() -> dict:
    """
    Build performance chart as % return using daily account snapshots.
    - "actual" line: NLV return vs invested capital, anchored to 0% at inception
    - "target" line: 12% annualized return % over same period

    Capital deposits are deposit-proof: each snapshot's return divides NLV by the
    cumulative deposits *as of that date*, so fresh cash lifts NLV and invested
    capital together and the return dilutes instead of spiking. Falls back to
    trade-based calc if no snapshots yet.
    """
    from src.core.models import AccountSnapshot, Trade, TradeType
    from src.core.config import get_settings
    from datetime import datetime

    # ── Inception (separation day) — also filters out pre-split snapshots ──
    start_date_str = _get_options_start_date()
    start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
    daily_target_rate = (1.12 ** (1 / 365)) - 1   # 12%/yr (was 24% until 2026-11-11)

    options_account = get_settings().ibkr.account

    with get_db() as db:
        snapshots = (
            db.query(AccountSnapshot)
            .filter(AccountSnapshot.date >= start_date_str)
            .order_by(AccountSnapshot.date.asc())
            .all()
        )

    # Drop snapshots with no/zero NLV. These are transient rows written right after a restart,
    # before the IBKR account summary has loaded — net_liquidation comes back 0, and (0/invested - 1)
    # = -100% spikes the chart straight down (and, if it's the first point, anchors everything there).
    # The graph "recovers" only when a real NLV snapshot lands. Filtering them removes the false fall.
    snapshots = [s for s in snapshots if s.net_liquidation and s.net_liquidation > 0]

    # ── Snapshot-based chart (preferred, handles deposits correctly) ──
    if len(snapshots) >= 1:
        labels = []
        actual_line = []
        target_line = []

        # Time-aware invested capital, in the account's BASE currency — MUST match net_liquidation,
        # which get_account_summary takes in BASE (account.py _val prefers currency=='BASE'). The
        # account is EUR-funded (deposits are EUR, amount_original), so invested = sum(amount_original).
        # Using amount_USD here was the bug: it divided a EUR NLV by a USD-converted invested (€×~1.14)
        # → a fake ~10-20% loss the moment real EUR deposits replaced the USD-guess bootstrap. Mirrors
        # the portfolio chart, which divides EUR NLV by get_total_invested_base (also amount_original).
        from src.portfolio.models import PortfolioCapitalInjection
        with get_db() as db:
            inj_rows = (
                db.query(PortfolioCapitalInjection)
                .filter(PortfolioCapitalInjection.account_id == options_account)
                .order_by(PortfolioCapitalInjection.date.asc())
                .all()
            )
        injections = [(r.date, r.amount_original or 0.0) for r in inj_rows]

        # Deposit-adjusted return ANCHORED TO INCEPTION: invested = the account's NLV at the first
        # snapshot (the inception baseline — whatever funding existed then, INCLUDING any initial
        # internal transfer that Flex never reports as a cash deposit) PLUS net deposits made AFTER
        # inception. This is robust to an incomplete early deposit ledger: the old "sum deposits from
        # zero" gave invested €15k on a day NLV was already ~€20k (the ~€5k initial transfer is missing
        # from Flex) → a fake +35% first point that the 0%-anchor then subtracted off every later point
        # (6/30 read −33%). Both inception_nlv and the deposits are in the account BASE currency (EUR).
        inception_date = str(snapshots[0].date)[:10]
        inception_nlv = snapshots[0].net_liquidation or 1
        from datetime import date as _date
        _DEPOSIT_GRACE_DAYS = 7   # Flex value-dates a deposit a day or two from when the cash lands in
                                  # NLV; recognise a near-future deposit early ONLY when NLV already
                                  # reflects it, so the deposit dilutes the return rather than spiking it.

        def _invested_as_of(date_str: str, nlv: float) -> float:
            base = inception_nlv
            for d, amt in injections:               # injections sorted by date asc
                dd = str(d)[:10]
                if dd <= inception_date:
                    continue                         # pre/at-inception funding already in inception_nlv
                if dd <= date_str:
                    base += amt
                    continue
                try:
                    gap = (_date.fromisoformat(dd) - _date.fromisoformat(str(date_str)[:10])).days
                except Exception:
                    break
                if 0 < gap <= _DEPOSIT_GRACE_DAYS and nlv >= (base + amt) * 0.98:
                    base += amt                      # near-future deposit already reflected in NLV
                else:
                    break
            return base

        # Compute raw returns, then anchor first point to 0%
        raw_returns = []
        for snap in snapshots:
            invested = _invested_as_of(snap.date, snap.net_liquidation)
            nlv_return = (snap.net_liquidation / invested - 1) * 100
            raw_returns.append(nlv_return)
        anchor = raw_returns[0] if raw_returns else 0

        # Always start from inception date, even if first snapshot is later
        if snapshots[0].date > start_date_str:
            labels.append(start_date_str)
            actual_line.append(0)
            target_line.append(0)

        for snap, raw in zip(snapshots, raw_returns):
            labels.append(snap.date)
            actual_line.append(round(raw - anchor, 2))

            snap_date = datetime.strptime(snap.date, "%Y-%m-%d")
            days = max((snap_date - start_date).days, 0)
            target_pct = ((1 + daily_target_rate) ** days - 1) * 100
            target_line.append(round(target_pct, 2))

        # Ensure at least 2 points so the chart renders
        if len(labels) < 2:
            today = datetime.utcnow().strftime("%Y-%m-%d")
            if today == labels[-1]:
                # Same day — add "Day 1" as next day
                from datetime import timedelta
                tomorrow = (datetime.utcnow() + timedelta(days=1)).strftime("%Y-%m-%d")
                labels.append(tomorrow)
            else:
                labels.append(today)
            actual_line.append(actual_line[-1])
            days = max((datetime.utcnow() - start_date).days + 1, 1)
            target_line.append(round(((1 + daily_target_rate) ** days - 1) * 100, 2))

        return {"labels": labels, "actual": actual_line, "target": target_line}

    # ── No snapshots at all: use trade-based with fixed start date ──
    with get_db() as db:
        trades = (
            db.query(Trade)
            .filter(Trade.order_status.in_(["FILLED", "filled"]))
            .order_by(Trade.created_at.asc())
            .all()
        )

    if not trades:
        # Show empty chart starting from inception
        today = datetime.utcnow().strftime("%Y-%m-%d")
        days = max((datetime.utcnow() - start_date).days, 0)
        target_pct = ((1 + daily_target_rate) ** days - 1) * 100
        return {
            "labels": [start_date_str, today],
            "actual": [0, 0],
            "target": [0, round(target_pct, 2)],
        }

    try:
        summary = _cached_account_summary()
        net_liq = summary.net_liquidation if summary and summary.net_liquidation > 0 else 100000
    except Exception:
        net_liq = 100000

    total_premium = 0.0
    for t in trades:
        if t.trade_type in (TradeType.SELL_PUT, TradeType.SELL_CALL):
            total_premium += (t.premium or 0) * (t.quantity or 1) * 100 - (t.commission or 0)
        elif t.trade_type in (TradeType.BUY_PUT, TradeType.BUY_CALL):
            total_premium -= (t.premium or 0) * (t.quantity or 1) * 100 + (t.commission or 0)

    starting_nlv = max(net_liq - total_premium, net_liq * 0.8)

    # Start from inception
    labels = [start_date_str]
    actual_line = [0]
    target_line = [0]
    cum_pnl = 0.0
    current_date = None

    for t in trades:
        t_date = t.created_at.strftime("%Y-%m-%d") if t.created_at else ""
        if not t_date:
            continue
        if t.trade_type in (TradeType.SELL_PUT, TradeType.SELL_CALL):
            cum_pnl += (t.premium or 0) * (t.quantity or 1) * 100 - (t.commission or 0)
        elif t.trade_type in (TradeType.BUY_PUT, TradeType.BUY_CALL):
            cum_pnl -= (t.premium or 0) * (t.quantity or 1) * 100 + (t.commission or 0)

        if t_date != current_date:
            labels.append(t_date)
            actual_line.append(round((cum_pnl / starting_nlv) * 100, 2))
            days = max((t.created_at.date() - start_date.date()).days, 0) if t.created_at else 0
            target_line.append(round(((1 + daily_target_rate) ** days - 1) * 100, 2))
            current_date = t_date
        else:
            if actual_line:
                actual_line[-1] = round((cum_pnl / starting_nlv) * 100, 2)

    return {"labels": labels, "actual": actual_line, "target": target_line}


def _estimate_suggestion_pnl(s) -> float:
    """
    Estimate the P&L that would have resulted from a suggestion.

    For buy_stock: (current_price - suggested_price) * quantity
    For sell_put: premium collected × quantity × 100 (assumes expired worthless)
    For sell_covered_call: similar premium collection estimate
    For review actions: 0 (can't estimate)
    """
    if not s.limit_price or not s.quantity:
        return 0.0

    if s.action == "buy_stock" and s.current_price:
        # Try to get current price from watchlist metrics
        try:
            from src.core.database import get_db
            from src.portfolio.models import PortfolioWatchlist
            with get_db() as db:
                wl = db.query(PortfolioWatchlist).filter(
                    PortfolioWatchlist.symbol == s.symbol
                ).first()
                if wl and wl.current_price and wl.current_price > 0:
                    return (wl.current_price - s.limit_price) * s.quantity
        except Exception:
            pass
        return 0.0

    elif s.action == "sell_put" and s.limit_price:
        # Premium collected (assumes expired worthless — best case)
        return s.limit_price * s.quantity * 100

    elif s.action in ("sell_covered_call", "sell_call"):
        return (s.limit_price or 0) * (s.quantity or 0) * 100

    return 0.0


def _shadow_stats() -> dict:
    """Shadow selector (2026-11-25) tallies for the rules chip: paper puts sold / settled / net."""
    try:
        from src.core.config import get_settings as _gs
        from src.strategy.shadow_selector import read_jsonl
        cfg = _gs().shadow_selector
        rows = read_jsonl(cfg.log_path)
        sells = [r for r in rows if r.get("kind") == "sell"]
        setts = [r for r in rows if r.get("kind") == "settle"]
        return {"on": cfg.enabled, "sold": len(sells), "settled": len(setts),
                "itm": sum(1 for r in setts if r.get("itm")),
                "net": round(sum(float(r.get("pnl") or 0) for r in setts), 0)}
    except Exception:
        return {"on": False, "sold": 0, "settled": 0, "itm": 0, "net": 0}


def _index_put_mode() -> str:
    """'spread' (1-3 DTE spread sleeve) or 'monthly_atm' (PUT-index shape, Rain 2026-12-04)."""
    try:
        from src.core.config import get_settings as _gs
        return str(getattr(_gs().index_puts, "mode", "spread") or "spread")
    except Exception:
        return "spread"


def _gs_dash():
    """Settings accessor for the dashboard context (local import: config imports nothing from web,
    but routes import config lazily everywhere else — keep the pattern; c87b019 used a bare
    get_settings() here that was never imported → the page 500'd on the 2026-12-05 restart)."""
    from src.core.config import get_settings
    return get_settings()


def _index_puts_on() -> bool:
    """Phase 2 chip state: sleeve enabled AND out of dry-run."""
    try:
        from src.core.config import get_settings as _gs
        ip = getattr(_gs(), "index_puts", None)
        return bool(ip and ip.enabled and not ip.dry_run)
    except Exception:
        return False


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with get_db() as db:
        open_positions = (
            db.query(Position)
            .filter(Position.status == PositionStatus.OPEN)
            .all()
        )
        # Hide expired-but-still-OPEN options: once expiry has passed (strict <,
        # matching the reconciler), the option is gone from IBKR (assigned or
        # expired worthless) and only lingers as OPEN until the background sync
        # catches up. Dropping it here removes the display lag in both the Open
        # Positions table and the Short-puts card without waiting for that sync.
        _today = date.today().strftime("%Y%m%d")
        open_positions = [
            p for p in open_positions
            if not (
                p.position_type in ("short_put", "short_call", "covered_call")
                and p.expiry and p.expiry < _today
            )
        ]
        closed_positions = (
            db.query(Position)
            .filter(Position.status.in_([PositionStatus.CLOSED, PositionStatus.EXPIRED]))
            .all()
        )

        # System state
        current_vix = _get_state_val(db, "current_vix")
        vix_spike = _get_state_val(db, "vix_spike")
        effective_vix_tier = _get_state_val(db, "effective_vix_tier")
        spy_ma50 = _get_state_val(db, "spy_ma50")
        spy_distance_below_ma50 = _get_state_val(db, "spy_distance_below_ma50")
        drawdown_5d = _get_state_val(db, "drawdown_5d")
        paused_state = _get_state_val(db, "paused")
        spy_bullish = _get_state_val(db, "spy_bullish")
        spy_fast_ma = _get_state_val(db, "spy_fast_ma")
        spy_slow_ma = _get_state_val(db, "spy_slow_ma")
        spy_price = _get_state_val(db, "spy_price")
        eu_bullish = _get_state_val(db, "eu_bullish")
        eu_price = _get_state_val(db, "eu_price")
        asia_bullish = _get_state_val(db, "asia_bullish")
        asia_price = _get_state_val(db, "asia_price")
        market_regime = _get_state_val(db, "market_regime") or "normal"

        # Daily trade count
        today_start = datetime.combine(date.today(), datetime.min.time())
        daily_count = (
            db.query(Position)
            .filter(
                Position.opened_at >= today_start,
                Position.position_type == "short_put",
            )
            .count()
        )

        total_realized = sum(p.realized_pnl for p in closed_positions)

        # Calculate premium from actual trades (IBKR fills = source of truth)
        all_trades = db.query(Trade).filter(Trade.order_status == OrderStatus.FILLED).all()
        total_premium = 0.0
        for t in all_trades:
            if t.trade_type in (TradeType.SELL_PUT, TradeType.SELL_CALL):
                total_premium += (t.premium or 0) * (t.quantity or 1) * 100 - (t.commission or 0)
            elif t.trade_type in (TradeType.BUY_PUT, TradeType.BUY_CALL):
                total_premium -= (t.premium or 0) * (t.quantity or 1) * 100 + (t.commission or 0)

        open_puts = [p for p in open_positions if p.position_type == "short_put"]
        open_stock = [p for p in open_positions if p.position_type == "stock"]
        open_calls = [p for p in open_positions if p.position_type == "covered_call"]
        # Rain 2026-12-05: net purchase price per assigned lot (strike − put − calls)
        from src.strategy.wheel import lot_net_basis
        lot_basis = {}
        for sp in open_stock:
            try:
                lot_basis[sp.id] = lot_net_basis(db, sp)
            except Exception as e:  # never let a display helper break the page
                log.warning("lot_net_basis_failed", symbol=sp.symbol, error=str(e))

        # 2026-12-05 (Rain, colleague's "capital lock-up" metric): capital sitting in assigned stock at
        # cost, as a share of NLV, and the capital-weighted calendar days those lots have been held.
        # Read-only display; the kill-rule review in Feb 2027 reads this number alongside the NLV.
        lockup = {"cost": 0.0, "pct_nlv": 0.0, "cw_days": 0, "max_days": 0, "n": len(open_stock)}
        try:
            _now = date.today()
            _wsum = 0.0
            for sp in open_stock:
                cost = float(sp.cost_basis or 0) * float(sp.quantity or 0)
                held = (_now - sp.opened_at.date()).days if sp.opened_at else 0
                lockup["cost"] += cost
                _wsum += cost * held
                lockup["max_days"] = max(lockup["max_days"], held)
            if lockup["cost"] > 0:
                lockup["cw_days"] = int(round(_wsum / lockup["cost"]))
        except Exception as e:
            log.warning("lockup_metric_failed", error=str(e))

        # Daily theta estimate — sum across all open short positions
        # Approximation: premium / DTE remaining gives daily decay rate
        # This is conservative (actual theta accelerates as DTE shrinks)
        from datetime import datetime as _dt
        daily_theta = 0.0
        for p in open_puts + open_calls:
            try:
                if p.expiry and p.entry_premium and p.quantity:
                    exp_date = _dt.strptime(p.expiry, "%Y%m%d").date()
                    dte = (exp_date - _dt.utcnow().date()).days
                    if dte > 0:
                        contract_size = 100
                        # Daily theta = remaining premium value / DTE
                        # Use 50% of entry premium as proxy for current value
                        # (assumes we're roughly at midpoint of the trade)
                        remaining = p.entry_premium * 0.5
                        daily_theta += (remaining / dte) * contract_size * p.quantity
            except Exception:
                pass

        _all_recent = (
            db.query(Trade)
            # Recent Trades = EXECUTED trades only. The order path records a provisional row at
            # placement (order_status='SUBMITTED', e.g. a covered call still working), which must
            # NOT appear here as if it traded — it lives in Pending Orders until it fills.
            .filter(Trade.order_status.in_(["FILLED", "filled"]))
            .order_by(Trade.created_at.desc())
            .limit(50)
            .all()
        )
        # Suppress IBKR-side BUY_PUT (@$0) + BUY_STOCK rows when a wheel-side
        # ASSIGNMENT row exists for the same conceptual event. Keyed on
        # (symbol, strike, expiry) so it works across days — the wheel's
        # overnight cron writes ASSIGNMENT a day later than ibkr_sync writes
        # the IBKR rows.
        _assignment_keys = set()
        _assignment_symbols = set()
        for t in _all_recent:
            if t.trade_type == TradeType.ASSIGNMENT:
                _assignment_keys.add((t.symbol, t.strike, t.expiry))
                _assignment_symbols.add(t.symbol)
        recent_trades = []
        for t in _all_recent:
            if t.trade_type == TradeType.BUY_PUT:
                if (t.symbol, t.strike, t.expiry) in _assignment_keys:
                    continue
            elif t.trade_type == TradeType.BUY_STOCK:
                # IBKR's assignment BUY_STOCK has strike=0/expiry='' — can't
                # match on the full triple. Fall back to symbol-only.
                if t.symbol in _assignment_symbols:
                    continue
            recent_trades.append(t)
        recent_trades = recent_trades[:15]

        # Portfolio (Winston) recent transactions
        from src.portfolio.models import PortfolioTransaction
        recent_portfolio_trades = (
            db.query(PortfolioTransaction)
            .order_by(PortfolioTransaction.created_at.desc())
            .limit(15)
            .all()
        )

        # Pending suggestions count — split by source
        from src.core.suggestions import TradeSuggestion
        pending_options = db.query(TradeSuggestion).filter(
            TradeSuggestion.status.in_(["pending", "submitted", "approved", "queued"]),
            TradeSuggestion.source == "options",
        ).count()
        pending_portfolio = db.query(TradeSuggestion).filter(
            TradeSuggestion.status.in_(["pending", "submitted", "approved", "queued"]),
            TradeSuggestion.source == "portfolio",
        ).count()

        # IPO watchlist — count IPOs with confirmed dates within 30 days
        from src.ipo.models import IpoWatchlist
        from datetime import timedelta
        ipo_soon_cutoff = (datetime.utcnow() + timedelta(days=30)).strftime("%Y-%m-%d")
        today_str = datetime.utcnow().strftime("%Y-%m-%d")
        ipo_confirmed = db.query(IpoWatchlist).filter(
            IpoWatchlist.status == "watching",
            IpoWatchlist.expected_date.isnot(None),
            IpoWatchlist.expected_date != "",
            IpoWatchlist.expected_date <= ipo_soon_cutoff,
            IpoWatchlist.expected_date >= today_str,
        ).count()

    # Account data (separate to avoid DB session issues)
    account = _get_account_data()
    if lockup["cost"] > 0 and account.get("net_liquidation"):
        lockup["pct_nlv"] = lockup["cost"] / float(account["net_liquidation"]) * 100
    parking = _get_parking_data()
    total_invested = _get_total_invested()
    eurusd = _eur_usd_rate()
    try:
        performance = _get_performance_data()
    except Exception as e:
        from src.core.logger import get_logger
        get_logger(__name__).warning("performance_data_error", error=str(e))
        today = datetime.utcnow().strftime("%Y-%m-%d")
        performance = {
            "labels": ["2026-02-20", today],
            "actual": [0, 0],
            "target": [0, 0],
        }

    # Open orders — use cached data to prevent dashboard freeze
    # The cache is updated by the health check job every 5 minutes
    sleeve_pnl = None
    try:
        from src.strategy.sleeve_pnl import compute_sleeve_pnl
        with get_db() as _sdb:
            sleeve_pnl = compute_sleeve_pnl(_sdb)
    except Exception as _e:
        log.warning("sleeve_pnl_failed", error=str(_e))
    open_orders = []
    try:
        from src.broker.orders import get_cached_open_orders
        open_orders = get_cached_open_orders()
    except Exception:
        pass

    # NLV-net-of-debt card intentionally DISABLED on the options dashboard.
    # After the 2026-06 account split this page shows the dedicated options
    # account (U25878705), which carries no external/shareholder borrowings —
    # its NLV needs no debt correction. The Bruno loan book (data/bruno.db) is
    # the LENDER PORTAL's data, operated separately (and is the son's), so
    # netting it against the options NLV showed the wrong party's debt. The
    # borrower loan book stays accessible under /borrower/*; it just no longer
    # bleeds into the options NLV here. Template hides the card when None.
    debt_card = None

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "connected": is_connected(),
        "history_farm": _history_farm_for_template(),
        "gateway_restart": _gateway_restart_for_template(),
        "paused": paused_state == "true",
        "current_vix": float(current_vix) if current_vix else None,
        "vix_spike": float(vix_spike) if vix_spike else None,
        "effective_vix_tier": effective_vix_tier or None,
        "spy_ma50": float(spy_ma50) if spy_ma50 else None,
        "spy_distance_below_ma50": float(spy_distance_below_ma50) if spy_distance_below_ma50 else None,
        "drawdown_5d": float(drawdown_5d) if drawdown_5d else None,
        "spy_bullish": spy_bullish == "true" if spy_bullish else None,
        "spy_fast_ma": float(spy_fast_ma) if spy_fast_ma else None,
        "spy_slow_ma": float(spy_slow_ma) if spy_slow_ma else None,
        "spy_price": float(spy_price) if spy_price else None,
        "eu_bullish": eu_bullish == "true" if eu_bullish else None,
        "eu_price": float(eu_price) if eu_price else None,
        "asia_bullish": asia_bullish == "true" if asia_bullish else None,
        "asia_price": float(asia_price) if asia_price else None,
        "market_regime": market_regime,
        "daily_count": daily_count,
        "daily_limit": 10,
        "open_puts": len(open_puts),
        "open_stock": len(open_stock),
        "lockup": lockup,
        "exit_score": _exit_score(),
        "open_calls": len(open_calls),
        # Position slots (NLV-tiered cap; counts only slot-consuming short_put + stock,
        # matching the live check_position_limit gate)
        "slots_used": len(open_puts) + len(open_stock),
        "slots_max": adaptive_max_positions(account["net_liquidation"] or 0),
        "total_open": len(open_positions),
        "total_closed": len(closed_positions),
        "total_realized": total_realized,
        "total_premium": total_premium,
        "daily_theta": round(daily_theta, 2),
        "open_positions": open_positions,
        "lot_basis": lot_basis,
        "recent_trades": recent_trades,
        "recent_portfolio_trades": recent_portfolio_trades,
        "pending_count": pending_options + pending_portfolio,
        "pending_options": pending_options,
        "pending_portfolio": pending_portfolio,
        "ipo_confirmed": ipo_confirmed,
        "open_orders": open_orders,
        # Account
        "net_liquidation": account["net_liquidation"],
        "buying_power": account["buying_power"],
        "excess_liquidity": account["excess_liquidity"],
        "cash_balance": account["cash_balance"],
        "unrealized_pnl": account["unrealized_pnl"],
        "margin_used_pct": account["margin_used_pct"],
        "maintenance_margin": account["maintenance_margin"],
        "debt_card": debt_card,
        # Net deposits into the options account — same ledger as the /portfolio
        # "Total Invested" card. {"usd": FX-at-deposit USD, "base": EUR deposited}.
        "total_invested_usd": total_invested["usd"],
        "total_invested_base": total_invested["base"],
        # EUR→USD for the "$ …" sub-lines under the EUR account cards; None hides them.
        "eurusd": eurusd,
        # Cash parking (FX treasury: EUR→XEON / USD→XFFE, USD debit auto-close)
        "parking": parking,
        "index_puts_on": _index_puts_on(),
        "index_put_mode": _index_put_mode(),
        "put_selling_on": bool(getattr(_gs_dash().strategy, "put_selling_enabled", True)),
        "shadow": _shadow_stats(),
        "sleeve_pnl": sleeve_pnl,
        # Performance chart
        "perf_labels": performance["labels"],
        "perf_actual": performance["actual"],
        "perf_target": performance["target"],
    })


def _history_farm_for_template() -> dict:
    """Header chip: the options gateway's history farm died after its nightly restart
    on 11-12 and 11-13 — no stock prices all day, nothing on the page said so."""
    try:
        from src.broker.market_data import history_farm_state
        return history_farm_state()
    except Exception:
        return {"dead": False}


def _gateway_restart_for_template():
    """{"start","until","tz"} while the options gateway's daily auto-restart window is open
    (07:00–07:10 Luxembourg), else None. Only used when the connection is down, so the header
    says "reconnecting — daily gateway restart" instead of a bare "Offline" (2026-11-20)."""
    try:
        from src.broker.gateway_schedule import gateway_restart_window
        return gateway_restart_window()
    except Exception:
        return None
