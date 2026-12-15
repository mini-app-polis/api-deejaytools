"""``/v1/worker/song-builds``: song builds handed to deejaytools-worker-cog,
held with the build's own claim and lease and recorded as the build records
them, against real Postgres (ADR-0001, ADR-0020)."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.services import drive, song_builds, worker_queue
from api_deejaytools.services.song_builds import claims

from .conftest import bearer
from .content_helpers import insert_event
from .test_song_uploads import MP3, _upload

KEY = "song-builds-worker-key"
FOLDER = "division-folder-1"


class FakeDrive:
    """Stands in for services.drive as the build's claim uses it."""

    def __init__(self) -> None:
        self.existing: dict[str, tuple[str, str]] = {}
        self.soft_deleted: list[str] = []
        self.folders: list[tuple[str, str]] = []
        self.fail_find: Exception | None = None
        self.uploads: list[Any] = []

    async def find_song_file(
        self, *, key: str, value: str, **_: Any
    ) -> tuple[str, str] | None:
        if self.fail_find is not None:
            raise self.fail_find
        return self.existing.get(value)

    async def song_folder_id(self, *, season_year: str, division: str) -> str:
        self.folders.append((season_year, division))
        return FOLDER

    async def soft_delete(self, file_id: str) -> None:
        self.soft_deleted.append(file_id)

    async def upload_song_file(self, data: bytes, **kwargs: Any) -> tuple[str, str]:
        self.uploads.append(kwargs)
        return "api-file", FOLDER


@pytest.fixture
def fake_drive(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDrive]:
    fake = FakeDrive()
    for name in ("find_song_file", "song_folder_id", "soft_delete", "upload_song_file"):
        monkeypatch.setattr(drive, name, getattr(fake, name))
    monkeypatch.setattr(drive, "drive_configured", lambda: True)
    yield fake


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict[str, Any], str]]:
    """Every message sent to the worker's queue."""
    messages: list[tuple[dict[str, Any], str]] = []

    async def fake_send(message: dict[str, Any], dedup_id: str) -> bool:
        messages.append((message, dedup_id))
        return True

    monkeypatch.setattr(worker_queue, "send_async", fake_send)
    return messages


@pytest.fixture
def headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The worker's key configured, the song builds switch on; its header."""
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY", KEY)
    monkeypatch.setattr(settings, "WORKER_SONG_BUILDS", True)
    return bearer(KEY)


async def seed_song_build(
    db: asyncpg.Connection, song_id: str = "song-1", *, data: bytes = MP3
) -> str:
    """A song whose build is due, for a user with no partner."""
    now = int(time.time() * 1000)
    await db.execute(
        "INSERT INTO users (id, email, first_name, last_name, created_at, updated_at)"
        " VALUES ('build-user', 'ada@example.test', 'Ada', 'Lovelace', 1, 1)"
        " ON CONFLICT (id) DO NOTHING"
    )
    await db.execute(
        "INSERT INTO songs (id, user_id, division, routine_name, created_at,"
        " updated_at) VALUES ($1, 'build-user', 'Classic', 'Blue Monday', 1, 1)",
        song_id,
    )
    await db.execute(
        "INSERT INTO song_uploads (song_id, data, mime_type, original_filename,"
        " status, attempts, next_attempt_at, created_at, updated_at)"
        " VALUES ($1, $2, 'audio/mpeg', 'my routine.mp3', 'pending', 0, $3, $3, $3)",
        song_id,
        data,
        now - 1000,
    )
    return song_id


async def _claim(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> dict[str, Any] | None:
    res = await client.post("/v1/worker/song-builds/claim", headers=headers)
    assert res.status_code == 200, res.text
    claim: dict[str, Any] | None = res.json()["data"]["claim"]
    return claim


async def _post(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    claim_id: str,
    action: str,
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    return await client.post(
        f"/v1/worker/song-builds/{claim_id}/{action}", headers=headers, json=body
    )


async def _upload_row(db: asyncpg.Connection, song_id: str) -> Any:
    return await db.fetchrow("SELECT * FROM song_uploads WHERE song_id = $1", song_id)


# --- the switch -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "claim", None),
        ("POST", "c1/renew", None),
        ("GET", "c1/staged", None),
        ("POST", "c1/drive-file", {"file_id": "f1"}),
        ("POST", "c1/complete", {}),
        ("POST", "c1/fail", {"error": "boom"}),
    ],
)
async def test_song_builds_are_not_handed_over_while_the_switch_is_off(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    monkeypatch.setattr(get_settings(), "WORKER_SONG_BUILDS", False)
    res = await client.request(
        method, f"/v1/worker/song-builds/{path}", headers=headers, json=body
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "NOT_HANDED_TO_WORKER"


def test_the_switch_is_off_by_default() -> None:
    from api_deejaytools.config import Settings

    assert Settings.model_fields["WORKER_SONG_BUILDS"].default is False


# --- an upload with the switch on -------------------------------------------------


async def test_an_upload_wakes_the_worker_instead_of_building_here(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
    sent: list[tuple[dict[str, Any], str]],
) -> None:
    alice = await person("alice")
    song = await _upload(client, alice)
    await song_builds.wait_for_builds()
    await worker_queue.wait_for_sends()
    assert fake_drive.uploads == []  # nothing built here
    row = await _upload_row(db, song["id"])
    assert (row["status"], row["claim_id"]) == ("pending", None)
    assert sent == [
        (
            worker_queue.song_message(worker_queue.SONG_BUILD, song["id"]),
            f"song-build-{song['id']}",
        )
    ]


async def test_an_upload_with_the_switch_off_builds_here(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,
    sent: list[tuple[dict[str, Any], str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drive, "share_song_file", _no_share)
    alice = await person("alice")
    song = await _upload(client, alice)
    await song_builds.wait_for_builds()
    await worker_queue.wait_for_sends()
    assert sent == []
    assert len(fake_drive.uploads) == 1
    assert await _upload_row(db, song["id"]) is None


async def _no_share(file_id: str, emails: Any) -> Any:
    from mini_app_polis.google.drive import ShareResult

    return ShareResult(shared=[], failed=[])


# --- claim --------------------------------------------------------------------------


async def test_the_build_due_first_is_the_one_the_scheduler_wakes_the_worker_for(
    db: asyncpg.Connection,
) -> None:
    from api_deejaytools.database import _get_sessionmaker

    from .conftest import TEST_DATABASE_URL

    async with _get_sessionmaker(TEST_DATABASE_URL)() as session:
        assert await song_builds.next_due_song(session) is None
        await seed_song_build(db, "song-1")
        await seed_song_build(db, "song-2")
        await db.execute(
            "UPDATE song_uploads SET next_attempt_at = 1 WHERE song_id = 'song-2'"
        )
        assert await song_builds.next_due_song(session) == "song-2"
        # Not due yet: a retry waiting out its backoff.
        await db.execute(
            "UPDATE song_uploads SET next_attempt_at = $1",
            int(time.time() * 1000) + 60_000,
        )
        assert await song_builds.next_due_song(session) is None


async def test_a_claim_hands_out_what_the_worker_needs_to_build(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
    sent: list[tuple[dict[str, Any], str]],
) -> None:
    alice = await person("alice")
    song = await _upload(client, alice, routine_name="Blue Monday")
    before = int(time.time() * 1000)
    claim = await _claim(client, headers)
    assert claim is not None
    season = song_builds.season_year_now()
    assert claim["song_id"] == song["id"]
    assert claim["attempts"] == 0
    # Named as the build names it (the upload's partner is Pat Partner).
    assert claim["filename"] == f"Alice_PatPartner_Classic_{season}_BlueMonday_v01.mp3"
    assert claim["mime_type"] == "audio/mpeg"
    assert claim["folder_id"] == FOLDER
    assert fake_drive.folders == [(season, "Classic")]
    assert claim["drive_file_id"] is None
    assert claim["app_properties"] == {"deejaytools_song_id": song["id"]}
    assert claim["tags"]["title"] == "Alice & Pat Partner"
    assert claim["tags"]["artist"] == "Classic | Blue Monday"
    assert (claim["tags"]["year"], claim["tags"]["genre"]) == (season, "_Routine_")
    # The uploader; the partner has no address.
    assert len(claim["share_with"]) == 1
    assert claim["share_with"][0].startswith("alice.")
    assert claim["lease_expires_at"] >= before + claims.LEASE_MS
    # The claim and the reserved name are the build's own, on its row.
    row = await _upload_row(db, song["id"])
    assert (row["status"], row["claim_id"]) == ("running", claim["claim_id"])
    assert row["processed_filename"] == claim["filename"]
    assert row["drive_folder_id"] == FOLDER
    # Held: not handed out again.
    assert await _claim(client, headers) is None


async def test_a_claim_leaves_test_addresses_out_of_the_shares(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    await db.execute(
        "UPDATE users SET email = 'ada+clerk_test@example.test' WHERE id = 'build-user'"
    )
    claim = await _claim(client, headers)
    assert claim is not None
    assert claim["share_with"] == []


async def test_nothing_is_claimed_when_nothing_is_due_or_drive_is_not_configured(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _claim(client, headers) is None
    await seed_song_build(db)
    monkeypatch.setattr(drive, "drive_configured", lambda: False)
    assert await _claim(client, headers) is None
    row = await _upload_row(db, "song-1")
    assert (row["status"], row["claim_id"]) == ("pending", None)


async def test_a_file_already_in_drive_is_recorded_and_never_uploaded_again(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    # Uploaded by a claim that crashed before it recorded the file.
    await seed_song_build(db)
    fake_drive.existing["song-1"] = ("found-file", "found-folder")
    claim = await _claim(client, headers)
    assert claim is not None
    assert (claim["drive_file_id"], claim["folder_id"]) == (
        "found-file",
        "found-folder",
    )
    row = await _upload_row(db, "song-1")
    assert (row["drive_file_id"], row["drive_folder_id"]) == (
        "found-file",
        "found-folder",
    )
    assert fake_drive.folders == []


async def test_a_recorded_file_is_handed_to_the_next_claim_after_a_lost_lease(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    first = await _claim(client, headers)
    assert first is not None
    res = await _post(
        client, headers, first["claim_id"], "drive-file", {"file_id": "f1"}
    )
    assert res.status_code == 200, res.text
    # The worker died after recording the file: its lease runs out.
    await db.execute("UPDATE song_uploads SET updated_at = 0 WHERE song_id = 'song-1'")
    second = await _claim(client, headers)
    assert second is not None and second["claim_id"] != first["claim_id"]
    assert second["drive_file_id"] == "f1"
    assert second["filename"] == first["filename"]  # its reservation kept
    # The first claim can write nothing more.
    for action, body in (
        ("drive-file", {"file_id": "f2"}),
        ("complete", {}),
        ("fail", {"error": "late"}),
        ("renew", None),
    ):
        res = await _post(client, headers, first["claim_id"], action, body)
        assert res.status_code == 409, action
        assert res.json()["error"]["code"] == "LEASE_LOST"
    res = await client.get(
        f"/v1/worker/song-builds/{first['claim_id']}/staged", headers=headers
    )
    assert res.status_code == 409


async def test_a_build_whose_context_cannot_be_read_is_failed_as_the_build_fails(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    fake_drive.fail_find = RuntimeError("drive answered 503")
    assert await _claim(client, headers) is None
    # Nothing references the song: it is removed, as the build removes it.
    assert await db.fetchval("SELECT count(*) FROM songs WHERE id = 'song-1'") == 0


# --- the build ----------------------------------------------------------------------


async def test_the_worker_builds_the_song_end_to_end(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    claim = await _claim(client, headers)
    assert claim is not None
    claim_id = claim["claim_id"]

    staged = await client.get(
        f"/v1/worker/song-builds/{claim_id}/staged", headers=headers
    )
    assert staged.status_code == 200
    assert staged.headers["content-type"] == "application/octet-stream"
    assert staged.content == MP3

    res = await _post(client, headers, claim_id, "drive-file", {"file_id": "f1"})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {
        "claim_id": claim_id,
        "song_id": "song-1",
        "drive_file_id": "f1",
        "recorded": True,
    }
    assert (await _upload_row(db, "song-1"))["drive_file_id"] == "f1"

    res = await _post(client, headers, claim_id, "complete", {"duration_ms": 180000})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {
        "claim_id": claim_id,
        "song_id": "song-1",
        "built": True,
    }
    song = await db.fetchrow("SELECT * FROM songs WHERE id = 'song-1'")
    assert (song["drive_file_id"], song["drive_folder_id"]) == ("f1", FOLDER)
    assert song["processed_filename"] == claim["filename"]
    assert song["original_filename"] == "my routine.mp3"
    assert song["duration_ms"] == 180000
    assert await _upload_row(db, "song-1") is None
    assert fake_drive.uploads == [] and fake_drive.soft_deleted == []


async def test_a_completion_without_a_length_leaves_it_to_the_length_step(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    claim = await _claim(client, headers)
    assert claim is not None
    await _post(client, headers, claim["claim_id"], "drive-file", {"file_id": "f1"})
    res = await _post(client, headers, claim["claim_id"], "complete")
    assert res.status_code == 200, res.text
    song = await db.fetchrow("SELECT * FROM songs WHERE id = 'song-1'")
    assert (song["duration_ms"], song["duration_checked_at"]) == (None, None)


async def test_a_completion_queues_the_event_copies_still_missing(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    event_id = await insert_event(db)
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES ('sub-1', $1, 'song-1',"
        " 'build-user', 1)",
        event_id,
    )
    claim = await _claim(client, headers)
    assert claim is not None
    await _post(client, headers, claim["claim_id"], "drive-file", {"file_id": "f1"})
    res = await _post(client, headers, claim["claim_id"], "complete", {})
    assert res.status_code == 200, res.text
    kinds = await db.fetch("SELECT kind, submission_id FROM drive_jobs")
    assert [(r["kind"], r["submission_id"]) for r in kinds] == [("copy", "sub-1")]


async def test_a_completion_before_the_file_is_recorded_is_refused(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    claim = await _claim(client, headers)
    assert claim is not None
    res = await _post(client, headers, claim["claim_id"], "complete", {})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BAD_REQUEST"
    row = await _upload_row(db, "song-1")
    assert (row["status"], row["claim_id"]) == ("running", claim["claim_id"])


@pytest.mark.parametrize("body", [{"file_id": ""}, {"file_id": "f", "extra": 1}, {}])
async def test_a_drive_file_body_is_exactly_its_shape(
    client: httpx.AsyncClient, headers: dict[str, str], body: dict[str, Any]
) -> None:
    res = await _post(client, headers, "c1", "drive-file", body)
    assert res.status_code == 400


async def test_a_file_posted_again_keeps_the_first_and_trashes_a_second(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    claim = await _claim(client, headers)
    assert claim is not None
    claim_id = claim["claim_id"]
    await _post(client, headers, claim_id, "drive-file", {"file_id": "f1"})
    # The same file again (a retried request): nothing changes.
    res = await _post(client, headers, claim_id, "drive-file", {"file_id": "f1"})
    assert res.json()["data"]["recorded"] is False
    assert await db.fetchval("SELECT count(*) FROM drive_jobs") == 0
    # A second file: the first is kept, the second queued for trashing.
    res = await _post(client, headers, claim_id, "drive-file", {"file_id": "f2"})
    assert res.status_code == 200
    assert res.json()["data"]["drive_file_id"] == "f1"
    assert res.json()["data"]["recorded"] is False
    assert (await _upload_row(db, "song-1"))["drive_file_id"] == "f1"
    jobs = await db.fetch("SELECT kind, file_id FROM drive_jobs")
    assert [(j["kind"], j["file_id"]) for j in jobs] == [("trash", "f2")]


async def test_renewing_moves_the_lease_on(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    claim = await _claim(client, headers)
    assert claim is not None
    await db.execute("UPDATE song_uploads SET updated_at = 5 WHERE song_id = 'song-1'")
    res = await _post(client, headers, claim["claim_id"], "renew")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["song_id"] == "song-1"
    assert data["lease_expires_at"] >= claim["lease_expires_at"]
    assert (await _upload_row(db, "song-1"))["updated_at"] > 5
    # Renewed: not handed out again.
    assert await _claim(client, headers) is None


# --- failure ------------------------------------------------------------------------


async def test_a_failed_build_of_an_unreferenced_song_removes_it_and_its_file(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    claim = await _claim(client, headers)
    assert claim is not None
    await _post(client, headers, claim["claim_id"], "drive-file", {"file_id": "f1"})
    res = await _post(
        client, headers, claim["claim_id"], "fail", {"error": "share broke"}
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"claim_id": claim["claim_id"], "song_id": "song-1"}
    assert await db.fetchval("SELECT count(*) FROM songs WHERE id = 'song-1'") == 0
    assert fake_drive.soft_deleted == ["f1"]


async def test_a_failed_build_of_a_submitted_song_is_retried_keeping_its_file(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    headers: dict[str, str],
    fake_drive: FakeDrive,
) -> None:
    await seed_song_build(db)
    event_id = await insert_event(db)
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at) VALUES ('sub-1', $1, 'song-1',"
        " 'build-user', 1)",
        event_id,
    )
    claim = await _claim(client, headers)
    assert claim is not None
    await _post(client, headers, claim["claim_id"], "drive-file", {"file_id": "f1"})
    res = await _post(client, headers, claim["claim_id"], "fail", {"error": "boom"})
    assert res.status_code == 200, res.text
    row = await _upload_row(db, "song-1")
    assert (row["status"], row["claim_id"], row["attempts"]) == ("pending", None, 1)
    assert row["drive_file_id"] == "f1"
    assert row["last_error"] == "boom"
    assert row["next_attempt_at"] > int(time.time() * 1000)
    assert fake_drive.soft_deleted == []
    # Its retry reuses the file: the next claim hands it out, once due.
    await db.execute(
        "UPDATE song_uploads SET next_attempt_at = 0 WHERE song_id = 'song-1'"
    )
    retry = await _claim(client, headers)
    assert retry is not None and retry["drive_file_id"] == "f1"
    assert retry["attempts"] == 1
