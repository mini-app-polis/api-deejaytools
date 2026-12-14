"""``copy``, ``rename`` and ``move`` handed to deejaytools-worker-cog
(ADR-0020) against real Postgres: the claim hands over what each runner
reads, the completion records what the runner records, and a copy that lost
its submission is queued for trashing rather than deleted here."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import drive, worker_queue
from api_deejaytools.services.drive_jobs import processor

from .conftest import TEST_DATABASE_URL, bearer
from .test_drive_jobs_processor import add_job, copy_id, job, seed_submission

KEY = "worker-key-copy"
CLAIM = "/v1/worker/drive-jobs/claim"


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
        "copy_song_to_event_folder",
        "rename_file",
        "move_event_copy",
        "soft_delete",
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


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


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


async def trash_jobs(db: asyncpg.Connection) -> list[str]:
    rows = await db.fetch("SELECT file_id FROM drive_jobs WHERE kind = 'trash'")
    return [r["file_id"] for r in rows]


# --- the claim ------------------------------------------------------------------


async def test_a_copy_claim_hands_over_the_copy_the_runner_would_make(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(db)
    await add_job(db)
    claimed = await claim(client, worker_key)
    assert (claimed["id"], claimed["kind"], claimed["file_id"]) == (
        "job_1",
        "copy",
        None,
    )
    assert claimed["context"] == {
        "submission_id": "sub_1",
        "source_file_id": "source_file_1",
        "filename": "2026_Classic.mp3",
        "season_year": "2027",
        "event_name": "Spring Classic",
        "division": "Classic",
        "subfolder": "",
    }
    assert (await job(db))["status"] == "running"


async def test_a_move_claim_names_the_round_folder_and_the_new_division(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(
        db,
        already_copied="copy_file_1",
        processed_filename="Joe_Stephanie_Sophisticated_2026_v01.mp3",
        division="Sophisticated",
        submission_division="Masters",
        submission_round="finals_only",
    )
    await add_job(db, kind="move")
    claimed = await claim(client, worker_key)
    assert claimed["context"] == {
        "submission_id": "sub_1",
        "file_id": "copy_file_1",
        "filename": "Joe_Stephanie_Masters_2026_v01.mp3",
        "season_year": "2027",
        "event_name": "Spring Classic",
        "division": "Masters",
        "subfolder": "Finals",
    }


async def test_a_rename_claim_names_the_copy_and_its_name(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(
        db,
        already_copied="copy_file_1",
        processed_filename="Joe_Stephanie_Sophisticated_2026_v01.mp3",
        division="Sophisticated",
        submission_division="Masters",
    )
    await add_job(db, kind="rename")
    claimed = await claim(client, worker_key)
    assert claimed["context"] == {
        "submission_id": "sub_1",
        "file_id": "copy_file_1",
        "filename": "Joe_Stephanie_Masters_2026_v01.mp3",
    }


@pytest.mark.parametrize(
    ("kind", "seed"),
    [
        ("copy", {"already_copied": "copy_file_1"}),
        ("copy", {"drive_file_id": None}),
        ("copy", None),
        ("rename", {}),
        ("rename", None),
        ("move", {}),
        ("move", None),
    ],
)
async def test_a_job_with_nothing_to_do_is_done_at_the_claim(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
    seed: dict[str, Any] | None,
) -> None:
    # As its runner returns early: the submission is gone, a copy is already
    # recorded or not made yet, or the song has no file yet. The next due
    # job is claimed instead.
    if seed is not None:
        await seed_submission(db, **seed)
    await add_job(db, kind=kind, next_attempt_at=1)
    await add_job(db, job_id="job_2", kind="trash", submission_id=None, file_id="f1")
    claimed = await claim(client, worker_key)
    assert claimed["id"] == "job_2"
    assert (await job(db))["status"] == "done"


async def test_a_job_without_its_submission_id_is_failed_as_the_runner_would(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await add_job(db, kind="move", submission_id=None)
    assert await claim(client, worker_key) is None
    row = await job(db)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "has no submission_id" in row["last_error"]


# --- the completion -------------------------------------------------------------


async def test_a_copy_completed_is_recorded_once(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(db)
    await add_job(db)
    await claim(client, worker_key)
    res = await complete(client, worker_key, {"result": {"file_id": "copy_file_9"}})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"id": "job_1", "status": "done"}
    assert await copy_id(db) == "copy_file_9"
    assert (await job(db))["status"] == "done"
    assert await trash_jobs(db) == []

    # Completing again: the claim is gone, nothing is recorded twice.
    res = await complete(client, worker_key, {"result": {"file_id": "copy_file_x"}})
    assert res.status_code == 409
    assert await copy_id(db) == "copy_file_9"


async def test_a_copy_completed_without_its_copy_is_refused(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(db)
    await add_job(db)
    await claim(client, worker_key)
    for body in (None, {}, {"result": None}):
        res = await complete(client, worker_key, body)
        assert res.status_code == 400, res.text
        assert res.json()["error"]["code"] == "BAD_REQUEST"
    res = await complete(client, worker_key, {"result": {"file_id": ""}})
    assert res.status_code == 400
    assert (await job(db))["status"] == "running"
    assert await copy_id(db) is None


async def test_a_copy_that_lost_to_another_is_queued_for_trashing(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    sent: list[dict[str, Any]],
) -> None:
    await seed_submission(db)
    await add_job(db)
    await claim(client, worker_key)
    # Another run recorded its copy meanwhile.
    await db.execute(
        "UPDATE event_song_submissions SET drive_copy_file_id = 'copy_other'"
    )
    res = await complete(client, worker_key, {"result": {"file_id": "copy_stray"}})
    assert res.status_code == 200, res.text
    assert await copy_id(db) == "copy_other"
    assert await trash_jobs(db) == ["copy_stray"]
    assert (await job(db))["status"] == "done"
    # The trash job is the worker's too: it is woken for it.
    await worker_queue.wait_for_sends()
    assert [m["payload"]["job_type"] for m in sent] == ["trash"]


async def test_a_copy_whose_submission_was_deleted_is_queued_for_trashing(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(db)
    await add_job(db)
    await claim(client, worker_key)
    await db.execute("DELETE FROM event_song_submissions WHERE id = 'sub_1'")
    res = await complete(client, worker_key, {"result": {"file_id": "copy_stray"}})
    assert res.status_code == 200, res.text
    assert await trash_jobs(db) == ["copy_stray"]


async def test_a_reused_copy_already_recorded_is_kept(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    await seed_submission(db)
    await add_job(db)
    await claim(client, worker_key)
    # An overlapping run found the same tagged copy and recorded it first.
    await db.execute(
        "UPDATE event_song_submissions SET drive_copy_file_id = 'copy_file_1'"
    )
    res = await complete(
        client, worker_key, {"result": {"file_id": "copy_file_1", "reused": True}}
    )
    assert res.status_code == 200, res.text
    assert await copy_id(db) == "copy_file_1"
    assert await trash_jobs(db) == []


async def test_a_copy_whose_lease_ran_out_is_not_recorded(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
) -> None:
    # Reclaimed and pending again: its next run reuses the tagged copy.
    await seed_submission(db)
    await add_job(db)
    res = await complete(client, worker_key, {"result": {"file_id": "copy_file_1"}})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LEASE_LOST"
    assert await copy_id(db) is None
    assert await trash_jobs(db) == []


@pytest.mark.parametrize("kind", ["rename", "move"])
async def test_a_rename_or_move_completed_is_done_and_records_nothing_else(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
) -> None:
    await seed_submission(db, already_copied="copy_file_1")
    await add_job(db, kind=kind)
    await claim(client, worker_key)
    res = await complete(client, worker_key)
    assert res.status_code == 200, res.text
    assert (await job(db))["status"] == "done"
    assert await copy_id(db) == "copy_file_1"
    assert await trash_jobs(db) == []


@pytest.mark.parametrize("kind", ["copy", "rename", "move"])
async def test_a_failure_is_retried_with_backoff(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    no_drive: None,
    kind: str,
) -> None:
    await seed_submission(db, already_copied=None if kind == "copy" else "c1")
    await add_job(db, kind=kind)
    await claim(client, worker_key)
    before = processor.backoff_ms(1)
    res = await client.post(
        "/v1/worker/drive-jobs/job_1/fail",
        headers=worker_key,
        json={"error": "drive 503"},
    )
    assert res.status_code == 200, res.text
    row = await job(db)
    assert (row["status"], row["attempts"], row["last_error"]) == (
        "pending",
        1,
        "drive 503",
    )
    assert row["next_attempt_at"] >= row["updated_at"] + before
