"""``/v1/worker/...``: deejaytools-worker-cog's named key, the switches, and
claiming, completing and failing Drive jobs and the folder sweep against
real Postgres (ADR-0020)."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import scheduler, worker_queue
from api_deejaytools.services.drive_jobs import add_drive_job, processor

from .conftest import TEST_DATABASE_URL, Clerk, bearer
from .content_helpers import insert_event

KEY = "worker-key-current"
OLD_KEY = "worker-key-previous"
UNAUTHORIZED = {"error": {"code": "UNAUTHORIZED", "message": "Authentication required"}}
NOT_HANDED = "not_handed"
"""A kind the worker is not handed: every Drive job kind is handed over now,
so a row of a kind outside ``WORKER_KINDS`` stands for one."""


def now_ms() -> int:
    return int(time.time() * 1000)


@pytest.fixture
def worker_key(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The worker's key configured, both switches on; its header."""
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY", KEY)
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS", None)
    monkeypatch.setattr(settings, "WORKER_DRIVE_JOBS", True)
    monkeypatch.setattr(settings, "WORKER_FOLDER_SWEEP", True)
    return bearer(KEY)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict[str, Any], str]]:
    """Every message sent to the worker's queue, never reaching SQS."""
    calls: list[tuple[dict[str, Any], str]] = []

    def fake_send(message: dict[str, Any], dedup_id: str) -> bool:
        calls.append((message, dedup_id))
        return True

    monkeypatch.setattr(worker_queue, "send", fake_send)
    return calls


async def insert_job(
    db: asyncpg.Connection,
    job_id: str,
    kind: str = "trash",
    *,
    status: str = "pending",
    attempts: int = 0,
    updated_at: int | None = None,
) -> None:
    t = now_ms()
    await db.execute(
        "INSERT INTO drive_jobs (id, kind, file_id, status, attempts, "
        "next_attempt_at, created_at, updated_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        job_id,
        kind,
        f"file-{job_id}",
        status,
        attempts,
        t - 1000,
        t,
        t if updated_at is None else updated_at,
    )


async def job_row(db: asyncpg.Connection, job_id: str) -> asyncpg.Record:
    row = await db.fetchrow("SELECT * FROM drive_jobs WHERE id = $1", job_id)
    assert row is not None
    return row


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


# --- the named key --------------------------------------------------------------


async def test_the_worker_key_is_provisioned_as_a_machine_and_audited(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    res = await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    assert res.status_code == 200, res.text
    principal = await db.fetchrow(
        "SELECT id, kind, issuer FROM identity_principals WHERE subject = $1",
        "deejaytools-worker-cog",
    )
    assert principal["kind"] == "machine" and principal["issuer"] == "apikey"
    roles = await db.fetch(
        "SELECT role_name FROM identity_principal_roles WHERE principal_id = $1",
        principal["id"],
    )
    assert [r["role_name"] for r in roles] == ["deejaytools-worker"]
    audit = await db.fetchrow(
        "SELECT scope, allowed FROM identity_audit_events "
        "ORDER BY occurred_at DESC LIMIT 1"
    )
    assert (audit["scope"], audit["allowed"]) == ("deejaytools.worker.run", True)


async def test_the_previous_key_is_accepted_during_a_rotation(
    client: httpx.AsyncClient,
    worker_key: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        get_settings(), "DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS", OLD_KEY
    )
    res = await client.post("/v1/worker/drive-jobs/claim", headers=bearer(OLD_KEY))
    assert res.status_code == 200, res.text


@pytest.mark.parametrize(
    "headers", [{}, bearer("wrong"), {"Authorization": KEY}, bearer("")]
)
async def test_anything_but_the_key_is_a_401(
    client: httpx.AsyncClient, worker_key: dict[str, str], headers: dict[str, str]
) -> None:
    res = await client.post("/v1/worker/drive-jobs/claim", headers=headers)
    assert res.status_code == 401
    assert res.json() == UNAUTHORIZED


async def test_a_clerk_session_is_not_a_machine_key(
    client: httpx.AsyncClient,
    clerk: Clerk,
    person: Any,
    worker_key: dict[str, str],
) -> None:
    admin = await person("ada", admin=True)
    res = await client.post("/v1/worker/drive-jobs/claim", headers=admin.headers)
    assert res.status_code == 401


async def test_an_unset_key_refuses_every_call(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WORKER_COG_API_KEY", None)
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS", "x")
    for key in ("", "x", "anything"):
        res = await client.post("/v1/worker/drive-jobs/claim", headers=bearer(key))
        assert res.status_code == 401


async def test_the_key_opens_no_other_route(
    client: httpx.AsyncClient, worker_key: dict[str, str]
) -> None:
    res = await client.get("/v1/admin/drive-jobs", headers=worker_key)
    assert res.status_code == 401


# --- the switches ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "path", "body"),
    [
        ("WORKER_DRIVE_JOBS", "/v1/worker/drive-jobs/claim", None),
        ("WORKER_DRIVE_JOBS", "/v1/worker/drive-jobs/j1/complete", None),
        ("WORKER_DRIVE_JOBS", "/v1/worker/drive-jobs/j1/fail", {"error": "x"}),
        ("WORKER_FOLDER_SWEEP", "/v1/worker/folder-sweep/claim", None),
        ("WORKER_FOLDER_SWEEP", "/v1/worker/folder-sweep/c1/complete", {"trashed": 0}),
    ],
)
async def test_a_type_switched_off_is_not_handed_to_the_worker(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    await insert_job(db, "j1")
    monkeypatch.setattr(get_settings(), switch, False)
    res = await client.post(path, headers=worker_key, json=body)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "NOT_HANDED_TO_WORKER"
    assert (await job_row(db, "j1"))["status"] == "pending"


# --- Drive jobs -----------------------------------------------------------------


async def test_claim_takes_the_oldest_due_worker_job_with_a_lease(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_job(db, "other-1", NOT_HANDED)
    await insert_job(db, "trash-1")
    before = now_ms()
    res = await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    assert res.status_code == 200, res.text
    job = res.json()["data"]["job"]
    assert {k: job[k] for k in ("id", "kind", "file_id", "attempts")} == {
        "id": "trash-1",
        "kind": "trash",
        "file_id": "file-trash-1",
        "attempts": 0,
    }
    assert job["lease_expires_at"] >= before + processor.LEASE_TIMEOUT_MS
    assert (await job_row(db, "trash-1"))["status"] == "running"
    # Not the worker's kind: left for the scheduler.
    assert (await job_row(db, "other-1"))["status"] == "pending"

    res = await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    assert res.json()["data"] == {"job": None}


async def test_a_lease_that_ran_out_is_claimed_again(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    stale = now_ms() - processor.LEASE_TIMEOUT_MS - 1000
    await insert_job(db, "t1", status="running", updated_at=stale)
    res = await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    assert res.json()["data"]["job"]["id"] == "t1"


async def test_complete_marks_the_job_done(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_job(db, "t1")
    await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    res = await client.post("/v1/worker/drive-jobs/t1/complete", headers=worker_key)
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"id": "t1", "status": "done"}
    assert (await job_row(db, "t1"))["status"] == "done"


@pytest.mark.parametrize(
    ("status", "kind"),
    [("pending", "trash"), ("done", "trash"), ("running", NOT_HANDED)],
)
async def test_a_job_the_worker_does_not_hold_is_lease_lost(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    worker_key: dict[str, str],
    status: str,
    kind: str,
) -> None:
    await insert_job(db, "j1", kind, status=status)
    for action, body in (("complete", None), ("fail", {"error": "boom"})):
        res = await client.post(
            f"/v1/worker/drive-jobs/j1/{action}", headers=worker_key, json=body
        )
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "LEASE_LOST"
    assert (await job_row(db, "j1"))["status"] == status


async def test_fail_retries_with_backoff(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_job(db, "t1")
    await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    before = now_ms()
    res = await client.post(
        "/v1/worker/drive-jobs/t1/fail",
        headers=worker_key,
        json={"error": "drive 503"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"id": "t1"}
    row = await job_row(db, "t1")
    assert (row["status"], row["attempts"], row["last_error"]) == (
        "pending",
        1,
        "drive 503",
    )
    assert row["next_attempt_at"] >= before + processor.backoff_ms(1)


async def test_a_refused_job_fails_at_once(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_job(db, "t1")
    await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    res = await client.post(
        "/v1/worker/drive-jobs/t1/fail",
        headers=worker_key,
        json={"error": "file not found", "refused": True},
    )
    assert res.status_code == 200
    row = await job_row(db, "t1")
    assert (row["status"], row["attempts"]) == ("failed", 1)


async def test_the_last_attempt_fails_the_job(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_job(db, "t1", attempts=processor.MAX_ATTEMPTS - 1)
    await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    await client.post(
        "/v1/worker/drive-jobs/t1/fail", headers=worker_key, json={"error": "x"}
    )
    assert (await job_row(db, "t1"))["status"] == "failed"


async def test_fail_needs_an_error(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_job(db, "t1")
    await client.post("/v1/worker/drive-jobs/claim", headers=worker_key)
    res = await client.post(
        "/v1/worker/drive-jobs/t1/fail", headers=worker_key, json={"error": ""}
    )
    assert res.status_code == 400
    assert (await job_row(db, "t1"))["status"] == "running"


async def test_the_scheduler_leaves_the_workers_kinds_alone(
    db: asyncpg.Connection,
    session: AsyncSession,
    worker_key: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []

    async def fake_run(_db: AsyncSession, job: Any) -> None:
        ran.append(job.kind)

    monkeypatch.setattr(processor, "_run_job", fake_run)
    await insert_job(db, "other-1", NOT_HANDED)
    for kind in sorted(worker_queue.WORKER_KINDS):
        await insert_job(db, f"{kind}-1", kind)
    result = await processor.process_drive_jobs(session)
    assert ran == [NOT_HANDED] and result["claimed"] == 1
    for kind in worker_queue.WORKER_KINDS:
        assert (await job_row(db, f"{kind}-1"))["status"] == "pending"

    # Switched off, the scheduler runs every kind, as before.
    monkeypatch.setattr(get_settings(), "WORKER_DRIVE_JOBS", False)
    await processor.process_drive_jobs(session, limit=len(worker_queue.WORKER_KINDS))
    assert sorted(ran) == sorted({NOT_HANDED, *worker_queue.WORKER_KINDS})


# --- enqueueing -----------------------------------------------------------------


async def test_a_trash_job_wakes_the_worker_once_committed(
    db: asyncpg.Connection,
    session: AsyncSession,
    worker_key: dict[str, str],
    sent: list[tuple[dict[str, Any], str]],
) -> None:
    add_drive_job(session, "trash", file_id="f1")
    assert sent == []
    await session.commit()
    await worker_queue.wait_for_sends()
    (job_id,) = (
        r["id"] for r in await db.fetch("SELECT id FROM drive_jobs WHERE kind='trash'")
    )
    assert sent == [
        (
            {
                "type": "deejaytools.drive-job",
                "version": 1,
                "payload": {"job_type": "trash", "job_id": job_id},
            },
            job_id,
        )
    ]


async def test_a_rolled_back_job_wakes_nobody(
    session: AsyncSession,
    worker_key: dict[str, str],
    sent: list[tuple[dict[str, Any], str]],
) -> None:
    add_drive_job(session, "trash", file_id="f1")
    await session.rollback()
    await worker_queue.wait_for_sends()
    assert sent == []


async def test_nothing_is_sent_while_the_switch_is_off(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[tuple[dict[str, Any], str]],
) -> None:
    monkeypatch.setattr(get_settings(), "WORKER_DRIVE_JOBS", False)
    add_drive_job(session, "trash", file_id="f1")
    await session.commit()
    await worker_queue.wait_for_sends()
    assert sent == []


# --- the folder sweep -----------------------------------------------------------


async def test_sweep_claim_hands_over_the_folders_to_keep(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await insert_event(db, name="Swing Fling", start_date="2026-05-01")
    res = await client.post("/v1/worker/folder-sweep/claim", headers=worker_key)
    assert res.status_code == 200, res.text
    claim = res.json()["data"]["claim"]
    assert claim["keep"] == [{"season": "2026", "name": "Swing Fling"}]
    assert claim["limit"] == scheduler.EVENT_FOLDER_SWEEP_LIMIT
    assert claim["lease_expires_at"] > now_ms()

    # Held: a second claim gets nothing until it is released.
    res = await client.post("/v1/worker/folder-sweep/claim", headers=worker_key)
    assert res.json()["data"] == {"claim": None}

    res = await client.post(
        f"/v1/worker/folder-sweep/{claim['claim_id']}/complete",
        headers=worker_key,
        json={"trashed": 1},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"claim_id": claim["claim_id"], "trashed": 1}
    res = await client.post("/v1/worker/folder-sweep/claim", headers=worker_key)
    assert res.json()["data"]["claim"] is not None


async def test_a_sweep_lease_that_ran_out_is_claimed_again(
    client: httpx.AsyncClient, db: asyncpg.Connection, worker_key: dict[str, str]
) -> None:
    await db.execute(
        "INSERT INTO worker_leases (name, claim_id, expires_at) "
        "VALUES ('folder_sweep', 'old', $1)",
        now_ms() - 1,
    )
    res = await client.post("/v1/worker/folder-sweep/claim", headers=worker_key)
    claim_id = res.json()["data"]["claim"]["claim_id"]
    assert claim_id != "old"
    res = await client.post(
        "/v1/worker/folder-sweep/old/complete",
        headers=worker_key,
        json={"trashed": 0},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LEASE_LOST"


async def test_a_sweep_at_its_limit_is_due_again_soon(
    client: httpx.AsyncClient,
    worker_key: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[bool] = []
    monkeypatch.setattr(
        scheduler, "note_event_folder_sweep_backlog", lambda: noted.append(True)
    )
    for trashed, expected in ((0, []), (scheduler.EVENT_FOLDER_SWEEP_LIMIT, [True])):
        res = await client.post("/v1/worker/folder-sweep/claim", headers=worker_key)
        claim_id = res.json()["data"]["claim"]["claim_id"]
        await client.post(
            f"/v1/worker/folder-sweep/{claim_id}/complete",
            headers=worker_key,
            json={"trashed": trashed},
        )
        assert noted == expected


async def test_sweep_complete_needs_a_count(
    client: httpx.AsyncClient, worker_key: dict[str, str]
) -> None:
    res = await client.post(
        "/v1/worker/folder-sweep/c1/complete", headers=worker_key, json={}
    )
    assert res.status_code == 400
