"""Connecting to a database that may be waking from sleep.

Where the service sleeps when idle (idle.py), its database can be asleep
too, and refuses connections for a few seconds while it boots. Three places
wait it out the same way: the engine's connector (``connect_waking`` in
database.py, up to 30 seconds, only where sleeping is on) and the two boot
scripts' ``_connect`` (up to 60 seconds). These drive each retry loop with a
fake connect, sleep and clock, so no database or real waiting is involved.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from api_deejaytools import database

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
DSN = "postgresql://u:p@h/app_test"


def _load_script(name: str) -> Any:
    """Import a module from scripts/ (they are not a package)."""
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


apply_migrations = _load_script("apply_migrations")
backfill_principals = _load_script("backfill_principals")


class _Fakes:
    """A connect that fails with each of ``failures`` in turn, then succeeds,
    and a clock that only moves when the loop sleeps."""

    def __init__(self, failures: list[BaseException]) -> None:
        self.failures = list(failures)
        self.now = 0.0
        self.sleeps: list[float] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.connection = object()

    async def connect(self, dsn: str, **kwargs: Any) -> object:
        self.calls.append((dsn, kwargs))
        if self.failures:
            raise self.failures.pop(0)
        return self.connection

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


class _Connector:
    """One of the three retrying connects, and its limits."""

    def __init__(
        self,
        fn: Callable[..., Awaitable[Any]],
        attempt_timeout: float,
        deadline: float,
    ) -> None:
        self.fn = fn
        self.attempt_timeout = attempt_timeout
        self.deadline = deadline

    async def __call__(self, fakes: _Fakes, **kwargs: Any) -> Any:
        return await self.fn(
            DSN,
            connect=fakes.connect,
            sleep=fakes.sleep,
            clock=fakes.clock,
            **kwargs,
        )


CONNECTORS = {
    "engine": _Connector(
        database.connect_waking,
        database.WAKE_ATTEMPT_TIMEOUT_SECONDS,
        database.WAKE_DEADLINE_SECONDS,
    ),
    "apply_migrations": _Connector(
        apply_migrations._connect,
        apply_migrations.CONNECT_ATTEMPT_TIMEOUT_SECONDS,
        apply_migrations.CONNECT_DEADLINE_SECONDS,
    ),
    "backfill_principals": _Connector(
        backfill_principals._connect,
        backfill_principals.CONNECT_ATTEMPT_TIMEOUT_SECONDS,
        backfill_principals.CONNECT_DEADLINE_SECONDS,
    ),
}


@pytest.fixture(params=list(CONNECTORS), ids=list(CONNECTORS))
def connector(request: pytest.FixtureRequest) -> _Connector:
    return CONNECTORS[request.param]


def test_the_limits_are_the_ones_the_service_promises() -> None:
    # The engine waits for a request; the scripts wait for a boot.
    assert CONNECTORS["engine"].deadline == 30.0
    for name in ("apply_migrations", "backfill_principals"):
        assert CONNECTORS[name].deadline == 60.0
    for c in CONNECTORS.values():
        assert c.attempt_timeout == 10.0


async def test_a_database_that_is_up_connects_on_the_first_attempt(
    connector: _Connector,
) -> None:
    fakes = _Fakes([])

    assert await connector(fakes) is fakes.connection
    assert fakes.sleeps == []
    # Each attempt carries its own limit rather than asyncpg's default minute.
    assert fakes.calls == [(DSN, {"timeout": connector.attempt_timeout})]


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(111, "Connection refused"),
        ConnectionResetError(104, "Connection reset by peer"),
        TimeoutError(),
        OSError(113, "No route to host"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
    ],
    ids=["refused", "reset", "timed-out", "os-error", "starting-up"],
)
async def test_a_waking_database_is_retried_until_it_answers(
    connector: _Connector, error: BaseException
) -> None:
    fakes = _Fakes([error, error, error])

    assert await connector(fakes) is fakes.connection
    # The wait doubles from the first delay.
    assert fakes.sleeps == [0.5, 1.0, 2.0]
    assert len(fakes.calls) == 4


async def test_the_wait_between_attempts_stops_growing_at_the_maximum(
    connector: _Connector,
) -> None:
    fakes = _Fakes([ConnectionRefusedError()] * 6)

    await connector(fakes, deadline_seconds=100.0)

    assert fakes.sleeps == [0.5, 1.0, 2.0, 4.0, 5.0, 5.0]


async def test_a_database_that_never_wakes_fails_once_the_deadline_passes(
    connector: _Connector,
) -> None:
    fakes = _Fakes([ConnectionRefusedError()] * 100)

    with pytest.raises(ConnectionRefusedError):
        await connector(fakes, deadline_seconds=4.0)

    # 0.5 + 1 + 2, then only the 0.5 left before the deadline.
    assert fakes.sleeps == [0.5, 1.0, 2.0, 0.5]
    assert fakes.now == 4.0


async def test_the_default_deadline_is_the_connectors_own(
    connector: _Connector,
) -> None:
    fakes = _Fakes([asyncpg.CannotConnectNowError("starting up")] * 1000)

    with pytest.raises(asyncpg.CannotConnectNowError):
        await connector(fakes)

    assert fakes.now == connector.deadline


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.InvalidPasswordError("password authentication failed"),
        asyncpg.InvalidCatalogNameError('database "nope" does not exist'),
        ValueError("invalid DSN"),
    ],
    ids=["wrong-password", "no-such-database", "bad-dsn"],
)
async def test_an_error_that_is_not_waking_fails_at_once(
    connector: _Connector, error: BaseException
) -> None:
    fakes = _Fakes([error])

    with pytest.raises(type(error)):
        await connector(fakes)

    assert fakes.sleeps == []
    assert len(fakes.calls) == 1


async def test_asyncpg_connect_is_the_default(
    connector: _Connector, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    async def fake_connect(dsn: str, **_: Any) -> str:
        seen.append(dsn)
        return "connection"

    monkeypatch.setattr(asyncpg, "connect", fake_connect)

    assert await connector.fn("postgresql://h/app_test") == "connection"
    assert seen == ["postgresql://h/app_test"]


async def test_the_engine_connector_passes_its_connect_arguments_on() -> None:
    fakes = _Fakes([ConnectionRefusedError()])

    await CONNECTORS["engine"](fakes, statement_cache_size=0)

    assert [kwargs for _, kwargs in fakes.calls] == [
        {"timeout": database.WAKE_ATTEMPT_TIMEOUT_SECONDS, "statement_cache_size": 0}
    ] * 2


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@h:5432/app_test?ssl=require",
        "postgres://u:p@h:5432/app_test?ssl=require",
        "postgresql+asyncpg://u:p@h:5432/app_test?ssl=require",
    ],
)
def test_the_engine_url_becomes_asyncpgs_own_form(url: str) -> None:
    assert database._asyncpg_dsn(url) == "postgresql://u:p@h:5432/app_test?ssl=require"


def test_the_sleeping_engine_connects_through_the_waking_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on = database.get_settings().model_copy(update={"SLEEP_WHEN_IDLE": True})
    monkeypatch.setattr(database, "get_settings", lambda: on)

    creator = database._pool_options("postgres://u:p@h/app_test")["async_creator"]

    assert isinstance(creator, partial)
    assert creator.func is database.connect_waking
    assert creator.args == ("postgresql://u:p@h/app_test",)
    # connect_args do not reach an async_creator, so it turns asyncpg's
    # statement cache off itself.
    assert creator.keywords == {"statement_cache_size": 0}


def test_the_pooled_engine_connects_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    off = database.get_settings().model_copy(update={"SLEEP_WHEN_IDLE": False})
    monkeypatch.setattr(database, "get_settings", lambda: off)

    assert "async_creator" not in database._pool_options("postgresql://u:p@h/db")
