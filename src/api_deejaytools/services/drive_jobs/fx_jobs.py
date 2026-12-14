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

When the worker runs them (ADR-0020), each runner's reads before its Drive
calls are the claim's ``context`` (``fx_worker_context``: for a build, the
staged bytes are fetched through the API; for a retag, the tag values the
runner computes) and its writes after them the completion's
(``record_worker_fx_original``, ``record_worker_fx_tagged``,
``record_worker_event_fx``); a file that lost is queued as a ``trash`` job
rather than soft-deleted by the API.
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
from .enqueue import (
    BUILD_FX_SONG,
    PLACE_EVENT_FX,
    RETAG_FX_SONG,
    add_drive_job,
    enqueue_trash_jobs,
)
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


async def _discard_later(
    db: AsyncSession, file_id: str, *, event: str, context: dict[str, str]
) -> None:
    """Queue a file the worker made but lost the race to record for
    trashing: the worker's ``_discard``, with no Drive call here."""
    logger.warning(
        with_log_prefix(LOG_WARNING, f"{event} drive_file_id={file_id} {context}")
    )
    await enqueue_trash_jobs(db, [file_id], source=event, context=context)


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
    await _store_fx_original(db, song_id, file_id)


async def _store_fx_original(db: AsyncSession, song_id: str, file_id: str) -> None:
    """Record the stored original on its song, only over none, and drop the
    staged bytes; queue its tagging, or its trashing when the song was
    removed from the pool while it was being stored."""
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


async def _build_worker_context(db: AsyncSession, job: _Job) -> dict[str, str] | None:
    """What the worker needs to store an FX song's original, as the build
    reads it before its upload: the song, and the name and type to store its
    staged bytes under (the bytes themselves are fetched through the API,
    ``staged_fx_bytes``). None when the build would do nothing (the song is
    gone, stored already or removed from the pool: the staging is cleared,
    as the build clears it); raised, as the build's, when nothing is staged."""
    if not job.fx_song_id:
        raise _missing_field(job, "fx_song_id")
    song_id = job.fx_song_id
    song = await db.get(FxSong, song_id)
    staged = (
        await db.execute(
            select(FxUpload.fx_song_id).where(FxUpload.fx_song_id == song_id)
        )
    ).first()
    if song is None:
        await db.commit()
        return None
    if song.drive_file_id or song.deleted_at is not None:
        await db.execute(delete(FxUpload).where(FxUpload.fx_song_id == song_id))
        await db.commit()
        return None
    filename, mime_type = song.original_filename, song.mime_type
    await db.commit()
    if staged is None:
        raise RuntimeError(f"build_fx_song {job.id}: no staged bytes for {song_id}")
    return {"fx_song_id": song_id, "filename": filename, "mime_type": mime_type}


async def staged_fx_bytes(db: AsyncSession, song_id: str) -> bytes | None:
    """The bytes staged for an FX song's build, or None when none are."""
    data = (
        await db.execute(select(FxUpload.data).where(FxUpload.fx_song_id == song_id))
    ).scalar_one_or_none()
    await db.commit()
    return data


async def record_worker_fx_original(db: AsyncSession, job: _Job, file_id: str) -> None:
    """Record the original the worker stored, as the build records it."""
    if not job.fx_song_id:
        raise _missing_field(job, "fx_song_id")
    await _store_fx_original(db, job.fx_song_id, file_id)


async def _fetch_retag(db: AsyncSession, song_id: str) -> Any:
    """The song's fields a retag reads, or None."""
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
    return row


def _retag_target(song_id: str, row: Any) -> dict[str, Any] | None:
    """What a retag writes, from its song's fields: the tag values, the file's
    name, folder and Drive tag, and the file it replaces. None when there is
    nothing to write (the song is gone or not stored yet, or its tagged file
    carries these tags already)."""
    if row is None or row.deleted_at is not None:
        return None
    if not row.drive_file_id:
        return None  # not stored yet: the build queues this once it is
    category = category_label(row.category_name, row.subcategory_name)
    key = tags_key(row.title, category)
    if row.tagged_file_id and row.tagged_with == key:
        return None
    return {
        "fx_song_id": song_id,
        "source_file_id": row.drive_file_id,
        "tags": {"title": row.title, "artist": category, "genre": FX_GENRE},
        "mime_type": row.mime_type,
        "filename": fx_copy_filename(row.title, row.mime_type),
        "tag": f"{song_id}:{_digest(key)}",
        "event_only": row.event_id is not None,
        "tagged_with": key,
        "replaces": row.tagged_file_id or "",
    }


async def _run_retag_fx_song_job(db: AsyncSession, job: _Job) -> None:
    """Write the song's tagged pool file from its original, if its title or
    category changed since the last one; then queue its events."""
    if not job.fx_song_id:
        raise _missing_field(job, "fx_song_id")
    song_id = job.fx_song_id
    target = _retag_target(song_id, await _fetch_retag(db, song_id))
    if target is None:
        return
    tags = target["tags"]

    original = await drive.download_file(target["source_file_id"])
    tagged = await asyncio.to_thread(
        tag_song_bytes,
        original,
        title=tags["title"],
        artist=tags["artist"],
        mime_type=target["mime_type"],
        genre=tags["genre"],
    )
    file_id = await drive.upload_fx_tagged(
        tagged,
        tag=target["tag"],
        filename=target["filename"],
        mime_type=target["mime_type"],
        event_only=target["event_only"],
    )
    if not await _store_fx_tagged(
        db,
        song_id,
        file_id,
        key=target["tagged_with"],
        previous=target["replaces"] or None,
    ):
        await _discard(
            db,
            file_id,
            event="drive_fx_tagged_discarded",
            context={"fx_song_id": song_id},
        )


async def _store_fx_tagged(
    db: AsyncSession, song_id: str, file_id: str, *, key: str, previous: str | None
) -> bool:
    """Record a tagged file over the one its run started from (``previous``):
    the one it replaces is queued for trashing and the song's events without
    a copy are queued. False when it lost (the song was removed, or another
    run recorded another file) and is to be discarded."""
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
        return True
    current = await db.get(FxSong, song_id)
    await db.commit()
    return current is not None and current.tagged_file_id == file_id


async def record_worker_fx_tagged(
    db: AsyncSession, job: _Job, result: dict[str, Any]
) -> None:
    """Record the tagged file the worker wrote, as the retag records it, over
    the file the claim said it replaces and with the tags it was written
    from; one that lost is queued for trashing."""
    if not job.fx_song_id:
        raise _missing_field(job, "fx_song_id")
    song_id, file_id = job.fx_song_id, result["file_id"]
    if not await _store_fx_tagged(
        db,
        song_id,
        file_id,
        key=result["tagged_with"],
        previous=result["replaces"] or None,
    ):
        await _discard_later(
            db,
            file_id,
            event="drive_fx_tagged_discarded",
            context={"fx_song_id": song_id},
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


def _place_target(event_fx_id: str, row: Any) -> dict[str, str] | None:
    """Where a place job copies the song's tagged file, from its row: the
    file, the copy's Drive tag and name, and the event's folder for its
    category (``subcategory`` ``""`` for the category folder itself). None
    when there is nothing to copy (the row is gone, the song not tagged yet,
    or the event holds a copy)."""
    if row is None:
        return None  # removed from the event since: its copy, if any, is trashed
    if not row.tagged_file_id:
        # Not tagged yet: the song's retag queues this again once it is.
        logger.warning(
            with_log_prefix(
                LOG_WARNING, f"drive_event_fx_skipped_no_source event_fx={event_fx_id}"
            )
        )
        return None
    if row.drive_copy_file_id:
        return None  # copied already: a later re-tag leaves events' copies alone
    season = js_trim(row.event_season_year or "") or season_year_from_date_string(
        row.event_start_date
    )
    return {
        "event_fx_id": event_fx_id,
        "source_file_id": row.tagged_file_id,
        "tag": f"{event_fx_id}:{row.tagged_file_id}",
        "filename": fx_copy_filename(row.title, row.mime_type),
        "season_year": season,
        "event_name": row.event_name,
        "category": _category_of(row.category_name),
        "subcategory": js_trim(row.subcategory_name or ""),
    }


async def _run_place_event_fx_job(db: AsyncSession, job: _Job) -> None:
    """Copy the song's tagged file into the event's folder, unless the event
    already holds a copy."""
    if not job.event_fx_id:
        raise _missing_field(job, "event_fx_id")
    event_fx_id = job.event_fx_id
    target = _place_target(event_fx_id, await _fetch_context(db, event_fx_id))
    if target is None:
        return
    copy = await drive.copy_fx_to_event_folder(
        target["source_file_id"],
        tag=target["tag"],
        filename=target["filename"],
        season_year=target["season_year"],
        event_name=target["event_name"],
        category=target["category"],
        subcategory=target["subcategory"] or None,
    )
    if not await _store_event_fx(
        db,
        event_fx_id,
        copy.file_id,
        folder_id=copy.folder_id,
        source_file_id=target["source_file_id"],
    ):
        await _discard(
            db,
            copy.file_id,
            event="drive_event_fx_discarded",
            context={"event_fx_id": event_fx_id},
        )


async def _store_event_fx(
    db: AsyncSession,
    event_fx_id: str,
    file_id: str,
    *,
    folder_id: str,
    source_file_id: str,
) -> bool:
    """Record an event's copy, only into a still-empty ``drive_copy_file_id``.
    False when it lost (the row is gone or holds another copy) and is to be
    discarded."""
    updated = (
        await db.execute(
            update(EventFxSong)
            .where(
                EventFxSong.id == event_fx_id,
                EventFxSong.drive_copy_file_id.is_(None),
            )
            .values(
                drive_copy_file_id=file_id,
                drive_folder_id=folder_id,
                drive_copy_source_id=source_file_id,
            )
            .returning(EventFxSong.id)
        )
    ).first() is not None
    await db.commit()
    if updated:
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"drive_event_fx_copied event_fx={event_fx_id} drive_file_id={file_id}",
            )
        )
        return True
    current = (
        await db.execute(
            select(EventFxSong.drive_copy_file_id).where(EventFxSong.id == event_fx_id)
        )
    ).first()
    await db.commit()
    return current is not None and current.drive_copy_file_id == file_id


async def record_worker_event_fx(
    db: AsyncSession, job: _Job, result: dict[str, Any]
) -> None:
    """Record the event copy the worker made, as the place job records it,
    with the tagged file the claim named as its source; one that lost is
    queued for trashing."""
    if not job.event_fx_id:
        raise _missing_field(job, "event_fx_id")
    event_fx_id, file_id = job.event_fx_id, result["file_id"]
    if not await _store_event_fx(
        db,
        event_fx_id,
        file_id,
        folder_id=result["folder_id"],
        source_file_id=result["source_file_id"],
    ):
        await _discard_later(
            db,
            file_id,
            event="drive_event_fx_discarded",
            context={"event_fx_id": event_fx_id},
        )


# ---------------------------------------------------------------------------
# the worker's claim
# ---------------------------------------------------------------------------


async def fx_worker_context(db: AsyncSession, job: _Job) -> dict[str, Any] | None:
    """What the worker needs to run an FX job: what its runner reads before
    its Drive calls, resolved as the runner resolves it. None when the runner
    would do nothing.

    - ``build_fx_song``: ``fx_song_id``, and the ``filename`` and
      ``mime_type`` to store its staged bytes under, in ``FX/_originals``
      (``_build_worker_context``);
    - ``retag_fx_song``: the original to tag (``source_file_id``), the
      ``tags`` to write (``title``, ``artist``, ``genre``), its ``mime_type``,
      the tagged file's ``filename``, Drive ``tag`` and folder
      (``event_only``), and what the completion records it with
      (``tagged_with``, and ``replaces``, ``""`` for none);
    - ``place_event_fx``: the tagged file to copy (``source_file_id``), the
      copy's ``tag`` and ``filename``, and the event's folder
      (``season_year``, ``event_name``, ``category``, ``subcategory``).
    """
    if job.kind == BUILD_FX_SONG:
        return await _build_worker_context(db, job)
    if job.kind == RETAG_FX_SONG:
        if not job.fx_song_id:
            raise _missing_field(job, "fx_song_id")
        return _retag_target(job.fx_song_id, await _fetch_retag(db, job.fx_song_id))
    if job.kind == PLACE_EVENT_FX:
        if not job.event_fx_id:
            raise _missing_field(job, "event_fx_id")
        return _place_target(job.event_fx_id, await _fetch_context(db, job.event_fx_id))
    raise RuntimeError(f"no FX context for drive job kind: {job.kind}")
