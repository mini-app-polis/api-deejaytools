"""A partner set on a song after its Drive file was built is shared the file.

The upload's build shares the file with the partner the song has then. A
partner set later by PATCH /v1/songs/{id} queues a ``share_song`` job in the
same transaction, and the job gives the partner's email reader access when it
runs.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

from .content_helpers import drive_jobs as queued
from .content_helpers import insert_song

FILE = "song-file"


async def _partner(
    client: httpx.AsyncClient, who: Any, email: str | None = "pat@example.com"
) -> str:
    body: dict[str, Any] = {
        "first_name": "Pat",
        "last_name": "P",
        "partner_role": "follower",
    }
    if email is not None:
        body["email"] = email
    res = await client.post("/v1/partners", json=body, headers=who.headers)
    assert res.status_code == 201, res.text
    partner_id: str = res.json()["data"]["id"]
    return partner_id


async def _set_partner(
    client: httpx.AsyncClient, who: Any, song: str, partner_id: str
) -> None:
    res = await client.patch(
        f"/v1/songs/{song}", json={"partner_id": partner_id}, headers=who.headers
    )
    assert res.status_code == 200, res.text


async def test_a_partner_set_after_the_build_queues_a_share(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id, drive_file_id=FILE, drive_folder_id="f")
    partner = await _partner(client, alice)

    await _set_partner(client, alice, song, partner)
    assert await queued(db) == [("share_song", None, FILE, "pending")]


async def test_nothing_is_queued_before_the_build_or_for_no_change(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    alice = await person("alice")
    partner = await _partner(client, alice)
    unbuilt = await insert_song(db, alice.id)
    await _set_partner(client, alice, unbuilt, partner)

    built = await insert_song(
        db, alice.id, partner_id=partner, drive_file_id=FILE, drive_folder_id="f"
    )
    await _set_partner(client, alice, built, partner)
    res = await client.patch(
        f"/v1/songs/{built}", json={"routine_name": "Blue"}, headers=alice.headers
    )
    assert res.status_code == 200, res.text

    assert await queued(db) == []
