"""Migrations 040 and 041 over data stored before them (ADR-0018).

040 turns each session division's priority flag into its state. 041 renames
the shared NovInt Routines NextGen wherever it is stored, merging it with an
event's own NextGen, and moves Superstar, chosen from the shared list, to the
event's own divisions. Each is run again over rows written as they were
before it, and again after that: both are idempotent.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg

from .conftest import ROOT
from .content_helpers import insert_event, insert_song, new_id
from .queue_helpers import dancer_pair, insert_floor_session, insert_run

MIGRATION_040 = ROOT / "migrations" / "040_session_division_states.sql"
MIGRATION_041 = ROOT / "migrations" / "041_nextgen_and_superstar.sql"


async def _event_division(
    db: asyncpg.Connection, event_id: str, name: str, *, own: bool, order: int = 0
) -> None:
    await db.execute(
        "INSERT INTO event_divisions (id, event_id, division_name, is_own,"
        " sort_order, created_at) VALUES ($1, $2, $3, $4, $5, 1)",
        new_id("ed"),
        event_id,
        name,
        own,
        order,
    )


async def _event_divisions(db: asyncpg.Connection, event_id: str) -> set[tuple]:
    rows = await db.fetch(
        "SELECT division_name, is_own, sort_order FROM event_divisions"
        " WHERE event_id = $1",
        event_id,
    )
    return {(r["division_name"], r["is_own"], r["sort_order"]) for r in rows}


async def _session_divisions(db: asyncpg.Connection, session_id: str) -> set[tuple]:
    rows = await db.fetch(
        "SELECT division_name, state, sort_order, priority_run_limit"
        " FROM session_divisions WHERE session_id = $1",
        session_id,
    )
    return {
        (r["division_name"], r["state"], r["sort_order"], r["priority_run_limit"])
        for r in rows
    }


async def _checkin(
    db: asyncpg.Connection, session_id: str, division: str, pair: dict[str, str]
) -> str:
    checkin_id = new_id("chk")
    await db.execute(
        "INSERT INTO checkins (id, session_id, division_name, entity_pair_id,"
        " song_id, submitted_by_user_id, initial_queue, created_at)"
        " VALUES ($1, $2, $3, $4, $5, $6, 'priority', 1)",
        checkin_id,
        session_id,
        division,
        pair["pair_id"],
        pair["song_id"],
        pair["user_id"],
    )
    return checkin_id


async def test_040_turns_the_priority_flag_into_the_state(
    db: asyncpg.Connection,
) -> None:
    session_id = await insert_floor_session(
        db, divisions=(("Classic", "standard", 2), ("Masters", "standard", 0))
    )
    # As before 040: a flag, and no state yet.
    await db.execute(
        "ALTER TABLE session_divisions"
        " ADD COLUMN is_priority BOOLEAN NOT NULL DEFAULT false"
    )
    await db.execute(
        "UPDATE session_divisions SET is_priority = (division_name = 'Classic')"
    )

    await db.execute(MIGRATION_040.read_text())
    await db.execute(MIGRATION_040.read_text())

    assert await _session_divisions(db, session_id) == {
        ("Classic", "priority", 0, 2),
        ("Masters", "standard", 1, 0),
    }
    assert not await db.fetchval(
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_name = 'session_divisions' AND column_name = 'is_priority'"
    )
    # Three states, and nothing else.
    for state in ("priority", "standard", "not_eligible"):
        await db.execute(
            "UPDATE session_divisions SET state = $1 WHERE session_id = $2",
            state,
            session_id,
        )
    try:
        await db.execute("UPDATE session_divisions SET state = 'eligible'")
    except asyncpg.CheckViolationError:
        pass
    else:
        raise AssertionError("an unknown state was stored")


async def test_041_renames_novint_routines_nextgen_everywhere(
    db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    dancer = await person("dancer")
    pair = await dancer_pair(db, user_id=dancer.id)
    event_id = await insert_event(db)
    await _event_division(db, event_id, "Classic", own=False)
    await _event_division(db, event_id, "NovInt Routines", own=False)
    await db.execute(
        "UPDATE songs SET division = 'NovInt Routines' WHERE id = $1", pair["song_id"]
    )
    # Entered under the song's division (null), and one under it by name.
    other_song = await insert_song(db, dancer.id, division="Classic")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at, division)"
        " VALUES ($1, $2, $3, $4, 1, NULL), ($5, $2, $6, $4, 1, 'NovInt Routines')",
        new_id("ess"),
        event_id,
        pair["song_id"],
        dancer.id,
        new_id("ess"),
        other_song,
    )
    await db.execute(
        "INSERT INTO event_division_run_limits VALUES ($1, 'NovInt Routines', 2)",
        event_id,
    )
    session_id = await insert_floor_session(
        db,
        event_id=event_id,
        divisions=(("Classic", "standard", 0), ("NovInt Routines", "priority", 2)),
    )
    checkin_id = await _checkin(db, session_id, "NovInt Routines", pair)
    run_id = await insert_run(
        db,
        session_id=session_id,
        song_id=pair["song_id"],
        completed_by=dancer.id,
        pair_id=pair["pair_id"],
        event_id=event_id,
        division="NovInt Routines",
    )
    await db.execute(
        "INSERT INTO dj_song_entries (id, event_id, user_id, division, position,"
        " title, artist, import_key, match_key, created_at, updated_at)"
        " VALUES ($1, $2, $3, 'NovInt Routines', 0, 'T', 'A', 'k', 'm', 1, 1)",
        new_id("dj"),
        event_id,
        dancer.id,
    )
    jobs_before = await db.fetchval("SELECT count(*) FROM drive_jobs")

    await db.execute(MIGRATION_041.read_text())
    await db.execute(MIGRATION_041.read_text())

    # The same rows, renamed.
    assert (
        await db.fetchval("SELECT division FROM songs WHERE id = $1", pair["song_id"])
        == "NextGen"
    )
    assert (
        await db.fetchval(
            "SELECT division FROM event_song_submissions WHERE song_id = $1", other_song
        )
        == "NextGen"
    )
    assert await _event_divisions(db, event_id) == {
        ("Classic", False, 0),
        ("NextGen", False, 0),
    }
    assert await _session_divisions(db, session_id) == {
        ("Classic", "standard", 0, 0),
        ("NextGen", "priority", 1, 2),
    }
    assert (
        await db.fetchval(
            "SELECT division_name FROM checkins WHERE id = $1", checkin_id
        )
        == "NextGen"
    )
    assert (
        await db.fetchval("SELECT division_name FROM runs WHERE id = $1", run_id)
        == "NextGen"
    )
    assert await db.fetch(
        "SELECT division_name, priority_run_limit FROM event_division_run_limits"
    ) == [("NextGen", 2)]
    assert await db.fetchval("SELECT division FROM dj_song_entries") == "NextGen"
    assert not await db.fetchval(
        "SELECT count(*) FROM songs WHERE division = 'NovInt Routines'"
    )
    # Drive is left as it is: nothing queued.
    assert await db.fetchval("SELECT count(*) FROM drive_jobs") == jobs_before


async def test_041_merges_novint_routines_with_an_events_own_nextgen(
    db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    dancer = await person("dancer")
    pair = await dancer_pair(db, user_id=dancer.id)
    both = await insert_event(db, name="Both")
    await _event_division(db, both, "NovInt Routines", own=False)
    await _event_division(db, both, "Nextgen", own=True, order=0)
    await _event_division(db, both, "Pro Show", own=True, order=1)
    await db.execute(
        "INSERT INTO event_division_run_limits VALUES ($1, 'NovInt Routines', 1),"
        " ($1, 'Nextgen', 4)",
        both,
    )
    song = await insert_song(db, dancer.id, division="Other")
    submission = new_id("ess")
    await db.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id,"
        " submitted_by_user_id, created_at, division)"
        " VALUES ($1, $2, $3, $4, 1, 'Nextgen')",
        submission,
        both,
        song,
        dancer.id,
    )
    # One session ran both: the shared one standard, the own one priority.
    session_id = await insert_floor_session(
        db,
        event_id=both,
        divisions=(
            ("NovInt Routines", "standard", 0),
            ("Nextgen", "priority", 3),
            ("Pro Show", "standard", 0),
        ),
    )
    shared_checkin = await _checkin(db, session_id, "NovInt Routines", pair)
    other = await dancer_pair(db, first="Grace")
    own_checkin = await _checkin(db, session_id, "Nextgen", other)
    # Another ran only the own one, not eligible.
    later = await insert_floor_session(
        db, event_id=both, divisions=(("Nextgen", "not_eligible", 0),)
    )
    # An event with only its own NextGen: the shared one takes its place.
    own_only = await insert_event(db, name="Own only")
    await _event_division(db, own_only, "Classic", own=False)
    await _event_division(db, own_only, "NextGen", own=True)

    await db.execute(MIGRATION_041.read_text())
    await db.execute(MIGRATION_041.read_text())

    # Never NextGen twice: the own row dropped, the shared one kept.
    assert await _event_divisions(db, both) == {
        ("NextGen", False, 0),
        ("Pro Show", True, 1),
    }
    assert await _event_divisions(db, own_only) == {
        ("Classic", False, 0),
        ("NextGen", False, 0),
    }
    # One session row: priority, as one of them was, with its run limit.
    assert await _session_divisions(db, session_id) == {
        ("NextGen", "priority", 0, 3),
        ("Pro Show", "standard", 2, 0),
    }
    assert await _session_divisions(db, later) == {("NextGen", "not_eligible", 0, 0)}
    rows = await db.fetch(
        "SELECT id, division_name FROM checkins WHERE id = ANY($1::text[])",
        [shared_checkin, own_checkin],
    )
    assert {r["division_name"] for r in rows} == {"NextGen"}
    assert (
        await db.fetchval(
            "SELECT division FROM event_song_submissions WHERE id = $1", submission
        )
        == "NextGen"
    )
    assert await db.fetch(
        "SELECT division_name, priority_run_limit FROM event_division_run_limits"
        " WHERE event_id = $1",
        both,
    ) == [("NextGen", 4)]


async def test_041_keeps_superstar_as_an_events_own_division(
    db: asyncpg.Connection, person: Callable[..., Any]
) -> None:
    dancer = await person("dancer")
    chose = await insert_event(db, name="Chose it")
    await _event_division(db, chose, "Classic", own=False)
    await _event_division(db, chose, "Superstar", own=False)
    await _event_division(db, chose, "Pro Show", own=True, order=0)
    song = await insert_song(db, dancer.id, division="Superstar")
    session_id = await insert_floor_session(
        db, event_id=chose, divisions=(("Superstar", "priority", 1),)
    )

    await db.execute(MIGRATION_041.read_text())
    await db.execute(MIGRATION_041.read_text())

    # Still run, now as its own, after the ones it had.
    assert await _event_divisions(db, chose) == {
        ("Classic", False, 0),
        ("Pro Show", True, 0),
        ("Superstar", True, 1),
    }
    # Stored data keeps its label.
    assert (
        await db.fetchval("SELECT division FROM songs WHERE id = $1", song)
        == "Superstar"
    )
    assert await _session_divisions(db, session_id) == {("Superstar", "priority", 0, 1)}
