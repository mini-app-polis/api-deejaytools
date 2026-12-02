"""Migration 020 on people already on an event's staff.

Grants made before it carry no FX scopes. Re-running the migration gives
each person the FX scopes of their roles, on the events they hold them on,
as a grant made from now on does.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg
import httpx

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "020_fx_music.sql"

READ = "deejaytools.fx.read"
WRITE = "deejaytools.fx.write"


async def _event(client: httpx.AsyncClient, admin: Any, name: str) -> str:
    res = await client.post(
        "/v1/events",
        json={"name": name, "start_date": "2026-06-01", "end_date": "2026-06-02"},
        headers=admin.headers,
    )
    assert res.status_code == 201, res.text
    event_id: str = res.json()["data"]["id"]
    return event_id


async def _grant(
    client: httpx.AsyncClient, admin: Any, event_id: str, user_id: str, role: str
) -> None:
    res = await client.put(
        f"/v1/events/{event_id}/staff/{user_id}/{role}", headers=admin.headers
    )
    assert res.status_code == 200, res.text


async def _fx(db: asyncpg.Connection, user_id: str) -> set[tuple[str, str]]:
    rows = await db.fetch(
        "SELECT g.scope, g.resource FROM identity_explicit_grants g"
        " JOIN identity_principals p ON p.id = g.principal_id"
        " WHERE p.subject = $1 AND g.scope = ANY($2::text[])",
        user_id,
        [READ, WRITE],
    )
    return {(r["scope"], r["resource"]) for r in rows}


async def test_existing_staff_get_their_roles_fx_scopes(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    coordinator = await person("coord")
    manager = await person("manager")
    event = await _event(client, admin, "Fling")
    await _grant(client, admin, event, coordinator.id, "coordinator")
    await _grant(client, admin, event, manager.id, "event-manager")
    # As a grant made before the migration left them.
    await db.execute(
        "DELETE FROM identity_explicit_grants WHERE scope = ANY($1::text[])",
        [READ, WRITE],
    )

    await db.execute(MIGRATION.read_text())

    resource = f"event:{event}"
    assert await _fx(db, coordinator.id) == {(READ, resource)}
    assert await _fx(db, manager.id) == {(READ, resource), (WRITE, resource)}
    # Idempotent.
    await db.execute(MIGRATION.read_text())
    assert await _fx(db, manager.id) == {(READ, resource), (WRITE, resource)}
