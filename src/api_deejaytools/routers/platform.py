"""``/v1/platform``: event information for platforms other people run (ADR-0021).

Called with a developer key, never a session. Nothing about a person is in
any answer: not who made an event, who is checked in, queued or entered, nor
how many.

These answers are a contract with people who cannot be told of each change.
A route here only ever gains fields; removing or changing one takes a new
version of the route. So they have models of their own, apart from the web
app's reads of the same rows (events.py, sessions.py).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, require_platform_scope
from ..clock import now_ms
from ..database import get_db_session
from ..domain import season_year_from_date_string
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    success,
    success_list,
)
from ..event_divisions import load_event_divisions
from ..models import Event, Session, SessionDivision
from .events import compute_status
from .sessions import derive_status

router = APIRouter(prefix="/v1/platform", tags=["platform"])

EventId = Annotated[str, Path(description="Event id.")]

KEYED: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid developer key."},
    403: {"model": ErrorResponse, "description": "The platform's access is off."},
    429: {"model": ErrorResponse, "description": "Over the platform's rate limit."},
}
ON_EVENT: dict[int | str, dict[str, Any]] = {
    **KEYED,
    404: {"model": ErrorResponse, "description": "No such event."},
}


class PlatformEvent(BaseModel):
    """An event, as platforms read it."""

    id: str = Field(..., description="Event id.")
    name: str = Field(..., description="Event name.")
    start_date: str = Field(..., description="First day, YYYY-MM-DD, local.")
    end_date: str = Field(..., description="Last day, YYYY-MM-DD, local.")
    timezone: str = Field(..., description="IANA timezone of the dates.")
    season_year: str = Field(..., description="Competitive season.")
    series: str | None = Field(
        ..., description="The run of events this is an edition of; null: none."
    )
    status: str = Field(..., description="upcoming, active or completed, today.")


class PlatformEventResponse(Envelope[PlatformEvent]):
    """One event."""

    data: PlatformEvent = Field(..., description="The event.")


class PlatformEventListResponse(Envelope[list[PlatformEvent]]):
    """Every event, newest start date first."""

    data: list[PlatformEvent] = Field(..., description="The events.")


class PlatformDivisions(BaseModel):
    """The divisions an event runs, as platforms read them."""

    groups: list[list[str]] = Field(
        ..., description="Division names in display groups, in order."
    )


class PlatformDivisionsResponse(Envelope[PlatformDivisions]):
    """An event's divisions."""

    data: PlatformDivisions = Field(..., description="The event's divisions.")


class PlatformSession(BaseModel):
    """A floor-trial session, as platforms read it."""

    id: str = Field(..., description="Session id.")
    name: str = Field(..., description="Session name.")
    date: str | None = Field(..., description="Display date; null: none given.")
    checkin_opens_at: int = Field(..., description="Check-in opens, epoch ms.")
    floor_trial_starts_at: int = Field(..., description="Starts, epoch ms.")
    floor_trial_ends_at: int = Field(..., description="Ends, epoch ms.")
    status: str = Field(
        ...,
        description="scheduled, checkin_open, in_progress, completed or cancelled, now.",
    )
    divisions: list[str] = Field(
        ...,
        description="Names of the divisions that can check in to it, in order.",
    )


class PlatformSessionListResponse(Envelope[list[PlatformSession]]):
    """An event's sessions, first to start first."""

    data: list[PlatformSession] = Field(..., description="The sessions.")


def _event(row: Event) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "start_date": row.start_date,
        "end_date": row.end_date,
        "timezone": row.timezone,
        "season_year": row.season_year or season_year_from_date_string(row.start_date),
        "series": row.series,
        "status": compute_status(row.start_date, row.end_date, row.timezone),
    }


async def _load(db: AsyncSession, event_id: str) -> Event:
    row = await db.get(Event, event_id)
    if row is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")
    return row


@router.get(
    "/events",
    response_model=PlatformEventListResponse,
    summary="List events, for a platform",
    description=(
        "Every event, newest start date first. Requires a developer key with "
        "deejaytools.platform.read."
    ),
    responses=KEYED,
)
async def platform_events(
    _caller: Caller = Depends(require_platform_scope("deejaytools.platform.read")),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List events."""
    rows = await db.execute(
        select(Event).order_by(Event.start_date.desc(), Event.created_at.desc())
    )
    return success_list([_event(row) for row in rows.scalars()])


@router.get(
    "/events/{id}",
    response_model=PlatformEventResponse,
    summary="Get an event, for a platform",
    description=("One event. Requires a developer key with deejaytools.platform.read."),
    responses=ON_EVENT,
)
async def platform_event(
    id: EventId,
    _caller: Caller = Depends(require_platform_scope("deejaytools.platform.read")),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Get one event."""
    return success(_event(await _load(db, id)))


@router.get(
    "/events/{id}/divisions",
    response_model=PlatformDivisionsResponse,
    summary="An event's divisions, for a platform",
    description=(
        "The divisions the event runs, by group. Requires a developer key with "
        "deejaytools.platform.read."
    ),
    responses=ON_EVENT,
)
async def platform_event_divisions(
    id: EventId,
    _caller: Caller = Depends(require_platform_scope("deejaytools.platform.read")),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """An event's divisions."""
    await _load(db, id)
    divisions = await load_event_divisions(db, id)
    return success({"groups": [list(group) for group in divisions.groups]})


@router.get(
    "/events/{id}/sessions",
    response_model=PlatformSessionListResponse,
    summary="An event's floor-trial sessions, for a platform",
    description=(
        "The event's floor-trial sessions, first to start first, each with the "
        "divisions that can check in to it. Requires a developer key with "
        "deejaytools.platform.read."
    ),
    responses=ON_EVENT,
)
async def platform_event_sessions(
    id: EventId,
    _caller: Caller = Depends(require_platform_scope("deejaytools.platform.read")),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """An event's floor-trial sessions."""
    await _load(db, id)
    sessions = (
        (
            await db.execute(
                select(Session)
                .where(Session.event_id == id)
                .order_by(Session.floor_trial_starts_at, Session.id)
            )
        )
        .scalars()
        .all()
    )
    divisions: dict[str, list[str]] = {row.id: [] for row in sessions}
    for session_id, name in await db.execute(
        select(SessionDivision.session_id, SessionDivision.division_name)
        .where(
            SessionDivision.session_id.in_(divisions),
            SessionDivision.state != "not_eligible",
        )
        .order_by(SessionDivision.session_id, SessionDivision.sort_order)
    ):
        divisions[session_id].append(name)
    now = now_ms()
    return success_list(
        [
            {
                "id": row.id,
                "name": row.name,
                "date": row.date,
                "checkin_opens_at": row.checkin_opens_at,
                "floor_trial_starts_at": row.floor_trial_starts_at,
                "floor_trial_ends_at": row.floor_trial_ends_at,
                "status": derive_status(row, now),
                "divisions": divisions[row.id],
            }
            for row in sessions
        ]
    )
