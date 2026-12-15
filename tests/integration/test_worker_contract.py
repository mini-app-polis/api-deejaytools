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
from api_deejaytools.services import drive

from ..worker_contract import CONTRACT, mismatches
from .conftest import bearer
from .content_helpers import insert_event, insert_song
from .test_drive_jobs_processor import add_job, seed_submission
from .test_worker_fx_jobs import seed_fx_job
from .test_worker_share_jobs import seed_share_job
from .test_worker_song_builds import seed_song_build

KEY = "contract-worker-key"
INTERACTIONS = CONTRACT["interactions"]
SWITCHES = (
    "WORKER_DRIVE_JOBS",
    "WORKER_FOLDER_SWEEP",
    "WORKER_SONG_LENGTHS",
    "WORKER_AUDIO_CHECKS",
    "WORKER_WAVEFORMS",
    "WORKER_SONG_BUILDS",
)
SONG_STEPS = {
    "a song to measure": (False, "song-lengths"),
    "a claimed song length": (True, "song-lengths"),
    "a song to check": (False, "audio-checks"),
    "a claimed audio check": (True, "audio-checks"),
    "a song to draw": (False, "waveforms"),
    "a claimed waveform": (True, "waveforms"),
}


async def _drive_for_builds(monkeypatch: pytest.MonkeyPatch, *, uploaded: bool) -> None:
    """Drive as a song build's claim sees it: the song's folder, and its
    file when one was uploaded already."""

    async def find_song_file(**_: object) -> tuple[str, str] | None:
        return ("drive-file-1", "folder-1") if uploaded else None

    async def song_folder_id(**_: object) -> str:
        return "folder-1"

    monkeypatch.setattr(drive, "drive_configured", lambda: True)
    monkeypatch.setattr(drive, "find_song_file", find_song_file)
    monkeypatch.setattr(drive, "song_folder_id", song_folder_id)


async def _given(
    state: str,
    db: asyncpg.Connection,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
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
    elif state in SONG_STEPS:
        # A song due for the step; claimed through its route when asked.
        claimed, path = SONG_STEPS[state]
        await db.execute(
            "INSERT INTO users (id, email, created_at, updated_at)"
            " VALUES ('user-1', 'user-1@example.test', 1, 1)"
        )
        await insert_song(
            db,
            "user-1",
            song_id="song-1",
            drive_file_id="file-1",
            processed_filename="Routine.wav",
        )
        if path == "waveforms":
            # Measured before waveforms were kept.
            await db.execute(
                "INSERT INTO song_audio_checks (song_id, codec, ai_status, checked_at)"
                " VALUES ('song-1', 'pcm_s24le', 'not_asked', 1)"
            )
        if claimed:
            res = await client.post(f"/v1/worker/{path}/claim", headers=bearer(KEY))
            values["claim_id"] = res.json()["data"]["claim"]["claim_id"]
    elif state in (
        "a song to build",
        "a song to build with its file in Drive",
        "a claimed song build",
        "a claimed song build with its file",
    ):
        # A song whose build is due; claimed through its route when asked,
        # and its file recorded when asked.
        await _drive_for_builds(monkeypatch, uploaded=state.endswith("in Drive"))
        await seed_song_build(db)
        if state.startswith("a claimed "):
            res = await client.post("/v1/worker/song-builds/claim", headers=bearer(KEY))
            values["claim_id"] = res.json()["data"]["claim"]["claim_id"]
        if state.endswith("with its file"):
            await client.post(
                f"/v1/worker/song-builds/{values['claim_id']}/drive-file",
                headers=bearer(KEY),
                json={"file_id": "uploaded-file-1"},
            )
    elif state == "switches off":
        settings = get_settings()
        for switch in SWITCHES:
            setattr(settings, switch, False)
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
    for switch in SWITCHES:
        monkeypatch.setattr(settings, switch, True)
    values = await _given(interaction["given"], db, client, monkeypatch)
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
