"""SQLAlchemy models over the existing deejaytools schema.

The schema is migrations/001_baseline.sql — drizzle's result, adopted as is.
These models describe it; they never create it (no ``create_all``), so they
carry columns and primary keys only, not constraints or indexes, except the
``users.id`` foreign keys, declared so each owning column names its owner.
Generated from a baseline-built database and kept in its column order.

Timestamps are epoch milliseconds in ``bigint`` columns, as everywhere in
this schema. Postgres enums are mapped as strings.

The identity tables have their own models in the ``identity`` library.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Double,
    Enum,
    ForeignKey,
    Integer,
    LargeBinary,
    Table,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for the deejaytools tables."""


def _pg_enum(name: str, *values: str) -> Enum:
    """An existing Postgres enum, mapped as plain strings."""
    return Enum(*values, name=name, create_type=False)


SESSION_STATUS = _pg_enum(
    "session_status",
    "scheduled",
    "checkin_open",
    "in_progress",
    "completed",
    "cancelled",
)
PARTNER_ROLE = _pg_enum("partner_role", "leader", "follower")
QUEUE_TYPE = _pg_enum("queue_type", "priority", "non_priority", "active")
INITIAL_QUEUE = _pg_enum("initial_queue", "priority", "non_priority")
QUEUE_EVENT_ACTION = _pg_enum(
    "queue_event_action",
    "checked_in",
    "promoted_to_active",
    "run_completed",
    "run_incomplete_rotated",
    "withdrawn",
    "moved_within_queue",
)


class User(Base):
    """A signed-in person. ``id`` is their Clerk subject (JWT ``sub``).

    Admin access is not stored here: it is the ``deejaytools-admin`` grant
    on the person's principal in the identity store.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    email: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    first_name: Mapped[str | None] = mapped_column(Text)
    last_name: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class Event(Base):
    """An event: a date range in a timezone, holding sessions and submissions."""

    __tablename__ = "events"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text, ForeignKey("users.id"))
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    start_date: Mapped[str] = mapped_column(Text)
    end_date: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text, server_default="America/Chicago")
    season_year: Mapped[str | None] = mapped_column(Text)
    # Migration 017: the run of events this one is an edition of; NULL = none.
    series: Mapped[str | None] = mapped_column(Text)
    # Migration 029: what an event manager's date changes are measured from.
    initial_start_date: Mapped[str | None] = mapped_column(Text)
    initial_end_date: Mapped[str | None] = mapped_column(Text)


class EventPurchase(Base):
    """One purchase of one event, paid on Stripe (migration 030, ADR-0017).

    Holds the event's details until the payment is confirmed, and the record
    of the payment after that.
    """

    __tablename__ = "event_purchases"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(Text)
    start_date: Mapped[str] = mapped_column(Text)
    end_date: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text)
    # The price before discounts, in the currency's smallest unit (cents).
    amount: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(Text)
    amount_paid: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    stripe_price_id: Mapped[str] = mapped_column(Text)
    stripe_session_id: Mapped[str] = mapped_column(Text)
    stripe_payment_intent_id: Mapped[str | None] = mapped_column(Text)
    # The web app's address it was started on (migration 032).
    site: Mapped[str | None] = mapped_column(Text)
    checkout_url: Mapped[str] = mapped_column(Text)
    checkout_expires_at: Mapped[int] = mapped_column(BigInteger)
    event_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("events.id", ondelete="SET NULL")
    )
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    paid_at: Mapped[int | None] = mapped_column(BigInteger)
    # When the scheduler next asks Stripe about it, while pending.
    next_check_at: Mapped[int] = mapped_column(BigInteger, server_default="0")
    # When "your event is ready" is next tried; null: nothing to send.
    email_next_at: Mapped[int | None] = mapped_column(BigInteger)
    email_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    emailed_at: Mapped[int | None] = mapped_column(BigInteger)


class EventStaffGrant(Base):
    """A person's staff role on one event (ADR-0012).

    This service's own table (migration 007). The role's authority is the
    identity store's explicit grants on ``event:<event_id>``, written with
    the row (see staff.py).
    """

    __tablename__ = "event_staff_grants"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(Text, primary_key=True)
    granted_by: Mapped[str] = mapped_column(Text)
    granted_at: Mapped[int] = mapped_column(BigInteger)


class EventRegistration(Base):
    """One entry on an event's registration list, as an admin imported it.

    This service's own table (migration 009): the admin's view of who has
    not submitted music yet. ``division`` is the registration's own name for
    it, not one of /v1/divisions.
    """

    __tablename__ = "event_registrations"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    division: Mapped[str] = mapped_column(Text)
    dancer_1: Mapped[str] = mapped_column(Text)
    dancer_2: Mapped[str | None] = mapped_column(Text)
    entry_key: Mapped[str] = mapped_column(Text)
    linked_label: Mapped[str | None] = mapped_column(Text)
    handled: Mapped[bool] = mapped_column(Boolean, server_default="false")
    note: Mapped[str | None] = mapped_column(Text)
    # Migration 010: signed up, then withdrew from competing.
    scratched: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # Migration 046: when its dancer was last emailed to submit their song.
    reminded_at: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class RegistrationReminderDismissal(Base):
    """A person saying a registration entry is not theirs ("Not me").

    This service's own table (migration 018): their registration reminders
    leave the entry out from then on. Gone with the entry or the person.
    """

    __tablename__ = "registration_reminder_dismissals"

    registration_id: Mapped[str] = mapped_column(
        Text, ForeignKey("event_registrations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[int] = mapped_column(BigInteger)


class Partner(Base):
    """An entry in a user's address book of dance partners and placeholders."""

    __tablename__ = "partners"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    first_name: Mapped[str] = mapped_column(Text)
    last_name: Mapped[str] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    linked_user_id: Mapped[str | None] = mapped_column(Text, ForeignKey("users.id"))
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    partner_role: Mapped[str] = mapped_column(PARTNER_ROLE, server_default="follower")
    kind: Mapped[str] = mapped_column(Text, server_default="partner")


class Team(Base):
    """A team name a user competes under."""

    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    identifier: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class ManagedPartnership(Base):
    """A couple managed by a user, named only, with no linked accounts."""

    __tablename__ = "managed_partnerships"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    leader_first_name: Mapped[str] = mapped_column(Text)
    leader_last_name: Mapped[str] = mapped_column(Text)
    follower_first_name: Mapped[str] = mapped_column(Text)
    follower_last_name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger)


class Pair(Base):
    """A registered pair: a signed-in user plus one of their partners."""

    __tablename__ = "pairs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_a_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    partner_b_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class Song(Base):
    """A routine's music, owned by a user, with its file in Drive."""

    __tablename__ = "songs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    partner_id: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    original_filename: Mapped[str | None] = mapped_column(Text)
    drive_file_id: Mapped[str | None] = mapped_column(Text)
    drive_folder_id: Mapped[str | None] = mapped_column(Text)
    processed_filename: Mapped[str | None] = mapped_column(Text)
    division: Mapped[str | None] = mapped_column(Text)
    routine_name: Mapped[str | None] = mapped_column(Text)
    personal_descriptor: Mapped[str | None] = mapped_column(Text)
    season_year: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger)
    managed_partnership_id: Mapped[str | None] = mapped_column(Text)
    # Migration 015: how long the file plays, read by services/song_lengths.py;
    # NULL until read, or when it cannot be.
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    duration_checked_at: Mapped[int | None] = mapped_column(BigInteger)
    # Migration 035: the AI detection choice made at upload (ADR-0019).
    # True: never sent to SH Labs; False: sent; None: uploaded before the
    # choice was offered, never sent.
    ai_detection_opt_out: Mapped[bool | None] = mapped_column(Boolean)
    # Migration 033: the division typed in when ``division`` is Other
    # (ADR-0018); NULL otherwise.
    other_division: Mapped[str | None] = mapped_column(Text)


class EventSongSubmission(Base):
    """A song entered in an event, with its copy in the event's Drive folder."""

    __tablename__ = "event_song_submissions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(Text)
    song_id: Mapped[str] = mapped_column(Text)
    submitted_by_user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    drive_copy_file_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    division: Mapped[str | None] = mapped_column(Text)
    round: Mapped[str | None] = mapped_column(Text)
    # Migration 010: the scratched registration entry that hides it from the
    # event's public entry list; NULL for every visible submission.
    hidden_by_registration_id: Mapped[str | None] = mapped_column(Text)
    # Migration 033: the division typed in when ``division`` is Other
    # (ADR-0018); NULL otherwise.
    other_division: Mapped[str | None] = mapped_column(Text)


class SongAudioCheck(Base):
    """A song's audio check (migration 035, ADR-0019): the measurements as
    measured, and SH Labs' AI result apart from them. Judged against the
    standard when read."""

    __tablename__ = "song_audio_checks"

    song_id: Mapped[str] = mapped_column(Text, ForeignKey("songs.id"), primary_key=True)
    extension: Mapped[str | None] = mapped_column(Text)
    codec: Mapped[str | None] = mapped_column(Text)
    container: Mapped[str | None] = mapped_column(Text)
    sample_rate_hz: Mapped[int | None] = mapped_column(Integer)
    bit_depth: Mapped[int | None] = mapped_column(Integer)
    bitrate_bps: Mapped[int | None] = mapped_column(BigInteger)
    channels: Mapped[int | None] = mapped_column(Integer)
    duration_s: Mapped[float | None] = mapped_column(Double)
    integrated_lufs: Mapped[float | None] = mapped_column(Double)
    true_peak_dbtp: Mapped[float | None] = mapped_column(Double)
    max_short_term_lufs: Mapped[float | None] = mapped_column(Double)
    loudness_range_lu: Mapped[float | None] = mapped_column(Double)
    error: Mapped[str | None] = mapped_column(Text)
    # Migration 038: the waveform My Content draws, from the same FFmpeg
    # pass, and when it was last tried.
    waveform_peaks: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    # Migration 042: the RMS level of each of the same stretches.
    waveform_rms: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    waveform_checked_at: Mapped[int | None] = mapped_column(BigInteger)
    ai_status: Mapped[str] = mapped_column(Text)
    ai_response: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    ai_error: Mapped[str | None] = mapped_column(Text)
    checked_at: Mapped[int] = mapped_column(BigInteger)


class AudioCheckRecord(Base):
    """One check made on the Check a song page, of a file or a link
    (migration 037, ADR-0019): kept as history, never listed back to the
    user. A link check has no measurements."""

    __tablename__ = "audio_checks"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    source: Mapped[str] = mapped_column(Text)
    checked: Mapped[str | None] = mapped_column(Text)
    extension: Mapped[str | None] = mapped_column(Text)
    codec: Mapped[str | None] = mapped_column(Text)
    container: Mapped[str | None] = mapped_column(Text)
    sample_rate_hz: Mapped[int | None] = mapped_column(Integer)
    bit_depth: Mapped[int | None] = mapped_column(Integer)
    bitrate_bps: Mapped[int | None] = mapped_column(BigInteger)
    channels: Mapped[int | None] = mapped_column(Integer)
    duration_s: Mapped[float | None] = mapped_column(Double)
    integrated_lufs: Mapped[float | None] = mapped_column(Double)
    true_peak_dbtp: Mapped[float | None] = mapped_column(Double)
    max_short_term_lufs: Mapped[float | None] = mapped_column(Double)
    loudness_range_lu: Mapped[float | None] = mapped_column(Double)
    ai_status: Mapped[str] = mapped_column(Text)
    ai_response: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    ai_error: Mapped[str | None] = mapped_column(Text)
    checked_at: Mapped[int] = mapped_column(BigInteger)


class AudioCheckLink(Base):
    """A short-lived link to one file, for AI detection (migration 034,
    ADR-0019). Serves a stored song or a file on the API's disk, never both;
    only the token's SHA-256 is stored."""

    __tablename__ = "audio_check_links"

    token_sha256: Mapped[str] = mapped_column(Text, primary_key=True)
    song_id: Mapped[str | None] = mapped_column(Text, ForeignKey("songs.id"))
    file_path: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger)


class EventDivision(Base):
    """A division an event runs (migration 033, ADR-0018).

    ``is_own`` false: chosen from the shared list, ordered by it. True: one of
    the event's own, ordered by ``sort_order``. An event with no rows runs the
    whole shared list.
    """

    __tablename__ = "event_divisions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(Text, ForeignKey("events.id"))
    division_name: Mapped[str] = mapped_column(Text)
    is_own: Mapped[bool] = mapped_column(Boolean)
    sort_order: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[int] = mapped_column(BigInteger)


# No primary key: the logical key is (event_id, division_name), enforced by
# the unique index uq_event_division_run_limits_pk.
event_division_run_limits = Table(
    "event_division_run_limits",
    Base.metadata,
    Column("event_id", Text, nullable=False),
    Column("division_name", Text, nullable=False),
    Column("priority_run_limit", Integer, nullable=False),
)


class Session(Base):
    """A floor-trial session: check-in window, floor-trial window and caps."""

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    date: Mapped[str | None] = mapped_column(Text)
    checkin_opens_at: Mapped[int] = mapped_column(BigInteger)
    floor_trial_starts_at: Mapped[int] = mapped_column(BigInteger)
    floor_trial_ends_at: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(SESSION_STATUS, server_default="scheduled")
    created_by: Mapped[str | None] = mapped_column(Text, ForeignKey("users.id"))
    created_at: Mapped[int] = mapped_column(BigInteger)
    active_priority_max: Mapped[int] = mapped_column(Integer, server_default="6")
    active_non_priority_max: Mapped[int] = mapped_column(Integer, server_default="4")


class SessionDivision(Base):
    """A division a session runs, with its state in the session (priority,
    standard or not_eligible) and its run limit."""

    __tablename__ = "session_divisions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(Text)
    division_name: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default="standard")
    sort_order: Mapped[int] = mapped_column(Integer, server_default="0")
    priority_run_limit: Mapped[int] = mapped_column(Integer, server_default="0")


class Checkin(Base):
    """A check-in: one entity, one song, one division, in one session."""

    __tablename__ = "checkins"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(Text)
    division_name: Mapped[str] = mapped_column(Text)
    entity_pair_id: Mapped[str | None] = mapped_column(Text)
    entity_solo_user_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("users.id", ondelete="RESTRICT")
    )
    song_id: Mapped[str] = mapped_column(Text)
    submitted_by_user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    notes: Mapped[str | None] = mapped_column(Text)
    initial_queue: Mapped[str] = mapped_column(INITIAL_QUEUE)
    created_at: Mapped[int] = mapped_column(BigInteger)
    entity_managed_partnership_id: Mapped[str | None] = mapped_column(Text)
    # Migration 033: the division typed in for an Other entry (ADR-0018),
    # shown on the queue; NULL otherwise.
    other_division: Mapped[str | None] = mapped_column(Text)


class QueueEntry(Base):
    """A live place in a session's priority, non-priority or active queue."""

    __tablename__ = "queue_entries"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    checkin_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[str] = mapped_column(Text)
    queue_type: Mapped[str] = mapped_column(QUEUE_TYPE)
    position: Mapped[int] = mapped_column(Integer)
    entered_queue_at: Mapped[int] = mapped_column(BigInteger)
    entity_pair_id: Mapped[str | None] = mapped_column(Text)
    entity_solo_user_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("users.id", ondelete="RESTRICT")
    )
    entity_managed_partnership_id: Mapped[str | None] = mapped_column(Text)


class QueueEvent(Base):
    """One movement in a session's queues, for the audit trail."""

    __tablename__ = "queue_events"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(Text)
    checkin_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(QUEUE_EVENT_ACTION)
    from_queue: Mapped[str | None] = mapped_column(QUEUE_TYPE)
    from_position: Mapped[int | None] = mapped_column(Integer)
    to_queue: Mapped[str | None] = mapped_column(QUEUE_TYPE)
    to_position: Mapped[int | None] = mapped_column(Integer)
    actor_user_id: Mapped[str | None] = mapped_column(Text, ForeignKey("users.id"))
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class Run(Base):
    """A completed floor-trial run."""

    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    checkin_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[str] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(Text)
    division_name: Mapped[str] = mapped_column(Text)
    entity_pair_id: Mapped[str | None] = mapped_column(Text)
    entity_solo_user_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("users.id", ondelete="RESTRICT")
    )
    song_id: Mapped[str] = mapped_column(Text)
    completed_at: Mapped[int] = mapped_column(BigInteger)
    completed_by_user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    entity_managed_partnership_id: Mapped[str | None] = mapped_column(Text)


class DriveJob(Base):
    """A pending or finished Drive operation (copy, trash, rename, and the
    share and unshare of an event's folder with its staff)."""

    __tablename__ = "drive_jobs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    submission_id: Mapped[str | None] = mapped_column(Text)
    file_id: Mapped[str | None] = mapped_column(Text)
    # Migration 008: the event and person an event-folder share is about.
    event_id: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[str | None] = mapped_column(Text)
    # Migration 020: the event_fx_songs row a place_event_fx job is about,
    # and the fx_songs row a build_fx_song job is about.
    event_fx_id: Mapped[str | None] = mapped_column(Text)
    fx_song_id: Mapped[str | None] = mapped_column(Text)
    # Migration 025: the address a move_user_shares job moves access away
    # from, cleared when the job succeeds.
    previous_email: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[int] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class FxCategory(Base):
    """An FX category (migrations 020, 023 and 024, ADR-0015): shared, or one
    event's own (``event_id``); top-level, or a sub-category of one
    (``parent_id``, one level deep). ``created_by`` is the user who made it."""

    __tablename__ = "fx_categories"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    parent_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fx_categories.id", ondelete="CASCADE")
    )
    event_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("events.id", ondelete="CASCADE")
    )
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class FxSong(Base):
    """An FX song (migrations 020-022, ADR-0015): its upload, untouched, in
    ``<root>/FX/_originals/``, and a tagged file written from it in
    ``<root>/FX/`` (``<root>/FX/_event_only/`` for a song uploaded for one
    event, ``event_id``). Soft-deleted: a deleted song leaves the pool, but
    events it was added to keep their copies."""

    __tablename__ = "fx_songs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    category_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fx_categories.id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(Text)
    original_filename: Mapped[str] = mapped_column(Text)
    mime_type: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    drive_file_id: Mapped[str | None] = mapped_column(Text)
    uploaded_by_user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger)
    # Migration 021: the tagged file in <root>/FX/, written from the original
    # (drive_file_id), and the title and category it was tagged with.
    tagged_file_id: Mapped[str | None] = mapped_column(Text)
    tagged_with: Mapped[str | None] = mapped_column(Text)
    # Migration 022: the one event a song was uploaded for; NULL for a song
    # in the pool. Such a song is never listed in the pool.
    event_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("events.id", ondelete="SET NULL")
    )


class FxUpload(Base):
    """An uploaded FX file's bytes, until its build stores them in Drive
    (migration 020)."""

    __tablename__ = "fx_uploads"

    fx_song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fx_songs.id", ondelete="CASCADE"), primary_key=True
    )
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[int] = mapped_column(BigInteger)


class EventFxSong(Base):
    """An FX song added to an event, with a copy of its tagged pool file in
    the event's Drive folder, ``<event>/FX/<category>/`` (ADR-0015)."""

    __tablename__ = "event_fx_songs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(
        Text, ForeignKey("events.id", ondelete="CASCADE")
    )
    fx_song_id: Mapped[str] = mapped_column(Text, ForeignKey("fx_songs.id"))
    added_by_user_id: Mapped[str] = mapped_column(Text, ForeignKey("users.id"))
    drive_copy_file_id: Mapped[str | None] = mapped_column(Text)
    drive_folder_id: Mapped[str | None] = mapped_column(Text)
    # Migration 021: the tagged pool file the copy was made from.
    drive_copy_source_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class DjSongEntry(Base):
    """One song on one person's planned list for an event and division
    (migration 026, ADR-0016): what a DJ plans to play, for coordinating
    with the event's other DJs."""

    __tablename__ = "dj_song_entries"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(
        Text, ForeignKey("events.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE")
    )
    division: Mapped[str] = mapped_column(Text)
    level: Mapped[str | None] = mapped_column(Text)
    contest_type: Mapped[str | None] = mapped_column(Text)
    round: Mapped[str | None] = mapped_column(Text)  # migration 028
    heat: Mapped[int | None] = mapped_column(Integer)  # migration 027
    position: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(Text)
    artist: Mapped[str] = mapped_column(Text, server_default="")
    remix: Mapped[str] = mapped_column(Text, server_default="")
    raw_text: Mapped[str] = mapped_column(Text, server_default="")
    source_path: Mapped[str | None] = mapped_column(Text)
    import_key: Mapped[str] = mapped_column(Text)
    match_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class SongUpload(Base):
    """An uploaded song's bytes and build progress, until its build finishes.

    This service's own table (migration 003): it makes the background build
    durable. See services/song_builds/.
    """

    __tablename__ = "song_uploads"

    song_id: Mapped[str] = mapped_column(
        Text, ForeignKey("songs.id", ondelete="CASCADE"), primary_key=True
    )
    data: Mapped[bytes] = mapped_column(LargeBinary)
    mime_type: Mapped[str] = mapped_column(Text)
    original_filename: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[int] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(Text)
    claim_id: Mapped[str | None] = mapped_column(Text)
    season_year: Mapped[str | None] = mapped_column(Text)
    processed_filename: Mapped[str | None] = mapped_column(Text)
    drive_file_id: Mapped[str | None] = mapped_column(Text)
    drive_folder_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    # Migration 004: the caller who uploaded it, when not the song's owner
    # ("Upload For"); named in the "song added" notification.
    uploaded_by_user_id: Mapped[str | None] = mapped_column(Text)


class DeveloperKey(Base):
    """A developer key of an account's platform (migration 047, ADR-0021).

    ``id`` is the key id, ``key_hash`` the SHA-256 of the whole key; the key
    itself is never stored. ``last_used_at`` is kept to the hour. See
    developer_keys.py.
    """

    __tablename__ = "developer_keys"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE")
    )
    label: Mapped[str] = mapped_column(Text)
    key_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    last_used_at: Mapped[int | None] = mapped_column(BigInteger)


class DeveloperAccess(Base):
    """An account's request for developer access, and what became of it
    (migration 048, ADR-0021). One per account. See developer_access.py.
    """

    __tablename__ = "developer_access"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    platform_name: Mapped[str] = mapped_column(Text)
    platform_url: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    requested_at: Mapped[int] = mapped_column(BigInteger)
    decided_at: Mapped[int | None] = mapped_column(BigInteger)
    decided_by: Mapped[str | None] = mapped_column(Text)


class SiteFeedback(Base):
    """A piece of site feedback, kept from the moment it is accepted.

    This service's own table (migration 013). Emailing it is a delivery step
    the scheduler retries (services/feedback_delivery.py), so a refused
    email never loses the feedback.
    """

    __tablename__ = "site_feedback"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    type: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(Text)
    contact_email: Mapped[str | None] = mapped_column(Text)
    screenshot: Mapped[str | None] = mapped_column(Text)
    # The verified Clerk subject when the sender was signed in. Not a FK.
    user_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[int] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(Text)
    emailed_at: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class ActivityFeedEntry(Base):
    """One change a person made, waiting to be posted to Discord.

    This service's own table (migration 016), written in the change's own
    transaction by services/change_feed.py and posted by the scheduler, one
    message per person once they have been quiet for a minute.
    """

    __tablename__ = "activity_feed"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    actor_id: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    table_name: Mapped[str] = mapped_column(Text)
    op: Mapped[str] = mapped_column(Text)
    facts: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[int] = mapped_column(BigInteger)
    posted_at: Mapped[int | None] = mapped_column(BigInteger)
