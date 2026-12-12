"""A song's audio check on song reads (song_audio_checks.py, ADR-0019): the
owner sees it, admins see it on every song through
deejaytools.audio-checks.read, and nobody else does (a linked partner, event
staff). Stored measurements are judged against the current standard when
read."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest

from api_deejaytools import audio_standard
from api_deejaytools.audio_standard import ThresholdRule, load_standard

from .content_helpers import insert_song
from .queue_helpers import insert_partner

STANDARD = load_standard()


def _target(rule_id: str) -> float:
    rule = next(r for r in STANDARD.rules if r.id == rule_id)
    assert isinstance(rule, ThresholdRule)
    return rule.value


async def _check(
    db: asyncpg.Connection,
    song_id: str,
    *,
    error: str | None = None,
    ai_status: str = "checked",
    ai_response: str | None = '{"prediction": "Human Made"}',
    **measured: Any,
) -> None:
    """A stored check of a conformant 24-bit 48 kHz WAV, with ``measured``
    changed."""
    values: dict[str, Any] = {
        "extension": "wav",
        "codec": "pcm_s24le",
        "container": "wav",
        "sample_rate_hz": int(_target("sample_rate_lossless")),
        "bit_depth": int(_target("bit_depth")),
        "bitrate_bps": 2304000,
        "channels": 2,
        "duration_s": 180.0,
        "integrated_lufs": _target("integrated_loudness"),
        "true_peak_dbtp": _target("true_peak"),
        "max_short_term_lufs": _target("max_short_term_loudness"),
        "loudness_range_lu": 6.0,
        **measured,
    }
    await db.execute(
        "INSERT INTO song_audio_checks (song_id, extension, codec, container,"
        " sample_rate_hz, bit_depth, bitrate_bps, channels, duration_s,"
        " integrated_lufs, true_peak_dbtp, max_short_term_lufs, loudness_range_lu,"
        " error, ai_status, ai_response, ai_error, checked_at)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14,"
        " $15, $16::jsonb, $17, 1700000000000)",
        song_id,
        *values.values(),
        error,
        ai_status,
        ai_response,
        None,
    )


async def _one(client: httpx.AsyncClient, who: Any, song_id: str) -> dict[str, Any]:
    res = await client.get(f"/v1/songs/{song_id}", headers=who.headers)
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _listed(client: httpx.AsyncClient, who: Any, url: str = "/v1/songs") -> dict:
    res = await client.get(url, headers=who.headers)
    assert res.status_code == 200, res.text
    return {s["id"]: s for s in res.json()["data"]}


async def test_the_owner_sees_a_conformant_songs_check_with_every_rule(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)
    await _check(db, song)

    check = (await _one(client, alice, song))["audio_check"]

    assert check["status"] == "checked"
    assert check["standard_version"] == STANDARD.version
    assert (check["format_id"], check["flagged"]) == ("wav", 0)
    assert {r["status"] for r in check["rules"]} == {"pass"}
    assert {r["rule_id"] for r in check["rules"]} == {
        r.id for r in STANDARD.rules if r.applies_to in ("all", "lossless")
    }
    assert check["measurements"]["codec"] == "pcm_s24le"
    assert check["ai"] == {
        "status": "checked",
        "response": {"prediction": "Human Made"},
        "error": None,
    }


async def test_the_owner_and_admins_see_the_waveform_and_no_one_else(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    bea = await person("bea")
    admin = await person("root", admin=True)
    partner = await insert_partner(db, alice.id, first="Bea", last="Linked")
    await db.execute(
        "UPDATE partners SET linked_user_id = $1 WHERE id = $2", bea.id, partner
    )
    song = await insert_song(db, alice.id, partner_id=partner)
    await _check(db, song)
    await db.execute(
        "UPDATE song_audio_checks SET waveform_peaks = '[0.1, 0.5, 0.25]'::jsonb,"
        " waveform_rms = '[0.05, 0.354, 0.2]'::jsonb WHERE song_id = $1",
        song,
    )

    assert (await _one(client, alice, song))["audio_check"]["waveform_peaks"] == [
        0.1,
        0.5,
        0.25,
    ]
    assert (await _listed(client, alice))[song]["audio_check"]["waveform_peaks"] == [
        0.1,
        0.5,
        0.25,
    ]
    assert (await _one(client, alice, song))["audio_check"]["waveform_rms"] == [
        0.05,
        0.354,
        0.2,
    ]
    admin_listed = await _listed(client, admin, "/v1/admin/songs")
    assert admin_listed[song]["audio_check"]["waveform_peaks"] == [0.1, 0.5, 0.25]
    assert admin_listed[song]["audio_check"]["waveform_rms"] == [0.05, 0.354, 0.2]
    # The linked partner reads the song, but not its check or its waveform.
    assert (await _one(client, bea, song))["audio_check"] is None


async def test_a_song_without_a_waveform_reads_null_not_an_error(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    measured = await insert_song(db, alice.id)
    await _check(db, measured)
    pending = await insert_song(db, alice.id)

    listed = await _listed(client, alice)

    assert listed[measured]["audio_check"]["status"] == "checked"
    assert listed[measured]["audio_check"]["waveform_peaks"] is None
    assert listed[measured]["audio_check"]["waveform_rms"] is None
    assert listed[pending]["audio_check"]["status"] == "pending"
    assert listed[pending]["audio_check"]["waveform_peaks"] is None
    assert listed[pending]["audio_check"]["waveform_rms"] is None


async def test_peaks_stored_before_rms_still_read_with_rms_null(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)
    await _check(db, song)
    await db.execute(
        "UPDATE song_audio_checks SET waveform_peaks = '[0.4, 0.6]'::jsonb"
        " WHERE song_id = $1",
        song,
    )

    check = (await _one(client, alice, song))["audio_check"]

    assert check["waveform_peaks"] == [0.4, 0.6]
    assert check["waveform_rms"] is None


async def test_a_song_not_checked_yet_is_pending(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)

    check = (await _one(client, alice, song))["audio_check"]

    assert check["status"] == "pending"
    assert check["rules"] == [] and check["ai"] is None


async def test_flags_are_counted_and_carry_their_target(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)
    loud = _target("true_peak") + 2
    await _check(db, song, true_peak_dbtp=loud, bit_depth=16)

    check = (await _one(client, alice, song))["audio_check"]

    flagged = {r["rule_id"]: r for r in check["rules"] if r["status"] == "flag"}
    assert set(flagged) == {"true_peak", "bit_depth"}
    assert check["flagged"] == 2
    peak = flagged["true_peak"]
    assert (peak["measured"], peak["value"], peak["check"]) == (
        loud,
        _target("true_peak"),
        "at_most",
    )
    assert peak["unit"] == "dBTP"


async def test_a_file_that_could_not_be_measured_shows_its_error(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)
    await _check(
        db,
        song,
        error="download failed",
        codec=None,
        ai_status="not_asked",
        ai_response=None,
    )

    check = (await _one(client, alice, song))["audio_check"]

    assert (check["status"], check["error"]) == ("error", "download failed")
    assert check["rules"] == []
    assert check["ai"]["status"] == "not_asked"


async def test_a_new_standard_judges_the_stored_measurements_again(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)
    await _check(db, song)
    peak = next(r for r in STANDARD.rules if r.id == "true_peak")
    stricter = STANDARD.model_copy(
        update={
            "version": "next",
            "rules": tuple(
                r.model_copy(update={"value": r.value - 1}) if r is peak else r
                for r in STANDARD.rules
            ),
        }
    )
    monkeypatch.setattr(audio_standard, "load_standard", lambda: stricter)
    from api_deejaytools import song_audio_checks

    monkeypatch.setattr(song_audio_checks, "load_standard", lambda: stricter)

    check = (await _one(client, alice, song))["audio_check"]

    assert check["standard_version"] == "next"
    assert [r["rule_id"] for r in check["rules"] if r["status"] == "flag"] == [
        "true_peak"
    ]


async def test_the_list_shows_the_owner_their_own_checks_and_not_shared_songs(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    bea = await person("bea")
    partner = await insert_partner(db, alice.id, first="Bea", last="Linked")
    await db.execute(
        "UPDATE partners SET linked_user_id = $1 WHERE id = $2", bea.id, partner
    )
    shared = await insert_song(db, alice.id, partner_id=partner)
    own = await insert_song(db, bea.id)
    await _check(db, shared)
    await _check(db, own)

    bea_sees = await _listed(client, bea)
    alice_sees = await _listed(client, alice)

    assert bea_sees[shared]["shared_with_me"] is True
    assert bea_sees[shared]["audio_check"] is None
    assert bea_sees[own]["audio_check"]["status"] == "checked"
    assert alice_sees[shared]["audio_check"]["status"] == "checked"
    assert (await _one(client, bea, shared))["audio_check"] is None


async def test_an_admin_sees_every_songs_check_on_the_admin_list(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    admin = await person("root", admin=True)
    checked = await insert_song(db, alice.id)
    pending = await insert_song(db, alice.id)
    await _check(db, checked)

    listed = await _listed(client, admin, "/v1/admin/songs")

    assert listed[checked]["audio_check"]["status"] == "checked"
    assert listed[pending]["audio_check"]["status"] == "pending"
    assert "user_id" not in listed[checked]


async def test_without_the_scope_the_admin_list_shows_no_one_elses_checks(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    admin = await person("root", admin=True)
    mine = await insert_song(db, admin.id)
    theirs = await insert_song(db, alice.id)
    await db.execute(
        "DELETE FROM identity_role_scopes WHERE scope = 'deejaytools.audio-checks.read'"
    )
    try:
        listed = await _listed(client, admin, "/v1/admin/songs")
    finally:
        await db.execute(
            "INSERT INTO identity_role_scopes (role_name, scope)"
            " VALUES ('deejaytools-admin', 'deejaytools.audio-checks.read')"
        )

    assert listed[theirs]["audio_check"] is None
    assert listed[mine]["audio_check"]["status"] == "pending"


async def test_only_the_admin_role_holds_the_scope(db: asyncpg.Connection) -> None:
    roles = await db.fetch(
        "SELECT role_name FROM identity_role_scopes"
        " WHERE scope = 'deejaytools.audio-checks.read'"
    )

    assert [r["role_name"] for r in roles] == ["deejaytools-admin"]


async def test_other_song_routes_carry_no_check(
    client: httpx.AsyncClient, db: asyncpg.Connection, person: Callable
) -> None:
    alice = await person("alice")
    song = await insert_song(db, alice.id)
    await _check(db, song)

    res = await client.patch(
        f"/v1/songs/{song}", json={"routine_name": "New"}, headers=alice.headers
    )

    assert res.status_code == 200, res.text
    assert res.json()["data"]["audio_check"] is None
