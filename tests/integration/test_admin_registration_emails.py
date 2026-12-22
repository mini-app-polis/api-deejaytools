"""POST /v1/admin/events/:id/registrations/reminder-emails, and what
songs-on-file says about who can be emailed. Brevo is mocked throughout."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from typing import Any

import asyncpg
import httpx
import pytest
import respx

from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.routers.admin_registration_songs import REMIND_AGAIN_MS

from .content_helpers import insert_event, insert_song
from .test_admin_registration_songs import _import, _named, _partner, _submit, _url

BREVO = "https://api.brevo.com/v3/smtp/email"
SITE = "http://localhost:5173"


@pytest.fixture
def brevo(monkeypatch: pytest.MonkeyPatch) -> Iterator[respx.Route]:
    """Email set up, and Brevo mocked: nothing else is reachable."""
    settings = get_settings()
    monkeypatch.setattr(settings, "BREVO_API_KEY", "key")
    monkeypatch.setattr(settings, "FEEDBACK_FROM_EMAIL", "from@example.test")
    monkeypatch.setattr(settings, "FEEDBACK_TO_EMAIL", "owner@example.test")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router.post(BREVO).mock(return_value=httpx.Response(201, json={}))


async def _on_file(
    db: asyncpg.Connection, person: Any, name: tuple[str, str], partner: tuple[str, str]
) -> str:
    """``person``, named ``name``, with a Classic song with ``partner``."""
    await _named(db, person.id, *name)
    partner_id = await _partner(db, person.id, *partner)
    return await insert_song(db, person.id, partner_id=partner_id, division="Classic")


def _entry(dancer_1: str, dancer_2: str, division: str = "Classic") -> dict[str, str]:
    return {"division": division, "dancer_1": dancer_1, "dancer_2": dancer_2}


async def _on_list(
    client: httpx.AsyncClient, admin: Any, event: str
) -> dict[str, dict[str, Any]]:
    res = await client.get(_url(event), headers=admin.headers)
    assert res.status_code == 200, res.text
    return {r["registration_id"]: r for r in res.json()["data"]}


async def _send(
    client: httpx.AsyncClient, admin: Any, event: str, ids: list[str]
) -> httpx.Response:
    return await client.post(
        f"/v1/admin/events/{event}/registrations/reminder-emails",
        json={"registration_ids": ids},
        headers={**admin.headers, "Origin": SITE},
    )


async def _email_of(db: asyncpg.Connection, person: Any) -> str:
    return str(await db.fetchval("SELECT email FROM users WHERE id = $1", person.id))


async def test_admin_only_and_the_event_must_exist(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    event = await insert_event(db)
    alice, admin = await person("alice"), await person("admin", admin=True)
    assert (await _send(client, alice, event, ["x"])).status_code == 403
    assert (await _send(client, admin, "nope", ["x"])).status_code == 404
    assert (await _send(client, admin, event, [])).status_code == 400


async def test_each_person_is_emailed_once_about_all_their_entries(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    brevo: respx.Route,
) -> None:
    admin = await person("admin", admin=True)
    ada, cy = await person("ada"), await person("cy")
    await _on_file(db, ada, ("Ada", "Lovelace"), ("Bob", "Jones"))
    await _on_file(db, cy, ("Cy", "Dee"), ("Eve", "Eff"))
    event = await insert_event(db, name="The Open")
    rows = await _import(
        client,
        admin,
        event,
        [
            _entry("Ada Lovelace", "Bob Jones", "Classic (NASDE)"),
            _entry("Ada Lovelace", "Bob Jones", "Showcase"),
            _entry("Cy Dee", "Eve Eff"),
            _entry("Gina White", "Hank Green"),
        ],
    )
    before = await _on_list(client, admin, event)
    assert before[rows[0]["id"]]["recipient"] == {
        "name": "Ada Lovelace",
        "email": await _email_of(db, ada),
    }
    assert before[rows[0]["id"]]["reminded_at"] is None
    assert before[rows[0]["id"]]["reminder_due"] is True

    started = now_ms()
    # The last entry has nothing on file, so it is not emailed about.
    res = await _send(client, admin, event, [r["id"] for r in rows])
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"emailed": 2, "entries": 3}

    assert brevo.call_count == 1
    sent = json.loads(brevo.calls.last.request.content)
    assert sent["sender"]["email"] == "from@example.test"
    assert "The Open" in sent["subject"]
    # Nobody is addressed together with anyone else.
    emails = {v["to"][0]["email"]: v["textContent"] for v in sent["messageVersions"]}
    assert all(len(v["to"]) == 1 for v in sent["messageVersions"])
    # Not production: Brevo delivers nothing, and the owner is not copied.
    assert sent["headers"] == {"X-Sib-Sandbox": "drop"}
    assert all("bcc" not in v for v in sent["messageVersions"])
    assert set(emails) == {await _email_of(db, ada), await _email_of(db, cy)}
    adas = emails[await _email_of(db, ada)]
    for said in (
        "Hi Ada,",
        "The Open",
        "- Classic (NASDE): Ada Lovelace & Bob Jones\n"
        "  Your song: Ada Lovelace & Bob Jones - Classic",
        "- Showcase: Ada Lovelace & Bob Jones",
        f"{SITE}/event-submissions/{event}",
    ):
        assert said in adas
    assert "Cy Dee" not in adas

    after = await _on_list(client, admin, event)
    for row in rows[:3]:
        assert after[row["id"]]["reminded_at"] >= started
        assert after[row["id"]]["reminder_due"] is False


async def test_production_delivers_and_copies_the_owner(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    brevo: respx.Route,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, ada = await person("admin", admin=True), await person("ada")
    await _on_file(db, ada, ("Ada", "Lovelace"), ("Bob", "Jones"))
    event = await insert_event(db)
    [row] = await _import(client, admin, event, [_entry("Ada Lovelace", "Bob Jones")])
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    res = await _send(client, admin, event, [row["id"]])
    assert res.json()["data"] == {"emailed": 1, "entries": 1}
    sent = json.loads(brevo.calls.last.request.content)
    assert "headers" not in sent
    [version] = sent["messageVersions"]
    assert version["bcc"] == [{"email": "owner@example.test"}]


async def test_only_the_confirmed_entries_with_no_music_in_are_emailed_about(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    brevo: respx.Route,
) -> None:
    admin = await person("admin", admin=True)
    ada, cy = await person("ada"), await person("cy")
    song = await _on_file(db, ada, ("Ada", "Lovelace"), ("Bob", "Jones"))
    await _on_file(db, cy, ("Cy", "Dee"), ("Eve", "Eff"))
    event = await insert_event(db)
    adas, cys = await _import(
        client,
        admin,
        event,
        [_entry("Ada Lovelace", "Bob Jones"), _entry("Cy Dee", "Eve Eff")],
    )
    # Ada submitted hers after the admin opened the list; Cy was not confirmed.
    await _submit(db, event, song, ada.id)
    res = await _send(client, admin, event, [adas["id"]])
    assert res.json()["data"] == {"emailed": 0, "entries": 0}
    assert brevo.call_count == 0
    assert (await _on_list(client, admin, event))[cys["id"]]["reminded_at"] is None


async def test_nobody_is_emailed_twice_in_a_day(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    brevo: respx.Route,
) -> None:
    admin, ada = await person("admin", admin=True), await person("ada")
    await _on_file(db, ada, ("Ada", "Lovelace"), ("Bob", "Jones"))
    event = await insert_event(db)
    entry = _entry("Ada Lovelace", "Bob Jones")
    [row] = await _import(client, admin, event, [entry])

    # A double click: the two arrive together.
    both = await asyncio.gather(
        *(_send(client, admin, event, [row["id"]]) for _ in range(2))
    )
    assert sorted(r.json()["data"]["emailed"] for r in both) == [0, 1]
    assert brevo.call_count == 1

    # The date survives a re-import, and a day later another can go.
    [again] = await _import(client, admin, event, [entry])
    assert again["id"] == row["id"]
    assert (await _on_list(client, admin, event))[row["id"]]["reminder_due"] is False
    await db.execute(
        "UPDATE event_registrations SET reminded_at = $1", now_ms() - REMIND_AGAIN_MS
    )
    res = await _send(client, admin, event, [row["id"]])
    assert res.json()["data"] == {"emailed": 1, "entries": 1}


async def test_when_brevo_refuses_nobody_is_marked_and_it_can_be_sent_again(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    brevo: respx.Route,
) -> None:
    admin, ada = await person("admin", admin=True), await person("ada")
    await _on_file(db, ada, ("Ada", "Lovelace"), ("Bob", "Jones"))
    event = await insert_event(db)
    [row] = await _import(client, admin, event, [_entry("Ada Lovelace", "Bob Jones")])
    brevo.mock(return_value=httpx.Response(400, json={"code": "invalid_parameter"}))
    res = await _send(client, admin, event, [row["id"]])
    assert res.status_code == 502
    assert (await _on_list(client, admin, event))[row["id"]]["reminder_due"] is True

    brevo.mock(return_value=httpx.Response(201, json={}))
    res = await _send(client, admin, event, [row["id"]])
    assert res.json()["data"] == {"emailed": 1, "entries": 1}


async def test_email_not_set_up_and_an_account_with_no_email(
    client: httpx.AsyncClient,
    person: Callable[..., Any],
    db: asyncpg.Connection,
    brevo: respx.Route,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, ada = await person("admin", admin=True), await person("ada")
    await _on_file(db, ada, ("Ada", "Lovelace"), ("Bob", "Jones"))
    event = await insert_event(db)
    [row] = await _import(client, admin, event, [_entry("Ada Lovelace", "Bob Jones")])
    monkeypatch.setattr(get_settings(), "BREVO_API_KEY", None)
    assert (await _send(client, admin, event, [row["id"]])).status_code == 409

    await db.execute("UPDATE users SET email = '' WHERE id = $1", ada.id)
    found = (await _on_list(client, admin, event))[row["id"]]
    assert (found["recipient"], found["reminder_due"]) == (None, False)
    res = await _send(client, admin, event, [row["id"]])
    assert res.json()["data"] == {"emailed": 0, "entries": 0}
    assert brevo.call_count == 0
