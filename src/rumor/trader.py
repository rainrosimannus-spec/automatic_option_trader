"""Rumor engine: detect → classify → gate → select → execute (paper or live) → exit stack → flat by the close.

Paper mode (dry_run): fills simulated against real quotes (bid/ask), IBKR fixed commissions + SEC/FINRA fees charged,
every bet and every untraded signal recorded so the two-week dry run can be judged from the ledger.
Live mode: identical decisions; orders via src.rumor.broker.RumorBroker on the sub-account's own gateway, behind the one
`_execute` step every entry / hedge / exit goes through (paper → shadow → live, see RumorEngine.exec_mode)."""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, time as dtime, timedelta
from typing import Optional

import pytz
from sqlalchemy import select

from src.core.logger import get_logger
from src.rumor import db as rdb
from src.rumor.classify import CLASSES, Verdict, acquirer_side, by_llm, by_rules, deal_headline, headline_guard
from src.rumor.config import RumorConfig
from src.rumor.evidence import stack, to_item, votes_from_signals
from src.rumor.impact import PRIORS, expected_edge_bp, refit_class_stats
from src.rumor.quotes import Q, Quotes
from src.rumor.riskdata import vol_beta
from src.rumor.sizing import equal_slot, size_notional
from src.rumor.review import class_factor, score_bet
from src.rumor.bookrisk import exposure, noise_bp, would_breach
from src.rumor.earned import earned_risk
from src.rumor.sources import Item, poll_all
from src.rumor.strategies import Strategy, exit_due, hold_until, in_open_entry_window, resolve, trade_day
from src.rumor.universe import is_etf_like, passes, quote_facts, symbol_from_text

log = get_logger(__name__)
ET = pytz.timezone("US/Eastern")
NOISY_SOURCES = {"finnhub_general", "seekingalpha", "wire_prn", "wire_bw", "wire_gnw", "fmp_news"}   # LLM only when a symbol is known
# footprints are actionable longer than a headline: a 17:00 ET contract list trades at the next 04:00 ET open
MAX_AGE_MIN = {"acquirer": 6 * 60, "gov_contract": 18 * 60, "trial_terminated": 26 * 60, "hsr_clearance": 26 * 60, "short_pressure": 26 * 60, "odds_jump": 6 * 60,
               "flow_calls": 4 * 60, "flow_puts": 4 * 60, "halt_reopen": 30, "court_ruling": 24 * 60,
               "takeover_rumor": 6 * 60, "accounting_flag": 26 * 60, "listing_deficiency": 26 * 60, "cyber_incident": 26 * 60, "debt_default": 26 * 60,
               "late_filing": 26 * 60, "borrow_squeeze": 26 * 60, "threshold_list": 26 * 60, "insider_cluster": 26 * 60, "insider_sell_unusual": 26 * 60,
               "insider_buy": 26 * 60, "stacked": 26 * 60, "earnings_sue_pos": 26 * 60, "earnings_sue_neg": 26 * 60, "iv_kink": 26 * 60,
               "skew_shift": 26 * 60, "attention_spike": 26 * 60}


def now_et() -> datetime:
    return datetime.now(ET)


def _hhmm(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))


def _bp(a: float, b: float) -> float:
    return (a / b - 1.0) * 1e4


class RumorEngine:
    def __init__(self, cfg: RumorConfig, quotes: Quotes, alerts=None, llm_client=None, broker=None):
        self.cfg = cfg
        self.quotes = quotes
        self.alerts = alerts
        self.llm = llm_client
        self.broker = broker                        # src.rumor.broker.RumorBroker or None (paper)
        self._exit_tries: dict[int, int] = {}       # bet id → unfilled live exit attempts (limit widens each try)
        self._stop_hits: dict[int, tuple[int, float]] = {}   # bet id → (consecutive passes with the stop touched, monotonic first hit)
        self._seen: dict[str, float] = {}           # dedupe_key → ts
        self._stats: dict[str, dict] = {}
        self._stats_at = 0.0
        self._name_cache: dict[str, str] = {}
        self._strategies: dict[str, Strategy] = {}
        self._strategies_at = 0.0

    # ── helpers ─────────────────────────────────────────────────────
    def alert(self, text: str, priority: str = "default") -> None:
        log.info("rumor_alert", text=text[:200])
        if self.alerts is not None:
            try:
                self.alerts.send(f"{self.cfg.alert_prefix}: {text}", priority=priority)
            except Exception as e:
                log.warning("rumor_alert_failed", error=str(e))

    def stats(self, s) -> dict[str, dict]:
        if time.time() - self._stats_at > 3600 or not self._stats:
            self._stats = refit_class_stats(s)
            self._stats_at = time.time()
        return self._stats

    def strategies(self, s) -> dict[str, Strategy]:
        """Seed ← live refit rows ← settings overrides; multi-day strategies drop out when overnight holds are not allowed."""
        if time.time() - self._strategies_at > 600 or not self._strategies:
            live = {}
            for row in s.scalars(select(rdb.StrategyRow).where(rdb.StrategyRow.source == "live")).all():
                live[row.klass] = Strategy(row.klass, row.mode, row.entry, row.hold_days, row.stop_pct, row.edge_bp, "live", row.note)
            table = resolve(self.cfg.strategies, live)
            r = self.cfg.rails
            out = {}
            for k, st in table.items():
                if st.hold_days > 0 and not r.allow_overnight:
                    st = Strategy(k, "off", st.entry, st.hold_days, st.stop_pct, 0.0, st.source, "overnight holds disabled by the rails")
                if st.hold_days > r.max_hold_days:
                    st = Strategy(k, st.mode, st.entry, r.max_hold_days, st.stop_pct, st.edge_bp, st.source, st.note)
                out[k] = st
            self._strategies, self._strategies_at = out, time.time()
        return self._strategies

    def fees(self, qty: int, price: float, sell: bool) -> float:
        c = self.cfg
        comm = min(max(c.commission_min, c.commission_per_share * qty), 0.01 * qty * price)
        if sell:
            comm += c.sec_fee_rate * qty * price + min(c.finra_taf_per_share * qty, c.finra_taf_cap)
        return round(comm, 4)

    def round_trip_cost_bp(self, price: float, qty: int) -> float:
        if qty <= 0 or price <= 0:
            return 1e9
        return (self.fees(qty, price, False) + self.fees(qty, price, True)) / (qty * price) * 1e4 + 2 * self.cfg.limit_slip_bp

    # ── execution link (src/rumor/broker.py; built 2026-12-12 before the sub-account exists) ──────────
    def exec_mode(self) -> str:
        """paper (no account / no gateway) | shadow (account + gateway, dry_run: orders journaled, fills paper) | live."""
        if self.broker is None or not self.cfg.account.strip() or not self.broker.is_connected():
            return "paper"
        return "shadow" if self.cfg.dry_run else "live"

    def is_live(self) -> bool:
        return self.exec_mode() == "live"

    def _execute(self, s, symbol: str, action: str, qty: int, limit: float, what: str) -> Optional[tuple[int, float, float, list]]:
        """One fill → (qty, price, fee, order_ids), or None when nothing filled. Paper/shadow: the slipped quote IS the fill
        and the fee is the model's; live: a marketable limit goes to IBKR and what filled comes back (IBKR's commission
        when it was reported, the model's otherwise). A partial live fill is booked for the filled part."""
        mode = self.exec_mode()
        if mode == "paper":
            return qty, limit, self.fees(qty, limit, sell=(action == "SELL")), []
        if mode == "shadow":
            rdb.journal(s, "shadow", f"would send {action} {qty} {symbol} limit {limit:.2f} on {self.cfg.account} ({what})")
            return qty, limit, self.fees(qty, limit, sell=(action == "SELL")), []
        if not self.broker.ensure_trading():
            rdb.journal(s, "exec", f"execution link down: {what} {action} {qty} {symbol} NOT sent")
            return None
        f = self.broker.execute(symbol, action, qty, limit, wait=self.cfg.fill_wait_secs)
        if not f.ok:
            rdb.journal(s, "exec", f"{what}: {action} {qty} {symbol} limit {limit:.2f} → {f.status}{': ' + f.reason if f.reason else ''}")
            return None
        fee = f.commission if f.commission > 0 else self.fees(f.filled, f.avg_price, sell=(action == "SELL"))
        if f.status == "Partial":
            rdb.journal(s, "exec", f"{what}: partial fill {f.filled}/{qty} {symbol} @ {f.avg_price:.2f}, remainder cancelled")
        return f.filled, f.avg_price, fee, list(f.order_ids)

    def reconcile(self) -> dict:
        """Shadow/live: the ledger's live open bets vs the account's stock positions, by symbol. Mismatches are journaled and
        alerted once per distinct state, never traded away by code. Also refreshes the page's broker state keys."""
        if self.broker is None or self.exec_mode() == "paper":
            return {}
        try:
            pos = {p.symbol: int(p.quantity) for p in self.broker.positions()}
        except Exception as e:
            log.warning("rumor_reconcile_read_failed", error=str(e)[:160])
            return {}
        with rdb.rum_session() as s:
            want: dict[str, int] = {}
            for b in self.open_bets(s):
                if b.dry:
                    continue
                want[b.symbol] = want.get(b.symbol, 0) + (b.quantity if b.side == "LONG" else -b.quantity)
            diffs = {sym: (want.get(sym, 0), pos.get(sym, 0)) for sym in set(want) | set(pos) if want.get(sym, 0) != pos.get(sym, 0)}
            txt = "; ".join(f"{k}: ledger {a:+d} vs account {c:+d}" for k, (a, c) in sorted(diffs.items()))
            if txt != rdb.get_state(s, "reconcile_last", ""):
                rdb.set_state(s, "reconcile_last", txt)
                if txt:
                    rdb.journal(s, "reconcile", "MISMATCH " + txt[:900])
                    self.alert("position mismatch: " + txt[:200], priority="high")
                else:
                    rdb.journal(s, "reconcile", "ledger and account agree")
            n = self.broker.account_numbers()
            rdb.set_state(s, "exec_mode", self.exec_mode())
            rdb.set_state(s, "broker_nlv", round(n.nlv, 2) if n else 0)
            rdb.set_state(s, "broker_cash", round(n.cash, 2) if n else 0)
            rdb.set_state(s, "broker_account", self.cfg.account)
            return {"diffs": diffs, "positions": pos}

    def _resolve_symbol(self, it: Item) -> str:
        if it.symbol:
            return it.symbol.upper()
        s = symbol_from_text(f"{it.title} {it.text}")
        if s:
            return s
        rel = it.extra.get("related") or []
        if len(rel) == 1:
            return rel[0]
        company = it.extra.get("company")
        if company:
            return self._lookup_name(company)
        return ""

    def _lookup_name(self, company: str) -> str:
        key = re.sub(r"[^a-z0-9 ]", "", company.lower())[:60]
        if key in self._name_cache:
            return self._name_cache[key]
        sym = ""
        try:
            import requests
            from src.core.config import get_settings
            k = (get_settings().raw.get("fmp", {}) or {}).get("api_key", "")
            r = requests.get("https://financialmodelingprep.com/stable/search-name", params={"query": company[:60], "limit": 3, "apikey": k}, timeout=8)
            rows = r.json() if r.status_code == 200 else []
            for row in rows:
                ex = str(row.get("exchange") or row.get("exchangeShortName") or "").upper()
                if any(x in ex for x in ("NYSE", "NASDAQ", "AMEX")) and re.fullmatch(r"[A-Z]{1,5}", str(row.get("symbol") or "")):
                    sym = row["symbol"].upper()
                    break
        except Exception:
            pass
        self._name_cache[key] = sym
        return sym

    # ── 1. detect + classify + gate ───────────────────────────────────────
    def poll(self, items: Optional[list[Item]] = None) -> dict:
        """Network work (classification, quote facts) happens OUTSIDE any DB session; the write is one short transaction."""
        items = poll_all() if items is None else items
        now = time.time()
        for k, ts in list(self._seen.items()):
            if now - ts > 48 * 3600:
                del self._seen[k]
        if not self._seen:
            with rdb.rum_session() as s:
                for key, ts in s.execute(select(rdb.Signal.dedupe_key, rdb.Signal.seen_at).where(rdb.Signal.seen_at >= datetime.utcnow() - timedelta(hours=48))).all():
                    self._seen[key] = ts.timestamp()
                stats = self.stats(s)
        else:
            with rdb.rum_session() as s:
                stats = self.stats(s)
        new, llm_used = 0, 0
        pending: list[tuple[rdb.Signal, bool, Verdict, Item]] = []
        for it in items:
            sym = self._resolve_symbol(it)
            it.symbol = sym
            key = it.dedupe_key
            if key in self._seen:
                continue
            self._seen[key] = now
            new += 1
            v = by_rules(it.title, it.text, it.source, it.extra)
            if v.by != "footprint" and (v.klass == "other" or v.confidence < 0.6) and self.cfg.classify_with_llm and self.llm is not None and llm_used < self.cfg.max_llm_items_per_poll \
                    and sym and not is_etf_like(sym) and (it.source not in NOISY_SOURCES or v.klass != "other"):
                lv = by_llm(self.llm, self.cfg.classifier_model, sym, it.title, it.text, it.source)
                llm_used += 1
                if lv is not None and (lv.confidence > v.confidence or v.klass == "other"):
                    v = headline_guard(lv, it.title)                      # the LLM reads the body; the headline still has to carry the class
            # 2026-12-15: the BUYER of a deal is a −1 class whatever the headline was labelled (takeover, fda_positive, other…):
            # AZN was booked long on "AstraZeneca strikes $11.2bn deal for Rhythm" + "AstraZeneca to buy … Rhythm" (fda_positive from the body).
            # Checked BEFORE the noise gate so a headline the rules call "other" still lands as acquirer.
            if sym and v.klass not in ("acquirer", "halt_news") and deal_headline(it.title) and not is_etf_like(sym) \
                    and acquirer_side(it.title, (quote_facts(sym) or {}).get("name", "")):
                v = Verdict("acquirer", -1, 0.6, v.is_new, v.by, f"acquirer side of a deal (premium goes to the target); headline read as {v.klass}")
            if v.klass == "other" and v.by != "llm":
                continue                                              # unclassified noise is counted, not stored
            in_uni, why, px = False, "no symbol", 0.0
            if sym and not is_etf_like(sym):
                facts = quote_facts(sym)
                r = self.cfg.rails
                in_uni, why = passes(facts, min_price=r.min_price, min_market_cap=r.min_market_cap, min_avg_volume=r.min_avg_volume, min_avg_dollar_volume=r.min_avg_dollar_volume)
                px = float((facts or {}).get("price") or 0.0)
            score = expected_edge_bp(v.klass, v.confidence, stats, 0.0) if v.direction else 0.0
            sig = rdb.Signal(published_at=it.published_at, source=it.source, symbol=sym, title=it.title[:500], text=(it.text or "")[:2000],
                             url=it.url[:500], dedupe_key=key[:160], klass=v.klass, direction=v.direction, confidence=v.confidence,
                             is_new=v.is_new, classifier=v.by, in_universe=in_uni, score=score, price_at_seen=px,
                             note=(v.reason + ("" if in_uni else f"; gate: {why}"))[:400])
            pending.append((sig, in_uni and bool(v.direction) and v.confidence >= 0.6 and v.is_new, v, it))
        if pending:
            with rdb.rum_session() as s:
                for sig, hot, v, it in pending:
                    s.add(sig)
                    if hot:
                        s.flush()
                        rdb.journal(s, "signal", f"{sig.symbol} {v.klass} {'+' if v.direction > 0 else '−'} conf {v.confidence:.2f} [{it.source}] {it.title[:120]}", sig.id)
        if new:
            log.info("rumor_poll", items=len(items), new=new, stored=len(pending), llm=llm_used)
        stacked = self.stack_evidence([sig.symbol for sig, hot, v, it in pending if hot and it.source != "evidence"])
        return {"items": len(items), "new": new, "stored": len(pending) + stacked, "llm": llm_used, "stacked": stacked}

    def stack_evidence(self, symbols: list[str]) -> int:
        """For names that just received a tradable signal: combine the week's independent classes; a new combination is fed back
        through poll() as a `stacked` signal (its dedupe key is the set of classes, so the same stack never re-fires)."""
        syms = sorted(set(symbols))
        if not syms:
            return 0
        items = []
        with rdb.rum_session() as s:
            live = {row.klass: {"n": row.live_n, "t": row.live_t} for row in s.scalars(select(rdb.StrategyRow)).all()}
            lo = datetime.utcnow() - timedelta(days=7)
            for sym in syms:
                rows = list(s.scalars(select(rdb.Signal).where(rdb.Signal.symbol == sym, rdb.Signal.seen_at >= lo)).all())
                st = stack(sym, votes_from_signals(rows), live)
                if st is not None:
                    items.append(to_item(st))
        if not items:
            return 0
        r = self.poll(items)
        return int(r.get("stored", 0))

    # ── 2. select ─────────────────────────────────────────────────────────
    def candidates(self, s, t: Optional[datetime] = None) -> list[tuple[rdb.Signal, Strategy]]:
        """Signals whose class has an ACTIVE strategy: 'open' strategies on their trade day inside the opening window, 'now'
        strategies while fresh. Ranked by the strategy's expected edge × confidence."""
        t = t or now_et()
        now = t.astimezone(pytz.utc).replace(tzinfo=None) if t.tzinfo else datetime.utcnow()   # the session clock, so tests are deterministic
        table = self.strategies(s)
        active = {k for k, st in table.items() if st.active}
        if not active:
            return []
        oldest = now - timedelta(hours=96)
        rows = list(s.scalars(select(rdb.Signal).where(rdb.Signal.in_universe.is_(True), rdb.Signal.direction != 0, rdb.Signal.is_new.is_(True),
                                                        rdb.Signal.confidence >= 0.6, rdb.Signal.traded.is_(False), rdb.Signal.seen_at >= oldest,
                                                        rdb.Signal.klass.in_(sorted(active)))).all())
        out = []
        for r in rows:
            st = table[r.klass]
            if st.entry == "open":
                if not in_open_entry_window(t, trade_day(r.seen_at)):
                    continue
            else:
                cutoff = now - timedelta(minutes=MAX_AGE_MIN.get(r.klass, self.cfg.signal_max_age_min))
                if r.seen_at < cutoff or (r.published_at is not None and r.published_at < cutoff):
                    continue
            if st.side_for(r.direction) == "SHORT" and not self.cfg.rails.allow_short:
                continue                                                       # paper mirrors live: no shorts without borrow
            why = self._blocked(s, r, now)
            if why:
                if why not in (r.note or ""):
                    r.note = ((r.note or "") + f"; skipped: {why}").strip("; ")[:400]
                continue
            out.append((r, st))
        out.sort(key=lambda rs: -(rs[1].edge_bp * rs[0].confidence))
        return out

    def _blocked(self, s, r: rdb.Signal, now: datetime) -> str:
        """Signal-quality gates (2026-12-14): a fresh opposite-direction signal on the same name, or a headline earnings beat/miss
        with no earnings-surprise record behind it (previews and recaps read as results)."""
        cfg = self.cfg
        if cfg.conflict_window_h > 0:
            lo = now - timedelta(hours=cfg.conflict_window_h)
            c = s.scalars(select(rdb.Signal).where(rdb.Signal.symbol == r.symbol, rdb.Signal.direction == -r.direction, rdb.Signal.id != r.id,
                                                   rdb.Signal.in_universe.is_(True), rdb.Signal.is_new.is_(True), rdb.Signal.confidence >= 0.6,
                                                   rdb.Signal.seen_at >= lo)).first()
            if c is not None:
                return f"conflicting {c.klass} signal #{c.id} {c.seen_at:%m-%d %H:%M}"
        if cfg.earnings_needs_surprise and r.klass in ("earnings_beat", "earnings_miss") and not r.source.startswith("earnings_sue"):
            want = "earnings_sue_pos" if r.klass == "earnings_beat" else "earnings_sue_neg"
            lo = now - timedelta(hours=72)
            c = s.scalars(select(rdb.Signal).where(rdb.Signal.symbol == r.symbol, rdb.Signal.klass == want, rdb.Signal.seen_at >= lo)).first()
            if c is None:
                return "headline earnings result without a surprise record"
        return ""

    def _stop_confirmed(self, b: rdb.Bet, px: float, what: str) -> bool:
        """A stop/disaster level touched on one pass is not an exit: it must hold for stop_confirm_passes consecutive passes spanning
        stop_confirm_secs (a single stale quote printed three exits outside the day's range on 12-10/12-14)."""
        n, t0 = self._stop_hits.get(b.id, (0, time.monotonic()))
        n += 1
        self._stop_hits[b.id] = (n, t0)
        if n >= max(1, self.cfg.stop_confirm_passes) and time.monotonic() - t0 >= self.cfg.stop_confirm_secs:
            return True
        if n == 1:
            b.note = (b.note + f" | {what} level touched at {px:.2f}, awaiting confirmation")[:1000]
        return False

    # ── 3. session clock ─────────────────────────────────────────────
    def in_entry_window(self, t: Optional[datetime] = None) -> bool:
        t = t or now_et()
        if t.weekday() >= 5:
            return False
        return _hhmm(self.cfg.entry_start_et) <= t.time() < _hhmm(self.cfg.entry_end_et)

    def past_flat_time(self, t: Optional[datetime] = None) -> bool:
        t = t or now_et()
        return t.weekday() < 5 and t.time() >= _hhmm(self.cfg.flat_by_et)

    def market_session(self, t: Optional[datetime] = None) -> str:
        t = t or now_et()
        if t.weekday() >= 5:
            return "closed"
        tt = t.time()
        if dtime(4, 0) <= tt < dtime(9, 30):
            return "pre"
        if dtime(9, 30) <= tt < dtime(16, 0):
            return "rth"
        if dtime(16, 0) <= tt < dtime(20, 0):
            return "after"
        return "closed"

    # ── 4. day bookkeeping ───────────────────────────────────────────
    def _day_state(self, s) -> dict:
        today = now_et().strftime("%Y-%m-%d")
        if rdb.get_state(s, "day") != today:
            nlv = self.nlv(s)
            rdb.set_state(s, "day", today)
            rdb.set_state(s, "day_start_nlv", nlv)
            rdb.set_state(s, "bets_today", 0)
            rdb.journal(s, "start", f"new day {today}, start NLV {nlv:.2f}")
        return {"day": today, "day_start_nlv": float(rdb.get_state(s, "day_start_nlv", "0") or 0), "bets_today": int(rdb.get_state(s, "bets_today", "0") or 0)}

    def cash(self, s) -> float:
        if self.is_live():
            n = self.broker.account_numbers()
            if n is not None and n.nlv > 0:
                return float(n.cash)
        v = rdb.get_state(s, "cash", "")
        if v == "":
            rdb.set_state(s, "cash", self.cfg.paper_capital)
            return self.cfg.paper_capital
        return float(v)

    def recent_symbols(self, hours: int = 48, limit: int = 40) -> list[tuple[str, str]]:
        """Distinct in-universe names with a live signal in the last `hours` (newest first) with the company name — the watch set for
        the options-implied and attention footprints (a chain read per name is too slow for the whole universe)."""
        lo = datetime.utcnow() - timedelta(hours=hours)
        with rdb.rum_session() as s:
            rows = s.scalars(select(rdb.Signal).where(rdb.Signal.seen_at >= lo, rdb.Signal.in_universe == True, rdb.Signal.is_new == True)  # noqa: E712
                             .order_by(rdb.Signal.seen_at.desc())).all()
        seen: dict[str, str] = {}
        for r in rows:
            if r.symbol and r.symbol not in seen and r.klass not in ("other", "stacked") and r.source not in ("iv", "wiki", "appstore"):
                seen[r.symbol] = ""
            if len(seen) >= limit:
                break
        for sym in seen:
            try:
                seen[sym] = str((quote_facts(sym) or {}).get("name") or "")
            except Exception:
                pass
        return list(seen.items())

    def open_bets(self, s) -> list[rdb.Bet]:
        return list(s.scalars(select(rdb.Bet).where(rdb.Bet.status == "open")).all())

    def open_positions(self, s) -> list[rdb.Bet]:
        """Open bets that occupy a slot (hedge legs ride on their parent)."""
        return [b for b in self.open_bets(s) if b.strategy != "hedge"]

    def drawdown(self, s, nlv: float) -> float:
        """Drawdown from the NLV peak (state 'peak_nlv', ratcheted here)."""
        peak = float(rdb.get_state(s, "peak_nlv", "0") or 0)
        if nlv > peak:
            rdb.set_state(s, "peak_nlv", nlv)
            peak = nlv
        return max(0.0, 1.0 - nlv / peak) if peak > 0 else 0.0

    def bet_notional(self, s, sig: rdb.Signal, st: Strategy, nlv: float, slots: int) -> tuple[float, str, float]:
        """→ (notional, why, effective stop pct). The effective stop (max of the strategy stop and vol_stop_mult·σ·√hold, capped at
        rails.max_stop_pct) is the one EXECUTED on a multi-day bet, so the risk budget and the stop are the same number."""
        r = self.cfg.rails
        cash = max(0.0, self.cash(s))
        if r.sizing_mode != "vol":
            return equal_slot(cash, slots), f"equal slot: cash ${cash:,.0f} / {slots}", st.stop_pct
        risk = vol_beta(sig.symbol, r.hedge_symbol)
        edge = st.edge_bp if st.edge_bp > 0 else max(0.0, expected_edge_bp(sig.klass, 1.0, self.stats(s), 0.0))
        stop = st.stop_pct if st.hold_days > 0 else r.disaster_stop_pct
        risk_pct, er = r.risk_per_bet_pct, None
        if self.cfg.earned_rails:                                              # stage 3: the risk budget is earned block by block
            er = earned_risk(s.scalars(select(rdb.Review)).all(), r.risk_per_bet_pct)
            risk_pct = er["risk_pct"]
        res = size_notional(nlv=nlv, cash=cash, sigma=float(risk.get("sigma", 0.025)), hold_days=st.hold_days, stop_pct=stop, edge_bp=edge, confidence=sig.confidence,
                            risk_per_bet_pct=risk_pct, max_notional_pct=r.max_notional_pct, vol_stop_mult=r.vol_stop_mult, edge_ref_bp=r.edge_ref_bp,
                            dd_pct=self.drawdown(s, nlv), dd_soft=r.dd_throttle_pct, dd_hard=r.dd_throttle_hard_pct, stop_cap=r.max_stop_pct)
        notional, why = res.notional, res.why
        if er is not None and abs(er["mult"] - 1.0) > 1e-9:
            why += f" [earned risk ×{er['mult']:.2f}: {er['steps']:+d} step(s)]"
        if self.cfg.credibility_sizing:                                        # 2026-12-20: the class earns its budget from its closed-bet record
            cf = class_factor(s.scalars(select(rdb.Review).where(rdb.Review.klass == sig.klass)).all())
            notional = round(notional * cf["factor"], 2)
            why += f" × credibility {cf['factor']:.2f} ({cf['why']}) → ${notional:,.0f}"
        return notional, why, res.eff_stop

    def nlv(self, s, marks: Optional[dict[str, float]] = None) -> float:
        if self.is_live():
            n = self.broker.account_numbers()
            if n is not None and n.nlv > 0:
                return float(n.nlv)
        total = self.cash(s)
        for b in self.open_bets(s):
            px = (marks or {}).get(b.symbol) or b.last_mark or b.high_water or b.entry_price
            # a short's sale proceeds were credited to cash at entry, so the open leg is a liability: subtract what it costs to cover
            total += b.quantity * px if b.side == "LONG" else -b.quantity * px
        return total

    # ── 5. execute (paper) ──────────────────────────────────────────────
    def _enter(self, s, sig: rdb.Signal, q: Q, slot_cash: float, st: Optional[Strategy] = None, size_why: str = "", stop_pct: float = 0.0) -> Optional[rdb.Bet]:
        st = st or Strategy(sig.klass, "with", "now", 0, self.cfg.rails.disaster_stop_pct)
        side = st.side_for(sig.direction)
        px = (q.ask if side == "LONG" else q.bid) or q.mid
        if not px:
            return None
        fill = px * (1 + self.cfg.limit_slip_bp / 1e4) if side == "LONG" else px * (1 - self.cfg.limit_slip_bp / 1e4)
        qty = int(slot_cash // fill)
        if qty < 1:
            return None
        done = self._execute(s, sig.symbol, "BUY" if side == "LONG" else "SELL", qty, fill, f"entry {sig.klass}")
        if done is None:
            sig.note = (sig.note + "; entry not filled").strip()[:400]
            return None
        qty, fill, fee_in, oids = done
        fee_out_est = self.fees(qty, fill, sell=(side == "LONG"))
        # target: +0.5% NET of all fees → price distance = target + (fees in+out)/notional
        tgt_dist = self.cfg.target_net_pct + (fee_in + fee_out_est) / (qty * fill)
        target = fill * (1 + tgt_dist) if side == "LONG" else fill * (1 - tgt_dist)
        multi = st.hold_days > 0
        until = hold_until(trade_day(sig.seen_at) if st.entry == "open" else now_et().date(), st.hold_days).isoformat() if multi else None
        sp = max(stop_pct or 0.0, st.stop_pct)                                  # the sized stop, never tighter than the strategy's own
        stop = (fill * (1 - sp) if side == "LONG" else fill * (1 + sp)) if (multi and sp > 0) else 0.0
        b = rdb.Bet(signal_id=sig.id, symbol=sig.symbol, side=side, klass=sig.klass, quantity=qty, entry_time=datetime.utcnow(),
                    entry_price=round(fill, 4), target_price=round(target, 4), high_water=round(fill, 4), fees=fee_in, status="open",
                    strategy=(st.mode if multi else "intraday"), hold_until=until, stop_price=round(stop, 4), last_mark=round(fill, 4),
                    dry=(self.exec_mode() != "live"), ibkr_order_ids=rdb.dumps(oids), note=f"{sig.source}: {sig.title[:140]}",
                    expected_bp=float(st.edge_bp if st.edge_bp > 0 else max(0.0, sig.score or 0.0)), confidence=float(sig.confidence or 0.0),
                    noise_bp=self._noise_bp(sig.symbol, st.hold_days))
        if size_why:
            b.note = (b.note + f" | size: {size_why}")[:1000]
        s.add(b)
        rdb.set_state(s, "cash", self.cash(s) - (qty * fill if side == "LONG" else -qty * fill) - fee_in)
        sig.traded = True
        s.flush()
        plan = f"hold to {until} close{', stop ' + format(stop, '.2f') if stop else ''} [{st.mode} {sig.klass}]" if multi else f"target {target:.2f} [{sig.klass}]"
        tag = "" if self.is_live() else "PAPER "
        rdb.journal(s, "bet", f"{tag}{side} {qty} {sig.symbol} @ {fill:.2f} {plan} (conf {sig.confidence:.2f}); {size_why or 'equal slot'}", b.id)
        self.alert(f"{tag.lower()}{side} {qty} {sig.symbol} @ {fill:.2f} → {plan}")
        if multi and self.cfg.rails.hedge_multiday:
            self._open_hedge(s, b, until)
        return b

    def _beta_of(self, symbol: str) -> float:
        try:
            return float(vol_beta(symbol, self.cfg.rails.hedge_symbol).get("beta", 1.0) or 1.0)
        except Exception:
            return 1.0

    def _noise_bp(self, symbol: str, hold_days: int) -> float:
        try:
            return noise_bp(float(vol_beta(symbol, self.cfg.rails.hedge_symbol).get("sigma", 0.025) or 0.025), hold_days)
        except Exception:
            return 0.0

    def review_bet(self, s, b: rdb.Bet) -> Optional[rdb.Review]:
        """2026-12-20 feedback loop: score a closed bet against the edge and confidence it was entered on (idempotent)."""
        try:
            if s.scalar(select(rdb.Review.id).where(rdb.Review.bet_id == b.id)) is not None:
                return None
            st = self.strategies(s).get(b.klass)
            stop = (st.stop_pct if st and st.hold_days > 0 else self.cfg.rails.disaster_stop_pct) if st else self.cfg.rails.disaster_stop_pct
            row = score_bet(b, stop)
            if row is None:
                return None
            r = rdb.Review(**row)
            s.add(r)
            rdb.journal(s, "review", f"bet {b.id} {b.klass} {b.side} {b.symbol}: grade {row['grade']}, {row['realised_bp']:+.0f} bp vs {row['expected_bp']:+.0f} expected, "
                                     f"confidence {row['confidence']:.2f}, {row['exit_reason']}", b.id)
            return r
        except Exception as e:
            log.warning("rumor_review_failed", bet=b.id, error=str(e)[:160])
            return None

    def backfill_reviews(self, s) -> int:
        """Score every closed bet that has no review yet (process start; old bets carry expected_bp 0 → B/C by direction)."""
        n = 0
        for b in s.scalars(select(rdb.Bet).where(rdb.Bet.status == "closed").order_by(rdb.Bet.id.asc())).all():
            if self.review_bet(s, b) is not None:
                n += 1
        return n

    def _open_hedge(self, s, b: rdb.Bet, until: Optional[str]) -> Optional[rdb.Bet]:
        """Beta-matched opposite leg in the hedge ETF so the multi-day bet carries the event, not the market (the 5-day edge
        was measured as excess over SPY). Paper leg in dry run; live = a short/long in the ETF on the same account."""
        r = self.cfg.rails
        hs = r.hedge_symbol
        if b.symbol == hs:
            return None
        beta = float((vol_beta(b.symbol, hs) or {}).get("beta", 1.0) or 1.0)
        notional = beta * b.quantity * b.entry_price
        if notional < r.hedge_min_notional:
            return None
        side = "SHORT" if b.side == "LONG" else "LONG"
        if self.is_live():
            why = self.broker.block_reason(hs) or ("" if (side == "LONG" or r.allow_short) else "a short hedge leg needs rails.allow_short (borrow)")
            if why:
                rdb.journal(s, "hedge", f"hedge of bet {b.id} ({b.symbol}) NOT placed live: {why}; the bet carries market beta {beta:.2f}", b.id)
                return None
        q = self.quotes.quote(hs)
        if not q.ok:
            return None
        px = (q.bid if side == "SHORT" else q.ask) or q.mid
        fill = px * (1 - self.cfg.limit_slip_bp / 1e4) if side == "SHORT" else px * (1 + self.cfg.limit_slip_bp / 1e4)
        qty = int(notional // fill)
        if qty < 1:
            return None
        done = self._execute(s, hs, "BUY" if side == "LONG" else "SELL", qty, fill, f"hedge of {b.symbol}")
        if done is None:
            rdb.journal(s, "hedge", f"hedge of bet {b.id} ({b.symbol}) not filled; the bet carries market beta {beta:.2f}", b.id)
            return None
        qty, fill, fee, oids = done
        h = rdb.Bet(signal_id=b.signal_id, symbol=hs, side=side, klass=b.klass, quantity=qty, entry_time=datetime.utcnow(), entry_price=round(fill, 4),
                    target_price=0.0, high_water=round(fill, 4), fees=fee, status="open", strategy="hedge", hold_until=until, stop_price=0.0,
                    last_mark=round(fill, 4), dry=(self.exec_mode() != "live"), ibkr_order_ids=rdb.dumps(oids), hedge_of=b.id,
                    note=f"β {beta:.2f} hedge of bet {b.id} ({b.symbol})")
        s.add(h)
        rdb.set_state(s, "cash", self.cash(s) - (qty * fill if side == "LONG" else -qty * fill) - fee)
        s.flush()
        rdb.journal(s, "bet", f"{'' if self.is_live() else 'PAPER '}hedge {side} {qty} {hs} @ {fill:.2f} (β {beta:.2f} of {b.symbol} ${b.quantity * b.entry_price:,.0f})", h.id)
        return h

    def _exit(self, s, b: rdb.Bet, q: Q, reason: str) -> None:
        px = (q.bid if b.side == "LONG" else q.ask) or q.mid or b.entry_price
        fill = px * (1 - self.cfg.limit_slip_bp / 1e4) if b.side == "LONG" else px * (1 + self.cfg.limit_slip_bp / 1e4)
        tries = self._exit_tries.get(b.id, 0)
        if tries:                                                                  # an unfilled live exit widens the limit each pass (≤ 3 extra slips)
            widen = self.cfg.limit_slip_bp * min(tries, 3) / 1e4
            fill = fill * (1 - widen) if b.side == "LONG" else fill * (1 + widen)
        done = self._execute(s, b.symbol, "SELL" if b.side == "LONG" else "BUY", b.quantity, fill, f"exit {reason}")
        if done is None:
            self._exit_tries[b.id] = tries + 1
            b.note = (b.note + f" | exit {reason} unfilled x{tries + 1}")[:1000]
            return
        self._exit_tries.pop(b.id, None)
        qty_done, fill, fee, oids = done
        if qty_done < b.quantity:                                                  # live partial exit: book the filled part, the rest stays an open row
            rest = rdb.Bet(signal_id=b.signal_id, symbol=b.symbol, side=b.side, klass=b.klass, quantity=b.quantity - qty_done, entry_time=b.entry_time,
                           entry_price=b.entry_price, target_price=b.target_price, trail_armed=b.trail_armed, trail_stop=b.trail_stop, high_water=b.high_water,
                           fees=0.0, status="open", strategy=b.strategy, hold_until=b.hold_until, stop_price=b.stop_price, last_mark=b.last_mark, dry=b.dry,
                           hedge_of=b.hedge_of, note=(b.note + f" | remainder of bet {b.id} after a partial exit")[:1000])
            s.add(rest)
            rdb.journal(s, "exec", f"partial exit {qty_done} of {b.quantity} {b.symbol}; {rest.quantity} stay open as a new row", b.id)
            b.quantity = qty_done
        if oids:
            try:
                b.ibkr_order_ids = rdb.dumps(json.loads(b.ibkr_order_ids or "[]") + oids)
            except Exception:
                b.ibkr_order_ids = rdb.dumps(oids)
        gross = (fill - b.entry_price) * b.quantity if b.side == "LONG" else (b.entry_price - fill) * b.quantity
        b.exit_time, b.exit_price, b.exit_reason = datetime.utcnow(), round(fill, 4), reason
        b.fees = round(b.fees + fee, 4)
        b.pnl = round(gross - b.fees, 2)
        b.status = "closed"
        rdb.set_state(s, "cash", self.cash(s) + (b.quantity * fill if b.side == "LONG" else -b.quantity * fill) - fee)
        rdb.journal(s, "exit", f"{reason}: {b.side} {b.quantity} {b.symbol} {b.entry_price:.2f} → {fill:.2f} net {b.pnl:+.2f}", b.id)
        self.review_bet(s, b)
        self.quotes.release(b.symbol)
        self.alert(f"exit {reason} {b.symbol} {b.pnl:+.2f}", priority="default" if b.pnl >= 0 else "high")
        if b.strategy != "hedge":
            for h in s.scalars(select(rdb.Bet).where(rdb.Bet.hedge_of == b.id, rdb.Bet.status == "open")).all():
                hq = self.quotes.quote(h.symbol)
                self._exit(s, h, hq if hq.ok else Q(last=h.last_mark or h.entry_price), f"hedge_{reason}")

    def manage(self) -> dict:
        """Every few seconds inside the session: exits first, then new entries. Idempotent."""
        out = {"exits": 0, "entries": 0, "open": 0, "halt": ""}
        t = now_et()
        with rdb.rum_session() as s:
            day = self._day_state(s)
            mode = self.exec_mode()
            if rdb.get_state(s, "exec_mode", "") != mode:
                rdb.set_state(s, "exec_mode", mode)
                rdb.journal(s, "exec", f"execution mode: {mode}" + (f" on {self.cfg.account}" if mode != "paper" else ""))
            bets = self.open_bets(s)
            marks: dict[str, float] = {}
            for b in bets:
                q = self.quotes.quote(b.symbol)
                if not q.ok:
                    continue
                last = q.last or q.mid
                marks[b.symbol] = last
                b.last_mark = last
                favourable = (q.bid if b.side == "LONG" else q.ask) or last
                if b.strategy == "hedge":
                    continue                                                       # closed by its parent
                if b.strategy != "intraday":
                    reason = ""
                    if b.hold_until and exit_due(t, datetime.strptime(b.hold_until, "%Y-%m-%d").date()):
                        reason = "hold_end"
                    elif b.stop_price and ((b.side == "LONG" and favourable <= b.stop_price) or (b.side == "SHORT" and favourable >= b.stop_price)):
                        reason = "stop" if self._stop_confirmed(b, favourable, "stop") else ""
                    else:
                        self._stop_hits.pop(b.id, None)
                    if reason:
                        self._exit(s, b, q, reason)
                        out["exits"] += 1
                    continue
                if b.side == "LONG":
                    b.high_water = max(b.high_water, favourable)
                else:
                    b.high_water = min(b.high_water or favourable, favourable)
                reason = ""
                if self.past_flat_time(t) or self.market_session(t) in ("after", "closed"):
                    reason = "eod"
                elif not b.trail_armed and ((b.side == "LONG" and favourable >= b.target_price) or (b.side == "SHORT" and favourable <= b.target_price)):
                    b.trail_armed = True
                    b.trail_stop = favourable * (1 - self.cfg.trail_pct) if b.side == "LONG" else favourable * (1 + self.cfg.trail_pct)
                    rdb.journal(s, "bet", f"target touched on {b.symbol} at {favourable:.2f} → trailing {self.cfg.trail_pct:.2%} from {b.trail_stop:.2f}", b.id)
                elif b.trail_armed:
                    if b.side == "LONG":
                        b.trail_stop = max(b.trail_stop, b.high_water * (1 - self.cfg.trail_pct))
                        if favourable <= b.trail_stop:
                            reason = "target_trail"
                    else:
                        b.trail_stop = min(b.trail_stop, b.high_water * (1 + self.cfg.trail_pct))
                        if favourable >= b.trail_stop:
                            reason = "target_trail"
                ds = self.cfg.rails.disaster_stop_pct
                if not reason and ds > 0:
                    adverse = _bp(favourable, b.entry_price) * (1 if b.side == "LONG" else -1)
                    if adverse <= -ds * 1e4:
                        reason = "disaster" if self._stop_confirmed(b, favourable, "disaster") else ""
                    else:
                        self._stop_hits.pop(b.id, None)
                if reason:
                    self._exit(s, b, q, reason)
                    out["exits"] += 1
            nlv = self.nlv(s, marks)
            halted = False
            dl = self.cfg.rails.daily_loss_halt_pct
            if dl > 0 and day["day_start_nlv"] > 0 and nlv <= day["day_start_nlv"] * (1 - dl):
                halted = True
                out["halt"] = f"daily loss halt: NLV {nlv:.0f} ≤ {day['day_start_nlv'] * (1 - dl):.0f}"
                if rdb.get_state(s, "halt_day") != day["day"]:
                    rdb.set_state(s, "halt_day", day["day"])
                    rdb.journal(s, "halt", out["halt"])
                    self.alert(out["halt"], priority="high")
            open_now = self.open_positions(s)
            out["open"] = len(open_now)
            dd = self.drawdown(s, nlv)
            r = self.cfg.rails
            if self.in_entry_window(t) and not halted and rdb.get_state(s, "paused") != "1" and len(open_now) < r.max_concurrent and day["bets_today"] < r.max_bets_per_day:
                held = {b.symbol for b in open_now}
                book = exposure(bets, nlv, self._beta_of)                      # stage 2: the whole open book incl. hedge legs
                today_syms = [b.symbol for b in s.scalars(select(rdb.Bet).where(rdb.Bet.entry_time >= datetime.utcnow() - timedelta(hours=20))).all()]
                slots = r.max_concurrent - len(open_now)
                slot_cash = max(0.0, self.cash(s)) / slots if slots else 0.0
                size_why = ""
                open_by_class: dict[str, int] = {}
                for b in open_now:
                    open_by_class[b.klass] = open_by_class.get(b.klass, 0) + 1
                for sig, st in self.candidates(s, t):
                    if slots <= 0 or max(0.0, self.cash(s)) < 200:
                        break
                    if sig.symbol in held or today_syms.count(sig.symbol) >= r.max_bets_per_symbol_per_day:
                        continue
                    if st.max_open and open_by_class.get(sig.klass, 0) >= st.max_open:
                        continue                                                   # a filler class never takes the whole book
                    q = self.quotes.quote(sig.symbol)
                    if not q.ok:
                        continue
                    spread_bp = _bp(q.ask, q.bid) if (q.bid and q.ask) else 999.0
                    if spread_bp > 40:
                        continue
                    if st.entry == "open":
                        if self.market_session(t) != "rth":
                            continue
                        if not sig.price_at_seen:
                            sig.price_at_seen = q.mid
                    else:
                        ref = sig.price_at_seen or q.mid
                        if not sig.price_at_seen:
                            sig.price_at_seen = q.mid
                            continue                                           # first sight: record the reference, trigger on the next pass
                        moved = _bp(q.last or q.mid, ref) * (1 if sig.direction > 0 else -1)
                        if moved < self.cfg.trigger_bp:
                            continue
                        edge = expected_edge_bp(sig.klass, sig.confidence, self.stats(s), self.round_trip_cost_bp(q.mid, int(slot_cash // q.mid)))
                        if edge <= 0:
                            sig.note = (sig.note + f"; skipped: edge {edge:.0f} bp ≤ 0").strip()[:400]
                            continue
                    slot_cash, size_why, eff_stop = self.bet_notional(s, sig, st, nlv, slots)
                    if slot_cash < 200:
                        sig.note = (sig.note + f"; skipped: size ${slot_cash:,.0f} too small").strip()[:400]
                        continue
                    side = st.side_for(sig.direction)
                    breach, after_pct = would_breach(book["net_beta"], nlv, slot_cash, self._beta_of(sig.symbol), side, r.max_net_beta_exposure_pct)
                    if breach:
                        sig.note = (sig.note + f"; skipped: book net β exposure would be {after_pct:+.0f}% of NLV (rail {r.max_net_beta_exposure_pct:.0%}, now {book['net_beta_pct']:+.0f}%)").strip()[:400]
                        rdb.journal(s, "gate", f"{sig.symbol} {sig.klass}: book net β exposure {book['net_beta_pct']:+.0f}% → {after_pct:+.0f}% of NLV would break the {r.max_net_beta_exposure_pct:.0%} rail", sig.id)
                        continue
                    b = self._enter(s, sig, q, slot_cash, st, size_why, stop_pct=eff_stop if st.hold_days > 0 else 0.0)
                    if b is not None:
                        out["entries"] += 1
                        slots -= 1
                        held.add(sig.symbol)
                        open_by_class[sig.klass] = open_by_class.get(sig.klass, 0) + 1
                        book = exposure(self.open_bets(s), nlv, self._beta_of)
                        rdb.set_state(s, "bets_today", day["bets_today"] + out["entries"])
            out["open"] = len(self.open_positions(s))
            try:                                                               # stage 2: the book as it stands after this pass, for the page
                rdb.set_state(s, "book_exposure", rdb.dumps(exposure(self.open_bets(s), nlv, self._beta_of)))
            except Exception as e:
                log.warning("rumor_book_exposure_failed", error=str(e)[:120])
            s.add(rdb.Snapshot(nlv=nlv, cash=self.cash(s), open_bets=out["open"], state="halt" if halted else ("paused" if rdb.get_state(s, "paused") == "1" else "ok")))
        return out

    def flatten_all(self, reason: str = "eod") -> int:
        """eod: only intraday bets (multi-day strategies hold overnight by design); manual/halt: everything."""
        n = 0
        with rdb.rum_session() as s:
            for b in sorted(self.open_bets(s), key=lambda x: x.strategy == "hedge"):
                if b.status != "open":
                    continue                                                   # a hedge leg already closed with its parent
                if reason == "eod" and b.strategy != "intraday":
                    continue
                q = self.quotes.quote(b.symbol)
                self._exit(s, b, q if q.ok else Q(last=b.high_water or b.entry_price), reason)
                n += 1
        return n
