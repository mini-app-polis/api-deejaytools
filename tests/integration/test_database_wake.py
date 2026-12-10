"""Connecting to a database that may be waking from sleep, against real Postgres.

The engine's connector (database.connect_waking, where sleeping is on) and
the boot scripts' _connect each open working connections to the test
database, retry a database that is not up yet until it answers, give up
once their deadline passes, and fail at once on an error a wait would not
fix. The unit layer (tests/unit/test_database_wake.py) covers the retry
timing with a fake clock.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest
from sqlalchemy import text

# Aliased: the ``database`` fixture (the test database's URL) takes the name.
from api_deejaytools import database as db_module
from tests.integration.conftest import load_script

apply_migrations = load_script("apply_migrations")
backfill_principals = load_script("backfill_principals")

CONNECTS: dict[str, Callable[..., Awaitable[Any]]] = {
    "engine": db_module.connect_waking,
    "apply_migrations": apply_migrations._connect,
    "backfill_principals": backfill_principals._connect,
}


@pytest.fixture(params=list(CONNECTS), ids=list(CONNECTS))
def connect(request: pytest.FixtureRequest) -> Callable[..., Awaitable[Any]]:
    return CONNECTS[request.param]


def _closed_port() -> int:
    """A local port nothing listens on, so connections to it are refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_a_database_that_is_up_connects_at_once(
    database: str, connect: Callable[..., Awaitable[Any]]
) -> None:
    conn = await connect(database)
    try:
        assert await conn.fetchval("SELECT 1") == 1
    finally:
        await conn.close()


async def test_a_database_that_comes_up_is_connected_to(
    database: str, connect: Callable[..., Awaitable[Any]]
) -> None:
    """The first two attempts are refused, as by a database still booting;
    the third reaches the real one."""
    attempts: list[str] = []
    refusals: list[BaseException] = [
        ConnectionRefusedError(111, "Connection refused"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
    ]

    async def waking(dsn: str, **kwargs: Any) -> asyncpg.Connection:
        attempts.append(dsn)
        if refusals:
            raise refusals.pop(0)
        return await asyncpg.connect(dsn, **kwargs)

    conn = await connect(database, connect=waking)
    try:
        assert await conn.fetchval("SELECT 2") == 2
    finally:
        await conn.close()
    assert attempts == [database] * 3


async def test_a_database_that_never_answers_fails_after_the_deadline(
    connect: Callable[..., Awaitable[Any]],
) -> None:
    """Nothing listens on the port, so every attempt is refused until the
    deadline, and the last refusal is raised."""
    port = _closed_port()
    started = time.monotonic()
    with pytest.raises(OSError):
        await connect(
            f"postgresql://postgres:postgres@127.0.0.1:{port}/nothing_test",
            deadline_seconds=1.0,
        )
    assert 1.0 <= time.monotonic() - started < 5.0


async def test_a_database_that_does_not_exist_fails_at_once(
    database: str, connect: Callable[..., Awaitable[Any]]
) -> None:
    """Postgres answers, so waiting would not help: no retry."""
    missing = urlunparse(urlparse(database)._replace(path="/no_such_database_test"))
    started = time.monotonic()
    with pytest.raises(asyncpg.InvalidCatalogNameError):
        await connect(missing)
    assert time.monotonic() - started < 0.5


async def test_with_sleeping_on_each_connect_goes_through_the_waking_connector(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the service sleeps, the engine opens each connection through
    connect_waking, and that connection is a working one."""
    settings = db_module.get_settings().model_copy(update={"SLEEP_WHEN_IDLE": True})
    monkeypatch.setattr(db_module, "get_settings", lambda: settings)
    calls: list[tuple[str, dict[str, Any]]] = []
    real = db_module.connect_waking

    async def recording(dsn: str, **kwargs: Any) -> Any:
        calls.append((dsn, kwargs))
        return await real(dsn, **kwargs)

    monkeypatch.setattr(db_module, "connect_waking", recording)
    engine = db_module._get_engine.__wrapped__(database)
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 2"))).scalar_one() == 2
    finally:
        await engine.dispose()

    # No pool: each of the two connections was opened afresh, in asyncpg's
    # own URL form, with asyncpg's statement cache off.
    assert calls == [(database, {"statement_cache_size": 0})] * 2
