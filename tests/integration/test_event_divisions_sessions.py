"""An event's divisions and its sessions (ADR-0018).

Changing an event's divisions changes its sessions with it: a division taken
from the event goes from every session of it, one added comes to every
session as standard, and one kept keeps its state and limits. A session
listing a division does not hold it on the event; song submissions,
check-ins and runs still do, with 409 DIVISION_IN_USE.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

from .content_helpers import new_id
from .queue_helpers import HOUR, dancer_pair, insert_floor_session, now_ms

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


def _url(event_id: str) -> str:
    return f"/v1/events/{event_id}/divisions"


async def _session_divisions(
    db: asyncpg.Connection, session_id: str
) -> dict[str, tuple[str, int]]:
    rows = await db.fetch(
        "SELECT division_name, state, priority_run_limit FROM session_divisions"
        " WHERE session_id = $1",
        session_id,
    )
    return {r["division_name"]: (r["state"], r["priority_run_limit"]) for r in rows}


async def test_an_event_on_the_shared_list_narrows_with_sessions_made_narrower(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    # The event runs the whole shared list; its sessions were made with fewer.
    friday = await insert_floor_session(
        db,
        event_id=event_id,
        divisions=(
            ("Classic", "priority", 2),
            ("Masters", "not_eligible", 0),
            ("Showcase", "standard", 0),
        ),
    )
    saturday = await insert_floor_session(
        db, event_id=event_id, divisions=(("Classic", "standard", 0),)
    )

    # Sessions using Masters and Showcase do not hold them on the event.
    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Juniors"], "own": []},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text

    # Kept: Classic, with its state and limit, in each session. Taken away:
    # Masters and Showcase, from the sessions too. Juniors was already run
    # (the whole list), so nothing is added.
    assert await _session_divisions(db, friday) == {"Classic": ("priority", 2)}
    assert await _session_divisions(db, saturday) == {"Classic": ("standard", 0)}

    # Adding a division adds it to every session, as standard.
    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Juniors", "Masters"], "own": ["Pro Show"]},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    for session_id, classic in ((friday, ("priority", 2)), (saturday, ("standard", 0))):
        assert await _session_divisions(db, session_id) == {
            "Classic": classic,
            "Masters": ("standard", 0),
            "Pro Show": ("standard", 0),
        }
    # Added after the divisions the session had.
    orders = await db.fetch(
        "SELECT division_name FROM session_divisions WHERE session_id = $1"
        " ORDER BY sort_order",
        friday,
    )
    assert [r["division_name"] for r in orders] == ["Classic", "Masters", "Pro Show"]

    # The sessions API shows the same.
    session = (await client.get(f"/v1/sessions/{friday}")).json()["data"]
    assert [(d["division_name"], d["state"]) for d in session["divisions"]] == [
        ("Classic", "priority"),
        ("Masters", "standard"),
        ("Pro Show", "standard"),
    ]


async def test_a_check_in_still_blocks_a_removal_and_only_it_is_named(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    dancer = await person("dancer")
    event_id = await _event(client, admin)
    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Masters"], "own": []},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    session_id = await insert_floor_session(
        db,
        event_id=event_id,
        divisions=(("Classic", "standard", 0), ("Masters", "priority", 1)),
    )
    pair = await dancer_pair(db, user_id=dancer.id)
    await db.execute(
        "INSERT INTO checkins (id, session_id, division_name, entity_pair_id,"
        " song_id, submitted_by_user_id, initial_queue, created_at)"
        " VALUES ($1, $2, 'Masters', $3, $4, $5, 'priority', 1)",
        new_id("chk"),
        session_id,
        pair["pair_id"],
        pair["song_id"],
        dancer.id,
    )

    res = await client.put(
        _url(event_id), json={"shared": ["Classic"], "own": []}, headers=admin.headers
    )

    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert error["code"] == "DIVISION_IN_USE"
    # The check-in, not the session, and no entries: nothing is entered.
    assert error["message"] == (
        "Still in use, so they can't be removed: Masters (check-ins). "
        "Move or withdraw those check-ins first."
    )
    # Nothing changed: the event and its session keep Masters.
    assert (await client.get(_url(event_id))).json()["data"]["shared"] == [
        "Classic",
        "Masters",
    ]
    assert await _session_divisions(db, session_id) == {
        "Classic": ("standard", 0),
        "Masters": ("priority", 1),
    }


async def test_sessions_of_other_events_are_left_alone(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    other = await _event(client, admin)
    elsewhere = await insert_floor_session(
        db, event_id=other, divisions=(("Masters", "priority", 3),)
    )
    loose = await insert_floor_session(db, divisions=(("Masters", "standard", 0),))

    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic"], "own": ["Pro"]},
        headers=admin.headers,
    )

    assert res.status_code == 200, res.text
    assert await _session_divisions(db, elsewhere) == {"Masters": ("priority", 3)}
    assert await _session_divisions(db, loose) == {"Masters": ("standard", 0)}


async def test_a_session_over_or_cancelled_keeps_the_divisions_it_ran(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Masters"], "own": []},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    ran = (("Classic", "priority", 1), ("Masters", "standard", 0))
    upcoming = await insert_floor_session(
        db,
        event_id=event_id,
        checkin_opens_at=now_ms() + HOUR,
        starts_at=now_ms() + 2 * HOUR,
        ends_at=now_ms() + 3 * HOUR,
        status="scheduled",
        divisions=ran,
    )
    # Over by the clock, its stored status whatever it was.
    over = await insert_floor_session(
        db,
        event_id=event_id,
        checkin_opens_at=now_ms() - 3 * HOUR,
        starts_at=now_ms() - 2 * HOUR,
        ends_at=now_ms() - HOUR,
        status="scheduled",
        divisions=ran,
    )
    cancelled = await insert_floor_session(
        db, event_id=event_id, status="cancelled", divisions=ran
    )

    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Juniors"], "own": []},
        headers=admin.headers,
    )

    assert res.status_code == 200, res.text
    # The session still to run follows: Masters goes, Juniors comes.
    assert await _session_divisions(db, upcoming) == {
        "Classic": ("priority", 1),
        "Juniors": ("standard", 0),
    }
    # The others are left as they ran: nothing added, nothing taken away.
    for session_id in (over, cancelled):
        assert await _session_divisions(db, session_id) == {
            "Classic": ("priority", 1),
            "Masters": ("standard", 0),
        }


async def test_the_sessions_cached_reads_show_the_change_at_once(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    event_id = await _event(client, admin)
    session_id = await insert_floor_session(
        db,
        event_id=event_id,
        divisions=(("Classic", "standard", 0), ("Masters", "standard", 0)),
    )

    def names(res: httpx.Response) -> list[str]:
        return [d["division_name"] for d in res.json()["data"]["divisions"]]

    # Both reads cached (5 s) before the change ...
    one = await client.get(f"/v1/sessions/{session_id}")
    assert names(one) == ["Classic", "Masters"]
    listed = await client.get(f"/v1/sessions?event_id={event_id}")
    assert [d["division_name"] for d in listed.json()["data"][0]["divisions"]] == [
        "Classic",
        "Masters",
    ]

    res = await client.put(
        _url(event_id), json={"shared": ["Classic"], "own": []}, headers=admin.headers
    )
    assert res.status_code == 200, res.text

    # ... and read again fresh after it.
    assert names(await client.get(f"/v1/sessions/{session_id}")) == ["Classic"]
    listed = await client.get(f"/v1/sessions?event_id={event_id}")
    assert [d["division_name"] for d in listed.json()["data"][0]["divisions"]] == [
        "Classic"
    ]


async def test_a_check_in_made_during_the_change_is_counted_not_a_500(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    database: str,
) -> None:
    admin = await person("admin", admin=True)
    dancer = await person("dancer")
    event_id = await _event(client, admin)
    res = await client.put(
        _url(event_id),
        json={"shared": ["Classic", "Masters"], "own": []},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    session_id = await insert_floor_session(
        db,
        event_id=event_id,
        divisions=(("Classic", "standard", 0), ("Masters", "standard", 0)),
    )
    pair = await dancer_pair(db, user_id=dancer.id)

    # A check-in under way: it holds its session's lock, as POST
    # /v1/checkins does (lock_session_for_fill), and has not inserted yet.
    checkin = await asyncpg.connect(database)
    try:
        tx = checkin.transaction()
        await tx.start()
        await checkin.execute(
            "SELECT id FROM sessions WHERE id = $1 FOR UPDATE", session_id
        )
        change = asyncio.create_task(
            client.put(
                _url(event_id),
                json={"shared": ["Classic"], "own": []},
                headers=admin.headers,
            )
        )
        # The change waits for the session before it checks what is in use.
        await asyncio.sleep(0.5)
        assert not change.done()
        await checkin.execute(
            "INSERT INTO checkins (id, session_id, division_name, entity_pair_id,"
            " song_id, submitted_by_user_id, initial_queue, created_at)"
            " VALUES ($1, $2, 'Masters', $3, $4, $5, 'non_priority', 1)",
            new_id("chk"),
            session_id,
            pair["pair_id"],
            pair["song_id"],
            dancer.id,
        )
        await tx.commit()
        res = await asyncio.wait_for(change, 10)
    finally:
        await checkin.close()

    # The check-in is counted: a 409, not a foreign-key 500.
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "DIVISION_IN_USE"
    assert await _session_divisions(db, session_id) == {
        "Classic": ("standard", 0),
        "Masters": ("standard", 0),
    }
