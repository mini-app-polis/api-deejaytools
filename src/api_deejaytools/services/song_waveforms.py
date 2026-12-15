"""Waveforms for songs measured before waveforms (or their RMS) were kept.

A song's waveform, its peaks and RMS levels, is computed when it is
measured, in the same FFmpeg pass as its audio check
(``audio_checks.check_song``), and stored on its ``song_audio_checks`` row.
Songs measured before that have a row with no waveform, or peaks and no
RMS: deejaytools-worker-cog redoes both for them, one song at a time, from
the stored file, without measuring the song again.

This is not a check. It never calls SH Labs, never touches the check's
measurements, AI result or ``checked_at`` (so a song's ``recheck_after``
stays as it was), and never counts against anyone's daily checks. A song
whose check failed is left to the check's own retry, which computes its
waveform with it. A file whose waveform cannot be read is tried again a day
later, behind every song not tried yet; one that already has peaks keeps
them meanwhile.

The worker (ADR-0020) claims a due song (``claim_waveform``, leased in
``song_leases``), downloads and decodes it itself, and the API records what
it drew with ``record_waveform``. The scheduler wakes it when a song is due
(``next_due_song``). ``backfill_waveforms`` is the API's own backfill, which
nothing schedules.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from mini_app_polis.logger import LOG_SUCCESS, LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..clock import now_ms
from ..config import get_settings
from ..models import Song, SongAudioCheck
from . import drive, song_leases
from .audio_checks import Waveform, measure_waveform

logger = get_logger()

WAVEFORM_BATCH = 1
"""The most songs one tick fills in. Each is a whole-file download (up to
~110 MiB) and an FFmpeg decode inside the tick, as an audio check is, so one
at a time keeps queue fills on time."""

RETRY_AFTER_MS = 24 * 60 * 60 * 1000
"""How long a song whose waveform could not be read waits before another try."""


async def _due_songs(
    db: AsyncSession, limit: int, *, unleased: bool = False
) -> list[tuple[str, str, str | None]]:
    """``(song_id, drive_file_id, processed_filename)`` of up to ``limit``
    measured songs with no RMS yet, those never tried first; with
    ``unleased``, only those the worker holds no lease on."""
    now = now_ms()
    retry_before = now - RETRY_AFTER_MS
    query = (
        select(Song.id, Song.drive_file_id, Song.processed_filename)
        .join(SongAudioCheck, SongAudioCheck.song_id == Song.id)
        .where(
            Song.drive_file_id.is_not(None),
            Song.deleted_at.is_(None),
            SongAudioCheck.error.is_(None),
            SongAudioCheck.waveform_rms.is_(None),
            or_(
                SongAudioCheck.waveform_checked_at.is_(None),
                SongAudioCheck.waveform_checked_at < retry_before,
            ),
        )
        .order_by(
            SongAudioCheck.waveform_checked_at.asc().nulls_first(),
            Song.created_at.desc(),
        )
        .limit(limit)
    )
    if unleased:
        query = query.where(song_leases.unleased(song_leases.WAVEFORM, now))
    return [(str(r[0]), str(r[1]), r[2]) for r in (await db.execute(query)).all()]


def file_suffix(filename: str | None) -> str:
    """The suffix the stored file is decoded under: its own, or ``.bin``."""
    return Path(filename or "").suffix or ".bin"


async def record_waveform(
    db: AsyncSession, song_id: str, drawn: Waveform | None
) -> bool:
    """Store what was drawn of ``song_id``: its waveform, or None when its
    file could not be read (only the try is stamped, and any peaks it had
    stay). False when a check that ran meanwhile wrote its own waveform,
    which is kept. Commits."""
    values: dict[str, object] = {"waveform_checked_at": now_ms()}
    if drawn is not None:
        values["waveform_peaks"] = list(drawn.peaks)
        values["waveform_rms"] = list(drawn.rms)
    result = await db.execute(
        update(SongAudioCheck)
        # A check that ran meanwhile wrote its own waveform: keep it.
        .where(
            SongAudioCheck.song_id == song_id,
            SongAudioCheck.waveform_rms.is_(None),
        )
        .values(**values)
    )
    await db.commit()
    if drawn is not None:
        logger.info(
            with_log_prefix(
                LOG_SUCCESS,
                f"song_waveform_read song={song_id} peaks={len(drawn.peaks)}",
            )
        )
    return bool(getattr(result, "rowcount", 0))


async def backfill_waveforms(db: AsyncSession, *, limit: int = WAVEFORM_BATCH) -> int:
    """Fill in the waveform (peaks and RMS) of up to ``limit`` measured songs
    that have no RMS yet, with or without peaks; how many got one. Never raises for one song's file: that song is stamped
    as tried and waits ``RETRY_AFTER_MS``."""
    count = get_settings().DEEJAYTOOLS_WAVEFORM_PEAKS
    filled = 0
    for song_id, file_id, filename in await _due_songs(db, limit):
        drawn: Waveform | None = None
        try:
            data = await drive.download_file(file_id)
        except Exception as exc:  # noqa: BLE001 - one file never stops the batch
            logger.warning(
                with_log_prefix(
                    LOG_WARNING,
                    f"song_waveform_download_failed song={song_id}: {exc!r}",
                )
            )
        else:
            with tempfile.TemporaryDirectory(prefix="song-waveform-") as directory:
                path = Path(directory) / f"song{file_suffix(filename)}"
                await asyncio.to_thread(path.write_bytes, data)
                del data
                drawn = await asyncio.to_thread(measure_waveform, path, count)
            if drawn is None:
                logger.warning(
                    with_log_prefix(
                        LOG_WARNING, f"song_waveform_unreadable song={song_id}"
                    )
                )
        await record_waveform(db, song_id, drawn)
        if drawn is not None:
            filled += 1
    return filled


def log_failure(song_id: str, error: str) -> None:
    """Log the worker's failure to read ``song_id``, as the tick logs its own."""
    logger.warning(
        with_log_prefix(
            LOG_WARNING, f"song_waveform_worker_failed song={song_id}: {error!r}"
        )
    )


async def next_due_song(db: AsyncSession) -> str | None:
    """The song the worker would claim next, if any (the scheduler wakes it)."""
    songs = await _due_songs(db, 1, unleased=True)
    await db.commit()
    return songs[0][0] if songs else None


async def claim_waveform(db: AsyncSession) -> dict[str, object] | None:
    """Lease the next due song to the worker: what it needs to draw its
    waveform, or None when none is due and free."""
    songs = {
        s[0]: s for s in await _due_songs(db, song_leases.CANDIDATES, unleased=True)
    }
    claimed = await song_leases.claim_song(db, song_leases.WAVEFORM, list(songs))
    if claimed is None:
        return None
    song_id, claim_id, expires_at = claimed
    _, file_id, filename = songs[song_id]
    return {
        "claim_id": claim_id,
        "lease_expires_at": expires_at,
        "song_id": song_id,
        "drive_file_id": file_id,
        "suffix": file_suffix(filename),
        "peaks": get_settings().DEEJAYTOOLS_WAVEFORM_PEAKS,
    }
