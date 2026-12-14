"""The ``share_event_folder``, ``unshare_event_folder``, ``share_song`` and
``move_user_shares`` job runners.

The folder jobs give an event's DJs, Routines staff and event managers read access to the
event's folder and take it away again; each checks the staff list when it
runs, so jobs that run out of order still leave access matching it.
``share_song`` gives a song's partner reader access to the song's Drive
file, reading the song's partner when it runs. ``move_user_shares`` moves
a person's access from the email they had to the one they have now.

When the worker runs them (ADR-0020), each runner's reads before its Drive
calls are the claim's ``context`` (``share_worker_context``) and its writes
after them the completion's (``record_worker_folder_share``,
``record_worker_moved_shares``); ``unshare_event_folder`` and ``share_song``
record nothing.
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


def _has_reason(error: Exception, reason: str) -> bool:
    """Whether Drive gave ``reason`` for ``error``, in its details or, when it
    has none, its message."""
    details = getattr(error, "error_details", None)
    if isinstance(details, list) and any(
        isinstance(d, dict) and d.get("reason") == reason for d in details
    ):
        return True
    return reason.lower() in str(error).lower()


def _is_refused_recipient(error: Exception) -> bool:
    """Whether Drive refused the recipient itself (``invalidSharingRequest``:
    no Google account for the address while the share sends no email, or a
    domain policy). Retrying cannot change that answer."""
    return _has_reason(error, "invalidSharingRequest")


def _is_unauthorized_child(error: Exception) -> bool:
    """Whether Drive refused because the folder holds a file the app cannot
    write (``appNotAuthorizedToChild``): one put there outside the app, which
    the app's Drive scope does not reach. Retrying cannot change that answer
    until the file is moved out."""
    return _has_reason(error, "appNotAuthorizedToChild")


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


async def _run_share_folder_job(db: AsyncSession, job: _Job) -> None:
    """Share the event's folder with one of its DJs or event managers.

    Nothing to do when ``_folder_share_target`` finds nothing. The folder is
    created if missing and recorded on the job (``_record_folder_share``).
    """
    target = await _folder_share_target(db, job)
    if target is None:
        return
    user_id = target["user_id"]
    folder_id = await drive.ensure_event_folder(
        season_year=target["season_year"], event_name=target["event_name"]
    )
    result = await drive.share_with_reader(folder_id, target["email"])
    if result.failed:
        error = result.failed[0][1]
        if _is_refused_recipient(error):
            raise DriveJobRefused(
                f"{job.kind}: Drive refuses to share the event folder with the "
                f"address of user {user_id} (invalidSharingRequest)"
            )
        if _is_unauthorized_child(error):
            raise DriveJobRefused(
                f"{job.kind}: Drive refuses to share event folder {folder_id}: "
                "it holds a file added outside the app, which the app cannot "
                "share (appNotAuthorizedToChild)"
            )
        raise error
    if not result.shared:
        raise DriveJobRefused(
            f"{job.kind}: the email address of user {user_id} is not one Drive "
            "can share with"
        )
    await _record_folder_share(db, job, folder_id)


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
    """Record the folder the worker shared, as the runner records it."""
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


async def _run_unshare_folder_job(db: AsyncSession, job: _Job) -> None:
    """Take a former DJ's or event manager's access to the event's folders
    (``_folder_unshare_target``): each ``reader`` permission their address
    holds directly on each."""
    target = await _folder_unshare_target(db, job)
    if target is None:
        return
    for folder_id in target["folder_ids"]:
        removed = await drive.remove_reader(folder_id, target["email"])
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_folder_unshared job={job.id} event={target['event_id']} "
                f"user={target['user_id']} folder={folder_id} removed={removed}",
            )
        )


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


async def _run_share_song_job(db: AsyncSession, job: _Job) -> None:
    """Give the song's partner reader access to the song's Drive file
    (``_song_share_target``). Like the build's share it is best-effort: an
    address Drive refuses is logged, not retried.
    """
    target = await _song_share_target(db, job)
    if target is None:
        return
    song_id, file_id = target["song_id"], target["file_id"]
    result = await drive.share_song_file(file_id, [target["email"]])
    if result.failed:
        failed = [(email, repr(err)) for email, err in result.failed]
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"song_drive_share_partial_failure song={song_id} "
                f"file={file_id} shared={len(result.shared)} failed={failed}",
            )
        )
        return
    logger.info(
        with_log_prefix(
            LOG_SUCCESS,
            f"drive_share_song_succeeded song={song_id} drive_file_id={file_id}",
        )
    )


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


async def _run_move_user_shares_job(db: AsyncSession, job: _Job) -> None:
    """Move a person's Drive access from ``previous_email`` to ``users.email``.

    Queued by ``POST /v1/auth/sync`` when the email on the person's account
    changed. Drive access belongs to an address, so the new one is given
    what the old one had and the old one loses it (``_move_shares_target``):

    - each event folder they reach through a staff role now gets a
      ``share_event_folder`` job (``_queue_folder_reshares``), and the old
      address's reader permission is removed from every folder a share for
      them recorded;
    - each live song file they uploaded, or are the linked partner on, is
      shared with the new address and unshared from the old one.

    Drive errors propagate, so the job retries; every step is safe to
    repeat. On success ``previous_email`` is cleared. Logs and reasons name
    the user id, never an address.
    """
    target = await _move_shares_target(db, job)
    if target is None:
        return
    user_id, old, new = target["user_id"], target["previous_email"], target["email"]
    reshared = await _queue_folder_reshares(db, user_id)
    await db.commit()

    removed = 0
    for folder_id in target["folder_ids"]:
        removed += await drive.remove_reader(folder_id, old)
    failed = 0
    for file_id in target["song_file_ids"]:
        result = await drive.share_song_file(file_id, [new])
        failed += len(result.failed)
        removed += await drive.remove_reader(file_id, old)
    _log_moved(
        job,
        user_id,
        reshared=reshared,
        song_files=len(target["song_file_ids"]),
        removed=removed,
        failed=failed,
    )
    await _clear_previous_email(db, job)


async def record_worker_moved_shares(
    db: AsyncSession, job: _Job, moved: list[dict[str, Any]]
) -> None:
    """Record the shares the worker moved, as the runner records them: the
    event folders are queued for re-sharing with the new address and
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
    """What the worker needs to run a share job: what its runner reads
    before its Drive calls, resolved as the runner resolves it. None when the
    runner would do nothing; a refusal (no address) is raised as the
    runner's is.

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
