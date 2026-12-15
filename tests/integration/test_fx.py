"""FX music (ADR-0015): the pool, its categories, and an event's FX.

Drive is replaced at its edges: uploads, downloads and copies are recorded
and answered with made-up file ids, and tagging is recorded rather than
done (deejaytools-worker-cog's tests tag real bytes).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.services.tagging import FX_GENRE

from . import stand_in_worker
from .conftest import TEST_DATABASE_URL

EVENT = {"name": "Swing Fling", "start_date": "2026-05-01", "end_date": "2026-05-03"}

MP3 = b"ID3" + b"\x00" * 64
"""Enough bytes for the magic-byte check to call it an MP3."""


@dataclass(frozen=True)
class EventCopy:
    """An event copy the worker's Drive made."""

    file_id: str
    folder_id: str
    reused: bool


@pytest.fixture(autouse=True)
def fake_drive(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Drive and the tagging as the stand-in worker's FX jobs use them:
    originals stored (pool_file_1, ...), downloads, tagging, tagged files
    (tagged_1, ...) and event copies (copy_1, ...). The worker's key is
    configured, so the jobs run through the worker routes."""
    monkeypatch.setattr(
        get_settings(), "DEEJAYTOOLS_WORKER_COG_API_KEY", stand_in_worker.KEY
    )
    made: dict[str, list[Any]] = {
        "uploads": [],
        "downloads": [],
        "tags": [],
        "tagged": [],
        "copies": [],
    }

    class Drive:
        async def upload_fx_original(self, data: bytes, **kw: Any) -> str:
            made["uploads"].append({"bytes": len(data), **kw})
            return f"pool_file_{len(made['uploads'])}"

        async def download_file(self, file_id: str) -> bytes:
            made["downloads"].append(file_id)
            return b"original"

        async def upload_fx_tagged(self, data: bytes, **kw: Any) -> str:
            made["tagged"].append({"data": data, **kw})
            return f"tagged_{len(made['tagged'])}"

        async def copy_fx_to_event_folder(self, source: str, **kw: Any) -> EventCopy:
            made["copies"].append({"source": source, **kw})
            n = len(made["copies"])
            return EventCopy(f"copy_{n}", f"folder_{kw['category']}", reused=False)

    def tag(data: bytes, **kw: Any) -> bytes:
        made["tags"].append({"data": data, **kw})
        return b"tagged:" + kw["title"].encode()

    stand_in_worker.use_drive(Drive())
    monkeypatch.setattr(stand_in_worker, "tag", tag)
    return made


@pytest.fixture
def fake_upload(fake_drive: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """The originals stored: pool_file_1, pool_file_2, ..."""
    return fake_drive["uploads"]


HOLD_MS = 10**12
"""How far other jobs are held back while one is run."""


async def _run(kind: str, column: str, value: str) -> str | None:
    """Run through the stand-in worker the due ``kind`` job whose ``column``
    is ``value``, every other job held back meanwhile: the job's kind, or
    None when there was nothing to run (a job with nothing to do is marked
    done by its claim, as the runner did nothing)."""
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        held = await conn.fetch(
            "UPDATE drive_jobs SET next_attempt_at = next_attempt_at + $1"
            f" WHERE NOT (kind = $2 AND {column} IS NOT DISTINCT FROM $3)"
            " RETURNING id",
            HOLD_MS,
            kind,
            value,
        )
        try:
            return await stand_in_worker.run_fx_job()
        finally:
            await conn.execute(
                "UPDATE drive_jobs SET next_attempt_at = next_attempt_at - $1"
                " WHERE id = ANY($2)",
                HOLD_MS,
                [row["id"] for row in held],
            )
    finally:
        await conn.close()


async def _build(song_id: str) -> str | None:
    """The worker runs the song's build_fx_song job: its original is stored
    in the pool."""
    return await _run("build_fx_song", "fx_song_id", song_id)


async def _retag(song_id: str) -> str | None:
    """The worker runs the song's retag_fx_song job: its tagged file is
    written."""
    return await _run("retag_fx_song", "fx_song_id", song_id)


async def _place(event_fx_id: str) -> str | None:
    """The worker runs a place_event_fx job: the tagged file is copied to
    the event."""
    return await _run("place_event_fx", "event_fx_id", event_fx_id)


async def _ready(song_id: str) -> None:
    """Store and tag the song, as its build and then its retag do."""
    assert await _build(song_id) == "build_fx_song"
    assert await _retag(song_id) == "retag_fx_song"


async def _event(client: httpx.AsyncClient, admin: Any, name: str = "Fling") -> str:
    res = await client.post(
        "/v1/events", json={**EVENT, "name": name}, headers=admin.headers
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


async def _category(client: httpx.AsyncClient, admin: Any, name: str) -> str:
    res = await client.post(
        "/v1/fx/categories", json={"name": name}, headers=admin.headers
    )
    assert res.status_code == 200, res.text
    category_id: str = res.json()["data"]["id"]
    return category_id


async def _upload(
    client: httpx.AsyncClient,
    who: Any,
    category_id: str,
    title: str = "Air Horn",
    data: bytes = MP3,
    chunks: int = 1,
    path: str = "/v1/fx/songs/upload/chunk",
) -> httpx.Response:
    """Upload in ``chunks`` pieces, as the web app does; the final answer."""
    upload_id = str(uuid.uuid4())
    size = -(-len(data) // chunks)
    res: httpx.Response | None = None
    for i in range(chunks):
        res = await client.post(
            path,
            data={
                "upload_id": upload_id,
                "chunk_index": str(i),
                "total_chunks": str(chunks),
                "total_bytes": str(len(data)),
                "original_filename": "horn.mp3",
                "title": title,
                "category_id": category_id,
            },
            files={
                "chunk": ("horn.mp3", data[i * size : (i + 1) * size], "audio/mpeg")
            },
            headers=who.headers,
        )
        if res.status_code != 200 or i < chunks - 1 and res.json()["data"]["complete"]:
            return res
    assert res is not None
    return res


async def _jobs(db: asyncpg.Connection, kind: str) -> list[asyncpg.Record]:
    return list(
        await db.fetch(
            "SELECT * FROM drive_jobs WHERE kind = $1 ORDER BY created_at, id", kind
        )
    )


# --- categories ------------------------------------------------------------


async def test_only_an_admin_keeps_categories(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    manager = await person("em")
    event = await _event(client, admin)
    await _grant(client, admin, event, manager.id, "event-manager")

    res = await client.post(
        "/v1/fx/categories", json={"name": "Stingers"}, headers=manager.headers
    )
    assert res.status_code == 403
    category = await _category(client, admin, "Stingers")

    dup = await client.post(
        "/v1/fx/categories", json={"name": " stingers "}, headers=admin.headers
    )
    assert dup.status_code == 409

    res = await client.get("/v1/fx/categories", headers=manager.headers)
    assert res.status_code == 200
    assert [(c["id"], c["name"], c["song_count"]) for c in res.json()["data"]] == [
        (category, "Stingers", 0)
    ]


async def test_the_category_list_counts_each_categorys_songs(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    bumpers = await _category(client, admin, "Bumpers")
    stingers = await _category(client, admin, "Stingers")
    for title in ("One", "Two"):
        res = await _upload(client, admin, bumpers, title)
        assert res.status_code == 200, res.text

    res = await client.get("/v1/fx/categories", headers=admin.headers)
    assert [(c["id"], c["song_count"]) for c in res.json()["data"]] == [
        (bumpers, 2),
        (stingers, 0),
    ]


async def test_a_category_with_songs_cannot_be_deleted(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Bumpers")
    assert (await _upload(client, admin, category)).status_code == 200

    res = await client.delete(f"/v1/fx/categories/{category}", headers=admin.headers)
    assert res.status_code == 409


async def test_renaming_a_category_retags_its_songs(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Bumpers")
    other = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    await _upload(client, admin, other, title="Elsewhere")

    res = await client.patch(
        f"/v1/fx/categories/{category}",
        json={"name": "Walk-ons"},
        headers=admin.headers,
    )
    assert res.status_code == 200
    assert res.json()["data"]["name"] == "Walk-ons"
    assert [j["fx_song_id"] for j in await _jobs(db, "retag_fx_song")] == [song]


# --- the pool --------------------------------------------------------------


async def test_every_events_staff_reads_the_pool_and_dancers_do_not(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    coordinator = await person("coord")
    dancer = await person("dana")
    event = await _event(client, admin)
    await _grant(client, admin, event, coordinator.id, "coordinator")
    category = await _category(client, admin, "Stingers")
    assert (await _upload(client, admin, category)).status_code == 200

    res = await client.get("/v1/fx/songs", headers=coordinator.headers)
    assert res.status_code == 200
    [song] = res.json()["data"]
    assert song["title"] == "Air Horn"
    assert song["category_name"] == "Stingers"
    assert song["mime_type"] == "audio/mpeg"
    assert song["editable"] is False

    assert (await client.get("/v1/fx/songs", headers=dancer.headers)).status_code == 403


async def test_an_event_manager_of_any_event_adds_to_the_pool(
    client: httpx.AsyncClient,
    person: Callable,
    fake_upload: list[dict[str, Any]],
) -> None:
    admin = await person("root", admin=True)
    manager = await person("em")
    dj = await person("dj")
    event = await _event(client, admin)
    await _grant(client, admin, event, manager.id, "event-manager")
    await _grant(client, admin, event, dj.id, "dj")
    category = await _category(client, admin, "Stingers")

    assert (await _upload(client, dj, category)).status_code == 403
    res = await _upload(client, manager, category, title="  Rewind  ")
    assert res.status_code == 200, res.text
    song = res.json()["data"]["song"]
    assert song["title"] == "Rewind"
    assert song["uploaded_by_user_id"] == manager.id
    assert song["editable"] is True
    assert song["size_bytes"] == len(MP3)
    # Staged: stored in Drive by its build, not in the request.
    assert song["ready"] is False
    assert fake_upload == []

    assert await _build(song["id"]) == "build_fx_song"
    assert fake_upload == [
        {
            "bytes": len(MP3),
            "filename": "horn.mp3",
            "mime_type": "audio/mpeg",
            "fx_song_id": song["id"],
        }
    ]

    async def ready() -> bool:
        [listed] = (await client.get("/v1/fx/songs", headers=manager.headers)).json()[
            "data"
        ]
        return bool(listed["ready"])

    # Stored, not tagged yet: the build queued its tagging.
    assert await ready() is False
    assert await _retag(song["id"]) == "retag_fx_song"
    assert await ready() is True


async def test_a_song_arrives_in_chunks(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Walk-ons")
    data = MP3 + bytes(range(256)) * 40

    res = await _upload(client, admin, category, data=data, chunks=3)
    assert res.status_code == 200, res.text
    song = res.json()["data"]["song"]
    assert song["size_bytes"] == len(data)
    staged = await db.fetchval(
        "SELECT data FROM fx_uploads WHERE fx_song_id = $1", song["id"]
    )
    assert bytes(staged) == data
    [job] = await _jobs(db, "build_fx_song")
    assert job["fx_song_id"] == song["id"]

    assert await _build(song["id"]) == "build_fx_song"
    assert (
        await db.fetchval(
            "SELECT count(*) FROM fx_uploads WHERE fx_song_id = $1", song["id"]
        )
        == 0
    )


async def test_an_upload_is_checked_before_drive(
    client: httpx.AsyncClient,
    person: Callable,
    fake_upload: list[dict[str, Any]],
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Stingers")

    not_audio = await _upload(client, admin, category, data=b"hello world, not audio")
    assert not_audio.status_code == 400
    assert not_audio.json()["error"]["code"] == "UNSUPPORTED_FORMAT"
    no_title = await _upload(client, admin, category, title="   ")
    assert no_title.status_code == 400
    no_category = await _upload(client, admin, "missing")
    assert no_category.status_code == 404
    assert fake_upload == []


async def test_only_the_uploader_or_an_admin_changes_a_pool_song(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    uploader = await person("em1")
    other = await person("em2")
    event = await _event(client, admin)
    await _grant(client, admin, event, uploader.id, "event-manager")
    await _grant(client, admin, event, other.id, "event-manager")
    stingers = await _category(client, admin, "Stingers")
    bumpers = await _category(client, admin, "Bumpers")
    song = (await _upload(client, uploader, stingers)).json()["data"]["song"]["id"]

    res = await client.patch(
        f"/v1/fx/songs/{song}", json={"title": "Mine now"}, headers=other.headers
    )
    assert res.status_code == 403
    assert (
        await client.delete(f"/v1/fx/songs/{song}", headers=other.headers)
    ).status_code == 403

    res = await client.patch(
        f"/v1/fx/songs/{song}",
        json={"title": "Big Horn", "category_id": bumpers},
        headers=uploader.headers,
    )
    assert res.status_code == 200
    assert res.json()["data"]["title"] == "Big Horn"
    assert res.json()["data"]["category_name"] == "Bumpers"

    res = await client.patch(
        f"/v1/fx/songs/{song}", json={"title": "Admin's"}, headers=admin.headers
    )
    assert res.status_code == 200


async def test_removing_a_pool_song_keeps_its_event_copies(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    await _ready(song)
    await client.post(
        f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
    )

    res = await client.delete(f"/v1/fx/songs/{song}", headers=admin.headers)
    assert res.status_code == 200
    assert (await client.get("/v1/fx/songs", headers=admin.headers)).json()[
        "data"
    ] == []
    # Its original and its tagged file; the event keeps its copy.
    assert sorted(j["file_id"] for j in await _jobs(db, "trash")) == [
        "pool_file_1",
        "tagged_1",
    ]

    [on_event] = (
        await client.get(f"/v1/events/{event}/fx", headers=admin.headers)
    ).json()["data"]
    assert on_event["in_pool"] is False

    again = await client.post(
        f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
    )
    assert again.status_code == 404


# --- an event's FX ---------------------------------------------------------


async def test_an_events_manager_adds_fx_and_its_staff_list_them(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    manager = await person("em")
    dj = await person("dj")
    elsewhere = await person("otto")
    event = await _event(client, admin, "Fling")
    other_event = await _event(client, admin, "Other")
    await _grant(client, admin, event, manager.id, "event-manager")
    await _grant(client, admin, event, dj.id, "dj")
    await _grant(client, admin, other_event, elsewhere.id, "event-manager")
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]

    body = {"fx_song_id": song}
    url = f"/v1/events/{event}/fx"
    assert (await client.post(url, json=body, headers=dj.headers)).status_code == 403
    assert (
        await client.post(url, json=body, headers=elsewhere.headers)
    ).status_code == 403

    first = await client.post(url, json=body, headers=manager.headers)
    assert first.status_code == 200, first.text
    second = await client.post(url, json=body, headers=manager.headers)
    assert second.json()["data"]["id"] == first.json()["data"]["id"]
    [job] = await _jobs(db, "place_event_fx")
    assert job["event_fx_id"] == first.json()["data"]["id"]

    res = await client.get(url, headers=dj.headers)
    assert res.status_code == 200
    [row] = res.json()["data"]
    assert row["title"] == "Air Horn"
    assert row["in_pool"] is True
    assert row["copied"] is False
    assert row["added_by_user_id"] == manager.id
    assert (await client.get(url, headers=elsewhere.headers)).status_code == 403


async def test_the_events_dj_and_routines_both_read_its_fx_and_add_none(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    dj = await person("dj")
    routines = await person("routines")
    event = await _event(client, admin, "Fling")
    await _grant(client, admin, event, dj.id, "dj")
    await _grant(client, admin, event, routines.id, "routines")
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    url = f"/v1/events/{event}/fx"
    res = await client.post(url, json={"fx_song_id": song}, headers=admin.headers)
    assert res.status_code == 200, res.text

    for who in (dj, routines):
        res = await client.get(url, headers=who.headers)
        assert res.status_code == 200, res.text
        assert [r["title"] for r in res.json()["data"]] == ["Air Horn"]
        res = await client.get(f"{url}/categories", headers=who.headers)
        assert res.status_code == 200, res.text
        # The shared pool too: every event's staff read it.
        res = await client.get("/v1/fx/songs", headers=who.headers)
        assert res.status_code == 200, res.text
        # Adding is the event manager's.
        res = await client.post(url, json={"fx_song_id": song}, headers=who.headers)
        assert res.status_code == 403, res.text


async def test_removing_event_fx_trashes_its_copy(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    added = (
        await client.post(
            f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
        )
    ).json()["data"]["id"]
    await db.execute(
        "UPDATE event_fx_songs SET drive_copy_file_id = 'copy_1' WHERE id = $1", added
    )

    res = await client.delete(f"/v1/events/{event}/fx/{added}", headers=admin.headers)
    assert res.status_code == 200
    assert [j["file_id"] for j in await _jobs(db, "trash")] == ["copy_1"]
    assert (
        await client.delete(f"/v1/events/{event}/fx/{added}", headers=admin.headers)
    ).status_code == 404


async def test_deleting_an_event_trashes_its_fx_copies(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    added = (
        await client.post(
            f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
        )
    ).json()["data"]["id"]
    await db.execute(
        "UPDATE event_fx_songs SET drive_copy_file_id = 'copy_9' WHERE id = $1", added
    )

    assert (
        await client.delete(f"/v1/events/{event}", headers=admin.headers)
    ).status_code == 200
    assert "copy_9" in [j["file_id"] for j in await _jobs(db, "trash")]
    assert (await client.get("/v1/fx/songs", headers=admin.headers)).json()["data"]


# --- the place job ---------------------------------------------------------


async def test_the_pool_file_is_tagged_and_retagged_and_events_keep_their_copy(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: dict[str, list[Any]],
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin, "Fling")
    stingers = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, stingers, title="Air/Horn")).json()["data"][
        "song"
    ]["id"]
    added = (
        await client.post(
            f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
        )
    ).json()["data"]["id"]

    # Not tagged yet: nothing to copy to the event; the retag queues it.
    assert await _place(added) is None
    assert fake_drive["copies"] == []

    assert await _build(song) == "build_fx_song"
    assert [j["fx_song_id"] for j in await _jobs(db, "retag_fx_song")] == [song]
    assert await _retag(song) == "retag_fx_song"
    assert fake_drive["downloads"] == ["pool_file_1"]
    assert fake_drive["tags"] == [
        {
            "data": b"original",
            "title": "Air/Horn",
            "artist": "Stingers",
            "mime_type": "audio/mpeg",
            "genre": FX_GENRE,
        }
    ]
    [tagged] = fake_drive["tagged"]
    assert tagged["data"] == b"tagged:Air/Horn"
    assert tagged["filename"] == "Air-Horn.mp3"
    assert tagged["tag"].startswith(f"{song}:")
    # The retag queued the event's copy.
    assert added in [j["event_fx_id"] for j in await _jobs(db, "place_event_fx")]

    # The same title and category: nothing written again.
    assert await _retag(song) is None
    assert len(fake_drive["tagged"]) == 1

    assert await _place(added) == "place_event_fx"
    [copy] = fake_drive["copies"]
    assert copy["source"] == "tagged_1"
    assert copy["filename"] == "Air-Horn.mp3"
    assert copy["category"] == "Stingers"
    assert (copy["season_year"], copy["event_name"]) == ("2026", "Fling")
    [row] = (await client.get(f"/v1/events/{event}/fx", headers=admin.headers)).json()[
        "data"
    ]
    assert row["copied"] is True
    assert row["folder_url"].endswith("/folder_Stingers")
    # A copy of the current tagged file: nothing copied again.
    assert await _place(added) is None
    assert len(fake_drive["copies"]) == 1

    # An edit re-tags the pool file from the original; the event keeps the
    # copy it got.
    places_before = len(await _jobs(db, "place_event_fx"))
    bumpers = await _category(client, admin, "Bumpers")
    await client.patch(
        f"/v1/fx/songs/{song}",
        json={"category_id": bumpers, "title": "Big Horn"},
        headers=admin.headers,
    )
    assert await _retag(song) == "retag_fx_song"
    assert fake_drive["downloads"] == ["pool_file_1", "pool_file_1"]
    assert fake_drive["tags"][-1]["data"] == b"original"
    assert (fake_drive["tags"][-1]["title"], fake_drive["tags"][-1]["artist"]) == (
        "Big Horn",
        "Bumpers",
    )
    assert fake_drive["tagged"][-1]["filename"] == "Big Horn.mp3"
    assert [j["file_id"] for j in await _jobs(db, "trash")] == ["tagged_1"]
    # No copy queued for an event that has one, and a stray job copies nothing.
    assert len(await _jobs(db, "place_event_fx")) == places_before
    assert await _place(added) is None
    assert len(fake_drive["copies"]) == 1
    assert (
        await db.fetchval(
            "SELECT drive_copy_file_id FROM event_fx_songs WHERE id = $1", added
        )
        == "copy_1"
    )


async def test_a_copy_made_for_a_removed_row_is_discarded(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    await _ready(song)
    added = (
        await client.post(
            f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
        )
    ).json()["data"]["id"]

    async def copy(_source: str, **_kw: Any) -> EventCopy:
        # Removed from the event while the copy is being made.
        await db.execute("DELETE FROM event_fx_songs WHERE id = $1", added)
        return EventCopy("late_copy", "folder", reused=False)

    monkeypatch.setattr(stand_in_worker._drive, "copy_fx_to_event_folder", copy)
    assert await _place(added) == "place_event_fx"
    assert "late_copy" in [j["file_id"] for j in await _jobs(db, "trash")]


async def test_a_song_removed_before_its_build_is_never_stored(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_upload: list[dict[str, Any]],
    fake_drive: dict[str, list[Any]],
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]

    assert (
        await client.delete(f"/v1/fx/songs/{song}", headers=admin.headers)
    ).status_code == 200
    assert await _build(song) is None
    assert await _retag(song) is None
    assert fake_upload == []
    assert fake_drive["tagged"] == []
    assert await _jobs(db, "trash") == []


async def test_a_place_job_for_a_removed_row_does_nothing(
    db: asyncpg.Connection,
    fake_drive: dict[str, list[Any]],
) -> None:
    await db.execute(
        "INSERT INTO drive_jobs (id, kind, event_fx_id, status, attempts,"
        " next_attempt_at, created_at, updated_at)"
        " VALUES ('j_gone', 'place_event_fx', 'gone', 'pending', 0, 0, 1, 1)"
    )
    assert await _place("gone") is None
    assert await db.fetchval("SELECT status FROM drive_jobs WHERE id = 'j_gone'") == (
        "done"
    )
    assert fake_drive["copies"] == []


# --- event-only FX -----------------------------------------------------------


def _event_upload_path(event_id: str) -> str:
    return f"/v1/events/{event_id}/fx/upload/chunk"


async def test_an_events_manager_uploads_fx_for_the_event_only(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    manager = await person("em")
    dj = await person("dj")
    event = await _event(client, admin)
    other_event = await _event(client, admin, "Other")
    await _grant(client, admin, event, manager.id, "event-manager")
    await _grant(client, admin, event, dj.id, "dj")
    await _grant(client, admin, other_event, dj.id, "event-manager")
    category = await _category(client, admin, "Walk-ons")
    path = _event_upload_path(event)

    # Its DJ may not, though another event's manager.
    res = await _upload(client, dj, category, path=path)
    assert res.status_code == 403, res.text

    res = await _upload(client, manager, category, "Team Intro", chunks=2, path=path)
    assert res.status_code == 200, res.text
    fx = res.json()["data"]["fx"]
    assert (fx["title"], fx["category_name"], fx["event_only"], fx["in_pool"]) == (
        "Team Intro",
        "Walk-ons",
        True,
        False,
    )
    assert fx["copied"] is False
    song_id = fx["fx_song_id"]
    assert (
        await db.fetchval("SELECT event_id FROM fx_songs WHERE id = $1", song_id)
        == event
    )

    # Not in the pool, its category's count, or addable elsewhere.
    pool = await client.get("/v1/fx/songs", headers=admin.headers)
    assert [s["id"] for s in pool.json()["data"]] == []
    cats = await client.get("/v1/fx/categories", headers=admin.headers)
    assert cats.json()["data"][0]["song_count"] == 0
    res = await client.post(
        f"/v1/events/{other_event}/fx", json={"fx_song_id": song_id}, headers=dj.headers
    )
    assert res.status_code == 404
    res = await client.patch(
        f"/v1/fx/songs/{song_id}", json={"title": "X"}, headers=manager.headers
    )
    assert res.status_code == 404

    # Its staff list it; it is copied once tagged, into its tagged folder.
    listed = await client.get(f"/v1/events/{event}/fx", headers=dj.headers)
    assert [f["id"] for f in listed.json()["data"]] == [fx["id"]]
    await _ready(song_id)
    [place] = await _jobs(db, "place_event_fx")
    assert await _place(place["event_fx_id"]) == "place_event_fx"
    listed = await client.get(f"/v1/events/{event}/fx", headers=dj.headers)
    assert listed.json()["data"][0]["copied"] is True


async def test_an_event_only_songs_tagged_file_is_kept_apart_from_the_pool(
    client: httpx.AsyncClient,
    person: Callable,
    fake_drive: dict[str, list[Any]],
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Walk-ons")
    own = await _upload(client, admin, category, "Ours", path=_event_upload_path(event))
    pooled = await _upload(client, admin, category, "Shared")
    await _ready(own.json()["data"]["fx"]["fx_song_id"])
    await _ready(pooled.json()["data"]["song"]["id"])
    assert [(t["filename"], t["event_only"]) for t in fake_drive["tagged"]] == [
        ("Ours.mp3", True),
        ("Shared.mp3", False),
    ]


async def test_removing_an_event_only_song_removes_it(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Walk-ons")
    fx = (
        await _upload(client, admin, category, path=_event_upload_path(event))
    ).json()["data"]["fx"]
    await _ready(fx["fx_song_id"])
    [place] = await _jobs(db, "place_event_fx")
    assert await _place(place["event_fx_id"]) == "place_event_fx"

    res = await client.delete(
        f"/v1/events/{event}/fx/{fx['id']}", headers=admin.headers
    )
    assert res.status_code == 200
    assert await db.fetchval(
        "SELECT deleted_at IS NOT NULL FROM fx_songs WHERE id = $1", fx["fx_song_id"]
    )
    trashed = sorted(j["file_id"] for j in await _jobs(db, "trash"))
    assert trashed == ["copy_1", "pool_file_1", "tagged_1"]


async def test_deleting_an_event_removes_its_event_only_songs(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Walk-ons")
    fx = (
        await _upload(client, admin, category, path=_event_upload_path(event))
    ).json()["data"]["fx"]
    pooled = (await _upload(client, admin, category, "Shared")).json()["data"]["song"]
    # Deleted before it was stored: its staged bytes go, and its build stores
    # nothing.
    res = await client.delete(f"/v1/events/{event}", headers=admin.headers)
    assert res.status_code == 200, res.text
    assert await db.fetchval(
        "SELECT deleted_at IS NOT NULL FROM fx_songs WHERE id = $1", fx["fx_song_id"]
    )
    assert not await db.fetchval(
        "SELECT deleted_at IS NOT NULL FROM fx_songs WHERE id = $1", pooled["id"]
    )
    assert (
        await db.fetchval(
            "SELECT count(*) FROM fx_uploads WHERE fx_song_id = $1", fx["fx_song_id"]
        )
        == 0
    )
    assert await _build(fx["fx_song_id"]) is None
    assert (
        await db.fetchval(
            "SELECT drive_file_id FROM fx_songs WHERE id = $1", fx["fx_song_id"]
        )
        is None
    )


async def test_a_resent_final_chunk_of_an_event_upload_is_answered_again(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Walk-ons")
    upload_id = str(uuid.uuid4())
    form = {
        "upload_id": upload_id,
        "chunk_index": "0",
        "total_chunks": "1",
        "title": "Once",
        "category_id": category,
    }
    answers = []
    for _ in range(2):
        res = await client.post(
            _event_upload_path(event),
            data=form,
            files={"chunk": ("once.mp3", MP3, "audio/mpeg")},
            headers=admin.headers,
        )
        assert res.status_code == 200, res.text
        answers.append(res.json()["data"]["fx"]["id"])
    assert answers[0] == answers[1]
    assert await db.fetchval("SELECT count(*) FROM fx_songs") == 1


async def test_an_upload_for_a_missing_event_is_refused(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Walk-ons")
    res = await _upload(client, admin, category, path=_event_upload_path("nope"))
    assert res.status_code == 404


# --- sub-categories and event categories ------------------------------------


async def _sub(client: httpx.AsyncClient, who: Any, parent: str, name: str) -> str:
    res = await client.post(
        "/v1/fx/categories",
        json={"name": name, "parent_id": parent},
        headers=who.headers,
    )
    assert res.status_code == 200, res.text
    sub_id: str = res.json()["data"]["id"]
    return sub_id


async def _event_category(
    client: httpx.AsyncClient,
    who: Any,
    event_id: str,
    name: str,
    parent: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {"name": name}
    if parent:
        body["parent_id"] = parent
    return await client.post(
        f"/v1/events/{event_id}/fx/categories", json=body, headers=who.headers
    )


async def test_an_admin_adds_sub_categories_one_level_deep(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    manager = await person("em")
    event = await _event(client, admin)
    await _grant(client, admin, event, manager.id, "event-manager")
    walk_on = await _category(client, admin, "Walk-on")
    bumpers = await _category(client, admin, "Bumpers")
    judge = await _sub(client, admin, walk_on, "Judge")
    await _sub(client, admin, walk_on, "Competitor")
    # The same name under another parent is fine; under the same one, not.
    await _sub(client, admin, bumpers, "Judge")
    dup = await client.post(
        "/v1/fx/categories",
        json={"name": "judge", "parent_id": walk_on},
        headers=admin.headers,
    )
    assert dup.status_code == 409
    deeper = await client.post(
        "/v1/fx/categories",
        json={"name": "X", "parent_id": judge},
        headers=admin.headers,
    )
    assert deeper.status_code == 400
    res = await client.post(
        "/v1/fx/categories",
        json={"name": "Host", "parent_id": walk_on},
        headers=manager.headers,
    )
    assert res.status_code == 403

    listed = (await client.get("/v1/fx/categories", headers=manager.headers)).json()[
        "data"
    ]
    assert [(c["name"], c["parent_id"] is not None) for c in listed] == [
        ("Bumpers", False),
        ("Judge", True),
        ("Walk-on", False),
        ("Competitor", True),
        ("Judge", True),
    ]
    # A category with sub-categories is not deleted.
    res = await client.delete(f"/v1/fx/categories/{walk_on}", headers=admin.headers)
    assert res.status_code == 409


async def test_a_song_in_a_sub_category_is_tagged_and_filed_under_both(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: dict[str, list[Any]],
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    walk_on = await _category(client, admin, "Walk-on")
    judge = await _sub(client, admin, walk_on, "Judge")
    song = (await _upload(client, admin, judge, "Gavel")).json()["data"]["song"]
    assert (song["category_id"], song["category_name"], song["subcategory_name"]) == (
        judge,
        "Walk-on",
        "Judge",
    )
    plain = (await _upload(client, admin, walk_on, "Lights")).json()["data"]["song"]
    assert (plain["category_name"], plain["subcategory_name"]) == ("Walk-on", None)
    # The top-level category's filter takes in its sub-categories.
    res = await client.get(
        "/v1/fx/songs", params={"category_id": walk_on}, headers=admin.headers
    )
    assert {s["title"] for s in res.json()["data"]} == {"Gavel", "Lights"}

    await _ready(song["id"])
    assert fake_drive["tags"][-1]["artist"] == "Walk-on - Judge"
    added = await client.post(
        f"/v1/events/{event}/fx", json={"fx_song_id": song["id"]}, headers=admin.headers
    )
    fx = added.json()["data"]
    assert (fx["category_name"], fx["subcategory_name"]) == ("Walk-on", "Judge")
    assert await _place(fx["id"]) == "place_event_fx"
    copy = fake_drive["copies"][-1]
    assert (copy["category"], copy["subcategory"]) == ("Walk-on", "Judge")

    # Renaming the top-level category re-tags its sub-categories' songs.
    await client.patch(
        f"/v1/fx/categories/{walk_on}", json={"name": "Walk-ons"}, headers=admin.headers
    )
    retags = [j["fx_song_id"] for j in await _jobs(db, "retag_fx_song")]
    assert song["id"] in retags[-2:] and plain["id"] in retags[-2:]


async def test_an_events_managers_keep_its_own_categories(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: dict[str, list[Any]],
) -> None:
    admin = await person("root", admin=True)
    manager = await person("em")
    dj = await person("dj")
    event = await _event(client, admin)
    other = await _event(client, admin, "Other")
    await _grant(client, admin, event, manager.id, "event-manager")
    await _grant(client, admin, event, dj.id, "dj")

    res = await _event_category(client, dj, event, "Spotlight")
    assert res.status_code == 403
    res = await _event_category(client, manager, event, "Post spotlight jingle")
    assert res.status_code == 200, res.text
    jingle = res.json()["data"]
    assert jingle["event_id"] == event
    short = (
        await _event_category(client, manager, event, "Short", jingle["id"])
    ).json()["data"]
    # Not shared: not listed there, and not usable for the pool or elsewhere.
    shared = (await client.get("/v1/fx/categories", headers=admin.headers)).json()[
        "data"
    ]
    assert shared == []
    own = (
        await client.get(f"/v1/events/{event}/fx/categories", headers=dj.headers)
    ).json()["data"]
    assert [c["name"] for c in own] == ["Post spotlight jingle", "Short"]
    assert (await _upload(client, admin, short["id"])).status_code == 404
    res = await _upload(client, admin, short["id"], path=_event_upload_path(other))
    assert res.status_code == 404
    res = await _event_category(client, admin, other, "X", jingle["id"])
    assert res.status_code == 404

    # The event's own upload goes in it, and is filed under it.
    res = await _upload(
        client, manager, short["id"], "Ta-da", path=_event_upload_path(event)
    )
    assert res.status_code == 200, res.text
    fx = res.json()["data"]["fx"]
    assert (fx["category_name"], fx["subcategory_name"]) == (
        "Post spotlight jingle",
        "Short",
    )
    await _ready(fx["fx_song_id"])
    [place] = await _jobs(db, "place_event_fx")
    assert await _place(place["event_fx_id"]) == "place_event_fx"
    copy = fake_drive["copies"][-1]
    assert (copy["category"], copy["subcategory"]) == ("Post spotlight jingle", "Short")

    # Not deleted while a song is in it; renamed by its managers.
    res = await client.delete(
        f"/v1/events/{event}/fx/categories/{short['id']}", headers=manager.headers
    )
    assert res.status_code == 409
    res = await client.patch(
        f"/v1/events/{event}/fx/categories/{short['id']}",
        json={"name": "Quick"},
        headers=manager.headers,
    )
    assert res.status_code == 200
    assert res.json()["data"]["song_count"] == 1

    # Deleting the event deletes its categories.
    assert (
        await client.delete(f"/v1/events/{event}", headers=admin.headers)
    ).status_code == 200
    assert await db.fetchval("SELECT count(*) FROM fx_categories") == 0


async def test_an_empty_event_category_is_deleted(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    cat = (await _event_category(client, admin, event, "Spotlight")).json()["data"]
    res = await client.delete(
        f"/v1/events/{event}/fx/categories/{cat['id']}", headers=admin.headers
    )
    assert res.status_code == 200
    listed = await client.get(
        f"/v1/events/{event}/fx/categories", headers=admin.headers
    )
    assert listed.json()["data"] == []
