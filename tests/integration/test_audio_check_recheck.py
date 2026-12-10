"""POST /v1/audio-checks/songs/{id}: an uploaded song checked again by its
owner or an admin, and GET /v1/audio-checks/limits (routers/audio_checks.py,
ADR-0019). A re-check replaces the song's check, waits the configured hours
after the last one, runs one at a time and counts against the caller's day."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.services import drive, shlabs
from api_deejaytools.services.shlabs import AiDetection

from .content_helpers import insert_song
from .queue_helpers import insert_partner

if shutil.which("ffmpeg") is None:
    if os.environ.get("CI"):
        pytest.fail("CI must install ffmpeg (system-packages)", pytrace=False)
    pytest.skip("ffmpeg is not installed", allow_module_level=True)

HOUR_MS = 60 * 60 * 1000


def _url(song_id: str) -> str:
    return f"/v1/audio-checks/songs/{song_id}"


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
def files(monkeypatch: pytest.MonkeyPatch, tone: bytes) -> dict[str, bytes]:
    """Drive with file f1 in it; downloading is all a check may do."""
    stored = {"f1": tone}

    async def download(file_id: str) -> bytes:
        return stored[file_id]

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a check never changes the Drive file")

    monkeypatch.setattr(drive, "download_file", download)
    for name in dir(drive):
        if name.startswith(("upload", "update", "delete", "rename", "move")):
            monkeypatch.setattr(drive, name, never)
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
            response={"result": {"prediction": "Human Made"}},
        )

    monkeypatch.setattr(shlabs, "detect", detect)
    return sent


async def _song(
    db: asyncpg.Connection,
    user_id: str,
    song_id: str = "s1",
    *,
    file_id: str | None = "f1",
    opt_out: bool | None = None,
    checked_at: int | None = None,
) -> str:
    await insert_song(
        db,
        user_id,
        song_id=song_id,
        drive_file_id=file_id,
        processed_filename="Routine.wav",
    )
    await db.execute(
        "UPDATE songs SET ai_detection_opt_out = $2 WHERE id = $1", song_id, opt_out
    )
    if checked_at is not None:
        await db.execute(
            "INSERT INTO song_audio_checks (song_id, error, ai_status, checked_at)"
            " VALUES ($1, 'download failed', 'not_asked', $2)",
            song_id,
            checked_at,
        )
    return song_id


async def _count(db: asyncpg.Connection, key: str) -> int | None:
    return await db.fetchval("SELECT count FROM rate_limit_windows WHERE key = $1", key)


async def _recheck(
    client: httpx.AsyncClient, who: Any, song_id: str, opt_out: bool = False
) -> httpx.Response:
    return await client.post(
        _url(song_id), json={"ai_detection_opt_out": opt_out}, headers=who.headers
    )


async def test_the_owner_checks_a_never_checked_song_and_it_is_stored(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
    sh_labs: list[str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id)

    res = await _recheck(client, alice, "s1")

    assert res.status_code == 200, res.text
    check = res.json()["data"]
    assert (check["status"], check["format_id"]) == ("checked", "wav")
    assert check["ai"]["status"] == "checked"
    wait = get_settings().DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS * HOUR_MS
    assert check["recheck_after"] == check["checked_at"] + wait
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert row["checked_at"] == check["checked_at"]
    assert row["ai_status"] == "checked"
    assert len(sh_labs) == 1
    song = await db.fetchrow("SELECT * FROM songs WHERE id = 's1'")
    assert song["ai_detection_opt_out"] is False
    assert song["drive_file_id"] == "f1"
    assert await _count(db, f"audio-checks:{alice.id}") == 1


async def test_the_answer_replaces_the_songs_stored_choice(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
    sh_labs: list[str],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, opt_out=False, checked_at=now_ms() - 25 * HOUR_MS)

    res = await _recheck(client, alice, "s1", opt_out=True)

    assert res.status_code == 200, res.text
    assert res.json()["data"]["ai"]["status"] == "opted_out"
    assert sh_labs == []
    assert (
        await db.fetchval("SELECT ai_detection_opt_out FROM songs WHERE id = 's1'")
        is True
    )
    row = await db.fetchrow("SELECT * FROM song_audio_checks WHERE song_id = 's1'")
    assert row["error"] is None
    assert row["ai_status"] == "opted_out"


async def test_a_song_waits_after_its_last_check_admins_too(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
    sh_labs: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS", 48)
    alice = await person("alice")
    admin = await person("root", admin=True)
    await _song(db, alice.id, checked_at=now_ms() - 30 * HOUR_MS)

    for who in (alice, admin):
        res = await _recheck(client, who, "s1")
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "RECHECK_TOO_SOON"
        assert "can be checked again after" in res.json()["error"]["message"]
    assert sh_labs == []
    assert await _count(db, f"audio-checks:{alice.id}") is None
    assert await _count(db, f"audio-checks:{admin.id}") is None

    await db.execute(
        "UPDATE song_audio_checks SET checked_at = $1", now_ms() - 49 * HOUR_MS
    )
    assert (await _recheck(client, alice, "s1")).status_code == 200


async def test_a_song_being_checked_is_refused_and_no_check_is_counted(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id)
    await db.execute(
        "INSERT INTO rate_limit_windows (key, window_start, count, window_seconds)"
        " VALUES ('audio-recheck:s1', extract(epoch from now()), 1, 86400)"
    )

    res = await _recheck(client, alice, "s1")

    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CHECK_IN_PROGRESS"
    assert await _count(db, f"audio-checks:{alice.id}") is None
    assert await db.fetchval("SELECT count(*) FROM song_audio_checks") == 0


async def test_a_recheck_counts_against_the_day_and_frees_the_song_when_over(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id)
    per_day = get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY
    await db.execute(
        "INSERT INTO rate_limit_windows (key, window_start, count, window_seconds)"
        " VALUES ($1, extract(epoch from now()), $2, 86400)",
        f"audio-checks:{alice.id}",
        per_day,
    )

    res = await _recheck(client, alice, "s1")

    assert res.status_code == 429
    assert res.json()["error"]["code"] == "RATE_LIMITED"
    assert f"{per_day} songs a day" in res.json()["error"]["message"]
    assert await _count(db, "audio-recheck:s1") == 0
    assert await db.fetchval("SELECT count(*) FROM song_audio_checks") == 0


async def test_only_the_owner_or_an_admin_can_recheck(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    admin = await person("root", admin=True)
    partner = await insert_partner(db, alice.id, first="Bob", last="Linked")
    await db.execute(
        "UPDATE partners SET linked_user_id = $1 WHERE id = $2", bob.id, partner
    )
    await insert_song(
        db,
        alice.id,
        song_id="s1",
        drive_file_id="f1",
        partner_id=partner,
        processed_filename="Routine.wav",
    )

    res = await _recheck(client, bob, "s1")
    assert res.status_code == 404

    res = await _recheck(client, admin, "s1")
    assert res.status_code == 200, res.text
    assert await _count(db, f"audio-checks:{admin.id}") == 1
    assert await _count(db, f"audio-checks:{alice.id}") is None


async def test_a_song_without_a_file_or_deleted_cannot_be_rechecked(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    files: dict[str, bytes],
) -> None:
    alice = await person("alice")
    await _song(db, alice.id, "building", file_id=None)
    await _song(db, alice.id, "gone")
    await db.execute("UPDATE songs SET deleted_at = 1 WHERE id = 'gone'")

    assert (await _recheck(client, alice, "building")).status_code == 400
    assert (await _recheck(client, alice, "gone")).status_code == 404
    assert (await _recheck(client, alice, "missing")).status_code == 404


async def test_song_reads_say_when_a_song_can_be_checked_again(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
) -> None:
    alice = await person("alice")
    checked_at = now_ms() - HOUR_MS
    await _song(db, alice.id, checked_at=checked_at)
    await _song(db, alice.id, "s2")

    res = await client.get("/v1/songs", headers=alice.headers)

    checks = {s["id"]: s["audio_check"] for s in res.json()["data"]}
    wait = get_settings().DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS * HOUR_MS
    assert checks["s1"]["recheck_after"] == checked_at + wait
    assert checks["s2"]["recheck_after"] is None


async def test_the_limits_are_public_and_as_configured(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY", 7)
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS", 12)

    res = await client.get("/v1/audio-checks/limits")

    assert res.status_code == 200
    assert res.json()["data"] == {"checks_per_day": 7, "recheck_wait_hours": 12}
