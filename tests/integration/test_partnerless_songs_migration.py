"""Migration 044 over songs stored with neither a partner nor a managed
partnership: each takes its owner's Solo placeholder, created when the owner
has none. Run again, it changes nothing."""

from __future__ import annotations

import asyncpg

from .conftest import ROOT
from .content_helpers import insert_song
from .queue_helpers import insert_managed, insert_partner, insert_user

MIGRATION_044 = ROOT / "migrations" / "044_partnerless_songs_to_solo.sql"


async def _solos(db: asyncpg.Connection, user_id: str) -> list[tuple[str, str]]:
    rows = await db.fetch(
        "SELECT first_name, last_name FROM partners"
        " WHERE user_id = $1 AND kind = 'solo' ORDER BY created_at, id",
        user_id,
    )
    return [(r["first_name"], r["last_name"]) for r in rows]


async def _partner_of(db: asyncpg.Connection, song_id: str) -> str | None:
    partner: str | None = await db.fetchval(
        "SELECT partner_id FROM songs WHERE id = $1", song_id
    )
    return partner


async def test_partnerless_songs_move_to_their_owners_solo_placeholder(
    db: asyncpg.Connection,
) -> None:
    # No Solo placeholder yet: one is made, named as the owner is.
    ada = await insert_user(db, first="Ada", last="Lovelace")
    ada_live = await insert_song(db, ada)
    ada_deleted = await insert_song(db, ada)
    await db.execute("UPDATE songs SET deleted_at = 5 WHERE id = $1", ada_deleted)
    # Two Solo placeholders already: the oldest is used, none is added.
    cy = await insert_user(db, first="Cy", last="Clone")
    oldest = await insert_partner(db, cy, first="Cy Solo", last="", kind="solo")
    await insert_partner(db, cy, first="Later Solo", last="", kind="solo")
    await db.execute("UPDATE partners SET created_at = 0 WHERE id = $1", oldest)
    cy_song = await insert_song(db, cy)
    # Songs with a partner or a managed partnership are not touched, and
    # their owners get no placeholder.
    di = await insert_user(db, first="Di", last="Partnered")
    real = await insert_partner(db, di)
    di_song = await insert_song(db, di, partner_id=real)
    managed = await insert_managed(db, di)
    di_managed = await insert_song(db, di, managed_partnership_id=managed)
    # A user with no names takes their display name.
    nameless = await insert_user(db, first=None, last=None)
    await db.execute("UPDATE users SET display_name = 'Bobby' WHERE id = $1", nameless)
    nameless_song = await insert_song(db, nameless)

    for _ in range(2):
        await db.execute(MIGRATION_044.read_text())

        assert await _solos(db, ada) == [("Ada", "Lovelace")]
        ada_solo = await db.fetchval(
            "SELECT id FROM partners WHERE user_id = $1 AND kind = 'solo'", ada
        )
        assert await _partner_of(db, ada_live) == ada_solo
        assert await _partner_of(db, ada_deleted) == ada_solo
        assert await _solos(db, cy) == [("Cy Solo", ""), ("Later Solo", "")]
        assert await _partner_of(db, cy_song) == oldest
        assert await _solos(db, di) == []
        assert await _partner_of(db, di_song) == real
        assert await _partner_of(db, di_managed) is None
        assert await _solos(db, nameless) == [("Bobby", "")]
        assert await _partner_of(db, nameless_song) is not None
        assert (
            await db.fetchval(
                "SELECT count(*) FROM songs"
                " WHERE partner_id IS NULL AND managed_partnership_id IS NULL"
            )
            == 0
        )
