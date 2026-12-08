"""Read-only Global-Trading-Hours quote log for the XSP sleeve (Rain 2026-12-08: "start the GTH log").

Question for the two weeks: would the sleeve's own spread (short at k·σ·√DTE, wing 3% lower) clear the
credit floor in Cboe's overnight session (20:15–09:25 ET; XSP eligible since 2022-12-11, IBKR trades it
with "fill outside RTH") on days the 10:10 / 14:10 ET scans reject it? Three checkpoints a day —
02:00 ET (Asia), 07:00 ET (Europe), 10:12 ET (regular-session reference, two minutes after the real
scan) — each quote the 1-DTE and 2-DTE spreads the day's scans would consider and append one row per
DTE to data/xsp_gth_quotes.jsonl. No orders, no positions, no state besides the file.
Report: scripts/xsp_gth_report.py.

Overnight the XSP index itself is not published (SPX is a regular-session index), so the reference
spot is last XSP value × SPY overnight mid / SPY last close; falls back to the stale index value and
says so in `spot_source`.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

import pytz

from src.core.logger import get_logger
from src.strategy.index_puts import (append_jsonl, credit_ratio, daily_sigma, index_put_strike,
                                     pick_expiry, strike_sigma, wing_strike)

log = get_logger(__name__)

LABELS = {"02:00": "asia", "07:00": "europe", "10:12": "rth_ref"}


def label_for(time_et: str) -> str:
    return LABELS.get(time_et, f"t{time_et.replace(':', '')}")


def reference_spot(xsp_last: Optional[float], spy_now: Optional[float], spy_close: Optional[float],
                   spy_kind: str = "mid") -> tuple[Optional[float], str]:
    """Overnight XSP reference: last XSP × SPY now / SPY last close. (value, source-label)."""
    if not xsp_last or xsp_last <= 0:
        return None, "none"
    if spy_now and spy_close and spy_now > 0 and spy_close > 0:
        return float(xsp_last) * float(spy_now) / float(spy_close), f"xsp_x_spy_{spy_kind}"
    return float(xsp_last), "xsp_last_stale"


def _mid(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    if bid and ask and bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return None


def build_row(*, label: str, dte: int, expiry: str, ref_spot: float, spot_source: str,
              spy_now: Optional[float], spy_close: Optional[float], xsp_last: Optional[float],
              vix: Optional[float], sigma: float, strike: float, wing: float,
              short_q: tuple, wing_q: tuple, floor: float, ts: Optional[datetime] = None) -> dict:
    """One JSONL row. Executable credit = short BID − wing ASK (what the sleeve's order would get);
    mid credit alongside. Ratios as index_puts.credit_ratio; passes_floor against the scan's floor."""
    sb, sa = short_q
    wb, wa = wing_q
    exec_credit = (sb - wa) if (sb and wa and sb > 0 and wa > 0) else None
    m_s, m_w = _mid(sb, sa), _mid(wb, wa)
    mid_credit = (m_s - m_w) if (m_s is not None and m_w is not None) else None
    ratio_exec = credit_ratio(exec_credit, strike, wing) if exec_credit and exec_credit > 0 else None
    ratio_mid = credit_ratio(mid_credit, strike, wing) if mid_credit and mid_credit > 0 else None
    passes = None
    if ratio_exec is not None and floor and floor > 0:
        passes = ratio_exec >= float(floor)
    elif exec_credit is not None and exec_credit <= 0:
        passes = False
    spread_pct = ((sa - sb) / m_s) if (m_s and sa and sb) else None
    ts = ts or datetime.utcnow()
    return {
        "type": "gth_quote", "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "label": label, "dte": dte,
        "expiry": expiry, "ref_spot": round(ref_spot, 2), "spot_source": spot_source,
        "spy_now": spy_now, "spy_close": spy_close, "xsp_last": xsp_last, "vix": vix,
        "sigma_daily": round(sigma, 5), "strike": strike, "wing": wing,
        "short_bid": sb, "short_ask": sa, "wing_bid": wb, "wing_ask": wa,
        "net_credit_exec": None if exec_credit is None else round(exec_credit, 2),
        "net_credit_mid": None if mid_credit is None else round(mid_credit, 2),
        "ratio_exec": None if ratio_exec is None else round(ratio_exec, 4),
        "ratio_mid": None if ratio_mid is None else round(ratio_mid, 4),
        "floor": floor, "passes_floor": passes,
        "short_spread_pct": None if spread_pct is None else round(spread_pct, 3),
    }


def spy_quote_now() -> tuple[Optional[float], str]:
    """SPY right now from the options gateway: (bid+ask)/2 when both sides quote (IBKR carries the
    overnight book), else last, else None. Returns (value, kind)."""
    try:
        from ib_insync import Stock
        from src.broker.connection import get_ib, get_ib_lock
        from src.broker.market_data import _ensure_market_data_type
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            c = Stock("SPY", "SMART", "USD")
            if not ib.qualifyContracts(c):
                return None, "none"
            t = ib.reqMktData(c, "", False, False)
            ib.sleep(3)
            ib.cancelMktData(c)
            bid = float(t.bid) if t.bid and t.bid > 0 else None
            ask = float(t.ask) if t.ask and t.ask > 0 else None
            if bid and ask:
                return (bid + ask) / 2.0, "mid"
            if t.last and t.last > 0:
                return float(t.last), "last"
            return None, "none"
    except Exception as e:
        log.debug("xsp_gth_spy_quote_error", error=str(e))
        return None, "none"


def snapshot(label: str, cfg, *, today_et: Optional[date] = None) -> list[dict]:
    """Quote the 1-DTE and 2-DTE spreads for this checkpoint and append the rows. Returns them
    (empty when sigma, spot or the chain is unavailable — logged, never raised)."""
    from src.broker.market_data import (_index_spot_once, get_index_option_chain_quotes,
                                        get_index_option_params, get_index_spot)
    from src.portfolio.fmp import get_price_history

    today_et = today_et or datetime.now(pytz.timezone("US/Eastern")).date()
    closes = get_price_history("SPY", int(cfg.sigma_lookback * 1.6) + 15) or []
    sigma_real = daily_sigma(closes, cfg.sigma_lookback)
    if sigma_real is None:
        log.warning("xsp_gth_no_sigma", bars=len(closes))
        return []
    vix = _index_spot_once("VIX", "CBOE", 3)
    sigma = strike_sigma(sigma_real, vix, getattr(cfg, "sigma_source", "realized"))
    xsp_last = get_index_spot(cfg.symbol, cfg.exchange)
    spy_now, spy_kind = spy_quote_now()
    spy_close = float(closes[-1]) if closes else None
    ref, src = reference_spot(xsp_last, spy_now, spy_close, spy_kind)
    if ref is None:
        log.warning("xsp_gth_no_spot", label=label)
        return []
    exps, strikes, _cid = get_index_option_params(cfg.symbol, cfg.exchange)
    if not exps:
        log.warning("xsp_gth_no_chain", label=label)
        return []
    rows: list[dict] = []
    for dte in (1, 2):
        expiry = pick_expiry(exps, today_et, dte)
        if not expiry:
            continue
        strike = index_put_strike(ref, sigma, dte=dte, sigma_k=cfg.sigma_k, otm_floor=cfg.otm_floor)
        if strikes:
            below = [k for k in strikes if k <= strike]
            if below:
                strike = max(below)
        wing = wing_strike(strike, cfg.spread_width_pct, strikes)
        quotes = get_index_option_chain_quotes(cfg.symbol, expiry, [strike, wing], "P",
                                               cfg.exchange, cfg.trading_class)
        floor = (float(getattr(cfg, "min_credit_ratio_afternoon", 0.0) or 0.0) if dte >= 2
                 else float(getattr(cfg, "min_credit_ratio", 0.0) or 0.0))
        row = build_row(label=label, dte=dte, expiry=expiry, ref_spot=ref, spot_source=src,
                        spy_now=spy_now, spy_close=spy_close, xsp_last=xsp_last, vix=vix, sigma=sigma,
                        strike=strike, wing=wing, short_q=quotes.get(strike, (None, None)),
                        wing_q=quotes.get(wing, (None, None)), floor=floor)
        append_jsonl(cfg.gth_log_path, row)
        rows.append(row)
        log.info("xsp_gth_quote_logged", label=label, dte=dte, expiry=expiry, strike=strike, wing=wing,
                 net_credit_exec=row["net_credit_exec"], ratio_exec=row["ratio_exec"],
                 passes_floor=row["passes_floor"], spot_source=src, path=cfg.gth_log_path)
    return rows
