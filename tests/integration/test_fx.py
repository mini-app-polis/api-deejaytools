"""FX music (ADR-0015): the pool, its categories, and an event's FX.

Drive is replaced at its edges: the pool upload returns a made-up file id,
and the place job's download and upload are recorded rather than made.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import drive
from api_deejaytools.services.drive import EventCopyResult
from api_deejaytools.services.drive_jobs import fx_jobs
from api_deejaytools.services.drive_jobs.job import _Job
from api_deejaytools.services.tagging import FX_GENRE

from .conftest import TEST_DATABASE_URL

EVENT = {"name": "Swing Fling", "start_date": "2026-05-01", "end_date": "2026-05-03"}

MP3 = b"ID3" + b"\x00" * 64
"""Enough bytes for the magic-byte check to call it an MP3."""


@pytest.fixture(autouse=True)
def fake_upload(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    uploads: list[dict[str, Any]] = []

    async def upload(data: bytes, **kw: Any) -> str:
        uploads.append({"bytes": len(data), **kw})
        return f"pool_file_{len(uploads)}"

    monkeypatch.setattr(drive, "upload_fx_file", upload)
    return uploads


def _job(kind: str, **ids: str) -> _Job:
    return _Job(
        id="j1",
        kind=kind,
        submission_id=None,
        file_id=None,
        attempts=0,
        row_keys=(),
        next_attempt_at=0,
        **ids,
    )


async def _build(song_id: str) -> None:
    """Run the song's build_fx_song job: its file is stored in the pool."""
    async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
        await fx_jobs._run_build_fx_song_job(
            session, _job("build_fx_song", fx_song_id=song_id)
        )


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
) -> httpx.Response:
    """Upload in ``chunks`` pieces, as the web app does; the final answer."""
    upload_id = str(uuid.uuid4())
    size = -(-len(data) // chunks)
    res: httpx.Response | None = None
    for i in range(chunks):
        res = await client.post(
            "/v1/fx/songs/upload/chunk",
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


async def test_a_category_with_songs_cannot_be_deleted(
    client: httpx.AsyncClient, person: Callable
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Bumpers")
    assert (await _upload(client, admin, category)).status_code == 200

    res = await client.delete(f"/v1/fx/categories/{category}", headers=admin.headers)
    assert res.status_code == 409


async def test_renaming_a_category_moves_its_event_copies(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Bumpers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    res = await client.post(
        f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
    )
    assert res.status_code == 200
    before = len(await _jobs(db, "place_event_fx"))

    res = await client.patch(
        f"/v1/fx/categories/{category}",
        json={"name": "Walk-ons"},
        headers=admin.headers,
    )
    assert res.status_code == 200
    assert res.json()["data"]["name"] == "Walk-ons"
    assert len(await _jobs(db, "place_event_fx")) == before + 1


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

    await _build(song["id"])
    assert fake_upload == [
        {
            "bytes": len(MP3),
            "filename": "horn.mp3",
            "mime_type": "audio/mpeg",
            "fx_song_id": song["id"],
        }
    ]
    [listed] = (await client.get("/v1/fx/songs", headers=manager.headers)).json()[
        "data"
    ]
    assert listed["ready"] is True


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

    await _build(song["id"])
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
    await _build(song)
    await client.post(
        f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
    )

    res = await client.delete(f"/v1/fx/songs/{song}", headers=admin.headers)
    assert res.status_code == 200
    assert (await client.get("/v1/fx/songs", headers=admin.headers)).json()[
        "data"
    ] == []
    assert [j["file_id"] for j in await _jobs(db, "trash")] == ["pool_file_1"]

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


async def test_the_place_job_writes_a_tagged_file_and_rewrites_it_on_edits(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin, "Fling")
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category, title="Air/Horn")).json()["data"][
        "song"
    ]["id"]
    added = (
        await client.post(
            f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
        )
    ).json()["data"]["id"]
    job = _job("place_event_fx", event_fx_id=added)

    downloads: list[str] = []
    tagged: list[dict[str, Any]] = []
    written: list[dict[str, Any]] = []

    async def download(file_id: str) -> bytes:
        downloads.append(file_id)
        return b"original"

    def tag(data: bytes, **kw: Any) -> bytes:
        tagged.append({"data": data, **kw})
        return b"tagged:" + kw["title"].encode()

    async def upload(data: bytes, **kw: Any) -> EventCopyResult:
        written.append({"data": data, **kw})
        return EventCopyResult(
            f"event_file_{len(written)}", f"folder_{kw['category']}", reused=False
        )

    monkeypatch.setattr(drive, "download_file", download)
    monkeypatch.setattr(fx_jobs, "tag_song_bytes", tag)
    monkeypatch.setattr(drive, "upload_event_fx_file", upload)

    async def place() -> None:
        async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
            await fx_jobs._run_place_event_fx_job(session, job)

    # Not stored in the pool yet: nothing to write from; the build queues it.
    await place()
    assert written == []
    await _build(song)
    assert [j["event_fx_id"] for j in await _jobs(db, "place_event_fx")][-1] == added

    await place()
    assert downloads == ["pool_file_1"]
    assert tagged == [
        {
            "data": b"original",
            "title": "Air/Horn",
            "artist": "Stingers",
            "mime_type": "audio/mpeg",
            "genre": FX_GENRE,
        }
    ]
    assert written[0]["data"] == b"tagged:Air/Horn"
    assert written[0]["filename"] == "Air-Horn.mp3"
    assert written[0]["category"] == "Stingers"
    assert (written[0]["season_year"], written[0]["event_name"]) == ("2026", "Fling")
    [row] = (await client.get(f"/v1/events/{event}/fx", headers=admin.headers)).json()[
        "data"
    ]
    assert row["copied"] is True
    assert row["folder_url"].endswith("/folder_Stingers")

    # Nothing changed: nothing written again.
    await place()
    assert len(written) == 1

    # An edit writes it again, from the original, and trashes the old file.
    bumpers = await _category(client, admin, "Bumpers")
    await client.patch(
        f"/v1/fx/songs/{song}",
        json={"category_id": bumpers, "title": "Big Horn"},
        headers=admin.headers,
    )
    await place()
    assert downloads == ["pool_file_1", "pool_file_1"]
    assert tagged[-1]["data"] == b"original"
    assert (tagged[-1]["title"], tagged[-1]["artist"]) == ("Big Horn", "Bumpers")
    assert written[-1]["filename"] == "Big Horn.mp3"
    assert written[-1]["tag"] != written[0]["tag"]
    assert "event_file_1" in [j["file_id"] for j in await _jobs(db, "trash")]
    assert (
        await db.fetchval(
            "SELECT drive_copy_file_id FROM event_fx_songs WHERE id = $1", added
        )
        == "event_file_2"
    )


async def test_a_file_written_for_a_removed_row_is_discarded(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await person("root", admin=True)
    event = await _event(client, admin)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]
    await _build(song)
    added = (
        await client.post(
            f"/v1/events/{event}/fx", json={"fx_song_id": song}, headers=admin.headers
        )
    ).json()["data"]["id"]
    discarded: list[str] = []

    async def download(_file_id: str) -> bytes:
        # Removed from the event while the file is being written.
        await db.execute("DELETE FROM event_fx_songs WHERE id = $1", added)
        return b"original"

    async def upload(_data: bytes, **_kw: Any) -> EventCopyResult:
        return EventCopyResult("late_file", "folder", reused=False)

    async def soft_delete(file_id: str) -> None:
        discarded.append(file_id)

    monkeypatch.setattr(drive, "download_file", download)
    monkeypatch.setattr(drive, "upload_event_fx_file", upload)
    monkeypatch.setattr(drive, "soft_delete", soft_delete)
    async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
        await fx_jobs._run_place_event_fx_job(
            session, _job("place_event_fx", event_fx_id=added)
        )
    assert discarded == ["late_file"]


async def test_a_song_removed_before_its_build_is_never_stored(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_upload: list[dict[str, Any]],
) -> None:
    admin = await person("root", admin=True)
    category = await _category(client, admin, "Stingers")
    song = (await _upload(client, admin, category)).json()["data"]["song"]["id"]

    assert (
        await client.delete(f"/v1/fx/songs/{song}", headers=admin.headers)
    ).status_code == 200
    await _build(song)
    assert fake_upload == []
    assert await _jobs(db, "trash") == []


async def test_a_place_job_for_a_removed_row_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no Drive call expected")

    monkeypatch.setattr(drive, "download_file", boom)
    async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
        await fx_jobs._run_place_event_fx_job(
            session, _job("place_event_fx", event_fx_id="gone")
        )
