"""GET/PUT /v1/events/{id}/divisions: the divisions an event runs (ADR-0018).

An event chooses shared divisions and adds its own; one that chose none runs
the whole shared list; Other is always offered, last. Reading is public;
setting needs deejaytools.events.write on the event (its event managers, and
admins). A division the event still uses cannot be taken away.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.domain import CHOOSABLE_DIVISIONS, DIVISION_GROUPS
from tests.integration.content_helpers import insert_song, new_id

EVENT = {
    "name": "Divisions Weekend",
    "start_date": "2026-05-01",
    "end_date": "2026-05-03",
    "season_year": "2026",
}


async def _event(client: httpx.AsyncClient, admin: Any) -> str:
    res = await client.post("/v1/events", json=EVENT, headers=admin.headers)
    assert res.status_code == 201, res.text
    event_id: str = res.json()["data"]["id"]
    return event_id


async def _grant(
    client: httpx.AsyncClient, admin: Any, event_id: str, who: Any, role: str
) -> None:
    res = await client.put(
        f"/v1/events/{event_id}/staff/{who.id}/{role}", headers=admin.headers
    )
    assert res.status_code == 200, res.text


def _url(event_id: str) -> str:
    return f"/v1/events/{event_id}/divisions"


async def test_an_event_that_chose_none_runs_the_shared_list(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)

    res = await client.get(_url(event_id))

    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["chosen"] is False
    assert data["groups"] == [list(g) for g in DIVISION_GROUPS]
    assert data["shared"] == list(CHOOSABLE_DIVISIONS)
    assert data["own"] == []
    assert data["divisions"][-1] == "Other"


async def test_reading_is_public_and_an_unknown_event_is_404(
    client: httpx.AsyncClient,
) -> None:
    res = await client.get(_url("no-such-event"))
    assert res.status_code == 404


async def test_the_event_manager_chooses_shared_and_adds_own(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    event_id = await _event(client, admin)
    await _grant(client, admin, event_id, manager, "event-manager")

    res = await client.put(
        _url(event_id),
        json={
            # Sent out of order: the shared list's order wins.
            "shared": ["Showcase", "Classic", "Masters"],
            "own": [" Pro Showcase ", "Rising Star Teams"],
        },
        headers=manager.headers,
    )

    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["chosen"] is True
    assert data["groups"] == [
        ["Classic", "Showcase"],
        ["Masters"],
        ["Pro Showcase", "Rising Star Teams"],
        ["Other"],
    ]
    assert data["divisions"] == [
        "Classic",
        "Showcase",
        "Masters",
        "Pro Showcase",
        "Rising Star Teams",
        "Other",
    ]
    assert (await client.get(_url(event_id))).json()["data"] == data


async def test_both_empty_goes_back_to_the_shared_list(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    body = {"shared": ["Classic"], "own": []}
    assert (
        await client.put(_url(event_id), json=body, headers=admin.headers)
    ).status_code == 200

    res = await client.put(
        _url(event_id), json={"shared": [], "own": []}, headers=admin.headers
    )

    assert res.status_code == 200, res.text
    assert res.json()["data"]["chosen"] is False
    assert res.json()["data"]["shared"] == list(CHOOSABLE_DIVISIONS)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"shared": ["Other"], "own": []}, "Other is always offered"),
        ({"shared": ["Polka"], "own": []}, "Polka is not a shared division"),
        ({"shared": [], "own": ["classic"]}, "already a shared division"),
        ({"shared": [], "own": ["other"]}, "already a shared division"),
        ({"shared": [], "own": ["  "]}, "needs a name"),
        ({"shared": [], "own": ["Pro", "pro"]}, "listed twice"),
        ({"shared": [], "own": ["x" * 101]}, "at most 100 characters"),
    ],
)
async def test_bad_divisions_are_refused(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    body: dict[str, Any],
    message: str,
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)

    res = await client.put(_url(event_id), json=body, headers=admin.headers)

    assert res.status_code == 400, res.text
    assert message in res.json()["error"]["message"]


async def test_djs_coordinators_and_dancers_cannot_set_them(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    coordinator = await person("coordinator")
    dancer = await person("dancer")
    event_id = await _event(client, admin)
    await _grant(client, admin, event_id, dj, "dj")
    await _grant(client, admin, event_id, coordinator, "coordinator")
    body = {"shared": ["Classic"], "own": []}

    for who in (dj, coordinator, dancer):
        res = await client.put(_url(event_id), json=body, headers=who.headers)
        assert res.status_code == 403, (who, res.text)
    assert (await client.put(_url(event_id), json=body)).status_code == 401


async def test_another_events_manager_cannot_set_them(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    manager = await person("manager")
    event_a = await _event(client, admin)
    event_b = await _event(client, admin)
    await _grant(client, admin, event_a, manager, "event-manager")

    res = await client.put(
        _url(event_b), json={"shared": ["Classic"], "own": []}, headers=manager.headers
    )

    assert res.status_code == 403


async def test_a_division_in_use_cannot_be_taken_away(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
) -> None:
    admin = await person("admin", admin=True)
    dancer = await person("dancer")
    event_id = await _event(client, admin)
    song_id = await insert_song(db, dancer.id, division="Showcase")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES ($1, $2, $3, $4, 1)",
        new_id("ess"),
        event_id,
        song_id,
        dancer.id,
    )
    session_id = new_id("ses")
    await db.execute(
        "INSERT INTO sessions (id, event_id, name, checkin_opens_at,"
        " floor_trial_starts_at, floor_trial_ends_at, created_at)"
        " VALUES ($1, $2, 'Friday', 1, 2, 3, 1)",
        session_id,
        event_id,
    )
    await db.execute(
        "INSERT INTO session_divisions (id, session_id, division_name)"
        " VALUES ($1, $2, 'Masters')",
        new_id("sd"),
        session_id,
    )

    # The event ran the whole list; keeping only Classic takes away the rest.
    res = await client.put(
        _url(event_id), json={"shared": ["Classic"], "own": []}, headers=admin.headers
    )

    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert error["code"] == "DIVISION_IN_USE"
    # A session listing Masters does not hold it: only what is entered does.
    assert "Masters" not in error["message"]
    assert error["message"] == (
        "Still in use, so they can't be removed: Showcase (song submissions). "
        "Move or withdraw those entries first."
    )
    assert (await client.get(_url(event_id))).json()["data"]["chosen"] is False

    ok = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Showcase", "Masters"], "own": []},
        headers=admin.headers,
    )
    assert ok.status_code == 200, ok.text


async def test_an_own_division_in_use_cannot_be_removed(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
) -> None:
    admin = await person("admin", admin=True)
    dancer = await person("dancer")
    event_id = await _event(client, admin)
    body = {"shared": ["Classic"], "own": ["Pro Showcase"]}
    assert (
        await client.put(_url(event_id), json=body, headers=admin.headers)
    ).status_code == 200
    song_id = await insert_song(db, dancer.id, division="Other")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at, division)"
        " VALUES ($1, $2, $3, $4, 1, 'Pro Showcase')",
        new_id("ess"),
        event_id,
        song_id,
        dancer.id,
    )

    res = await client.put(
        _url(event_id), json={"shared": ["Classic"], "own": []}, headers=admin.headers
    )

    assert res.status_code == 409
    assert "Pro Showcase (song submissions)" in res.json()["error"]["message"]


async def test_deleting_the_event_removes_its_divisions(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    body = {"shared": ["Classic"], "own": ["Pro"]}
    assert (
        await client.put(_url(event_id), json=body, headers=admin.headers)
    ).status_code == 200

    res = await client.delete(f"/v1/events/{event_id}", headers=admin.headers)

    assert res.status_code == 200, res.text
    assert await db.fetchval("SELECT count(*) FROM event_divisions") == 0


async def test_migration_033_renames_not_listed_to_other(
    db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    """Rows stored before ADR-0018 read as Other, with no typed division; a
    session's division row moves with its check-ins and runs."""
    from tests.integration.conftest import ROOT

    dancer = await person("dancer")
    old = "My Division Is Not Listed"
    song_id = await insert_song(db, dancer.id, division=old)
    # The session_divisions migration 033 ran over: a priority flag, which
    # migration 040 turned into a state.
    await db.execute(
        "ALTER TABLE session_divisions"
        " ADD COLUMN is_priority BOOLEAN NOT NULL DEFAULT false"
    )
    session_id = new_id("ses")
    await db.execute(
        "INSERT INTO sessions (id, name, checkin_opens_at, floor_trial_starts_at,"
        " floor_trial_ends_at, created_at) VALUES ($1, 'S', 1, 2, 3, 1)",
        session_id,
    )
    await db.execute(
        "INSERT INTO session_divisions (id, session_id, division_name, is_priority)"
        " VALUES ($1, $2, $3, true)",
        new_id("sd"),
        session_id,
        old,
    )
    await db.execute(
        "INSERT INTO checkins (id, session_id, division_name, entity_solo_user_id,"
        " song_id, submitted_by_user_id, initial_queue, created_at)"
        " VALUES ($1, $2, $3, $4, $5, $4, 'priority', 1)",
        new_id("chk"),
        session_id,
        old,
        dancer.id,
        song_id,
    )

    await db.execute((ROOT / "migrations" / "033_event_divisions.sql").read_text())
    await db.execute(
        (ROOT / "migrations" / "040_session_division_states.sql").read_text()
    )

    assert await db.fetchval("SELECT division FROM songs") == "Other"
    assert await db.fetchval("SELECT other_division FROM songs") is None
    assert await db.fetch("SELECT division_name, state FROM session_divisions") == [
        ("Other", "priority")
    ]
    assert await db.fetchval("SELECT division_name FROM checkins") == "Other"


async def test_nextgen_is_shared_and_superstar_is_an_events_own(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    shared = (await client.get("/v1/divisions")).json()["data"]["divisions"]
    assert "NextGen" in shared
    assert "NovInt Routines" not in shared and "Superstar" not in shared

    for body, message in (
        ({"shared": ["NovInt Routines"], "own": []}, "is not a shared division"),
        ({"shared": ["Superstar"], "own": []}, "is not a shared division"),
        ({"shared": [], "own": ["nextgen"]}, "is already a shared division"),
    ):
        res = await client.put(_url(event_id), json=body, headers=admin.headers)
        assert res.status_code == 400, res.text
        assert message in res.json()["error"]["message"]

    res = await client.put(
        _url(event_id),
        json={"shared": ["NextGen"], "own": ["Superstar"]},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["shared"] == ["NextGen"]
    assert data["own"] == ["Superstar"]
    assert data["divisions"] == ["NextGen", "Superstar", "Other"]
