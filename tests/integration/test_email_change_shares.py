"""Drive access follows a person's email when it changes.

Drive shares belong to an address. When the email on a person's Clerk account
changes, ``POST /v1/auth/sync`` queues ``move_user_shares``, which shares their
event folders and song files with the new address and removes the old one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

MOVE = "move_user_shares"


async def _sync(client: httpx.AsyncClient, person: Any, email: str) -> None:
    """Sign in again with ``email`` as the account's address."""
    res = await client.post(
        "/v1/auth/sync", json={"email": email}, headers=person.headers
    )
    assert res.status_code == 200, res.text


async def _email(db: asyncpg.Connection, user_id: str) -> str:
    email: str = await db.fetchval("SELECT email FROM users WHERE id = $1", user_id)
    return email.lower()


async def _moves(db: asyncpg.Connection) -> list[tuple[str, str | None, str]]:
    rows = await db.fetch(
        "SELECT user_id, previous_email, status FROM drive_jobs"
        " WHERE kind = $1 ORDER BY created_at, ctid",
        MOVE,
    )
    return [(r["user_id"], r["previous_email"], r["status"]) for r in rows]


# --- what is queued ----------------------------------------------------------------


async def test_a_changed_email_queues_one_move_and_the_same_one_none(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    ada = await person("ada")
    old = await _email(db, ada.id)
    # The first sign-in, and the same address again (any case), move nothing.
    await _sync(client, ada, old.upper())
    assert await _moves(db) == []

    await _sync(client, ada, "ada.new@example.test")
    assert await _moves(db) == [(ada.id, old, "pending")]
    assert await _email(db, ada.id) == "ada.new@example.test"


async def test_a_refused_email_change_queues_nothing(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    ada = await person("ada")
    bob = await person("bob")
    res = await client.post(
        "/v1/auth/sync",
        json={"email": await _email(db, bob.id)},
        headers=ada.headers,
    )
    assert res.status_code == 409
    assert await _moves(db) == []
