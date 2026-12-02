from __future__ import annotations

import logging
from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    url = get_settings().database_url
    connect_args = {}
    if url.startswith("sqlite"):
        # uvicorn serves sync routes across a threadpool.
        connect_args["check_same_thread"] = False
    engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
    instrument_engine(engine)
    return engine


def instrument_engine(engine: Engine) -> None:
    """Trace ``engine``'s SQL as child spans of whatever span is current.

    ``opentelemetry-instrument`` would do this itself, but its SQLAlchemy
    instrumentation declares ``sqlalchemy < 2.1`` and auto-instrumentation
    silently skips a package outside that range, so no SQL spans reached
    SigNoz after the upgrade to 2.1. Instrumenting the engine directly skips
    that check; the cursor-execute events it hooks haven't changed. Once a
    release covers 2.1 and the auto pass instruments first, this call is a
    no-op (the instrumentor is a singleton). Without a tracer provider
    configured, the spans are no-ops.
    """
    try:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    except ImportError:  # local installs without the OTel extras
        return
    try:
        # Needs greenlet (the sqlalchemy[asyncio] extra): it patches
        # create_async_engine too, which imports sqlalchemy.ext.asyncio.
        SQLAlchemyInstrumentor().instrument(engine=engine, skip_dep_check=True)
    except Exception:  # tracing must never stop the app starting
        logger.warning("SQL tracing unavailable", exc_info=True)


def init_local_schema() -> None:
    """Create all tables directly (local mode only).

    Local SQLite skips the Alembic chain, which contains Postgres-specific
    migrations. Importing models registers them on Base.metadata.
    """
    from . import models  # noqa: F401  (registers tables on Base.metadata)

    Base.metadata.create_all(get_engine())


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Sessions as the app, scheduler and downloader use them. Tests build
    theirs here too: autoflush off means a query doesn't see rows still
    pending in the session, and a test session that autoflushed would hide
    bugs that depend on it (as it did a backfill that inserted the same
    ``video_shorts`` row twice in one commit)."""
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@lru_cache(maxsize=1)
def get_session_factory() -> sessionmaker[Session]:
    return make_session_factory(get_engine())


def get_db() -> Iterator[Session]:
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()
