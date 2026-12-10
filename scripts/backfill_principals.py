"""Make every deejaytools user a principal in the identity store.

The backfill ADR-0008 describes, moved out of migration 002
because it depends on the environment: each environment has its own Clerk
instance, so the issuer the principals belong to comes from settings
(DEEJAYTOOLS_CLERK_ISSUER, DEEJAYTOOLS_CLERK_JWKS_URL), not from a file.

For the configured issuer it:
  - writes the issuer row;
  - creates a `human` principal for every `users` row that has none
    (subject = users.id, already the Clerk `sub`);
  - grants `deejaytools-dancer` to all of them
    (granted_by = 'migration_backfill').

It never grants `deejaytools-admin`: the identity store is the only
authority for admin access, and existing grants are left as they are.
Promote and demote through PATCH /v1/admin/users/{id}/role.

Idempotent, so it runs on every deploy, after scripts/apply_migrations.py
and before the app, and picks up anyone who has a users row but no
principal yet.

Runs as the runtime role: it writes rows, not schema. Exits non-zero on any
failure, so the deploy fails visibly rather than serving people who cannot
be authorized.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg

logger = logging.getLogger("backfill_principals")

GRANTED_BY = "migration_backfill"

# A database that Railway has put to sleep, or that is restarting, refuses
# connections (or answers "the database system is starting up") for a few
# seconds while it boots. The backfill runs at boot, after the migration
# runner, and waits the same way (the runner's own copy: scripts import
# nothing from each other or from src), so it keeps trying for this long
# before it gives up and fails the deploy.
CONNECT_DEADLINE_SECONDS = 60.0
# One attempt's own limit, so a connection that hangs while the database
# wakes is tried again rather than waited on for asyncpg's default minute.
CONNECT_ATTEMPT_TIMEOUT_SECONDS = 10.0
# The wait after the first failed attempt; it doubles up to the maximum.
CONNECT_FIRST_DELAY_SECONDS = 0.5
CONNECT_MAX_DELAY_SECONDS = 5.0

# What a database that is not up yet raises: a refused, reset or timed-out
# connection (OSError, which TimeoutError is) or Postgres' own "starting up"
# refusal. Anything else, such as a wrong password, fails at once.
NOT_UP_YET = (OSError, asyncpg.CannotConnectNowError)

ISSUER_SQL = """
INSERT INTO identity_issuers (issuer, display_name, jwks_url)
VALUES ($1, 'deejaytools (Clerk)', $2)
ON CONFLICT (issuer) DO NOTHING
"""

PRINCIPALS_SQL = """
INSERT INTO identity_principals (kind, issuer, subject, display_name, email, created_at)
SELECT 'human', $1, u.id, u.email, u.email, to_timestamp(u.created_at / 1000.0)
FROM users u
ON CONFLICT (issuer, subject) DO NOTHING
"""

GRANTS_SQL = """
INSERT INTO identity_principal_roles (principal_id, role_name, granted_by)
SELECT p.id, 'deejaytools-dancer', $2
FROM users u
JOIN identity_principals p ON p.issuer = $1 AND p.subject = u.id
ON CONFLICT (principal_id, role_name) DO NOTHING
"""


def _normalize_database_url(raw_url: str) -> str:
    """Strip a SQLAlchemy driver suffix asyncpg does not accept."""
    if raw_url.startswith("postgresql+asyncpg://"):
        return raw_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    return raw_url


async def _connect(
    database_url: str,
    *,
    connect: Callable[..., Awaitable[Any]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline_seconds: float = CONNECT_DEADLINE_SECONDS,
) -> Any:
    """Connect, retrying while the database is still waking up.

    Retries only the errors in ``NOT_UP_YET``, waiting
    ``CONNECT_FIRST_DELAY_SECONDS`` and doubling up to
    ``CONNECT_MAX_DELAY_SECONDS``, and raises the last one once
    ``deadline_seconds`` have passed.
    """
    # Looked up at call time, so a test that patches asyncpg.connect is seen.
    connect = connect or asyncpg.connect
    give_up_at = clock() + deadline_seconds
    delay = CONNECT_FIRST_DELAY_SECONDS
    attempt = 1
    while True:
        try:
            return await connect(database_url, timeout=CONNECT_ATTEMPT_TIMEOUT_SECONDS)
        except NOT_UP_YET as exc:
            remaining = give_up_at - clock()
            if remaining <= 0:
                logger.error(
                    "Database still not accepting connections after %.0fs.",
                    deadline_seconds,
                )
                raise
            wait = min(delay, remaining)
            logger.warning(
                "Database not accepting connections yet (attempt %d, %s); "
                "retrying in %.1fs.",
                attempt,
                type(exc).__name__,
                wait,
            )
            await sleep(wait)
            delay = min(delay * 2, CONNECT_MAX_DELAY_SECONDS)
            attempt += 1


async def backfill(
    conn: asyncpg.Connection, issuer: str, jwks_url: str
) -> dict[str, int]:
    """Apply the backfill in one transaction. Returns rows inserted per step."""
    async with conn.transaction():
        await conn.execute(ISSUER_SQL, issuer, jwks_url)
        principals = await conn.execute(PRINCIPALS_SQL, issuer)
        grants = await conn.execute(GRANTS_SQL, issuer, GRANTED_BY)
    # asyncpg returns the command tag, e.g. "INSERT 0 12".
    return {
        "principals": int(principals.split()[-1]),
        "grants": int(grants.split()[-1]),
    }


async def _run(database_url: str, issuer: str, jwks_url: str) -> None:
    conn = await _connect(database_url)
    try:
        counts = await backfill(conn, issuer, jwks_url)
    finally:
        await conn.close()
    logger.info(
        "Backfill for %s: %d principal(s), %d grant(s) added.",
        issuer,
        counts["principals"],
        counts["grants"],
    )


def main() -> int:
    """Entry point. Reads the database and issuer from the environment."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    database_url = os.environ.get("DEEJAYTOOLS_DATABASE_URL")
    issuer = os.environ.get("DEEJAYTOOLS_CLERK_ISSUER")
    jwks_url = os.environ.get("DEEJAYTOOLS_CLERK_JWKS_URL")
    missing = [
        name
        for name, value in (
            ("DEEJAYTOOLS_DATABASE_URL", database_url),
            ("DEEJAYTOOLS_CLERK_ISSUER", issuer),
            ("DEEJAYTOOLS_CLERK_JWKS_URL", jwks_url),
        )
        if not value
    ]
    if missing:
        logger.error("Not set: %s", ", ".join(missing))
        return 2
    assert database_url and issuer and jwks_url  # noqa: S101 - narrowed above
    try:
        asyncio.run(_run(_normalize_database_url(database_url), issuer, jwks_url))
    except Exception as exc:  # pragma: no cover - error path
        logger.exception("Backfill failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
