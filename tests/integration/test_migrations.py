"""The migration runner, the baseline adoption path, and migration 002's seed."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from tests.integration.conftest import ROOT, TEST_DATABASE_URL, load_script

runner = load_script("apply_migrations")

SCRATCH_DB = "deejaytools_runner_test"


def _with_db(url: str, name: str) -> str:
    return urlunparse(urlparse(url)._replace(path=f"/{name}"))


@pytest.fixture
async def scratch() -> AsyncIterator[str]:
    """An empty database of its own, for runs that must start from nothing."""
    admin = await asyncpg.connect(_with_db(TEST_DATABASE_URL, "postgres"))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"')
        await admin.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
        yield _with_db(TEST_DATABASE_URL, SCRATCH_DB)
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)')
        await admin.close()


async def _build_like_production(url: str) -> None:
    """Apply the drizzle migration history production's schema was built by."""
    drizzle = ROOT / "conformance" / "drizzle"
    journal = json.loads((drizzle / "meta" / "_journal.json").read_text())
    conn = await asyncpg.connect(url)
    try:
        for entry in sorted(journal["entries"], key=lambda e: e["idx"]):
            async with conn.transaction():
                await conn.execute((drizzle / f"{entry['tag']}.sql").read_text())
    finally:
        await conn.close()


async def test_test_database_is_built_from_every_migration(database: str) -> None:
    conn = await asyncpg.connect(database)
    try:
        applied = [
            r["filename"]
            for r in await conn.fetch(
                "SELECT filename FROM schema_migrations ORDER BY filename"
            )
        ]
    finally:
        await conn.close()
    files = sorted(p.name for p in (ROOT / "migrations").glob("[0-9]*_*.sql"))
    assert applied == files
    assert applied[:2] == ["001_baseline.sql", "002_identity_store.sql"]


async def test_rerun_applies_nothing(database: str) -> None:
    conn = await asyncpg.connect(database)
    try:
        before = await conn.fetchval("SELECT count(*) FROM schema_migrations")
        assert await runner._run(database, False, set()) == 0
        assert await conn.fetchval("SELECT count(*) FROM schema_migrations") == before
    finally:
        await conn.close()


async def test_production_adopts_baseline_without_running_it(scratch: str) -> None:
    """ADR-0009 point 3: bootstrap marks 001 applied and runs everything after it."""
    await _build_like_production(scratch)
    exclude = {
        p.name
        for p in (ROOT / "migrations").glob("[0-9]*_*.sql")
        if p.name != "001_baseline.sql"
    }

    assert await runner._run(scratch, True, exclude) == 0

    conn = await asyncpg.connect(scratch)
    try:
        rows = {
            r["filename"]: r["duration_ms"]
            for r in await conn.fetch(
                "SELECT filename, duration_ms FROM schema_migrations"
            )
        }
        identity_tables = await conn.fetchval(
            "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'identity_%'"
        )
        users_columns = {
            r["column_name"]
            for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'users'"
            )
        }
        issuers = await conn.fetchval("SELECT count(*) FROM identity_issuers")
    finally:
        await conn.close()
    assert rows["001_baseline.sql"] is None  # marked, never run
    assert rows["002_identity_store.sql"] is not None  # run
    assert identity_tables == 7
    assert users_columns == {
        "id",
        "email",
        "display_name",
        "first_name",
        "last_name",
        "created_at",
        "updated_at",
    }
    # The issuer is per environment: the backfill and sync write it, not 002.
    assert issuers == 0


async def test_bootstrap_without_exclude_list_is_refused(scratch: str) -> None:
    with pytest.raises(RuntimeError, match="BOOTSTRAP_EXCLUDE"):
        await runner._run(scratch, True, set())
    conn = await asyncpg.connect(scratch)
    try:
        marked = await conn.fetchval("SELECT count(*) FROM schema_migrations")
    finally:
        await conn.close()
    assert marked == 0


async def test_bootstrap_with_unknown_exclude_is_refused(scratch: str) -> None:
    with pytest.raises(RuntimeError, match="not migrations"):
        await runner._run(scratch, True, {"002_identity_stor.sql"})


def test_no_default_exclude_list() -> None:
    assert runner._parse_bootstrap_exclude(None) == set()
    assert runner._parse_bootstrap_exclude(" a.sql , b.sql ") == {"a.sql", "b.sql"}


async def test_identity_store_seed_matches_adr_007(database: str) -> None:
    conn = await asyncpg.connect(database)
    try:
        scopes = await conn.fetch(
            "SELECT role_name, scope FROM identity_role_scopes ORDER BY scope"
        )
    finally:
        await conn.close()
    by_role: dict[str, set[str]] = {}
    for r in scopes:
        by_role.setdefault(r["role_name"], set()).add(r["scope"])
    assert set(by_role) == {
        "deejaytools-dancer",
        "deejaytools-admin",
        "deejaytools-event-coordinator",
        "deejaytools-event-dj",
        "deejaytools-event-routines",
        "deejaytools-event-manager",
        "deejaytools-worker",
        "deejaytools-platform",
        "deejaytools-developer",
    }
    # Migration 045: the worker machine's one scope, held by no person's role.
    assert by_role["deejaytools-worker"] == {"deejaytools.worker.run"}
    # Migration 047: a platform reads events; a developer manages keys. No
    # other role, the admin's included, holds either scope.
    assert by_role["deejaytools-platform"] == {"deejaytools.platform.read"}
    assert by_role["deejaytools-developer"] == {"deejaytools.keys.write"}
    others = set().union(
        *(
            scopes
            for role, scopes in by_role.items()
            if role not in {"deejaytools-platform", "deejaytools-developer"}
        )
    )
    assert not others & {"deejaytools.platform.read", "deejaytools.keys.write"}
    assert len(by_role["deejaytools-dancer"]) == 16
    assert len(by_role["deejaytools-admin"]) == 26
    assert not by_role["deejaytools-dancer"] & by_role["deejaytools-admin"]
    assert "deejaytools.delegation.act" in by_role["deejaytools-admin"]
    assert {"deejaytools.staff.read", "deejaytools.staff.write"} <= by_role[
        "deejaytools-admin"
    ]
    assert {
        "deejaytools.registrations.read",
        "deejaytools.registrations.write",
    } <= by_role["deejaytools-admin"]
    # Migration 012: moving an entry between divisions is the admin's only.
    assert "deejaytools.entries.write" in by_role["deejaytools-admin"]
    # Migration 020: the FX pool, and its categories the admin's only.
    assert {
        "deejaytools.fx.read",
        "deejaytools.fx.write",
        "deejaytools.fx-categories.write",
    } <= by_role["deejaytools-admin"]
    # Migration 026: DJ song lists.
    assert {
        "deejaytools.dj-songs.read",
        "deejaytools.dj-songs.write",
    } <= by_role["deejaytools-admin"]
    # Migration 036: every song's audio check, the admin's only.
    assert "deejaytools.audio-checks.read" in by_role["deejaytools-admin"]
    # Migration 039: every event's Drive folder link.
    assert "deejaytools.drive-folder.read" in by_role["deejaytools-admin"]


async def test_event_staff_roles_seed_matches_adr_0012(database: str) -> None:
    conn = await asyncpg.connect(database)
    try:
        scopes = await conn.fetch(
            "SELECT role_name, scope FROM identity_role_scopes"
            " WHERE role_name LIKE 'deejaytools-event-%'"
        )
    finally:
        await conn.close()
    by_role: dict[str, set[str]] = {}
    for r in scopes:
        by_role.setdefault(r["role_name"], set()).add(r["scope"])
    dj = {
        "deejaytools.entries.read",
        "deejaytools.fx.read",
        "deejaytools.dj-songs.write",
        "deejaytools.drive-folder.read",
    }
    routines = {
        "deejaytools.entries.read",
        "deejaytools.fx.read",
        "deejaytools.queue.read",
        "deejaytools.queue.manage",
        "deejaytools.runs.read",
        "deejaytools.delegation.act",
        "deejaytools.drive-folder.read",
    }
    # Migration 011: the coordinator and event manager manage the event's
    # registration list. Migration 014: the DJ changes neither it nor the
    # event's sessions; the event manager does both. Migration 020: every
    # staff role reads the FX pool; the event manager adds to it. Migration
    # 026: DJs and event managers keep their own song lists; the event
    # manager reads everyone's. Migration 039: Routines runs the floor
    # trials and the DJ does not; the roles the Drive folder is shared with
    # read its link.
    assert by_role == {
        "deejaytools-event-coordinator": {
            "deejaytools.entries.read",
            "deejaytools.registrations.write",
            "deejaytools.fx.read",
        },
        "deejaytools-event-dj": dj,
        "deejaytools-event-routines": routines,
        "deejaytools-event-manager": dj
        | routines
        | {
            "deejaytools.registrations.write",
            "deejaytools.sessions.write",
            "deejaytools.events.write",
            "deejaytools.staff.read",
            "deejaytools.staff.write",
            "deejaytools.fx.write",
            "deejaytools.dj-songs.read",
        },
    }
