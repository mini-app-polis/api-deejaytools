"""``/v1/events/{id}/divisions``: the divisions an event runs (ADR-0018).

Reading them is public, like the event itself and ``/v1/divisions``: the
submission and check-in pickers read them before sign-in. Setting them needs
``deejaytools.events.write`` on the event: its event managers, and admins.

An event chooses divisions from the shared list and adds its own; Other is
always offered, last, and is never chosen. A division cannot be taken away
while the event's song submissions, check-ins or runs use it. Its sessions
follow the change: a division taken away goes from each of them, and one
added comes to each as standard; a session that is over or cancelled is
left as it ran.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, EventRef, require_event_scope
from ..cache import invalidate_session_cache
from ..clock import now_ms
from ..database import get_db_session
from ..domain import CHOOSABLE_DIVISIONS, OTHER_DIVISION, OTHER_DIVISION_MAX_LENGTH
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    bad_request,
    success,
)
from ..event_divisions import (
    build_event_divisions,
    divisions_in_use,
    in_use_message,
    load_event_divisions,
    sync_session_divisions,
)
from ..models import Event, EventDivision, Session
from ..services import change_feed
from ..validation import ZodModel
from ..zod_coerce import js_trim
from ..zod_types import zod_body

router = APIRouter(prefix="/v1/events", tags=["events"])

EventId = Annotated[str, Path(description="Event id.")]
THIS_EVENT = EventRef(source="path", name="id")

MAX_OWN_DIVISIONS = 50

NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "No such event."}
}
ON_EVENT: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope on this event."},
}


class EventDivisionsData(BaseModel):
    """An event's divisions."""

    groups: list[list[str]] = Field(
        ...,
        description=(
            "The divisions in display groups: the chosen shared divisions in "
            "the shared list's groups, then the event's own, then Other."
        ),
    )
    divisions: list[str] = Field(..., description="The same divisions, flat.")
    shared: list[str] = Field(
        ...,
        description=(
            "The shared divisions the event runs, in the shared list's order; "
            "the whole shared list when it chose none."
        ),
    )
    own: list[str] = Field(
        ..., description="The event's own divisions, in the order they were added."
    )
    chosen: bool = Field(
        ...,
        description=(
            "Whether the event chose its divisions. False: it runs the whole "
            "shared list."
        ),
    )


class EventDivisionsResponse(Envelope):
    """``GET``/``PUT /v1/events/{id}/divisions``."""

    data: EventDivisionsData = Field(..., description="The event's divisions.")


class PutEventDivisionsBody(ZodModel):
    """Body of ``PUT /v1/events/{id}/divisions``. Both empty: the whole shared
    list again."""

    shared: list[str] = Field(
        ...,
        max_length=100,
        description=(
            "Shared divisions the event runs, by name; Other is always offered "
            "and cannot be sent."
        ),
    )
    own: list[str] = Field(
        ...,
        max_length=MAX_OWN_DIVISIONS,
        description=(
            "The event's own divisions, in order: names not on the shared list, "
            f"at most {OTHER_DIVISION_MAX_LENGTH} characters each, at most "
            f"{MAX_OWN_DIVISIONS}."
        ),
    )


async def _load(db: AsyncSession, event_id: str) -> Event:
    row = await db.get(Event, event_id)
    if row is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")
    return row


def _checked(body: PutEventDivisionsBody) -> tuple[list[str], list[str]]:
    """The body's shared and own divisions, trimmed and checked."""
    shared: list[str] = []
    for raw in body.shared:
        name = js_trim(raw)
        if name == OTHER_DIVISION:
            raise bad_request("Other is always offered; do not send it")
        if name not in CHOOSABLE_DIVISIONS:
            raise bad_request(f"{name or 'A blank name'} is not a shared division")
        if name not in shared:
            shared.append(name)
    taken = {d.casefold() for d in (*CHOOSABLE_DIVISIONS, OTHER_DIVISION)}
    own: list[str] = []
    for raw in body.own:
        name = js_trim(raw)
        if not name:
            raise bad_request("An event's own division needs a name")
        if len(name) > OTHER_DIVISION_MAX_LENGTH:
            raise bad_request(
                f"Division names are at most {OTHER_DIVISION_MAX_LENGTH} characters"
            )
        if name.casefold() in taken:
            raise bad_request(
                f"{name} is already a shared division; choose it from the list"
            )
        if name.casefold() in {d.casefold() for d in own}:
            raise bad_request(f"{name} is listed twice")
        own.append(name)
    if len(own) > MAX_OWN_DIVISIONS:
        raise bad_request(
            f"An event has at most {MAX_OWN_DIVISIONS} of its own divisions"
        )
    return shared, own


@router.get(
    "/{id}/divisions",
    response_model=EventDivisionsResponse,
    summary="An event's divisions",
    description=(
        "The divisions the event runs (ADR-0018): the shared divisions it "
        "chose, in the shared list's groups, then its own, then Other. An "
        "event that chose none runs the whole shared list. Public."
    ),
    responses=NOT_FOUND,
)
async def get_event_divisions(
    id: EventId, db: AsyncSession = Depends(get_db_session)
) -> dict[str, Any]:
    """An event's divisions. Intentionally public."""
    await _load(db, id)
    return success((await load_event_divisions(db, id)).as_wire())


@router.put(
    "/{id}/divisions",
    response_model=EventDivisionsResponse,
    summary="Set an event's divisions",
    description=(
        "Requires deejaytools.events.write on the event: its event managers, "
        "and admins. Replaces the shared divisions the event runs and its own "
        "(both empty: the whole shared list). The event's sessions follow: a "
        "division taken away goes from each of them, and one added comes to "
        "each as standard; a division kept keeps its state and limits. "
        "Sessions that are over or cancelled are left as they ran. 409 "
        "DIVISION_IN_USE when a division taken away is still used by the "
        "event's song submissions, check-ins or runs; the message says which."
    ),
    responses={
        **ON_EVENT,
        **NOT_FOUND,
        409: {"model": ErrorResponse, "description": "A division is in use."},
    },
)
async def put_event_divisions(
    id: EventId,
    _caller: Caller = Depends(
        require_event_scope("deejaytools.events.write", THIS_EVENT)
    ),
    body: PutEventDivisionsBody = Depends(zod_body(PutEventDivisionsBody)),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Set an event's divisions."""
    event = change_feed.snapshot(await _load(db, id))
    shared, own = _checked(body)
    # The event's sessions are locked before the in-use check, as a check-in
    # locks its session before it inserts (lock_session_for_fill): a check-in
    # made meanwhile is either committed, and counted below, or waits, and
    # then finds its division gone.
    session_ids = list(
        (
            await db.execute(
                select(Session.id)
                .where(Session.event_id == id)
                .order_by(Session.id)
                .with_for_update()
            )
        ).scalars()
    )
    before = await load_event_divisions(db, id)
    after = build_event_divisions(shared, own)
    removed = [d for d in before.divisions if d not in after.divisions]
    added = [d for d in after.divisions if d not in before.divisions]
    in_use = await divisions_in_use(db, id, removed)
    if in_use:
        raise api_error(409, "DIVISION_IN_USE", in_use_message(in_use))
    await db.execute(delete(EventDivision).where(EventDivision.event_id == id))
    stamp = now_ms()
    rows = [
        {
            "id": str(uuid.uuid4()),
            "event_id": id,
            "division_name": name,
            "is_own": False,
            "sort_order": 0,
            "created_at": stamp,
        }
        for name in shared
    ] + [
        {
            "id": str(uuid.uuid4()),
            "event_id": id,
            "division_name": name,
            "is_own": True,
            "sort_order": i,
            "created_at": stamp,
        }
        for i, name in enumerate(own)
    ]
    if rows:
        await db.execute(insert(EventDivision), rows)
    await sync_session_divisions(db, id, removed, added)
    change_feed.record(
        db,
        "events",
        change_feed.UPDATED,
        event,
        fields=["divisions"],
        covers=["event_divisions"],
    )
    await db.commit()
    for session_id in session_ids:
        invalidate_session_cache(session_id)
    return success((await load_event_divisions(db, id)).as_wire())
