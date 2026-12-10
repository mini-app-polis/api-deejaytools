"""Short-lived links to one file for AI detection (services/audio_links.py,
routers/audio_check_files.py), and ``audio_checks.detect_ai``, which makes
one and calls SH Labs (ADR-0019)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import audio_checks, audio_links, drive, shlabs
from api_deejaytools.services.audio_links import create_link
from api_deejaytools.services.shlabs import AiDetection

from .conftest import TEST_DATABASE_URL
from .content_helpers import insert_song

PUBLIC = "https://api.example.test"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}

    async def download(file_id: str) -> bytes:
        return stored[file_id]

    monkeypatch.setattr(drive, "download_file", download)
    return stored


def _path(url: str) -> str:
    assert url.startswith(PUBLIC + audio_links.PATH + "/")
    return url[len(PUBLIC) :]


async def test_a_song_link_streams_the_song_from_drive(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
) -> None:
    alice = await person("alice")
    files["f1"] = WAV
    await insert_song(db, alice.id, song_id="s1", drive_file_id="f1")

    url = await create_link(session, public_url=PUBLIC + "/", song_id="s1")
    res = await client.get(_path(url))

    assert res.status_code == 200
    assert res.content == WAV
    assert res.headers["content-type"] == "audio/wav"
    assert res.headers["cache-control"] == "no-store"


async def test_a_file_link_serves_the_file_from_disk(
    client: httpx.AsyncClient, session: AsyncSession, tmp_path: Path
) -> None:
    path = tmp_path / "check.mp3"
    path.write_bytes(b"ID3" + b"\x00" * 64)

    url = await create_link(session, public_url=PUBLIC, file_path=path)
    res = await client.get(_path(url))

    assert (res.status_code, res.content) == (200, path.read_bytes())


async def test_a_link_names_the_files_format_and_serves_it_under_that_name(
    client: httpx.AsyncClient, session: AsyncSession, tmp_path: Path
) -> None:
    path = tmp_path / "check.m4a"
    path.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64)

    url = await create_link(session, public_url=PUBLIC, file_path=path, extension="m4a")
    res = await client.get(_path(url))

    assert url.endswith("/audio.m4a")
    assert (res.status_code, res.content) == (200, path.read_bytes())


async def test_only_the_tokens_hash_is_stored(
    session: AsyncSession, db: asyncpg.Connection, tmp_path: Path
) -> None:
    url = await create_link(session, public_url=PUBLIC, file_path=tmp_path / "x.wav")
    token = url.rsplit("/", 1)[1]

    stored = await db.fetchval("SELECT token_sha256 FROM audio_check_links")

    assert stored != token and len(stored) == 64
    assert token not in str(await db.fetch("SELECT * FROM audio_check_links"))


async def test_an_expired_link_serves_nothing_and_goes_with_the_next_link(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: asyncpg.Connection,
    tmp_path: Path,
) -> None:
    path = tmp_path / "x.wav"
    path.write_bytes(WAV)
    old = await create_link(session, public_url=PUBLIC, file_path=path)
    await db.execute("UPDATE audio_check_links SET expires_at = $1", now_ms() - 1)

    assert (await client.get(_path(old))).status_code == 404

    await create_link(session, public_url=PUBLIC, file_path=path)
    assert await db.fetchval("SELECT count(*) FROM audio_check_links") == 1


async def test_a_link_lasts_its_time(
    session: AsyncSession, db: asyncpg.Connection, tmp_path: Path
) -> None:
    before = now_ms()
    await create_link(session, public_url=PUBLIC, file_path=tmp_path / "x.wav")

    expires = await db.fetchval("SELECT expires_at FROM audio_check_links")

    assert (
        before + audio_links.LINK_TTL_MS
        <= expires
        <= now_ms() + audio_links.LINK_TTL_MS
    )


@pytest.mark.parametrize(
    ("path", "status"),
    [
        (audio_links.PATH + "/" + "x" * 43, 404),  # never made
        (audio_links.PATH + "/short", 400),  # not a token's length
    ],
)
async def test_an_unknown_token_serves_nothing(
    client: httpx.AsyncClient, path: str, status: int
) -> None:
    res = await client.get(path)

    assert res.status_code == status
    assert "error" in res.json()


async def test_a_deleted_song_or_a_gone_file_is_not_found(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    tmp_path: Path,
) -> None:
    alice = await person("alice")
    files["f1"] = WAV
    await insert_song(db, alice.id, song_id="s1", drive_file_id="f1")
    await insert_song(db, alice.id, song_id="s2")  # no file yet
    deleted = await create_link(session, public_url=PUBLIC, song_id="s1")
    await db.execute("UPDATE songs SET deleted_at = 1 WHERE id = 's1'")
    no_file = await create_link(session, public_url=PUBLIC, song_id="s2")
    gone = await create_link(
        session, public_url=PUBLIC, file_path=tmp_path / "gone.wav"
    )

    for url in (deleted, no_file, gone):
        assert (await client.get(_path(url))).status_code == 404


@pytest.mark.parametrize("target", [{}, {"song_id": "s1", "file_path": Path("/x")}])
async def test_a_link_serves_exactly_one_thing(
    session: AsyncSession, target: dict
) -> None:
    with pytest.raises(ValueError, match="either a song or a file"):
        await create_link(session, public_url=PUBLIC, **target)


async def test_detect_ai_does_not_send_an_opted_out_file(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, db: asyncpg.Connection
) -> None:
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_API_PUBLIC_URL", PUBLIC)

    result = await audio_checks.detect_ai(session, opted_out=True, song_id="s1")

    assert result == AiDetection(status="opted_out")
    assert await db.fetchval("SELECT count(*) FROM audio_check_links") == 0


@pytest.mark.parametrize("missing", ["SHLABS_API_KEY", "DEEJAYTOOLS_API_PUBLIC_URL"])
async def test_detect_ai_without_its_settings_is_not_configured(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_API_PUBLIC_URL", PUBLIC)
    monkeypatch.setattr(get_settings(), missing, "  ")

    result = await audio_checks.detect_ai(session, opted_out=False, song_id="s1")

    assert result == AiDetection(status="not_configured")


async def test_detect_ai_sends_sh_labs_a_link_that_serves_the_file(
    client: httpx.AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path / "check.wav"
    path.write_bytes(WAV)
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key-123")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_API_PUBLIC_URL", PUBLIC + "/")
    fetched: list[bytes] = []

    async def fake_detect(url: str, api_key: str) -> AiDetection:
        assert api_key == "key-123"
        fetched.append((await client.get(_path(url))).content)
        return AiDetection(status="checked", response={"prediction": "Human Made"})

    monkeypatch.setattr(shlabs, "detect", fake_detect)

    sent: list[str] = []
    original = fake_detect

    async def recording(url: str, api_key: str) -> AiDetection:
        sent.append(url)
        return await original(url, api_key)

    monkeypatch.setattr(shlabs, "detect", recording)

    result = await audio_checks.detect_ai(session, opted_out=False, file_path=path)

    assert result.status == "checked"
    assert fetched == [WAV]
    assert sent[0].endswith("/audio.wav")


async def test_detect_ai_names_a_songs_format_and_logs_an_sh_labs_error(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: asyncpg.Connection,
    person: Callable,
    files: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await person("alice")
    files["f1"] = WAV
    await insert_song(db, alice.id, song_id="s1", drive_file_id="f1")
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key")
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_API_PUBLIC_URL", PUBLIC)
    sent: list[str] = []
    warnings: list[str] = []

    async def refuse(url: str, api_key: str) -> AiDetection:
        sent.append(url)
        return AiDetection(
            status="error", error="SH Labs answered 400: no audio", http_status=400
        )

    monkeypatch.setattr(shlabs, "detect", refuse)
    monkeypatch.setattr(audio_checks.logger, "warning", warnings.append)

    result = await audio_checks.detect_ai(
        session, opted_out=False, song_id="s1", extension="wav"
    )

    assert result.status == "error"
    assert sent[0].endswith("/audio.wav")
    assert (await client.get(_path(sent[0]))).content == WAV
    assert len(warnings) == 1
    assert "song=s1" in warnings[0] and "SH Labs answered 400: no audio" in warnings[0]


def test_the_router_serves_the_path_the_links_are_made_for() -> None:
    from api_deejaytools.routers import audio_check_files

    assert audio_check_files.router.prefix == audio_links.PATH
