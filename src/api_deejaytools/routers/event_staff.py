"""``/v1/events/{id}/staff``: an event's staff roles (ADR-0012).

Who is on an event's staff as coordinator, DJ, Routines or event manager,
and the
grant and revoke of those roles. Every route here is event-scoped: the scope
held through a role (an admin's) allows on any event, a grant of it on
``event:<id>`` allows on that event only. Listing needs
``deejaytools.staff.read``; granting and revoking need
``deejaytools.staff.write``, and a second decision on the change itself,
which keeps the event-manager role an admin's to take away (``auth``'s
``authorize_staff_change``). An event has at most ``MAX_EVENT_MANAGERS``.

``/v1/events/{id}/drive-folder`` is the event's shared Drive folder, for the
people it is shared with: the event's DJs, Routines staff and event
managers (and admins), through ``deejaytools.drive-folder.read``;
``/v1/events/{id}/drive-folder/divisions`` lists its division folders, so
each division's music can be opened, and downloaded, in Drive.
"""

from __future__ import annotations

from typing import Annotated, Any

import sentry_sdk
from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import (
    EVENT_MANAGER,
    Caller,
    EventRef,
    StaffRole,
    authorize_staff_change,
    is_admin,
    require_event_scope,
)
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
from ..event_connections import email_for_caller
from ..models import DriveJob, Event, EventStaffGrant, User
from ..services import drive
from ..services.drive_jobs import SHARE_EVENT_FOLDER
from ..staff import grant_event_role, list_event_staff, revoke_event_role

logger = get_logger()

router = APIRouter(prefix="/v1/events", tags=["event-staff"])

THIS_EVENT = EventRef(source="path", name="id")


class StaffGrantData(BaseModel):
    """One person's role on an event's staff."""

    event_id: str = Field(..., description="Event id.")
    user_id: str = Field(..., description="users.id of the staff member.")
    role: StaffRole = Field(
        ..., description="coordinator, dj, routines or event-manager."
    )
    email: str = Field(
        ...,
        description="The staff member's email, masked unless the caller is an admin.",
    )
    first_name: str | None = Field(None, description="First name.")
    last_name: str | None = Field(None, description="Last name.")
    granted_by: str = Field(..., description="users.id of who granted it.")
    granted_at: int = Field(..., description="Granted, epoch ms.")


class StaffGrantResponse(Envelope[StaffGrantData]):
    """One staff grant."""

    data: StaffGrantData = Field(..., description="The grant.")


class StaffListResponse(Envelope[list[StaffGrantData]]):
    """An event's staff, by role, then oldest grant first."""

    data: list[StaffGrantData] = Field(..., description="The grants.")


class RevokedData(BaseModel):
    """Confirmation of a revoke."""

    deleted: bool = Field(..., description="Always true.")


class RevokedResponse(Envelope[RevokedData]):
    """Revoke confirmation envelope."""

    data: RevokedData = Field(..., description="Confirmation.")


class DriveFolderData(BaseModel):
    """The event's shared Drive folder, once a share has recorded it."""

    folder_id: str | None = Field(
        ..., description="Drive id of the event's folder; null until shared."
    )
    url: str | None = Field(
        ..., description="Link that opens the folder in Drive; null until shared."
    )


class DriveFolderResponse(Envelope[DriveFolderData]):
    """The event's Drive folder envelope."""

    data: DriveFolderData = Field(..., description="The folder.")


DRIVE_FOLDER_URL = "https://drive.google.com/drive/folders/{folder_id}"

#: How many event managers an event can have, whoever adds them.
MAX_EVENT_MANAGERS = 3

EventId = Annotated[str, Path(description="Event id.")]
UserId = Annotated[str, Path(description="users.id of the staff member.")]
RoleName = Annotated[
    StaffRole, Path(description="coordinator, dj, routines or event-manager.")
]

AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope on this event."},
}
CHANGE: dict[int | str, dict[str, Any]] = {
    **AUTH,
    400: {"model": ErrorResponse, "description": "Unknown role."},
    404: {"model": ErrorResponse, "description": "No such event or user."},
}


def _shown(grant: dict[str, Any], caller: Caller) -> dict[str, Any]:
    """A grant as the caller may see it: the email masked unless an admin."""
    email = email_for_caller(grant["email"], whole=is_admin(caller))
    return {**grant, "email": email or ""}


async def _require_event(session: AsyncSession, event_id: str) -> None:
    if await session.get(Event, event_id) is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")


async def _require_room_for_manager(
    session: AsyncSession, event_id: str, user_id: str
) -> None:
    """Refuse (409) one event manager too many. Holds the event's row until the
    grant is committed, so two at once cannot both take the last place. Someone
    who is one already is not another."""
    await session.execute(
        select(Event.id).where(Event.id == event_id).with_for_update()
    )
    managers = set(
        await session.scalars(
            select(EventStaffGrant.user_id).where(
                EventStaffGrant.event_id == event_id,
                EventStaffGrant.role == EVENT_MANAGER,
            )
        )
    )
    if user_id not in managers and len(managers) >= MAX_EVENT_MANAGERS:
        raise api_error(
            409,
            ErrorCode.BAD_REQUEST,
            f"An event can have at most {MAX_EVENT_MANAGERS} event managers",
        )


async def _target_email(session: AsyncSession, user_id: str) -> str:
    email = (
        await session.execute(select(User.email).where(User.id == user_id).limit(1))
    ).scalar_one_or_none()
    if email is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "User not found")
    return email


@router.get(
    "/{id}/staff",
    response_model=StaffListResponse,
    summary="An event's staff",
    description=(
        "Everyone holding a staff role on the event, by role. Requires "
        "deejaytools.staff.read on the event."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such event."},
    },
)
async def list_staff(
    id: EventId,
    caller: Caller = Depends(require_event_scope("deejaytools.staff.read", THIS_EVENT)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the event's staff."""
    await _require_event(session, id)
    grants = await list_event_staff(session, id)
    return success_list([_shown(g, caller) for g in grants])


@router.get(
    "/{id}/drive-folder",
    response_model=DriveFolderResponse,
    summary="An event's shared Drive folder",
    description=(
        "The Drive folder the event's DJs, Routines staff and event managers "
        "are shared on, as recorded by the newest completed share. Both "
        "fields are null until a share has recorded one. Requires "
        "deejaytools.drive-folder.read on the event: its DJs, Routines staff, "
        "event managers and admins."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such event."},
    },
)
async def get_drive_folder(
    id: EventId,
    # Who reads the Drive folder link: the people it is shared with
    # (services.drive_jobs.DRIVE_FOLDER_ROLES) and admins.
    # deejaytools.drive-folder.read is held by exactly those: each of those
    # roles carries it on the event and the admin role globally, while the
    # coordinator and dancer roles do not (ADR-0012's role table).
    _caller: Caller = Depends(
        require_event_scope("deejaytools.drive-folder.read", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """The event's Drive folder, from its newest completed share."""
    await _require_event(session, id)
    folder_id = await _shared_folder_id(session, id)
    return success(
        {
            "folder_id": folder_id,
            "url": DRIVE_FOLDER_URL.format(folder_id=folder_id) if folder_id else None,
        }
    )


class DriveDivisionData(BaseModel):
    """One division folder inside the event's Drive folder."""

    name: str = Field(..., description="The folder's name: the division.")
    folder_id: str = Field(..., description="Drive folder id.")
    url: str = Field(..., description="The folder in Google Drive.")


class DriveDivisionListResponse(Envelope[list[DriveDivisionData]]):
    """The event folder's division folders, by name."""

    data: list[DriveDivisionData] = Field(..., description="The division folders.")


@router.get(
    "/{id}/drive-folder/divisions",
    response_model=DriveDivisionListResponse,
    summary="The division folders in an event's Drive folder",
    description=(
        "The folders directly inside the event's shared Drive folder, one per "
        "division, by name, each with its Drive URL; empty until a share has "
        "recorded the folder. The event's FX folder is left out (GET "
        "/v1/events/{id}/fx lists it). Read from Drive on each call. Requires "
        "deejaytools.drive-folder.read on the event: its DJs, Routines staff, "
        "event managers and admins."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such event."},
        502: {"model": ErrorResponse, "description": "Google Drive did not answer."},
    },
)
async def list_drive_divisions(
    id: EventId,
    # The same readers as the folder itself (get_drive_folder).
    caller: Caller = Depends(
        require_event_scope("deejaytools.drive-folder.read", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """List the division folders in the event's Drive folder."""
    await _require_event(session, id)
    folder_id = await _shared_folder_id(session, id)
    if folder_id is None:
        return success_list([])
    try:
        folders = await drive.list_subfolders(folder_id)
    except Exception as exc:
        sentry_sdk.capture_exception(exc)
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"drive_divisions_failed event={id} user={caller.user_id}: {exc!r}",
            )
        )
        return JSONResponse(
            status_code=502,
            content=error_body(ErrorCode.INTERNAL, "Google Drive did not answer"),
        )
    return success_list(
        [
            {
                "name": f.name,
                "folder_id": f.folder_id,
                "url": DRIVE_FOLDER_URL.format(folder_id=f.folder_id),
            }
            for f in folders
            # The event's FX (ADR-0015) is not a division.
            if f.name != drive.FX_FOLDER
        ]
    )


@router.get(
    "/{id}/drive-folder/fx",
    response_model=DriveFolderResponse,
    summary="The FX folder in an event's Drive folder",
    description=(
        "The event's FX folder (ADR-0015), <event>/FX/, inside its shared Drive "
        "folder, so its DJs open every FX song at once. Both fields are null "
        "until the folder is shared and an FX song has been copied into it. "
        "Read from Drive on each call. Requires deejaytools.drive-folder.read on "
        "the event: the people the folder is shared with (its DJs, Routines "
        "staff and event managers) and admins."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such event."},
        502: {"model": ErrorResponse, "description": "Google Drive did not answer."},
    },
)
async def get_fx_drive_folder(
    id: EventId,
    # The same readers as the event folder itself (get_drive_folder).
    caller: Caller = Depends(
        require_event_scope("deejaytools.drive-folder.read", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """The event's FX folder, found in its shared Drive folder."""
    await _require_event(session, id)
    folder_id = await _shared_folder_id(session, id)
    fx_id: str | None = None
    if folder_id is not None:
        try:
            folders = await drive.list_subfolders(folder_id)
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            logger.error(
                with_log_prefix(
                    LOG_FAILURE,
                    f"drive_fx_folder_failed event={id} user={caller.user_id}: {exc!r}",
                )
            )
            return JSONResponse(
                status_code=502,
                content=error_body(ErrorCode.INTERNAL, "Google Drive did not answer"),
            )
        fx_id = next((f.folder_id for f in folders if f.name == drive.FX_FOLDER), None)
    return success(
        {
            "folder_id": fx_id,
            "url": DRIVE_FOLDER_URL.format(folder_id=fx_id) if fx_id else None,
        }
    )


async def _shared_folder_id(session: AsyncSession, event_id: str) -> str | None:
    """The event's Drive folder, as its newest completed share recorded it.

    A rename moves the folder and queues a new share, so the newest
    completed share holds the current folder.
    """
    found: str | None = (
        await session.execute(
            select(DriveJob.file_id)
            .where(
                DriveJob.event_id == event_id,
                DriveJob.kind == SHARE_EVENT_FOLDER,
                DriveJob.status == "done",
                DriveJob.file_id.is_not(None),
            )
            .order_by(DriveJob.updated_at.desc(), DriveJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return found


@router.put(
    "/{id}/staff/{user_id}/{role}",
    response_model=StaffGrantResponse,
    summary="Grant a staff role on an event",
    description=(
        "Puts the user on the event's staff in the role, with the role's "
        "scopes on this event only. Idempotent: granting a role already held "
        "changes nothing. Requires deejaytools.staff.write on the event; "
        "an event has at most 3 event managers."
    ),
    responses={
        **CHANGE,
        409: {
            "model": ErrorResponse,
            "description": "The event has as many event managers as it can.",
        },
    },
)
async def grant_staff(
    id: EventId,
    user_id: UserId,
    role: RoleName,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.staff.write", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Grant a staff role."""
    await authorize_staff_change(
        caller,
        event_id=id,
        user_id=user_id,
        role=role,
        session=session,
        request=request,
    )
    await _require_event(session, id)
    email = await _target_email(session, user_id)
    if role == EVENT_MANAGER:
        await _require_room_for_manager(session, id, user_id)
    try:
        grant = await grant_event_role(
            session,
            event_id=id,
            user_id=user_id,
            email=email or None,
            role=role,
            granter=caller.user_id,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return success(_shown(grant, caller))


@router.delete(
    "/{id}/staff/{user_id}/{role}",
    response_model=RevokedResponse,
    summary="Revoke a staff role on an event",
    description=(
        "Takes the role on the event away from the user, with each of its "
        "scopes no other role they hold there carries. Idempotent. Requires "
        "deejaytools.staff.write on the event; event-manager is revoked only "
        "by an admin."
    ),
    responses=CHANGE,
)
async def revoke_staff(
    id: EventId,
    user_id: UserId,
    role: RoleName,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.staff.write", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Revoke a staff role."""
    await authorize_staff_change(
        caller,
        event_id=id,
        user_id=user_id,
        role=role,
        session=session,
        request=request,
        revoke=True,
    )
    await _require_event(session, id)
    await _target_email(session, user_id)
    try:
        await revoke_event_role(session, event_id=id, user_id=user_id, role=role)
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return success({"deleted": True})
