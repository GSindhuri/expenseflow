"""Database wiring for ExpenseFlow.

Owns the single SQLAlchemy engine, a session factory, the declarative ``Base``
that all ORM models inherit from, a FastAPI ``get_db`` dependency, and
``init_db`` which creates the schema. SQLite is the PoC backend (file
``expenseflow.db``); the URL is read from the environment so it can be pointed
elsewhere (e.g. an in-memory DB in tests) without code changes.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()

# Default to the PoC's on-disk SQLite file (relative to the process CWD).
DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///expenseflow.db")

# ``check_same_thread=False`` lets a connection be used across FastAPI's
# threadpool workers; SQLAlchemy still serialises access per session.
_connect_args: dict[str, object] = (
    {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
)

engine: Engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args,
    future=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragmas(dbapi_connection: object, connection_record: object) -> None:
    """Enable WAL and foreign-key enforcement on each new SQLite connection.

    WAL improves read/write concurrency; ``foreign_keys=ON`` is required
    because SQLite ignores foreign keys unless explicitly enabled per
    connection. Skipped silently for non-SQLite backends.
    """
    if not DATABASE_URL.startswith("sqlite"):
        return
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


SessionLocal: sessionmaker[Session] = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
    future=True,
)


class Base(DeclarativeBase):
    """Declarative base shared by all ORM models."""


def get_db() -> Iterator[Session]:
    """Yield a request-scoped SQLAlchemy session, closing it afterwards.

    Intended as a FastAPI dependency: ``db: Session = Depends(get_db)``.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create all tables declared on ``Base``'s metadata.

    Imports ``app.models`` for its side effect of registering the ORM models
    against ``Base.metadata`` before issuing ``CREATE TABLE``. Safe to call
    repeatedly — existing tables are left untouched.
    """
    import app.models  # noqa: F401  (registers models on Base.metadata)

    Base.metadata.create_all(bind=engine)
