"""Migration 039 on people already on an event's staff.

Grants made before it gave each DJ the floor-trial scopes on their event,
and no one ``deejaytools.drive-folder.read``. Re-running the migration over
such grants rewrites them as a grant made from now on writes them: a DJ
loses the floor-trial scopes unless another role they hold on the same
event still carries them, and the roles the Drive folder is shared with
gain drive-folder.read. Nobody is given the Routines role.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "039_routines_staff_role.sql"

FLOOR_TRIALS = {
    "deejaytools.queue.read",
    "deejaytools.queue.manage",
    "deejaytools.runs.read",
    "deejaytools.delegation.act",
}
FOLDER = "deejaytools.drive-folder.read"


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


async def _role_scopes(db: asyncpg.Connection, role: str) -> set[str]:
    rows = await db.fetch(
        "SELECT scope FROM identity_role_scopes WHERE role_name = $1", role
    )
    return {r["scope"] for r in rows}


async def _before_039(db: asyncpg.Connection, djs: list[tuple[str, str]]) -> None:
    """The store as it was before migration 039: the DJ role carrying the
    floor trials, each DJ holding them on their event, and no one holding
    drive-folder.read on an event."""
    for scope in FLOOR_TRIALS:
        await db.execute(
            "INSERT INTO identity_role_scopes (role_name, scope)"
            " VALUES ('deejaytools-event-dj', $1) ON CONFLICT DO NOTHING",
            scope,
        )
        for user_id, event_id in djs:
            await db.execute(
                "INSERT INTO identity_explicit_grants"
                " (principal_id, scope, resource, granted_by)"
                " SELECT id, $2, $3, 'deejaytools-event-dj:admin'"
                " FROM identity_principals WHERE subject = $1"
                " ON CONFLICT (principal_id, scope, resource) DO NOTHING",
                user_id,
                scope,
                f"event:{event_id}",
            )
    await db.execute(
        "DELETE FROM identity_explicit_grants WHERE scope = $1"
        " AND resource LIKE 'event:%'",
        FOLDER,
    )


async def _held(db: asyncpg.Connection, user_id: str, event_id: str) -> set[str]:
    rows = await db.fetch(
        "SELECT g.scope FROM identity_explicit_grants g"
        " JOIN identity_principals p ON p.id = g.principal_id"
        " WHERE p.subject = $1 AND g.resource = $2",
        user_id,
        f"event:{event_id}",
    )
    return {r["scope"] for r in rows}


async def test_the_role_definitions_split_the_dj_in_two(
    db: asyncpg.Connection,
) -> None:
    assert await _role_scopes(db, "deejaytools-event-dj") == {
        "deejaytools.dj-songs.write",
        "deejaytools.fx.read",
        "deejaytools.entries.read",
        FOLDER,
    }
    assert await _role_scopes(db, "deejaytools-event-routines") == {
        *FLOOR_TRIALS,
        "deejaytools.fx.read",
        "deejaytools.entries.read",
        FOLDER,
    }
    # The event manager and the admin keep everything they had, and read
    # the Drive folder; the coordinator, who is not shared it, does not.
    manager = await _role_scopes(db, "deejaytools-event-manager")
    assert FLOOR_TRIALS | {"deejaytools.dj-songs.write", FOLDER} <= manager
    assert FLOOR_TRIALS | {FOLDER} <= await _role_scopes(db, "deejaytools-admin")
    assert FOLDER not in await _role_scopes(db, "deejaytools-event-coordinator")


async def test_existing_djs_lose_the_floor_trials_and_keep_the_music(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    dj_manager = await person("djmanager")
    dj_elsewhere = await person("djelsewhere")
    coordinator = await person("coord")
    event_a = await _event(client, admin, "A")
    event_b = await _event(client, admin, "B")
    await _grant(client, admin, event_a, dj.id, "dj")
    await _grant(client, admin, event_a, dj_manager.id, "dj")
    await _grant(client, admin, event_a, dj_manager.id, "event-manager")
    await _grant(client, admin, event_a, dj_elsewhere.id, "dj")
    await _grant(client, admin, event_b, dj_elsewhere.id, "event-manager")
    await _grant(client, admin, event_a, coordinator.id, "coordinator")
    await _before_039(db, [(dj.id, event_a), (dj_manager.id, event_a)])

    await db.execute(MIGRATION.read_text())
    # Idempotent.
    await db.execute(MIGRATION.read_text())

    # A DJ only: the floor trials go, the music side stays, the folder is
    # now read through its own scope.
    assert await _held(db, dj.id, event_a) == {
        "deejaytools.dj-songs.write",
        "deejaytools.fx.read",
        "deejaytools.entries.read",
        FOLDER,
    }
    # A DJ who is also the event manager keeps everything the manager has.
    assert FLOOR_TRIALS | {FOLDER} <= await _held(db, dj_manager.id, event_a)
    # A DJ on A who manages B: the floor trials go on A only.
    assert not FLOOR_TRIALS & await _held(db, dj_elsewhere.id, event_a)
    assert FLOOR_TRIALS | {FOLDER} <= await _held(db, dj_elsewhere.id, event_b)
    # The coordinator is not shared the folder.
    assert FOLDER not in await _held(db, coordinator.id, event_a)

    # No one is given Routines.
    assert (
        await db.fetchval(
            "SELECT count(*) FROM event_staff_grants WHERE role = 'routines'"
        )
        == 0
    )
    assert (
        await db.fetchval(
            "SELECT count(*) FROM identity_explicit_grants"
            " WHERE granted_by LIKE 'deejaytools-event-routines:%'"
        )
        == 0
    )
    assert FLOOR_TRIALS.isdisjoint(await _role_scopes(db, "deejaytools-event-dj"))

    # And the API agrees: the DJ is refused the queue on A and still reads
    # the Drive folder's link.
    res = await client.get("/v1/runs", params={"event_id": event_a}, headers=dj.headers)
    assert res.status_code == 403, res.text
    res = await client.get(f"/v1/events/{event_a}/drive-folder", headers=dj.headers)
    assert res.status_code == 200, res.text


async def test_a_dj_who_also_holds_routines_keeps_the_floor_trials(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    both = await person("both")
    event_a = await _event(client, admin, "A")
    await _grant(client, admin, event_a, both.id, "dj")
    await _grant(client, admin, event_a, both.id, "routines")
    await _before_039(db, [(both.id, event_a)])

    await db.execute(MIGRATION.read_text())

    assert FLOOR_TRIALS | {FOLDER, "deejaytools.dj-songs.write"} <= await _held(
        db, both.id, event_a
    )


async def test_the_staff_table_takes_routines_and_nothing_unknown(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    who = await person("who")
    event_a = await _event(client, admin, "A")
    await db.execute(
        "INSERT INTO event_staff_grants VALUES ($1, $2, 'routines', $3, 1)",
        event_a,
        who.id,
        admin.id,
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            "INSERT INTO event_staff_grants VALUES ($1, $2, 'floor', $3, 1)",
            event_a,
            who.id,
            admin.id,
        )
