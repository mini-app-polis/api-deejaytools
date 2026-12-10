"""SH Labs AI music detection (ADR-0019).

One call: ``POST /api/v1/detect`` with the file's URL (or a Spotify track id
or an ISRC, for a song given as a link), answered in 5-10 s
with SH Labs' prediction, probabilities and confidence. The response is kept
whole and shown as SH Labs reports it; nothing here judges it.

A 400 (a file SH Labs refuses, such as one under ten seconds) is not tried
again; 429, 500, 502, 503 and 504, and a request that fails outright, are,
after a growing pause. :func:`detect` never raises: every failure is the
result's ``error``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

DETECT_URL = "https://shlabs.music/api/v1/detect"

TIMEOUT_S = 60.0
"""SH Labs fetches the file and analyses it within the request."""

ATTEMPTS = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
BACKOFF_S = (2.0, 8.0)
"""The pause before the second and third attempts."""

_ERROR_MAX = 500

Status = Literal["checked", "opted_out", "not_asked", "not_configured", "error"]


@dataclass(frozen=True, slots=True)
class AiDetection:
    """One file's AI detection.

    ``checked``: ``response`` is SH Labs' answer, whole. ``opted_out``: the
    file was uploaded with the opt-out and was not sent. ``not_asked``: the
    file was uploaded before the choice was offered and is never sent.
    ``not_configured``:
    the service has no SH Labs key or public address. ``error``: SH Labs
    was called and did not answer with a result; ``error`` says why.
    """

    status: Status
    response: dict[str, Any] | None = None
    error: str | None = None
    http_status: int | None = field(default=None)


def _body(response: httpx.Response) -> str:
    return response.text[:_ERROR_MAX]


async def detect(
    audio_url: str,
    api_key: str,
    *,
    client: httpx.AsyncClient | None = None,
    sleep: Any = asyncio.sleep,
) -> AiDetection:
    """SH Labs' detection of the audio at ``audio_url``. Never raises."""
    return await detect_source(
        {"audioUrl": audio_url}, api_key, client=client, sleep=sleep
    )


async def detect_source(
    source: dict[str, str],
    api_key: str,
    *,
    client: httpx.AsyncClient | None = None,
    sleep: Any = asyncio.sleep,
) -> AiDetection:
    """SH Labs' detection of the song ``source`` names: one of ``audioUrl``,
    ``spotifyTrackId`` or ``isrc``, as SH Labs takes it. Never raises."""
    owned = client is None
    http = client or httpx.AsyncClient(timeout=TIMEOUT_S)
    try:
        last: AiDetection | None = None
        for attempt in range(ATTEMPTS):
            if attempt:
                await sleep(BACKOFF_S[attempt - 1])
            try:
                response = await http.post(
                    DETECT_URL,
                    json=source,
                    headers={"X-API-Key": api_key},
                )
            except httpx.HTTPError as exc:
                last = AiDetection(
                    status="error", error=f"request failed: {type(exc).__name__}"
                )
                continue
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    return AiDetection(
                        status="error",
                        error="SH Labs answered with no JSON",
                        http_status=200,
                    )
                if not isinstance(payload, dict):
                    return AiDetection(
                        status="error",
                        error="SH Labs answered with no object",
                        http_status=200,
                    )
                return AiDetection(status="checked", response=payload, http_status=200)
            last = AiDetection(
                status="error",
                error=f"SH Labs answered {response.status_code}: {_body(response)}",
                http_status=response.status_code,
            )
            if response.status_code not in RETRY_STATUSES:
                return last
        assert last is not None
        return last
    finally:
        if owned:
            await http.aclose()
