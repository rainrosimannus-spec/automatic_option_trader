"""Rumor ledger — data/rumor.db (own engine, own Base; nothing shared with the options or Scottish ledgers)."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class RumBase(DeclarativeBase):
    pass


class Signal(RumBase):
    """One deduped public item with its classification and, later, its realised move (traded or not)."""
    __tablename__ = "rum_signals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)        # fmp_news | fmp_pr | fmp_grades | fmp_insider | fmp_ma | fmp_8k | finnhub | edgar
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    text: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    dedupe_key: Mapped[str] = mapped_column(String(160), index=True)
    klass: Mapped[str] = mapped_column(String(32), default="", index=True)   # takeover | activist | guidance_up | ...
    direction: Mapped[int] = mapped_column(Integer, default=0)               # +1 / −1 / 0
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    is_new: Mapped[bool] = mapped_column(Boolean, default=True)
    classifier: Mapped[str] = mapped_column(String(16), default="")          # rules | llm | none
    in_universe: Mapped[bool] = mapped_column(Boolean, default=False)
    score: Mapped[float] = mapped_column(Float, default=0.0)                 # expected net move (bp) at selection time
    price_at_seen: Mapped[float] = mapped_column(Float, default=0.0)
    # realised moves from 1-minute bars, filled by the nightly scorer (bp, signed in the signal's direction)
    move_5m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    move_30m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    move_60m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    move_close: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    scored_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # multi-day horizon (daily closes from the first reachable open; bp signed in the signal's direction; xs = minus SPY)
    move_d1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    move_d5: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    xs_d5: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    scored_d5_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    traded: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(Text, default="")


class Bet(RumBase):
    __tablename__ = "rum_bets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[Optional[int]] = mapped_column(Integer, index=True, nullable=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    side: Mapped[str] = mapped_column(String(5), default="LONG")              # LONG | SHORT
    klass: Mapped[str] = mapped_column(String(32), default="")
    quantity: Mapped[int] = mapped_column(Integer, default=0)
    entry_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    entry_price: Mapped[float] = mapped_column(Float, default=0.0)
    target_price: Mapped[float] = mapped_column(Float, default=0.0)
    trail_armed: Mapped[bool] = mapped_column(Boolean, default=False)
    trail_stop: Mapped[float] = mapped_column(Float, default=0.0)
    high_water: Mapped[float] = mapped_column(Float, default=0.0)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    exit_price: Mapped[float] = mapped_column(Float, default=0.0)
    exit_reason: Mapped[str] = mapped_column(String(24), default="")          # target_trail | disaster | eod | halt | manual
    fees: Mapped[float] = mapped_column(Float, default=0.0)
    pnl: Mapped[float] = mapped_column(Float, default=0.0)                    # net of fees, USD
    status: Mapped[str] = mapped_column(String(12), default="open")           # pending | open | closed | rejected
    strategy: Mapped[str] = mapped_column(String(24), default="intraday")     # intraday | with | fade
    hold_until: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)   # ISO date of the last session held (multi-day)
    stop_price: Mapped[float] = mapped_column(Float, default=0.0)
    last_mark: Mapped[float] = mapped_column(Float, default=0.0)
    dry: Mapped[bool] = mapped_column(Boolean, default=True)
    ibkr_order_ids: Mapped[str] = mapped_column(Text, default="[]")
    note: Mapped[str] = mapped_column(Text, default="")
    hedge_of: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)   # id of the parent bet this leg hedges (strategy "hedge")
    expected_bp: Mapped[float] = mapped_column(Float, default=0.0)            # 2026-12-20 feedback loop: the edge (bp) this bet was sized on
    confidence: Mapped[float] = mapped_column(Float, default=0.0)             # classifier confidence at entry — scored against the outcome
    noise_bp: Mapped[float] = mapped_column(Float, default=0.0)               # stage 2: the name's own σ√hold in bp at entry (edge-to-noise in the review)


class Review(RumBase):
    """2026-12-20 feedback loop: one row per closed bet — what was expected, what happened, a grade (see review.py)."""
    __tablename__ = "rum_reviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bet_id: Mapped[int] = mapped_column(Integer, index=True)
    scored_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    klass: Mapped[str] = mapped_column(String(32), default="", index=True)
    strategy: Mapped[str] = mapped_column(String(24), default="")
    side: Mapped[str] = mapped_column(String(5), default="")
    symbol: Mapped[str] = mapped_column(String(16), default="")
    expected_bp: Mapped[float] = mapped_column(Float, default=0.0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    realised_bp: Mapped[float] = mapped_column(Float, default=0.0)
    pnl: Mapped[float] = mapped_column(Float, default=0.0)
    fees: Mapped[float] = mapped_column(Float, default=0.0)
    direction_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    grade: Mapped[str] = mapped_column(String(1), default="")
    brier: Mapped[float] = mapped_column(Float, default=0.0)
    exit_reason: Mapped[str] = mapped_column(String(24), default="")
    hold_min: Mapped[float] = mapped_column(Float, default=0.0)
    noise_bp: Mapped[float] = mapped_column(Float, default=0.0)               # stage 2
    edge_to_noise: Mapped[float] = mapped_column(Float, default=0.0)          # expected_bp / noise_bp (0 when unknown)


class Snapshot(RumBase):
    __tablename__ = "rum_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    nlv: Mapped[float] = mapped_column(Float, default=0.0)
    cash: Mapped[float] = mapped_column(Float, default=0.0)
    open_bets: Mapped[int] = mapped_column(Integer, default=0)
    spy: Mapped[float] = mapped_column(Float, default=0.0)
    state: Mapped[str] = mapped_column(String(16), default="ok")


class ClassStat(RumBase):
    """The impact vector per catalyst class: fitted from history, refreshed nightly from live signals."""
    __tablename__ = "rum_class_stats"
    klass: Mapped[str] = mapped_column(String(32), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, default=0)
    hit_rate_30m: Mapped[float] = mapped_column(Float, default=0.0)          # share of signals that moved ≥ +10 bp in direction by 30 min
    mean_abs_5m: Mapped[float] = mapped_column(Float, default=0.0)            # bp
    mean_abs_30m: Mapped[float] = mapped_column(Float, default=0.0)
    mean_abs_60m: Mapped[float] = mapped_column(Float, default=0.0)
    mean_signed_30m: Mapped[float] = mapped_column(Float, default=0.0)        # bp in the signal's direction (the edge)
    mean_signed_close: Mapped[float] = mapped_column(Float, default=0.0)
    half_life_min: Mapped[float] = mapped_column(Float, default=0.0)
    p_target: Mapped[float] = mapped_column(Float, default=0.0)               # share that touched +50 bp from the trigger before the close
    source: Mapped[str] = mapped_column(String(16), default="backtest")       # backtest | live | prior
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class State(RumBase):
    __tablename__ = "rum_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Journal(RumBase):
    __tablename__ = "rum_journal"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)                 # start | signal | bet | exit | halt | error | change | stats
    text: Mapped[str] = mapped_column(Text, default="")
    ref_id: Mapped[int] = mapped_column(Integer, default=0)


_engine = None
_Session = None


def get_rum_engine(path: str | None = None):
    global _engine, _Session
    if _engine is None:
        if path is None:
            from src.rumor.config import get_rumor_config
            path = get_rumor_config().db_path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(f"sqlite:///{p}", echo=False, connect_args={"check_same_thread": False, "timeout": 30})
        with _engine.connect() as c:                      # WAL: the fast loop and the poller write concurrently
            c.exec_driver_sql("PRAGMA journal_mode=WAL")
        RumBase.metadata.create_all(_engine)
        _migrate(_engine)
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def _migrate(engine) -> None:
    """create_all never alters an existing table: add the columns that later versions introduced (idempotent)."""
    with engine.connect() as c:
        for table in RumBase.metadata.sorted_tables:
            have = {row[1] for row in c.exec_driver_sql(f"PRAGMA table_info({table.name})").fetchall()}
            for col in table.columns:
                if col.name not in have:
                    typ = col.type.compile(engine.dialect)
                    c.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN {col.name} {typ}")
        c.commit()


class StrategyRow(RumBase):
    """The live strategy table (seed → nightly refit → settings override), kept for the page and the journal."""
    __tablename__ = "rum_strategies"
    klass: Mapped[str] = mapped_column(String(32), primary_key=True)
    mode: Mapped[str] = mapped_column(String(8), default="off")
    entry: Mapped[str] = mapped_column(String(8), default="open")
    hold_days: Mapped[int] = mapped_column(Integer, default=5)
    stop_pct: Mapped[float] = mapped_column(Float, default=0.0)
    edge_bp: Mapped[float] = mapped_column(Float, default=0.0)
    source: Mapped[str] = mapped_column(String(16), default="seed")
    live_n: Mapped[int] = mapped_column(Integer, default=0)
    live_xs_d5: Mapped[float] = mapped_column(Float, default=0.0)      # mean excess move at d5 in the SIGNAL's direction (bp)
    live_t: Mapped[float] = mapped_column(Float, default=0.0)
    note: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


def reset_engine_for_tests(path: str) -> None:
    global _engine, _Session
    _engine = None
    _Session = None
    get_rum_engine(path)


@contextmanager
def rum_session() -> Iterator[Session]:
    get_rum_engine()
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def get_state(s: Session, key: str, default: str = "") -> str:
    row = s.get(State, key)
    return row.value if row else default


def set_state(s: Session, key: str, value) -> None:
    row = s.get(State, key)
    if row is None:
        s.add(State(key=key, value=str(value)))
    else:
        row.value, row.updated_at = str(value), datetime.utcnow()


def journal(s: Session, kind: str, text: str, ref_id: int = 0) -> None:
    s.add(Journal(kind=kind, text=text[:4000], ref_id=ref_id))


def dumps(obj) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))
