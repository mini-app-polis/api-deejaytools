"""DJ song lists from whole DJ-software exports, through every route a DJ uses.

The files in ``tests/fixtures/dj_song_exports`` are VirtualDJ exports kept in
their real structure, with invented names and paths. Each list goes the way
the web app sends it: parse the file, import what was read, then re-import an
edited export.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dj_song_exports"
EVENT = {"name": "Open", "start_date": "2026-11-26", "end_date": "2026-11-29"}


def _url(event_id: str, rest: str = "") -> str:
    return f"/v1/events/{event_id}/dj-songs{rest}"


async def _setup(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> tuple[Any, Any, Any, str]:
    admin = await person("admin", admin=True)
    dj = await person("dj")
    other = await person("other")
    manager = await person("manager")
    res = await client.post("/v1/events", json=EVENT, headers=admin.headers)
    assert res.status_code == 201, res.text
    event: str = res.json()["data"]["id"]
    for user, role in ((dj, "dj"), (other, "dj"), (manager, "event-manager")):
        res = await client.put(
            f"/v1/events/{event}/staff/{user.id}/{role}", headers=admin.headers
        )
        assert res.status_code == 200, res.text
    return dj, other, manager, event


async def _parse(
    client: httpx.AsyncClient, caller: Any, event: str, text: str, filename: str
) -> list[dict[str, Any]]:
    res = await client.post(
        _url(event, "/parse"),
        json={"text": text, "filename": filename},
        headers=caller.headers,
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["unreadable"] == []
    return [
        {k: e[k] for k in ("title", "artist", "remix", "raw", "path")}
        for e in data["entries"]
    ]


async def _import(
    client: httpx.AsyncClient,
    caller: Any,
    event: str,
    division: str,
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    preview = await client.post(
        _url(event, "/import/preview"),
        json={"division": division, "entries": entries},
        headers=caller.headers,
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()["data"]
    res = await client.put(
        _url(event, "/import"),
        json={
            "division": division,
            "entries": entries,
            "fingerprint": plan["fingerprint"],
        },
        headers=caller.headers,
    )
    assert res.status_code == 200, res.text
    rows: list[dict[str, Any]] = res.json()["data"]
    return rows


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


async def test_two_exports_import_and_match_across_djs(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    dj, other, manager, event = await _setup(client, person)

    m3u = await _parse(client, dj, event, _read("vdj_routines.m3u"), "Routines.m3u")
    assert len(m3u) == 12
    rows = await _import(client, dj, event, "ProAm Routines", m3u)
    assert [r["title"] for r in rows][:3] == [
        "Hooked on an 8 Second Ride",
        "He's a Pirate",
        "Beast Mode",
    ]
    assert [r["position"] for r in rows] == list(range(12))

    csv = await _parse(
        client, other, event, _read("vdj_followeram.csv"), "FollowerAm.csv"
    )
    assert len(csv) == 22
    rows = await _import(client, other, event, "Pairs Showcase", csv)
    assert len(rows) == 22

    # The DJ sees three exact matches, as song text only.
    res = await client.get(_url(event, "/mine"), headers=dj.headers)
    assert res.status_code == 200, res.text
    mine = res.json()["data"]
    matched = {r["title"]: r["matches"] for r in mine if r["matches"]}
    assert sorted(matched) == [
        "Neil Marsh & Lena Tsang",
        "Theo Corbin & Beatriz Varga",
        "Theo Corbin & Lena Hadley",
    ]
    assert matched["Neil Marsh & Lena Tsang"] == [
        {
            "level": "exact",
            "text": "Neil Marsh & Lena Tsang - ProAm FollowerAm - 2026 - Be A Man",
        }
    ]
    assert other.id not in res.text
    assert "Pairs Showcase" not in res.text

    # The other DJ's duplicate row is theirs alone, so it is not a match.
    res = await client.get(_url(event, "/mine"), headers=other.headers)
    assert sum(1 for r in res.json()["data"] if r["matches"]) == 3

    # The event manager sees both lists and the three pairs.
    res = await client.get(_url(event), headers=manager.headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert len(data["entries"]) == 34
    assert [m["level"] for m in data["matches"]] == ["exact"] * 3


async def test_reimporting_an_edited_export_reconciles(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    dj, _, _, event = await _setup(client, person)
    text = _read("vdj_routines.m3u")
    first = await _import(
        client,
        dj,
        event,
        "ProAm Routines",
        await _parse(client, dj, event, text, "Routines.m3u"),
    )
    ids = {r["title"]: r["id"] for r in first}

    lines = text.splitlines(keepends=True)
    # Beast Mode taken out of the set (its tag line and its file line).
    beast = next(i for i, line in enumerate(lines) if "<title>Beast Mode<" in line)
    del lines[beast : beast + 2]
    edited = "".join(lines)
    # Applause retagged in VirtualDJ: same file, new title.
    edited = edited.replace("<title>Applause</title>", "<title>Applause (Bow)</title>")
    # A new song added at the end.
    edited += (
        "#EXTVDJ:<filesize>5100000</filesize><artist>Rokka</artist>"
        "<title>Victory Lap</title><songlength>180.000</songlength>\n"
        "/Users/demo/Music/FX-Bumper/_WalkOn/02 - Victory Lap.mp3\n"
    )

    again = await _parse(client, dj, event, edited, "Routines.m3u")
    preview = await client.post(
        _url(event, "/import/preview"),
        json={"division": "ProAm Routines", "entries": again},
        headers=dj.headers,
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()["data"]
    assert plan["counts"] == {
        "kept": 10,
        "moved": 0,
        "renamed": 1,
        "added": 1,
        "removed": 1,
    }
    assert plan["renamed"][0]["id"] == ids["Applause"]
    assert plan["renamed"][0]["to"]["title"] == "Applause (Bow)"
    assert plan["removed"][0]["id"] == ids["Beast Mode"]
    assert plan["added"][0]["title"] == "Victory Lap"

    rows = await _import(client, dj, event, "ProAm Routines", again)
    by_id = {r["id"]: r for r in rows}
    assert len(rows) == 12
    assert ids["Beast Mode"] not in by_id
    assert by_id[ids["Applause"]]["title"] == "Applause (Bow)"
    assert by_id[ids["Theo Corbin & Beatriz Varga"]]["position"] == 2
    assert rows[-1]["title"] == "Victory Lap"

    # The same export once more changes nothing.
    preview = await client.post(
        _url(event, "/import/preview"),
        json={"division": "ProAm Routines", "entries": again},
        headers=dj.headers,
    )
    assert preview.json()["data"]["counts"] == {
        "kept": 12,
        "moved": 0,
        "renamed": 0,
        "added": 0,
        "removed": 0,
    }


async def test_a_djay_pro_set_imports_and_reimports_by_file(
    client: httpx.AsyncClient, person: Callable[..., Any]
) -> None:
    dj, _, _, event = await _setup(client, person)
    text = _read("djay_set.csv")
    entries = await _parse(client, dj, event, text, "DJ_Set.csv")
    assert len(entries) == 16
    # djay names each file by URL: read as the local path.
    assert entries[0]["path"] == (
        "/Users/demo/Desktop/Demo/__DownloadsWCS/01 - Quit Your Job.mp3"
    )
    rows = await _import(client, dj, event, "Routines", entries)
    # A routine played on both decks stays two plays.
    assert [r["title"] for r in rows].count("JustMightChoreo") == 2
    ids = {r["title"]: r["id"] for r in rows}

    # Retitled in djay, same file: kept as a rename, not removed and added.
    retitled = text.replace('"Torn - Bonus Track"', '"Torn"')
    again = await _parse(client, dj, event, retitled, "DJ_Set.csv")
    preview = await client.post(
        _url(event, "/import/preview"),
        json={"division": "Routines", "entries": again},
        headers=dj.headers,
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()["data"]
    assert plan["counts"] == {
        "kept": 15,
        "moved": 0,
        "renamed": 1,
        "added": 0,
        "removed": 0,
    }
    assert plan["renamed"][0]["id"] == ids["Torn - Bonus Track"]
    rows = await _import(client, dj, event, "Routines", again)
    assert {r["id"] for r in rows if r["title"] == "Torn"} == {
        ids["Torn - Bonus Track"]
    }
    assert len(rows) == 16
