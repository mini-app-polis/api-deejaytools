"""``/v1/songs`` (docs/API.md).

A user's song library. Reads are behind ``deejaytools.songs.read``, changes
behind ``deejaytools.songs.write``; every route sees only live (not
soft-deleted) songs. The reads also see a song shared with the caller as its
linked partner (``shared_with_me``); changes stay the owner's alone. The
chunked upload, ``POST /v1/songs/upload/chunk``, is not here.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, ClassVar

import sentry_sdk
from fastapi import APIRouter, Depends, Path, Response
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from pydantic import Field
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
    error_body,
    success,
    success_list,
)
from ..event_divisions import typed_other_division
from ..models import (
    Checkin,
    EventSongSubmission,
    ManagedPartnership,
    Partner,
    QueueEntry,
    Session,
    Song,
    User,
)
from ..services import change_feed
from ..services.drive_jobs import SHARE_SONG, add_drive_job, enqueue_trash_jobs
from ..song_audio_checks import attach_audio_checks
from ..song_records import (
    NO_PARTNER_MSG,
    SongData,
    assert_partner_owned,
    load_song_with_partner,
    map_song,
    owned_or_shared,
    song_partnership_label,
)
from ..validation import (
    FilenameText,
    NonEmptyTitle,
    ShortText,
    TitleText,
    ZodModel,
)
from ..zod_coerce import js_trim
from ..zod_types import QueryStr, zod_body, zod_query

logger = get_logger()

router = APIRouter(prefix="/v1/songs", tags=["songs"])


PARTNER_NOT_OWNED = "Partner not found or does not belong to you"


class ListQuery(ZodModel):
    """Query of ``GET /v1/songs``."""

    partner_id: QueryStr | None = Field(None, description="Only this partner's.")


class CreateSongBody(ZodModel):
    """Body of ``POST /v1/songs``: a metadata row with no file (legacy path)."""

    _NULLABLE: ClassVar[frozenset[str]] = frozenset(
        {"routine_name", "personal_descriptor"}
    )

    partner_id: str | None = Field(
        None, description="One of the caller's partners or placeholders; required."
    )
    display_name: TitleText | None = Field(None, description="Display name.")
    original_filename: FilenameText | None = Field(
        None, description="Original filename."
    )
    division: NonEmptyTitle = Field(..., description="Division; required.")
    other_division: str | None = Field(
        None, description="Required when division is Other: the division, typed in."
    )
    routine_name: TitleText | None = Field(None, description="Routine name.")
    personal_descriptor: TitleText | None = Field(
        None, description="Owner's descriptor."
    )
    season_year: ShortText | None = Field(None, description="Season year.")


class PatchSongBody(ZodModel):
    """Body of ``PATCH /v1/songs/{id}``. Fields other than display_name may be
    null; values other than partner_id and display_name are stored as sent."""

    _NULLABLE: ClassVar[frozenset[str]] = frozenset(
        {
            "partner_id",
            "original_filename",
            "division",
            "routine_name",
            "personal_descriptor",
            "season_year",
        }
    )

    partner_id: str | None = Field(
        None,
        description=(
            "Partner or placeholder; null or '' is refused unless the song is "
            "a managed partnership's."
        ),
    )
    display_name: TitleText | None = Field(
        None, description="Display name; blank clears."
    )
    original_filename: FilenameText | None = Field(
        None, description="Original filename."
    )
    division: TitleText | None = Field(None, description="Division.")
    other_division: str | None = Field(
        None,
        description=(
            "The division, typed in, when the song's division is (or becomes) "
            "Other; required then. Ignored for any other division."
        ),
    )
    routine_name: TitleText | None = Field(None, description="Routine name.")
    personal_descriptor: TitleText | None = Field(
        None, description="Owner's descriptor."
    )
    season_year: ShortText | None = Field(None, description="Season year.")


class SongResponse(Envelope[SongData]):
    """One song."""

    data: SongData = Field(..., description="The song.")


class SongListResponse(Envelope[list[SongData]]):
    """The caller's live songs and those shared with them, newest first."""

    data: list[SongData] = Field(..., description="The songs.")


def _blank_to_none(value: str | None) -> str | None:
    """``value?.trim() || null``."""
    return js_trim(value or "") or None


async def _load_live(session: AsyncSession, song_id: str, user_id: str) -> Song:
    row = (
        await session.execute(
            select(Song)
            .where(
                Song.id == song_id,
                Song.user_id == user_id,
                Song.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Song not found")
    return row


SongId = Annotated[str, Path(description="Song id.")]
AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope."},
}
NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "No such live song of the caller's."}
}
BAD_PARTNER: dict[int | str, dict[str, Any]] = {
    400: {
        "model": ErrorResponse,
        "description": "No partner, or not the caller's partner.",
    }
}


@router.get(
    "",
    response_model=SongListResponse,
    summary="List songs",
    description=(
        "The caller's live songs, and live songs shared with the caller as "
        "the song's linked partner (shared_with_me true), newest first, with "
        "partner and managed partnership names. With partner_id, only the "
        "caller's own songs with that partner. Requires deejaytools.songs.read."
    ),
    responses=AUTH,
)
async def list_songs(
    caller: Caller = Depends(require_scope("deejaytools.songs.read")),
    query: ListQuery = Depends(zod_query(ListQuery)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the caller's songs, and those shared with them."""
    user_id = caller.user_id
    # partner_id names one of the caller's own partners, so a filtered list
    # is the caller's own songs only, as before.
    conditions = (
        [
            Song.user_id == user_id,
            Song.deleted_at.is_(None),
            Song.partner_id == query.partner_id,
        ]
        if query.partner_id
        else [owned_or_shared(user_id)]
    )
    rows = (
        await session.execute(
            select(
                Song,
                Partner.first_name,
                Partner.last_name,
                Partner.kind,
                ManagedPartnership.leader_first_name,
                ManagedPartnership.leader_last_name,
                ManagedPartnership.follower_first_name,
                ManagedPartnership.follower_last_name,
                Partner.partner_role,
                User.first_name,
                User.last_name,
            )
            .outerjoin(Partner, Partner.id == Song.partner_id)
            .outerjoin(User, User.id == Song.user_id)
            .outerjoin(
                ManagedPartnership,
                ManagedPartnership.id == Song.managed_partnership_id,
            )
            .where(*conditions)
            .order_by(Song.created_at.desc())
        )
    ).all()
    songs = [
        map_song(
            r[0],
            partner_first_name=r[1],
            partner_last_name=r[2],
            partner_kind=r[3],
            managed_leader_first_name=r[4],
            managed_leader_last_name=r[5],
            managed_follower_first_name=r[6],
            managed_follower_last_name=r[7],
            partnership_label=song_partnership_label(
                division=r[0].division,
                owner_first_name=r[9],
                owner_last_name=r[10],
                partner_first_name=r[1],
                partner_last_name=r[2],
                partner_kind=r[3],
                partner_role=r[8],
                managed_leader_first_name=r[4],
                managed_leader_last_name=r[5],
                managed_follower_first_name=r[6],
                managed_follower_last_name=r[7],
            ),
            shared_with_me=r[0].user_id != user_id,
        )
        for r in rows
    ]
    await attach_audio_checks(session, caller, songs)
    return success_list(songs)


@router.post(
    "",
    status_code=201,
    response_model=SongResponse,
    summary="Create a song record",
    description=(
        "A metadata row with no file (legacy path; uploads use the chunked "
        "route). partner_id is required: a song is for a partner or "
        "placeholder. Text fields are trimmed, blanks stored as null; the "
        "display name defaults to the routine name, then the original "
        "filename. The response carries no partner names. Requires "
        "deejaytools.songs.write."
    ),
    responses={**AUTH, **BAD_PARTNER},
)
async def create_song(
    caller: Caller = Depends(require_scope("deejaytools.songs.write")),
    body: CreateSongBody = Depends(zod_body(CreateSongBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Create a song record."""
    if not body.partner_id:
        raise api_error(400, ErrorCode.BAD_REQUEST, NO_PARTNER_MSG)
    if not await assert_partner_owned(session, caller.user_id, body.partner_id):
        raise api_error(400, ErrorCode.BAD_REQUEST, PARTNER_NOT_OWNED)
    other_division = typed_other_division(body.division, body.other_division)

    now = now_ms()
    song_id = str(uuid.uuid4())
    session.add(
        Song(
            id=song_id,
            user_id=caller.user_id,
            partner_id=body.partner_id,
            display_name=(
                _blank_to_none(body.display_name)
                or _blank_to_none(body.routine_name)
                or _blank_to_none(body.original_filename)
            ),
            original_filename=_blank_to_none(body.original_filename),
            processed_filename=None,
            division=_blank_to_none(body.division),
            other_division=other_division,
            routine_name=_blank_to_none(body.routine_name),
            personal_descriptor=_blank_to_none(body.personal_descriptor),
            season_year=_blank_to_none(body.season_year),
            drive_file_id=None,
            drive_folder_id=None,
            created_at=now,
            updated_at=now,
        )
    )
    await session.commit()
    row = await session.get(Song, song_id, populate_existing=True)
    assert row is not None
    # No join: partner names are null in this answer.
    return success(map_song(row))


@router.get(
    "/{id}",
    response_model=SongResponse,
    summary="Get a song",
    description=(
        "One of the caller's live songs, or one shared with the caller as its "
        "linked partner (shared_with_me true), with its partner's names "
        "(managed partnership names are null here). Requires "
        "deejaytools.songs.read."
    ),
    responses={**AUTH, **NOT_FOUND},
)
async def get_song(
    id: SongId,
    caller: Caller = Depends(require_scope("deejaytools.songs.read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Get one song."""
    data = await load_song_with_partner(session, id, viewer_id=caller.user_id)
    if data is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Song not found")
    await attach_audio_checks(session, caller, [data])
    return success(data)


@router.patch(
    "/{id}",
    response_model=SongResponse,
    summary="Update a song",
    description=(
        "The owner's only: a linked partner gets 404. Only the fields sent "
        "change. partner_id null or '' is refused (400) unless the song is a "
        "managed partnership's: a song keeps a partner. A blank "
        "display_name is stored as null; other fields are stored as sent. "
        "Setting a new partner on a song that has its Drive file queues "
        "sharing the file with the partner's email. "
        "Requires deejaytools.songs.write."
    ),
    responses={**AUTH, **NOT_FOUND, **BAD_PARTNER},
)
async def patch_song(
    id: SongId,
    caller: Caller = Depends(require_scope("deejaytools.songs.write")),
    body: PatchSongBody = Depends(zod_body(PatchSongBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Update a song's metadata."""
    song = await _load_live(session, id, caller.user_id)
    title = {"routine_name": song.routine_name, "display_name": song.display_name}
    if body.partner_id and not await assert_partner_owned(
        session, caller.user_id, body.partner_id
    ):
        raise api_error(400, ErrorCode.BAD_REQUEST, PARTNER_NOT_OWNED)

    sent = body.model_fields_set
    if "partner_id" in sent and not body.partner_id and not song.managed_partnership_id:
        raise api_error(400, ErrorCode.BAD_REQUEST, NO_PARTNER_MSG)
    values: dict[str, Any] = {"updated_at": now_ms()}
    if "partner_id" in sent:
        values["partner_id"] = body.partner_id or None
        # The build shared the file with the partner it had; a partner set
        # after that is shared with by a job, in this change's transaction.
        if (
            body.partner_id
            and body.partner_id != song.partner_id
            and song.drive_file_id
        ):
            add_drive_job(session, SHARE_SONG, file_id=song.drive_file_id)
    if "display_name" in sent:
        values["display_name"] = _blank_to_none(body.display_name)
    for field in (
        "division",
        "routine_name",
        "personal_descriptor",
        "season_year",
        "original_filename",
    ):
        if field in sent:
            values[field] = getattr(body, field)
    if "division" in sent or "other_division" in sent:
        # Other carries its typed division; any other division drops it.
        division = values.get("division", song.division)
        typed = body.other_division if "other_division" in sent else song.other_division
        other_division = typed_other_division(division, typed)
        if other_division != song.other_division:
            values["other_division"] = other_division
    await session.execute(update(Song).where(Song.id == id).values(**values))
    change_feed.record(
        session,
        "songs",
        change_feed.UPDATED,
        {"id": id, **title},
        fields=values,
        covers=["songs"],
    )
    await session.commit()
    data = await load_song_with_partner(session, id)
    assert data is not None
    return success(data)


@router.delete(
    "/{id}",
    response_model=None,  # 204: no body
    status_code=204,
    response_class=Response,
    summary="Delete a song",
    description=(
        "The owner's only: a linked partner gets 404. Refused while the song has a live queue entry in a session that is "
        "not completed or cancelled. Soft-deletes the song and deletes its "
        "event submissions; after commit, queues the song's own Drive file "
        "and its submissions' event copies for trashing. Requires "
        "deejaytools.songs.write."
    ),
    responses={
        **AUTH,
        **NOT_FOUND,
        409: {"model": ErrorResponse, "description": "Active check-in."},
        500: {"model": ErrorResponse, "description": "The delete failed."},
    },
)
async def delete_song(
    id: SongId,
    caller: Caller = Depends(require_scope("deejaytools.songs.write")),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Soft-delete a song."""
    user_id = caller.user_id
    await _load_live(session, id, user_id)

    # Over sessions that are not finished: a finished session's queue
    # entries are history and do not block the delete.
    active = await session.execute(
        select(Checkin.id)
        .join(QueueEntry, QueueEntry.checkin_id == Checkin.id)
        .join(Session, Session.id == Checkin.session_id)
        .where(
            Checkin.song_id == id,
            Session.status.not_in(["completed", "cancelled"]),
        )
        .limit(1)
    )
    if active.first() is not None:
        raise api_error(
            409,
            "SONG_IN_ACTIVE_CHECKIN",
            "This song is referenced by an active check-in. "
            "Complete or withdraw the check-in first.",
        )

    # The song's own file is queued for trashing after commit, with the event
    # copies, so a failed transaction never leaves a live song with a
    # deprecated file.
    try:
        # The row stays for the run and check-in history that references it.
        # Its file id comes from RETURNING, not the read above: the UPDATE
        # waits for a build finishing on the row and sees the file it
        # recorded (a build finishing after sees deleted_at and discards it).
        marked = (
            await session.execute(
                update(Song)
                .where(Song.id == id, Song.user_id == user_id)
                .values(deleted_at=now_ms())
                .returning(Song.drive_file_id, Song.drive_folder_id)
            )
        ).first()
        own_file = (
            [marked.drive_file_id]
            if marked is not None and marked.drive_file_id and marked.drive_folder_id
            else []
        )
        withdrawn = list(
            (
                await session.execute(
                    delete(EventSongSubmission)
                    .where(EventSongSubmission.song_id == id)
                    .returning(EventSongSubmission.drive_copy_file_id)
                )
            ).scalars()
        )
        copies = [file_id for file_id in withdrawn if file_id is not None]
        change_feed.record(
            session,
            "songs",
            change_feed.DELETED,
            {"id": id, "submissions": len(withdrawn)},
            covers=["songs", "event_song_submissions"],
        )
        await session.commit()
    except SQLAlchemyError as exc:
        await session.rollback()
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE, f"song_delete_failed song={id} user={user_id}: {exc!r}"
            )
        )
        return JSONResponse(
            status_code=500,
            content=error_body(ErrorCode.INTERNAL, "Failed to delete song"),
        )

    await enqueue_trash_jobs(
        session,
        own_file + copies,
        source="song_delete",
        context={"song_id": id, "user_id": user_id},
    )
    return Response(status_code=204)
