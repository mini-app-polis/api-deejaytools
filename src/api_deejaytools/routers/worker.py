"""``/v1/worker/...`` — the routes deejaytools-worker-cog works through (ADR-0020).

The worker reaches the jobs handed to it only here: it claims one, does the
Drive work itself, and reports the outcome. Claims, leases and retries stay
in the API, next to the rows: a Drive job is claimed with the scheduler's
own claim (``FOR UPDATE SKIP LOCKED``, the same lease, the same backoff and
attempt limit), and the deleted-event folder sweep, which has no row, with
a lease in ``worker_leases``.

Gate: the machine's named key (``require_machine_scope``,
``deejaytools.worker.run``); anything else is a 401. Then the job type's
switch: with ``WORKER_DRIVE_JOBS`` or ``WORKER_FOLDER_SWEEP`` off, the
scheduler runs that type here as before, and its routes answer
``409 NOT_HANDED_TO_WORKER``. A claim whose lease ran out, with the job or
sweep claimed again since, is ``409 LEASE_LOST``.

Not in the OpenAPI document: no browser calls these, and the worker's side
of the contract is pinned by tests/fixtures/worker_contract.json.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, require_machine_scope
from ..config import get_settings
from ..database import get_db_session
from ..errors import ApiError, Envelope, api_error, bad_request, success
from ..services import scheduler, worker_queue
from ..services.drive_jobs import processor, sweep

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


class CompleteBody(BaseModel):
    """What the worker reports when a Drive job succeeded: the kind's result
    (``RESULTS``); nothing for the other kinds."""

    result: CopyResult | ShareFolderResult | MoveSharesResult | None = Field(
        default=None, description="The kind's result; none for the other kinds."
    )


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
        "The oldest due Drive job of a kind handed to the worker, claimed with the scheduler's lease; null when none is due. A job of a kind with a claim context (copy, rename, move and the share kinds) carries what its runner reads. 409 NOT_HANDED_TO_WORKER while the Drive jobs switch is off."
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
        "Marks the job done; a copy, share_event_folder or move_user_shares completion carries its result (400 without it), recorded as the scheduler's run records it. 409 LEASE_LOST when the worker no longer holds the job."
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
