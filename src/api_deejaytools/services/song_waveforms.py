"""Waveforms for songs measured before waveforms (or their RMS) were kept.

A song's waveform, its peaks and RMS levels, is computed when it is
measured, in the same FFmpeg pass as its audio check
(``audio_checks.check_song``), and stored on its ``song_audio_checks`` row.
Songs measured before that have a row with no waveform, or peaks and no
RMS: the scheduler redoes both for them one a tick (``backfill_waveforms``),
from the stored file, without measuring the song again.

This is not a check. It never calls SH Labs, never touches the check's
measurements, AI result or ``checked_at`` (so a song's ``recheck_after``
stays as it was), and never counts against anyone's daily checks. A song
whose check failed is left to the check's own retry, which computes its
waveform with it. A file whose waveform cannot be read is tried again a day
later, behind every song not tried yet; one that already has peaks keeps
them meanwhile.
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
from . import drive
from .audio_checks import Waveform, measure_waveform

logger = get_logger()

WAVEFORM_BATCH = 1
"""The most songs one tick fills in. Each is a whole-file download (up to
~110 MiB) and an FFmpeg decode inside the tick, as an audio check is, so one
at a time keeps queue fills on time."""

RETRY_AFTER_MS = 24 * 60 * 60 * 1000
"""How long a song whose waveform could not be read waits before another try."""


async def backfill_waveforms(db: AsyncSession, *, limit: int = WAVEFORM_BATCH) -> int:
    """Fill in the waveform (peaks and RMS) of up to ``limit`` measured songs
    that have no RMS yet, with or without peaks; how many got one. Never raises for one song's file: that song is stamped
    as tried and waits ``RETRY_AFTER_MS``."""
    retry_before = now_ms() - RETRY_AFTER_MS
    songs = (
        await db.execute(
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
    ).all()
    count = get_settings().DEEJAYTOOLS_WAVEFORM_PEAKS
    filled = 0
    for song_id, file_id, filename in songs:
        drawn: Waveform | None = None
        try:
            data = await drive.download_file(str(file_id))
        except Exception as exc:  # noqa: BLE001 - one file never stops the batch
            logger.warning(
                with_log_prefix(
                    LOG_WARNING,
                    f"song_waveform_download_failed song={song_id}: {exc!r}",
                )
            )
        else:
            suffix = Path(filename or "").suffix or ".bin"
            with tempfile.TemporaryDirectory(prefix="song-waveform-") as directory:
                path = Path(directory) / f"song{suffix}"
                await asyncio.to_thread(path.write_bytes, data)
                del data
                drawn = await asyncio.to_thread(measure_waveform, path, count)
            if drawn is None:
                logger.warning(
                    with_log_prefix(
                        LOG_WARNING, f"song_waveform_unreadable song={song_id}"
                    )
                )
        # Not read: only the try is stamped, and any peaks it had stay.
        values: dict[str, object] = {"waveform_checked_at": now_ms()}
        if drawn is not None:
            values["waveform_peaks"] = list(drawn.peaks)
            values["waveform_rms"] = list(drawn.rms)
        await db.execute(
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
            filled += 1
            logger.info(
                with_log_prefix(
                    LOG_SUCCESS,
                    f"song_waveform_read song={song_id} peaks={len(drawn.peaks)}",
                )
            )
    return filled
