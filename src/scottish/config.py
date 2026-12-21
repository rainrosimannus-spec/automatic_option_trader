"""Scottish Looser configuration — the `scottish:` block of config/settings.yaml.

Ships DISARMED: `enabled` false and `account` empty. The process refuses to trade until Rain
puts the new account id in and flips `enabled`. `account` must never equal the options account
(settings.ibkr.account) — that is checked at startup and in tests.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ScottishRails(BaseModel):
    """The trader's own limits (Claude, 2026-12-05 — Rain: "all choices should be yours; if it goes bust you
    are looking into the mirror as investment specialist"). The rail layer enforces these; the brain only reads them."""
    per_position_max_loss_pct: float = 0.20     # worst-case loss of one position ≤ 20% of NLV ($2k at the $10k start)
    daily_loss_halt_pct: float = 0.25           # NLV ≤ 75% of the day's start → no new risk today
    drawdown_halt_pct: float = 0.40             # NLV ≤ 60% of the peak → HALT until Rain re-arms
    # How the rail layer prices the worst case of an undefined-stop instrument:
    stock_crash_assumption: float = 0.50        # a long stock/ETF can lose half (one-day worst case)
    allow_undefined_risk: bool = False          # naked short options are never allowed
    max_gross_stock_notional_pct: float = 1.00  # no leverage until the account has earned it (revisit at ~$25k)
    max_limit_distance_pct: float = 0.05        # a limit more than 5% from the quote is a typo
    max_orders_per_decision: int = 8


class ScottishConfig(BaseModel):
    enabled: bool = False
    account: str = ""                            # the NEW IBKR account id — empty = disarmed
    host: str = "127.0.0.1"
    port: int = 4002                             # trading gateway (2026-12-09: the partition's own user → its own gateway, 4003 in settings)
    client_id: int = 21                          # 12 = options trader, 97/98 = portfolio, 99 = portfolio docs
    # Market data (2026-12-09, Rain "yes, build it"): the partition's IBKR user has no market data
    # subscriptions and the company's are on the options user. Quotes, history, option chains and index
    # levels are read over a second, READ-ONLY connection to the options gateway; orders, positions and
    # account values stay on the trading connection above. quotes_port 0 = single connection (old behaviour).
    quotes_host: str = "127.0.0.1"
    quotes_port: int = 0
    quotes_client_id: int = 22                   # 12 = options trader, 21 = Scottish trading, 33/34 = read-only probes
    probe_client_id: int = 31                    # scripts (probe / one-off session) connect with THIS id — a second client 21 makes the gateway reset the live one (2026-12-11)
    db_path: str = "data/scottish.db"
    log_file: str = "scottish.log"
    dry_run: bool = False                        # Rain 2026-12-05: live from day one
    # Decision loop (US Eastern wall clock, Mon-Fri, regular session only)
    decision_times_et: list[str] = Field(default_factory=lambda: ["09:45", "12:30", "15:15"])
    manage_every_min: int = 5                    # rules + rails + snapshot cadence inside RTH
    event_decision_spy_move_pct: float = 0.015   # SPY moved ≥1.5% since the last decision → extra decision
    max_event_decisions_per_day: int = 2
    # Brain
    model: str = "claude-opus-5-5"
    # Per-session override by ET time, e.g. {"09:45": "claude-fable-5-2"} — the morning plan sets the
    # day, so it gets the strongest judgment; the later sessions mostly manage it (Claude's call, 2026-12-05;
    # ~+$8/month ≈ 1%/yr on $10k). Event/manual sessions use `model`.
    decision_models: dict[str, str] = Field(default_factory=dict)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # 2026-12-21 (owner's change): the Sunday self-review is the one session that rewrites the playbook, promotes
    # principles and designs experiments — one call a week, so it gets the strongest model at the deepest effort
    # (≈ $0.70/week). Empty = use `model` / `effort`.
    weekly_review_model: str = "claude-fable-5-2"
    weekly_review_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = "xhigh"
    max_tool_calls: int = 18                     # stage 2: four more senses (vol surface, greeks, news, filings)
    max_tokens: int = 16000
    api_timeout_secs: float = 240.0
    # Execution
    fill_wait_secs: int = 45                     # per leg; long legs first, short legs only after their fill
    reprice_every_secs: int = 15
    rails: ScottishRails = ScottishRails()
    alert_prefix: str = "🥃 Scottish"
    # Heartbeat (2026-12-20): urgent push after this many minutes without the gateway, repeated hourly, recovery announced
    heartbeat_alert_after_min: int = 10
    heartbeat_repeat_min: int = 60
    # Feedback loop (2026-12-20): default forecast horizon when the trader gives none; reviews scored after the close
    review_time_et: str = "16:35"
    # Stage 1 (2026-12-20): Sunday self-review session — no orders, lessons + principles + weekly note
    weekly_review_day: str = "sun"
    weekly_review_time_et: str = "17:00"
    credibility_sizing: bool = True              # per-tactic share of the per-position rail from the review record
    # Stage 2 (2026-12-20): trader-set watch conditions wake an extra session; unfired watches expire after this many days
    watch_max_days: int = 7
    # Stage 3 (2026-12-20): the per-position rail earns its level from scored reviews (src/scottish/earned.py); off = constant 20%
    earned_rails: bool = True
    playbook_path: str = "data/scottish_playbook.md"
    # Stage 4 (2026-12-20): the trader's own A/B experiments (src/scottish/experiments.py) and the file exchange with Rumor
    experiments: bool = True
    exchange_dir: str = "data"

    @property
    def armed(self) -> bool:
        return bool(self.enabled and self.account.strip())


def get_scottish_config() -> ScottishConfig:
    from src.core.config import get_settings
    return get_settings().scottish


def account_clash(cfg: ScottishConfig, options_account: str) -> bool:
    """True when the Scottish account is the options account — a fatal misconfiguration."""
    a, b = cfg.account.strip(), (options_account or "").strip()
    return bool(a) and a == b
