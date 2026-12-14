"""``/v1/worker/song-lengths``, ``/audio-checks`` and ``/waveforms``: the
song steps handed to deejaytools-worker-cog, each song leased to its claim
and recorded as the scheduler's step records it, against real Postgres
(ADR-0020)."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import (
    audio_checks,
    shlabs,
    song_leases,
    song_lengths,
    song_waveforms,
)

from .conftest import TEST_DATABASE_URL, bearer
from .content_helpers import insert_song

KEY = "song-steps-worker-key"
SWITCHES = ("WORKER_SONG_LENGTHS", "WORKER_AUDIO_CHECKS", "WORKER_WAVEFORMS")
MEASURED: dict[str, Any] = {
    "extension": "wav",
    "codec": "pcm_s24le",
    "container": "wav",
    "sample_rate_hz": 48000,
    "bit_depth": 24,
    "bitrate_bps": 2304000,
    "channels": 2,
    "duration_s": 12.0,
    "integrated_lufs": -16.0,
    "true_peak_dbtp": -12.5,
    "max_short_term_lufs": -15.8,
    "loudness_range_lu": 0.1,
    "waveform_peaks": [0.5, 0.25],
    "waveform_rms": [0.3, 0.1],
    "error": None,
}


@pytest.fixture
def headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The worker's key configured, the song step switches on; its header."""
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_COG_API_KEY", KEY)
    for switch in SWITCHES:
        monkeypatch.setattr(settings, switch, True)
    return bearer(KEY)


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


@pytest.fixture(autouse=True)
def no_sh_labs(monkeypatch: pytest.MonkeyPatch) -> None:
    """No song here opted in or out, so SH Labs is never asked."""

    async def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("SH Labs was called")

    monkeypatch.setattr(shlabs, "detect", refuse)


async def _song(
    db: asyncpg.Connection,
    user_id: str,
    song_id: str,
    *,
    created_at: int = 1,
    filename: str | None = "Routine.wav",
) -> None:
    await insert_song(
        db,
        user_id,
        song_id=song_id,
        drive_file_id=f"file-{song_id}",
        processed_filename=filename,
        created_at=created_at,
    )


async def _measured(db: asyncpg.Connection, user_id: str, song_id: str) -> None:
    """A song checked before waveforms were kept."""
    await _song(db, user_id, song_id)
    await db.execute(
        "INSERT INTO song_audio_checks (song_id, codec, ai_status, checked_at)"
        " VALUES ($1, 'pcm_s24le', 'not_asked', 1)",
        song_id,
    )


async def _claim(
    client: httpx.AsyncClient, path: str, headers: dict[str, str]
) -> dict[str, Any] | None:
    res = await client.post(f"/v1/worker/{path}/claim", headers=headers)
    assert res.status_code == 200, res.text
    claim: dict[str, Any] | None = res.json()["data"]["claim"]
    return claim


async def _leases(db: asyncpg.Connection) -> list[str]:
    rows = await db.fetch("SELECT name FROM worker_leases ORDER BY name")
    return [r["name"] for r in rows]


# --- switches ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "path", "result"),
    [
        ("WORKER_SONG_LENGTHS", "song-lengths", {"duration_ms": 1000}),
        ("WORKER_AUDIO_CHECKS", "audio-checks", MEASURED),
        (
            "WORKER_WAVEFORMS",
            "waveforms",
            {"waveform_peaks": [0.5], "waveform_rms": [0.3]},
        ),
    ],
)
async def test_a_step_whose_switch_is_off_is_not_handed_over(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    path: str,
    result: dict[str, Any],
) -> None:
    monkeypatch.setattr(get_settings(), switch, False)
    for suffix, body in [
        ("claim", None),
        ("claim-1/complete", result),
        ("claim-1/fail", {"error": "x"}),
    ]:
        res = await client.post(
            f"/v1/worker/{path}/{suffix}", headers=headers, json=body
        )
        assert res.status_code == 409, (suffix, res.text)
        assert res.json()["error"]["code"] == "NOT_HANDED_TO_WORKER"


async def test_the_song_steps_need_the_workers_key(client: httpx.AsyncClient) -> None:
    for path in ("song-lengths", "audio-checks", "waveforms"):
        res = await client.post(f"/v1/worker/{path}/claim")
        assert res.status_code == 401


# --- song lengths -----------------------------------------------------------


async def test_a_song_length_is_claimed_leased_and_recorded(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1", created_at=1)
    await _song(db, alice.id, "s2", created_at=2)

    first = await _claim(client, "song-lengths", headers)
    assert first is not None
    assert (first["song_id"], first["drive_file_id"]) == ("s1", "file-s1")
    assert first["lease_expires_at"] > now_ms()
    # A leased song is not handed out again: the next claim takes the next.
    second = await _claim(client, "song-lengths", headers)
    assert second is not None and second["song_id"] == "s2"
    assert await _claim(client, "song-lengths", headers) is None
    assert await _leases(db) == ["song-length:s1", "song-length:s2"]

    res = await client.post(
        f"/v1/worker/song-lengths/{first['claim_id']}/complete",
        headers=headers,
        json={"duration_ms": 183_000},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {
        "claim_id": first["claim_id"],
        "song_id": "s1",
        "recorded": True,
    }
    row = await db.fetchrow(
        "SELECT duration_ms, duration_checked_at FROM songs WHERE id = 's1'"
    )
    assert row["duration_ms"] == 183_000 and row["duration_checked_at"] is not None
    assert await _leases(db) == ["song-length:s2"]

    # Done once: the same claim cannot complete again.
    res = await client.post(
        f"/v1/worker/song-lengths/{first['claim_id']}/complete",
        headers=headers,
        json={"duration_ms": 1},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LEASE_LOST"


async def test_a_failed_song_length_waits_a_day_as_the_tick_does(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1")
    claim = await _claim(client, "song-lengths", headers)
    assert claim is not None
    res = await client.post(
        f"/v1/worker/song-lengths/{claim['claim_id']}/fail",
        headers=headers,
        json={"error": "mutagen could not read it"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"claim_id": claim["claim_id"], "song_id": "s1"}
    row = await db.fetchrow(
        "SELECT duration_ms, duration_checked_at FROM songs WHERE id = 's1'"
    )
    assert row["duration_ms"] is None and row["duration_checked_at"] is not None
    assert await _leases(db) == []
    # Tried: not due again until a day has passed.
    assert await _claim(client, "song-lengths", headers) is None


async def test_a_lease_that_ran_out_is_claimed_again_and_the_old_claim_lost(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1")
    old = await _claim(client, "song-lengths", headers)
    assert old is not None
    await db.execute("UPDATE worker_leases SET expires_at = $1", now_ms() - 1)
    new = await _claim(client, "song-lengths", headers)
    assert new is not None and new["song_id"] == "s1"
    assert new["claim_id"] != old["claim_id"]
    res = await client.post(
        f"/v1/worker/song-lengths/{old['claim_id']}/complete",
        headers=headers,
        json={"duration_ms": 1000},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "LEASE_LOST"


async def test_a_lease_that_ran_out_but_was_not_taken_still_completes(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1")
    claim = await _claim(client, "song-lengths", headers)
    assert claim is not None
    await db.execute("UPDATE worker_leases SET expires_at = $1", now_ms() - 1)
    res = await client.post(
        f"/v1/worker/song-lengths/{claim['claim_id']}/complete",
        headers=headers,
        json={"duration_ms": 1000},
    )
    assert res.status_code == 200, res.text


async def test_leases_abandoned_a_day_ago_are_cleared_on_the_next_claim(
    db: asyncpg.Connection, session: AsyncSession
) -> None:
    stale = now_ms() - song_leases.STALE_AFTER_MS - 1
    await db.execute(
        "INSERT INTO worker_leases (name, claim_id, expires_at) VALUES"
        " ('song-length:gone', 'c1', $1), ('waveform:gone', 'c2', $1),"
        " ('song-length:recent', 'c3', $2)",
        stale,
        now_ms() - 1,
    )
    assert await song_leases.claim_song(session, song_leases.SONG_LENGTH, []) is None
    # Only this step's, and only those a day past.
    assert await _leases(db) == ["song-length:recent", "waveform:gone"]


async def test_the_worker_is_woken_only_for_a_song_it_holds_no_lease_on(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
    session: AsyncSession,
) -> None:
    alice = await person("alice")
    assert await song_lengths.next_due_song(session) is None
    await _song(db, alice.id, "s1")
    assert await song_lengths.next_due_song(session) == "s1"
    await _claim(client, "song-lengths", headers)
    assert await song_lengths.next_due_song(session) is None


# --- audio checks -----------------------------------------------------------


async def test_an_audio_check_is_claimed_and_recorded_as_the_scheduler_records_it(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WAVEFORM_PEAKS", 40)
    alice = await person("alice")
    await _song(db, alice.id, "s1", created_at=1)
    await _song(db, alice.id, "s2", created_at=2, filename=None)

    # Newest upload first, as the scheduler's check picks.
    claim = await _claim(client, "audio-checks", headers)
    assert claim is not None
    assert claim["song_id"] == "s2"
    assert claim["extension"] is None and claim["peaks"] == 40
    other = await _claim(client, "audio-checks", headers)
    assert other is not None
    assert (other["song_id"], other["extension"]) == ("s1", "wav")

    res = await client.post(
        f"/v1/worker/audio-checks/{other['claim_id']}/complete",
        headers=headers,
        json=MEASURED,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["recorded"] is True
    row = dict(
        await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    )
    for key in ("waveform_peaks", "waveform_rms"):
        row[key] = json.loads(row[key])
    for key, value in MEASURED.items():
        assert row[key] == value, key
    assert row["ai_status"] == "not_asked"
    assert row["checked_at"] == row["waveform_checked_at"] is not None
    assert await _leases(db) == ["audio-check:s2"]


async def test_a_failed_audio_check_is_stored_with_its_error_and_tried_later(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1")
    claim = await _claim(client, "audio-checks", headers)
    assert claim is not None
    res = await client.post(
        f"/v1/worker/audio-checks/{claim['claim_id']}/fail",
        headers=headers,
        json={"error": "drive answered 503"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["recorded"] is True
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert "drive answered 503" in row["error"]
    assert row["codec"] is None and row["extension"] is None
    assert await _leases(db) == []
    assert await _claim(client, "audio-checks", headers) is None


async def test_a_song_checked_meanwhile_keeps_its_check(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1")
    claim = await _claim(client, "audio-checks", headers)
    assert claim is not None
    # Its build checked it while the worker held it.
    await db.execute(
        "INSERT INTO song_audio_checks (song_id, codec, ai_status, checked_at)"
        " VALUES ('s1', 'mp3', 'not_asked', $1)",
        now_ms(),
    )
    res = await client.post(
        f"/v1/worker/audio-checks/{claim['claim_id']}/complete",
        headers=headers,
        json=MEASURED,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["recorded"] is False
    assert (
        await db.fetchval("SELECT codec FROM song_audio_checks WHERE song_id = 's1'")
        == "mp3"
    )
    assert await _leases(db) == []


async def test_the_in_process_check_stores_what_it_did_before(
    db: asyncpg.Connection,
    person: Callable,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # check_song is measure_song then record_check: a download that fails is
    # stored with its error, as before the split.
    alice = await person("alice")
    await _song(db, alice.id, "s1")

    async def download(file_id: str) -> bytes:
        raise RuntimeError("drive down")

    monkeypatch.setattr(audio_checks.drive, "download_file", download)
    assert await audio_checks.check_songs(session) == 1
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert row["error"].startswith("download failed")
    assert row["extension"] is None and row["ai_status"] == "not_asked"
    assert await _leases(db) == []


# --- waveforms --------------------------------------------------------------


async def test_a_waveform_is_claimed_and_recorded_as_the_backfill_records_it(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
    session: AsyncSession,
) -> None:
    alice = await person("alice")
    await _measured(db, alice.id, "s1")
    assert await song_waveforms.next_due_song(session) == "s1"
    claim = await _claim(client, "waveforms", headers)
    assert claim is not None
    assert claim["suffix"] == ".wav"
    assert claim["peaks"] == get_settings().DEEJAYTOOLS_WAVEFORM_PEAKS
    assert await song_waveforms.next_due_song(session) is None

    res = await client.post(
        f"/v1/worker/waveforms/{claim['claim_id']}/complete",
        headers=headers,
        json={"waveform_peaks": [0.5, 0.25], "waveform_rms": [0.3, 0.1]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["recorded"] is True
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert json.loads(row["waveform_peaks"]) == [0.5, 0.25]
    assert json.loads(row["waveform_rms"]) == [0.3, 0.1]
    assert row["checked_at"] == 1  # Not a check: its time stays.
    assert await _leases(db) == []


async def test_a_waveform_a_check_wrote_meanwhile_is_kept(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _measured(db, alice.id, "s1")
    claim = await _claim(client, "waveforms", headers)
    assert claim is not None
    await db.execute(
        "UPDATE song_audio_checks SET waveform_peaks = '[0.9]', waveform_rms = '[0.8]'"
    )
    res = await client.post(
        f"/v1/worker/waveforms/{claim['claim_id']}/complete",
        headers=headers,
        json={"waveform_peaks": [0.5], "waveform_rms": [0.3]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["recorded"] is False
    rms = await db.fetchval("SELECT waveform_rms FROM song_audio_checks")
    assert json.loads(rms) == [0.8]


async def test_a_failed_waveform_stamps_the_try_and_keeps_its_peaks(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
) -> None:
    alice = await person("alice")
    await _measured(db, alice.id, "s1")
    await db.execute("UPDATE song_audio_checks SET waveform_peaks = '[0.4]'")
    claim = await _claim(client, "waveforms", headers)
    assert claim is not None
    res = await client.post(
        f"/v1/worker/waveforms/{claim['claim_id']}/fail",
        headers=headers,
        json={"error": "ffmpeg could not read it"},
    )
    assert res.status_code == 200, res.text
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert json.loads(row["waveform_peaks"]) == [0.4]
    assert row["waveform_rms"] is None
    assert row["waveform_checked_at"] is not None
    assert await _claim(client, "waveforms", headers) is None


async def test_a_waveform_result_must_match_in_length(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    res = await client.post(
        "/v1/worker/waveforms/claim-1/complete",
        headers=headers,
        json={"waveform_peaks": [0.5, 0.2], "waveform_rms": [0.3]},
    )
    assert res.status_code in (400, 422)


# --- what the worker computes, with the step's own code ---------------------


async def test_what_the_steps_own_measuring_gives_is_a_complete_body(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    headers: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worker measures with the same FFmpeg passes: what they give, sent
    # as is, is recorded as the scheduler's own check would store it.
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WAVEFORM_PEAKS", 20)
    path = tmp_path / "t.wav"
    wave = "0.158*sin(2*PI*997*t)"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i"]
        + [f"aevalsrc={wave}|{wave}:s=48000:d=3", "-c:a", "pcm_s24le", str(path)],
        check=True,
    )
    alice = await person("alice")
    await _song(db, alice.id, "s1")
    await _measured(db, alice.id, "s2")

    claim = await _claim(client, "audio-checks", headers)
    assert claim is not None and claim["song_id"] == "s1"
    measured = audio_checks.measure_file(path, peaks=claim["peaks"])
    body = {"extension": claim["extension"], **asdict(measured)}
    res = await client.post(
        f"/v1/worker/audio-checks/{claim['claim_id']}/complete",
        headers=headers,
        json=body,
    )
    assert res.status_code == 200, res.text
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert row["error"] is None and row["codec"] == "pcm_s24le"
    assert row["integrated_lufs"] == measured.integrated_lufs
    assert len(json.loads(row["waveform_rms"])) == 20

    claim = await _claim(client, "waveforms", headers)
    assert claim is not None and claim["song_id"] == "s2"
    drawn = audio_checks.measure_waveform(path, claim["peaks"])
    assert drawn is not None
    res = await client.post(
        f"/v1/worker/waveforms/{claim['claim_id']}/complete",
        headers=headers,
        json={"waveform_peaks": drawn.peaks, "waveform_rms": drawn.rms},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["recorded"] is True
