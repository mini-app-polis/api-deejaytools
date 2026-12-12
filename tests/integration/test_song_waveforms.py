"""The scheduler's waveform backfill (services/song_waveforms.py): songs
measured before waveforms were kept get one from their stored file, one a
tick, without measuring the song again, calling SH Labs or counting against
anyone's checks (migration 038)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import drive, shlabs, song_waveforms

from .conftest import TEST_DATABASE_URL
from .content_helpers import insert_song

if shutil.which("ffmpeg") is None:
    if os.environ.get("CI"):
        pytest.fail("CI must install ffmpeg (system-packages)", pytrace=False)
    pytest.skip("ffmpeg is not installed", allow_module_level=True)

DAY_MS = song_waveforms.RETRY_AFTER_MS
CHECKED_AT = 1_700_000_000_000


@pytest.fixture(scope="module")
def tone(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """A 12-second stereo 24-bit 48 kHz WAV, peaking at 0.5."""
    path = tmp_path_factory.mktemp("tone") / "t.wav"
    wave = "0.5*sin(2*PI*997*t)"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={wave}|{wave}:s=48000:d=12",
            "-c:a",
            "pcm_s24le",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}

    async def download(file_id: str) -> bytes:
        if file_id not in stored:
            raise RuntimeError(f"File not found: {file_id}")
        return stored[file_id]

    monkeypatch.setattr(drive, "download_file", download)
    return stored


@pytest.fixture(autouse=True)
def no_sh_labs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backfill never asks SH Labs anything."""

    async def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the waveform backfill called SH Labs")

    monkeypatch.setattr(shlabs, "detect", refuse)
    monkeypatch.setattr(shlabs, "detect_source", refuse)


async def _measured(
    db: asyncpg.Connection,
    user_id: str,
    song_id: str,
    *,
    file_id: str | None,
    created_at: int = 1,
    error: str | None = None,
) -> None:
    """A song checked before waveforms were kept: a check row, no waveform."""
    await insert_song(
        db,
        user_id,
        song_id=song_id,
        drive_file_id=file_id,
        processed_filename="Routine.wav",
        created_at=created_at,
    )
    await db.execute(
        "INSERT INTO song_audio_checks (song_id, codec, integrated_lufs, error,"
        " ai_status, ai_response, checked_at)"
        " VALUES ($1, 'pcm_s24le', -9.5, $2, 'checked',"
        ' \'{"prediction": "Human Made"}\'::jsonb, $3)',
        song_id,
        error,
        CHECKED_AT,
    )


async def _row(db: asyncpg.Connection, song_id: str) -> dict[str, Any]:
    row = await db.fetchrow(
        "SELECT * FROM song_audio_checks WHERE song_id = $1", song_id
    )
    assert row is not None
    return dict(row)


async def test_a_measured_song_gets_its_waveform_and_nothing_else_changes(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WAVEFORM_PEAKS", 30)
    alice = await person("alice")
    files["f1"] = tone
    await _measured(db, alice.id, "s1", file_id="f1")
    before = await _row(db, "s1")
    windows = await db.fetchval("SELECT count(*) FROM rate_limit_windows")
    checks = await db.fetchval("SELECT count(*) FROM audio_checks")

    assert await song_waveforms.backfill_waveforms(session) == 1

    after = await _row(db, "s1")
    peaks = json.loads(after["waveform_peaks"])
    assert len(peaks) == 30
    assert all(p == pytest.approx(0.5, abs=0.02) for p in peaks)
    # The RMS beside them: as many, the sine's 0.5/√2, linear.
    rms = json.loads(after["waveform_rms"])
    assert len(rms) == 30
    assert all(r == pytest.approx(0.354, abs=0.02) for r in rms)
    assert after["waveform_checked_at"] > 0
    # Not a check: the measurements, AI result and checked_at stay.
    for column in ("codec", "integrated_lufs", "ai_status", "ai_response"):
        assert after[column] == before[column], column
    assert after["checked_at"] == CHECKED_AT
    # Never counted against anyone's daily checks: setting up the user may
    # count a request, so compare with the counts before the backfill.
    assert await db.fetchval("SELECT count(*) FROM rate_limit_windows") == windows
    assert await db.fetchval("SELECT count(*) FROM audio_checks") == checks


async def test_one_song_a_tick_newest_first_and_only_those_that_need_one(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _measured(db, alice.id, "old", file_id="f1", created_at=1)
    await _measured(db, alice.id, "new", file_id="f1", created_at=2)
    # Left alone: a failed check (its own retry computes the waveform), a
    # deleted song, a song with no file, and a song never checked.
    await _measured(db, alice.id, "failed", file_id="f1", created_at=3, error="x")
    await _measured(db, alice.id, "deleted", file_id="f1", created_at=4)
    await db.execute("UPDATE songs SET deleted_at = 1 WHERE id = 'deleted'")
    await _measured(db, alice.id, "no-file", file_id=None, created_at=5)
    await insert_song(db, alice.id, song_id="unchecked", drive_file_id="f1")

    assert await song_waveforms.backfill_waveforms(session) == 1
    assert (await _row(db, "new"))["waveform_peaks"] is not None
    assert (await _row(db, "old"))["waveform_peaks"] is None

    assert await song_waveforms.backfill_waveforms(session) == 1
    assert (await _row(db, "old"))["waveform_peaks"] is not None

    assert await song_waveforms.backfill_waveforms(session) == 0
    for song_id in ("failed", "deleted", "no-file"):
        assert (await _row(db, song_id))["waveform_checked_at"] is None, song_id
    assert (
        await db.fetchval(
            "SELECT count(*) FROM song_audio_checks WHERE song_id = 'unchecked'"
        )
        == 0
    )


async def test_a_song_with_peaks_and_rms_is_never_read_again(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
) -> None:
    alice = await person("alice")
    await _measured(db, alice.id, "s1", file_id="f1")
    await db.execute(
        "UPDATE song_audio_checks SET waveform_peaks = '[0.2]'::jsonb,"
        " waveform_rms = '[0.1]'::jsonb, waveform_checked_at = 1"
    )

    assert await song_waveforms.backfill_waveforms(session) == 0
    row = await _row(db, "s1")
    assert json.loads(row["waveform_peaks"]) == [0.2]
    assert json.loads(row["waveform_rms"]) == [0.1]


async def test_a_song_with_peaks_and_no_rms_is_redone_for_both(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WAVEFORM_PEAKS", 40)
    alice = await person("alice")
    files["f1"] = tone
    await _measured(db, alice.id, "s1", file_id="f1")
    # Stored before RMS was kept: 200-odd peaks, measured more than a day ago.
    await db.execute(
        "UPDATE song_audio_checks SET waveform_peaks = '[0.5, 0.5]'::jsonb,"
        " waveform_checked_at = $1",
        now_ms() - DAY_MS - 1,
    )

    assert await song_waveforms.backfill_waveforms(session) == 1

    row = await _row(db, "s1")
    peaks, rms = json.loads(row["waveform_peaks"]), json.loads(row["waveform_rms"])
    assert len(peaks) == len(rms) == 40
    assert all(r == pytest.approx(0.354, abs=0.02) for r in rms)
    assert row["checked_at"] == CHECKED_AT
    # Done: not read again.
    assert await song_waveforms.backfill_waveforms(session) == 0


async def test_an_unreadable_redo_keeps_the_peaks_it_had(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
) -> None:
    alice = await person("alice")
    files["bad"] = b"not audio at all" * 100
    await _measured(db, alice.id, "s1", file_id="bad")
    await db.execute(
        "UPDATE song_audio_checks SET waveform_peaks = '[0.3]'::jsonb,"
        " waveform_checked_at = NULL"
    )

    assert await song_waveforms.backfill_waveforms(session) == 0

    row = await _row(db, "s1")
    assert json.loads(row["waveform_peaks"]) == [0.3]
    assert row["waveform_rms"] is None and row["waveform_checked_at"] > 0
    # And it waits a day like any unreadable file.
    assert await song_waveforms.backfill_waveforms(session) == 0


@pytest.mark.parametrize("stored", [None, b"not audio at all" * 100])
async def test_an_unreadable_file_waits_a_day_behind_every_untried_song(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
    stored: bytes | None,
) -> None:
    alice = await person("alice")
    if stored is not None:
        files["bad"] = stored
    await _measured(db, alice.id, "bad", file_id="bad", created_at=9)

    assert await song_waveforms.backfill_waveforms(session) == 0
    tried = await _row(db, "bad")
    assert tried["waveform_peaks"] is None and tried["waveform_checked_at"] > 0
    # Tried within the day: not again yet.
    assert await song_waveforms.backfill_waveforms(session) == 0
    assert (await _row(db, "bad"))["waveform_checked_at"] == tried[
        "waveform_checked_at"
    ]

    # A day later, but behind a song never tried.
    await db.execute(
        "UPDATE song_audio_checks SET waveform_checked_at = $1",
        now_ms() - DAY_MS - 1,
    )
    files["f1"] = tone
    await _measured(db, alice.id, "untried", file_id="f1", created_at=1)
    assert await song_waveforms.backfill_waveforms(session) == 1
    assert (await _row(db, "untried"))["waveform_peaks"] is not None
    assert (await _row(db, "bad"))["waveform_checked_at"] < tried["waveform_checked_at"]


async def test_the_scheduler_fills_one_in_each_tick(
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api_deejaytools.services import audio_checks, scheduler

    monkeypatch.setattr(scheduler.drive, "drive_configured", lambda: True)

    async def no_checks(db: AsyncSession, **kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(audio_checks, "check_songs", no_checks)
    alice = await person("alice")
    files["f1"] = tone
    await _measured(db, alice.id, "s1", file_id="f1")

    await scheduler.run_tick()

    assert (await _row(db, "s1"))["waveform_peaks"] is not None
