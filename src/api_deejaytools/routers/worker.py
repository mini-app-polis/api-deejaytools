"""``/v1/worker/...`` — the routes deejaytools-worker-cog works through (ADR-0020).

The worker reaches the jobs handed to it only here: it claims one, does the
Drive work itself, and reports the outcome. Claims, leases and retries stay
in the API, next to the rows: a Drive job is claimed with the scheduler's
own claim (``FOR UPDATE SKIP LOCKED``, the same lease, the same backoff and
attempt limit), and the deleted-event folder sweep, which has no row, with
a lease in ``worker_leases``. The bytes an FX upload staged in the database
reach the worker for the ``build_fx_song`` job it holds, and only then
(``/drive-jobs/{id}/staged``). Song lengths, audio checks and the waveform
backfill have no row either: each is claimed one song at a time, with a
lease per song in ``worker_leases`` (``services/song_leases.py``), and
completed with what the worker computed, which the API records as the
scheduler's step records its own. A song build is claimed with the build's
own claim and lease on its ``song_uploads`` row (ADR-0001), its filename
reserved by the claim; the worker fetches its staged bytes, records the
Drive file id as soon as its upload returns, and completes or fails it
(``services/song_builds/worker.py``).

Gate: the machine's named key (``require_machine_scope``,
``deejaytools.worker.run``); anything else is a 401. Then the job type's
switch: with ``WORKER_DRIVE_JOBS``, ``WORKER_FOLDER_SWEEP``,
``WORKER_SONG_LENGTHS``, ``WORKER_AUDIO_CHECKS``, ``WORKER_WAVEFORMS`` or
``WORKER_SONG_BUILDS`` off, the scheduler runs that type here as before, and its routes answer
``409 NOT_HANDED_TO_WORKER``. A claim whose lease ran out, with the job or
sweep claimed again since, is ``409 LEASE_LOST``.

Not in the OpenAPI document: no browser calls these, and the worker's side
of the contract is pinned by tests/fixtures/worker_contract.json.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, Path, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, require_machine_scope
from ..config import get_settings
from ..database import get_db_session
from ..errors import ApiError, Envelope, api_error, bad_request, not_found, success
from ..services import (
    audio_checks,
    scheduler,
    song_leases,
    song_lengths,
    song_waveforms,
    worker_queue,
)
from ..services.audio_checks import AudioMeasurement, Waveform
from ..services.drive_jobs import BUILD_FX_SONG, processor, sweep
from ..services.drive_jobs.fx_jobs import staged_fx_bytes
from ..services.song_builds import worker as song_build_worker

router = APIRouter(prefix="/v1/worker", tags=["worker"], include_in_schema=False)

NOT_HANDED = "NOT_HANDED_TO_WORKER"
LEASE_LOST = "LEASE_LOST"

#: Every worker route answers the standard envelope. Its ``data`` is pinned by
#: the worker contract fixture, not by a model here, so it passes unfiltered.
WorkerResponse = Envelope[dict[str, Any]]


class FailBody(BaseModel):
    """What the worker reports when a Drive job failed."""

    error: str = Field(
        ..., min_length=1, max_length=2000, description="What went wrong."
    )
    refused: bool = Field(
        default=False,
        description="True when retrying cannot help: the job fails at once.",
    )


class CopyResult(BaseModel):
    """The copy the worker made for a ``copy`` job."""

    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(
        ..., min_length=1, max_length=200, description="The copy's Drive file id."
    )
    reused: bool = Field(
        default=False,
        description="True when an earlier copy tagged for the submission was found.",
    )


class ShareFolderResult(BaseModel):
    """The folder the worker shared for a ``share_event_folder`` job."""

    model_config = ConfigDict(extra="forbid")

    folder_id: str = Field(
        ..., min_length=1, max_length=200, description="The shared folder's Drive id."
    )


class MovedShare(BaseModel):
    """One folder or song file a ``move_user_shares`` job moved."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["folder", "song_file"] = Field(
        ..., description="Whether a folder or a song file moved."
    )
    file_id: str = Field(
        ..., min_length=1, max_length=200, description="Its Drive file id."
    )
    removed: int = Field(
        ..., ge=0, description="Reader permissions of the old address removed."
    )
    shared: bool | None = Field(
        default=None,
        description="A song file: whether the new address was shared (best effort).",
    )


class MoveSharesResult(BaseModel):
    """What the worker moved for a ``move_user_shares`` job."""

    model_config = ConfigDict(extra="forbid")

    moved: list[MovedShare] = Field(
        ..., max_length=10_000, description="Each folder and song file moved."
    )


class FxOriginalResult(BaseModel):
    """The original the worker stored for a ``build_fx_song`` job."""

    model_config = ConfigDict(extra="forbid")

    original_file_id: str = Field(
        ..., min_length=1, max_length=200, description="The original's Drive file id."
    )


class FxTaggedResult(BaseModel):
    """The tagged file the worker wrote for a ``retag_fx_song`` job, with the
    claim's ``tagged_with`` and ``replaces``."""

    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(
        ..., min_length=1, max_length=200, description="The tagged file's Drive id."
    )
    tagged_with: str = Field(
        ...,
        min_length=1,
        max_length=1000,
        description="The claim's tagged_with: what the file was written from.",
    )
    replaces: str = Field(
        ...,
        max_length=200,
        description="The claim's replaces: the tagged file it replaces, or empty.",
    )


class EventFxResult(BaseModel):
    """The event copy the worker made for a ``place_event_fx`` job."""

    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(
        ..., min_length=1, max_length=200, description="The copy's Drive file id."
    )
    folder_id: str = Field(
        ..., min_length=1, max_length=200, description="The folder it is in."
    )
    source_file_id: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="The claim's source_file_id: the tagged file copied.",
    )


class CompleteBody(BaseModel):
    """What the worker reports when a Drive job succeeded: the kind's result
    (``RESULTS``); nothing for the other kinds. Each result has its own keys,
    so a body reads as one kind's at most."""

    result: (
        CopyResult
        | ShareFolderResult
        | MoveSharesResult
        | FxOriginalResult
        | FxTaggedResult
        | EventFxResult
        | None
    ) = Field(default=None, description="The kind's result; none for the other kinds.")


RESULTS: dict[str, tuple[type[BaseModel], str]] = {
    "copy": (CopyResult, "A copy job is completed with its copy's file_id"),
    "share_event_folder": (
        ShareFolderResult,
        "A share_event_folder job is completed with the folder_id it shared",
    ),
    "move_user_shares": (
        MoveSharesResult,
        "A move_user_shares job is completed with the shares it moved",
    ),
    "build_fx_song": (
        FxOriginalResult,
        "A build_fx_song job is completed with the original_file_id it stored",
    ),
    "retag_fx_song": (
        FxTaggedResult,
        "A retag_fx_song job is completed with its tagged file, tagged_with and "
        "replaces",
    ),
    "place_event_fx": (
        EventFxResult,
        "A place_event_fx job is completed with its copy, folder_id and source_file_id",
    ),
}
"""The kinds completed with a result: its model, and the 400's message
without it."""


class SweepDoneBody(BaseModel):
    """What the worker reports when a sweep finished."""

    trashed: int = Field(..., ge=0, description="Event folders it trashed.")


def _not_handed(what: str) -> ApiError:
    return api_error(409, NOT_HANDED, f"{what} are not handed to the worker")


def _lease_lost() -> ApiError:
    return api_error(409, LEASE_LOST, "This claim no longer holds the lease")


def _drive_kinds() -> frozenset[str]:
    kinds = worker_queue.worker_kinds()
    if not kinds:
        raise _not_handed("Drive jobs")
    return kinds


def _sweep_handed() -> None:
    if not get_settings().WORKER_FOLDER_SWEEP:
        raise _not_handed("Folder sweeps")


@router.post(
    "/drive-jobs/claim",
    response_model=WorkerResponse,
    summary="Claim the next Drive job handed to the worker",
    description=(
        "The oldest due Drive job of a kind handed to the worker, claimed with the scheduler's lease; null when none is due. A job of a kind with a claim context (copy, rename, move, the share kinds and the FX kinds) carries what its runner reads. 409 NOT_HANDED_TO_WORKER while the Drive jobs switch is off."
    ),
)
async def claim_drive_job(
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Claim the oldest due Drive job handed to the worker, or none."""
    claimed = await processor.claim_worker_job(session, _drive_kinds())
    if claimed is None:
        return success({"job": None})
    job, lease_expires_at, context = claimed
    data: dict[str, Any] = {
        "id": job.id,
        "kind": job.kind,
        "file_id": job.file_id,
        "attempts": job.attempts,
        "lease_expires_at": lease_expires_at,
    }
    if job.kind in processor.CONTEXT_KINDS:
        data["context"] = context
    return success({"job": data})


@router.post(
    "/drive-jobs/{id}/complete",
    response_model=WorkerResponse,
    summary="Record that the worker did a Drive job",
    description=(
        "Marks the job done; a copy, share_event_folder, move_user_shares or FX completion carries its result (400 without it), recorded as the scheduler's run records it. 409 LEASE_LOST when the worker no longer holds the job."
    ),
)
async def complete_drive_job(
    id: Annotated[str, Path(description="Job id.")],
    body: CompleteBody | None = None,
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Record that the worker did the job: the kind's result (``RESULTS``)
    is recorded as the scheduler's run records it."""
    job = await processor.running_worker_job(session, id, _drive_kinds())
    if job is None:
        raise _lease_lost()
    result = body.result if body else None
    expected = RESULTS.get(job.kind)
    if expected is not None and not isinstance(result, expected[0]):
        raise bad_request(expected[1])
    completed = await processor.complete_worker_job(
        session, job, result.model_dump() if expected and result else None
    )
    if not completed:
        raise _lease_lost()
    return success({"id": id, "status": "done"})


@router.get(
    "/drive-jobs/{id}/staged",
    response_class=Response,
    response_model=None,
    summary="Fetch the staged bytes of a build_fx_song job the worker holds",
    description=(
        "The FX upload's bytes, as staged, for the build_fx_song job the worker holds, as application/octet-stream. 404 when the job is of another kind or nothing is staged (the song was removed meanwhile: the worker fails the job, and its next claim finds nothing to do). 409 LEASE_LOST when the worker no longer holds the job."
    ),
)
async def get_staged_bytes(
    id: Annotated[str, Path(description="Job id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Serve the staged bytes of the build the worker holds."""
    job = await processor.running_worker_job(session, id, _drive_kinds())
    if job is None:
        raise _lease_lost()
    if job.kind != BUILD_FX_SONG or not job.fx_song_id:
        raise not_found("Staged bytes")
    data = await staged_fx_bytes(session, job.fx_song_id)
    if data is None:
        raise not_found("Staged bytes")
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/drive-jobs/{id}/fail",
    response_model=WorkerResponse,
    summary="Record that a Drive job failed",
    description=(
        "Retried with the scheduler's backoff up to its attempt limit, or failed at once when refused. 409 LEASE_LOST when the worker no longer holds the job."
    ),
)
async def fail_drive_job(
    body: FailBody,
    id: Annotated[str, Path(description="Job id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Record that the job failed: retried with backoff, or failed for good."""
    job = await processor.running_worker_job(session, id, _drive_kinds())
    if job is None:
        raise _lease_lost()
    await processor.fail_worker_job(session, job, body.error, refused=body.refused)
    return success({"id": id})


@router.post(
    "/folder-sweep/claim",
    response_model=WorkerResponse,
    summary="Claim the deleted-event folder sweep",
    description=(
        "The sweep's lease, its limit, and the event folders it must keep; null when another claim holds it. 409 NOT_HANDED_TO_WORKER while the folder sweep switch is off."
    ),
)
async def claim_folder_sweep(
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Claim the deleted-event folder sweep, with the folders it must keep."""
    _sweep_handed()
    claimed = await sweep.claim_sweep(session)
    if claimed is None:
        return success({"claim": None})
    claim_id, lease_expires_at = claimed
    mapped = await sweep.mapped_event_folders(session)
    return success(
        {
            "claim": {
                "claim_id": claim_id,
                "lease_expires_at": lease_expires_at,
                "limit": scheduler.EVENT_FOLDER_SWEEP_LIMIT,
                "keep": [
                    {"season": season, "name": name} for season, name in sorted(mapped)
                ],
            }
        }
    )


@router.post(
    "/folder-sweep/{claim_id}/complete",
    response_model=WorkerResponse,
    summary="Release the folder sweep",
    description=(
        "Releases the sweep's lease; a sweep that stopped at its limit is due again soon. 409 LEASE_LOST when the claim no longer holds the lease."
    ),
)
async def complete_folder_sweep(
    body: SweepDoneBody,
    claim_id: Annotated[str, Path(description="The sweep's claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Release the sweep's lease; a sweep stopped at its limit is due again
    soon."""
    _sweep_handed()
    if not await sweep.release_sweep(session, claim_id):
        raise _lease_lost()
    if body.trashed >= scheduler.EVENT_FOLDER_SWEEP_LIMIT:
        scheduler.note_event_folder_sweep_backlog()
    return success({"claim_id": claim_id, "trashed": body.trashed})


# --- song lengths, audio checks and the waveform backfill --------------------


class SongFailBody(BaseModel):
    """What the worker reports when it could not compute a song's step."""

    error: str = Field(
        ..., min_length=1, max_length=2000, description="What went wrong."
    )


class SongLengthResult(BaseModel):
    """The length the worker read from a song's file headers (mutagen)."""

    model_config = ConfigDict(extra="forbid")

    duration_ms: int = Field(
        ..., gt=0, description="How long the file plays, in whole milliseconds."
    )


_Level = Annotated[float, Field(ge=0, le=1)]
_Levels = Annotated[list[_Level], Field(min_length=1, max_length=2000)]


class WaveformResult(BaseModel):
    """The waveform the worker drew from a song's file: as many peaks as RMS
    levels, each a fraction of full scale from 0 to 1."""

    model_config = ConfigDict(extra="forbid")

    waveform_peaks: _Levels = Field(
        ..., description="The loudest sample of each stretch, in play order."
    )
    waveform_rms: _Levels = Field(
        ..., description="The RMS level of the same stretches."
    )

    @model_validator(mode="after")
    def _same_stretches(self) -> Self:
        if len(self.waveform_peaks) != len(self.waveform_rms):
            raise ValueError("waveform_peaks and waveform_rms differ in length")
        return self


class AudioCheckResult(BaseModel):
    """What the worker measured of a song's file (ffprobe and the ebur128
    pass): an audio check's measurements as the scheduler's check stores
    them; None where a value was not measured, ``error`` when the file could
    not be measured."""

    model_config = ConfigDict(extra="forbid")

    extension: str | None = Field(
        None, max_length=20, description="The file's extension, without the dot."
    )
    codec: str | None = Field(None, max_length=100, description="Audio codec.")
    container: str | None = Field(None, max_length=200, description="Container.")
    sample_rate_hz: int | None = Field(None, gt=0, description="Sample rate.")
    bit_depth: int | None = Field(None, gt=0, description="Bit depth, if any.")
    bitrate_bps: int | None = Field(None, gt=0, description="Bitrate.")
    channels: int | None = Field(None, gt=0, description="Channels.")
    duration_s: float | None = Field(None, description="Duration, seconds.")
    integrated_lufs: float | None = Field(None, description="Integrated loudness.")
    true_peak_dbtp: float | None = Field(None, description="True peak, dBTP.")
    max_short_term_lufs: float | None = Field(
        None, description="Loudest short-term loudness."
    )
    loudness_range_lu: float | None = Field(None, description="Loudness range.")
    waveform_peaks: _Levels | None = Field(None, description="Waveform peaks.")
    waveform_rms: _Levels | None = Field(None, description="Waveform RMS levels.")
    error: str | None = Field(
        None, max_length=500, description="Why the file could not be measured."
    )

    def measurement(self) -> AudioMeasurement:
        """These values as the scheduler's check holds them."""
        values = self.model_dump(exclude={"extension"})
        for key in ("waveform_peaks", "waveform_rms"):
            if values[key] is not None:
                values[key] = tuple(values[key])
        return AudioMeasurement(**values)


def _song_step_handed(enabled: bool, what: str) -> None:
    if not enabled:
        raise _not_handed(what)


def _claimed(claim: dict[str, object] | None) -> Any:
    return success({"claim": claim})


@router.post(
    "/song-lengths/claim",
    response_model=WorkerResponse,
    summary="Claim the next song to measure the length of",
    description=(
        "The next song without a length, as the scheduler's step picks it, leased to the worker: its claim, lease and Drive file; null when none is due. 409 NOT_HANDED_TO_WORKER while the song lengths switch is off."
    ),
)
async def claim_song_length(
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Lease the next song to measure to the worker, or none."""
    _song_step_handed(get_settings().WORKER_SONG_LENGTHS, "Song lengths")
    return _claimed(await song_lengths.claim_song_length(session))


@router.post(
    "/song-lengths/{claim_id}/complete",
    response_model=WorkerResponse,
    summary="Record the length the worker read",
    description=(
        "Stores the song's length as the scheduler's step does and releases its lease. 409 LEASE_LOST when the claim no longer holds it."
    ),
)
async def complete_song_length(
    body: SongLengthResult,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Record the song's length and release its lease."""
    _song_step_handed(get_settings().WORKER_SONG_LENGTHS, "Song lengths")
    song_id = await song_leases.release_song(session, song_leases.SONG_LENGTH, claim_id)
    if song_id is None:
        raise _lease_lost()
    await song_lengths.record_length(session, song_id, body.duration_ms)
    return success({"claim_id": claim_id, "song_id": song_id, "recorded": True})


@router.post(
    "/song-lengths/{claim_id}/fail",
    response_model=WorkerResponse,
    summary="Record that a song's length could not be read",
    description=(
        "Stamps the song as tried, as the scheduler's step does a file it cannot download or read: it is tried again a day later. 409 LEASE_LOST when the claim no longer holds its lease."
    ),
)
async def fail_song_length(
    body: SongFailBody,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Stamp the song as tried and release its lease."""
    _song_step_handed(get_settings().WORKER_SONG_LENGTHS, "Song lengths")
    song_id = await song_leases.release_song(session, song_leases.SONG_LENGTH, claim_id)
    if song_id is None:
        raise _lease_lost()
    song_lengths.log_failure(song_id, body.error)
    await song_lengths.record_length(session, song_id, None)
    return success({"claim_id": claim_id, "song_id": song_id})


@router.post(
    "/audio-checks/claim",
    response_model=WorkerResponse,
    summary="Claim the next song to check the audio of",
    description=(
        "The next song due for its audio check, as the scheduler's step picks it, leased to the worker: its claim, lease, Drive file, the extension its names give (null: read it from the bytes) and the waveform's number of peaks; null when none is due. 409 NOT_HANDED_TO_WORKER while the audio checks switch is off."
    ),
)
async def claim_audio_check(
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Lease the next song to check to the worker, or none."""
    _song_step_handed(get_settings().WORKER_AUDIO_CHECKS, "Audio checks")
    return _claimed(await audio_checks.claim_audio_check(session))


@router.post(
    "/audio-checks/{claim_id}/complete",
    response_model=WorkerResponse,
    summary="Record the audio check the worker measured",
    description=(
        "Stores the measurements, with SH Labs' AI detection, as the scheduler's check does, under the song's check lock and only while it is still due (recorded false when its build or a recheck checked it meanwhile), and releases the lease. 409 LEASE_LOST when the claim no longer holds it."
    ),
)
async def complete_audio_check(
    body: AudioCheckResult,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Record the song's check and release its lease."""
    _song_step_handed(get_settings().WORKER_AUDIO_CHECKS, "Audio checks")
    song_id = await song_leases.release_song(session, song_leases.AUDIO_CHECK, claim_id)
    if song_id is None:
        raise _lease_lost()
    recorded = await audio_checks.record_worker_check(
        session, song_id, body.extension, body.measurement()
    )
    return success({"claim_id": claim_id, "song_id": song_id, "recorded": recorded})


@router.post(
    "/audio-checks/{claim_id}/fail",
    response_model=WorkerResponse,
    summary="Record that a song's audio could not be checked",
    description=(
        "Stores the check with the worker's error, as the scheduler's check stores a file it cannot download, so it is tried again a day later, and releases the lease. 409 LEASE_LOST when the claim no longer holds it."
    ),
)
async def fail_audio_check(
    body: SongFailBody,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Store the failed check and release its lease."""
    _song_step_handed(get_settings().WORKER_AUDIO_CHECKS, "Audio checks")
    song_id = await song_leases.release_song(session, song_leases.AUDIO_CHECK, claim_id)
    if song_id is None:
        raise _lease_lost()
    recorded = await audio_checks.record_worker_check(
        session, song_id, None, audio_checks.failed_measurement(body.error)
    )
    return success({"claim_id": claim_id, "song_id": song_id, "recorded": recorded})


@router.post(
    "/waveforms/claim",
    response_model=WorkerResponse,
    summary="Claim the next song to draw the waveform of",
    description=(
        "The next measured song without its waveform, as the backfill picks it, leased to the worker: its claim, lease, Drive file, the suffix to decode it under and the number of peaks; null when none is due. 409 NOT_HANDED_TO_WORKER while the waveforms switch is off."
    ),
)
async def claim_waveform(
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Lease the next song to draw to the worker, or none."""
    _song_step_handed(get_settings().WORKER_WAVEFORMS, "Waveforms")
    return _claimed(await song_waveforms.claim_waveform(session))


@router.post(
    "/waveforms/{claim_id}/complete",
    response_model=WorkerResponse,
    summary="Record the waveform the worker drew",
    description=(
        "Stores the peaks and RMS levels as the backfill does (recorded false when a check wrote its own meanwhile, which is kept) and releases the lease. 409 LEASE_LOST when the claim no longer holds it."
    ),
)
async def complete_waveform(
    body: WaveformResult,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Record the song's waveform and release its lease."""
    _song_step_handed(get_settings().WORKER_WAVEFORMS, "Waveforms")
    song_id = await song_leases.release_song(session, song_leases.WAVEFORM, claim_id)
    if song_id is None:
        raise _lease_lost()
    drawn = Waveform(peaks=tuple(body.waveform_peaks), rms=tuple(body.waveform_rms))
    recorded = await song_waveforms.record_waveform(session, song_id, drawn)
    return success({"claim_id": claim_id, "song_id": song_id, "recorded": recorded})


@router.post(
    "/waveforms/{claim_id}/fail",
    response_model=WorkerResponse,
    summary="Record that a song's waveform could not be drawn",
    description=(
        "Stamps the try, as the backfill does a file it cannot download or read: tried again a day later, any peaks kept meanwhile. 409 LEASE_LOST when the claim no longer holds its lease."
    ),
)
async def fail_waveform(
    body: SongFailBody,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Stamp the try and release the song's lease."""
    _song_step_handed(get_settings().WORKER_WAVEFORMS, "Waveforms")
    song_id = await song_leases.release_song(session, song_leases.WAVEFORM, claim_id)
    if song_id is None:
        raise _lease_lost()
    song_waveforms.log_failure(song_id, body.error)
    await song_waveforms.record_waveform(session, song_id, None)
    return success({"claim_id": claim_id, "song_id": song_id})


# --- song builds -------------------------------------------------------------


class SongBuildFileBody(BaseModel):
    """The file the worker uploaded for a song build."""

    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(
        ..., min_length=1, max_length=200, description="The uploaded file's Drive id."
    )


class SongBuildDoneBody(BaseModel):
    """What the worker reports when a song build succeeded."""

    model_config = ConfigDict(extra="forbid")

    duration_ms: int | None = Field(
        default=None,
        gt=0,
        description="How long the file plays, read from the bytes; null when "
        "not read (the song-length step reads it later).",
    )


def _builds_handed() -> None:
    _song_step_handed(get_settings().WORKER_SONG_BUILDS, "Song builds")


@router.post(
    "/song-builds/claim",
    response_model=WorkerResponse,
    summary="Claim the next song build",
    description=(
        "The build due first, claimed with the build's own claim and lease (ADR-0001): its filename reserved, the folder to upload into, the tags to write, the appProperties to store, the addresses to share with, and the Drive file already recorded for it (null: upload one); null when none is due and free. 409 NOT_HANDED_TO_WORKER while the song builds switch is off."
    ),
)
async def claim_song_build(
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
) -> Any:
    """Claim the next due song build for the worker, or none."""
    _builds_handed()
    return _claimed(await song_build_worker.claim_build())


@router.post(
    "/song-builds/{claim_id}/renew",
    response_model=WorkerResponse,
    summary="Renew a song build's lease",
    description=(
        "Renews the lease while the worker works, as the build's heartbeat does. 409 LEASE_LOST when the claim no longer holds the build."
    ),
)
async def renew_song_build(
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
) -> Any:
    """Renew the build's lease."""
    _builds_handed()
    renewed = await song_build_worker.renew(claim_id)
    if renewed is None:
        raise _lease_lost()
    song_id, lease_expires_at = renewed
    return success(
        {"claim_id": claim_id, "song_id": song_id, "lease_expires_at": lease_expires_at}
    )


@router.get(
    "/song-builds/{claim_id}/staged",
    response_class=Response,
    response_model=None,
    summary="Fetch the staged bytes of a song build the worker holds",
    description=(
        "The upload's bytes, as staged, as application/octet-stream. 409 LEASE_LOST when the claim no longer holds the build."
    ),
)
async def get_song_build_bytes(
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
) -> Response:
    """Serve the staged bytes of the build the worker holds."""
    _builds_handed()
    data = await song_build_worker.staged_bytes(claim_id)
    if data is None:
        raise _lease_lost()
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/song-builds/{claim_id}/drive-file",
    response_model=WorkerResponse,
    summary="Record the file a song build uploaded",
    description=(
        "Records the Drive file id as soon as the upload returns, only over none, and renews the lease, so a retry finds it and never uploads again. recorded false when the build had a file already: that one is kept, and a different one posted is queued for trashing. 409 LEASE_LOST when the claim no longer holds the build."
    ),
)
async def record_song_build_file(
    body: SongBuildFileBody,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
) -> Any:
    """Record the uploaded file on the build, only over none."""
    _builds_handed()
    recorded = await song_build_worker.record_file(claim_id, body.file_id)
    if recorded is None:
        raise _lease_lost()
    return success({"claim_id": claim_id, **recorded})


@router.post(
    "/song-builds/{claim_id}/complete",
    response_model=WorkerResponse,
    summary="Record that a song build finished",
    description=(
        'Records the song with its file as the build does: "song added", the event copies re-queued, the staged bytes dropped (a song deleted meanwhile has its file deprecated: built false). 400 before its file is recorded. 409 LEASE_LOST when the claim no longer holds the build.'
    ),
)
async def complete_song_build(
    claim_id: Annotated[str, Path(description="The claim id.")],
    body: SongBuildDoneBody | None = None,
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
) -> Any:
    """Record the built song and release the build."""
    _builds_handed()
    try:
        done = await song_build_worker.complete_build(
            claim_id, body.duration_ms if body else None
        )
    except song_build_worker.NoFileRecorded:
        raise bad_request(
            "A song build is completed after its Drive file is recorded"
        ) from None
    if done is None:
        raise _lease_lost()
    return success({"claim_id": claim_id, **done})


@router.post(
    "/song-builds/{claim_id}/fail",
    response_model=WorkerResponse,
    summary="Record that a song build failed",
    description=(
        "Failed as the build fails: a song nothing references is deleted (any file recorded for it deprecated), and any other retried with the build's backoff up to its attempt limit, keeping the file recorded. 409 LEASE_LOST when the claim no longer holds the build."
    ),
)
async def fail_song_build(
    body: SongFailBody,
    claim_id: Annotated[str, Path(description="The claim id.")],
    _caller: Caller = Depends(require_machine_scope("deejaytools.worker.run")),
) -> Any:
    """Fail the build: delete an unreferenced song, or retry it."""
    _builds_handed()
    song_id = await song_build_worker.fail_build(claim_id, body.error)
    if song_id is None:
        raise _lease_lost()
    return success({"claim_id": claim_id, "song_id": song_id})
