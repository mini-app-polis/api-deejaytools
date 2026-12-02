"""The FX music's Drive job runners (ADR-0015, docs/DRIVE.md "FX music").

``build_fx_song`` stores an uploaded FX file in the pool, ``<root>/FX/``, as
it was uploaded, from the bytes staged in ``fx_uploads``, and then queues
the events the song was added to meanwhile.

``place_event_fx`` keeps an event's FX song in the event's Drive folder as
``<event>/FX/<category>/<title>.<ext>``, tagged (docs/AUDIO-TAGGING.md,
"FX"): title, the category as artist, genre ``_FX_``, and a comment with the
tags the uploaded file arrived with. The file is written from the pool's
untouched original, so a re-tag never records its own earlier tags as the
original. When the song's title or category changes, the next run writes a
new file and trashes the old one; otherwise it does nothing. A file is
recorded only over the one the run started from (compare and swap); a file
that lost (the row was removed meanwhile, or another run recorded a
different file) is soft-deleted, as for a submission's copy.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

from mini_app_polis.logger import (
    LOG_FAILURE,
    LOG_SUCCESS,
    LOG_WARNING,
    get_logger,
    with_log_prefix,
)
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain import season_year_from_date_string
from ...models import Event, EventFxSong, FxCategory, FxSong, FxUpload
from ...zod_coerce import js_trim
from .. import drive
from ..audio_format import extension_for
from ..tagging import FX_GENRE, tag_song_bytes
from .enqueue import PLACE_EVENT_FX, add_drive_job, enqueue_trash_jobs
from .job import _Job, _missing_field

logger = get_logger()

UNCATEGORIZED = "Uncategorized"
"""The category of a deleted FX song whose category was then deleted."""


def fx_copy_filename(title: str, mime_type: str | None) -> str:
    """The name of an event's FX file: its title, with the extension its
    detected format is stored with.

    The title is cleaned as a folder name is (``/`` and ``\\\\`` become ``-``,
    whitespace collapses), so the name never reads as a path. A title that
    already ends in the extension keeps it once.
    """
    name = drive.sanitize_folder_name(title)
    extension = extension_for(mime_type)
    if extension and not name.lower().endswith(f".{extension}"):
        return f"{name}.{extension}"
    return name


def tags_key(title: str, category: str) -> str:
    """What an event file's tags and place are written from: when it changes,
    the file is written again."""
    return f"{title}\x1f{category}"


def _file_tag(event_fx_id: str, key: str) -> str:
    """The appProperty value an event file is uploaded with: its row and,
    shortened, the tags it carries, so a rewrite never reuses the old file."""
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return f"{event_fx_id}:{digest}"


# ---------------------------------------------------------------------------
# build_fx_song
# ---------------------------------------------------------------------------


async def _run_build_fx_song_job(db: AsyncSession, job: _Job) -> None:
    """Store an uploaded FX file in the pool, then queue its events."""
    if not job.fx_song_id:
        raise _missing_field(job, "fx_song_id")
    song_id = job.fx_song_id
    song = await db.get(FxSong, song_id)
    staged = await db.get(FxUpload, song_id)
    if song is None:
        return
    if song.drive_file_id or song.deleted_at is not None:
        # Stored already (an earlier run), or removed from the pool before it
        # was: the staging only needs clearing.
        await db.execute(delete(FxUpload).where(FxUpload.fx_song_id == song_id))
        await db.commit()
        return
    if staged is None:
        raise RuntimeError(f"build_fx_song {job.id}: no staged bytes for {song_id}")
    data, filename, mime_type = staged.data, song.original_filename, song.mime_type
    # End the read's transaction so nothing is held open across Drive calls.
    await db.commit()

    file_id = await drive.upload_fx_file(
        data, filename=filename, mime_type=mime_type, fx_song_id=song_id
    )
    recorded = (
        await db.execute(
            update(FxSong)
            .where(FxSong.id == song_id, FxSong.drive_file_id.is_(None))
            .values(drive_file_id=file_id)
            .returning(FxSong.deleted_at)
        )
    ).first()
    await db.execute(delete(FxUpload).where(FxUpload.fx_song_id == song_id))
    if recorded is not None and recorded.deleted_at is not None:
        # Removed from the pool while it was being stored.
        add_drive_job(db, "trash", file_id=file_id)
    elif recorded is not None:
        for event_fx_id in (
            await db.execute(
                select(EventFxSong.id).where(EventFxSong.fx_song_id == song_id)
            )
        ).scalars():
            add_drive_job(db, PLACE_EVENT_FX, event_fx_id=event_fx_id)
    await db.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS,
            f"drive_fx_song_stored fx_song={song_id} drive_file_id={file_id}",
        )
    )


# ---------------------------------------------------------------------------
# place_event_fx
# ---------------------------------------------------------------------------


async def _fetch_context(db: AsyncSession, event_fx_id: str) -> Any:
    """The row, its song, category and event, as the job needs them, or None."""
    row = (
        await db.execute(
            select(
                EventFxSong.id,
                EventFxSong.drive_copy_file_id,
                EventFxSong.drive_copy_tags,
                FxSong.drive_file_id,
                FxSong.title,
                FxSong.mime_type,
                FxCategory.name.label("category_name"),
                Event.name.label("event_name"),
                Event.season_year.label("event_season_year"),
                Event.start_date.label("event_start_date"),
            )
            .join(FxSong, FxSong.id == EventFxSong.fx_song_id)
            .outerjoin(FxCategory, FxCategory.id == FxSong.category_id)
            .join(Event, Event.id == EventFxSong.event_id)
            .where(EventFxSong.id == event_fx_id)
            .limit(1)
        )
    ).first()
    await db.commit()
    return row


async def _run_place_event_fx_job(db: AsyncSession, job: _Job) -> None:
    """Write an event's FX file, tagged, where it belongs now; nothing to do
    when the one recorded already carries the current title and category."""
    if not job.event_fx_id:
        raise _missing_field(job, "event_fx_id")
    event_fx_id = job.event_fx_id
    row = await _fetch_context(db, event_fx_id)
    if row is None:
        return  # removed from the event since: its file, if any, is trashed
    category = js_trim(row.category_name or "") or UNCATEGORIZED
    key = tags_key(row.title, category)
    if row.drive_copy_file_id and row.drive_copy_tags == key:
        return
    if not row.drive_file_id:
        # The pool file's build queues this again once the file is stored.
        logger.warning(
            with_log_prefix(
                LOG_WARNING, f"drive_event_fx_skipped_no_source event_fx={event_fx_id}"
            )
        )
        return

    original = await drive.download_file(row.drive_file_id)
    tagged = await asyncio.to_thread(
        tag_song_bytes,
        original,
        title=row.title,
        artist=category,
        mime_type=row.mime_type,
        genre=FX_GENRE,
    )
    season = js_trim(row.event_season_year or "") or season_year_from_date_string(
        row.event_start_date
    )
    written = await drive.upload_event_fx_file(
        tagged,
        tag=_file_tag(event_fx_id, key),
        filename=fx_copy_filename(row.title, row.mime_type),
        mime_type=row.mime_type,
        season_year=season,
        event_name=row.event_name,
        category=category,
    )
    await _record(
        db,
        event_fx_id,
        previous=row.drive_copy_file_id,
        file_id=written.file_id,
        folder_id=written.folder_id,
        key=key,
    )


async def _record(
    db: AsyncSession,
    event_fx_id: str,
    *,
    previous: str | None,
    file_id: str,
    folder_id: str,
    key: str,
) -> None:
    """Record the new file over the one this run started from, trashing that
    one; or discard the new file when the row moved on without it."""
    still = (
        EventFxSong.drive_copy_file_id.is_(None)
        if previous is None
        else EventFxSong.drive_copy_file_id == previous
    )
    updated = (
        await db.execute(
            update(EventFxSong)
            .where(EventFxSong.id == event_fx_id, still)
            .values(
                drive_copy_file_id=file_id,
                drive_folder_id=folder_id,
                drive_copy_tags=key,
            )
            .returning(EventFxSong.id)
        )
    ).first() is not None
    if updated and previous is not None and previous != file_id:
        add_drive_job(db, "trash", file_id=previous)
    await db.commit()
    if updated:
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_event_fx_written event_fx={event_fx_id} "
                f"drive_file_id={file_id} replaced={previous}",
            )
        )
        return

    current = (
        await db.execute(
            select(EventFxSong.drive_copy_file_id).where(EventFxSong.id == event_fx_id)
        )
    ).first()
    await db.commit()
    if current is not None and current.drive_copy_file_id == file_id:
        return
    reason = "removed_from_event" if current is None else "other_file_recorded"
    logger.warning(
        with_log_prefix(
            LOG_WARNING,
            f"drive_event_fx_discarded event_fx={event_fx_id} "
            f"drive_file_id={file_id} reason={reason}",
        )
    )
    try:
        await drive.soft_delete(file_id)
    except Exception as exc:  # noqa: BLE001 - fall back to the durable queue
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"drive_event_fx_discard_failed drive_file_id={file_id}: {exc!r}",
            )
        )
        await enqueue_trash_jobs(
            db,
            [file_id],
            source="drive_event_fx_discard",
            context={"event_fx_id": event_fx_id},
        )
