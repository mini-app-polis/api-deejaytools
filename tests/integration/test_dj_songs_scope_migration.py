"""Migration 026 on people already on an event's staff.

Grants made before it carry no DJ song scopes. Re-running the migration gives
each person the DJ song scopes of their roles, on the events they hold them
on, as a grant made from now on does.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg
import httpx

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "026_dj_song_lists.sql"

READ = "deejaytools.dj-songs.read"
WRITE = "deejaytools.dj-songs.write"


async def _scopes(db: asyncpg.Connection, user_id: str) -> set[tuple[str, str]]:
    rows = await db.fetch(
        "SELECT g.scope, g.resource FROM identity_explicit_grants g"
        " JOIN identity_principals p ON p.id = g.principal_id"
        " WHERE p.subject = $1 AND g.scope = ANY($2::text[])",
        user_id,
        [READ, WRITE],
    )
    return {(r["scope"], r["resource"]) for r in rows}


async def test_existing_staff_get_their_roles_dj_song_scopes(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    coordinator = await person("coord")
    dj = await person("dj")
    manager = await person("manager")
    res = await client.post(
        "/v1/events",
        json={"name": "Fling", "start_date": "2026-06-01", "end_date": "2026-06-02"},
        headers=admin.headers,
    )
    event = res.json()["data"]["id"]
    for user, role in (
        (coordinator, "coordinator"),
        (dj, "dj"),
        (manager, "event-manager"),
    ):
        res = await client.put(
            f"/v1/events/{event}/staff/{user.id}/{role}", headers=admin.headers
        )
        assert res.status_code == 200, res.text
    resource = f"event:{event}"
    # A grant made now carries them already.
    assert await _scopes(db, dj.id) == {(WRITE, resource)}
    await db.execute(
        "DELETE FROM identity_explicit_grants WHERE scope = ANY($1::text[])",
        [READ, WRITE],
    )

    await db.execute(MIGRATION.read_text())

    assert await _scopes(db, coordinator.id) == set()
    assert await _scopes(db, dj.id) == {(WRITE, resource)}
    assert await _scopes(db, manager.id) == {(READ, resource), (WRITE, resource)}
    await db.execute(MIGRATION.read_text())
    assert await _scopes(db, manager.id) == {(READ, resource), (WRITE, resource)}
