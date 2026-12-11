"""Arena's own sqlite file (data/arena.db): NLV snapshots per contestant + the funding ledger."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from typing import Iterator

from sqlalchemy import DateTime, Float, Integer, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class ArenaBase(DeclarativeBase):
    pass


class Snapshot(ArenaBase):
    __tablename__ = "arena_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)          # YYYY-MM-DD (UTC)
    contestant: Mapped[str] = mapped_column(String(16), index=True)
    nlv: Mapped[float] = mapped_column(Float, default=0.0)
    source_ts: Mapped[str] = mapped_column(String(32), default="")    # when the source itself measured it


class Flow(ArenaBase):
    """Money moved by Rain between the accounts: kind = stake | prize | repay | adjust.
    amount > 0 = into the contestant, < 0 = out. Prizes and repayments are owed by the scoring and
    become flows only when Rain records the transfer here."""
    __tablename__ = "arena_flows"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[str] = mapped_column(String(10), index=True)
    contestant: Mapped[str] = mapped_column(String(16), index=True)
    kind: Mapped[str] = mapped_column(String(8))
    amount: Mapped[float] = mapped_column(Float)
    note: Mapped[str] = mapped_column(Text, default="")
    created: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


_engine = None
_Session = None


def get_arena_engine(path: str | None = None):
    global _engine, _Session
    if _engine is None:
        if path is None:
            from src.arena.config import get_arena_config
            path = get_arena_config().db_path
        _engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
        ArenaBase.metadata.create_all(_engine)
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def reset_engine_for_tests(path: str) -> None:
    global _engine, _Session
    _engine = None
    _Session = None
    get_arena_engine(path)


@contextmanager
def arena_session() -> Iterator[Session]:
    get_arena_engine()
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
