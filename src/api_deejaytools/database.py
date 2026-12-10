from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import lru_cache, partial
from typing import Any

import asyncpg
from mini_app_polis.logger import LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from . import idle
from .config import get_settings

logger = get_logger()

# Where the service sleeps when idle, its database may be asleep too. The
# request that wakes it waits this long for the database to come up, rather
# than failing on the refused connections it gives while it boots.
WAKE_DEADLINE_SECONDS = 30.0
# One attempt's own limit, so a connection that hangs while the database
# wakes is tried again rather than waited on for asyncpg's default minute.
WAKE_ATTEMPT_TIMEOUT_SECONDS = 10.0
# The wait after the first failed attempt; it doubles up to the maximum.
WAKE_FIRST_DELAY_SECONDS = 0.5
WAKE_MAX_DELAY_SECONDS = 5.0

# What a database that is not up yet raises: a refused, reset or timed-out
# connection (OSError, which TimeoutError is) or Postgres' own "starting up"
# refusal. Anything else, such as a wrong password, fails at once.
NOT_UP_YET = (OSError, asyncpg.CannotConnectNowError)


def async_url(database_url: str) -> str:
    """Point a Postgres URL at the asyncpg driver.

    The shared config holds the plain form
    (``postgresql://`` or ``postgres://``); SQLAlchemy would otherwise try
    psycopg2, which is not installed.
    """
    for prefix in ("postgresql://", "postgres://"):
        if database_url.startswith(prefix):
            return "postgresql+asyncpg://" + database_url[len(prefix) :]
    return database_url


async def connect_waking(
    dsn: str,
    *,
    connect: Callable[..., Awaitable[Any]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline_seconds: float = WAKE_DEADLINE_SECONDS,
    **connect_kwargs: Any,
) -> Any:
    """An asyncpg connection to ``dsn``, retrying while the database wakes.

    Retries only the errors in ``NOT_UP_YET``, waiting
    ``WAKE_FIRST_DELAY_SECONDS`` and doubling up to
    ``WAKE_MAX_DELAY_SECONDS``, and raises the last one once
    ``deadline_seconds`` have passed. Any other keyword arguments go to each
    attempt's connect.
    """
    # Looked up at call time, so a test that patches asyncpg.connect is seen.
    connect = connect or asyncpg.connect
    give_up_at = clock() + deadline_seconds
    delay = WAKE_FIRST_DELAY_SECONDS
    attempt = 1
    while True:
        try:
            return await connect(
                dsn, timeout=WAKE_ATTEMPT_TIMEOUT_SECONDS, **connect_kwargs
            )
        except NOT_UP_YET as exc:
            remaining = give_up_at - clock()
            if remaining <= 0:
                raise
            wait = min(delay, remaining)
            logger.warning(
                with_log_prefix(
                    LOG_WARNING,
                    f"Database not accepting connections yet (attempt {attempt},"
                    f" {type(exc).__name__}); retrying in {wait:.1f}s.",
                )
            )
            await sleep(wait)
            delay = min(delay * 2, WAKE_MAX_DELAY_SECONDS)
            attempt += 1


def _asyncpg_dsn(database_url: str) -> str:
    """The engine's URL as asyncpg's own connect takes it."""
    return async_url(database_url).replace("postgresql+asyncpg://", "postgresql://", 1)


def _pool_options(database_url: str) -> dict[str, Any]:
    if idle.enabled(get_settings()):
        # A pooled connection left open keeps Railway from sleeping the
        # service, so each request connects and closes (idle.py), and each
        # connect waits out a database that is waking from its own sleep.
        #
        # An async_creator bypasses connect_args, so asyncpg's statement
        # cache is turned off here instead. SQLAlchemy's adapter keeps its
        # own default cache on such a connection, which does no harm here:
        # NullPool closes every connection when its session ends, so no
        # cached statement outlives a schema rebuild.
        return {
            "poolclass": NullPool,
            "async_creator": partial(
                connect_waking, _asyncpg_dsn(database_url), statement_cache_size=0
            ),
        }
    return {
        "pool_pre_ping": True,
        # Each uvicorn worker has its own engine, so the database sees
        # workers x (pool_size + max_overflow) connections, plus one per
        # worker for the cache bus. Sized for 4 workers: 4 x 13 = 52
        # (docs/OPERATIONS.md, "Workers and database connections").
        "pool_size": 8,
        "max_overflow": 4,
    }


@lru_cache(maxsize=1)
def _get_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(
        async_url(database_url),
        **_pool_options(database_url),
        # No prepared-statement caches, in asyncpg or in SQLAlchemy's adapter.
        # A cached statement pins the type ids it was planned with, so a
        # schema rebuilt under a running service (what the conformance suite
        # does before every run, and what docs/CONFORMANCE.md
        # requires a target to survive) fails every later query with "cache
        # lookup failed for type". The cost is one extra round trip per
        # query, which this service's traffic does not notice. Where sleeping
        # is on, the async_creator connects instead (_pool_options).
        connect_args={"statement_cache_size": 0, "prepared_statement_cache_size": 0},
        # Keeps bound parameters out of every DBAPI exception's string form,
        # which is what a log line or a Sentry event would otherwise carry.
        hide_parameters=True,
    )


@lru_cache(maxsize=1)
def _get_sessionmaker(database_url: str) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        _get_engine(database_url), expire_on_commit=False, autoflush=False
    )


def get_engine() -> AsyncEngine:
    """The process engine, for raw statements outside a session (the rate
    limit's windows)."""
    return _get_engine(get_settings().DEEJAYTOOLS_DATABASE_URL)


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    """The process sessionmaker, for work outside a request (the scheduler)."""
    return _get_sessionmaker(get_settings().DEEJAYTOOLS_DATABASE_URL)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """Yield an async database session for a request lifecycle."""
    maker = _get_sessionmaker(get_settings().DEEJAYTOOLS_DATABASE_URL)
    async with maker() as session:
        yield session
