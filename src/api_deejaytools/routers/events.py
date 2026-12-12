"""``/v1/events`` (docs/API.md).

Reads of an event are public; who is entered is behind
``deejaytools.entities.read``; changes are behind ``deejaytools.events.write``.
Editing and deleting an event are event-scoped (ADR-0012): the scope held
through a role (an admin's) allows on any event, a grant of it on
``event:<id>`` (its event manager's) on that event only. Creating one names
no event, so it needs the scope through a role.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any

import sentry_sdk
from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..auth import (
    Caller,
    EventRef,
    is_admin,
    require_event_scope,
    require_scope,
)
from ..cache import invalidate_all_session_caches
from ..clock import now_ms
from ..database import get_db_session
from ..domain import (
    DEFAULT_TIMEZONE,
    canonical_timezone,
    entity_display,
    entity_name_pair,
    full_name,
    locale_key,
    season_year_from_date_string,
    song_entity_key,
    today_in_zone,
)
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    error_body,
    success,
    success_list,
)
from ..event_creation import new_event
from ..event_divisions import EventDivisions, load_event_divisions
from ..models import (
    Checkin,
    Event,
    EventDivision,
    EventFxSong,
    EventSongSubmission,
    ManagedPartnership,
    Partner,
    QueueEntry,
    QueueEvent,
    Run,
    Session,
    SessionDivision,
    Song,
    User,
    event_division_run_limits,
)
from ..services import change_feed
from ..services.drive_jobs import enqueue_trash_jobs, event_folder_path
from ..staff import purge_event_staff, reshare_event_folder
from ..validation import NonEmptyTitle, ZodModel
from ..zod_coerce import js_trim
from ..zod_types import trimmed, zod_body
from .fx import drop_event_categories, retire_event_only_songs

logger = get_logger()

router = APIRouter(prefix="/v1/events", tags=["events"])

# [0-9] and fullmatch, not \d and match: Python's \d takes any Unicode digit
# and its $ matches before a trailing newline. JavaScript's do neither.
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_YEAR = re.compile(r"[0-9]{4}")

#: How far an event manager may move an event's first or last day from its
#: initial one (ADR-0017). An admin may move it anywhere.
MAX_DATE_MOVE_DAYS = 30


def _date(value: str) -> str:
    if not _DATE.fullmatch(value):
        raise ValueError("Must be YYYY-MM-DD")
    return value


def _season_year(value: str) -> str:
    if not _YEAR.fullmatch(value):
        raise ValueError("Must be a 4-digit year")
    return value


def _timezone(value: str) -> str:
    # Stored as sent; checked the way Intl
    # checks it (any IANA name, case-insensitively).
    if not value or canonical_timezone(value) is None:
        raise ValueError("Must be a valid IANA timezone (e.g. 'America/Chicago')")
    return value


DateString = Annotated[str, AfterValidator(_date)]
SeasonYear = Annotated[str, AfterValidator(_season_year)]
Timezone = Annotated[str, AfterValidator(_timezone)]
# Trimmed; empty means "in no series" and is stored as null.
Series = Annotated[str, trimmed(max_length=100)]


class EventDetailsBody(ZodModel):
    """What every new event needs, created by an admin or bought."""

    name: NonEmptyTitle = Field(..., description="Event name.")
    start_date: DateString = Field(..., description="First day, YYYY-MM-DD, local.")
    end_date: DateString = Field(..., description="Last day, YYYY-MM-DD, local.")
    timezone: Timezone = Field(DEFAULT_TIMEZONE, description="IANA timezone.")


class CreateEventBody(EventDetailsBody):
    """Body of ``POST /v1/events``."""

    season_year: SeasonYear | None = Field(
        None, description="Season; omit to derive from start_date."
    )
    series: Series | None = Field(
        None,
        description=(
            "The run of events this is an edition of (e.g. The Open); omit "
            "or empty for none."
        ),
    )


class PatchEventBody(ZodModel):
    """Body of ``PATCH /v1/events/{id}``. Every field optional."""

    name: NonEmptyTitle | None = Field(None, description="Event name.")
    start_date: DateString | None = Field(None, description="First day, YYYY-MM-DD.")
    end_date: DateString | None = Field(None, description="Last day, YYYY-MM-DD.")
    timezone: Timezone | None = Field(None, description="IANA timezone.")
    season_year: SeasonYear | None = Field(None, description="Season year.")
    series: Series | None = Field(
        None, description="Series; empty takes the event out of its series."
    )


class EventData(BaseModel):
    """An event as the API returns it. ``status`` is derived, never stored."""

    id: str = Field(..., description="Event id.")
    name: str = Field(..., description="Event name.")
    start_date: str = Field(..., description="First day, YYYY-MM-DD, local.")
    end_date: str = Field(..., description="Last day, YYYY-MM-DD, local.")
    timezone: str = Field(..., description="IANA timezone of the dates.")
    season_year: str = Field(..., description="Competitive season.")
    series: str | None = Field(
        None, description="The run of events this is an edition of; null: none."
    )
    status: str = Field(..., description="upcoming, active or completed, today.")
    created_by: str | None = Field(None, description="users.id of the creator.")
    created_at: int = Field(..., description="Created, epoch ms.")
    updated_at: int = Field(..., description="Last updated, epoch ms.")


class EventResponse(Envelope[EventData]):
    """One event."""

    data: EventData = Field(..., description="The event.")


class EventListResponse(Envelope[list[EventData]]):
    """Every event, newest start date first."""

    data: list[EventData] = Field(..., description="The events.")


class EntityItem(BaseModel):
    """One competing entity in a division, without any song identity."""

    entity_key: str = Field(..., description="mp:, pt: or us: key of the entity.")
    label: str = Field(..., description="Display name of the entity.")
    song_count: int = Field(..., description="Songs it has in this division.")


class DivisionEntities(BaseModel):
    """The entities entered in one division."""

    division: str = Field(..., description="Division name.")
    entities: list[EntityItem] = Field(..., description="Entities, by label.")


class EntitiesResponse(Envelope[list[DivisionEntities]]):
    """Entities with at least one song submitted, grouped by division."""

    data: list[DivisionEntities] = Field(..., description="Divisions, in order.")


class DeletedData(BaseModel):
    """Confirmation of a delete."""

    deleted: bool = Field(..., description="Always true.")


class DeletedResponse(Envelope[DeletedData]):
    """Delete confirmation envelope."""

    data: DeletedData = Field(..., description="Confirmation.")


def require_dates_in_order(start_date: str, end_date: str) -> None:
    """Refuse (400) an event that ends before it starts."""
    if start_date > end_date:
        raise api_error(
            400, ErrorCode.BAD_REQUEST, "start_date must be on or before end_date"
        )


def compute_status(start_date: str, end_date: str, timezone: str) -> str:
    """upcoming / active / completed, with "today" taken in the event's own zone.

    Using the server's date (UTC) would mark a Chicago event completed at
    19:00 on its last day.
    """
    today = today_in_zone(timezone)
    if today < start_date:
        return "upcoming"
    if today > end_date:
        return "completed"
    return "active"


def map_event(row: Event) -> dict[str, Any]:
    """An events row on the wire."""
    return {
        "id": row.id,
        "name": row.name,
        "start_date": row.start_date,
        "end_date": row.end_date,
        "timezone": row.timezone,
        # Rows predating the column fall back, so consumers never see null.
        "season_year": row.season_year or season_year_from_date_string(row.start_date),
        "series": row.series,
        "status": compute_status(row.start_date, row.end_date, row.timezone),
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def _load(session: AsyncSession, event_id: str) -> Event:
    row = await session.get(Event, event_id)
    if row is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")
    return row


def _within_reach(initial: str, moved: str) -> bool:
    """Whether an event manager may move a date from ``initial`` to ``moved``."""
    try:
        days = date.fromisoformat(moved) - date.fromisoformat(initial)
    except ValueError:  # Shaped like a date, and not one: 2026-02-31.
        return False
    return abs(days.days) <= MAX_DATE_MOVE_DAYS


def _move_dates(row: Event, start_date: str, end_date: str, *, admin: bool) -> None:
    """Give the event these dates, or refuse (403).

    An admin's become its initial dates. Anyone else's are measured from the
    initial ones, not the current, so small moves do not add up to a big one.
    """
    if (start_date, end_date) == (row.start_date, row.end_date):
        return
    if admin:
        row.initial_start_date, row.initial_end_date = start_date, end_date
    else:
        row.initial_start_date = row.initial_start_date or row.start_date
        row.initial_end_date = row.initial_end_date or row.end_date
        if not (
            _within_reach(row.initial_start_date, start_date)
            and _within_reach(row.initial_end_date, end_date)
        ):
            raise api_error(
                403,
                ErrorCode.FORBIDDEN,
                f"An event can move at most {MAX_DATE_MOVE_DAYS} days from its "
                f"initial dates ({row.initial_start_date} to "
                f"{row.initial_end_date}). Ask an admin to move it further.",
            )
    row.start_date, row.end_date = start_date, end_date


EventId = Annotated[str, Path(description="Event id.")]
THIS_EVENT = EventRef(source="path", name="id")
NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "No such event."}
}
ADMIN: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks deejaytools.events.write."},
}
ON_EVENT: dict[int | str, dict[str, Any]] = {
    **ADMIN,
    403: {
        "model": ErrorResponse,
        "description": "Lacks deejaytools.events.write on this event.",
    },
}


@router.get(
    "",
    response_model=EventListResponse,
    summary="List events",
    description="Every event, newest start date first. Intentionally public.",
)
async def list_events(
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List events. Public."""
    rows = (
        (
            await session.execute(
                select(Event).order_by(Event.start_date.desc(), Event.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return success_list([map_event(r) for r in rows])


@router.get(
    "/{id}",
    response_model=EventResponse,
    summary="Get an event",
    description=(
        "One event's name and dates. Intentionally public: the event listing "
        "is the signed-out entry point. Who is entered is /entities."
    ),
    responses=NOT_FOUND,
)
async def get_event(
    id: EventId, session: AsyncSession = Depends(get_db_session)
) -> dict[str, Any]:
    """Get one event. Public."""
    return success(map_event(await _load(session, id)))


UNSPECIFIED_DIVISION = "Unspecified"


def _division_order(divisions: EventDivisions, division: str) -> int:
    """The event's order (ADR-0018); Unspecified sorts last, divisions the
    event does not run before it."""
    if division == UNSPECIFIED_DIVISION:
        return len(divisions.divisions) + 1
    return divisions.position(division)


@router.get(
    "/{id}/entities",
    response_model=EntitiesResponse,
    summary="Entities entered in an event",
    description=(
        "Entities with at least one song submitted to the event, grouped by "
        "division, with how many songs each has there. Songs hidden by a "
        "scratched registration are left out. Carries no song identity. "
        "Requires deejaytools.entities.read."
    ),
    responses=NOT_FOUND,
)
async def event_entities(
    id: EventId,
    _caller: Caller = Depends(require_scope("deejaytools.entities.read")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Entities per division for one event."""
    await _load(session, id)
    owner = aliased(User, name="song_owner")
    try:
        rows = (
            await session.execute(
                select(
                    Song.user_id,
                    Song.partner_id,
                    Song.managed_partnership_id,
                    Song.division.label("song_division"),
                    EventSongSubmission.division.label("submission_division"),
                    owner.first_name.label("owner_first"),
                    owner.last_name.label("owner_last"),
                    Partner.first_name.label("partner_first"),
                    Partner.last_name.label("partner_last"),
                    Partner.kind.label("partner_kind"),
                    Partner.partner_role.label("partner_role"),
                    ManagedPartnership.leader_first_name,
                    ManagedPartnership.leader_last_name,
                    ManagedPartnership.follower_first_name,
                    ManagedPartnership.follower_last_name,
                )
                .select_from(EventSongSubmission)
                .join(Song, Song.id == EventSongSubmission.song_id)
                .outerjoin(owner, owner.id == Song.user_id)
                .outerjoin(Partner, Partner.id == Song.partner_id)
                .outerjoin(
                    ManagedPartnership,
                    ManagedPartnership.id == Song.managed_partnership_id,
                )
                .where(
                    EventSongSubmission.event_id == id,
                    # A scratched registration's songs stay submitted, unlisted.
                    EventSongSubmission.hidden_by_registration_id.is_(None),
                )
            )
        ).all()
    except SQLAlchemyError as exc:
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(LOG_FAILURE, f"event_entity_list_failed {id}: {exc!r}")
        )
        return JSONResponse(
            status_code=500,
            content=error_body(ErrorCode.INTERNAL, "Internal server error"),
        )

    by_division: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        # The per-event override wins, else the song's own division.
        division = js_trim(r.submission_division or r.song_division or "")
        division = division or UNSPECIFIED_DIVISION
        key = song_entity_key(r.user_id, r.partner_id, r.managed_partnership_id)
        entities = by_division.setdefault(division, {})
        if key in entities:
            entities[key]["song_count"] += 1
            continue
        # Leader & follower, or a team's own name; ProAm reads am then pro.
        managed = r.leader_first_name is not None
        label = entity_display(
            *entity_name_pair(
                owner_name=full_name(r.owner_first, r.owner_last),
                partner_name=full_name(r.partner_first, r.partner_last),
                partner_kind=r.partner_kind,
                partner_role=r.partner_role,
                managed_leader=(
                    full_name(r.leader_first_name, r.leader_last_name)
                    if managed
                    else None
                ),
                managed_follower=(
                    full_name(r.follower_first_name, r.follower_last_name)
                    if managed
                    else None
                ),
                division=division,
            )
        )
        entities[key] = {"label": label or "Unnamed entry", "song_count": 1}

    divisions: list[dict[str, Any]] = [
        {
            "division": division,
            "entities": sorted(
                (
                    {
                        "entity_key": k,
                        "label": e["label"],
                        "song_count": e["song_count"],
                    }
                    for k, e in entities.items()
                ),
                key=lambda e: locale_key(e["label"]),
            ),
        }
        for division, entities in by_division.items()
    ]
    order = await load_event_divisions(session, id)
    divisions.sort(
        key=lambda d: (_division_order(order, d["division"]), locale_key(d["division"]))
    )
    return success_list(divisions)


@router.post(
    "",
    status_code=201,
    response_model=EventResponse,
    summary="Create an event",
    description=(
        "Requires deejaytools.events.write through a role: a new event names "
        "no event to hold it on. season_year defaults from start_date."
    ),
    responses=ADMIN,
)
async def create_event(
    caller: Caller = Depends(require_scope("deejaytools.events.write")),
    body: CreateEventBody = Depends(zod_body(CreateEventBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create an event."""
    require_dates_in_order(body.start_date, body.end_date)
    row = new_event(
        name=body.name,
        start_date=body.start_date,
        end_date=body.end_date,
        timezone=body.timezone,
        season_year=body.season_year,
        series=body.series,
        created_by=caller.user_id,
    )
    session.add(row)
    await session.commit()
    return success(map_event(row))


@router.patch(
    "/{id}",
    response_model=EventResponse,
    summary="Update an event",
    description=(
        "Requires deejaytools.events.write on the event. season_year changes "
        "only when sent; moving start_date does not recompute it. A change "
        "that moves the "
        "event's Drive folder (its name or season) queues sharing the new "
        "folder with the event's DJs, Routines staff and event managers. An "
        "event manager may "
        "move the first and last day at most 30 days from the event's initial "
        "ones (403 past that); an admin may move them anywhere, and the dates "
        "an admin sets become the initial ones."
    ),
    responses={**ON_EVENT, **NOT_FOUND},
)
async def patch_event(
    id: EventId,
    caller: Caller = Depends(
        require_event_scope("deejaytools.events.write", THIS_EVENT)
    ),
    body: PatchEventBody = Depends(zod_body(PatchEventBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Update an event."""
    row = await _load(session, id)
    start_date = body.start_date or row.start_date
    end_date = body.end_date or row.end_date
    require_dates_in_order(start_date, end_date)
    folder = event_folder_path(row.name, row.season_year, row.start_date)
    _move_dates(row, start_date, end_date, admin=is_admin(caller))
    for field in ("name", "timezone", "season_year"):
        value = getattr(body, field)
        if value is not None:
            setattr(row, field, value)
    if body.series is not None:
        row.series = body.series or None
    row.updated_at = now_ms()
    if event_folder_path(row.name, row.season_year, row.start_date) != folder:
        await reshare_event_folder(session, id)
    await session.commit()
    invalidate_all_session_caches()
    return success(map_event(row))


@router.delete(
    "/{id}",
    response_model=DeletedResponse,
    summary="Delete an event",
    description=(
        "Requires deejaytools.events.write on the event. Deletes its sessions "
        "with their check-ins, queues and runs, its song submissions, FX songs, "
        "run limits and staff roles (queueing the unshare of its Drive folder "
        "with its DJs, Routines staff and event managers), then queues the submissions' and "
        "FX songs' Drive copies for trashing."
    ),
    responses={**ON_EVENT, **NOT_FOUND},
)
async def delete_event(
    id: EventId,
    _caller: Caller = Depends(
        require_event_scope("deejaytools.events.write", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Delete an event and everything hanging off it."""
    event = change_feed.snapshot(await _load(session, id))
    session_ids = list(
        (
            await session.execute(select(Session.id).where(Session.event_id == id))
        ).scalars()
    )
    if session_ids:
        for model in (QueueEntry, QueueEvent, Run, Checkin, SessionDivision):
            await session.execute(
                delete(model).where(model.session_id.in_(session_ids))
            )
        await session.execute(delete(Session).where(Session.id.in_(session_ids)))
    # Taken from the deleted rows themselves, so a copy recorded by a job
    # finishing meanwhile is trashed too.
    orphaned_copies = [
        file_id
        for file_id in (
            await session.execute(
                delete(EventSongSubmission)
                .where(EventSongSubmission.event_id == id)
                .returning(EventSongSubmission.drive_copy_file_id)
            )
        ).scalars()
        if file_id is not None
    ]
    # Its FX songs' copies too (ADR-0015): the pool songs themselves stay,
    # but the songs uploaded for it only go, with their files.
    orphaned_copies += await retire_event_only_songs(session, event_id=id)
    await drop_event_categories(session, event_id=id)
    orphaned_copies += [
        file_id
        for file_id in (
            await session.execute(
                delete(EventFxSong)
                .where(EventFxSong.event_id == id)
                .returning(EventFxSong.drive_copy_file_id)
            )
        ).scalars()
        if file_id is not None
    ]
    await session.execute(
        delete(event_division_run_limits).where(
            event_division_run_limits.c.event_id == id
        )
    )
    await session.execute(delete(EventDivision).where(EventDivision.event_id == id))
    # Its staff rows and every explicit grant on event:<id>, together.
    await purge_event_staff(session, id)
    await session.execute(delete(Event).where(Event.id == id))
    change_feed.record(
        session,
        "events",
        change_feed.DELETED,
        event,
        covers=[
            "events",
            "sessions",
            "session_divisions",
            "checkins",
            "queue_entries",
            "queue_events",
            "runs",
            "event_song_submissions",
            "event_fx_songs",
            "event_division_run_limits",
            "event_divisions",
            "event_staff_grants",
        ],
    )
    await session.commit()
    invalidate_all_session_caches()

    await enqueue_trash_jobs(
        session, orphaned_copies, source="event_delete", context={"event_id": id}
    )
    return success({"deleted": True})
