"""The FX music's Drive job runners (ADR-0015, docs/DRIVE.md "FX music").

``build_fx_song`` stores an uploaded FX file, as it arrived, from the bytes
staged in ``fx_uploads``: the song's original, in ``<root>/FX/_originals/``.
It then queues ``retag_fx_song``.

A song's category is a top-level one or a sub-category of one (``Walk-on``,
``Walk-on`` → ``Judge``): its tags carry ``Walk-on - Judge`` as the artist,
and its event copies go in ``FX/Walk-on/Judge/``.

``retag_fx_song`` writes the song's tagged file, ``<root>/FX/<title>.<ext>``
(``<root>/FX/_event_only/`` for a song uploaded for one event), from the
original (docs/AUDIO-TAGGING.md, "FX"): title, the category as
artist, genre ``_FX_``, and a comment with the tags the upload arrived with.
Tagging the untouched original every time is what keeps that comment true
after any number of edits. It runs after the build and after every change
to the song's title or category; with the tags it already carries, it does
nothing. A new tagged file replaces the old (trashed), and the events the
song was added to that have no copy yet are queued ``place_event_fx``.

``place_event_fx`` makes an event's Drive copy of the tagged file,
``<event>/FX/<category>/<title>.<ext>``, once. A copy an event already holds
is left as it is: a later re-tag changes the pool's file, not the events'.

Each new file is recorded only over the one its run started from (compare
and swap); a file that lost (its row removed or moved on meanwhile) is
soft-deleted, as a submission's copy is.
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
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ...domain import season_year_from_date_string
from ...models import Event, EventFxSong, FxCategory, FxSong, FxUpload
from ...zod_coerce import js_trim
from .. import drive
from ..audio_format import extension_for
from ..tagging import FX_GENRE, tag_song_bytes
from .enqueue import PLACE_EVENT_FX, RETAG_FX_SONG, add_drive_job, enqueue_trash_jobs
from .job import _Job, _missing_field

logger = get_logger()

UNCATEGORIZED = "Uncategorized"
"""The category of a deleted FX song whose category was then deleted."""


def fx_copy_filename(title: str, mime_type: str | None) -> str:
    """The name of an FX song's tagged file and its event copies: its title,
    with the extension its detected format is stored with.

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
    """What a song's tagged file is written from: when it changes, the file
    is written again."""
    return f"{title}\x1f{category}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _category_of(name: str | None) -> str:
    return js_trim(name or "") or UNCATEGORIZED


def category_label(category: str | None, subcategory: str | None) -> str:
    """The category as a song's tags carry it (its artist): ``Walk-on``, or
    ``Walk-on - Judge`` for a sub-category; ``Uncategorized`` for none."""
    top = _category_of(category)
    sub = js_trim(subcategory or "")
    return f"{top} - {sub}" if sub else top


def category_names() -> tuple[Any, Any, Any]:
    """Columns and join for a song's category as top-level name and
    sub-category name (NULL when it is in the top-level category):
    ``(category_name, subcategory_name, joins)`` where ``joins`` applies the
    two outer joins to a select over ``FxSong``."""
    leaf = aliased(FxCategory)
    parent = aliased(FxCategory)
    category_name = func.coalesce(parent.name, leaf.name).label("category_name")
    subcategory_name = case((parent.id.is_not(None), leaf.name), else_=None).label(
        "subcategory_name"
    )

    def joins(query: Any) -> Any:
        return query.outerjoin(leaf, leaf.id == FxSong.category_id).outerjoin(
            parent, parent.id == leaf.parent_id
        )

    return category_name, subcategory_name, joins


async def _discard(
    db: AsyncSession, file_id: str, *, event: str, context: dict[str, str]
) -> None:
    """Soft-delete a file a run made but lost the race to record; queue it
    for trashing if Drive refuses now. Never raises: a retry of the job
    would find the row moved on and leave the file orphaned."""
    logger.warning(
        with_log_prefix(LOG_WARNING, f"{event} drive_file_id={file_id} {context}")
    )
    try:
        await drive.soft_delete(file_id)
    except Exception as exc:  # noqa: BLE001 - fall back to the durable queue
        logger.error(
            with_log_prefix(
                LOG_FAILURE, f"{event}_failed drive_file_id={file_id}: {exc!r}"
            )
        )
        await enqueue_trash_jobs(db, [file_id], source=event, context=context)


def _queue_events(db: AsyncSession, event_fx_ids: list[str]) -> None:
    for event_fx_id in event_fx_ids:
        add_drive_job(db, PLACE_EVENT_FX, event_fx_id=event_fx_id)


async def _uncopied_event_fx_ids(db: AsyncSession, song_id: str) -> list[str]:
    """The song's events that have no copy of it yet."""
    return list(
        (
            await db.execute(
                select(EventFxSong.id)
                .where(
                    EventFxSong.fx_song_id == song_id,
                    EventFxSong.drive_copy_file_id.is_(None),
                )
                .order_by(EventFxSong.id)
            )
        ).scalars()
    )


# ---------------------------------------------------------------------------
# build_fx_song
# ---------------------------------------------------------------------------


async def _run_build_fx_song_job(db: AsyncSession, job: _Job) -> None:
    """Store an uploaded FX file, as it arrived, then queue its tagging."""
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

    file_id = await drive.upload_fx_original(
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
        add_drive_job(db, RETAG_FX_SONG, fx_song_id=song_id)
    await db.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS,
            f"drive_fx_song_stored fx_song={song_id} drive_file_id={file_id}",
        )
    )


# ---------------------------------------------------------------------------
# retag_fx_song
# ---------------------------------------------------------------------------


async def _run_retag_fx_song_job(db: AsyncSession, job: _Job) -> None:
    """Write the song's tagged pool file from its original, if its title or
    category changed since the last one; then queue its events."""
    if not job.fx_song_id:
        raise _missing_field(job, "fx_song_id")
    song_id = job.fx_song_id
    category_name, subcategory_name, joins = category_names()
    row = (
        await db.execute(
            joins(
                select(
                    FxSong.drive_file_id,
                    FxSong.tagged_file_id,
                    FxSong.tagged_with,
                    FxSong.title,
                    FxSong.mime_type,
                    FxSong.deleted_at,
                    FxSong.event_id,
                    category_name,
                    subcategory_name,
                )
            ).where(FxSong.id == song_id)
        )
    ).first()
    await db.commit()
    if row is None or row.deleted_at is not None:
        return
    if not row.drive_file_id:
        return  # not stored yet: the build queues this once it is
    category = category_label(row.category_name, row.subcategory_name)
    key = tags_key(row.title, category)
    if row.tagged_file_id and row.tagged_with == key:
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
    file_id = await drive.upload_fx_tagged(
        tagged,
        tag=f"{song_id}:{_digest(key)}",
        filename=fx_copy_filename(row.title, row.mime_type),
        mime_type=row.mime_type,
        event_only=row.event_id is not None,
    )

    previous = row.tagged_file_id
    still = (
        FxSong.tagged_file_id.is_(None)
        if previous is None
        else FxSong.tagged_file_id == previous
    )
    updated = (
        await db.execute(
            update(FxSong)
            .where(FxSong.id == song_id, FxSong.deleted_at.is_(None), still)
            .values(tagged_file_id=file_id, tagged_with=key)
            .returning(FxSong.id)
        )
    ).first() is not None
    if updated:
        if previous and previous != file_id:
            add_drive_job(db, "trash", file_id=previous)
        _queue_events(db, await _uncopied_event_fx_ids(db, song_id))
    await db.commit()
    if updated:
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_fx_song_tagged fx_song={song_id} drive_file_id={file_id} "
                f"replaced={previous}",
            )
        )
        return
    current = await db.get(FxSong, song_id)
    await db.commit()
    if current is not None and current.tagged_file_id == file_id:
        return
    await _discard(
        db, file_id, event="drive_fx_tagged_discarded", context={"fx_song_id": song_id}
    )


# ---------------------------------------------------------------------------
# place_event_fx
# ---------------------------------------------------------------------------


async def _fetch_context(db: AsyncSession, event_fx_id: str) -> Any:
    """The row, its song, category and event, as the job needs them, or None."""
    category_name, subcategory_name, joins = category_names()
    row = (
        await db.execute(
            joins(
                select(
                    EventFxSong.id,
                    EventFxSong.drive_copy_file_id,
                    FxSong.tagged_file_id,
                    FxSong.title,
                    FxSong.mime_type,
                    category_name,
                    subcategory_name,
                    Event.name.label("event_name"),
                    Event.season_year.label("event_season_year"),
                    Event.start_date.label("event_start_date"),
                ).join(FxSong, FxSong.id == EventFxSong.fx_song_id)
            )
            .join(Event, Event.id == EventFxSong.event_id)
            .where(EventFxSong.id == event_fx_id)
            .limit(1)
        )
    ).first()
    await db.commit()
    return row


async def _run_place_event_fx_job(db: AsyncSession, job: _Job) -> None:
    """Copy the song's tagged file into the event's folder, unless the event
    already holds a copy."""
    if not job.event_fx_id:
        raise _missing_field(job, "event_fx_id")
    event_fx_id = job.event_fx_id
    row = await _fetch_context(db, event_fx_id)
    if row is None:
        return  # removed from the event since: its copy, if any, is trashed
    if not row.tagged_file_id:
        # Not tagged yet: the song's retag queues this again once it is.
        logger.warning(
            with_log_prefix(
                LOG_WARNING, f"drive_event_fx_skipped_no_source event_fx={event_fx_id}"
            )
        )
        return
    if row.drive_copy_file_id:
        return  # copied already: a later re-tag leaves events' copies alone

    season = js_trim(row.event_season_year or "") or season_year_from_date_string(
        row.event_start_date
    )
    copy = await drive.copy_fx_to_event_folder(
        row.tagged_file_id,
        tag=f"{event_fx_id}:{row.tagged_file_id}",
        filename=fx_copy_filename(row.title, row.mime_type),
        season_year=season,
        event_name=row.event_name,
        category=_category_of(row.category_name),
        subcategory=js_trim(row.subcategory_name or "") or None,
    )

    updated = (
        await db.execute(
            update(EventFxSong)
            .where(
                EventFxSong.id == event_fx_id,
                EventFxSong.drive_copy_file_id.is_(None),
            )
            .values(
                drive_copy_file_id=copy.file_id,
                drive_folder_id=copy.folder_id,
                drive_copy_source_id=row.tagged_file_id,
            )
            .returning(EventFxSong.id)
        )
    ).first() is not None
    await db.commit()
    if updated:
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_event_fx_copied event_fx={event_fx_id} "
                f"drive_file_id={copy.file_id}",
            )
        )
        return
    current = (
        await db.execute(
            select(EventFxSong.drive_copy_file_id).where(EventFxSong.id == event_fx_id)
        )
    ).first()
    await db.commit()
    if current is not None and current.drive_copy_file_id == copy.file_id:
        return
    await _discard(
        db,
        copy.file_id,
        event="drive_event_fx_discarded",
        context={"event_fx_id": event_fx_id},
    )
