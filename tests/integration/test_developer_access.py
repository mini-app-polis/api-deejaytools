"""``/v1/developer-access`` and its admin routes: asking, deciding, and an
account's own keys (ADR-0021)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import httpx
import pytest
from mini_app_polis import discord

from api_deejaytools.config import get_settings
from api_deejaytools.developer_keys import DEVELOPER_KEY_ISSUER

from .conftest import bearer
from .platform_helpers import make_key, platform
from .test_notifications import Posts, discord_posts  # noqa: F401 - fixture

ACCESS = "/v1/developer-access"
KEYS = f"{ACCESS}/keys"
ADMIN = "/v1/admin/developer-access"
EVENTS = "/v1/platform/events"
ASKED = {
    "platform_name": "Circuit",
    "platform_url": "https://circuit.example",
    "purpose": "Shows event dates",
}


@pytest.fixture
async def admin(person: Callable[..., Any]) -> Any:
    return await person("ada", admin=True)


@pytest.fixture
async def owner(person: Callable[..., Any]) -> Any:
    return await person("cara")


async def ask(client: httpx.AsyncClient, who: Any, **changes: Any) -> httpx.Response:
    return await client.post(ACCESS, headers=who.headers, json={**ASKED, **changes})


async def decide(
    client: httpx.AsyncClient, admin: Any, who: Any, what: str
) -> httpx.Response:
    return await client.post(f"{ADMIN}/{who.id}/{what}", headers=admin.headers)


@pytest.fixture
async def approved(client: httpx.AsyncClient, admin: Any, owner: Any) -> Any:
    assert (await ask(client, owner)).status_code == 201
    assert (await decide(client, admin, owner, "approve")).status_code == 200
    return owner


async def new_key(
    client: httpx.AsyncClient, who: Any, label: str = "server"
) -> dict[str, Any]:
    res = await client.post(KEYS, headers=who.headers, json={"label": label})
    assert res.status_code == 201, res.text
    data: dict[str, Any] = res.json()["data"]
    return data


async def roles(db: asyncpg.Connection, user_id: str) -> dict[str, tuple[str, set]]:
    """The account's principals: ``person`` and ``platform``, each its status
    and roles."""
    rows = await db.fetch(
        "SELECT p.issuer, p.status, array_remove(array_agg(r.role_name), NULL) AS roles"
        " FROM identity_principals p"
        " LEFT JOIN identity_principal_roles r ON r.principal_id = p.id"
        " WHERE p.subject = $1 GROUP BY p.id",
        user_id,
    )
    return {
        "platform" if r["issuer"] == DEVELOPER_KEY_ISSUER else "person": (
            r["status"],
            set(r["roles"]),
        )
        for r in rows
    }


# --- asking -----------------------------------------------------------------------


async def test_a_person_asks_and_sees_where_it_stands(
    client: httpx.AsyncClient, db: asyncpg.Connection, owner: Any, person: Any
) -> None:
    res = await client.get(ACCESS, headers=owner.headers)
    assert (res.status_code, res.json()["data"]) == (200, None)
    res = await ask(client, owner, platform_name="  Circuit ")
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data == {
        **ASKED,
        "status": "requested",
        "requested_at": data["requested_at"],
        "decided_at": None,
    }
    res = await client.get(ACCESS, headers=owner.headers)
    assert res.json()["data"] == data
    # Another person sees their own, not this one.
    other = await person("olga")
    assert (await client.get(ACCESS, headers=other.headers)).json()["data"] is None
    # Asking gives nothing.
    assert await roles(db, owner.id) == {"person": ("active", {"deejaytools-dancer"})}
    assert (await client.get(KEYS, headers=owner.headers)).status_code == 403


@pytest.mark.parametrize(
    "changes",
    [
        {"platform_name": "  "},
        {"platform_name": "x" * 101},
        {"purpose": ""},
        {"purpose": "x" * 1001},
        {"platform_url": ""},
        {"platform_url": "circuit.example"},
        {"platform_url": "javascript:alert(1)"},
        {"platform_url": "ftp://circuit.example"},
        {"platform_url": "https://"},
        {"platform_url": "https://user:pw@circuit.example"},
        {"platform_url": "https://circuit.example:port"},
        {"platform_url": "https://circuit.example/a b"},
        {"platform_url": "https://circuit.example/\nx"},
        {"platform_url": "https://circuit.example/<x>"},
        {"platform_url": "https://[circuit"},
        {"platform_url": "https://circuit.example/" + "x" * 500},
        {"platform_url": None},
    ],
)
async def test_a_bad_request_for_access_is_refused(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    owner: Any,
    changes: dict[str, Any],
) -> None:
    res = await ask(client, owner, **changes)
    assert res.status_code == 400, res.text
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert await db.fetchval("SELECT count(*) FROM developer_access") == 0


async def test_one_request_is_one_message_to_the_owner(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    admin: Any,
    owner: Any,
    discord_posts: Posts,  # noqa: F811
) -> None:
    """Sent several times at once, then again: one is taken, the rest are 409."""
    answers = await asyncio.gather(*(ask(client, owner) for _ in range(4)))
    assert sorted(r.status_code for r in answers) == [201, 409, 409, 409]
    assert (await ask(client, owner)).status_code == 409
    (post,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert post["title"] == "developer access asked for"
    assert post["description"].split("\n") == [
        "Platform: Circuit",
        "Address: https://circuit.example",
        "For: Shows event dates",
        "Asked by: Cara",
    ]
    assert "@" not in json.dumps(post)
    # Neither the request, the decision nor a key is in the change feed.
    assert (await decide(client, admin, owner, "approve")).status_code == 200
    made = await new_key(client, owner)
    await client.delete(f"{KEYS}/{made['id']}", headers=owner.headers)
    assert await db.fetchval("SELECT count(*) FROM activity_feed") == 0
    assert (await ask(client, owner)).status_code == 409
    assert len(await discord_posts.channel(discord.CHANNEL_ERRORS)) == 1
    assert made["key"] not in json.dumps(discord_posts.sent)


async def test_outside_production_the_owner_is_not_told(
    client: httpx.AsyncClient,
    owner: Any,
    discord_posts: Posts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live suites ask on development each time they run."""
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "development")
    monkeypatch.setenv("ENVIRONMENT", "development")
    assert (await ask(client, owner)).status_code == 201
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    assert discord_posts.sent == []


async def test_what_a_person_types_cannot_ping_or_format_the_message(
    client: httpx.AsyncClient,
    owner: Any,
    discord_posts: Posts,  # noqa: F811
) -> None:
    res = await ask(
        client,
        owner,
        platform_name="@everyone **C**\n# Big",
        purpose="line\n# heading\n- item\n[click](https://evil.example) <@123> `x`",
    )
    assert res.status_code == 201, res.text
    (post,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    platform_line, _, purpose, _ = post["description"].split("\n")
    assert platform_line == r"Platform: @everyone \*\*C\*\* # Big"
    assert purpose == (
        r"For: line # heading - item \[click\](https://evil.example) <@123\> \`x\`"
    )
    (sent,) = discord_posts.sent
    assert sent["json"]["allowed_mentions"] == {"parse": []}


# --- deciding ---------------------------------------------------------------------


async def test_an_admin_lists_and_approves(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    admin: Any,
    owner: Any,
    person: Any,
) -> None:
    declined = await person("dora")
    await ask(client, declined, platform_name="Other")
    await decide(client, admin, declined, "decline")
    await ask(client, owner)
    res = await client.get(ADMIN, headers=admin.headers)
    assert res.status_code == 200, res.text
    first, second = res.json()["data"]
    assert (second["user_id"], second["status"]) == (declined.id, "declined")
    assert first == {
        **ASKED,
        "status": "requested",
        "requested_at": first["requested_at"],
        "decided_at": None,
        "user_id": owner.id,
        "email": f"cara.{owner.id}@example.test",
        "first_name": "Cara",
        "last_name": None,
        "key_count": 0,
        "last_used_at": None,
    }

    res = await decide(client, admin, owner, "approve")
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "approved"
    assert res.json()["data"]["decided_at"] is not None
    assert await roles(db, owner.id) == {
        "person": ("active", {"deejaytools-dancer", "deejaytools-developer"}),
        "platform": ("active", {"deejaytools-platform"}),
    }
    row = await db.fetchrow(
        "SELECT p.kind, p.display_name, p.email, i.enabled, i.jwks_url"
        " FROM identity_principals p JOIN identity_issuers i USING (issuer)"
        " WHERE p.issuer = $1",
        DEVELOPER_KEY_ISSUER,
    )
    assert tuple(row) == ("machine", "Circuit", None, True, None)
    assert (
        await db.fetchval(
            "SELECT decided_by FROM developer_access WHERE user_id = $1", owner.id
        )
        == admin.id
    )


async def test_an_approval_that_fails_part_way_gives_nothing(
    client: httpx.AsyncClient, db: asyncpg.Connection, admin: Any, owner: Any
) -> None:
    await ask(client, owner)
    # The platform's role is the last thing written.
    await db.execute(
        "CREATE FUNCTION no_platform() RETURNS trigger AS $$ BEGIN"
        " IF NEW.role_name = 'deejaytools-platform' THEN RAISE 'no'; END IF;"
        " RETURN NEW; END $$ LANGUAGE plpgsql;"
        "CREATE TRIGGER no_platform BEFORE INSERT ON identity_principal_roles"
        " FOR EACH ROW EXECUTE FUNCTION no_platform()"
    )
    try:
        assert (await decide(client, admin, owner, "approve")).status_code == 500
    finally:
        await db.execute("DROP FUNCTION no_platform() CASCADE")
    assert await roles(db, owner.id) == {"person": ("active", {"deejaytools-dancer"})}
    assert await db.fetchval("SELECT status FROM developer_access") == "requested"
    assert (await decide(client, admin, owner, "approve")).status_code == 200


async def test_a_decision_is_made_once_and_only_from_the_right_state(
    client: httpx.AsyncClient, admin: Any, owner: Any
) -> None:
    for what in ("approve", "decline", "withdraw"):
        assert (await decide(client, admin, owner, what)).status_code == 404
    await ask(client, owner)
    assert (await decide(client, admin, owner, "withdraw")).status_code == 409
    both = await asyncio.gather(
        decide(client, admin, owner, "approve"), decide(client, admin, owner, "decline")
    )
    assert sorted(r.status_code for r in both) == [200, 409]


async def test_a_declined_person_gets_nothing_and_may_ask_again(
    client: httpx.AsyncClient, db: asyncpg.Connection, admin: Any, owner: Any
) -> None:
    await ask(client, owner)
    assert (await decide(client, admin, owner, "decline")).status_code == 200
    assert await roles(db, owner.id) == {"person": ("active", {"deejaytools-dancer"})}
    assert (await decide(client, admin, owner, "approve")).status_code == 409
    res = await ask(client, owner, purpose="Better said")
    assert res.status_code == 201
    data = res.json()["data"]
    assert (data["purpose"], data["status"], data["decided_at"]) == (
        "Better said",
        "requested",
        None,
    )


async def test_a_person_cannot_decide_or_list(
    client: httpx.AsyncClient, approved: Any
) -> None:
    """An approved developer too: neither their role nor a key of theirs."""
    key = (await new_key(client, approved))["key"]
    for headers, status in ((approved.headers, 403), (bearer(key), 401)):
        assert (await client.get(ADMIN, headers=headers)).status_code == status
        for what in ("approve", "decline", "withdraw"):
            res = await client.post(f"{ADMIN}/{approved.id}/{what}", headers=headers)
            assert res.status_code == status, what


# --- an account's keys ------------------------------------------------------------


async def test_a_key_is_shown_once_and_reads_events(
    client: httpx.AsyncClient, admin: Any, approved: Any
) -> None:
    res = await client.post(KEYS, headers=approved.headers, json={"label": " server "})
    assert res.status_code == 201, res.text
    assert res.headers["cache-control"] == "private, no-store"
    made = res.json()["data"]
    key = made.pop("key")
    assert made["label"] == "server"
    assert made["last_used_at"] is None
    assert (await client.get(EVENTS, headers=bearer(key))).status_code == 200

    listed = await client.get(KEYS, headers=approved.headers)
    (row,) = listed.json()["data"]
    assert row["last_used_at"] is not None
    assert row == {**made, "last_used_at": row["last_used_at"]}
    seen_by_admin = await client.get(ADMIN, headers=admin.headers)
    (account,) = seen_by_admin.json()["data"]
    assert (account["key_count"], account["last_used_at"]) == (1, row["last_used_at"])
    for text in (listed.text, seen_by_admin.text):
        assert key.split("_", 2)[2] not in text
        assert hashlib.sha256(key.encode()).hexdigest() not in text


async def test_at_most_two_keys_even_when_asked_for_at_once(
    client: httpx.AsyncClient, db: asyncpg.Connection, approved: Any
) -> None:
    answers = await asyncio.gather(
        *(
            client.post(KEYS, headers=approved.headers, json={"label": f"k{i}"})
            for i in range(5)
        )
    )
    assert sorted(r.status_code for r in answers) == [201, 201, 409, 409, 409]
    assert await db.fetchval("SELECT count(*) FROM developer_keys") == 2
    # Replaced by removing one and making another.
    first = next(r.json()["data"] for r in answers if r.status_code == 201)
    res = await client.delete(f"{KEYS}/{first['id']}", headers=approved.headers)
    assert res.status_code == 204
    assert (await client.get(EVENTS, headers=bearer(first["key"]))).status_code == 401
    await new_key(client, approved)


@pytest.mark.parametrize("body", [{}, {"label": " "}, {"label": "x" * 101}])
async def test_a_key_needs_a_label(
    client: httpx.AsyncClient, approved: Any, body: dict[str, Any]
) -> None:
    res = await client.post(KEYS, headers=approved.headers, json=body)
    assert res.status_code == 400


async def test_an_account_sees_and_removes_only_its_own_keys(
    client: httpx.AsyncClient, admin: Any, approved: Any, person: Any
) -> None:
    other = await person("olga")
    await ask(client, other)
    await decide(client, admin, other, "approve")
    theirs = await new_key(client, approved)
    res = await client.get(KEYS, headers=other.headers)
    assert res.json()["data"] == []
    for id_ in (theirs["id"], "nope"):
        res = await client.delete(f"{KEYS}/{id_}", headers=other.headers)
        assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    assert (await client.get(EVENTS, headers=bearer(theirs["key"]))).status_code == 200


async def test_a_developer_key_can_never_manage_keys(
    client: httpx.AsyncClient, db: asyncpg.Connection, approved: Any
) -> None:
    made = await new_key(client, approved)
    headers = bearer(made["key"])
    for method, path in (
        ("GET", ACCESS),
        ("POST", ACCESS),
        ("GET", KEYS),
        ("POST", KEYS),
        ("DELETE", f"{KEYS}/{made['id']}"),
    ):
        res = await client.request(method, path, headers=headers)
        assert res.status_code == 401, (method, path)
    assert await db.fetchval("SELECT count(*) FROM developer_keys") == 1


async def test_without_the_scope_there_are_no_keys(
    client: httpx.AsyncClient, admin: Any, owner: Any
) -> None:
    """An admin has none either, unless approved like anyone else."""
    for who in (owner, admin):
        for method, path in (("GET", KEYS), ("POST", KEYS), ("DELETE", f"{KEYS}/x")):
            res = await client.request(
                method, path, headers=who.headers, json={"label": "k"}
            )
            assert res.status_code == 403, (method, path)


async def test_the_role_without_an_approval_makes_no_key(
    client: httpx.AsyncClient, db: asyncpg.Connection, owner: Any
) -> None:
    await db.execute(
        "INSERT INTO identity_principal_roles (principal_id, role_name)"
        " SELECT id, 'deejaytools-developer' FROM identity_principals WHERE subject = $1",
        owner.id,
    )
    res = await client.post(KEYS, headers=owner.headers, json={"label": "k"})
    assert res.status_code == 403


async def test_a_key_is_never_logged(
    client: httpx.AsyncClient,
    admin: Any,
    approved: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    made = await new_key(client, approved)
    await client.get(KEYS, headers=approved.headers)
    await client.delete(f"{KEYS}/{made['id']}", headers=approved.headers)
    await decide(client, admin, approved, "withdraw")
    assert f"key={made['id']}" in caplog.text
    assert made["key"].split("_", 2)[2] not in caplog.text
    assert hashlib.sha256(made["key"].encode()).hexdigest() not in caplog.text


# --- ending access ----------------------------------------------------------------


async def _withdraw(client: Any, db: Any, admin: Any, who: Any) -> None:
    res = await decide(client, admin, who, "withdraw")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["status"], data["key_count"]) == ("withdrawn", 0)


async def _delete_account(client: Any, db: Any, admin: Any, who: Any) -> None:
    await db.execute("DELETE FROM users WHERE id = $1", who.id)


@pytest.mark.parametrize("end", [_withdraw, _delete_account])
async def test_ending_access_ends_every_key_the_role_and_the_platform(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    admin: Any,
    approved: Any,
    person: Any,
    end: Callable[..., Awaitable[None]],
) -> None:
    other = await platform(db, await person("olga"))
    keys = [(await new_key(client, approved, label))["key"] for label in ("a", "b")]
    await end(client, db, admin, approved)
    for key in keys:
        assert (await client.get(EVENTS, headers=bearer(key))).status_code == 401
    assert await roles(db, approved.id) == {
        "person": ("active", {"deejaytools-dancer"}),
        "platform": ("suspended", {"deejaytools-platform"}),
    }
    assert (await client.get(KEYS, headers=approved.headers)).status_code == 403
    # Another account's platform is left alone.
    assert (await client.get(EVENTS, headers=other.headers)).status_code == 200


async def test_the_rest_of_the_account_stays_and_access_can_be_given_again(
    client: httpx.AsyncClient, db: asyncpg.Connection, admin: Any, approved: Any
) -> None:
    old = await new_key(client, approved)
    assert (await decide(client, admin, approved, "withdraw")).status_code == 200
    assert (await decide(client, admin, approved, "withdraw")).status_code == 409
    me = await client.get("/v1/auth/me", headers=approved.headers)
    assert me.status_code == 200
    res = await ask(client, approved, platform_name="Circuit 2")
    assert res.status_code == 201, res.text
    assert (await decide(client, admin, approved, "approve")).status_code == 200
    assert await roles(db, approved.id) == {
        "person": ("active", {"deejaytools-dancer", "deejaytools-developer"}),
        "platform": ("active", {"deejaytools-platform"}),
    }
    assert (
        await db.fetchval(
            "SELECT display_name FROM identity_principals WHERE issuer = $1",
            DEVELOPER_KEY_ISSUER,
        )
        == "Circuit 2"
    )
    new = await new_key(client, approved)
    assert (await client.get(EVENTS, headers=bearer(new["key"]))).status_code == 200
    assert (await client.get(EVENTS, headers=bearer(old["key"]))).status_code == 401


async def test_a_key_cannot_be_made_while_access_is_withdrawn(
    client: httpx.AsyncClient, db: asyncpg.Connection, approved: Any
) -> None:
    """The request passed its guard, then waited on the withdrawal's lock."""
    async with db.transaction():
        await db.execute(
            "UPDATE developer_access SET status = 'withdrawn' WHERE user_id = $1",
            approved.id,
        )
        waiting = asyncio.create_task(
            client.post(KEYS, headers=approved.headers, json={"label": "late"})
        )
        await asyncio.sleep(0.3)
        assert not waiting.done()
    assert (await waiting).status_code == 403
    assert await db.fetchval("SELECT count(*) FROM developer_keys") == 0


async def test_deleting_an_account_that_never_asked_changes_nothing_else(
    db: asyncpg.Connection, owner: Any, person: Any
) -> None:
    other = await person("olga")
    await make_key(other.id)
    await db.execute("DELETE FROM users WHERE id = $1", owner.id)
    assert await roles(db, owner.id) == {"person": ("active", {"deejaytools-dancer"})}
    assert await db.fetchval("SELECT count(*) FROM developer_keys") == 1
