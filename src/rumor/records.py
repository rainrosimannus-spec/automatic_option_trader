"""Records batch 2 (Rain 2026-12-11 "build them") — public records that precede or replace the press release:

  edgar_fts        SEC EDGAR full-text search (efts.sec.gov, indexed within minutes of acceptance): 8-K Item 4.02 non-reliance /
                   restatement, Item 3.01 listing deficiency, Item 1.05 cyber incident, Item 2.04 debt acceleration, Form 12b-25
                   late filings, 424B5 equity shelf take-downs, going-concern doubt in 10-Q/10-K. The ticker comes from the
                   index itself ("CervoMed Inc.  (CRVO)  (CIK …)"), so no name lookup is needed.
  scoop            Google News RSS search for deal-talk wording ("in talks to acquire", "exploring a sale", "takeover interest", …).
                   The TARGET named in the headline is resolved to a ticker (the acquirer is not a signal); tier-1 outlets
                   (Reuters, Bloomberg, WSJ, FT, CNBC) are flagged, not required — Google mostly surfaces the aggregators that
                   rewrite them within minutes. Personal, non-commercial feed use per Google's terms.
  fda_crl          openFDA transparency/crl.json. Measured 2026-12-11: the dataset is refreshed in batches about a week behind
                   the letter date (last_updated 11-27, newest letter 11-20), so a signal is emitted ONLY when a letter is ≤ 3
                   days old — today that is almost never; the poller is cheap and fires the day the FDA becomes prompt.
  ibkr_borrow      IBKR public stock-loan file (ftp2.interactivebrokers.com/usa.txt, refreshed every 15 min): borrow fee and
                   shortable shares per US name. A fee ≥ 20% that jumped 1.5× or availability that fell to ≤ 30% of its recent
                   median is the squeeze precondition. Direction −1 (the lending-fee literature: expensive-to-borrow names
                   underperform); the nightly refit decides with/fade from live 5-day moves.
  threshold        Reg SHO threshold lists (Nasdaq + NYSE, daily, free): a NEW entrant has had fails-to-deliver for 5 sessions.
All pollers fail soft to []; outside text is DATA. State lives in data/rumor_records_state.json (own file: the footprint jobs
run in other threads and share nothing with this one)."""
from __future__ import annotations

import json
import re
import statistics
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

import pytz

from src.core.logger import get_logger
from src.rumor.classify import Verdict
from src.rumor.footprints import _item, _name_to_symbol
from src.rumor.sources import Item, _get_json, _get_text, _rss_items

log = get_logger(__name__)
ET = pytz.timezone("US/Eastern")
_STATE = Path("data/rumor_records_state.json")


def _load() -> dict:
    try:
        return json.loads(_STATE.read_text())
    except Exception:
        return {}


def _save(d: dict) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        _STATE.write_text(json.dumps(d))
    except Exception:
        pass


# ── 1. EDGAR full-text search ──────────────────────────────────────────────────────
EFTS = "https://efts.sec.gov/LATEST/search-index"
# (name, query, forms, required 8-K item, class, direction, confidence, label)
EFTS_QUERIES: tuple[tuple, ...] = (
    ("non_reliance", '"non-reliance" OR restatement OR "material weakness"', "8-K", "4.02", "accounting_flag", -1, 0.8, "8-K Item 4.02: non-reliance on previously issued financial statements"),
    ("delisting", 'delisting OR "listing rule" OR "listing standards"', "8-K", "3.01", "listing_deficiency", -1, 0.6, "8-K Item 3.01: listing deficiency / delisting notice"),   # not "minimum bid price": sub-$1 names never pass the universe gate
    ("cyber", '"cybersecurity incident"', "8-K", "1.05", "cyber_incident", -1, 0.5, "8-K Item 1.05: material cybersecurity incident"),
    ("default", '"event of default" OR acceleration', "8-K", "2.04", "debt_default", -1, 0.7, "8-K Item 2.04: triggering event / debt acceleration"),
    ("late_filing", "12b-25", "NT 10-K,NT 10-Q", "", "late_filing", -1, 0.6, "Form 12b-25: periodic report will be late"),
    ("shelf_takedown", '"shares of our common stock" underwriters', "424B5", "", "offering", -1, 0.6, "424B5 prospectus supplement: equity take-down"),
    ("going_concern", '"substantial doubt" "going concern"', "10-Q,10-K", "", "accounting_flag", -1, 0.6, "periodic report: substantial doubt about going concern"),
)
_TICKER = re.compile(r"\(([A-Z][A-Z.\-]{0,5})(?:,\s*[A-Z.\-]+)*\)\s+\(CIK\s+(\d+)\)")


def efts_search(q: str, forms: str, startdt: str, enddt: str, fetch: Callable | None = None) -> list[dict]:
    d = (fetch or _get_json)(EFTS, {"q": q, "forms": forms, "dateRange": "custom", "startdt": startdt, "enddt": enddt}, headers={"Accept": "application/json"})
    hits = (((d or {}).get("hits") or {}).get("hits")) or []
    total = int((((d or {}).get("hits") or {}).get("total") or {}).get("value") or len(hits))
    if total > len(hits):
        log.debug("rumor_efts_truncated", q=q[:40], total=total, got=len(hits))
    return hits


def parse_efts_hits(hits: list[dict], required_item: str = "") -> list[dict]:
    """Index hits (one per document) → one row per FILING with a ticker: {adsh, symbol, company, form, file_date, items, url}."""
    out, seen = [], set()
    for h in hits:
        s = h.get("_source") or {}
        adsh = str(s.get("adsh") or str(h.get("_id") or "").split(":")[0])
        if not adsh or adsh in seen:
            continue
        items = [str(x) for x in (s.get("items") or [])]
        if required_item and required_item not in items:
            continue
        names = s.get("display_names") or []
        m = _TICKER.search(str(names[0])) if names else None
        if not m:
            continue
        seen.add(adsh)
        cik = int(m.group(2))
        out.append({"adsh": adsh, "symbol": m.group(1).upper(), "company": str(names[0]).split("  (")[0].strip(), "form": str(s.get("form") or ""),
                    "file_date": str(s.get("file_date") or ""), "items": items,
                    "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/"})
    return out


def edgar_fulltext(fetch: Callable | None = None, today: Optional[date] = None) -> list[Item]:
    today = today or datetime.utcnow().date()
    st = _load()
    done = st.setdefault("efts_done", [])
    start, end = (today - timedelta(days=1)).isoformat(), today.isoformat()
    out: list[Item] = []
    for name, q, forms, item, klass, d, conf, label in EFTS_QUERIES:
        try:
            hits = efts_search(q, forms, start, end, fetch)
        except Exception as e:
            log.debug("rumor_efts_failed", query=name, error=str(e)[:120])
            continue
        for f in parse_efts_hits(hits, item):
            key = f"{name}:{f['adsh']}"
            if key in done:
                continue
            done.append(key)
            v = Verdict(klass, d, conf, True, "footprint", label)
            out.append(_item("edgar_fts", f["symbol"], f"{f['form']} {f['company'][:60]} — {label}", v, url=f["url"], published=datetime.utcnow(),
                             adsh=f["adsh"], items=f["items"], query=name, file_date=f["file_date"]))
    del done[:-4000]
    _save(st)
    return out


# ── 2. scoop headlines ───────────────────────────────────────────────────────────
GNEWS = "https://news.google.com/rss/search"
SCOOP_QUERIES = (
    '"in talks to acquire" OR "in talks to buy" OR "exploring a sale" OR "exploring sale" OR "weighing a bid" OR "sale process" when:1d',
    '"takeover approach" OR "nears deal to acquire" OR "nears deal to buy" OR "takeover interest" OR "in talks to merge" OR "possible merger" when:1d',
    '"strategic alternatives" OR "takeover bid" OR "buyout offer" OR "to be acquired" OR "acquisition talks" OR "merger talks" OR "attracts interest" when:1d',
)
# tier-1 scoop outlets: recorded in extra["tier1"] (Google News mostly surfaces the aggregators that rewrite them, so NOT a filter)
SCOOP_SOURCES = ("reuters", "bloomberg", "wall street journal", "wsj", "financial times", "ft.com", "cnbc", "axios", "the information", "semafor",
                 "betaville", "dealreporter", "new york times", "barron")
_CAP = r"[A-Z][\w&'.\-]*"
_RUN = rf"{_CAP}(?:(?:\s+[a-z][\w'\-]*){{0,3}}\s+(?:{_CAP}|&))*"       # 'AI cybersecurity startup Noma Security' — lowercase gaps, ends on a capital
_TICKER_IN_TITLE = re.compile(r"\(([A-Z]{1,5}):(?:NYSE|NASDAQ|Nasdaq)\)|\((?:NYSE|NASDAQ|Nasdaq)\s*:\s*([A-Z]{1,5})\)")
_PAT_A = re.compile(r"(?i:\b(?:to acquire|to buy|acquires?|buys?|take over|takeover of|acquisition of|bid for|offer for|deal for|deal to (?:buy|acquire)|"
                    r"merger with|merge with|merger talks with|combination with|talks with|talks over|approach for|interest in|stake in)\s+(?:(?:a|an|the|its|rival|"
                    r"possible|potential|majority|minority|controlling|US|U\.S\.|British|German|French|Japanese|Canadian|Dutch|Swiss)\s+)*)(?:[a-z][\w'\-]*\s+){0,3}?(?P<tgt>" + _RUN + ")")
_PAT_B = re.compile(r"^(?P<tgt>" + _RUN + r")\s+(?i:(?:is |are )?(?:reportedly |said to be )?(?:(?:explor(?:es|ing)|weigh(?:s|ing)|consider(?:s|ing)|mull(?:s|ing)|"
                    r"review(?:s|ing))\s+(?:a |its |strategic )?(?:sale|options|alternatives|takeover|buyout|merger|bid)|(?:receives?|gets?|rejects?|attracts?|"
                    r"draws?|fields?|has received)\s+.{0,40}?(?:takeover|buyout|acquisition|bid|approach|interest|offer)|(?:begins|launches|initiates|announces|"
                    r"starts|kicks off)\s+(?:a |its )?(?:formal |strategic )?(?:strategic )?(?:alternatives|review|sale process|sale)|(?:gains|jumps|surges|rises|soars|"
                    r"climbs|rallies)\s+(?:\d+% )?on\s+(?:reports? of |a report of |news of )?(?:takeover|buyout|bid|deal|merger|acquisition)|(?:in play|"
                    r"a takeover target|to be acquired|being acquired|in talks to be acquired|in talks to sell itself|up for sale)))")
_DESCRIPTOR = re.compile(r"\b(?:maker|owner|operator|parent|giant|rival|startup|company|firm|drugmaker|chipmaker|retailer|lender|insurer|miner|developer|"
                         r"unit|brand|chain|group|producer|supplier|provider|biotech|carrier|airline|automaker)\b", re.I)
_STOP = {"us", "u.s.", "eu", "uk", "china", "senate", "house", "congress", "fed", "white house", "iran", "russia", "ukraine", "trump", "biden", "europe",
         "india", "japan", "israel", "formula"}


def clean_headline(title: str) -> tuple[str, str]:
    """→ (headline without outlet/attribution decorations, outlet name lower-cased or '')."""
    t = (title or "").strip()
    outlet = ""
    if " - " in t:
        t, outlet = t.rsplit(" - ", 1)
    t = re.sub(r"^\s*(?:exclusive|report|scoop|cpi)\s*[:|]\s*", "", t, flags=re.I)
    t = re.sub(r"\s*[:–—-]\s*(?:bloomberg|reuters|wsj|ft|cnbc)\b.*$", "", t, flags=re.I)
    t = re.sub(r",?\s*(?:sources? say|sources? said|people familiar.*|according to.*|[A-Za-z ]+ reports?)\s*$", "", t, flags=re.I)
    t = re.sub(r"[‘'“\"][^’'”\"]{1,40}[’'”\"]\s*", "", t)          # 'Hunger Games' maker Lionsgate → maker Lionsgate
    t = re.sub(r"\s*\((?:[A-Z]{1,5}(?::[A-Z]+)?|(?:NYSE|NASDAQ|Nasdaq|TSX|ASX|LSE)\s*:\s*[A-Z.]{1,6})\)", "", t)   # (GNLN) / (MICC:NYSE) / (NYSE: GE)
    t = re.sub(r",?\s+(?:Inc|Corp|Corporation|Co|Ltd|PLC|LLC|NV|SA|AG|Holdings?)\.?(?=[\s,]|$)", "", t)             # Greenlane Holdings, Inc. → Greenlane
    return t.strip(" ,.;"), outlet.strip().lower()


def scoop_target(title: str) -> str:
    """The company the headline says is being bought / sold / approached ('' when none)."""
    t, _ = clean_headline(title)
    m = _PAT_A.search(t) or _PAT_B.match(t)
    if not m:
        return ""
    tgt = m.group("tgt").strip(" .,'&")
    words = tgt.split()
    idx = [i for i, w in enumerate(words[:-1]) if _DESCRIPTOR.fullmatch(w)]
    if idx:
        words = words[idx[-1] + 1:]
    while words and words[-1].lower() in ("of", "de", "&"):
        words.pop()
    tgt = " ".join(words)
    if len(tgt) < 3 or tgt.lower() in _STOP or tgt.split()[0].lower() in _STOP:
        return ""
    return tgt


def scoop_source_ok(title: str) -> bool:
    low = (title or "").lower()
    return any(s in low for s in SCOOP_SOURCES)


def scoop_headlines(fetch: Callable | None = None, max_age_h: float = 36.0, now: Optional[datetime] = None) -> list[Item]:
    now = now or datetime.utcnow()
    st = _load()
    done = st.setdefault("scoop_done", [])
    cache = st.setdefault("names", {})
    out: list[Item] = []
    for q in SCOOP_QUERIES:
        txt = (fetch or _get_text)(GNEWS, {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
        for it in (_rss_items(txt, "scoop") if txt else []):
            if it.published_at is not None and (now - it.published_at) > timedelta(hours=max_age_h):
                continue
            tgt = scoop_target(it.title)
            if not tgt:
                continue
            key = re.sub(r"[^a-z0-9 ]", "", clean_headline(it.title)[0].lower())[:100]
            if key in done:
                continue
            done.append(key)
            m = _TICKER_IN_TITLE.search(it.title)
            sym = (m.group(1) or m.group(2)) if m else _name_to_symbol(tgt, cache)
            if not sym:
                continue
            _, outlet = clean_headline(it.title)
            tier1 = scoop_source_ok(it.title)
            v = Verdict("takeover_rumor", +1, 0.6, True, "footprint", f"deal-talk headline ({outlet or 'wire'}) naming {tgt} as the target")
            out.append(_item("scoop", sym, it.title[:200], v, url=it.url, text=it.text[:400], published=it.published_at or now, target=tgt, outlet=outlet, tier1=tier1))
    del done[:-1000]
    _save(st)
    return out


# ── 3. openFDA complete response letters ───────────────────────────────────────────
OPENFDA_CRL = "https://api.fda.gov/transparency/crl.json"


def fda_crls(fetch: Callable | None = None, today: Optional[date] = None, max_age_days: int = 3) -> list[Item]:
    today = today or datetime.utcnow().date()
    years = [today.year] + ([today.year - 1] if today.month == 1 else [])
    st = _load()
    done = st.setdefault("crl_done", [])
    cache = st.setdefault("names", {})
    out: list[Item] = []
    for y in years:
        d = (fetch or _get_json)(OPENFDA_CRL, {"search": f"letter_year:{y}", "limit": 500})
        for r in ((d or {}).get("results") or []):
            try:
                ld = datetime.strptime(str(r.get("letter_date") or ""), "%m/%d/%Y").date()
            except ValueError:
                continue
            if (today - ld).days > max_age_days or ld > today + timedelta(days=1):
                continue
            key = str(r.get("file_name") or f"{r.get('company_name')}|{r.get('letter_date')}")
            if key in done:
                continue
            done.append(key)
            company = str(r.get("company_name") or "")
            sym = _name_to_symbol(company, cache) if company else ""
            if not sym:
                continue
            apps = r.get("application_number") or []
            app = apps[0] if isinstance(apps, list) and apps else str(apps or "")
            v = Verdict("fda_negative", -1, 0.8, True, "footprint", "FDA complete response letter posted on openFDA")
            out.append(_item("fda_crl", sym, f"FDA complete response letter to {company[:60]} ({app})", v,
                             url="https://open.fda.gov/apis/transparency/completeresponseletters/", published=datetime.combine(ld, datetime.min.time()),
                             letter_date=ld.isoformat(), approval_status=str(r.get("approval_status") or "")))
    del done[:-2000]
    _save(st)
    return out


# ── 4. IBKR stock-loan file ─────────────────────────────────────────────────────────
IBKR_LOAN_URL = "ftp://shortstock:@ftp2.interactivebrokers.com/usa.txt"
_SYM = re.compile(r"^[A-Z]{1,5}$")


def fetch_loan_file(timeout: int = 90) -> str:
    with urllib.request.urlopen(IBKR_LOAN_URL, timeout=timeout) as f:      # passive FTP, anonymous "shortstock" login IBKR publishes
        return f.read().decode("utf-8", "replace")


def parse_loan_file(txt: str) -> dict[str, tuple[float, float]]:
    """#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI| → {SYM: (fee_pct, available_shares)} for USD common symbols."""
    out: dict[str, tuple[float, float]] = {}
    for line in (txt or "").splitlines():
        if not line or line.startswith("#"):
            continue
        p = line.split("|")
        if len(p) < 8 or p[1] != "USD" or not _SYM.match(p[0]):
            continue
        try:
            fee = float(p[6])
            avail = float(p[7].replace(">", "").replace(",", "") or 0)
        except ValueError:
            continue
        out[p[0]] = (fee, avail)
    return out


def borrow_squeeze(fetch: Callable | None = None, min_fee: float = 20.0, fee_jump: float = 1.5, avail_drop: float = 0.3, min_hist: int = 4,
                   today: Optional[date] = None) -> list[Item]:
    today = today or datetime.utcnow().date()
    rows = parse_loan_file((fetch or fetch_loan_file)())
    if not rows:
        return []
    st = _load()
    hist: dict[str, list] = st.setdefault("borrow_hist", {})
    fired: dict[str, str] = st.setdefault("borrow_fired", {})
    out: list[Item] = []
    for sym, (fee, avail) in rows.items():
        h = hist.get(sym)
        if h is None:
            if fee < 5.0:
                continue                                              # only names whose borrow already costs something are tracked
            h = hist[sym] = []
        if len(h) >= min_hist and fired.get(sym) != today.isoformat():
            med_fee = statistics.median(x[0] for x in h)
            med_av = statistics.median(x[1] for x in h)
            if fee >= min_fee and (fee >= fee_jump * max(med_fee, 1.0) or (med_av > 0 and avail <= avail_drop * med_av)):
                fired[sym] = today.isoformat()
                v = Verdict("borrow_squeeze", -1, 0.5, True, "footprint", "IBKR stock loan: borrow fee / availability tightening")
                out.append(_item("ibkr_borrow", sym, f"Borrow fee {fee:.0f}% (median {med_fee:.0f}%), {avail/1e6:.2f}M shortable (median {med_av/1e6:.2f}M)",
                                 v, published=datetime.utcnow(), fee=fee, available=avail, median_fee=med_fee, median_available=med_av))
        h.append([fee, avail])
        del h[:-12]
    for sym in list(hist):
        if sym not in rows or all(x[0] < 5.0 for x in hist[sym]):
            del hist[sym]
    for sym in list(fired):
        if fired[sym] < (today - timedelta(days=7)).isoformat():
            del fired[sym]
    _save(st)
    return out


# ── 5. Reg SHO threshold lists ─────────────────────────────────────────────────────────
def parse_threshold(txt: Optional[str]) -> set[str]:
    """Nasdaq / NYSE pipe files: Symbol|Security Name|Market Category|Reg SHO Threshold Flag|…; a stub (header + timestamp) → empty."""
    out = set()
    for line in (txt or "").splitlines()[1:]:
        p = line.split("|")
        if len(p) >= 4 and _SYM.match(p[0].strip()) and p[3].strip().upper() == "Y":
            out.add(p[0].strip())
    return out


def threshold_lists(fetch: Callable | None = None, today: Optional[date] = None) -> list[Item]:
    today = today or datetime.now(ET).date()
    st = _load()
    done: list = st.setdefault("thr_days", [])
    prev = set(st.get("thr_prev") or [])
    get = fetch or _get_text
    out: list[Item] = []
    for back in (0, 1, 2, 3):
        day = today - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        if day.isoformat() in done:
            break
        nq = parse_threshold(get(f"https://www.nasdaqtrader.com/dynamic/symdir/regsho/nasdaqth{day:%Y%m%d}.txt"))
        ny = parse_threshold(get("https://www.nyse.com/api/regulatory/threshold-securities/download", {"selectedDate": day.isoformat()}))
        if not nq or not ny:
            continue                                                  # one list not published yet (NYSE posts a stub before 21:00 ET)
        syms = nq | ny
        new = sorted(syms - prev) if prev else []                     # the first run only sets the baseline
        done.append(day.isoformat())
        del done[:-10]
        st["thr_prev"] = sorted(syms)
        for sym in new:
            v = Verdict("threshold_list", -1, 0.4, True, "footprint", "new on the Reg SHO threshold list (fails to deliver ≥ 5 sessions)")
            out.append(_item("threshold", sym, f"{sym} joins the Reg SHO threshold list ({day.isoformat()})", v,
                             url="https://www.nasdaqtrader.com/trader.aspx?id=RegSHOThreshold", published=datetime.utcnow(), day=day.isoformat()))
        break
    _save(st)
    return out


# ── schedules ──────────────────────────────────────────────────────────────────────
def medium_records() -> list[Item]:
    """Every 5 min, around the clock: filings and scoops."""
    out: list[Item] = []
    for name, fn in (("edgar_fts", edgar_fulltext), ("scoop", scoop_headlines)):
        try:
            out.extend(fn() or [])
        except Exception as e:
            log.warning("rumor_record_failed", source=name, error=str(e)[:160])
    return out


def slow_records() -> list[Item]:
    """Hourly: openFDA letters, the IBKR loan file, the threshold lists."""
    out: list[Item] = []
    for name, fn in (("fda_crl", fda_crls), ("ibkr_borrow", borrow_squeeze), ("threshold", threshold_lists)):
        try:
            out.extend(fn() or [])
        except Exception as e:
            log.warning("rumor_record_failed", source=name, error=str(e)[:160])
    return out
