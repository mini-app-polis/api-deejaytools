"""Per-song leases on the song steps handed to deejaytools-worker-cog.

Song lengths, audio checks and the waveform backfill have no job row: the
scheduler picks a due song each tick and finishes it inside the tick. With
a step's switch on (ADR-0020) the worker finishes it instead, across
several requests, so a song it holds is leased to it in ``worker_leases``
(migration 045), one row per step and song, named ``<step>:<song id>``. A
due song with a live lease is not handed out again; one whose lease ran out
is, under a new claim id. Completing or failing deletes the row, so only
leases of claims that never came back are left, and those are cleared a day
after they ran out.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import BigInteger, ColumnElement, Text, column, exists, func, table
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from ..clock import now_ms
from ..models import Song

SONG_LENGTH = "song-length"
AUDIO_CHECK = "audio-check"
WAVEFORM = "waveform"

LEASE_MS = 15 * 60_000
"""How long the worker holds a song it claimed before another claim may take
it. Longer than an audio check's slowest decode (``LOUDNESS_TIMEOUT_S``)."""

STALE_AFTER_MS = 24 * 60 * 60 * 1000
"""How long after it ran out an abandoned lease is cleared."""

CANDIDATES = 5
"""How many due songs a claim tries, in order, before it finds none free."""

_leases = table(
    "worker_leases",
    column("name", Text),
    column("claim_id", Text),
    column("expires_at", BigInteger),
)

# Raw SQL on purpose, as the folder sweep's claim: one statement takes the
# lease when it is free or has run out, and says whether it did.
_CLAIM_SQL = sql_text(
    """
    INSERT INTO worker_leases (name, claim_id, expires_at, updated_at)
    VALUES (:name, :claim_id, :expires_at, :now)
    ON CONFLICT (name) DO UPDATE
      SET claim_id = EXCLUDED.claim_id,
          expires_at = EXCLUDED.expires_at,
          updated_at = EXCLUDED.updated_at
      WHERE worker_leases.claim_id IS NULL OR worker_leases.expires_at <= :now
    RETURNING claim_id
    """
)
_RELEASE_SQL = sql_text(
    """
    DELETE FROM worker_leases
    WHERE left(name, :length) = :prefix AND claim_id = :claim_id
    RETURNING substr(name, :length + 1) AS song_id
    """
)
_CLEAR_STALE_SQL = sql_text(
    """
    DELETE FROM worker_leases
    WHERE left(name, :length) = :prefix AND expires_at <= :stale
    """
)


def _prefix(step: str) -> str:
    return f"{step}:"


def unleased(step: str, now: int) -> ColumnElement[bool]:
    """``Song`` has no live lease for ``step``: free for a claim."""
    return ~exists().where(
        _leases.c.name == func.concat(_prefix(step), Song.id),
        _leases.c.claim_id.is_not(None),
        _leases.c.expires_at > now,
    )


async def claim_song(
    db: AsyncSession, step: str, song_ids: Sequence[str]
) -> tuple[str, str, int] | None:
    """Lease the first of ``song_ids`` that is free for ``step``:
    ``(song_id, claim_id, expires_at)`` (epoch ms), or None when another
    claim holds each of them. Commits."""
    now = now_ms()
    await db.execute(
        _CLEAR_STALE_SQL,
        {
            "length": len(_prefix(step)),
            "prefix": _prefix(step),
            "stale": now - STALE_AFTER_MS,
        },
    )
    claimed: tuple[str, str, int] | None = None
    for song_id in song_ids:
        claim_id = str(uuid.uuid4())
        expires_at = now + LEASE_MS
        row = (
            await db.execute(
                _CLAIM_SQL,
                {
                    "name": _prefix(step) + song_id,
                    "claim_id": claim_id,
                    "expires_at": expires_at,
                    "now": now,
                },
            )
        ).first()
        if row is not None:
            claimed = (song_id, claim_id, expires_at)
            break
    await db.commit()
    return claimed


async def release_song(db: AsyncSession, step: str, claim_id: str) -> str | None:
    """Delete the lease ``claim_id`` holds for ``step``, in the caller's
    transaction (it commits with what the caller records); the song it was
    on, or None when that claim no longer holds a lease (its lease ran out
    and another claim took the song)."""
    row = (
        await db.execute(
            _RELEASE_SQL,
            {
                "length": len(_prefix(step)),
                "prefix": _prefix(step),
                "claim_id": claim_id,
            },
        )
    ).first()
    return None if row is None else str(row.song_id)
