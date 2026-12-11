"""A song's audio check right after its build records it
(services/song_builds/completion.py ``_check_audio``,
services/audio_checks.py ``check_song_if_due``): the check lock, the bytes
already in hand, the AI detection choice, and a failure that never fails
the build. With no database: the session and the lock are stand-ins;
tests/integration/test_audio_check_after_build.py runs it on Postgres.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from api_deejaytools.models import Song
from api_deejaytools.services import audio_checks, drive, notifications, shlabs
from api_deejaytools.services.audio_checks import AudioMeasurement
from api_deejaytools.services.song_builds import completion


class _Result:
    def __init__(self, song: Song | None) -> None:
        self._song = song

    def scalar_one_or_none(self) -> Song | None:
        return self._song


class FakeSession:
    """Answers the due-song select with ``song``; keeps every statement."""

    def __init__(self, song: Song | None = None) -> None:
        self.song = song
        self.statements: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.song)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def stored(self) -> dict[str, Any]:
        """The values of the check row upserted last."""
        return self.statements[-1].compile(dialect=postgresql.dialect()).params


def _song(opt_out: bool | None = False) -> Song:
    return Song(
        id="s1",
        drive_file_id="f1",
        processed_filename="Routine.wav",
        ai_detection_opt_out=opt_out,
    )


def _lock(held: bool) -> Any:
    @contextlib.asynccontextmanager
    async def lock(song_id: str) -> AsyncIterator[bool]:
        yield held

    return lock


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """FFmpeg stands in: the bytes of each file measured."""
    seen: list[bytes] = []

    async def measure(path: Path, **_: Any) -> AudioMeasurement:
        seen.append(path.read_bytes())
        return AudioMeasurement(codec="pcm_s24le", container="wav")

    monkeypatch.setattr(audio_checks, "measure", measure)
    return seen


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    async def download(file_id: str) -> bytes:
        asked.append(file_id)
        return b"from drive"

    monkeypatch.setattr(drive, "download_file", download)
    return asked


@pytest.fixture
def sh_labs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """SH Labs is not configured here; any call to it is recorded."""
    sent: list[str] = []

    async def detect(url: str, api_key: str) -> shlabs.AiDetection:
        sent.append(url)
        return shlabs.AiDetection(status="checked")

    monkeypatch.setattr(shlabs, "detect", detect)
    monkeypatch.setattr(audio_checks.get_settings(), "SHLABS_API_KEY", None)
    return sent


async def test_bytes_in_hand_are_measured_and_never_downloaded(
    measured: list[bytes], downloads: list[str], sh_labs: list[str]
) -> None:
    db = FakeSession()

    await audio_checks.check_song(db, _song(), data=b"the uploaded bytes")  # type: ignore[arg-type]

    assert measured == [b"the uploaded bytes"]
    assert downloads == []
    stored = db.stored()
    assert (stored["codec"], stored["extension"]) == ("pcm_s24le", "wav")
    assert db.commits == 1


async def test_without_bytes_the_stored_file_is_downloaded(
    measured: list[bytes], downloads: list[str], sh_labs: list[str]
) -> None:
    await audio_checks.check_song(FakeSession(), _song())  # type: ignore[arg-type]

    assert downloads == ["f1"]
    assert measured == [b"from drive"]


@pytest.mark.parametrize(
    ("opt_out", "status"),
    [(True, "opted_out"), (None, "not_asked"), (False, "not_configured")],
)
async def test_the_ai_detection_choice_is_the_scheduled_checks(
    measured: list[bytes],
    downloads: list[str],
    sh_labs: list[str],
    opt_out: bool | None,
    status: str,
) -> None:
    db = FakeSession()

    await audio_checks.check_song(db, _song(opt_out), data=b"bytes")  # type: ignore[arg-type]

    assert db.stored()["ai_status"] == status
    assert sh_labs == []


async def test_a_song_whose_check_lock_is_held_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, measured: list[bytes], downloads: list[str]
) -> None:
    monkeypatch.setattr(audio_checks, "_check_lock", _lock(False))
    db = FakeSession(_song())

    checked = await audio_checks.check_song_if_due(db, "s1", data=b"bytes")  # type: ignore[arg-type]

    assert checked is False
    assert db.statements == [] and measured == []


async def test_a_song_no_longer_due_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, measured: list[bytes], downloads: list[str]
) -> None:
    """Checked meanwhile (by the scheduler), deleted, or without a file."""
    monkeypatch.setattr(audio_checks, "_check_lock", _lock(True))
    db = FakeSession(None)

    checked = await audio_checks.check_song_if_due(db, "s1", data=b"bytes")  # type: ignore[arg-type]

    assert checked is False
    assert len(db.statements) == 1 and db.rollbacks == 1
    assert measured == [] and downloads == []


async def test_a_due_song_is_checked_once_with_the_bytes_given(
    monkeypatch: pytest.MonkeyPatch,
    measured: list[bytes],
    downloads: list[str],
    sh_labs: list[str],
) -> None:
    monkeypatch.setattr(audio_checks, "_check_lock", _lock(True))
    db = FakeSession(_song())

    checked = await audio_checks.check_song_if_due(db, "s1", data=b"bytes")  # type: ignore[arg-type]

    assert checked is True
    assert measured == [b"bytes"] and downloads == []
    assert db.commits == 1


def _maker(db: Any) -> Any:
    @contextlib.asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield db

    return session


async def test_the_build_checks_its_song_with_the_bytes_it_uploaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, bytes | None]] = []

    async def check(db: Any, song_id: str, *, data: bytes | None = None) -> bool:
        calls.append((song_id, data))
        return True

    monkeypatch.setattr(audio_checks, "check_song_if_due", check)

    await completion._check_audio(_maker(object()), "s1", b"tagged")

    assert calls == [("s1", b"tagged")]


async def test_a_failed_check_never_fails_the_build_and_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(db: Any, song_id: str, *, data: bytes | None = None) -> bool:
        raise RuntimeError("database gone")

    reported: list[tuple[str, str]] = []
    monkeypatch.setattr(audio_checks, "check_song_if_due", check)
    monkeypatch.setattr(
        notifications,
        "report_fault_once",
        lambda key, where, exc, **_: reported.append((key, where)),
    )
    monkeypatch.setattr(completion.sentry_sdk, "capture_exception", lambda exc: "e1")
    errors: list[str] = []
    monkeypatch.setattr(completion.logger, "error", errors.append)

    await completion._check_audio(_maker(object()), "s1", None)

    assert reported == [("scheduler.audio_checks", "song build · audio check")]
    assert len(errors) == 1 and "audio_check_after_build_failed song=s1" in errors[0]
