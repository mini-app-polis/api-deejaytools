"""The scheduler's audio check step (services/audio_checks.py, check_songs):
which songs are checked and in what order, what is stored, how the AI
detection choice is honoured, and when a failed check is tried again
(ADR-0019, migration 035)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import audio_checks, drive, shlabs
from api_deejaytools.services.shlabs import AiDetection

from .conftest import TEST_DATABASE_URL
from .content_helpers import insert_song

if shutil.which("ffmpeg") is None:
    if os.environ.get("CI"):
        pytest.fail("CI must install ffmpeg (system-packages)", pytrace=False)
    pytest.skip("ffmpeg is not installed", allow_module_level=True)

DAY_MS = audio_checks.RETRY_AFTER_MS


@pytest.fixture(scope="module")
def tone(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """A 12-second stereo 24-bit 48 kHz WAV at -16 LUFS."""
    path = tmp_path_factory.mktemp("tone") / "t.wav"
    wave = "0.158*sin(2*PI*997*t)"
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


@pytest.fixture
def sh_labs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """SH Labs configured and answering; the URLs it was sent."""
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key")
    monkeypatch.setattr(
        get_settings(), "DEEJAYTOOLS_API_PUBLIC_URL", "https://api.example.test"
    )
    sent: list[str] = []

    async def detect(url: str, api_key: str) -> AiDetection:
        sent.append(url)
        return AiDetection(
            status="checked",
            response={"prediction": "Human Made", "probability_ai_generated": 2},
        )

    monkeypatch.setattr(shlabs, "detect", detect)
    return sent


async def _song(
    db: asyncpg.Connection,
    user_id: str,
    song_id: str,
    *,
    file_id: str | None = None,
    created_at: int = 1,
    opt_out: bool | None = False,
    filename: str | None = "Routine.wav",
) -> None:
    await insert_song(
        db,
        user_id,
        song_id=song_id,
        drive_file_id=file_id,
        processed_filename=filename,
        created_at=created_at,
    )
    await db.execute(
        "UPDATE songs SET ai_detection_opt_out = $2 WHERE id = $1", song_id, opt_out
    )


async def _row(db: asyncpg.Connection, song_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        "SELECT * FROM song_audio_checks WHERE song_id = $1", song_id
    )
    return dict(row) if row else None


async def test_a_song_is_measured_and_its_ai_result_kept(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")

    assert await audio_checks.check_songs(session) == 1

    row = await _row(db, "s1")
    assert row is not None
    assert (row["codec"], row["container"], row["extension"]) == (
        "pcm_s24le",
        "wav",
        "wav",
    )
    assert (row["sample_rate_hz"], row["bit_depth"], row["channels"]) == (48000, 24, 2)
    assert row["integrated_lufs"] == pytest.approx(-16, abs=0.3)
    assert row["true_peak_dbtp"] == pytest.approx(-16, abs=0.3)
    assert row["max_short_term_lufs"] == pytest.approx(-16, abs=0.3)
    assert row["error"] is None
    assert row["ai_status"] == "checked"
    assert '"Human Made"' in row["ai_response"]
    assert len(sh_labs) == 1
    assert row["checked_at"] > 0


async def test_the_same_pass_stores_the_songs_waveform(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WAVEFORM_PEAKS", 40)
    runs: list[list[str]] = []
    run = audio_checks._run

    def counted(args: list[str], timeout: int) -> Any:
        runs.append(args)
        return run(args, timeout)

    monkeypatch.setattr(audio_checks, "_run", counted)

    await audio_checks.check_songs(session)

    row = await _row(db, "s1")
    assert row is not None
    peaks = json.loads(row["waveform_peaks"])
    # A steady tone at amplitude 0.158: every stretch peaks there.
    assert len(peaks) == 40
    assert all(p == pytest.approx(0.158, abs=0.01) for p in peaks)
    # And beside them the RMS of each stretch: as many, 0.158/√2, linear.
    rms = json.loads(row["waveform_rms"])
    assert len(rms) == 40
    assert all(r == pytest.approx(0.112, abs=0.01) for r in rms)
    assert row["waveform_checked_at"] == row["checked_at"]
    # One ffprobe and one ffmpeg: the waveform needs no decode of its own.
    assert [args[0] for args in runs] == ["ffprobe", "ffmpeg"]


async def test_new_uploads_come_first_one_a_tick_then_the_backlog(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
) -> None:
    alice = await person("alice")
    for n in range(3):
        files[f"f{n}"] = tone
        await _song(db, alice.id, f"s{n}", file_id=f"f{n}", created_at=n + 1)
    # Never checked: no file yet (still building), or deleted.
    await _song(db, alice.id, "building")
    await _song(db, alice.id, "deleted", file_id="f0")
    await db.execute("UPDATE songs SET deleted_at = 1 WHERE id = 'deleted'")

    order = []
    for _ in range(4):
        before = {
            r["song_id"]
            for r in await db.fetch("SELECT song_id FROM song_audio_checks")
        }
        await audio_checks.check_songs(session)
        after = {
            r["song_id"]
            for r in await db.fetch("SELECT song_id FROM song_audio_checks")
        }
        order.extend(sorted(after - before))

    assert order == ["s2", "s1", "s0"]


@pytest.mark.parametrize(
    ("opt_out", "status"),
    [(True, "opted_out"), (None, "not_asked")],
)
async def test_a_song_not_to_send_is_measured_and_never_sent(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
    opt_out: bool | None,
    status: str,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1", opt_out=opt_out)

    await audio_checks.check_songs(session)

    row = await _row(db, "s1")
    assert row is not None
    assert (row["ai_status"], row["ai_response"]) == (status, None)
    assert row["integrated_lufs"] is not None
    assert sh_labs == []
    assert await db.fetchval("SELECT count(*) FROM audio_check_links") == 0


async def test_without_sh_labs_settings_the_ai_result_is_not_configured(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", None)
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")

    await audio_checks.check_songs(session)

    row = await _row(db, "s1")
    assert row is not None and row["ai_status"] == "not_configured"
    assert row["error"] is None


async def test_a_file_that_cannot_be_downloaded_is_stored_with_its_error(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "s1", file_id="missing")

    assert await audio_checks.check_songs(session) == 1

    row = await _row(db, "s1")
    assert row is not None
    assert row["error"] is not None and row["error"].startswith("download failed")
    assert row["integrated_lufs"] is None


async def test_a_file_that_is_not_audio_is_stored_with_its_error(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
) -> None:
    alice = await person("alice")
    files["f1"] = b"not audio" * 100
    await _song(db, alice.id, "s1", file_id="f1", filename=None)

    await audio_checks.check_songs(session)

    row = await _row(db, "s1")
    assert row is not None and row["error"] is not None
    assert row["extension"] is None


@pytest.mark.parametrize(
    ("change", "retried"),
    [
        ("error = 'download failed'", True),
        ("ai_status = 'error'", True),
        ("ai_status = 'not_configured'", True),
        ("ai_status = 'checked'", False),
        ("ai_status = 'opted_out'", False),
        ("ai_status = 'not_asked'", False),
    ],
)
async def test_a_failed_check_is_tried_again_a_day_later(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
    change: str,
    retried: bool,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")
    await audio_checks.check_songs(session)
    await db.execute(
        f"UPDATE song_audio_checks SET {change}, checked_at = $1", now_ms()
    )

    assert await audio_checks.check_songs(session) == 0

    await db.execute(
        "UPDATE song_audio_checks SET checked_at = $1", now_ms() - DAY_MS - 1
    )
    assert await audio_checks.check_songs(session) == (1 if retried else 0)
    if retried:
        row = await _row(db, "s1")
        assert row is not None
        assert (row["error"], row["ai_status"]) == (None, "checked")


async def test_a_retry_waits_behind_every_song_never_checked(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "old", file_id="missing", created_at=5)
    await audio_checks.check_songs(session)
    await db.execute(
        "UPDATE song_audio_checks SET checked_at = $1", now_ms() - DAY_MS - 1
    )
    await _song(db, alice.id, "new", file_id="f1", created_at=1)

    await audio_checks.check_songs(session)

    assert await _row(db, "new") is not None
    old = await _row(db, "old")
    assert old is not None and old["error"] is not None


async def test_deleting_a_song_deletes_its_check(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
) -> None:
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")
    await audio_checks.check_songs(session)

    await db.execute("DELETE FROM songs WHERE id = 's1'")

    assert await db.fetchval("SELECT count(*) FROM song_audio_checks") == 0


async def test_the_scheduler_checks_a_song_each_tick(
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api_deejaytools.services import scheduler

    monkeypatch.setattr(scheduler.drive, "drive_configured", lambda: True)
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")

    await scheduler.run_tick()

    assert await _row(db, "s1") is not None


def test_a_files_extension_is_its_stored_names() -> None:
    from api_deejaytools.models import Song

    def ext(
        processed: str | None, original: str | None, data: bytes = b""
    ) -> str | None:
        song = Song(processed_filename=processed, original_filename=original)
        return audio_checks._extension(song, data)

    assert ext("Routine.WAV", "x.mp3") == "wav"
    assert ext(None, "my song.Mp3") == "mp3"
    assert ext(None, None, b"fLaC" + b"\x00" * 20) == "flac"
    assert ext(None, None, b"nothing known") is None
    assert ext("no-extension", None, b"ID3" + b"\x00" * 20) == "mp3"


async def test_a_temporary_file_is_gone_after_the_check(
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    sh_labs: list[str],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Path] = []
    real = audio_checks.measure

    async def spy(path: Path, **kwargs: Any) -> audio_checks.AudioMeasurement:
        seen.append(path)
        assert path.is_file()
        return await real(path, **kwargs)

    monkeypatch.setattr(audio_checks, "measure", spy)
    alice = await person("alice")
    files["f1"] = tone
    await _song(db, alice.id, "s1", file_id="f1")

    await audio_checks.check_songs(session)

    assert len(seen) == 1 and not seen[0].exists()
    assert seen[0].suffix == ".wav"
