"""``/v1/fx`` and ``/v1/events/{id}/fx``: FX music (ADR-0015).

A shared pool of FX songs (stingers, bumpers, walk-ons), each in a category,
for event staff only, and the FX an event's managers pick from it for the
event.

- **The pool** (``/v1/fx/songs``, ``/v1/fx/categories``) is about no one
  event. Reading it needs ``deejaytools.fx.read`` and adding to it
  ``deejaytools.fx.write``, each held through a role (an admin's) or on any
  event (``require_scope(..., any_event=True)``): every event's coordinators,
  DJs, Routines staff and event managers read it, its event managers add to it. A song is
  changed or removed only by whoever uploaded it, or an admin. Categories
  are an admin's (``deejaytools.fx-categories.write``, through a role).
  The pool lists songs; it does not hand out their files. Songs are added
  by chunked upload (``routers/fx_uploads.py``): a ``build_fx_song`` Drive
  job stores the upload untouched in ``<root>/FX/_originals/``, and a
  ``retag_fx_song`` job writes the tagged file in ``<root>/FX/`` from it,
  again whenever the song's title or category changes.
- **An event's FX** (``/v1/events/{id}/fx``) is event-scoped: its event
  managers (``deejaytools.fx.write`` on the event) add and remove pool
  songs, and its staff (``deejaytools.fx.read`` on the event) list them.
  Each added song's tagged file is copied into the event's Drive folder,
  ``<event>/FX/<category>/``, which is shared with the event's DJs, Routines
  staff and event managers already (ADR-0012), by a ``place_event_fx`` Drive job, once: a
  later re-tag changes the pool's file, not the events' copies.

Removing a song from the pool leaves the events it was added to as they
are: their copies stay until it is removed from each.

- **Event-only FX** are uploaded straight to one event by its event managers
  (``POST /v1/events/{id}/fx/upload/chunk``, ``routers/fx_uploads.py``): an
  ``fx_songs`` row with ``event_id`` set, stored, tagged and copied by the
  same jobs, its tagged file in ``<root>/FX/_event_only/``. It is never in
  the pool, so it is listed only on its event, cannot be added to another,
  and removing it from its event removes it.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from mini_app_polis.logger import get_logger
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..auth import Caller, EventRef, is_admin, require_event_scope, require_scope
from ..clock import now_ms
from ..database import get_db_session
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    bad_request,
    conflict,
    not_found,
    success,
    success_list,
)
from ..models import Event, EventFxSong, FxCategory, FxSong, FxUpload, User
from ..services import change_feed
from ..services.drive_jobs import PLACE_EVENT_FX, RETAG_FX_SONG, add_drive_job
from ..services.drive_jobs.fx_jobs import category_names
from ..validation import ZodModel
from ..zod_coerce import js_trim
from ..zod_types import trimmed, zod_body

logger = get_logger()

router = APIRouter(tags=["fx"])

THIS_EVENT = EventRef(source="path", name="id")

DRIVE_FOLDER_URL = "https://drive.google.com/drive/folders/{folder_id}"

CategoryName = Annotated[str, trimmed(min_length=1, max_length=60)]
Title = Annotated[str, trimmed(min_length=1, max_length=120)]

AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope."},
}


# ---------------------------------------------------------------------------
# Wire models
# ---------------------------------------------------------------------------


class FxCategoryData(BaseModel):
    """An FX category: shared, or one event's own; top-level, or a
    sub-category of one."""

    id: str = Field(..., description="Category id.")
    name: str = Field(..., description="Category name.")
    parent_id: str | None = Field(
        ..., description="The category this is a sub-category of; null at top level."
    )
    event_id: str | None = Field(
        ..., description="The event this category belongs to; null when shared."
    )
    song_count: int = Field(
        ...,
        description=(
            "Songs directly in it: pool songs for a shared category, the "
            "event's own songs for an event's."
        ),
    )
    created_at: int = Field(..., description="Created, epoch ms.")
    updated_at: int = Field(..., description="Last changed, epoch ms.")


class FxCategoryResponse(Envelope[FxCategoryData]):
    """One category."""

    data: FxCategoryData = Field(..., description="The category.")


class FxCategoryListResponse(Envelope[list[FxCategoryData]]):
    """Categories by name, each top-level one followed by its sub-categories."""

    data: list[FxCategoryData] = Field(..., description="The categories.")


class FxSongData(BaseModel):
    """A song in the FX pool."""

    id: str = Field(..., description="FX song id.")
    title: str = Field(..., description="Title.")
    category_id: str | None = Field(
        ..., description="Category id: a top-level category or a sub-category."
    )
    category_name: str | None = Field(..., description="Top-level category name.")
    subcategory_name: str | None = Field(
        ..., description="Sub-category name; null when directly in the category."
    )
    original_filename: str = Field(..., description="The file as uploaded.")
    mime_type: str = Field(..., description="Detected audio format.")
    size_bytes: int = Field(..., description="File size in bytes.")
    ready: bool = Field(
        ...,
        description="Whether its tagged file is written yet (added to events after).",
    )
    uploaded_by_user_id: str = Field(..., description="users.id of the uploader.")
    uploaded_by_name: str = Field(..., description="The uploader's name.")
    editable: bool = Field(
        ..., description="Whether the caller may change or remove it."
    )
    event_count: int = Field(..., description="Events it has been added to.")
    created_at: int = Field(..., description="Uploaded, epoch ms.")
    updated_at: int = Field(..., description="Last changed, epoch ms.")


class FxSongResponse(Envelope[FxSongData]):
    """One FX song."""

    data: FxSongData = Field(..., description="The song.")


class FxSongListResponse(Envelope[list[FxSongData]]):
    """The pool's songs, by category then title."""

    data: list[FxSongData] = Field(..., description="The songs.")


class EventFxData(BaseModel):
    """An FX song added to an event."""

    id: str = Field(..., description="Id of the song's place on the event.")
    event_id: str = Field(..., description="Event id.")
    fx_song_id: str = Field(..., description="FX song id.")
    title: str = Field(..., description="Title.")
    category_name: str | None = Field(..., description="Top-level category name.")
    subcategory_name: str | None = Field(
        ..., description="Sub-category name; null when directly in the category."
    )
    in_pool: bool = Field(
        ...,
        description=(
            "False once the song has been removed from the pool, and for a "
            "song uploaded for this event only."
        ),
    )
    event_only: bool = Field(
        ..., description="Uploaded for this event only, not from the pool."
    )
    added_by_user_id: str = Field(..., description="users.id of who added it.")
    added_by_name: str = Field(..., description="Name of who added it.")
    copied: bool = Field(
        ..., description="Whether its copy is in the event's Drive folder yet."
    )
    folder_url: str | None = Field(
        ..., description="The category folder holding the copy; null until copied."
    )
    created_at: int = Field(..., description="Added, epoch ms.")


class EventFxResponse(Envelope[EventFxData]):
    """One event FX song."""

    data: EventFxData = Field(..., description="The event's FX song.")


class EventFxListResponse(Envelope[list[EventFxData]]):
    """An event's FX songs, by category then title."""

    data: list[EventFxData] = Field(..., description="The event's FX songs.")


class DeletedData(BaseModel):
    """Confirmation of a delete."""

    deleted: bool = Field(..., description="Always true.")


class DeletedResponse(Envelope[DeletedData]):
    """Delete confirmation envelope."""

    data: DeletedData = Field(..., description="Confirmation.")


class CategoryBody(ZodModel):
    """Body of renaming a category."""

    name: CategoryName = Field(..., description="Category name, 1-60 characters.")


class CreateCategoryBody(ZodModel):
    """Body of creating a category, shared or an event's."""

    name: CategoryName = Field(..., description="Category name, 1-60 characters.")
    parent_id: str | None = Field(
        None,
        description=(
            "Make it a sub-category of this top-level category (of the same "
            "scope: shared, or the same event's)."
        ),
    )


class PatchFxSongBody(ZodModel):
    """Body of ``PATCH /v1/fx/songs/{id}``. Every field optional."""

    title: Title | None = Field(None, description="Title, 1-120 characters.")
    category_id: str | None = Field(None, description="Category id.")


class AddEventFxBody(ZodModel):
    """Body of ``POST /v1/events/{id}/fx``."""

    fx_song_id: str = Field(..., description="The pool song to add.")


CategoryId = Annotated[str, Path(description="Category id.")]
SongId = Annotated[str, Path(description="FX song id.")]
EventId = Annotated[str, Path(description="Event id.")]
EventFxId = Annotated[str, Path(description="Id of the song's place on the event.")]
EventCategoryId = Annotated[str, Path(description="Category id, one of the event's.")]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _category_name_taken(
    session: AsyncSession,
    name: str,
    *,
    parent_id: str | None,
    event_id: str | None,
    other_than: str | None = None,
) -> bool:
    """Whether a sibling (same event or shared, same parent) has the name."""
    query = select(FxCategory.id).where(
        func.lower(FxCategory.name) == name.lower(),
        FxCategory.parent_id.is_(None)
        if parent_id is None
        else FxCategory.parent_id == parent_id,
        FxCategory.event_id.is_(None)
        if event_id is None
        else FxCategory.event_id == event_id,
    )
    if other_than is not None:
        query = query.where(FxCategory.id != other_than)
    return (await session.execute(query.limit(1))).first() is not None


def _song_count(category_id: Any, *, shared: bool) -> Any:  # noqa: ANN401
    """The live songs in a category: a shared one counts pool songs only."""
    songs = (
        select(func.count())
        .select_from(FxSong)
        .where(FxSong.category_id == category_id, FxSong.deleted_at.is_(None))
    )
    if shared:
        songs = songs.where(FxSong.event_id.is_(None))
    return songs


def _category_dict(row: FxCategory, song_count: int) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "parent_id": row.parent_id,
        "event_id": row.event_id,
        "song_count": int(song_count),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def _map_category(session: AsyncSession, row: FxCategory) -> dict[str, Any]:
    songs = _song_count(row.id, shared=row.event_id is None)
    return _category_dict(row, (await session.execute(songs)).scalar_one())


async def _list_categories(session: AsyncSession, event_id: str | None) -> Any:
    """The shared categories (or one event's), each top-level one followed by
    its sub-categories, by name."""
    parent = aliased(FxCategory)
    # Counted in the one query, not once per category: a correlated subquery
    # per row, where a count per mapped category was an N+1.
    song_count = (
        _song_count(FxCategory.id, shared=event_id is None)
        .scalar_subquery()
        .label("song_count")
    )
    rows = (
        await session.execute(
            select(FxCategory, song_count)
            .outerjoin(parent, parent.id == FxCategory.parent_id)
            .where(
                FxCategory.event_id.is_(None)
                if event_id is None
                else FxCategory.event_id == event_id
            )
            .order_by(
                func.lower(func.coalesce(parent.name, FxCategory.name)),
                func.coalesce(parent.id, FxCategory.id),
                FxCategory.parent_id.is_not(None),
                func.lower(FxCategory.name),
                FxCategory.id,
            )
        )
    ).all()
    return success_list([_category_dict(r.FxCategory, r.song_count) for r in rows])


async def _create_category(
    session: AsyncSession,
    caller: Caller,
    body: CreateCategoryBody,
    *,
    event_id: str | None,
) -> dict[str, Any]:
    """Create a category in a scope (shared, or the event's), under
    ``body.parent_id`` when given: a top-level category of the same scope."""
    if body.parent_id is not None:
        parent = await session.get(FxCategory, body.parent_id)
        if parent is None or parent.event_id != event_id:
            raise not_found("Category")
        if parent.parent_id is not None:
            raise bad_request("A sub-category cannot have sub-categories")
    if await _category_name_taken(
        session, body.name, parent_id=body.parent_id, event_id=event_id
    ):
        raise conflict("A category with that name already exists there")
    now = now_ms()
    row = FxCategory(
        id=str(uuid.uuid4()),
        name=body.name,
        created_by=caller.user_id,
        parent_id=body.parent_id,
        event_id=event_id,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise conflict("A category with that name already exists there") from exc
    return success(await _map_category(session, row))


async def _scoped_category(
    session: AsyncSession, category_id: str, *, event_id: str | None
) -> FxCategory:
    """A category of the scope: shared, or the event's own; 404 otherwise."""
    row = await session.get(FxCategory, category_id)
    if row is None or row.event_id != event_id:
        raise not_found("Category")
    return row


async def _rename_category(
    session: AsyncSession, row: FxCategory, body: CategoryBody
) -> dict[str, Any]:
    """Rename a category; a shared one's pool songs (its own and its
    sub-categories') are re-tagged."""
    if await _category_name_taken(
        session,
        body.name,
        parent_id=row.parent_id,
        event_id=row.event_id,
        other_than=row.id,
    ):
        raise conflict("A category with that name already exists there")
    if row.name != body.name:
        row.name = body.name
        row.updated_at = now_ms()
        if row.event_id is None:
            await _retag(session, category_id=row.id)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise conflict("A category with that name already exists there") from exc
    return success(await _map_category(session, row))


async def _delete_category(session: AsyncSession, row: FxCategory) -> dict[str, Any]:
    """Delete a category with no sub-categories and no songs in it."""
    has_children = (
        await session.execute(
            select(FxCategory.id).where(FxCategory.parent_id == row.id).limit(1)
        )
    ).first() is not None
    if has_children:
        raise conflict("Delete its sub-categories first")
    if (await _map_category(session, row))["song_count"]:
        raise conflict("Move or remove the category's songs first")
    await session.delete(row)
    await session.commit()
    return success({"deleted": True})


async def check_song_category(
    session: AsyncSession, category_id: str, *, event_id: str | None
) -> None:
    """A song's category: a shared one, or (for a song uploaded for one
    event) that event's own; 404 otherwise."""
    row = await session.get(FxCategory, category_id)
    if row is None or row.event_id not in (None, event_id):
        raise not_found("Category")


async def _song_rows(
    session: AsyncSession, *, song_id: str | None = None, category_id: str | None = None
) -> list[Any]:
    """Live pool songs with their category, uploader and event count."""
    events = (
        select(EventFxSong.fx_song_id, func.count().label("n"))
        .group_by(EventFxSong.fx_song_id)
        .subquery()
    )
    category_name, subcategory_name, joins = category_names()
    query = (
        joins(
            select(
                FxSong,
                category_name,
                subcategory_name,
                User.first_name,
                User.last_name,
                func.coalesce(events.c.n, 0).label("event_count"),
            )
        )
        .outerjoin(User, User.id == FxSong.uploaded_by_user_id)
        .outerjoin(events, events.c.fx_song_id == FxSong.id)
        .where(FxSong.deleted_at.is_(None), FxSong.event_id.is_(None))
    )
    if song_id is not None:
        query = query.where(FxSong.id == song_id)
    if category_id is not None:
        # A top-level category takes in its sub-categories' songs.
        subs = select(FxCategory.id).where(FxCategory.parent_id == category_id)
        query = query.where(
            or_(FxSong.category_id == category_id, FxSong.category_id.in_(subs))
        )
    query = query.order_by(
        func.lower(category_name),
        func.lower(func.coalesce(subcategory_name, "")),
        func.lower(FxSong.title),
        FxSong.id,
    )
    return list((await session.execute(query)).all())


def _name(first: str | None, last: str | None) -> str:
    return js_trim(" ".join(p for p in (first, last) if p))


def _may_change(caller: Caller, song: FxSong) -> bool:
    """Whoever uploaded a pool song, or an admin, changes or removes it."""
    return is_admin(caller) or song.uploaded_by_user_id == caller.user_id


def _map_song(row: Any, caller: Caller) -> dict[str, Any]:
    song: FxSong = row.FxSong
    return {
        "id": song.id,
        "title": song.title,
        "category_id": song.category_id,
        "category_name": row.category_name,
        "subcategory_name": row.subcategory_name,
        "original_filename": song.original_filename,
        "mime_type": song.mime_type,
        "size_bytes": song.size_bytes,
        "ready": song.tagged_file_id is not None,
        "uploaded_by_user_id": song.uploaded_by_user_id,
        "uploaded_by_name": _name(row.first_name, row.last_name),
        "editable": _may_change(caller, song),
        "event_count": int(row.event_count),
        "created_at": song.created_at,
        "updated_at": song.updated_at,
    }


async def one_song(session: AsyncSession, song_id: str, caller: Caller) -> Any:
    """One pool song as the pool lists it, for ``caller`` (whether they may
    change it). Raises 404 for an unknown, removed or event-only song."""
    rows = await _song_rows(session, song_id=song_id)
    if not rows:
        raise not_found("FX song")
    return _map_song(rows[0], caller)


async def _live_song(session: AsyncSession, song_id: str) -> FxSong:
    """A song in the pool: a removed one, or one uploaded for one event, is
    not found."""
    song = await session.get(FxSong, song_id)
    if song is None or song.deleted_at is not None or song.event_id is not None:
        raise not_found("FX song")
    return song


async def retire_event_only_songs(
    session: AsyncSession, *, event_id: str, song_id: str | None = None
) -> list[str]:
    """Remove the event's event-only songs (or the one ``song_id``): mark
    them deleted and drop their staged bytes. Returns their Drive files
    (original and tagged) for the caller to trash; a build or retag still
    queued finds the song removed and keeps nothing."""
    query = (
        update(FxSong)
        .where(FxSong.event_id == event_id, FxSong.deleted_at.is_(None))
        .values(deleted_at=now_ms(), updated_at=now_ms())
        .returning(FxSong.id, FxSong.drive_file_id, FxSong.tagged_file_id)
    )
    if song_id is not None:
        query = query.where(FxSong.id == song_id)
    retired = (await session.execute(query)).all()
    if retired:
        await session.execute(
            delete(FxUpload).where(FxUpload.fx_song_id.in_([r.id for r in retired]))
        )
    return [
        file_id
        for r in retired
        for file_id in (r.drive_file_id, r.tagged_file_id)
        if file_id
    ]


async def drop_event_categories(session: AsyncSession, *, event_id: str) -> None:
    """Delete the event's own categories, first taking them off the songs in
    them (its event-only songs, retired by then). Done before the event row
    goes: left to the cascades, the songs' updates would still point at
    categories already deleted."""
    own = select(FxCategory.id).where(FxCategory.event_id == event_id)
    await session.execute(
        update(FxSong).where(FxSong.category_id.in_(own)).values(category_id=None)
    )
    await session.execute(
        delete(FxCategory).where(
            FxCategory.event_id == event_id, FxCategory.parent_id.is_not(None)
        )
    )
    await session.execute(delete(FxCategory).where(FxCategory.event_id == event_id))


async def _retag(
    session: AsyncSession,
    *,
    song_id: str | None = None,
    category_id: str | None = None,
) -> None:
    """Queue re-tagging a pool song, or every live pool song in a category:
    each writes its tagged pool file again, with its title and category now.
    Events' copies stay as they are; an event-only song is not re-tagged,
    its one copy being made already or about to be."""
    query = select(FxSong.id).where(
        FxSong.deleted_at.is_(None), FxSong.event_id.is_(None)
    )
    if song_id is not None:
        query = query.where(FxSong.id == song_id)
    if category_id is not None:
        subs = select(FxCategory.id).where(FxCategory.parent_id == category_id)
        query = query.where(
            or_(FxSong.category_id == category_id, FxSong.category_id.in_(subs))
        )
    for found in (await session.execute(query.order_by(FxSong.id))).scalars():
        add_drive_job(session, RETAG_FX_SONG, fx_song_id=found)


async def _require_event(session: AsyncSession, event_id: str) -> None:
    if await session.get(Event, event_id) is None:
        raise not_found("Event")


async def _event_fx_rows(
    session: AsyncSession, event_id: str, *, event_fx_id: str | None = None
) -> list[dict[str, Any]]:
    adder = aliased(User)
    category_name, subcategory_name, joins = category_names()
    query = (
        joins(
            select(
                EventFxSong,
                FxSong.title,
                FxSong.deleted_at,
                FxSong.event_id.label("song_event_id"),
                category_name,
                subcategory_name,
                adder.first_name,
                adder.last_name,
            ).join(FxSong, FxSong.id == EventFxSong.fx_song_id)
        )
        .outerjoin(adder, adder.id == EventFxSong.added_by_user_id)
        .where(EventFxSong.event_id == event_id)
        .order_by(
            func.lower(category_name),
            func.lower(func.coalesce(subcategory_name, "")),
            func.lower(FxSong.title),
            FxSong.id,
        )
    )
    if event_fx_id is not None:
        query = query.where(EventFxSong.id == event_fx_id)
    out = []
    for row in (await session.execute(query)).all():
        placed: EventFxSong = row.EventFxSong
        out.append(
            {
                "id": placed.id,
                "event_id": placed.event_id,
                "fx_song_id": placed.fx_song_id,
                "title": row.title,
                "category_name": row.category_name,
                "subcategory_name": row.subcategory_name,
                "in_pool": row.deleted_at is None and row.song_event_id is None,
                "event_only": row.song_event_id is not None,
                "added_by_user_id": placed.added_by_user_id,
                "added_by_name": _name(row.first_name, row.last_name),
                "copied": placed.drive_copy_file_id is not None,
                "folder_url": (
                    DRIVE_FOLDER_URL.format(folder_id=placed.drive_folder_id)
                    if placed.drive_copy_file_id and placed.drive_folder_id
                    else None
                ),
                "created_at": placed.created_at,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------


@router.get(
    "/v1/fx/categories",
    response_model=FxCategoryListResponse,
    summary="The shared FX categories",
    description=(
        "Every shared category, by name, each top-level one followed by its "
        "sub-categories (parent_id), with how many pool songs are directly in "
        "it. Requires deejaytools.fx.read through a role (an admin's) or on any "
        "event: every event's coordinators, DJs, Routines staff and event "
        "managers."
    ),
    responses=AUTH,
)
async def list_categories(
    _caller: Caller = Depends(require_scope("deejaytools.fx.read", any_event=True)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the shared categories."""
    return await _list_categories(session, None)


@router.post(
    "/v1/fx/categories",
    response_model=FxCategoryResponse,
    summary="Create a shared FX category or sub-category",
    description=(
        "With parent_id, a sub-category of that shared top-level category (one "
        "level deep: a sub-category's parent_id is 400). Names are unique "
        "ignoring case among siblings: a taken name is 409. Requires "
        "deejaytools.fx-categories.write (admins)."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid name or parent."},
        404: {"model": ErrorResponse, "description": "No such parent."},
        409: {"model": ErrorResponse, "description": "Name taken."},
    },
)
async def create_category(
    caller: Caller = Depends(require_scope("deejaytools.fx-categories.write")),
    body: CreateCategoryBody = Depends(zod_body(CreateCategoryBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create a shared category."""
    return await _create_category(session, caller, body, event_id=None)


@router.patch(
    "/v1/fx/categories/{id}",
    response_model=FxCategoryResponse,
    summary="Rename a shared FX category",
    description=(
        "Renaming re-tags the pool files of its songs, and of its "
        "sub-categories' songs, with the new name (queued Drive jobs); events' "
        "copies stay as they are. Requires deejaytools.fx-categories.write "
        "(admins)."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid name."},
        404: {"model": ErrorResponse, "description": "No such category."},
        409: {"model": ErrorResponse, "description": "Name taken."},
    },
)
async def rename_category(
    id: CategoryId,
    _caller: Caller = Depends(require_scope("deejaytools.fx-categories.write")),
    body: CategoryBody = Depends(zod_body(CategoryBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Rename a shared category."""
    row = await _scoped_category(session, id, event_id=None)
    return await _rename_category(session, row, body)


@router.delete(
    "/v1/fx/categories/{id}",
    response_model=DeletedResponse,
    summary="Delete a shared FX category",
    description=(
        "Only one with no sub-categories and no pool songs in it: anything "
        "else is 409. Requires deejaytools.fx-categories.write (admins)."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such category."},
        409: {"model": ErrorResponse, "description": "Not empty."},
    },
)
async def delete_category(
    id: CategoryId,
    _caller: Caller = Depends(require_scope("deejaytools.fx-categories.write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Delete an empty shared category."""
    row = await _scoped_category(session, id, event_id=None)
    return await _delete_category(session, row)


@router.get(
    "/v1/events/{id}/fx/categories",
    response_model=FxCategoryListResponse,
    summary="An event's own FX categories",
    description=(
        "The categories kept for this event only, for the songs uploaded for "
        "it, by name, each top-level one followed by its sub-categories. The "
        "shared ones are GET /v1/fx/categories. Requires deejaytools.fx.read on "
        "the event."
    ),
    responses={**AUTH, 404: {"model": ErrorResponse, "description": "No such event."}},
)
async def list_event_categories(
    id: EventId,
    _caller: Caller = Depends(require_event_scope("deejaytools.fx.read", THIS_EVENT)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the event's categories."""
    await _require_event(session, id)
    return await _list_categories(session, id)


@router.post(
    "/v1/events/{id}/fx/categories",
    response_model=FxCategoryResponse,
    summary="Create an FX category or sub-category for this event only",
    description=(
        "A category the pool never sees, for the songs uploaded for this event "
        "only; with parent_id, a sub-category of one of the event's top-level "
        "categories. Names are unique ignoring case among siblings (409). "
        "Deleted with the event. Requires deejaytools.fx.write on the event: "
        "its event managers and admins."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid name or parent."},
        404: {"model": ErrorResponse, "description": "No such event or parent."},
        409: {"model": ErrorResponse, "description": "Name taken."},
    },
)
async def create_event_category(
    id: EventId,
    caller: Caller = Depends(require_event_scope("deejaytools.fx.write", THIS_EVENT)),
    body: CreateCategoryBody = Depends(zod_body(CreateCategoryBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create one of the event's categories."""
    await _require_event(session, id)
    return await _create_category(session, caller, body, event_id=id)


@router.patch(
    "/v1/events/{id}/fx/categories/{category_id}",
    response_model=FxCategoryResponse,
    summary="Rename one of an event's FX categories",
    description=(
        "Songs already copied into the event's folder stay where they are. "
        "Requires deejaytools.fx.write on the event."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid name."},
        404: {"model": ErrorResponse, "description": "Not one of the event's."},
        409: {"model": ErrorResponse, "description": "Name taken."},
    },
)
async def rename_event_category(
    id: EventId,
    category_id: EventCategoryId,
    _caller: Caller = Depends(require_event_scope("deejaytools.fx.write", THIS_EVENT)),
    body: CategoryBody = Depends(zod_body(CategoryBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Rename one of the event's categories."""
    row = await _scoped_category(session, category_id, event_id=id)
    return await _rename_category(session, row, body)


@router.delete(
    "/v1/events/{id}/fx/categories/{category_id}",
    response_model=DeletedResponse,
    summary="Delete one of an event's FX categories",
    description=(
        "Only one with no sub-categories and no songs in it (409). Requires "
        "deejaytools.fx.write on the event."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "Not one of the event's."},
        409: {"model": ErrorResponse, "description": "Not empty."},
    },
)
async def delete_event_category(
    id: EventId,
    category_id: EventCategoryId,
    _caller: Caller = Depends(require_event_scope("deejaytools.fx.write", THIS_EVENT)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Delete one of the event's empty categories."""
    row = await _scoped_category(session, category_id, event_id=id)
    return await _delete_category(session, row)


# ---------------------------------------------------------------------------
# The pool
# ---------------------------------------------------------------------------


@router.get(
    "/v1/fx/songs",
    response_model=FxSongListResponse,
    summary="The FX pool",
    description=(
        "Every song in the pool, by category then title; category_id narrows "
        "it to one category. Each says whether the caller may change it "
        "(its uploader and admins). Requires deejaytools.fx.read through a "
        "role (an admin's) or on any event."
    ),
    responses=AUTH,
)
async def list_songs(
    category_id: Annotated[
        str | None, Query(description="Only this category's songs.")
    ] = None,
    caller: Caller = Depends(require_scope("deejaytools.fx.read", any_event=True)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the pool."""
    rows = await _song_rows(session, category_id=category_id or None)
    return success_list([_map_song(r, caller) for r in rows])


@router.patch(
    "/v1/fx/songs/{id}",
    response_model=FxSongResponse,
    summary="Change a song in the FX pool",
    description=(
        "Its title or category. Its tagged pool file is written again from "
        "the original (a queued Drive job); events' copies stay as they are. "
        "Only its uploader "
        "or an admin: anyone else is 403. Requires deejaytools.fx.write "
        "through a role (an admin's) or on any event."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid field."},
        404: {"model": ErrorResponse, "description": "No such song or category."},
    },
)
async def patch_song(
    id: SongId,
    caller: Caller = Depends(require_scope("deejaytools.fx.write", any_event=True)),
    body: PatchFxSongBody = Depends(zod_body(PatchFxSongBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Change a pool song."""
    song = await _live_song(session, id)
    if not _may_change(caller, song):
        raise api_error(
            403, ErrorCode.FORBIDDEN, "Only its uploader or an admin may change it"
        )
    changed = False
    if body.title is not None and body.title != song.title:
        song.title = body.title
        changed = True
    if body.category_id is not None and body.category_id != song.category_id:
        await check_song_category(session, body.category_id, event_id=None)
        song.category_id = body.category_id
        changed = True
    if changed:
        song.updated_at = now_ms()
        await _retag(session, song_id=id)
    await session.commit()
    return success(await one_song(session, id, caller))


@router.delete(
    "/v1/fx/songs/{id}",
    response_model=DeletedResponse,
    summary="Remove a song from the FX pool",
    description=(
        "It leaves the pool and its files are trashed (queued Drive jobs). "
        "Events it was added to keep their copies until it is removed from "
        "each. Only its uploader or an admin: anyone else is 403. Requires "
        "deejaytools.fx.write through a role (an admin's) or on any event."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such song."},
    },
)
async def delete_song(
    id: SongId,
    caller: Caller = Depends(require_scope("deejaytools.fx.write", any_event=True)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Remove a pool song."""
    song = await _live_song(session, id)
    if not _may_change(caller, song):
        raise api_error(
            403, ErrorCode.FORBIDDEN, "Only its uploader or an admin may remove it"
        )
    now = now_ms()
    song.deleted_at = now
    song.updated_at = now
    for file_id in (song.drive_file_id, song.tagged_file_id):
        if file_id:
            add_drive_job(session, "trash", file_id=file_id)
    # Not stored yet: its staged bytes go too; its build finds it removed.
    await session.execute(delete(FxUpload).where(FxUpload.fx_song_id == id))
    await session.commit()
    return success({"deleted": True})


# ---------------------------------------------------------------------------
# An event's FX
# ---------------------------------------------------------------------------


@router.get(
    "/v1/events/{id}/fx",
    response_model=EventFxListResponse,
    summary="An event's FX songs",
    description=(
        "The pool songs added to the event and the songs uploaded for it "
        "only, by category then title, each with whether its copy is in the event's Drive folder yet and the "
        "folder it is in. Requires deejaytools.fx.read on the event: its "
        "coordinators, DJs, Routines staff, event managers and admins."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such event."},
    },
)
async def list_event_fx(
    id: EventId,
    _caller: Caller = Depends(require_event_scope("deejaytools.fx.read", THIS_EVENT)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the event's FX."""
    await _require_event(session, id)
    return success_list(await _event_fx_rows(session, id))


@router.post(
    "/v1/events/{id}/fx",
    response_model=EventFxResponse,
    summary="Add an FX song to an event",
    description=(
        "Adds a pool song to the event and queues copying its tagged file "
        "into the event's Drive folder, <event>/FX/<category>/. Idempotent: a "
        "song already "
        "added is returned as it is. A song removed from the pool, or one "
        "uploaded for an event only, is 404. "
        "Requires deejaytools.fx.write on the event: its event managers and "
        "admins."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid body."},
        404: {"model": ErrorResponse, "description": "No such event or song."},
    },
)
async def add_event_fx(
    id: EventId,
    caller: Caller = Depends(require_event_scope("deejaytools.fx.write", THIS_EVENT)),
    body: AddEventFxBody = Depends(zod_body(AddEventFxBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Add a pool song to the event."""
    await _require_event(session, id)
    await _live_song(session, body.fx_song_id)
    existing = (
        await session.execute(
            select(EventFxSong.id).where(
                EventFxSong.event_id == id, EventFxSong.fx_song_id == body.fx_song_id
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = str(uuid.uuid4())
        session.add(
            EventFxSong(
                id=existing,
                event_id=id,
                fx_song_id=body.fx_song_id,
                added_by_user_id=caller.user_id,
                created_at=now_ms(),
            )
        )
        add_drive_job(session, PLACE_EVENT_FX, event_fx_id=existing)
        try:
            await session.commit()
        except IntegrityError:
            # Added by a request racing this one: answer with its row.
            await session.rollback()
            existing = (
                await session.execute(
                    select(EventFxSong.id).where(
                        EventFxSong.event_id == id,
                        EventFxSong.fx_song_id == body.fx_song_id,
                    )
                )
            ).scalar_one()
    rows = await _event_fx_rows(session, id, event_fx_id=existing)
    return success(rows[0])


async def event_fx_row(
    session: AsyncSession, event_id: str, event_fx_id: str
) -> dict[str, Any] | None:
    """One song's place on the event, as listed, or None."""
    rows = await _event_fx_rows(session, event_id, event_fx_id=event_fx_id)
    return rows[0] if rows else None


@router.delete(
    "/v1/events/{id}/fx/{event_fx_id}",
    response_model=DeletedResponse,
    summary="Remove an FX song from an event",
    description=(
        "Takes the song off the event and trashes its copy in the event's "
        "Drive folder (a queued Drive job). A song uploaded for this event "
        "only is removed altogether, its files trashed too. Requires deejaytools.fx.write on "
        "the event: its event managers and admins."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "Not on this event."},
    },
)
async def remove_event_fx(
    id: EventId,
    event_fx_id: EventFxId,
    _caller: Caller = Depends(require_event_scope("deejaytools.fx.write", THIS_EVENT)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Remove an FX song from the event."""
    # The copy's id is taken from the deleted row itself, so a copy recorded
    # by a job finishing meanwhile is trashed too.
    deleted = (
        await session.execute(
            delete(EventFxSong)
            .where(EventFxSong.id == event_fx_id, EventFxSong.event_id == id)
            .returning(EventFxSong.fx_song_id, EventFxSong.drive_copy_file_id)
        )
    ).first()
    if deleted is None:
        raise not_found("Event FX song")
    change_feed.record(
        session,
        "event_fx_songs",
        change_feed.DELETED,
        {"id": event_fx_id, "event_id": id, "fx_song_id": deleted.fx_song_id},
        covers=["event_fx_songs"],
    )
    trash = [deleted.drive_copy_file_id] if deleted.drive_copy_file_id else []
    # A song uploaded for this event only goes with it.
    trash += await retire_event_only_songs(
        session, event_id=id, song_id=deleted.fx_song_id
    )
    for file_id in trash:
        add_drive_job(session, "trash", file_id=file_id)
    await session.commit()
    return success({"deleted": True})
