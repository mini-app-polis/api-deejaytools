"""An event's divisions where they are used (ADR-0018): submissions, uploads,
sessions, check-ins and the event's entry list; and Other with its typed
division.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

from . import stand_in_worker
from .content_helpers import insert_event, insert_song, new_id
from .queue_helpers import (
    HOUR,
    dancer_pair,
    insert_floor_session,
    insert_partner,
    now_ms,
)
from .test_song_uploads import MP3, FakeDrive, fake_drive  # noqa: F401 - fixture

SUBMIT_URL = "/v1/event-song-submissions"
UPLOAD_URL = "/v1/songs/upload/chunk"


async def _choose(
    client: httpx.AsyncClient,
    admin: Any,
    event_id: str,
    shared: list[str],
    own: list[str],
) -> None:
    res = await client.put(
        f"/v1/events/{event_id}/divisions",
        json={"shared": shared, "own": own},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text


async def _submit(client: httpx.AsyncClient, who: Any, **body: Any) -> httpx.Response:
    return await client.post(SUBMIT_URL, json=body, headers=who.headers)


async def _upload(client: httpx.AsyncClient, who: Any, **extra: str) -> httpx.Response:
    form = {
        "upload_id": str(uuid.uuid4()),
        "chunk_index": "0",
        "total_chunks": "1",
        "original_filename": "routine.mp3",
        "division": "Classic",
        **extra,
    }
    return await client.post(
        UPLOAD_URL, data=form, files={"chunk": ("chunk", MP3)}, headers=who.headers
    )


# --- submissions -----------------------------------------------------------------


async def test_an_event_that_chose_refuses_a_song_in_a_division_it_does_not_run(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    alice = await person("alice")
    event = await insert_event(db)
    await _choose(client, admin, event, ["Classic"], ["Pro Showcase"])
    song = await insert_song(db, alice.id, division="Showcase")

    res = await _submit(client, alice, event_id=event, song_id=song)

    assert res.status_code == 400
    assert res.json()["error"]["message"] == (
        "This event doesn't run Showcase. Choose one of its divisions."
    )
    # Entered under one of the event's own divisions instead.
    res = await _submit(
        client, alice, event_id=event, song_id=song, division="Pro Showcase"
    )
    assert res.status_code == 201, res.text
    assert res.json()["data"]["division"] == "Pro Showcase"
    assert res.json()["data"]["other_division"] is None


async def test_an_event_that_chose_none_keeps_todays_rules(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    # Not a shared division, and no override: accepted, as before.
    song = await insert_song(db, alice.id, division="Legacy Division")

    res = await _submit(client, alice, event_id=event, song_id=song)

    assert res.status_code == 201, res.text
    assert res.json()["data"]["division"] == "Legacy Division"


async def test_other_needs_its_typed_division(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    song = await insert_song(
        db, alice.id, division="Classic", routine_name="Blue", season_year="2026"
    )

    res = await _submit(client, alice, event_id=event, song_id=song, division="Other")
    assert res.status_code == 400
    assert "other_division is required" in res.json()["error"]["message"]

    res = await _submit(
        client,
        alice,
        event_id=event,
        song_id=song,
        division="Other",
        other_division=" Pro-Am Showcase ",
    )
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["division"] == "Other"
    assert data["other_division"] == "Pro-Am Showcase"
    assert "Pro-Am Showcase" in data["song_label"]
    stored = await db.fetchrow(
        "SELECT division, other_division FROM event_song_submissions"
    )
    assert dict(stored) == {"division": "Other", "other_division": "Pro-Am Showcase"}


async def test_an_other_song_enters_with_its_own_typed_division(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    song = await insert_song(db, alice.id, division="Other")
    await db.execute(
        "UPDATE songs SET other_division = 'Solo Jazz' WHERE id = $1", song
    )

    res = await _submit(client, alice, event_id=event, song_id=song)

    assert res.status_code == 201, res.text
    assert res.json()["data"]["division"] == "Other"
    assert res.json()["data"]["other_division"] == "Solo Jazz"


async def test_other_entries_with_different_typed_divisions_are_different_slots(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    first = await insert_song(db, alice.id, division="Classic")
    second = await insert_song(db, alice.id, division="Classic")
    third = await insert_song(db, alice.id, division="Classic")

    a = await _submit(
        client,
        alice,
        event_id=event,
        song_id=first,
        division="Other",
        other_division="Jazz",
    )
    b = await _submit(
        client,
        alice,
        event_id=event,
        song_id=second,
        division="Other",
        other_division="Tap",
    )
    c = await _submit(
        client,
        alice,
        event_id=event,
        song_id=third,
        division="Other",
        other_division="Jazz",
    )

    assert (a.status_code, b.status_code) == (201, 201), (a.text, b.text)
    assert c.status_code == 409
    assert c.json()["error"]["code"] == "ENTITY_SLOT_TAKEN"
    assert "Jazz" in c.json()["error"]["message"]


async def test_an_admin_moves_an_entry_into_an_events_own_division_or_other(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    alice = await person("alice")
    event = await insert_event(db)
    await _choose(client, admin, event, ["Classic"], ["Pro Showcase"])
    song = await insert_song(db, alice.id, division="Classic")
    res = await _submit(client, alice, event_id=event, song_id=song)
    assert res.status_code == 201, res.text
    submission = res.json()["data"]["id"]
    url = f"/v1/admin/event-song-submissions/{submission}"

    refused = await client.patch(
        url, json={"division": "Showcase"}, headers=admin.headers
    )
    assert refused.status_code == 400
    moved = await client.patch(
        url, json={"division": "Pro Showcase"}, headers=admin.headers
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["data"]["division"] == "Pro Showcase"
    no_typed = await client.patch(
        url, json={"division": "Other"}, headers=admin.headers
    )
    assert no_typed.status_code == 400
    other = await client.patch(
        url,
        json={"division": "Other", "other_division": "Teams Jazz"},
        headers=admin.headers,
    )
    assert other.status_code == 200, other.text
    assert other.json()["data"]["other_division"] == "Teams Jazz"


# --- uploads ---------------------------------------------------------------------


async def test_an_upload_names_a_shared_division(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    alice = await person("alice")

    res = await _upload(client, alice, division="Polka")

    assert res.status_code == 400
    assert res.json()["error"]["message"] == "Polka is not a division"


async def test_an_other_upload_is_named_and_tagged_by_its_typed_division(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
    builds_by_worker: None,
) -> None:
    alice = await person("alice")

    refused = await _upload(client, alice, division="Other")
    assert refused.status_code == 400
    assert "other_division is required" in refused.json()["error"]["message"]

    res = await _upload(
        client,
        alice,
        division="Other",
        other_division="Solo Jazz",
        partner_id=await insert_partner(db, alice.id),
    )
    assert res.status_code == 200, res.text
    song = res.json()["data"]["song"]
    assert (song["division"], song["other_division"]) == ("Other", "Solo Jazz")
    await stand_in_worker.wait_for_builds()

    # The Other folder, the typed division in the name.
    [upload] = fake_drive.uploads
    assert [division for _season, division in fake_drive.folders] == ["Other"]
    assert "_SoloJazz_" in upload["filename"]


async def test_a_staff_upload_into_an_events_own_division(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    admin = await person("admin", admin=True)
    routines = await person("routines")
    dancer = await person("dancer")
    event = await insert_event(db)
    res = await client.put(
        f"/v1/events/{event}/staff/{routines.id}/routines", headers=admin.headers
    )
    assert res.status_code == 200, res.text
    await _choose(client, admin, event, ["Classic"], ["Pro Showcase"])
    # Connects the dancer to the event, so Routines may act for them.
    connected = await insert_song(db, dancer.id, division="Classic")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES ($1, $2, $3, $4, 1)",
        new_id("sub"),
        event,
        connected,
        dancer.id,
    )
    common = {
        "on_behalf_of_user_id": dancer.id,
        "event_id": event,
        "submit_to_event": "true",
        "partner_id": await insert_partner(db, dancer.id),
    }

    refused = await _upload(client, routines, division="Showcase", **common)
    assert refused.status_code == 400
    assert "doesn't run Showcase" in refused.json()["error"]["message"]

    res = await _upload(client, routines, division="Pro Showcase", **common)
    assert res.status_code == 200, res.text
    song, submission = res.json()["data"]["song"], res.json()["data"]["submission"]
    assert (song["division"], song["other_division"]) == ("Other", "Pro Showcase")
    assert submission["division"] == "Pro Showcase"
    stored = await db.fetchval(
        "SELECT division FROM event_song_submissions WHERE id = $1", submission["id"]
    )
    assert stored == "Pro Showcase"


# --- sessions and check-ins ------------------------------------------------------


async def test_a_session_runs_only_the_events_divisions_once_it_chose(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    event = await insert_event(db, start_date="2026-05-01", end_date="2026-05-03")
    await _choose(client, admin, event, ["Classic"], ["Pro Showcase"])
    session = await insert_floor_session(db, event_id=event, divisions=())
    url = f"/v1/sessions/{session}/divisions"

    refused = await client.put(
        url,
        json={"divisions": [{"division_name": "Showcase"}]},
        headers=admin.headers,
    )
    assert refused.status_code == 400
    assert "doesn't run Showcase" in refused.json()["error"]["message"]

    res = await client.put(
        url,
        json={
            "divisions": [
                {"division_name": "Classic", "state": "priority"},
                {"division_name": "Pro Showcase"},
                # Other is a division a session runs (ADR-0018).
                {"division_name": "Other"},
            ]
        },
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    names = [d["division_name"] for d in res.json()["data"]["divisions"]]
    assert names == ["Classic", "Pro Showcase", "Other"]


async def test_an_other_check_in_shows_its_typed_division_on_the_queue(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    me = await person()
    d = await dancer_pair(db, user_id=me.id)
    await db.execute(
        "UPDATE songs SET division = 'Other', other_division = 'Solo Jazz'"
        " WHERE id = $1",
        d["song_id"],
    )
    event = await insert_event(db)
    now = now_ms()
    session = await insert_floor_session(
        db,
        event_id=event,
        status="checkin_open",
        checkin_opens_at=now - HOUR,
        starts_at=now + HOUR,
        ends_at=now + 2 * HOUR,
        divisions=(("Other", False, 0),),
    )
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES ($1, $2, $3, $4, 1)",
        new_id("sub"),
        event,
        d["song_id"],
        me.id,
    )

    res = await client.post(
        "/v1/checkins",
        json={
            "sessionId": session,
            "divisionName": "Other",
            "entityPairId": d["pair_id"],
            "songId": d["song_id"],
        },
        headers=me.headers,
    )
    assert res.status_code == 201, res.text

    waiting = await client.get(f"/v1/queue/{session}/waiting")
    [entry] = waiting.json()["data"]
    assert (entry["divisionName"], entry["otherDivision"]) == ("Other", "Solo Jazz")


# --- the event's entry list ------------------------------------------------------


async def test_the_entry_list_follows_the_events_order(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin = await person("admin", admin=True)
    alice = await person("alice")
    event = await insert_event(db)
    await _choose(client, admin, event, ["Classic", "Showcase"], ["Pro Showcase"])
    for division in ("Showcase", "Pro Showcase", "Classic", "Other"):
        song = await insert_song(db, alice.id, division=division)
        await db.execute(
            "INSERT INTO event_song_submissions (id, event_id, song_id,"
            " submitted_by_user_id, created_at) VALUES ($1, $2, $3, $4, 1)",
            new_id("sub"),
            event,
            song,
            alice.id,
        )

    res = await client.get(f"/v1/events/{event}/entities", headers=admin.headers)

    assert res.status_code == 200, res.text
    assert [d["division"] for d in res.json()["data"]] == [
        "Classic",
        "Showcase",
        "Pro Showcase",
        "Other",
    ]
