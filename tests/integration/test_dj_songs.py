"""/v1/events/:id/dj-songs: DJ song lists (ADR-0016)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
import httpx

EVENT = {"name": "Fling", "start_date": "2026-06-01", "end_date": "2026-06-02"}

VDJ_M3U = (
    "#EXTVDJ:<artist>Juno Park</artist><title>Neon Harbor</title>\n/m/neon.mp3\n"
    "#EXTVDJ:<artist>---</artist><title>---SILENCE---</title>\n/m/s.mp3\n"
    "#EXTVDJ:<artist>Blake Hart</artist><title>Danger</title><remix>Radio Edit</remix>\n/m/danger.mp3\n"
)


async def _event(client: httpx.AsyncClient, admin: Any, name: str = "Fling") -> str:
    res = await client.post(
        "/v1/events", json={**EVENT, "name": name}, headers=admin.headers
    )
    assert res.status_code == 201, res.text
    event_id: str = res.json()["data"]["id"]
    return event_id


async def _grant(
    client: httpx.AsyncClient, admin: Any, event_id: str, user_id: str, role: str
) -> None:
    res = await client.put(
        f"/v1/events/{event_id}/staff/{user_id}/{role}", headers=admin.headers
    )
    assert res.status_code == 200, res.text


def _url(event_id: str, rest: str = "") -> str:
    return f"/v1/events/{event_id}/dj-songs{rest}"


async def _import(
    client: httpx.AsyncClient,
    caller: Any,
    event_id: str,
    entries: list[dict[str, str]],
    division: str = "Novice JnJ",
    **extra: Any,
) -> httpx.Response:
    return await client.put(
        _url(event_id, "/import"),
        json={"division": division, "entries": entries, **extra},
        headers=caller.headers,
    )


async def _setup(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> tuple[Any, Any, Any, Any, str]:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    other = await person("other")
    manager = await person("manager")
    event = await _event(client, admin)
    await _grant(client, admin, event, dj.id, "dj")
    await _grant(client, admin, event, other.id, "dj")
    await _grant(client, admin, event, manager.id, "event-manager")
    return admin, dj, other, manager, event


async def test_parse_reads_a_list_and_saves_nothing(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    res = await client.post(
        _url(event, "/parse"),
        json={"text": VDJ_M3U, "filename": "plan.m3u"},
        headers=dj.headers,
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["format"] == "vdj_m3u"
    assert data["skipped"] == 1
    assert [
        (e["title"], e["artist"], e["remix"], e["path"]) for e in data["entries"]
    ] == [
        ("Neon Harbor", "Juno Park", "", "/m/neon.mp3"),
        ("Danger", "Blake Hart", "Radio Edit", "/m/danger.mp3"),
    ]
    res = await client.post(
        _url(event, "/parse"),
        json={"text": "Juno Park - Neon Harbor\njust words", "format": "text"},
        headers=dj.headers,
    )
    assert res.json()["data"]["unreadable"][0]["line"] == 2
    res = await client.post(
        _url(event, "/parse"), json={"text": "x", "format": "xml"}, headers=dj.headers
    )
    assert res.status_code == 400
    assert await db.fetchval("SELECT count(*) FROM dj_song_entries") == 0


async def test_import_then_reimport_reconciles(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    first = [
        {
            "title": "Neon Harbor",
            "artist": "Juno Park",
            "path": "/m/neon.mp3",
            "raw": "neon 1",
        },
        {"title": "Danger", "artist": "Blake Hart", "raw": "danger"},
        {"title": "Stand By Me", "artist": "Ben King", "raw": "stand"},
    ]
    res = await _import(
        client, dj, event, first, level="Novice", contest_type="Jack & Jill"
    )
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    assert [
        (r["title"], r["position"], r["level"], r["contest_type"]) for r in rows
    ] == [
        ("Neon Harbor", 0, "Novice", "Jack & Jill"),
        ("Danger", 1, "Novice", "Jack & Jill"),
        ("Stand By Me", 2, "Novice", "Jack & Jill"),
    ]
    ids = {r["title"]: r["id"] for r in rows}

    # A hand edit survives a re-import of the unchanged song.
    res = await client.patch(
        _url(event, f"/{ids['Danger']}"), json={"remix": "My Edit"}, headers=dj.headers
    )
    assert res.status_code == 200, res.text

    again = [
        # Retitled in the DJ software: the same file, so the same entry.
        {
            "title": "Neon Harbour",
            "artist": "Juno Park",
            "path": "/m/neon.mp3",
            "raw": "neon 2",
        },
        # Unchanged at the source: keeps the hand edit.
        {"title": "Danger", "artist": "Blake Hart", "raw": "danger"},
        # Stand By Me dropped; a new song added.
        {"title": "Fade", "artist": "Kit Marlowe", "raw": "fade"},
    ]
    preview = await client.post(
        _url(event, "/import/preview"),
        json={"division": "Novice JnJ", "entries": again},
        headers=dj.headers,
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()["data"]
    assert plan["counts"] == {"kept": 1, "renamed": 1, "added": 1, "removed": 1}
    assert plan["renamed"][0]["id"] == ids["Neon Harbor"]
    assert plan["renamed"][0]["from"]["title"] == "Neon Harbor"
    assert plan["renamed"][0]["to"]["title"] == "Neon Harbour"
    assert plan["removed"][0]["id"] == ids["Stand By Me"]

    res = await _import(client, dj, event, again, fingerprint=plan["fingerprint"])
    assert res.status_code == 200, res.text
    rows = {r["id"]: r for r in res.json()["data"]}
    assert rows[ids["Neon Harbor"]]["title"] == "Neon Harbour"
    assert rows[ids["Danger"]]["remix"] == "My Edit"
    assert ids["Stand By Me"] not in rows
    assert len(rows) == 3

    # The same plan again is stale now.
    res = await _import(client, dj, event, again, fingerprint=plan["fingerprint"])
    assert res.status_code == 409

    # split: a rename becomes a remove and an add.
    res = await _import(
        client,
        dj,
        event,
        [{"title": "Neon Harbor", "artist": "Juno Park", "path": "/m/neon2.mp3"}],
        split=[ids["Neon Harbor"]],
    )
    rows = res.json()["data"]
    assert len(rows) == 1 and rows[0]["id"] != ids["Neon Harbor"]


async def test_a_reimport_touches_only_its_division_and_its_owner(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, other, _, event = await _setup(client, person)
    await _import(
        client, dj, event, [{"title": "A Song", "artist": "X"}], division="Novice JnJ"
    )
    await _import(
        client, dj, event, [{"title": "B Song", "artist": "Y"}], division="Advanced JnJ"
    )
    await _import(
        client,
        other,
        event,
        [{"title": "C Song", "artist": "Z"}],
        division="novice jnj",
    )
    res = await _import(client, dj, event, [], division="NOVICE JNJ")
    assert [r["title"] for r in res.json()["data"]] == ["B Song"]
    mine = await client.get(_url(event, "/mine"), headers=other.headers)
    assert [r["title"] for r in mine.json()["data"]] == ["C Song"]


async def test_a_dj_sees_matches_as_text_only(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, other, _, event = await _setup(client, person)
    await _import(client, dj, event, [{"title": "Neon Harbor", "artist": "Juno Park"}])
    await _import(
        client,
        other,
        event,
        [
            {
                "title": "neon harbor",
                "artist": "JUNO PARK",
                "remix": "Club Mix",
                "path": "/Users/other/Music/neon.mp3",
            },
            {"title": "Danger", "artist": "Blake Hart"},
        ],
        division="Masters Strictly",
    )
    res = await client.get(_url(event, "/mine"), headers=dj.headers)
    assert res.status_code == 200, res.text
    (row,) = res.json()["data"]
    assert row["matches"] == [
        {"level": "exact", "text": "JUNO PARK - neon harbor (Club Mix)"}
    ]
    # Never who, which division, or the other entry's file path.
    body = res.text
    assert other.id not in body
    assert "Masters Strictly" not in body
    assert "/Users/other" not in body


async def test_add_edit_delete_own_songs_only(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, other, manager, event = await _setup(client, person)
    res = await client.post(
        _url(event),
        json={
            "division": "Novice JnJ",
            "title": "Neon Harbor",
            "artist": "Juno Park",
            "level": "",
        },
        headers=dj.headers,
    )
    assert res.status_code == 201, res.text
    song = res.json()["data"]
    assert (song["position"], song["level"]) == (0, None)
    res = await client.post(
        _url(event),
        json={"division": "Novice JnJ", "title": "Danger"},
        headers=dj.headers,
    )
    assert res.json()["data"]["position"] == 1

    # An event manager adds songs too.
    res = await client.post(
        _url(event),
        json={"division": "Masters", "title": "Fade"},
        headers=manager.headers,
    )
    assert res.status_code == 201, res.text

    for caller in (other, manager):
        res = await client.patch(
            _url(event, f"/{song['id']}"),
            json={"title": "Mine now"},
            headers=caller.headers,
        )
        assert res.status_code == 403, res.text
        res = await client.delete(_url(event, f"/{song['id']}"), headers=caller.headers)
        assert res.status_code == 403, res.text

    res = await client.patch(
        _url(event, f"/{song['id']}"),
        json={
            "title": "Neon Harbour",
            "contest_type": "Strictly",
            "division": "Advanced",
        },
        headers=dj.headers,
    )
    data = res.json()["data"]
    assert (data["title"], data["contest_type"], data["division"]) == (
        "Neon Harbour",
        "Strictly",
        "Advanced",
    )
    res = await client.patch(_url(event, "/nope"), json={}, headers=dj.headers)
    assert res.status_code == 404
    res = await client.delete(_url(event, f"/{song['id']}"), headers=dj.headers)
    assert res.status_code == 200
    assert res.json()["data"] == {"deleted": True}


async def test_managers_see_every_list_and_the_matches(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin, dj, other, manager, event = await _setup(client, person)
    await db.execute("UPDATE users SET display_name = 'DJ One' WHERE id = $1", dj.id)
    await _import(client, dj, event, [{"title": "Neon Harbor", "artist": "Juno Park"}])
    await _import(
        client,
        other,
        event,
        [{"title": "Neon Harbor (Club Mix)", "artist": "Juno Park"}],
        division="Masters",
    )
    await client.post(
        _url(event),
        json={"division": "Masters", "title": "Fade"},
        headers=manager.headers,
    )
    for caller in (manager, admin):
        res = await client.get(_url(event), headers=caller.headers)
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert len(data["entries"]) == 3
        names = {e["dj"]["id"]: e["dj"]["name"] for e in data["entries"]}
        assert names[dj.id] == "DJ One"
        (match,) = data["matches"]
        assert match["level"] == "likely"
        by_id = {e["id"]: e for e in data["entries"]}
        assert {by_id[match["a"]]["dj"]["id"], by_id[match["b"]]["dj"]["id"]} == {
            dj.id,
            other.id,
        }
    # A DJ does not see every list.
    res = await client.get(_url(event), headers=dj.headers)
    assert res.status_code == 403


async def test_authorization(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin, dj, _, _, event = await _setup(client, person)
    coordinator = await person("coord")
    dancer = await person("dancer")
    await _grant(client, admin, event, coordinator.id, "coordinator")
    other_event = await _event(client, admin, "Other")
    body = {"division": "Novice JnJ", "entries": []}

    assert (await client.get(_url(event, "/mine"))).status_code == 401
    for caller, event_id in ((dancer, event), (coordinator, event), (dj, other_event)):
        for res in (
            await client.get(_url(event_id, "/mine"), headers=caller.headers),
            await client.post(
                _url(event_id, "/parse"), json={"text": "a - b"}, headers=caller.headers
            ),
            await client.post(
                _url(event_id, "/import/preview"), json=body, headers=caller.headers
            ),
            await client.put(
                _url(event_id, "/import"), json=body, headers=caller.headers
            ),
            await client.post(
                _url(event_id),
                json={"division": "x", "title": "y"},
                headers=caller.headers,
            ),
            await client.get(_url(event_id), headers=caller.headers),
        ):
            assert res.status_code == 403, (caller.id, res.request.url, res.text)
    for res in (
        await client.get(_url("nope", "/mine"), headers=admin.headers),
        await client.get(_url("nope"), headers=admin.headers),
        await client.post(
            _url("nope", "/parse"), json={"text": "a"}, headers=admin.headers
        ),
        await client.post(
            _url("nope", "/import/preview"), json=body, headers=admin.headers
        ),
        await client.put(_url("nope", "/import"), json=body, headers=admin.headers),
        await client.post(
            _url("nope"), json={"division": "x", "title": "y"}, headers=admin.headers
        ),
        await client.patch(_url("nope", "/x"), json={}, headers=admin.headers),
        await client.delete(_url("nope", "/x"), headers=admin.headers),
    ):
        assert res.status_code == 404, res.text
    res = await client.put(
        _url(event, "/import"), json={"division": "", "entries": []}, headers=dj.headers
    )
    assert res.status_code == 400
    res = await client.post(
        _url(event), json={"division": "x", "title": "  "}, headers=dj.headers
    )
    assert res.status_code == 400


async def test_the_import_is_on_the_activity_feed(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    await _import(client, dj, event, [{"title": "Neon Harbor", "artist": "Juno Park"}])
    facts = await db.fetchval(
        "SELECT facts::text FROM activity_feed WHERE table_name = 'dj_song_entries' "
        "AND op = 'summary' ORDER BY id DESC LIMIT 1"
    )
    assert '"added": 1' in facts and '"division": "Novice JnJ"' in facts
