"""Rumor configuration — the `rumor:` block of config/settings.yaml. Ships DISARMED and in DRY RUN."""
from __future__ import annotations

from pydantic import BaseModel, Field


class RumorRails(BaseModel):
    """Rain 2026-12-10: all capital at work, split at my discretion; keep nothing overnight; +0.5% net target then
    trail. These bound the tail Rain did not specify; set to 0 to disable."""
    max_concurrent: int = 4                  # bets open at once; each gets cash / max_concurrent
    disaster_stop_pct: float = 0.02          # close a bet at −2% from entry (0 = never)
    daily_loss_halt_pct: float = 0.03        # NLV ≤ 97% of the day's start → no new bets today (0 = never)
    max_bets_per_day: int = 12
    max_bets_per_symbol_per_day: int = 2
    min_price: float = 5.0
    min_market_cap: float = 2e9
    min_avg_volume: float = 1e6              # shares — OR —
    min_avg_dollar_volume: float = 5e7       # $50M a day (a $600 stock trades fewer shares)
    allow_short: bool = False                # paper mirrors live (2026-12-14): shorts are skipped in dry run too unless this is on
    allow_overnight: bool = True             # Rain 2026-12-11: multi-day holds where the data earn (per-class strategies); False = intraday only
    max_hold_days: int = 10                  # cap on any strategy's hold
    # sizing (src/rumor/sizing.py, 2026-12-12): risk budget per bet instead of cash / slots
    sizing_mode: str = "vol"                 # vol = risk budget to the effective stop | equal = cash / free slots (the old rule)
    risk_per_bet_pct: float = 0.01           # share of NLV at risk to the effective stop per bet
    max_notional_pct: float = 0.25           # hard cap per bet, share of NLV
    vol_stop_mult: float = 2.0               # effective stop ≥ this × daily σ × √hold_days
    max_stop_pct: float = 0.12               # the effective stop is EXECUTED (2026-12-14), capped here (never below the strategy's own stop)
    edge_ref_bp: float = 100.0               # edge_bp × confidence at which the budget is 1.0× (clamped 0.5–1.5×)
    dd_throttle_pct: float = 0.05            # drawdown from NLV peak beyond which new bets are sized ×0.5
    dd_throttle_hard_pct: float = 0.10       # … ×0.25
    # beta hedge on multi-day holds (paper leg; live = a short in the hedge ETF)
    hedge_multiday: bool = False             # 2026-12-14 off: SPY shares are not placeable live (PRIIPs), so paper mirrors live
    hedge_symbol: str = "SPY"
    hedge_min_notional: float = 300.0        # below this the hedge leg is skipped (commission floor)
    # 2026-12-20 stage 2: the BOOK's β-weighted net exposure (long − short, × β, hedge legs included) may not exceed this share of NLV
    max_net_beta_exposure_pct: float = 0.75


class RumorConfig(BaseModel):
    enabled: bool = False
    account: str = ""                        # the NEW sub-account id (Rain opens it after the build) — empty = dry run only
    host: str = "127.0.0.1"
    port: int = 4004                         # its own gateway when live (own IBKR user, like Scottish on 4003)
    client_id: int = 41
    probe_client_id: int = 42                # scripts/rumor_probe.py — never 41 (that kicks the live process off the gateway)
    fill_wait_secs: float = 20.0             # live: wait this long for a marketable limit before cancelling the remainder
    quotes_host: str = "127.0.0.1"
    quotes_port: int = 4002                  # read-only quotes from the options gateway (company's market data)
    quotes_client_id: int = 23               # 22 = Scottish quotes, 33/34 = probes
    use_ibkr_stock_quotes: bool = False      # both logins serve only delayed US stock data to the API (2026-12-10); FMP is real-time
    footprints_fast_min: int = 5             # option flow + halt reopens cadence inside the session
    db_path: str = "data/rumor.db"
    log_file: str = "rumor.log"
    dry_run: bool = True
    paper_capital: float = 10000.0           # dry-run starting cash (USD)
    # 2026-12-20 (Rain: "apply all the same to the Rumor"): heartbeat on the execution link when live, bet reviews, class credibility sizing
    heartbeat_alert_after_min: int = 10
    heartbeat_repeat_min: int = 60
    credibility_sizing: bool = True          # vol sizing × the class's factor from its closed-bet reviews (unproven 0.75, floor 0.5)
    exchange_dir: str = "data"               # stage 4: file exchange with Scottish (src/rumor/exchange.py)
    earned_rails: bool = True                # stage 3: risk per bet × an earned multiplier from reviewed-bet blocks (src/rumor/earned.py)
    weekly_digest_day: str = "sun"
    weekly_digest_time_et: str = "17:00"
    # detection
    poll_secs: int = 60
    classifier_model: str = "claude-haiku-5-5"
    classify_with_llm: bool = True
    max_llm_items_per_poll: int = 25
    signal_max_age_min: int = 90             # a signal older than this is not traded (its move is done)
    conflict_window_h: int = 72              # a fresh ≥0.6 signal on the same name in the OPPOSITE direction blocks a bet (ADBE 12-10/11)
    earnings_needs_surprise: bool = True     # a headline earnings_beat/miss trades alone only with a same-name SUE record (NKE preview 12-11)
    # execution
    entry_start_et: str = "04:00"
    entry_end_et: str = "15:30"
    flat_by_et: str = "15:55"
    trigger_bp: float = 20.0                 # first move in the signal's direction since publication, basis points
    target_net_pct: float = 0.005            # Rain: +0.5% after all fees
    trail_pct: float = 0.003                 # trailing stop-limit distance once the target is touched
    limit_slip_bp: float = 10.0              # marketable limit = quote ± 10 bp
    quote_max_spread_bp: float = 40.0        # wider bid/ask is dropped from the quote (marks fall back to the last trade)
    quote_max_dev_pct: float = 0.015         # in RTH a bid/ask mid further than this from the last trade is stale → dropped (INCY/BKR/NVDA phantom stops)
    stop_confirm_passes: int = 2             # a stop/disaster exit needs this many consecutive passes …
    stop_confirm_secs: float = 20.0          # … spanning at least this long before it fires
    commission_per_share: float = 0.005      # IBKR fixed; min 1.00, max 1% of trade value
    commission_min: float = 1.0
    sec_fee_rate: float = 0.0000206          # Section 31 on sells: $20.60/million (SEC advisory 2026-2, from 2026-04-04)
    finra_taf_per_share: float = 0.000195    # on sells, cap 9.79 (FINRA 2026; $0 holiday Oct–Dec 2026 — charged anyway, conservative)
    finra_taf_cap: float = 9.79
    rails: RumorRails = RumorRails()
    strategies: dict = {}                    # per-class overrides of src/rumor/strategies.SEED: {klass: {mode, entry, hold_days, stop_pct, edge_bp, note}}
    alert_prefix: str = "📡 Rumor"

    @property
    def armed(self) -> bool:
        return bool(self.enabled)


def get_rumor_config() -> RumorConfig:
    from src.core.config import get_settings
    return get_settings().rumor
