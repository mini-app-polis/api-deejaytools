"""Measuring a song file for the audio checks (docs/AUDIO-CHECKS.md).

One ``ffprobe`` call reads the format and the first audio stream; one
``ffmpeg`` pass of the ``ebur128`` filter with ``peak=true`` measures
loudness and true peak (ITU-R BS.1770, EBU Tech 3342). Both read a file on
disk, so a caller writes the song to a temporary file first.

For an uploaded song the same ``ffmpeg`` pass also gives its waveform: a
second output of the one decode writes the audio as low-rate mono PCM,
which :func:`waveform_peaks` and :func:`waveform_rms` reduce to
``DEEJAYTOOLS_WAVEFORM_PEAKS`` values each (the loudest sample and the RMS
level of each stretch), so My Content draws a waveform without ever
fetching the audio.

:func:`measure_file` blocks while FFmpeg runs and is called from a worker
thread (:func:`measure`), never in the request path of a song upload. It
never raises for one bad file: a file FFmpeg cannot read, or FFmpeg itself
missing or too slow, gives a result with ``error`` set and whatever was
measured before it failed.

Whether the measurements meet the standard is not decided here: that is
``audio_standard.evaluate``, from these values.

:func:`detect_ai` sends the same file to SH Labs' AI detection through a
short-lived link (services/audio_links.py), unless it was uploaded with the
opt-out. Its result is information, kept apart from the measurements: an SH
Labs failure never affects them (ADR-0019).

A song is checked by the scheduler (:func:`check_songs`) and, right after
its build records it, by the build (:func:`check_song_if_due`). Both take
the song's check lock and look again whether it is due, so a song is
checked once even when both reach it at the same moment.

With ``WORKER_AUDIO_CHECKS`` on, deejaytools-worker-cog checks the songs
the scheduler would (ADR-0020): it claims a due song
(:func:`claim_audio_check`, leased in ``song_leases``), downloads and
measures it with the same FFmpeg passes, and the API records what it
measured with :func:`record_worker_check`: under the check lock, only if the
song is still due, and with SH Labs' AI detection and the write of
:func:`record_check`, as the tick does.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import subprocess
import tempfile
from array import array
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path

from mini_app_polis.logger import LOG_SUCCESS, LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy import ColumnElement, and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..audio_standard import Measurements
from ..clock import now_ms
from ..config import get_settings
from ..database import get_engine
from ..models import Song, SongAudioCheck
from . import drive, shlabs, song_leases
from .audio_format import detect_audio_format, extension_for
from .audio_links import create_link
from .music_links import MusicLink
from .shlabs import AiDetection

logger = get_logger()

FFPROBE = "ffprobe"
FFMPEG = "ffmpeg"

PROBE_TIMEOUT_S = 60
"""ffprobe reads headers only; a minute is far more than any file needs."""

LOUDNESS_TIMEOUT_S = 600
"""The ebur128 pass decodes the whole file: a 110 MB WAV takes seconds on
the service's CPU, so ten minutes means FFmpeg is stuck, not slow."""

_ERROR_MAX = 500
"""How much of FFmpeg's error output an error result keeps."""

PEAK_SAMPLE_RATE_HZ = 8000
"""The rate the waveform's PCM is written at. A drawn waveform needs only
the envelope, and 8 kHz mono 16-bit keeps a ten-minute song under 10 MB in
memory, where the file's own rate would be over 50 MB."""

_PEAK_PCM = [
    "-map",
    "0:a:0",
    "-ac",
    "1",
    "-ar",
    str(PEAK_SAMPLE_RATE_HZ),
    "-c:a",
    "pcm_s16le",
    "-f",
    "s16le",
    "pipe:1",
]
"""The output that writes the first audio stream to stdout as the PCM
:func:`waveform_peaks` reads."""

_SUMMARY_I = re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[\d.]+|-inf) LUFS")
_SUMMARY_LRA = re.compile(r"Loudness range:\s*\n\s*LRA:\s*(-?[\d.]+|-inf) LU")
_SUMMARY_PEAK = re.compile(r"True peak:\s*\n\s*Peak:\s*(-?[\d.]+|-inf) dBFS")
_FRAME_S = re.compile(r"\bS:\s*(-?[\d.]+|-inf)\b")


@dataclass(frozen=True, slots=True)
class AudioMeasurement:
    """What was measured of one file; ``None`` where it was not measured.

    ``bit_depth`` is set only where the stream has one (PCM, FLAC): lossy
    codecs report none. ``bitrate_bps`` is the audio stream's, or the
    file's where the stream gives none.
    """

    codec: str | None = None
    container: str | None = None
    sample_rate_hz: int | None = None
    bit_depth: int | None = None
    bitrate_bps: int | None = None
    channels: int | None = None
    duration_s: float | None = None
    integrated_lufs: float | None = None
    true_peak_dbtp: float | None = None
    max_short_term_lufs: float | None = None
    loudness_range_lu: float | None = None
    waveform_peaks: tuple[float, ...] | None = None
    waveform_rms: tuple[float, ...] | None = None
    error: str | None = None

    def for_standard(self, extension: str | None) -> Measurements:
        """These values as ``audio_standard.evaluate`` takes them."""
        return Measurements(
            codec=self.codec,
            container=self.container,
            extension=extension,
            sample_rate_hz=self.sample_rate_hz,
            bit_depth=self.bit_depth,
            bitrate_bps=self.bitrate_bps,
            integrated_lufs=self.integrated_lufs,
            true_peak_dbtp=self.true_peak_dbtp,
            max_short_term_lufs=self.max_short_term_lufs,
        )


def _int(value: object) -> int | None:
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _float(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _level(text: str) -> float | None:
    """A level FFmpeg printed; ``-inf`` (silence) as ``None``."""
    return None if text == "-inf" else float(text)


def _error(kind: str, detail: str | bytes | None) -> str:
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", "replace")
    detail = (detail or "").strip()
    message = f"{kind}: {detail}" if detail else kind
    return message[:_ERROR_MAX]


def _run(args: list[str], timeout: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, timeout=timeout, check=False)


@dataclass(frozen=True, slots=True)
class Waveform:
    """A song's waveform: ``peaks`` and ``rms``, one value each per stretch."""

    peaks: tuple[float, ...]
    rms: tuple[float, ...]


def _stretches(pcm: bytes, count: int) -> list[array[int]]:
    """Mono 16-bit little-endian ``pcm`` cut into ``count`` equal stretches
    in play order: fewer when there are fewer samples, none when there are
    none."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if not samples or count < 1:
        return []
    total = len(samples)
    count = min(count, total)
    return [
        samples[i * total // count : (i + 1) * total // count] for i in range(count)
    ]


def _fraction(value: float) -> float:
    """A level as a fraction of full scale, at most 1, to three places."""
    return round(min(value / 32767, 1.0), 3)


def waveform_peaks(pcm: bytes, count: int) -> tuple[float, ...] | None:
    """The waveform of mono 16-bit little-endian ``pcm``: ``count`` values
    from 0 to 1, each the largest absolute sample of one equal stretch of
    the song, as a fraction of full scale, to three places. Not normalised,
    so a quiet song draws quiet. Fewer values when there are fewer samples;
    None when there are none.
    """
    stretches = _stretches(pcm, count)
    if not stretches:
        return None
    return tuple(_fraction(max(max(s), -min(s))) for s in stretches)


def waveform_rms(pcm: bytes, count: int) -> tuple[float, ...] | None:
    """The body of :func:`waveform_peaks`'s waveform: for the same stretches,
    each one's RMS level (the square root of its mean square sample), as a
    fraction of full scale, linear, to three places. Not normalised and not
    in dB. As many values as ``waveform_peaks`` gives; None when it gives
    none.
    """
    stretches = _stretches(pcm, count)
    if not stretches:
        return None
    return tuple(_fraction(math.sqrt(math.sumprod(s, s) / len(s))) for s in stretches)


def waveform(pcm: bytes, count: int) -> Waveform | None:
    """Both of ``pcm``'s waveforms, or None when it has no whole sample."""
    peaks = waveform_peaks(pcm, count)
    rms = waveform_rms(pcm, count)
    if peaks is None or rms is None:
        return None
    return Waveform(peaks=peaks, rms=rms)


def probe(path: Path) -> AudioMeasurement:
    """The format and first audio stream, from one ffprobe call."""
    try:
        result = _run(
            [
                FFPROBE,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                "-select_streams",
                "a:0",
                str(path),
            ],
            PROBE_TIMEOUT_S,
        )
    except FileNotFoundError:
        return AudioMeasurement(error=_error("ffprobe is not installed", None))
    except subprocess.TimeoutExpired:
        return AudioMeasurement(error=_error("ffprobe timed out", None))
    if result.returncode != 0:
        return AudioMeasurement(
            error=_error("ffprobe could not read the file", result.stderr)
        )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return AudioMeasurement(
            error=_error("ffprobe gave no readable output", result.stdout)
        )
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    if not streams:
        return AudioMeasurement(
            container=fmt.get("format_name"),
            error=_error("the file has no audio stream", None),
        )
    stream = streams[0]
    return AudioMeasurement(
        codec=stream.get("codec_name"),
        container=fmt.get("format_name"),
        sample_rate_hz=_int(stream.get("sample_rate")),
        bit_depth=_int(stream.get("bits_per_raw_sample"))
        or _int(stream.get("bits_per_sample")),
        bitrate_bps=_int(stream.get("bit_rate")) or _int(fmt.get("bit_rate")),
        channels=_int(stream.get("channels")),
        duration_s=_float(fmt.get("duration")),
    )


def measure_loudness(path: Path, *, peaks: int = 0) -> AudioMeasurement:
    """Integrated loudness, true peak, loudness range and the maximum
    short-term loudness, from one ebur128 pass over the first audio stream.

    The summary gives the first three; short-term loudness is the largest
    ``S:`` of the filter's per-frame lines, which it prints every 100 ms.

    With ``peaks``, the same pass also gives that many waveform peaks and RMS
    levels: FFmpeg decodes the stream once and feeds both outputs, so the
    waveform costs no second decode. A waveform that cannot be read is None
    and never an error.
    """
    try:
        result = _run(
            [
                FFMPEG,
                "-nostdin",
                "-nostats",
                "-hide_banner",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-af",
                "ebur128=peak=true",
                "-f",
                "null",
                "-",
                *(_PEAK_PCM if peaks > 0 else []),
            ],
            LOUDNESS_TIMEOUT_S,
        )
    except FileNotFoundError:
        return AudioMeasurement(error=_error("ffmpeg is not installed", None))
    except subprocess.TimeoutExpired:
        return AudioMeasurement(
            error=_error("ffmpeg timed out measuring loudness", None)
        )
    log = result.stderr.decode("utf-8", "replace")
    if result.returncode != 0:
        return AudioMeasurement(
            error=_error("ffmpeg could not measure loudness", log[-_ERROR_MAX:])
        )
    summary = log[log.rfind("Summary:") :] if "Summary:" in log else ""
    integrated = _SUMMARY_I.search(summary)
    lra = _SUMMARY_LRA.search(summary)
    peak = _SUMMARY_PEAK.search(summary)
    short_terms = [
        v for v in (_level(m) for m in _FRAME_S.findall(log)) if v is not None
    ]
    if integrated is None or peak is None:
        return AudioMeasurement(
            error=_error("ffmpeg printed no loudness summary", log[-_ERROR_MAX:])
        )
    drawn = waveform(result.stdout, peaks) if peaks > 0 else None
    return AudioMeasurement(
        integrated_lufs=_level(integrated.group(1)),
        true_peak_dbtp=_level(peak.group(1)),
        loudness_range_lu=_level(lra.group(1)) if lra else None,
        max_short_term_lufs=max(short_terms) if short_terms else None,
        waveform_peaks=drawn.peaks if drawn else None,
        waveform_rms=drawn.rms if drawn else None,
    )


def measure_waveform(path: Path, peaks: int) -> Waveform | None:
    """Only the waveform (peaks and RMS) of the file at ``path``, for a song
    measured before they were kept (services/song_waveforms.py): one decode,
    with no loudness filter. None when FFmpeg cannot read it. Blocks; never
    raises.
    """
    try:
        result = _run(
            [FFMPEG, "-nostdin", "-nostats", "-hide_banner", "-i", str(path)]
            + _PEAK_PCM,
            LOUDNESS_TIMEOUT_S,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return waveform(result.stdout, peaks)


def measure_file(path: Path, *, peaks: int = 0) -> AudioMeasurement:
    """Every measurement of the file at ``path``, with ``peaks`` waveform
    peaks when asked for. Blocks; never raises.

    The loudness pass runs only once the probe has found an audio stream.
    """
    probed = probe(path)
    if probed.error is not None:
        return probed
    loudness = measure_loudness(path, peaks=peaks)
    return replace(
        probed,
        integrated_lufs=loudness.integrated_lufs,
        true_peak_dbtp=loudness.true_peak_dbtp,
        max_short_term_lufs=loudness.max_short_term_lufs,
        loudness_range_lu=loudness.loudness_range_lu,
        waveform_peaks=loudness.waveform_peaks,
        waveform_rms=loudness.waveform_rms,
        error=loudness.error,
    )


async def measure(path: Path, *, peaks: int = 0) -> AudioMeasurement:
    """:func:`measure_file` in a worker thread."""
    return await asyncio.to_thread(measure_file, path, peaks=peaks)


async def detect_ai(
    db: AsyncSession,
    *,
    opted_out: bool,
    song_id: str | None = None,
    file_path: Path | None = None,
    extension: str | None = None,
) -> AiDetection:
    """SH Labs' AI detection of a stored song or a file on disk.

    Not sent when the upload opted out, or when the service has no SH Labs
    key or public address; the result says which. The link SH Labs is given
    names the file's format: ``extension``, or a file's own suffix. An SH
    Labs error is logged with its answer. Never raises.
    """
    if opted_out:
        return AiDetection(status="opted_out")
    configured = get_settings().ai_detection
    if configured is None:
        return AiDetection(status="not_configured")
    api_key, public_url = configured
    if extension is None and file_path is not None:
        extension = file_path.suffix.lstrip(".").lower() or None
    url = await create_link(
        db,
        public_url=public_url,
        song_id=song_id,
        file_path=file_path,
        extension=extension,
    )
    result = await shlabs.detect(url, api_key)
    if result.status == "error":
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"ai_detection_failed song={song_id} http={result.http_status}"
                f" error={result.error!r}",
            )
        )
    return result


async def detect_link(link: MusicLink) -> AiDetection:
    """SH Labs' AI detection of a song given as a link, sent as SH Labs takes
    it: the API never fetches it, so it needs only the SH Labs key, not the
    public address; ``not_configured`` without the key. An SH Labs error is
    logged with its answer. Never raises."""
    api_key = (get_settings().SHLABS_API_KEY or "").strip()
    if not api_key:
        return AiDetection(status="not_configured")
    result = await shlabs.detect_source({link.field: link.value}, api_key)
    if result.status == "error":
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"ai_detection_failed link={link.source} http={result.http_status}"
                f" error={result.error!r}",
            )
        )
    return result


CHECK_BATCH = 1
"""The most songs one scheduler tick checks. Each is a whole-file download
(up to ~110 MiB), an FFmpeg pass of a few seconds and an SH Labs call of
5-10 s, inside the tick, so one at a time keeps queue fills on time."""

RETRY_AFTER_MS = 24 * 60 * 60 * 1000
"""How long a check that failed, or whose AI result failed or was not
configured, waits before the song is checked again."""

_LOCK_SPACE = 19
"""The first key of a song's check lock (:func:`_check_lock`). Postgres keeps
two-key advisory locks apart from the one-key locks the song builds take, so
no song id can collide with a build's slot."""


def _extension(song: Song, data: bytes) -> str | None:
    """The stored file's extension, lower case without the dot."""
    for name in (song.processed_filename, song.original_filename):
        if name and "." in name:
            return name.rsplit(".", 1)[1].lower() or None
    return extension_for(detect_audio_format(data))


def _ai_retry() -> ColumnElement[bool]:
    return or_(
        SongAudioCheck.error.is_not(None),
        SongAudioCheck.ai_status.in_(("error", "not_configured")),
    )


def _due(retry_before: int) -> ColumnElement[bool]:
    """A song to check, joined to its check: it has its Drive file, is not
    deleted, and was never checked or its last check failed before
    ``retry_before``."""
    return and_(
        Song.drive_file_id.is_not(None),
        Song.deleted_at.is_(None),
        or_(
            SongAudioCheck.song_id.is_(None),
            and_(_ai_retry(), SongAudioCheck.checked_at < retry_before),
        ),
    )


@contextlib.asynccontextmanager
async def _check_lock(song_id: str) -> AsyncIterator[bool]:
    """Whether this caller may check ``song_id`` now: True while it holds the
    song's check lock, False when another check holds it.

    A transaction-scoped advisory lock on a connection of its own, held until
    the block ends: the check's session commits along the way (the SH Labs
    link), which would end a lock taken in its own transaction. Shared by
    every worker and replica, like the database.
    """
    async with get_engine().begin() as conn:
        # Raw SQL on purpose: an advisory lock is a Postgres function call
        # the ORM has no construct for.
        held = (
            await conn.execute(
                text("SELECT pg_try_advisory_xact_lock(:space, hashtext(:song))"),
                {"space": _LOCK_SPACE, "song": song_id},
            )
        ).scalar_one()
        yield bool(held)


async def check_songs(db: AsyncSession, *, limit: int = CHECK_BATCH) -> int:
    """Check up to ``limit`` songs; how many were checked.

    Songs never checked come first, newest upload first, so a new upload is
    checked within a tick or two and the backlog after it; then songs whose
    last check failed (the measuring, or the AI result) at least
    ``RETRY_AFTER_MS`` ago, oldest first. A song with no Drive file yet, or
    deleted, waits. A song its build is checking meanwhile is skipped, and
    one it has just checked is not due (:func:`check_song_if_due`).
    Never raises for one song: a file that cannot be downloaded or measured
    is stored with its error.
    """
    retry_before = now_ms() - RETRY_AFTER_MS
    songs = (
        (
            await db.execute(
                select(Song)
                .outerjoin(SongAudioCheck, SongAudioCheck.song_id == Song.id)
                .where(_due(retry_before))
                .order_by(
                    SongAudioCheck.song_id.is_not(None),
                    SongAudioCheck.checked_at.asc().nulls_first(),
                    Song.created_at.desc(),
                )
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    checked = 0
    for song_id in [song.id for song in songs]:
        if await check_song_if_due(db, song_id, retry_before=retry_before):
            checked += 1
    return checked


async def check_song_if_due(
    db: AsyncSession,
    song_id: str,
    *,
    data: bytes | None = None,
    retry_before: int | None = None,
) -> bool:
    """Check one song if it is due, as :func:`check_songs` chooses songs;
    True when it was checked.

    Under the song's check lock, and with whether it is due read again once
    the lock is held: of the scheduler and the song's build reaching a song
    together, one checks it and the other finds it held or already checked.
    ``data`` is the stored file's bytes when the caller has them (the build
    that uploaded them), so they are not downloaded again. ``retry_before``
    defaults to ``RETRY_AFTER_MS`` ago. A check made here is the same as the
    scheduler's: it counts against nobody's daily checks.
    """
    if retry_before is None:
        retry_before = now_ms() - RETRY_AFTER_MS
    async with _check_lock(song_id) as held:
        if not held:
            return False
        song = (
            await db.execute(
                select(Song)
                .outerjoin(SongAudioCheck, SongAudioCheck.song_id == Song.id)
                .where(Song.id == song_id, _due(retry_before))
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if song is None:
            await db.rollback()
            return False
        await check_song(db, song, data=data)
    return True


async def measure_song(
    song: Song, *, data: bytes | None = None
) -> tuple[str | None, AudioMeasurement]:
    """The stored file's extension and measurements: downloaded unless
    ``data`` holds its bytes already, never changed. Never raises for the
    file: one that cannot be downloaded or measured gives its error."""
    try:
        if data is None:
            data = await drive.download_file(str(song.drive_file_id))
    except Exception as exc:  # noqa: BLE001 - one file never stops the batch
        return None, AudioMeasurement(error=_error("download failed", repr(exc)))
    extension = _extension(song, data)
    with tempfile.TemporaryDirectory(prefix="audio-check-") as directory:
        path = Path(directory) / f"song.{extension or 'bin'}"
        await asyncio.to_thread(path.write_bytes, data)
        del data
        measured = await measure(path, peaks=get_settings().DEEJAYTOOLS_WAVEFORM_PEAKS)
    return extension, measured


async def check_song(
    db: AsyncSession, song: Song, *, data: bytes | None = None
) -> None:
    """Check one song now and store the result, replacing its check. The
    stored file is downloaded, unless ``data`` holds its bytes already, and
    never changed. Never raises for the file: one that cannot be downloaded
    or measured is stored with its error."""
    extension, measured = await measure_song(song, data=data)
    await record_check(db, song, extension, measured)


async def record_check(
    db: AsyncSession, song: Song, extension: str | None, measured: AudioMeasurement
) -> None:
    """Store ``song``'s check from what was measured of its file, with SH
    Labs' AI detection, replacing its check. Commits."""
    if song.ai_detection_opt_out is None:
        ai = shlabs.AiDetection(status="not_asked")
    else:
        ai = await detect_ai(
            db,
            opted_out=song.ai_detection_opt_out,
            song_id=song.id,
            extension=extension,
        )

    checked_at = now_ms()
    values = {
        "extension": extension,
        "codec": measured.codec,
        "container": measured.container,
        "sample_rate_hz": measured.sample_rate_hz,
        "bit_depth": measured.bit_depth,
        "bitrate_bps": measured.bitrate_bps,
        "channels": measured.channels,
        "duration_s": measured.duration_s,
        "integrated_lufs": measured.integrated_lufs,
        "true_peak_dbtp": measured.true_peak_dbtp,
        "max_short_term_lufs": measured.max_short_term_lufs,
        "loudness_range_lu": measured.loudness_range_lu,
        "error": measured.error,
        "waveform_peaks": (
            list(measured.waveform_peaks) if measured.waveform_peaks else None
        ),
        "waveform_rms": (
            list(measured.waveform_rms) if measured.waveform_rms else None
        ),
        "waveform_checked_at": checked_at,
        "ai_status": ai.status,
        "ai_response": ai.response,
        "ai_error": ai.error,
        "checked_at": checked_at,
    }
    await db.execute(
        insert(SongAudioCheck)
        .values(song_id=song.id, **values)
        .on_conflict_do_update(index_elements=["song_id"], set_=values)
    )
    await db.commit()
    if measured.error is not None or ai.status == "error":
        logger.warning(
            with_log_prefix(
                LOG_WARNING,
                f"audio_check_failed song={song.id} error={measured.error!r}"
                f" ai={ai.status} ai_error={ai.error!r}",
            )
        )
    else:
        logger.info(
            with_log_prefix(
                LOG_SUCCESS, f"audio_check_done song={song.id} ai={ai.status}"
            )
        )


async def _due_songs(db: AsyncSession, limit: int) -> list[Song]:
    """Up to ``limit`` songs the worker may check, in :func:`check_songs`'s
    order, leaving out those it holds a lease on."""
    now = now_ms()
    return list(
        (
            await db.execute(
                select(Song)
                .outerjoin(SongAudioCheck, SongAudioCheck.song_id == Song.id)
                .where(
                    _due(now - RETRY_AFTER_MS),
                    song_leases.unleased(song_leases.AUDIO_CHECK, now),
                )
                .order_by(
                    SongAudioCheck.song_id.is_not(None),
                    SongAudioCheck.checked_at.asc().nulls_first(),
                    Song.created_at.desc(),
                )
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


def stored_extension(song: Song) -> str | None:
    """The stored file's extension from its names, as :func:`_extension`
    reads it, or None when they give none: the worker then reads it from
    the bytes, as :func:`_extension` does."""
    for name in (song.processed_filename, song.original_filename):
        if name and "." in name:
            return name.rsplit(".", 1)[1].lower() or None
    return None


async def next_due_song(db: AsyncSession) -> str | None:
    """The song the worker would claim next, if any (the scheduler wakes it)."""
    songs = await _due_songs(db, 1)
    await db.commit()
    return songs[0].id if songs else None


async def claim_audio_check(db: AsyncSession) -> dict[str, object] | None:
    """Lease the next due song to the worker: what it needs to measure it,
    or None when none is due and free."""
    songs = {song.id: song for song in await _due_songs(db, song_leases.CANDIDATES)}
    claimed = await song_leases.claim_song(db, song_leases.AUDIO_CHECK, list(songs))
    if claimed is None:
        return None
    song_id, claim_id, expires_at = claimed
    song = songs[song_id]
    return {
        "claim_id": claim_id,
        "lease_expires_at": expires_at,
        "song_id": song_id,
        "drive_file_id": str(song.drive_file_id),
        "extension": stored_extension(song),
        "peaks": get_settings().DEEJAYTOOLS_WAVEFORM_PEAKS,
    }


def failed_measurement(error: str) -> AudioMeasurement:
    """The worker could not measure the file: stored with its error, as a
    download that failed here is, so the song is tried again a day later."""
    return AudioMeasurement(
        error=_error("the worker could not measure the file", error)
    )


async def record_worker_check(
    db: AsyncSession,
    song_id: str,
    extension: str | None,
    measured: AudioMeasurement,
) -> bool:
    """Record the worker's check of ``song_id`` as :func:`check_song_if_due`
    would its own: under the song's check lock and only while it is still
    due. False, and nothing recorded, when the song's build or a recheck
    holds it or has checked it meanwhile. Commits."""
    async with _check_lock(song_id) as held:
        song = None
        if held:
            song = (
                await db.execute(
                    select(Song)
                    .outerjoin(SongAudioCheck, SongAudioCheck.song_id == Song.id)
                    .where(Song.id == song_id, _due(now_ms() - RETRY_AFTER_MS))
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
        if song is None:
            await db.commit()
            return False
        await record_check(db, song, extension, measured)
    return True
