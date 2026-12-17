"""
Market data — stock quotes, option chains, VIX, SPY MA.
All contract creation uses per-stock exchange and currency from the watchlist.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from ib_insync import Stock, Index, Option, Contract, OptionChain

from src.broker.connection import get_ib, get_ib_lock
from src.core.config import get_settings
from src.core.logger import get_logger

log = get_logger(__name__)


# ── Per-symbol fail cache ────────────────────────────────────
# When a symbol fails price/IV fetch repeatedly, skip it temporarily
# to avoid IBKR pacing violations (60 historical data requests / 10 min)
_price_fail_counts: dict[str, int] = {}
_price_fail_until: dict[str, datetime] = {}
_PRICE_FAIL_THRESHOLD = 5       # failures before temporary skip
_PRICE_FAIL_COOLDOWN_MIN = 5   # minutes to skip after threshold reached


# ── Short-TTL price cache ────────────────────────────────────
# get_stock_price() is called SEVERAL times per symbol per scan (risk screening, contract
# building, sizing) and every call was a fresh reqHistoricalData. Across ~75 symbols that
# blows through IBKR's ~60-historical-requests-per-10-minutes pacing budget, so requests
# stall server-side and ib_insync cancels them when its timeout expires — 98 timeouts, each
# paired 1:1 with an Error 162 "query cancelled", in a single session. That starved the scan
# of prices even after option chains resolved correctly, so nothing could be sold.
#
# Caching successful prices briefly collapses the duplicate fetches (the actual pacing
# driver) and shortens how long the shared IB lock is held. TTL is deliberately short so
# trading decisions stay fresh; callers that need a real-time tick use get_stock_live_price().
_price_cache: dict[tuple[str, str, str], tuple[float, datetime]] = {}
_PRICE_CACHE_TTL_SEC = 60


# Exchanges where IBKR's SMART router can re-route after qualifyContracts.
# Direct-only markets (MEXI, JSE, TASE, BVMF, VSE) must keep their original exchange
# after qualification — overriding to SMART breaks historical-data requests with Error 200.
_SMART_ROUTABLE_EXCHANGES = {
    "SMART", "NYSE", "NASDAQ", "ARCA", "BATS", "AMEX", "ISLAND",
    "LSE", "IBIS", "SBF", "AEB", "SWX", "BM", "BVME", "SFB",
    "CSE", "HEX", "OSE", "ENEXT.BE", "ISE",
    "TSE", "TSEJ", "SEHK", "SGX", "ASX", "KSE", "NSE", "IDX", "TWSE",
}


def _is_symbol_blocked(symbol: str) -> bool:
    """Check if a symbol is temporarily blocked due to repeated failures."""
    until = _price_fail_until.get(symbol)
    if until and datetime.now() < until:
        return True
    if until and datetime.now() >= until:
        # Cooldown expired, reset
        _price_fail_counts.pop(symbol, None)
        _price_fail_until.pop(symbol, None)
    return False


def _record_symbol_failure(symbol: str):
    """Record a failure for a symbol; block it after threshold."""
    count = _price_fail_counts.get(symbol, 0) + 1
    _price_fail_counts[symbol] = count
    if count >= _PRICE_FAIL_THRESHOLD:
        blocked_until = datetime.now() + timedelta(minutes=_PRICE_FAIL_COOLDOWN_MIN)
        _price_fail_until[symbol] = blocked_until
        log.info("price_symbol_blocked", symbol=symbol, failures=count,
                 blocked_until=blocked_until.strftime("%H:%M:%S"))


def _record_symbol_success(symbol: str):
    """Reset failure counter on success."""
    _price_fail_counts.pop(symbol, None)
    _price_fail_until.pop(symbol, None)


# ── History-farm breaker (2026-11-14) ───────────────────────
# get_stock_price() is history-based. When the gateway comes back from its nightly
# auto-restart with the HMDS farm dead (11-12 and 11-13: every request timed out all
# day), each name costs 2 × 20 s of timeouts, a 24-name put scan holds the scan lock
# for the whole 30-min cycle, and the CC / stop / XSP jobs (60 s lock wait) all skip.
# The connection itself is up, so the "connection dead" abort never fires. This tracks
# consecutive TIMEOUT-shaped failures (slow, ≥ _FARM_SLOW_SECS) across symbols — a
# permission refusal or an unknown contract fails fast and does not count — and the
# put scan aborts once the farm is judged dead. The first success clears it.
_FARM_DEAD_THRESHOLD = 4
_FARM_SLOW_SECS = 15.0
_farm: dict = {"consecutive": 0, "dead": False, "dead_since": None, "last_ok": None,
               "last_fail": None, "last_symbol": None}


def _farm_note_success(symbol: str) -> None:
    was_dead = _farm["dead"]
    _farm.update(consecutive=0, dead=False, last_ok=datetime.now())
    if was_dead:
        log.warning("history_farm_recovered", symbol=symbol,
                    dead_since=_farm["dead_since"].strftime("%H:%M:%S") if _farm["dead_since"] else None)
        _farm["dead_since"] = None


def _farm_note_failure(symbol: str, elapsed_secs: float) -> None:
    if elapsed_secs < _FARM_SLOW_SECS:
        return  # fast refusal (permissions, unknown contract) — not a farm symptom
    _farm["consecutive"] += 1
    _farm["last_fail"] = datetime.now()
    _farm["last_symbol"] = symbol
    if _farm["consecutive"] >= _FARM_DEAD_THRESHOLD and not _farm["dead"]:
        _farm.update(dead=True, dead_since=datetime.now())
        log.warning("history_farm_dead", consecutive=_farm["consecutive"], last_symbol=symbol,
                    action="restart the options gateway: deploy/restart-gateway-options.sh")


def history_farm_dead() -> bool:
    """True once _FARM_DEAD_THRESHOLD consecutive slow price failures have been seen
    and no price has succeeded since."""
    return bool(_farm["dead"])


def history_farm_state() -> dict:
    fmt = lambda d: d.strftime("%H:%M:%S") if d else None
    return {"dead": bool(_farm["dead"]), "consecutive": int(_farm["consecutive"]),
            "dead_since": fmt(_farm["dead_since"]), "last_ok": fmt(_farm["last_ok"]),
            "last_fail": fmt(_farm["last_fail"]), "last_symbol": _farm["last_symbol"]}


def _reset_history_farm_for_tests() -> None:
    _farm.update(consecutive=0, dead=False, dead_since=None, last_ok=None, last_fail=None, last_symbol=None)


# ── Option quote feed (live vs delayed) ─────────────────────
# IBKR reports the data type it actually served on every reqMktData stream
# (1 live, 2 frozen, 3 delayed, 4 delayed-frozen). The screener notes it after
# each option quote so trade_sync can stamp the fill-vs-quote log with the feed
# the quote came from — the OPRA subscription A/B (2026-10-13) is read off this.
_FEED_NAMES = {1: "live", 2: "frozen", 3: "delayed", 4: "delayed_frozen"}
_OPTION_FEED: dict = {"name": None, "at": None}


def feed_name(market_data_type) -> str:
    """Map an IBKR marketDataType id to a short label ('unknown' for anything else)."""
    try:
        return _FEED_NAMES.get(int(market_data_type), "unknown")
    except (TypeError, ValueError):
        return "unknown"


def note_option_feed(ticker) -> str:
    """Record the feed type IBKR reported on an option ticker; returns its label."""
    name = feed_name(getattr(ticker, "marketDataType", None))
    _OPTION_FEED["name"] = name
    _OPTION_FEED["at"] = datetime.utcnow()
    return name


def option_feed() -> str:
    """Feed label of the most recent option quote this session ('unknown' before the first)."""
    return _OPTION_FEED["name"] or "unknown"


# ── Helpers ─────────────────────────────────────────────────
def _ensure_market_data_type():
    """Set market data type.
    
    Type 4 = delayed frozen — works with reqHistoricalData without
    needing real-time streaming subscriptions. Falls back gracefully.
    """
    try:
        ib = get_ib()
        ib.reqMarketDataType(4)  # 4 = delayed frozen (most permissive)
    except Exception:
        pass


def _make_stock_contract(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> Stock:
    """Create a Stock contract with correct exchange/currency."""
    contract = Stock(symbol, exchange, currency)
    if primary_exchange:
        contract.primaryExchange = primary_exchange
    return contract


# ── Price data ──────────────────────────────────────────────
def get_stock_price(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
) -> Optional[float]:
    """Get the last price for a stock using historical data (more reliable than streaming)."""
    if _is_symbol_blocked(symbol):
        log.debug("price_symbol_skipped_blocked", symbol=symbol)
        return None
    _ck = (symbol, exchange, currency)
    _hit = _price_cache.get(_ck)
    if _hit and (datetime.now() - _hit[1]).total_seconds() < _PRICE_CACHE_TTL_SEC:
        return _hit[0]
    _t0 = datetime.now()
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = _make_stock_contract(symbol, exchange, currency)
            ib.qualifyContracts(contract)
            if exchange in _SMART_ROUTABLE_EXCHANGES:
                contract.exchange = "SMART"  # force SMART routing where supported

            # Try TRADES first, then MIDPOINT (needed for many European stocks)
            for what in ("TRADES", "MIDPOINT"):
                try:
                    bars = ib.reqHistoricalData(
                        contract,
                        endDateTime="",
                        durationStr="2 D",
                        barSizeSetting="1 day",
                        whatToShow=what,
                        useRTH=False,
                        formatDate=1,
                        # 8s was under the round-trip for delayed-frozen bars once IBKR starts
                        # pacing us, so ib_insync cancelled its own request (Error 162) before
                        # the data landed. Give a paced response room to arrive.
                        timeout=20,
                    )
                    if bars:
                        _record_symbol_success(symbol)
                        _farm_note_success(symbol)
                        _px = float(bars[-1].close)
                        _price_cache[_ck] = (_px, datetime.now())
                        try:
                            from src.scheduler.jobs import record_price_success
                            record_price_success()
                        except Exception:
                            pass
                        return _px
                except Exception as e:
                    log.debug("price_request_failed", symbol=symbol, what=what, error=str(e) or repr(e))
                ib.sleep(0.5)  # brief pause before retry

        _elapsed = (datetime.now() - _t0).total_seconds()
        _farm_note_failure(symbol, _elapsed)
        # IBKR history gave nothing. On 11-12/11-13 that was a dead HMDS farm on the options
        # session and this login has no real-time US stock feed, so history was the ONLY price
        # path and the side went blind. FMP quote (same key as the daily closes) covers USD
        # names; the farm flag above still records the miss, so the chip stays honest.
        if currency == "USD":
            _fx = _get_stock_price_from_fmp(symbol)
            if _fx:
                _record_symbol_success(symbol)
                _price_cache[_ck] = (_fx, datetime.now())
                log.warning("price_from_fmp_fallback", symbol=symbol, price=_fx,
                            ibkr_secs=round(_elapsed, 1), farm_dead=history_farm_dead())
                return _fx
        log.warning("no_price_data", symbol=symbol, exchange=exchange)
        _record_symbol_failure(symbol)
        try:
            from src.scheduler.jobs import record_price_failure
            record_price_failure()
        except Exception:
            pass
        return None
    except Exception as e:
        log.warning("price_fetch_error", symbol=symbol, error=str(e))
        _record_symbol_failure(symbol)
        try:
            from src.scheduler.jobs import record_price_failure
            record_price_failure()
        except Exception:
            pass
        return None


def _get_stock_price_from_fmp(symbol: str) -> Optional[float]:
    """Last price of a US stock from FMP's quote endpoint (previousClose if the session
    has not printed yet). Options-side fallback only; runs outside the IB lock."""
    try:
        from src.portfolio.fmp import _get
        data = _get("quote", symbol)
        if not data:
            return None
        item = data[0] if isinstance(data, list) else data
        for key in ("price", "previousClose"):
            v = item.get(key)
            if v and float(v) > 0:
                return float(v)
    except Exception as e:
        log.warning("fmp_stock_price_error", symbol=symbol, error=str(e))
    return None


def _get_vix_from_fmp() -> Optional[float]:
    """Fallback: get VIX from FMP API."""
    try:
        import requests
        from src.portfolio.fmp import get_fmp_key
        api_key = get_fmp_key()
        if not api_key:
            return None
        url = f"https://financialmodelingprep.com/stable/quote?symbol=%5EVIX&apikey={api_key}"
        resp = requests.get(url, timeout=5)
        data = resp.json()
        if data and isinstance(data, list) and "price" in data[0]:
            vix = float(data[0]["price"])
            log.info("vix_fetched_fmp", vix=vix)
            return vix
    except Exception as e:
        log.warning("vix_fmp_error", error=str(e))
    return None


def get_52week_high(symbol: str, exchange: str = "SMART", currency: str = "USD") -> Optional[float]:
    """
    Get 52-week high price for a symbol using IBKR historical data.
    Requests 252 trading days of daily bars and returns the max high.
    """
    try:
        from ib_insync import Stock
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = Stock(symbol, exchange, currency)
            ib.qualifyContracts(contract)
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr="52 W",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
                timeout=10,
            )
            if not bars:
                log.warning("no_52week_bars", symbol=symbol)
                return None
            high = max(bar.high for bar in bars)
            log.info("52week_high_fetched", symbol=symbol, high=round(high, 2))
            return high
    except Exception as e:
        log.warning("52week_high_error", symbol=symbol, error=str(e))
        return None


# ── VIX cache + IBKR backoff ─────────────────────────────────
# get_vix() is called once per scan for the regime AND once per SYMBOL for the sizing factor
# (risk.py dynamic_margin_ceiling / notional cap). With no cache, a scan over 60 names made
# ~230 IBKR history requests for the same number; on 2026-10-08, with the HMDS farm broken,
# each burned its 8 s timeout before the FMP fallback — ~30 min of a 94-min scan spent on VIX
# alone. VIX moves slowly enough that one read per couple of minutes is plenty, and after an
# IBKR failure there is no point retrying the gateway on the very next symbol.
_VIX_CACHE_TTL_SEC = 120          # one value per scan, effectively
_VIX_IBKR_BACKOFF_SEC = 600       # after an IBKR miss, go straight to FMP for this long
_vix_cache: tuple[float, datetime] | None = None
_vix_ibkr_backoff_until: datetime | None = None


def _reset_vix_cache() -> None:
    """Tests only."""
    global _vix_cache, _vix_ibkr_backoff_until
    _vix_cache = None
    _vix_ibkr_backoff_until = None


def _get_vix_from_ibkr() -> Optional[float]:
    """One IBKR history request for VIX (2 daily bars). None on no data or error."""
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = Index("VIX", "CBOE", "USD")
            ib.qualifyContracts(contract)
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr="2 D",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=False,
                formatDate=1,
                timeout=8,
            )
            if bars:
                vix = float(bars[-1].close)
                log.info("vix_fetched", vix=vix)
                return vix
        log.warning("no_vix_data_ibkr_trying_fmp")
    except Exception as e:
        log.warning("vix_ibkr_error", error=str(e))
    return None


def get_vix(force_refresh: bool = False) -> Optional[float]:
    """Current VIX level. Cached for _VIX_CACHE_TTL_SEC; IBKR first unless a recent IBKR miss
    put it in backoff, then FMP. The source that answers is cached, so repeated per-symbol
    calls inside one scan cost nothing."""
    global _vix_cache, _vix_ibkr_backoff_until
    now = datetime.now()
    if not force_refresh and _vix_cache and (now - _vix_cache[1]).total_seconds() < _VIX_CACHE_TTL_SEC:
        return _vix_cache[0]

    vix = None
    if _vix_ibkr_backoff_until and now < _vix_ibkr_backoff_until:
        log.debug("vix_ibkr_in_backoff", until=_vix_ibkr_backoff_until.strftime("%H:%M:%S"))
    else:
        vix = _get_vix_from_ibkr()
        if vix is None:
            _vix_ibkr_backoff_until = now + timedelta(seconds=_VIX_IBKR_BACKOFF_SEC)
            log.warning("vix_ibkr_backoff_started", seconds=_VIX_IBKR_BACKOFF_SEC)
        else:
            _vix_ibkr_backoff_until = None

    if vix is None:
        vix = _get_vix_from_fmp()

    if vix is not None:
        _vix_cache = (vix, now)
    return vix


# ── Option chains ───────────────────────────────────────────
def get_option_chains(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
) -> list[OptionChain]:
    """Get available option chains for a symbol on any exchange."""
    ib = get_ib()
    # Always qualify the stock contract via SMART routing
    contract = _make_stock_contract(symbol, "SMART", currency)
    ib.qualifyContracts(contract)
    chains = ib.reqSecDefOptParams(contract.symbol, "", contract.secType, contract.conId)
    log.info("option_chains_raw", symbol=symbol, exchange=exchange,
             count=len(chains),
             exchanges=[c.exchange for c in chains] if chains else [])
    return chains


class _MergedChain:
    """Duck-type stand-in for ib_insync's OptionChain holding the UNION of every chain
    IBKR returned for one exchange. Exposes the same four attributes the callers use."""
    __slots__ = ("exchange", "expirations", "strikes", "tradingClass")

    def __init__(self, exchange, expirations, strikes, tradingClass):
        self.exchange = exchange
        self.expirations = expirations
        self.strikes = strikes
        self.tradingClass = tradingClass


def _find_best_option_exchange(chains: list[OptionChain], preferred: str = "SMART",
                               symbol: str | None = None):
    """Merge ALL chains for the preferred exchange into one view.

    reqSecDefOptParams returns ONE entry per (exchange, tradingClass, multiplier), so a
    single exchange appears MANY times: the standard class carries the monthly expiries
    while the weekly/short-dated classes carry the near-dated ones. The old code returned
    the FIRST match, which made expiry availability a lottery on IBKR's non-deterministic
    ordering — one scan saw the weeklies, the next saw monthlies only. That silently
    starved the 0-3 DTE put window (no_expiries_in_range -> no_put_contracts -> 0
    candidates) even though the identical config had produced suggestions hours earlier.

    Union the expirations/strikes so the whole ladder is always visible. Widening is safe:
    the callers qualify every contract and drop anything with conId <= 0, so an
    (expiry, strike) pair that doesn't exist is simply filtered out.
    """
    if not chains:
        return None
    matching = [c for c in chains if c.exchange == preferred] or [chains[0]]
    exch = matching[0].exchange

    # tradingClass is only stamped onto contracts for NON-SMART venues (to disambiguate
    # e.g. EUREX NESE vs NESN). Merging across different classes there could mint an
    # invalid contract, so off-SMART we merge only the chosen class. On SMART the field
    # is never used by the callers, so everything merges.
    if exch != "SMART":
        tc = None
        if symbol:
            tc = next((c.tradingClass for c in matching if c.tradingClass == symbol), None)
        tc = tc or matching[0].tradingClass
        matching = [c for c in matching if c.tradingClass == tc]
    else:
        tc = matching[0].tradingClass

    expirations: set[str] = set()
    strikes: set[float] = set()
    for c in matching:
        expirations.update(c.expirations or ())
        strikes.update(c.strikes or ())
    if not expirations or not strikes:
        return None

    log.info("option_chain_merged", symbol=symbol, exchange=exch, chains_merged=len(matching),
             expiries=len(expirations), strikes=len(strikes),
             nearest=sorted(expirations)[:3])
    return _MergedChain(exch, expirations, strikes, tc)


def get_put_contracts(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    max_dte: int = 2,
    min_dte: int = 0,
) -> list[Option]:
    """
    Find put option contracts within the DTE range.
    Uses the stock's exchange/currency for contract creation.
    """
    ib = get_ib()
    chains = get_option_chains(symbol, exchange, currency)

    if not chains:
        log.info("no_option_chains", symbol=symbol, exchange=exchange)
        return []

    chain = _find_best_option_exchange(chains, preferred="SMART" if exchange == "SMART" else exchange,
                                       symbol=symbol)
    if chain is None:
        log.info("no_matching_option_exchange", symbol=symbol, preferred=exchange,
                 available=[c.exchange for c in chains])
        return []

    today = datetime.now().date()
    target_expiries = []
    for exp_str in sorted(chain.expirations):
        exp_date = datetime.strptime(exp_str, "%Y%m%d").date()
        dte = (exp_date - today).days
        if min_dte <= dte <= max_dte:
            target_expiries.append(exp_str)

    if not target_expiries:
        log.info("no_expiries_in_range", symbol=symbol, dte_range=(min_dte, max_dte),
                 available=[s for s in sorted(chain.expirations)[:5]])
        return []

    price = get_stock_price(symbol, "SMART", currency)
    if not price:
        return []

    # OTM puts = strikes below current price, within reasonable range
    opt_exchange = chain.exchange
    contracts = []
    
    log.info("option_chain_data", symbol=symbol, exchange=opt_exchange,
             expirations=len(target_expiries), strikes=len(chain.strikes),
             price=round(price, 2), expiry_list=target_expiries[:5])
    
    for exp in target_expiries:
        for strike in chain.strikes:
            if strike < price and strike > price * 0.85:
                opt = Option(symbol, exp, strike, "P", opt_exchange, currency=currency)
                # Set tradingClass for non-SMART exchanges to resolve ambiguity
                # (e.g. EUREX has NESE vs NESN classes for the same underlying)
                if opt_exchange != "SMART":
                    opt.tradingClass = chain.tradingClass
                contracts.append(opt)

    if not contracts:
        return []

    # Serialize through get_ib_lock() like every other fetcher here — this drives the
    # shared event loop (run_until_complete) and ran UNLOCKED on every put/CC scan,
    # racing concurrent scans ("This event loop is already running").
    with get_ib_lock():
        qualified = ib.qualifyContracts(*contracts)
    return [c for c in qualified if c.conId > 0]


def get_option_greeks(contracts: list[Option]) -> dict:
    """
    Fetch market data including greeks for a list of option contracts.
    Returns {conId: ticker} dict.
    """
    # Serialize all IB calls through get_ib_lock() like every other fetcher here.
    # Unlocked, this raced the shared event loop against concurrent reqMktData and
    # produced empty tickers ("no live ask").
    with get_ib_lock():
        _ensure_market_data_type()
        ib = get_ib()
        tickers = {}
        for contract in contracts:
            ticker = ib.reqMktData(contract, "100", False, False)
            tickers[contract.conId] = ticker

        ib.sleep(3)

        for contract in contracts:
            ib.cancelMktData(contract)

        return tickers


def _call_strike_bounds(price: float, min_strike: Optional[float]) -> tuple[float, float]:
    """Strike window (lower, upper) for covered-call candidates.

    The 15%-above-spot cap bounds the normal CC band, but when the caller pins an
    explicit floor ABOVE that cap (rescue/token/below-breakeven on a deep-underwater
    lot: min_strike ≈ breakeven or basis×0.90, spot 20-50% below), cap∩floor was the
    EMPTY SET — the screen returned zero contracts before ever seeing a bid, so a
    >15%-underwater lot could never be covered by ANY branch (found 2026-07-30 via
    son's tree). Extend the ceiling to a 10% band above the requested floor;
    everything else (delta band, fee floor, live-bid check) still gates what actually
    gets written."""
    lower = min_strike if min_strike else price
    upper = price * 1.15
    if min_strike and min_strike >= upper:
        upper = min_strike * 1.10
    return lower, upper


def get_call_contracts(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    min_dte: int = 5,
    max_dte: int = 14,
    min_strike: Optional[float] = None,
) -> list[Option]:
    """
    Find call option contracts for covered call writing.
    If min_strike is set, only returns strikes above it (cost basis).
    """
    ib = get_ib()
    chains = get_option_chains(symbol, exchange, currency)

    if not chains:
        return []

    chain = _find_best_option_exchange(chains, preferred="SMART" if exchange == "SMART" else exchange,
                                       symbol=symbol)
    if chain is None:
        return []

    today = datetime.now().date()
    target_expiries = []
    for exp_str in sorted(chain.expirations):
        exp_date = datetime.strptime(exp_str, "%Y%m%d").date()
        dte = (exp_date - today).days
        if min_dte <= dte <= max_dte:
            target_expiries.append(exp_str)

    if not target_expiries:
        return []

    price = get_stock_price(symbol, "SMART", currency)
    if not price:
        return []

    lower_bound, upper_bound = _call_strike_bounds(price, min_strike)
    opt_exchange = chain.exchange
    contracts = []
    for exp in target_expiries:
        for strike in chain.strikes:
            if strike > lower_bound and strike < upper_bound:
                opt = Option(symbol, exp, strike, "C", opt_exchange, currency=currency)
                if opt_exchange != "SMART":
                    opt.tradingClass = chain.tradingClass
                contracts.append(opt)

    if not contracts:
        return []

    # Serialize through get_ib_lock() like every other fetcher here — this drives the
    # shared event loop (run_until_complete) and ran UNLOCKED on every put/CC scan,
    # racing concurrent scans ("This event loop is already running").
    with get_ib_lock():
        qualified = ib.qualifyContracts(*contracts)
    return [c for c in qualified if c.conId > 0]


# ── SPY Moving Average Gate ────────────────────────────────
def get_spy_moving_averages(
    fast_period: int = 10,
    slow_period: int = 20,
    trend_period: int = 50,
    long_trend_period: int = 200,
) -> Optional[dict]:
    """
    Fetch SPY daily bars and compute simple moving averages.
    Returns dict with fast_ma, slow_ma, ma50 (trend filter), ma200 (long-trend),
    spy_price, is_bullish (fast>slow), ma50 + ma200 (may be None if insufficient
    history), distance_below_ma50 and distance_below_ma200 (positive = below).
    Returns None if data fully unavailable.
    """
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = Stock("SPY", "SMART", "USD")
            ib.qualifyContracts(contract)

            # Need enough bars for the longest MA (MA200 by default)
            longest = max(slow_period, trend_period, long_trend_period)
            duration = f"{longest + 5} D"
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr=duration,
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=False,
                formatDate=1,
                timeout=15,  # hard timeout in seconds (longer for 50D)
            )

            if not bars or len(bars) < slow_period:
                log.warning("insufficient_spy_bars", count=len(bars) if bars else 0, need=slow_period)
                return None

            closes = [bar.close for bar in bars]
            _last_bar_date = getattr(bars[-1], "date", None)

        # Rain 2026-12-04: the stop's bear flag must use the last COMPLETED close, not today's live bar.
        try:
            from src.strategy.wheel_rules import completed_closes, distance_below_ma
            import pytz as _pytz
            from datetime import datetime as _dt
            _now_et = _dt.now(_pytz.timezone("US/Eastern"))
            _done = completed_closes(closes, _last_bar_date, _now_et.date(), _now_et.time())
            distance_below_ma200_close = distance_below_ma(_done, long_trend_period)
        except Exception as _e:
            log.warning("spy_ma200_prev_close_error", error=str(_e))
            distance_below_ma200_close = None

        fast_ma = sum(closes[-fast_period:]) / fast_period
        slow_ma = sum(closes[-slow_period:]) / slow_period
        spy_price = closes[-1]
        is_bullish = fast_ma > slow_ma

        # MA50 if we have enough bars
        if len(closes) >= trend_period:
            ma50 = sum(closes[-trend_period:]) / trend_period
            distance_below_ma50 = (ma50 - spy_price) / ma50  # + when below, - when above
        else:
            ma50 = None
            distance_below_ma50 = None
            log.warning("insufficient_bars_for_ma50", have=len(closes), need=trend_period)

        # MA200 (long-trend / bear-market gate)
        if len(closes) >= long_trend_period:
            ma200 = sum(closes[-long_trend_period:]) / long_trend_period
            distance_below_ma200 = (ma200 - spy_price) / ma200
        else:
            ma200 = None
            distance_below_ma200 = None
            log.warning("insufficient_bars_for_ma200", have=len(closes), need=long_trend_period)

        log.info(
            "spy_ma_calculated",
            spy_price=round(spy_price, 2),
            fast_ma=round(fast_ma, 2),
            slow_ma=round(slow_ma, 2),
            ma50=round(ma50, 2) if ma50 is not None else None,
            ma200=round(ma200, 2) if ma200 is not None else None,
            distance_below_ma50=round(distance_below_ma50, 4) if distance_below_ma50 is not None else None,
            distance_below_ma200=round(distance_below_ma200, 4) if distance_below_ma200 is not None else None,
            distance_below_ma200_close=round(distance_below_ma200_close, 4) if distance_below_ma200_close is not None else None,
            trend="bullish" if is_bullish else "bearish",
        )

        return {
            "fast_ma": round(fast_ma, 2),
            "slow_ma": round(slow_ma, 2),
            "ma50": round(ma50, 2) if ma50 is not None else None,
            "ma200": round(ma200, 2) if ma200 is not None else None,
            "distance_below_ma50": round(distance_below_ma50, 4) if distance_below_ma50 is not None else None,
            "distance_below_ma200": round(distance_below_ma200, 4) if distance_below_ma200 is not None else None,
            "distance_below_ma200_close": round(distance_below_ma200_close, 4) if distance_below_ma200_close is not None else None,
            "spy_price": round(spy_price, 2),
            "is_bullish": is_bullish,
        }

    except Exception as e:
        log.warning("spy_ma_fetch_error", error=str(e))
        return None


def compute_grind_signals(
    symbols: list[str],
    rv_window_days: int = 60,
    trend_window_days: int = 180,
) -> Optional[dict]:
    """Compute the two signals the cash-and-carry grind detector needs:

    1. Universe-median trailing N-day realized vol (annualized, decimal).
    2. SPY trailing M-day price return (percent).

    Fetches daily bars from IBKR for SPY + each symbol. Should be called once
    per business day (cache the result in SystemState; downstream scans read
    cached value). All fetches use the existing ib_lock + market_data_type
    plumbing so we don't conflict with other IBKR calls.

    Returns dict with keys: realized_vol_median (float | None), n_symbols_used
    (int), spy_trend_return_pct (float | None), n_spy_bars (int). Returns
    None only on catastrophic failure (no IBKR connection at all). Individual
    symbol failures degrade gracefully — the median is taken over whatever
    symbols return data.
    """
    import math as _math
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()

            # SPY: fetch trend_window_days + 5 bars for the rolling return.
            spy_contract = Stock("SPY", "SMART", "USD")
            ib.qualifyContracts(spy_contract)
            spy_bars = ib.reqHistoricalData(
                spy_contract,
                endDateTime="",
                durationStr=f"{trend_window_days + 5} D",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=False,
                formatDate=1,
                timeout=15,
            )
            spy_closes = [b.close for b in (spy_bars or [])]
            spy_trend_return_pct: Optional[float] = None
            if len(spy_closes) > trend_window_days:
                back = spy_closes[-trend_window_days - 1]
                cur = spy_closes[-1]
                if back > 0:
                    spy_trend_return_pct = (cur / back - 1.0) * 100.0
            n_spy_bars = len(spy_closes)

            # Per-symbol: fetch rv_window_days + 5 daily bars; compute realized
            # vol (std of log-returns × √252). Sequential — IBKR rate-limits
            # parallel reqHistoricalData. ~47 symbols × ~200ms = ~10s.
            rvs: list[float] = []
            for sym in symbols:
                try:
                    contract = Stock(sym, "SMART", "USD")
                    ib.qualifyContracts(contract)
                    bars = ib.reqHistoricalData(
                        contract,
                        endDateTime="",
                        durationStr=f"{rv_window_days + 5} D",
                        barSizeSetting="1 day",
                        whatToShow="TRADES",
                        useRTH=False,
                        formatDate=1,
                        timeout=10,
                    )
                    closes = [b.close for b in (bars or []) if b.close and b.close > 0]
                    if len(closes) < rv_window_days:
                        continue
                    window = closes[-rv_window_days:]
                    rets = [
                        _math.log(window[i] / window[i - 1])
                        for i in range(1, len(window))
                        if window[i - 1] > 0
                    ]
                    if len(rets) < 5:
                        continue
                    mu = sum(rets) / len(rets)
                    var = sum((r - mu) ** 2 for r in rets) / max(len(rets) - 1, 1)
                    rvs.append(_math.sqrt(var) * _math.sqrt(252))
                except Exception as e:
                    log.debug("grind_symbol_fetch_failed", symbol=sym, error=str(e))
                    continue

        rv_median: Optional[float] = None
        if rvs:
            rvs.sort()
            mid = len(rvs) // 2
            rv_median = (
                rvs[mid] if len(rvs) % 2 == 1
                else (rvs[mid - 1] + rvs[mid]) / 2.0
            )

        log.info(
            "grind_signals_computed",
            rv_median=round(rv_median, 4) if rv_median is not None else None,
            n_symbols_used=len(rvs),
            spy_trend_pct=round(spy_trend_return_pct, 2) if spy_trend_return_pct is not None else None,
            n_spy_bars=n_spy_bars,
        )
        return {
            "realized_vol_median": rv_median,
            "n_symbols_used": len(rvs),
            "spy_trend_return_pct": spy_trend_return_pct,
            "n_spy_bars": n_spy_bars,
        }
    except Exception as e:
        log.warning("grind_signals_fetch_failed", error=str(e))
        return None


def get_stock_ma200(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    period: int = 200,
) -> Optional[dict]:
    """
    Fetch a single stock's daily bars and compute its trailing 200d SMA.
    Returns {"price": last_close, "ma200": float, "distance_below_ma200": float,
    "is_below": bool} or None if data unavailable / too short.

    Used by the per-name MA200 gate (risk.is_below_ma200) — skip writing puts
    on names trading in their own bear trend even when SPY is fine. Backtests
    (MarsWalk, all 11 regimes) show this beats SPY-MA200 by 2.7pp avg return
    AND -18pp on bear_2022.
    """
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = Stock(symbol, exchange, currency)
            ib.qualifyContracts(contract)

            duration = f"{period + 10} D"
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr=duration,
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=False,
                formatDate=1,
                timeout=15,
            )
            if not bars or len(bars) < period:
                log.warning("insufficient_stock_bars", symbol=symbol,
                            count=len(bars) if bars else 0, need=period)
                return None

            closes = [b.close for b in bars]

        ma200 = sum(closes[-period:]) / period
        price = closes[-1]
        dist = (ma200 - price) / ma200 if ma200 else 0.0
        return {
            "price": round(price, 2),
            "ma200": round(ma200, 2),
            "distance_below_ma200": round(dist, 4),
            "is_below": price < ma200,
        }
    except Exception as e:
        log.warning("stock_ma200_fetch_error", symbol=symbol, error=str(e))
        return None


def get_regional_moving_averages(
    ticker: str,
    exchange: str = "SMART",
    currency: str = "USD",
    fast_period: int = 10,
    slow_period: int = 20,
) -> Optional[dict]:
    """
    Fetch daily bars for a regional ETF and compute simple moving averages.
    Used for EU (FEZ) and Asia (EWJ) regime detection.
    Returns {"fast_ma": float, "slow_ma": float, "price": float, "is_bullish": bool}
    or None if data unavailable.
    """
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = Stock(ticker, exchange, currency)
            ib.qualifyContracts(contract)

            duration = f"{slow_period + 5} D"
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr=duration,
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=False,
                formatDate=1,
                timeout=10,
            )

            if not bars or len(bars) < slow_period:
                log.warning("insufficient_regional_bars", ticker=ticker, count=len(bars) if bars else 0, need=slow_period)
                return None

            closes = [bar.close for bar in bars]

        fast_ma = sum(closes[-fast_period:]) / fast_period
        slow_ma = sum(closes[-slow_period:]) / slow_period
        price = closes[-1]
        is_bullish = fast_ma > slow_ma

        log.info(
            "regional_ma_calculated",
            ticker=ticker,
            price=round(price, 2),
            fast_ma=round(fast_ma, 2),
            slow_ma=round(slow_ma, 2),
            trend="bullish" if is_bullish else "bearish",
        )

        return {
            "fast_ma": round(fast_ma, 2),
            "slow_ma": round(slow_ma, 2),
            "price": round(price, 2),
            "is_bullish": is_bullish,
        }

    except Exception as e:
        log.warning("regional_ma_fetch_error", ticker=ticker, error=str(e))
        return None


# ── IV Rank ─────────────────────────────────────────────────
def get_iv_rank(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    lookback_days: int = 252,
) -> Optional[float]:
    """
    Calculate IV rank (percentile) for a stock.
    Compares current IV to its range over the lookback period.
    Returns 0-100 (percentile) or None if unavailable.
    """
    if _is_symbol_blocked(symbol):
        log.debug("iv_rank_symbol_skipped_blocked", symbol=symbol)
        return None
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = _make_stock_contract(symbol, exchange, currency)
            ib.qualifyContracts(contract)
            if exchange in _SMART_ROUTABLE_EXCHANGES:
                contract.exchange = "SMART"  # force SMART routing for data where supported

            # Get historical volatility data via option implied volatility
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr=f"{lookback_days} D",
                barSizeSetting="1 day",
                whatToShow="OPTION_IMPLIED_VOLATILITY",
                useRTH=False,
                formatDate=1,
                timeout=10,
            )

            if not bars or len(bars) < 30:
                log.debug("insufficient_iv_data", symbol=symbol, bars=len(bars) if bars else 0)
                return None

            iv_values = [b.close for b in bars if b.close and b.close > 0]
            if len(iv_values) < 30:
                return None

        current_iv = iv_values[-1]
        min_iv = min(iv_values)
        max_iv = max(iv_values)

        if max_iv == min_iv:
            return 50.0  # flat IV, neutral rank

        iv_rank = ((current_iv - min_iv) / (max_iv - min_iv)) * 100

        log.debug(
            "iv_rank_calculated",
            symbol=symbol,
            current_iv=round(current_iv, 4),
            iv_rank=round(iv_rank, 1),
            min_iv=round(min_iv, 4),
            max_iv=round(max_iv, 4),
        )

        _record_symbol_success(symbol)
        return round(iv_rank, 1)

    except Exception as e:
        log.warning("iv_rank_fetch_error", symbol=symbol, error=str(e))
        _record_symbol_failure(symbol)
        return None


# ── Earnings Check ──────────────────────────────────────────
def has_upcoming_earnings(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    within_days: int = 3,
) -> bool:
    """
    Block puts on stocks with imminent earnings.

    FAIL-CLOSED: if we cannot determine the next earnings date (FMP refresh
    stale or failed, DB error), return True (block the trade). Earnings is
    the most predictable cause of overnight gap risk on a CSP — better to
    skip a trade than mis-trade through earnings.

    Data source: FMP /stable/earnings-calendar via
    src.portfolio.fmp.get_next_earnings_date(), which bulk-fetches the next
    7 days once per 24h and caches per-symbol in the `earnings_cache` table.

    Previously backed by IBKR CalendarReport via ibkr_fundamentals; that
    path is dead on these gateways (Error 10276 'News feed is not allowed'
    — verified 2026-05-19 with AAPL/MSFT/NVDA/GOOGL/META, all returned
    empty XML). Swap to FMP keeps the father's fail-CLOSED shell and the
    EarningsCache(status) schema; the bulk-refresh writes status='found'
    rows for symbols inside the 7d window and the absence of a row (when
    refresh is fresh) is positive evidence of 'no earnings in window'.

    `exchange`/`currency` kept for caller-signature compatibility with
    risk.check_earnings() and portfolio/buyer.py.
    """
    from datetime import date as _date
    try:
        from src.portfolio.fmp import get_next_earnings_date
        next_date, refresh_ok = get_next_earnings_date(symbol)
    except Exception as e:
        log.warning("earnings_check_failed", symbol=symbol, error=str(e))
        return True  # FAIL-CLOSED

    if not refresh_ok:
        log.info("earnings_check_unknown_blocked", symbol=symbol,
                  reason="fmp_refresh_stale_or_failed")
        return True  # FAIL-CLOSED

    if next_date is None:
        log.debug("earnings_check_no_upcoming", symbol=symbol)
        return False  # FMP refresh fresh + no row → no earnings in window

    days_until = (next_date - _date.today()).days
    blocked = 0 <= days_until <= within_days
    if blocked:
        log.info("earnings_check_blocked", symbol=symbol,
                  next_date=next_date.isoformat(), days_until=days_until,
                  within_days=within_days)
    else:
        log.debug("earnings_check_allowed", symbol=symbol,
                   next_date=next_date.isoformat(), days_until=days_until)
    return blocked



def get_stock_live_price(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
) -> Optional[float]:
    """
    Fetch live last/bid/ask for a stock from IBKR using reqMktData.
    Returns last traded price, or None if unavailable.
    Used by CC profit checker for intraday price — get_stock_price returns yesterday close.
    """
    try:
        from src.broker.connection import get_ib_lock
        _ensure_market_data_type()
        with get_ib_lock():
            ib = get_ib()
            contract = Stock(symbol, exchange, currency)
            ib.qualifyContracts(contract)
            ticker = ib.reqMktData(contract, "", False, False)
            ib.sleep(3)
            ib.cancelMktData(contract)
            price = None
            if ticker.last and ticker.last > 0:
                price = ticker.last
            elif ticker.bid and ticker.ask and ticker.bid > 0 and ticker.ask > 0:
                price = (ticker.bid + ticker.ask) / 2
            elif ticker.close and ticker.close > 0:
                price = ticker.close
            log.debug("stock_live_price_fetched", symbol=symbol, price=price)
            return price
    except Exception as e:
        log.debug("stock_live_price_error", symbol=symbol, error=str(e))
        return None


def _in_us_rth(now=None) -> bool:
    import pytz
    from datetime import datetime as _dt, time as _time
    et = (now or _dt.now(pytz.utc)).astimezone(pytz.timezone("America/New_York"))
    return et.weekday() < 5 and _time(9, 30) <= et.time() < _time(16, 0)


def _fmp_stock_quote(symbol: str, *, max_spread_pct: float = 0.02, max_dev_pct: float = 0.015
                     ) -> Optional[tuple[float, float, Optional[float]]]:
    """Real-time US stock bid/ask from FMP's aftermarket-quote (the live book, despite the name),
    last from /quote. Fails CLOSED (None) on a missing side, a crossed or ≥ max_spread_pct book,
    or — in regular hours — a mid more than max_dev_pct away from the last print (stale book).
    Runs outside the IB lock. 2026-12-15 (Rain): the wheel's lot-sale decisions (unwind, stop, exit,
    re-pricing) were judged on IBKR's 15-minute DELAYED stock quote because the API login has no
    NYSE/NASDAQ stock subscription (Error 10091) — THC's unwind sat on a stale bid."""
    try:
        from src.portfolio.fmp import _get
        a = _get("aftermarket-quote", symbol)
        a = a[0] if isinstance(a, list) and a else (a if isinstance(a, dict) else None)
        if not a:
            return None
        bid, ask = float(a.get("bidPrice") or 0), float(a.get("askPrice") or 0)
        if bid <= 0 or ask <= 0 or ask < bid:
            return None
        mid = (bid + ask) / 2.0
        if (ask - bid) / mid >= max_spread_pct:
            return None
        last = None
        q = _get("quote", symbol)
        q = q[0] if isinstance(q, list) and q else (q if isinstance(q, dict) else None)
        if q and q.get("price"):
            last = float(q["price"])
            if _in_us_rth() and abs(mid - last) / last > max_dev_pct:
                log.info("fmp_stock_quote_stale", symbol=symbol, bid=bid, ask=ask, last=last)
                return None
        return (bid, ask, last)
    except Exception as e:
        log.debug("fmp_stock_quote_error", symbol=symbol, error=str(e))
        return None


def get_stock_live_quote(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
) -> Optional[tuple[float, float, Optional[float]]]:
    """
    Two-sided stock quote (bid, ask, last) for the wheel's lot-sale decisions, or None.

    Order of preference (2026-12-15, Rain): a US/SMART name is quoted from FMP in real time first;
    IBKR is the fallback — and on this login IBKR's stock quote is the 15-minute DELAYED feed
    (delayed-frozen market data type; Error 10091 on every NYSE/NASDAQ request), so a decision
    taken on it is a decision taken on a quarter-hour-old bid. Foreign names go to IBKR only.

    Requires both bid > 0 AND ask > 0 to return a result. Single-sided quotes return None.
    """
    if (currency or "USD") == "USD" and (exchange or "SMART") == "SMART":
        q = _fmp_stock_quote(symbol)
        if q is not None:
            log.debug("stock_live_quote_fetched", symbol=symbol, source="fmp", bid=q[0], ask=q[1], last=q[2])
            return q
    return _ibkr_stock_quote(symbol, exchange, currency)


def _ibkr_stock_quote(symbol: str, exchange: str = "SMART", currency: str = "USD",
                      ) -> Optional[tuple[float, float, Optional[float]]]:
    """IBKR reqMktData bid/ask/last (delayed-frozen type where no live subscription exists)."""
    try:
        from src.broker.connection import get_ib_lock
        _ensure_market_data_type()
        with get_ib_lock():
            ib = get_ib()
            contract = Stock(symbol, exchange, currency)
            ib.qualifyContracts(contract)
            ticker = ib.reqMktData(contract, "", False, False)
            ib.sleep(3)
            ib.cancelMktData(contract)

            bid = ticker.bid if ticker.bid and ticker.bid > 0 else None
            ask = ticker.ask if ticker.ask and ticker.ask > 0 else None
            last = ticker.last if ticker.last and ticker.last > 0 else None

            if bid is None or ask is None:
                log.debug("stock_live_quote_no_two_sided", symbol=symbol,
                          bid=bid, ask=ask, last=last)
                return None

            log.debug("stock_live_quote_fetched", symbol=symbol, source="ibkr",
                      market_data_type=getattr(ticker, "marketDataType", None),
                      bid=bid, ask=ask, last=last)
            return (bid, ask, last)
    except Exception as e:
        log.debug("stock_live_quote_error", symbol=symbol, error=str(e))
        return None


def get_option_live_price(
    symbol: str,
    expiry: str,
    strike: float,
    right: str = "P",
    exchange: str = "SMART",
    currency: str = "USD",
) -> tuple[Optional[float], Optional[float]]:
    """
    Fetch live bid/ask for a single option contract from IBKR.
    Returns (bid, ask) tuple, or (None, None) if unavailable.
    """
    try:
        # Serialize all IB calls through get_ib_lock() like every other fetcher here.
        # Unlocked, this raced the shared event loop against concurrent reqMktData and
        # returned an empty ask, which the CC profit-take check logged as
        # "cc_check_no_live_price" (7/cycle) and skipped.
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            contract = Option(symbol, expiry, strike, right, exchange, currency=currency)
            qualified = ib.qualifyContracts(contract)
            if not qualified:
                log.debug("option_live_price_qualify_failed", symbol=symbol, strike=strike)
                return None, None

            ticker = ib.reqMktData(contract, "", False, False)
            ib.sleep(3)
            ib.cancelMktData(contract)

            bid = ticker.bid if ticker.bid and ticker.bid > 0 else None
            ask = ticker.ask if ticker.ask and ticker.ask > 0 else None

            log.debug("option_live_price_fetched", symbol=symbol, strike=strike,
                      expiry=expiry, bid=bid, ask=ask)
            return bid, ask

    except Exception as e:
        log.debug("option_live_price_error", symbol=symbol, strike=strike, error=str(e))
        return None, None


# ── Phase 2 (2026-11-04): index-option helpers for the XSP sleeve ────────────────────────
_INDEX_SPOT_WAITS = (3.0, 5.0, 8.0)


def _index_spot_once(sym: str, exchange: str, wait: float) -> Optional[float]:
    """One market-data request for a CBOE index; None when nothing usable arrives in `wait` s."""
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            c = Index(sym, exchange, "USD")
            if not ib.qualifyContracts(c):
                return None
            t = ib.reqMktData(c, "", False, False)
            ib.sleep(wait)
            ib.cancelMktData(c)
            for v in (t.last, t.close, (t.bid + t.ask) / 2 if t.bid and t.ask else None):
                if v and v > 0:
                    return float(v)
    except Exception as e:
        log.debug("index_spot_error", symbol=sym, error=str(e))
    return None


_FMP_INDEX_MAX_AGE_SECS = 120.0
_FMP_INDEX_SYMBOLS = {            # FMP ticker, scale → level of the CBOE index asked for
    "XSP": (("^XSP", 1.0), ("^SPX", 0.1), ("^GSPC", 0.1)),
    "SPX": (("^SPX", 1.0), ("^GSPC", 1.0)),
}


def _fmp_index_quote(symbol: str, max_age_secs: float = _FMP_INDEX_MAX_AGE_SECS
                     ) -> Optional[tuple[float, datetime]]:
    """Real-time level of a CBOE index from FMP's /quote (^XSP itself; ^SPX/10 stands in when the
    mini index is missing) as (level, quote_time UTC). None when FMP has nothing or the print is
    older than max_age_secs — outside the index's hours the last print is stale by design, so the
    caller falls back to IBKR's frozen value. Runs outside the IB lock.
    2026-12-17 (Rain): the API login has no CBOE index subscription, so the IBKR path below is the
    15-minute DELAYED tick (Error 10167) and the trader's connection stopped receiving it for whole
    mornings (10:10 ET scan sold nothing on 12-15 and 12-17) while a fresh client got it at once."""
    try:
        from src.portfolio.fmp import _get
    except Exception:
        return None
    now = datetime.now(timezone.utc)
    for fsym, scale in _FMP_INDEX_SYMBOLS.get(symbol, (("^" + symbol, 1.0),)):
        try:
            q = _get("quote", fsym)
            q = q[0] if isinstance(q, list) and q else (q if isinstance(q, dict) else None)
            if not q or not q.get("price") or not q.get("timestamp"):
                continue
            level = float(q["price"]) * scale
            qt = datetime.fromtimestamp(int(q["timestamp"]), tz=timezone.utc)
            age = (now - qt).total_seconds()
            if level <= 0:
                continue
            if age > max_age_secs:
                log.info("index_spot_fmp_stale", symbol=symbol, fmp_symbol=fsym, age_secs=round(age), level=level)
                continue
            return (level, qt)
        except Exception as e:
            log.debug("index_spot_fmp_error", symbol=symbol, fmp_symbol=fsym, error=str(e))
    return None


def get_index_spot_quote(symbol: str = "XSP", exchange: str = "CBOE", waits=_INDEX_SPOT_WAITS,
                         fmp: bool = True) -> Optional[tuple[float, datetime, str]]:
    """(level, quote_time UTC, source) of a CBOE index, or None. Source "fmp" = FMP real-time print
    no older than _FMP_INDEX_MAX_AGE_SECS; "ibkr_delayed" = IBKR's tick on this login (15 min
    delayed, no index subscription), tried only when FMP has nothing fresh or fmp=False.

    IBKR retries (2026-12-01): each attempt waits longer than the last (3, 5, 8 s) and tries the
    index then SPX/10 before the next one; ~30 s worst case."""
    if fmp:
        r = _fmp_index_quote(symbol)
        if r is not None:
            return (r[0], r[1], "fmp")
        log.warning("index_spot_fmp_unavailable", symbol=symbol)
    for i, wait in enumerate(waits):
        v = _index_spot_once(symbol, exchange, wait)
        if v is None and symbol == "XSP":
            spx = _index_spot_once("SPX", exchange, wait)
            v = spx / 10.0 if spx else None
        if v is not None:
            if i:
                log.info("index_spot_retry_ok", symbol=symbol, attempt=i + 1, spot=v)
            return (v, datetime.now(timezone.utc), "ibkr_delayed")
        log.warning("index_spot_retry", symbol=symbol, attempt=i + 1, attempts=len(waits), waited=wait)
    return None


def get_index_spot(symbol: str = "XSP", exchange: str = "CBOE", waits=_INDEX_SPOT_WAITS,
                   fmp: bool = True) -> Optional[float]:
    """Level of a CBOE index (XSP, SPX): FMP real-time first, IBKR delayed as backup — see
    get_index_spot_quote. None when neither has anything usable."""
    r = get_index_spot_quote(symbol, exchange, waits, fmp=fmp)
    return r[0] if r else None


def get_index_option_params(symbol: str = "XSP", exchange: str = "CBOE") -> tuple[list[str], list[float], Optional[int]]:
    """(expirations yyyymmdd sorted, strikes sorted, underlying conId) for a CBOE index's
    option chain via reqSecDefOptParams on the IND contract. ([], [], None) on failure."""
    try:
        with get_ib_lock():
            ib = get_ib()
            c = Index(symbol, exchange, "USD")
            if not ib.qualifyContracts(c):
                return [], [], None
            chains = ib.reqSecDefOptParams(c.symbol, "", c.secType, c.conId)
            exps, strikes = set(), set()
            for ch in chains or []:
                if ch.tradingClass and ch.tradingClass != symbol:
                    continue
                exps.update(ch.expirations or [])
                strikes.update(ch.strikes or [])
            return sorted(exps), sorted(strikes), c.conId
    except Exception as e:
        log.warning("index_option_params_error", symbol=symbol, error=str(e))
        return [], [], None


def get_index_option_chain_ticks(symbol: str, expiry: str, strikes: list[float], right: str = "P",
                                 exchange: str = "CBOE", trading_class: str | None = None,
                                 settle_secs: float = 4.0, batch: int = 0
                                 ) -> dict[float, tuple[Optional[float], Optional[float], Optional[datetime]]]:
    """{strike: (bid, ask, tick_time)} for many strikes of one expiry in market-data bursts
    (qualify, subscribe, wait once, cancel). `batch` > 0 splits the strikes into bursts of that many
    contracts (2026-12-17: the XSP feed quotes ~70 strikes per expiry; IBKR's default allotment is
    100 simultaneous lines) and releases the IB lock between bursts. Missing → (None, None, None)."""
    out: dict[float, tuple[Optional[float], Optional[float], Optional[datetime]]] = {
        float(k): (None, None, None) for k in strikes}
    if not strikes:
        return out
    chunks = [list(strikes)] if not batch or batch <= 0 else [
        list(strikes)[i:i + batch] for i in range(0, len(strikes), batch)]
    for chunk in chunks:
        try:
            with get_ib_lock():
                _ensure_market_data_type()
                ib = get_ib()
                contracts = []
                for k in chunk:
                    c = Option(symbol, expiry, k, right, exchange, currency="USD")
                    c.multiplier = "100"
                    if trading_class:
                        c.tradingClass = trading_class
                    contracts.append(c)
                ib.qualifyContracts(*contracts)
                live = [(c, ib.reqMktData(c, "", False, False)) for c in contracts if c.conId]
                ib.sleep(settle_secs)
                for c, t in live:
                    try:
                        ib.cancelMktData(c)
                    except Exception:
                        pass
                    bid = float(t.bid) if t.bid and t.bid > 0 else None
                    ask = float(t.ask) if t.ask and t.ask > 0 else None
                    out[float(c.strike)] = (bid, ask, getattr(t, "time", None) if (bid or ask) else None)
        except Exception as e:
            log.warning("index_option_chain_quotes_error", symbol=symbol, expiry=expiry, error=str(e))
    return out


def get_index_option_chain_quotes(symbol: str, expiry: str, strikes: list[float], right: str = "P",
                                  exchange: str = "CBOE", trading_class: str | None = None,
                                  settle_secs: float = 4.0) -> dict[float, tuple[Optional[float], Optional[float]]]:
    """{strike: (bid, ask)} for many strikes of one expiry in ONE market-data burst — ~5 s for 30
    strikes instead of 3 s each. Used by the XSP dry-run chain log (Rain 2026-11-10). Missing → (None, None)."""
    ticks = get_index_option_chain_ticks(symbol, expiry, strikes, right, exchange, trading_class, settle_secs)
    return {k: (b, a) for k, (b, a, _t) in ticks.items()}


def get_index_option_quote(symbol: str, expiry: str, strike: float, right: str = "P",
                           exchange: str = "CBOE", trading_class: str | None = None
                           ) -> tuple[Optional[float], Optional[float], Optional[int]]:
    """(bid, ask, conId) for one index option. (None, None, None) when unavailable."""
    try:
        with get_ib_lock():
            _ensure_market_data_type()
            ib = get_ib()
            c = Option(symbol, expiry, strike, right, exchange, currency="USD")
            c.multiplier = "100"
            if trading_class:
                c.tradingClass = trading_class
            if not ib.qualifyContracts(c):
                log.info("index_option_qualify_failed", symbol=symbol, expiry=expiry, strike=strike)
                return None, None, None
            t = ib.reqMktData(c, "", False, False)
            ib.sleep(3)
            ib.cancelMktData(c)
            bid = float(t.bid) if t.bid and t.bid > 0 else None
            ask = float(t.ask) if t.ask and t.ask > 0 else None
            return bid, ask, c.conId
    except Exception as e:
        log.debug("index_option_quote_error", symbol=symbol, strike=strike, error=str(e))
        return None, None, None
