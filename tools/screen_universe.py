"""
Watchlist Screener — Monthly Universe Refresh Tool

Screens global stocks across three tiers:
  - Breakthrough (25): Early-stage high-potential companies via AI scan
  - Growth (60): High revenue growth, strong fundamentals globally
  - Dividend (15): Best 10-year total return forecast (price + yield)

Outputs:
  - config/screened_universe.yaml  — full 100-stock portfolio watchlist
  - config/options_universe.yaml   — top 50 re-ranked with options liquidity
                                     (used by options trader, not portfolio)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests
import yaml

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from ib_insync import IB, Stock, Option

# The growth gate is the tier's membership rule, so unlike the logger below it has no degraded
# fallback: make the repo root importable even on a standalone run from another cwd.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from src.portfolio import growth_gate

# Structured logger for screener_reject events (lands in trader.log + console.log
# when run in-process). Degrades to a stdlib logger if src isn't importable
# (standalone run from an unusual cwd).
try:
    from src.core.logger import get_logger
    log = get_logger("screener")
except Exception:  # pragma: no cover
    import logging
    log = logging.getLogger("screener")

from src.portfolio.symbols import broker_stock, is_aliased
try:
    from src.portfolio.symbols import canonical_symbol, alias_expand
except Exception:  # pragma: no cover — standalone run from an unusual cwd
    def canonical_symbol(s):  # type: ignore
        return s

    def alias_expand(symbols):  # type: ignore
        return set(symbols)


def _reject_category(reason: str) -> str:
    """Map a free-form rejection reason to a stable category for the run summary."""
    r = (reason or "").lower()
    if "etf" in r:
        return "etf"
    if "size ceiling" in r:
        return "market_cap_ceiling"
    if "market_cap" in r or "market cap" in r:
        return "market_cap_floor"
    if "reverse split" in r:
        return "reverse_split"
    return "breakthrough_other"


# ── Dedicated dividend candidate pool ─────────────────────────────────────────
# These are screened in addition to regional pools.
# Focus: long dividend history, growing payouts, strong FCF, not value traps.
# Scored by _score_dividend_total_return() — best 15 selected for dividend tier.
def _load_discovered_pool() -> dict:
    """
    Load tools/discovered_pool.yaml — names added by augmentation pipeline.

    Returns dict with two keys:
      "growth": list of dicts (symbol, region, exchange, currency, added_at,
                last_made_top_60_at, source, notes)
      "dividend": list of dicts (same fields)

    Returns empty lists for both if file missing or malformed.
    Failures are non-fatal: screener falls back to CANDIDATE_POOLS only.
    """
    import os
    yaml_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "discovered_pool.yaml")
    if not os.path.exists(yaml_path):
        return {"growth": [], "dividend": []}
    try:
        with open(yaml_path) as f:
            data = yaml.safe_load(f) or {}
        return {
            "growth": list(data.get("growth") or []),
            "dividend": list(data.get("dividend") or []),
        }
    except Exception:
        # Fail-safe: return empty so screener continues working
        return {"growth": [], "dividend": []}


def _load_evicted_names() -> set:
    """
    Load tools/evicted_names.yaml — symbols removed from active universe.

    Returns a set of symbol strings (just the tickers, no per-entry metadata).
    Set form is convenient for fast membership testing during universe build.

    Returns empty set if file missing or malformed. Non-fatal failure mode —
    screener continues with no evictions applied.
    """
    import os
    yaml_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "evicted_names.yaml")
    if not os.path.exists(yaml_path):
        return set()
    try:
        with open(yaml_path) as f:
            data = yaml.safe_load(f) or {}
        entries = data.get("evicted") or []
        return {entry["symbol"] for entry in entries if "symbol" in entry}
    except Exception:
        return set()


def _get_growth_universe() -> dict:
    """The growth candidate universe, with one venue per ticker across growth AND dividend pools."""
    growth, dividend = _raw_growth_universe(), _raw_dividend_universe()
    return _one_venue_per_ticker(growth, _ticker_venue_winners(growth, dividend), "growth")


def _raw_growth_universe() -> dict:
    """
    Build the growth universe by merging CANDIDATE_POOLS with the
    discovered_pool["growth"] entries, then filtering out evicted symbols.

    Returns dict keyed by region. Each value: {"exchange", "currency", "symbols"}.

    Empty discovered_pool + empty evicted_names = identical to CANDIDATE_POOLS.
    """
    discovered = _load_discovered_pool()
    evicted = _load_evicted_names()

    # Start with a deep-ish copy of CANDIDATE_POOLS so we can mutate symbol lists
    merged = {}
    for region, pool in CANDIDATE_POOLS.items():
        merged[region] = {
            "exchange": pool["exchange"],
            "currency": pool["currency"],
            "symbols": [s for s in pool["symbols"] if s not in evicted],
        }
        # Preserve primary_exchange if present (used by some regions)
        if "primary_exchange" in pool:
            merged[region]["primary_exchange"] = pool["primary_exchange"]

    # Add discovered growth names. Each entry has region/exchange/currency.
    for entry in discovered.get("growth", []):
        sym = entry.get("symbol")
        region = entry.get("region")
        if not sym or not region or sym in evicted:
            continue
        if region not in merged:
            # Region from discovered_pool that's not in CANDIDATE_POOLS — create it
            merged[region] = {
                "exchange": entry.get("exchange", "SMART"),
                "currency": entry.get("currency", "USD"),
                "symbols": [],
            }
        if sym not in merged[region]["symbols"]:
            merged[region]["symbols"].append(sym)

    return _canonicalize_universe(merged)


# One ticker = one listing. The whole system — scores, watchlist rows, holdings, orders — is keyed
# on the bare ticker, so the same ticker on two venues cannot coexist: whichever is scored second
# overwrites the first, and when the two are DIFFERENT companies (Merck & Co / Merck KGaA, Suncor /
# Schneider Electric, Santander / Sanofi) one company ends up carrying the other's figures.
# The pools are kept collision-free by hand (tests/test_pool_ticker_collisions.py fails on a new
# one). This ranking is the safety net for names added at run time: when a ticker still turns up
# on two venues, it falls to the MOST TRADABLE one and the other entry is dropped with a warning.
# Order = how reliably this account trades the venue: US first (deepest, options, verified fills),
# then London and Amsterdam (verified native fills), the large continental venues, Toronto, the
# Nordics, the rest of Europe, Japan, the rest of Asia-Pacific, other emerging markets, Milan
# (orders have stalled there for lack of market data), and last the venues the account cannot
# trade at all.
VENUE_TRADABILITY = [
    ("SMART", "USD"), ("LSE", "GBP"), ("AEB", "EUR"), ("IBIS", "EUR"), ("SBF", "EUR"),
    ("EBS", "CHF"), ("SMART", "CAD"), ("SFB", "SEK"), ("CPH", "DKK"), ("HEX", "EUR"),
    ("OSE", "NOK"), ("BM", "EUR"), ("ENEXT.BE", "EUR"), ("VSE", "EUR"), ("SMART", "EUR"),
    ("TSEJ", "JPY"), ("ASX", "AUD"), ("SEHK", "HKD"), ("SGX", "SGD"), ("KRX", "KRW"),
    ("TASE", "ILS"), ("MEXI", "MXN"), ("BVME", "EUR"),
    ("NSE", "INR"), ("JSE", "ZAR"),
]


def _venue_rank(exchange: str, currency: str) -> int:
    """Lower is more tradable. An unknown venue ranks after every known one."""
    try:
        return VENUE_TRADABILITY.index((exchange, currency))
    except ValueError:
        return len(VENUE_TRADABILITY)


def _ticker_venue_winners(*universes: dict) -> dict:
    """ticker -> (exchange, currency) of the most tradable venue it appears on, across the
    given universes. Ties keep the first venue seen."""
    best: dict = {}
    for universe in universes:
        for pool in universe.values():
            venue = (pool.get("exchange"), pool.get("currency"))
            for sym in pool.get("symbols", []):
                sym = canonical_symbol(str(sym))
                if sym not in best or _venue_rank(*venue) < _venue_rank(*best[sym]):
                    best[sym] = venue
    return best


def _one_venue_per_ticker(merged: dict, winners: dict, label: str) -> dict:
    """Drop every pool entry whose ticker lives on a more tradable venue elsewhere."""
    for region, pool in merged.items():
        venue = (pool.get("exchange"), pool.get("currency"))
        kept = []
        for sym in pool.get("symbols", []):
            win = winners.get(canonical_symbol(str(sym)), venue)
            if win == venue:
                kept.append(sym)
            else:
                print(f"  ⚠ ticker collision: {sym} dropped from {label} pool {region} "
                      f"({venue[0]}/{venue[1]}) — it falls to {win[0]}/{win[1]}")
                log.warning("screener_ticker_collision", symbol=str(sym), dropped_region=region,
                            dropped_venue=f"{venue[0]}/{venue[1]}", kept_venue=f"{win[0]}/{win[1]}")
        pool["symbols"] = kept
    return merged


def _canonicalize_universe(merged: dict) -> dict:
    """Collapse share-class aliases (e.g. GOOGL -> GOOG) and drop the resulting
    duplicates, preserving order. Keeps the same company from entering the universe
    twice under two tickers."""
    for region in merged.values():
        seen: set[str] = set()
        out: list[str] = []
        for s in region.get("symbols", []):
            c = canonical_symbol(s)
            if c not in seen:
                seen.add(c)
                out.append(c)
        region["symbols"] = out
    return merged


def _get_dividend_universe() -> dict:
    """The dividend candidate universe, with one venue per ticker across growth AND dividend pools."""
    growth, dividend = _raw_growth_universe(), _raw_dividend_universe()
    return _one_venue_per_ticker(dividend, _ticker_venue_winners(growth, dividend), "dividend")


def _raw_dividend_universe() -> dict:
    """
    Build the dividend universe by merging DIVIDEND_CANDIDATES with the
    discovered_pool["dividend"] entries, filtering out evicted symbols.
    Same shape as _get_growth_universe().
    """
    discovered = _load_discovered_pool()
    evicted = _load_evicted_names()

    merged = {}
    for region, pool in DIVIDEND_CANDIDATES.items():
        merged[region] = {
            "exchange": pool["exchange"],
            "currency": pool["currency"],
            "symbols": [s for s in pool["symbols"] if s not in evicted],
        }

    for entry in discovered.get("dividend", []):
        sym = entry.get("symbol")
        region = entry.get("region")
        if not sym or not region or sym in evicted:
            continue
        if region not in merged:
            merged[region] = {
                "exchange": entry.get("exchange", "SMART"),
                "currency": entry.get("currency", "USD"),
                "symbols": [],
            }
        if sym not in merged[region]["symbols"]:
            merged[region]["symbols"].append(sym)

    return _canonicalize_universe(merged)


DIVIDEND_CANDIDATES = {
    "US_DIV": {
        "exchange": "SMART", "currency": "USD",
        "symbols": [
            # Telecom — high yield, stable cash flows
            "T", "VZ",
            # Tobacco — controversial but exceptional dividend history
            "MO", "PM",
            # REITs — income vehicles
            "O", "AMT", "PLD", "SPG",
            # US dividend growers — consistent CAGR
            "TXN", "CSCO", "IBM", "WFC", "BAC", "USB",
            "PRU", "AFL", "MET", "MMM", "EMR", "ETN",
            "NEE", "D", "SO", "DUK", "AEP",  # utilities
            "CVS",  # pharmacy
            "NLY", "MAIN", "ARCC",  # BDCs/mREITs
            "EPD", "ET",  # midstream energy
            "XOM", "CVX",  # already in US but strong dividend
        ],
    },
    "NO_DIV": {
        "exchange": "OSE", "currency": "NOK",
        "symbols": [
            "BWLPG", "HAUTO", "EQNR", "MOWI", "AKRBP",
            "DNB", "ORK", "YAR", "SUBC",   # SFL: its US line only (ADR_DIV); "SFL" does not exist on OSE
        ],
    },
    "UK_DIV": {
        "exchange": "LSE", "currency": "GBP",
        "symbols": [
            "SHEL", "BP", "BATS", "IMB", "LGEN",
            "NG", "SSE", "WPP", "MNG", "HWDN",
        ],
    },
    "EU_DIV": {
        "exchange": "AEB", "currency": "EUR",
        "symbols": [
            "PHIA", "RAND", "ABN",  # Netherlands (Unilever: London line ULVR)
        ],
    },
    "ES_DIV": {
        "exchange": "BM", "currency": "EUR",
        "symbols": ["TEF", "ENG", "IBE", "REP"],
    },
    "ADR_DIV": {
        # Emerging market dividend payers via US ADR — USD, SMART exchange
        "exchange": "SMART", "currency": "USD",
        "symbols": [
            "PBR", "EC", "HDB", "IBN", "SFL",
            "VALE", "RIO", "BHP",  # miners with variable dividends
            "BAP",  # Credicorp — Peru bank, ~3-4% yield, decades of dividends
            "CHT",  # Chunghwa Telecom — Taiwan, ~4-5% yield, government-backed
        ],
    },
}

CANDIDATE_POOLS = {
    "US": {
        "exchange": "SMART",
        "currency": "USD",
        "symbols": [
            "AAPL", "MSFT", "NVDA", "GOOG", "AMZN", "META", "TSLA", "AVGO",
            # US lines of companies whose home-venue ticker collided with another pool entry or did
            # not exist at the broker (2026-10-04, one ticker = one listing): CRH (primary listing
            # NYSE), Prudential plc (PUK), Sanofi (SNY), STMicroelectronics (STM).
            "CRH", "PUK", "SNY", "STM",
            # Same clean-up, entries the broker did not recognise at all on their old venue
            # (each verified by company name at the broker, 2026-10-04):
            "CHKP",                                  # Check Point (was on TASE)
            "CNH", "SW", "FLUT",                     # CNH Industrial, Smurfit Westrock, Flutter (moved to New York)
            "ITUB", "BBD", "ABEV", "SUZ", "TLK",     # US lines of Brazilian and Indonesian companies
            "SPCX",   # SpaceX, listed 2026-06. Far too large for the breakthrough tier and, until
                      # added here (Rain, 2026-10-04), in no funnel at all. Scored like any pool
                      # name: it enters the growth tier only if it passes the growth gate.
            "CRM", "AMD", "NFLX", "ADBE", "NOW", "UBER", "PLTR", "PANW",
            "CRWD", "SHOP", "COIN", "MELI", "ANET", "DDOG", "TTD", "NET",
            "ARM", "SNOW", "ABNB", "XYZ", "RIVN", "SOFI", "RBLX", "DASH",
            "ORCL", "INTC", "QCOM", "MU", "MRVL", "LRCX", "KLAC", "CDNS", "SNPS",
            "LLY", "UNH", "ABBV", "JNJ", "MRK", "PFE", "TMO", "ABT",
            "ISRG", "VRTX", "REGN", "DXCM", "MRNA", "GILD", "AMGN",
            "JPM", "V", "MA", "GS", "BLK", "SCHW", "AXP", "C", "MS",
            "COST", "WMT", "HD", "NKE", "SBUX", "MCD", "PG", "KO", "PEP",
            "TGT", "LOW", "BKNG", "RACE",   # Ferrari — trade the US (NYSE/USD) line; the BVME/EUR line
                                            # silently stalls PendingSubmit (no Borsa Italiana mkt-data)
            "CAT", "DE", "GE", "RTX", "LMT", "UNP", "HON", "BA",
            "XOM", "CVX", "SLB", "OXY", "COP", "EOG",
        ],
    },
    "CA": {
        "exchange": "SMART", "currency": "CAD", "primary_exchange": "TSE",
        "symbols": [
            "RY", "TD", "ENB", "CNR", "CP", "BMO", "BNS",   # Shopify: US line only
            "SU", "TRP", "BCE", "MFC", "ATD", "CNQ", "WCN", "CSU",
            "BAM", "FTS", "QSR", "LSPD",
        ],
    },
    "UK": {
        "exchange": "LSE", "currency": "GBP",
        "symbols": [
            "SHEL", "AZN", "ULVR", "HSBA", "BP", "GSK", "LSEG",   # RIO: US line only (ADR_DIV)
            "REL", "DGE", "BATS", "ABF", "LLOY", "BARC",   # Prudential plc: US line PUK (PRU is Prudential Financial)
            "VOD", "NG", "SSE", "AAL", "GLEN", "EXPN",
            "IMB", "TSCO", "ANTO", "RKT", "SMIN",   # CRH: primary listing is NYSE, see US pool. Compass: see end of pools
        ],
    },
    "DE": {
        "exchange": "IBIS", "currency": "EUR",
        "symbols": [
            "SAP", "SIE", "ALV", "MUV2", "DTE", "BAS", "BAYN", "BMW",
            "MBG", "ADS", "IFX", "DBK", "HEN3", "FRE",
            "MRK.DE",   # Merck KGaA. The broker calls it MRK, which here is Merck & Co (US) —
                        # internal name + contract id in src/portfolio/symbols.py LISTING_ALIASES
            "VOW3", "RHM", "SHL", "DHL", "MTX", "QIA",   # Airbus: Paris only (FR pool), its primary venue
        ],
    },
    "FR": {
        "exchange": "SBF", "currency": "EUR",
        "symbols": [
            "MC", "OR", "TTE", "AI", "BN", "CS",   # Sanofi: US line SNY (SAN is Santander; Sanofi is SAN1 in Paris).
            "SU.PA",    # Schneider Electric. The broker calls it SU, which here is Suncor (held) —
                        # internal name + contract id in src/portfolio/symbols.py LISTING_ALIASES
            "AIR", "SAF", "RI", "KER", "DSY", "CAP", "HO",
            "SGO", "DG", "RMS", "ACA", "BNP",   # STMicro: US line STM (no "STM" in Paris or Milan)
        ],
    },
    "NL": {
        "exchange": "AEB", "currency": "EUR",
        "symbols": [
            "ASML", "INGA", "PHIA", "AD", "WKL", "HEIA",   # Unilever: London line ULVR (UK pool)
            "AKZA", "ASM", "BESI", "PRX", "REN", "ABN", "RAND",
        ],
    },
    "CH": {
        "exchange": "EBS", "currency": "CHF",   # the broker's code for SIX Swiss Exchange ("SWX" matched nothing)
        "symbols": [
            "NESN", "NOVN", "ROG", "SIKA", "LONN", "GIVN", "GEBN",   # ROG = Roche. The broker calls its liquid
            # non-voting line ROP, which here is Roper Technologies (US) — see LISTING_ALIASES
            "UBSG", "ZURN", "SREN", "ABBN", "SLHN",
            "PGHN", "TEMN", "VACN", "LOGN", "AMS", "BARN", "SCMN",
        ],
    },
    "BE": {
        "exchange": "ENEXT.BE", "currency": "EUR",
        "symbols": ["ABI", "UCB", "KBC", "SOLB", "ACKB", "AGS", "COLR"],
    },
    "IE": {
        "exchange": "SMART", "currency": "EUR",   # Euronext Dublin resolves only via SMART/EUR at the broker
        "symbols": ["RYA", "KRX"],   # CRH, Smurfit Westrock (SW) and Flutter (FLUT) list in New York: US pool
    },
    "ES": {
        "exchange": "BM", "currency": "EUR",
        "symbols": [
            "SAN", "BBVA", "ITX", "IBE", "TEF", "FER",
            "REP", "AENA", "GRF", "CLNX", "ENG",
        ],
    },
    "IT": {
        "exchange": "BVME", "currency": "EUR",
        "symbols": ["ENEL", "ISP", "UCG", "ENI", "TEN", "AMP2", "MONC"],   # RACE, STM, CNH: US pool (NYSE). AMP2 = Amplifon
    },
    "AT": {
        "exchange": "VSE", "currency": "EUR",
        "symbols": ["VOE", "OMV", "EBS", "VER", "RBI"],
    },
    "SE": {
        "exchange": "SFB", "currency": "SEK",
        "symbols": [
            "ATCO.A", "INVE.B", "VOLV.B", "SAND", "ERIC.B", "HEXA.B",   # share class after a DOT, as the broker writes it
            "ASSA.B", "ALFA", "SEB.A", "SWED.A", "SHB.A", "ESSITY.B",
            "EVO", "SINCH", "HMS",
        ],
    },
    "DK": {
        "exchange": "CPH", "currency": "DKK",   # the broker's code for Nasdaq Copenhagen ("CSE" matched nothing)
        "symbols": [
            "NOVO.B", "MAERSK.B", "DSV", "VWS", "CARL.B", "COLO.B",
            "NSIS.B", "ORSTED", "PNDORA", "GN", "DEMANT", "FLS",   # NSIS.B = Novonesis (was Novozymes)
        ],
    },
    "FI": {
        "exchange": "HEX", "currency": "EUR",
        "symbols": ["NOKIA", "SAMPO", "NESTE", "UPM", "FORTUM", "KNEBV", "STERV", "ELISA"],
    },
    "NO": {
        "exchange": "OSE", "currency": "NOK",
        "symbols": [
            "EQNR", "MOWI", "DNB", "TEL", "ORK", "SALM", "YAR",
            "AKRBP", "SUBC", "AKER", "VEND", "BAKKA",   # VEND = Vend Marketplaces (was Schibsted, SCHA)
        ],
    },
    "JP": {
        "exchange": "TSEJ", "currency": "JPY", "contract_size": 100,
        "symbols": [
            "6758", "6861", "7203", "6367", "8306", "9984", "6902",
            "7741", "4063", "6501", "7267", "8035", "9983", "4502",
            "6098", "3382", "2802", "6273", "7974", "4661",
            "6594", "6723", "6752", "8001", "8766", "9432", "9433",
        ],
    },
    "HK": {
        "exchange": "SEHK", "currency": "HKD",
        "symbols": [
            "700", "9988", "941", "2318", "388", "1299",   # the broker writes HK tickers WITHOUT leading zeros
            "883", "2269", "1211", "1", "16", "2", "66",        # (700 Tencent, 1 CK Hutchison, 2 CLP, 16 SHKP, 66 MTR);
            "1810", "669", "3690", "9618", "175", "1928",       # HSBC is HSBA in London (UK pool)
        ],
    },
    "SG": {
        "exchange": "SGX", "currency": "SGD",
        "symbols": ["D05", "O39", "U11", "Z74", "BN4", "C6L", "C38U", "A17U", "G13", "S58", "F34", "S68", "BS6"],
    },
    "KR": {
        "exchange": "KRX", "currency": "KRW",   # the broker's code for the Korea Exchange ("KSE" matched nothing)
        "symbols": ["005930", "000660", "035420", "051910", "006400", "035720", "068270", "028260", "055550", "105560", "003550", "034730"],
    },
    "AU": {
        "exchange": "ASX", "currency": "AUD",
        "symbols": [
            "CSL", "CBA", "WDS", "XRO", "ALL", "WBC", "ANZ",   # BHP: US line only (ADR_DIV)
            "NAB", "FMG", "WOW", "COL", "TLS", "REA", "GMG",
            "MQG", "TCL", "JHX", "WES", "TWE", "CPU",
            "SHL.AX",   # Sonic Healthcare. The broker calls it SHL, which here is Siemens Healthineers
        ],
    },
    "IN": {
        "exchange": "NSE", "currency": "INR",
        "symbols": [
            "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK",
            "HINDUNILV", "ITC", "SBIN", "BHARTIART", "KOTAKBANK",   # the broker cuts long tickers to nine characters
            "LT", "HCLTECH", "AXISBANK", "WIPRO", "ASIANPAIN",
            "MARUTI", "TITAN", "BAJFINANC", "NESTLEIND", "TECHM",
        ],
    },
    # Indonesia (IDX) and Brazil (B3) are not offered by the broker at all. Companies with a US
    # listing are in the US pool under it (TLK; VALE, PBR, ITUB, BBD, ABEV, SUZ); the rest cannot
    # be traded and were removed 2026-10-04.
    "IL": {
        "exchange": "TASE", "currency": "ILS",
        "symbols": ["TEVA", "LUMI", "ICL", "BEZQ", "NICE"],   # Check Point lists on NASDAQ only: US pool
    },
    "ZA": {
        "exchange": "JSE", "currency": "ZAR",
        "symbols": ["NPN", "BTI", "AGL", "SOL", "FSR", "SBK", "BID", "NED", "SHP", "CFR", "MTN"],
    },
    "MX": {
        "exchange": "MEXI", "currency": "MXN",
        "symbols": ["AMXB", "WALMEX", "FEMSAUBD", "GMEXICOB", "GFNORTEO", "BIMBOA", "CEMEXCPO", "AC"],   # AMXB = America Movil after its share-class merger
    },
    # Compass Group (CPG) is deliberately absent: since its 2025 redenomination it trades in
    # London in US DOLLARS. The buyer keys trading hours on currency, so a USD name is treated as
    # open during New York hours — after London has closed — and its orders would never reach
    # the exchange. It can return when hours are keyed on the venue.
}

# Which breakthrough-scan prompt the monthly screen uses. The prompt decides which companies are
# proposed, so — like SCREENER_AI_PROFILE — the default stays on the version Rain last approved
# and a new version is run side by side first (scripts/screener_ai_side_by_side.py --prompts).
#   v1  the 17-megatrend prompt in use since 2026-05.
#   v2  2026-10-04 revision: adds the missing themes (robotics & physical AI, the power grid,
#       medical technology, EM consumer, structural shortages & bottlenecks, food security,
#       tokenised finance), a TIER BOUNDARY telling the model that names with growth-tier
#       financials belong to the growth tier, one or two wildcard themes, a size rule that no
#       longer contradicts the $200B ceiling, and fewer forced "unloved sector" large caps.
BREAKTHROUGH_PROMPT_VERSION = "v2"   # switched 2026-10-04 on Rain's go, after the side-by-side and the dry run

# ── Breakthrough size ceiling (v2 rules) ────────────────────────────────────────────────────
# Tenfold returns come from small companies. In a twelve-year study of the US pool (2014 -> 2026,
# sizes restated to today's market level) about a third of names that started below the
# equivalent of $50B rose tenfold; above it the rate more than halved (13% at $50-100B, 6% above
# $200B). So:
#   ENTRY      a NEW breakthrough name must be at or below the ceiling;
#   RETENTION  an EXISTING member may stay up to RETENTION_MULT x the ceiling ($100B at the
#              reference level) — a winner is not dropped the moment it crosses the line. Above
#              that it leaves the tier: to the growth tier if its financials qualify (see
#              `_graduates_to_growth`), otherwise it is frozen by the buyer (held, no new money).
# The ceiling is a RELATIVE size, so it moves with the overall market in both directions: it is
# scaled by the 200-day average of a world-equity ETF against that average on the day the rule
# was set. The 200-day average follows sustained growth or compression and ignores short swings,
# so membership does not flap in a volatile month. v1 had a fixed "$2T at year 12" figure that
# went stale (five companies are above $2T today) and was never enforced in code.
BREAKTHROUGH_ENTRY_CEILING_USD = 50e9
BREAKTHROUGH_RETENTION_MULT = 2.0
BREAKTHROUGH_CEILING_INDEX = "VT"            # Vanguard Total World Stock ETF
BREAKTHROUGH_CEILING_REF_LEVEL = 151.27      # VT 200-day average on 2026-10-04, when $50B was set
_ceiling_memo: dict = {}


def breakthrough_ceilings() -> tuple[float, float, str]:
    """(entry_ceiling_usd, retention_ceiling_usd, note) at today's market level.

    Scale factor = index 200-day average / reference level, clamped to [0.25, 4] so a bad quote
    cannot produce an absurd ceiling, and rounded to the nearest $1B. If the index cannot be read
    the reference ceiling is used unchanged and the note says so. Memoised per calendar day."""
    today = datetime.utcnow().strftime("%Y-%m-%d")
    if _ceiling_memo.get("day") == today:
        return _ceiling_memo["value"]
    factor, note = 1.0, "index unavailable — reference ceiling used"
    try:
        q = _fmp_get("quote", BREAKTHROUGH_CEILING_INDEX) or []
        level = float((q[0] or {}).get("priceAvg200") or 0) if q else 0.0
        if level > 0:
            factor = min(4.0, max(0.25, level / BREAKTHROUGH_CEILING_REF_LEVEL))
            note = (f"{BREAKTHROUGH_CEILING_INDEX} 200-day average {level:.2f} vs "
                    f"{BREAKTHROUGH_CEILING_REF_LEVEL:.2f} at reference = x{factor:.2f}")
    except Exception as e:
        note = f"index read failed ({type(e).__name__}) — reference ceiling used"
    entry = max(1e9, round(BREAKTHROUGH_ENTRY_CEILING_USD * factor / 1e9) * 1e9)
    value = (entry, entry * BREAKTHROUGH_RETENTION_MULT, note)
    if "unavailable" not in note and "failed" not in note:
        _ceiling_memo.update(day=today, value=value)     # never memoise a failed read
    return value


def _graduates_to_growth(score, growth_cutoff: float) -> bool:
    """A breakthrough candidate whose financials already qualify it for the growth tier belongs
    THERE (Rain, 2026-10-04: no overlap). It graduates when it passes the growth gate and its
    score would make the growth tier's cut. Dividend-tier yields are left alone."""
    return bool(getattr(score, "growth_gate_ok", False)
                and (score.portfolio_score or 0.0) > growth_cutoff
                and (score.dividend_yield or 0.0) <= 2.5)


def _growth_cutoff_score(all_scores: list, dividend_pool_symbols: set, growth_count: int) -> float:
    """Score a name must beat to be in the growth tier right now: the growth_count-th best
    gate-passing growth candidate, or 0.0 while the tier has free slots."""
    passing = sorted(
        (s.portfolio_score or 0.0 for s in all_scores
         if s.tier != "breakthrough" and s.symbol not in dividend_pool_symbols
         and (s.dividend_yield or 0.0) <= 2.5 and getattr(s, "growth_gate_ok", False)),
        reverse=True)
    return passing[growth_count - 1] if len(passing) >= growth_count else 0.0


def _growth_region_for(exchange: str, currency: str) -> str:
    """Region key under which a graduating name joins the growth candidate pool."""
    if (currency or "USD").upper() == "USD":
        return "US"
    for region, pool in CANDIDATE_POOLS.items():
        if pool.get("exchange") == exchange and pool.get("currency") == currency:
            return region
    return f"GRAD_{exchange}_{currency}"     # _get_growth_universe creates the region from the entry


def _build_breakthrough_prompt(version: str | None = None) -> str:
    """
    Build the breakthrough prompt with the current CANDIDATE_POOLS and
    DIVIDEND_CANDIDATES injected as 'do not return' exclusion list.
    Forces Claude to surface names OUTSIDE the hand-curated growth/dividend
    pool, since those names will be scored separately and don't need a
    breakthrough slot.
    """
    excluded = sorted(
        {sym for pool in _get_growth_universe().values() for sym in pool["symbols"]}
        | {sym for pool in _get_dividend_universe().values() for sym in pool["symbols"]}
    )
    excluded_str = ", ".join(excluded)
    template = {"v1": BREAKTHROUGH_PROMPT_TEMPLATE,
                "v2": BREAKTHROUGH_PROMPT_TEMPLATE_V2}[version or BREAKTHROUGH_PROMPT_VERSION]
    # v1 has no {ceiling} placeholder; str.format ignores the unused argument.
    return template.format(excluded_symbols=excluded_str,
                           ceiling=f"${breakthrough_ceilings()[0] / 1e9:.0f}B")


BREAKTHROUGH_PROMPT_TEMPLATE = """Generate a portfolio of up to 30 publicly listed companies for a 10-15 year
holding period, optimized to produce 2-4 names that deliver >=10x returns.
The remainder will likely underperform — that is acceptable. The goal is
portfolio shape, not 30 winners.

## ALREADY-COVERED UNIVERSE — DO NOT RETURN THESE NAMES:

The following names are already in the growth/dividend tier of our
portfolio universe. The breakthrough scan exists to find names OUTSIDE
this set. Do not return any of these:

{excluded_symbols}

If you would have selected one of these names, surface a comparable but
NOT-already-covered alternative instead.

## MEGATRENDS (assign each company to ONE primary):

1. AI/compute applications (end-user AI products, AI-enabled SaaS)
2. Compute infrastructure — the AI buildout's full stack: silicon, advanced
   packaging, networking, data center electrical and cooling, HBM/DRAM/NAND
   memory, semicap equipment, power generation for compute load. Currently the
   largest single capital-cycle in technology
3. Genomics & medical biotech (gene editing, AI drug discovery, cell therapy)
4. GLP-1 & preventive consumer health (metabolic, mental health, wearables,
   continuous monitoring, age-related joint/vision/hearing)
5. Aging populations & elder care (Japanese/European demographic crisis;
   robotics for elder care, longevity therapeutics, senior housing)
6. Energy transition (solar, wind, batteries, EVs, hydrogen)
7. Energy bridge (gas, nuclear/SMR, uranium — what powers the transition)
8. Climate adaptation (water, cooling, flood defense, drought-resistant
   agriculture, irrigation, weather modeling)
9. Critical minerals & advanced materials (lithium, rare earths, specialty
   chemicals, battery thermal management)
10. Defense & sovereignty (drones, sensors, shipbuilding, NATO/Korean/Japanese
    defense primes, supply-chain reshoring components)
11. Reindustrialization & automation (factory automation, electrical
    infrastructure, industrial REITs, specialty industrial)
12. Cybersecurity & digital sovereignty
13. Quantum computing
14. Space (launch, satellites, ground systems)
15. Nuclear fusion (early-stage, accept high mortality)
16. EM digital finance & fintech (unbanked populations coming online)
17. Frontier biotech / synthetic biology in industrial applications

## REQUIRED DISTRIBUTION:

**Megatrend spread:** Maximum 3 names per megatrend. Aim for at least 12 of
the 17 megatrends represented.

**Risk-tier barbell (this is non-negotiable — most 10x returns come from
asymmetric bets, but most asymmetric bets fail; the portfolio must have
both):**

- AT LEAST 18 names in trends already in motion (consensus-or-near-consensus
  is acceptable for these — they pay the bills and occasionally produce a
  10x via execution): aging populations, energy bridge, defense/sovereignty,
  climate adaptation, compute infrastructure, GLP-1/preventive health,
  reindustrialization, cybersecurity, EM digital finance.

- AT LEAST 6 names in genuinely speculative / contrarian megatrends where
  consensus has NOT arrived: nuclear fusion, quantum computing, true
  longevity therapeutics, room-temperature superconductors, sovereign-cloud
  infrastructure, ammonia as marine fuel, deep geothermal at tokamak scale,
  AGI agent platforms, deep-sea mineral extraction, frontier synthetic
  biology, novel space economy applications. The 6 should NOT be limited
  to these examples — surface other genuinely under-priced theses.
  Accept that 4-5 of these 6 may go to zero. The point is asymmetric upside.

- The remaining ~6 names span mid-conviction megatrends.

This barbell is the central design: most allocation in trends already in
motion (high hit-rate), but explicit allocation to speculative trends that
consensus is underweighting (where the actual 10-baggers historically hide).

**Category shape (assign each company to ONE):**
- 6 names: category-creators (companies building markets that don't yet exist)
- 6 names: incumbent-replacers (taking share in $50B+ existing TAMs)
- 6 names: picks-and-shovels (selling tools/components to whoever wins)
- 6 names: unloved sectors (boring industries with secular tailwinds —
  fertilizer, aggregates, midstream, industrial REITs, specialty chemicals)
- 6 names: underdog geographies (non-USD-currency listings — see geographic
  spread below). At least 4 names must end up in this category.

**Size distribution:**
- 12 names: $1B-$10B market cap
- 10 names: $10B-$50B market cap
- 8 names: $50B-$500B market cap

**Geographic spread:**
- 5+ names with currency != USD (count by currency, not by exchange label).
- For ANY US-listed name (NYSE/NASDAQ/AMEX/Pink), use exchange="SMART" and
  currency="USD". This is our internal convention. Do NOT return NYSE or
  NASDAQ as an exchange code.
- Among the 5+ non-USD names, include at least 3 from underweighted
  markets: Japan (TSEJ, JPY), Korea (KRX, KRW), India (NSE, INR), Brazil
  (US listing only), Israel (TASE, ILS), Eastern Europe (WSE, BUX, etc.),
  Nordics (HEX, OSE, SFB, CPH).

## EXCLUSIONS:

**HARD EXCLUSIONS — REJECT BEFORE RETURNING:**

1. The top 20 companies globally by market cap as of today. Specifically
   reject these names if considered: Apple (AAPL), Microsoft (MSFT),
   Nvidia (NVDA), Alphabet (GOOG), Amazon (AMZN), Meta (META), Tesla
   (TSLA), Eli Lilly (LLY), Berkshire Hathaway (BRK.B), Saudi Aramco (2222),
   JPMorgan (JPM), Walmart (WMT), Visa (V), Mastercard (MA), TSMC (TSM),
   Broadcom (AVGO), ExxonMobil (XOM), Costco (COST), UnitedHealth (UNH),
   Oracle (ORCL). These cannot 10x at current cap (would exceed share of
   global GDP).

2. ETFs and funds. Reject any ticker pattern matching ETF/FND/INDEX/FUND
   in the name. Reject any company whose primary product is exposure to
   a basket of stocks. Specific examples to avoid: Defiance Quantum ETF
   (QTUM), iShares anything, Vanguard anything, ARK anything.

3. Companies whose 10x to current market cap implies >$2T at year 12.

4. Recent reverse stock splits (last 18 months).

**SOFT EXCLUSIONS:**
- Single-product biotech with binary trial dependence
- Companies with >50% revenue from a single customer

## EXISTENCE CHECK — VERIFY EACH TICKER:

For each ticker you return, verify the symbol matches a real company —
not a ticker conflation with a different company.

Examples of conflations to avoid:
- WCN is Waste Connections, NOT Welltower (Welltower is WELL).
- DHER is Delivery Hero (Frankfurt FSE), NOT John Deere (Deere is DE).
- BYD on NYSE is Boyd Gaming; the EV company BYD trades as 1211 on HKEX.
- LIN is Linde; many "lin"/"li" prefixes are unrelated.

When in doubt about a ticker, return fewer companies rather than wrong
tickers. If a name comes to mind that you suspect is private (e.g., TAE
Technologies for fusion, Stripe for payments), do NOT return it — only
public listings with verifiable tickers.

## REQUIRED OUTPUT FIELDS PER COMPANY:

JSON array. Each entry must include:

- symbol: ticker
- name: company name
- exchange: SMART for US, native exchange code for non-US (LSE, AEB,
  BVME, TSEJ, KRX, EBS, CPH, TASE, etc.)
- currency: USD/EUR/GBP/JPY/KRW/INR/BRL/ILS as appropriate
- market_cap_usd: approximate, in billions, current
- sector: GICS-style primary sector
- megatrend: which of the 17 megatrends above (use the number + name).
  For speculative entries that don't fit the 17, use the literal name of
  the speculative trend.
- risk_tier: one of {{in_motion, mid_conviction, speculative}}
- category: one of {{category_creator, incumbent_replacer, picks_and_shovels,
  unloved_sector, underdog_geography}}
- size_bucket: one of {{early, mid, late}}
- thesis: 25-35 words. WHY this company is a 10-bagger candidate. State
  the specific mechanism (revenue growth, margin expansion, multiple
  re-rating, market share capture). Vague theses are rejected.
- mortality_risk: ONE specific failure mode in 10-15 words.
- year_4_check: 8-15 words describing what observable signal at year 4
  would confirm the thesis is on track.

## VALIDATION CHECKLIST (before returning):

IMPORTANT: if you cannot satisfy ALL items below, return your best honest
attempt with as many names as you can — do not return an empty array. A
shorter list of high-conviction names is strictly preferred to no list.

Verify all of:
- No name from the ALREADY-COVERED list above
- Each megatrend <=3 names
- Risk-tier barbell: at least 18 in_motion, at least 6 speculative
- Category split target 6/6/6/6/6 (adjust if returning fewer total)
- Size split roughly 12/10/8 (proportional if fewer total)
- 5+ names with currency != USD
- 3+ from underweighted markets
- No name in the global top 20 by market cap
- No ETFs / funds / index products
- Each ticker verified — do not return private companies or wrong-ticker
  conflations
- Each thesis is specific (mechanism stated), not vague
- Each mortality risk is specific (failure mode stated), not generic
- Mortality risks spread — no more than 5 names share the same primary
  failure mode

Return raw JSON array only. No markdown, no surrounding prose, no commentary."""


BREAKTHROUGH_PROMPT_TEMPLATE_V2 = """Generate a portfolio of up to 30 publicly listed companies for a 10-15 year
holding period, optimized to produce 2-4 names that deliver >=10x returns.
The remainder will likely underperform — that is acceptable. The goal is
portfolio shape, not 30 winners.

## ALREADY-COVERED UNIVERSE — DO NOT RETURN THESE NAMES:

The following names are already in the growth/dividend tier of our
portfolio universe. The breakthrough scan exists to find names OUTSIDE
this set. Do not return any of these:

{excluded_symbols}

If you would have selected one of these names, surface a comparable but
NOT-already-covered alternative instead.

## TIER BOUNDARY — WHAT BELONGS HERE AND WHAT DOES NOT:

We run a separate GROWTH tier for companies whose financials already prove
the case: durable revenue growth of at least 8% a year AND strong, sustained
returns on capital and margins. A company you return that already meets that
bar is MOVED to the growth tier automatically, and the slot you spent on it
here is wasted.

So spend breakthrough slots on companies whose 10x case is NOT yet visible in
the financials: pre-profit or newly profitable, sub-scale, in turnaround, or
earning low returns today because the scarce capacity is still being built.

This matters most for megatrends 19 and 22 and for picks-and-shovels names.
The established, highly profitable bottleneck owner — a ten-year record and a
20% return on capital — belongs to the growth tier, not here. Return instead
the smaller or earlier-stage company that owns, or is building, the scarce
capacity.

## MEGATRENDS (assign each company to ONE primary):

1. AI/compute applications (end-user AI products, AI-enabled SaaS)
2. Compute infrastructure — the AI buildout's full stack: silicon, advanced
   packaging, networking, data center electrical and cooling, HBM/DRAM/NAND
   memory, semicap equipment, power generation for compute load. Currently the
   largest single capital-cycle in technology
3. Genomics & medical biotech (gene editing, AI drug discovery, cell therapy)
4. GLP-1 & preventive consumer health (metabolic, mental health, wearables,
   continuous monitoring, age-related joint/vision/hearing)
5. Aging populations & elder care (Japanese/European demographic crisis;
   robotics for elder care, longevity therapeutics, senior housing)
6. Energy transition (solar, wind, batteries, EVs, hydrogen)
7. Energy bridge (gas, nuclear/SMR, uranium, conventional and enhanced
   geothermal — what powers the transition)
8. Climate adaptation & water scarcity (cooling, flood defense, weather
   modeling, drought-resistant agriculture; and fresh water itself, which is
   running short on every continent: desalination, water reuse and treatment,
   leak detection and network efficiency, efficient irrigation, metering)
9. Critical minerals & advanced materials (lithium, rare earths, copper and
   the other electrification metals, specialty chemicals, battery thermal
   management, recycling of critical materials)
10. Defense & sovereignty (drones, sensors, shipbuilding, munitions and
    rocket-motor capacity, NATO/Korean/Japanese defense primes, supply-chain
    reshoring components)
11. Reindustrialization & automation (factory automation, industrial
    software, specialty industrial)
12. Cybersecurity & digital sovereignty
13. Quantum computing
14. Space (launch, satellites, ground systems)
15. Nuclear fusion (early-stage, accept high mortality)
16. EM digital finance & fintech (unbanked populations coming online)
17. Frontier biotech / synthetic biology in industrial applications
18. Robotics & physical AI (humanoid and service robots, autonomous vehicles
    and trucks, warehouse and logistics robots, surgical robotics, and the
    actuators, sensors and motion components they all need)
19. Power grid & the electricity shortage (transmission, transformers and
    switchgear, grid-scale storage, grid software, interconnection, power
    semiconductors) — the binding constraint on electrification and on the
    AI buildout alike
20. Medical technology & healthcare productivity (devices, diagnostics,
    surgical systems, neurotechnology, software that takes cost or labour
    out of care delivery)
21. EM consumer & infrastructure (the rising middle class in India, Southeast
    Asia, Latin America and Africa beyond finance: consumption, healthcare,
    logistics, digital platforms)
22. Structural shortages & bottlenecks — capacity the world will be short of
    for a decade: skilled labour and the tools that replace it, housing and
    construction productivity, commercial aircraft/engines/aftermarket,
    shipyard capacity, drug-manufacturing capacity, subsea cables. Whoever
    owns the scarce capacity has pricing power regardless of who wins
    downstream
23. Food security & agricultural technology (precision agriculture, crop
    science, aquaculture, alternative inputs)
24. Tokenised finance & payment rails (stablecoin and tokenisation
    infrastructure, exchanges, custody)

## REQUIRED DISTRIBUTION:

**Megatrend spread:** Maximum 3 names per megatrend — except up to 4 each in
megatrends 2 and 19, the two largest capital cycles. Aim for at least 14 of
the 24 megatrends represented.

**Wildcard:** up to 2 names may sit in a megatrend that is NOT on the list —
a problem, shortage or development you judge to be large and under-recognised.
Name it yourself in the megatrend field. The list above is our map, not the
territory.

**Risk-tier barbell (this is non-negotiable — most 10x returns come from
asymmetric bets, but most asymmetric bets fail; the portfolio must have
both):**

- AT LEAST 18 names in trends already in motion (consensus-or-near-consensus
  is acceptable for these — they pay the bills and occasionally produce a
  10x via execution): aging populations, energy bridge, defense/sovereignty,
  climate adaptation, compute infrastructure, GLP-1/preventive health,
  reindustrialization, cybersecurity, EM digital finance, energy transition,
  critical minerals, power grid, medical technology, structural shortages,
  EM consumer, food security.

- AT LEAST 6 names in genuinely speculative / contrarian megatrends where
  consensus has NOT arrived: nuclear fusion, quantum computing, true
  longevity therapeutics, room-temperature superconductors, sovereign-cloud
  infrastructure, ammonia as marine fuel, superhot-rock deep geothermal,
  AGI agent platforms, deep-sea mineral extraction, frontier synthetic
  biology, novel space economy applications. The 6 should NOT be limited
  to these examples — surface other genuinely under-priced theses.
  Accept that 4-5 of these 6 may go to zero. The point is asymmetric upside.

- The remaining ~6 names span mid-conviction megatrends: AI applications,
  genomics, space, synthetic biology, robotics & physical AI, tokenised
  finance.

This barbell is the central design: most allocation in trends already in
motion (high hit-rate), but explicit allocation to speculative trends that
consensus is underweighting (where the actual 10-baggers historically hide).

**Category shape (assign each company to ONE):**
- 6 names: category-creators (companies building markets that don't yet exist)
- 6 names: incumbent-replacers (taking share in $50B+ existing TAMs)
- 9 names: picks-and-shovels and bottleneck owners (selling the tools,
  components or scarce capacity that whoever wins must buy)
- 3 names: unloved sectors (boring industries with secular tailwinds —
  fertilizer, aggregates, specialty chemicals). Only where a 10x is
  arithmetically possible: no mature, fully valued large caps
- 6 names: underdog geographies (non-USD-currency listings — see geographic
  spread below). At least 4 names must end up in this category.

**Size distribution:**
- 16 names: $1B-$10B market cap (a name between $500M and $1B is acceptable)
- 14 names: $10B-{ceiling} market cap
No name above {ceiling} — see the exclusions. Tenfold returns come from small
companies: over the last twelve years names that started above the
equivalent of {ceiling} rose tenfold less than half as often as those below it.

**Geographic spread:**
- 5+ names with currency != USD (count by currency, not by exchange label).
- For ANY US-listed name (NYSE/NASDAQ/AMEX/Pink), use exchange="SMART" and
  currency="USD". This is our internal convention. Do NOT return NYSE or
  NASDAQ as an exchange code.
- Among the 5+ non-USD names, include at least 3 from underweighted
  markets: Japan (TSEJ, JPY), Korea (KRX, KRW), India, South Africa, Brazil,
  Israel (TASE, ILS), Eastern Europe (WSE, BUX, etc.), Nordics (HEX, OSE,
  SFB, CPH). Use the broker's own spelling: Nordic share classes take a dot
  (NOVO.B, ATCO.A); Hong Kong tickers have no leading zeros (700); the Swiss
  exchange code is EBS.
- Indian and South African COMPANIES are wanted; their home VENUES are not —
  we cannot trade NSE/BSE (INR) or JSE (ZAR), and the broker does not offer
  Brazil (B3) or Indonesia at all. Return such a company through
  a listing of the SAME company on a venue we can trade: a US ADR, a London
  or Luxembourg GDR, or a European line (e.g. Prosus in Amsterdam for the
  Naspers assets). Give that listing's ticker, exchange and currency. If the
  company has no such listing, leave it out. It counts toward the
  underweighted-market quota by where the business is, not where it trades.

## EXCLUSIONS:

**HARD EXCLUSIONS — REJECT BEFORE RETURNING:**

1. The top 20 companies globally by market cap as of today. Specifically
   reject these names if considered: Apple (AAPL), Microsoft (MSFT),
   Nvidia (NVDA), Alphabet (GOOG), Amazon (AMZN), Meta (META), Tesla
   (TSLA), Eli Lilly (LLY), Berkshire Hathaway (BRK.B), Saudi Aramco (2222),
   JPMorgan (JPM), Walmart (WMT), Visa (V), Mastercard (MA), TSMC (TSM),
   Broadcom (AVGO), ExxonMobil (XOM), Costco (COST), UnitedHealth (UNH),
   Oracle (ORCL). These cannot 10x at current cap (would exceed share of
   global GDP).

2. ETFs and funds. Reject any ticker pattern matching ETF/FND/INDEX/FUND
   in the name. Reject any company whose primary product is exposure to
   a basket of stocks. Specific examples to avoid: Defiance Quantum ETF
   (QTUM), iShares anything, Vanguard anything, ARK anything.

3. Companies with a market cap above {ceiling} today. This tier exists for
   tenfold outcomes and the odds of one fall sharply above that size; larger
   companies are the growth tier's job.

4. Recent reverse stock splits (last 18 months).

**SOFT EXCLUSIONS:**
- Single-product biotech with binary trial dependence
- Companies with >50% revenue from a single customer

## EXISTENCE CHECK — VERIFY EACH TICKER:

For each ticker you return, verify the symbol matches a real company —
not a ticker conflation with a different company.

Examples of conflations to avoid:
- WCN is Waste Connections, NOT Welltower (Welltower is WELL).
- DHER is Delivery Hero (Frankfurt FSE), NOT John Deere (Deere is DE).
- BYD on NYSE is Boyd Gaming; the EV company BYD trades as 1211 on HKEX.
- LIN is Linde; many "lin"/"li" prefixes are unrelated.

When in doubt about a ticker, return fewer companies rather than wrong
tickers. If a name comes to mind that you suspect is private (e.g., TAE
Technologies for fusion, Stripe for payments), do NOT return it — only
public listings with verifiable tickers.

## REQUIRED OUTPUT FIELDS PER COMPANY:

JSON array. Each entry must include:

- symbol: ticker
- name: company name
- exchange: SMART for US, native exchange code for non-US (LSE, AEB,
  BVME, TSEJ, KRX, EBS, CPH, TASE, etc.)
- currency: USD/EUR/GBP/JPY/KRW/INR/BRL/ILS as appropriate
- market_cap_usd: approximate, in billions, current
- sector: GICS-style primary sector
- megatrend: which of the 24 megatrends above (use the number + name).
  For speculative or wildcard entries that don't fit the 24, use the literal
  name of the trend.
- risk_tier: one of {{in_motion, mid_conviction, speculative}}
- category: one of {{category_creator, incumbent_replacer, picks_and_shovels,
  unloved_sector, underdog_geography}}
- size_bucket: one of {{early, mid, late}}
- thesis: 25-35 words. WHY this company is a 10-bagger candidate. State
  the specific mechanism (revenue growth, margin expansion, multiple
  re-rating, market share capture). Vague theses are rejected.
- mortality_risk: ONE specific failure mode in 10-15 words.
- year_4_check: 8-15 words describing what observable signal at year 4
  would confirm the thesis is on track.

## VALIDATION CHECKLIST (before returning):

IMPORTANT: if you cannot satisfy ALL items below, return your best honest
attempt with as many names as you can — do not return an empty array. A
shorter list of high-conviction names is strictly preferred to no list.

Verify all of:
- No name from the ALREADY-COVERED list above
- No company that already has growth-tier financials (see TIER BOUNDARY)
- Each megatrend <=3 names (<=4 for megatrends 2 and 19)
- Risk-tier barbell: at least 18 in_motion, at least 6 speculative
- Category split target 6/6/9/3/6 (adjust if returning fewer total)
- Size split roughly 16/14 (proportional if fewer total); none above {ceiling}
- 5+ names with currency != USD
- 3+ from underweighted markets
- No name in the global top 20 by market cap
- No ETFs / funds / index products
- Each ticker verified — do not return private companies or wrong-ticker
  conflations
- Each thesis is specific (mechanism stated), not vague
- Each mortality risk is specific (failure mode stated), not generic
- Mortality risks spread — no more than 5 names share the same primary
  failure mode

Return raw JSON array only. No markdown, no surrounding prose, no commentary."""


# ── Model profile for the screener's AI calls ───────────────────────────────────────────────
# ONE switch for all three calls (breakthrough scan, breakthrough selection, growth/dividend swap
# proposals). Changing the model changes which names are picked, so the default stays on the
# profile Rain last approved; the candidate profile is run side by side first
# (scripts/screener_ai_side_by_side.py) and the default is flipped only on his say-so.
#
#   opus-4-8          claude-opus-4-8, no tools. Names companies purely from the model's memory
#                     (knowledge ends early 2026), so anything listed later is invisible to it.
#   opus-5-5-search   claude-opus-5-5 (knowledge to June 2026, cheaper per token) + WEB SEARCH on
#                     the calls that look for NEW names. Search is what removes the "cannot see a
#                     recent IPO" blind spot — a newer model only moves it forward a few months.
#                     Thinking is always on for this model and counts against max_tokens, and its
#                     default effort is `medium`, so effort is set explicitly and the output cap
#                     is raised. A safety-classifier decline (possible on the genomics megatrend)
#                     is re-run server-side on a fallback model instead of failing the scan.
SCREENER_AI_PROFILES = {
    "opus-4-8": {"model": "claude-opus-4-8"},
    "opus-5-5-search": {
        "model": "claude-opus-5-5", "effort": "high", "min_max_tokens": 64000,
        "web_search": True, "web_search_max_uses": 8, "fallbacks": True, "read_timeout": 180,
    },
}
SCREENER_AI_PROFILE = "opus-5-5-search"   # switched 2026-10-02 on Rain's go, after the side-by-side
# Safety net: if a call on the active profile fails for a NON-transient reason (the API rejects
# a field, a beta header is retired, the model declines, the answer comes back empty), the same
# call is made once on this profile instead of failing the monthly screen. It is the previously
# approved configuration, so the worst case is "last month's behaviour", never "no screen".
SCREENER_AI_FALLBACK_PROFILE = "opus-4-8"

_WEB_SEARCH_HINT = """

## WEB SEARCH

Today is {today}. You have a web search tool. Use it — a few targeted searches, not an essay —
for what your own knowledge cannot be trusted on:
- companies that listed in roughly the last 18 months (recent IPOs, spin-offs, direct listings),
  which you may not know at all;
- the CURRENT ticker, listing venue and approximate market cap of any name you are unsure of;
- whether a name you remember as private has since gone public, or a listed one was acquired
  or delisted.
Every exclusion, quota and output rule above still applies to names found by search. Your final
answer must be the raw JSON described above and nothing else — no commentary before or after it."""

# Filled by every _anthropic_messages call: what the last call actually used (model that served
# it, tokens, searches, seconds). Read by the side-by-side script; harmless otherwise.
LAST_AI_CALL: dict = {}


def _anthropic_messages(prompt: str, max_tokens: int, label: str, *,
                        web_search: bool = False, profile: str | None = None) -> str:
    """The screener's one entry point to the model: `_anthropic_messages_once` on the active
    profile, and — if that raises or returns nothing — once more on SCREENER_AI_FALLBACK_PROFILE.
    An explicit `profile` (the side-by-side script) is used as given, with no fallback, so a
    comparison can never silently report one model's answer under the other's name."""
    if profile is not None:
        return _anthropic_messages_once(prompt, max_tokens, label, web_search=web_search, profile=profile)
    active, fallback = SCREENER_AI_PROFILE, SCREENER_AI_FALLBACK_PROFILE
    try:
        text = _anthropic_messages_once(prompt, max_tokens, label, web_search=web_search, profile=active)
        if text.strip() or active == fallback:
            return text
        reason = "empty answer"
    except Exception as e:
        if active == fallback:
            raise
        reason = f"{type(e).__name__}: {str(e)[:300]}"
    print(f"  ⚠️  {label}: profile '{active}' failed ({reason}) — falling back to '{fallback}'")
    log.warning("screener_ai_profile_fallback", label=label, profile=active, fallback=fallback, reason=reason)
    return _anthropic_messages_once(prompt, max_tokens, label, web_search=web_search, profile=fallback)


def _anthropic_messages_once(prompt: str, max_tokens: int, label: str, *,
                             web_search: bool = False, profile: str | None = None) -> str:
    """POST one user message to the Anthropic Messages API and return the answer text.

    `web_search=True` marks a call that LOOKS FOR NEW NAMES; it only has an effect under a
    profile that enables search (see SCREENER_AI_PROFILES). `profile` overrides the module
    default for one call (used by the side-by-side script).

    STREAMS the response (Server-Sent Events). Streaming makes the read timeout apply
    PER CHUNK, so a slow-but-progressing long generation can never trip a
    fixed wall-clock read timeout the way a non-streaming request does. The 2026-07-06
    breakthrough scan died on exactly that: a non-streaming 8000-token generation behind
    a 120s read timeout, tipped over by normal latency variance — NOT an API outage (the
    API answered 529 in 0.24s to a tiny request during the same window). Streaming is
    also Anthropic's own guidance for any high-max_tokens request.

    Only the answer is kept. With thinking on, the reply starts with thinking blocks; with
    search, it contains tool-use and result blocks and sometimes a sentence of text before a
    search. Text is therefore read by block TYPE, and anything written before the last search
    result is discarded, so the caller's JSON parse only ever sees the final answer.

    Transient timeout / connection errors are bounded-retried (3 attempts, short backoff);
    a 4xx/5xx or a stream `error` event is raised immediately (retrying won't help). A search
    call that does not finish cleanly (server loop paused, or the answer came back empty) is
    re-run ONCE without search rather than returning half an answer. On the final failure the
    exception propagates so the caller's existing `except` reports it.
    """
    from src.core.config import get_settings
    _ant_key = get_settings().raw.get("anthropic", {}).get("api_key", "")
    prof_name = profile or SCREENER_AI_PROFILE
    prof = SCREENER_AI_PROFILES[prof_name]
    use_search = bool(web_search and prof.get("web_search"))
    headers = {
        "Content-Type": "application/json",
        "x-api-key": _ant_key,
        "anthropic-version": "2023-06-01",
    }
    payload = {
        "model": prof["model"],
        "max_tokens": max(max_tokens, prof.get("min_max_tokens", 0)),
        "stream": True,
        "messages": [{"role": "user", "content": prompt}],
    }
    if prof.get("effort"):
        payload["output_config"] = {"effort": prof["effort"]}
    if prof.get("fallbacks"):
        payload["fallbacks"] = "default"
        headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
    if use_search:
        payload["tools"] = [{"type": "web_search_20260209", "name": "web_search",
                             "max_uses": prof.get("web_search_max_uses", 8)}]
        payload["messages"] = [{"role": "user", "content": prompt + _WEB_SEARCH_HINT.format(
            today=datetime.utcnow().strftime("%Y-%m-%d"))}]
    read_timeout = prof.get("read_timeout", 60)
    _started = time.time()
    last_err: Exception | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(5 * attempt)  # 5s, 10s backoff
            print(f"  ↻ {label}: retry {attempt}/2 after {type(last_err).__name__}")
        try:
            parts: list[str] = []
            stop_reason = None
            served_by = prof["model"]
            usage: dict = {}
            searches = 0
            with requests.post(
                "https://api.anthropic.com/v1/messages",
                headers=headers, json=payload, stream=True,
                timeout=(10, read_timeout),  # (connect, per-chunk read) — resets on every SSE chunk
            ) as resp:
                if resp.status_code >= 400:
                    # Surface the API's own message — a bare "400 Client Error" hides which
                    # field it objected to.
                    raise requests.HTTPError(
                        f"{resp.status_code} from Anthropic ({label}, {prof['model']}): {resp.text[:500]}",
                        response=resp)
                for raw in resp.iter_lines(decode_unicode=True):
                    if not raw or not raw.startswith("data:"):
                        continue
                    chunk = raw[len("data:"):].strip()
                    if chunk == "[DONE]":
                        break
                    try:
                        ev = json.loads(chunk)
                    except Exception:
                        continue
                    etype = ev.get("type")
                    if etype == "message_start":
                        msg = ev.get("message") or {}
                        served_by = msg.get("model") or served_by
                        usage.update(msg.get("usage") or {})
                    elif etype == "content_block_start":
                        btype = (ev.get("content_block") or {}).get("type") or ""
                        if btype == "server_tool_use":
                            searches += 1
                        if btype == "server_tool_use" or btype.endswith("_tool_result"):
                            parts = []  # text written before a search is narration, not the answer
                    elif etype == "content_block_delta":
                        delta = ev.get("delta") or {}
                        if delta.get("type") == "text_delta":
                            parts.append(delta.get("text", ""))
                    elif etype == "message_delta":
                        stop_reason = (ev.get("delta") or {}).get("stop_reason") or stop_reason
                        usage.update(ev.get("usage") or {})
                    elif etype == "error":
                        raise RuntimeError(f"anthropic stream error: {ev.get('error')}")
                    elif etype == "message_stop":
                        break
            text = "".join(parts)
            LAST_AI_CALL.clear()
            LAST_AI_CALL.update({
                "label": label, "profile": prof_name, "model": served_by, "web_search": use_search,
                "searches": searches, "stop_reason": stop_reason,
                "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                "seconds": round(time.time() - _started, 1)})
            if stop_reason == "refusal":
                # Declined by a safety classifier (and by the fallback too, if one ran). There is
                # no answer to parse — say so instead of handing the caller an empty string.
                raise RuntimeError(f"{label}: request declined by the model's safety classifier "
                                   f"(served by {served_by})")
            if use_search and (stop_reason == "pause_turn" or not text.strip()):
                print(f"  ⚠️  {label}: web-search call did not finish cleanly "
                      f"(stop_reason={stop_reason}, {searches} searches) — re-running without search")
                return _anthropic_messages_once(prompt, max_tokens, label, web_search=False, profile=prof_name)
            # A max_tokens stop truncates the JSON mid-string → the caller's json.loads fails with a
            # cryptic "Unterminated string". Surface it plainly so the fix (raise max_tokens) is obvious.
            if stop_reason == "max_tokens":
                print(f"  ⚠️  {label}: response hit max_tokens ({payload['max_tokens']}) — output truncated; "
                      f"raise max_tokens for this call")
            if served_by != prof["model"]:
                print(f"  ℹ️  {label}: served by fallback model {served_by} (not {prof['model']})")
            return text
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_err = e  # transient — back off and retry
    raise last_err  # exhausted retries; surface to the caller's ❌ path


def _loads_json_array_salvage(text: str) -> list:
    """Parse a JSON array, salvaging the complete leading elements if the array was
    truncated mid-element. The breakthrough scan asks for ~30 candidates each with
    multi-year rationale and can exceed even a large max_tokens, cutting off the final
    object — which fails a strict json.loads and loses every candidate. Candidate objects
    are flat (string fields only), so the last complete top-level '}' is an element
    boundary: close the array there and parse. Returns [] only if nothing parses."""
    text = text.strip()
    try:
        v = json.loads(text)
        return v if isinstance(v, list) else []
    except Exception:
        pass
    start = text.find("[")
    if start == -1:
        return []
    end = len(text)
    while True:
        cut = text.rfind("}", start, end)
        if cut == -1:
            return []
        try:
            v = json.loads(text[start:cut + 1].rstrip().rstrip(",") + "]")
            if isinstance(v, list):
                return v
        except Exception:
            pass
        end = cut  # walk back to the previous element boundary


def _get_breakthrough_candidates() -> list[dict]:
    try:
        # ~30 candidates each with multi-year rationale run well past 8000 output tokens (that cap
        # truncated the JSON and failed the scan even when it didn't time out). Streaming means a
        # larger cap costs nothing on latency, so give real headroom; the salvage parse below then
        # tolerates any residual truncation in an unusually verbose month.
        text = _anthropic_messages(
            _build_breakthrough_prompt(), max_tokens=24000, label="breakthrough scan",
            web_search=True,  # the call that must be able to see recent listings
        ).strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        candidates = _loads_json_array_salvage(text)
        if not candidates:
            print("  ❌ Breakthrough scan: no parseable candidates in response")
            return []
        # Collapse share-class aliases (e.g. GOOGL -> GOOG) so a megacap can't slip back in
        # under a second ticker.
        for c in candidates:
            if isinstance(c, dict) and c.get("symbol"):
                c["symbol"] = canonical_symbol(c["symbol"])
        print(f"  ✅ Claude returned {len(candidates)} breakthrough candidates")
        return candidates
    except Exception as e:
        print(f"  ❌ Breakthrough scan failed: {e}")
        return []


# ─────────────────────────────────────────────────────────────────────────
# DURABILITY PICKS — scarce-human-labour businesses inside the growth tier
# ─────────────────────────────────────────────────────────────────────────
# Rain, 2026-10-24. The growth tier keeps its 60 names and 65% weight; five of the sixty slots are
# guaranteed to the names whose product is human work that AI and robots will not do in 10-15
# years, that few people are willing or able to do, and where the COMPANY sets the price or owns
# the asset (Cintas, WM, Welltower, HCA, APi type). Three pieces, all best-effort — a failure in any
# of them leaves the growth tier exactly as it was:
#   1. discovery  — one AI call with web search proposes such names that are not yet in any pool;
#                   each is scored normally, must pass the DURABLE gate (quality >= 50, durable
#                   growth >= 3%, cap >= $5B), and is persisted to discovered_pool["growth"] so it is
#                   a normal candidate from then on;
#   2. the index  — one rubric prompt, 40 names per batch, scores every durable-gate-passing growth
#                   candidate 0-100; cached in config/durability_index.yaml so a failed call keeps
#                   last month's scores;
#   3. protection — after the ordinary top-60 by growth score, the top five by durability are put in
#                   (if not already there), displacing the lowest-scored ordinary members.
# Why these exclusions are in the prompts: scarce labour pays shareholders only when the company
# sets the price — Boyd Group (collision repair, insurers set the rate) lost half its value in the
# three years the thesis "worked"; and the trades contractors of the AI build-out (Quanta, EMCOR
# class) fell 20-37% with the semis in October 2026 — the book already carries that correlation.

DURABILITY_INDEX_PATH = Path("config/durability_index.yaml")

_DURABILITY_THESIS = """THE THESIS (what a "durability" business is):
- Its product is HUMAN WORK that AI and robots will not be able to do, unsupervised, in the next
  10-15 years: unstructured physical environments (old buildings, crawl spaces, sewers, patient
  beds, roadsides, landfills), licensed trades where a human must sign off, hands-on care.
- Few people are willing or able to do that work (dirty, dangerous, licensed, demographic cliff),
  so the labour gets scarcer while demand holds or grows.
- The COMPANY captures the scarcity: it sets the price (recurring contracts with escalators,
  code-mandated inspections, emergency work, exclusive franchises) or owns the scarce asset the
  labour works on (landfills, hospitals, senior housing, rights of way, installed bases).
- It makes very good money in either world: if AI succeeds greatly, and if AI stalls.

HARD EXCLUSIONS (score these 0-20 or do not propose them):
- Pass-through labour where a THIRD PARTY sets the price: staffing agencies, collision/auto repair
  paid by insurers, childcare, restaurants, contract catering with thin margins.
- Contractors whose backlog is the AI data-centre / grid build-out (electrical, mechanical, power
  infrastructure EPCs) — they trade as AI capex, which this portfolio already holds in size.
- Information/software businesses whose moat is data or analysis AI can do (ratings, indices,
  tax/legal software, media). Those may be fine growth names; they are not durability names.
- Businesses that are merely "defensive" (staples, utilities, tobacco) without the scarce-labour
  element."""

_DURABILITY_RUBRIC = """SCORE 0-100 as the sum of five parts (be strict; a typical S&P name scores 20-40):
  irreplaceable_work  0-30: how much of revenue is human work AI/robots cannot do in 10-15 years
  scarce_workers      0-20: how scarce the willing/able workforce is and how fast it tightens
  price_setter        0-25: does the company set the price or own the asset (vs a payer/insurer)
  recurrence          0-15: recurring, contracted, regulated or emergency demand (vs cyclical/project)
  two_worlds          0-10: earns well whether AI succeeds or stalls (not an AI-capex proxy)
Subtract up to 30 if any HARD EXCLUSION applies."""


def _build_durability_discovery_prompt(excluded_symbols: list[str], incumbents: list[str]) -> str:
    excl = ", ".join(sorted(set(excluded_symbols)))[:12000]
    inc = ", ".join(incumbents) if incumbents else "(none yet)"
    return f"""You are screening for a long-term compounding equity portfolio (10-15 year horizon).

{_DURABILITY_THESIS}

TASK: propose up to 15 LISTED companies that fit the thesis and are NOT in the list below. Prefer
large, established franchises (market cap above USD 5 billion) with a history of pricing power;
include non-US listings where they are the best fit. Current incumbents in this role (for context,
do not repeat them): {inc}

ALREADY CONSIDERED — do not propose any of these: {excl}

Return ONLY a JSON array, no markdown. One object per company:
{{"symbol": "<ticker as listed on its primary exchange, share class with a space, e.g. BRK B>",
  "exchange": "<IBKR exchange code: SMART for US, LSE, SBF, IBIS, AEB, EBS, SFB, TSE, ASX, SEHK, TSEJ>",
  "currency": "<ISO>", "name": "<company>", "market_cap_usd": <number>,
  "labour_moat": "<one line: the human work and why machines will not do it>",
  "price_setter": "<one line: how the company captures the scarcity>",
  "thesis": "<two sentences>"}}"""


def _get_durability_candidates(excluded_symbols: list[str], incumbents: list[str]) -> list[dict]:
    """Discovery call. Returns [] on any failure — discovery is optional; the index and the
    protection still run on the names already in the pools."""
    try:
        text = _anthropic_messages(
            _build_durability_discovery_prompt(excluded_symbols, incumbents),
            max_tokens=8000, label="durability discovery", web_search=True).strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        cands = _loads_json_array_salvage(text)
        out = []
        for c in cands:
            if isinstance(c, dict) and c.get("symbol"):
                c["symbol"] = canonical_symbol(str(c["symbol"]).strip())
                out.append(c)
        print(f"  ✅ Durability discovery: {len(out)} proposals")
        return out
    except Exception as e:
        print(f"  ❌ Durability discovery failed: {e}")
        log.warning("durability_discovery_failed", error=str(e))
        return []


def _build_durability_index_prompt(batch: list[dict], previous_picks: list[str]) -> str:
    prev = ", ".join(previous_picks) if previous_picks else "(none)"
    return f"""You are scoring companies for a long-term compounding equity portfolio.

{_DURABILITY_THESIS}

{_DURABILITY_RUBRIC}

Consistency: last month's top picks were {prev}. Score the same company the same way unless the
facts changed; the scores are compared across months.

Return ONLY a JSON object, no markdown: {{"<symbol>": {{"score": <0-100 integer>, "note": "<one line>"}}, ...}}
Every symbol in the input must appear in the output.

Companies (symbol, name, sector, exchange, durable revenue growth %/yr, quality 0-100, market cap USD bn):
{json.dumps(batch, indent=1)}"""


def _load_durability_cache(path: Path = None) -> dict:
    path = path or DURABILITY_INDEX_PATH
    try:
        if path.exists():
            data = yaml.safe_load(path.read_text()) or {}
            return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning("durability_cache_unreadable", path=str(path), error=str(e))
    return {}


def _assess_durability_index(candidates: list, previous_picks: list[str],
                             path: Path = None) -> tuple[dict, int]:
    """Score `candidates` (StockScore) 0-100 on the durability rubric, 40 per call. Returns
    ({symbol: {"score", "note"}}, failed_batches). A symbol whose batch failed keeps its cached
    score from the last run (if any) so one bad call does not reshuffle the picks."""
    path = path or DURABILITY_INDEX_PATH
    cached = (_load_durability_cache(path).get("scores") or {})
    result: dict = {}
    failed = 0
    batch_size = 40
    for i in range(0, len(candidates), batch_size):
        batch = candidates[i:i + batch_size]
        payload = [{"symbol": s.symbol, "name": s.name or s.symbol, "sector": s.sector or "",
                    "exchange": s.exchange, "durable_growth_pct": (None if s.durable_growth_pct is None
                                                                 else round(s.durable_growth_pct, 1)),
                    "quality": round(s.quality_pillar or 0.0),
                    "market_cap_usd_bn": round((s.market_cap or 0) / 1e9, 1)} for s in batch]
        try:
            text = _anthropic_messages(_build_durability_index_prompt(payload, previous_picks),
                                       max_tokens=6000, label="durability index").strip()
            if text.startswith("```"):
                text = text.split("```")[1]
                if text.startswith("json"):
                    text = text[4:]
            data = json.loads(text.strip())
            if not isinstance(data, dict):
                raise ValueError("index answer is not a JSON object")
            for s in batch:
                v = data.get(s.symbol)
                if isinstance(v, dict) and isinstance(v.get("score"), (int, float)):
                    result[s.symbol] = {"score": float(max(0.0, min(100.0, v["score"]))),
                                        "note": str(v.get("note") or "")[:200]}
                elif isinstance(v, (int, float)):
                    result[s.symbol] = {"score": float(max(0.0, min(100.0, v))), "note": ""}
                elif s.symbol in cached:
                    result[s.symbol] = dict(cached[s.symbol])
            log.info("durability_index_batch_done", batch=i // batch_size + 1, scored=len(batch))
        except Exception as e:
            failed += 1
            log.warning("durability_index_batch_failed", batch=i // batch_size + 1, error=str(e))
            for s in batch:
                if s.symbol in cached:
                    result[s.symbol] = dict(cached[s.symbol])
    return result, failed


def _write_durability_cache(scores: dict, picks: list[str], path: Path = None) -> None:
    path = path or DURABILITY_INDEX_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        header = ("# Durability index — auto-generated monthly by the screener (tools/screen_universe.py)\n"
                  "# 0-100: scarce-human-labour business the company can price. The top 5 are the\n"
                  "# growth tier's protected 'durability picks'. DO NOT edit manually.\n\n")
        body = {"as_of": datetime.now().strftime("%Y-%m-%d %H:%M"), "picks": list(picks),
                "scores": {k: {"score": round(v.get("score", 0.0), 1), "note": v.get("note", "")}
                           for k, v in sorted(scores.items())}}
        path.write_text(header + yaml.safe_dump(body, sort_keys=False, allow_unicode=True))
    except Exception as e:
        log.warning("durability_cache_write_failed", path=str(path), error=str(e))


def apply_durability_protection(selected_growth: list, eligible: list, growth_count: int,
                                protect_count: int) -> tuple[list, list, list]:
    """Pure. Guarantee the top `protect_count` of `eligible` (by durability_score, ties by
    portfolio_score) a place in the growth tier. Returns (new_selected_growth, picks, displaced).

    A pick already inside the top-`growth_count` keeps its place and displaces nobody. A pick from
    outside is added and the lowest-scored NON-pick member leaves, so the tier never exceeds
    `growth_count`. An under-filled tier just gains the picks. Every pick is tagged
    `durability_pick=True`; nothing else on any StockScore is changed."""
    for s in selected_growth:
        s.durability_pick = False
    scored = [s for s in eligible if s.durability_score is not None]
    scored.sort(key=lambda s: (-(s.durability_score or 0.0), -(s.portfolio_score or 0.0), s.symbol))
    picks = scored[:max(0, int(protect_count))]
    selected = list(selected_growth)
    have = {s.symbol for s in selected}
    for p in picks:
        p.durability_pick = True
        p.tier = "growth"
        if p.symbol not in have:
            selected.append(p)
            have.add(p.symbol)
    displaced = []
    pick_syms = {p.symbol for p in picks}
    while len(selected) > growth_count:
        victims = [s for s in selected if s.symbol not in pick_syms]
        if not victims:
            break
        v = min(victims, key=lambda s: ((s.portfolio_score or 0.0), s.symbol))
        selected.remove(v)
        displaced.append(v)
    selected.sort(key=lambda s: -(s.portfolio_score or 0.0))
    return selected, picks, displaced


def apply_permanent_members(selected_growth: list, members: list, growth_count: int) -> tuple[list, list]:
    """Pure. Every scored permanent member (src/portfolio/permanent.py) is IN the growth tier,
    carried on the durability-pick rail. Returns (new_selected_growth, displaced).

    Runs AFTER apply_durability_protection (which resets durability_pick on the selection). A
    member already inside keeps its place; one from outside is added and the lowest-scored member
    that is neither a durability pick nor permanent leaves, so the tier never exceeds
    `growth_count`. A member bypasses the growth gate, the durable gate and the size floor — that
    is what "permanent" means; the ordinary members still compete on merit for the other slots."""
    selected = list(selected_growth)
    have = {s.symbol for s in selected}
    for m in members:
        m.permanent_member = True
        m.durability_pick = True
        m.tier = "growth"
        if m.symbol not in have:
            selected.append(m)
            have.add(m.symbol)
    protected = {s.symbol for s in selected if getattr(s, "durability_pick", False)}
    displaced = []
    while len(selected) > growth_count:
        victims = [s for s in selected if s.symbol not in protected]
        if not victims:
            break
        v = min(victims, key=lambda s: ((s.portfolio_score or 0.0), s.symbol))
        selected.remove(v)
        displaced.append(v)
    selected.sort(key=lambda s: -(s.portfolio_score or 0.0))
    return selected, displaced


# ─────────────────────────────────────────────────────────────────────────
# AUGMENTATION SWAP PROPOSALS (Commit J+K — building blocks, no callers yet)
# ─────────────────────────────────────────────────────────────────────────
# Two functions that ask Claude for high-conviction company names that
# would score above the rank-60 (or rank-15 for dividend) cutoff. Used by
# the monthly augmentation pipeline (Commit L) to refresh the watchlist
# with discovered names that score better than current weakest members.

_AUGMENTATION_RUBRIC_SUMMARY = """RUBRIC (composite is weighted 25/25/20/15/15):
- revenue_durability: DURABLE revenue growth = mean of the multi-year compound rate and
  trailing-12-month growth, capped at 1.5x the weaker of the two (0%->0, 10%->50, 20%->85, 30%+->100)
- compounding_quality: 5yr ROIC sustained (Buffett-style compounder)
- operating_leverage: margin level + trend + growth × profitability
- innovation_investment: R&D vs sector peers + R&D growth trend
- capital_efficiency: FCF trend + share dilution + goodwill stability
STRUCTURAL CAP: score floored at 30 if 3+ years negative net income AND
3+ years negative FCF in the 5-year window."""


def _format_score_table_for_prompt(scores: list, max_rows: int = 60) -> str:
    """Format a list of StockScore objects as a compact prompt table.
    Shows: rank, symbol, composite, then 5 sub-scores."""
    lines = ["  rank symbol     composite  rev cmp op rd cap"]
    for i, s in enumerate(scores[:max_rows], 1):
        # Sub-scores stored on StockScore by _score_stock (Commit O)
        rev = getattr(s, "sub_revenue_durability", 0) or 0
        cmp_ = getattr(s, "sub_compounding_quality", 0) or 0
        op = getattr(s, "sub_operating_leverage", 0) or 0
        rd = getattr(s, "sub_innovation_investment", 0) or 0
        cap = getattr(s, "sub_capital_efficiency", 0) or 0
        composite = s.forward_growth_score or 0
        lines.append(
            f"  {i:3d}. {s.symbol:8s}  {composite:6.1f}    {rev:3.0f} {cmp_:3.0f} {op:3.0f} {rd:3.0f} {cap:3.0f}"
        )
    return "\n".join(lines)


def _build_growth_augmentation_prompt(
    top_60: list,
    ranks_61_to_120: list,
    cutoff_score: float,
    exclusion_set: set,
) -> str:
    """Build the augmentation prompt for growth tier."""
    excluded_full = alias_expand(exclusion_set)
    excluded_str = ", ".join(sorted(excluded_full)) if excluded_full else "(none)"

    return f"""You're evaluating long-term compounder candidates for a curated watchlist.

CURRENT TOP-60 GROWTH (sub-scores: rev=revenue_durability, cmp=compounding_quality,
op=operating_leverage, rd=innovation_investment, cap=capital_efficiency):
{_format_score_table_for_prompt(top_60, max_rows=60)}

NAMES JUST BELOW (rank 61-120, for context — these are the names your proposals
would compete against if any of them entered the universe):
{_format_score_table_for_prompt(ranks_61_to_120, max_rows=60)}

EXCLUDED — already in our universe, do NOT propose:
{excluded_str}

{_AUGMENTATION_RUBRIC_SUMMARY}

ENTRY GATE — BOTH must hold or the proposal is rejected regardless of its score:
- GROWTH: durable revenue growth of at least {growth_gate.GROWTH_FLOOR_PCT:.0f}% a year — compounding at that
  pace over the last four years AND still growing at that pace over the last twelve months.
  A high-quality business that has stopped growing does NOT qualify.
- QUALITY: the average of cmp/op/rd/cap (weights 25/20/15/15) of at least {growth_gate.QUALITY_FLOOR:.0f}.
  A fast grower without returns on capital does NOT qualify.

YOUR TASK:
Propose 5-10 high-conviction company names that pass the entry gate and would likely score
ABOVE {cutoff_score:.1f} (our current cutoff; 0.0 means the tier has free slots and passing
the gate is enough) under this rubric. We are SHORT of names that have both pillars — that
is what to look for. Focus on:
- Revenue compounding at 10%+ a year with no recent deceleration
- Sustained high ROIC (15%+ over 5 years)
- Profitable AND growing (positive operating margin, expanding)
- Smart capital allocation (low share dilution, no goodwill bloat from M&A)
- Investing in innovation (R&D appropriate to sector)

Avoid:
- Mega-caps already in our universe (see EXCLUDED list)
- Speculative/unprofitable names (those belong to breakthrough tier, not growth)
- Names you're not confident actually exist with the ticker you provide

EXCHANGE/CURRENCY MAPPING:
The OUTPUT FORMAT below shows defaults "exchange": "SMART", "currency": "USD"
which ONLY work for US stocks. For non-US names, provide the correct IBKR
exchange code AND matching currency, or scoring will fail (we have seen this
fail on FP/TotalEnergies before). Use these conventions:

  Market               IBKR exchange    Currency
  US                   SMART            USD
  Canada               SMART            CAD
  UK (LSE)             LSE              GBP
  France (CAC 40)      SBF              EUR
  Germany (DAX)        IBIS             EUR
  Netherlands (AEX)    AEB              EUR
  Switzerland (SIX)    EBS              CHF
  Italy (FTSE MIB)     BVME             EUR
  Spain                BM               EUR
  Belgium              ENEXT.BE         EUR
  Ireland              SMART            EUR
  Austria              VSE              EUR
  Sweden               SFB              SEK
  Denmark              CPH              DKK
  Finland              HEX              EUR
  Norway               OSE              NOK
  Japan                TSEJ             JPY
  Hong Kong            SEHK             HKD
  Singapore            SGX              SGD
  Korea                KRX              KRW
  Australia            ASX              AUD

TICKER CONVENTIONS: use the IBKR symbol for each stock, which may differ
from common-knowledge tickers. Nordic share classes take a DOT (NOVO.B,
ATCO.A, VOLV.B). Hong Kong tickers have NO leading zeros (700, not 0700).
Brazil and Indonesia are not available locally: propose such a company only
through its US listing (SMART/USD). Examples: TotalEnergies is TTE (not FP),
LVMH is MC (not LVMUY), ASML is ASML on AEB (not ASML.AS). When in doubt,
verify the modern IBKR ticker for that local exchange. If you propose an
ADR (NYSE-listed foreign stock with US trading), use SMART/USD as for any
US name.

OUTPUT FORMAT — strict JSON array, no other text, no markdown fencing:
[
  {{"symbol": "ABC", "exchange": "SMART", "currency": "USD", "region": "US",
    "thesis": "2-3 sentence thesis grounded in the 5 components — explain why this would beat {cutoff_score:.1f}"}},
  ...
]"""


def _build_dividend_augmentation_prompt(
    top_15: list,
    ranks_16_to_45: list,
    cutoff_score: float,
    exclusion_set: set,
) -> str:
    """Build the augmentation prompt for dividend tier.
    Different rubric — dividend uses dividend_total_return_score, not forward_growth_score."""
    excluded_full = alias_expand(exclusion_set)
    excluded_str = ", ".join(sorted(excluded_full)) if excluded_full else "(none)"

    def fmt_div(scores, max_rows):
        lines = ["  rank symbol     div_score  yield  cagr  payout"]
        for i, s in enumerate(scores[:max_rows], 1):
            score = s.dividend_total_return_score or 0
            yld = s.dividend_yield or 0
            cagr = getattr(s, "_dividend_cagr_5yr", None) or 0
            payout = getattr(s, "_payout_ratio", None) or 0
            lines.append(
                f"  {i:3d}. {s.symbol:8s}  {score:6.1f}    {yld:5.2f}% {cagr:5.1f}% {payout:5.1f}%"
            )
        return "\n".join(lines)

    return f"""You're evaluating dividend-paying companies for a curated 10-year total return watchlist.

CURRENT TOP-15 DIVIDEND:
{fmt_div(top_15, 15)}

NAMES JUST BELOW (rank 16-45, for context):
{fmt_div(ranks_16_to_45, 30)}

EXCLUDED — already in our universe, do NOT propose:
{excluded_str}

DIVIDEND RUBRIC: Total return = dividends received + price appreciation.
Components scored 0-100, weighted: 35% dividend CAGR (the most important factor
for 10yr return), 25% current yield (sweet spot 2.5-6%, above 8% is yield-trap
territory), 20% payout sustainability (below 70% is healthy), 20% revenue+FCF
trend as price appreciation proxy.

YOUR TASK:
Propose 5-10 high-conviction dividend names that would likely score ABOVE {cutoff_score:.1f}
(our current rank-15 cutoff). Focus on:
- Strong dividend CAGR (8%+ over 5 years preferred — beats inflation + grows wealth)
- Sustainable payout (below 70% of earnings, room to keep growing)
- Yield in the 2.5-6% sweet spot (avoid yield traps above 8%)
- Stable or growing revenue (not declining businesses with high yields)
- Geographic diversity welcome (LSE, Nordic, Asian dividend payers)

Avoid:
- Names already in our universe (see EXCLUDED)
- Yield traps (>8% yield with declining revenue/earnings)
- Recent dividend cutters

EXCHANGE/CURRENCY MAPPING:
The OUTPUT FORMAT below shows defaults "exchange": "SMART", "currency": "USD"
which ONLY work for US stocks. For non-US names, provide the correct IBKR
exchange code AND matching currency, or scoring will fail (we have seen this
fail on FP/TotalEnergies before). Use these conventions:

  Market               IBKR exchange    Currency
  US                   SMART            USD
  Canada               SMART            CAD
  UK (LSE)             LSE              GBP
  France (CAC 40)      SBF              EUR
  Germany (DAX)        IBIS             EUR
  Netherlands (AEX)    AEB              EUR
  Switzerland (SIX)    EBS              CHF
  Italy (FTSE MIB)     BVME             EUR
  Spain                BM               EUR
  Belgium              ENEXT.BE         EUR
  Ireland              SMART            EUR
  Austria              VSE              EUR
  Sweden               SFB              SEK
  Denmark              CPH              DKK
  Finland              HEX              EUR
  Norway               OSE              NOK
  Japan                TSEJ             JPY
  Hong Kong            SEHK             HKD
  Singapore            SGX              SGD
  Korea                KRX              KRW
  Australia            ASX              AUD

TICKER CONVENTIONS: use the IBKR symbol for each stock, which may differ
from common-knowledge tickers. Nordic share classes take a DOT (NOVO.B,
ATCO.A, VOLV.B). Hong Kong tickers have NO leading zeros (700, not 0700).
Brazil and Indonesia are not available locally: propose such a company only
through its US listing (SMART/USD). Examples: TotalEnergies is TTE (not FP),
LVMH is MC (not LVMUY), ASML is ASML on AEB (not ASML.AS). When in doubt,
verify the modern IBKR ticker for that local exchange. If you propose an
ADR (NYSE-listed foreign stock with US trading), use SMART/USD as for any
US name.

OUTPUT FORMAT — strict JSON array, no other text, no markdown fencing:
[
  {{"symbol": "ABC", "exchange": "SMART", "currency": "USD", "region": "US_DIV",
    "thesis": "2-3 sentence thesis: dividend CAGR, sustainability, yield context"}},
  ...
]"""


def _call_claude_for_swaps(prompt: str, label: str) -> list[dict]:
    """Shared helper: send prompt to Claude, parse JSON array, return list of dicts.
    Empty list on failure. Matches _get_breakthrough_candidates pattern."""
    try:
        text = _anthropic_messages(
            prompt, max_tokens=4000, label=label,  # smaller than breakthrough — only 5-10 names
            web_search=True,  # proposing NEW names that must pass gates on current figures
        ).strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        proposals = json.loads(text.strip())
        if not isinstance(proposals, list):
            print(f"  ❌ {label} swap proposals: response was not a JSON array")
            return []
        # Collapse share-class aliases (e.g. GOOGL -> GOOG) at the moment Claude's names enter
        # the pipeline, so the augmentation can't reintroduce a duplicate of a name we already
        # hold under a different ticker. Downstream dedup then drops it as already-present.
        for p in proposals:
            if isinstance(p, dict) and p.get("symbol"):
                p["symbol"] = canonical_symbol(p["symbol"])
        print(f"  ✅ Claude returned {len(proposals)} {label} swap proposals")
        return proposals
    except Exception as e:
        print(f"  ❌ {label} swap proposals failed: {e}")
        return []


def _get_growth_swaps(
    top_60: list,
    ranks_61_to_120: list,
    cutoff_score: float,
    exclusion_set: set,
) -> list[dict]:
    """Ask Claude for 5-10 growth-tier swap candidates that would beat the rank-60 cutoff."""
    prompt = _build_growth_augmentation_prompt(top_60, ranks_61_to_120, cutoff_score, exclusion_set)
    return _call_claude_for_swaps(prompt, "growth")


def _get_dividend_swaps(
    top_15: list,
    ranks_16_to_45: list,
    cutoff_score: float,
    exclusion_set: set,
) -> list[dict]:
    """Ask Claude for 5-10 dividend-tier swap candidates that would beat the rank-15 cutoff."""
    prompt = _build_dividend_augmentation_prompt(top_15, ranks_16_to_45, cutoff_score, exclusion_set)
    return _call_claude_for_swaps(prompt, "dividend")


# ─────────────────────────────────────────────────────────────────────────
# BREAKTHROUGH HISTORY (May 10 — Step B persistence; eviction stubbed)
# ─────────────────────────────────────────────────────────────────────────
# Tracks names that pass _check_breakthrough_eligibility across runs.
# Each entry: appearance_count + first_seen + last_seen (calendar-month YYYY-MM).
# Stored as the `breakthrough:` key in tools/discovered_pool.yaml alongside
# growth/dividend (which augmentation populates).
#
# Insert/update logic (this commit): on each eligible breakthrough candidate,
#   - new symbol → insert with count=1, first_seen=last_seen=current_month
#   - existing symbol → bump count, update last_seen, refresh thesis_latest
#
# Eviction logic (TODO — next session):
#   protect last 6 calendar months; beyond window, drop lowest count first,
#   tiebreak by oldest last_seen, until pool <= 75. Pool may exceed 75
#   transiently when all names are within protection window.
BREAKTHROUGH_HISTORY_CAP = 75


def _persist_breakthrough_appearance(
    symbol: str,
    exchange: str,
    currency: str,
    name: str,
    megatrend: str,
    thesis: str,
    run_date,
) -> bool:
    """
    Insert-or-update a breakthrough name into discovered_pool.yaml.

    Calendar-month bucketing: first_seen / last_seen are YYYY-MM strings.
    Multiple manual runs in the same calendar month do NOT bump the count —
    a name appearing in 3 runs in May counts as 1 May appearance.

    Atomic write via .tmp + os.replace (matches _persist_augmentation_acceptances).
    Returns True on success, False on any error (logged but not raised —
    breakthrough persistence is best-effort, scan should still complete).
    """
    import os
    import yaml

    yaml_path = os.path.join(os.path.dirname(__file__), "discovered_pool.yaml")
    tmp_path = yaml_path + ".tmp"

    # Calendar-month bucket: format run_date as YYYY-MM
    # ISO timestamp: full run_date as ISO 8601 string — identifies the exact run
    try:
        if hasattr(run_date, "strftime"):
            run_month = run_date.strftime("%Y-%m")
            run_iso = run_date.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            # Defensive — if run_date is a string, take first 7 chars (YYYY-MM)
            run_month = str(run_date)[:7]
            run_iso = str(run_date)[:19]
    except Exception as e:
        print(f"  ⚠ breakthrough persist: bad run_date {run_date!r}: {e}")
        return False

    try:
        if os.path.exists(yaml_path):
            with open(yaml_path) as f:
                existing = yaml.safe_load(f) or {}
        else:
            existing = {}

        if "breakthrough" not in existing or existing["breakthrough"] is None:
            existing["breakthrough"] = []
        elif not isinstance(existing["breakthrough"], list):
            print(f"  ⚠ discovered_pool.yaml[breakthrough] was not a list, resetting")
            existing["breakthrough"] = []

        # Find existing entry by symbol
        match = None
        for entry in existing["breakthrough"]:
            if entry.get("symbol") == symbol:
                match = entry
                break

        if match is None:
            # New name — insert
            existing["breakthrough"].append({
                "symbol": symbol,
                "exchange": exchange,
                "currency": currency,
                "name": name,
                "megatrend": megatrend,
                "thesis_latest": (thesis or "")[:400],
                "first_seen": run_month,
                "last_seen": run_month,
                "last_run_at": run_iso,
                "appearance_count": 1,
            })
            print(f"  📒  breakthrough_history: NEW {symbol} ({run_month})")
        else:
            # Existing — only bump if this is a different month than last_seen
            if match.get("last_seen") != run_month:
                match["appearance_count"] = (match.get("appearance_count") or 0) + 1
                match["last_seen"] = run_month
                print(f"  📒  breakthrough_history: BUMP {symbol} count={match['appearance_count']} ({run_month})")
            else:
                # Same month, already counted — just refresh thesis & metadata
                pass
            # Always refresh thesis and run-cursor to latest version
            match["thesis_latest"] = (thesis or match.get("thesis_latest", ""))[:400]
            match["megatrend"] = megatrend or match.get("megatrend", "")
            match["name"] = name or match.get("name", symbol)
            match["last_run_at"] = run_iso

        with open(tmp_path, "w") as f:
            yaml.safe_dump(existing, f, sort_keys=False, default_flow_style=False)
        os.replace(tmp_path, yaml_path)
        return True

    except Exception as e:
        print(f"  ❌  breakthrough_history persist failed for {symbol}: {type(e).__name__}: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


def _evict_breakthrough_overflow() -> bool:
    """
    Trim discovered_pool.yaml[breakthrough] when it exceeds BREAKTHROUGH_HISTORY_CAP,
    while protecting names within a 6-calendar-month recency window.

    Locked design (Sunday 2026-05-10):
    - Protection window: last 6 calendar months of last_seen, inclusive of the
      current month. Names within window are NEVER evicted.
    - Beyond the window, sort eviction-eligible names by:
        (appearance_count ASC, last_seen ASC)
      and remove from the front until len(pool) <= BREAKTHROUGH_HISTORY_CAP.
    - If all names are within protection window and pool > cap, allow transient
      overflow — recency dominates strict cap.

    Atomic write via .tmp + os.replace, mirroring _persist_breakthrough_appearance.

    Returns True on success or no-op, False on any error (logged but not raised —
    eviction is best-effort, scan should still complete).
    """
    import os
    from datetime import date
    import yaml

    yaml_path = os.path.join(os.path.dirname(__file__), "discovered_pool.yaml")
    tmp_path = yaml_path + ".tmp"

    if not os.path.exists(yaml_path):
        return True  # nothing to evict

    try:
        with open(yaml_path) as f:
            existing = yaml.safe_load(f) or {}

        pool = existing.get("breakthrough") or []
        if not isinstance(pool, list):
            print(f"  ⚠  breakthrough_history evict: pool not a list, skipping")
            return False

        if len(pool) <= BREAKTHROUGH_HISTORY_CAP:
            return True  # no-op, under cap

        # Build protection-window cutoff: 6 calendar months back from today,
        # inclusive of current month. E.g. today=2026-05-XX → cutoff=2025-12.
        # A name with last_seen >= cutoff is protected.
        today = date.today()
        # Compute year/month 6 months ago (5 months back from current month = window
        # of 6 calendar months total, current month inclusive).
        cutoff_total_months = today.year * 12 + (today.month - 1) - 5
        cutoff_year = cutoff_total_months // 12
        cutoff_month = (cutoff_total_months % 12) + 1
        cutoff_yyyymm = f"{cutoff_year:04d}-{cutoff_month:02d}"

        protected = []
        evictable = []
        for entry in pool:
            ls = (entry.get("last_seen") or "")[:7]
            if ls >= cutoff_yyyymm:
                protected.append(entry)
            else:
                evictable.append(entry)

        # Sort evictable: lowest appearance_count first, then oldest last_seen
        # as tiebreaker. Ties beyond that: stable sort preserves input order.
        evictable.sort(key=lambda e: (
            int(e.get("appearance_count") or 0),
            (e.get("last_seen") or ""),
        ))

        # Evict from the front of evictable until total len <= cap, but
        # never touch protected. If protected alone exceeds cap, all
        # evictables stay too (transient overflow).
        target_total = BREAKTHROUGH_HISTORY_CAP
        n_protected = len(protected)
        n_keep_evictable = max(0, target_total - n_protected)
        evicted = evictable[: max(0, len(evictable) - n_keep_evictable)]
        kept_evictable = evictable[max(0, len(evictable) - n_keep_evictable):]

        new_pool = protected + kept_evictable

        if not evicted:
            # Above cap but everyone is protected — transient overflow.
            print(f"  📒  breakthrough_history: {len(pool)} > cap {BREAKTHROUGH_HISTORY_CAP}, "
                  f"all within {cutoff_yyyymm} window — transient overflow allowed")
            return True

        existing["breakthrough"] = new_pool

        with open(tmp_path, "w") as f:
            yaml.safe_dump(existing, f, sort_keys=False, default_flow_style=False)
        os.replace(tmp_path, yaml_path)

        evicted_syms = ", ".join(e.get("symbol", "?") for e in evicted[:10])
        if len(evicted) > 10:
            evicted_syms += f", ... +{len(evicted) - 10} more"
        print(f"  📒  breakthrough_history: evicted {len(evicted)} "
              f"(pool {len(pool)} → {len(new_pool)}, cutoff {cutoff_yyyymm}): {evicted_syms}")
        return True

    except Exception as e:
        print(f"  ❌  breakthrough_history evict failed: {type(e).__name__}: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


def _load_breakthrough_anchor() -> list[dict]:
    """Load the prior-run anchor from discovered_pool.yaml[breakthrough].

    Returns entries with last_run_at == max(last_run_at across pool).
    If no entry has last_run_at set, returns []. Empty list signals
    bootstrap (first run after Commit 1 schema landed but before any
    selection has persisted a run).

    Pure read. No write. Best-effort: on any IO/parse failure, returns []
    and logs the error. Caller treats empty as "no anchor available."
    """
    import os
    import yaml

    yaml_path = os.path.join(os.path.dirname(__file__), "discovered_pool.yaml")
    if not os.path.exists(yaml_path):
        return []

    try:
        with open(yaml_path) as f:
            data = yaml.safe_load(f) or {}
        pool = data.get("breakthrough") or []
        if not isinstance(pool, list):
            return []
        # Entries with a real last_run_at timestamp
        timed = [e for e in pool if e.get("last_run_at")]
        if not timed:
            return []
        max_ts = max(e["last_run_at"] for e in timed)
        anchor = [e for e in pool if e.get("last_run_at") == max_ts]
        return anchor
    except Exception as e:
        print(f"  ⚠  breakthrough anchor load failed: {type(e).__name__}: {e}")
        return []


# ─────────────────────────────────────────────────────────────────────────
# BREAKTHROUGH SELECTION PROMPT (Big-Ticket #2, Commit 3 of 4)
# ─────────────────────────────────────────────────────────────────────────
# Call B of the anchored 30->25 selection. Given fresh proposals (call A
# output) and the prior-run anchor (entries with max last_run_at), build a
# prompt that asks Claude to select 25 with reasoning.


def _build_breakthrough_selection_prompt(fresh: list[dict], anchor: list[dict]) -> str:
    """
    Build the call-B prompt for anchored breakthrough selection.

    Inputs:
        fresh:  list of dicts from call A. Each must have 'symbol',
                'megatrend', 'thesis' (or 'rationale') keys. Up to ~30.
        anchor: list of dicts from discovered_pool.yaml[breakthrough]
                where last_run_at == max(last_run_at). Each has 'symbol',
                'megatrend', 'thesis_latest' keys. Up to 25.

    Output: prompt string. No API call.

    Overlap handling: names appearing in both fresh and anchor are labeled
    'both' in the merged list — Claude sees the dual provenance and can
    use it as a conviction signal without seeing the raw appearance_count.

    Bootstrap: if anchor is empty (first run of new design), the prompt
    drops the anchor section and tells Claude there is no prior selection
    to anchor against.
    """
    # Build symbol -> source label map: 'fresh', 'anchor', or 'both'
    fresh_syms = {e.get("symbol") for e in fresh if e.get("symbol")}
    anchor_syms = {e.get("symbol") for e in anchor if e.get("symbol")}
    both = fresh_syms & anchor_syms

    # Merge: anchor first (preserves their full thesis_latest), then
    # fresh-only names. Dedup on symbol.
    merged = []
    seen = set()
    for e in anchor:
        sym = e.get("symbol")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        label = "both" if sym in both else "anchor"
        merged.append({
            "symbol": sym,
            "megatrend": e.get("megatrend", "uncategorized"),
            "thesis": (e.get("thesis_latest") or "")[:400],
            "source": label,
        })
    for e in fresh:
        sym = e.get("symbol")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        merged.append({
            "symbol": sym,
            "megatrend": e.get("megatrend", "uncategorized"),
            "thesis": (e.get("thesis") or e.get("rationale") or "")[:400],
            "source": "fresh",
        })

    n_total = len(merged)
    n_anchor = len(anchor_syms)
    n_fresh = len(fresh_syms)
    n_both = len(both)

    # Build the candidate listing
    if merged:
        listing_lines = []
        for c in merged:
            listing_lines.append(
                f"- {c['symbol']} [{c['source']}] | megatrend: {c['megatrend']}\n"
                f"  thesis: {c['thesis']}"
            )
        candidates_block = "\n".join(listing_lines)
    else:
        candidates_block = "(no candidates available)"

    # Bootstrap note
    bootstrap_note = ""
    if not anchor:
        bootstrap_note = (
            "\n\nNOTE: This is the first run of the anchored-selection design. "
            "There is no prior selection to anchor against. Select 25 from the "
            "fresh candidates alone using the rubric below.\n"
        )

    prompt = f"""You are selecting the final breakthrough portfolio slate for a 10-15 year holding horizon.

You will be given a merged pool of candidates from two sources:
- ANCHOR: names selected on the previous screener run (high conviction by prior judgment)
- FRESH: names freshly proposed by the current run's breakthrough scan
- BOTH: names appearing in both sources (strongest dual signal)

Your job: pick exactly 25 names from this pool with one-sentence reasoning each, plus a short group-level reasoning paragraph.{bootstrap_note}

POOL SIZE: {n_total} unique candidates ({n_anchor} from anchor, {n_fresh} from fresh, {n_both} overlap labeled BOTH).

SELECTION RUBRIC (balanced):
1. Thesis strength — is the 10-15 year compounding case real and durable?
2. Megatrend diversity — the final 25 should span multiple megatrends, not pile into one or two
3. Conviction signals — names labeled BOTH carry dual provenance; treat that as positive signal but do not rely on it alone (a thesis-weak BOTH name should still lose to a thesis-strong FRESH or ANCHOR name)

SAFETY NET: if you cannot honestly find 25 strong picks, return your best attempt with as many as you can — do not return an empty array. A shorter list of high-conviction names is strictly preferred to forcing weak picks to hit 25.

CANDIDATES:
{candidates_block}

OUTPUT FORMAT:
Return ONLY valid JSON, no markdown, no prose outside JSON, no code fences.
Schema:
{{
  "selected": [
    {{"symbol": "SYM1", "reasoning": "one sentence why this earned the slot"}},
    ...
  ],
  "group_reasoning": "<=200 word paragraph covering: thesis clusters represented, notable inclusions/exclusions, megatrend distribution"
}}

Per-pick reasoning rules:
- One sentence each, factual not promotional
- Reference the rubric: which of thesis/diversity/conviction drove this pick
- No marketing language ('exciting', 'revolutionary', 'game-changer')

Return the JSON object now."""

    return prompt


# ─────────────────────────────────────────────────────────────────────────
# BREAKTHROUGH SELECTION ORCHESTRATION (Big-Ticket #2, Commit 4a of 4)
# ─────────────────────────────────────────────────────────────────────────
# Call B execution: send the selection prompt to Claude, parse the JSON
# object response, write an audit row, return the selected symbol set.
#
# Not wired into screen_all() yet — that's Commit 4b. This commit only
# adds the standalone, testable functions.


def _call_claude_for_selection(prompt: str) -> dict:
    """Sibling to _call_claude_for_swaps but expects a JSON OBJECT response,
    not an array. Returns parsed dict, or {} on any failure.

    Output schema (per _build_breakthrough_selection_prompt):
      {"selected": [{"symbol": "...", "reasoning": "..."}, ...],
       "group_reasoning": "..."}
    """
    try:
        text = _anthropic_messages(
            prompt, max_tokens=8000, label="breakthrough selection"  # 25 picks + group paragraph
        ).strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        parsed = json.loads(text.strip())
        if not isinstance(parsed, dict):
            print(f"  ❌ breakthrough selection: response was not a JSON object")
            return {}
        if "selected" not in parsed or not isinstance(parsed["selected"], list):
            print(f"  ❌ breakthrough selection: missing or invalid 'selected' field")
            return {}
        n = len(parsed["selected"])
        print(f"  ✅ Claude selected {n} breakthrough names")
        return parsed
    except Exception as e:
        print(f"  ❌ breakthrough selection failed: {type(e).__name__}: {e}")
        return {}


def _run_breakthrough_selection(
    fresh: list[dict],
    anchor: list[dict],
    audit_session,
    run_date,
) -> dict:
    """Orchestrate call B of the anchored 30->25 selection.

    Builds prompt, calls Claude, parses response, writes a
    BreakthroughSelectionAudit row, returns:

        {
          "selected_symbols": set[str],     # symbols that won the slot
          "selected_with_reasoning": list,  # full [{symbol, reasoning}, ...]
          "group_reasoning": str,
          "fallback_used": bool,
          "notes": str,
        }

    Caller (Commit 4b) reads selected_symbols to filter breakthrough_scores
    before the persist hook fires.

    Fallback policy (Rain, 2026-11-04): if Claude call B fails (HTTP error, JSON
    parse, missing fields) the tier KEEPS THE PREVIOUS SELECTION — every anchor
    name that is still staying — and takes no fresh proposal, because entering
    the tier needs the judgement the failed call was meant to provide. The
    2026-11-03 re-run showed why: an exhausted API credit emptied the tier
    (0 names), the total fell to 75 and the collapse guard aborted the whole
    screen. Only with no anchor at all (first run of the design) does the
    fallback take the fresh list as-is. Logged in audit as fallback_used=True
    with the reason in notes.

    Caller is responsible for audit_session.commit(). Mirrors
    _process_augmentation_proposal pattern.
    """
    # Lazy import — matches codebase pattern
    from src.portfolio.models import BreakthroughSelectionAudit

    # Build symbol sets for audit / overlap accounting
    fresh_syms = [e.get("symbol") for e in fresh if e.get("symbol")]
    anchor_syms = [e.get("symbol") for e in anchor if e.get("symbol")]
    merged_count = len(set(fresh_syms) | set(anchor_syms))

    # Build prompt + call Claude
    prompt = _build_breakthrough_selection_prompt(fresh, anchor)
    response = _call_claude_for_selection(prompt)

    selected_with_reasoning = []
    group_reasoning = ""
    fallback_used = False
    notes = "ok"

    def _fallback(why: str) -> str:
        """Previous selection kept when there is one, else the fresh list as-is (bootstrap)."""
        if anchor_syms:
            for sym in anchor_syms:
                selected_with_reasoning.append({
                    "symbol": sym,
                    "reasoning": f"fallback: {why}, previous selection kept",
                })
            return "anchor_kept"
        for sym in fresh_syms:
            selected_with_reasoning.append({
                "symbol": sym,
                "reasoning": f"fallback: {why}, fresh-as-is",
            })
        return "fresh_as_is"

    if not response:
        # Call B failed entirely
        fallback_used = True
        notes = "call_B_failed_empty_response:" + _fallback("call B failed")
    else:
        # Validate each entry has required fields
        for item in response["selected"]:
            if not isinstance(item, dict):
                continue
            sym = item.get("symbol")
            if not sym:
                continue
            reasoning = item.get("reasoning", "")
            selected_with_reasoning.append({"symbol": sym, "reasoning": reasoning})
        group_reasoning = response.get("group_reasoning", "")

        # Edge case: call B returned a response but no usable picks
        if not selected_with_reasoning:
            fallback_used = True
            notes = "call_B_returned_no_valid_picks:" + _fallback("call B returned no valid picks")

    selected_symbols = {item["symbol"] for item in selected_with_reasoning}

    # Write audit row
    try:
        audit_row = BreakthroughSelectionAudit(
            run_date=run_date,
            anchor_count=len(anchor_syms),
            fresh_count=len(fresh_syms),
            merged_count=merged_count,
            selected_count=len(selected_symbols),
            fresh_symbols_json=json.dumps(fresh_syms),
            anchor_symbols_json=json.dumps(anchor_syms),
            selected_json=json.dumps(selected_with_reasoning),
            group_reasoning=group_reasoning[:5000],  # defensive truncate
            fallback_used=fallback_used,
            notes=notes,
        )
        audit_session.add(audit_row)
    except Exception as e:
        # Audit failure must not break the run
        print(f"  ⚠ breakthrough selection audit write failed: {type(e).__name__}: {e}")

    return {
        "selected_symbols": selected_symbols,
        "selected_with_reasoning": selected_with_reasoning,
        "group_reasoning": group_reasoning,
        "fallback_used": fallback_used,
        "notes": notes,
    }


# ─────────────────────────────────────────────────────────────────────────
# AUGMENTATION ORCHESTRATION (Commit L)
# ─────────────────────────────────────────────────────────────────────────
# AUGMENTATION_ENABLED toggles Phase 2.5 in screen_all().
# Default OFF — must be manually flipped to True to activate.
# When OFF, augmentation code is bypassed entirely (no API calls, no DB writes).
AUGMENTATION_ENABLED = True


def _persist_augmentation_acceptances(additions: dict) -> bool:
    """
    Append accepted augmentation proposals to tools/discovered_pool.yaml.
    
    Schema of additions:
        {
            "growth": [
                {"symbol", "exchange", "currency", "region", "score", "added_date", "thesis"},
                ...
            ],
            "dividend": [...]
        }
    
    Atomicity: writes to .tmp file then renames. If interrupted, original yaml
    is preserved.
    
    Returns True on success, False on any error (logged but not raised — augmentation
    is best-effort).
    """
    if not additions or (not additions.get("growth") and not additions.get("dividend")):
        return True  # nothing to persist
    
    import os
    import yaml
    
    yaml_path = os.path.join(os.path.dirname(__file__), "discovered_pool.yaml")
    tmp_path = yaml_path + ".tmp"
    
    try:
        if os.path.exists(yaml_path):
            with open(yaml_path) as f:
                existing = yaml.safe_load(f) or {}
        else:
            existing = {}
        
        for tier in ("growth", "dividend"):
            if tier not in existing or existing[tier] is None:
                existing[tier] = []
            elif not isinstance(existing[tier], list):
                print(f"  ⚠ discovered_pool.yaml[{tier}] was not a list, resetting to []")
                existing[tier] = []
        
        for tier, new_entries in additions.items():
            if tier not in ("growth", "dividend"):
                continue
            for entry in new_entries:
                if any(e.get("symbol") == entry["symbol"] for e in existing[tier]):
                    print(f"  ⚠ {entry['symbol']} already in discovered_pool[{tier}], skipping")
                    continue
                existing[tier].append(entry)
        
        with open(tmp_path, "w") as f:
            yaml.safe_dump(existing, f, sort_keys=False, default_flow_style=False)
        os.replace(tmp_path, yaml_path)
        
        n_growth = len(additions.get("growth", []))
        n_div = len(additions.get("dividend", []))
        print(f"  💾 Persisted to discovered_pool.yaml: +{n_growth} growth, +{n_div} dividend")
        return True
    
    except Exception as e:
        print(f"  ❌ Failed to persist discovered_pool.yaml: {type(e).__name__}: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


# ─────────────────────────────────────────────────────────────────────────
# DISCOVERED POOL EVICTION (Commit M)
# ─────────────────────────────────────────────────────────────────────────
# Caps prevent unlimited growth of discovered_pool.yaml. When a tier exceeds
# its cap, the lowest-scored entries are evicted (kept: highest-scored cap names).
# Eviction is list-size hygiene only — NOT a quality verdict.
DISCOVERED_POOL_CAP_GROWTH = 180
DISCOVERED_POOL_CAP_DIVIDEND = 45


def _evict_overflow_from_discovered_pool() -> bool:
    """
    Trim discovered_pool.yaml entries beyond cap by lowest score.
    
    For each tier:
      - If len(pool) > cap: sort by score desc, keep [:cap], drop the rest
      - Log evicted symbols
    
    Atomic write via .tmp+rename (same pattern as _persist).
    Returns True on success or no-op, False on error.
    """
    import os
    import yaml
    
    yaml_path = os.path.join(os.path.dirname(__file__), "discovered_pool.yaml")
    tmp_path = yaml_path + ".tmp"
    
    if not os.path.exists(yaml_path):
        return True  # nothing to evict from
    
    try:
        with open(yaml_path) as f:
            existing = yaml.safe_load(f) or {}
        
        caps = {
            "growth": DISCOVERED_POOL_CAP_GROWTH,
            "dividend": DISCOVERED_POOL_CAP_DIVIDEND,
        }
        any_evicted = False
        
        for tier, cap in caps.items():
            pool = existing.get(tier) or []
            if not isinstance(pool, list) or len(pool) <= cap:
                continue
            
            # Sort by score descending (defaults to 0 if missing)
            pool_sorted = sorted(pool, key=lambda e: e.get("score", 0) or 0, reverse=True)
            keep = pool_sorted[:cap]
            evicted = pool_sorted[cap:]
            
            evicted_summary = ", ".join(
                f"{e.get('symbol', '?')}({e.get('score', 0):.1f})" for e in evicted[:10]
            )
            if len(evicted) > 10:
                evicted_summary += f" ... +{len(evicted) - 10} more"
            
            print(f"  🧹 Evicting {len(evicted)} from {tier} pool (was {len(pool)}, cap {cap}): {evicted_summary}")
            existing[tier] = keep
            any_evicted = True
        
        if not any_evicted:
            return True  # all pools within cap, nothing to do
        
        # Atomic write
        with open(tmp_path, "w") as f:
            yaml.safe_dump(existing, f, sort_keys=False, default_flow_style=False)
        os.replace(tmp_path, yaml_path)
        return True
    
    except Exception as e:
        print(f"  ❌ Failed to evict from discovered_pool.yaml: {type(e).__name__}: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


def _process_augmentation_proposal(
    proposal: dict,
    tier: str,
    cutoff_score: float,
    all_scores: list,
    audit_session,
    run_date,
    pending_additions: dict = None,
    screener=None,
) -> bool:
    """
    Process a single Claude swap proposal.
    
    Steps:
    1. Score the proposed symbol via _score_stock (real composite score)
    2. Compare against cutoff_score (margin = 0)
    3. If beats cutoff: append to all_scores, audit as accepted
    4. If not: audit as rejected
    
    Returns True if accepted, False if rejected.
    Failures (FMP missing, scoring exception) → audit as rejected with reason.
    """
    # Lazy import — matches codebase pattern (see _get_breakthrough_candidates for get_settings)
    from src.portfolio.models import AugmentationAudit
    
    symbol = proposal.get("symbol", "?")
    exchange = proposal.get("exchange", "SMART")
    currency = proposal.get("currency", "USD")
    region = proposal.get("region", tier.upper())
    thesis = proposal.get("thesis", "")
    # Serialize the full Claude proposal once for diagnostic logging in audit rows
    _proposal_json = json.dumps(proposal, default=str)
    
    # Defensive: skip if symbol already in all_scores
    if any(s.symbol == symbol for s in all_scores):
        audit_row = AugmentationAudit(
            run_date=run_date, tier=tier,
            proposed_symbol=symbol, proposed_score=0.0, cutoff_score=cutoff_score,
            displaced_symbol=None, displaced_score=None,
            accepted=False, reason="duplicate",
            notes=f"already in all_scores; thesis was: {thesis[:200]}",
            raw_proposal_json=_proposal_json,
        )
        audit_session.add(audit_row)
        return False
    
    # Score it
    try:
        if screener is None:
            raise RuntimeError("_process_augmentation_proposal requires screener=<UniverseScreener instance>")
        score = screener._score_stock(symbol, exchange=exchange, currency=currency)
        if score is None:
            raise ValueError("_score_stock returned None")
    except Exception as e:
        audit_row = AugmentationAudit(
            run_date=run_date, tier=tier,
            proposed_symbol=symbol, proposed_score=0.0, cutoff_score=cutoff_score,
            displaced_symbol=None, displaced_score=None,
            accepted=False, reason="scoring_failed",
            notes=f"{type(e).__name__}: {str(e)[:200]} | thesis: {thesis[:200]}",
            raw_proposal_json=_proposal_json,
        )
        audit_session.add(audit_row)
        return False
    
    # Pick the comparison metric based on tier
    if tier == "growth":
        proposal_score = score.forward_growth_score or 0.0
    else:  # dividend
        proposal_score = score.dividend_total_return_score or 0.0
    
    # Growth tier: the entry gate comes first. A proposal that out-scores the cutoff on quality
    # alone is precisely the kind of name the gate exists to keep out.
    if tier == "growth" and not getattr(score, "growth_gate_ok", False):
        audit_session.add(AugmentationAudit(
            run_date=run_date, tier=tier,
            proposed_symbol=symbol, proposed_score=proposal_score, cutoff_score=cutoff_score,
            displaced_symbol=None, displaced_score=None,
            accepted=False, reason="growth_gate",
            notes=f"{getattr(score, 'growth_gate_reason', '')} | thesis: {thesis[:200]}",
            raw_proposal_json=_proposal_json,
        ))
        return False

    # Acceptance check (margin = 0)
    if proposal_score > cutoff_score:
        score.tier = tier
        all_scores.append(score)
        audit_row = AugmentationAudit(
            run_date=run_date, tier=tier,
            proposed_symbol=symbol, proposed_score=proposal_score, cutoff_score=cutoff_score,
            displaced_symbol=None, displaced_score=None,
            accepted=True, reason="beat_cutoff",
            notes=f"thesis: {thesis[:300]}",
            raw_proposal_json=_proposal_json,
        )
        audit_session.add(audit_row)
        # Buffer for yaml persistence (if caller passed a buffer)
        if pending_additions is not None:
            pending_additions.setdefault(tier, []).append({
                "symbol": symbol,
                "exchange": exchange,
                "currency": currency,
                "region": region,
                "score": float(proposal_score),
                "added_date": run_date.strftime("%Y-%m-%d"),
                "thesis": thesis[:300],
            })
        print(f"  ✅ ACCEPTED  {symbol:8s} {tier:8s} score={proposal_score:.1f} > cutoff={cutoff_score:.1f}")
        return True
    else:
        audit_row = AugmentationAudit(
            run_date=run_date, tier=tier,
            proposed_symbol=symbol, proposed_score=proposal_score, cutoff_score=cutoff_score,
            displaced_symbol=None, displaced_score=None,
            accepted=False, reason="below_cutoff",
            notes=f"thesis: {thesis[:300]}",
            raw_proposal_json=_proposal_json,
        )
        audit_session.add(audit_row)
        print(f"  ❌ REJECTED  {symbol:8s} {tier:8s} score={proposal_score:.1f} <= cutoff={cutoff_score:.1f}")
        return False



def _fmp_key() -> Optional[str]:
    try:
        from src.core.config import get_settings
        return get_settings().raw.get("fmp", {}).get("api_key")
    except Exception:
        import os
        return os.environ.get("FMP_API_KEY")


def _fmp_get(endpoint: str, symbol: str, params: dict = {}) -> Optional[list]:
    key = _fmp_key()
    if not key:
        return None
    all_params = {"symbol": symbol, "apikey": key}
    all_params.update(params)
    # Retry TRANSIENT failures only (rate limit, server error, timeout). A failed request used to
    # return None silently, every sub-score then fell back to its neutral default, and a strong
    # name scored ~50 and fell out of its tier. With the growth gate a missing revenue history is
    # a hard reject, so a rate-limit blip must not be allowed to look like "no growth".
    # Other 4xx (unknown symbol, plan limits) are permanent: no retry, they would only add hours.
    for attempt in range(3):
        try:
            r = requests.get(
                f"https://financialmodelingprep.com/stable/{endpoint}",
                params=all_params, timeout=10,
            )
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"transient {r.status_code}")
            r.raise_for_status()
            return r.json()
        except (requests.Timeout, requests.ConnectionError) as e:
            _transient = e
        except requests.HTTPError as e:
            if "transient" not in str(e):
                return None
            _transient = e
        except Exception:
            return None
        if attempt < 2:
            time.sleep(2.0 * (attempt + 1))
    print(f"  ⚠ FMP {endpoint} {symbol}: gave up after 3 attempts ({_transient})")
    return None


def _get_fmp_fundamentals(symbol: str, exchange: str | None = None, currency: str | None = None) -> dict:
    """
    Fetch all fundamental metrics needed for scoring.
    Includes gross margin, FCF margin trend, and dividend CAGR for 10-year total return.
    Plus 5-year history for forward-growth scorer (ROE, payout, operating margin,
    R&D intensity, dilution, goodwill, neg net income years).
    Uses 4-5 API calls — monthly screener only.
    """
    result = {}
    # FMP keys non-US listings by ticker + exchange suffix (ASML.AS, 7203.T). Since the FMP plan
    # upgrade (2026-11-03, Ultimate) statements, ratios and dividends are served for all of them.
    symbol = fmp_symbol(symbol, exchange, currency)

    # ── Income statement: revenue, margins, R&D, dilution, neg-NI count ──
    income = _fmp_get("income-statement", symbol, {"limit": 5})
    if income and len(income) >= 2:
        try:
            rev_latest = income[0].get("revenue", 0)
            rev_prior = income[1].get("revenue", 0)
            rev_oldest = income[-1].get("revenue", 0)
            years = len(income) - 1
            result["revenue_yoy_pct"] = (
                (rev_latest - rev_prior) / abs(rev_prior) * 100 if rev_prior else 0
            )
            result["revenue_avg_pct"] = (
                (rev_latest - rev_oldest) / abs(rev_oldest) * 100 / years
                if rev_oldest and years > 0 else 0
            )
            # True compound rate over the same window. revenue_avg_pct above is total growth
            # divided by years — NOT compound (it reads 77%/yr for a 42%/yr grower) — and is
            # kept only for the legacy _score_growth blend. The growth gate uses this one.
            _cagr = growth_gate.compound_growth_pct([x.get("revenue") for x in income])
            if _cagr is not None:
                result["revenue_cagr_pct"] = _cagr
            result["net_income_latest"] = income[0].get("netIncome", 0)
            # Gross margin — key indicator of pricing power and scalability
            gross_profit = income[0].get("grossProfit", 0)
            revenue = income[0].get("revenue", 0)
            if revenue and revenue > 0:
                result["gross_margin_pct"] = gross_profit / revenue * 100
            # Gross margin trend: improving or deteriorating?
            if len(income) >= 3:
                gm_old = income[2].get("grossProfit", 0) / max(income[2].get("revenue", 1), 1) * 100
                gm_new = income[0].get("grossProfit", 0) / max(income[0].get("revenue", 1), 1) * 100
                result["gross_margin_trend"] = gm_new - gm_old
            # ── NEW: Operating margin (level + 3yr trend) ──
            op_income_latest = income[0].get("operatingIncome", 0)
            if revenue and revenue > 0:
                result["operating_margin_pct"] = op_income_latest / revenue * 100
            if len(income) >= 3:
                rev_3yr = income[2].get("revenue", 0)
                op_3yr = income[2].get("operatingIncome", 0)
                if rev_3yr and revenue:
                    om_old = (op_3yr / rev_3yr) * 100
                    om_new = (op_income_latest / revenue) * 100
                    result["operating_margin_trend"] = om_new - om_old
            # ── NEW: R&D intensity (level + 3yr trend) ──
            # Field name in FMP: researchAndDevelopmentExpenses
            rd_latest = income[0].get("researchAndDevelopmentExpenses", 0) or 0
            if revenue and revenue > 0:
                result["rd_intensity_pct"] = (rd_latest / revenue) * 100
            if len(income) >= 3:
                rd_3yr = income[2].get("researchAndDevelopmentExpenses", 0) or 0
                rev_3yr = income[2].get("revenue", 0) or 0
                if rev_3yr and revenue:
                    rd_old_pct = (rd_3yr / rev_3yr) * 100 if rev_3yr else 0
                    rd_new_pct = (rd_latest / revenue) * 100
                    result["rd_intensity_trend"] = rd_new_pct - rd_old_pct
            # ── NEW: Share dilution (3yr) ──
            # Positive = dilution, negative = buybacks
            shs_latest = income[0].get("weightedAverageShsOutDil", 0) or 0
            if len(income) >= 3:
                shs_3yr = income[2].get("weightedAverageShsOutDil", 0) or 0
                if shs_3yr and shs_latest:
                    result["share_dilution_pct_3yr"] = ((shs_latest - shs_3yr) / abs(shs_3yr)) * 100
            # ── NEW: Negative net income years over 5-year window ──
            result["net_income_negative_years_5yr"] = sum(
                1 for i in income if (i.get("netIncome") or 0) < 0
            )
        except Exception:
            pass

    # ── TTM override (freshness) ──────────────────────────────────────────────────────────────
    # The annual revenue_yoy_pct / margin LEVELS above lag up to ~12 months: a name that accelerated
    # after its fiscal year-end won't show it until the next annual report drops (e.g. AAPL's latest
    # annual is Sep-2025 even mid-2026, missing two reported quarters). Recompute the GROWTH-RATE and
    # CURRENT-PROFITABILITY signals from the last 8 quarters — TTM vs prior TTM — so they refresh each
    # earnings report and stay seasonality-free (full trailing years, not a single quarter). The
    # MULTI-YEAR structural-quality signals (5yr ROIC, 3yr margin/R&D/dilution/goodwill TRENDS,
    # neg-NI-years) intentionally remain on annual data — they measure durability, not this quarter.
    # Falls back to the annual values if a name lacks 8 quarters of history (e.g. a recent IPO).
    q_income = _fmp_get("income-statement", symbol, {"limit": 8, "period": "quarter"})
    if q_income:
        # Latest two quarters vs the same two a year earlier — the sell-side "is it still true
        # right now" check (growth_gate.growth_verdict). Needs six quarters, not eight.
        _half = growth_gate.recent_half_growth_pct([x.get("revenue") for x in q_income])
        if _half is not None:
            result["revenue_recent_half_pct"] = _half
    if q_income and len(q_income) >= 8:
        try:
            q_rev = [(x.get("revenue") or 0) for x in q_income]
            ttm_rev = sum(q_rev[0:4])
            prior_ttm_rev = sum(q_rev[4:8])
            if prior_ttm_rev:
                result["revenue_yoy_pct"] = (ttm_rev - prior_ttm_rev) / abs(prior_ttm_rev) * 100
            if ttm_rev and ttm_rev > 0:
                result["gross_margin_pct"] = sum((x.get("grossProfit") or 0) for x in q_income[0:4]) / ttm_rev * 100
                result["operating_margin_pct"] = sum((x.get("operatingIncome") or 0) for x in q_income[0:4]) / ttm_rev * 100
            result["net_income_latest"] = sum((x.get("netIncome") or 0) for x in q_income[0:4])
        except Exception:
            pass

    # ── Ratios: PE, PEG, dividend yield, payout ──
    ratios = _fmp_get("ratios", symbol, {"limit": 5})
    if ratios and len(ratios) >= 1:
        try:
            r = ratios[0]
            result["pe_ratio"] = (r.get("priceToEarningsRatio")
                                  or r.get("priceEarningsRatio") or 0)
            result["peg_ratio"] = (r.get("priceToEarningsGrowthRatio")
                                   or r.get("priceEarningsToGrowthRatio") or 0)
            result["payout_ratio"] = ((r.get("dividendPayoutRatio")
                                       or r.get("payoutRatio") or 0) * 100)
            result["dividend_yield"] = (r.get("dividendYield") or 0) * 100
            result["roe"] = (r.get("returnOnEquity") or 0) * 100
            if len(ratios) >= 2:
                prev_yield = (ratios[1].get("dividendYield") or 0) * 100
                curr_yield = result["dividend_yield"]
                result["dividend_cut"] = (prev_yield > 0.5 and curr_yield < prev_yield * 0.7)
            else:
                result["dividend_cut"] = False
            # ── NEW: 5-year payout history (avg) — deposit for future dividend tier ──
            payout_history = []
            for entry in ratios:
                v = entry.get("dividendPayoutRatio") or entry.get("payoutRatio")
                if v is not None:
                    payout_history.append(v)
            if payout_history:
                result["payout_ratio_5yr_avg"] = sum(payout_history) / len(payout_history)
            else:
                result["payout_ratio_5yr_avg"] = 0  # treat unknown as no-payout
        except Exception:
            pass

    # ── Key metrics: ROE history (5 years) + payout history ──
    # BUMPED limit 1 → 5 to support compounding-quality scoring
    km = _fmp_get("key-metrics", symbol, {"limit": 5})
    if km and len(km) >= 1:
        try:
            # Latest ROE — overrides /ratios fallback
            roe_raw = km[0].get("returnOnEquity")
            if roe_raw is not None:
                result["roe"] = roe_raw * 100
            # ── NEW: 5-year ROE history (avg + min) ──
            roe_history = []
            for entry in km:
                v = entry.get("returnOnEquity")
                if v is not None:
                    roe_history.append(v * 100)
            if roe_history:
                result["roe_5yr_avg"] = sum(roe_history) / len(roe_history)
                result["roe_5yr_min"] = min(roe_history)
            # ── NEW: 5-year ROIC history (avg + min) ──
            # ROIC is the right compounding signal for growth-tier companies.
            # ROE × retention works for mature dividend payers but collapses to ROE
            # for growth names that don't pay dividends. ROIC measures returns on
            # ALL deployed capital (debt + equity) — what matters for compounders.
            roic_history = []
            for entry in km:
                v = entry.get("returnOnInvestedCapital")
                if v is not None:
                    roic_history.append(v * 100)
            if roic_history:
                result["roic_5yr_avg"] = sum(roic_history) / len(roic_history)
                result["roic_5yr_min"] = min(roic_history)
            # ── NEW: Compounding quality raw = ROIC 5yr avg ──
            # A company sustaining 20%+ ROIC for 5 years is genuinely compounding
            # capital. < 10% sustained = capital being deployed inefficiently.
            if roic_history:
                result["compounding_quality_raw"] = result["roic_5yr_avg"]
        except Exception:
            pass

    # ── Balance sheet: debt + goodwill trend ──
    # BUMPED limit 2 → 5 to support goodwill-stability scoring
    bs = _fmp_get("balance-sheet-statement", symbol, {"limit": 5})
    if bs and len(bs) >= 1:
        try:
            total_debt = bs[0].get("totalDebt") or 0
            equity = bs[0].get("totalStockholdersEquity") or 1
            result["debt_to_equity"] = total_debt / abs(equity) if equity else 0
            # ── NEW: Goodwill / total assets, now and 5 years ago ──
            # Captures whether company has been making big acquisitions (goodwill
            # bloat) or growing organically. Stable goodwill = no destructive M&A.
            gw_now = bs[0].get("goodwillAndIntangibleAssets") or bs[0].get("goodwill") or 0
            assets_now = bs[0].get("totalAssets") or 1
            if assets_now and assets_now > 0:
                result["goodwill_to_assets_now_pct"] = (gw_now / assets_now) * 100
            if len(bs) >= 5:
                gw_old = bs[4].get("goodwillAndIntangibleAssets") or bs[4].get("goodwill") or 0
                assets_old = bs[4].get("totalAssets") or 1
                if assets_old and assets_old > 0:
                    result["goodwill_to_assets_5yr_ago_pct"] = (gw_old / assets_old) * 100
                if "goodwill_to_assets_now_pct" in result and "goodwill_to_assets_5yr_ago_pct" in result:
                    result["goodwill_to_assets_change_pct"] = (
                        result["goodwill_to_assets_now_pct"] - result["goodwill_to_assets_5yr_ago_pct"]
                    )
        except Exception:
            pass

    # ── Cash flow: FCF quality and trend ──
    # BUMPED limit 4 → 5 for symmetry with structural-quality 5yr window
    cf = _fmp_get("cash-flow-statement", symbol, {"limit": 5})
    if cf:
        try:
            # Existing field — keep for backward compat
            result["fcf_negative_years"] = sum(
                1 for c in cf if (c.get("freeCashFlow") or 0) < 0
            )
            # ── NEW: explicit 5-year window count for structural-quality cap ──
            result["fcf_negative_years_5yr"] = result["fcf_negative_years"]
            result["fcf_latest"] = cf[0].get("freeCashFlow") or 0
            # FCF margin trend: is FCF growing as % of revenue?
            if len(cf) >= 3 and income and len(income) >= 3:
                fcf_old = cf[2].get("freeCashFlow", 0)
                rev_old = income[2].get("revenue", 1) or 1
                fcf_new = cf[0].get("freeCashFlow", 0)
                rev_new = income[0].get("revenue", 1) or 1
                fcf_margin_old = fcf_old / rev_old * 100
                fcf_margin_new = fcf_new / rev_new * 100
                result["fcf_margin_trend"] = fcf_margin_new - fcf_margin_old
        except Exception:
            pass

    # ── Dividend CAGR: most important factor for 10-year dividend total return ──
    div_yield = result.get("dividend_yield", 0)
    if div_yield > 0.5:
        try:
            # The stable API renamed this endpoint: "historical-dividends" has answered 404 for
            # every symbol (US included) — dividend CAGR silently came from the broker alone.
            hist = _fmp_get("dividends", symbol)
            if hist and isinstance(hist, dict):
                payments = hist.get("historical", [])
            elif hist and isinstance(hist, list):
                payments = hist
            else:
                payments = []
            from collections import defaultdict
            from datetime import datetime as _dt
            _this_year = _dt.utcnow().year
            _today_s = _dt.utcnow().strftime("%Y-%m-%d")
            by_year = defaultdict(float)
            for p in payments:
                date_str = p.get("date", "") or p.get("paymentDate", "")
                dividend = p.get("dividend", 0) or p.get("adjDividend", 0)
                if date_str and dividend:
                    year = int(date_str[:4])
                    # Only COMPLETE calendar years: the current year is partial and FMP lists
                    # declared future ex-dates (7203.T carries 2027-03-30) — either would make
                    # the latest "year" a fraction and the CAGR nonsense.
                    if year >= _this_year or date_str[:10] > _today_s:
                        continue
                    by_year[year] += float(dividend)
            years_sorted = sorted(by_year.keys(), reverse=True)
            if len(years_sorted) >= 4:
                d_new = by_year[years_sorted[0]]
                d_3yr = by_year[years_sorted[3]]
                if d_new > 0 and d_3yr > 0:
                    cagr_3yr = ((d_new / d_3yr) ** (1/3) - 1) * 100
                    result["dividend_cagr_3yr"] = round(cagr_3yr, 1)
            if len(years_sorted) >= 6:
                d_5yr = by_year[years_sorted[5]]
                if d_new > 0 and d_5yr > 0:
                    cagr_5yr = ((d_new / d_5yr) ** (1/5) - 1) * 100
                    result["dividend_cagr_5yr"] = round(cagr_5yr, 1)
        except Exception:
            pass

    return result


def _score_growth(fmp: dict) -> float:
    """
    Score growth quality for growth/breakthrough stocks.
    Revenue growth alone is not enough — gross margin shows whether
    growth is profitable and scalable, not just bought with spending.

    Components:
      - Revenue growth (YoY + 3yr avg): 0-60 pts
      - Gross margin level: 0-25 pts (higher margin = better business quality)
      - Gross margin trend: 0-15 pts (improving margins = compounding advantage)
    """
    score = 0.0
    components = 0

    # Revenue growth (60% weight)
    yoy = fmp.get("revenue_yoy_pct", 0)
    avg = fmp.get("revenue_avg_pct", 0)
    rev_scores = []
    if yoy != 0:
        rev_scores.append(min(100, max(0, 30 + yoy * 1.75)))
    if avg != 0:
        rev_scores.append(min(100, max(0, 30 + avg * 1.75)))
    if rev_scores:
        score += (sum(rev_scores) / len(rev_scores)) * 0.60
        components += 1

    # Gross margin level (25% weight)
    # >60% = exceptional (software/pharma), >40% = good, >20% = acceptable, <20% = commodity
    gm = fmp.get("gross_margin_pct")
    if gm is not None:
        if gm >= 60:
            gm_score = 100
        elif gm >= 40:
            gm_score = 70 + (gm - 40) * 1.5
        elif gm >= 20:
            gm_score = 40 + (gm - 20) * 1.5
        else:
            gm_score = max(10, gm * 2)
        score += gm_score * 0.25
        components += 1

    # Gross margin trend (15% weight)
    # Expanding margins = pricing power + operational leverage
    gm_trend = fmp.get("gross_margin_trend")
    if gm_trend is not None:
        if gm_trend > 5:
            trend_score = 100
        elif gm_trend > 2:
            trend_score = 75
        elif gm_trend > 0:
            trend_score = 60
        elif gm_trend > -2:
            trend_score = 40
        else:
            trend_score = 15
        score += trend_score * 0.15
        components += 1

    if components == 0:
        return 50.0
    # Normalize: if not all components available, scale to what we have
    return round(min(100, score), 1)


def _score_valuation(fmp: dict) -> float:
    """
    Score valuation — PEG-first, PE as fallback.
    Critical fix: raw PE penalizes the best compounders.
    A PE of 35 on 30% growth is CHEAPER than a PE of 15 on 5% growth.
    PEG corrects for this. PE alone is only used when PEG unavailable.

    Components:
      - PEG ratio (primary): 0-100 pts — growth-adjusted valuation
      - PE ratio (fallback): 0-100 pts — absolute valuation floor check
      - ROE bonus: 0-10 pts — high ROE at reasonable valuation = exceptional
    """
    score = 0.0
    has_score = False

    peg = fmp.get("peg_ratio", 0)
    pe = fmp.get("pe_ratio", 0)
    roe = fmp.get("roe", 0)

    if peg and peg > 0:
        # PEG < 1 = undervalued relative to growth (ideal)
        # PEG 1-2 = fairly valued
        # PEG > 3 = expensive relative to growth
        if peg < 0.5:
            score = 100
        elif peg < 1.0:
            score = 80 + (1.0 - peg) * 40
        elif peg < 1.5:
            score = 65 - (peg - 1.0) * 30
        elif peg < 2.5:
            score = 40 - (peg - 1.5) * 15
        else:
            score = max(10, 25 - (peg - 2.5) * 6)
        has_score = True
    elif pe and pe > 0:
        # PE-only fallback — gentler penalty than before
        # PE 10 = 90pts, PE 20 = 70pts, PE 30 = 50pts, PE 50 = 20pts
        if pe < 10:
            score = 90
        elif pe < 20:
            score = 90 - (pe - 10) * 2
        elif pe < 35:
            score = 70 - (pe - 20) * 1.3
        else:
            score = max(10, 50 - (pe - 35) * 1.0)
        has_score = True

    if not has_score:
        return 50.0

    # ROE bonus (up to 10 pts) — only meaningful at reasonable PEG
    # High ROE + reasonable PEG = compounding machine
    if roe and roe > 15 and score > 40:
        roe_bonus = min(10, (roe - 15) * 0.4)
        score = min(100, score + roe_bonus)

    return round(score, 1)


def _score_quality(fmp: dict) -> float:
    """
    Score balance sheet and cash flow quality.
    Key insight: FCF margin trend predicts whether price will hold up
    even while dividends are paid. Declining FCF = future dividend cut
    AND price decline — the worst outcome for total return.

    Components:
      - Debt/equity: 0-40 pts (financial stability)
      - FCF consistency: 0-35 pts (cash generation reliability)
      - FCF margin trend: 0-25 pts (structural price support signal)
    """
    scores = []
    weights = []

    # Debt/equity (40% weight)
    de = fmp.get("debt_to_equity")
    if de is not None:
        if de < 0.3:
            de_score = 100
        elif de < 0.7:
            de_score = 85 - (de - 0.3) * 37.5
        elif de < 1.5:
            de_score = 70 - (de - 0.7) * 31.25
        elif de < 3.0:
            de_score = 45 - (de - 1.5) * 20
        else:
            de_score = max(10, 15 - (de - 3.0) * 2)
        scores.append(de_score)
        weights.append(0.40)

    # FCF consistency (35% weight)
    fcf_neg = fmp.get("fcf_negative_years")
    if fcf_neg is not None:
        fcf_score = max(10, 100 - fcf_neg * 30)
        scores.append(fcf_score)
        weights.append(0.35)

    # FCF margin trend (25% weight)
    # This is the forward-looking price protection signal:
    # improving FCF margin = business getting more efficient = price support
    # deteriorating FCF margin = structural problem = future price decline
    fcf_trend = fmp.get("fcf_margin_trend")
    if fcf_trend is not None:
        if fcf_trend > 5:
            trend_score = 100
        elif fcf_trend > 2:
            trend_score = 80
        elif fcf_trend > 0:
            trend_score = 65
        elif fcf_trend > -2:
            trend_score = 45
        elif fcf_trend > -5:
            trend_score = 25
        else:
            trend_score = 10
        scores.append(trend_score)
        weights.append(0.25)

    if not scores:
        return 50.0

    total_weight = sum(weights)
    weighted = sum(s * w for s, w in zip(scores, weights))
    return round(weighted / total_weight, 1)


def _score_dividend_total_return(fmp: dict, growth_score: float) -> float:
    """
    Score for maximum 10-year TOTAL return on dividend stocks.
    Total return = dividends received + price appreciation.

    Critical insight: a stock paying 5% yield while price falls 3%/year
    delivers only 2% real return. Price appreciation is driven by
    earnings/FCF growth. Both must be scored.

    Components (100 pts total):
      - Dividend CAGR (35 pts): the most important long-term factor
        A 3% yield growing 10%/yr beats a 6% flat yield by year 8.
      - Current yield (25 pts): immediate income, but not the whole story
      - Payout sustainability (20 pts): can they keep growing it?
      - Earnings growth / price appreciation proxy (20 pts):
        Revenue + FCF margin trend → will the stock price hold up?

    Dividend cut = immediate disqualifier (score floored at 5).
    """
    div_yield = fmp.get("dividend_yield", 0)
    payout = fmp.get("payout_ratio", 0)
    dividend_cut = fmp.get("dividend_cut", False)
    rev_yoy = fmp.get("revenue_yoy_pct", 0)
    rev_avg = fmp.get("revenue_avg_pct", 0)
    cagr_3yr = fmp.get("dividend_cagr_3yr")
    cagr_5yr = fmp.get("dividend_cagr_5yr")
    fcf_trend = fmp.get("fcf_margin_trend", 0)

    # Dividend cut = structural problem, floor entire score
    if dividend_cut:
        return 5.0

    # ── Dividend CAGR (35 pts) ──
    # Use 5yr CAGR if available, else 3yr, else estimate from revenue growth
    cagr = cagr_5yr if cagr_5yr is not None else cagr_3yr
    if cagr is not None:
        if cagr < 0:
            cagr_score = 0   # dividend shrinking = structural problem
        elif cagr < 2:
            cagr_score = 8   # barely keeping up with inflation
        elif cagr < 5:
            cagr_score = 18  # modest growth
        elif cagr < 8:
            cagr_score = 25  # solid
        elif cagr < 12:
            cagr_score = 30  # strong
        elif cagr < 18:
            cagr_score = 33  # exceptional
        else:
            cagr_score = 35  # elite compounder
    else:
        # No dividend history — estimate from revenue growth as proxy
        rev_growth = max(rev_yoy, rev_avg) if rev_avg else rev_yoy
        cagr_score = min(20, max(0, rev_growth * 1.2))

    # ── Current yield (25 pts) ──
    # Sweet spot: 2.5-6% yield. Below 2% = mostly a growth stock.
    # Above 8% = yield trap risk (market pricing in trouble).
    if div_yield < 1.0:
        yield_score = 2
    elif div_yield < 2.0:
        yield_score = 8
    elif div_yield < 3.0:
        yield_score = 15
    elif div_yield < 4.5:
        yield_score = 22
    elif div_yield < 6.0:
        yield_score = 25
    elif div_yield < 8.0:
        yield_score = 20  # getting into yield-trap territory
    else:
        yield_score = 10  # likely a yield trap — market sees risk

    # ── Payout ratio sustainability (20 pts) ──
    if payout <= 0:
        sustainability = 10  # no data, neutral
    elif payout < 35:
        sustainability = 20  # lots of room to grow dividend
    elif payout < 55:
        sustainability = 17  # healthy
    elif payout < 70:
        sustainability = 12  # manageable but watch FCF
    elif payout < 85:
        sustainability = 6   # stretched — needs earnings growth
    else:
        sustainability = 0   # unsustainable without growth

    # ── Price appreciation proxy (20 pts) ──
    # Earnings/FCF growth drives price over 10 years.
    # A flat-price high-yield stock is a bad 10-year investment.
    rev_growth = (rev_yoy + rev_avg) / 2 if rev_avg else rev_yoy
    earnings_score = min(12, max(0, rev_growth * 0.8))
    # FCF margin trend: improving FCF = price will hold up
    if fcf_trend > 3:
        fcf_price_score = 8
    elif fcf_trend > 0:
        fcf_price_score = 5
    elif fcf_trend > -3:
        fcf_price_score = 2
    else:
        fcf_price_score = 0  # FCF deteriorating = price risk
    price_appreciation_score = min(20, earnings_score + fcf_price_score)

    total = cagr_score + yield_score + sustainability + price_appreciation_score
    return round(min(100, total), 1)


# ─────────────────────────────────────────────────────────────────────────
# FORWARD-GROWTH SCORERS (Commit B — building blocks, no callers yet)
# ─────────────────────────────────────────────────────────────────────────
# Five components that triangulate 10-15y growth potential, designed to be
# combined into a single forward_growth_score (Commit C). Each returns
# 0-100. Missing data defaults to neutral 50 (per dividend-tier convention).

def _rd_threshold_for_sector(sector: str) -> float:
    """
    Return the R&D-intensity threshold (% of revenue) that represents
    "exceptional" investment for the given sector. Used by
    _score_innovation_investment for sector-calibrated scoring.

    Returns -1 for sectors where R&D is not meaningful (banks, insurance);
    caller should treat -1 as "skip this component, return neutral 50".

    Mapping is against the 23 distinct sector strings observed in
    portfolio_watchlist as of 2026-05-08 (via diagnostic). Includes both
    Bloomberg-style labels ("Consumer, Cyclical") and hand-coded labels
    from CANDIDATE_POOLS / breakthrough returns ("Cloud Data", "Super App").
    Falls through to substring matching for unmapped values.
    """
    if not sector:
        return 8.0

    # ── Exact-match the 23 known sectors first ──
    EXACT = {
        # Software-tier (18%)
        "Cloud Data": 18.0,
        "Cybersecurity": 18.0,
        "E-commerce/Fintech": 18.0,
        "E-commerce/Gaming": 18.0,
        "Enterprise Software": 18.0,
        "Super App": 18.0,
        # Biotech-tier (25%)
        "Genomics": 25.0,
        # Semiconductor-tier (12%)
        "Semiconductors": 12.0,
        "Semiconductor Equipment": 12.0,
        "EV/Energy/AI": 12.0,
        "Technology": 12.0,  # generic, between hardware & software
        # Servers/Infrastructure — adjacent to semis (10%)
        "Servers/Infrastructure": 10.0,
        # Healthcare equipment (8%)
        "Healthcare": 8.0,
        # Industrials (6%)
        "Industrial": 6.0,
        # Telecom/Media (4%)
        "Communications": 4.0,
        # Consumer (3%)
        "Consumer, Cyclical": 3.0,
        "Consumer, Non-cyclical": 3.0,
        # Energy/Materials/Utilities (2%)
        "Energy": 2.0,
        "Basic Materials": 2.0,
        "Nuclear/Clean Energy": 2.0,
        "Utilities": 2.0,
        # Financial — skip
        "Financial": -1.0,
    }
    if sector in EXACT:
        return EXACT[sector]

    # ── Fallback: loose substring match for unknown labels ──
    s = sector.lower()
    if any(k in s for k in ("bank", "insurance", "financial")):
        return -1.0
    if any(k in s for k in ("biotech", "pharma", "drug", "life science")):
        return 25.0
    if any(k in s for k in ("software", "internet", "saas")):
        return 18.0
    if any(k in s for k in ("semiconductor", "chip")):
        return 12.0
    if any(k in s for k in ("medical device", "health")):
        return 8.0
    if any(k in s for k in ("aerospace", "defense", "industrial", "machinery", "automotive")):
        return 6.0
    if any(k in s for k in ("consumer", "retail", "food", "beverage", "apparel")):
        return 3.0
    if any(k in s for k in ("energy", "oil", "gas", "mining", "material", "chemical", "utilit", "metal")):
        return 2.0
    if any(k in s for k in ("telecom", "media", "communication")):
        return 4.0
    if "tech" in s:
        return 12.0  # generic tech catch-all
    return 8.0


def _durable_growth(fmp: dict) -> Optional[float]:
    """Durable revenue growth, % per year — see src/portfolio/growth_gate.py. None when the
    name has no usable revenue history from FMP or the IBKR fallback."""
    cagr = fmp.get("revenue_cagr_pct")
    if cagr is None and fmp.get("revenue_avg_pct") is not None:
        # Only reachable for fundamentals that predate revenue_cagr_pct (legacy simple average).
        cagr = growth_gate.simple_avg_to_compound_pct(fmp.get("revenue_avg_pct"))
    return growth_gate.durable_growth_pct(cagr, fmp.get("revenue_yoy_pct"))


def _score_revenue_durability(fmp: dict) -> float:
    """
    Score 0-100 for growth strength. Rewritten 2026-10-01 (name kept: it is the "rev" column
    of the augmentation prompt and the first term of the composite).

    Durable growth = mean of the multi-year COMPOUND rate and trailing-12-month growth, capped
    at 1.5x the weaker of the two, mapped on a continuous rising curve
    (0%->0, 5%->20, 10%->50, 15%->70, 20%->85, 30%+->100).

    The old scorer used a non-compound average, scored >30% growth below 20-30%, penalised
    acceleration as much as deceleration, and gave a 5% grower 60/100. Unknown growth stays a
    neutral 50 here; the growth-tier entry gate is what rejects it.
    """
    return growth_gate.growth_strength_score(_durable_growth(fmp))


def _quality_pillar(fmp: dict, sector: str = "") -> float:
    """0-100 quality pillar — the four non-growth sub-scores at their composite weights."""
    return growth_gate.quality_pillar(
        _score_compounding_quality(fmp), _score_operating_leverage(fmp),
        _score_innovation_investment(fmp, sector), _score_capital_efficiency(fmp))


def _score_compounding_quality(fmp: dict) -> float:
    """
    Score 0-100 for compounding quality (Buffett's compound machine).
    Uses ROIC sustained over 5 years.
      - 5yr ROIC avg (70 pts)
      - 5yr ROIC min as floor (30 pts) — catches bad-year disasters
    """
    avg = fmp.get("roic_5yr_avg")
    if avg is None:
        return 50.0  # neutral when ROIC unavailable

    # ── Avg ROIC level (70 pts) ──
    if avg < 5:
        avg_score = 0
    elif avg < 10:
        avg_score = 20   # mediocre — barely covers cost of capital
    elif avg < 15:
        avg_score = 40   # decent
    elif avg < 20:
        avg_score = 55   # strong
    elif avg < 25:
        avg_score = 65   # excellent compounder
    else:
        avg_score = 70   # elite — Costco/MSFT/MA tier

    # ── ROIC min floor (30 pts) ──
    roic_min = fmp.get("roic_5yr_min")
    if roic_min is None:
        min_score = 15  # neutral when min unavailable
    elif roic_min < 0:
        min_score = 0
    elif roic_min < 5:
        min_score = 10
    elif roic_min < 10:
        min_score = 20
    else:
        min_score = 30  # never broke down

    return round(min(100, avg_score + min_score), 1)


def _score_operating_leverage(fmp: dict) -> float:
    """
    Score 0-100 for operating leverage. Captures whether growth is
    profitable AND getting more profitable.
      - Operating margin level (50 pts)
      - Operating margin trend (30 pts)
      - Combined growth-x-profit signal (20 pts)
    """
    op_margin = fmp.get("operating_margin_pct")
    if op_margin is None:
        return 50.0

    # ── Operating margin level (50 pts) ──
    if op_margin < 0:
        level_score = 0
    elif op_margin < 10:
        level_score = 15
    elif op_margin < 20:
        level_score = 30
    elif op_margin < 30:
        level_score = 40
    else:
        level_score = 50  # 30%+ — software/quality territory

    # ── Operating margin trend (30 pts) ──
    trend = fmp.get("operating_margin_trend")
    if trend is None:
        trend_score = 15  # neutral
    elif trend < -3:
        trend_score = 0
    elif trend < 0:
        trend_score = 5
    elif trend < 2:
        trend_score = 15
    elif trend < 5:
        trend_score = 25
    else:
        trend_score = 30

    # ── Combined growth × profit (20 pts) ──
    yoy = fmp.get("revenue_yoy_pct")
    if yoy is None or op_margin <= 0:
        combined_score = 5  # can't compute meaningfully
    else:
        # raw: yoy% * op_margin / 100, e.g. 25% growth at 30% margin = 7.5
        raw = yoy * op_margin / 100
        if raw < 0:
            combined_score = 0
        elif raw < 2:
            combined_score = 5
        elif raw < 5:
            combined_score = 10
        elif raw < 10:
            combined_score = 15
        else:
            combined_score = 20

    return round(min(100, level_score + trend_score + combined_score), 1)


def _score_innovation_investment(fmp: dict, sector: str = "") -> float:
    """
    Score 0-100 for R&D investment. Sector-calibrated.

    For financial-type sectors (banks, insurance), R&D is not meaningful
    — returns neutral 50.

    For other sectors:
      - R&D intensity vs sector "exceptional" threshold (60 pts)
      - R&D growth trend (40 pts)
    """
    threshold = _rd_threshold_for_sector(sector)
    if threshold < 0:
        return 50.0  # financial-type sector, R&D not meaningful

    rd_intensity = fmp.get("rd_intensity_pct")
    if rd_intensity is None:
        return 50.0  # data missing

    # ── R&D intensity vs threshold (60 pts) ──
    ratio = rd_intensity / threshold if threshold > 0 else 0
    if ratio < 0.3:
        intensity_score = 0  # under-investing
    elif ratio < 0.7:
        intensity_score = 20
    elif ratio < 1.0:
        intensity_score = 40  # matching peers
    elif ratio < 1.5:
        intensity_score = 55
    else:
        intensity_score = 60  # elite R&D investment

    # ── R&D growth trend (40 pts) ──
    trend = fmp.get("rd_intensity_trend")
    if trend is None:
        trend_score = 20  # neutral
    elif trend < -2:
        trend_score = 0  # cutting R&D — harvesting mode
    elif trend < 0:
        trend_score = 10
    elif trend < 1:
        trend_score = 20  # stable
    elif trend < 3:
        trend_score = 30  # investing more
    else:
        trend_score = 40  # aggressive ramp

    return round(min(100, intensity_score + trend_score), 1)


def _score_capital_efficiency(fmp: dict) -> float:
    """
    Score 0-100 for capital efficiency. Captures whether the company
    destroys value through bad capital deployment.
      - FCF margin trend (35 pts)
      - Share dilution / buyback (35 pts)
      - Goodwill stability (30 pts) — proxy for value-destroying M&A
    """
    # ── FCF margin trend (35 pts) ──
    fcf_trend = fmp.get("fcf_margin_trend")
    if fcf_trend is None:
        fcf_score = 17  # neutral
    elif fcf_trend < -3:
        fcf_score = 0
    elif fcf_trend < 0:
        fcf_score = 10
    elif fcf_trend < 2:
        fcf_score = 20  # stable
    elif fcf_trend < 5:
        fcf_score = 30  # improving
    else:
        fcf_score = 35  # strong improvement

    # ── Share dilution / buyback (35 pts) ──
    dilution = fmp.get("share_dilution_pct_3yr")
    if dilution is None:
        dilution_score = 17  # neutral
    elif dilution > 10:
        dilution_score = 0   # heavy dilution
    elif dilution > 5:
        dilution_score = 10
    elif dilution > 0:
        dilution_score = 20  # modest dilution
    elif dilution > -5:
        dilution_score = 30  # modest buybacks
    else:
        dilution_score = 35  # significant buybacks

    # ── Goodwill stability (30 pts) ──
    gw_change = fmp.get("goodwill_to_assets_change_pct")
    if gw_change is None:
        gw_score = 20  # neutral when data missing
    elif gw_change > 15:
        gw_score = 0   # huge M&A bloat
    elif gw_change > 5:
        gw_score = 10
    elif gw_change > 0:
        gw_score = 20  # some M&A, normal
    elif gw_change > -5:
        gw_score = 30  # organic growth, no destructive M&A
    else:
        gw_score = 30  # impairments — neutral

    return round(min(100, fcf_score + dilution_score + gw_score), 1)


def _score_forward_growth(fmp: dict, sector: str = "") -> float:
    """
    Combine the five forward-growth sub-scorers into a single 0-100
    composite. The screener-side companion to _score_dividend_total_return.

    Weights:
      Revenue durability    25%  — foundation of compounding
      Compounding quality   25%  — ROIC sustained over 5yr (Buffett metric)
      Operating leverage    20%  — profitable AND increasingly so
      Innovation investment 15%  — R&D vs sector peers + trend
      Capital efficiency    15%  — FCF trend, dilution, no destructive M&A

    Hard cap: 30 if structural quality has failed (3+ years of negative
    net income AND 3+ years of negative FCF over the 5-year window).
    """
    rev_dur = _score_revenue_durability(fmp)
    cmp_q = _score_compounding_quality(fmp)
    op_lev = _score_operating_leverage(fmp)
    rd = _score_innovation_investment(fmp, sector)
    cap_eff = _score_capital_efficiency(fmp)

    composite = (
        rev_dur * 0.25
        + cmp_q * 0.25
        + op_lev * 0.20
        + rd * 0.15
        + cap_eff * 0.15
    )

    # ── Structural-quality hard cap ──
    ni_neg = fmp.get("net_income_negative_years_5yr") or 0
    fcf_neg = fmp.get("fcf_negative_years_5yr") or 0
    if ni_neg >= 3 and fcf_neg >= 3:
        composite = min(composite, 30.0)

    return round(min(100, max(0, composite)), 1)


@dataclass
class StockScore:
    symbol: str
    name: str = ""
    exchange: str = "SMART"
    currency: str = "USD"
    sector: str = "Unknown"
    market_cap: float = 0
    price: float = 0
    growth_score: float = 0
    valuation_score: float = 0
    quality_score: float = 0
    forward_growth_score: float = 0
    # Sub-scores from the 5-component composite (Commit O — preserved for augmentation prompt)
    sub_revenue_durability: float = 0
    sub_compounding_quality: float = 0
    sub_operating_leverage: float = 0
    sub_innovation_investment: float = 0
    sub_capital_efficiency: float = 0
    # Growth-tier entry gate (src/portfolio/growth_gate.py): BOTH pillars must be present.
    durable_growth_pct: Optional[float] = None   # None = no usable revenue history
    quality_pillar: float = 0
    growth_gate_ok: bool = False
    growth_gate_reason: str = ""
    quality_measured: bool = False   # real return-on-capital AND operating-margin figures exist
    quality_failures: list[str] = field(default_factory=list)   # failures in substance (growth_gate)
    fundamentals_source: str = ""    # "fmp", "ibkr", "fmp+ibkr", or "" when there is none
    # Durability picks (Rain, 2026-10-24): the growth tier's five slots reserved for scarce-human-
    # labour businesses. `durable_gate_ok` = quality >= 50, durable growth >= 3%, cap >= $5B
    # (growth_gate.passes_durable_entry_gate); `durability_score` 0-100 from the screen's AI pass;
    # `durability_pick` = holds one of the protected slots this run.
    durable_gate_ok: bool = False
    durable_gate_reason: str = ""
    durability_score: Optional[float] = None
    durability_note: str = ""
    durability_pick: bool = False
    # Hand-pinned universe member (PortfolioConfig.permanent_members, src/portfolio/permanent.py):
    # in the growth tier every run, carried on the durability-pick rail. `durability_note` holds
    # its configured reason.
    permanent_member: bool = False
    dividend_yield: float = 0
    dividend_total_return_score: float = 0
    options_available: bool = False
    options_liquidity: float = 0
    chain_depth: int = 0
    avg_spread_pct: float = 0
    portfolio_score: float = 0
    options_score: float = 0
    tier: str = "growth"
    megatrend: str = ""
    rationale: str = ""
    fundamentals_complete: bool = True  # False when growth/val/quality all defaulted to 50 (no FMP+IBKR data)
    notes: list[str] = field(default_factory=list)


def _check_breakthrough_eligibility(symbol: str, score_market_cap: float = 0, *,
                                    currency: str = "USD", ceiling_usd: float | None = None,
                                    exchange: str | None = None) -> tuple[bool, str]:
    """
    For breakthrough-tier candidates ONLY: validate against quality floors.
    Returns (eligible, reason_if_not).

    Filters:
    - Reject ETFs (isEtf=true in FMP profile)
    - Reject if market_cap < 500M (use FMP profile mktCap as backup if score has 0)
    - Reject if any reverse stock split in the last 18 months
    - Reject if above `ceiling_usd` (v2 rules; the caller passes the entry ceiling for a new
      name and the retention ceiling for an existing member). Enforced for USD names only, on
      FMP's market cap. The scorer's own figure is the broker's, converted to dollars (see
      UniverseScreener._estimate_market_cap), but it can still be a price x 100M-shares guess
      when the broker has none, so the ceiling stays on FMP. Non-USD names rely on the prompt's
      ceiling.
    """
    from datetime import datetime, timedelta
    fmp_cap_usd = 0.0
    symbol = fmp_symbol(symbol, exchange, currency)   # ASML.AS, 7203.T ... bare for US listings

    # ── Profile: ETF check + market cap backup ──
    profile = _fmp_get("profile", symbol)
    if profile and len(profile) >= 1:
        try:
            p = profile[0]
            if p.get("isEtf") is True:
                return False, "ETF (isEtf=true)"
            # FMP's stable API calls it marketCap; "mktCap" was the legacy name and reading only
            # that one left this backup dead.
            mcap = p.get("marketCap") or p.get("mktCap") or 0
            if (currency or "USD").upper() == "USD":
                fmp_cap_usd = float(mcap or 0)
            if mcap and (not score_market_cap or score_market_cap == 0):
                score_market_cap = float(mcap)
        except Exception:
            pass

    if score_market_cap and score_market_cap < 500_000_000:
        return False, f"market_cap=${score_market_cap/1e6:.0f}M below $500M floor"

    if ceiling_usd and fmp_cap_usd > ceiling_usd:
        return False, (f"market_cap=${fmp_cap_usd/1e9:.0f}B above the "
                       f"${ceiling_usd/1e9:.0f}B size ceiling")

    # ── Stock splits: reverse split detection ──
    # Stable API name is "splits" ("historical-stock-splits" answers 404 for every symbol).
    splits = _fmp_get("splits", symbol)
    if splits and isinstance(splits, list):
        cutoff = datetime.utcnow() - timedelta(days=18 * 30)
        for s in splits:
            try:
                date_str = s.get("date") or ""
                if not date_str:
                    continue
                split_date = datetime.strptime(date_str[:10], "%Y-%m-%d")
                if split_date < cutoff:
                    continue
                num = float(s.get("numerator") or 0)
                den = float(s.get("denominator") or 0)
                if num > 0 and den > 0 and num < den:
                    label = s.get("label") or f"{int(num)}-for-{int(den)}"
                    return False, f"reverse split {label} on {date_str[:10]}"
            except Exception:
                continue

    return True, ""


def _smart_copy(contract):
    """The same listing routed SMART (same conId/currency), or None when it already is."""
    try:
        if str(getattr(contract, "exchange", "")).upper() == "SMART":
            return None
        c = Stock(contract.symbol, "SMART", contract.currency)
        c.conId = getattr(contract, "conId", 0) or 0
        c.primaryExchange = getattr(contract, "primaryExchange", "") or getattr(contract, "exchange", "")
        return c
    except Exception:
        return None


def _positive(v) -> bool:
    """True for a real, finite price above zero. ib_insync fills missing ticks with nan, which
    is truthy and compares False to 0 — `if not price or price <= 0` let nan straight through."""
    try:
        return v is not None and v == v and float(v) > 0
    except (TypeError, ValueError):
        return False


# FMP keys non-US listings by ticker + exchange suffix (ASML.AS, 7203.T, 0700.HK, ABF.L). The
# broker's exchange code -> FMP suffix. US listings (SMART/NYSE/NASDAQ..., USD) use the bare ticker.
_FMP_SUFFIX = {
    "AEB": ".AS", "IBIS": ".DE", "IBIS2": ".DE", "FWB": ".DE", "LSE": ".L", "LSEETF": ".L",
    "SEHK": ".HK", "TSEJ": ".T", "ASX": ".AX", "CPH": ".CO", "SGX": ".SI", "TASE": ".TA",
    "KRX": ".KS", "KSE": ".KS", "NSE": ".NS", "SBF": ".PA", "EBS": ".SW", "SWX": ".SW",
    "SFB": ".ST", "OSE": ".OL", "BVME": ".MI", "BM": ".MC", "HEX": ".HE", "VSE": ".VI",
    "TSE": ".TO", "MEXI": ".MX", "BVMF": ".SA", "WSE": ".WA", "ATH": ".AT", "ISE": ".IR",
}
# FMP labels London in pence and Tel Aviv in agorot but states market cap in POUNDS / SHEKELS
# (HSBC "GBp" 219,909,306,600 = GBP 220B; Elbit "ILA" 112,048,162,821 = ILS 112B).
_FMP_MINOR_UNIT_CCY = {"GBP": "GBP", "GBX": "GBP", "ILA": "ILS", "ZAC": "ZAR"}


_FMP_KNOWN_SUFFIXES = tuple(sorted(set(_FMP_SUFFIX.values()) | {".TO", ".HK"}))


def fmp_symbol(symbol, exchange, currency) -> str:
    """The FMP ticker for a broker listing: bare for US listings, exchange-suffixed elsewhere.

    Share-class dots become dashes (Stockholm "VOLV.B" -> "VOLV-B.ST", "INVE B" -> "INVE-B.ST");
    an internal name that already carries an FMP venue suffix (SU.PA) is returned as is."""
    sym = str(symbol or "").strip().upper().replace(" ", "-")
    if sym.endswith(_FMP_KNOWN_SUFFIXES):
        return sym                      # already suffixed (internal names like SU.PA)
    sym = sym.replace(".", "-")
    ex = str(exchange or "").upper()
    ccy = str(currency or "USD").upper()
    if ccy == "CAD" and ex in ("", "SMART", "TSE"):
        return f"{sym}.TO"
    if ex == "SEHK":
        return f"{sym.zfill(4)}.HK"
    suffix = _FMP_SUFFIX.get(ex)
    return f"{sym}{suffix}" if suffix else sym


def _fmp_profile_market_cap_usd(ib, contract) -> Optional[float]:
    """Market cap in US dollars from the FMP company profile, or None. The profile states the
    cap in the listing currency; it is converted with the broker's own rate (_usd_per_unit)."""
    ex = getattr(contract, "exchange", None)
    if not ex or str(ex).upper() == "SMART":
        ex = getattr(contract, "primaryExchange", None) or ex
    prof = _fmp_get("profile", fmp_symbol(getattr(contract, "symbol", ""), ex,
                                          getattr(contract, "currency", None)))
    if not prof or not isinstance(prof, list) or not isinstance(prof[0], dict):
        return None
    row = prof[0]
    cap = row.get("marketCap") or row.get("mktCap")
    if not cap or float(cap) <= 0:
        return None
    ccy = str(row.get("currency") or getattr(contract, "currency", None) or "USD")
    ccy = _FMP_MINOR_UNIT_CCY.get(ccy.upper(), ccy.upper())
    usd = _usd_per_unit(ib, ccy)
    return float(cap) * usd if usd else None


def _snapshot_market_cap(snapshot_xml: str | None) -> tuple[float | None, str | None]:
    """(market cap in MILLIONS, its currency) from the broker's ReportSnapshot, or (None, None).

    The figure is the MKTCAP ratio, stated in the listing's price currency (Ratios@PriceCurrency):
    Apple 4,869,932 USD, Lasertec 4,349,432 JPY, Lloyds 59,899 GBP. It sits in the
    'Income Statement' ratio group. The lookup used to search only 'Price and Volume', never
    found it, and every market cap since March 2026 was the fallback guess instead — price x 100M
    shares (Apple "$33B") — which rejected every stock priced under $10 at the $1B floor
    (Itau, Bradesco, Ambev, Lloyds, Barclays, Vodafone, Singtel ... 19 of 476 pool names)."""
    if not snapshot_xml:
        return None, None
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(snapshot_xml)
        ratios = root.find(".//Ratios")
        ccy = (ratios.get("PriceCurrency") if ratios is not None else None) or None
        for r in root.iter("Ratio"):
            if r.get("FieldName") == "MKTCAP" and r.text:
                v = float(r.text)
                return (v, ccy) if v > 0 else (None, None)
    except Exception:
        pass
    return None, None


# Rough dollar value of one unit, used ONLY when the broker quotes no rate for a listing currency
# (it reports rates for currencies the account holds and can price most others from an FX pair,
# but not all). Good enough for what market cap is used for here — a $1B / $500M floor and an
# ordering — and never used to size money.
_APPROX_USD_PER_UNIT = {"KRW": 0.00072, "INR": 0.0119, "TWD": 0.031, "BRL": 0.19, "MXN": 0.054,
                        "ILS": 0.27, "IDR": 0.000061, "CNY": 0.14, "CNH": 0.14, "NZD": 0.60,
                        "PLN": 0.26, "THB": 0.029, "MYR": 0.23}
_usd_per_unit_memo: dict[str, float | None] = {}


def _usd_per_unit(ib, currency: str | None) -> float | None:
    """Dollars per one unit of `currency`: the broker's own rates first, the rough table last."""
    ccy = (currency or "USD").upper()
    if ccy == "USD":
        return 1.0
    if ccy in _usd_per_unit_memo:
        return _usd_per_unit_memo[ccy]
    rate = None
    try:
        from src.portfolio import fx as _pfx
        from src.portfolio.buyer import resolve_fx_rate
        rates = _pfx.load_fx_rates()
        base = _pfx.base_ccy(rates)
        usd_to_base = 1.0 if base == "USD" else resolve_fx_rate(ib, "USD", base)
        ccy_to_base = resolve_fx_rate(ib, ccy, base)
        if usd_to_base and ccy_to_base:
            rate = float(ccy_to_base) / float(usd_to_base)
    except Exception as e:
        log.debug("screener_fx_rate_failed", currency=ccy, error=str(e))
    if not rate:
        rate = _APPROX_USD_PER_UNIT.get(ccy)
        if rate:
            log.info("screener_fx_rate_approximate", currency=ccy, usd_per_unit=rate)
    _usd_per_unit_memo[ccy] = rate
    return rate


class BrokerNotAnswering(RuntimeError):
    """The IBKR connection accepts requests but answers none of them.

    Seen 2026-10-05: the scheduled screen ran for 2h45m and scored nothing — every one of 579
    names raised a bare TimeoutError after exactly RequestTimeout (15 s). The cause was not the
    gateway but the calling thread: it was bound to the event loop of a connection that had been
    replaced by Sunday's gateway restart, so replies went to a loop nobody was running. A screen
    against a connection like that is worthless and holds the portfolio lock for hours; it must
    stop within a minute and say so, so the job can rebind, reconnect and try again."""


# Consecutive per-name timeouts that prove the connection is not answering. One or two are an
# ordinary slow name (31 of ~400 historical-data requests timed out in the 20:00 scan the same
# evening while everything else worked); eight in a row never happened on a live connection.
_BROKER_TIMEOUT_STREAK_ABORT = 8


def _is_timeout(e: BaseException) -> bool:
    return isinstance(e, (TimeoutError, asyncio.TimeoutError))


class UniverseScreener:
    def __init__(self, ib: IB):
        self.ib = ib
        self._reject_counts: dict[str, int] = {}
        self._timeout_streak = 0

    def _probe_broker(self) -> None:
        """Prove the connection answers before spending hours on it. One contract lookup that
        every working connection resolves instantly; a timeout here means NO name will score."""
        try:
            ok = self.ib.qualifyContracts(Stock("AAPL", "SMART", "USD"))
        except Exception as e:
            raise BrokerNotAnswering(
                f"portfolio IBKR connection not answering ({type(e).__name__}: {e or 'timeout'}) — "
                f"nothing scored") from e
        if not ok:
            raise BrokerNotAnswering("portfolio IBKR connection returned no contract for AAPL — nothing scored")

    def _note_score_error(self, symbol: str, e: BaseException, tier: str) -> None:
        """Record a per-name scoring failure WITH its type (a bare TimeoutError prints as an empty
        message) and abort the screen once timeouts come in an unbroken run."""
        print(f"  ❌ {symbol:8s} | Error: {type(e).__name__}: {e}")
        self._reject(symbol, "error", detail=f"{type(e).__name__}: {e}", tier=tier)
        if _is_timeout(e):
            self._timeout_streak += 1
            if self._timeout_streak >= _BROKER_TIMEOUT_STREAK_ABORT:
                raise BrokerNotAnswering(
                    f"portfolio IBKR connection not answering: {self._timeout_streak} names in a row "
                    f"timed out (last {symbol}) — screen stopped") from e
        else:
            self._timeout_streak = 0

    def _reject(self, symbol: str, category: str, detail: str = "", **fields):
        """Emit one structured screener_reject event + tally for the run summary.
        category is a stable bucket (no_data, below_min_market_cap, no_price,
        qualify_empty, etf, market_cap_floor, reverse_split, no_ibkr_data, …);
        fields carry the deciding value(s) (market_cap, threshold, price, tier)."""
        self._reject_counts[category] = self._reject_counts.get(category, 0) + 1
        # Retain the per-symbol record too (not just the count) so the run-log can show WHICH
        # names the scan proposed but the scorer/eligibility gate dropped, and why.
        if hasattr(self, "_rejects"):
            self._rejects.append(
                {"symbol": symbol, "category": category, "detail": detail or None, **fields})
        log.info("screener_reject", symbol=symbol, category=category,
                 detail=detail or None, **fields)

    def screen_all(
        self,
        regions: list[str] | None = None,
        min_market_cap: float = 1e9,
        growth_count: int = 60,
        dividend_count: int = 15,
        breakthrough_count: int = 25,
        options_count: int = 0,     # 0 = every gate-passer (Rain 2026-12-02); the options-side filter cuts
        durability_protect_count: int = 5,
        permanent_members: list[dict] | None = None,
    ) -> tuple[list[StockScore], list[StockScore]]:
        # Build merged universe (CANDIDATE_POOLS + discovered_pool - evicted)
        growth_universe = _get_growth_universe()
        # Permanent members (src/portfolio/permanent.py) — hand-pinned names kept in the growth
        # tier every run. Scored in Phase 1e, placed in Phase 3. Run-log record.
        _perm_members = [dict(m) for m in (permanent_members or []) if (m or {}).get("symbol")]
        self._permanent = {"members": [m["symbol"] for m in _perm_members], "scored": [],
                           "unscored": [], "displaced": []}
        # Durability picks (see the DURABILITY PICKS section above) — run-log record.
        self._durability = {"protect_count": int(durability_protect_count), "proposed": [],
                            "accepted": [], "rejected": [], "indexed": 0, "index_failed_batches": 0,
                            "picks": [], "displaced": []}

        if regions is None:
            regions = list(growth_universe.keys())

        all_scores: list[StockScore] = []
        self._reject_counts = {}  # reset per-run rejection tally
        self._rejects = []        # per-symbol reject records (for the run-log breakthrough_scan block)
        self._timeout_streak = 0
        self._probe_broker()      # BrokerNotAnswering here costs 15 s, not 2h45m (2026-10-05)

        print(f"\n{'='*60}")
        print(f"PHASE 1: Screening regular universe ({len(regions)} regions)")
        print(f"{'='*60}")

        for region in regions:
            pool = growth_universe.get(region)
            if not pool:
                continue
            print(f"\n── {region} — {len(pool['symbols'])} candidates ──")
            for symbol in pool["symbols"]:
                try:
                    score = self._score_stock(
                        symbol=str(symbol),
                        exchange=pool["exchange"],
                        currency=pool["currency"],
                    )
                    self._timeout_streak = 0
                    if score and score.market_cap >= min_market_cap:
                        all_scores.append(score)
                        status = "✅" if score.options_available else "⛔"
                        print(f"  {status} {score.symbol:8s} | Port: {score.portfolio_score:5.1f} | Opts: {score.options_score:5.1f} | MCap: ${score.market_cap/1e9:6.1f}B | Div: {score.dividend_yield:.1f}%")
                    elif not score:
                        self._reject(str(symbol), "no_data", tier="growth")
                        print(f"  ⛔ {symbol:8s} | no data (score=None)")
                    else:
                        self._reject(str(symbol), "below_min_market_cap", tier="growth",
                                     market_cap=score.market_cap, threshold=min_market_cap)
                        print(f"  ⛔ {symbol:8s} | MCap ${score.market_cap/1e9:.2f}B < ${min_market_cap/1e9:.1f}B floor")
                except BrokerNotAnswering:
                    raise
                except Exception as e:
                    self._note_score_error(str(symbol), e, "growth")
                time.sleep(0.3)

        print(f"\n{'='*60}")
        print(f"\n{'='*60}")
        print(f"PHASE 1b: Screening dedicated dividend candidates")
        print(f"{'='*60}")

        dividend_universe = _get_dividend_universe()
        for region, pool in dividend_universe.items():
            print(f"\n\u2500\u2500 {region} \u2014 {len(pool['symbols'])} candidates \u2500\u2500")
            for symbol in pool["symbols"]:
                if any(s.symbol == str(symbol) for s in all_scores):
                    continue
                try:
                    score = self._score_stock(
                        symbol=str(symbol),
                        exchange=pool["exchange"],
                        currency=pool["currency"],
                    )
                    self._timeout_streak = 0
                    if score and score.market_cap >= min_market_cap:
                        all_scores.append(score)
                        status = "\u2705 " if score.options_available else "\u26d4 "
                        print(f"  {status} {score.symbol:8s} | Port: {score.portfolio_score:5.1f} | Div: {score.dividend_yield:.1f}% | MCap: ${score.market_cap/1e9:6.1f}B")
                    elif not score:
                        self._reject(str(symbol), "no_data", tier="dividend")
                        print(f"  \u26d4  {symbol:8s} | no data (score=None)")
                    else:
                        self._reject(str(symbol), "below_min_market_cap", tier="dividend",
                                     market_cap=score.market_cap, threshold=min_market_cap)
                        print(f"  \u26d4  {symbol:8s} | MCap ${score.market_cap/1e9:.2f}B < ${min_market_cap/1e9:.1f}B floor")
                except BrokerNotAnswering:
                    raise
                except Exception as e:
                    self._note_score_error(str(symbol), e, "dividend")
                time.sleep(0.3)

        if _perm_members:
            print(f"\n{'='*60}")
            print(f"PHASE 1e: Permanent members ({len(_perm_members)} hand-pinned, kept regardless of score)")
            print(f"{'='*60}")
            from src.portfolio.permanent import permanent_rationale as _perm_rationale
            for m in _perm_members:
                sym = str(m["symbol"]).strip()
                sc = next((x for x in all_scores if x.symbol == sym), None)
                if sc is None:
                    try:
                        sc = self._score_stock(symbol=sym, exchange=m.get("exchange") or "SMART",
                                               currency=m.get("currency") or "USD")
                        self._timeout_streak = 0
                    except BrokerNotAnswering:
                        raise
                    except Exception as e:
                        self._note_score_error(sym, e, "growth")
                        sc = None
                    if sc is not None:
                        all_scores.append(sc)       # no market-cap floor: permanent means permanent
                if sc is None:
                    # Not scorable this run — the row the buyer keeps on the watchlist stays (the
                    # scheduler never deletes a permanent member); it just carries last month's scores.
                    self._permanent["unscored"].append(sym)
                    self._reject(sym, "no_data", tier="growth", source="permanent")
                    print(f"  ⛔ {sym:8s} | no data this run — watchlist row kept as is")
                    continue
                sc.permanent_member = True
                if m.get("name") and not sc.name:
                    sc.name = str(m["name"])
                sc.durability_note = _perm_rationale(m)[len("Permanent member — "):]
                self._permanent["scored"].append(sym)
                print(f"  📌 {sym:8s} | Port: {sc.portfolio_score:5.1f} | MCap: ${sc.market_cap/1e9:6.1f}B | {sc.durability_note[:70]}")

        print(f"PHASE 1d: Durability discovery via AI (scarce-human-labour names outside the pools)")
        print(f"{'='*60}")
        if durability_protect_count > 0:
            try:
                _dur_cache = _load_durability_cache()
                _dur_incumbents = [str(x) for x in (_dur_cache.get("picks") or [])]
                _dur_excl = sorted({s.symbol for s in all_scores}
                                   | {str(sym) for pool in growth_universe.values() for sym in pool["symbols"]}
                                   | {str(sym) for pool in _get_dividend_universe().values() for sym in pool["symbols"]})
                _dur_props = _get_durability_candidates(_dur_excl, _dur_incumbents)
                self._durability["proposed"] = [c.get("symbol") for c in _dur_props if c.get("symbol")]
                _dur_additions = {"growth": []}
                _dur_audit = None
                try:
                    from src.core.database import get_session_factory as _gsf
                    _dur_audit = _gsf()()
                except Exception as _e:
                    log.warning("durability_audit_session_unavailable", error=str(_e))
                for c in _dur_props:
                    sym = c.get("symbol")
                    if not sym or any(s.symbol == sym for s in all_scores):
                        continue
                    try:
                        sc = self._score_stock(symbol=sym, exchange=c.get("exchange", "SMART"),
                                               currency=c.get("currency", "USD"))
                        self._timeout_streak = 0
                    except BrokerNotAnswering:
                        raise
                    except Exception as e:
                        self._note_score_error(sym, e, "growth")
                        continue
                    if sc is None:
                        self._reject(sym, "no_data", tier="growth", source="durability")
                        continue
                    if not sc.durable_gate_ok:
                        self._reject(sym, "durability_gate", detail=sc.durable_gate_reason, tier="growth",
                                     source="durability", score=sc.portfolio_score)
                        self._durability["rejected"].append({"symbol": sym, "reason": sc.durable_gate_reason})
                        print(f"  ⛔ {sym:8s} | {sc.durable_gate_reason}")
                        continue
                    sc.tier = "growth"
                    sc.durability_note = str(c.get("thesis") or c.get("labour_moat") or "")[:300]
                    all_scores.append(sc)
                    self._durability["accepted"].append(sym)
                    _dur_additions["growth"].append({
                        "symbol": sym, "exchange": sc.exchange, "currency": sc.currency,
                        "region": _growth_region_for(sc.exchange, sc.currency),
                        "score": float(sc.forward_growth_score or 0.0),
                        "added_date": datetime.utcnow().strftime("%Y-%m-%d"),
                        "thesis": ("durability: " + str(c.get("thesis") or ""))[:300]})
                    if _dur_audit is not None:
                        try:
                            from src.portfolio.models import AugmentationAudit as _AA
                            _dur_audit.add(_AA(run_date=datetime.utcnow(), tier="growth", proposed_symbol=sym,
                                               proposed_score=float(sc.forward_growth_score or 0.0),
                                               cutoff_score=0.0, accepted=True, reason="durability_discovery",
                                               notes=f"thesis: {str(c.get('thesis') or '')[:300]}",
                                               raw_proposal_json=json.dumps(c, default=str)))
                        except Exception as _e:
                            log.warning("durability_audit_row_failed", symbol=sym, error=str(_e))
                    print(f"  ✅ {sym:8s} | Port: {sc.portfolio_score:5.1f} | growth {sc.durable_growth_pct or 0:.1f}% | "
                          f"quality {sc.quality_pillar:.0f} | MCap ${sc.market_cap/1e9:.1f}B")
                    time.sleep(0.3)
                if _dur_audit is not None:
                    try:
                        _dur_audit.commit()
                    except Exception as _e:
                        _dur_audit.rollback(); log.warning("durability_audit_commit_failed", error=str(_e))
                    finally:
                        _dur_audit.close()
                if _dur_additions["growth"]:
                    _persist_augmentation_acceptances(_dur_additions)
                print(f"  Durability discovery: {len(self._durability['accepted'])} accepted of "
                      f"{len(self._durability['proposed'])} proposed")
            except BrokerNotAnswering:
                raise
            except Exception as e:
                print(f"  ❌ Durability discovery phase failed: {type(e).__name__}: {e}")
                log.warning("durability_discovery_phase_failed", error=str(e))
        else:
            print("  (off — durability_protect_count = 0)")

        print(f"\n{'='*60}")
        print(f"PHASE 2: Breakthrough scan via AI")
        print(f"{'='*60}")

        breakthrough_candidates = _get_breakthrough_candidates()
        # What the AI scan proposed this run — retained for the run-log so proposed-vs-dropped is visible.
        self._breakthrough_proposed = [c.get("symbol") for c in breakthrough_candidates if c.get("symbol")]
        breakthrough_scores: list[StockScore] = []
        # 4b: accumulate metadata for call B; persist hook deferred to post-loop
        breakthrough_fresh_meta: list[dict] = []

        # v2 rules (one switch with the v2 prompt): size ceiling + graduation to the growth tier.
        _v2_rules = BREAKTHROUGH_PROMPT_VERSION == "v2"
        self._breakthrough_graduated: list[dict] = []
        _grad_additions: list[dict] = []
        _entry_ceiling = _retention_ceiling = None
        _member_syms: set = set()
        _growth_cutoff_bt = 0.0
        if _v2_rules:
            try:
                _entry_ceiling, _retention_ceiling, _ceil_note = breakthrough_ceilings()
                _member_syms = {e.get("symbol") for e in _load_breakthrough_anchor() if e.get("symbol")}
                _div_syms_bt = {str(sym) for pool in _get_dividend_universe().values() for sym in pool["symbols"]}
                _growth_cutoff_bt = _growth_cutoff_score(all_scores, _div_syms_bt, growth_count)
                print(f"  Size ceiling: new names <= ${_entry_ceiling/1e9:.0f}B, existing members "
                      f"<= ${_retention_ceiling/1e9:.0f}B ({_ceil_note}). "
                      f"Graduation to growth above score {_growth_cutoff_bt:.1f}.")
            except Exception as _e_v2:
                # Never let the new rules stop the scan: fall back to v1 behaviour for this run.
                print(f"  ⚠ v2 breakthrough rules unavailable this run ({type(_e_v2).__name__}: {_e_v2})")
                _v2_rules, _entry_ceiling, _retention_ceiling = False, None, None

        def _graduate(_score, _exchange, _currency, _thesis) -> None:
            """Hand a breakthrough candidate with growth-tier financials to the growth tier."""
            if any(_g["symbol"] == _score.symbol for _g in self._breakthrough_graduated):
                return  # already handed over this run (a member that was also proposed fresh)
            _score.tier = "growth"
            # Guard against a second copy: if the symbol is somehow already among the scored
            # growth candidates, the growth tier already has it — just keep it out of this tier.
            if not any(_s.symbol == _score.symbol for _s in all_scores):
                all_scores.append(_score)
            _grad_additions.append({
                "symbol": _score.symbol, "exchange": _exchange, "currency": _currency,
                "region": _growth_region_for(_exchange, _currency),
                "score": float(_score.portfolio_score or 0.0),
                "added_date": datetime.utcnow().strftime("%Y-%m-%d"),
                "thesis": f"Graduated from the breakthrough tier (growth-tier financials). {(_thesis or '')[:300]}",
            })
            self._breakthrough_graduated.append({
                "symbol": _score.symbol, "score": _score.portfolio_score,
                "durable_growth_pct": (None if _score.durable_growth_pct is None
                                       else round(_score.durable_growth_pct, 1)),
                "quality": _score.quality_pillar})
            log.info("screener_breakthrough_graduated", symbol=_score.symbol,
                     score=_score.portfolio_score, cutoff=_growth_cutoff_bt)
            print(f"  🎓 {_score.symbol:8s} | growth-tier financials (score {_score.portfolio_score:.1f} "
                  f"> {_growth_cutoff_bt:.1f}) — moved to the growth tier")

        for candidate in breakthrough_candidates:
            symbol = candidate.get("symbol", "")
            if not symbol:
                continue
            try:
                score = self._score_stock(
                    symbol=symbol,
                    exchange=candidate.get("exchange", "SMART"),
                    currency=candidate.get("currency", "USD"),
                )
                if score:
                    _is_member = symbol in _member_syms
                    eligible, reject_reason = _check_breakthrough_eligibility(
                        symbol, score.market_cap, currency=candidate.get("currency", "USD"),
                        exchange=candidate.get("exchange", "SMART"),
                        ceiling_usd=((_retention_ceiling if _is_member else _entry_ceiling)
                                     if _v2_rules else None))
                    if not eligible:
                        print(f"  ⛔  {symbol:8s} | REJECTED: {reject_reason}")
                        self._reject(symbol, _reject_category(reject_reason), detail=reject_reason,
                                     tier="breakthrough", market_cap=score.market_cap)
                        continue
                    if _v2_rules and _graduates_to_growth(score, _growth_cutoff_bt):
                        _graduate(score, candidate.get("exchange", "SMART"),
                                  candidate.get("currency", "USD"),
                                  candidate.get("thesis", "") or candidate.get("rationale", ""))
                        continue
                    score.tier = "breakthrough"
                    score.megatrend = candidate.get("megatrend", "")
                    score.rationale = candidate.get("rationale", "")
                    if score.name == symbol:
                        score.name = candidate.get("name", symbol)
                    if score.sector == "Unknown":
                        score.sector = candidate.get("sector", "Unknown")
                    breakthrough_scores.append(score)
                    # 4b: accumulate metadata; persistence happens AFTER call B selection
                    breakthrough_fresh_meta.append({
                        "symbol": symbol,
                        "exchange": candidate.get("exchange", "SMART"),
                        "currency": candidate.get("currency", "USD"),
                        "name": score.name,
                        "megatrend": score.megatrend,
                        "thesis": candidate.get("thesis", "") or candidate.get("rationale", ""),
                    })
                    status = "✅" if score.options_available else "⛔"
                    print(f"  {status} {score.symbol:8s} | MCap: ${score.market_cap/1e9:5.1f}B | {score.megatrend}")
                else:
                    print(f"  ⛔ {symbol:8s} | No IBKR data")
                    self._reject(symbol, "no_ibkr_data", tier="breakthrough")
            except Exception as e:
                print(f"  ❌ {symbol:8s} | Error: {e}")
            time.sleep(0.3)

        # 4b: anchored 30->25 selection (Big-Ticket #2).
        # Loads prior-run anchor (max last_run_at), calls Claude with fresh+anchor,
        # writes audit row, then filters breakthrough_scores to selected 25 and
        # persists only those to discovered_pool.yaml. On any failure, leaves
        # breakthrough_scores untouched and skips persistence (fresh-as-is).
        try:
            from datetime import datetime as _dt_sel
            from src.core.database import get_session_factory as _gsf_sel
            _run_date_sel = _dt_sel.now()
            _anchor_sel = _load_breakthrough_anchor()
            if _v2_rules and _retention_ceiling:
                # Retention ceiling: an existing member above it leaves the tier here, BEFORE the
                # selection call, so it cannot be re-picked from the pool of past names. USD names
                # only (same reason as in _check_breakthrough_eligibility).
                _kept_anchor = []
                for _e_anchor in _anchor_sel:
                    _sym_anchor = _e_anchor.get("symbol")
                    _cap_anchor = 0.0
                    if (_e_anchor.get("currency") or "USD").upper() == "USD":
                        try:
                            _p_anchor = _fmp_get("profile", fmp_symbol(
                                _sym_anchor, _e_anchor.get("exchange"), _e_anchor.get("currency"))) or []
                            _cap_anchor = float((_p_anchor[0] or {}).get("marketCap") or 0) if _p_anchor else 0.0
                        except Exception:
                            _cap_anchor = 0.0
                    if _cap_anchor > _retention_ceiling:
                        _why_anchor = (f"market_cap=${_cap_anchor/1e9:.0f}B above the "
                                       f"${_retention_ceiling/1e9:.0f}B size ceiling for existing members")
                        print(f"  ⛔  {_sym_anchor:8s} | LEAVES THE TIER: {_why_anchor}")
                        self._reject(_sym_anchor, "market_cap_ceiling", detail=_why_anchor,
                                     tier="breakthrough", market_cap=_cap_anchor)
                    else:
                        _kept_anchor.append(_e_anchor)
                _anchor_sel = _kept_anchor
            # Graduation of existing members happens HERE, before the selection call, so the
            # selection fills all 25 slots from names that are staying. (Doing it after the
            # selection would leave the tier short by however many members graduated.) Each
            # member is scored once and the score is reused in Step 2 below.
            _anchor_scores: dict = {}
            if _v2_rules:
                _fresh_scored = {s.symbol for s in breakthrough_scores}
                _graduated_syms = {g["symbol"] for g in self._breakthrough_graduated}
                _staying_anchor = []
                for _e_anchor in _anchor_sel:
                    _sym_anchor = _e_anchor.get("symbol")
                    if _sym_anchor in _graduated_syms:
                        continue                      # graduated as a fresh proposal a moment ago
                    if _sym_anchor in _fresh_scored:
                        _staying_anchor.append(_e_anchor)   # scored in the fresh loop, did not graduate
                        continue
                    try:
                        _sc_anchor = self._score_stock(
                            symbol=_sym_anchor,
                            exchange=_e_anchor.get("exchange", "SMART"),
                            currency=_e_anchor.get("currency", "USD"),
                        )
                    except Exception as _e_sc:
                        print(f"  ⚠ member pre-score failed for {_sym_anchor}: {type(_e_sc).__name__}: {_e_sc}")
                        _sc_anchor = None
                    time.sleep(0.3)
                    if _sc_anchor is not None and _graduates_to_growth(_sc_anchor, _growth_cutoff_bt):
                        _graduate(_sc_anchor, _e_anchor.get("exchange", "SMART"),
                                  _e_anchor.get("currency", "USD"), _e_anchor.get("thesis_latest", ""))
                        continue
                    if _sc_anchor is not None:
                        _anchor_scores[_sym_anchor] = _sc_anchor
                    _staying_anchor.append(_e_anchor)
                _anchor_sel = _staying_anchor
            _audit_session_sel = _gsf_sel()()
            try:
                _sel_result = _run_breakthrough_selection(
                    fresh=breakthrough_fresh_meta,
                    anchor=_anchor_sel,
                    audit_session=_audit_session_sel,
                    run_date=_run_date_sel,
                )
                _audit_session_sel.commit()
            finally:
                _audit_session_sel.close()
            _selected_syms = _sel_result["selected_symbols"]
            _pre_count = len(breakthrough_scores)
            # Step 1: filter breakthrough_scores to fresh-selected names
            breakthrough_scores = [s for s in breakthrough_scores if s.symbol in _selected_syms]
            _fresh_meta_by_sym = {m["symbol"]: m for m in breakthrough_fresh_meta}
            _anchor_by_sym = {e.get("symbol"): e for e in _anchor_sel if e.get("symbol")}
            _anchor_only_selected = _selected_syms - set(_fresh_meta_by_sym.keys())
            # Step 2: score anchor-only selected names and append to breakthrough_scores
            _anchor_scored = 0
            _anchor_score_failed = 0
            for _sym_ao in _anchor_only_selected:
                _entry_ao = _anchor_by_sym.get(_sym_ao)
                if not _entry_ao:
                    continue
                _exch_ao = _entry_ao.get("exchange", "SMART")
                _curr_ao = _entry_ao.get("currency", "USD")
                try:
                    _score_ao = _anchor_scores.get(_sym_ao) or self._score_stock(
                        symbol=_sym_ao,
                        exchange=_exch_ao,
                        currency=_curr_ao,
                    )
                    if _score_ao is None:
                        raise ValueError("_score_stock returned None")
                    if _v2_rules and _graduates_to_growth(_score_ao, _growth_cutoff_bt):
                        # An existing member that has earned growth-tier financials. Not appended
                        # to the breakthrough tier and not refreshed in the anchor (Step 3), so
                        # it drops out of next month's anchor on its own.
                        _graduate(_score_ao, _exch_ao, _curr_ao, _entry_ao.get("thesis_latest", ""))
                        _selected_syms = _selected_syms - {_sym_ao}
                        continue
                    _score_ao.tier = "breakthrough"
                    _score_ao.megatrend = _entry_ao.get("megatrend", "")
                    _score_ao.rationale = _entry_ao.get("thesis_latest", "")
                    if _score_ao.name == _sym_ao:
                        _score_ao.name = _entry_ao.get("name", _sym_ao)
                    breakthrough_scores.append(_score_ao)
                    _anchor_scored += 1
                except Exception as _se_ao:
                    print(f"  ⚠ anchor-only score failed for {_sym_ao}: {type(_se_ao).__name__}: {_se_ao}")
                    _anchor_score_failed += 1
            # Step 3: persist ALL selected (fresh + anchor-only) so last_run_at refreshes
            _persisted = 0
            _persist_failed = 0
            for _sym_p in _selected_syms:
                _meta_p = _fresh_meta_by_sym.get(_sym_p)
                if _meta_p:
                    _exchange = _meta_p["exchange"]
                    _currency = _meta_p["currency"]
                    _name = _meta_p["name"]
                    _megatrend = _meta_p["megatrend"]
                    _thesis = _meta_p["thesis"]
                else:
                    _entry_p = _anchor_by_sym.get(_sym_p)
                    if not _entry_p:
                        continue
                    _exchange = _entry_p.get("exchange", "SMART")
                    _currency = _entry_p.get("currency", "USD")
                    _name = _entry_p.get("name", _sym_p)
                    _megatrend = _entry_p.get("megatrend", "")
                    _thesis = _entry_p.get("thesis_latest", "")
                try:
                    _persist_breakthrough_appearance(
                        symbol=_sym_p,
                        exchange=_exchange,
                        currency=_currency,
                        name=_name,
                        megatrend=_megatrend,
                        thesis=_thesis,
                        run_date=_run_date_sel,
                    )
                    _persisted += 1
                except Exception as _pe:
                    print(f"  ⚠ breakthrough_history hook failed for {_sym_p}: {_pe}")
                    _persist_failed += 1
            print(f"  📒  breakthrough selection: kept {len(breakthrough_scores)}/{_pre_count} "
                  f"(fresh-kept + anchor-scored {_anchor_scored}, failed {_anchor_score_failed}; "
                  f"persisted {_persisted}/{len(_selected_syms)}, persist-failed {_persist_failed}; "
                  f"fallback={_sel_result['fallback_used']}, notes={_sel_result['notes']!r})")
        except Exception as _se:
            print(f"  ⚠ breakthrough selection wrapper failed: {type(_se).__name__}: {_se}")
            print(f"  ⚠ leaving breakthrough_scores untouched ({len(breakthrough_scores)} entries), skipping persist")

        # Graduates join the growth candidate pool, so from next month they are scored with the
        # growth names and the breakthrough scan is told not to propose them.
        if _grad_additions:
            try:
                _persist_augmentation_acceptances({"growth": _grad_additions, "dividend": []})
            except Exception as _e_grad:
                print(f"  ⚠ could not persist graduates to the growth pool: {type(_e_grad).__name__}: {_e_grad}")

        # Step B: trim breakthrough_history pool to cap, protecting recent names.
        # Fires once per screener run, after all breakthrough names have been
        # persisted. Best-effort: failure logged, scan continues.
        try:
            _evict_breakthrough_overflow()
        except Exception as _e:
            print(f"  ⚠ breakthrough_history evict hook failed: {_e}")

        # ──────────────────────────────────────────────────────────────────
        # PHASE 2.5: Augmentation (Claude-driven swap proposals)
        # ──────────────────────────────────────────────────────────────────
        # Default OFF — manually flip AUGMENTATION_ENABLED at module top to enable.
        # When enabled, asks Claude for high-conviction names that would beat the
        # current rank-60 (growth) / rank-15 (dividend) cutoffs. Each proposal is
        # scored, audit-logged, and accepted if score > cutoff (margin = 0).
        if AUGMENTATION_ENABLED:
            from datetime import datetime as _dt
            # Lazy import — matches codebase pattern
            from src.core.database import get_session_factory

            print(f"\n{'='*60}")
            print(f"PHASE 2.5: Augmentation (Claude swap proposals)")
            print(f"{'='*60}")

            run_date = _dt.utcnow()
            pending_yaml_additions = {"growth": [], "dividend": []}
            non_breakthrough = [s for s in all_scores if s.tier != "breakthrough"]

            # Split same way PHASE 3 does (yield routing)
            _div_universe_aug = _get_dividend_universe()
            _div_pool_syms_aug = {str(sym) for pool in _div_universe_aug.values() for sym in pool["symbols"]}
            # Gated: the AI's proposals compete against names that can actually be members.
            growth_pool = [s for s in non_breakthrough
                          if s.symbol not in _div_pool_syms_aug and s.dividend_yield <= 2.5
                          and s.growth_gate_ok]
            dividend_pool = [s for s in non_breakthrough
                            if s.symbol in _div_pool_syms_aug or s.dividend_yield > 2.5]

            # Sort each pool by its tier-relevant metric
            growth_pool.sort(key=lambda s: s.forward_growth_score or 0.0, reverse=True)
            dividend_pool.sort(key=lambda s: s.dividend_total_return_score or 0.0, reverse=True)

            # Build exclusion set: every symbol already considered (across all tiers + pools)
            _growth_universe_aug = _get_growth_universe()
            _growth_universe_syms = {str(sym) for pool in _growth_universe_aug.values() for sym in pool["symbols"]}
            exclusion = _growth_universe_syms | _div_pool_syms_aug | {s.symbol for s in all_scores}

            # Open audit session
            audit_session = get_session_factory()()
            try:
                # ── Growth tier augmentation ──
                if growth_pool:
                    top_60 = growth_pool[:growth_count]
                    ranks_61_120 = growth_pool[growth_count:growth_count + 60]
                    # The entry gate can leave the tier SHORT of growth_count — that is exactly
                    # when new names are most needed, so augmentation must still run (it used to
                    # be skipped below 60 candidates). With free slots there is nobody to beat:
                    # the cutoff is 0 and any proposal that passes the gate is admitted.
                    _tier_full = len(growth_pool) >= growth_count
                    cutoff_growth = (top_60[-1].forward_growth_score or 0.0) if _tier_full else 0.0
                    print(f"\n  Growth: cutoff={cutoff_growth:.1f} "
                          f"({len(growth_pool)} gate-passing candidates for {growth_count} slots"
                          f"{'' if _tier_full else ' — tier under-filled, any gate-passing proposal is admitted'})")

                    proposals = _get_growth_swaps(top_60, ranks_61_120, cutoff_growth, exclusion)
                    # Fix C: client-side dedup against exclusion before scoring/audit
                    _pre_filter_n = len(proposals)
                    proposals = [p for p in proposals if p.get("symbol") and p.get("symbol") not in exclusion]
                    if _pre_filter_n != len(proposals):
                        print(f"  Growth: filtered {_pre_filter_n - len(proposals)} duplicate proposals (already in universe)")
                    accepted_count = 0
                    for prop in proposals:
                        if _process_augmentation_proposal(prop, "growth", cutoff_growth, all_scores, audit_session, run_date, pending_yaml_additions, screener=self):
                            accepted_count += 1
                            exclusion.add(prop.get("symbol", ""))  # don't propose same symbol for dividend tier
                    print(f"  Growth: {accepted_count}/{len(proposals)} proposals accepted")
                else:
                    print(f"\n  Growth: skipped (no candidate passed the growth gate)")

                # ── Dividend tier augmentation ──
                if len(dividend_pool) >= 15:
                    top_15 = dividend_pool[:15]
                    ranks_16_45 = dividend_pool[15:45]
                    cutoff_div = top_15[-1].dividend_total_return_score or 0.0
                    print(f"\n  Dividend: cutoff={cutoff_div:.1f} (rank-15 of {len(dividend_pool)} candidates)")

                    proposals = _get_dividend_swaps(top_15, ranks_16_45, cutoff_div, exclusion)
                    # Fix C: client-side dedup against exclusion before scoring/audit
                    _pre_filter_n = len(proposals)
                    proposals = [p for p in proposals if p.get("symbol") and p.get("symbol") not in exclusion]
                    if _pre_filter_n != len(proposals):
                        print(f"  Dividend: filtered {_pre_filter_n - len(proposals)} duplicate proposals (already in universe)")
                    accepted_count = 0
                    for prop in proposals:
                        if _process_augmentation_proposal(prop, "dividend", cutoff_div, all_scores, audit_session, run_date, pending_yaml_additions, screener=self):
                            accepted_count += 1
                    print(f"  Dividend: {accepted_count}/{len(proposals)} proposals accepted")
                else:
                    print(f"\n  Dividend: skipped (only {len(dividend_pool)} candidates, need 15+)")

                audit_session.commit()
                print(f"\n  Audit log committed.")
                # Persist accepted symbols to discovered_pool.yaml so future runs see them
                _persist_augmentation_acceptances(pending_yaml_additions)
                # Evict overflow if pool grew beyond caps
                _evict_overflow_from_discovered_pool()
            except Exception as e:
                audit_session.rollback()
                print(f"\n  ❌ Augmentation failed: {type(e).__name__}: {e}")
                # Don't re-raise — augmentation is best-effort, screener should still complete
            finally:
                audit_session.close()

        print(f"\n{'='*60}")
        print(f"PHASE 2.6: Durability index (AI rubric, 40 names per call)")
        print(f"{'='*60}")
        _dur_scores: dict = {}
        if durability_protect_count > 0:
            try:
                _div_syms_idx = {str(sym) for pool in _get_dividend_universe().values() for sym in pool["symbols"]}
                _idx_cands = [s for s in all_scores
                              if s.tier != "breakthrough" and s.symbol not in _div_syms_idx
                              and (s.dividend_yield or 0.0) <= 2.5 and s.durable_gate_ok]
                _prev_picks = [str(x) for x in (_load_durability_cache().get("picks") or [])]
                _dur_scores, _failed = _assess_durability_index(_idx_cands, _prev_picks)
                for s_ in _idx_cands:
                    v = _dur_scores.get(s_.symbol)
                    if v is not None:
                        s_.durability_score = float(v.get("score", 0.0))
                        if not s_.durability_note:
                            s_.durability_note = str(v.get("note") or "")[:200]
                self._durability["indexed"] = sum(1 for s_ in _idx_cands if s_.durability_score is not None)
                self._durability["index_failed_batches"] = _failed
                print(f"  {self._durability['indexed']} of {len(_idx_cands)} durable-gate names scored"
                      f"{f', {_failed} batch(es) failed (cached scores used where available)' if _failed else ''}")
                for s_ in sorted((x for x in _idx_cands if x.durability_score is not None),
                                 key=lambda x: -x.durability_score)[:12]:
                    print(f"    {s_.symbol:8s} durability {s_.durability_score:5.1f} | growth score {s_.portfolio_score:5.1f} | {s_.durability_note[:70]}")
            except Exception as e:
                print(f"  ❌ Durability index failed: {type(e).__name__}: {e}")
                log.warning("durability_index_phase_failed", error=str(e))

        print(f"\n{'='*60}")
        print(f"PHASE 3: Building portfolio universe")
        print(f"{'='*60}")

        # Names whose home market this account cannot trade are rerouted to a US listing of
        # the same company, or dropped. Applied HERE, before tier selection, so a
        # substituted name competes on merit under its US ticker and a dropped one frees
        # its slot for the next candidate instead of leaving a hole in the roster. Doing it
        # here also covers the options universe for free — that list is re-ranked out of
        # portfolio_universe a few lines below, and a stock we cannot buy is a stock we
        # cannot wheel either.
        all_scores = enforce_stock_venue_policy(all_scores, self.ib)
        breakthrough_scores = enforce_stock_venue_policy(breakthrough_scores, self.ib)

        # Include both DIVIDEND_CANDIDATES symbols AND discovered_pool dividend names
        _dividend_universe = _get_dividend_universe()
        _dividend_pool_symbols = {str(sym) for pool in _dividend_universe.values() for sym in pool["symbols"]}
        dividend_candidates = [s for s in all_scores if s.tier != "breakthrough" and (s.symbol in _dividend_pool_symbols or s.dividend_yield > 2.5)]
        growth_candidates = [s for s in all_scores if s.tier != "breakthrough" and s.symbol not in _dividend_pool_symbols and s.dividend_yield <= 2.5]

        # ── Growth-tier entry gate (src/portfolio/growth_gate.py) ──────────────────────────
        # The tier holds names with BOTH quality and growth; if one is missing the name is not
        # wanted, however high its blended score. Applied BEFORE ranking, so a failing name
        # frees its slot and the tier may run short of growth_count rather than take filler.
        # A held name rejected here is frozen by the buyer (no new capital, never sold); the
        # monthly review decides separately whether it is a real drop-off worth a sell card.
        _gate_failed = [s for s in growth_candidates if not s.growth_gate_ok]
        growth_candidates = [s for s in growth_candidates if s.growth_gate_ok]
        for s in sorted(_gate_failed, key=lambda s: s.portfolio_score, reverse=True):
            self._reject(
                s.symbol, "growth_gate", detail=s.growth_gate_reason, tier="growth",
                durable_growth_pct=(None if s.durable_growth_pct is None else round(s.durable_growth_pct, 1)),
                quality=s.quality_pillar, score=s.portfolio_score,
                quality_failures=list(getattr(s, "quality_failures", []) or []))
        print(f"\n  Growth gate (durable growth >= {growth_gate.GROWTH_FLOOR_PCT:.0f}%, "
              f"quality >= {growth_gate.QUALITY_FLOOR:.0f}): "
              f"{len(growth_candidates)} pass, {len(_gate_failed)} fail")
        for s in sorted(_gate_failed, key=lambda s: s.portfolio_score, reverse=True)[:40]:
            print(f"    ⛔ {s.symbol:8s} | score {s.portfolio_score:5.1f} | {s.growth_gate_reason}")
        if len(growth_candidates) < growth_count:
            print(f"  ⚠ growth tier under-filled: {len(growth_candidates)} of {growth_count} slots "
                  f"(no filler — the gate is the rule)")

        dividend_candidates.sort(key=lambda s: s.dividend_total_return_score, reverse=True)
        growth_candidates.sort(key=lambda s: s.portfolio_score, reverse=True)
        breakthrough_scores.sort(key=lambda s: s.market_cap, reverse=True)

        for s in growth_candidates:
            s.tier = "growth"
        for s in dividend_candidates:
            s.tier = "dividend"

        # Dedup: a stock can be in CANDIDATE_POOLS (scored as growth/dividend) AND
        # returned by Claude's breakthrough scan. Without dedup, the same symbol
        # ends up in two tiers and Phase 2 reclassifies it back-and-forth in the
        # same run. Breakthrough wins — Claude's curated thesis assignment is
        # more specific than the pool-membership default.
        breakthrough_symbols = {s.symbol for s in breakthrough_scores}
        growth_candidates = [s for s in growth_candidates if s.symbol not in breakthrough_symbols]
        dividend_candidates = [s for s in dividend_candidates if s.symbol not in breakthrough_symbols]

        # Full ranked candidate lists per tier (Rain, 2026-11-04): the portfolio page uses them to
        # show the drop-out triangle only for a held name that fell OUT OF REACH of its tier
        # (growth beyond rank 100, dividend beyond 25, breakthrough outside the scored pool's
        # top 40), not for one that merely missed a 60/15/25-slot cut. Display only — the
        # freeze itself still keys on pending_removal.
        self._tier_rankings = {
            "growth": [[s.symbol, round(s.portfolio_score, 1)] for s in growth_candidates],
            "dividend": [[s.symbol, round(s.dividend_total_return_score or 0.0, 1)]
                         for s in dividend_candidates],
            "breakthrough": [[s.symbol, round(s.portfolio_score, 1)] for s in
                             sorted(breakthrough_scores, key=lambda s: s.portfolio_score, reverse=True)],
        }

        selected_growth = growth_candidates[:growth_count]

        # ── Durability protection: the top five by durability index are IN the growth tier ──────
        # (Rain, 2026-10-24). Eligible = every non-breakthrough, non-dividend name that passed the
        # DURABLE gate (quality >= 50, growth >= 3%, cap >= $5B) and was scored by the index — the
        # growth gate's 8% floor does not apply to them. A pick already in the top-N costs nothing;
        # a pick from outside displaces the lowest-scored ordinary member. Pure helper, tested alone.
        if durability_protect_count > 0:
            _dur_eligible = [s for s in all_scores
                             if s.tier != "breakthrough" and s.symbol not in breakthrough_symbols
                             and s.symbol not in _dividend_pool_symbols and (s.dividend_yield or 0.0) <= 2.5
                             and s.durable_gate_ok and s.durability_score is not None]
            _in_top_before = {s.symbol for s in selected_growth}
            selected_growth, _dur_picks, _dur_displaced = apply_durability_protection(
                selected_growth, _dur_eligible, growth_count, durability_protect_count)
            for v in _dur_displaced:
                self._reject(v.symbol, "displaced_by_durability", tier="growth", score=v.portfolio_score,
                             detail=f"growth score {v.portfolio_score:.1f}: slot taken by a durability pick")
            _pick_syms = {p.symbol for p in _dur_picks}
            # A pick the growth gate had rejected is in the tier after all — drop its gate record so the
            # run-log does not list it as "kept out".
            self._rejects = [r for r in self._rejects
                             if not (r.get("category") == "growth_gate" and r.get("symbol") in _pick_syms)]
            self._durability["picks"] = [
                {"symbol": p.symbol, "durability_score": round(p.durability_score or 0.0, 1),
                 "growth_score": round(p.portfolio_score or 0.0, 1),
                 "durable_growth_pct": (None if p.durable_growth_pct is None else round(p.durable_growth_pct, 1)),
                 "quality": round(p.quality_pillar or 0.0), "market_cap_bn": round((p.market_cap or 0) / 1e9, 1),
                 "passes_growth_gate": bool(p.growth_gate_ok), "was_in_top": p.symbol in _in_top_before,
                 "note": p.durability_note[:200]} for p in _dur_picks]
            self._durability["displaced"] = [{"symbol": v.symbol, "growth_score": round(v.portfolio_score or 0.0, 1)}
                                             for v in _dur_displaced]
            _write_durability_cache(_dur_scores, [p.symbol for p in _dur_picks])
            print(f"\n  Durability picks ({len(_dur_picks)} of {durability_protect_count}): "
                  + ", ".join(f"{p.symbol}({p.durability_score:.0f})" for p in _dur_picks)
                  + (f" — displaced: {', '.join(v.symbol for v in _dur_displaced)}" if _dur_displaced else ""))

        # ── Permanent members (Rain, 2026-11-22): hand-pinned names are IN the growth tier ──────
        # After the durability protection (which resets the pick flag on the selection) so the
        # members ride the same rail: durability_pick=True → review-exempt, rank floor at the growth
        # median. Gates and the size floor do not apply; the lowest ordinary member makes room.
        _perm_scored = [x for x in all_scores if getattr(x, "permanent_member", False)
                        and x.symbol not in breakthrough_symbols]
        if _perm_scored:
            _in_top_before = {x.symbol for x in selected_growth}
            selected_growth, _perm_displaced = apply_permanent_members(selected_growth, _perm_scored, growth_count)
            for v in _perm_displaced:
                self._reject(v.symbol, "displaced_by_permanent", tier="growth", score=v.portfolio_score,
                             detail=f"growth score {v.portfolio_score:.1f}: slot taken by a permanent member")
            _perm_syms = {x.symbol for x in _perm_scored}
            self._rejects = [r for r in self._rejects
                             if not (r.get("category") in ("growth_gate", "below_min_market_cap")
                                     and r.get("symbol") in _perm_syms)]
            self._permanent["scored"] = [
                {"symbol": x.symbol, "growth_score": round(x.portfolio_score or 0.0, 1),
                 "passes_growth_gate": bool(x.growth_gate_ok), "was_in_top": x.symbol in _in_top_before,
                 "market_cap_bn": round((x.market_cap or 0) / 1e9, 1), "note": x.durability_note[:200]}
                for x in _perm_scored]
            self._permanent["displaced"] = [{"symbol": v.symbol, "growth_score": round(v.portfolio_score or 0.0, 1)}
                                            for v in _perm_displaced]
            print(f"\n  Permanent members ({len(_perm_scored)}): "
                  + ", ".join(x.symbol for x in _perm_scored)
                  + (f" — displaced: {', '.join(v.symbol for v in _perm_displaced)}" if _perm_displaced else ""))

        selected_dividend = dividend_candidates[:dividend_count]
        selected_breakthrough = breakthrough_scores[:breakthrough_count]

        portfolio_universe = selected_breakthrough + selected_growth + selected_dividend

        print(f"\n  Breakthrough: {len(selected_breakthrough)}")
        print(f"  Growth:       {len(selected_growth)}")
        print(f"  Dividend:     {len(selected_dividend)}")
        print(f"  Total:        {len(portfolio_universe)}")

        print(f"\n{'='*60}")
        print(f"PHASE 4: Building options universe ({'top ' + str(options_count) if options_count else 'all gate-passers'})")
        print(f"{'='*60}")

        # Aliased names stay out of the options universe: the options side builds its contracts
        # from the bare symbol and knows nothing of aliases.
        # 2026-12-02 (Rain): the pool is no longer a slice of the compounder's 100. Every growth
        # candidate that passed the growth gate and every dividend candidate is handed over (plus the
        # selected breakthrough names, as before); the options-side quality filter
        # (src/strategy/universe_filter.py) does the cut. On the 11-04 run this is ~150 names of
        # which ~22 survive the filter, against 12 from the old 75.
        _pool_seen: set[str] = set()
        _options_pool: list[StockScore] = []
        for s in list(selected_breakthrough) + list(growth_candidates) + list(dividend_candidates):
            if s.symbol in _pool_seen:
                continue
            _pool_seen.add(s.symbol)
            _options_pool.append(s)
        options_eligible = [s for s in _options_pool if s.options_available and not is_aliased(s.symbol)]
        options_eligible.sort(key=lambda s: s.options_score, reverse=True)
        options_universe = options_eligible[:options_count] if options_count and options_count > 0 else options_eligible
        self._options_pool_size = len(_options_pool)

        print(f"  Options-eligible: {len(options_eligible)}")
        print(f"  Options universe: {len(options_universe)}")

        # Per-run rejection summary — the at-a-glance line; per-symbol detail is
        # in the screener_reject events (grep screener_reject in trader.log).
        _by = dict(sorted(self._reject_counts.items(), key=lambda x: -x[1]))
        log.info("screener_rejects_summary", total=sum(_by.values()), by_category=_by)
        print(f"\n🔎 Rejections by category: {_by or '{}'} (total {sum(_by.values())})")

        return portfolio_universe, options_universe, all_scores

    def _score_stock(self, symbol: str, exchange: str, currency: str) -> Optional[StockScore]:
        # `symbol` is the INTERNAL name and stays on the score; the broker contract is built from
        # it (src/portfolio/symbols.py) — identical for ordinary names, the real ticker + contract
        # id for one of two companies that share a ticker (e.g. "SU.PA" = Schneider Electric).
        contract = broker_stock(symbol, exchange, currency)
        qualified = self.ib.qualifyContracts(contract)
        if not qualified:
            print(f"  🔎 {symbol}: qualifyContracts returned empty -> None")
            self._reject(symbol, "qualify_empty")
            return None

        score = StockScore(symbol=symbol, exchange=exchange, currency=currency)

        details_list = self.ib.reqContractDetails(contract)
        if details_list:
            details = details_list[0]
            score.name = details.longName or symbol
            score.sector = details.industry or details.category or "Unknown"

        # Generic tick 258 (fundamental ratios) was de-supported with the rest of the fundamentals
        # in TWS API 10.47: asking for it made the whole request fail on gateway 10.50, the price
        # came back nan, and nan x 100M shares "failed" the market-cap floor for every name.
        ticker = self.ib.reqMktData(contract, "100", False, False)
        self.ib.sleep(3)
        self.ib.cancelMktData(contract)

        price = ticker.last if _positive(ticker.last) else ticker.close
        if not _positive(price):
            # Fallback to FMP price when IBKR returns no data
            try:
                key = _fmp_key()
                if key:
                    import requests as _req
                    r = _req.get(
                        f"https://financialmodelingprep.com/stable/quote?symbol={fmp_symbol(symbol, exchange, currency)}&apikey={key}",
                        timeout=10,
                    )
                    data = r.json()
                    if data and isinstance(data, list) and data[0].get("price"):
                        price = float(data[0]["price"])
                        print(f"  ℹ️  {symbol}: using FMP price ${price:.2f} (IBKR returned no data)")
            except Exception as _fmp_e:
                print(f"  🔎 {symbol}: FMP price fallback exception: {type(_fmp_e).__name__}: {_fmp_e}")
        if not _positive(price):
            # Last resort: the broker's own daily bar. Market data (even delayed) is a venue
            # subscription — TSEJ answers Error 354 while Tokyo is OPEN, so a screen started in
            # Asian hours lost every Japanese name — but history needs none.
            # Native venue first, then SMART: Tokyo history is only served SMART-routed on this
            # account (Error 162 "No market data permissions for TSEJ STK" on the native request;
            # the buyer routes TSEJ -> SMART for the same reason).
            for _route in (contract, _smart_copy(contract)):
                if _route is None:
                    continue
                try:
                    bars = self.ib.reqHistoricalData(_route, "", "5 D", "1 day", "TRADES", True, 1, False, [])
                    if bars and _positive(bars[-1].close):
                        price = float(bars[-1].close)
                        print(f"  ℹ️  {symbol}: using last daily close {price:.2f} via {_route.exchange} (no quote from IBKR or FMP)")
                        break
                except Exception as _bar_e:
                    print(f"  🔎 {symbol}: daily-bar price fallback exception: {type(_bar_e).__name__}: {_bar_e}")
        if not _positive(price):
            print(f"  🔎 {symbol}: no price from IBKR or FMP -> None (final price={price})")
            self._reject(symbol, "no_price", price=price)
            return None
        # IBKR quotes minor units on some venues (LSE pence, JSE cents) — normalise to major
        # units (same convention as the analyzer / trade_sync; see src.core.quote_units).
        from src.core.quote_units import quote_to_major
        price = quote_to_major(price, currency)
        score.price = float(price)
        score.market_cap = self._estimate_market_cap(contract, price)

        # FMP is keyed by US ticker, and tickers collide across markets (Verbund's VER is
        # VEREIT; Airbus's AIR is AAR Corp). For a non-USD listing, FMP figures are used only
        # when FMP is describing the SAME company the broker qualified; otherwise they are
        # discarded and the broker's own figures below are the source. USD listings share FMP's
        # ticker space and are trusted as before.
        # Since 2026-11-03 FMP is asked by exchange-suffixed ticker (fmp_symbol: ASML.AS, 0700.HK,
        # ABF.L …), which is unambiguous, so a suffixed listing is trusted on the ticker itself and
        # a name mismatch is only logged. A non-USD listing that still maps to a BARE ticker
        # (unknown venue) keeps the old rule: FMP must describe the same company the broker did.
        _fmp_trusted = True
        if (currency or "USD").upper() != "USD":
            _fsym = fmp_symbol(symbol, exchange, currency)
            try:
                _prof = _fmp_get("profile", _fsym) or []
                _fmp_name = (_prof[0] or {}).get("companyName") if _prof else None
            except Exception:
                _fmp_name = None
            _same = bool(_fmp_name and _same_company(score.name, _fmp_name))
            _fmp_trusted = _same or (_fsym != symbol.upper() and bool(_fmp_name))
            if _fmp_name and not _same:
                log.info("screener_fmp_identity_mismatch", symbol=symbol, fmp_symbol=_fsym,
                         broker=score.name, fmp=_fmp_name, trusted=_fmp_trusted)
        fmp = _get_fmp_fundamentals(symbol, exchange, currency) if _fmp_trusted else {}
        _has_fmp = bool(fmp)

        # IBKR fundamentals fallback — covers LSE/AEB/HKEX/etc. where FMP
        # returns nothing, and overrides FMP fields known to be broken
        # (payout_ratio always 0, dividend_cagr_* always None).
        try:
            from src.portfolio.ibkr_fundamentals import get_ibkr_fundamentals
            ibkr = get_ibkr_fundamentals(self.ib, contract, current_price=price)
        except Exception:
            ibkr = {}
        if ibkr:
            # Prefer IBKR for fields where FMP is known unreliable
            for k in ("payout_ratio", "dividend_cagr_3yr", "dividend_cagr_5yr"):
                if k in ibkr and ibkr[k] is not None:
                    fmp[k] = ibkr[k]
            # dividend_cut: prefer IBKR (its detection is actual DPS-based, not yield-based)
            if "dividend_cut" in ibkr:
                fmp["dividend_cut"] = ibkr["dividend_cut"]
            # dividend_yield: fill in when FMP returned 0 or missing
            if ibkr.get("dividend_yield") and not fmp.get("dividend_yield"):
                fmp["dividend_yield"] = ibkr["dividend_yield"]
            # Revenue: fill in when FMP missing
            for k in ("revenue_yoy_pct", "revenue_avg_pct"):
                if k in ibkr and not fmp.get(k):
                    fmp[k] = ibkr[k]
            # IBKR's revenue_avg_pct is already a true 5-year compound rate (unlike FMP's
            # simple average), so it can stand in directly for the gate's history window.
            if fmp.get("revenue_cagr_pct") is None and ibkr.get("revenue_avg_pct") is not None:
                fmp["revenue_cagr_pct"] = ibkr["revenue_avg_pct"]

        # Quality figures from the broker (analyst-estimates report: ~5 years of annual actuals)
        # wherever FMP has none — in practice every non-US listing. Fills gaps only; a figure FMP
        # supplied is never overwritten. See src/portfolio/ibkr_fundamentals.py for what each
        # figure is and how it was calibrated against FMP.
        _used_ibkr_quality = False
        if fmp.get("roic_5yr_avg") is None or fmp.get("operating_margin_pct") is None:
            try:
                from src.portfolio.ibkr_fundamentals import get_ibkr_quality_fundamentals
                _ibkr_q = get_ibkr_quality_fundamentals(self.ib, contract)
            except Exception:
                _ibkr_q = {}
            for _k, _v in _ibkr_q.items():
                if _v is not None and fmp.get(_k) is None:
                    fmp[_k] = _v
                    _used_ibkr_quality = True
        score.quality_measured = (fmp.get("roic_5yr_avg") is not None
                                  and fmp.get("operating_margin_pct") is not None)
        score.quality_failures = growth_gate.essential_quality_failures(fmp)
        score.fundamentals_source = "+".join(
            s for s, on in (("fmp", _has_fmp), ("ibkr", _used_ibkr_quality or bool(ibkr))) if on)
        score.growth_score = _score_growth(fmp)
        score.valuation_score = _score_valuation(fmp)
        score.quality_score = _score_quality(fmp)
        score.forward_growth_score = _score_forward_growth(fmp, score.sector)
        # Preserve sub-scores for augmentation prompt visibility (Commit O)
        score.sub_revenue_durability = _score_revenue_durability(fmp)
        score.sub_compounding_quality = _score_compounding_quality(fmp)
        score.sub_operating_leverage = _score_operating_leverage(fmp)
        score.sub_innovation_investment = _score_innovation_investment(fmp, score.sector)
        score.sub_capital_efficiency = _score_capital_efficiency(fmp)
        score.durable_growth_pct = _durable_growth(fmp)
        score.quality_pillar = _quality_pillar(fmp, score.sector)
        score.growth_gate_ok, score.growth_gate_reason = growth_gate.passes_entry_gate(
            score.durable_growth_pct, score.quality_pillar,
            quality_measured=score.quality_measured)
        score.durable_gate_ok, score.durable_gate_reason = growth_gate.passes_durable_entry_gate(
            score.durable_growth_pct, score.quality_pillar, score.market_cap,
            quality_measured=score.quality_measured)

        # Detect complete-fundamentals-missing: when all three scorers returned
        # the exact default 50.0, neither FMP nor IBKR had fundamental data for
        # this stock. Flag so the dashboard can surface the uncertainty (stocks
        # can still score well on technical signal, but without quality verification).
        if (score.growth_score == 50.0 and score.valuation_score == 50.0
                and score.quality_score == 50.0):
            score.fundamentals_complete = False

        score.dividend_yield = fmp.get("dividend_yield", 0)
        score.dividend_total_return_score = _score_dividend_total_return(fmp, score.growth_score)

        self._score_options(score, contract)

        # Commit E (May 10): portfolio_score = forward_growth_score directly.
        # forward_growth_score is the Buffett-style fair-price composite
        # (30% raw + 70% compound quality across 5 sub-scorers).
        # The old 40/25/35 blend is preserved in growth_score / valuation_score /
        # quality_score on the StockScore (still computed at lines 2454-2456)
        # for diagnostic visibility.
        score.portfolio_score = round(score.forward_growth_score or 0.0, 1)
        score.options_score = round(
            score.portfolio_score * 0.60 + score.options_liquidity * 0.40, 1
        )
        if not score.options_available:
            score.options_score *= 0.3

        return score

    def _estimate_market_cap(self, contract: Stock, price: float) -> float:
        """Market cap in US DOLLARS: the broker's figure converted from the listing currency.
        Only when the broker has no figure, or no rate exists for the currency, does this fall
        back to the old guess (price x 100M shares) — and says so in the log."""
        why = "no figure in the broker report"
        try:
            from src.portfolio.ibkr_fundamentals import fundamentals_available
            snap = (self.ib.reqFundamentalData(contract, "ReportSnapshot")
                    if fundamentals_available(self.ib) else None)
            cap_m, ccy = _snapshot_market_cap(snap)
            if cap_m:
                ccy = ccy or getattr(contract, "currency", None)
                usd = _usd_per_unit(self.ib, ccy)
                if usd:
                    return cap_m * 1e6 * usd
                why = f"no dollar rate for {ccy}"
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        # FMP company profile, keyed by ticker + exchange suffix — the source of record since the
        # broker de-supported fundamentals (TWS API 10.47; gateway 10.50 refuses with Error 10358).
        try:
            cap_usd = _fmp_profile_market_cap_usd(self.ib, contract)
            if cap_usd:
                return cap_usd
            why = "no figure in the broker report or the FMP profile"
        except Exception as e:
            why = f"FMP profile: {type(e).__name__}: {e}"
        log.info("screener_market_cap_guessed", symbol=getattr(contract, "symbol", "?"),
                 currency=getattr(contract, "currency", None), reason=why)
        return price * 1e8

    def _score_options(self, score: StockScore, contract: Stock) -> None:
        try:
            chains = self.ib.reqSecDefOptParams(contract.symbol, "", contract.secType, contract.conId)
            if not chains:
                score.options_available = False
                score.options_liquidity = 0
                return
            chain = next((c for c in chains if c.exchange == "SMART"), chains[0])
            score.options_available = True
            score.chain_depth = len(chain.expirations)
            depth_score = min(100, 20 + score.chain_depth * 3.5)
            spread_score = 70
            near_expiries = sorted(chain.expirations)[:3]
            if near_expiries and chain.strikes:
                atm = min(chain.strikes, key=lambda s: abs(s - score.price))
                test_opt = Option(score.symbol, near_expiries[0], atm, "P", chain.exchange, currency=score.currency)
                qualified = self.ib.qualifyContracts(test_opt)
                if qualified:
                    ticker = self.ib.reqMktData(test_opt, "", False, False)
                    self.ib.sleep(1.5)
                    self.ib.cancelMktData(test_opt)
                    bid = ticker.bid if ticker.bid and ticker.bid > 0 else 0
                    ask = ticker.ask if ticker.ask and ticker.ask > 0 else 0
                    mid = (bid + ask) / 2 if bid and ask else 0
                    if mid > 0:
                        spread_pct = (ask - bid) / mid * 100
                        score.avg_spread_pct = spread_pct
                        spread_score = max(10, min(100, 100 - spread_pct * 3))
            score.options_liquidity = round(depth_score * 0.4 + spread_score * 0.6, 1)
        except Exception as e:
            score.options_available = False
            score.options_liquidity = 0
            score.notes.append(f"Options check failed: {e}")


def write_screened_universe(stocks: list[StockScore], path: Path) -> None:
    breakthrough = [s for s in stocks if s.tier == "breakthrough"]
    growth = [s for s in stocks if s.tier == "growth"]
    dividend = [s for s in stocks if s.tier == "dividend"]

    def _entry(s: StockScore) -> dict:
        e = {"symbol": s.symbol, "name": s.name, "sector": s.sector,
             "exchange": s.exchange, "currency": s.currency,
             "portfolio_score": s.portfolio_score}
        if s.currency == "JPY":
            e["contract_size"] = 100
        if s.tier == "dividend":
            e["dividend_yield"] = round(s.dividend_yield, 2)
            e["dividend_total_return_score"] = s.dividend_total_return_score
        if s.tier == "breakthrough":
            e["megatrend"] = s.megatrend
            e["rationale"] = s.rationale
        if s.tier == "growth" and getattr(s, "durability_score", None) is not None:
            e["durability_score"] = round(s.durability_score, 1)
        if getattr(s, "durability_pick", False):
            e["durability_pick"] = True
            if getattr(s, "durability_note", ""):
                e["durability_note"] = s.durability_note
        if getattr(s, "permanent_member", False):
            e["permanent_member"] = True
        return e

    data = {
        "breakthrough": [_entry(s) for s in breakthrough],
        "growth": [_entry(s) for s in growth],
        "dividend": [_entry(s) for s in dividend],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"# Screened universe — generated {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
        f"# {len(breakthrough)} breakthrough + {len(growth)} growth + {len(dividend)} dividend = {len(stocks)} total\n"
        f"# DO NOT edit manually — regenerated monthly by screener job\n\n"
    )
    with open(path, "w") as f:
        f.write(header)
        yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
    print(f"\n✅ Screened universe written to {path}")


# ── Portfolio venue policy: home markets this account cannot trade ──────────
# Cash-equity currencies the ACCOUNT has no trading permission for. IBKR rejects every
# such order with Error 460 "No trading permissions" — and because the compounder funds
# the currency BEFORE the order is acknowledged, each rejected attempt also strands
# foreign cash: on 2026-09-01 an FSR buy that could never exist converted EUR 29,097 into
# rand, which then just sat there (the FX treasury only closes DEBITS — it never sweeps a
# positive foreign balance home). Worse, the name keeps its slot in the roster and its
# share of the target, so the capital behind it is never deployed at all.
#
# A name in one of these currencies is therefore rerouted to a verified US listing of the
# SAME company, or dropped from the universe outright. Better no position than a roster
# slot that can never be filled.
#
# Both codes are CONFIRMED against the live account, not assumed. ZAR (JSE) by real
# rejections (FSR, SBK); INR (NSE) by whatIf orders on INFY and TCS, which IBKR validates
# and answers with the same Error 460 — so the screener's 20-name NSE candidate pool would
# fail exactly this way the day one of them ranked in.
#
# The same probe cleared HKD (SEHK), AUD (ASX) and JPY (TSEJ) as TRADABLE, so do NOT add
# them here on the strength of their orders not filling: that is a sizing problem, not a
# permission one. SEHK in particular answers Error 388 "order size smaller than the minimum
# required size of 500" — a board lot, which reads like a block and is not one.
#
# Take a code OUT of this set only when the permission is actually granted; re-run the
# whatIf probe to confirm rather than inferring it from a fill.
#
# Shared with the live buyer (src/portfolio/venues.py), which enforces the same list on every
# scan — this screen runs monthly, so it cannot be the only gate. The literal fallback keeps
# the screener runnable standalone from an unusual cwd, matching how canonical_symbol is
# imported at the top of this file.
try:
    from src.portfolio.venues import UNTRADABLE_STOCK_CURRENCIES
except Exception:  # pragma: no cover — standalone run without src on the path
    UNTRADABLE_STOCK_CURRENCIES = frozenset({"ZAR", "INR"})

# Real US exchanges. An ADR quoted here is an ordinary listed security — continuous
# quotes, and the very same permission the account already uses for its ~85 US names.
US_LISTED_EXCHANGES = ("NYSE", "NASDAQ", "NASDAQOM", "ARCA", "AMEX", "BATS", "ISLAND", "PSE")
# OTC / pink venues. Most South African ADRs exist ONLY here (FirstRand → FANDY, Standard
# Bank → SGBLY, both unsponsored). Deliberately NOT accepted by default, for two separate
# reasons: US OTC is its own IBKR permission, so substituting here could reproduce the
# exact Error 460 this policy exists to prevent; and an unsponsored ADR is far too thin to
# absorb the compounder's ~EUR 43k orders. Flip ALLOW_US_OTC_SUBSTITUTION only once OTC is
# confirmed enabled on the account AND the liquidity has been checked name by name.
US_OTC_EXCHANGES = ("PINK", "OTCBB", "VALUE", "NASDAQBX")
ALLOW_US_OTC_SUBSTITUTION = False

# Legal-form and depositary-receipt boilerplate — it says nothing about WHICH company
# this is, and it differs between a home listing and its ADR.
_NAME_NOISE = frozenset({
    "LTD", "LIMITED", "PLC", "CORP", "CORPORATION", "INC", "INCORPORATED", "COMPANY",
    "CO", "SA", "NV", "AG", "SE", "AB", "ASA", "OYJ", "SPA", "GROUP", "HOLDING",
    "HOLDINGS", "THE", "AND", "OF", "ADR", "ADS", "GDR", "SPON", "SPONS", "SPONSORED",
    "UNSPON", "UNSPONSORED", "SP", "CL", "CLASS", "SHS", "SHARES", "REG", "REPRESENTING",
    "NEW",
})


def _company_tokens(name: str) -> list[str]:
    """Significant words of a company name, upper-cased, order preserved.

    Both sides of a comparison are IBKR's own `description` strings, so this only has to
    survive legal-form and ADR boilerplate: 'FIRSTRAND LTD' and 'FIRSTRAND LTD-UNSPON ADR'
    both reduce to ['FIRSTRAND']."""
    cleaned = "".join(ch if ch.isalnum() else " " for ch in (name or "").upper())
    # Single characters are share-class letters, not identity ('NASPERS LTD-N SHS').
    return [w for w in cleaned.split() if len(w) > 1 and w not in _NAME_NOISE]


def _token_match(a: str, b: str) -> bool:
    """One name-word against another, tolerating IBKR's truncation.

    Descriptions are cut to ~28 characters, and the cut is absorbed by ABBREVIATING the
    last words rather than by dropping them: British American Tobacco's JSE line reads
    'BRITISH AMERICAN TOBACCO PLC' while its NYSE ADR reads 'BRITISH AMERICAN TOB-SP ADR'.
    So a word matches if it is a prefix of the other — but only from three characters on,
    because two letters agreeing is noise, not evidence."""
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 3 and long.startswith(short)


def _same_company(a: str, b: str) -> bool:
    """True when two IBKR descriptions name the same issuer.

    Strict on purpose. Matching on NAME rather than ticker is the whole point: tickers
    collide across markets, and a same-ticker probe for JSE 'FSR' (FirstRand) turns up US
    'FSRNQ' FISKER, 'FSRL' FIRST RELIANCE BANCSHARES and 'FSRDQ' FAST RADIUS.

    The rule is same word COUNT, identical first word, and every remaining pair matching
    by prefix. Arity is what does the real work: a nesting test ('one token set contains
    the other') accepts truncation but also accepts 'RELIANCE INDUSTRIES' → 'RELIANCE INC'
    (a US steel distributor) and 'TITAN CO LTD' → 'TITAN AMERICA SA'. Both of those are
    real NYSE tickers this screener would otherwise have bought instead of the company it
    meant. Requiring equal arity rejects them while still accepting the abbreviations
    truncation produces. A doubtful match drops the name; it never substitutes a
    different company."""
    ta, tb = _company_tokens(a), _company_tokens(b)
    if not ta or not tb:
        return False
    if len(ta) != len(tb) or ta[0] != tb[0]:
        return False
    return all(_token_match(x, y) for x, y in zip(ta, tb))


def pick_us_listing(descriptions, company_name: str, *, allow_otc: bool = False):
    """Best tradable US listing of `company_name` among IBKR symbol-search results.

    PURE — `descriptions` is whatever reqMatchingSymbols returned (each item exposing a
    `.contract` with symbol/secType/currency/primaryExchange/description), so the choice is
    unit-testable without a broker. Returns (symbol, primary_exchange) or None. Listed
    venues beat OTC, and within a tier the order of the venue tuples decides, so a NYSE ADR
    wins over a thin BATS quote."""
    venues = US_LISTED_EXCHANGES + US_OTC_EXCHANGES
    ranked = []
    for d in descriptions or []:
        c = getattr(d, "contract", None)
        if c is None or (getattr(c, "secType", "") or "") != "STK":
            continue
        if (getattr(c, "currency", "") or "").upper() != "USD":
            continue
        sym = (getattr(c, "symbol", "") or "").strip().upper()
        exch = (getattr(c, "primaryExchange", "") or "").strip().upper()
        if not sym:
            continue
        if exch in US_LISTED_EXCHANGES:
            tier = 0
        elif allow_otc and exch in US_OTC_EXCHANGES:
            tier = 1
        else:
            continue
        if not _same_company(company_name, getattr(c, "description", "") or ""):
            continue
        ranked.append((tier, venues.index(exch), sym, exch))
    if not ranked:
        return None
    ranked.sort()
    return ranked[0][2], ranked[0][3]


def resolve_us_listing(ib, symbol: str, company_name: str, *, allow_otc=None):
    """Look up a US listing of the same company. READ-ONLY — a symbol search, no orders.

    Searches by NAME (that is what makes "same company" checkable at all) and by ticker,
    pooling every result before choosing once — so the pick ranks a NYSE hit above a pink
    one even when the two came from different searches. The ticker search is safe only
    because pick_us_listing gates every candidate on the name regardless of what was
    searched for.

    The name is searched as its first two significant words and then as its first word,
    never in full: IBKR's symbol search is a prefix match over a TRUNCATED description, so
    the whole legal name usually returns nothing ('STANDARD BANK GROUP LTD' finds no ADR;
    'STANDARD BANK' finds SGBLY, and 'BRITISH AMERICAN' finds BTI on the NYSE).

    Returns (symbol, exchange) or None; a broker hiccup reads as None, i.e. the name is
    dropped rather than quietly left on a venue that cannot fill it."""
    if allow_otc is None:
        allow_otc = ALLOW_US_OTC_SUBSTITUTION
    toks = _company_tokens(company_name)
    patterns = []
    for pattern in (" ".join(toks[:2]) if len(toks) >= 2 else "",
                    toks[0] if toks else "", symbol):
        if pattern and pattern not in patterns:
            patterns.append(pattern)
    found = []
    for pattern in patterns:
        try:
            found.extend(ib.reqMatchingSymbols(pattern) or [])
        except Exception as e:
            log.warning("us_listing_lookup_failed", symbol=symbol,
                        pattern=pattern, error=str(e)[:120])
        # reqMatchingSymbols is rate-limited to roughly one call a second; this is a pure
        # delay, not a wait on IBKR, so time.sleep is correct here (see 399434d).
        time.sleep(1.0)
    return pick_us_listing(found, company_name, allow_otc=allow_otc)


def enforce_stock_venue_policy(stocks, ib, *, blocked=None, allow_otc=None):
    """Reroute or DROP every name whose home currency this account cannot trade.

    Returns a NEW list, order preserved — callers must rebind, because a name with no
    tradable listing is removed outright rather than left occupying a roster slot it can
    never fill. Names in tradable currencies are returned untouched, and no order of any
    kind is placed."""
    codes = {c.upper() for c in
             (UNTRADABLE_STOCK_CURRENCIES if blocked is None else blocked)}
    # Tickers already spoken for by a tradable listing — a substitution must never create
    # a second row for a name the universe already holds under its own US ticker.
    taken = {(s.symbol or "").upper() for s in stocks
             if (s.currency or "").upper() not in codes}
    kept = []
    for s in stocks:
        if (s.currency or "").upper() not in codes:
            kept.append(s)
            continue
        hit = resolve_us_listing(ib, s.symbol, s.name, allow_otc=allow_otc)
        if not hit:
            log.info("portfolio_venue_dropped", symbol=s.symbol, name=s.name,
                     currency=s.currency, exchange=s.exchange,
                     note="no tradable US listing of this company — removed from universe")
            continue
        us_symbol, us_primary = hit
        if us_symbol in taken:
            log.info("portfolio_venue_dropped", symbol=s.symbol, name=s.name,
                     currency=s.currency, exchange=s.exchange, us_symbol=us_symbol,
                     note="its US listing is already in the universe under that ticker")
            continue
        log.info("portfolio_venue_substituted", symbol=s.symbol, us_symbol=us_symbol,
                 name=s.name, was_currency=s.currency, was_exchange=s.exchange,
                 us_primary=us_primary)
        s.symbol = us_symbol
        s.exchange = "SMART"
        s.currency = "USD"
        taken.add(us_symbol)
        kept.append(s)
    return kept

# ── US-twin substitution ────────────────────────────────────────────────────
# Verified-filling non-US option venues. A name whose native option venue is NOT
# one of these (and isn't already USD) reroutes to its US-listed twin when one
# exists: the Montréal MXShortCode (Error 201), the TSEJ/OSE PendingSubmit hang,
# and the SEHK/NSE/ASX rejects never fill, so a dual-listed US option is traded
# instead. Extend this set as new native venues are verified to fill live.
WORKING_OPTION_VENUES = {"AEB", "LSE"}
US_PRIMARY_EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "ISLAND",
                        "NASDAQOM", "PINK", "PSE"}


def option_venue_works(exchange: str, currency: str) -> bool:
    """True when a name's native option venue is known to fill: US (USD) or a
    verified non-US derivatives venue (Amsterdam AEB, London LSE)."""
    return currency == "USD" or (exchange or "") in WORKING_OPTION_VENUES


def resolve_us_twin(ib, symbol: str, company_name: str = "") -> Optional[tuple[str, str]]:
    """(us_symbol, primary_exchange) when the SAME COMPANY has a US listing (SMART/USD) with
    tradable options, else None. NO orders — symbol search + qualifyContracts + reqSecDefOptParams.

    2026-12-02: matched by company NAME, not ticker. The ticker probe put Dollar General into the
    options universe as 'VINCI SA' (DG on Paris), Autoliv as 'ALLIANZ SE' (ALV on Xetra) and Tsakos
    as 'TENARIS SA' (TEN on Milan); the account sold Dollar General puts for a month. Same rule
    as the stock-venue reroute (resolve_us_listing / _same_company): equal word count, same first
    word, prefix match on the rest; a doubtful match is dropped, never substituted. Without a
    company name the lookup refuses (returns None) rather than fall back to the ticker."""
    if not (company_name or "").strip():
        log.info("us_twin_no_company_name", symbol=symbol, note="name required — ticker match refused")
        return None
    try:
        hit = resolve_us_listing(ib, symbol, company_name, allow_otc=False)
        if not hit:
            return None
        us_sym, prim = hit
        if (prim or "").upper() not in US_PRIMARY_EXCHANGES:
            return None
        stk = Stock(us_sym, "SMART", "USD")
        q = ib.qualifyContracts(stk)
        if not q or not stk.conId:
            return None
        chains = ib.reqSecDefOptParams(stk.symbol, "", stk.secType, stk.conId)
        if not chains:
            return None
        return us_sym, prim
    except Exception as e:  # pragma: no cover — IBKR hiccup, treat as no twin
        log.warning("us_twin_lookup_failed", symbol=symbol, error=str(e)[:120])
        return None


def substitute_us_twins(stocks: list[StockScore], ib) -> None:
    """Reroute foreign option names whose native venue doesn't fill to their
    US-listed twin (SMART/USD) IN PLACE. Names on working venues (US/AEB/LSE)
    are never touched; names with no US twin are left native (may not fill).
    Call right before write_options_universe so the persisted universe already
    carries the US listing — no scan-time IBKR round-trip needed."""
    for s in stocks:
        if option_venue_works(s.exchange, s.currency):
            continue
        hit = resolve_us_twin(ib, s.symbol, s.name)
        if hit:
            us_sym, prim = hit
            log.info("options_us_twin_substituted", symbol=s.symbol, us_symbol=us_sym, name=s.name,
                     was_currency=s.currency, was_exchange=s.exchange, us_primary=prim)
            s.symbol = us_sym
            s.exchange = "SMART"
            s.currency = "USD"
        else:
            log.info("options_no_us_twin", symbol=s.symbol,
                     currency=s.currency, exchange=s.exchange,
                     note="native venue not verified-working and no US twin — kept native")


def write_options_universe(stocks: list[StockScore], path: Path) -> None:
    entries = []
    for rank, s in enumerate(stocks, 1):
        e = {"symbol": s.symbol, "name": s.name, "sector": s.sector,
             "exchange": s.exchange, "currency": s.currency, "tier": s.tier,
             "options_score": s.options_score, "options_liquidity": s.options_liquidity,
             "rank": rank}
        if s.currency == "JPY":
            e["contract_size"] = 100
        entries.append(e)
    data = {"stocks": entries}
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"# Options trading universe — generated {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
        f"# Top {len(stocks)} stocks ranked by options_score (fundamentals + liquidity)\n"
        f"# DO NOT edit manually — regenerated monthly by screener job\n\n"
    )
    with open(path, "w") as f:
        f.write(header)
        yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
    print(f"✅ Options universe written to {path}")


def print_results(portfolio_universe: list[StockScore], options_universe: list[StockScore]) -> None:
    print(f"\n{'='*100}")
    print(f"  PORTFOLIO UNIVERSE — {len(portfolio_universe)} Stocks")
    print(f"{'='*100}")
    print(f"  {'#':>3}  {'Symbol':8s}  {'Name':25s}  {'Tier':12s}  {'Port':>6}  {'Growth':>6}  {'Value':>6}  {'Quality':>7}  {'Div%':>5}  {'Megatrend':15s}")
    print(f"  {'─'*96}")
    for i, s in enumerate(portfolio_universe, 1):
        megatrend = s.megatrend if s.tier == "breakthrough" else ""
        print(f"  {i:3d}  {s.symbol:8s}  {s.name[:25]:25s}  {s.tier:12s}  {s.portfolio_score:6.1f}  {s.growth_score:6.1f}  {s.valuation_score:6.1f}  {s.quality_score:7.1f}  {s.dividend_yield:5.1f}  {megatrend:15s}")
    print(f"\n{'='*80}")
    print(f"  OPTIONS UNIVERSE — Top {len(options_universe)}")
    print(f"{'='*80}")
    print(f"  {'#':>3}  {'Symbol':8s}  {'Name':25s}  {'Tier':12s}  {'OptScore':>8}  {'OptLiq':>6}  {'Spread%':>7}")
    print(f"  {'─'*76}")
    for i, s in enumerate(options_universe, 1):
        print(f"  {i:3d}  {s.symbol:8s}  {s.name[:25]:25s}  {s.tier:12s}  {s.options_score:8.1f}  {s.options_liquidity:6.1f}  {s.avg_spread_pct:7.1f}")


def main():
    parser = argparse.ArgumentParser(description="Monthly universe screener")
    parser.add_argument("--port", type=int, default=7496)
    parser.add_argument("--region", default="all")
    parser.add_argument("--min-mcap", type=float, default=1e9)
    parser.add_argument("--growth", type=int, default=60)
    parser.add_argument("--dividend", type=int, default=15)
    parser.add_argument("--breakthrough", type=int, default=25)
    parser.add_argument("--options-count", type=int, default=0, help="0 = every gate-passer (Rain 2026-12-02)")
    parser.add_argument("--universe-output", default="config/screened_universe.yaml")
    parser.add_argument("--options-output", default="config/options_universe.yaml")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    regions = None if args.region == "all" else [r.strip() for r in args.region.split(",")]

    ib = IB()
    try:
        ib.connect("127.0.0.1", args.port, clientId=99)
        print(f"✅ Connected to IBKR on port {args.port}")
        screener = UniverseScreener(ib)
        portfolio_universe, options_universe, all_scores = screener.screen_all(
            regions=regions,
            min_market_cap=args.min_mcap,
            growth_count=args.growth,
            dividend_count=args.dividend,
            breakthrough_count=args.breakthrough,
            options_count=args.options_count,
        )
        substitute_us_twins(options_universe, ib)
        print_results(portfolio_universe, options_universe)
        if not args.dry_run:
            write_screened_universe(portfolio_universe, Path(args.universe_output))
            write_options_universe(options_universe, Path(args.options_output))
    finally:
        ib.disconnect()
        print("\n✅ Disconnected from IBKR")


if __name__ == "__main__":
    main()
