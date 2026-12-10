"""SH Labs AI detection (services/shlabs.py): one call, kept whole, and
which failures are tried again."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from api_deejaytools.services import shlabs
from api_deejaytools.services.shlabs import (
    DETECT_URL,
    AiDetection,
    detect,
    detect_source,
)

AUDIO = "https://api.example.test/v1/audio-check-files/token"
ANSWER = {
    "prediction": "Human Made",
    "probability_ai_generated": 3.2,
    "confidence_score": 91,
    "model_version": "v3",
}


class Sleeps(list[float]):
    async def __call__(self, seconds: float) -> None:
        self.append(seconds)


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


async def _detect(sleeps: Sleeps) -> AiDetection:
    async with httpx.AsyncClient() as client:
        return await detect(AUDIO, "key-123", client=client, sleep=sleeps)


@respx.mock
async def test_an_answer_is_kept_whole(sleeps: Sleeps) -> None:
    route = respx.post(DETECT_URL).mock(return_value=httpx.Response(200, json=ANSWER))

    result = await _detect(sleeps)

    assert result == AiDetection(status="checked", response=ANSWER, http_status=200)
    request = route.calls.last.request
    assert request.headers["X-API-Key"] == "key-123"
    assert json.loads(request.content) == {"audioUrl": AUDIO}
    assert sleeps == []


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 404])
async def test_a_refusal_is_not_tried_again(sleeps: Sleeps, status: int) -> None:
    route = respx.post(DETECT_URL).mock(
        return_value=httpx.Response(status, json={"error": "Audio too short"})
    )

    result = await _detect(sleeps)

    assert route.call_count == 1
    assert (result.status, result.http_status) == ("error", status)
    assert result.error is not None and "Audio too short" in result.error


@respx.mock
@pytest.mark.parametrize("status", sorted(shlabs.RETRY_STATUSES))
async def test_a_busy_answer_is_tried_again(sleeps: Sleeps, status: int) -> None:
    route = respx.post(DETECT_URL).mock(
        side_effect=[httpx.Response(status), httpx.Response(200, json=ANSWER)]
    )

    result = await _detect(sleeps)

    assert route.call_count == 2
    assert result.status == "checked"
    assert sleeps == [shlabs.BACKOFF_S[0]]


@respx.mock
async def test_it_gives_up_after_every_attempt(sleeps: Sleeps) -> None:
    route = respx.post(DETECT_URL).mock(return_value=httpx.Response(503, text="busy"))

    result = await _detect(sleeps)

    assert route.call_count == shlabs.ATTEMPTS
    assert sleeps == list(shlabs.BACKOFF_S)
    assert (result.status, result.http_status) == ("error", 503)
    assert result.error == "SH Labs answered 503: busy"


@respx.mock
async def test_a_request_that_fails_outright_is_tried_again(sleeps: Sleeps) -> None:
    respx.post(DETECT_URL).mock(
        side_effect=[httpx.ConnectTimeout("slow"), httpx.Response(200, json=ANSWER)]
    )

    assert (await _detect(sleeps)).status == "checked"


@respx.mock
async def test_a_request_that_always_fails_is_an_error(sleeps: Sleeps) -> None:
    respx.post(DETECT_URL).mock(side_effect=httpx.ConnectError("down"))

    result = await _detect(sleeps)

    assert result == AiDetection(status="error", error="request failed: ConnectError")


@respx.mock
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("not json", "SH Labs answered with no JSON"),
        ("[1, 2]", "SH Labs answered with no object"),
    ],
)
async def test_an_answer_that_is_not_a_result_is_an_error(
    sleeps: Sleeps, body: str, error: str
) -> None:
    respx.post(DETECT_URL).mock(return_value=httpx.Response(200, text=body))

    assert await _detect(sleeps) == AiDetection(
        status="error", error=error, http_status=200
    )


@respx.mock
async def test_detect_makes_and_closes_its_own_client(sleeps: Sleeps) -> None:
    respx.post(DETECT_URL).mock(return_value=httpx.Response(200, json=ANSWER))

    result = await detect(AUDIO, "key-123", sleep=sleeps)

    assert result.status == "checked"


@respx.mock
@pytest.mark.parametrize(
    "source",
    [{"spotifyTrackId": "2JUDGXTQYGQZrVVUgq40Ke"}, {"isrc": "USRC17607839"}],
)
async def test_a_song_given_as_a_link_is_sent_in_its_own_field(
    sleeps: Sleeps, source: dict[str, str]
) -> None:
    route = respx.post(DETECT_URL).mock(return_value=httpx.Response(200, json=ANSWER))

    async with httpx.AsyncClient() as client:
        result = await detect_source(source, "key-123", client=client, sleep=sleeps)

    assert result.status == "checked"
    assert json.loads(route.calls.last.request.content) == source
