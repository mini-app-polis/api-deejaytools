"""A song's audio check on the wire (ADR-0019, docs/AUDIO-CHECKS.md).

Song reads carry ``audio_check`` for the song's owner, and for every song
when the caller's roles carry ``deejaytools.audio-checks.read`` (admins).
Anyone else, the song's linked partner and event staff included, gets null.

The stored measurements are judged against the current standard here, when
read, so a new version of the standard applies to every stored song at once.
The AI result is passed on as SH Labs gave it, never judged. The song's
waveform (peaks and RMS levels) rides along, with the same visibility, so
My Content draws a waveform without fetching the audio.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

from identity.store import RoleScope
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .audio_standard import Measurements, evaluate, load_standard
from .auth import Caller
from .config import get_settings
from .models import SongAudioCheck

READ_SCOPE = "deejaytools.audio-checks.read"


class AudioCheckRule(BaseModel):
    """One rule of the standard, judged for this song."""

    rule_id: str = Field(..., description="The rule's id in the standard.")
    label: str = Field(..., description="The rule's name, ready to show.")
    status: Literal["pass", "flag", "unmeasured"] = Field(
        ..., description="pass, flag, or unmeasured when the value could not be read."
    )
    severity: Literal["flag", "note"] = Field(..., description="The rule's severity.")
    check: str = Field(
        ...,
        description=(
            "How the value is compared: equals, at_least, at_most, within, "
            "known_format or extension_matches."
        ),
    )
    measured: float | str | None = Field(
        None, description="The value compared: a number, or a format id or extension."
    )
    value: float | None = Field(None, description="The standard's target or limit.")
    tolerance: float | None = Field(None, description="For within: the tolerance.")
    unit: str | None = Field(None, description="The unit of value and measured.")


class AudioCheckAi(BaseModel):
    """SH Labs' AI detection, as it reported it: information, never a flag."""

    status: Literal["checked", "opted_out", "not_asked", "not_configured", "error"] = (
        Field(..., description="Whether the file was checked, and if not, why.")
    )
    response: dict[str, Any] | None = Field(
        None, description="SH Labs' answer as it gave it; set when checked."
    )
    error: str | None = Field(None, description="Why there is no answer, on error.")


class AudioCheckData(BaseModel):
    """A song's audio check."""

    status: Literal["pending", "checked", "error"] = Field(
        ...,
        description=(
            "pending: not checked yet. error: the file could not be measured "
            "(see error). checked: results below."
        ),
    )
    checked_at: int | None = Field(None, description="When it was checked, epoch ms.")
    error: str | None = Field(None, description="Why the file could not be measured.")
    standard_version: str = Field(
        ..., description="The version of the standard the results were judged against."
    )
    format_id: str | None = Field(None, description="The standard's format, if known.")
    flagged: int = Field(0, description="How many rules flag the file.")
    rules: list[AudioCheckRule] = Field(
        default_factory=list, description="Every rule that applies, judged."
    )
    measurements: dict[str, float | int | str | None] = Field(
        default_factory=dict, description="What was measured, as measured."
    )
    ai: AudioCheckAi | None = Field(None, description="SH Labs' AI detection.")
    waveform_peaks: list[float] | None = Field(
        None,
        description=(
            "For an uploaded song: its waveform, to draw, computed when it was "
            "measured: DEEJAYTOOLS_WAVEFORM_PEAKS numbers (fewer for a very "
            "short file) from 0 to 1 in play order, each the loudest sample of "
            "one equal stretch of the song as a fraction of full scale, not "
            "normalised. Null when it has none yet (not checked, measured "
            "before waveforms were kept and not yet filled in, or unreadable), "
            "and on a Check a song answer."
        ),
    )
    waveform_rms: list[float] | None = Field(
        None,
        description=(
            "For an uploaded song: the body of its waveform, as many numbers "
            "as waveform_peaks, each the RMS level of the same stretch of the "
            "song from 0 to 1, linear as a fraction of full scale, not "
            "normalised and not in dB. Null when it has none yet (measured "
            "before RMS was kept and not yet redone, or unreadable), and on "
            "a Check a song answer."
        ),
    )
    recheck_after: int | None = Field(
        None,
        description=(
            "For an uploaded song: when it can be checked again, epoch ms "
            "(its last check plus DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS). Null "
            "when it has not been checked yet, and on a Check a song answer."
        ),
    )


MEASURED = (
    "codec",
    "container",
    "extension",
    "sample_rate_hz",
    "bit_depth",
    "bitrate_bps",
    "channels",
    "duration_s",
    "integrated_lufs",
    "true_peak_dbtp",
    "max_short_term_lufs",
    "loudness_range_lu",
)


async def can_read_every_audio_check(db: AsyncSession, caller: Caller) -> bool:
    """Whether the caller's roles carry ``deejaytools.audio-checks.read``."""
    roles = tuple(caller.principal.roles)
    if not roles:
        return False
    found = await db.execute(
        select(RoleScope.scope).where(
            RoleScope.role_name.in_(roles), RoleScope.scope == READ_SCOPE
        )
    )
    return found.first() is not None


def recheck_wait_ms() -> int:
    """How long after its last check a song can be checked again, in ms."""
    return get_settings().DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS * 60 * 60 * 1000


def audio_check_wire(
    row: SongAudioCheck | None, *, song: bool = True
) -> dict[str, Any]:
    """One check, judged against the current standard. ``song`` is false
    for a Check a song answer, which is never checked again."""
    standard = load_standard()
    if row is None:
        return AudioCheckData(
            status="pending", standard_version=standard.version
        ).model_dump()
    recheck_after = (
        row.checked_at + recheck_wait_ms()
        if song and row.checked_at is not None
        else None
    )
    measurements = {name: getattr(row, name) for name in MEASURED}
    waveform = row.waveform_peaks if song else None
    rms = row.waveform_rms if song else None
    ai = AudioCheckAi(
        status=row.ai_status, response=row.ai_response, error=row.ai_error
    )  # type: ignore[arg-type]
    if row.error is not None:
        return AudioCheckData(
            status="error",
            checked_at=row.checked_at,
            error=row.error,
            standard_version=standard.version,
            measurements=measurements,
            ai=ai,
            waveform_peaks=waveform,
            waveform_rms=rms,
            recheck_after=recheck_after,
        ).model_dump()
    evaluation = evaluate(
        Measurements(
            codec=row.codec,
            container=row.container,
            extension=row.extension,
            sample_rate_hz=row.sample_rate_hz,
            bit_depth=row.bit_depth,
            bitrate_bps=row.bitrate_bps,
            integrated_lufs=row.integrated_lufs,
            true_peak_dbtp=row.true_peak_dbtp,
            max_short_term_lufs=row.max_short_term_lufs,
        ),
        standard,
    )
    return AudioCheckData(
        status="checked",
        checked_at=row.checked_at,
        standard_version=evaluation.standard_version,
        format_id=evaluation.format_id,
        flagged=len(evaluation.flagged),
        rules=[
            AudioCheckRule(
                rule_id=r.rule_id,
                label=r.label,
                status=r.status,
                severity=r.severity,
                check=r.check,
                measured=r.measured,
                value=r.value,
                tolerance=r.tolerance,
                unit=r.unit,
            )
            for r in evaluation.results
        ],
        measurements=measurements,
        ai=ai,
        waveform_peaks=waveform,
        waveform_rms=rms,
        recheck_after=recheck_after,
    ).model_dump()


async def attach_audio_checks(
    db: AsyncSession,
    caller: Caller,
    songs: Iterable[dict[str, Any]],
    *,
    every: bool | None = None,
) -> None:
    """Set ``audio_check`` on each song dict the caller may see it on.

    The caller's own songs always; every song when their roles carry
    ``deejaytools.audio-checks.read`` (``every`` says so when the caller
    already knows). The rest keep null.
    """
    songs = list(songs)
    if every is None:
        every = await can_read_every_audio_check(db, caller)
    visible = [s for s in songs if every or s.get("user_id") == caller.user_id]
    for song in songs:
        song["audio_check"] = None
    if not visible:
        return
    rows = {
        r.song_id: r
        for r in (
            await db.execute(
                select(SongAudioCheck).where(
                    SongAudioCheck.song_id.in_([s["id"] for s in visible])
                )
            )
        ).scalars()
    }
    for song in visible:
        song["audio_check"] = audio_check_wire(rows.get(song["id"]))
