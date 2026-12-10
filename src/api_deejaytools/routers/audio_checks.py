"""``POST /v1/audio-checks``: check a song against the music standard
without saving it as a song (ADR-0019, docs/AUDIO-CHECKS.md).

A file: a signed-in user sends it in chunks, as a song upload does. The final
chunk measures it, judges it against the current standard, sends it to SH
Labs' AI detection unless the check opted out, and answers with the result.
The file is deleted once answered: nothing goes to Drive, to the songs table
or to song_audio_checks.

A link (``POST /v1/audio-checks/link``): a Spotify track, an ISRC or a direct
audio URL, sent to SH Labs as it takes it and never fetched by the API. The
answer carries the AI result, with every standard rule unmeasured.

The standard itself (``GET /v1/audio-checks/standard``) is public, so the web
app publishes it from the standard file rather than a copy.

An uploaded song (``POST /v1/audio-checks/songs/{id}``): its owner, or an
admin, checks its stored file again, replacing its check in
song_audio_checks. A song waits a configured number of hours after its last
check, and one is checked at a time. The limits are public
(``GET /v1/audio-checks/limits``), so the web app shows them as configured.

Every file and link check is kept in ``audio_checks`` (migration 037) as
history, and never listed back. Files, links and re-checks together are
counted per user in ``rate_limit_windows``, a file when its first chunk
arrives; a user also has
a bounded number of file checks in progress.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from ..audio_standard import load_standard
from ..auth import Caller, require_scope
from ..clock import now_ms
from ..config import get_settings
from ..database import get_db_session
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    bad_request,
    success,
)
from ..middleware import PostgresWindows
from ..models import AudioCheckRecord, Song, SongAudioCheck
from ..services import audio_checks
from ..services.audio_format import detect_audio_format, extension_for
from ..services.music_links import LINK_MAX, parse_link
from ..song_audio_checks import (
    AudioCheckData,
    audio_check_wire,
    can_read_every_audio_check,
    recheck_wait_ms,
)
from ..validation import FILENAME_MAX
from ..zod_coerce import js_trim
from .song_uploads import (
    _DIGITS,
    _UUID,
    MAX_ASSEMBLED_BYTES,
    MAX_CHUNK_BYTES,
    _remove,
    _staging_dir,
)

router = APIRouter(prefix="/v1/audio-checks", tags=["audio-checks"])

CHECK_TMP_BASE = Path("/tmp/dj-audio-checks")
"""Staging for checks in progress, one directory per caller and check."""

CHECK_WINDOW_SECONDS = 24 * 60 * 60

MAX_CHECKS_IN_PROGRESS = 2
"""Checks one user may have staged at once; a new one past this is 429."""

STALE_SECONDS = 60 * 60
"""A check's staging untouched for this long is swept."""

_windows = PostgresWindows()


class AudioCheckResponse(Envelope[AudioCheckData]):
    """A file's check; with the final chunk only."""

    data: AudioCheckData = Field(..., description="The check.")


class StandardFormat(BaseModel):
    """A file format the standard knows."""

    id: str = Field(..., description="The format's id, such as wav or mp3.")
    kind: str = Field(..., description="lossless or lossy.")
    extensions: list[str] = Field(
        ..., description="Its file extensions, lower case, without the dot."
    )


class StandardRule(BaseModel):
    """One rule of the standard: what it checks and against what."""

    id: str = Field(..., description="The rule's id, as in a check's rule_id.")
    label: str = Field(..., description="Its name for people.")
    applies_to: str = Field(..., description="all, lossless or lossy files.")
    check: str = Field(
        ...,
        description=(
            "known_format, extension_matches, equals, at_least, at_most or within."
        ),
    )
    value: float | None = Field(None, description="The target, for a threshold.")
    tolerance: float | None = Field(
        None, description="Either side of the target, for within."
    )
    unit: str | None = Field(None, description="The unit of value: Hz, bit, LUFS…")


class StandardData(BaseModel):
    """The current music standard."""

    version: str = Field(..., description="The standard's version.")
    name: str = Field(..., description="The standard's name.")
    formats: list[StandardFormat] = Field(..., description="The formats it knows.")
    rules: list[StandardRule] = Field(..., description="Its rules, in order.")


class StandardResponse(Envelope[StandardData]):
    """The current music standard."""

    data: StandardData = Field(..., description="The standard.")


class LimitsData(BaseModel):
    """How many checks a user may make, and how often a song may be re-checked."""

    checks_per_day: int = Field(
        ...,
        description=(
            "Checks a user may make a day: files, links and song re-checks together."
        ),
    )
    recheck_wait_hours: int = Field(
        ..., description="Hours after its last check before a song can be re-checked."
    )


class LimitsResponse(Envelope[LimitsData]):
    """The audio check limits."""

    data: LimitsData = Field(..., description="The limits.")


class RecheckBody(BaseModel):
    """A re-check of an uploaded song."""

    ai_detection_opt_out: bool = Field(
        ...,
        description=(
            "true to leave SH Labs' AI detection out. Replaces the song's "
            "stored choice."
        ),
    )


class LinkCheckBody(BaseModel):
    """A song to check, given as a link."""

    link: str = Field(
        ...,
        min_length=1,
        max_length=LINK_MAX,
        description=(
            "A Spotify track link, an ISRC or a direct audio URL (http or https)."
        ),
    )


async def _take_check(user_id: str) -> JSONResponse | None:
    """Count one check against the user's day; the 429 when it is over.
    The day's checks, files and links together, are
    ``DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY``."""
    per_day = get_settings().DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY
    retry_after = await _windows.take(
        f"audio-checks:{user_id}", per_day, CHECK_WINDOW_SECONDS, time.time()
    )
    if retry_after is None:
        return None
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(retry_after)},
        content={
            "error": {
                "code": "RATE_LIMITED",
                "message": (
                    f"You can check {per_day} songs a day. Please try again tomorrow."
                ),
            }
        },
    )


async def _give_back_check(user_id: str) -> None:
    """Uncount a check taken by ``_take_check`` that was then not made."""
    await _windows.give_back(f"audio-checks:{user_id}")


async def _keep(session: AsyncSession, record: AudioCheckRecord) -> None:
    """Keep a check as history (``audio_checks``)."""
    session.add(record)
    await session.commit()


def _sweep_stale() -> None:
    cutoff = time.time() - STALE_SECONDS
    try:
        entries = list(CHECK_TMP_BASE.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.stat().st_mtime < cutoff:
                _remove(entry)
        except OSError:
            continue


def _text(form: Any, key: str) -> str | None:
    value = form.get(key)
    return value if isinstance(value, str) else None


def _extension(original: str | None, head: bytes) -> str | None:
    if original and "." in original:
        ext = original.rsplit(".", 1)[1].strip().lower()
        if ext:
            return ext
    return extension_for(detect_audio_format(head))


@router.post(
    "",
    response_model=None,
    summary="Check a file against the music standard without saving it",
    description=(
        "Chunked like POST /v1/songs/upload/chunk: upload_id (UUID), "
        "chunk_index, total_chunks (1-30), chunk (at most 10 MB), optional "
        "total_bytes, original_filename and ai_detection_opt_out on every "
        "chunk. Chunks before the last answer { received: true, complete: "
        "false }. The final chunk answers the check, judged against the "
        "current standard, with SH Labs' AI detection unless "
        "ai_detection_opt_out is true (not sent at all when it is left out). "
        "The file is then deleted; the check is kept as history, never listed "
        "back. Counted against DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY checks a day "
        "per user, with link checks and song re-checks (GET "
        "/v1/audio-checks/limits); 2 file checks in progress at once. "
        "Requires deejaytools.songs.write."
    ),
    responses={
        200: {
            "model": AudioCheckResponse,
            "description": (
                "The check, on the final chunk; { received: true, complete: "
                "false } before it."
            ),
        },
        400: {"model": ErrorResponse, "description": "Invalid chunk or not audio."},
        401: {"model": ErrorResponse, "description": "Missing or invalid token."},
        403: {"model": ErrorResponse, "description": "Lacks the scope."},
        409: {"model": ErrorResponse, "description": "A chunk is missing."},
        429: {"model": ErrorResponse, "description": "Too many checks."},
    },
)
async def check_audio(
    request: Request,
    caller: Caller = Depends(require_scope("deejaytools.songs.write")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Take one chunk of a file to check; on the last, answer the check."""
    asyncio.get_running_loop().run_in_executor(None, _sweep_stale)
    form = await request.form(max_part_size=MAX_CHUNK_BYTES * 2)
    upload_id = js_trim(_text(form, "upload_id") or "")
    chunk_index = js_trim(_text(form, "chunk_index") or "")
    total_chunks = js_trim(_text(form, "total_chunks") or "")
    original = js_trim(_text(form, "original_filename") or "") or None
    opt_out_sent = _text(form, "ai_detection_opt_out")
    total_bytes_raw = _text(form, "total_bytes")
    chunk = form.get("chunk")

    if not _UUID.fullmatch(upload_id):
        raise bad_request("Invalid upload_id")
    if not _DIGITS.fullmatch(chunk_index):
        raise bad_request("Invalid chunk_index")
    if not _DIGITS.fullmatch(total_chunks) or not 1 <= int(total_chunks) <= 30:
        raise bad_request("Invalid total_chunks (max 30)")
    index, total = int(chunk_index), int(total_chunks)
    if index >= total:
        raise bad_request("chunk_index out of range")
    if not isinstance(chunk, UploadFile):
        raise bad_request("Missing chunk field")
    if original is not None and len(original) > FILENAME_MAX:
        raise bad_request(f"original_filename is at most {FILENAME_MAX} characters")
    if opt_out_sent not in (None, "true", "false"):
        raise bad_request("ai_detection_opt_out must be true or false")
    total_bytes: int | None = None
    if total_bytes_raw is not None:
        if not _DIGITS.fullmatch(js_trim(total_bytes_raw)):
            raise bad_request("Invalid total_bytes")
        total_bytes = int(js_trim(total_bytes_raw))

    data = await chunk.read()
    if len(data) > MAX_CHUNK_BYTES:
        raise bad_request("Chunk exceeds 10 MB limit")
    directory = _staging_dir(CHECK_TMP_BASE, caller.user_id, upload_id)
    if index != total - 1 and len(data) * (total - 1) + 1 > MAX_ASSEMBLED_BYTES:
        _remove(directory)
        raise bad_request("File exceeds 100 MB limit")

    if not directory.exists():
        prefix = f"{caller.user_id}_"
        try:
            staged = sum(
                1 for d in CHECK_TMP_BASE.iterdir() if d.name.startswith(prefix)
            )
        except OSError:
            staged = 0
        if staged >= MAX_CHECKS_IN_PROGRESS:
            raise api_error(
                429,
                "TOO_MANY_CHECKS",
                f"You have {MAX_CHECKS_IN_PROGRESS} checks in progress. "
                "Wait for one to finish before starting another.",
            )
        # A check is counted once, when its first chunk is staged.
        refused = await _take_check(caller.user_id)
        if refused is not None:
            return refused

    def stage() -> int:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"chunk_{index:06d}"
        others = sum(
            f.stat().st_size
            for f in directory.iterdir()
            if f.name.startswith("chunk_") and f.name != target.name
        )
        if others + len(data) > MAX_ASSEMBLED_BYTES:
            _remove(directory)
            return -1
        target.write_bytes(data)
        return others + len(data)

    staged_bytes = await asyncio.to_thread(stage)
    if staged_bytes < 0:
        raise bad_request("File exceeds 100 MB limit")
    if index != total - 1:
        return success({"received": True, "complete": False})

    try:
        names = sorted(
            p.name for p in directory.iterdir() if p.name.startswith("chunk_")
        )
        if len(names) != total:
            raise api_error(
                409,
                "CHUNK_MISSING",
                f"Expected {total} chunks but only received {len(names)}. "
                "Please retry the check.",
            )
        if total_bytes is not None and staged_bytes != total_bytes:
            raise bad_request(
                "The file didn't arrive complete. Please retry the check."
            )
        head = (directory / names[0]).read_bytes()[:16]
        extension = _extension(original, head)
        path = directory / f"file.{extension or 'bin'}"

        def assemble() -> None:
            with path.open("wb") as out:
                for name in names:
                    out.write((directory / name).read_bytes())
                    (directory / name).unlink()

        await asyncio.to_thread(assemble)
        measured = await audio_checks.measure(path)
        if measured.error is not None:
            raise bad_request(
                "This file could not be read as audio. Check that it is an "
                "MP3, AAC, WAV, AIFF or FLAC file."
            )
        if opt_out_sent is None:
            ai = audio_checks.AiDetection(status="not_asked")
        else:
            ai = await audio_checks.detect_ai(
                session, opted_out=opt_out_sent == "true", file_path=path
            )
    finally:
        await asyncio.to_thread(_remove, directory)

    row = SongAudioCheck(
        song_id="",
        extension=extension,
        codec=measured.codec,
        container=measured.container,
        sample_rate_hz=measured.sample_rate_hz,
        bit_depth=measured.bit_depth,
        bitrate_bps=measured.bitrate_bps,
        channels=measured.channels,
        duration_s=measured.duration_s,
        integrated_lufs=measured.integrated_lufs,
        true_peak_dbtp=measured.true_peak_dbtp,
        max_short_term_lufs=measured.max_short_term_lufs,
        loudness_range_lu=measured.loudness_range_lu,
        error=None,
        ai_status=ai.status,
        ai_response=ai.response,
        ai_error=ai.error,
        checked_at=now_ms(),
    )
    await _keep(
        session,
        AudioCheckRecord(
            id=str(uuid.uuid4()),
            user_id=caller.user_id,
            source="file",
            checked=original,
            extension=row.extension,
            codec=row.codec,
            container=row.container,
            sample_rate_hz=row.sample_rate_hz,
            bit_depth=row.bit_depth,
            bitrate_bps=row.bitrate_bps,
            channels=row.channels,
            duration_s=row.duration_s,
            integrated_lufs=row.integrated_lufs,
            true_peak_dbtp=row.true_peak_dbtp,
            max_short_term_lufs=row.max_short_term_lufs,
            loudness_range_lu=row.loudness_range_lu,
            ai_status=row.ai_status,
            ai_response=row.ai_response,
            ai_error=row.ai_error,
            checked_at=row.checked_at,
        ),
    )
    return success(audio_check_wire(row, song=False))


@router.get(
    "/standard",
    response_model=StandardResponse,
    summary="The current music standard",
    description=(
        "The music standard every audio check is judged against, as the "
        "standard file defines it: its version, the formats it knows and each "
        "rule with its target. Intentionally public: the standard is "
        "published for everyone who prepares competition music."
    ),
)
async def get_audio_standard() -> dict[str, Any]:
    """The current music standard. Intentionally public."""
    standard = load_standard()
    return success(
        {
            "version": standard.version,
            "name": standard.name,
            "formats": [
                {"id": f.id, "kind": f.kind, "extensions": list(f.extensions)}
                for f in standard.formats
            ],
            "rules": [
                {
                    "id": r.id,
                    "label": r.label,
                    "applies_to": r.applies_to,
                    "check": r.check,
                    "value": getattr(r, "value", None),
                    "tolerance": getattr(r, "tolerance", None),
                    "unit": getattr(r, "unit", None),
                }
                for r in standard.rules
            ],
        }
    )


@router.post(
    "/link",
    response_model=AudioCheckResponse,
    summary="Check a song given as a link, by SH Labs' AI detection",
    description=(
        "Body { link }: a Spotify track link, an ISRC or a direct audio URL. "
        "Sent to SH Labs' AI detection as SH Labs takes it (spotifyTrackId, "
        "isrc or audioUrl); the API never fetches it. Answers the check with "
        "the AI result and every standard rule unmeasured, since the file is "
        "not measured. Counted with file checks and song re-checks against "
        "DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY (GET /v1/audio-checks/limits). The "
        "check is kept as history, never listed back. Requires "
        "deejaytools.songs.write."
    ),
    responses={
        400: {"model": ErrorResponse, "description": "Not a link SH Labs takes."},
        401: {"model": ErrorResponse, "description": "Missing or invalid token."},
        403: {"model": ErrorResponse, "description": "Lacks the scope."},
        429: {"model": ErrorResponse, "description": "Too many checks today."},
    },
)
async def check_audio_link(
    body: LinkCheckBody,
    caller: Caller = Depends(require_scope("deejaytools.songs.write")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Check a Spotify track, an ISRC or an audio URL with SH Labs."""
    link = parse_link(body.link)
    if link is None:
        raise bad_request(
            "Give a Spotify track link, an ISRC or a direct link to an audio file."
        )
    refused = await _take_check(caller.user_id)
    if refused is not None:
        return refused
    ai = await audio_checks.detect_link(link)
    checked_at = now_ms()
    await _keep(
        session,
        AudioCheckRecord(
            id=str(uuid.uuid4()),
            user_id=caller.user_id,
            source=link.source,
            checked=body.link.strip(),
            ai_status=ai.status,
            ai_response=ai.response,
            ai_error=ai.error,
            checked_at=checked_at,
        ),
    )
    row = SongAudioCheck(
        song_id="",
        error=None,
        ai_status=ai.status,
        ai_response=ai.response,
        ai_error=ai.error,
        checked_at=checked_at,
    )
    return success(audio_check_wire(row, song=False))


@router.get(
    "/limits",
    response_model=LimitsResponse,
    summary="The audio check limits",
    description=(
        "How many checks a user may make a day (files, links and song "
        "re-checks together) and how many hours after its last check a song "
        "can be checked again, as this API is configured. Intentionally "
        "public: the web app shows them before sign-in."
    ),
)
async def get_audio_check_limits() -> dict[str, Any]:
    """The audio check limits. Intentionally public."""
    settings = get_settings()
    return success(
        {
            "checks_per_day": settings.DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY,
            "recheck_wait_hours": settings.DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS,
        }
    )


def _when(ms: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000))


@router.post(
    "/songs/{id}",
    response_model=AudioCheckResponse,
    summary="Check an uploaded song again",
    description=(
        "Body { ai_detection_opt_out }. Measures the song's stored file "
        "again (it is never changed) and asks SH Labs' AI detection again "
        "unless ai_detection_opt_out is true; the choice replaces the song's "
        "stored one. The new check replaces the song's check and is answered "
        "with recheck_after set. For the song's owner, and for any song when "
        "the caller's roles carry deejaytools.audio-checks.read. A song can "
        "be checked again DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS after its "
        "last check, for everyone (409 RECHECK_TOO_SOON); not while it is "
        "being checked (409 CHECK_IN_PROGRESS). Counted against the caller's "
        "DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY with file and link checks (GET "
        "/v1/audio-checks/limits). Requires deejaytools.songs.write."
    ),
    responses={
        400: {"model": ErrorResponse, "description": "The song has no file yet."},
        401: {"model": ErrorResponse, "description": "Missing or invalid token."},
        403: {"model": ErrorResponse, "description": "Lacks the scope."},
        404: {
            "model": ErrorResponse,
            "description": "No such song the caller can check.",
        },
        409: {"model": ErrorResponse, "description": "Too soon, or being checked."},
        429: {"model": ErrorResponse, "description": "Too many checks today."},
    },
)
async def recheck_song(
    body: RecheckBody,
    id: str = PathParam(..., description="Song id."),
    caller: Caller = Depends(require_scope("deejaytools.songs.write")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Check an uploaded song again."""
    song = (
        await session.execute(
            select(Song).where(Song.id == id, Song.deleted_at.is_(None)).limit(1)
        )
    ).scalar_one_or_none()
    if song is None or (
        song.user_id != caller.user_id
        and not await can_read_every_audio_check(session, caller)
    ):
        raise api_error(404, ErrorCode.NOT_FOUND, "Song not found")
    if song.drive_file_id is None:
        raise bad_request("This song has no file to check yet.")

    wait_ms = recheck_wait_ms()
    last = (
        await session.execute(
            select(SongAudioCheck.checked_at).where(SongAudioCheck.song_id == song.id)
        )
    ).scalar_one_or_none()
    if last is not None and now_ms() < last + wait_ms:
        raise api_error(
            409,
            ErrorCode.RECHECK_TOO_SOON,
            f"This song can be checked again after {_when(last + wait_ms)}.",
        )

    # One check of a song at a time: the song's window lets one through per
    # wait, so a second request while it is checked is refused.
    song_key = f"audio-recheck:{song.id}"
    if await _windows.take(song_key, 1, wait_ms / 1000, time.time()) is not None:
        raise api_error(
            409, ErrorCode.CHECK_IN_PROGRESS, "This song is already being checked."
        )
    refused = await _take_check(caller.user_id)
    if refused is not None:
        await _windows.give_back(song_key)
        return refused

    song_id = song.id
    song.ai_detection_opt_out = body.ai_detection_opt_out
    try:
        await session.commit()
        await audio_checks.check_song(session, song)
    except Exception:
        await _windows.give_back(song_key)
        await _give_back_check(caller.user_id)
        raise
    row = (
        await session.execute(
            select(SongAudioCheck)
            .where(SongAudioCheck.song_id == song_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return success(audio_check_wire(row))
