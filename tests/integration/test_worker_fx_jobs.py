"""``build_fx_song``, ``retag_fx_song`` and ``place_event_fx`` handed to
deejaytools-worker-cog (ADR-0020) against real Postgres: the claim hands over
what each runner reads before its Drive calls (for a retag, the tag values
the runner computes), a build's staged bytes are fetched through the API,
the completion records what the runner records after them, and the API makes
no Drive call and tags nothing for them."""

from __future__ import annotations

import time
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import drive, worker_queue
from api_deejaytools.services.drive import EventCopyResult
from api_deejaytools.services.drive_jobs import fx_jobs, processor
from api_deejaytools.services.drive_jobs.fx_jobs import tags_key
from api_deejaytools.services.tagging import FX_GENRE

from .conftest import TEST_DATABASE_URL, bearer
from .content_helpers import insert_event

KEY = "worker-key-fx"
CLAIM = "/v1/worker/drive-jobs/claim"
USER = "usr_fx"
SONG = "fx_1"
EVENT_FX = "efx_1"
MP3 = b"ID3" + b"\x00" * 64
KEY_TAGS = tags_key("Air/Horn", "Walk-on - Judge")


@pytest.fixture
def worker_key(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The worker's key configured and Drive jobs handed over; its header."""
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY", KEY)
    monkeypatch.setattr(settings, "WORKER_DRIVE_JOBS", True)
    return bearer(KEY)


@pytest.fixture
def no_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive and the tagging are the worker's now: any call from the API fails
    the test."""

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the API called Drive or tagged for a worker kind")

    async def refuse_async(*_a: Any, **_k: Any) -> Any:
        refuse()

    for name in (
        "upload_fx_original",
        "upload_fx_tagged",
        "download_file",
        "copy_fx_to_event_folder",
        "soft_delete",
    ):
        monkeypatch.setattr(drive, name, refuse_async)
    monkeypatch.setattr(fx_jobs, "tag_song_bytes", refuse)


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every message sent to the worker's queue, never reaching SQS."""
    calls: list[dict[str, Any]] = []

    def fake_send(message: dict[str, Any], _dedup_id: str) -> bool:
        calls.append(message)
        return True

    monkeypatch.setattr(worker_queue, "send", fake_send)
    return calls


# --- seeding --------------------------------------------------------------------


async def add_fx_job(
    db: asyncpg.Connection,
    kind: str,
    *,
    job_id: str = "job_1",
    fx_song_id: str | None = None,
    event_fx_id: str | None = None,
    status: str = "pending",
) -> None:
    t = int(time.time() * 1000)
    await db.execute(
        "INSERT INTO drive_jobs (id, kind, fx_song_id, event_fx_id, status,"
        " attempts, next_attempt_at, created_at, updated_at)"
        " VALUES ($1, $2, $3, $4, $5, 0, $6, $7, $7)",
        job_id,
        kind,
        fx_song_id,
        event_fx_id,
        status,
        t - 1000,
        t,
    )


async def seed_fx_job(
    db: asyncpg.Connection, kind: str, *, status: str = "pending"
) -> None:
    """A job of ``kind`` with something to do, as ``job_1``: song ``fx_1``,
    "Air/Horn" in Walk-on → Judge, uploaded as horn.mp3. For a build, its
    bytes staged and nothing stored; for a retag, its original stored and
    not tagged yet; for a place, tagged (``tagged_1``) and added to an event
    (``efx_1``) that has no copy yet."""
    await db.execute(
        "INSERT INTO users (id, email, created_at, updated_at)"
        " VALUES ($1, 'fx@example.com', 1, 1)",
        USER,
    )
    await db.execute(
        "INSERT INTO fx_categories (id, name, created_by, created_at, updated_at)"
        " VALUES ('cat_top', 'Walk-on', $1, 1, 1)",
        USER,
    )
    await db.execute(
        "INSERT INTO fx_categories (id, name, created_by, parent_id, created_at,"
        " updated_at) VALUES ('cat_sub', 'Judge', $1, 'cat_top', 1, 1)",
        USER,
    )
    stored = None if kind == "build_fx_song" else "pool_file_1"
    tagged = "tagged_1" if kind == "place_event_fx" else None
    await db.execute(
        "INSERT INTO fx_songs (id, category_id, title, original_filename, mime_type,"
        " size_bytes, drive_file_id, uploaded_by_user_id, created_at, updated_at,"
        " tagged_file_id, tagged_with)"
        " VALUES ($1, 'cat_sub', 'Air/Horn', 'horn.mp3', 'audio/mpeg', $2, $3, $4,"
        " 1, 1, $5, $6)",
        SONG,
        len(MP3),
        stored,
        USER,
        tagged,
        KEY_TAGS if tagged else None,
    )
    if kind == "build_fx_song":
        await db.execute(
            "INSERT INTO fx_uploads (fx_song_id, data, created_at) VALUES ($1, $2, 1)",
            SONG,
            MP3,
        )
    if kind in ("retag_fx_song", "place_event_fx"):
        event_id = await insert_event(db, name="Fling")
        await db.execute(
            "INSERT INTO event_fx_songs (id, event_id, fx_song_id, added_by_user_id,"
            " created_at) VALUES ($1, $2, $3, $4, 1)",
            EVENT_FX,
            event_id,
            SONG,
            USER,
        )
    await add_fx_job(
        db,
        kind,
        fx_song_id=None if kind == "place_event_fx" else SONG,
        event_fx_id=EVENT_FX if kind == "place_event_fx" else None,
        status=status,
    )


# --- helpers --------------------------------------------------------------------


async def claim(client: httpx.AsyncClient, headers: dict[str, str]) -> Any:
    res = await client.post(CLAIM, headers=headers)
    assert res.status_code == 200, res.text
    return res.json()["data"]["job"]


async def complete(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    result: dict[str, Any] | None,
    job_id: str = "job_1",
) -> httpx.Response:
    return await client.post(
        f"/v1/worker/drive-jobs/{job_id}/complete",
        headers=headers,
        json=None if result is None else {"result": result},
    )


async def staged(
    client: httpx.AsyncClient, headers: dict[str, str], job_id: str = "job_1"
) -> httpx.Response:
    return await client.get(f"/v1/worker/drive-jobs/{job_id}/staged", headers=headers)


async def job(db: asyncpg.Connection, job_id: str = "job_1") -> asyncpg.Record:
    row = await db.fetchrow("SELECT * FROM drive_jobs WHERE id = $1", job_id)
    assert row is not None
    return row


async def song(db: asyncpg.Connection) -> asyncpg.Record:
    row = await db.fetchrow("SELECT * FROM fx_songs WHERE id = $1", SONG)
    assert row is not None
    return row


async def queued(db: asyncpg.Connection, kind: str, column: str) -> list[str]:
    rows = await db.fetch(
        f"SELECT {column} FROM drive_jobs WHERE kind = $1 AND status = 'pending'"
        f" ORDER BY {column}",
        kind,
    )
    return [r[column] for r in rows]


def retag_context(**changes: Any) -> dict[str, Any]:
    """The seeded song's retag context."""
    return {
        "fx_song_id": SONG,
        "source_file_id": "pool_file_1",
        "tags": {"title": "Air/Horn", "artist": "Walk-on - Judge", "genre": FX_GENRE},
        "mime_type": "audio/mpeg",
        "filename": "Air-Horn.mp3",
        "tag": f"{SONG}:{fx_jobs._digest(KEY_TAGS)}",
        "event_only": False,
        "tagged_with": KEY_TAGS,
        "replaces": "",
    } | changes


# --- build_fx_song ----------------------------------------------------------------


async def test_a_build_claim_names_the_song_and_its_bytes_are_fetched(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "build_fx_song")
    claimed = await claim(client, worker_key)
    assert (claimed["id"], claimed["kind"], claimed["file_id"]) == (
        "job_1",
        "build_fx_song",
        None,
    )
    assert claimed["context"] == {
        "fx_song_id": SONG,
        "filename": "horn.mp3",
        "mime_type": "audio/mpeg",
    }
    res = await staged(client, worker_key)
    assert res.status_code == 200, res.text
    assert res.content == MP3
    assert res.headers["content-type"] == "application/octet-stream"
    assert res.headers["cache-control"] == "no-store"
    # Kept until the completion: a worker that fails fetches them again.
    assert await db.fetchval("SELECT count(*) FROM fx_uploads") == 1


async def test_a_build_completed_stores_the_original_and_queues_its_tagging(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    sent: list[dict[str, Any]],
) -> None:
    await seed_fx_job(db, "build_fx_song")
    await claim(client, worker_key)
    res = await complete(client, worker_key, {"original_file_id": "pool_file_9"})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"id": "job_1", "status": "done"}
    assert (await song(db))["drive_file_id"] == "pool_file_9"
    assert await db.fetchval("SELECT count(*) FROM fx_uploads") == 0
    assert await queued(db, "retag_fx_song", "fx_song_id") == [SONG]
    assert (await job(db))["status"] == "done"
    # The retag it queued wakes the worker too.
    await worker_queue.wait_for_sends()
    assert [m["payload"]["job_type"] for m in sent] == ["retag_fx_song"]


async def test_a_song_removed_while_the_worker_stored_it_has_its_original_trashed(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "build_fx_song")
    await claim(client, worker_key)
    # Removed from the pool, as DELETE /v1/fx/songs/:id removes it.
    await db.execute("UPDATE fx_songs SET deleted_at = 5 WHERE id = $1", SONG)
    await db.execute("DELETE FROM fx_uploads")
    assert (await staged(client, worker_key)).status_code == 404
    res = await complete(client, worker_key, {"original_file_id": "pool_file_9"})
    assert res.status_code == 200, res.text
    assert await queued(db, "trash", "file_id") == ["pool_file_9"]
    assert await queued(db, "retag_fx_song", "fx_song_id") == []


async def test_a_build_with_nothing_to_store_is_done_at_the_claim(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "build_fx_song")
    await db.execute("UPDATE fx_songs SET deleted_at = 5 WHERE id = $1", SONG)
    assert await claim(client, worker_key) is None
    assert (await job(db))["status"] == "done"
    # The staging is cleared, as the build clears it.
    assert await db.fetchval("SELECT count(*) FROM fx_uploads") == 0


async def test_a_build_with_nothing_staged_is_failed_as_the_runner_would(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "build_fx_song")
    await db.execute("DELETE FROM fx_uploads")
    assert await claim(client, worker_key) is None
    row = await job(db)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert row["last_error"] == f"build_fx_song job_1: no staged bytes for {SONG}"


async def test_staged_bytes_go_only_to_the_build_the_worker_holds(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    no_drive: None,
) -> None:
    await seed_fx_job(db, "build_fx_song")
    # Not claimed: the lease is not the worker's.
    res = await staged(client, worker_key)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "LEASE_LOST")
    # Another kind the worker holds has no staged bytes.
    await add_fx_job(db, "trash", job_id="job_2", status="running")
    res = await staged(client, worker_key, "job_2")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    # Switched off: not the worker's.
    monkeypatch.setattr(get_settings(), "WORKER_DRIVE_JOBS", False)
    await db.execute("UPDATE drive_jobs SET status = 'running' WHERE id = 'job_1'")
    res = await staged(client, worker_key)
    assert (res.status_code, res.json()["error"]["code"]) == (
        409,
        "NOT_HANDED_TO_WORKER",
    )
    # Any other caller is refused.
    monkeypatch.setattr(get_settings(), "WORKER_DRIVE_JOBS", True)
    assert (await staged(client, bearer("wrong"))).status_code == 401


# --- retag_fx_song ----------------------------------------------------------------


async def test_a_retag_claim_carries_the_tags_the_runner_writes(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "retag_fx_song")
    claimed = await claim(client, worker_key)
    assert claimed["kind"] == "retag_fx_song"
    assert claimed["context"] == retag_context()


async def test_a_retag_completed_records_the_tagged_file_and_queues_its_events(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "retag_fx_song")
    context = (await claim(client, worker_key))["context"]
    res = await complete(
        client,
        worker_key,
        {
            "file_id": "tagged_9",
            "tagged_with": context["tagged_with"],
            "replaces": context["replaces"],
        },
    )
    assert res.status_code == 200, res.text
    row = await song(db)
    assert (row["tagged_file_id"], row["tagged_with"]) == ("tagged_9", KEY_TAGS)
    assert await queued(db, "place_event_fx", "event_fx_id") == [EVENT_FX]
    assert await queued(db, "trash", "file_id") == []


async def test_a_retag_after_an_edit_replaces_the_old_tagged_file(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "retag_fx_song")
    await db.execute(
        "UPDATE fx_songs SET tagged_file_id = 'tagged_1', tagged_with = 'old',"
        " title = 'Big Horn' WHERE id = $1",
        SONG,
    )
    await db.execute(
        "UPDATE event_fx_songs SET drive_copy_file_id = 'copy_1' WHERE id = $1",
        EVENT_FX,
    )
    context = (await claim(client, worker_key))["context"]
    key = tags_key("Big Horn", "Walk-on - Judge")
    assert context == retag_context(
        tags={"title": "Big Horn", "artist": "Walk-on - Judge", "genre": FX_GENRE},
        filename="Big Horn.mp3",
        tag=f"{SONG}:{fx_jobs._digest(key)}",
        tagged_with=key,
        replaces="tagged_1",
    )
    res = await complete(
        client,
        worker_key,
        {"file_id": "tagged_2", "tagged_with": key, "replaces": "tagged_1"},
    )
    assert res.status_code == 200, res.text
    assert (await song(db))["tagged_file_id"] == "tagged_2"
    assert await queued(db, "trash", "file_id") == ["tagged_1"]
    # The event keeps the copy it has.
    assert await queued(db, "place_event_fx", "event_fx_id") == []


async def test_a_tagged_file_that_lost_is_queued_for_trashing(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "retag_fx_song")
    context = (await claim(client, worker_key))["context"]
    # Another run recorded its file meanwhile.
    await db.execute(
        "UPDATE fx_songs SET tagged_file_id = 'tagged_other' WHERE id = $1", SONG
    )
    res = await complete(
        client,
        worker_key,
        {
            "file_id": "tagged_9",
            "tagged_with": context["tagged_with"],
            "replaces": context["replaces"],
        },
    )
    assert res.status_code == 200, res.text
    assert (await song(db))["tagged_file_id"] == "tagged_other"
    assert await queued(db, "trash", "file_id") == ["tagged_9"]
    assert await queued(db, "place_event_fx", "event_fx_id") == []


async def test_a_retag_completed_twice_records_once(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "retag_fx_song")
    context = (await claim(client, worker_key))["context"]
    result = {
        "file_id": "tagged_9",
        "tagged_with": context["tagged_with"],
        "replaces": "",
    }
    assert (await complete(client, worker_key, result)).status_code == 200
    res = await complete(client, worker_key, result)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "LEASE_LOST")
    assert await queued(db, "place_event_fx", "event_fx_id") == [EVENT_FX]
    assert await queued(db, "trash", "file_id") == []


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE fx_songs SET deleted_at = 5",
        "UPDATE fx_songs SET drive_file_id = NULL",
        f"UPDATE fx_songs SET tagged_file_id = 'tagged_1', tagged_with = '{KEY_TAGS}'",
    ],
    ids=["removed", "not_stored_yet", "tagged_already"],
)
async def test_a_retag_with_nothing_to_write_is_done_at_the_claim(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    change: str,
) -> None:
    await seed_fx_job(db, "retag_fx_song")
    await db.execute(change)
    assert await claim(client, worker_key) is None
    assert (await job(db))["status"] == "done"


# --- place_event_fx ---------------------------------------------------------------


async def test_a_place_claim_names_the_tagged_file_and_the_events_folder(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "place_event_fx")
    claimed = await claim(client, worker_key)
    assert claimed["kind"] == "place_event_fx"
    assert claimed["context"] == {
        "event_fx_id": EVENT_FX,
        "source_file_id": "tagged_1",
        "tag": f"{EVENT_FX}:tagged_1",
        "filename": "Air-Horn.mp3",
        "season_year": "2026",
        "event_name": "Fling",
        "category": "Walk-on",
        "subcategory": "Judge",
    }


async def test_a_place_completed_records_the_events_copy(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "place_event_fx")
    await claim(client, worker_key)
    res = await complete(
        client,
        worker_key,
        {"file_id": "copy_1", "folder_id": "folder_1", "source_file_id": "tagged_1"},
    )
    assert res.status_code == 200, res.text
    row = await db.fetchrow("SELECT * FROM event_fx_songs WHERE id = $1", EVENT_FX)
    assert (
        row["drive_copy_file_id"],
        row["drive_folder_id"],
        row["drive_copy_source_id"],
    ) == ("copy_1", "folder_1", "tagged_1")
    assert await queued(db, "trash", "file_id") == []


async def test_a_copy_for_a_row_removed_meanwhile_is_queued_for_trashing(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_fx_job(db, "place_event_fx")
    await claim(client, worker_key)
    await db.execute("DELETE FROM event_fx_songs")
    res = await complete(
        client,
        worker_key,
        {"file_id": "copy_9", "folder_id": "folder_1", "source_file_id": "tagged_1"},
    )
    assert res.status_code == 200, res.text
    assert await queued(db, "trash", "file_id") == ["copy_9"]


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM event_fx_songs",
        "UPDATE fx_songs SET tagged_file_id = NULL",
        "UPDATE event_fx_songs SET drive_copy_file_id = 'copy_1'",
    ],
    ids=["removed", "not_tagged_yet", "copied_already"],
)
async def test_a_place_with_nothing_to_copy_is_done_at_the_claim(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    change: str,
) -> None:
    await seed_fx_job(db, "place_event_fx")
    await db.execute(change)
    assert await claim(client, worker_key) is None
    assert (await job(db))["status"] == "done"


# --- every FX kind ----------------------------------------------------------------


@pytest.mark.parametrize("kind", ["build_fx_song", "retag_fx_song", "place_event_fx"])
async def test_an_fx_completion_without_its_result_is_refused(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
) -> None:
    await seed_fx_job(db, kind)
    await claim(client, worker_key)
    # None, or another kind's result.
    for result in (None, {"file_id": "f1"}):
        res = await complete(client, worker_key, result)
        assert res.status_code == 400, res.text
    assert (await job(db))["status"] == "running"


@pytest.mark.parametrize("kind", ["build_fx_song", "retag_fx_song", "place_event_fx"])
async def test_with_the_switch_off_the_scheduler_runs_fx_jobs_as_before(
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, Any]],
    kind: str,
) -> None:
    monkeypatch.setattr(get_settings(), "WORKER_DRIVE_JOBS", False)
    calls: list[str] = []

    async def upload_original(_data: bytes, **_kw: Any) -> str:
        calls.append("upload_fx_original")
        return "pool_file_9"

    async def download(_file_id: str) -> bytes:
        calls.append("download_file")
        return b"original"

    def tag(data: bytes, **_kw: Any) -> bytes:
        calls.append("tag_song_bytes")
        return data

    async def upload_tagged(_data: bytes, **_kw: Any) -> str:
        calls.append("upload_fx_tagged")
        return "tagged_9"

    async def copy(_source: str, **_kw: Any) -> EventCopyResult:
        calls.append("copy_fx_to_event_folder")
        return EventCopyResult("copy_9", "folder_9", reused=False)

    monkeypatch.setattr(drive, "upload_fx_original", upload_original)
    monkeypatch.setattr(drive, "download_file", download)
    monkeypatch.setattr(fx_jobs, "tag_song_bytes", tag)
    monkeypatch.setattr(drive, "upload_fx_tagged", upload_tagged)
    monkeypatch.setattr(drive, "copy_fx_to_event_folder", copy)
    await seed_fx_job(db, kind)
    async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
        result = await processor.process_drive_jobs(session)
    assert result == {"claimed": 1, "succeeded": 1, "failed": 0}
    assert (
        calls
        == {
            "build_fx_song": ["upload_fx_original"],
            "retag_fx_song": ["download_file", "tag_song_bytes", "upload_fx_tagged"],
            "place_event_fx": ["copy_fx_to_event_folder"],
        }[kind]
    )
    assert (await job(db))["status"] == "done"
    await worker_queue.wait_for_sends()
    assert sent == []


async def test_the_claim_hands_the_worker_what_the_runner_passes_to_drive(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The retag and place runners, run on the same rows, pass Drive and the
    # tagger exactly the claim's values.
    seen: dict[str, dict[str, Any]] = {}

    async def download(file_id: str) -> bytes:
        seen["download"] = {"file_id": file_id}
        return b"original"

    def tag(_data: bytes, **kw: Any) -> bytes:
        seen["tag"] = kw
        return b"tagged"

    async def upload_tagged(_data: bytes, **kw: Any) -> str:
        seen["upload"] = kw
        return "tagged_9"

    async def copy(source: str, **kw: Any) -> EventCopyResult:
        seen["copy"] = {"source": source, **kw}
        return EventCopyResult("copy_9", "folder_9", reused=False)

    monkeypatch.setattr(drive, "download_file", download)
    monkeypatch.setattr(fx_jobs, "tag_song_bytes", tag)
    monkeypatch.setattr(drive, "upload_fx_tagged", upload_tagged)
    monkeypatch.setattr(drive, "copy_fx_to_event_folder", copy)
    await seed_fx_job(db, "retag_fx_song")
    await add_fx_job(
        db, "place_event_fx", job_id="job_2", event_fx_id=EVENT_FX, status="done"
    )
    await db.execute(
        "UPDATE fx_songs SET tagged_file_id = 'tagged_1', tagged_with = 'old'"
    )
    retag = (await claim(client, worker_key))["context"]
    await db.execute(
        "UPDATE drive_jobs SET status = 'pending', next_attempt_at = 1"
        " WHERE id = 'job_2'"
    )
    place = (await claim(client, worker_key))["context"]

    async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
        # The place first: the retag records a new tagged file.
        await fx_jobs._run_place_event_fx_job(
            session, processor._job_from_row(dict(await job(db, "job_2")))
        )
        await fx_jobs._run_retag_fx_song_job(
            session, processor._job_from_row(dict(await job(db)))
        )
    assert seen["download"] == {"file_id": retag["source_file_id"]}
    assert seen["tag"] == {**retag["tags"], "mime_type": retag["mime_type"]}
    assert seen["upload"] == {
        "tag": retag["tag"],
        "filename": retag["filename"],
        "mime_type": retag["mime_type"],
        "event_only": retag["event_only"],
    }
    assert seen["copy"] == {
        "source": place["source_file_id"],
        "tag": place["tag"],
        "filename": place["filename"],
        "season_year": place["season_year"],
        "event_name": place["event_name"],
        "category": place["category"],
        "subcategory": place["subcategory"],
    }
