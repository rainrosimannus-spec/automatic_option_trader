"""Rumor sources — public feeds only, polled every minute, normalised to Item and deduped upstream.

Official: FMP (latest stock news, press releases, analyst grade changes, insider filings, M&A, 8-K), Finnhub (general +
merger news), SEC EDGAR live Atom (8-K, SC 13D, SC 13D/A, SC TO-T, 425, S-4), press-release wires (PR Newswire, Business
Wire, GlobeNewswire), FDA and SEC press releases, Nasdaq trading halts (a "news pending" halt is itself a catalyst).
Unofficial but public (Rain 2026-12-10 "be creative"): Seeking Alpha breaking news, short-seller feeds (Grizzly, Fuzzy Panda,
The Bear Cave; Hindenburg closed 2025-01), Polymarket
and Kalshi prediction markets on acquisitions/approvals. Reddit/StockTwits sit behind Cloudflare for anonymous clients —
Reddit's official OAuth API can be added when Rain registers an app (settings `reddit:`).
Every poller fails soft to []. Outside text is DATA: nothing here is executed, followed or echoed as an instruction.
The EDGAR client identifies itself with a generic User-Agent, as the SEC requires; no personal data leaves the machine."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Iterable, Optional

import requests

from src.core.logger import get_logger

log = get_logger(__name__)

UA = {"User-Agent": "rumor-detector/1.0 (public-feed reader; contact via operator)"}
FMP = "https://financialmodelingprep.com/stable/"
FINNHUB = "https://finnhub.io/api/v1/"
TIMEOUT = 15


@dataclass
class Item:
    source: str
    symbol: str                      # "" when the feed gives none (classifier/universe may resolve it)
    title: str
    text: str = ""
    url: str = ""
    published_at: Optional[datetime] = None     # UTC naive
    extra: dict = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        t = re.sub(r"[^a-z0-9 ]", "", self.title.lower())
        t = re.sub(r"\s+", " ", t).strip()[:120]
        return f"{self.symbol.upper()}|{t}"


def _keys() -> tuple[str, str]:
    try:
        from src.core.config import get_settings
        raw = get_settings().raw
        return (raw.get("fmp", {}) or {}).get("api_key", "") or "", (raw.get("finnhub", {}) or {}).get("api_key", "") or ""
    except Exception:
        return "", ""


def _get_json(url: str, params: dict | None = None, headers: dict | None = None):
    try:
        r = requests.get(url, params=params or {}, headers={**UA, **(headers or {})}, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.debug("rumor_source_failed", url=url.split("?")[0], error=str(e)[:160])
        return None


def _get_text(url: str, params: dict | None = None, headers: dict | None = None) -> Optional[str]:
    try:
        r = requests.get(url, params=params or {}, headers={**UA, **(headers or {})}, timeout=TIMEOUT)
        r.raise_for_status()
        return r.text
    except Exception as e:
        log.debug("rumor_source_failed", url=url.split("?")[0], error=str(e)[:160])
        return None


def _utc(s) -> Optional[datetime]:
    """Parse the date formats these feeds use into UTC-naive datetimes."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return datetime.fromtimestamp(float(s), tz=timezone.utc).replace(tzinfo=None)
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s, fmt)
            return (d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d)
        except ValueError:
            pass
    try:
        d = parsedate_to_datetime(s)
        return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


# FMP timestamps are US/Eastern wall clock without zone (verified 2026-12-10: publishedDate "2026-12-10 06:35:00"
# at 06:35 ET). Convert to UTC.
def _et_to_utc(s) -> Optional[datetime]:
    d = _utc(s)
    if d is None:
        return None
    try:
        import pytz
        return pytz.timezone("US/Eastern").localize(d).astimezone(pytz.UTC).replace(tzinfo=None)
    except Exception:
        return d


# ── FMP ───────────────────────────────────────────────────────────────────────────────
def fmp_news(limit: int = 100) -> list[Item]:
    key, _ = _keys()
    rows = _get_json(FMP + "news/stock-latest", {"page": 0, "limit": limit, "apikey": key}) or []
    return [Item("fmp_news", (r.get("symbol") or "").upper(), r.get("title") or "", r.get("text") or "", r.get("url") or "",
                 _et_to_utc(r.get("publishedDate")), {"publisher": r.get("publisher") or r.get("site") or ""}) for r in rows if r.get("title")]


def fmp_press_releases(limit: int = 100) -> list[Item]:
    key, _ = _keys()
    rows = _get_json(FMP + "news/press-releases-latest", {"page": 0, "limit": limit, "apikey": key}) or []
    return [Item("fmp_pr", (r.get("symbol") or "").upper(), r.get("title") or "", r.get("text") or "", r.get("url") or "",
                 _et_to_utc(r.get("publishedDate")), {"publisher": r.get("publisher") or ""}) for r in rows if r.get("title")]


def fmp_grades(limit: int = 100) -> list[Item]:
    key, _ = _keys()
    rows = _get_json(FMP + "grades-latest-news", {"page": 0, "limit": limit, "apikey": key}) or []
    out = []
    for r in rows:
        sym = (r.get("symbol") or "").upper()
        act = (r.get("action") or "").lower()
        title = f"{r.get('gradingCompany') or 'Analyst'} {act}: {r.get('previousGrade') or '?'} → {r.get('newGrade') or '?'} ({sym})"
        out.append(Item("fmp_grades", sym, title, r.get("newsTitle") or "", r.get("newsURL") or "", _et_to_utc(r.get("publishedDate")),
                        {"action": act, "new_grade": r.get("newGrade"), "prev_grade": r.get("previousGrade"), "firm": r.get("gradingCompany"),
                         "price_when_posted": r.get("priceWhenPosted")}))
    return out


def fmp_insiders(limit: int = 100) -> list[Item]:
    """Form 4 filings; only open-market purchases (P) by officers/directors matter for the 'insider buy' class."""
    key, _ = _keys()
    rows = _get_json(FMP + "insider-trading/latest", {"page": 0, "limit": limit, "apikey": key}) or []
    out = []
    for r in rows:
        kind = (r.get("transactionType") or "")[:1].upper()
        ad = (r.get("acquisitionOrDisposition") or "")
        if not ((kind == "P" and ad in ("A", "")) or (kind == "S" and ad in ("D", ""))):
            continue                                                      # open-market buys and sales only (awards, gifts, exercises are noise)
        sym = (r.get("symbol") or "").upper()
        shares = float(r.get("securitiesTransacted") or 0); px = float(r.get("price") or 0)
        verb = "bought" if kind == "P" else "sold"
        title = f"Insider {'buy' if kind == 'P' else 'sale'}: {r.get('reportingName') or '?'} ({r.get('typeOfOwner') or ''}) {verb} {shares:,.0f} sh @ {px:.2f} ({sym})"
        out.append(Item("fmp_insider", sym, title, "", r.get("link") or r.get("url") or "", _et_to_utc(r.get("filingDate")),
                        {"value": shares * px, "owner": r.get("typeOfOwner"), "name": r.get("reportingName"), "txn_date": r.get("transactionDate"), "kind": kind}))
    try:
        from src.rumor.insiders import enrich                            # context: routine vs opportunistic, clusters, unusual sales
        from src.rumor.riskdata import vol_beta
        enrich(out, risk=lambda sym: vol_beta(sym))
    except Exception as e:
        log.debug("rumor_insider_enrich_skipped", error=str(e)[:120])
    return out


def fmp_mergers(limit: int = 50) -> list[Item]:
    key, _ = _keys()
    rows = _get_json(FMP + "mergers-acquisitions-latest", {"page": 0, "limit": limit, "apikey": key}) or []
    out = []
    for r in rows:
        tgt = (r.get("targetedSymbol") or "").upper()
        if not tgt:
            continue                                   # private target: the listed acquirer is not a +1 signal
        title = f"M&A filing: {r.get('companyName') or '?'} / {r.get('targetedCompanyName') or '?'}"
        out.append(Item("fmp_ma", tgt, title, "", r.get("link") or "", _et_to_utc(r.get("acceptedDate") or r.get("transactionDate")),
                        {"acquirer": r.get("symbol"), "target": tgt}))
    return out


def fmp_8k(limit: int = 100) -> list[Item]:
    key, _ = _keys()
    today = datetime.utcnow().date()
    rows = _get_json(FMP + "sec-filings-8k", {"from": (today - timedelta(days=1)).isoformat(), "to": today.isoformat(), "page": 0, "limit": limit, "apikey": key}) or []
    return [Item("fmp_8k", (r.get("symbol") or "").upper(), f"8-K filed ({(r.get('symbol') or '').upper()})", "", r.get("finalLink") or r.get("link") or "",
                 _et_to_utc(r.get("acceptedDate")), {"form": r.get("formType")}) for r in rows if r.get("symbol")]


# ── Finnhub ──────────────────────────────────────────────────────────────────
def finnhub_news(category: str = "general") -> list[Item]:
    _, key = _keys()
    rows = _get_json(FINNHUB + "news", {"category": category, "token": key}) or []
    out = []
    for r in rows:
        syms = [s.strip().upper() for s in (r.get("related") or "").split(",") if s.strip()]
        out.append(Item(f"finnhub_{category}", syms[0] if len(syms) == 1 else "", r.get("headline") or "", r.get("summary") or "", r.get("url") or "",
                        _utc(r.get("datetime")), {"related": syms, "publisher": r.get("source") or ""}))
    return out


# ── RSS / Atom (wires, SEC, FDA, halts, Seeking Alpha, short sellers) ─────────────────
def _rss_items(xml_text: str, source: str) -> list[Item]:
    out = []
    try:
        root = ET.fromstring(xml_text.encode("utf-8", "ignore") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError:
        return out
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for e in root.iter("item"):                                  # RSS 2.0
        title = html.unescape((e.findtext("title") or "").strip())
        link = (e.findtext("link") or "").strip()
        desc = html.unescape(re.sub(r"<[^>]+>", " ", e.findtext("description") or ""))[:2000]
        pub = _utc(e.findtext("pubDate") or e.findtext("{http://purl.org/dc/elements/1.1/}date"))
        if title:
            out.append(Item(source, "", title, desc.strip(), link, pub))
    for e in root.findall(".//a:entry", ns):                     # Atom
        title = html.unescape((e.findtext("a:title", default="", namespaces=ns) or "").strip())
        link_el = e.find("a:link", ns)
        link = link_el.get("href", "") if link_el is not None else ""
        summ = html.unescape(re.sub(r"<[^>]+>", " ", e.findtext("a:summary", default="", namespaces=ns) or ""))[:2000]
        pub = _utc(e.findtext("a:updated", default="", namespaces=ns) or e.findtext("a:published", default="", namespaces=ns))
        if title:
            out.append(Item(source, "", title, summ.strip(), link, pub))
    return out


RSS_FEEDS: dict[str, str] = {
    "wire_prn": "https://www.prnewswire.com/rss/news-releases-list.rss",
    "wire_bw": "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeEFpRXQ==",
    "wire_gnw": "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
    "seekingalpha": "https://seekingalpha.com/market_currents.xml",
    "grizzly": "https://grizzlyreports.com/feed/",
    "fuzzypanda": "https://fuzzypandaresearch.com/feed/",
    "bearcave": "https://thebearcave.substack.com/feed",
    "fda_press": "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml",
    "sec_press": "https://www.sec.gov/news/pressreleases.rss",
    "nasdaq_halts": "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts",
}

EDGAR_FORMS = ("8-K", "SC 13D", "SC 13D/A", "SC TO-T", "425", "S-4")


def rss(source: str) -> list[Item]:
    url = RSS_FEEDS[source]
    txt = _get_text(url)
    items = _rss_items(txt, source) if txt else []
    if source == "nasdaq_halts":
        for it in items:
            m = re.search(r"\b([A-Z]{1,5})\b", it.title)
            if m:
                it.symbol = m.group(1)
            it.extra["halt"] = True
    elif source in ("grizzly", "fuzzypanda", "bearcave"):
        for it in items:
            m = re.search(r"\(([A-Z]{1,5})\)", it.title) or re.search(r"\((?:NYSE|NASDAQ|Nasdaq)\s*:\s*([A-Z]{1,5})\)", f"{it.title} {it.text}")
            if m:
                it.symbol = m.group(1)
            if source == "bearcave" and not it.title.lower().startswith("problems at"):
                it.extra["digest"] = True                           # weekly reading lists are not reports
    return items


def edgar_current(form: str, count: int = 40) -> list[Item]:
    """SEC EDGAR 'current events' Atom feed for one form type (public, generic UA, ≤ a few requests per minute)."""
    txt = _get_text("https://www.sec.gov/cgi-bin/browse-edgar", {"action": "getcurrent", "type": form, "count": count, "output": "atom"},
                    headers={"Accept": "application/atom+xml"})
    items = _rss_items(txt, "edgar") if txt else []
    for it in items:
        it.extra["form"] = form
        # title looks like "8-K - COMPANY NAME (0001234567) (Filer)" — the symbol must be resolved by the universe map
        m = re.match(r"^\s*([^-]+?)\s*-\s*(.+?)\s*\(\d{10}\)", it.title)
        if m:
            it.extra["company"] = m.group(2).strip()
    return items


# ── Prediction markets (public APIs) ─────────────────────────────────────────────
def polymarket(query: str = "acquisition") -> list[Item]:
    d = _get_json("https://gamma-api.polymarket.com/public-search", {"q": query})
    out = []
    for ev in (d or {}).get("events", []) or []:
        for m in ev.get("markets", []) or []:
            if m.get("closed"):
                continue
            title = m.get("question") or ev.get("title") or ""
            price = None
            try:
                prices = m.get("outcomePrices")
                if isinstance(prices, str):
                    import json as _j
                    prices = _j.loads(prices)
                price = float(prices[0]) if prices else None
            except Exception:
                pass
            out.append(Item("polymarket", "", title, "", f"https://polymarket.com/event/{ev.get('slug','')}", _utc(m.get("startDate")),
                            {"p_yes": price, "liquidity": m.get("liquidity"), "end": m.get("endDate"), "market_id": str(m.get("id") or m.get("conditionId") or "")}))
    return out


def kalshi(limit: int = 100) -> list[Item]:
    d = _get_json("https://api.elections.kalshi.com/trade-api/v2/markets", {"limit": limit, "status": "open"})
    out = []
    for m in (d or {}).get("markets", []) or []:
        title = m.get("title") or m.get("ticker") or ""
        out.append(Item("kalshi", "", title, m.get("subtitle") or "", f"https://kalshi.com/markets/{m.get('ticker','')}", None,
                        {"yes_bid": m.get("yes_bid"), "yes_ask": m.get("yes_ask"), "ticker": m.get("ticker")}))
    return out


# ── the poll ──────────────────────────────────────────────────────────────────
POLLERS: dict[str, Callable[[], list[Item]]] = {
    "fmp_news": fmp_news, "fmp_pr": fmp_press_releases, "fmp_grades": fmp_grades, "fmp_insider": fmp_insiders,
    "fmp_ma": fmp_mergers, "fmp_8k": fmp_8k,
    "finnhub_general": lambda: finnhub_news("general"), "finnhub_merger": lambda: finnhub_news("merger"),
    **{k: (lambda k=k: rss(k)) for k in RSS_FEEDS},
    **{f"edgar_{f.replace(' ', '_').replace('/', '')}": (lambda f=f: edgar_current(f)) for f in EDGAR_FORMS},
}
SLOW_POLLERS = {"polymarket": lambda: polymarket("acquisition") + polymarket("merger") + polymarket("FDA"), "kalshi": kalshi}


def poll_all(names: Iterable[str] | None = None) -> list[Item]:
    out: list[Item] = []
    for name, fn in POLLERS.items():
        if names and name not in names:
            continue
        try:
            got = fn() or []
            out.extend(got)
        except Exception as e:
            log.warning("rumor_poller_failed", source=name, error=str(e)[:200])
    return out
