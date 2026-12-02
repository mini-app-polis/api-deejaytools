"""Uploading FX songs (ADR-0015): ``POST /v1/fx/songs/upload/chunk`` adds a
song to the FX pool, ``POST /v1/events/{id}/fx/upload/chunk`` uploads one for
that event only (``fx_songs.event_id``), added to the event at once.

Chunked as a routine upload is (``routers/song_uploads.py``, whose staging
helpers and limits this reuses): chunks are staged on local disk under a
directory of their own; the final one is assembled, checked by its magic
bytes, and becomes a song, returned at once (not ready, not copied). Its
bytes are staged in ``fx_uploads``; a ``build_fx_song`` Drive job stores
them untouched, and a ``retag_fx_song`` job writes the tagged pool file from
them (``services/drive_jobs/fx_jobs.py``), which then has an event-only
song's event copy it.

``multipart/form-data``, read by hand: ``upload_id``, ``chunk_index``,
``total_chunks``, ``chunk``, optional ``total_bytes`` and
``original_filename`` on every chunk; ``title`` and ``category_id`` checked
on the final one. Resending a chunk is safe, as for a routine.
"""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi import Path as PathParam
from mini_app_polis.logger import LOG_FAILURE, LOG_WARNING, get_logger, with_log_prefix
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from ..auth import Caller, EventRef, require_event_scope, require_scope
from ..clock import now_ms
from ..database import get_db_session
from ..errors import Envelope, ErrorResponse, api_error, bad_request, not_found, success
from ..models import Event, EventFxSong, FxCategory, FxSong, FxUpload
from ..services.audio_format import detect_audio_format
from ..services.drive_jobs import BUILD_FX_SONG, add_drive_job
from ..zod_coerce import js_trim
from .fx import EventFxData, FxSongData, event_fx_row, one_song
from .song_uploads import (
    _DIGITS,
    _UUID,
    ASSEMBLING_SUFFIX,
    CHUNK_TTL_SECONDS,
    MAX_ASSEMBLED_BYTES,
    MAX_CHUNK_BYTES,
    MAX_UPLOADS_IN_PROGRESS,
    _is_int,
    _number,
    _read_done,
    _remove,
    _staging_dir,
    _text,
    _wait_for_assembly,
    _write_done,
)

logger = get_logger()

router = APIRouter(tags=["fx"])

THIS_EVENT = EventRef(source="path", name="id")

FX_CHUNK_BASE = Path("/tmp/fx-upload-chunks")
FX_DONE_BASE = Path("/tmp/fx-upload-done")
"""One file per finished FX upload, naming its song, for a resent chunk."""
MAX_TOTAL_CHUNKS = 30
"""As for a routine: the web app cuts a file into at most 30 chunks."""


class FxChunkReceived(BaseModel):
    """Answer to a chunk: ``complete`` is true on the final one, with the song."""

    received: bool = Field(True, description="Always true.")
    complete: bool = Field(..., description="Whether this was the final chunk.")
    song: FxSongData | None = Field(
        None, description="The new pool song (final chunk only); ready false."
    )


class FxChunkResponse(Envelope[FxChunkReceived]):
    """Chunk acknowledgement envelope."""

    data: FxChunkReceived = Field(..., description="Acknowledgement.")


class EventFxChunkReceived(BaseModel):
    """Answer to a chunk of an event-only upload: ``complete`` is true on the
    final one, with the song's place on the event."""

    received: bool = Field(True, description="Always true.")
    complete: bool = Field(..., description="Whether this was the final chunk.")
    fx: EventFxData | None = Field(
        None,
        description="The song on the event (final chunk only); copied false.",
    )


class EventFxChunkResponse(Envelope[EventFxChunkReceived]):
    """Chunk acknowledgement envelope."""

    data: EventFxChunkReceived = Field(..., description="Acknowledgement.")


CHUNK_FIELDS = (
    "multipart/form-data, as POST /v1/songs/upload/chunk: upload_id (a UUID), "
    "chunk_index, total_chunks (at most 30), chunk (at most 10 MB), optional "
    "total_bytes and original_filename; the final chunk also needs title "
    "(1-120 characters) and category_id (a category or sub-category). The "
    "final chunk is assembled (at most 100 MB) and checked by its magic "
    "bytes (MP3, WAV, FLAC, M4A). "
)
CHUNK_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "A field or the file is refused."},
    401: {"model": ErrorResponse, "description": "Missing token, or not synced."},
    403: {"model": ErrorResponse, "description": "Lacks the scope."},
    404: {"model": ErrorResponse, "description": "No such category (or event)."},
    409: {
        "model": ErrorResponse,
        "description": "Chunks missing (CHUNK_MISSING), or still assembling.",
    },
    429: {"model": ErrorResponse, "description": "Too many uploads at once."},
    500: {"model": ErrorResponse, "description": "Chunks unreadable."},
}


def _sweep_stale() -> None:
    """Remove FX staging and finished-upload records untouched for two hours."""
    cutoff = time.time() - CHUNK_TTL_SECONDS
    for base in (FX_CHUNK_BASE, FX_DONE_BASE):
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.stat().st_mtime < cutoff:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
            except OSError:
                continue


def _in_progress() -> Exception:
    return api_error(
        409,
        "UPLOAD_IN_PROGRESS",
        "This upload's final chunk is still being processed. Please retry.",
    )


@router.post(
    "/v1/fx/songs/upload/chunk",
    response_model=FxChunkResponse,
    response_model_exclude_unset=True,
    summary="Upload one chunk of an FX pool song",
    description=(
        "Chunked upload, "
        + CHUNK_FIELDS
        + "It becomes a pool song, returned at once with ready false; it is "
        "stored and tagged in Drive in the background. Requires "
        "deejaytools.fx.write through a role (an admin's) or on any event."
    ),
    responses=CHUNK_RESPONSES,
)
async def upload_fx_chunk(
    request: Request,
    caller: Caller = Depends(require_scope("deejaytools.fx.write", any_event=True)),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Stage one chunk; on the final one, create the pool song."""
    claimed: list[Path] = []
    try:
        return await _upload_chunk(request, caller, db, claimed, event_id=None)
    finally:
        for directory in claimed:
            await asyncio.to_thread(_remove, directory)


@router.post(
    "/v1/events/{id}/fx/upload/chunk",
    response_model=EventFxChunkResponse,
    response_model_exclude_unset=True,
    summary="Upload one chunk of an FX song for this event only",
    description=(
        "Chunked upload, "
        + CHUNK_FIELDS
        + "It becomes an FX song for this event only, never in the pool, "
        "added to the event at once and returned with copied false; it is "
        "stored, tagged and copied into the event's Drive folder, "
        "<event>/FX/<category>/, in the background. Removing it from the event "
        "removes it. Requires deejaytools.fx.write on the event: its event "
        "managers and admins."
    ),
    responses=CHUNK_RESPONSES,
)
async def upload_event_fx_chunk(
    id: Annotated[str, PathParam(description="Event id.")],
    request: Request,
    caller: Caller = Depends(require_event_scope("deejaytools.fx.write", THIS_EVENT)),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Stage one chunk; on the final one, create the event-only song."""
    claimed: list[Path] = []
    try:
        return await _upload_chunk(request, caller, db, claimed, event_id=id)
    finally:
        for directory in claimed:
            await asyncio.to_thread(_remove, directory)


async def _upload_chunk(
    request: Request,
    caller: Caller,
    db: AsyncSession,
    claimed: list[Path],
    *,
    event_id: str | None,
) -> dict[str, Any]:
    asyncio.get_running_loop().run_in_executor(None, _sweep_stale)

    form = await request.form(max_part_size=MAX_CHUNK_BYTES * 2)
    upload_id = js_trim(_text(form, "upload_id") or "")
    chunk_index = _number(form, "chunk_index", -1)
    total_chunks = _number(form, "total_chunks", 0)
    original_name = js_trim(_text(form, "original_filename") or "") or "fx.mp3"
    chunk = form.get("chunk")
    chunk_file = chunk if isinstance(chunk, UploadFile) else None
    total_bytes_raw = form.get("total_bytes")

    if not _UUID.fullmatch(upload_id):
        raise bad_request("Invalid upload_id")
    if not _is_int(chunk_index) or chunk_index < 0:
        raise bad_request("Invalid chunk_index")
    if not _is_int(total_chunks) or not 1 <= total_chunks <= MAX_TOTAL_CHUNKS:
        raise bad_request(f"Invalid total_chunks (max {MAX_TOTAL_CHUNKS})")
    if chunk_index >= total_chunks:
        raise bad_request("chunk_index out of range")
    if chunk_file is None:
        raise bad_request("Missing chunk field")
    total_bytes: int | None = None
    if total_bytes_raw is not None:
        if not isinstance(total_bytes_raw, str) or not _DIGITS.fullmatch(
            js_trim(total_bytes_raw)
        ):
            raise bad_request("Invalid total_bytes")
        total_bytes = int(js_trim(total_bytes_raw))

    chunk_bytes = await chunk_file.read()
    if len(chunk_bytes) > MAX_CHUNK_BYTES:
        raise bad_request("Chunk exceeds 10 MB limit")

    upload_dir = _staging_dir(FX_CHUNK_BASE, caller.user_id, upload_id)
    index, total = int(chunk_index), int(total_chunks)
    last = index == total - 1
    if not last and len(chunk_bytes) * (total - 1) + 1 > MAX_ASSEMBLED_BYTES:
        _remove(upload_dir)
        raise bad_request("File exceeds 100 MB limit")

    assembling = upload_dir.with_name(upload_dir.name + ASSEMBLING_SUFFIX)
    done_marker = FX_DONE_BASE / upload_dir.name
    if await _wait_for_assembly(assembling):
        raise _in_progress()
    done = await asyncio.to_thread(_read_done, done_marker)
    if done is not None:
        if not last:
            return success({"received": True, "complete": False})
        replay = await _finished_answer(db, done, caller, event_id)
        if replay is not None:
            return success(replay)

    def write_chunk() -> str | None:
        if not upload_dir.exists():
            prefix = f"{caller.user_id}_"
            try:
                staged = sum(
                    1 for d in FX_CHUNK_BASE.iterdir() if d.name.startswith(prefix)
                )
            except OSError:
                staged = 0
            if staged >= MAX_UPLOADS_IN_PROGRESS:
                return "too_many"
        upload_dir.mkdir(parents=True, exist_ok=True)
        target = upload_dir / f"chunk_{index:06d}"
        others = sum(
            f.stat().st_size for f in upload_dir.iterdir() if f.name != target.name
        )
        if others + len(chunk_bytes) > MAX_ASSEMBLED_BYTES:
            _remove(upload_dir)
            return "too_large"
        target.write_bytes(chunk_bytes)
        return None

    refused = await asyncio.to_thread(write_chunk)
    if refused == "too_many":
        raise api_error(
            429,
            "TOO_MANY_UPLOADS",
            f"You have {MAX_UPLOADS_IN_PROGRESS} uploads in progress. "
            "Finish or wait for one before starting another.",
        )
    if refused == "too_large":
        raise bad_request("File exceeds 100 MB limit")
    if not last:
        return success({"received": True, "complete": False})

    # The final chunk: the song's fields, then the file.
    title = js_trim(_text(form, "title") or "")
    category_id = js_trim(_text(form, "category_id") or "")
    if not title or len(title) > 120:
        _remove(upload_dir)
        raise bad_request("title must be 1-120 characters")
    if not category_id:
        _remove(upload_dir)
        raise bad_request("category_id is required")
    # A pool song takes a shared category; an event's own song, also one of
    # that event's categories.
    category = await db.get(FxCategory, category_id)
    if category is None or category.event_id not in (None, event_id):
        _remove(upload_dir)
        raise not_found("Category")
    if event_id is not None and await db.get(Event, event_id) is None:
        _remove(upload_dir)
        raise not_found("Event")

    try:
        await asyncio.to_thread(upload_dir.rename, assembling)
    except FileNotFoundError:
        if await _wait_for_assembly(assembling):
            raise _in_progress() from None
        done = await asyncio.to_thread(_read_done, done_marker)
        replay = (
            await _finished_answer(db, done, caller, event_id)
            if done is not None
            else None
        )
        if replay is not None:
            return success(replay)
        raise api_error(
            409,
            "CHUNK_MISSING",
            f"Expected {total} chunks but only received 0. Please retry the upload.",
        ) from None
    except OSError as exc:
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"fx_chunk_claim_failed user={caller.user_id} upload={upload_id}: {exc!r}",
            )
        )
        raise api_error(500, "CHUNK_ERROR", "Failed to read uploaded chunks") from exc
    claimed.append(assembling)
    upload_dir = assembling
    try:
        names = sorted(
            p.name for p in await asyncio.to_thread(lambda: list(upload_dir.iterdir()))
        )
    except OSError as exc:
        raise api_error(500, "CHUNK_ERROR", "Failed to read uploaded chunks") from exc
    if len(names) != total:
        raise api_error(
            409,
            "CHUNK_MISSING",
            f"Expected {total} chunks but only received {len(names)}. Please retry the upload.",
        )

    def assemble() -> bytes:
        return b"".join((upload_dir / name).read_bytes() for name in names)

    assembled = await asyncio.to_thread(assemble)
    if total_bytes is not None and len(assembled) != total_bytes:
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"fx_upload_size_mismatch user={caller.user_id} upload={upload_id} "
                f"expected={total_bytes} assembled={len(assembled)}",
            )
        )
        raise bad_request(
            "The uploaded file didn't arrive complete. Please retry the upload."
        )
    if len(assembled) > MAX_ASSEMBLED_BYTES:
        raise bad_request("File exceeds 100 MB limit")
    mime_type = detect_audio_format(assembled)
    if mime_type is None:
        raise api_error(
            400,
            "UNSUPPORTED_FORMAT",
            "That file doesn't look like a supported audio format. "
            "Please upload an MP3, WAV, FLAC, or M4A.",
        )

    song_id = str(uuid.uuid4())
    now = now_ms()
    db.add(
        FxSong(
            id=song_id,
            category_id=category_id,
            title=title,
            original_filename=original_name,
            mime_type=mime_type,
            size_bytes=len(assembled),
            drive_file_id=None,
            uploaded_by_user_id=caller.user_id,
            created_at=now,
            updated_at=now,
            event_id=event_id,
        )
    )
    await db.flush()
    db.add(FxUpload(fx_song_id=song_id, data=assembled, created_at=now))
    # The event's place is copied once the song is tagged: its retag queues
    # place_event_fx for it.
    add_drive_job(db, BUILD_FX_SONG, fx_song_id=song_id)
    record: dict[str, Any] = {"fx_song_id": song_id}
    if event_id is not None:
        event_fx_id = str(uuid.uuid4())
        db.add(
            EventFxSong(
                id=event_fx_id,
                event_id=event_id,
                fx_song_id=song_id,
                added_by_user_id=caller.user_id,
                created_at=now,
            )
        )
        record["event_fx_id"] = event_fx_id
    await db.commit()
    await asyncio.to_thread(_write_done, done_marker, record)
    answer = await _finished_answer(db, record, caller, event_id)
    if answer is None:  # pragma: no cover - just committed
        raise not_found("FX song")
    return success(answer)


async def _finished_answer(
    db: AsyncSession, done: dict[str, Any], caller: Caller, event_id: str | None
) -> dict[str, Any] | None:
    """The final chunk's answer, again for a resent one; None when its song
    (or its place on the event) is gone."""
    if event_id is not None:
        event_fx_id = done.get("event_fx_id")
        if not isinstance(event_fx_id, str):
            return None
        fx = await event_fx_row(db, event_id, event_fx_id)
        if fx is None:
            return None
        return {"received": True, "complete": True, "fx": fx}
    song_id = done.get("fx_song_id")
    if not isinstance(song_id, str) or "event_fx_id" in done:
        return None
    try:
        song = await one_song(db, song_id, caller)
    except Exception:  # noqa: BLE001 - removed since: answered as not finished
        return None
    return {"received": True, "complete": True, "song": song}
