"""``/v1/admin/events/{id}/registrations`` and
``/v1/admin/event-registrations/{id}`` (docs/API.md).

An event's registration list, imported by an admin from the event's own
registration export, so the admin page can show who has not submitted
music yet. Optional per event. Reads are behind
``deejaytools.registrations.read``, changes behind
``deejaytools.registrations.write``; both are the admin role's only.

The list is plain data: matching it against the event's submissions is the
web app's job. The API keeps the admin's marks (``linked_label``,
``handled``, ``scratched``, ``note``) across re-imports through the shared
reconcile engine (:mod:`..reconcile`): an entry is kept by its normalized
(division, dancer_1, dancer_2), or renamed when its names were corrected
(:func:`..registration_names.registration_rename_score`). A preview shows the
plan first, and its fingerprint refuses an import onto a list that changed.

Scratching an entry (signed up, then withdrew from competing) keeps its songs
submitted to the event but hides the ones the app matched to it from the
event's public entry list, through ``event_song_submissions.hidden_by_registration_id``.
"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from typing import Annotated, Any, ClassVar

import sentry_sdk
from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, require_scope
from ..clock import now_ms
from ..database import get_db_session
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    conflict,
    error_body,
    success,
    success_list,
)
from ..event_divisions import load_event_divisions
from ..models import Event, EventRegistration, EventSongSubmission
from ..reconcile import Incoming, Stored, is_stale, plan
from ..registration_names import (
    division_for_registration,
    registration_rename_score,
)
from ..services import change_feed
from ..validation import ZodModel
from ..zod_coerce import js_trim
from ..zod_types import trimmed, zod_body

logger = get_logger()

router = APIRouter(prefix="/v1/admin", tags=["admin-event-registrations"])

#: Most entries one import may carry.
MAX_ENTRIES = 2000

#: The 409 an import answers when the list has changed since its preview.
STALE_PLAN_MESSAGE = (
    "The registration list changed since this import was previewed; preview it again."
)

Text200 = Annotated[str, trimmed(min_length=1, max_length=200)]
OptionalText200 = Annotated[str, trimmed(max_length=200)]
Note = Annotated[str, trimmed(max_length=1000)]


def name_key(value: str | None) -> str:
    """``value`` with case, accents and spacing ignored, as ``entry_key`` compares."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(bare.casefold().split())


def entry_key(division: str, dancer_1: str, dancer_2: str | None) -> str:
    """An entry's identity across imports: case, accents and spacing ignored."""
    return "|".join((name_key(division), name_key(dancer_1), name_key(dancer_2)))


class RegistrationItem(ZodModel):
    """One entry as an import sends it."""

    division: Text200 = Field(
        ..., description="Division, as the registration names it."
    )
    dancer_1: Text200 = Field(..., description="First dancer (or team name).")
    dancer_2: OptionalText200 | None = Field(
        None, description="Second dancer; omit or empty for none."
    )


def item_key(item: RegistrationItem) -> tuple[str | None, str]:
    """``item``'s stored ``dancer_2`` (empty is null) and its ``entry_key``."""
    dancer_2 = js_trim(item.dancer_2 or "") or None
    return dancer_2, entry_key(item.division, item.dancer_1, dancer_2)


def same_entry_key(
    division: str, dancer_1: str, dancer_2: str | None, divisions: Sequence[str]
) -> str:
    """``entry_key`` with the division read as the event's division it stands
    for, so "NextGen" and "Novice/Intermediate Routines" are one entry."""
    mapped = division_for_registration(division, divisions) or division
    return entry_key(mapped, dancer_1, dancer_2)


def entries_to_add(
    existing: Iterable[tuple[str, str, str | None]],
    items: Sequence[RegistrationItem],
    divisions: Sequence[str] = (),
) -> tuple[list[tuple[RegistrationItem, str | None, str]], int]:
    """The ``items`` an add-only import appends, in order, and how many it skips.

    ``existing`` is the list's ``(division, dancer_1, dancer_2)`` entries.
    An item is skipped when it is already on the list or earlier in
    ``items``: the same dancers in the same division, the division read as
    the one of the event's ``divisions`` it stands for. Each one added comes
    with its stored ``dancer_2`` and its ``entry_key``.
    """
    seen = {same_entry_key(d, d1, d2, divisions) for d, d1, d2 in existing}
    added: list[tuple[RegistrationItem, str | None, str]] = []
    for item in items:
        dancer_2, key = item_key(item)
        same = same_entry_key(item.division, item.dancer_1, dancer_2, divisions)
        if same in seen:
            continue
        seen.add(same)
        added.append((item, dancer_2, key))
    return added, len(items) - len(added)


class PutRegistrationsBody(ZodModel):
    """Body of ``PUT /v1/admin/events/{id}/registrations``, and of its preview."""

    entries: list[RegistrationItem] = Field(
        ...,
        max_length=MAX_ENTRIES,
        description="The whole list, in order. An empty list clears it.",
    )
    fingerprint: Annotated[str, trimmed(max_length=128)] | None = Field(
        None,
        description=(
            "The preview's fingerprint. When sent, the import is refused (409) "
            "if the list changed since that preview."
        ),
    )
    split: list[Annotated[str, trimmed(min_length=1, max_length=64)]] = Field(
        default_factory=list,
        max_length=MAX_ENTRIES,
        description=(
            "Ids of entries the preview proposed as renamed that are to be "
            "removed instead, with the incoming entry added as new."
        ),
    )


class PatchRegistrationBody(ZodModel):
    """Body of ``PATCH /v1/admin/event-registrations/{id}``.

    Every field is optional; ``linked_label`` and ``note`` take null to clear.
    """

    _NULLABLE: ClassVar[frozenset[str]] = frozenset({"linked_label", "note"})

    linked_label: OptionalText200 | None = Field(
        None, description="A submission's partnership label; null or empty clears it."
    )
    handled: bool | None = Field(
        None, description="Needs no submission here (handled elsewhere)."
    )
    note: Note | None = Field(None, description="Admin note; null or empty clears it.")
    scratched: bool | None = Field(
        None,
        description=(
            "Signed up, then withdrew from competing. Unscratching unhides every "
            "submission it hid."
        ),
    )
    hide_submission_ids: list[Annotated[str, trimmed(min_length=1)]] | None = Field(
        None,
        max_length=50,
        description=(
            "With a scratched entry: the event's submissions to hide from its "
            "public entry list, replacing those it hid before. Ids of other "
            "events' submissions are ignored."
        ),
    )


class RegistrationData(BaseModel):
    """A registration entry as the API returns it."""

    id: str = Field(..., description="Entry id.")
    event_id: str = Field(..., description="Event id.")
    position: int = Field(..., description="Order in the imported list, from 0.")
    division: str = Field(..., description="Division, as the registration names it.")
    dancer_1: str = Field(..., description="First dancer (or team name).")
    dancer_2: str | None = Field(None, description="Second dancer, if any.")
    linked_label: str | None = Field(
        None, description="Partnership label the admin linked it to by hand."
    )
    handled: bool = Field(..., description="Marked as needing no submission here.")
    note: str | None = Field(None, description="Admin note.")
    scratched: bool = Field(..., description="Signed up, then withdrew from competing.")
    hidden_submission_ids: list[str] = Field(
        ...,
        description="The event's submissions it hides from the public entry list.",
    )
    created_at: int = Field(..., description="First imported, epoch ms.")
    updated_at: int = Field(..., description="Last changed, epoch ms.")


class RegistrationResponse(Envelope[RegistrationData]):
    """One registration entry."""

    data: RegistrationData = Field(..., description="The entry.")


class RegistrationListResponse(Envelope[list[RegistrationData]]):
    """An event's registration list, in imported order."""

    data: list[RegistrationData] = Field(..., description="The entries.")


def map_registration(
    row: EventRegistration, hidden: list[str] | None = None
) -> dict[str, Any]:
    """An event_registrations row on the wire, with the submissions it hides."""
    return {
        "id": row.id,
        "event_id": row.event_id,
        "position": row.position,
        "division": row.division,
        "dancer_1": row.dancer_1,
        "dancer_2": row.dancer_2,
        "linked_label": row.linked_label,
        "handled": row.handled,
        "note": row.note,
        "scratched": row.scratched,
        "hidden_submission_ids": sorted(hidden or []),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def without_notes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` with every admin ``note`` null, for callers other than an admin."""
    return [{**row, "note": None} for row in rows]


def _entry(
    row: EventRegistration, hidden: dict[str, list[str]], show_note: bool
) -> dict[str, Any]:
    entry = map_registration(row, hidden.get(row.id))
    return entry if show_note else {**entry, "note": None}


def _internal() -> JSONResponse:
    return JSONResponse(
        status_code=500, content=error_body(ErrorCode.INTERNAL, "Internal server error")
    )


async def _require_event(session: AsyncSession, event_id: str) -> None:
    found = (
        await session.execute(select(Event.id).where(Event.id == event_id).limit(1))
    ).scalar_one_or_none()
    if found is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")


async def _hidden_by(
    session: AsyncSession, registration_ids: list[str]
) -> dict[str, list[str]]:
    """Each registration's hidden submission ids."""
    out: dict[str, list[str]] = {}
    if not registration_ids:
        return out
    rows = (
        await session.execute(
            select(
                EventSongSubmission.hidden_by_registration_id, EventSongSubmission.id
            ).where(EventSongSubmission.hidden_by_registration_id.in_(registration_ids))
        )
    ).all()
    for reg_id, sub_id in rows:
        if reg_id is not None:
            out.setdefault(reg_id, []).append(sub_id)
    return out


async def registration_rows(
    session: AsyncSession, event_id: str
) -> list[dict[str, Any]]:
    """An event's registration entries on the wire, in imported order."""
    rows = (
        (
            await session.execute(
                select(EventRegistration)
                .where(EventRegistration.event_id == event_id)
                .order_by(EventRegistration.position)
            )
        )
        .scalars()
        .all()
    )
    hidden = await _hidden_by(session, [r.id for r in rows])
    return [map_registration(r, hidden.get(r.id)) for r in rows]


EventId = Annotated[str, Path(description="Event id.")]
RegistrationId = Annotated[str, Path(description="Registration entry id.")]
AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope."},
}
INTERNAL: dict[int | str, dict[str, Any]] = {
    500: {"model": ErrorResponse, "description": "The query or write failed."}
}


@router.get(
    "/events/{id}/registrations",
    response_model=RegistrationListResponse,
    summary="List an event's registrations",
    description=(
        "The event's imported registration list, in order; empty when none "
        "was imported. Requires deejaytools.registrations.read."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such event."},
        **INTERNAL,
    },
)
async def list_registrations(
    id: EventId,
    _caller: Caller = Depends(require_scope("deejaytools.registrations.read")),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """List an event's registrations."""
    await _require_event(session, id)
    try:
        return success_list(await registration_rows(session, id))
    except SQLAlchemyError as exc:
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE, f"registration_list_failed event={id}: {exc!r}"
            )
        )
        return _internal()


class PlanNames(BaseModel):
    """An entry's division and dancers."""

    division: str = Field(..., description="Division.")
    dancer_1: str = Field(..., description="First dancer (or team name).")
    dancer_2: str | None = Field(None, description="Second dancer, if any.")


class PlanRename(BaseModel):
    """An entry on the list that the import renames: it keeps its id and marks."""

    id: str = Field(..., description="The entry's id.")
    position: int = Field(..., description="Its position in the import, from 0.")
    from_: PlanNames = Field(..., alias="from", description="As on the list now.")
    to: PlanNames = Field(..., description="As the import names it.")
    ambiguous: bool = Field(
        ..., description="Another entry was as close a match: worth a look."
    )


class PlanAdd(PlanNames):
    """An entry the import adds."""

    position: int = Field(..., description="Its position in the import, from 0.")


class PlanRemove(PlanNames):
    """An entry the import removes, with the marks that go with it."""

    id: str = Field(..., description="The entry's id.")
    linked_label: str | None = Field(None, description="Its hand-made link.")
    handled: bool = Field(..., description="Marked as needing no submission.")
    scratched: bool = Field(..., description="Marked as withdrawn.")
    hidden_submission_count: int = Field(
        ..., description="Submissions it hides, shown again once it is removed."
    )


class PlanCounts(BaseModel):
    """How many entries of each kind."""

    kept: int = Field(..., description="Unchanged.")
    renamed: int = Field(..., description="Renamed, keeping id and marks.")
    added: int = Field(..., description="New.")
    removed: int = Field(..., description="Removed.")


class RegistrationPlanData(BaseModel):
    """What an import would do to the list."""

    fingerprint: str = Field(
        ..., description="Send back with the import to refuse it if the list changed."
    )
    counts: PlanCounts = Field(..., description="How many of each kind.")
    renamed: list[PlanRename] = Field(..., description="Renamed entries.")
    added: list[PlanAdd] = Field(..., description="New entries.")
    removed: list[PlanRemove] = Field(..., description="Removed entries.")


class RegistrationPlanResponse(Envelope[RegistrationPlanData]):
    """A registration import's reconcile plan."""

    data: RegistrationPlanData = Field(..., description="The plan.")


@router.post(
    "/events/{id}/registrations/preview",
    response_model=RegistrationPlanResponse,
    response_model_by_alias=True,
    summary="Preview replacing an event's registrations",
    description=(
        "What PUT /v1/admin/events/{id}/registrations would do with the same "
        "body, without changing anything: entries kept, renamed (a corrected "
        "name keeps the entry's id and marks), added and removed, and the "
        "fingerprint to send with the import. Requires "
        "deejaytools.registrations.write."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid body."},
        404: {"model": ErrorResponse, "description": "No such event."},
        **INTERNAL,
    },
)
async def preview_put_registrations(
    id: EventId,
    _caller: Caller = Depends(require_scope("deejaytools.registrations.write")),
    body: PutRegistrationsBody = Depends(zod_body(PutRegistrationsBody)),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Preview replacing an event's registration list."""
    await _require_event(session, id)
    return await preview_registrations(session, id, body)


@router.put(
    "/events/{id}/registrations",
    response_model=RegistrationListResponse,
    summary="Replace an event's registrations",
    description=(
        "Replaces the event's list with entries, in order, as the preview "
        "plans it. An entry whose division and dancers match one already "
        "there (case, accents and spacing ignored), or that renames one (same "
        "division, names exact or close), keeps its id and its marks; the "
        "rest are new, and entries not sent are removed. With the preview's "
        "fingerprint, a list changed since is refused (409); split turns "
        "proposed renames into a remove and an add. Requires "
        "deejaytools.registrations.write."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid body."},
        404: {"model": ErrorResponse, "description": "No such event."},
        409: {"model": ErrorResponse, "description": "List changed since the preview."},
        **INTERNAL,
    },
)
async def put_registrations(
    id: EventId,
    caller: Caller = Depends(require_scope("deejaytools.registrations.write")),
    body: PutRegistrationsBody = Depends(zod_body(PutRegistrationsBody)),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Replace an event's registration list, keeping marks on unchanged entries."""
    await _require_event(session, id)
    return await replace_registrations(session, id, body, caller)


def _stored(rows: Sequence[EventRegistration]) -> list[Stored[EventRegistration]]:
    return [
        Stored(id=row.id, key=row.entry_key, version=str(row.updated_at), item=row)
        for row in rows
    ]


def _incoming(
    items: Sequence[RegistrationItem],
) -> list[Incoming[tuple[RegistrationItem, str | None]]]:
    out: list[Incoming[tuple[RegistrationItem, str | None]]] = []
    for item in items:
        dancer_2, key = item_key(item)
        out.append(Incoming(key=key, item=(item, dancer_2)))
    return out


def _rename_score(
    row: EventRegistration, incoming: tuple[RegistrationItem, str | None]
) -> float | None:
    item, dancer_2 = incoming
    return registration_rename_score(
        (row.division, row.dancer_1, row.dancer_2),
        (item.division, item.dancer_1, dancer_2),
    )


async def _existing_rows(session: AsyncSession, id: str) -> list[EventRegistration]:
    return list(
        (
            await session.execute(
                select(EventRegistration)
                .where(EventRegistration.event_id == id)
                .order_by(EventRegistration.position)
            )
        )
        .scalars()
        .all()
    )


def _names(division: str, dancer_1: str, dancer_2: str | None) -> dict[str, Any]:
    return {"division": division, "dancer_1": dancer_1, "dancer_2": dancer_2}


async def preview_registrations(
    session: AsyncSession, id: str, body: PutRegistrationsBody
) -> Any:
    """The reconcile plan replacing ``id``'s list with ``body.entries`` would
    carry out, without changing anything: what is kept, renamed, added and
    removed, and the fingerprint to send back with the import."""
    try:
        existing = await _existing_rows(session, id)
        incoming = _incoming(body.entries)
        result = plan(_stored(existing), incoming, _rename_score, split=body.split)
        by_id = {row.id: row for row in existing}
        hidden = await _hidden_by(session, result.removed)
        ambiguous = set(result.ambiguous)
        renamed = []
        for rename in result.renamed:
            row = by_id[rename.stored_id]
            item, dancer_2 = incoming[rename.index].item
            renamed.append(
                {
                    "id": row.id,
                    "position": rename.index,
                    "from": _names(row.division, row.dancer_1, row.dancer_2),
                    "to": _names(item.division, item.dancer_1, dancer_2),
                    "ambiguous": row.id in ambiguous,
                }
            )
        added = []
        for index in result.added:
            item, dancer_2 = incoming[index].item
            added.append(
                {"position": index, **_names(item.division, item.dancer_1, dancer_2)}
            )
        removed = []
        for stored_id in result.removed:
            row = by_id[stored_id]
            removed.append(
                {
                    "id": row.id,
                    **_names(row.division, row.dancer_1, row.dancer_2),
                    "linked_label": row.linked_label,
                    "handled": row.handled,
                    "scratched": row.scratched,
                    "hidden_submission_count": len(hidden.get(row.id, [])),
                }
            )
        return success(
            {
                "fingerprint": result.fingerprint,
                "counts": result.counts(),
                "renamed": renamed,
                "added": added,
                "removed": removed,
            }
        )
    except SQLAlchemyError as exc:
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE, f"registration_preview_failed event={id}: {exc!r}"
            )
        )
        return _internal()


async def replace_registrations(
    session: AsyncSession,
    id: str,
    body: PutRegistrationsBody,
    caller: Caller,
    *,
    show_note: bool = True,
) -> Any:
    """Replace ``id``'s list with ``body.entries`` through the reconcile plan.

    The import behind both the admin route and the event-staff route; the
    event is known to exist and authorization is the caller's. Entries kept
    or renamed keep their id and marks (``linked_label``, ``handled``,
    ``scratched``, ``note`` and the submissions they hide); a renamed one
    takes the new names. With a ``fingerprint`` from the preview, a list that
    changed since is refused (409). With ``show_note`` false the answer
    carries every ``note`` as null.
    """
    now = now_ms()
    try:
        existing = await _existing_rows(session, id)
        stored = _stored(existing)
        if body.fingerprint and is_stale(body.fingerprint, stored):
            raise conflict(STALE_PLAN_MESSAGE)
        incoming = _incoming(body.entries)
        result = plan(stored, incoming, _rename_score, split=body.split)
        by_id = {row.id: row for row in existing}

        for stored_id, index in result.kept:
            item, dancer_2 = incoming[index].item
            row = by_id[stored_id]
            row.position = index
            row.division = item.division
            row.dancer_1 = item.dancer_1
            row.dancer_2 = dancer_2
            row.updated_at = now
        for rename in result.renamed:
            item, dancer_2 = incoming[rename.index].item
            row = by_id[rename.stored_id]
            row.position = rename.index
            row.division = item.division
            row.dancer_1 = item.dancer_1
            row.dancer_2 = dancer_2
            row.entry_key = incoming[rename.index].key
            row.updated_at = now
        for index in result.added:
            item, dancer_2 = incoming[index].item
            session.add(
                EventRegistration(
                    id=str(uuid.uuid4()),
                    event_id=id,
                    position=index,
                    division=item.division,
                    dancer_1=item.dancer_1,
                    dancer_2=dancer_2,
                    entry_key=incoming[index].key,
                    handled=False,
                    created_at=now,
                    updated_at=now,
                )
            )
        if result.removed:
            await session.execute(
                delete(EventRegistration).where(
                    EventRegistration.id.in_(result.removed)
                )
            )
        change_feed.record(
            session,
            "event_registrations",
            change_feed.SUMMARY,
            {"event_id": id, "kind": "import", **result.counts()},
            covers=["event_registrations", "event_song_submissions"],
        )
        await session.commit()
        rows = await registration_rows(session, id)
        return success_list(rows if show_note else without_notes(rows))
    except SQLAlchemyError as exc:
        await session.rollback()
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"registration_import_failed event={id} user={caller.user_id}: {exc!r}",
            )
        )
        return _internal()


async def append_registrations(
    session: AsyncSession, id: str, body: PutRegistrationsBody, caller: Caller
) -> Any:
    """Append to ``id``'s list the entries of ``body`` not already on it.

    Entries already there, their marks and their order are left as they are;
    the new ones follow them in the order sent. The event is known to exist
    and authorization is the caller's. Answers the added and skipped counts.
    """
    now = now_ms()
    try:
        existing = (
            await session.execute(
                select(
                    EventRegistration.division,
                    EventRegistration.dancer_1,
                    EventRegistration.dancer_2,
                    EventRegistration.position,
                ).where(EventRegistration.event_id == id)
            )
        ).all()
        divisions = (await load_event_divisions(session, id)).divisions
        add, skipped = entries_to_add(
            [(r.division, r.dancer_1, r.dancer_2) for r in existing],
            body.entries,
            divisions,
        )
        start = max((r.position for r in existing), default=-1) + 1
        for offset, (item, dancer_2, key) in enumerate(add):
            session.add(
                EventRegistration(
                    id=str(uuid.uuid4()),
                    event_id=id,
                    position=start + offset,
                    division=item.division,
                    dancer_1=item.dancer_1,
                    dancer_2=dancer_2,
                    entry_key=key,
                    handled=False,
                    created_at=now,
                    updated_at=now,
                )
            )
        if add:
            change_feed.record(
                session,
                "event_registrations",
                change_feed.SUMMARY,
                {
                    "event_id": id,
                    "kind": "append",
                    "added": len(add),
                    "skipped": skipped,
                },
                covers=["event_registrations"],
            )
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"registration_append_failed event={id} user={caller.user_id}: {exc!r}",
            )
        )
        return _internal()
    return success({"added": len(add), "skipped": skipped})


@router.patch(
    "/event-registrations/{id}",
    response_model=RegistrationResponse,
    summary="Mark a registration entry",
    description=(
        "Sets the admin's marks on one entry: linked_label, handled, note and "
        "scratched; fields not sent are left as they are. A scratched entry "
        "hides hide_submission_ids from the event's public entry list; "
        "unscratching unhides them. Requires deejaytools.registrations.write."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid body."},
        404: {"model": ErrorResponse, "description": "No such entry."},
        **INTERNAL,
    },
)
async def patch_registration(
    id: RegistrationId,
    caller: Caller = Depends(require_scope("deejaytools.registrations.write")),
    body: PatchRegistrationBody = Depends(zod_body(PatchRegistrationBody)),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Set an entry's marks."""
    row = await session.get(EventRegistration, id)
    if row is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Registration not found")
    return await mark_registration(session, row, body, caller)


async def mark_registration(
    session: AsyncSession,
    row: EventRegistration,
    body: PatchRegistrationBody,
    caller: Caller,
    *,
    show_note: bool = True,
) -> Any:
    """Set the marks ``body`` sends on ``row``; fields not sent are left as they are.

    Behind both the admin route and the event-staff route; authorization is
    the caller's. With ``show_note`` false the answer's ``note`` is null.
    """
    id = row.id
    sent = body.model_fields_set
    scratched = (
        body.scratched
        if "scratched" in sent and body.scratched is not None
        else row.scratched
    )
    if body.hide_submission_ids is not None and not scratched:
        raise api_error(
            400,
            ErrorCode.BAD_REQUEST,
            "hide_submission_ids needs a scratched entry",
        )
    if "linked_label" in sent:
        row.linked_label = js_trim(body.linked_label or "") or None
    if "handled" in sent and body.handled is not None:
        row.handled = body.handled
    if "note" in sent:
        row.note = js_trim(body.note or "") or None
    row.scratched = scratched
    if not sent & {
        "linked_label",
        "handled",
        "note",
        "scratched",
        "hide_submission_ids",
    }:
        return success(_entry(row, await _hidden_by(session, [id]), show_note))
    row.updated_at = now_ms()
    try:
        if not scratched or body.hide_submission_ids is not None:
            await session.execute(
                update(EventSongSubmission)
                .where(EventSongSubmission.hidden_by_registration_id == id)
                .values(hidden_by_registration_id=None)
            )
        if scratched and body.hide_submission_ids:
            await session.execute(
                update(EventSongSubmission)
                .where(
                    EventSongSubmission.id.in_(body.hide_submission_ids),
                    EventSongSubmission.event_id == row.event_id,
                )
                .values(hidden_by_registration_id=id)
            )
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"registration_patch_failed id={id} user={caller.user_id}: {exc!r}",
            )
        )
        return _internal()
    await session.refresh(row)
    return success(_entry(row, await _hidden_by(session, [id]), show_note))
