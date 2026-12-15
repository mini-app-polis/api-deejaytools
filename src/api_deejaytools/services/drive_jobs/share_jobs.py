"""The claim context and completion of the ``share_event_folder``,
``unshare_event_folder``, ``share_song`` and ``move_user_shares`` jobs
deejaytools-worker-cog runs (ADR-0020).

The folder jobs give an event's DJs, Routines staff and event managers read access to the
event's folder and take it away again; each checks the staff list when it
runs, so jobs that run out of order still leave access matching it.
``share_song`` gives a song's partner reader access to the song's Drive
file, reading the song's partner when it runs. ``move_user_shares`` moves
a person's access from the email they had to the one they have now.

The reads before the worker's Drive calls are the claim's ``context``
(``share_worker_context``) and the writes after them the completion's
(``record_worker_folder_share``, ``record_worker_moved_shares``);
``unshare_event_folder`` and ``share_song`` record nothing.
"""

from __future__ import annotations

from typing import Any

from mini_app_polis.logger import LOG_SUCCESS, LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import DriveJob, Event, EventStaffGrant, Partner, Song, User
from ...zod_coerce import js_trim
from .. import drive
from .enqueue import (
    DRIVE_FOLDER_ROLES,
    MOVE_USER_SHARES,
    SHARE_EVENT_FOLDER,
    SHARE_SONG,
    UNSHARE_EVENT_FOLDER,
    add_drive_job,
    event_folder_path,
)
from .job import DriveJobRefused, _Job, _missing_field

logger = get_logger()


async def _holds_folder_role(db: AsyncSession, event_id: str, user_id: str) -> bool:
    """Whether the person holds a role on the event that its folder is
    shared with (``DRIVE_FOLDER_ROLES``) now."""
    held = (
        await db.execute(
            select(EventStaffGrant.role)
            .where(
                EventStaffGrant.event_id == event_id,
                EventStaffGrant.user_id == user_id,
                EventStaffGrant.role.in_(DRIVE_FOLDER_ROLES),
            )
            .limit(1)
        )
    ).first()
    return held is not None


async def _share_email(db: AsyncSession, job: _Job, user_id: str) -> str:
    """The address a folder is shared with: the person's ``users.email``.

    Refused (failed at once) when they have none. The reason names the user
    id, never the address: it reaches the shared Discord channel.
    """
    email = (
        await db.execute(select(User.email).where(User.id == user_id))
    ).scalar_one_or_none()
    if not js_trim(email or ""):
        raise DriveJobRefused(
            f"{job.kind}: user {user_id} has no email address to share the "
            "event folder with"
        )
    return js_trim(email or "")


def _event_folder_fields(job: _Job) -> tuple[str, str]:
    if not job.event_id:
        raise _missing_field(job, "event_id")
    if not job.user_id:
        raise _missing_field(job, "user_id")
    return job.event_id, job.user_id


async def _folder_share_target(db: AsyncSession, job: _Job) -> dict[str, str] | None:
    """What a ``share_event_folder`` shares: the event's folder path and the
    person's address. None when there is nothing to do: they hold no folder
    role (an unshare is, or was, queued), the event is gone, or their
    address is a Clerk test address (the e2e and contract suites', which
    Drive always refuses). Refused when they have no address."""
    event_id, user_id = _event_folder_fields(job)
    if not await _holds_folder_role(db, event_id, user_id):
        await db.commit()
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_folder_share_skipped job={job.id} event={event_id} "
                f"user={user_id} reason=no_folder_role",
            )
        )
        return None
    event = (
        await db.execute(
            select(Event.name, Event.season_year, Event.start_date).where(
                Event.id == event_id
            )
        )
    ).first()
    if event is None:
        await db.commit()
        return None
    email = await _share_email(db, job, user_id)
    await db.commit()
    if drive.is_test_address(email):
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_folder_share_skipped job={job.id} event={event_id} "
                f"user={user_id} reason=test_address",
            )
        )
        return None
    season, name = event_folder_path(event.name, event.season_year, event.start_date)
    return {
        "event_id": event_id,
        "user_id": user_id,
        "email": email,
        "season_year": season,
        "event_name": name,
    }


async def _record_folder_share(db: AsyncSession, job: _Job, folder_id: str) -> None:
    """Record the shared folder on the job (``file_id``): that is what an
    unshare takes access away from, wherever the event's folder is by then.
    A role revoked while the share was in flight queues another unshare."""
    event_id, user_id = _event_folder_fields(job)
    await db.execute(
        update(DriveJob).where(DriveJob.id == job.id).values(file_id=folder_id)
    )
    await db.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS,
            f"drive_folder_shared job={job.id} event={event_id} user={user_id} "
            f"folder={folder_id}",
        )
    )
    # Revoked while the share was in flight: the unshare may have found
    # nothing recorded yet, so queue another, which finds this folder.
    if not await _holds_folder_role(db, event_id, user_id):
        add_drive_job(db, UNSHARE_EVENT_FOLDER, event_id=event_id, user_id=user_id)
    await db.commit()


async def record_worker_folder_share(
    db: AsyncSession, job: _Job, folder_id: str
) -> None:
    """Record the folder the worker shared (``_record_folder_share``)."""
    await _record_folder_share(db, job, folder_id)


async def _folder_unshare_target(db: AsyncSession, job: _Job) -> dict[str, Any] | None:
    """What an ``unshare_event_folder`` takes away: every folder a share for
    this person on this event recorded, so a former folder of the event is
    unshared too, except one they still reach as staff of another event, and
    their address. None when there is nothing to do: they hold the role
    again (re-granted since), or no folder is left. Refused when they have
    no address."""
    event_id, user_id = _event_folder_fields(job)
    if await _holds_folder_role(db, event_id, user_id):
        await db.commit()
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_folder_unshare_skipped job={job.id} event={event_id} "
                f"user={user_id} reason=folder_role_held",
            )
        )
        return None
    still_held = (
        select(DriveJob.file_id)
        .join(
            EventStaffGrant,
            (EventStaffGrant.event_id == DriveJob.event_id)
            & (EventStaffGrant.user_id == DriveJob.user_id),
        )
        .where(
            DriveJob.kind == SHARE_EVENT_FOLDER,
            DriveJob.user_id == user_id,
            DriveJob.event_id != event_id,
            DriveJob.file_id.is_not(None),
            EventStaffGrant.role.in_(DRIVE_FOLDER_ROLES),
        )
    )
    folders = sorted(
        folder_id
        for folder_id in (
            await db.execute(
                select(DriveJob.file_id)
                .distinct()
                .where(
                    DriveJob.kind == SHARE_EVENT_FOLDER,
                    DriveJob.event_id == event_id,
                    DriveJob.user_id == user_id,
                    DriveJob.file_id.is_not(None),
                    DriveJob.file_id.not_in(still_held),
                )
            )
        ).scalars()
        if folder_id is not None
    )
    if not folders:
        await db.commit()
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_folder_unshare_noop job={job.id} event={event_id} "
                f"user={user_id}",
            )
        )
        return None
    email = await _share_email(db, job, user_id)
    await db.commit()
    return {
        "event_id": event_id,
        "user_id": user_id,
        "email": email,
        "folder_ids": folders,
    }


async def _song_share_target(db: AsyncSession, job: _Job) -> dict[str, str] | None:
    """What a ``share_song`` shares: the song's file and its partner's
    address, read now, so a partner changed again or cleared since the job
    was queued is followed. None when the song is gone, has no partner, or
    the partner has no email."""
    if not job.file_id:
        raise _missing_field(job, "file_id")
    row = (
        await db.execute(
            select(Song.id, Partner.email)
            .join(
                Partner,
                (Partner.id == Song.partner_id) & (Partner.user_id == Song.user_id),
            )
            .where(Song.drive_file_id == job.file_id, Song.deleted_at.is_(None))
            .limit(1)
        )
    ).first()
    await db.commit()
    if row is None or not js_trim(row.email or ""):
        logger.info(
            with_log_prefix(
                LOG_SUCCESS, f"drive_share_song_noop drive_file_id={job.file_id}"
            )
        )
        return None
    return {"song_id": row.id, "file_id": job.file_id, "email": js_trim(row.email)}


async def _move_shares_target(db: AsyncSession, job: _Job) -> dict[str, Any] | None:
    """What a ``move_user_shares`` moves: the old and new address, every
    folder a share for the person recorded, and each live song file they
    uploaded or are the linked partner on. None when there is nothing to do
    (the person is gone, or has the old address again): ``previous_email``
    is cleared then."""
    if not job.user_id:
        raise _missing_field(job, "user_id")
    if not job.previous_email:
        raise _missing_field(job, "previous_email")
    user_id = job.user_id
    old = js_trim(job.previous_email).lower()
    current = (
        await db.execute(select(User.email).where(User.id == user_id))
    ).scalar_one_or_none()
    new = js_trim(current or "").lower()
    if not new or new == old:
        await db.commit()
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_move_user_shares_noop job={job.id} user={user_id} "
                f"reason={'no_user_email' if not new else 'unchanged'}",
            )
        )
        await _clear_previous_email(db, job)
        return None

    folders = sorted(
        f
        for f in (
            await db.execute(
                select(DriveJob.file_id)
                .distinct()
                .where(
                    DriveJob.kind == SHARE_EVENT_FOLDER,
                    DriveJob.user_id == user_id,
                    DriveJob.file_id.is_not(None),
                )
            )
        ).scalars()
        if f is not None
    )
    song_files = sorted(
        f
        for f in (
            await db.execute(
                select(Song.drive_file_id)
                .distinct()
                .outerjoin(
                    Partner,
                    (Partner.id == Song.partner_id) & (Partner.user_id == Song.user_id),
                )
                .where(
                    Song.deleted_at.is_(None),
                    Song.drive_file_id.is_not(None),
                    or_(Song.user_id == user_id, Partner.linked_user_id == user_id),
                )
            )
        ).scalars()
        if f is not None
    )
    await db.commit()
    return {
        "user_id": user_id,
        "previous_email": old,
        "email": new,
        "folder_ids": folders,
        "song_file_ids": song_files,
    }


async def _queue_folder_reshares(db: AsyncSession, user_id: str) -> int:
    """Add a ``share_event_folder`` job (which reads ``users.email`` when it
    runs) for each event the person holds a folder role on now; how many.
    Not committed."""
    staffed = (
        (
            await db.execute(
                select(EventStaffGrant.event_id)
                .distinct()
                .where(
                    EventStaffGrant.user_id == user_id,
                    EventStaffGrant.role.in_(DRIVE_FOLDER_ROLES),
                )
                .order_by(EventStaffGrant.event_id)
            )
        )
        .scalars()
        .all()
    )
    for event_id in staffed:
        add_drive_job(db, SHARE_EVENT_FOLDER, event_id=event_id, user_id=user_id)
    return len(staffed)


def _log_moved(
    job: _Job,
    user_id: str,
    *,
    reshared: int,
    song_files: int,
    removed: int,
    failed: int,
) -> None:
    if failed:
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"drive_move_user_shares_partial_failure job={job.id} "
                f"user={user_id} song_files_not_shared={failed}",
            )
        )
    logger.info(
        with_log_prefix(
            LOG_SUCCESS,
            f"drive_move_user_shares_done job={job.id} user={user_id} "
            f"folders_reshared={reshared} song_files={song_files} "
            f"old_permissions_removed={removed}",
        )
    )


async def record_worker_moved_shares(
    db: AsyncSession, job: _Job, moved: list[dict[str, Any]]
) -> None:
    """Record the shares the worker moved: the event folders are queued for re-sharing with the new address and
    ``previous_email`` is cleared. ``moved`` is each folder or song file the
    worker took the old address from (``removed`` permissions) and, for a
    song file, whether the new address was shared (``shared``)."""
    if not job.user_id:
        raise _missing_field(job, "user_id")
    reshared = await _queue_folder_reshares(db, job.user_id)
    _log_moved(
        job,
        job.user_id,
        reshared=reshared,
        song_files=sum(1 for m in moved if m["kind"] == "song_file"),
        removed=sum(int(m["removed"]) for m in moved),
        failed=sum(1 for m in moved if m.get("shared") is False),
    )
    await _clear_previous_email(db, job)


async def _clear_previous_email(db: AsyncSession, job: _Job) -> None:
    """Clear the stored previous address once the job has finished with it."""
    await db.execute(
        update(DriveJob).where(DriveJob.id == job.id).values(previous_email=None)
    )
    await db.commit()


async def share_worker_context(db: AsyncSession, job: _Job) -> dict[str, Any] | None:
    """What the worker needs to run a share job: what is read before its
    Drive calls. None when there is nothing to do; a refusal (no address)
    is raised.

    - ``share_event_folder``: ``event_id``, ``user_id``, ``email``, and the
      folder, ``<season_year>/Events/<event_name>``, to create if missing;
    - ``unshare_event_folder``: ``event_id``, ``user_id``, ``email`` and the
      ``folder_ids`` to remove its reader permission from;
    - ``share_song``: ``song_id``, ``file_id`` and the partner's ``email``;
    - ``move_user_shares``: ``user_id``, the old address
      (``previous_email``), the new one (``email``), the ``folder_ids`` to
      remove the old one from and the ``song_file_ids`` to share with the
      new one and remove the old one from.
    """
    if job.kind == SHARE_EVENT_FOLDER:
        return await _folder_share_target(db, job)
    if job.kind == UNSHARE_EVENT_FOLDER:
        return await _folder_unshare_target(db, job)
    if job.kind == SHARE_SONG:
        return await _song_share_target(db, job)
    if job.kind == MOVE_USER_SHARES:
        return await _move_shares_target(db, job)
    raise RuntimeError(f"no share context for drive job kind: {job.kind}")
