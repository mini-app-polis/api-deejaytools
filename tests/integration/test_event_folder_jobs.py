"""The DJ's Drive folder (ADR-0012): share and unshare jobs for event staff.

Granting DJ, Routines or event manager queues sharing the event's folder with the
person; revoking their last such role, or deleting the event, queues the
unshare; an event change that moves the folder queues a re-share.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

EVENT = {
    "name": "Swing Fling",
    "start_date": "2026-05-01",
    "end_date": "2026-05-03",
    "season_year": "2026",
}
SHARE = "share_event_folder"
UNSHARE = "unshare_event_folder"


async def _event(client: httpx.AsyncClient, admin: Any, name: str = "A") -> str:
    res = await client.post(
        "/v1/events", json={**EVENT, "name": name}, headers=admin.headers
    )
    assert res.status_code == 201, res.text
    event_id: str = res.json()["data"]["id"]
    return event_id


def _url(event_id: str, user_id: str, role: str) -> str:
    return f"/v1/events/{event_id}/staff/{user_id}/{role}"


async def _grant(
    client: httpx.AsyncClient, admin: Any, event_id: str, user_id: str, role: str
) -> None:
    res = await client.put(_url(event_id, user_id, role), headers=admin.headers)
    assert res.status_code == 200, res.text


async def _revoke(
    client: httpx.AsyncClient, admin: Any, event_id: str, user_id: str, role: str
) -> None:
    res = await client.delete(_url(event_id, user_id, role), headers=admin.headers)
    assert res.status_code == 200, res.text


async def _jobs(db: asyncpg.Connection) -> list[tuple[str, str, str, str]]:
    """Every queued folder job, as (kind, event_id, user_id, status), oldest first."""
    rows = await db.fetch(
        "SELECT kind, event_id, user_id, status FROM drive_jobs"
        " ORDER BY created_at, ctid"
    )
    return [(r["kind"], r["event_id"], r["user_id"], r["status"]) for r in rows]


# --- what is queued ----------------------------------------------------------------


async def test_granting_dj_or_event_manager_queues_one_share(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    carol = await person("carol")
    event_id = await _event(client, admin)

    await _grant(client, admin, event_id, dj.id, "dj")
    assert await _jobs(db) == [(SHARE, event_id, dj.id, "pending")]
    # Granting it again, or a second folder role, shares nothing new.
    await _grant(client, admin, event_id, dj.id, "dj")
    await _grant(client, admin, event_id, dj.id, "event-manager")
    # A coordinator gets no folder.
    await _grant(client, admin, event_id, carol.id, "coordinator")
    assert await _jobs(db) == [(SHARE, event_id, dj.id, "pending")]

    manager = await person("manager")
    await _grant(client, admin, event_id, manager.id, "event-manager")
    assert (await _jobs(db))[-1] == (SHARE, event_id, manager.id, "pending")


async def test_granting_routines_queues_the_one_folder_share(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    routines = await person("routines")
    both = await person("both")
    event_id = await _event(client, admin)

    await _grant(client, admin, event_id, routines.id, "routines")
    assert await _jobs(db) == [(SHARE, event_id, routines.id, "pending")]
    # DJ and Routines on one event: one share of the one folder.
    await _grant(client, admin, event_id, both.id, "dj")
    await _grant(client, admin, event_id, both.id, "routines")
    assert await _jobs(db) == [
        (SHARE, event_id, routines.id, "pending"),
        (SHARE, event_id, both.id, "pending"),
    ]
    # Revoking one of the two keeps it; revoking the other unshares it.
    await _revoke(client, admin, event_id, both.id, "dj")
    assert len(await _jobs(db)) == 2
    await _revoke(client, admin, event_id, both.id, "routines")
    assert (await _jobs(db))[-1] == (UNSHARE, event_id, both.id, "pending")
    await _revoke(client, admin, event_id, routines.id, "routines")
    assert (await _jobs(db))[-1] == (UNSHARE, event_id, routines.id, "pending")


async def test_only_revoking_the_last_folder_role_queues_the_unshare(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    event_id = await _event(client, admin)
    await _grant(client, admin, event_id, dj.id, "dj")
    await _grant(client, admin, event_id, dj.id, "event-manager")
    await _grant(client, admin, event_id, dj.id, "coordinator")

    # One of two folder roles: they still read the folder.
    await _revoke(client, admin, event_id, dj.id, "dj")
    assert [j[0] for j in await _jobs(db)] == [SHARE]
    await _revoke(client, admin, event_id, dj.id, "event-manager")
    assert (await _jobs(db))[-1] == (UNSHARE, event_id, dj.id, "pending")
    # Revoking what is not held, or a coordinator, queues nothing more.
    await _revoke(client, admin, event_id, dj.id, "dj")
    await _revoke(client, admin, event_id, dj.id, "coordinator")
    assert [j[0] for j in await _jobs(db)] == [SHARE, UNSHARE]


async def test_an_event_change_that_moves_the_folder_queues_reshares(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    manager = await person("manager")
    carol = await person("carol")
    event_id = await _event(client, admin)
    await _grant(client, admin, event_id, dj.id, "dj")
    await _grant(client, admin, event_id, dj.id, "event-manager")
    await _grant(client, admin, event_id, manager.id, "event-manager")
    await _grant(client, admin, event_id, carol.id, "coordinator")
    before = len(await _jobs(db))

    async def patch(body: dict[str, str]) -> list[tuple[str, str, str, str]]:
        res = await client.patch(
            f"/v1/events/{event_id}", json=body, headers=admin.headers
        )
        assert res.status_code == 200, res.text
        return (await _jobs(db))[before:]

    # Not the folder: the dates, or the same name again.
    assert await patch({"end_date": "2026-05-04"}) == []
    assert await patch({"name": "A"}) == []
    # The name: one share per DJ or event manager, on the new folder.
    renamed = await patch({"name": "A Renamed"})
    assert sorted(renamed) == sorted(
        [
            (SHARE, event_id, dj.id, "pending"),
            (SHARE, event_id, manager.id, "pending"),
        ]
    )
    before += len(renamed)
    # The season moves it too.
    assert len(await patch({"season_year": "2027"})) == 2


async def test_deleting_the_event_queues_the_unshares(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    carol = await person("carol")
    event_id = await _event(client, admin)
    await _grant(client, admin, event_id, dj.id, "dj")
    await _grant(client, admin, event_id, carol.id, "coordinator")

    res = await client.delete(f"/v1/events/{event_id}", headers=admin.headers)
    assert res.status_code == 200
    assert await _jobs(db) == [
        (SHARE, event_id, dj.id, "pending"),
        (UNSHARE, event_id, dj.id, "pending"),
    ]


async def test_folder_jobs_show_in_the_drive_jobs_view(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    event_id = await _event(client, admin, "Shown")
    await _grant(client, admin, event_id, dj.id, "dj")

    res = await client.get("/v1/admin/drive-jobs", headers=admin.headers)
    (job,) = res.json()["data"]
    assert {k: job[k] for k in ("kind", "status", "event_id", "user_id")} == {
        "kind": SHARE,
        "status": "pending",
        "event_id": event_id,
        "user_id": dj.id,
    }
    assert job["event_name"] == "Shown"
    summary = await client.get("/v1/admin/drive-jobs/summary", headers=admin.headers)
    assert summary.json()["data"]["by_status"] == {"pending": 1}
