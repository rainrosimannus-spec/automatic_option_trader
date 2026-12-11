"""Attention data (Rain 2026-12-11 "do all", last of the eight — cheap, uncertain edge, measured like everything else):

  wiki_spikes   Wikipedia daily pageviews of the company's article: yesterday ≥ 4× the median of the prior 30 days and ≥ 500 views →
                attention_spike (direction 0: an amplifier for evidence stacking). Article found once via the Wikipedia search API.
  app_ranks     Apple's top-free iPhone chart (US, 100 apps): a mapped public company's best rank improves ≥ 15 places into the top 25,
                or enters the top 10 from outside the chart → attention_spike. Only companies in APP_PUBLISHERS are read.
Google Trends is not used: the unofficial API is rate-limited and blocked often enough to be a source of silent gaps."""
from __future__ import annotations

import json
import re
import statistics
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import quote

import requests

from src.core.logger import get_logger
from src.rumor.classify import Verdict
from src.rumor.sources import Item

log = get_logger(__name__)
_STATE = Path("data/rumor_attention_state.json")
UA = {"User-Agent": "rumor-detector/1.0 (public-feed reader)"}
WIKI_RATIO = 4.0
WIKI_MIN_VIEWS = 500
APP_FEED = "https://rss.marketingtools.apple.com/api/v2/us/apps/top-free/100/apps.json"
APP_PUBLISHERS = {                       # artistName (lower, prefix match) → symbol
    "meta platforms": "META", "instagram": "META", "whatsapp": "META", "google": "GOOGL", "shopify": "SHOP", "tesla": "TSLA", "microsoft": "MSFT",
    "walmart": "WMT", "amzn mobile": "AMZN", "capital one": "COF", "spotify": "SPOT", "doordash": "DASH", "reddit": "RDDT", "uber technologies": "UBER",
    "paypal": "PYPL", "venmo": "PYPL", "snap inc": "SNAP", "pinterest": "PINS", "roblox": "RBLX", "duolingo": "DUOL", "netflix": "NFLX", "robinhood": "HOOD",
    "coinbase": "COIN", "sofi": "SOFI", "airbnb": "ABNB", "disney": "DIS", "lyft": "LYFT", "maplebear": "CART", "block, inc": "XYZ", "affirm": "AFRM",
    "zillow": "Z", "expedia": "EXPE", "booking": "BKNG", "etsy": "ETSY", "ebay": "EBAY", "wayfair": "W", "chewy": "CHWY", "starbucks": "SBUX",
    "mcdonald": "MCD", "nike": "NKE", "target": "TGT", "costco": "COST", "home depot": "HD", "zoom": "ZM", "match group": "MTCH", "bumble": "BMBL",
    "applovin": "APP", "take-two": "TTWO", "electronic arts": "EA", "warner bros": "WBD", "paramount": "PSKY", "comcast": "CMCSA", "verizon": "VZ",
    "at&t": "T", "t-mobile": "TMUS", "jpmorgan": "JPM", "bank of america": "BAC", "wells fargo": "WFC", "citi": "C", "american express": "AXP",
    "intuit": "INTU", "adobe": "ADBE", "salesforce": "CRM", "oracle": "ORCL", "pdd": "PDD", "temu": "PDD", "alibaba": "BABA", "sea limited": "SE",
    "life360": "LIF", "peloton": "PTON", "chime": "CHYM", "rocket": "RKT", "carvana": "CVNA", "draftkings": "DKNG", "flutter": "FLUT", "fanduel": "FLUT",
    "nextdoor": "KIND", "grab": "GRAB", "unity": "U", "dropbox": "DBX", "box": "BOX", "docusign": "DOCU", "dell": "DELL", "hp inc": "HPQ",
}


def _load() -> dict:
    try:
        return json.loads(_STATE.read_text())
    except Exception:
        return {}


def _save(st: dict) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        _STATE.write_text(json.dumps(st))
    except Exception:
        pass


def _get(url: str, params: Optional[dict] = None) -> Optional[dict | list]:
    r = requests.get(url, params=params, headers=UA, timeout=15)
    if r.status_code != 200:
        return None
    return r.json()


def _clean_name(name: str) -> str:
    n = re.sub(r"[,.]?\s*(inc|corp|corporation|co|ltd|plc|holdings|group|company|n\.v\.|s\.a\.)\.?$", "", (name or "").strip(), flags=re.I)
    return n.strip(" ,.")


def wiki_article(symbol: str, company: str, fetch: Optional[Callable] = None, cache: Optional[dict] = None) -> Optional[str]:
    cache = cache if cache is not None else {}
    if symbol in cache:
        return cache[symbol] or None
    q = _clean_name(company)
    if not q:
        cache[symbol] = ""
        return None
    pick = ""
    for query in dict.fromkeys([company.strip(), q]):                 # the full name first ("Adobe Inc." → Adobe Inc., not the clay), the bare name as fallback
        try:
            res = (fetch or _get)("https://en.wikipedia.org/w/api.php", {"action": "opensearch", "search": query, "limit": 3, "format": "json"})
            titles = res[1] if res and len(res) > 1 else []
        except Exception:
            titles = []
        for t in titles:
            tl = t.lower()
            if q.lower().split()[0] in tl and not any(w in tl for w in (" v. ", "lawsuit", "scandal", "list of", "(disambiguation)")):
                pick = t
                break
        if pick:
            break
    cache[symbol] = pick
    return pick or None


def pageviews(article: str, start: date, end: date, fetch: Optional[Callable] = None) -> list[tuple[str, int]]:
    url = (f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/"
           f"{quote(article.replace(' ', '_'), safe='')}/daily/{start:%Y%m%d}/{end:%Y%m%d}")
    res = (fetch or _get)(url)
    items = (res or {}).get("items") or []
    return [(str(x.get("timestamp", ""))[:8], int(x.get("views") or 0)) for x in items]


def judge_views(symbol: str, series: list[tuple[str, int]], now: Optional[datetime] = None) -> Optional[Item]:
    if len(series) < 15:
        return None
    day, last = series[-1]
    base = [v for _, v in series[:-1]][-30:]
    med = statistics.median(base) if base else 0
    if last < WIKI_MIN_VIEWS or med <= 0 or last / med < WIKI_RATIO:
        return None
    ratio = last / med
    v = Verdict("attention_spike", 0, min(0.7, 0.4 + 0.05 * (ratio - WIKI_RATIO)), True, "footprint", f"Wikipedia views {last:,} on {day} = {ratio:.1f}× the 30-day median {med:,.0f}")
    return Item("wiki", symbol, f"Attention spike {symbol}: Wikipedia ×{ratio:.1f}", "", "", now or datetime.utcnow(), {"verdict": v, "views": last, "median": med, "day": day})


def wiki_spikes(symbols_names: Iterable[tuple[str, str]], today: Optional[date] = None, fetch: Optional[Callable] = None) -> list[Item]:
    """[(symbol, company name)] → attention items for yesterday's views (the day's figure is published a few hours after UTC midnight)."""
    today = today or datetime.utcnow().date()
    st = _load()
    cache = st.setdefault("wiki_articles", {})
    done = st.setdefault("wiki_done", {})
    out: list[Item] = []
    for sym, name in symbols_names:
        key = f"{sym}:{(today - timedelta(days=1)).isoformat()}"
        if key in done:
            continue
        art = wiki_article(sym, name, fetch, cache)
        if not art:
            continue
        try:
            series = pageviews(art, today - timedelta(days=32), today - timedelta(days=1), fetch)
        except Exception as e:
            log.debug("rumor_wiki_failed", symbol=sym, error=str(e)[:120])
            continue
        done[key] = 1
        it = judge_views(sym, series)
        if it:
            out.append(it)
    if len(done) > 4000:
        for k in list(done)[:1000]:
            del done[k]
    _save(st)
    return out


def map_publisher(artist: str) -> Optional[str]:
    a = (artist or "").lower()
    for k, sym in APP_PUBLISHERS.items():
        if a.startswith(k):
            return sym
    return None


def judge_ranks(today_best: dict[str, int], prev_best: dict[str, int], day: str, now: Optional[datetime] = None) -> list[Item]:
    out = []
    for sym, rank in today_best.items():
        prev = prev_best.get(sym)
        fired = (prev is None and rank <= 10) or (prev is not None and prev - rank >= 15 and rank <= 25)
        if not fired:
            continue
        v = Verdict("attention_spike", 0, 0.4, True, "footprint", f"App Store top-free rank {prev if prev is not None else '>100'} → {rank}")
        out.append(Item("appstore", sym, f"Attention spike {sym}: App Store rank {prev if prev is not None else '>100'} → {rank}", "", "", now or datetime.utcnow(),
                        {"verdict": v, "rank": rank, "prev_rank": prev, "day": day}))
    return out


def app_ranks(today: Optional[date] = None, fetch: Optional[Callable] = None) -> list[Item]:
    today = today or datetime.utcnow().date()
    st = _load()
    ranks = st.setdefault("app_ranks", {})
    day = today.isoformat()
    if day in ranks:
        return []
    try:
        feed = (fetch or _get)(APP_FEED)
        rows = ((feed or {}).get("feed") or {}).get("results") or []
    except Exception as e:
        log.debug("rumor_app_feed_failed", error=str(e)[:120])
        return []
    if not rows:
        return []
    best: dict[str, int] = {}
    for i, r in enumerate(rows, start=1):
        sym = map_publisher(r.get("artistName", ""))
        if sym and (sym not in best or i < best[sym]):
            best[sym] = i
    earlier = [d for d in sorted(ranks) if d < day]
    prev = ranks[earlier[-1]] if earlier else None
    ranks[day] = best
    for d in sorted(ranks)[:-10]:
        del ranks[d]
    _save(st)
    if prev is None:
        return []                                                     # first run = baseline
    return judge_ranks(best, prev, day)
