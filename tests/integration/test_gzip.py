"""Compressed answers: gzip for a client that accepts it (main.py).

GET /v1/songs carries each song's waveform, 800 peaks and 800 RMS levels,
so its answer is large. Answers of GZIP_MINIMUM_BYTES or more are sent
gzip-encoded to a client that sends Accept-Encoding: gzip, and as they are
to one that does not; smaller answers are never compressed. Compression
changes only the encoding: Cache-Control is kept.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Callable

import asyncpg
import httpx

from api_deejaytools.main import GZIP_MINIMUM_BYTES

from .content_helpers import insert_song
from .queue_helpers import insert_floor_session

GZIP = {"Accept-Encoding": "gzip"}
IDENTITY = {"Accept-Encoding": "identity"}


async def _waveformed_songs(db: asyncpg.Connection, user_id: str, n: int) -> None:
    levels = json.dumps([round(i / 800, 4) for i in range(800)])
    for i in range(n):
        song_id = await insert_song(db, user_id, division="Classic", created_at=i + 1)
        await db.execute(
            "INSERT INTO song_audio_checks (song_id, ai_status, checked_at,"
            " waveform_peaks, waveform_rms, waveform_checked_at)"
            " VALUES ($1, 'not_asked', 1, $2::jsonb, $2::jsonb, 1)",
            song_id,
            levels,
        )


async def test_a_large_answer_is_gzipped_for_a_client_that_accepts_it(
    client: httpx.AsyncClient, person: Callable, db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    await _waveformed_songs(db, alice.id, 3)

    plain = await client.get("/v1/songs", headers={**alice.headers, **IDENTITY})
    assert plain.status_code == 200, plain.text
    assert "content-encoding" not in plain.headers
    assert len(plain.content) >= GZIP_MINIMUM_BYTES

    # Streamed, so the bytes on the wire are read as they were sent.
    async with client.stream(
        "GET", "/v1/songs", headers={**alice.headers, **GZIP}
    ) as zipped:
        raw = b"".join([chunk async for chunk in zipped.aiter_raw()])
    assert zipped.status_code == 200
    assert zipped.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in zipped.headers["vary"].lower()
    assert int(zipped.headers["content-length"]) == len(raw) < len(plain.content)
    # The same answer, waveforms and all.
    body = json.loads(gzip.decompress(raw))
    assert body == plain.json()
    assert all(len(s["audio_check"]["waveform_peaks"]) == 800 for s in body["data"])


async def test_a_small_answer_is_sent_as_it_is(client: httpx.AsyncClient) -> None:
    res = await client.get("/health", headers=GZIP)
    assert res.status_code == 200
    assert len(res.content) < GZIP_MINIMUM_BYTES
    assert "content-encoding" not in res.headers


async def test_a_shared_cached_read_keeps_its_cache_control(
    client: httpx.AsyncClient, db: asyncpg.Connection
) -> None:
    for _ in range(6):
        await insert_floor_session(db)

    plain = await client.get("/v1/sessions", headers=IDENTITY)
    zipped = await client.get("/v1/sessions", headers=GZIP)

    assert len(plain.content) >= GZIP_MINIMUM_BYTES
    assert zipped.headers["content-encoding"] == "gzip"
    assert zipped.headers["cache-control"] == plain.headers["cache-control"]
    assert "public" in zipped.headers["cache-control"]
    assert zipped.json() == plain.json()
