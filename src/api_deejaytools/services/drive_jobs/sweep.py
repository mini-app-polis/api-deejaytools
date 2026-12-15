"""The event folder sweep: trashing the Drive folders of deleted events once
nothing live is left in them.

It is not a job: the scheduler wakes deejaytools-worker-cog for it now and
then (``services.scheduler``), since a deleted event leaves no row to queue
it on. The worker (ADR-0020) claims the sweep's lease (``claim_sweep``, kept
in ``worker_leases``), is given the folders to keep
(``mapped_event_folders``), does the Drive work itself, and releases the
lease (``release_sweep``).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...clock import now_ms
from ...models import Event
from .enqueue import event_folder_path


async def mapped_event_folders(db: AsyncSession) -> set[tuple[str, str]]:
    """``(season, name)`` of the folder of every event, as folder names
    (``event_folder_path``): the folders the sweep must keep."""
    events = (
        await db.execute(select(Event.name, Event.season_year, Event.start_date))
    ).all()
    await db.commit()
    mapped: set[tuple[str, str]] = set()
    for event in events:
        try:
            mapped.add(
                event_folder_path(event.name, event.season_year, event.start_date)
            )
        except ValueError:
            # No season, so no folder: copies and shares fail the same way.
            continue
    return mapped


SWEEP_LEASE_NAME = "folder_sweep"
SWEEP_LEASE_MS = 10 * 60_000
"""How long the worker holds a sweep it claimed before another claim may
take it over."""

# Raw SQL on purpose, as the Drive job claim: one statement takes the lease
# when it is free or has run out, and says whether it did.
_CLAIM_SWEEP_SQL = text(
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
_RELEASE_SWEEP_SQL = text(
    """
    UPDATE worker_leases SET claim_id = NULL, expires_at = 0, updated_at = :now
    WHERE name = :name AND claim_id = :claim_id
    RETURNING name
    """
)


async def claim_sweep(db: AsyncSession) -> tuple[str, int] | None:
    """Take the sweep's lease for the worker: ``(claim_id, expires_at)``
    (epoch ms), or None while another claim holds it."""
    now = now_ms()
    claim_id = str(uuid.uuid4())
    expires_at = now + SWEEP_LEASE_MS
    row = (
        await db.execute(
            _CLAIM_SWEEP_SQL,
            {
                "name": SWEEP_LEASE_NAME,
                "claim_id": claim_id,
                "expires_at": expires_at,
                "now": now,
            },
        )
    ).first()
    await db.commit()
    return None if row is None else (claim_id, expires_at)


async def release_sweep(db: AsyncSession, claim_id: str) -> bool:
    """Free the sweep's lease held by ``claim_id``; False when that claim no
    longer holds it (its lease ran out and another claim took it)."""
    row = (
        await db.execute(
            _RELEASE_SWEEP_SQL,
            {"name": SWEEP_LEASE_NAME, "claim_id": claim_id, "now": now_ms()},
        )
    ).first()
    await db.commit()
    return row is not None
