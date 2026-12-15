"""A song's audio check right after its build records it
(services/song_builds/completion.py, ``audio_checks.check_song_if_due``):
every kind of upload is checked at once from the bytes it uploaded, with the
same AI detection choice and limits as the worker's check, once even when
another check reaches the song too, and a check that fails never fails the
build and leaves the song to the worker (ADR-0019).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import asyncpg
import httpx
import pytest
from mini_app_polis.google.drive import ShareResult
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.models import Song
from api_deejaytools.services import (
    audio_checks,
    drive,
    notifications,
    shlabs,
    song_builds,
)
from api_deejaytools.services.audio_checks import AudioMeasurement
from api_deejaytools.services.shlabs import AiDetection

from .conftest import TEST_DATABASE_URL
from .content_helpers import insert_song
from .queue_helpers import insert_partner
from .test_song_uploads import _partner

if shutil.which("ffmpeg") is None:
    if os.environ.get("CI"):
        pytest.fail("CI must install ffmpeg (system-packages)", pytrace=False)
    pytest.skip("ffmpeg is not installed", allow_module_level=True)

# An upload is built here, by the API's own build (conftest.builds_here).
pytestmark = pytest.mark.usefixtures("builds_here")

UPLOAD_URL = "/v1/songs/upload/chunk"


@pytest.fixture(scope="module")
def tone(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """A 6-second stereo 24-bit 48 kHz WAV at -16 LUFS."""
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
            f"aevalsrc={wave}|{wave}:s=48000:d=6",
            "-c:a",
            "pcm_s24le",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


class FakeDrive:
    """services.drive as a build and a check use it: the files it holds,
    and every download asked of it."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.existing: dict[str, tuple[str, str]] = {}
        self.downloads: list[str] = []

    async def find_song_file(
        self, *, key: str, value: str, **_: Any
    ) -> tuple[str, str] | None:
        return self.existing.get(value)

    async def upload_song_file(self, data: bytes, **_: Any) -> tuple[str, str]:
        file_id = f"file-{len(self.files) + 1}"
        self.files[file_id] = data
        return file_id, "division-folder"

    async def share_song_file(self, file_id: str, emails: Any) -> ShareResult:
        return ShareResult(shared=[], failed=[])

    async def soft_delete(self, file_id: str) -> None:
        return None

    async def download_file(self, file_id: str) -> bytes:
        self.downloads.append(file_id)
        return self.files[file_id]


@pytest.fixture
def fake_drive(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDrive]:
    fake = FakeDrive()
    for name in (
        "find_song_file",
        "upload_song_file",
        "share_song_file",
        "soft_delete",
        "download_file",
    ):
        monkeypatch.setattr(drive, name, getattr(fake, name))
    yield fake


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


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each measuring of a file, by the song's real FFmpeg pass."""
    runs: list[str] = []
    real = audio_checks.measure

    async def spy(path: Any, **kwargs: Any) -> AudioMeasurement:
        runs.append(str(path))
        return await real(path, **kwargs)

    monkeypatch.setattr(audio_checks, "measure", spy)
    return runs


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


async def _upload(
    client: httpx.AsyncClient, who: Any, data: bytes, **extra: str
) -> dict[str, Any]:
    """An upload for ``extra``'s entity, or for a new partner of ``who``'s."""
    if not extra.keys() & {"partner_id", "managed_partnership_id", "entity_type"}:
        extra["partner_id"] = await _partner(client, who)
    res = await client.post(
        UPLOAD_URL,
        data={
            "upload_id": str(uuid.uuid4()),
            "chunk_index": "0",
            "total_chunks": "1",
            "original_filename": "my routine.wav",
            "mime_type": "audio/wav",
            "division": "Classic",
            # The upload forms always send the dancer's AI detection choice.
            "ai_detection_opt_out": "false",
            **extra,
        },
        files={"chunk": ("chunk", data)},
        headers=who.headers,
    )
    assert res.status_code == 200, res.text
    song: dict[str, Any] = res.json()["data"]["song"]
    return song


async def _row(db: asyncpg.Connection, song_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        "SELECT * FROM song_audio_checks WHERE song_id = $1", song_id
    )
    return dict(row) if row else None


async def _check_counts(db: asyncpg.Connection) -> int:
    """Checks counted against anyone's day, and songs held by a re-check."""
    return int(
        await db.fetchval(
            "SELECT count(*) FROM rate_limit_windows"
            " WHERE key LIKE 'audio-checks:%' OR key LIKE 'audio-recheck:%'"
        )
    )


async def test_a_built_song_is_checked_at_once_from_the_bytes_it_uploaded(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    measured: list[str],
    tone: bytes,
) -> None:
    alice = await person("alice")
    song = await _upload(client, alice, tone)

    await song_builds.wait_for_builds()

    row = await _row(db, song["id"])
    assert row is not None
    assert (row["codec"], row["extension"], row["sample_rate_hz"]) == (
        "pcm_s24le",
        "wav",
        48000,
    )
    assert row["integrated_lufs"] == pytest.approx(-16, abs=0.3)
    assert (row["error"], row["ai_status"]) == (None, "checked")
    assert len(sh_labs) == 1 and len(measured) == 1
    # The bytes the build uploaded were measured: nothing came back from Drive.
    assert fake_drive.downloads == []
    read = await client.get(f"/v1/songs/{song['id']}", headers=alice.headers)
    check = read.json()["data"]["audio_check"]
    assert check["status"] == "checked"
    assert check["checked_at"] == row["checked_at"]
    # Not a check of the user's: no day counted, no re-check held.
    assert await _check_counts(db) == 0


async def test_an_opted_out_upload_is_checked_and_never_sent(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    tone: bytes,
) -> None:
    alice = await person("alice")
    song = await _upload(client, alice, tone, ai_detection_opt_out="true")

    await song_builds.wait_for_builds()

    row = await _row(db, song["id"])
    assert row is not None
    assert (row["ai_status"], row["ai_response"]) == ("opted_out", None)
    assert row["integrated_lufs"] is not None
    assert sh_labs == []
    assert await db.fetchval("SELECT count(*) FROM audio_check_links") == 0


async def _team(client: httpx.AsyncClient, who: Any) -> dict[str, str]:
    res = await client.post(
        "/v1/teams", json={"identifier": "Jt Swing"}, headers=who.headers
    )
    return {"entity_type": "team", "team_id": res.json()["data"]["id"]}


async def _managed(client: httpx.AsyncClient, who: Any) -> dict[str, str]:
    res = await client.post(
        "/v1/managed-partnerships",
        json={
            "leader_first_name": "Lee",
            "leader_last_name": "Leader",
            "follower_first_name": "Fay",
            "follower_last_name": "Follower",
        },
        headers=who.headers,
    )
    assert res.status_code == 201, res.text
    return {"managed_partnership_id": res.json()["data"]["id"]}


@pytest.mark.parametrize("kind", ["team", "managed", "on_behalf"])
async def test_every_kind_of_upload_is_checked_after_its_build(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    tone: bytes,
    kind: str,
) -> None:
    alice = await person("alice")
    if kind == "on_behalf":
        admin = await person("admin", admin=True)
        song = await _upload(
            client,
            admin,
            tone,
            on_behalf_of_user_id=alice.id,
            partner_id=await insert_partner(db, alice.id),
        )
    else:
        extra = await (_team if kind == "team" else _managed)(client, alice)
        song = await _upload(client, alice, tone, **extra)

    await song_builds.wait_for_builds()

    row = await _row(db, song["id"])
    assert row is not None and row["error"] is None
    assert row["ai_status"] == "checked"
    assert await _check_counts(db) == 0


async def test_a_build_reusing_a_file_in_drive_downloads_it_to_check(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await person("alice")
    fake_drive.files["file-from-before"] = tone
    # The build is run below, after the file is found in Drive.
    started: list[str] = []
    monkeypatch.setattr(song_builds, "start_build", started.append)
    song = await _upload(client, alice, tone)
    assert started == [song["id"]]
    fake_drive.existing[song["id"]] = ("file-from-before", "division-folder")

    assert await song_builds.build_song(song["id"]) is True

    assert fake_drive.downloads == ["file-from-before"]
    row = await _row(db, song["id"])
    assert row is not None and row["error"] is None


async def test_a_failed_check_leaves_the_song_built_for_the_scheduler(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    tone: bytes,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reported: list[str] = []
    monkeypatch.setattr(
        notifications,
        "report_fault_once",
        lambda key, where, exc, **_: reported.append(key),
    )

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("SH Labs link table gone")

    check_song = audio_checks.check_song
    monkeypatch.setattr(audio_checks, "check_song", broken)
    alice = await person("alice")
    song = await _upload(client, alice, tone)

    await song_builds.wait_for_builds()

    built = await db.fetchrow(
        "SELECT drive_file_id, deleted_at FROM songs WHERE id = $1", song["id"]
    )
    assert built is not None
    assert (built["drive_file_id"], built["deleted_at"]) == ("file-1", None)
    assert await db.fetchval("SELECT count(*) FROM song_uploads") == 0
    assert await _row(db, song["id"]) is None
    assert reported == ["scheduler.audio_checks"]

    # It is still due, and is checked from Drive.
    monkeypatch.setattr(audio_checks, "check_song", check_song)
    assert await audio_checks.check_song_if_due(session, song["id"]) is True
    row = await _row(db, song["id"])
    assert row is not None and row["error"] is None
    assert fake_drive.downloads == ["file-1"]


async def test_a_check_skips_a_song_its_build_is_checking(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another check reaches the song while its build measures it: one
    check is made and stored, and SH Labs is asked once."""
    real = audio_checks.measure
    ticks: list[bool] = []

    async def measure_while_another_check_runs(
        path: Any, **kwargs: Any
    ) -> AudioMeasurement:
        async with _get_sessionmaker(TEST_DATABASE_URL)() as other:
            song_id = (await other.execute(select(Song.id))).scalar_one()
            ticks.append(await audio_checks.check_song_if_due(other, song_id))
        return await real(path, **kwargs)

    monkeypatch.setattr(audio_checks, "measure", measure_while_another_check_runs)
    alice = await person("alice")
    song = await _upload(client, alice, tone)

    await song_builds.wait_for_builds()

    assert ticks == [False]
    assert len(sh_labs) == 1
    row = await _row(db, song["id"])
    assert row is not None and row["error"] is None
    assert await db.fetchval("SELECT count(*) FROM song_audio_checks") == 1


async def test_a_song_checked_already_is_not_checked_again_by_its_build(
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    measured: list[str],
    tone: bytes,
    session: AsyncSession,
) -> None:
    alice = await person("alice")
    fake_drive.files["f1"] = tone
    await insert_song(
        db, alice.id, song_id="s1", drive_file_id="f1", processed_filename="R.wav"
    )
    await db.execute("UPDATE songs SET ai_detection_opt_out = false WHERE id = 's1'")
    assert await audio_checks.check_song_if_due(session, "s1") is True
    first = await _row(db, "s1")

    assert await audio_checks.check_song_if_due(session, "s1", data=tone) is False

    assert len(measured) == 1 and len(sh_labs) == 1
    assert await _row(db, "s1") == first


async def test_a_song_whose_check_lock_is_held_is_skipped(
    db: asyncpg.Connection,
    person: Callable,
    fake_drive: FakeDrive,
    sh_labs: list[str],
    measured: list[str],
    tone: bytes,
    session: AsyncSession,
) -> None:
    alice = await person("alice")
    fake_drive.files["f1"] = tone
    await insert_song(
        db, alice.id, song_id="s1", drive_file_id="f1", processed_filename="R.wav"
    )

    async with audio_checks._check_lock("s1") as held:
        assert held is True
        assert await audio_checks.check_song_if_due(session, "s1") is False

    assert measured == []
    # Released with its block: the next check makes it.
    assert await audio_checks.check_song_if_due(session, "s1") is True
