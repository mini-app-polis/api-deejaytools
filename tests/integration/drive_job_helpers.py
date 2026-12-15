"""Drive job rows and stand-ins for the tests of the ``drive_jobs`` queue
against real Postgres."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.database import _get_sessionmaker

from .conftest import TEST_DATABASE_URL


def now_ms() -> int:
    return int(time.time() * 1000)


class Scope:
    def __init__(self) -> None:
        self.level: str | None = None
        self.tags: dict[str, str] = {}
        self.contexts: dict[str, Any] = {}

    def set_level(self, level: str) -> None:
        self.level = level

    def set_tag(self, k: str, v: str) -> None:
        self.tags[k] = v

    def set_context(self, k: str, v: Any) -> None:
        self.contexts[k] = v


class Sentry:
    """Stands in for sentry_sdk: each capture records the scope it ran in."""

    def __init__(self) -> None:
        self.captured: list[tuple[BaseException, Scope]] = []
        self._scope: Scope | None = None

    @contextlib.contextmanager
    def new_scope(self) -> Iterator[Scope]:
        self._scope = Scope()
        try:
            yield self._scope
        finally:
            self._scope = None

    def capture_exception(self, exc: BaseException) -> None:
        self.captured.append((exc, self._scope or Scope()))


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


async def seed_submission(
    conn: asyncpg.Connection,
    *,
    submission_id: str = "sub_1",
    already_copied: str | None = None,
    song_id: str = "song_1",
    drive_file_id: str | None = "source_file_1",
    original_filename: str | None = "my track.mp3",
    processed_filename: str | None = "2026_Classic.mp3",
    division: str | None = "Classic",
    submission_division: str | None = None,
    submission_round: str | None = None,
    event_name: str = "Spring Classic",
    event_season_year: str | None = "2027",
    event_start_date: str = "2026-11-25",
) -> None:
    """makeCopySubmissionRow's defaults, as real rows."""
    t = now_ms()
    await conn.execute(
        "INSERT INTO users (id, email, created_at, updated_at) VALUES ($1, $2, $3, $3) "
        "ON CONFLICT DO NOTHING",
        "user_1",
        "u@example.test",
        t,
    )
    await conn.execute(
        "INSERT INTO events (id, name, start_date, end_date, season_year, "
        "created_at, updated_at) VALUES ($1, $2, $3, $3, $4, $5, $5) "
        "ON CONFLICT DO NOTHING",
        f"event_{submission_id}",
        event_name,
        event_start_date,
        event_season_year,
        t,
    )
    await conn.execute(
        "INSERT INTO songs (id, user_id, drive_file_id, original_filename, "
        "processed_filename, division, created_at, updated_at) "
        "VALUES ($1, 'user_1', $2, $3, $4, $5, $6, $6) ON CONFLICT DO NOTHING",
        song_id,
        drive_file_id,
        original_filename,
        processed_filename,
        division,
        t,
    )
    await conn.execute(
        "INSERT INTO event_song_submissions (id, event_id, song_id, "
        "submitted_by_user_id, drive_copy_file_id, division, round, created_at) "
        "VALUES ($1, $2, $3, 'user_1', $4, $5, $6, $7)",
        submission_id,
        f"event_{submission_id}",
        song_id,
        already_copied,
        submission_division,
        submission_round,
        t,
    )


async def add_job(
    conn: asyncpg.Connection,
    *,
    job_id: str = "job_1",
    kind: str = "copy",
    submission_id: str | None = "sub_1",
    file_id: str | None = None,
    status: str = "pending",
    attempts: int = 0,
    next_attempt_at: int | None = None,
    updated_at: int | None = None,
) -> None:
    t = now_ms()
    await conn.execute(
        "INSERT INTO drive_jobs (id, kind, submission_id, file_id, status, attempts, "
        "next_attempt_at, created_at, updated_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        job_id,
        kind,
        submission_id,
        file_id,
        status,
        attempts,
        t if next_attempt_at is None else next_attempt_at,
        t,
        t if updated_at is None else updated_at,
    )


async def job(conn: asyncpg.Connection, job_id: str = "job_1") -> asyncpg.Record:
    row = await conn.fetchrow("SELECT * FROM drive_jobs WHERE id = $1", job_id)
    assert row is not None
    return row


async def copy_id(conn: asyncpg.Connection, submission_id: str = "sub_1") -> Any:
    return await conn.fetchval(
        "SELECT drive_copy_file_id FROM event_song_submissions WHERE id = $1",
        submission_id,
    )
