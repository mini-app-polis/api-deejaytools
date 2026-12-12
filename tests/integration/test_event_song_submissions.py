"""/v1/event-song-submissions: a caller's songs entered in events."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.routers import event_song_submissions as submission_routes
from api_deejaytools.routers.events import compute_status

from .content_helpers import (
    drive_jobs,
    insert_event,
    insert_song,
    record_trash_contexts,
)

URL = "/v1/event-song-submissions"


async def _submit(client: httpx.AsyncClient, who: Any, **body: Any) -> httpx.Response:
    return await client.post(URL, json=body, headers=who.headers)


async def _partner(db: asyncpg.Connection, user_id: str, pid: str = "pat") -> str:
    await db.execute(
        "INSERT INTO partners (id, user_id, first_name, last_name, created_at,"
        " updated_at) VALUES ($1, $2, 'Pat', 'Partner', 1, 1)",
        pid,
        user_id,
    )
    return pid


async def test_submit_shape_and_copy_job(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    pid = await _partner(db, alice.id)
    event = await insert_event(db, name="Swing Fling")
    song = await insert_song(
        db,
        alice.id,
        partner_id=pid,
        division="Classic",
        season_year="2026",
        routine_name="Blue",
        processed_filename="Alice_PatPartner_Classic_2026_Blue_v03.mp3",
    )
    res = await _submit(client, alice, event_id=event, song_id=song)
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data == {
        "id": data["id"],
        "event_id": event,
        "event_name": "Swing Fling",
        "event_start_date": "2026-05-01",
        "event_status": compute_status("2026-05-01", "2026-05-03", "America/Chicago"),
        "song_id": song,
        "song_label": "Alice & Pat Partner - Classic - Blue - v03",
        "division": "Classic",
        "other_division": None,
        "round": "prelims_and_finals",
        "created_at": data["created_at"],
    }
    assert res.json()["meta"] == {"version": "v1", "count": 1, "total": 1}
    stored = await db.fetchrow(
        "SELECT division, round, submitted_by_user_id FROM event_song_submissions"
    )
    assert dict(stored) == {
        "division": None,
        "round": None,
        "submitted_by_user_id": alice.id,
    }
    assert await drive_jobs(db) == [("copy", data["id"], None, "pending")]


async def test_labels_for_managed_and_unstructured_songs(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    await db.execute(
        "INSERT INTO managed_partnerships (id, user_id, leader_first_name,"
        " leader_last_name, follower_first_name, follower_last_name, created_at,"
        " updated_at) VALUES ('mp1', $1, 'Lee', 'L', 'Fay', 'F', 1, 1)",
        alice.id,
    )
    event = await insert_event(db)
    managed = await insert_song(
        db, alice.id, managed_partnership_id="mp1", division="Showcase"
    )
    bare = await insert_song(db, alice.id)
    await db.execute("UPDATE songs SET display_name = ' Tune ' WHERE id = $1", bare)
    r1 = await _submit(client, alice, event_id=event, song_id=managed)
    r2 = await _submit(client, alice, event_id=event, song_id=bare)
    assert r1.json()["data"]["song_label"] == "Lee L & Fay F - Showcase"
    assert r2.json()["data"]["song_label"] == "Tune"
    assert r2.json()["data"]["division"] is None


async def test_not_found_and_validation(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    event = await insert_event(db)
    song = await insert_song(db, alice.id, division="Classic")

    res = await _submit(client, bob, event_id=event, song_id=song)
    assert res.status_code == 404
    assert res.json()["error"] == {"code": "NOT_FOUND", "message": "Song not found"}
    res = await _submit(client, alice, event_id="nope", song_id=song)
    assert res.status_code == 404
    assert res.json()["error"] == {"code": "NOT_FOUND", "message": "Event not found"}

    for body in (
        {"event_id": "", "song_id": song},
        {"event_id": event},
        {"event_id": event, "song_id": song, "round": "semis"},
        {"event_id": event, "song_id": song, "division": None},
    ):
        res = await client.post(URL, json=body, headers=alice.headers)
        assert res.status_code == 400, body
        assert res.json()["error"]["code"] == "VALIDATION_ERROR"

    # A division the event does not run (ADR-0018): the shared list here.
    res = await _submit(client, alice, event_id=event, song_id=song, division="classic")
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "BAD_REQUEST",
        "message": "This event doesn't run classic. Choose one of its divisions.",
    }


async def test_a_deleted_song_cannot_be_submitted(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    song = await insert_song(db, alice.id, division="Classic")
    await db.execute("UPDATE songs SET deleted_at = 1 WHERE id = $1", song)

    res = await _submit(client, alice, event_id=event, song_id=song)
    assert res.status_code == 404
    assert res.json()["error"] == {"code": "NOT_FOUND", "message": "Song not found"}
    assert (
        await db.fetchval(
            "SELECT count(*) FROM event_song_submissions WHERE song_id = $1", song
        )
        == 0
    )


async def test_duplicate_and_entity_slot(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    first = await insert_song(db, alice.id, division="Classic")
    second = await insert_song(db, alice.id, division=" Classic ")
    other_division = await insert_song(db, alice.id, division="Showcase")
    assert (
        await _submit(client, alice, event_id=event, song_id=first)
    ).status_code == 201

    dup = await _submit(client, alice, event_id=event, song_id=first)
    assert dup.status_code == 409
    assert dup.json()["error"] == {
        "code": "conflict",
        "message": "That song is already submitted to this event.",
    }
    taken = await _submit(client, alice, event_id=event, song_id=second)
    assert taken.status_code == 409
    error = taken.json()["error"]
    holder = error["details"]["submission"]
    assert error == {
        "code": "ENTITY_SLOT_TAKEN",
        "message": "This entity already has a song submitted for Classic. "
        "Remove it before adding another.",
        "details": {
            "submission": {
                "id": holder["id"],
                "song_id": first,
                "song_label": holder["song_label"],
                "can_replace": True,
            }
        },
    }
    # An override moves it into a free slot; it is stored.
    moved = await _submit(
        client, alice, event_id=event, song_id=second, division="Masters"
    )
    assert moved.status_code == 201
    assert moved.json()["data"]["division"] == "Masters"
    assert (
        await _submit(client, alice, event_id=event, song_id=other_division)
    ).status_code == 201
    assert len(await drive_jobs(db)) == 3

    blank_a = await insert_song(db, alice.id)
    blank_b = await insert_song(db, alice.id)
    assert (
        await _submit(client, alice, event_id=event, song_id=blank_a)
    ).status_code == 201
    res = await _submit(client, alice, event_id=event, song_id=blank_b)
    assert res.json()["error"]["message"] == (
        "This entity already has a song submitted for this division. "
        "Remove it before adding another."
    )


async def test_simultaneous_submissions_take_one_slot(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    songs = [await insert_song(db, alice.id, division="Classic") for _ in range(4)]

    results = await asyncio.gather(
        *(_submit(client, alice, event_id=event, song_id=s) for s in songs)
    )

    assert sorted(r.status_code for r in results) == [201, 409, 409, 409]
    assert {r.json()["error"]["code"] for r in results if r.status_code == 409} == {
        "ENTITY_SLOT_TAKEN"
    }
    assert (
        await db.fetchval(
            "SELECT count(*) FROM event_song_submissions WHERE event_id = $1", event
        )
        == 1
    )


async def test_rounds_only_for_classic_at_the_open(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    elsewhere = await insert_event(db, name="Open Practice Night")
    the_open = await insert_event(db, name="THE OPEN 2026")
    prelims = await insert_song(db, alice.id, division="Classic")
    finals = await insert_song(db, alice.id, division="Classic")
    both = await insert_song(db, alice.id, division="Classic")
    showcase = await insert_song(db, alice.id, division="Showcase")

    res = await _submit(
        client, alice, event_id=elsewhere, song_id=prelims, round="prelims_only"
    )
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "BAD_REQUEST",
        "message": "Round selection is only available for The Open",
    }
    res = await _submit(
        client, alice, event_id=the_open, song_id=showcase, round="finals_only"
    )
    assert res.json()["error"] == {
        "code": "BAD_REQUEST",
        "message": "Round selection is only available for the Classic division",
    }

    res = await _submit(
        client, alice, event_id=the_open, song_id=prelims, round="prelims_only"
    )
    assert res.status_code == 201
    assert res.json()["data"]["round"] == "prelims_only"
    res = await _submit(
        client, alice, event_id=the_open, song_id=finals, round="finals_only"
    )
    assert res.status_code == 201
    res = await _submit(client, alice, event_id=the_open, song_id=both)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ENTITY_SLOT_TAKEN"


async def test_list_own_newest_first_with_filter(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    e1 = await insert_event(db, name="One")
    e2 = await insert_event(db, name="Two")
    s1 = await insert_song(db, alice.id, division="Classic")
    s2 = await insert_song(db, alice.id, division="Classic")
    sb = await insert_song(db, bob.id, division="Classic")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at, round) VALUES"
        " ('a1', $1, $3, $5, 10, NULL), ('a2', $2, $4, $5, 20, 'finals_only'),"
        " ('b1', $1, $6, $7, 30, NULL)",
        e1,
        e2,
        s1,
        s2,
        alice.id,
        sb,
        bob.id,
    )
    res = await client.get(URL, headers=alice.headers)
    assert res.json()["meta"] == {"version": "v1", "count": 2, "total": 2}
    assert [s["id"] for s in res.json()["data"]] == ["a2", "a1"]
    assert res.json()["data"][0]["round"] == "finals_only"
    filtered = await client.get(URL, params={"event_id": e1}, headers=alice.headers)
    assert [s["id"] for s in filtered.json()["data"]] == ["a1"]
    everything = await client.get(URL, params={"event_id": ""}, headers=alice.headers)
    assert everything.json()["meta"]["count"] == 2


async def test_list_includes_shared_songs_with_can_withdraw(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    carol = await person("carol")
    pid = await _partner(db, alice.id)
    await db.execute(
        "UPDATE partners SET linked_user_id = $1 WHERE id = $2", bob.id, pid
    )
    event = await insert_event(db)
    shared = await insert_song(db, alice.id, partner_id=pid, division="Classic")
    solo = await insert_song(db, alice.id, division="Classic")
    other = await insert_song(db, carol.id, division="Classic")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES"
        " ('by-bob', $1, $2, $5, 10), ('by-alice', $1, $3, $4, 20),"
        " ('carols', $1, $6, $7, 30)",
        event,
        shared,
        solo,
        alice.id,
        bob.id,
        other,
        carol.id,
    )
    mine = await client.get(URL, headers=alice.headers)
    assert [(s["id"], s["can_withdraw"]) for s in mine.json()["data"]] == [
        ("by-alice", True),
        ("by-bob", False),
    ]
    theirs = await client.get(URL, headers=bob.headers)
    assert [(s["id"], s["can_withdraw"]) for s in theirs.json()["data"]] == [
        ("by-bob", True)
    ]
    await db.execute("UPDATE songs SET deleted_at = 1 WHERE id = $1", shared)
    after = await client.get(URL, headers=alice.headers)
    assert [s["id"] for s in after.json()["data"]] == ["by-alice"]


async def test_delete(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    event = await insert_event(db)
    song = await insert_song(db, alice.id)
    plain = await insert_song(db, alice.id, division="Showcase")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, drive_copy_file_id, created_at) VALUES"
        " ('with-copy', $1, $2, $4, 'copy-1', 1), ('no-copy', $1, $3, $4, NULL, 1)",
        event,
        song,
        plain,
        alice.id,
    )
    res = await client.delete(f"{URL}/with-copy", headers=bob.headers)
    assert res.status_code == 404
    assert res.json()["error"] == {
        "code": "NOT_FOUND",
        "message": "Event song submission not found",
    }

    res = await client.delete(f"{URL}/with-copy", headers=alice.headers)
    assert res.status_code == 204
    assert res.content == b""
    res = await client.delete(f"{URL}/no-copy", headers=alice.headers)
    assert res.status_code == 204
    assert await db.fetchval("SELECT count(*) FROM event_song_submissions") == 0
    assert await drive_jobs(db) == [("trash", None, "copy-1", "pending")]


async def test_auth_required(client: httpx.AsyncClient) -> None:
    for method, path in (
        ("GET", f"{URL}?event_id=a&event_id=b"),
        ("POST", URL),
        ("DELETE", f"{URL}/x"),
    ):
        res = await client.request(method, path, json={})
        assert res.status_code == 401, path
        assert res.json()["error"]["code"] == "UNAUTHORIZED"


# --- replacing the song in a taken slot -------------------------------------


async def _slot(db: asyncpg.Connection, event: str) -> list[tuple[str, str, str]]:
    rows = await db.fetch(
        "SELECT id, song_id, submitted_by_user_id FROM event_song_submissions"
        " WHERE event_id = $1 ORDER BY created_at",
        event,
    )
    return [(r["id"], r["song_id"], r["submitted_by_user_id"]) for r in rows]


async def test_replace_swaps_the_callers_own_submission_in_one_request(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trashed = record_trash_contexts(monkeypatch, submission_routes)
    alice = await person("alice")
    event = await insert_event(db)
    old = await insert_song(db, alice.id, division="Classic", routine_name="Old")
    new = await insert_song(db, alice.id, division="Classic", routine_name="New")
    first = await _submit(client, alice, event_id=event, song_id=old)
    assert first.status_code == 201, first.text
    old_id = first.json()["data"]["id"]
    # Its Drive copy had been made: the replacement trashes it.
    await db.execute(
        "UPDATE event_song_submissions SET drive_copy_file_id = 'copy_old'"
        " WHERE id = $1",
        old_id,
    )

    res = await _submit(client, alice, event_id=event, song_id=new, replace=True)

    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["song_id"] == new and data["id"] != old_id
    assert await _slot(db, event) == [(data["id"], new, alice.id)]
    jobs = await db.fetch("SELECT kind, file_id, submission_id FROM drive_jobs")
    assert {(j["kind"], j["file_id"]) for j in jobs if j["kind"] == "trash"} == {
        ("trash", "copy_old")
    }
    assert {j["submission_id"] for j in jobs if j["kind"] == "copy"} >= {data["id"]}
    # The trash names the submission withdrawn, not the new one.
    assert trashed == [(["copy_old"], {"submission_id": old_id, "user_id": alice.id})]


async def test_without_replace_the_slot_is_still_taken_and_named(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    old = await insert_song(db, alice.id, division="Classic", routine_name="Old")
    new = await insert_song(db, alice.id, division="Classic", routine_name="New")
    old_id = (await _submit(client, alice, event_id=event, song_id=old)).json()["data"][
        "id"
    ]

    for extra in ({}, {"replace": False}):
        res = await _submit(client, alice, event_id=event, song_id=new, **extra)
        assert res.status_code == 409, res.text
        error = res.json()["error"]
        assert error["code"] == "ENTITY_SLOT_TAKEN"
        submission = error["details"]["submission"]
        assert submission == {
            "id": old_id,
            "song_id": old,
            "song_label": submission["song_label"],
            "can_replace": True,
        }
        assert "Old" in submission["song_label"]
    assert await _slot(db, event) == [(old_id, old, alice.id)]
    # replace must be a boolean, as zod has it.
    bad = await _submit(client, alice, event_id=event, song_id=new, replace="yes")
    assert bad.status_code == 400


async def test_a_slot_held_by_a_partners_submission_is_never_replaced(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    pid = await _partner(db, alice.id)
    await db.execute(
        "UPDATE partners SET linked_user_id = $1 WHERE id = $2", bob.id, pid
    )
    event = await insert_event(db)
    # Two of alice's songs with her linked partner bob: one entity, one slot.
    held = await insert_song(db, alice.id, partner_id=pid, division="Classic")
    mine = await insert_song(db, alice.id, partner_id=pid, division="Classic")
    alices = await _submit(client, alice, event_id=event, song_id=held)
    assert alices.status_code == 201, alices.text

    res = await _submit(client, bob, event_id=event, song_id=mine, replace=True)

    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert error["code"] == "ENTITY_SLOT_TAKEN"
    assert error["details"]["submission"]["id"] == alices.json()["data"]["id"]
    assert error["details"]["submission"]["can_replace"] is False
    assert await _slot(db, event) == [(alices.json()["data"]["id"], held, alice.id)]
    # Alice, who submitted it, may.
    res = await _submit(client, alice, event_id=event, song_id=mine, replace=True)
    assert res.status_code == 201, res.text


async def test_replace_at_the_open_takes_only_the_rounds_it_overlaps(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    the_open = await insert_event(db, name="THE OPEN 2026")
    prelims = await insert_song(db, alice.id, division="Classic")
    finals = await insert_song(db, alice.id, division="Classic")
    new_finals = await insert_song(db, alice.id, division="Classic")
    both = await insert_song(db, alice.id, division="Classic")
    for song, round_ in ((prelims, "prelims_only"), (finals, "finals_only")):
        res = await _submit(
            client, alice, event_id=the_open, song_id=song, round=round_
        )
        assert res.status_code == 201, res.text

    # A finals song replaces only the finals one; prelims stays.
    res = await _submit(
        client,
        alice,
        event_id=the_open,
        song_id=new_finals,
        round="finals_only",
        replace=True,
    )
    assert res.status_code == 201, res.text
    assert {s for _, s, _ in await _slot(db, the_open)} == {prelims, new_finals}

    # Both rounds overlap both: without replace it names the oldest...
    res = await _submit(client, alice, event_id=the_open, song_id=both)
    assert res.status_code == 409
    assert res.json()["error"]["details"]["submission"]["song_id"] == prelims
    # ...and with it, both go and the one song takes both rounds.
    res = await _submit(client, alice, event_id=the_open, song_id=both, replace=True)
    assert res.status_code == 201, res.text
    assert res.json()["data"]["round"] == "prelims_and_finals"
    assert [s for _, s, _ in await _slot(db, the_open)] == [both]


async def test_two_replaces_at_once_leave_one_submission(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)
    old = await insert_song(db, alice.id, division="Classic")
    a = await insert_song(db, alice.id, division="Classic")
    b = await insert_song(db, alice.id, division="Classic")
    assert (
        await _submit(client, alice, event_id=event, song_id=old)
    ).status_code == 201

    results = await asyncio.gather(
        _submit(client, alice, event_id=event, song_id=a, replace=True),
        _submit(client, alice, event_id=event, song_id=b, replace=True),
    )

    # The slot's lock orders them: each replaced what it found, both succeed,
    # and the slot holds exactly the later one.
    assert sorted(r.status_code for r in results) == [201, 201], [
        r.text for r in results
    ]
    slot = await _slot(db, event)
    assert len(slot) == 1
    assert slot[0][1] in (a, b)
