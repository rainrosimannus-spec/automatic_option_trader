"""
Fetch deposit/withdrawal history from IBKR via Flex Web Service.

One-time setup in IBKR Account Management:
  1. Reports → Flex Queries → Create → Activity Statement
  2. Tick "Deposits & Withdrawals" section, date range = "Since inception"
  3. Note the Query ID shown after saving
  4. Reports → Flex Web Service → Activate → note your token
  5. Add to config/settings.yaml under the portfolio: section:
       flex_token: "YOUR_TOKEN_HERE"
       flex_query_id: "YOUR_QUERY_ID_HERE"
  6. Then click Sync Deposits on the portfolio page

Until the Flex creds are set and synced, Total Invested falls back to the live
IBKR account-summary cash (so a fresh account reflects its actual deposited cash,
not a stale constant). Withdrawals are tracked too: the portfolio sync keeps the
sign of each cash flow, so Total Invested = net deposits − withdrawals.
"""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from typing import List, Dict

import requests

from src.core.database import get_db
from src.core.logger import get_logger
from src.portfolio.models import PortfolioCapitalInjection

log = get_logger(__name__)

FLEX_REQUEST_URL = (
    "https://gdcdyn.interactivebrokers.com"
    "/Universal/servlet/FlexStatementService.SendRequest"
)
FLEX_GET_URL = (
    "https://gdcdyn.interactivebrokers.com"
    "/Universal/servlet/FlexStatementService.GetStatement"
)

# IBKR Flex error handling (rewritten 2026-12-21 after the second self-inflicted lockout).
#
# Two different IBKR answers, two different meanings:
#   * SendRequest "Statement could not be generated at this time. Please try again shortly."
#     (code 1001) — in practice IBKR grants ONE generation per query per day; a second request the
#     same day gets this. It is NOT a seconds-scale throttle: retrying within a minute never helps
#     and every retry counts as a failed attempt.
#   * "Too many failed attempts. Please review your configuration." (code 1025) — the IP/login-scoped
#     LOCKOUT. Its timer RESETS on every new attempt (2026-11-10, 2026-12-21), so the only cure is
#     silence.
# Hence: exactly ONE SendRequest per call, never a rapid retry, and after any refusal a process-wide
# cool-down so the next Flex caller in the same minute (deposits sync, then the accrued-interest
# refresh) does not re-arm the lockout. The scheduled job simply tries again on its next run.
# GetStatement polling still treats 1019 "generation in progress" as transient (see _flex_is_transient).
_FLEX_TRANSIENT_CODES = {"1019"}
_FLEX_TRANSIENT_MARKERS = ("try again shortly", "could not be generated", "generation in progress")
_FLEX_LOCKOUT_MARKERS = ("too many failed attempts",)
_FLEX_COOLDOWN_SECONDS = 45 * 60
_FLEX_POLL_ATTEMPTS = 40          # × 6 s ≈ 4 min; the options query needed > 2 min on 2026-12-21
_flex_cooldown_until = 0.0        # epoch seconds; 0 = no cool-down


def _flex_is_transient(error_code, error_msg) -> bool:
    """True if a Flex error is a transient throttle / 'still generating' (so we should retry)."""
    if error_code and str(error_code) in _FLEX_TRANSIENT_CODES:
        return True
    low = (error_msg or "").lower()
    return any(m in low for m in _FLEX_TRANSIENT_MARKERS)


def _flex_is_lockout(error_msg) -> bool:
    low = (error_msg or "").lower()
    return any(m in low for m in _FLEX_LOCKOUT_MARKERS)


def flex_cooldown_remaining() -> float:
    """Seconds until Flex SendRequest is allowed again in this process (0 when allowed)."""
    return max(0.0, _flex_cooldown_until - time.time())


def _flex_send_request(flex_token: str, query_id: str) -> str:
    """ONE SendRequest → reference code. Raises on any refusal and arms the process-wide cool-down,
    because a retry never helps and each attempt feeds IBKR's lockout counter."""
    global _flex_cooldown_until
    left = flex_cooldown_remaining()
    if left > 0:
        raise RuntimeError(
            f"Flex cooling down for another {int(left // 60) + 1} min after an IBKR refusal — nothing "
            f"sent (the lockout timer resets on every attempt; the next scheduled run will try again)")
    resp = requests.get(
        FLEX_REQUEST_URL, params={"t": flex_token, "q": query_id, "v": 3}, timeout=30,
    )
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    if root.findtext("Status") == "Success":
        ref = root.findtext("ReferenceCode")
        log.info("flex_statement_requested", reference_code=ref)
        return ref
    code = root.findtext("ErrorCode")
    msg = root.findtext("ErrorMessage") or resp.text
    _flex_cooldown_until = time.time() + _FLEX_COOLDOWN_SECONDS
    if _flex_is_lockout(msg):
        log.error("flex_locked_out", code=code, msg=msg[:120], cooldown_min=_FLEX_COOLDOWN_SECONDS // 60)
        raise RuntimeError(f"Flex locked out by IBKR ({msg.strip()}) — all Flex calls paused "
                           f"{_FLEX_COOLDOWN_SECONDS // 60} min; no retry")
    if _flex_is_transient(code, msg):
        log.warning("flex_declined_no_retry", code=code, msg=msg[:120],
                    cooldown_min=_FLEX_COOLDOWN_SECONDS // 60)
        raise RuntimeError(f"IBKR declined to generate the statement ({msg.strip()}) — usually one "
                           f"generation per query per day; paused {_FLEX_COOLDOWN_SECONDS // 60} min, "
                           f"the next scheduled run tries again")
    raise RuntimeError(f"Flex request failed: {msg}")


def fetch_flex_statement(flex_token: str, query_id: str) -> str:
    """Request an IBKR Flex statement and return the XML string.

    Resilient to IBKR's transient responses — the SendRequest throttle ("Statement could not be
    generated at this time. Please try again shortly.") and the GetStatement "generation in
    progress" (ErrorCode 1019) are RETRIED, not treated as fatal. This is what lets the daily
    deposit sync actually land deposits instead of dying before it can parse them."""
    reference_code = _flex_send_request(flex_token, query_id)

    for attempt in range(_FLEX_POLL_ATTEMPTS):
        time.sleep(6)
        resp2 = requests.get(
            FLEX_GET_URL, params={"t": flex_token, "q": reference_code, "v": 3}, timeout=30,
        )
        resp2.raise_for_status()

        # The finished statement comes back as <FlexQueryResponse>. A <FlexStatementResponse> wrapper
        # is NOT the data — it's a status/error envelope (e.g. ErrorCode 1019 "generation in progress",
        # which IBKR returns while a slower query is still building). Returning that envelope as if it
        # were the statement silently parsed to 0 deposits (the options query did this — it generates a
        # beat slower than the portfolio's, so its first poll was the in-progress wrapper). Only treat
        # FlexQueryResponse as ready; an envelope is retried (transient) or raised (hard error).
        if "<FlexQueryResponse" in resp2.text:
            log.info("flex_statement_ready", attempts=attempt + 1)
            return resp2.text

        # Not ready yet — distinguish "still generating" (keep polling) from a hard error.
        code = msg = None
        try:
            r = ET.fromstring(resp2.text)
            code, msg = r.findtext("ErrorCode"), r.findtext("ErrorMessage")
        except Exception:
            pass
        if code and not _flex_is_transient(code, msg):
            raise RuntimeError(f"Flex GetStatement error {code}: {msg or resp2.text[:200]}")
        log.debug("flex_statement_pending", code=code, attempt=attempt)

    raise TimeoutError(f"Flex statement still generating after polling window (~{_FLEX_POLL_ATTEMPTS * 6}s)")


def _norm_flex_date(date_str: str) -> str:
    """Normalise an IBKR Flex date (YYYYMMDD or 'YYYYMMDD;HHMMSS') to YYYY-MM-DD."""
    if not date_str:
        return ""
    date_str = date_str.split(";")[0].split(" ")[0].strip()  # drop any time component
    if len(date_str) == 8 and "-" not in date_str:
        return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
    return date_str[:10]


def parse_deposits_from_flex(xml_content: str, include_withdrawals: bool = False, account_id: str | None = None) -> List[Dict]:
    """Parse cash-flow rows from Flex XML.

    account_id (2026-12-14, Rain): a login's Flex statement carries EVERY account under it — the
    options login's statement showed the 10,000 EUR wired straight into the Scottish Looser
    partition (U30639906, 2026-12-09) and the sync tagged it as an options deposit (Total Invested
    220k → 230k, return ~4.5 pp too low). When account_id is given, a row whose own accountId
    (or its parent FlexStatement's) names a different account is dropped. Rows with no account
    attribute anywhere are kept (older query layouts).

    Deposits/withdrawals appear in Flex statements EITHER as dedicated
    <DepositWithdrawal> elements OR — depending on how the Flex query is built — as
    <CashTransaction type="Deposits/Withdrawals"> rows. The portfolio account's query
    (U26413485) returns the CashTransaction form and no DepositWithdrawal elements, so a
    parser that only looked at DepositWithdrawal silently found 0 deposits and the return
    chart never diluted fresh cash. We now read BOTH and dedupe by (date, amount, currency)
    so a statement carrying both forms can't double-count.

    Default: deposits only (positive amounts) — the legacy behaviour the options performance
    chart relies on. With include_withdrawals=True, withdrawals (negative amounts) are returned
    too with their sign PRESERVED, so the caller can sum them into a NET invested-capital figure
    (deposits add, withdrawals deduct). `amount` from IBKR is already signed.
    """
    root = ET.fromstring(xml_content)
    rows = []
    seen = set()  # dedupe key — transactionID when present, else (date, amount, currency)

    def _add(amount: float, currency: str, date_str: str, notes: str, txid: str = "", row_account: str = ""):
        if amount == 0:
            return
        if account_id and row_account and row_account != account_id:
            return                                   # another account under the same login
        if amount < 0 and not include_withdrawals:
            return
        date_str = _norm_flex_date(date_str)
        # Prefer IBKR's unique transactionID as the dedupe key: several DISTINCT same-day,
        # same-amount deposits (e.g. multiple €100k wires funding the account on one day) are
        # SEPARATE cash flows and must not collapse into one — the (date, amount, currency) key
        # silently merged them, under-counting invested capital by millions. Fall back to the
        # composite key only for rows with no transactionID (the DepositWithdrawal form), which
        # still dedupes the same flow appearing in both element forms.
        key = ("tx", txid) if txid else (date_str, round(amount, 2), currency)
        if key in seen:
            return
        seen.add(key)
        rows.append({
            "date": date_str,
            "amount_original": amount,
            "currency": currency,
            "notes": notes[:200],
            "transaction_id": txid or "",
        })

    # Each FlexStatement is one account; rows usually repeat accountId themselves, the statement
    # attribute is the fallback. A statement without the wrapper (synthetic/legacy) scans the root.
    statements = list(root.iter("FlexStatement")) or [root]

    for st in statements:
        st_account = st.get("accountId") or ""

        # Form 1: dedicated DepositWithdrawal elements.
        for dw in st.iter("DepositWithdrawal"):
            amount = float(dw.get("amount", 0) or 0)
            currency = dw.get("currency", "USD")
            date_str = dw.get("reportDate") or dw.get("settleDate") or dw.get("date") or ""
            default_note = "deposit" if amount > 0 else "withdrawal"
            notes = dw.get("description") or dw.get("type") or default_note
            _add(amount, currency, date_str, notes, dw.get("transactionID") or "", dw.get("accountId") or st_account)

        # Form 2: CashTransaction rows whose type is the deposits/withdrawals category. Other
        # CashTransaction types (dividends, interest, fees, withholding) are NOT capital flows and
        # are skipped.
        for ct in st.iter("CashTransaction"):
            ctype = (ct.get("type") or "")
            low = ctype.lower()
            if "deposit" not in low and "withdrawal" not in low:
                continue
            amount = float(ct.get("amount", 0) or 0)
            currency = ct.get("currency", "USD")
            date_str = (
                ct.get("settleDate")
                or ct.get("reportDate")
                or ct.get("dateTime")
                or ct.get("date")
                or ""
            )
            default_note = "deposit" if amount > 0 else "withdrawal"
            notes = ct.get("description") or ctype or default_note
            _add(amount, currency, date_str, notes, ct.get("transactionID") or "", ct.get("accountId") or st_account)

    log.info("flex_cashflows_parsed", count=len(rows), include_withdrawals=include_withdrawals)
    return rows


def _get_fx_rate_to_usd(currency: str, date_str: str) -> float:
    """Return USD per 1 unit of currency on date_str."""
    if currency == "USD":
        return 1.0

    try:
        from src.portfolio.fmp import get_fmp_key
        api_key = get_fmp_key()
        pair = f"{currency}USD"
        url = (
            f"https://financialmodelingprep.com/stable/historical-price-eod/full"
            f"?symbol={pair}&from={date_str}&to={date_str}&apikey={api_key}"
        )
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        data = r.json()
        if data and isinstance(data, list) and data[0].get("close"):
            return float(data[0]["close"])
    except Exception as e:
        log.warning("fx_rate_fetch_failed", currency=currency, date=date_str, error=str(e))

    EUR_USD_AVGS = {
        "2022": 1.0533, "2023": 1.0821,
        "2024": 1.0814, "2025": 1.0490, "2026": 1.0600,
    }
    if currency == "EUR":
        year = date_str[:4] if date_str else "2026"
        return EUR_USD_AVGS.get(year, 1.0652)

    log.warning("no_fx_rate_fallback", currency=currency)
    return 1.0


def sync_injections_from_ibkr(
    account_id: str | None = None,
    flex_token: str | None = None,
    flex_query_id: str | None = None,
    include_withdrawals: bool = False,
) -> int:
    """
    Pull deposit history from IBKR Flex, convert to USD, upsert into DB.
    Returns count of new rows added.

    With no args this syncs the PORTFOLIO account from its Flex creds (unchanged
    behaviour). The option-trader account passes its own account + Flex creds via
    `sync_options_injections_from_ibkr()`.
    """
    from src.core.config import get_settings

    cfg = get_settings().portfolio
    if account_id is None:
        account_id = getattr(cfg, "ibkr_account", "") or None
    if flex_token is None:
        flex_token = getattr(cfg, "flex_token", None)
    if flex_query_id is None:
        flex_query_id = getattr(cfg, "flex_query_id", None)

    if not flex_token or not flex_query_id:
        raise ValueError(
            "flex_token and flex_query_id are not set in config/settings.yaml. "
            "See the docstring at the top of src/portfolio/capital_injections.py."
        )

    xml_content = fetch_flex_statement(flex_token, flex_query_id)
    deposits = parse_deposits_from_flex(xml_content, include_withdrawals=include_withdrawals, account_id=account_id)
    return _upsert_injections(deposits, account_id)


def _upsert_injections(deposits: List[Dict], account_id: str | None) -> int:
    """Upsert parsed Flex cash-flow rows into the injections table and return the count added.

    Shared by `sync_injections_from_ibkr` and the consolidated `sync_portfolio_flex`, so a
    statement fetched once can feed the deposit sync without a second Flex request. Dedupes on
    IBKR's transactionID (stored in `notes` as `txid:<id>`) so distinct same-day, same-amount
    deposits each land; falls back to the (date, currency, amount) match for rows with no
    transactionID (the DepositWithdrawal form / hand-seeded rows)."""
    added = 0
    fx_cache: Dict[tuple, float] = {}  # (currency, date) → rate, so N same-date rows fetch FX once
    pending_bridge_bumps = []  # collect (amount_usd, account_id) tuples for Bridge benchmark
    with get_db() as db:
        # Flex is the authoritative cash-flow source: once it returns real deposits, drop any
        # provisional manual_bootstrap rows for this account so a hand-seeded placeholder (used to
        # keep the return chart honest while Flex was unavailable) can't double-count alongside the
        # genuine Flex row. CONDITIONAL on deposits being found: if Flex returns zero rows (a
        # misconfigured query, an old parser that doesn't read this query's element form, or a
        # lockout-then-empty result) we KEEP the bootstrap safety net rather than wiping it and
        # leaving the chart with no invested base.
        #
        # PURGE-DATE GUARD: Flex publishes cash transactions with a ~1-day lag, so a deposit made
        # TODAY isn't in the statement yet. Only purge manual rows up to the latest date Flex
        # actually covers — a manual BRIDGE dated after that (today's deposit, hand-bridged so the
        # chart isn't a fake gain) survives until Flex catches up and replaces it. Without this the
        # nightly sync wiped the bridge before Flex had the row → invested dropped → deposit-as-return.
        if deposits:
            latest_flex_date = max(d["date"] for d in deposits)
            db.query(PortfolioCapitalInjection).filter(
                PortfolioCapitalInjection.account_id == account_id,
                PortfolioCapitalInjection.source == "manual_bootstrap",
                PortfolioCapitalInjection.date <= latest_flex_date,
            ).delete(synchronize_session=False)

        for dep in deposits:
            txid = dep.get("transaction_id") or ""
            existing = None
            if txid:
                # trailing space in both stored value and pattern prevents txid:12 matching txid:123.
                # 2026-12-16 (Rain): NOT scoped to account_id — an IBKR transactionID is unique across the
                # login, and a row hand-retagged to another account (a wire that passed through the options
                # master into a partition) must not be re-inserted here on the next sync (it was: the
                # options Total Invested jumped back up two days after the retag).
                existing = db.query(PortfolioCapitalInjection).filter(
                    PortfolioCapitalInjection.notes.like(f"txid:{txid} %"),
                ).first()
            if existing is None:
                # (date, currency, amount) fallback against LEGACY rows only — runs even when the
                # incoming row HAS a txid. A txid-only lookup could not see rows written before the
                # parser captured transactionID (their notes carry no `txid:` prefix), so it re-inserted
                # every real deposit as a duplicate — the bug that doubled the options invested base and
                # sank the return chart to a fake −49%. The `NOT LIKE 'txid:%'` guard is critical: it
                # matches ONLY pre-txid legacy rows, so genuinely distinct same-day/same-amount deposits
                # (each already carrying its own txid) still land separately instead of being collapsed.
                existing = db.query(PortfolioCapitalInjection).filter(
                    PortfolioCapitalInjection.date == dep["date"],
                    PortfolioCapitalInjection.currency == dep["currency"],
                    PortfolioCapitalInjection.amount_original == dep["amount_original"],
                    PortfolioCapitalInjection.account_id == account_id,
                    # null-safe: a legacy row may have NULL notes; NOT(NULL LIKE ..) is NULL (falsy)
                    (PortfolioCapitalInjection.notes.is_(None)
                     | ~PortfolioCapitalInjection.notes.like("txid:%")),
                ).first()
            if existing:
                continue

            fx_key = (dep["currency"], dep["date"])
            if fx_key not in fx_cache:
                fx_cache[fx_key] = _get_fx_rate_to_usd(dep["currency"], dep["date"])
            rate = fx_cache[fx_key]
            amount_usd = dep["amount_original"] * rate
            notes = f"txid:{txid} {dep['notes']}" if txid else dep["notes"]
            inj = PortfolioCapitalInjection(
                date=dep["date"],
                amount_original=dep["amount_original"],
                currency=dep["currency"],
                eur_usd_rate=rate if dep["currency"] == "EUR" else None,
                amount_usd=amount_usd,
                notes=notes[:200],
                source="ibkr_flex",
                account_id=account_id,
            )
            db.add(inj)
            added += 1
            pending_bridge_bumps.append((amount_usd, account_id))

        db.commit()

    # Bridge benchmark hook: fired AFTER the injection commit succeeds.
    # If the injection is for the configured Bridge source_account,
    # bump bridge_benchmark by the injection amount so that capital
    # deposits never trigger fake sweep events.
    if pending_bridge_bumps:
        try:
            from src.portfolio.bridge import bump_bridge_benchmark
            for amount_usd, acct in pending_bridge_bumps:
                bump_bridge_benchmark(amount_usd, acct or "")
        except Exception as e:
            log.warning("bridge_benchmark_hook_failed", error=str(e))

    # Record a successful Flex sync (fetch + parse returned rows) so the dashboard can flag a STALE
    # invested base — a silent Flex failure must never again let a deposit read as return unnoticed.
    if deposits:
        try:
            from src.core.database import get_db as _gdb
            from src.portfolio.models import PortfolioState
            from datetime import datetime as _dt
            with _gdb() as _sdb:
                key = f"flex_last_success_{account_id}"
                row = _sdb.query(PortfolioState).filter(PortfolioState.key == key).first()
                stamp = _dt.utcnow().isoformat()
                if row:
                    row.value = stamp
                else:
                    _sdb.add(PortfolioState(key=key, value=stamp))
                _sdb.commit()
        except Exception as e:
            log.warning("flex_last_success_store_failed", error=str(e))

    log.info("injections_synced", added=added, account_id=account_id)
    return added


def sync_options_injections_from_ibkr() -> int:
    """
    Sync the OPTION-TRADER account's deposit history from its own Flex query.

    Reads `ibkr.flex_token` / `ibkr.flex_query_id` / `ibkr.account` (the dedicated
    options account, U25878705 after the 2026-06 split) and records each deposit as
    a PortfolioCapitalInjection tagged with that account_id. The performance chart
    then divides NLV by the cumulative deposits as of each date, so a fresh deposit
    raises NLV and invested capital together — the return % dilutes instead of
    spiking. Each new deposit also bumps the cash-bridge benchmark (via the shared
    sync path) so deposits never fire a fake NLV-doubling sweep.

    No-op (returns 0) until the options Flex creds are set in settings.yaml.
    """
    from src.core.config import get_settings

    ibkr = get_settings().ibkr
    token = getattr(ibkr, "flex_token", "") or ""
    query_id = getattr(ibkr, "flex_query_id", "") or ""
    if not token or not query_id:
        log.info("options_injection_sync_skipped", reason="flex creds unset")
        return 0

    # 2026-12-09 (Rain approved): withdrawals INCLUDED. Cash that passes through the options
    # account on its way to the Scottish Looser partition (deposit to the master, internal
    # transfer out the next day) must net to zero here; deposits-only would have left Total
    # Invested +10k for good and the return chart ~4.5 pp too low. Same as the portfolio sync.
    return sync_injections_from_ibkr(
        account_id=ibkr.account or None,
        flex_token=token,
        flex_query_id=query_id,
        include_withdrawals=True,
    )


def get_total_invested_usd(account_id: str | None = None) -> float:
    """
    Net capital invested in USD for the given account (deposits − withdrawals),
    summed from the IBKR-Flex-sourced injections table.

    When no net-positive cash-flow rows exist yet (fresh account, or Flex not yet
    synced), the PORTFOLIO account falls back to the live account-summary cash
    (cached NLV) so the figure reflects the money actually in the account rather
    than a stale constant. For any other account_id (e.g. the bridge's options
    source_account) the fallback is 0.0, preserving prior behaviour.
    """
    try:
        with get_db() as db:
            q = db.query(PortfolioCapitalInjection)
            if account_id is not None:
                q = q.filter(PortfolioCapitalInjection.account_id == account_id)
            rows = q.all()
            if rows:
                total = sum(r.amount_usd for r in rows)
                if total > 0:
                    return total
    except Exception as e:
        log.warning("get_total_invested_usd_failed", error=str(e))

    # No (net-positive) cash-flow rows yet → portfolio falls back to account cash.
    try:
        from src.core.config import get_settings
        port_acct = getattr(get_settings().portfolio, "ibkr_account", "") or None
    except Exception:
        port_acct = None
    if account_id is None or account_id == port_acct:
        return _account_summary_cash_usd()
    return 0.0


def _account_summary_cash_usd() -> float:
    """Best-effort 'cash put in' from the IBKR portfolio account-summary cache.
    For a freshly-funded, un-invested account NLV ≈ deposited cash, so this is a
    sane Total-Invested bootstrap until Flex cash-flow rows are synced. Returns
    0.0 if the account cache is unavailable (e.g. gateway not yet connected)."""
    try:
        from src.portfolio.connection import get_cached_portfolio_account
        acct = get_cached_portfolio_account() or {}
        nlv = float(acct.get("nlv") or 0.0)
        if nlv > 0:
            return nlv
    except Exception as e:
        log.warning("account_summary_cash_lookup_failed", error=str(e))
    return 0.0


def get_total_invested_base(account_id: str | None = None) -> float:
    """Net capital invested in the account's BASE currency (deposits − withdrawals), summed from the
    deposit ORIGINAL amounts — i.e. the currency the account was funded in (EUR for U26413485, a
    euro-base account). Use this for the EUR portfolio dashboard so Total Invested is shown in euros,
    not a USD-converted figure. Falls back to the account-summary cash (cached NLV, already in base
    currency) when no deposit rows exist yet; 0.0 for any non-portfolio account_id.

    NOTE: assumes deposits were funded in the account's base currency (the normal case). Mixed-currency
    funding would need per-row FX-at-deposit conversion — not handled here.
    """
    try:
        with get_db() as db:
            q = db.query(PortfolioCapitalInjection)
            if account_id is not None:
                q = q.filter(PortfolioCapitalInjection.account_id == account_id)
            rows = q.all()
            if rows:
                total = sum(r.amount_original for r in rows)
                if total > 0:
                    return total
    except Exception as e:
        log.warning("get_total_invested_base_failed", error=str(e))
    try:
        from src.core.config import get_settings
        port_acct = getattr(get_settings().portfolio, "ibkr_account", "") or None
    except Exception:
        port_acct = None
    if account_id is None or account_id == port_acct:
        return _account_summary_cash_usd()  # cached NLV is already in the account's base currency
    return 0.0


def get_capital_ledger_base(account_id: str | None = None) -> "list[tuple[str, float]]":
    """Cumulative net invested (base currency) as of each injection date, ascending.

    Returns [(date_str, cumulative_invested_base), ...] built from the deposit/withdrawal
    ledger for `account_id`, summing the ORIGINAL (base-currency) amounts. The performance
    chart uses this to measure each snapshot's return against the capital that was actually in
    the account ON that date — so a mid-series deposit raises NLV and the invested base
    together (the return dilutes) instead of showing up as growth. Same-day flows collapse to
    one cumulative point. Empty list when no ledger rows exist (the caller then falls back to a
    single current-invested scalar).
    """
    try:
        with get_db() as db:
            q = db.query(PortfolioCapitalInjection)
            if account_id is not None:
                q = q.filter(PortfolioCapitalInjection.account_id == account_id)
            rows = q.order_by(PortfolioCapitalInjection.date.asc()).all()
    except Exception as e:
        log.warning("get_capital_ledger_base_failed", error=str(e))
        return []

    ledger: "list[tuple[str, float]]" = []
    running = 0.0
    for r in rows:
        running += float(r.amount_original or 0.0)
        d = str(r.date)[:10]
        if ledger and ledger[-1][0] == d:
            ledger[-1] = (d, running)  # collapse same-day flows into one cumulative point
        else:
            ledger.append((d, running))
    return ledger


def parse_accrued_interest_usd(xml_content: str) -> float:
    """Accrued interest (BASE_SUMMARY, already in USD) from an already-fetched Flex statement."""
    try:
        root = ET.fromstring(xml_content)
        for el in root.iter("InterestAccrualsCurrency"):
            if el.attrib.get("currency") == "BASE_SUMMARY":
                return float(el.attrib.get("interestAccrued", 0))
    except Exception as e:
        log.warning("parse_accrued_interest_failed", error=str(e))
    return 0.0


def parse_dividends_ytd_usd(xml_content: str) -> float:
    """Dividends paid YTD (USD) from an already-fetched Flex statement.
    Uses ChangeInDividendAccrual entries with code='Re' (reversal = cash paid out)."""
    try:
        from datetime import date
        root = ET.fromstring(xml_content)
        current_year = str(date.today().year)
        total = 0.0
        for el in root.iter("ChangeInDividendAccrual"):
            if el.attrib.get("code") == "Re":
                entry_date = el.attrib.get("date", "")
                if entry_date.startswith(current_year):
                    try:
                        fx = float(el.attrib.get("fxRateToBase", 1))
                        net = float(el.attrib.get("netAmount", 0))
                        total += abs(net) * fx
                    except Exception:
                        pass
        return total
    except Exception as e:
        log.warning("parse_dividends_ytd_failed", error=str(e))
    return 0.0


def parse_park_realized(xml_content: str, symbol: str) -> Optional[Dict]:
    """Realised P&L on SALES of the park ETF (XEON) from an already-fetched Flex statement.

    Why Flex and not the transaction ledger: the IBKR execution sync only records fills for
    watchlist names, and the park ETF was taken off the watchlist on 2026-07-07 (it had been bought
    as a growth stock). Every un-park sale since — and every later park buy — is missing from
    portfolio_transactions, so the ledger cannot say what parking has earned. The Flex Trades
    section carries IBKR's own FIFO realised P&L per fill (`fifoPnlRealized`, net of commissions,
    the same "Realized P/L" column as the Activity statement), which is the figure the card shows.

    Returns None when the statement has NO Trades section at all (the Flex query on IBKR's side
    must include "Trades" for this to work — the card then says so instead of printing 0), else
    {"realized": base ccy, "sells": n, "shares_sold": n, "first": YYYY-MM-DD, "last": YYYY-MM-DD,
     "commission": base ccy (sell legs, signed, for the audit), "from": stmt fromDate,
     "to": stmt toDate}. A statement with trades but no park sale returns zeros, not None."""
    try:
        root = ET.fromstring(xml_content)
    except Exception as e:
        log.warning("parse_park_realized_failed", error=str(e))
        return None
    trades = list(root.iter("Trade"))
    if not trades and root.find(".//Trades") is None:
        return None
    # A query that selects several levels of detail repeats each fill: EXECUTION rows are the
    # fills themselves, ORDER rows the per-order roll-up, CLOSED_LOT the FIFO lots. Count once.
    levels = {t.attrib.get("levelOfDetail", "") for t in trades}
    keep = "EXECUTION" if "EXECUTION" in levels else ("ORDER" if "ORDER" in levels else None)
    stmt = root.find(".//FlexStatement")
    out = {"realized": 0.0, "commission": 0.0, "sells": 0, "shares_sold": 0.0,
           "first": "", "last": "",
           "from": _norm_flex_date(stmt.attrib.get("fromDate", "")) if stmt is not None else "",
           "to": _norm_flex_date(stmt.attrib.get("toDate", "")) if stmt is not None else ""}
    for t in trades:
        a = t.attrib
        if a.get("symbol", "") != symbol or a.get("assetCategory", "STK") != "STK":
            continue
        if keep and a.get("levelOfDetail", "") != keep:
            continue
        qty = float(a.get("quantity", 0) or 0)
        if not (a.get("buySell", "").upper().startswith("SELL") or qty < 0):
            continue
        fx = float(a.get("fxRateToBase", 1) or 1)
        out["realized"] += float(a.get("fifoPnlRealized", 0) or 0) * fx
        out["commission"] += float(a.get("ibCommission", 0) or 0) * fx
        out["sells"] += 1
        out["shares_sold"] += abs(qty)
        d = _norm_flex_date(a.get("tradeDate", ""))
        if d:
            out["first"] = min(out["first"], d) if out["first"] else d
            out["last"] = max(out["last"], d)
    return out


def fetch_accrued_interest_usd() -> float:
    """Fetch today's accrued interest from IBKR Flex (BASE_SUMMARY, already in USD).

    Thin fetch+parse wrapper kept for the IBKR-disconnected account-cache fallback. The daily
    scheduled path uses `sync_portfolio_flex`, which fetches the statement ONCE and parses
    deposits + interest + dividends from it (avoiding the self-throttling triple fetch)."""
    try:
        from src.core.config import get_settings
        cfg = get_settings()
        token = cfg.portfolio.flex_token
        qid = cfg.portfolio.flex_query_id
        if not token or not qid:
            return 0.0
        return parse_accrued_interest_usd(fetch_flex_statement(token, qid))
    except Exception as e:
        log.warning("fetch_accrued_interest_failed", error=str(e))
    return 0.0


def fetch_dividends_ytd_usd() -> float:
    """Fetch dividends paid YTD from IBKR Flex (USD). Thin wrapper — see fetch_accrued_interest_usd."""
    try:
        from src.core.config import get_settings
        cfg = get_settings()
        token = cfg.portfolio.flex_token
        qid = cfg.portfolio.flex_query_id
        if not token or not qid:
            return 0.0
        return parse_dividends_ytd_usd(fetch_flex_statement(token, qid))
    except Exception as e:
        log.warning("fetch_dividends_ytd_failed", error=str(e))
    return 0.0


def sync_portfolio_flex(
    account_id: str | None = None,
    flex_token: str | None = None,
    flex_query_id: str | None = None,
    include_withdrawals: bool = True,
) -> Dict:
    """Fetch the PORTFOLIO Flex statement ONCE and extract everything from it: deposit/withdrawal
    injections, accrued interest, and YTD dividends.

    This replaces three separate `fetch_flex_statement` calls (injection sync + accrued-interest +
    dividends), each of which was its own SendRequest on the same IP/token. IBKR throttles Flex
    per-IP (Error 1001), so the competing requests kept the portfolio deposit sync locked out — it
    never synced a deposit for weeks and the invested base fell back to hand-seeded rows. One fetch
    per day removes the contention entirely.

    Returns {"added": int, "interest": float, "dividends_ytd": float}. Raises ValueError if the
    portfolio Flex creds are unset (same contract as `sync_injections_from_ibkr`)."""
    from src.core.config import get_settings

    cfg = get_settings().portfolio
    if account_id is None:
        account_id = getattr(cfg, "ibkr_account", "") or None
    if flex_token is None:
        flex_token = getattr(cfg, "flex_token", None)
    if flex_query_id is None:
        flex_query_id = getattr(cfg, "flex_query_id", None)
    if not flex_token or not flex_query_id:
        raise ValueError(
            "flex_token and flex_query_id are not set in config/settings.yaml. "
            "See the docstring at the top of src/portfolio/capital_injections.py."
        )

    xml_content = fetch_flex_statement(flex_token, flex_query_id)  # the ONE fetch
    deposits = parse_deposits_from_flex(xml_content, include_withdrawals=include_withdrawals)
    added = _upsert_injections(deposits, account_id)
    interest = parse_accrued_interest_usd(xml_content)
    dividends_ytd = parse_dividends_ytd_usd(xml_content)
    park_symbol = getattr(cfg, "cash_yield_symbol", None)
    park_realized = parse_park_realized(xml_content, park_symbol) if park_symbol else None
    log.info("portfolio_flex_synced", added=added,
             interest=round(interest, 2), dividends_ytd=round(dividends_ytd, 2),
             park_realized=(round(park_realized["realized"], 2) if park_realized else None))
    return {"added": added, "interest": interest, "dividends_ytd": dividends_ytd,
            "park_realized": park_realized}
