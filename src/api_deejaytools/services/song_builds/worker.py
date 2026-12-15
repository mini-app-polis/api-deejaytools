"""Song builds handed to deejaytools-worker-cog (ADR-0020), behind
``WORKER_SONG_BUILDS``.

The build stays durable as ADR-0001 makes it: the worker holds the upload
row with the build's own claim and lease (``claims``), renewed through the
API, and every write is guarded by that claim. The API does what needs the
database: it reserves the filename, works out the tags, the folder and the
addresses to share with, and records the outcome with the build's own
``_finish`` and ``_on_failure`` (deleting an unreferenced song or retrying
with backoff). The worker does the Drive work: it tags the staged bytes,
uploads them, shares the file.

A file is never uploaded twice. The claim looks for one already uploaded for
the song (its ``deejaytools_song_id`` appProperty) and records it; the
worker records the file id as soon as its upload returns
(``record_file``), only over none; and a claim that finds a file id
recorded hands it out, so the worker skips the upload. A second file posted
for a build that has one already is queued for trashing.
"""

from __future__ import annotations

from typing import Any

from mini_app_polis.logger import LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...clock import now_ms
from ...database import get_sessionmaker
from ...models import SongUpload
from .. import drive
from ..drive_jobs import add_drive_job
from .claims import LEASE_MS, LostClaim, _claim, _update_mine
from .completion import _compose_announcement, _finish
from .failure import _on_failure
from .pipeline import SONG_APP_PROPERTY, Prepared, prepare_build, song_tags
from .scheduling import due_builds

logger = get_logger()

CANDIDATES = 5
"""How many due builds a claim tries, in order, before it finds none free."""


class NoFileRecorded(Exception):
    """A build completed before its Drive file id was recorded."""


def _held(claim_id: str) -> list[Any]:
    """WHERE clause matching the upload row ``claim_id`` still holds."""
    return [SongUpload.claim_id == claim_id, SongUpload.status == "running"]


async def _held_row(db: AsyncSession, claim_id: str) -> Any:
    return (
        await db.execute(
            select(
                SongUpload.song_id,
                SongUpload.drive_file_id,
                SongUpload.drive_folder_id,
            ).where(*_held(claim_id))
        )
    ).first()


def _share_with(prepared: Prepared) -> list[str]:
    """Who gets reader access to the file, as the build shares it: the
    uploader and, for a partner song, the partner; test addresses left out."""
    emails: list[str] = []
    candidates: list[str | None] = [prepared.user.email]
    if prepared.partner is not None:
        candidates.append(prepared.partner.email)
    for email in candidates:
        address = (email or "").strip().lower()
        if address and not drive.is_test_address(address) and address not in emails:
            emails.append(address)
    return emails


async def _context(song_id: str, claim: str) -> dict[str, Any] | None:
    """What the worker needs for a claimed build, its filename reserved and
    any file already uploaded for the song recorded; None when the song was
    deleted meanwhile."""
    maker = get_sessionmaker()
    prepared = await prepare_build(maker, song_id, claim)
    if prepared is None:
        return None
    division = prepared.song.division or ""
    file_id, folder_id = prepared.drive_file_id, prepared.drive_folder_id
    if file_id is None:
        # A file uploaded for the song whose id was never recorded (a crash
        # between the upload and its record) is reused, never uploaded again.
        found = await drive.find_song_file(
            key=SONG_APP_PROPERTY,
            value=song_id,
            season_year=prepared.season,
            division=division,
        )
        if found is not None:
            file_id, folder_id = found
        else:
            folder_id = await drive.song_folder_id(
                season_year=prepared.season, division=division
            )
        async with maker() as db:
            await _update_mine(
                db, song_id, claim, drive_file_id=file_id, drive_folder_id=folder_id
            )
            await db.commit()
    return {
        "song_id": song_id,
        "attempts": prepared.attempts,
        "filename": prepared.processed_filename,
        "mime_type": prepared.mime_type,
        "folder_id": folder_id,
        "drive_file_id": file_id,
        "app_properties": drive.song_app_properties({SONG_APP_PROPERTY: song_id}),
        "tags": song_tags(prepared),
        "share_with": _share_with(prepared),
    }


async def claim_build() -> dict[str, Any] | None:
    """Claim the build due first for the worker, with what it needs; None
    when none is due and free, or Drive is not configured (builds wait, as
    the scheduler's do).

    A build whose context cannot be read (Drive refused, its owner is gone)
    is failed as the build would fail it, and the next is tried.
    """
    if not drive.drive_configured():
        return None
    maker = get_sessionmaker()
    async with maker() as db:
        song_ids = await due_builds(db, CANDIDATES)
    for song_id in song_ids:
        claimed_at = now_ms()
        async with maker() as db:
            claim = await _claim(db, song_id)
        if claim is None:
            continue
        try:
            context = await _context(song_id, claim)
        except LostClaim:
            continue
        except Exception as exc:  # noqa: BLE001 - failed as the build fails
            await _on_failure(maker, song_id, claim, exc)
            continue
        if context is not None:
            return {
                "claim_id": claim,
                "lease_expires_at": claimed_at + LEASE_MS,
                **context,
            }
    return None


async def renew(claim_id: str) -> tuple[str, int] | None:
    """Renew the lease ``claim_id`` holds: its song and when the lease now
    runs out; None when the claim was lost."""
    now = now_ms()
    async with get_sessionmaker()() as db:
        row = (
            await db.execute(
                update(SongUpload)
                .where(*_held(claim_id))
                .values(updated_at=now)
                .returning(SongUpload.song_id)
            )
        ).first()
        await db.commit()
    return None if row is None else (str(row.song_id), now + LEASE_MS)


async def staged_bytes(claim_id: str) -> bytes | None:
    """The upload's bytes, as staged, for the build ``claim_id`` holds; None
    when the claim was lost."""
    async with get_sessionmaker()() as db:
        data = (
            await db.execute(select(SongUpload.data).where(*_held(claim_id)))
        ).scalar_one_or_none()
        await db.commit()
    return data


async def record_file(claim_id: str, file_id: str) -> dict[str, Any] | None:
    """Record the file the worker uploaded, only over none, and renew the
    lease. A build that has a file already keeps it, and the one posted is
    queued for trashing. None when the claim was lost."""
    async with get_sessionmaker()() as db:
        row = (
            await db.execute(
                update(SongUpload)
                .where(*_held(claim_id), SongUpload.drive_file_id.is_(None))
                .values(drive_file_id=file_id, updated_at=now_ms())
                .returning(SongUpload.song_id)
            )
        ).first()
        if row is not None:
            await db.commit()
            return {"song_id": row.song_id, "drive_file_id": file_id, "recorded": True}
        held = await _held_row(db, claim_id)
        if held is None:
            await db.rollback()
            return None
        if held.drive_file_id != file_id:
            logger.warning(
                with_log_prefix(
                    LOG_WARNING,
                    f"song_build_second_file_trashed song={held.song_id} "
                    f"kept={held.drive_file_id} trashed={file_id}",
                )
            )
            add_drive_job(db, "trash", file_id=file_id)
        await db.commit()
    return {
        "song_id": held.song_id,
        "drive_file_id": held.drive_file_id,
        "recorded": False,
    }


async def complete_build(
    claim_id: str, duration_ms: int | None
) -> dict[str, Any] | None:
    """Record the built song as the build records it (``_finish``): its file,
    "song added", the event copies re-queued, the staged bytes dropped.
    ``duration_ms`` is the length the worker read, None to leave it to the
    song-length step; the audio check is left to the scheduler's step. None
    when the claim was lost; ``NoFileRecorded`` before its file is."""
    maker = get_sessionmaker()
    async with maker() as db:
        held = await _held_row(db, claim_id)
        await db.commit()
    if held is None:
        return None
    if held.drive_file_id is None or held.drive_folder_id is None:
        raise NoFileRecorded(held.song_id)
    song_id = str(held.song_id)
    prepared = await prepare_build(maker, song_id, claim_id)
    if prepared is None:
        return None
    try:
        built = await _finish(
            maker,
            song_id,
            claim_id,
            announcement=_compose_announcement(
                prepared.song,
                prepared.user,
                prepared.partner,
                prepared.managed,
                prepared.uploader,
            ),
            original_filename=prepared.original_filename,
            processed_filename=prepared.processed_filename,
            season=prepared.season,
            drive_file_id=held.drive_file_id,
            drive_folder_id=held.drive_folder_id,
            duration_ms=duration_ms,
        )
    except LostClaim:
        return None
    return {"song_id": song_id, "built": built}


async def fail_build(claim_id: str, error: str) -> str | None:
    """Fail the build ``claim_id`` holds as the build fails one
    (``_on_failure``): an unreferenced song is deleted, with any file
    uploaded; otherwise retried with backoff. Its song, or None when the
    claim was lost."""
    maker = get_sessionmaker()
    async with maker() as db:
        held = await _held_row(db, claim_id)
        await db.commit()
    if held is None:
        return None
    song_id = str(held.song_id)
    await _on_failure(maker, song_id, claim_id, RuntimeError(error))
    return song_id
