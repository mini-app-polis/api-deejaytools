"""/v1/events/{id}/staff: per-event staff roles and their explicit grants (ADR-0012)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

EVENT = {"name": "Swing Fling", "start_date": "2026-05-01", "end_date": "2026-05-03"}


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
    client: httpx.AsyncClient, who: Any, event_id: str, user_id: str, role: str
) -> httpx.Response:
    return await client.put(_url(event_id, user_id, role), headers=who.headers)


async def _explicit(db: asyncpg.Connection, user_id: str) -> set[tuple[str, str]]:
    rows = await db.fetch(
        "SELECT g.scope, g.resource FROM identity_explicit_grants g"
        " JOIN identity_principals p ON p.id = g.principal_id"
        " WHERE p.subject = $1",
        user_id,
    )
    return {(r["scope"], r["resource"]) for r in rows}


async def _role_scopes(db: asyncpg.Connection, role_name: str) -> set[str]:
    rows = await db.fetch(
        "SELECT scope FROM identity_role_scopes WHERE role_name = $1", role_name
    )
    return {r["scope"] for r in rows}


async def test_admin_grants_and_lists(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    bob = await person("bob")
    event_id = await _event(client, admin)

    res = await _grant(client, admin, event_id, bob.id, "dj")
    assert res.status_code == 200, res.text
    grant = res.json()["data"]
    assert {k: grant[k] for k in ("event_id", "user_id", "role", "granted_by")} == {
        "event_id": event_id,
        "user_id": bob.id,
        "role": "dj",
        "granted_by": admin.id,
    }
    assert grant["first_name"] == "Bob"

    listed = await client.get(f"/v1/events/{event_id}/staff", headers=admin.headers)
    assert listed.status_code == 200
    assert listed.json() == {
        "data": [grant],
        "meta": {"version": "v1", "count": 1, "total": 1},
    }

    # One explicit grant per scope of the role, on this event only, never a
    # principal role.
    dj_scopes = await _role_scopes(db, "deejaytools-event-dj")
    assert dj_scopes
    assert await _explicit(db, bob.id) == {(s, f"event:{event_id}") for s in dj_scopes}
    sources = await db.fetch(
        "SELECT DISTINCT g.granted_by FROM identity_explicit_grants g"
        " JOIN identity_principals p ON p.id = g.principal_id WHERE p.subject = $1",
        bob.id,
    )
    assert [r["granted_by"] for r in sources] == [f"deejaytools-event-dj:{admin.id}"]
    roles = await db.fetch(
        "SELECT r.role_name FROM identity_principal_roles r"
        " JOIN identity_principals p ON p.id = r.principal_id WHERE p.subject = $1",
        bob.id,
    )
    assert [r["role_name"] for r in roles] == ["deejaytools-dancer"]


async def test_an_event_manager_sees_staff_emails_masked(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    bob = await person("bob")
    event_id = await _event(client, admin)
    assert (
        await _grant(client, admin, event_id, manager.id, "event-manager")
    ).status_code == 200

    granted = await _grant(client, manager, event_id, bob.id, "dj")
    assert granted.status_code == 200, granted.text
    assert "•••@" in granted.json()["data"]["email"]

    listed = await client.get(f"/v1/events/{event_id}/staff", headers=manager.headers)
    assert listed.status_code == 200
    emails = [g["email"] for g in listed.json()["data"]]
    assert emails and all("•••@" in e for e in emails)

    as_admin = await client.get(f"/v1/events/{event_id}/staff", headers=admin.headers)
    assert all("•••" not in g["email"] for g in as_admin.json()["data"])


async def test_grant_is_idempotent(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    bob = await person("bob")
    event_id = await _event(client, admin)

    first = await _grant(client, admin, event_id, bob.id, "coordinator")
    again = await _grant(client, admin, event_id, bob.id, "coordinator")
    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert (
        await db.fetchval(
            "SELECT count(*) FROM event_staff_grants WHERE user_id = $1", bob.id
        )
        == 1
    )


async def test_a_dancer_cannot_grant_or_list(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    alice = await person("alice")
    event_id = await _event(client, admin)

    res = await _grant(client, alice, event_id, alice.id, "coordinator")
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    revoke = await client.delete(
        _url(event_id, alice.id, "coordinator"), headers=alice.headers
    )
    assert revoke.status_code == 403
    listed = await client.get(f"/v1/events/{event_id}/staff", headers=alice.headers)
    assert listed.status_code == 403
    assert await db.fetchval("SELECT count(*) FROM event_staff_grants") == 0
    assert await _explicit(db, alice.id) == set()


async def test_a_grant_on_event_a_does_not_reach_event_b(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    carol = await person("carol")
    event_a = await _event(client, admin, "A")
    event_b = await _event(client, admin, "B")
    assert (
        await _grant(client, admin, event_a, manager.id, "event-manager")
    ).status_code == 200

    # The event manager's staff.write is held on A only.
    on_a = await _grant(client, manager, event_a, carol.id, "dj")
    assert on_a.status_code == 200, on_a.text
    assert on_a.json()["data"]["granted_by"] == manager.id
    on_b = await _grant(client, manager, event_b, carol.id, "dj")
    assert on_b.status_code == 403
    assert (
        await db.fetchval(
            "SELECT count(*) FROM event_staff_grants WHERE event_id = $1", event_b
        )
        == 0
    )

    # Both decisions are audited, on the event each request named.
    audited = await db.fetch(
        "SELECT resource, allowed, reason FROM identity_audit_events"
        " WHERE subject = $1 AND scope = 'deejaytools.staff.write'"
        " AND resource IN ($2, $3)",
        manager.id,
        f"event:{event_a}",
        f"event:{event_b}",
    )
    assert {(r["resource"], r["allowed"], r["reason"]) for r in audited} == {
        (f"event:{event_a}", True, "granted_by_explicit_grant"),
        (f"event:{event_b}", False, "no_matching_scope"),
    }


async def test_an_event_manager_adds_another_and_only_an_admin_removes_one(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    other = await person("other")
    event_id = await _event(client, admin)
    elsewhere = await _event(client, admin)
    await _grant(client, admin, event_id, manager.id, "event-manager")

    res = await _grant(client, manager, event_id, other.id, "event-manager")
    assert res.status_code == 200, res.text
    assert res.json()["data"]["granted_by"] == manager.id
    # The same role, on this event only.
    third = await person("third")
    assert (await _grant(client, other, event_id, third.id, "dj")).status_code == 200
    for refused in (manager, other):
        res = await _grant(client, refused, elsewhere, third.id, "event-manager")
        assert res.status_code == 403

    # Nobody puts a manager out, themselves included, but an admin.
    for caller, target in ((other, manager), (manager, other), (manager, manager)):
        res = await client.delete(
            _url(event_id, target.id, "event-manager"), headers=caller.headers
        )
        assert res.status_code == 403
    denied = await db.fetchval(
        "SELECT count(*) FROM identity_audit_events WHERE subject = $1"
        " AND resource = $2 AND NOT allowed",
        other.id,
        f"event:{event_id}/staff/{manager.id}/event-manager",
    )
    assert denied == 1
    res = await client.delete(
        _url(event_id, other.id, "event-manager"), headers=admin.headers
    )
    assert res.status_code == 200


async def test_a_dj_or_coordinator_adds_no_event_manager(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin, other = await person("admin", admin=True), await person("other")
    event_id = await _event(client, admin)
    for role in ("dj", "routines", "coordinator"):
        staff = await person(role)
        await _grant(client, admin, event_id, staff.id, role)
        res = await _grant(client, staff, event_id, other.id, "event-manager")
        assert res.status_code == 403


async def test_an_event_has_at_most_three_event_managers(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    people = [await person(f"m{n}") for n in range(5)]
    event_id = await _event(client, admin)
    for someone in people[:2]:
        await _grant(client, admin, event_id, someone.id, "event-manager")

    # Two for the last place: one gets it.
    both = await asyncio.gather(
        *(
            _grant(client, people[0], event_id, someone.id, "event-manager")
            for someone in people[2:4]
        )
    )
    assert sorted(res.status_code for res in both) == [200, 409]

    # Full for an admin too.
    res = await _grant(client, admin, event_id, people[4].id, "event-manager")
    assert (res.status_code, res.json()["error"]) == (
        409,
        {
            "code": "BAD_REQUEST",
            "message": "An event can have at most 3 event managers",
        },
    )
    # Not for another role, another event, or one who is a manager already.
    for event, someone, role in (
        (event_id, people[4], "dj"),
        (await _event(client, admin), people[4], "event-manager"),
        (event_id, people[0], "event-manager"),
    ):
        res = await _grant(client, admin, event, someone.id, role)
        assert res.status_code == 200, res.text
    count = "SELECT count(*) FROM event_staff_grants WHERE event_id = $1 AND role = $2"
    assert await db.fetchval(count, event_id, "event-manager") == 3


async def test_revoke_removes_access(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    carol = await person("carol")
    event_id = await _event(client, admin)
    await _grant(client, admin, event_id, manager.id, "event-manager")
    assert (await _grant(client, manager, event_id, carol.id, "dj")).status_code == 200

    res = await client.delete(
        _url(event_id, manager.id, "event-manager"), headers=admin.headers
    )
    assert res.status_code == 200
    assert res.json() == {
        "data": {"deleted": True},
        "meta": {"version": "v1", "count": 1, "total": 1},
    }
    assert await _explicit(db, manager.id) == set()
    assert (
        await _grant(client, manager, event_id, carol.id, "coordinator")
    ).status_code == 403

    # Idempotent: revoking again still answers 200.
    again = await client.delete(
        _url(event_id, manager.id, "event-manager"), headers=admin.headers
    )
    assert again.status_code == 200


async def test_revoke_keeps_a_scope_another_role_still_carries(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    carol = await person("carol")
    event_id = await _event(client, admin)
    resource = f"event:{event_id}"
    await _grant(client, admin, event_id, carol.id, "coordinator")
    await _grant(client, admin, event_id, carol.id, "dj")
    dj_scopes = await _role_scopes(db, "deejaytools-event-dj")
    assert "deejaytools.entries.read" in dj_scopes

    await client.delete(_url(event_id, carol.id, "coordinator"), headers=admin.headers)
    assert await _explicit(db, carol.id) == {(s, resource) for s in dj_scopes}

    await client.delete(_url(event_id, carol.id, "dj"), headers=admin.headers)
    assert await _explicit(db, carol.id) == set()


async def test_an_event_manager_grants_and_revokes_routines(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    carol = await person("carol")
    event_id = await _event(client, admin)
    resource = f"event:{event_id}"
    await _grant(client, admin, event_id, manager.id, "event-manager")

    res = await _grant(client, manager, event_id, carol.id, "routines")
    assert res.status_code == 200, res.text
    assert res.json()["data"]["role"] == "routines"
    routines = await _role_scopes(db, "deejaytools-event-routines")
    assert await _explicit(db, carol.id) == {(s, resource) for s in routines}

    # Both roles on one event: the scopes of each, written once.
    assert (await _grant(client, manager, event_id, carol.id, "dj")).status_code == 200
    dj = await _role_scopes(db, "deejaytools-event-dj")
    assert await _explicit(db, carol.id) == {(s, resource) for s in routines | dj}
    listed = await client.get(f"/v1/events/{event_id}/staff", headers=manager.headers)
    assert {(g["user_id"], g["role"]) for g in listed.json()["data"]} >= {
        (carol.id, "dj"),
        (carol.id, "routines"),
    }

    # Revoking Routines leaves the DJ's music side, and none of the floor trials.
    res = await client.delete(
        _url(event_id, carol.id, "routines"), headers=manager.headers
    )
    assert res.status_code == 200, res.text
    assert await _explicit(db, carol.id) == {(s, resource) for s in dj}
    assert "deejaytools.queue.manage" not in dj


async def test_me_lists_event_roles(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("admin", admin=True)
    carol = await person("carol")
    event_id = await _event(client, admin)

    before = (await client.get("/v1/auth/me", headers=carol.headers)).json()["data"]
    assert before["event_roles"] == []
    assert before["role"] == "user"

    await _grant(client, admin, event_id, carol.id, "dj")
    await _grant(client, admin, event_id, carol.id, "coordinator")
    await _grant(client, admin, event_id, carol.id, "routines")
    me = (await client.get("/v1/auth/me", headers=carol.headers)).json()["data"]
    assert me["event_roles"] == [
        {"event_id": event_id, "role": "coordinator"},
        {"event_id": event_id, "role": "dj"},
        {"event_id": event_id, "role": "routines"},
    ]
    # A staff role is not admin on the wire.
    assert me["role"] == "user"
    assert {k: v for k, v in me.items() if k != "event_roles"} == {
        k: v for k, v in before.items() if k != "event_roles"
    }


async def test_deleting_the_event_removes_its_grants(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    carol = await person("carol")
    event_a = await _event(client, admin, "A")
    event_b = await _event(client, admin, "B")
    await _grant(client, admin, event_a, carol.id, "dj")
    await _grant(client, admin, event_b, carol.id, "coordinator")

    res = await client.delete(f"/v1/events/{event_a}", headers=admin.headers)
    assert res.status_code == 200, res.text
    assert [
        r["event_id"]
        for r in await db.fetch(
            "SELECT event_id FROM event_staff_grants WHERE user_id = $1", carol.id
        )
    ] == [event_b]
    assert {resource for _, resource in await _explicit(db, carol.id)} == {
        f"event:{event_b}"
    }


async def test_unknown_role_event_or_user(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    carol = await person("carol")
    event_id = await _event(client, admin)

    bad_role = await _grant(client, admin, event_id, carol.id, "admin")
    assert bad_role.status_code == 400
    assert bad_role.json()["error"]["code"] == "VALIDATION_ERROR"

    no_event = await _grant(client, admin, "nope", carol.id, "dj")
    assert no_event.status_code == 404
    assert no_event.json()["error"] == {
        "code": "NOT_FOUND",
        "message": "Event not found",
    }
    assert (
        await client.get("/v1/events/nope/staff", headers=admin.headers)
    ).status_code == 404

    no_user = await _grant(client, admin, event_id, "user_nobody", "dj")
    assert no_user.status_code == 404
    assert no_user.json()["error"] == {"code": "NOT_FOUND", "message": "User not found"}
    assert await db.fetchval("SELECT count(*) FROM event_staff_grants") == 0
