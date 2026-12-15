"""Integration fixtures: real Postgres, a stand-in Clerk, and an HTTP client on the app.

Tests run against Postgres, never SQLite (ADR-0010): the
schema relies on Postgres enums and check constraints, and the queue and job
queue on row locks. The database is built once per run the way production's
history is: by scripts/apply_migrations.py from migrations/, so the baseline
is exercised on every run (ADR-0009 point 7).

TEST_DATABASE_URL names the database. It must be local and end in _test:
the fixtures drop its public schema.
"""

from __future__ import annotations

import importlib.util
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import asyncpg
import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[2]

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/deejaytools_test",
)
TEST_ISSUER = "https://clerk.test.local"
TEST_JWKS_URL = f"{TEST_ISSUER}/.well-known/jwks.json"


def _guard(url: str) -> None:
    parsed = urlparse(url)
    if parsed.hostname not in {"localhost", "127.0.0.1"} or not parsed.path.endswith(
        "_test"
    ):
        raise RuntimeError(
            f"Refusing to run tests against {parsed.hostname}{parsed.path}: "
            "TEST_DATABASE_URL must be local and its database named *_test."
        )


_guard(TEST_DATABASE_URL)

# Settings is built at app import; set what it reads first.
os.environ["DEEJAYTOOLS_DATABASE_URL"] = TEST_DATABASE_URL
os.environ["DEEJAYTOOLS_CLERK_ISSUER"] = TEST_ISSUER
os.environ["DEEJAYTOOLS_CLERK_JWKS_URL"] = TEST_JWKS_URL
os.environ["DEEJAYTOOLS_CORS_ORIGINS"] = "http://localhost:5173"
os.environ["ENVIRONMENT"] = "test"
# Request metrics stay off even in a test that sets ENVIRONMENT=production:
# otherwise the first request there turns them on for the whole run, and the
# exit-time publish to CloudWatch fails for want of credentials.
os.environ["CLOUDWATCH_METRICS_ENABLED"] = "false"
os.environ.pop("SENTRY_DSN_APIS", None)
# Discord is off unless a test turns it on (discord_posts); set empty so a
# suite run under `doppler run` cannot point at a real webhook.
for _name in (
    "DISCORD_WEBHOOK_URL",
    "DISCORD_WEBHOOK_URL_ERRORS",
    "DISCORD_WEBHOOK_URL_ACTIVITY",
    "DEEJAYTOOLS_DISCORD_WEBHOOK_URL_ACTIVITY",
):
    os.environ[_name] = ""

from mini_app_polis.testing import RouteLedger  # noqa: E402

from api_deejaytools.main import app  # noqa: E402

# Seed rows migration 002 writes; spared by the per-test reset, as the
# conformance harness spares them (ADR-0010).
SPARED_TABLES = {"schema_migrations", "identity_roles", "identity_role_scopes"}


def load_script(name: str) -> Any:
    """Import a module from scripts/ (they are not a package)."""
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def build_schema(url: str) -> None:
    """Empty the database, then apply migrations/ with the real runner."""
    conn = await asyncpg.connect(url)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()
    runner = load_script("apply_migrations")
    assert await runner._run(url, False, set()) == 0


@pytest.fixture(scope="session")
async def database() -> AsyncIterator[str]:
    """The test database, built from migrations/ once per run."""
    await build_schema(TEST_DATABASE_URL)
    yield TEST_DATABASE_URL


@pytest.fixture
async def db(database: str) -> AsyncIterator[asyncpg.Connection]:
    """A direct connection, after emptying every table but the seed tables."""
    conn = await asyncpg.connect(database)
    tables = [
        r["tablename"]
        for r in await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        )
        if r["tablename"] not in SPARED_TABLES
    ]
    quoted = ", ".join(f'"{t}"' for t in tables)
    await conn.execute(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE")
    try:
        yield conn
    finally:
        await conn.close()


class Clerk:
    """A stand-in Clerk instance: one RSA key served as JWKS, and a token minter."""

    def __init__(self) -> None:
        self.kid = "test-key"
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key())
        self.jwks = {"keys": [{**json.loads(public), "kid": self.kid, "alg": "RS256"}]}

    def token(
        self,
        sub: str,
        *,
        iss: str = TEST_ISSUER,
        expires_in: int = 300,
        kid: str | None = None,
        key: Any = None,
        **claims: Any,
    ) -> str:
        """A session JWT for ``sub``, signed by this instance unless told otherwise."""
        now = int(time.time())
        payload = {
            "sub": sub,
            "iss": iss,
            "iat": now,
            "exp": now + expires_in,
            **claims,
        }
        return jwt.encode(
            payload,
            key or self._key,
            algorithm="RS256",
            headers={"kid": kid or self.kid},
        )


STAND_IN_CLERK = Clerk()


@pytest.fixture
def clerk() -> Iterator[Clerk]:
    """The stand-in Clerk, with its JWKS URL mocked for the test."""
    with respx.mock(assert_all_called=False) as router:
        router.get(TEST_JWKS_URL).mock(
            return_value=httpx.Response(200, json=STAND_IN_CLERK.jwks)
        )
        yield STAND_IN_CLERK


@pytest.fixture
async def client(db: asyncpg.Connection) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client on the app, over a freshly emptied database."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def bearer(token: str) -> dict[str, str]:
    """An Authorization header for ``token``."""
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def new_user_id() -> Callable[[], str]:
    """Clerk-shaped user ids, unique per call."""
    return lambda: f"user_{uuid.uuid4().hex[:24]}"


class Person:
    """A synced caller: their users.id and a ready Authorization header."""

    def __init__(self, user_id: str, token: str) -> None:
        self.id = user_id
        self.headers = bearer(token)


@pytest.fixture
def person(
    client: httpx.AsyncClient,
    clerk: Clerk,
    db: asyncpg.Connection,
    new_user_id: Callable[[], str],
) -> Callable[..., Any]:
    """Make a synced person, optionally an admin (granted in the store)."""

    async def make(name: str = "ada", *, admin: bool = False) -> Person:
        uid = new_user_id()
        token = clerk.token(uid)
        res = await client.post(
            "/v1/auth/sync",
            json={"email": f"{name}.{uid}@example.test", "firstName": name.title()},
            headers=bearer(token),
        )
        assert res.status_code == 200, res.text
        if admin:
            await db.execute(
                "INSERT INTO identity_principal_roles (principal_id, role_name) "
                "SELECT id, 'deejaytools-admin' FROM identity_principals "
                "WHERE subject = $1",
                uid,
            )
        return Person(uid, token)

    return make


@pytest.fixture(autouse=True)
def _empty_response_cache() -> None:
    """Each test starts with no cached session or queue reads."""
    from api_deejaytools.cache import response_cache

    response_cache.invalidate_prefix("")


@pytest.fixture(autouse=True)
def _fresh_drive_clients() -> None:
    """Worker threads outlive a test; drop the Drive clients they cached."""
    from api_deejaytools.services import drive

    drive.reset_drive_clients()


@pytest.fixture(autouse=True)
def _drive_as_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive files are real users' unless a test says otherwise: no test-file
    tag, and deletes go to ``_deprecated``. ENVIRONMENT is not production
    here, which would make every file a test file."""
    from api_deejaytools.services import drive

    monkeypatch.setattr(drive, "_marks_test_files", lambda: False)


@pytest.fixture(autouse=True)
async def _fresh_rate_limit_window(database: str) -> None:
    """Each test starts with empty rate-limit windows.

    Every test request comes from one client address, so a full run passes
    300 /v1 requests a minute and later tests would get 429s. The app keeps
    its windows in Postgres (ADR-0014); a layer a test builds may keep them
    in memory.
    """
    from api_deejaytools.middleware import MemoryWindows, RateLimitMiddleware

    conn = await asyncpg.connect(database)
    try:
        await conn.execute("DELETE FROM rate_limit_windows")
    finally:
        await conn.close()
    layer = app.middleware_stack
    while layer is not None:
        if isinstance(layer, RateLimitMiddleware) and isinstance(
            layer.store, MemoryWindows
        ):
            layer.store.clear()
        layer = getattr(layer, "app", None)


@pytest.fixture(autouse=True)
def _no_sqs_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's queue is never reached: a wake-up a test does not capture
    itself is sent to a client that drops it."""
    from api_deejaytools.services import worker_queue

    class Dropped:
        def send_message(self, **_kwargs: Any) -> dict[str, Any]:
            return {}

    worker_queue.reset()
    monkeypatch.setattr(worker_queue, "client_factory", lambda _settings: Dropped())


@pytest.fixture
def builds_by_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """deejaytools-worker-cog's song builds run in this process: an upload's
    wake-up has the stand-in worker (tests/integration/stand_in_worker.py)
    claim and run the build due first through ``/v1/worker/song-builds``,
    so a test can follow an upload through its build. Every other message is
    sent as usual. Drive is configured; the test's fake answers the rest."""
    from api_deejaytools.config import get_settings
    from api_deejaytools.services import drive, worker_queue

    from . import stand_in_worker

    monkeypatch.setattr(
        get_settings(), "DEEJAYTOOLS_WORKER_COG_API_KEY", stand_in_worker.KEY
    )
    monkeypatch.setattr(drive, "drive_configured", lambda: True)
    send = worker_queue.send_in_background

    def wake(message: dict[str, Any], dedup_id: str) -> None:
        if message["type"] == worker_queue.SONG_BUILD:
            stand_in_worker.start_build()
        else:
            send(message, dedup_id)

    monkeypatch.setattr(worker_queue, "send_in_background", wake)


@pytest.fixture(autouse=True)
async def _stand_in_worker() -> AsyncIterator[None]:
    """The stand-in worker starts with no Drive and its pass-through tagging,
    and the builds a test started finish before the next test empties the
    database under them."""
    from . import stand_in_worker

    stand_in_worker.reset()
    yield
    await stand_in_worker.wait_for_builds()


@pytest.fixture(autouse=True)
async def _no_discord_network(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    """Discord is never reached: any post that gets past a test's own capture
    lands here and fails the test. Notification state starts fresh."""
    from mini_app_polis import activity, discord

    from api_deejaytools.services import notifications

    leaked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        leaked.append(request)
        return httpx.Response(204)

    monkeypatch.setattr(
        discord,
        "_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    notifications.reset()
    discord.reset_cooldowns()
    yield
    from . import stand_in_worker

    await stand_in_worker.wait_for_builds()
    await activity.wait_for_deliveries()
    assert leaked == [], "a test posted to Discord"


# --- the route ledger (TEST-018) --------------------------------------------------


def pytest_configure(config: pytest.Config) -> None:
    """Every route the app registers is called by some test here; a run of
    the whole integration suite fails otherwise (mini_app_polis.testing)."""
    RouteLedger(app, suite_dir=Path(__file__).parent).register(config)
