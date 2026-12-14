"""api-deejaytools answers every interaction deejaytools-worker-cog's
contract pins (tests/fixtures/worker_contract.json), against real Postgres:
the provider's side of the consumer-driven contract (ADR-0020)."""

from __future__ import annotations

import time
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.routers import worker

from ..worker_contract import CONTRACT, mismatches
from .conftest import bearer
from .content_helpers import insert_event
from .test_drive_jobs_processor import add_job, seed_submission
from .test_worker_fx_jobs import seed_fx_job
from .test_worker_share_jobs import seed_share_job

KEY = "contract-worker-key"
INTERACTIONS = CONTRACT["interactions"]


async def _given(
    state: str, db: asyncpg.Connection, client: httpx.AsyncClient
) -> dict[str, str]:
    """Bring about the interaction's ``given`` state; the path's values."""
    now = int(time.time() * 1000)
    values = {"job_id": "job-1", "claim_id": "claim-1"}
    if state in ("a due trash job", "a claimed trash job"):
        await db.execute(
            "INSERT INTO drive_jobs (id, kind, file_id, status, attempts, "
            "next_attempt_at, created_at, updated_at) "
            "VALUES ('job-1', 'trash', 'file-1', $1, 0, $2, $2, $2)",
            "running" if state == "a claimed trash job" else "pending",
            now - 1000,
        )
    elif state.startswith(("a due ", "a claimed ")) and state.split()[2] in (
        "share_event_folder",
        "unshare_event_folder",
        "share_song",
        "move_user_shares",
    ):
        # A share job with something to do (seed_share_job).
        await seed_share_job(
            db,
            state.split()[2],
            status="running" if state.startswith("a claimed ") else "pending",
        )
        values["job_id"] = "job_1"
    elif state.startswith(("a due ", "a claimed ")) and state.split()[2] in (
        "build_fx_song",
        "retag_fx_song",
        "place_event_fx",
    ):
        # An FX job with something to do (seed_fx_job).
        await seed_fx_job(
            db,
            state.split()[2],
            status="running" if state.startswith("a claimed ") else "pending",
        )
        values["job_id"] = "job_1"
    elif state.startswith(("a due ", "a claimed ")) and state.endswith(" job"):
        # A copy, rename or move job, for a submission with a source file
        # and, for a rename or move, a recorded copy.
        kind = state.split()[2]
        await seed_submission(
            db, already_copied=None if kind == "copy" else "copy-file-1"
        )
        await add_job(
            db,
            job_id="job-1",
            kind=kind,
            status="running" if state.startswith("a claimed ") else "pending",
            next_attempt_at=now - 1000,
        )
    elif state == "an event":
        await insert_event(db)
    elif state == "a claimed sweep":
        res = await client.post("/v1/worker/folder-sweep/claim", headers=bearer(KEY))
        values["claim_id"] = res.json()["data"]["claim"]["claim_id"]
    elif state == "switches off":
        settings = get_settings()
        settings.WORKER_DRIVE_JOBS = False
        settings.WORKER_FOLDER_SWEEP = False
    else:
        assert state in ("nothing due", "a wrong key"), state
    return values


def test_every_route_the_worker_calls_is_in_the_contract() -> None:
    routes = {
        (method, route.path)
        for route in worker.router.routes
        for method in getattr(route, "methods", ())
    }
    pinned = {
        (i["method"], i["path"].replace("{job_id}", "{id}")) for i in INTERACTIONS
    }
    assert routes == pinned


@pytest.mark.parametrize("interaction", INTERACTIONS, ids=lambda i: i["name"])
async def test_the_api_answers_the_interaction(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    interaction: dict[str, Any],
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY", KEY)
    monkeypatch.setattr(settings, "WORKER_DRIVE_JOBS", True)
    monkeypatch.setattr(settings, "WORKER_FOLDER_SWEEP", True)
    values = await _given(interaction["given"], db, client)
    key = "not-the-key" if interaction["given"] == "a wrong key" else KEY
    res = await client.request(
        interaction["method"],
        interaction["path"].format(**values),
        headers={CONTRACT["auth"]["header"]: f"{CONTRACT['auth']['scheme']} {key}"},
        json=interaction.get("body"),
    )
    assert res.status_code == interaction["status"], res.text
    if "error" in interaction:
        assert res.json()["error"]["code"] == interaction["error"]
    elif "content_type" in interaction:
        # The body is the bytes themselves, not the envelope.
        assert res.headers["content-type"] == interaction["content_type"]
        assert res.content
    else:
        assert mismatches(res.json()["data"], interaction["data"]) == []
