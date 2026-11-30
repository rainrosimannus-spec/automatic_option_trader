"""
Portfolio database models — three-tier long-term portfolio.

Tiers: dividend (15%), breakthrough (25%), growth (60%)
Entry methods: direct buy OR sell cash-secured put at target strike
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    String, Float, Integer, Boolean, DateTime, Text, Index,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.core.models import Base


class PortfolioHolding(Base):
    """Current stock holdings in the long-term portfolio."""
    __tablename__ = "portfolio_holdings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), index=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    exchange: Mapped[str] = mapped_column(String(10), default="SMART")
    currency: Mapped[str] = mapped_column(String(5), default="USD")
    sector: Mapped[str] = mapped_column(String(50), default="")
    tier: Mapped[str] = mapped_column(String(15), default="growth")  # "dividend", "breakthrough", "growth"

    shares: Mapped[int] = mapped_column(Integer, default=0)
    avg_cost: Mapped[float] = mapped_column(Float, default=0.0)
    total_invested: Mapped[float] = mapped_column(Float, default=0.0)
    current_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    market_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    unrealized_pnl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    unrealized_pnl_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    total_dividends: Mapped[float] = mapped_column(Float, default=0.0)

    # Entry method tracking
    entry_method: Mapped[str] = mapped_column(String(20), default="direct_buy")  # "direct_buy" or "put_entry"
    target_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # desired entry price

    first_bought: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_bought: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Pending removal flag — set when stock drops off screened universe but has open position
    # Cleared automatically when position is closed or stock re-qualifies
    pending_removal: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_removal_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PortfolioTransaction(Base):
    """All portfolio buy/sell/dividend/put-entry transactions."""
    __tablename__ = "portfolio_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), index=True)
    action: Mapped[str] = mapped_column(String(20))
    # Actions: "buy", "sell", "dividend", "interest", "sell_put", "put_assigned", "put_expired"
    shares: Mapped[int] = mapped_column(Integer, default=0)
    price: Mapped[float] = mapped_column(Float, default=0.0)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    commission: Mapped[float] = mapped_column(Float, default=0.0)
    currency: Mapped[str] = mapped_column(String(5), default="USD")

    # Buy signal info
    signal: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    sma_200: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rsi: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    discount_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Put-entry fields
    strike: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    expiry: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    premium_collected: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    tier: Mapped[str] = mapped_column(String(15), default="growth")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="system")
    ibkr_exec_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_ptx_symbol_date", "symbol", "created_at"),
    )


class PortfolioWatchlist(Base):
    """Screened stocks for the portfolio — three tiers, refreshed annually."""
    __tablename__ = "portfolio_watchlist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), index=True, unique=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    exchange: Mapped[str] = mapped_column(String(10), default="SMART")
    currency: Mapped[str] = mapped_column(String(5), default="USD")
    sector: Mapped[str] = mapped_column(String(50), default="")
    tier: Mapped[str] = mapped_column(String(15), default="growth")  # "dividend", "breakthrough", "growth"
    rationale: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    composite_score: Mapped[float] = mapped_column(Float, default=0.0)
    growth_score: Mapped[float] = mapped_column(Float, default=0.0)
    valuation_score: Mapped[float] = mapped_column(Float, default=0.0)
    quality_score: Mapped[float] = mapped_column(Float, default=0.0)
    dividend_total_return_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # dividend-tier screener rank; NULL for non-dividend
    compound_quality_pct: Mapped[float] = mapped_column(Float, default=50.0)  # normalized 1-100, within-tier relative quality
    forward_growth_score: Mapped[float] = mapped_column(Float, default=0.0)  # 5-component composite (Commit D, observation phase)
    category: Mapped[str] = mapped_column(String(15), default="growth")  # legacy compat
    screened_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # Current buy metrics (updated on each scan)
    current_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sma_200: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    discount_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rsi_14: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    high_52w: Mapped[Optional[float]] = mapped_column(Float, nullable=True)            # for compounder fair-price (52w pullback)
    momentum_12_1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)       # 12-1 month relative strength
    buy_signal: Mapped[bool] = mapped_column(Boolean, default=False)
    signal_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    # Put-entry state
    has_open_put: Mapped[bool] = mapped_column(Boolean, default=False)
    put_strike: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    put_expiry: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    target_buy_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # ── Structural risk flags ──
    # Each is "none", "low", "medium", "high"
    risk_ai_disruption: Mapped[str] = mapped_column(String(10), default="none")
    risk_regulatory: Mapped[str] = mapped_column(String(10), default="none")
    risk_geopolitical: Mapped[str] = mapped_column(String(10), default="none")
    risk_single_product: Mapped[str] = mapped_column(String(10), default="none")
    risk_profitability: Mapped[str] = mapped_column(String(10), default="none")
    risk_total_penalty: Mapped[float] = mapped_column(Float, default=0.0)  # sum of all penalties
    raw_score: Mapped[float] = mapped_column(Float, default=0.0)  # pre-penalty composite score

    # ── Durability (scarce-human-labour) index, written by the monthly screen ──
    # 0-100 from the screen's AI pass; NULL for names it did not score (dividend, breakthrough,
    # below the quality floor). `durability_pick` marks the growth rows that hold one of the five
    # protected slots this month — the buyer lifts only THEIR rank score to the tier median.
    durability_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    durability_pick: Mapped[bool] = mapped_column(Boolean, default=False)
    # When the name first entered the universe (yellow-patience clock, 2026-11-30). NULL on rows that
    # predate the column → the clock start date in config (the day the big deposit completed).
    first_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Pending removal flag — set when stock drops off screened universe but has open position
    # Cleared automatically when position is closed or stock re-qualifies
    pending_removal: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_removal_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Metrics staleness — set when analyze_stock fails repeatedly (>24h without refresh)
    metrics_stale: Mapped[bool] = mapped_column(Boolean, default=False)
    last_metrics_success: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Fundamentals completeness — False when growth/valuation/quality all defaulted to 50
    # (means FMP and IBKR fundamentals both failed to return data)
    fundamentals_complete: Mapped[bool] = mapped_column(Boolean, default=True)

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PortfolioPutEntry(Base):
    """Active put-entry positions — CSPs sold to enter stock positions."""
    __tablename__ = "portfolio_put_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), index=True)
    tier: Mapped[str] = mapped_column(String(15), default="growth")
    exchange: Mapped[str] = mapped_column(String(10), default="SMART")
    currency: Mapped[str] = mapped_column(String(5), default="USD")

    strike: Mapped[float] = mapped_column(Float)
    expiry: Mapped[str] = mapped_column(String(10))
    contracts: Mapped[int] = mapped_column(Integer, default=1)
    premium: Mapped[float] = mapped_column(Float, default=0.0)  # premium collected per contract
    total_premium: Mapped[float] = mapped_column(Float, default=0.0)

    status: Mapped[str] = mapped_column(String(20), default="open")
    # "open", "assigned", "expired", "closed"

    # If assigned, link to the resulting holding
    assigned_shares: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    effective_cost: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # effective_cost = strike - premium_collected (real entry price)

    opened_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Pending removal flag — set when stock drops off screened universe but has open position
    # Cleared automatically when position is closed or stock re-qualifies
    pending_removal: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_removal_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PortfolioState(Base):
    """Key-value store for portfolio state."""
    __tablename__ = "portfolio_state"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    # Pending removal flag — set when stock drops off screened universe but has open position
    # Cleared automatically when position is closed or stock re-qualifies
    pending_removal: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_removal_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PortfolioCapitalInjection(Base):
    """Tracks every cash injection (deposit) into the portfolio account in USD."""
    __tablename__ = "portfolio_capital_injections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[str] = mapped_column(String(20), nullable=False)
    amount_original: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    eur_usd_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="manual")
    account_id: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class PortfolioForecast(Base):
    """Nightly Chronos price forecasts for watchlist stocks."""
    __tablename__ = "portfolio_forecasts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), index=True)
    forecast_date: Mapped[str] = mapped_column(String(10))  # YYYY-MM-DD
    last_price: Mapped[float] = mapped_column(Float)
    forecast_day5: Mapped[float] = mapped_column(Float)    # median forecast day 5
    forecast_day10: Mapped[float] = mapped_column(Float)   # median forecast day 10
    trend: Mapped[str] = mapped_column(String(10))         # "up", "down", "flat"
    confidence: Mapped[float] = mapped_column(Float)       # quantile spread ratio (lower = more confident)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AugmentationAudit(Base):
    """
    Audit log for monthly augmentation pipeline. One row per Claude-proposed
    swap candidate. Tracks both accepted and rejected proposals so you can
    see what augmentation has been doing over time.
    """
    __tablename__ = "augmentation_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_date: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    tier: Mapped[str] = mapped_column(String(15))  # "growth" or "dividend"
    proposed_symbol: Mapped[str] = mapped_column(String(10), index=True)
    proposed_score: Mapped[float] = mapped_column(Float, default=0.0)
    cutoff_score: Mapped[float] = mapped_column(Float, default=0.0)
    displaced_symbol: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    displaced_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    accepted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    reason: Mapped[str] = mapped_column(String(50), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    raw_proposal_json: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (
        Index("ix_aug_audit_run_tier", "run_date", "tier"),
    )


class BreakthroughSelectionAudit(Base):
    """
    Audit log for the anchored 30->25 breakthrough selection step.

    One row per screener run (per selection event, not per pick). The full
    per-pick reasoning lives inside selected_json as a list of dicts. Other
    JSON columns preserve the inputs (fresh + anchor symbols) so any past
    selection can be reconstructed and second-guessed.
    """
    __tablename__ = "breakthrough_selection_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_date: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    anchor_count: Mapped[int] = mapped_column(Integer, default=0)
    fresh_count: Mapped[int] = mapped_column(Integer, default=0)
    merged_count: Mapped[int] = mapped_column(Integer, default=0)
    selected_count: Mapped[int] = mapped_column(Integer, default=0)
    fresh_symbols_json: Mapped[str] = mapped_column(Text, default="[]")
    anchor_symbols_json: Mapped[str] = mapped_column(Text, default="[]")
    selected_json: Mapped[str] = mapped_column(Text, default="[]")
    group_reasoning: Mapped[str] = mapped_column(Text, default="")
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    notes: Mapped[str] = mapped_column(Text, default="")

