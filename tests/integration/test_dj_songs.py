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
        json={"text": "Neon Harbor - Juno Park\njust words", "format": "text"},
        headers=dj.headers,
    )
    (read,) = res.json()["data"]["entries"]
    assert (read["title"], read["artist"]) == ("Neon Harbor", "Juno Park")
    assert "title, then artist" in res.json()["data"]["notes"][0]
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
    assert plan["counts"] == {
        "kept": 1,
        "moved": 0,
        "renamed": 1,
        "added": 1,
        "removed": 1,
    }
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


def _for(division: str, heat: int | None, title: str, **extra: Any) -> dict[str, Any]:
    level, contest_type = division.rsplit(" ", 1)
    return {
        "division": division,
        "level": level,
        "contest_type": contest_type,
        "heat": heat,
        "title": title,
        "artist": "X",
        **extra,
    }


async def test_one_import_covers_several_divisions_and_heats(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    _, dj, _, _, event = await _setup(client, person)

    async def send(entries: list[dict[str, Any]], **extra: Any) -> httpx.Response:
        return await client.put(
            _url(event, "/import"),
            json={"entries": entries, **extra},
            headers=dj.headers,
        )

    await _import(client, dj, event, [{"title": "Left Alone"}], division="Masters")
    batch = [
        _for("Novice JnJ", 1, "Alpha"),
        _for("Novice JnJ", 2, "Bravo"),
        # The same song in another contest is an entry of its own.
        _for("Advanced Strictly", None, "Alpha"),
        _for("novice jnj", 2, "Charlie"),
    ]
    res = await send(batch)
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    assert [
        (r["division"], r["level"], r["heat"], r["position"], r["title"]) for r in rows
    ] == [
        ("Advanced Strictly", "Advanced", None, 0, "Alpha"),
        ("Masters", None, None, 0, "Left Alone"),
        ("Novice JnJ", "Novice", 1, 0, "Alpha"),
        ("Novice JnJ", "Novice", 2, 1, "Bravo"),
        ("Novice JnJ", "Novice", 2, 2, "Charlie"),
    ]
    ids = {(r["division"], r["title"]): r["id"] for r in rows}
    facts = await db.fetchval(
        "SELECT facts::text FROM activity_feed WHERE table_name = 'dj_song_entries' "
        "AND op = 'summary' ORDER BY id DESC LIMIT 1"
    )
    assert '"division": "Novice JnJ, Advanced Strictly"' in facts

    # Bravo to heat 1, Charlie dropped, one new; the order of the divisions
    # in the batch does not matter.
    again = [
        _for("Advanced Strictly", None, "Alpha"),
        _for("Novice JnJ", 1, "Alpha"),
        _for("Novice JnJ", 1, "Bravo"),
        _for("Advanced Strictly", 3, "Delta"),
    ]
    preview = await client.post(
        _url(event, "/import/preview"), json={"entries": again}, headers=dj.headers
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()["data"]
    assert plan["counts"] == {
        "kept": 2,
        "moved": 1,
        "renamed": 0,
        "added": 1,
        "removed": 1,
    }
    (moved,) = plan["moved"]
    assert (moved["id"], moved["from_heat"], moved["heat"]) == (
        ids[("Novice JnJ", "Bravo")],
        2,
        1,
    )
    (added,) = plan["added"]
    assert (added["title"], added["division"], added["heat"], added["position"]) == (
        "Delta",
        "Advanced Strictly",
        3,
        3,
    )
    (removed,) = plan["removed"]
    assert (removed["title"], removed["division"], removed["heat"]) == (
        "Charlie",
        "Novice JnJ",
        2,
    )

    # A change to any list it covers makes the plan stale; to another, not.
    left_alone = ids[("Masters", "Left Alone")]
    await client.patch(
        _url(event, f"/{left_alone}"), json={"heat": 4}, headers=dj.headers
    )
    res = await send(again, fingerprint=plan["fingerprint"])
    assert res.status_code == 200, res.text
    rows = {r["id"]: r for r in res.json()["data"]}
    assert rows[ids[("Novice JnJ", "Bravo")]]["heat"] == 1
    assert ids[("Advanced Strictly", "Alpha")] in rows
    assert rows[left_alone]["heat"] == 4
    assert len(rows) == 5
    res = await send(again, fingerprint=plan["fingerprint"])
    assert res.status_code == 409


async def test_a_heat_is_kept_when_not_sent_and_cleared_by_null(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, manager, event = await _setup(client, person)
    res = await client.post(
        _url(event),
        json={"division": "Novice JnJ", "title": "Alpha", "heat": 2},
        headers=dj.headers,
    )
    assert res.status_code == 201, res.text
    song = res.json()["data"]
    assert song["heat"] == 2
    res = await _import(client, dj, event, [{"title": "Alpha"}])
    assert [(r["id"], r["heat"]) for r in res.json()["data"]] == [(song["id"], 2)]
    res = await client.get(_url(event), headers=manager.headers)
    assert [e["heat"] for e in res.json()["data"]["entries"]] == [2]
    res = await _import(client, dj, event, [{"title": "Alpha", "heat": None}])
    assert [(r["id"], r["heat"]) for r in res.json()["data"]] == [(song["id"], None)]

    for heat in (0, 1000, "2", 1.5):
        res = await client.patch(
            _url(event, f"/{song['id']}"), json={"heat": heat}, headers=dj.headers
        )
        assert res.status_code == 400, (heat, res.text)


async def test_each_round_has_its_own_heats(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, manager, event = await _setup(client, person)
    intermediate = "Intermediate JnJ"
    batch = [
        _for(intermediate, 1, "Alpha", round="prelims"),
        _for(intermediate, 1, "Bravo", round="semifinals"),
        # Planned again for the finals: an entry of its own in the same list.
        _for(intermediate, None, "Alpha", round="finals"),
    ]
    res = await client.put(
        _url(event, "/import"), json={"entries": batch}, headers=dj.headers
    )
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    assert [(r["round"], r["heat"], r["title"]) for r in rows] == [
        ("prelims", 1, "Alpha"),
        ("semifinals", 1, "Bravo"),
        ("finals", None, "Alpha"),
    ]
    assert [(m["round"], m["heat"]) for m in rows[0]["own_matches"]] == [
        ("finals", None)
    ]
    res = await client.get(_url(event), headers=manager.headers)
    assert [e["round"] for e in res.json()["data"]["entries"]] == [
        "prelims",
        "semifinals",
        "finals",
    ]

    # The same heat of another round is a move; a round not sent stays.
    batch[1] = {**batch[1], "round": "quarterfinals"}
    del batch[0]["round"]
    preview = await client.post(
        _url(event, "/import/preview"), json={"entries": batch}, headers=dj.headers
    )
    plan = preview.json()["data"]
    assert (plan["counts"]["kept"], plan["counts"]["moved"]) == (2, 1)
    (moved,) = plan["moved"]
    assert [moved[k] for k in ("id", "from_round", "from_heat", "round", "heat")] == [
        rows[1]["id"],
        "semifinals",
        1,
        "quarterfinals",
        1,
    ]
    res = await client.put(
        _url(event, "/import"), json={"entries": batch}, headers=dj.headers
    )
    assert [(r["id"], r["round"]) for r in res.json()["data"]] == [
        (rows[0]["id"], "prelims"),
        (rows[1]["id"], "quarterfinals"),
        (rows[2]["id"], "finals"),
    ]

    url = _url(event, f"/{rows[1]['id']}")
    res = await client.patch(url, json={"round": "finals"}, headers=dj.headers)
    assert (res.json()["data"]["round"], res.json()["data"]["heat"]) == ("finals", 1)
    res = await client.patch(url, json={"round": None}, headers=dj.headers)
    assert res.json()["data"]["round"] is None
    for bad in ("Finals", "final", "", 1):
        res = await client.patch(url, json={"round": bad}, headers=dj.headers)
        assert res.status_code == 400, (bad, res.text)
    res = await client.post(
        _url(event),
        json={"division": intermediate, "title": "Charlie", "round": "semifinals"},
        headers=dj.headers,
    )
    assert (res.status_code, res.json()["data"]["round"]) == (201, "semifinals")


async def _put(
    client: httpx.AsyncClient, dj: Any, event: str, entries: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Preview an import, apply that preview, and answer both."""
    body = {"entries": entries}
    preview = await client.post(
        _url(event, "/import/preview"), json=body, headers=dj.headers
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()["data"]
    res = await client.put(
        _url(event, "/import"),
        json={**body, "fingerprint": plan["fingerprint"]},
        headers=dj.headers,
    )
    assert res.status_code == 200, res.text
    return plan, res.json()["data"]


def _counts(plan: dict[str, Any]) -> tuple[int, ...]:
    kinds = ("kept", "moved", "renamed", "added", "removed")
    return tuple(plan["counts"][kind] for kind in kinds)


async def test_an_import_replaces_only_the_rounds_it_names(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    novice = "Novice JnJ"
    _, rows = await _put(
        client,
        dj,
        event,
        [
            _for(novice, 1, "Alpha", round="prelims"),
            _for(novice, 2, "Bravo", round="prelims"),
            _for(novice, None, "Charlie", round="finals"),
            _for(novice, None, "Delta", round=None),
        ],
    )
    ids = {r["title"]: r["id"] for r in rows}
    stamps = {r["title"]: r["updated_at"] for r in rows}

    semis = [_for(novice, None, "Echo", round="semifinals")]
    plan, rows = await _put(client, dj, event, semis)
    assert _counts(plan) == (0, 0, 0, 1, 0)
    assert [(r["position"], r["round"], r["title"]) for r in rows] == [
        (0, "prelims", "Alpha"),
        (1, "prelims", "Bravo"),
        (2, "semifinals", "Echo"),
        (3, "finals", "Charlie"),
        (4, None, "Delta"),
    ]
    for row in rows:
        if row["title"] != "Echo":
            assert row["id"] == ids[row["title"]]
            assert row["updated_at"] == stamps[row["title"]]

    # Again changes nothing, and keeps a hand edit.
    echo = next(r["id"] for r in rows if r["title"] == "Echo")
    res = await client.patch(
        _url(event, f"/{echo}"), json={"remix": "My Edit"}, headers=dj.headers
    )
    assert res.status_code == 200, res.text
    plan, rows = await _put(client, dj, event, semis)
    assert _counts(plan) == (1, 0, 0, 0, 0)
    assert rows[2]["remix"] == "My Edit"

    # Several rounds at once: each is replaced, what is between them stays.
    plan, rows = await _put(
        client,
        dj,
        event,
        [
            _for(novice, None, "Foxtrot", round="finals"),
            _for(novice, 1, "Alpha", round="prelims"),
        ],
    )
    assert _counts(plan) == (1, 0, 0, 1, 2)
    assert {r["title"] for r in plan["removed"]} == {"Bravo", "Charlie"}
    assert [(r["position"], r["title"]) for r in rows] == [
        (0, "Alpha"),
        (1, "Echo"),
        (2, "Foxtrot"),
        (3, "Delta"),
    ]


async def test_songs_with_no_round_are_a_group_of_their_own(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    novice = "Novice JnJ"
    _, rows = await _put(
        client,
        dj,
        event,
        [_for(novice, None, title, round=None) for title in ("Alpha", "Bravo")],
    )
    alpha, bravo = (r["id"] for r in rows)

    # The same song imported for a round is that song given its round; the
    # others with no round stay.
    finals = [
        _for(novice, None, "Alpha", round="finals"),
        _for(novice, None, "Charlie", round="finals"),
    ]
    plan, rows = await _put(client, dj, event, finals)
    assert _counts(plan) == (0, 1, 0, 1, 0)
    assert (plan["moved"][0]["id"], plan["moved"][0]["from_round"]) == (alpha, None)
    assert [(r["round"], r["title"]) for r in rows] == [
        ("finals", "Alpha"),
        ("finals", "Charlie"),
        (None, "Bravo"),
    ]
    assert (rows[0]["id"], rows[2]["id"]) == (alpha, bravo)
    plan, _ = await _put(client, dj, event, finals)
    assert _counts(plan) == (2, 0, 0, 0, 0)

    # Once the round has it, one more with no round is left alone.
    res = await client.post(
        _url(event), json={"division": novice, "title": "Alpha"}, headers=dj.headers
    )
    assert res.status_code == 201, res.text
    plan, rows = await _put(client, dj, event, finals)
    assert _counts(plan) == (2, 0, 0, 0, 0)
    assert [r["title"] for r in rows if r["round"] is None] == ["Bravo", "Alpha"]

    # Importing songs with no round replaces those, and no round's.
    plan, rows = await _put(
        client, dj, event, [_for(novice, None, "Delta", round=None)]
    )
    assert _counts(plan) == (0, 0, 0, 1, 2)
    assert [r["title"] for r in rows] == ["Alpha", "Charlie", "Delta"]


async def test_a_song_in_two_rounds_keeps_each_entry_in_its_round(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    novice = "Novice JnJ"
    prelims = _for(novice, None, "Alpha", round="prelims")
    finals = _for(novice, None, "Alpha", round="finals")
    semis = _for(novice, None, "Bravo", round="semifinals")
    _, rows = await _put(client, dj, event, [prelims, semis])
    first = rows[0]["id"]

    # Whichever round the list names first.
    for expected in ((1, 0, 0, 1, 0), (2, 0, 0, 0, 0)):
        plan, rows = await _put(client, dj, event, [finals, prelims])
        assert _counts(plan) == expected
        assert [(r["round"], r["title"]) for r in rows] == [
            ("prelims", "Alpha"),
            ("semifinals", "Bravo"),
            ("finals", "Alpha"),
        ]
        assert rows[0]["id"] == first

    # Moved between two rounds that are both imported: the same entry.
    bravo = rows[1]["id"]
    plan, rows = await _put(
        client,
        dj,
        event,
        [
            prelims,
            {**semis, "round": "finals"},
            _for(novice, None, "Charlie", round="semifinals"),
        ],
    )
    assert _counts(plan) == (1, 1, 0, 1, 1)
    assert plan["moved"][0]["id"] == bravo


async def test_a_plan_is_stale_only_when_its_own_rounds_changed(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    novice = "Novice JnJ"
    prelims = [_for(novice, None, "Alpha", round="prelims")]
    finals = [_for(novice, None, "Bravo", round="finals")]
    _, rows = await _put(client, dj, event, [*prelims, *finals])
    ids = {r["title"]: r["id"] for r in rows}
    preview = await client.post(
        _url(event, "/import/preview"), json={"entries": finals}, headers=dj.headers
    )
    body = {"entries": finals, "fingerprint": preview.json()["data"]["fingerprint"]}

    for title, status in (("Alpha", 200), ("Bravo", 409)):
        if title == "Bravo":
            preview = await client.post(
                _url(event, "/import/preview"), json=body, headers=dj.headers
            )
            body["fingerprint"] = preview.json()["data"]["fingerprint"]
        res = await client.patch(
            _url(event, f"/{ids[title]}"), json={"remix": "Edit"}, headers=dj.headers
        )
        assert res.status_code == 200, res.text
        res = await client.put(_url(event, "/import"), json=body, headers=dj.headers)
        assert res.status_code == status, res.text


async def test_a_song_given_another_division_goes_to_the_end_of_that_list(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    await _import(client, dj, event, [{"title": "A"}, {"title": "B"}])
    res = await _import(client, dj, event, [{"title": "C"}], division="Masters")
    moving = next(r for r in res.json()["data"] if r["title"] == "C")
    res = await client.patch(
        _url(event, f"/{moving['id']}"),
        json={"division": "Novice JnJ", "heat": 1},
        headers=dj.headers,
    )
    data = res.json()["data"]
    assert (data["division"], data["position"], data["heat"]) == ("Novice JnJ", 2, 1)


async def test_every_imported_song_needs_a_division(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, _, _, event = await _setup(client, person)
    for body in (
        {"entries": []},
        {"entries": [_for("Novice JnJ", 1, "A"), {"title": "B"}]},
        {"entries": [{"title": "B", "division": " "}]},
    ):
        for method, path in (("POST", "/import/preview"), ("PUT", "/import")):
            res = await client.request(
                method, _url(event, path), json=body, headers=dj.headers
            )
            assert res.status_code == 400, res.text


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
        {"level": "exact", "text": "neon harbor (Club Mix) - JUNO PARK"}
    ]
    # Never who, which division, or the other entry's file path.
    body = res.text
    assert other.id not in body
    assert "Masters Strictly" not in body
    assert "/Users/other" not in body


async def test_a_person_sees_the_songs_they_planned_twice(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    _, dj, other, manager, event = await _setup(client, person)
    res = await client.put(
        _url(event, "/import"),
        json={
            "entries": [
                _for("Advanced JnJ", 1, "Espresso"),
                _for("Advanced JnJ", 2, "Cry To Me"),
                _for("Intermediate JnJ", 3, "espresso", remix="Club Mix"),
            ]
        },
        headers=dj.headers,
    )
    assert res.status_code == 200, res.text
    first, unrepeated, second = res.json()["data"]
    assert first["own_matches"] == [
        {
            "level": "exact",
            "id": second["id"],
            "text": "espresso (Club Mix) - X",
            "division": "Intermediate JnJ",
            "round": None,
            "heat": 3,
        }
    ]
    assert [m["id"] for m in second["own_matches"]] == [first["id"]]
    assert unrepeated["own_matches"] == []
    assert first["matches"] == []

    # Another DJ's copy is a match with each, and never one of their own.
    await _import(client, other, event, [{"title": "Espresso", "artist": "X"}])
    theirs = (await client.get(_url(event, "/mine"), headers=other.headers)).json()
    (row,) = theirs["data"]
    assert len(row["matches"]) == 2 and row["own_matches"] == []
    # Managers see both kinds, apart.
    res = await client.get(_url(event), headers=manager.headers)
    data = res.json()["data"]
    by_id = {e["id"]: e["dj"]["id"] for e in data["entries"]}
    assert len(data["matches"]) == 2
    assert all(by_id[m["a"]] != by_id[m["b"]] for m in data["matches"])
    (repeat,) = data["own_matches"]
    assert repeat["level"] == "exact"
    assert {repeat["a"], repeat["b"]} == {first["id"], second["id"]}

    # A possible repeat is one too.
    await _import(
        client, other, event, [{"title": "Espresso", "artist": "Y"}], division="Masters"
    )
    data = (await client.get(_url(event), headers=manager.headers)).json()["data"]
    assert [m["level"] for m in data["own_matches"]] == ["exact", "possible"]


async def test_a_song_is_checked_before_it_is_on_a_list(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin, dj, other, _, event = await _setup(client, person)

    async def check(caller: Any, **params: str) -> Any:
        res = await client.get(
            _url(event, "/check"), params=params, headers=caller.headers
        )
        assert res.status_code == 200, res.text
        return res.json()["data"]

    nothing = {"matches": [], "own_matches": []}
    assert await check(dj, title="Espresso", artist="X") == nothing
    await _put(
        client, other, event, [_for("Novice JnJ", 1, "Espresso", round="finals")]
    )
    _, (own,) = await _put(
        client, dj, event, [_for("Masters JnJ", 2, "Danger", round="prelims")]
    )

    # Someone else's: the song's text and the level, and nothing more.
    found = await check(dj, title=" espresso ", artist="x")
    assert found == {
        "matches": [{"level": "exact", "text": "Espresso - X"}],
        "own_matches": [],
    }
    for title in ("Espresso", "Espreso"):
        found = await check(dj, title=title)
        assert [m["level"] for m in found["matches"]] == ["possible"]
    # One's own, with where it is.
    assert await check(dj, title="Danger", artist="X") == {
        "matches": [],
        "own_matches": [
            {
                "level": "exact",
                "id": own["id"],
                "text": "Danger - X",
                "division": "Masters JnJ",
                "round": "prelims",
                "heat": 2,
            }
        ],
    }
    # An admin checks for the DJ whose list it is.
    theirs = await check(admin, title="Danger", artist="X", on_behalf_of_user_id=dj.id)
    assert theirs["matches"] == [] and len(theirs["own_matches"]) == 1
    assert len((await check(admin, title="Danger", artist="X"))["matches"]) == 1
    assert await db.fetchval("SELECT count(*) FROM dj_song_entries") == 2

    for params in ({}, {"title": "  "}, {"title": "x" * 301}):
        res = await client.get(_url(event, "/check"), params=params, headers=dj.headers)
        assert res.status_code == 400, res.text


async def test_a_round_someone_else_has_songs_for_is_flagged_and_stops_nothing(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    admin, dj, other, manager, event = await _setup(client, person)
    novice = "Novice JnJ"

    async def shared(caller: Any, **params: str) -> bool:
        res = await client.get(
            _url(event, "/round-shared"), params=params, headers=caller.headers
        )
        assert res.status_code == 200, res.text
        assert set(res.json()["data"]) == {"shared"}
        answer: bool = res.json()["data"]["shared"]
        return answer

    _, theirs = await _put(
        client,
        other,
        event,
        [
            _for(novice, 1, "Alpha", round="prelims"),
            _for("Novice Strictly", None, "Bravo", round="finals"),
            _for(novice, None, "Charlie", round=None),
        ],
    )
    # Alone there, whatever is their own.
    assert [r["round_shared"] for r in theirs] == [False, False, False]
    assert not await shared(other, division=novice, round="prelims")

    # Known before anything is saved, by division and round, not by heat.
    assert await shared(dj, division="novice jnj", round="prelims")
    assert await shared(dj, division=novice)
    assert not await shared(dj, division=novice, round="finals")
    assert not await shared(dj, division="Novice Strictly", round="prelims")

    plan, rows = await _put(
        client,
        dj,
        event,
        [
            _for(novice, None, "Echo", round="finals"),
            _for(novice, 2, "Delta", round="prelims"),
        ],
    )
    assert plan["shared_rounds"] == [{"division": novice, "round": "prelims"}]
    assert {r["title"]: r["round_shared"] for r in rows} == {
        "Echo": False,
        "Delta": True,
    }
    mine = await client.get(_url(event, "/mine"), headers=dj.headers)
    assert other.id not in mine.text and "Alpha" not in mine.text
    # The other DJ sees it too.
    res = await client.get(_url(event, "/mine"), headers=other.headers)
    assert [r["title"] for r in res.json()["data"] if r["round_shared"]] == ["Alpha"]

    # A round the import leaves out is kept, and is not the import's to flag.
    plan, _ = await _put(
        client, dj, event, [_for(novice, None, "Echo", round="finals")]
    )
    assert plan["shared_rounds"] == []
    # A kept song's round counts when the import does not say it.
    preview = await client.post(
        _url(event, "/import/preview"),
        json={"division": novice, "entries": [{"title": "Delta", "artist": "X"}]},
        headers=dj.headers,
    )
    assert preview.json()["data"]["shared_rounds"] == [
        {"division": novice, "round": "prelims"}
    ]

    # An admin asks for the DJ whose list it is.
    assert not await shared(
        admin, division=novice, round="finals", on_behalf_of_user_id=dj.id
    )
    assert await shared(admin, division=novice, round="finals")
    assert await shared(manager, division=novice, round="prelims")

    # Gone once only one person has songs there.
    alpha = next(r["id"] for r in theirs if r["title"] == "Alpha")
    await client.delete(_url(event, f"/{alpha}"), headers=other.headers)
    res = await client.get(_url(event, "/mine"), headers=dj.headers)
    assert not any(r["round_shared"] for r in res.json()["data"])

    for params in ({}, {"division": ""}, {"division": novice, "round": "final"}):
        res = await client.get(
            _url(event, "/round-shared"), params=params, headers=dj.headers
        )
        assert res.status_code == 400, res.text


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


async def test_an_admin_keeps_a_djs_list_for_them(
    client: httpx.AsyncClient, person: Callable[..., Any], db: asyncpg.Connection
) -> None:
    admin, dj, other, manager, event = await _setup(client, person)
    coordinator = await person("coord")
    await _grant(client, admin, event, coordinator.id, "coordinator")
    await _import(client, admin, event, [{"title": "The Admins Own"}])
    for_dj = {"on_behalf_of_user_id": dj.id}
    body = {"entries": [_for("Novice JnJ", 1, "Alpha")]}

    res = await client.post(
        _url(event, "/import/preview"), params=for_dj, json=body, headers=admin.headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["counts"]["removed"] == 0
    res = await client.put(
        _url(event, "/import"), params=for_dj, json=body, headers=admin.headers
    )
    assert [r["title"] for r in res.json()["data"]] == ["Alpha"]
    facts = await db.fetchval(
        "SELECT facts::text FROM activity_feed WHERE table_name = 'dj_song_entries' "
        "AND op = 'summary' ORDER BY id DESC LIMIT 1"
    )
    assert f'"for_user_id": "{dj.id}"' in facts
    res = await client.post(
        _url(event),
        params=for_dj,
        json={"division": "Novice JnJ", "title": "Bravo"},
        headers=admin.headers,
    )
    assert res.status_code == 201, res.text
    bravo = res.json()["data"]

    # They are the DJ's own songs, which the DJ goes on to change.
    mine = await client.get(_url(event, "/mine"), headers=dj.headers)
    assert [r["title"] for r in mine.json()["data"]] == ["Alpha", "Bravo"]
    res = await client.patch(
        _url(event, f"/{bravo['id']}"), json={"heat": 2}, headers=dj.headers
    )
    assert res.status_code == 200
    seen = await client.get(_url(event, "/mine"), params=for_dj, headers=admin.headers)
    assert [r["title"] for r in seen.json()["data"]] == ["Alpha", "Bravo"]
    own = await client.get(_url(event, "/mine"), headers=admin.headers)
    assert [r["title"] for r in own.json()["data"]] == ["The Admins Own"]

    # An admin edits and removes only by naming whose song it is.
    song = _url(event, f"/{bravo['id']}")
    edit = {"title": "Bravo!"}
    for params, status in (
        ({}, 403),
        ({"on_behalf_of_user_id": other.id}, 403),
        (for_dj, 200),
    ):
        res = await client.patch(song, params=params, json=edit, headers=admin.headers)
        assert res.status_code == status, res.text
    assert (await client.delete(song, headers=admin.headers)).status_code == 403
    res = await client.delete(song, params=for_dj, headers=admin.headers)
    assert res.status_code == 200, res.text

    # Admins only, and only for the event's DJs and event managers.
    for caller in (manager, other):
        for res in (
            await client.get(
                _url(event, "/mine"), params=for_dj, headers=caller.headers
            ),
            await client.put(
                _url(event, "/import"), params=for_dj, json=body, headers=caller.headers
            ),
        ):
            assert res.status_code == 403, res.text
    for target in (coordinator.id, "nobody"):
        res = await client.put(
            _url(event, "/import"),
            params={"on_behalf_of_user_id": target},
            json=body,
            headers=admin.headers,
        )
        assert res.status_code == 404, res.text
    res = await client.get(
        _url(event, "/mine"),
        params={"on_behalf_of_user_id": manager.id},
        headers=admin.headers,
    )
    assert res.status_code == 200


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
            await client.get(
                _url(event_id, "/round-shared?division=x"), headers=caller.headers
            ),
            await client.get(_url(event_id, "/check?title=x"), headers=caller.headers),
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
        await client.get(
            _url("nope", "/round-shared?division=x"), headers=admin.headers
        ),
        await client.get(_url("nope", "/check?title=x"), headers=admin.headers),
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
