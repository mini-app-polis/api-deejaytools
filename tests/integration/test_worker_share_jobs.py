"""``share_event_folder``, ``unshare_event_folder``, ``share_song`` and
``move_user_shares`` handed to deejaytools-worker-cog (ADR-0020) against real
Postgres: the claim hands over what each runner reads before its Drive calls,
the completion records what the runner records after them, and the API makes
no Drive call for them."""

from __future__ import annotations

import time
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.services import drive, worker_queue

from .conftest import bearer
from .content_helpers import insert_event, insert_song

KEY = "worker-key-share"
CLAIM = "/v1/worker/drive-jobs/claim"
USER = "usr_dj"
EMAIL = "dj@example.com"


@pytest.fixture
def worker_key(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The worker's key configured and Drive jobs handed over; its header."""
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY", KEY)
    monkeypatch.setattr(settings, "WORKER_DRIVE_JOBS", True)
    return bearer(KEY)


@pytest.fixture
def no_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive is the worker's now: any call from the API fails the test."""

    async def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the API called Drive for a worker kind")

    for name in (
        "ensure_event_folder",
        "share_with_reader",
        "share_song_file",
        "remove_reader",
    ):
        monkeypatch.setattr(drive, name, refuse)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every message sent to the worker's queue, never reaching SQS."""
    calls: list[dict[str, Any]] = []

    def fake_send(message: dict[str, Any], _dedup_id: str) -> bool:
        calls.append(message)
        return True

    monkeypatch.setattr(worker_queue, "send", fake_send)
    return calls


# --- seeding --------------------------------------------------------------------


async def insert_user(
    db: asyncpg.Connection, user_id: str = USER, email: str = EMAIL
) -> None:
    await db.execute(
        "INSERT INTO users (id, email, created_at, updated_at) VALUES ($1, $2, 1, 1)",
        user_id,
        email,
    )


async def grant(
    db: asyncpg.Connection, event_id: str, user_id: str = USER, role: str = "dj"
) -> None:
    await db.execute(
        "INSERT INTO event_staff_grants (event_id, user_id, role, granted_by,"
        " granted_at) VALUES ($1, $2, $3, $2, 1)",
        event_id,
        user_id,
        role,
    )


async def add_share_job(
    db: asyncpg.Connection,
    kind: str,
    *,
    job_id: str = "job_1",
    event_id: str | None = None,
    user_id: str | None = USER,
    file_id: str | None = None,
    previous_email: str | None = None,
    status: str = "pending",
    next_attempt_at: int | None = None,
) -> None:
    t = int(time.time() * 1000)
    await db.execute(
        "INSERT INTO drive_jobs (id, kind, event_id, user_id, file_id,"
        " previous_email, status, attempts, next_attempt_at, created_at,"
        " updated_at) VALUES ($1, $2, $3, $4, $5, $6, $7, 0, $8, $9, $9)",
        job_id,
        kind,
        event_id,
        user_id,
        file_id,
        previous_email,
        status,
        t - 1000 if next_attempt_at is None else next_attempt_at,
        t,
    )


async def seed_share_job(
    db: asyncpg.Connection, kind: str, *, status: str = "pending"
) -> None:
    """A job of ``kind`` with something to do, as ``job_1``: a DJ on an event
    for a folder share; a former DJ with a recorded folder for an unshare; a
    song file with a partner for a song share; a DJ whose email changed, with
    a recorded folder and a song file, for a move."""
    await insert_user(db)
    event_id = await insert_event(db)
    if kind in ("share_event_folder", "move_user_shares"):
        await grant(db, event_id)
    if kind in ("unshare_event_folder", "move_user_shares"):
        await add_share_job(
            db,
            "share_event_folder",
            job_id="share_done",
            event_id=event_id,
            file_id="folder_1",
            status="done",
        )
    if kind in ("share_song", "move_user_shares"):
        await db.execute(
            "INSERT INTO partners (id, user_id, first_name, last_name, email,"
            " created_at, updated_at) VALUES ('ptn_1', $1, 'Pat', 'P',"
            " 'pat@example.com', 1, 1)",
            USER,
        )
        await insert_song(
            db, USER, song_id="song_1", partner_id="ptn_1", drive_file_id="song_file_1"
        )
    await add_share_job(
        db,
        kind,
        event_id=None if kind in ("share_song", "move_user_shares") else event_id,
        user_id=None if kind == "share_song" else USER,
        file_id="song_file_1" if kind == "share_song" else None,
        previous_email="old@example.com" if kind == "move_user_shares" else None,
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
    body: dict[str, Any] | None = None,
    job_id: str = "job_1",
) -> httpx.Response:
    return await client.post(
        f"/v1/worker/drive-jobs/{job_id}/complete", headers=headers, json=body
    )


async def job(db: asyncpg.Connection, job_id: str = "job_1") -> asyncpg.Record:
    row = await db.fetchrow("SELECT * FROM drive_jobs WHERE id = $1", job_id)
    assert row is not None
    return row


async def queued(db: asyncpg.Connection, kind: str) -> list[tuple[str, str]]:
    rows = await db.fetch(
        "SELECT event_id, user_id FROM drive_jobs WHERE kind = $1 AND status ="
        " 'pending' ORDER BY event_id",
        kind,
    )
    return [(r["event_id"], r["user_id"]) for r in rows]


async def event_id_of(db: asyncpg.Connection) -> str:
    event_id: str = await db.fetchval("SELECT id FROM events")
    return event_id


# --- the claim ------------------------------------------------------------------


async def test_a_folder_share_claim_names_the_folder_and_the_address(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "share_event_folder")
    claimed = await claim(client, worker_key)
    assert (claimed["id"], claimed["kind"], claimed["file_id"]) == (
        "job_1",
        "share_event_folder",
        None,
    )
    assert claimed["context"] == {
        "event_id": await event_id_of(db),
        "user_id": USER,
        "email": EMAIL,
        "season_year": "2026",
        "event_name": "Swing Fling",
    }
    assert (await job(db))["status"] == "running"


async def test_an_unshare_claim_names_the_folders_the_shares_recorded(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "unshare_event_folder")
    event_id = await event_id_of(db)
    # A former folder of the event, and one the DJ still reaches through
    # another event, which is kept.
    await add_share_job(
        db,
        "share_event_folder",
        job_id="share_old",
        event_id=event_id,
        file_id="folder_0",
        status="done",
    )
    other = await insert_event(db, name="Other")
    await grant(db, other)
    for job_id, event in (("share_kept", event_id), ("share_other", other)):
        await add_share_job(
            db,
            "share_event_folder",
            job_id=job_id,
            event_id=event,
            file_id="folder_kept",
            status="done",
        )
    claimed = await claim(client, worker_key)
    assert claimed["kind"] == "unshare_event_folder"
    assert claimed["context"] == {
        "event_id": event_id,
        "user_id": USER,
        "email": EMAIL,
        "folder_ids": ["folder_0", "folder_1"],
    }


async def test_a_song_share_claim_names_the_file_and_the_partner(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "share_song")
    claimed = await claim(client, worker_key)
    assert (claimed["kind"], claimed["file_id"]) == ("share_song", "song_file_1")
    assert claimed["context"] == {
        "song_id": "song_1",
        "file_id": "song_file_1",
        "email": "pat@example.com",
    }


async def test_a_move_claim_names_both_addresses_and_what_to_move(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "move_user_shares")
    claimed = await claim(client, worker_key)
    assert claimed["kind"] == "move_user_shares"
    assert claimed["context"] == {
        "user_id": USER,
        "previous_email": "old@example.com",
        "email": EMAIL,
        "folder_ids": ["folder_1"],
        "song_file_ids": ["song_file_1"],
    }
    # The folders are queued for re-sharing at the completion, and the old
    # address is kept until then.
    assert await queued(db, "share_event_folder") == []
    assert (await job(db))["previous_email"] == "old@example.com"


async def _no_folder_role(db: asyncpg.Connection) -> None:
    await db.execute("DELETE FROM event_staff_grants")


async def _test_address(db: asyncpg.Connection) -> None:
    await db.execute("UPDATE users SET email = 'e2e-dj+clerk_test@deejaytools.com'")


async def _role_held(db: asyncpg.Connection) -> None:
    await grant(db, await event_id_of(db))


async def _no_recorded_folder(db: asyncpg.Connection) -> None:
    await db.execute("DELETE FROM drive_jobs WHERE id = 'share_done'")


async def _no_partner_email(db: asyncpg.Connection) -> None:
    await db.execute("UPDATE partners SET email = NULL")


async def _song_deleted(db: asyncpg.Connection) -> None:
    await db.execute("UPDATE songs SET deleted_at = 1")


async def _email_changed_back(db: asyncpg.Connection) -> None:
    await db.execute("UPDATE users SET email = 'Old@Example.com'")


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("share_event_folder", _no_folder_role),
        ("share_event_folder", _test_address),
        ("unshare_event_folder", _role_held),
        ("unshare_event_folder", _no_recorded_folder),
        ("share_song", _no_partner_email),
        ("share_song", _song_deleted),
        ("move_user_shares", _email_changed_back),
    ],
    ids=lambda v: v if isinstance(v, str) else v.__name__.strip("_"),
)
async def test_a_job_with_nothing_to_do_is_done_at_the_claim(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
    change: Any,
) -> None:
    # As its runner returns early; the next due job is claimed instead.
    await seed_share_job(db, kind)
    await change(db)
    await db.execute("UPDATE drive_jobs SET next_attempt_at = 1 WHERE id = 'job_1'")
    await add_share_job(db, "trash", job_id="job_2", user_id=None, file_id="f1")
    claimed = await claim(client, worker_key)
    assert claimed["id"] == "job_2"
    row = await job(db)
    assert row["status"] == "done"
    # A move with nothing to do forgets the old address, as its runner does.
    assert row["previous_email"] is None


async def test_a_folder_share_for_someone_without_an_address_is_refused_at_the_claim(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "share_event_folder")
    await db.execute("UPDATE users SET email = ''")
    assert await claim(client, worker_key) is None
    row = await job(db)
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert row["last_error"] == (
        f"share_event_folder: user {USER} has no email address to share the "
        "event folder with"
    )


async def test_a_move_without_its_old_address_is_failed_as_the_runner_would(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await insert_user(db)
    await add_share_job(db, "move_user_shares")
    assert await claim(client, worker_key) is None
    row = await job(db)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "has no previous_email" in row["last_error"]


# --- the completion -------------------------------------------------------------


async def test_a_folder_share_completed_records_the_folder(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "share_event_folder")
    await claim(client, worker_key)
    res = await complete(client, worker_key, {"result": {"folder_id": "folder_9"}})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"id": "job_1", "status": "done"}
    row = await job(db)
    assert (row["status"], row["file_id"]) == ("done", "folder_9")
    assert await queued(db, "unshare_event_folder") == []


async def test_a_folder_share_revoked_meanwhile_queues_another_unshare(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    sent: list[dict[str, Any]],
) -> None:
    await seed_share_job(db, "share_event_folder")
    await claim(client, worker_key)
    await db.execute("DELETE FROM event_staff_grants")
    res = await complete(client, worker_key, {"result": {"folder_id": "folder_9"}})
    assert res.status_code == 200, res.text
    assert (await job(db))["file_id"] == "folder_9"
    assert await queued(db, "unshare_event_folder") == [(await event_id_of(db), USER)]
    # The unshare is the worker's too: it is woken for it.
    await worker_queue.wait_for_sends()
    assert [m["payload"]["job_type"] for m in sent] == ["unshare_event_folder"]


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("share_event_folder", None),
        ("share_event_folder", {"result": None}),
        ("share_event_folder", {"result": {"file_id": "folder_9"}}),
        ("share_event_folder", {"result": {"folder_id": ""}}),
        ("move_user_shares", None),
        ("move_user_shares", {"result": {"folder_id": "folder_9"}}),
        (
            "move_user_shares",
            {"result": {"moved": [{"kind": "file", "file_id": "f", "removed": 1}]}},
        ),
    ],
)
async def test_a_completion_without_its_result_is_refused(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
    body: dict[str, Any] | None,
) -> None:
    await seed_share_job(db, kind)
    await claim(client, worker_key)
    res = await complete(client, worker_key, body)
    assert res.status_code == 400, res.text
    row = await job(db)
    assert (row["status"], row["file_id"]) == ("running", None)
    assert row["previous_email"] == (
        "old@example.com" if kind == "move_user_shares" else None
    )
    assert await queued(db, "share_event_folder") == []


@pytest.mark.parametrize("kind", ["unshare_event_folder", "share_song"])
async def test_an_unshare_or_song_share_completed_records_nothing_else(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
) -> None:
    await seed_share_job(db, kind)
    await claim(client, worker_key)
    before = await db.fetchval("SELECT count(*) FROM drive_jobs")
    res = await complete(client, worker_key)
    assert res.status_code == 200, res.text
    row = await job(db)
    assert row["status"] == "done"
    assert row["file_id"] == ("song_file_1" if kind == "share_song" else None)
    assert await db.fetchval("SELECT count(*) FROM drive_jobs") == before


async def test_a_move_completed_queues_the_reshares_and_forgets_the_old_address(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    sent: list[dict[str, Any]],
) -> None:
    await seed_share_job(db, "move_user_shares")
    await claim(client, worker_key)
    moved = [
        {"kind": "folder", "file_id": "folder_1", "removed": 1},
        {"kind": "song_file", "file_id": "song_file_1", "removed": 1, "shared": False},
    ]
    res = await complete(client, worker_key, {"result": {"moved": moved}})
    assert res.status_code == 200, res.text
    row = await job(db)
    assert (row["status"], row["previous_email"]) == ("done", None)
    assert await queued(db, "share_event_folder") == [(await event_id_of(db), USER)]
    await worker_queue.wait_for_sends()
    assert [m["payload"]["job_type"] for m in sent] == ["share_event_folder"]


async def test_a_move_whose_lease_ran_out_records_nothing(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_share_job(db, "move_user_shares")
    res = await complete(client, worker_key, {"result": {"moved": []}})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LEASE_LOST"
    row = await job(db)
    assert (row["status"], row["previous_email"]) == ("pending", "old@example.com")
    assert await queued(db, "share_event_folder") == []


@pytest.mark.parametrize(
    "kind",
    ["share_event_folder", "unshare_event_folder", "share_song", "move_user_shares"],
)
async def test_a_refusal_fails_the_job_at_once(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
) -> None:
    # The worker classifies Drive's answer (invalidSharingRequest,
    # appNotAuthorizedToChild) as the runner does, and reports it refused.
    await seed_share_job(db, kind)
    await claim(client, worker_key)
    res = await client.post(
        "/v1/worker/drive-jobs/job_1/fail",
        headers=worker_key,
        json={"error": f"{kind}: refused", "refused": True},
    )
    assert res.status_code == 200, res.text
    row = await job(db)
    assert (row["status"], row["attempts"]) == ("failed", 1)
