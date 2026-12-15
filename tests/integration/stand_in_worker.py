"""deejaytools-worker-cog's song builds and FX Drive jobs, run in the test
process through the worker routes (``/v1/worker/song-builds``,
``/v1/worker/drive-jobs``), for tests that follow an upload or an FX song
through to its Drive file (ADR-0020).

The stand-in does what the worker does with a claim and nothing more: the
API decides what is built, named, tagged and recorded. Its Drive is the
test's :class:`WorkerDrive` (``use_drive``); its tagging (``tag``) keeps
the bytes as they are unless a test replaces it (the worker's own tagging
is tested in deejaytools-worker-cog).
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

import httpx

from api_deejaytools.services.song_lengths import read_duration_ms

KEY = "stand-in-worker-key"
HEADERS = {"Authorization": f"Bearer {KEY}"}


class WorkerDrive(Protocol):
    """The Drive calls the worker makes for a song build and the FX kinds."""

    async def upload_song_file(self, data: bytes, **kwargs: Any) -> str: ...

    async def share_song_file(self, file_id: str, emails: list[str]) -> Any: ...

    async def upload_fx_original(self, data: bytes, **kwargs: Any) -> str: ...

    async def download_file(self, file_id: str) -> bytes: ...

    async def upload_fx_tagged(self, data: bytes, **kwargs: Any) -> str: ...

    async def copy_fx_to_event_folder(self, source: str, **kwargs: Any) -> Any: ...


class _NoDrive:
    """A Drive no test set up: any call fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the stand-in worker called Drive ({name}) unset")


def keep_bytes(data: bytes, **_tags: Any) -> bytes:
    """The stand-in's tagging: the bytes, unchanged."""
    return data


_drive: Any = _NoDrive()
tag = keep_bytes
_in_flight: set[asyncio.Task[bool]] = set()


def use_drive(drive: Any) -> None:
    """Make ``drive`` the stand-in worker's Drive."""
    global _drive
    _drive = drive


def reset() -> None:
    global _drive, tag
    _drive = _NoDrive()
    tag = keep_bytes


def _client() -> httpx.AsyncClient:
    from api_deejaytools.main import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://worker"
    )


async def _post(
    client: httpx.AsyncClient, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    res = await client.post(path, headers=HEADERS, json=body)
    assert res.status_code == 200, f"{path}: {res.status_code} {res.text}"
    data: dict[str, Any] = res.json()["data"]
    return data


# --- song builds ----------------------------------------------------------------


async def build_next_song() -> bool:
    """Claim the song build due first and run it as the worker does: renew
    the lease, tag and upload the staged bytes unless a file is recorded,
    share the file, complete the build; a step that raises fails it. False
    when none was claimed."""
    base = "/v1/worker/song-builds"
    async with _client() as client:
        claim = (await _post(client, f"{base}/claim"))["claim"]
        if claim is None:
            return False
        claim_id = claim["claim_id"]
        try:
            file_id = claim["drive_file_id"]
            duration_ms: int | None = None
            if file_id is None:
                await _post(client, f"{base}/{claim_id}/renew")
                res = await client.get(f"{base}/{claim_id}/staged", headers=HEADERS)
                assert res.status_code == 200, res.text
                data = res.content
                duration_ms = await asyncio.to_thread(read_duration_ms, data)
                tagged = await asyncio.to_thread(
                    tag, data, **claim["tags"], mime_type=claim["mime_type"]
                )
                await _post(client, f"{base}/{claim_id}/renew")
                uploaded = await _drive.upload_song_file(
                    tagged,
                    filename=claim["filename"],
                    mime_type=claim["mime_type"],
                    folder_id=claim["folder_id"],
                    app_properties=claim["app_properties"],
                )
                recorded = await _post(
                    client, f"{base}/{claim_id}/drive-file", {"file_id": uploaded}
                )
                file_id = recorded["drive_file_id"]
            await _drive.share_song_file(file_id, claim["share_with"])
        except Exception as exc:  # noqa: BLE001 - failed through the API
            error = str(exc) or type(exc).__name__
            await _post(client, f"{base}/{claim_id}/fail", {"error": error})
            return True
        await _post(
            client,
            f"{base}/{claim_id}/complete",
            {"duration_ms": duration_ms} if duration_ms else None,
        )
    return True


def start_build() -> None:
    """Run the next song build in the background, as a wake-up does."""
    task = asyncio.ensure_future(build_next_song())
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)


async def wait_for_builds() -> None:
    """Wait for every build the stand-in started."""
    while _in_flight:
        builds = list(_in_flight)
        await asyncio.gather(*builds, return_exceptions=True)
        _in_flight.difference_update(builds)


# --- FX Drive jobs --------------------------------------------------------------


async def _fx_result(
    client: httpx.AsyncClient, job: dict[str, Any]
) -> dict[str, Any] | None:
    """Do the claimed FX job's Drive work; its completion's result."""
    context = job["context"]
    if context is None:
        return None
    if job["kind"] == "build_fx_song":
        res = await client.get(
            f"/v1/worker/drive-jobs/{job['id']}/staged", headers=HEADERS
        )
        assert res.status_code == 200, res.text
        file_id = await _drive.upload_fx_original(
            res.content,
            filename=context["filename"],
            mime_type=context["mime_type"],
            fx_song_id=context["fx_song_id"],
        )
        return {"original_file_id": file_id}
    if job["kind"] == "retag_fx_song":
        data = await _drive.download_file(context["source_file_id"])
        tagged = await asyncio.to_thread(
            tag, data, **context["tags"], mime_type=context["mime_type"]
        )
        file_id = await _drive.upload_fx_tagged(
            tagged,
            filename=context["filename"],
            mime_type=context["mime_type"],
            tag=context["tag"],
            event_only=context["event_only"],
        )
        return {
            "file_id": file_id,
            "tagged_with": context["tagged_with"],
            "replaces": context["replaces"],
        }
    copy = await _drive.copy_fx_to_event_folder(
        context["source_file_id"],
        tag=context["tag"],
        filename=context["filename"],
        season_year=context["season_year"],
        event_name=context["event_name"],
        category=context["category"],
        subcategory=context["subcategory"] or None,
    )
    return {
        "file_id": copy.file_id,
        "folder_id": copy.folder_id,
        "source_file_id": context["source_file_id"],
    }


async def run_fx_job() -> str | None:
    """Claim the Drive job due first, which must be an FX kind, and run it
    as the worker does; a job its Drive work raises for is failed. Its kind,
    or None when none was due."""
    async with _client() as client:
        job = (await _post(client, "/v1/worker/drive-jobs/claim"))["job"]
        if job is None:
            return None
        assert job["kind"] in {
            "build_fx_song",
            "retag_fx_song",
            "place_event_fx",
        }, f"not an FX job: {job['kind']}"
        try:
            result = await _fx_result(client, job)
        except Exception as exc:  # noqa: BLE001 - failed through the API
            await _post(
                client,
                f"/v1/worker/drive-jobs/{job['id']}/fail",
                {"error": str(exc) or type(exc).__name__, "refused": False},
            )
            return str(job["kind"])
        await _post(
            client,
            f"/v1/worker/drive-jobs/{job['id']}/complete",
            None if result is None else {"result": result},
        )
        return str(job["kind"])
