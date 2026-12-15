"""Processing the ``drive_jobs`` queue: deejaytools-worker-cog's claim,
completion and failure (``claim_worker_job``, ``complete_worker_job``,
``fail_worker_job``). Every kind is the worker's.

Expired leases are reclaimed, due jobs are claimed with ``FOR UPDATE SKIP
LOCKED``, and each outcome is recorded with a ``status = 'running'`` guard,
so a run whose lease was reclaimed cannot overwrite the newer run's.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sentry_sdk
from mini_app_polis.logger import (
    LOG_FAILURE,
    LOG_WARNING,
    get_logger,
    with_log_prefix,
)
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...clock import now_ms
from ...models import DriveJob
from .. import notifications
from .copy_jobs import record_worker_copy, worker_context
from .enqueue import (
    BUILD_FX_SONG,
    MOVE,
    MOVE_USER_SHARES,
    PLACE_EVENT_FX,
    RETAG_FX_SONG,
    SHARE_EVENT_FOLDER,
    SHARE_SONG,
    UNSHARE_EVENT_FOLDER,
)
from .fx_jobs import (
    fx_worker_context,
    record_worker_event_fx,
    record_worker_fx_original,
    record_worker_fx_tagged,
)
from .job import DriveJobRefused, _Job
from .share_jobs import (
    record_worker_folder_share,
    record_worker_moved_shares,
    share_worker_context,
)

logger = get_logger()

MAX_ATTEMPTS = 10
"""Tries before a job is marked ``failed`` and reported: about three hours with
the backoff below, sized to outlast a Google-side incident, not a blip."""

LEASE_TIMEOUT_MS = 10 * 60_000
"""A job ``running`` longer than this is presumed orphaned (process died
holding it) and returned to ``pending``."""

SHARE_KINDS: frozenset[str] = frozenset(
    {SHARE_EVENT_FOLDER, UNSHARE_EVENT_FOLDER, SHARE_SONG, MOVE_USER_SHARES}
)
"""The share kinds, whose worker claim context is ``share_worker_context``."""

FX_KINDS: frozenset[str] = frozenset({BUILD_FX_SONG, RETAG_FX_SONG, PLACE_EVENT_FX})
"""The FX kinds, whose worker claim context is ``fx_worker_context``."""

CONTEXT_KINDS: frozenset[str] = (
    frozenset({"copy", "rename", MOVE}) | SHARE_KINDS | FX_KINDS
)
"""The kinds whose worker claim carries a ``context`` (``worker_context``,
``share_worker_context``, ``fx_worker_context``)."""

RESULT_KINDS: frozenset[str] = frozenset(
    {"copy", SHARE_EVENT_FOLDER, MOVE_USER_SHARES} | FX_KINDS
)
"""The kinds whose worker completion carries a ``result``."""

# Raw SQL on purpose: the claim is one statement that picks a job of the
# worker's kinds (``:kinds``) with FOR UPDATE SKIP LOCKED and returns the
# whole row, so concurrent claims take different jobs. The ORM can spell the
# parts, but not more plainly than this.
_CLAIM_WORKER_SQL = text(
    """
    UPDATE drive_jobs SET status = 'running', updated_at = :now
    WHERE id IN (
      SELECT id FROM drive_jobs
      WHERE status = 'pending' AND next_attempt_at <= :now
        AND kind = ANY(CAST(:kinds AS text[]))
      ORDER BY next_attempt_at
      LIMIT :limit
      FOR UPDATE SKIP LOCKED
    )
    RETURNING *
    """
)


def backoff_ms(attempts: int) -> int:
    """Delay before the next try, given the attempt count after the failure
    just recorded: ``min(60 s × 2^attempts, 30 min)``."""
    return min(60_000 * 2**attempts, 30 * 60_000)


async def _reclaim_stuck_jobs(db: AsyncSession, now: int) -> int:
    """Return jobs whose lease expired to ``pending``, attempts unchanged: the
    job never got a real try, the process holding it died."""
    result = await db.execute(
        update(DriveJob)
        .where(
            DriveJob.status == "running",
            DriveJob.updated_at < now - LEASE_TIMEOUT_MS,
        )
        .values(status="pending", updated_at=now)
        .returning(DriveJob.id)
    )
    ids = [r.id for r in result]
    await db.commit()
    if ids:
        logger.warning(
            with_log_prefix(
                LOG_WARNING, f"drive_jobs_reclaimed count={len(ids)} job_ids={ids}"
            )
        )
    return len(ids)


def _job_from_row(m: Any) -> _Job:
    return _Job(
        id=m["id"],
        kind=m["kind"],
        submission_id=m["submission_id"],
        file_id=m["file_id"],
        attempts=int(m["attempts"]),
        row_keys=tuple(m.keys()),
        next_attempt_at=int(m["next_attempt_at"]),
        event_id=m.get("event_id"),
        user_id=m.get("user_id"),
        event_fx_id=m.get("event_fx_id"),
        fx_song_id=m.get("fx_song_id"),
        previous_email=m.get("previous_email"),
    )


async def _mark_done(db: AsyncSession, job: _Job) -> bool:
    """Complete a job if this run still holds its lease; False when superseded."""
    result = await db.execute(
        update(DriveJob)
        .where(DriveJob.id == job.id, DriveJob.status == "running")
        .values(status="done", last_error=None, updated_at=now_ms())
        .returning(DriveJob.id)
    )
    completed = result.first() is not None
    await db.commit()
    return completed


async def _record_failure(db: AsyncSession, job: _Job, exc: Exception) -> None:
    """Reschedule (or fail) a job after its run failed, then log and report.

    The update is guarded on its own: if it fails the error is logged and
    the job stays ``running`` until the lease reclaims it.
    """
    attempts = job.attempts + 1
    # A refused job is failed at once: no retry would change its outcome.
    exhausted = isinstance(exc, DriveJobRefused) or attempts >= MAX_ATTEMPTS
    message = str(exc) or type(exc).__name__
    now = now_ms()
    next_attempt_at = now + backoff_ms(attempts)
    # recorded: this run's outcome is the job's. superseded: the guard matched
    # no row — the lease ran out and the job was reclaimed, so another run
    # owns it now and will report its own outcome (as ``_mark_done``).
    recorded = superseded = False
    try:
        result = await db.execute(
            update(DriveJob)
            .where(DriveJob.id == job.id, DriveJob.status == "running")
            .values(
                status="failed" if exhausted else "pending",
                attempts=attempts,
                next_attempt_at=next_attempt_at,
                last_error=message,
                updated_at=now,
            )
            .returning(DriveJob.id)
        )
        recorded = result.first() is not None
        await db.commit()
        superseded = not recorded
    except Exception as update_exc:  # noqa: BLE001 - see docstring
        await _safe_rollback(db)
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"drive_job_failure_update_failed job={job.id} kind={job.kind}: "
                f"{update_exc!r}",
            )
        )

    # First failure at error level too: a configuration error fails the same
    # way every attempt, and waiting for exhaustion to say so wastes hours.
    next_at = (
        "null"
        if exhausted
        else datetime.fromtimestamp(next_attempt_at / 1000, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    line = (
        f"{'drive_job_exhausted' if exhausted else 'drive_job_retrying'} "
        f"job={job.id} kind={job.kind} submission={job.submission_id} "
        f"file={job.file_id} attempts={attempts} max_attempts={MAX_ATTEMPTS} "
        f"error_message={message!r} next_attempt_at={next_at}"
    )
    if superseded:
        line += " superseded=true"
    # A job given up on is reported below by capturing its exception. An
    # ERROR line as well would reach Sentry a second time, through its
    # logging integration, as a second issue for the same failure.
    reported = exhausted and not superseded
    if reported:
        logger.warning(with_log_prefix(LOG_WARNING, line))
    elif exhausted or attempts == 1:
        logger.error(with_log_prefix(LOG_FAILURE, line))
    else:
        logger.warning(with_log_prefix(LOG_WARNING, line))

    # Only giving up is reported; every retry would bury real failures. A
    # superseded run reports nothing: the run that owns the job does, and two
    # runs at the last attempt must not make two Sentry events.
    if reported:
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", "drive_jobs")
            scope.set_tag("drive_job_kind", job.kind)
            scope.set_context(
                "drive_job",
                {
                    "job_id": job.id,
                    "kind": job.kind,
                    "submission_id": job.submission_id,
                    "file_id": job.file_id,
                    "attempts": attempts,
                },
            )
            event_id = sentry_sdk.capture_exception(exc)
        # Discord hears only of giving up, and only once the job is recorded
        # as failed: a job whose update failed stays running, is reclaimed
        # and fails again, and would otherwise be announced twice.
        if recorded:
            notifications.report_fault(
                f"drive job {job.id} ({job.kind}) · gave up after {attempts} attempts",
                exc,
                event_id=event_id,
            )


async def _safe_rollback(db: AsyncSession) -> None:
    try:
        await db.rollback()
    except Exception:  # noqa: BLE001 - the session is being abandoned anyway
        pass


async def next_due_job(db: AsyncSession) -> tuple[str, str, int] | None:
    """``(kind, id, attempts)`` of the Drive job the worker would claim first,
    pending and due or running past its lease; None when none is (the
    scheduler wakes the worker for it)."""
    now = now_ms()
    row = (
        await db.execute(
            select(DriveJob.kind, DriveJob.id, DriveJob.attempts)
            .where(
                ((DriveJob.status == "pending") & (DriveJob.next_attempt_at <= now))
                | (
                    (DriveJob.status == "running")
                    & (DriveJob.updated_at < now - LEASE_TIMEOUT_MS)
                )
            )
            .order_by(DriveJob.next_attempt_at)
            .limit(1)
        )
    ).first()
    await db.commit()
    return None if row is None else (row.kind, row.id, int(row.attempts))


async def claim_worker_job(
    db: AsyncSession, kinds: frozenset[str]
) -> tuple[_Job, int, dict[str, Any] | None] | None:
    """Claim the oldest due job of one of ``kinds`` for the worker, with the
    time its lease runs out (epoch ms) and, for ``CONTEXT_KINDS``, what the
    worker needs to run it; None when none is due.

    Expired leases are reclaimed first. The lease is ``LEASE_TIMEOUT_MS``: a
    job the worker holds longer goes back to ``pending`` and is claimed
    again. A job there is nothing to do for is done here, and one whose
    context cannot be read is failed; the next due job is claimed instead.
    """
    await _reclaim_stuck_jobs(db, now_ms())
    while True:
        now = now_ms()
        result = await db.execute(
            _CLAIM_WORKER_SQL, {"now": now, "limit": 1, "kinds": sorted(kinds)}
        )
        row = result.mappings().first()
        await db.commit()
        if row is None:
            return None
        job = _job_from_row(row)
        if job.kind not in CONTEXT_KINDS:
            return job, now + LEASE_TIMEOUT_MS, None
        try:
            if job.kind in SHARE_KINDS:
                context = await share_worker_context(db, job)
            elif job.kind in FX_KINDS:
                context = await fx_worker_context(db, job)
            else:
                context = await worker_context(db, job)
        except Exception as exc:  # noqa: BLE001 - recorded as the job's failure
            await _safe_rollback(db)
            await _record_failure(db, job, exc)
            continue
        if context is not None:
            return job, now + LEASE_TIMEOUT_MS, context
        await _mark_done(db, job)


async def running_worker_job(
    db: AsyncSession, job_id: str, kinds: frozenset[str]
) -> _Job | None:
    """The job ``job_id`` if it is running and of one of ``kinds``, else None:
    the worker's claim on it has been lost or never was."""
    result = await db.execute(
        select(DriveJob.__table__).where(
            DriveJob.id == job_id,
            DriveJob.status == "running",
            DriveJob.kind.in_(sorted(kinds)),
        )
    )
    row = result.mappings().first()
    await db.commit()
    return None if row is None else _job_from_row(row)


async def complete_worker_job(
    db: AsyncSession, job: _Job, result: dict[str, Any] | None = None
) -> bool:
    """Record the worker's success from the kind's ``result``: a copy's ``file_id`` (``record_worker_copy``), a folder
    share's ``folder_id`` (``record_worker_folder_share``), the shares a
    ``move_user_shares`` moved (``record_worker_moved_shares``), an FX
    song's stored original, tagged file or event copy
    (``record_worker_fx_original``, ``record_worker_fx_tagged``,
    ``record_worker_event_fx``); False when the lease was lost meanwhile."""
    if job.kind in RESULT_KINDS and not result:
        raise ValueError(f"{job.kind} job {job.id} completed without its result")
    if job.kind == "copy" and result:
        if not job.submission_id:
            raise ValueError(f"copy job {job.id} completed without its copy")
        await record_worker_copy(
            db,
            job.submission_id,
            result["file_id"],
            reused=bool(result.get("reused", False)),
        )
    elif job.kind == SHARE_EVENT_FOLDER and result:
        await record_worker_folder_share(db, job, result["folder_id"])
    elif job.kind == MOVE_USER_SHARES and result:
        await record_worker_moved_shares(db, job, result["moved"])
    elif job.kind == BUILD_FX_SONG and result:
        await record_worker_fx_original(db, job, result["original_file_id"])
    elif job.kind == RETAG_FX_SONG and result:
        await record_worker_fx_tagged(db, job, result)
    elif job.kind == PLACE_EVENT_FX and result:
        await record_worker_event_fx(db, job, result)
    return await _mark_done(db, job)


async def fail_worker_job(
    db: AsyncSession, job: _Job, error: str, *, refused: bool
) -> None:
    """Record the worker's failure under the queue's rules: backoff, up to
    ``MAX_ATTEMPTS``, and a refused job failed at once (``DriveJobRefused``)."""
    exc: Exception = DriveJobRefused(error) if refused else RuntimeError(error)
    await _record_failure(db, job, exc)
