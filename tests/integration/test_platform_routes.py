"""``/v1/platform/...``: developer keys, and what platforms read (ADR-0021)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools import auth, developer_keys
from api_deejaytools.config import get_settings
from api_deejaytools.developer_keys import DEVELOPER_KEY_ISSUER, HOUR_MS
from api_deejaytools.middleware import PLATFORM_RATE_LIMIT

from .conftest import STAND_IN_CLERK, bearer
from .content_helpers import insert_event
from .platform_helpers import Platform, make_key, platform
from .queue_helpers import dancer_pair, insert_entry, insert_floor_session

EVENTS = "/v1/platform/events"
UNAUTHORIZED = {"error": {"code": "UNAUTHORIZED", "message": "Authentication required"}}
WORKER_KEY = "worker-key-current"


@pytest.fixture
async def circuit(db: asyncpg.Connection, person: Any) -> Platform:
    return await platform(db, await person("cara"))


@pytest.fixture
def worker_key(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WORKER_COG_API_KEY", WORKER_KEY)
    return bearer(WORKER_KEY)


def altered(key: str) -> str:
    """``key`` with its secret's first character changed, so its id is live."""
    head, secret = key[:21], key[21:]
    return f"{head}{'B' if secret[0] == 'A' else 'A'}{secret[1:]}"


# --- the key ----------------------------------------------------------------------


async def test_a_key_is_kept_only_as_its_hash(
    db: asyncpg.Connection, circuit: Platform
) -> None:
    assert re.fullmatch(r"djt_[0-9a-f]{16}_[A-Za-z0-9_-]{43}", circuit.key)
    assert "." not in circuit.key
    row = await db.fetchrow("SELECT * FROM developer_keys")
    assert row["id"] == circuit.key_id == circuit.key.split("_")[1]
    assert row["user_id"] == circuit.id
    assert row["label"] == "server"
    assert row["key_hash"] == hashlib.sha256(circuit.key.encode()).hexdigest()
    assert row["last_used_at"] is None
    assert circuit.key.split("_", 2)[2] not in json.dumps([str(v) for v in row])


async def test_a_key_proves_the_platform_and_never_the_person(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    res = await client.get(EVENTS, headers=circuit.headers)
    assert res.status_code == 200, res.text
    (audit,) = await db.fetch(
        "SELECT * FROM identity_audit_events WHERE scope = 'deejaytools.platform.read'"
    )
    assert audit["allowed"] is True
    assert audit["principal_id"] == circuit.principal_id
    assert (audit["principal_kind"], audit["issuer"], audit["subject"]) == (
        "machine",
        DEVELOPER_KEY_ISSUER,
        circuit.id,
    )
    # A read: nothing for the change feed.
    assert await db.fetchval("SELECT count(*) FROM activity_feed") == 0


async def test_the_keys_id_is_logged_and_never_the_key(
    client: httpx.AsyncClient, circuit: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    wrong = altered(circuit.key)
    await client.get(EVENTS, headers=circuit.headers)
    await client.get(EVENTS, headers=bearer(wrong))
    await client.get("/v1/auth/me", headers=circuit.headers)
    await client.get(EVENTS, headers=bearer(circuit.key + "x"))
    assert f"key={circuit.key_id}" in caplog.text
    assert f"matches id {circuit.key_id}" in caplog.text
    for key in (circuit.key, wrong):
        assert key not in caplog.text
        assert key[21:] not in caplog.text
        assert hashlib.sha256(key.encode()).hexdigest() not in caplog.text


@pytest.mark.parametrize("case", ["none", "blank", "no-scheme", "secret", "id", "junk"])
async def test_anything_but_a_live_key_is_a_401(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform, case: str
) -> None:
    unknown_id = "djt_" + "0" * 16 + circuit.key[20:]
    headers = {
        "none": {},
        "blank": bearer(""),
        "no-scheme": {"Authorization": circuit.key},
        "secret": bearer(altered(circuit.key)),
        "id": bearer(unknown_id),
        "junk": bearer(f"{circuit.key}\n"),
    }[case]
    res = await client.get(EVENTS, headers=headers)
    assert res.status_code == 401
    assert res.json() == UNAUTHORIZED
    # Not used, and nothing was decided.
    assert await db.fetchval("SELECT last_used_at FROM developer_keys") is None
    assert (
        await db.fetchval(
            "SELECT count(*) FROM identity_audit_events"
            " WHERE scope = 'deejaytools.platform.read'"
        )
        == 0
    )


async def test_a_session_and_the_workers_key_are_a_401_on_every_platform_route(
    client: httpx.AsyncClient, person: Any, worker_key: dict[str, str]
) -> None:
    admin = await person("ada", admin=True)
    for path in ("", "/e", "/e/divisions", "/e/sessions"):
        for headers in (admin.headers, worker_key):
            res = await client.get(f"{EVENTS}{path}", headers=headers)
            assert (res.status_code, res.json()) == (401, UNAUTHORIZED), path


async def test_a_developer_key_is_a_401_on_the_other_kinds_of_route(
    client: httpx.AsyncClient, circuit: Platform, worker_key: dict[str, str]
) -> None:
    """Scoped routes are the permission matrix's; these take no scope of a
    person's, or are the worker's."""
    for method, path in (
        ("GET", "/v1/auth/me"),
        ("POST", "/v1/auth/sync"),
        ("POST", "/v1/worker/drive-jobs/claim"),
    ):
        body = {"email": "cara@example.test"} if method == "POST" else None
        res = await client.request(method, path, headers=circuit.headers, json=body)
        assert (res.status_code, res.json()) == (401, UNAUTHORIZED), path


async def test_a_developer_key_is_nobody_on_a_public_route(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    await insert_floor_session(db, event_id=await insert_event(db))
    res = await client.get("/v1/sessions", headers=circuit.headers)
    assert res.status_code == 200
    # What only a signed-in caller gets.
    assert "has_active_checkin" not in res.json()["data"][0]


async def test_a_removed_key_stops_at_once_and_the_other_keeps_working(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    _, second = await make_key(circuit.id, "new server")
    assert (await client.get(EVENTS, headers=circuit.headers)).status_code == 200
    await db.execute("DELETE FROM developer_keys WHERE id = $1", circuit.key_id)
    assert (await client.get(EVENTS, headers=circuit.headers)).status_code == 401
    assert (await client.get(EVENTS, headers=bearer(second))).status_code == 200


async def test_a_deleted_accounts_keys_go_with_it(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    await db.execute("DELETE FROM users WHERE id = $1", circuit.id)
    assert await db.fetchval("SELECT count(*) FROM developer_keys") == 0
    assert (await client.get(EVENTS, headers=circuit.headers)).status_code == 401


async def test_a_suspended_platform_is_refused_and_audited(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    await db.execute(
        "UPDATE identity_principals SET status = 'suspended' WHERE id = $1",
        circuit.principal_id,
    )
    res = await client.get(EVENTS, headers=circuit.headers)
    assert res.status_code == 403
    audit = await db.fetchrow(
        "SELECT allowed, reason, principal_id FROM identity_audit_events"
        " WHERE scope = 'deejaytools.platform.read'"
    )
    assert tuple(audit) == (False, "principal_suspended", circuit.principal_id)


async def test_a_key_alone_makes_no_platform(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Any
) -> None:
    """An admin's own account: neither its roles nor a key gives a platform."""
    admin = await person("ada", admin=True)
    _, key = await make_key(admin.id)
    res = await client.get(EVENTS, headers=bearer(key))
    assert res.status_code == 403
    assert (
        await db.fetchval(
            "SELECT count(*) FROM identity_principals WHERE issuer = $1",
            DEVELOPER_KEY_ISSUER,
        )
        == 0
    )


async def test_a_database_that_fails_is_not_a_401(
    client: httpx.AsyncClient, circuit: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: Any) -> None:
        raise OSError("database down")

    monkeypatch.setattr(auth, "verify_developer_key", broken)
    res = await client.get(EVENTS, headers=circuit.headers)
    assert res.status_code == 500


async def test_a_key_is_verified_once_a_request(
    client: httpx.AsyncClient, circuit: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    verify = developer_keys.verify_developer_key

    async def counting(presented: Any, session: Any) -> Any:
        calls.append(presented.key_id)
        return await verify(presented, session)

    monkeypatch.setattr(auth, "verify_developer_key", counting)
    assert (await client.get(EVENTS, headers=circuit.headers)).status_code == 200
    assert calls == [circuit.key_id]


# --- last used --------------------------------------------------------------------


async def test_last_use_is_kept_to_the_hour(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    circuit: Platform,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hour = 500_000 * HOUR_MS

    async def used_at(now: int) -> tuple[int, str]:
        monkeypatch.setattr(developer_keys, "now_ms", lambda: now)
        res = await client.get(EVENTS, headers=circuit.headers)
        assert res.status_code == 200
        return tuple(await db.fetchrow("SELECT last_used_at, xmin FROM developer_keys"))

    first = await used_at(hour + 5)
    assert first[0] == hour
    # Again in the hour: the row is not written.
    assert await used_at(hour + HOUR_MS - 1) == first
    assert (await used_at(hour + HOUR_MS))[0] == hour + HOUR_MS


# --- the rate limit ---------------------------------------------------------------


async def test_a_platform_has_120_a_minute_across_its_keys(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Any, circuit: Platform
) -> None:
    assert PLATFORM_RATE_LIMIT == 120
    _, second = await make_key(circuit.id)
    assert (await client.get(EVENTS, headers=circuit.headers)).status_code == 200
    window = f"user {DEVELOPER_KEY_ISSUER} {circuit.id}"
    await db.execute(
        "UPDATE rate_limit_windows SET count = 119, window_start = $2 WHERE key = $1",
        window,
        time.time(),
    )
    assert (await client.get(EVENTS, headers=bearer(second))).status_code == 200
    for headers in (circuit.headers, bearer(second)):
        res = await client.get(EVENTS, headers=headers)
        assert res.status_code == 429
        assert res.json()["error"]["code"] == "too_many_requests"
        assert 1 <= int(res.headers["retry-after"]) <= 60
    # Neither the person whose account it is nor another platform shares it.
    owner = bearer(STAND_IN_CLERK.token(circuit.id))
    assert (await client.get("/v1/auth/me", headers=owner)).status_code == 200
    other = await platform(db, await person("olga"))
    assert (await client.get(EVENTS, headers=other.headers)).status_code == 200


async def test_a_key_that_does_not_verify_counts_against_the_address(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    address = {"x-forwarded-for": "198.51.100.7"}
    for key in (altered(circuit.key), "junk"):
        await client.get(EVENTS, headers={**address, **bearer(key)})
    windows = dict(await db.fetch("SELECT key, count FROM rate_limit_windows"))
    assert windows["address 198.51.100.7"] == 2
    assert not [k for k in windows if DEVELOPER_KEY_ISSUER in k]


# --- what is read -----------------------------------------------------------------


async def test_events(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Any, circuit: Platform
) -> None:
    maker = await person("mona")
    old = await insert_event(db, name="Old", start_date="2020-05-01")
    await db.execute("UPDATE events SET end_date = '2020-05-03' WHERE id = $1", old)
    new = await insert_event(
        db, name="New", start_date="2099-11-01", end_date="2099-11-03"
    )
    await db.execute(
        "UPDATE events SET created_by = $2, series = 'The Open' WHERE id = $1",
        new,
        maker.id,
    )
    res = await client.get(EVENTS, headers=circuit.headers)
    assert res.status_code == 200, res.text
    expected = {
        "id": new,
        "name": "New",
        "start_date": "2099-11-01",
        "end_date": "2099-11-03",
        "timezone": "America/Chicago",
        "season_year": "2100",
        "series": "The Open",
        "status": "upcoming",
    }
    listed = res.json()["data"]
    assert [e["id"] for e in listed] == [new, old]
    assert listed[0] == expected
    assert (listed[1]["status"], listed[1]["series"]) == ("completed", None)
    one = await client.get(f"{EVENTS}/{new}", headers=circuit.headers)
    assert one.json()["data"] == expected


async def test_divisions(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Any, circuit: Platform
) -> None:
    admin = await person("ada", admin=True)
    event_id = await insert_event(db)
    res = await client.put(
        f"/v1/events/{event_id}/divisions",
        json={"shared": ["Classic"], "own": ["Glow"]},
        headers=admin.headers,
    )
    assert res.status_code == 200, res.text
    res = await client.get(f"{EVENTS}/{event_id}/divisions", headers=circuit.headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"groups": [["Classic"], ["Glow"], ["Other"]]}


async def test_sessions_carry_nothing_about_a_person(
    client: httpx.AsyncClient, db: asyncpg.Connection, circuit: Platform
) -> None:
    event_id = await insert_event(db)
    now = int(time.time() * 1000)
    later = await insert_floor_session(
        db,
        event_id=event_id,
        status="cancelled",
        starts_at=now + 60_000,
        divisions=(),
    )
    first = await insert_floor_session(
        db,
        event_id=event_id,
        checkin_opens_at=now - 2 * HOUR_MS,
        starts_at=now - HOUR_MS,
        ends_at=now + HOUR_MS,
        divisions=(
            ("Showcase", "priority", 1),
            ("Novice", "not_eligible", 0),
            ("Classic", "standard", 0),
        ),
    )
    await insert_floor_session(db, event_id=await insert_event(db, name="Elsewhere"))
    pair = await dancer_pair(db)
    await insert_entry(
        db,
        session_id=first,
        queue_type="priority",
        position=1,
        song_id=pair["song_id"],
        submitted_by=pair["user_id"],
        pair_id=pair["pair_id"],
        division="Classic",
    )
    res = await client.get(f"{EVENTS}/{event_id}/sessions", headers=circuit.headers)
    assert res.status_code == 200, res.text
    listed = res.json()["data"]
    assert [(s["id"], s["status"]) for s in listed] == [
        (first, "in_progress"),
        (later, "cancelled"),
    ]
    assert listed[0] == {
        "id": first,
        "name": "Floor",
        "date": None,
        "checkin_opens_at": now - 2 * HOUR_MS,
        "floor_trial_starts_at": now - HOUR_MS,
        "floor_trial_ends_at": now + HOUR_MS,
        "status": "in_progress",
        "divisions": ["Showcase", "Classic"],
    }
    assert listed[1]["divisions"] == []


@pytest.mark.parametrize("suffix", ["", "/divisions", "/sessions"])
async def test_an_unknown_event_is_a_404(
    client: httpx.AsyncClient, circuit: Platform, suffix: str
) -> None:
    res = await client.get(f"{EVENTS}/nope{suffix}", headers=circuit.headers)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
