"""Free text people type is capped (validation.py): a name at 100 characters,
a title, routine or division at 200, a filename at 255, a note at 1000 and a
short label at 50. One character more is a 400; the limit itself is taken.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.validation import (
    FILENAME_MAX,
    NAME_MAX,
    NOTE_MAX,
    SHORT_MAX,
    TITLE_MAX,
)

from .content_helpers import insert_event
from .test_song_uploads import MP3, FakeDrive, fake_drive  # noqa: F401 - fixture


def _too_long(res: httpx.Response, limit: int) -> None:
    assert res.status_code == 400, res.text
    assert f"<={limit} characters" in res.json()["error"]["message"], res.text


@pytest.mark.parametrize(
    ("field", "limit"),
    [("first_name", NAME_MAX), ("last_name", NAME_MAX)],
)
async def test_partner_names(
    client: httpx.AsyncClient, person: Callable[..., Any], field: str, limit: int
) -> None:
    alice = await person("alice")
    body = {"first_name": "Pat", "last_name": "Partner", "partner_role": "leader"}

    res = await client.post(
        "/v1/partners", json={**body, field: "x" * (limit + 1)}, headers=alice.headers
    )
    _too_long(res, limit)
    ok = await client.post(
        "/v1/partners", json={**body, field: "x" * limit}, headers=alice.headers
    )
    assert ok.status_code == 201, ok.text


async def test_event_name(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    body = {"start_date": "2026-05-01", "end_date": "2026-05-03"}

    res = await client.post(
        "/v1/events",
        json={**body, "name": "x" * (TITLE_MAX + 1)},
        headers=admin.headers,
    )
    _too_long(res, TITLE_MAX)
    ok = await client.post(
        "/v1/events", json={**body, "name": "x" * TITLE_MAX}, headers=admin.headers
    )
    assert ok.status_code == 201, ok.text
    patched = await client.patch(
        f"/v1/events/{ok.json()['data']['id']}",
        json={"name": "y" * (TITLE_MAX + 1)},
        headers=admin.headers,
    )
    _too_long(patched, TITLE_MAX)


async def test_session_name_date_and_divisions(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    body: dict[str, Any] = {
        "name": "Friday",
        "checkin_opens_at": 1_000,
        "floor_trial_starts_at": 2_000,
        "floor_trial_ends_at": 3_000,
        "divisions": [{"division_name": "Classic"}],
    }
    for overrides, limit in (
        ({"name": "x" * (TITLE_MAX + 1)}, TITLE_MAX),
        ({"date": "x" * (SHORT_MAX + 1)}, SHORT_MAX),
        ({"divisions": [{"division_name": "x" * (TITLE_MAX + 1)}]}, TITLE_MAX),
    ):
        res = await client.post(
            "/v1/sessions", json={**body, **overrides}, headers=admin.headers
        )
        _too_long(res, limit)


@pytest.mark.parametrize(
    ("field", "limit"),
    [
        ("display_name", TITLE_MAX),
        ("original_filename", FILENAME_MAX),
        ("routine_name", TITLE_MAX),
        ("personal_descriptor", TITLE_MAX),
        ("season_year", SHORT_MAX),
    ],
)
async def test_song_record_fields(
    client: httpx.AsyncClient, person: Callable[..., Any], field: str, limit: int
) -> None:
    alice = await person("alice")
    partner = await client.post(
        "/v1/partners",
        json={"first_name": "Pat", "last_name": "P", "partner_role": "follower"},
        headers=alice.headers,
    )
    body = {"division": "Classic", "partner_id": partner.json()["data"]["id"]}

    res = await client.post(
        "/v1/songs",
        json={**body, field: "x" * (limit + 1)},
        headers=alice.headers,
    )
    _too_long(res, limit)
    ok = await client.post(
        "/v1/songs",
        json={**body, field: "x" * limit},
        headers=alice.headers,
    )
    assert ok.status_code == 201, ok.text
    patched = await client.patch(
        f"/v1/songs/{ok.json()['data']['id']}",
        json={field: "y" * (limit + 1)},
        headers=alice.headers,
    )
    _too_long(patched, limit)


async def test_submission_division(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    event = await insert_event(db)

    res = await client.post(
        "/v1/event-song-submissions",
        json={"event_id": event, "song_id": "s", "division": "x" * (TITLE_MAX + 1)},
        headers=alice.headers,
    )
    _too_long(res, TITLE_MAX)


async def test_check_in_notes_and_queue_reason(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    me = await person()
    res = await client.post(
        "/v1/checkins",
        json={
            "sessionId": "s",
            "divisionName": "Classic",
            "entityPairId": "p",
            "songId": "x",
            "notes": "x" * (NOTE_MAX + 1),
        },
        headers=me.headers,
    )
    _too_long(res, NOTE_MAX)
    admin = await person("admin", admin=True)
    res = await client.post(
        "/v1/queue/withdraw",
        json={"queueEntryId": "q", "reason": "x" * (NOTE_MAX + 1)},
        headers=admin.headers,
    )
    _too_long(res, NOTE_MAX)


@pytest.mark.parametrize(
    ("field", "limit", "extra"),
    [
        ("routine_name", TITLE_MAX, {}),
        ("personal_descriptor", TITLE_MAX, {}),
        ("original_filename", FILENAME_MAX, {}),
        ("entity_name", NAME_MAX, {"entity_type": "other", "division": "Exhibition"}),
    ],
)
async def test_upload_form_fields(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    fake_drive: FakeDrive,  # noqa: F811 - the fixture
    field: str,
    limit: int,
    extra: dict[str, str],
) -> None:
    alice = await person("alice")
    form = {
        "upload_id": str(uuid.uuid4()),
        "chunk_index": "0",
        "total_chunks": "1",
        "division": "Classic",
        **extra,
        field: "x" * (limit + 1),
    }

    res = await client.post(
        "/v1/songs/upload/chunk",
        data=form,
        files={"chunk": ("chunk", MP3)},
        headers=alice.headers,
    )

    assert res.status_code == 400, res.text
    assert res.json()["error"]["message"] == f"{field} is at most {limit} characters"


async def test_event_division_lists_are_bounded(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin = await person("admin", admin=True)
    created = await client.post(
        "/v1/events",
        json={"name": "E", "start_date": "2026-05-01", "end_date": "2026-05-03"},
        headers=admin.headers,
    )
    event_id = created.json()["data"]["id"]

    res = await client.put(
        f"/v1/events/{event_id}/divisions",
        json={"shared": [], "own": [f"Own {i}" for i in range(51)]},
        headers=admin.headers,
    )

    assert res.status_code == 400, res.text
