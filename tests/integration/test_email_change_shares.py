"""Drive access follows a person's email when it changes.

Drive shares belong to an address. When the email on a person's Clerk account
changes, ``POST /v1/auth/sync`` queues ``move_user_shares``, which shares their
event folders and song files with the new address and removes the old one.
The jobs run on the real Drive layer over the in-memory fake Google service:
never real Drive.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools.config import get_settings
from api_deejaytools.database import _get_sessionmaker
from api_deejaytools.services import drive, drive_jobs

from ..drive_fakes import FakeDriveService, fake_facade
from .conftest import TEST_DATABASE_URL
from .content_helpers import insert_song, new_id

EVENT = {
    "name": "Swing Fling",
    "start_date": "2026-05-01",
    "end_date": "2026-05-03",
    "season_year": "2026",
}
MOVE = "move_user_shares"


@pytest.fixture
def real_drive(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDriveService]:
    """The real Drive layer over the in-memory fake Google service."""
    settings = get_settings()
    monkeypatch.setattr(
        settings,
        "GOOGLE_CREDENTIALS_JSON",
        json.dumps({"client_email": "sa@x.iam", "private_key": "KEY"}),
    )
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_PARENT_FOLDER_ID", "root")
    facade, svc = fake_facade()
    monkeypatch.setattr(drive, "_build_facade", lambda email, key: facade)
    drive.clear_drive_folder_cache()
    yield svc
    drive.clear_drive_folder_cache()


@pytest.fixture
async def session(db: asyncpg.Connection) -> AsyncIterator[AsyncSession]:
    async with _get_sessionmaker(TEST_DATABASE_URL)() as s:
        yield s


async def _sync(client: httpx.AsyncClient, person: Any, email: str) -> None:
    """Sign in again with ``email`` as the account's address."""
    res = await client.post(
        "/v1/auth/sync", json={"email": email}, headers=person.headers
    )
    assert res.status_code == 200, res.text


async def _email(db: asyncpg.Connection, user_id: str) -> str:
    email: str = await db.fetchval("SELECT email FROM users WHERE id = $1", user_id)
    return email.lower()


async def _moves(db: asyncpg.Connection) -> list[tuple[str, str | None, str]]:
    rows = await db.fetch(
        "SELECT user_id, previous_email, status FROM drive_jobs"
        " WHERE kind = $1 ORDER BY created_at, ctid",
        MOVE,
    )
    return [(r["user_id"], r["previous_email"], r["status"]) for r in rows]


def _readers(svc: FakeDriveService, file_id: str) -> list[str]:
    return sorted(
        p["emailAddress"]
        for p in svc.permissions_by_file.get(file_id, [])
        if p["role"] == "reader"
    )


async def _make_dj(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> tuple[Any, str]:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    res = await client.post("/v1/events", json=EVENT, headers=admin.headers)
    assert res.status_code == 201, res.text
    event_id: str = res.json()["data"]["id"]
    res = await client.put(
        f"/v1/events/{event_id}/staff/{dj.id}/dj", headers=admin.headers
    )
    assert res.status_code == 200, res.text
    return dj, event_id


# --- what is queued ----------------------------------------------------------------


async def test_a_changed_email_queues_one_move_and_the_same_one_none(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    ada = await person("ada")
    old = await _email(db, ada.id)
    # The first sign-in, and the same address again (any case), move nothing.
    await _sync(client, ada, old.upper())
    assert await _moves(db) == []

    await _sync(client, ada, "ada.new@example.test")
    assert await _moves(db) == [(ada.id, old, "pending")]
    assert await _email(db, ada.id) == "ada.new@example.test"


async def test_a_refused_email_change_queues_nothing(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    ada = await person("ada")
    bob = await person("bob")
    res = await client.post(
        "/v1/auth/sync",
        json={"email": await _email(db, bob.id)},
        headers=ada.headers,
    )
    assert res.status_code == 409
    assert await _moves(db) == []


# --- what the job does -------------------------------------------------------------


async def test_the_move_reshares_event_folders_and_song_files(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    session: AsyncSession,
    real_drive: FakeDriveService,
) -> None:
    dj, _event_id = await _make_dj(client, person)
    await drive_jobs.process_drive_jobs(session)
    folder_id = await db.fetchval(
        "SELECT file_id FROM drive_jobs WHERE kind = 'share_event_folder'"
    )
    old = await _email(db, dj.id)
    assert _readers(real_drive, folder_id) == [old]

    # A song of their own, and one they are the linked partner on.
    own_file = real_drive.add_file("own.mp3", ["root"])
    await insert_song(db, dj.id, drive_file_id=own_file)
    owner = await person("owner")
    partner_id = new_id("ptr")
    await db.execute(
        "INSERT INTO partners (id, user_id, first_name, last_name, email,"
        " linked_user_id, created_at, updated_at)"
        " VALUES ($1, $2, 'Dee', 'Jay', $3, $4, 1, 1)",
        partner_id,
        owner.id,
        old,
        dj.id,
    )
    partner_file = real_drive.add_file("partner.mp3", ["root"])
    await insert_song(db, owner.id, partner_id=partner_id, drive_file_id=partner_file)
    owner_email = await _email(db, owner.id)
    await drive.share_song_file(own_file, [old])
    await drive.share_song_file(partner_file, [owner_email, old])

    await _sync(client, dj, "dj.new@example.test")
    # The move, then the folder share it queued.
    await drive_jobs.process_drive_jobs(session)
    await drive_jobs.process_drive_jobs(session)

    new = "dj.new@example.test"
    assert _readers(real_drive, folder_id) == [new]
    assert _readers(real_drive, own_file) == [new]
    assert _readers(real_drive, partner_file) == sorted([owner_email, new])
    # Done, and the old address is not kept.
    assert await _moves(db) == [(dj.id, None, "done")]


async def test_a_move_after_the_email_changed_back_does_nothing(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    session: AsyncSession,
    real_drive: FakeDriveService,
) -> None:
    dj, _event_id = await _make_dj(client, person)
    await drive_jobs.process_drive_jobs(session)
    folder_id = await db.fetchval(
        "SELECT file_id FROM drive_jobs WHERE kind = 'share_event_folder'"
    )
    old = await _email(db, dj.id)

    await _sync(client, dj, "dj.new@example.test")
    await _sync(client, dj, old)
    await drive_jobs.process_drive_jobs(session)
    await drive_jobs.process_drive_jobs(session)

    # The second move (from the new address back) reshares with the old one
    # and removes the new one; the first finds it unchanged. (The fake keeps
    # a repeated share as a second permission; Drive keeps one.)
    assert set(_readers(real_drive, folder_id)) == {old}
    assert [m[2] for m in await _moves(db)] == ["done", "done"]


async def test_a_new_test_address_is_not_shared_with(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    session: AsyncSession,
    real_drive: FakeDriveService,
) -> None:
    ada = await person("ada")
    own_file = real_drive.add_file("own.mp3", ["root"])
    await insert_song(db, ada.id, drive_file_id=own_file)
    old = await _email(db, ada.id)
    await drive.share_song_file(own_file, [old])

    test_address = f"ada{drive.TEST_ADDRESS_MARKER}example.test"
    await _sync(client, ada, test_address)
    await drive_jobs.process_drive_jobs(session)

    # The old address loses access; the test address is never shared with.
    assert _readers(real_drive, own_file) == []
