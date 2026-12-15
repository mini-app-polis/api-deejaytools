"""Which build is due next (``next_due_song``, what the scheduler wakes
deejaytools-worker-cog for, and what its claim takes): every build is the
worker's (ADR-0020).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...clock import now_ms
from ...models import SongUpload
from .claims import LEASE_MS


async def due_builds(db: AsyncSession, limit: int) -> list[str]:
    """Up to ``limit`` songs whose build is due or whose lease ran out,
    oldest due first. Ends its read."""
    now = now_ms()
    ids = list(
        (
            await db.execute(
                select(SongUpload.song_id)
                .where(
                    (
                        (SongUpload.status == "pending")
                        & (SongUpload.next_attempt_at <= now)
                    )
                    | (
                        (SongUpload.status == "running")
                        & (SongUpload.updated_at < now - LEASE_MS)
                    )
                )
                .order_by(SongUpload.next_attempt_at)
                .limit(limit)
            )
        ).scalars()
    )
    await db.rollback()
    return ids


async def next_due_song(db: AsyncSession) -> str | None:
    """The song whose build is due first, or None: what the scheduler wakes
    deejaytools-worker-cog for."""
    ids = await due_builds(db, 1)
    return ids[0] if ids else None
