"""A staff upload on behalf: the dancer's partners, and submitting the song.

An event's Routines staff read one dancer's partner list for the event
(``GET /v1/events/{id}/people/{user_id}/partners``) and uploads a song for
them with ``submit_to_event``, which enters it in the event in the same
request: the dancer as submitter, the Routines staff as uploader.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.routers import song_uploads as song_upload_routes

from . import stand_in_worker
from .content_helpers import insert_song, new_id, record_trash_contexts
from .queue_helpers import insert_partner
from .test_song_uploads import MP3, FakeDrive, fake_drive  # noqa: F401 - fixture

# An upload is built by the stand-in worker (conftest.builds_by_worker).
pytestmark = pytest.mark.usefixtures("builds_by_worker")

UPLOAD_URL = "/v1/songs/upload/chunk"


async def _event(client: httpx.AsyncClient, admin: Any, name: str) -> str:
    today = date.today()
    res = await client.post(
        "/v1/events",
        json={
            "name": name,
            "start_date": (today - timedelta(days=1)).isoformat(),
            "end_date": (today + timedelta(days=1)).isoformat(),
            "timezone": "UTC",
        },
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


async def _connect(
    db: asyncpg.Connection, event_id: str, user_id: str, partner_id: str
) -> str:
    """Put the dancer on the event: a Showcase song of theirs, submitted."""
    song_id = await insert_song(db, user_id, partner_id=partner_id, division="Showcase")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES ($1, $2, $3, $4, 1)",
        new_id("sub"),
        event_id,
        song_id,
        user_id,
    )
    return song_id


async def _world(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> dict[str, Any]:
    admin = await person("admin", admin=True)
    routines = await person("routines")
    dancer = await person("dancer")
    event = await _event(client, admin, "Spring Swing")
    other_event = await _event(client, admin, "Fall Swing")
    await _grant(client, admin, event, routines.id, "routines")
    partner = await insert_partner(db, dancer.id, first="Bea", last="Lead")
    team = await insert_partner(db, dancer.id, first="Crew", last="", kind="team")
    await _connect(db, event, dancer.id, partner)
    return {
        "admin": admin,
        "routines": routines,
        "dancer": dancer,
        "event": event,
        "other_event": other_event,
        "partner": partner,
        "team": team,
    }


def _url(event_id: str, user_id: str) -> str:
    return f"/v1/events/{event_id}/people/{user_id}/partners"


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


# --- the partner read ---------------------------------------------------------


async def test_the_events_staff_read_a_dancers_partners(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    w = await _world(client, person, db)
    res = await client.get(
        _url(w["event"], w["dancer"].id), headers=w["routines"].headers
    )
    assert res.status_code == 200, res.text
    # Kind partner only: the team placeholder is not on the list.
    assert [p["id"] for p in res.json()["data"]] == [w["partner"]]
    assert res.json()["data"][0]["display_name"] == "Bea Lead"


async def test_staff_see_a_partners_email_masked_and_no_linked_account(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    w = await _world(client, person, db)
    linked = await person("linked")
    await db.execute(
        "UPDATE partners SET email = $1, linked_user_id = $2 WHERE id = $3",
        "bea.lead@example.test",
        linked.id,
        w["partner"],
    )
    res = await client.get(
        _url(w["event"], w["dancer"].id), headers=w["routines"].headers
    )
    assert res.status_code == 200, res.text
    partner = res.json()["data"][0]
    assert partner["email"] == "b•••@example.test"
    assert partner["linked_user_id"] is None
    assert "bea.lead@example.test" not in res.text

    admin = await person("admin2", admin=True)
    res = await client.get(_url(w["event"], w["dancer"].id), headers=admin.headers)
    partner = res.json()["data"][0]
    assert partner["email"] == "bea.lead@example.test"
    assert partner["linked_user_id"] == linked.id


async def test_the_partner_read_is_refused_to_anyone_else(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    w = await _world(client, person, db)
    stranger = await person("stranger")
    res = await client.get(_url(w["event"], w["dancer"].id), headers=stranger.headers)
    assert res.status_code == 403
    # The Routines grant is on this event, not the other one.
    res = await client.get(
        _url(w["other_event"], w["dancer"].id), headers=w["routines"].headers
    )
    assert res.status_code == 403


async def test_a_dancer_not_at_the_event_is_not_found(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    w = await _world(client, person, db)
    elsewhere = await person("elsewhere")
    await insert_partner(db, elsewhere.id)
    res = await client.get(
        _url(w["event"], elsewhere.id), headers=w["routines"].headers
    )
    assert res.status_code == 404
    assert res.json()["error"]["message"] == "Person not found at this event"


# --- upload and submit --------------------------------------------------------


async def test_an_upload_on_behalf_is_submitted_to_the_event(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _world(client, person, db)
    res = await _upload(
        client,
        w["routines"],
        on_behalf_of_user_id=w["dancer"].id,
        event_id=w["event"],
        partner_id=w["partner"],
        submit_to_event="true",
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    song, submission = data["song"], data["submission"]
    assert song["user_id"] == w["dancer"].id
    assert song["partner_id"] == w["partner"]
    assert submission["event_id"] == w["event"]
    assert submission["song_id"] == song["id"]
    assert submission["division"] == "Classic"
    assert submission["round"] == "prelims_and_finals"

    row = await db.fetchrow(
        "SELECT submitted_by_user_id, division, round FROM event_song_submissions "
        "WHERE id = $1",
        submission["id"],
    )
    assert dict(row) == {
        "submitted_by_user_id": w["dancer"].id,
        "division": None,
        "round": None,
    }
    uploader = await db.fetchval(
        "SELECT uploaded_by_user_id FROM song_uploads WHERE song_id = $1",
        song["id"],
    )
    await stand_in_worker.wait_for_builds()
    assert uploader == w["routines"].id
    # The build queued the copy with the commit that recorded the file.
    jobs = await db.fetch(
        "SELECT kind, submission_id FROM drive_jobs WHERE kind = 'copy'"
    )
    assert [(j["kind"], j["submission_id"]) for j in jobs] == [
        ("copy", submission["id"])
    ]


async def test_a_taken_slot_is_409_and_nothing_is_saved(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _world(client, person, db)
    first = await _upload(
        client,
        w["routines"],
        on_behalf_of_user_id=w["dancer"].id,
        event_id=w["event"],
        partner_id=w["partner"],
        submit_to_event="true",
    )
    assert first.status_code == 200, first.text
    await stand_in_worker.wait_for_builds()
    songs = await db.fetchval("SELECT count(*) FROM songs")
    submissions = await db.fetchval("SELECT count(*) FROM event_song_submissions")

    again = await _upload(
        client,
        w["routines"],
        on_behalf_of_user_id=w["dancer"].id,
        event_id=w["event"],
        partner_id=w["partner"],
        submit_to_event="true",
    )
    assert again.status_code == 409
    error = again.json()["error"]
    assert {k: error[k] for k in ("code", "message")} == {
        "code": "ENTITY_SLOT_TAKEN",
        "message": (
            "This entity already has a song submitted for Classic. "
            "Remove it before adding another."
        ),
    }
    # The dancer submitted it (the staff upload was on their behalf).
    assert (
        error["details"]["submission"]["id"]
        == (first.json()["data"]["submission"]["id"])
    )
    assert error["details"]["submission"]["can_replace"] is True
    assert await db.fetchval("SELECT count(*) FROM songs") == songs
    assert (
        await db.fetchval("SELECT count(*) FROM event_song_submissions") == submissions
    )


async def test_replace_true_swaps_the_dancers_submission_in_one_upload(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trashed = record_trash_contexts(monkeypatch, song_upload_routes)
    w = await _world(client, person, db)
    common = {
        "on_behalf_of_user_id": w["dancer"].id,
        "event_id": w["event"],
        "partner_id": w["partner"],
        "submit_to_event": "true",
    }
    first = await _upload(client, w["routines"], **common)
    assert first.status_code == 200, first.text
    await stand_in_worker.wait_for_builds()
    old_id = first.json()["data"]["submission"]["id"]

    refused = await _upload(client, w["routines"], replace="maybe", **common)
    assert refused.status_code == 400
    assert refused.json()["error"]["message"] == "replace must be true or false"

    await db.execute(
        "UPDATE event_song_submissions SET drive_copy_file_id = 'copy_old'"
        " WHERE id = $1",
        old_id,
    )
    res = await _upload(client, w["routines"], replace="true", **common)
    assert res.status_code == 200, res.text
    await stand_in_worker.wait_for_builds()
    new = res.json()["data"]["submission"]
    assert new["id"] != old_id
    rows = await db.fetch(
        "SELECT id, submitted_by_user_id FROM event_song_submissions"
        " WHERE id = ANY($1::text[])",
        [old_id, new["id"]],
    )
    # The dancer's old entry is gone; the new song holds the slot, the dancer
    # as its submitter.
    assert [(r["id"], r["submitted_by_user_id"]) for r in rows] == [
        (new["id"], w["dancer"].id)
    ]
    # Its Drive copy is trashed under the withdrawn submission's id.
    assert trashed == [
        (["copy_old"], {"submission_id": old_id, "user_id": w["dancer"].id})
    ]


async def test_replace_true_leaves_a_slot_someone_else_submitted(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _world(client, person, db)
    linked = await person("linked")
    await db.execute(
        "UPDATE partners SET linked_user_id = $1 WHERE id = $2",
        linked.id,
        w["partner"],
    )
    # The dancer's song with the partner, entered by the linked partner.
    song = await insert_song(
        db, w["dancer"].id, partner_id=w["partner"], division="Classic"
    )
    held = await client.post(
        "/v1/event-song-submissions",
        json={"event_id": w["event"], "song_id": song},
        headers=linked.headers,
    )
    assert held.status_code == 201, held.text

    res = await _upload(
        client,
        w["routines"],
        on_behalf_of_user_id=w["dancer"].id,
        event_id=w["event"],
        partner_id=w["partner"],
        submit_to_event="true",
        replace="true",
    )

    assert res.status_code == 409, res.text
    details = res.json()["error"]["details"]["submission"]
    assert details["id"] == held.json()["data"]["id"]
    assert details["can_replace"] is False


async def test_a_partner_not_on_the_dancers_list_is_refused(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _world(client, person, db)
    someone_elses = await insert_partner(
        db, w["routines"].id, first="Not", last="Theirs"
    )
    for partner_id, message in (
        (someone_elses, "Partner not found or does not belong to you"),
        (w["team"], "Partner is not on the dancer's partner list"),
    ):
        res = await _upload(
            client,
            w["routines"],
            on_behalf_of_user_id=w["dancer"].id,
            event_id=w["event"],
            partner_id=partner_id,
            submit_to_event="true",
        )
        assert res.status_code == 400, res.text
        assert res.json()["error"]["message"] == message
    assert (
        await db.fetchval(
            "SELECT count(*) FROM songs WHERE user_id = $1", w["dancer"].id
        )
        == 1
    )  # the Showcase song _connect made


async def test_submit_to_event_needs_the_dancer_and_the_event(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _world(client, person, db)
    res = await _upload(
        client,
        w["routines"],
        on_behalf_of_user_id=w["dancer"].id,
        submit_to_event="true",
    )
    assert res.status_code == 400
    assert res.json()["error"]["message"] == (
        "submit_to_event needs on_behalf_of_user_id and event_id"
    )


async def test_an_upload_without_submit_to_event_is_not_submitted(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _world(client, person, db)
    res = await _upload(
        client,
        w["routines"],
        on_behalf_of_user_id=w["dancer"].id,
        event_id=w["event"],
        partner_id=w["partner"],
    )
    assert res.status_code == 200, res.text
    assert "submission" not in res.json()["data"]
    await stand_in_worker.wait_for_builds()
    assert await db.fetchval("SELECT count(*) FROM event_song_submissions") == 1


# --- the round, for Classic at The Open ---------------------------------------


async def _open_world(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> dict[str, Any]:
    """_world, plus The Open with the same Routines staff and the dancer on it."""
    w = await _world(client, person, db)
    the_open = await _event(client, w["admin"], "The Open 2026")
    await _grant(client, w["admin"], the_open, w["routines"].id, "routines")
    await _connect(db, the_open, w["dancer"].id, w["partner"])
    return {**w, "the_open": the_open}


async def test_a_staff_upload_at_the_open_enters_the_round_sent(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _open_world(client, person, db)

    async def upload(round_: str) -> httpx.Response:
        return await _upload(
            client,
            w["routines"],
            on_behalf_of_user_id=w["dancer"].id,
            event_id=w["the_open"],
            partner_id=w["partner"],
            submit_to_event="true",
            round=round_,
        )

    finals = await upload("finals_only")
    assert finals.status_code == 200, finals.text
    submission = finals.json()["data"]["submission"]
    assert submission["round"] == "finals_only"
    assert (
        await db.fetchval(
            "SELECT round FROM event_song_submissions WHERE id = $1", submission["id"]
        )
        == "finals_only"
    )

    # The other round is free: a second song fills it.
    prelims = await upload("prelims_only")
    assert prelims.status_code == 200, prelims.text
    assert prelims.json()["data"]["submission"]["round"] == "prelims_only"

    # Both rounds are now taken.
    again = await upload("prelims_only")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ENTITY_SLOT_TAKEN"
    await stand_in_worker.wait_for_builds()


async def test_a_round_is_refused_where_rounds_do_not_split(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
) -> None:
    w = await _open_world(client, person, db)
    songs = await db.fetchval("SELECT count(*) FROM songs")
    on_behalf = {
        "on_behalf_of_user_id": w["dancer"].id,
        "partner_id": w["partner"],
    }
    cases = (
        (
            {**on_behalf, "event_id": w["event"], "submit_to_event": "true"},
            "Round selection is only available for The Open",
        ),
        (
            {
                **on_behalf,
                "event_id": w["the_open"],
                "submit_to_event": "true",
                "division": "Showcase",
            },
            "Round selection is only available for the Classic division",
        ),
        (
            {**on_behalf, "event_id": w["the_open"]},
            "round needs submit_to_event",
        ),
    )
    for extra, message in cases:
        res = await _upload(client, w["routines"], round="prelims_only", **extra)
        assert res.status_code == 400, res.text
        assert res.json()["error"]["message"] == message
    res = await _upload(
        client,
        w["routines"],
        round="semis_only",
        event_id=w["the_open"],
        submit_to_event="true",
        **on_behalf,
    )
    assert res.status_code == 400
    assert res.json()["error"]["message"] == "Invalid round"
    assert await db.fetchval("SELECT count(*) FROM songs") == songs
