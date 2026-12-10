"""POST /v1/audio-checks: a file checked against the music standard without
being saved as a song, and POST /v1/audio-checks/link: a song given as a link
checked by SH Labs (routers/audio_checks.py, ADR-0019). Every check is kept
in audio_checks."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools.config import get_settings
from api_deejaytools.routers import audio_checks as route
from api_deejaytools.services import shlabs
from api_deejaytools.services.shlabs import AiDetection

if shutil.which("ffmpeg") is None:
    if os.environ.get("CI"):
        pytest.fail("CI must install ffmpeg (system-packages)", pytrace=False)
    pytest.skip("ffmpeg is not installed", allow_module_level=True)

URL = "/v1/audio-checks"


@pytest.fixture(scope="module")
def tone(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """A 12-second stereo 16-bit 44.1 kHz WAV at -16 LUFS: loud enough, but
    not the standard's sample rate or bit depth."""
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
            f"aevalsrc={wave}|{wave}:s=44100:d=12",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


@pytest.fixture(autouse=True)
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "checks"
    monkeypatch.setattr(route, "CHECK_TMP_BASE", base)
    return base


async def _send(
    client: httpx.AsyncClient,
    who: Any,
    upload_id: str,
    index: int,
    total: int,
    data: bytes,
    **extra: str,
) -> httpx.Response:
    return await client.post(
        URL,
        data={
            "upload_id": upload_id,
            "chunk_index": str(index),
            "total_chunks": str(total),
            "original_filename": "My Routine.wav",
            **extra,
        },
        files={"chunk": ("chunk", data)},
        headers=who.headers,
    )


async def _check(
    client: httpx.AsyncClient, who: Any, data: bytes, parts: int = 2, **extra: str
) -> httpx.Response:
    upload_id = str(uuid.uuid4())
    size = -(-len(data) // parts)
    res: httpx.Response | None = None
    for i in range(parts):
        res = await _send(
            client, who, upload_id, i, parts, data[i * size : (i + 1) * size], **extra
        )
        if i < parts - 1:
            assert res.json()["data"] == {"received": True, "complete": False}
    assert res is not None
    return res


async def test_a_file_is_checked_and_kept_only_as_history(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    tone: bytes,
    staging: Path,
) -> None:
    alice = await person("alice")

    res = await _check(client, alice, tone, total_bytes=str(len(tone)))

    assert res.status_code == 200, res.text
    check = res.json()["data"]
    assert (check["status"], check["format_id"]) == ("checked", "wav")
    flagged = {r["rule_id"] for r in check["rules"] if r["status"] == "flag"}
    assert flagged == {"sample_rate_lossless", "bit_depth"}
    assert check["flagged"] == 2
    assert check["measurements"]["extension"] == "wav"
    assert check["ai"]["status"] == "not_asked"
    assert list(staging.iterdir()) == []
    for table in ("songs", "song_audio_checks", "audio_check_links"):
        assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0
    kept = await db.fetch("SELECT * FROM audio_checks")
    assert len(kept) == 1
    assert kept[0]["user_id"] == alice.id
    assert (kept[0]["source"], kept[0]["checked"]) == ("file", "My Routine.wav")
    assert (kept[0]["sample_rate_hz"], kept[0]["bit_depth"]) == (44100, 16)
    assert kept[0]["ai_status"] == "not_asked"


async def test_a_file_sent_to_sh_labs_is_served_to_it_then_deleted(
    client: httpx.AsyncClient,
    person: Callable,
    tone: bytes,
    staging: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key")
    monkeypatch.setattr(
        get_settings(), "DEEJAYTOOLS_API_PUBLIC_URL", "https://api.example.test"
    )
    fetched: list[bytes] = []

    async def detect(url: str, api_key: str) -> AiDetection:
        res = await client.get(url.removeprefix("https://api.example.test"))
        fetched.append(res.content)
        return AiDetection(status="checked", response={"prediction": "Human Made"})

    monkeypatch.setattr(shlabs, "detect", detect)
    alice = await person("alice")

    res = await _check(client, alice, tone, ai_detection_opt_out="false")

    check = res.json()["data"]
    assert check["ai"] == {
        "status": "checked",
        "response": {"prediction": "Human Made"},
        "error": None,
    }
    assert fetched == [tone]
    assert list(staging.iterdir()) == []


async def test_an_opted_out_file_is_not_sent(
    client: httpx.AsyncClient,
    person: Callable,
    tone: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def detect(url: str, api_key: str) -> AiDetection:
        raise AssertionError("sent to SH Labs")

    monkeypatch.setattr(shlabs, "detect", detect)
    alice = await person("alice")

    res = await _check(client, alice, tone, ai_detection_opt_out="true")

    assert res.json()["data"]["ai"]["status"] == "opted_out"


async def test_a_file_that_is_not_audio_is_refused_and_deleted(
    client: httpx.AsyncClient, person: Callable, staging: Path
) -> None:
    alice = await person("alice")

    res = await _check(client, alice, b"not audio" * 1000)

    assert res.status_code == 400
    assert res.json()["error"]["message"].startswith(
        "This file could not be read as audio."
    )
    assert list(staging.iterdir()) == []


async def test_checks_are_limited_per_user_a_day(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    tone: bytes,
) -> None:
    alice = await person("alice")
    bob = await person("bob")
    assert (await _check(client, alice, tone, parts=1)).status_code == 200
    assert (
        await db.fetchval(
            "SELECT window_seconds FROM rate_limit_windows WHERE key = $1",
            f"audio-checks:{alice.id}",
        )
        == route.CHECK_WINDOW_SECONDS
        == 24 * 60 * 60
    )
    await db.execute(
        "UPDATE rate_limit_windows SET count = $1 WHERE key = $2",
        get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY,
        f"audio-checks:{alice.id}",
    )

    res = await _send(client, alice, str(uuid.uuid4()), 0, 1, tone)

    assert res.status_code == 429
    assert res.json()["error"]["code"] == "RATE_LIMITED"
    per_day = get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY
    assert f"{per_day} songs a day" in res.json()["error"]["message"]
    assert int(res.headers["Retry-After"]) > 60 * 60
    assert (await _check(client, bob, tone, parts=1)).status_code == 200


async def test_only_a_checks_first_chunk_counts(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection, tone: bytes
) -> None:
    alice = await person("alice")

    await _check(client, alice, tone, parts=3)

    assert (
        await db.fetchval(
            "SELECT count FROM rate_limit_windows WHERE key = $1",
            f"audio-checks:{alice.id}",
        )
        == 1
    )


async def test_a_user_has_a_bounded_number_of_checks_in_progress(
    client: httpx.AsyncClient, person: Callable
) -> None:
    alice = await person("alice")
    for _ in range(route.MAX_CHECKS_IN_PROGRESS):
        res = await _send(client, alice, str(uuid.uuid4()), 0, 2, b"x" * 100)
        assert res.status_code == 200

    res = await _send(client, alice, str(uuid.uuid4()), 0, 2, b"x" * 100)

    assert res.status_code == 429
    assert res.json()["error"]["code"] == "TOO_MANY_CHECKS"


async def test_a_missing_chunk_is_409_and_cleans_up(
    client: httpx.AsyncClient, person: Callable, staging: Path
) -> None:
    alice = await person("alice")
    upload_id = str(uuid.uuid4())

    res = await _send(client, alice, upload_id, 2, 3, b"x" * 100)

    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CHUNK_MISSING"
    assert list(staging.iterdir()) == []


async def test_a_file_smaller_than_its_total_bytes_is_refused(
    client: httpx.AsyncClient, person: Callable, tone: bytes
) -> None:
    alice = await person("alice")

    res = await _check(client, alice, tone, parts=1, total_bytes=str(len(tone) + 1))

    assert res.status_code == 400
    assert "didn't arrive complete" in res.json()["error"]["message"]


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"upload_id": "nope"}, "Invalid upload_id"),
        ({"chunk_index": "x"}, "Invalid chunk_index"),
        ({"total_chunks": "31"}, "Invalid total_chunks (max 30)"),
        ({"chunk_index": "1", "total_chunks": "1"}, "chunk_index out of range"),
        (
            {"ai_detection_opt_out": "maybe"},
            "ai_detection_opt_out must be true or false",
        ),
        ({"total_bytes": "-1"}, "Invalid total_bytes"),
        (
            {"original_filename": "x" * 256},
            "original_filename is at most 255 characters",
        ),
    ],
)
async def test_invalid_chunks_are_refused(
    client: httpx.AsyncClient, person: Callable, form: dict[str, str], message: str
) -> None:
    alice = await person("alice")
    data = {
        "upload_id": str(uuid.uuid4()),
        "chunk_index": "0",
        "total_chunks": "1",
        **form,
    }

    res = await client.post(
        URL, data=data, files={"chunk": ("chunk", b"x")}, headers=alice.headers
    )

    assert res.status_code == 400
    assert res.json()["error"]["message"] == message


async def test_a_chunk_without_its_file_is_refused(
    client: httpx.AsyncClient, person: Callable
) -> None:
    alice = await person("alice")

    res = await client.post(
        URL,
        data={"upload_id": str(uuid.uuid4()), "chunk_index": "0", "total_chunks": "1"},
        headers=alice.headers,
    )

    assert res.status_code == 400
    assert res.json()["error"]["message"] == "Missing chunk field"


async def test_a_file_over_the_size_limit_is_refused_as_it_arrives(
    client: httpx.AsyncClient,
    person: Callable,
    staging: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(route, "MAX_ASSEMBLED_BYTES", 150)
    alice = await person("alice")
    # A first chunk that already says the file is too big.
    first = await _send(client, alice, str(uuid.uuid4()), 0, 3, b"x" * 100)
    assert first.status_code == 400
    # Chunks that only add up to too much, refused at the one that does.
    upload_id = str(uuid.uuid4())
    for i in range(2):
        assert (
            await _send(client, alice, upload_id, i, 3, b"x" * 60)
        ).status_code == 200

    res = await _send(client, alice, upload_id, 2, 3, b"x" * 60)

    assert res.status_code == 400
    assert res.json()["error"]["message"] == "File exceeds 100 MB limit"
    assert list(staging.iterdir()) == []


async def test_a_check_needs_a_signed_in_user(client: httpx.AsyncClient) -> None:
    res = await client.post(
        URL,
        data={"upload_id": str(uuid.uuid4()), "chunk_index": "0", "total_chunks": "1"},
        files={"chunk": ("chunk", b"x")},
    )

    assert res.status_code == 401


LINK_URL = "/v1/audio-checks/link"
TRACK = "2JUDGXTQYGQZrVVUgq40Ke"


@pytest.fixture
def sh_labs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """SH Labs, answering every link; the sources it was sent."""
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", "key")
    sent: list[dict[str, str]] = []

    async def detect_source(source: dict[str, str], api_key: str) -> AiDetection:
        assert api_key == "key"
        sent.append(source)
        return AiDetection(
            status="checked", response={"result": {"prediction": "Human Made"}}
        )

    monkeypatch.setattr(shlabs, "detect_source", detect_source)
    return sent


@pytest.mark.parametrize(
    ("link", "source", "kind"),
    [
        (
            f"https://open.spotify.com/track/{TRACK}?si=x",
            {"spotifyTrackId": TRACK},
            "spotify",
        ),
        ("US-RC1-76-07839", {"isrc": "USRC17607839"}, "isrc"),
        (
            "https://example.com/routine.mp3",
            {"audioUrl": "https://example.com/routine.mp3"},
            "url",
        ),
    ],
)
async def test_a_link_is_sent_to_sh_labs_as_it_takes_it_and_kept(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    sh_labs: list[dict[str, str]],
    link: str,
    source: dict[str, str],
    kind: str,
) -> None:
    alice = await person("alice")

    res = await client.post(LINK_URL, json={"link": link}, headers=alice.headers)

    assert res.status_code == 200, res.text
    check = res.json()["data"]
    assert check["status"] == "checked"
    assert check["ai"]["status"] == "checked"
    assert check["ai"]["response"] == {"result": {"prediction": "Human Made"}}
    assert check["rules"] and {r["status"] for r in check["rules"]} == {"unmeasured"}
    assert check["flagged"] == 0
    assert sh_labs == [source]
    kept = await db.fetchrow("SELECT * FROM audio_checks")
    assert (kept["user_id"], kept["source"], kept["checked"]) == (alice.id, kind, link)
    assert kept["integrated_lufs"] is None
    assert kept["ai_response"] is not None
    for table in ("songs", "song_audio_checks", "audio_check_links"):
        assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0


@pytest.mark.parametrize(
    "link",
    ["my favourite song", "https://open.spotify.com/album/1DFixLWuPkv3KT3TnV35m3"],
)
async def test_something_that_is_not_a_link_is_refused_and_not_counted(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    sh_labs: list[dict[str, str]],
    link: str,
) -> None:
    alice = await person("alice")

    res = await client.post(LINK_URL, json={"link": link}, headers=alice.headers)

    assert res.status_code == 400
    assert "Spotify track link" in res.json()["error"]["message"]
    assert sh_labs == []
    assert (
        await db.fetchval(
            "SELECT count(*) FROM rate_limit_windows WHERE key LIKE 'audio-checks:%'"
        )
        == 0
    )
    assert await db.fetchval("SELECT count(*) FROM audio_checks") == 0


async def test_a_link_without_an_sh_labs_key_is_not_configured(
    client: httpx.AsyncClient, person: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "SHLABS_API_KEY", None)
    alice = await person("alice")

    res = await client.post(
        LINK_URL, json={"link": "USRC17607839"}, headers=alice.headers
    )

    assert res.status_code == 200
    assert res.json()["data"]["ai"]["status"] == "not_configured"


async def test_links_and_files_share_the_days_limit(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    tone: bytes,
    sh_labs: list[dict[str, str]],
) -> None:
    alice = await person("alice")
    for _ in range(get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY - 1):
        res = await client.post(
            LINK_URL, json={"link": "USRC17607839"}, headers=alice.headers
        )
        assert res.status_code == 200
    assert (await _check(client, alice, tone, parts=1)).status_code == 200

    over_link = await client.post(
        LINK_URL, json={"link": "USRC17607839"}, headers=alice.headers
    )
    over_file = await _send(client, alice, str(uuid.uuid4()), 0, 1, tone)

    assert over_link.status_code == over_file.status_code == 429
    assert over_link.json()["error"]["code"] == "RATE_LIMITED"
    assert len(sh_labs) == get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY - 1
    assert (
        await db.fetchval("SELECT count(*) FROM audio_checks")
        == get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY
    )


@pytest.mark.parametrize("body", [{}, {"link": ""}, {"link": "x" * 2049}])
async def test_a_link_check_needs_a_link(
    client: httpx.AsyncClient, person: Callable, body: dict
) -> None:
    alice = await person("alice")

    res = await client.post(LINK_URL, json=body, headers=alice.headers)

    assert res.status_code == 400


async def test_a_link_check_needs_a_signed_in_user(client: httpx.AsyncClient) -> None:
    res = await client.post(LINK_URL, json={"link": "USRC17607839"})

    assert res.status_code == 401


async def test_the_days_limit_is_a_setting(
    client: httpx.AsyncClient,
    person: Callable,
    sh_labs: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY", 2)
    alice = await person("alice")

    codes = [
        (
            await client.post(
                LINK_URL, json={"link": "USRC17607839"}, headers=alice.headers
            )
        ).status_code
        for _ in range(3)
    ]

    assert codes == [200, 200, 429]


async def test_the_standard_is_public_and_comes_from_the_standard_file(
    client: httpx.AsyncClient,
) -> None:
    from api_deejaytools.audio_standard import load_standard

    standard = load_standard()

    res = await client.get("/v1/audio-checks/standard")

    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["version"], data["name"]) == (standard.version, standard.name)
    assert [f["id"] for f in data["formats"]] == [f.id for f in standard.formats]
    assert [r["id"] for r in data["rules"]] == [r.id for r in standard.rules]
    for served, rule in zip(data["rules"], standard.rules, strict=True):
        assert served["check"] == rule.check
        assert served["value"] == getattr(rule, "value", None)
        assert served["tolerance"] == getattr(rule, "tolerance", None)
        assert served["unit"] == getattr(rule, "unit", None)
    wav = next(f for f in data["formats"] if f["id"] == "wav")
    assert (wav["kind"], wav["extensions"]) == ("lossless", ["wav"])
