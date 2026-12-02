"""Migration 021 on FX songs stored before the pool's files were tagged.

A song whose original is stored but has no tagged file gets one
retag_fx_song job; running the migration again queues no second one while
that job waits. A song not stored yet, or removed, gets none.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "021_fx_tagged_pool_files.sql"


async def _song(
    db: asyncpg.Connection,
    song_id: str,
    user_id: str,
    *,
    drive_file_id: str | None,
    deleted_at: int | None = None,
) -> None:
    await db.execute(
        "INSERT INTO fx_songs (id, category_id, title, original_filename, mime_type,"
        " size_bytes, drive_file_id, uploaded_by_user_id, created_at, updated_at,"
        " deleted_at) VALUES ($1, NULL, 'T', 't.mp3', 'audio/mpeg', 1, $2, $3, 1, 1, $4)",
        song_id,
        drive_file_id,
        user_id,
        deleted_at,
    )


async def test_stored_untagged_songs_are_queued_for_tagging_once(
    db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    owner = await person("owner")
    await _song(db, "stored", owner.id, drive_file_id="orig-1")
    await _song(db, "staged", owner.id, drive_file_id=None)
    await _song(db, "removed", owner.id, drive_file_id="orig-2", deleted_at=5)

    await db.execute(MIGRATION.read_text())
    await db.execute(MIGRATION.read_text())

    queued = await db.fetch(
        "SELECT fx_song_id, status FROM drive_jobs WHERE kind = 'retag_fx_song'"
    )
    assert [(r["fx_song_id"], r["status"]) for r in queued] == [("stored", "pending")]
    columns = {
        r["column_name"]
        for r in await db.fetch(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'event_fx_songs'"
        )
    }
    assert "drive_copy_source_id" in columns
    assert "drive_copy_tags" not in columns
