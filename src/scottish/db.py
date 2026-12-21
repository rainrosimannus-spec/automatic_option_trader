"""Scottish Looser ledger — its OWN SQLite file (data/scottish.db) and its OWN DeclarativeBase.

Nothing here touches data/options.db or data/trades.db, and no table name here is shared with
them. The dashboard route opens this file read-only through the same helpers.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class ScotBase(DeclarativeBase):
    pass


class State(ScotBase):
    """Key/value flags: halted, paused, peak_nlv, day_start_nlv, day_start_date, request_decision ..."""
    __tablename__ = "scot_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Snapshot(ScotBase):
    __tablename__ = "scot_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    nlv: Mapped[float] = mapped_column(Float, default=0.0)
    cash: Mapped[float] = mapped_column(Float, default=0.0)
    buying_power: Mapped[float] = mapped_column(Float, default=0.0)
    maint_margin: Mapped[float] = mapped_column(Float, default=0.0)
    excess_liquidity: Mapped[float] = mapped_column(Float, default=0.0)
    unrealized: Mapped[float] = mapped_column(Float, default=0.0)
    realized_day: Mapped[float] = mapped_column(Float, default=0.0)
    positions_json: Mapped[str] = mapped_column(Text, default="[]")
    account_state: Mapped[str] = mapped_column(String(16), default="ok")   # ok | day_halt | halt | paused
    spy: Mapped[float] = mapped_column(Float, default=0.0)                 # 2026-12-10: SPY at snapshot time → "vs SPY since start"
    delta_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # 2026-12-21: book $-delta at snapshot time (NULL = not measured) → beta-matched SPY


class Decision(ScotBase):
    """One brain session: briefing in, reasoning + plan out, rail verdicts, outcome."""
    __tablename__ = "scot_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    trigger: Mapped[str] = mapped_column(String(32), default="scheduled")   # scheduled | event | manual | dry
    model: Mapped[str] = mapped_column(String(64), default="")
    served_by: Mapped[str] = mapped_column(String(64), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    briefing: Mapped[str] = mapped_column(Text, default="")        # what the trader was shown
    transcript_json: Mapped[str] = mapped_column(Text, default="[]")  # tool calls + trimmed results
    thesis: Mapped[str] = mapped_column(Text, default="")
    regime: Mapped[str] = mapped_column(String(128), default="")
    tactic: Mapped[str] = mapped_column(String(32), default="")           # 2026-12-10: which playbook tactic the plan used (scorecard key)
    plan_json: Mapped[str] = mapped_column(Text, default="{}")
    rails_json: Mapped[str] = mapped_column(Text, default="[]")    # per-order verdicts
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed|executed|partial|vetoed|no_action|error|dry
    error: Mapped[str] = mapped_column(Text, default="")
    nlv_at: Mapped[float] = mapped_column(Float, default=0.0)
    # 2026-12-20 feedback loop: the trader's own forecast for this plan (underlying, horizon, direction, range,
    # expected P&L, confidence, level_at) — scored by review.py when the horizon passes; SPY at decision time
    forecast_json: Mapped[str] = mapped_column(Text, default="{}")
    spy_at: Mapped[float] = mapped_column(Float, default=0.0)
    horizon_end: Mapped[str] = mapped_column(String(10), default="")     # ISO date the forecast is judged on
    cap_factor: Mapped[float] = mapped_column(Float, default=1.0)        # 2026-12-20 stage 1: the tactic's credibility share of the rail used for this plan
    rail_pct: Mapped[float] = mapped_column(Float, default=0.20)         # stage 3: the earned per-position rail (share of NLV) in force for this plan
    experiment_id: Mapped[int] = mapped_column(Integer, default=0)      # stage 4: the experiment this decision ran under (0 = none)
    arm: Mapped[str] = mapped_column(String(1), default="")              # "A" baseline / "B" treatment


class Review(ScotBase):
    """2026-12-20: one scored decision — what the trader predicted, what happened, what it took from it.
    Written by code (review.score) when the forecast horizon has passed; `lesson` is written by the trader
    in its next session (compulsory: the brain bounces a plan that leaves a due review without a lesson)."""
    __tablename__ = "scot_reviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[int] = mapped_column(Integer, index=True)
    scored_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    horizon_end: Mapped[str] = mapped_column(String(10), default="")
    tactic: Mapped[str] = mapped_column(String(32), default="")
    underlying: Mapped[str] = mapped_column(String(16), default="")
    level_at: Mapped[float] = mapped_column(Float, default=0.0)
    level_end: Mapped[float] = mapped_column(Float, default=0.0)
    move_pct: Mapped[float] = mapped_column(Float, default=0.0)           # level_end / level_at − 1
    path_low_pct: Mapped[float] = mapped_column(Float, default=0.0)       # worst close on the way, vs level_at
    path_high_pct: Mapped[float] = mapped_column(Float, default=0.0)
    direction: Mapped[str] = mapped_column(String(8), default="")
    direction_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    range_low: Mapped[float] = mapped_column(Float, default=0.0)
    range_high: Mapped[float] = mapped_column(Float, default=0.0)
    range_held: Mapped[bool] = mapped_column(Boolean, default=False)
    thesis_right: Mapped[bool] = mapped_column(Boolean, default=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    brier: Mapped[float] = mapped_column(Float, default=0.0)              # (confidence − thesis_right)²
    expected_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    pnl_realized: Mapped[float] = mapped_column(Float, default=0.0)
    pnl_open: Mapped[float] = mapped_column(Float, default=0.0)           # mark-to-market of lots still open at scoring
    pnl_total: Mapped[float] = mapped_column(Float, default=0.0)
    pnl_pct_nlv: Mapped[float] = mapped_column(Float, default=0.0)
    grade: Mapped[str] = mapped_column(String(2), default="")             # A right+paid · B right+unpaid · C wrong+defended · D wrong+paid for it
    source: Mapped[str] = mapped_column(String(16), default="")           # history | proxy | quote
    lesson: Mapped[str] = mapped_column(Text, default="")
    lesson_decision_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class Principle(ScotBase):
    """2026-12-20: standing rules the trader writes for itself out of its reviews ("no 1-DTE credit into a Fed
    day"), shown in every briefing until the trader retires them. Bounded (see MAX_PRINCIPLES)."""
    __tablename__ = "scot_principles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    decision_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    retired_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    retired_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    confirmations: Mapped[int] = mapped_column(Integer, default=0)       # stage 3: times a later review bore it out (the trader confirms, code promotes)
    promoted: Mapped[bool] = mapped_column(Boolean, default=False)       # ≥ PROMOTE_AFTER confirmations → part of the playbook


PROMOTE_AFTER = 3            # confirmations before a principle is promoted
PRUNE_AFTER_DAYS = 30        # an unconfirmed principle this old is retired at the Sunday review
PLAYBOOK_MAX_CHARS = 6000


class Experiment(ScotBase):
    """Stage 4: one experiment the trader proposed in a Sunday review; arms assigned and scored by code."""
    __tablename__ = "scot_experiments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    decision_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    hypothesis: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(8), default="rule")        # rule | knob
    rule: Mapped[str] = mapped_column(Text, default="")
    knob: Mapped[str] = mapped_column(String(48), default="")
    value: Mapped[float] = mapped_column(Float, default=0.0)
    min_reviews_per_arm: Mapped[int] = mapped_column(Integer, default=10)
    max_days: Mapped[int] = mapped_column(Integer, default=28)
    started: Mapped[str] = mapped_column(String(10), default="")       # ISO date the arms begin (the Monday after the review)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | adopted | rejected | inconclusive | cancelled
    concluded_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    verdict: Mapped[str] = mapped_column(Text, default="")
    stats_json: Mapped[str] = mapped_column(Text, default="{}")


class Playbook(ScotBase):
    """Stage 3: the trader's own playbook, versioned. Edited only in the Sunday self-review; read in every briefing."""
    __tablename__ = "scot_playbook"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    decision_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    text: Mapped[str] = mapped_column(Text, default="")


MAX_PRINCIPLES = 12


class Order(ScotBase):
    __tablename__ = "scot_orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[Optional[int]] = mapped_column(Integer, index=True, nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    group: Mapped[str] = mapped_column(String(32), default="")
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    sec_type: Mapped[str] = mapped_column(String(8), default="STK")   # STK | OPT
    right: Mapped[str] = mapped_column(String(1), default="")         # C | P
    strike: Mapped[float] = mapped_column(Float, default=0.0)
    expiry: Mapped[str] = mapped_column(String(8), default="")        # yyyymmdd
    action: Mapped[str] = mapped_column(String(4))                    # BUY | SELL
    quantity: Mapped[int] = mapped_column(Integer)
    intent: Mapped[str] = mapped_column(String(8), default="open")    # open | close
    limit_price: Mapped[float] = mapped_column(Float, default=0.0)
    rationale: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(16), default="brain")  # brain | rule | manual
    rail_verdict: Mapped[str] = mapped_column(Text, default="")
    worst_case: Mapped[float] = mapped_column(Float, default=0.0)
    ibkr_order_id: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="new")    # new|vetoed|submitted|filled|partial|cancelled|rejected|dry
    filled_qty: Mapped[int] = mapped_column(Integer, default=0)
    fill_price: Mapped[float] = mapped_column(Float, default=0.0)
    commission: Mapped[float] = mapped_column(Float, default=0.0)
    message: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Rule(ScotBase):
    """The trader's own exit rules, enforced by the deterministic manager every few minutes."""
    __tablename__ = "scot_rules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    contract_key: Mapped[str] = mapped_column(String(64), index=True)   # "AAPL" or "AAPL 20261219 C 250"
    kind: Mapped[str] = mapped_column(String(16))                       # stop_below | take_above | exit_at
    level: Mapped[float] = mapped_column(Float, default=0.0)            # price, or minutes-of-day for exit_at
    note: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    fired_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Journal(ScotBase):
    __tablename__ = "scot_journal"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)   # start|decision|order|fill|veto|rule|halt|alert|error
    text: Mapped[str] = mapped_column(Text, default="")
    ref_id: Mapped[int] = mapped_column(Integer, default=0)


_engine = None
_Session = None


def get_scot_engine(path: str | None = None):
    global _engine, _Session
    if _engine is None:
        if path is None:
            from src.scottish.config import get_scottish_config
            path = get_scottish_config().db_path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(f"sqlite:///{p}", echo=False, connect_args={"check_same_thread": False})
        ScotBase.metadata.create_all(_engine)
        _ensure_columns(_engine)
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def _ensure_columns(engine) -> None:
    """Additive migration: columns added to a model after the table existed are created with ALTER TABLE
    (SQLite has no create_all upgrade). 2026-12-10: Decision.tactic, Snapshot.spy. 2026-12-20: Decision.forecast_json /
    spy_at / horizon_end (new tables scot_reviews, scot_principles come from create_all)."""
    from sqlalchemy import text as _text
    with engine.begin() as conn:
        for table in ScotBase.metadata.sorted_tables:
            have = {row[1] for row in conn.execute(_text(f"PRAGMA table_info({table.name})"))}
            for col in table.columns:
                if col.name in have:
                    continue
                typ = col.type.compile(engine.dialect)
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {typ}"
                if default is not None:
                    ddl += " DEFAULT " + (repr(default) if isinstance(default, str) else str(default))
                conn.execute(_text(ddl))


def reset_engine_for_tests(path: str) -> None:
    global _engine, _Session
    _engine = None
    _Session = None
    get_scot_engine(path)


@contextmanager
def scot_session() -> Iterator[Session]:
    get_scot_engine()
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# ── State helpers ───────────────────────────────────────────────────────────────────────────
def get_state(s: Session, key: str, default: str = "") -> str:
    row = s.get(State, key)
    return row.value if row is not None else default


def set_state(s: Session, key: str, value) -> None:
    row = s.get(State, key)
    if row is None:
        s.add(State(key=key, value=str(value), updated_at=datetime.utcnow()))
    else:
        row.value = str(value)
        row.updated_at = datetime.utcnow()


def get_float(s: Session, key: str, default: float = 0.0) -> float:
    v = get_state(s, key, "")
    try:
        return float(v) if v != "" else default
    except ValueError:
        return default


def journal(s: Session, kind: str, text: str, ref_id: int = 0) -> None:
    s.add(Journal(kind=kind, text=text[:4000], ref_id=ref_id))


def active_rules(s: Session) -> list[Rule]:
    return list(s.scalars(select(Rule).where(Rule.active.is_(True)).order_by(Rule.id)).all())


def recent_decisions(s: Session, n: int = 6) -> list[Decision]:
    return list(s.scalars(select(Decision).order_by(Decision.id.desc()).limit(n)).all())


def active_principles(s: Session) -> list[Principle]:
    return list(s.scalars(select(Principle).where(Principle.active.is_(True)).order_by(Principle.id)).all())


def reviews_without_lesson(s: Session) -> list[Review]:
    return list(s.scalars(select(Review).where(Review.lesson == "").order_by(Review.id)).all())


def recent_reviews(s: Session, n: int = 8) -> list[Review]:
    return list(s.scalars(select(Review).order_by(Review.id.desc()).limit(n)).all())


def dumps(obj) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))


def current_playbook(s):
    return s.query(Playbook).order_by(Playbook.version.desc()).first()


def active_experiment(s):
    return s.query(Experiment).filter(Experiment.status == "active").order_by(Experiment.id.desc()).first()


def knob_overrides(s) -> dict:
    """Stage 4: adopted knob values live in state as knob_<name>; the session reads them over the config."""
    out = {}
    for row in s.query(State).filter(State.key.like("knob_%")).all():
        try:
            out[row.key[5:]] = float(row.value)
        except (TypeError, ValueError):
            continue
    return out
