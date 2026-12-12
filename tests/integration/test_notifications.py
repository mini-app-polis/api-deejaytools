"""Discord notifications (services/notifications.py) over the real app and database.

Every post is captured at the library's transport (``discord.post_webhook``),
so the whole path runs — the middleware, the ORM listeners, the activity
feed's rows and the scheduler step that posts them, webhook resolution from
Settings — and nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import asyncpg
import httpx
import pytest
import respx
from mini_app_polis import activity, discord
from sqlalchemy.ext.asyncio import AsyncSession

from api_deejaytools import errors
from api_deejaytools.clock import now_ms
from api_deejaytools.config import get_settings
from api_deejaytools.database import get_sessionmaker
from api_deejaytools.errors import ErrorCode, api_error
from api_deejaytools.main import app
from api_deejaytools.models import Song
from api_deejaytools.routers import auth as auth_router
from api_deejaytools.routers import teams
from api_deejaytools.services import (
    activity_feed,
    change_feed,
    drive_jobs,
    notifications,
    scheduler,
    session_tick,
    song_builds,
)
from api_deejaytools.services.song_builds import completion, failure

from .conftest import Clerk, bearer
from .queue_helpers import dancer_pair, insert_floor_session, insert_partner
from .test_checkins import _body as checkin_body
from .test_checkins import _waiting_session
from .test_drive_jobs_processor import (
    FakeDrive as FakeJobDrive,
)
from .test_drive_jobs_processor import (
    Sentry,
    add_job,
    seed_submission,
    session,  # noqa: F401 - fixture
)
from .test_events import _create as create_event
from .test_song_uploads import (
    MP3,
    FakeDrive,
    _partner,
    _send,
    _upload,
    fake_drive,  # noqa: F401 - fixture
)

ERRORS_URL = "https://discord.test/api/webhooks/1/errors"
ACTIVITY_URL = "https://discord.test/api/webhooks/2/activity"


class Posts:
    """Messages handed to the Discord transport, by channel."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def post_webhook(self, url: str, **kwargs: Any) -> bool:
        self.sent.append({"url": url, **kwargs})
        return True

    async def channel(self, name: str) -> list[dict[str, Any]]:
        """The embeds posted to ``name``, once every delivery has finished."""
        await song_builds.wait_for_builds()
        await activity.wait_for_deliveries()
        return [
            embed
            for post in self.sent
            if post["channel"] == name
            for embed in post["json"]["embeds"]
        ]

    async def changes(self) -> list[dict[str, Any]]:
        """The change feed's messages, once everyone is quiet for a minute."""
        await song_builds.wait_for_builds()
        await activity_feed.post_due(
            get_sessionmaker(), now=now_ms() + change_feed.QUIET_MS + 1
        )
        return [
            e
            for e in await self.channel(discord.CHANNEL_ACTIVITY)
            if not e["title"].startswith("feedback")
        ]

    async def lines(self) -> list[str]:
        """Every line of the change feed's messages, in order."""
        return [
            line for e in await self.changes() for line in e["description"].split("\n")
        ]

    async def songs_added(self) -> list[str]:
        """The "song added" lines, without their Drive link."""
        return [
            line.split(" · [Drive file]")[0]
            for line in await self.lines()
            if line.startswith(("🎵 added", "🎵 uploaded"))
        ]


@pytest.fixture
def discord_posts(monkeypatch: pytest.MonkeyPatch) -> Posts:
    """Webhooks configured for errors and activity, posts captured."""
    settings = get_settings()
    # The channels are production's: nothing is posted from anywhere else.
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_URL_ERRORS", ERRORS_URL)
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_URL_ACTIVITY", ACTIVITY_URL)
    posts = Posts()
    monkeypatch.setattr(discord, "post_webhook", posts.post_webhook)
    return posts


async def _named(db: asyncpg.Connection, who: Any, first: str, last: str) -> None:
    await db.execute(
        "UPDATE users SET first_name = $2, last_name = $3 WHERE id = $1",
        who.id,
        first,
        last,
    )


# --- song added -------------------------------------------------------------------


async def test_successful_build_announces_one_song_added(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    jane = await person("jane")
    await _named(db, jane, "Jane", "Doe")
    partner = await _partner(client, jane)
    song = await _upload(client, jane, routine_name="Ballad", partner_id=partner)

    # One message for Jane's minute: the partner she added, then the song,
    # announced by its build rather than by the upload's own writes.
    (message,) = await discord_posts.changes()
    assert message["title"] == "Jane Doe"
    assert message["description"] == (
        "👤 added partner Pat Partner\n"
        "🎵 added 'Ballad' (Classic, with Pat Partner) · "
        "[Drive file](https://drive.google.com/file/d/file-1/view)"
    )
    assert message["footer"]["text"] == "api-deejaytools"
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    assert await db.fetchval(
        "SELECT drive_file_id FROM songs WHERE id = $1", song["id"]
    )


async def test_upload_for_names_both_people(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    admin = await person("admin", admin=True)
    await _named(db, admin, "Org", "Anizer")
    target = await person("target")
    await _named(db, target, "John", "Smith")
    partner = await insert_partner(db, target.id)
    await _upload(
        client,
        admin,
        routine_name="Show",
        on_behalf_of_user_id=target.id,
        partner_id=partner,
    )
    await _upload(client, target, routine_name="Own", partner_id=partner)

    by_title = {
        e["title"]: e["description"].split(" · ")[0]
        for e in await discord_posts.changes()
    }
    assert by_title == {
        "John Smith": "🎵 added 'Own' (Classic, with Bob Jones)",
        "Org Anizer": "🎵 uploaded 'Show' for John Smith (Classic, with Bob Jones)",
    }


async def test_upload_for_survives_a_resumed_build(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    """The uploader is staged with the bytes (migration 004), so a build the
    scheduler resumes long after the request still names both people."""
    admin = await person("admin", admin=True)
    await _named(db, admin, "Org", "Anizer")
    target = await person("target")
    fake_drive.fail_upload = RuntimeError("Drive is down")
    fake_drive.gate = asyncio.Event()
    song = await _upload(
        client,
        admin,
        routine_name="Show",
        on_behalf_of_user_id=target.id,
        partner_id=await insert_partner(db, target.id),
    )
    assert await db.fetchval("SELECT uploaded_by_user_id FROM song_uploads") == admin.id
    # Submitted while building, so the failed build is kept for a retry.
    event = await client.post(
        "/v1/events",
        json={"name": "Open", "start_date": "2026-05-01", "end_date": "2026-05-02"},
        headers=admin.headers,
    )
    res = await client.post(
        "/v1/event-song-submissions",
        json={"event_id": event.json()["data"]["id"], "song_id": song["id"]},
        headers=target.headers,
    )
    assert res.status_code == 201, res.text
    fake_drive.gate.set()
    await song_builds.wait_for_builds()
    assert await discord_posts.songs_added() == []
    # A retried failure is not a fault until it gives up.
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []

    fake_drive.fail_upload = None
    await db.execute("UPDATE song_uploads SET next_attempt_at = 0")
    async with get_sessionmaker()() as s:
        assert await song_builds.process_song_uploads(s) == 1
    assert await discord_posts.songs_added() == [
        "🎵 uploaded 'Show' for Target (Classic, with Bob Jones)"
    ]


async def test_portal_and_managed_details() -> None:
    phrase = activity_feed.song_added_phrase
    assert (
        phrase(
            {
                "routine": "R",
                "division": "Team",
                "partner": "Jt Swing",
                "partner_kind": "team",
            }
        )
        == "added 'R' (Team, team Jt Swing)"
    )
    assert (
        phrase({"partner": "Formation", "partner_kind": "other"})
        == "added a song (as Formation)"
    )
    assert (
        phrase(
            {"routine": "R*", "division": "ProAm", "managed": "Lee Lead & Fay Follow"}
        )
        == "added 'R\\*' (ProAm, managed partnership Lee Lead & Fay Follow)"
    )
    assert notifications.person_name(" ", None, "", "Disp") == "Disp"
    assert notifications.person_name(None, None) == "someone"


async def test_failed_build_reports_a_fault_and_announces_nothing(
    client: httpx.AsyncClient,
    person: Callable,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    fake_drive.fail_upload = RuntimeError("bucket secret-name refused")
    jane = await person("jane")
    song = await _upload(client, jane, routine_name="Ballad")

    assert await discord_posts.songs_added() == []
    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    # Labelled: ENVIRONMENT=test is not production, and the errors channel
    # is shared with production.
    assert fault["title"] == "fault · background"
    assert fault["description"] == (
        f"`song build {song['id']} · failed, song removed`\n```RuntimeError```"
    )
    assert "secret" not in str(fault)
    assert fault["footer"]["text"] == "api-deejaytools · production"


class _SentryWithIds(Sentry):
    """The Sentry stand-in, answering each capture with an event id."""

    def capture_exception(self, exc: BaseException) -> str:  # type: ignore[override]
        super().capture_exception(exc)
        return f"evt-{len(self.captured)}"


async def test_removed_song_fault_carries_its_sentry_id(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    """The failure a person notices is a Sentry event, and Discord links it."""
    sentry = _SentryWithIds()
    for module in (completion, failure):
        monkeypatch.setattr(module, "sentry_sdk", sentry)
    fake_drive.fail_upload = RuntimeError("bucket secret-name refused")
    jane = await person("jane")
    song = await _upload(client, jane, routine_name="Ballad")

    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["description"] == (
        f"`song build {song['id']} · failed, song removed`\n"
        "```RuntimeError · sentry evt-1```"
    )
    ((_exc, scope),) = sentry.captured
    assert scope.tags == {"subsystem": "song_builds"}
    assert scope.contexts["song_build"]["song_id"] == song["id"]


async def test_song_deleted_mid_build_announces_nothing(
    client: httpx.AsyncClient,
    person: Callable,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    jane = await person("jane")
    fake_drive.gate = asyncio.Event()
    song = await _upload(client, jane)
    deleted = await client.delete(f"/v1/songs/{song['id']}", headers=jane.headers)
    fake_drive.gate.set()
    assert deleted.status_code == 204, deleted.text
    assert await discord_posts.songs_added() == []


@pytest.mark.parametrize("broken", ["song_added_text", "record_song_added"])
async def test_a_broken_announcement_does_not_fail_the_build(
    broken: str,
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Composing or registering "song added" raises after the file is in
    Drive: the song stays, built, and simply goes unannounced."""

    def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("announcement bug")

    target = completion if broken == "song_added_text" else notifications
    monkeypatch.setattr(target, broken, boom)
    jane = await person("jane")
    song = await _upload(client, jane, routine_name="Ballad")

    assert await discord_posts.songs_added() == []
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    assert (
        await db.fetchval("SELECT drive_file_id FROM songs WHERE id = $1", song["id"])
        == "file-1"
    )
    assert await db.fetchval("SELECT count(*) FROM song_uploads") == 0
    assert fake_drive.soft_deleted == []


async def test_announcement_on_a_rolled_back_transaction_is_dropped(
    db: asyncpg.Connection, discord_posts: Posts
) -> None:
    async with get_sessionmaker()() as s:
        notifications.record_song_added(s, "u1", {"routine": "never happened"})
        await s.get(Song, "nothing")
        await s.rollback()
        # Nor does it ride on the session's next, unrelated commit.
        await s.commit()
    assert await db.fetchval("SELECT count(*) FROM activity_feed") == 0
    assert await discord_posts.changes() == []


async def test_announcement_before_any_query_does_not_outlive_a_close(
    db: asyncpg.Connection, discord_posts: Posts
) -> None:
    """On an AsyncSession over Postgres: registered before the session did
    anything, then closed — it must not post on the session's next commit."""
    s = get_sessionmaker()()
    notifications.record_song_added(s, "u1", {"routine": "never happened"})
    await s.close()
    await s.get(Song, "nothing")
    await s.commit()
    await s.close()
    assert await db.fetchval("SELECT count(*) FROM activity_feed") == 0
    assert await discord_posts.changes() == []


# --- the change feed --------------------------------------------------------------


async def test_rollup_names_the_caller_and_leaves_out_bookkeeping(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    discord_posts: Posts,
) -> None:
    jane = await person("jane")  # sync: not in the feed
    created = await client.post(
        "/v1/teams", json={"identifier": "Jt Swing"}, headers=jane.headers
    )
    assert created.status_code == 201
    listed = await client.get("/v1/teams", headers=jane.headers)  # audit row only
    assert listed.status_code == 200

    # Even a principal whose display name is their email (as provisioning
    # sets it) is named by their first and last name, never the email: the
    # channel is shared.
    await db.execute(
        "UPDATE identity_principals SET display_name = 'jane@example.test', "
        "email = 'jane@example.test' WHERE subject = $1",
        jane.id,
    )
    await client.post("/v1/teams", json={"identifier": "Two"}, headers=jane.headers)

    # One person's minute is one message, titled with their name.
    (change,) = await discord_posts.changes()
    assert change["title"] == "Jane"
    assert change["description"] == (
        "👥 created team 'Jt Swing'\n👥 created team 'Two'"
    )
    assert "identity" not in str(change)
    assert change["footer"]["text"] == "api-deejaytools"
    assert "@" not in str(change)


async def test_a_person_with_no_name_is_shown_by_their_id(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    discord_posts: Posts,
) -> None:
    jane = await person("jane")
    await db.execute(
        "UPDATE users SET first_name = NULL, last_name = '  ', "
        "display_name = 'jane@example.test' WHERE id = $1",
        jane.id,
    )
    created = await client.post(
        "/v1/teams", json={"identifier": "Jt Swing"}, headers=jane.headers
    )
    assert created.status_code == 201
    (change,) = await discord_posts.changes()
    assert change["title"] == jane.id
    assert "@" not in str(change)


async def test_a_failed_name_read_shows_the_id(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    jane = await person("jane")

    async def broken(user_id: str) -> str | None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(notifications, "user_display_name", broken)
    created = await client.post(
        "/v1/teams", json={"identifier": "Jt Swing"}, headers=jane.headers
    )
    assert created.status_code == 201
    (change,) = await discord_posts.changes()
    assert change["title"] == jane.id


async def test_rolled_back_request_reports_no_change(
    client: httpx.AsyncClient,
    person: Callable,
    discord_posts: Posts,
) -> None:
    jane = await person("jane")
    first = await client.post(
        "/v1/teams", json={"identifier": "One"}, headers=jane.headers
    )
    second = await client.post(
        "/v1/teams", json={"identifier": "Two"}, headers=jane.headers
    )
    # Renaming onto an existing name: the UPDATE runs, fails, rolls back.
    clash = await client.patch(
        f"/v1/teams/{second.json()['data']['id']}",
        json={"identifier": "One"},
        headers=jane.headers,
    )
    assert clash.status_code == 409, clash.text
    assert first.status_code == 201
    (change,) = await discord_posts.changes()
    # The rename is not in it.
    assert change["description"] == "👥 created team 'One'\n👥 created team 'Two'"
    assert (
        await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    )  # a 4xx is not a fault


async def test_operator_queue_changes_are_reported(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    discord_posts: Posts,
) -> None:
    admin = await person("admin", admin=True)
    await add_job(db, status="failed", attempts=10, submission_id=None, kind="trash")
    res = await client.post("/v1/admin/drive-jobs/job_1/retry", headers=admin.headers)
    assert res.status_code == 200, res.text
    (change,) = await discord_posts.changes()
    assert change["description"] == "⚙️ Drive jobs · 1 bulk write"


async def test_change_feed_can_be_switched_off(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    """NOTIFY_DATA_CHANGES mutes the change feed only: song added still posts."""
    monkeypatch.setattr(get_settings(), "NOTIFY_DATA_CHANGES", False)
    jane = await person("jane")
    created = await client.post(
        "/v1/teams", json={"identifier": "Jt Swing"}, headers=jane.headers
    )
    assert created.status_code == 201
    await _upload(client, jane, routine_name="Ballad")

    # The team is not in it; the song is.
    assert await discord_posts.songs_added() == [
        "🎵 added 'Ballad' (Classic, with Pat Partner)"
    ]
    assert "team" not in str(await discord_posts.changes())


async def test_synthetic_check_ins_are_not_news(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    discord_posts: Posts,
) -> None:
    """An admin's test injection writes users, partners, pairs and check-ins;
    none of it is dancers arriving, so none of it is in the shared feed."""
    admin = await person("admin", admin=True)
    session_id = await insert_floor_session(db, divisions=(("Classic", True, 0),))
    injected = await client.post(
        "/v1/admin/checkins",
        json={
            "sessionId": session_id,
            "divisionName": "Classic",
            "leaderFirstName": "Test",
            "leaderLastName": "Leader",
            "followerFirstName": "Test",
            "followerLastName": "Follower",
        },
        headers=admin.headers,
    )
    assert injected.status_code == 201, injected.text
    removed = await client.delete("/v1/admin/checkins/test", headers=admin.headers)
    assert removed.status_code == 200, removed.text

    assert await discord_posts.changes() == []


@pytest.mark.parametrize(
    "path",
    [
        "/v1/checkins",
        "/v1/checkins/chk_1",
        "/v1/queue/promote",
        "/v1/queue/complete",
        "/v1/queue/incomplete",
        "/v1/queue/move-down",
        "/v1/queue/withdraw",
    ],
)
def test_live_floor_paths_report_faults_only(path: str) -> None:
    assert activity.is_excluded(path, notifications.CHANGES_NOT_REPORTED)


async def _commit_changes_with_cascades(
    client: httpx.AsyncClient, admin: Any, db: asyncpg.Connection
) -> None:
    """Writes the contract suite makes: create, and cascade deletes."""
    pid = await _partner(client, admin)
    removed = await client.delete(f"/v1/partners/{pid}", headers=admin.headers)
    assert removed.status_code == 204, removed.text
    event = await create_event(client, admin)
    await db.execute(
        "INSERT INTO sessions (id, event_id, name, checkin_opens_at,"
        " floor_trial_starts_at, floor_trial_ends_at, created_at)"
        " VALUES ('sess1', $1, 'S', 1, 2, 3, 1)",
        event["id"],
    )
    gone = await client.delete(f"/v1/events/{event['id']}", headers=admin.headers)
    assert gone.status_code == 200, gone.text


async def test_development_posts_no_data_changes(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    """DISCORD_NOTIFY_EVENTS' default leaves data_changed out of development."""
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "development")
    admin = await person("admin", admin=True)
    await _commit_changes_with_cascades(client, admin, db)
    assert await discord_posts.changes() == []
    # Claimed all the same, so development's rows do not pile up.
    assert (
        await db.fetchval("SELECT count(*) FROM activity_feed WHERE posted_at IS NULL")
        == 0
    )


async def test_production_posts_the_same_data_changes(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    admin = await person("admin", admin=True)
    await _commit_changes_with_cascades(client, admin, db)
    lines = await discord_posts.lines()
    # The cascades are said by what caused them, never as bulk statements.
    assert lines == [
        "👤 added partner Pat Partner",
        "🗑️ removed partner Pat Partner",
        "📅 created event Swing Fling (2026-05-01 – 2026-05-03)",
        "🗑️ deleted event Swing Fling",
    ]


async def test_development_posts_nothing(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "development")
    monkeypatch.setenv("ENVIRONMENT", "development")
    jane = await person("jane")

    async def broken(*_: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(teams, "_load_owned", broken)
    res = await client.patch(
        "/v1/teams/t1", json={"identifier": "X"}, headers=jane.headers
    )
    assert res.status_code == 500
    # The channels are production's record; development's faults stay in
    # its logs.
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []


async def test_a_fault_left_out_of_the_list_is_not_posted(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(
        settings, "DISCORD_NOTIFY_EVENTS", {"production": [notifications.DATA_CHANGED]}
    )
    jane = await person("jane")

    async def broken(*_: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(teams, "_load_owned", broken)
    res = await client.patch(
        "/v1/teams/t1", json={"identifier": "X"}, headers=jane.headers
    )
    assert res.status_code == 500
    created = await client.post(
        "/v1/teams", json={"identifier": "Kept"}, headers=jane.headers
    )
    assert created.status_code == 201
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    assert len(await discord_posts.changes()) == 1


def test_session_changes_are_still_reported() -> None:
    """Prefix matching, not substring: a session's status is still news."""
    for path in ("/v1/sessions/s1/status", "/v1/checkins-export", "/v1/queues"):
        assert not activity.is_excluded(path, notifications.CHANGES_NOT_REPORTED)


async def test_a_check_in_is_not_news(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    discord_posts: Posts,
) -> None:
    me = await person()
    d = await dancer_pair(db, user_id=me.id)
    session_id = await _waiting_session(db, divisions=(("Classic", True, 1),))
    res = await client.post(
        "/v1/checkins", json=checkin_body(session_id, d), headers=me.headers
    )
    assert res.status_code == 201, res.text

    assert await discord_posts.changes() == []


# --- feedback ---------------------------------------------------------------------


def _feedback_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Brevo key and both feedback addresses, so feedback is emailed."""
    settings = get_settings()
    monkeypatch.setattr(settings, "BREVO_API_KEY", "key")
    monkeypatch.setattr(settings, "FEEDBACK_FROM_EMAIL", "feedback@example.test")
    monkeypatch.setattr(settings, "FEEDBACK_TO_EMAIL", "maintainer@example.test")


async def _feedback(client: httpx.AsyncClient, **extra: Any) -> httpx.Response:
    return await client.post(
        "/v1/feedback",
        json={
            "type": "bug",
            "subject": "Queue *froze* @everyone",
            "message": "It stopped at 3pm. Call me.",
            "contactName": "Jane Doe",
            "contactEmail": "jane@example.test",
            **extra,
        },
    )


async def test_feedback_posts_its_type_and_subject_only(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    monkeypatch.setattr(get_settings(), "BREVO_API_KEY", None)
    res = await _feedback(client)
    assert res.status_code == 201

    (post,) = (p for p in discord_posts.sent if p["context"] == "feedback")
    assert post["channel"] == discord.CHANNEL_ACTIVITY
    assert post["json"]["allowed_mentions"] == {"parse": []}
    (embed,) = await discord_posts.channel(discord.CHANNEL_ACTIVITY)
    assert embed["title"] == "feedback · bug"
    assert embed["description"] == (
        "Queue \\*froze\\* @everyone\n"
        "saved, not emailed: no Brevo key or feedback address is set"
    )
    # The channel is production's own: the environment would say nothing.
    assert embed["footer"]["text"] == "api-deejaytools"
    # The sender and their message go by email, never to the shared channel.
    for private in ("Jane", "jane@example.test", "3pm"):
        assert private not in str(post)


async def test_emailed_feedback_says_so(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    _feedback_key(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        router.post("https://api.brevo.com/v3/smtp/email").mock(
            return_value=httpx.Response(201, json={"messageId": "<m@brevo>"})
        )
        res = await _feedback(client, screenshot="data:image/png;base64,iVBORw0KGgo=")
    assert res.status_code == 201

    (embed,) = await discord_posts.channel(discord.CHANNEL_ACTIVITY)
    assert embed["description"].endswith(
        "\nwith a screenshot\nemailed to the maintainer"
    )


async def test_feedback_brevo_refused_is_kept_and_a_fault(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    _feedback_key(monkeypatch)
    with respx.mock(assert_all_called=False) as router:
        router.post("https://api.brevo.com/v3/smtp/email").mock(
            return_value=httpx.Response(401, json={"code": "unauthorized"})
        )
        res = await _feedback(client)
    # Saved, so accepted: the email is retried by the scheduler.
    assert res.status_code == 201

    (embed,) = await discord_posts.channel(discord.CHANNEL_ACTIVITY)
    assert embed["description"].endswith(
        "\nsaved; the email failed and will be retried"
    )
    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert "feedback · email" in str(fault)
    # The fault names the reason's type, never the message.
    for private in ("Jane", "jane@example.test", "3pm"):
        assert private not in str(fault)


# --- faults -----------------------------------------------------------------------


async def test_unhandled_exception_posts_its_type_not_its_text(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    jane = await person("jane")

    async def broken(*_: Any) -> Any:
        raise RuntimeError("SELECT * FROM users WHERE email = 'jane@secret'")

    monkeypatch.setattr(teams, "_load_owned", broken)
    res = await client.patch(
        "/v1/teams/t1", json={"identifier": "X"}, headers=jane.headers
    )
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL"  # the envelope, as before

    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["title"] == "fault · 500"
    assert fault["description"] == "`PATCH /v1/teams/t1`\n```RuntimeError```"
    assert "secret" not in str(fault)
    assert fault["footer"]["text"] == f"{jane.id} · api-deejaytools · production"


async def test_a_client_gone_mid_upload_is_499_not_a_fault(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    """A phone that drops off mid-chunk: Starlette raises ClientDisconnect
    inside request.form(). Answered 499, with no Sentry event and no fault."""
    jane = await person("jane")
    sentry = Sentry()
    monkeypatch.setattr(errors, "sentry_sdk", sentry)
    boundary = "b0undary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="upload_id"\r\n\r\n'
        f"{uuid.uuid4()}\r\n--{boundary}\r\n"
    ).encode()
    messages = [
        {"type": "http.request", "body": head, "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/songs/upload/chunk",
        "raw_path": b"/v1/songs/upload/chunk",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"authorization", jane.headers["Authorization"].encode()),
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
            (b"content-length", b"1000000"),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    await app(scope, receive, send)

    (start,) = (m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 499
    assert sentry.captured == []
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []


async def test_sync_fault_names_the_verified_subject_not_the_body_email(
    client: httpx.AsyncClient,
    clerk: Clerk,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    """The body's email is unverified text the caller chose; the footer
    carries the subject the token proved."""

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("provisioning failed")

    monkeypatch.setattr(auth_router, "provision_principal", broken)
    uid = f"user_{uuid.uuid4().hex[:24]}"
    res = await client.post(
        "/v1/auth/sync",
        json={"email": "someone.else@spoof.test"},
        headers=bearer(clerk.token(uid)),
    )
    assert res.status_code == 500

    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["footer"]["text"] == f"{uid} · api-deejaytools · production"
    assert "spoof" not in str(fault)


async def test_server_error_answer_posts_its_code(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    jane = await person("jane")

    async def failing(*_: Any) -> Any:
        raise api_error(500, ErrorCode.INTERNAL, "Failed to load jane@secret")

    monkeypatch.setattr(teams, "_load_owned", failing)
    res = await client.patch(
        "/v1/teams/t1", json={"identifier": "X"}, headers=jane.headers
    )
    assert res.status_code == 500
    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["description"] == "`PATCH /v1/teams/t1`\n```ApiError INTERNAL```"


async def test_song_build_that_gives_up_posts_once(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
) -> None:
    """A submitted song is kept and retried; only giving up is a fault."""
    admin = await person("admin", admin=True)
    jane = await person("jane")
    fake_drive.fail_upload = RuntimeError("Drive is down")
    fake_drive.gate = asyncio.Event()
    song = await _upload(client, jane)
    event = await client.post(
        "/v1/events",
        json={"name": "Open", "start_date": "2026-05-01", "end_date": "2026-05-02"},
        headers=admin.headers,
    )
    await client.post(
        "/v1/event-song-submissions",
        json={"event_id": event.json()["data"]["id"], "song_id": song["id"]},
        headers=jane.headers,
    )
    fake_drive.gate.set()
    await song_builds.wait_for_builds()
    await db.execute(
        "UPDATE song_uploads SET next_attempt_at = 0, attempts = $1",
        failure.MAX_ATTEMPTS - 1,
    )
    async with get_sessionmaker()() as s:
        assert await song_builds.process_song_uploads(s) == 1

    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["description"] == (
        f"`song build {song['id']} · gave up after 10 attempts`\n```RuntimeError```"
    )
    assert await db.fetchval("SELECT status FROM song_uploads") == "failed"


def _lose_claim_after_first_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_mine`` matches for the first read, then as if another build had
    taken the claim: the guarded write that follows matches no row."""
    real = failure._mine
    calls = {"n": 0}

    def mine(song_id: str, claim: str) -> list[Any]:
        calls["n"] += 1
        return real(song_id, claim if calls["n"] == 1 else "taken-over")

    monkeypatch.setattr(failure, "_mine", mine)


async def _held_build(
    client: httpx.AsyncClient, who: Any, db: asyncpg.Connection, drive: FakeDrive
) -> tuple[str, str]:
    """A song whose build is running (held at the Drive upload): id, claim."""
    drive.gate = asyncio.Event()
    song = await _upload(client, who)
    await asyncio.sleep(0.05)
    claim = await db.fetchval("SELECT claim_id FROM song_uploads")
    return song["id"], claim


async def test_failure_cleanup_that_lost_its_claim_reports_nothing(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guarded delete removed nothing, so no "failed, song removed"."""
    jane = await person("jane")
    song_id, claim = await _held_build(client, jane, db, fake_drive)
    with monkeypatch.context() as m:
        _lose_claim_after_first_read(m)
        await failure._on_failure(get_sessionmaker(), song_id, claim, RuntimeError("x"))
    assert await db.fetchval("SELECT count(*) FROM songs WHERE id = $1", song_id) == 1
    row = await db.fetchrow("SELECT status, attempts FROM song_uploads")
    assert dict(row) == {"status": "running", "attempts": 0}

    fake_drive.gate.set()  # the build that owns it carries on
    assert len(await discord_posts.songs_added()) == 1
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    assert fake_drive.soft_deleted == []


async def test_retry_that_lost_its_claim_does_not_give_up(
    client: httpx.AsyncClient,
    person: Callable,
    db: asyncpg.Connection,
    fake_drive: FakeDrive,  # noqa: F811
    discord_posts: Posts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the last attempt, a guarded update that hit no row is not "gave
    up": the run that took the claim over owns that report (and Sentry's)."""
    sentry = Sentry()
    for module in (completion, failure):
        monkeypatch.setattr(module, "sentry_sdk", sentry)
    jane = await person("jane")
    song_id, claim = await _held_build(client, jane, db, fake_drive)
    await db.execute("UPDATE song_uploads SET attempts = $1", failure.MAX_ATTEMPTS - 1)
    with monkeypatch.context() as m:
        _lose_claim_after_first_read(m)
        await failure._schedule_retry(
            get_sessionmaker(), song_id, claim, RuntimeError("x")
        )
    assert sentry.captured == []
    assert await db.fetchval("SELECT status FROM song_uploads") == "running"

    fake_drive.gate.set()
    await song_builds.wait_for_builds()
    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []


async def test_superseded_drive_job_failure_reports_nothing(
    db: asyncpg.Connection,
    session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    """The lease ran out mid-run and the job was reclaimed: this run's
    guarded update matches no row, so it must not post "gave up" or reach
    Sentry — the run that now owns the job does."""
    sentry = Sentry()
    for module in (drive_jobs.enqueue, drive_jobs.processor):
        monkeypatch.setattr(module, "sentry_sdk", sentry)
    from api_deejaytools.services import drive

    async def reclaimed_then_failed(*_: Any, **__: Any) -> Any:
        await db.execute("UPDATE drive_jobs SET status = 'pending' WHERE id = 'job_1'")
        raise RuntimeError("Drive down")

    monkeypatch.setattr(drive, "copy_song_to_event_folder", reclaimed_then_failed)
    await seed_submission(db)
    await add_job(db, attempts=drive_jobs.MAX_ATTEMPTS - 1)
    await drive_jobs.process_drive_jobs(session)

    assert await discord_posts.channel(discord.CHANNEL_ERRORS) == []
    assert sentry.captured == []
    row = await db.fetchrow("SELECT status, attempts FROM drive_jobs")
    assert dict(row) == {"status": "pending", "attempts": drive_jobs.MAX_ATTEMPTS - 1}


async def test_terminal_drive_job_failure_posts_once(
    db: asyncpg.Connection,
    session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    discord_posts: Posts,
) -> None:
    fake = FakeJobDrive()
    fake.copy_error = RuntimeError("Drive down: token abc")
    from api_deejaytools.services import drive

    monkeypatch.setattr(
        drive, "copy_song_to_event_folder", fake.copy_song_to_event_folder
    )
    await seed_submission(db)
    await add_job(db, attempts=0)
    await add_job(db, job_id="job_2", attempts=drive_jobs.MAX_ATTEMPTS - 1)
    await drive_jobs.process_drive_jobs(session)  # job_1 retries, job_2 gives up
    await drive_jobs.process_drive_jobs(session)  # nothing due

    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["description"] == (
        "`drive job job_2 (copy) · gave up after 10 attempts`\n```RuntimeError```"
    )
    assert "token" not in str(fault)


async def test_failing_scheduler_step_posts_once_per_run_of_failures(
    monkeypatch: pytest.MonkeyPatch, discord_posts: Posts
) -> None:
    broken = {"on": True}

    async def statuses(_db: Any) -> None:
        if broken["on"]:
            raise RuntimeError("connection refused to 10.0.0.1")

    async def nothing(_db: Any) -> None:
        return None

    monkeypatch.setattr(session_tick, "tick_session_statuses", statuses)
    monkeypatch.setattr(session_tick, "fill_running_sessions", nothing)
    monkeypatch.setattr(scheduler.drive, "drive_configured", lambda: False)

    await scheduler.run_tick()
    await scheduler.run_tick()
    assert len(await discord_posts.channel(discord.CHANNEL_ERRORS)) == 1
    broken["on"] = False
    await scheduler.run_tick()
    broken["on"] = True
    await scheduler.run_tick()
    faults = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert [f["description"] for f in faults] == [
        "`scheduler · sessions`\n```RuntimeError```"
    ] * 2


async def test_scheduler_sessions_fault_carries_its_sentry_id(
    monkeypatch: pytest.MonkeyPatch, discord_posts: Posts
) -> None:
    sentry = _SentryWithIds()
    monkeypatch.setattr(scheduler, "sentry_sdk", sentry)

    async def statuses(_db: Any) -> None:
        raise RuntimeError("connection refused to 10.0.0.1")

    monkeypatch.setattr(session_tick, "tick_session_statuses", statuses)
    monkeypatch.setattr(scheduler.drive, "drive_configured", lambda: False)

    await scheduler.run_tick()
    (fault,) = await discord_posts.channel(discord.CHANNEL_ERRORS)
    assert fault["description"] == (
        "`scheduler · sessions`\n```RuntimeError · sentry evt-1```"
    )
    ((_exc, scope),) = sentry.captured
    assert scope.tags == {"subsystem": "sessions"}


# --- off ----------------------------------------------------------------------------


async def test_nothing_is_sent_without_webhooks(
    client: httpx.AsyncClient,
    person: Callable,
    monkeypatch: pytest.MonkeyPatch,
    fake_drive: FakeDrive,  # noqa: F811
) -> None:
    posted: list[Any] = []

    async def post_webhook(url: str, **kwargs: Any) -> bool:
        posted.append(url)
        return True

    monkeypatch.setattr(discord, "post_webhook", post_webhook)
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    monkeypatch.setenv("ENVIRONMENT", "production")
    jane = await person("jane")
    await client.post("/v1/teams", json={"identifier": "A"}, headers=jane.headers)
    await client.post("/v1/teams", json={"identifier": "B"}, headers=jane.headers)
    await _upload(client, jane)  # song added
    fake_drive.fail_upload = RuntimeError("down")
    await _send(client, jane, str(uuid.uuid4()), 0, 1, MP3)  # a fault
    await song_builds.wait_for_builds()
    await activity_feed.post_due(
        get_sessionmaker(), now=now_ms() + change_feed.QUIET_MS + 1
    )
    await activity.wait_for_deliveries()

    assert posted == []
    # Said once per channel in the log, not once per message.
    assert notifications._unconfigured_logged == {"activity", "errors"}
