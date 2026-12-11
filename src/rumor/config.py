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
    allow_short: bool = False                # dry run scores shorts on paper; live shorts need locate/borrow
    allow_overnight: bool = True             # Rain 2026-12-11: multi-day holds where the data earn (per-class strategies); False = intraday only
    max_hold_days: int = 10                  # cap on any strategy's hold


class RumorConfig(BaseModel):
    enabled: bool = False
    account: str = ""                        # the NEW sub-account id (Rain opens it after the build) — empty = dry run only
    host: str = "127.0.0.1"
    port: int = 4004                         # its own gateway when live (own IBKR user, like Scottish on 4003)
    client_id: int = 41
    quotes_host: str = "127.0.0.1"
    quotes_port: int = 4002                  # read-only quotes from the options gateway (company's market data)
    quotes_client_id: int = 23               # 22 = Scottish quotes, 33/34 = probes
    use_ibkr_stock_quotes: bool = False      # both logins serve only delayed US stock data to the API (2026-12-10); FMP is real-time
    footprints_fast_min: int = 5             # option flow + halt reopens cadence inside the session
    db_path: str = "data/rumor.db"
    log_file: str = "rumor.log"
    dry_run: bool = True
    paper_capital: float = 10000.0           # dry-run starting cash (USD)
    # detection
    poll_secs: int = 60
    classifier_model: str = "claude-haiku-5-5"
    classify_with_llm: bool = True
    max_llm_items_per_poll: int = 25
    signal_max_age_min: int = 90             # a signal older than this is not traded (its move is done)
    # execution
    entry_start_et: str = "04:00"
    entry_end_et: str = "15:30"
    flat_by_et: str = "15:55"
    trigger_bp: float = 20.0                 # first move in the signal's direction since publication, basis points
    target_net_pct: float = 0.005            # Rain: +0.5% after all fees
    trail_pct: float = 0.003                 # trailing stop-limit distance once the target is touched
    limit_slip_bp: float = 10.0              # marketable limit = quote ± 10 bp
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
