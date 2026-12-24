"""``/v1/developer-access``: a person's own developer access and keys (ADR-0021).

Asking, and seeing where that stands, is behind ``deejaytools.profile.write``,
which every signed-in person holds. The keys are behind
``deejaytools.keys.write``, held only through ``deejaytools-developer``, which
an approval gives and a withdrawal takes. Every route is about the caller's
own account; none takes a user id.

A key is in the answer that makes it and in no other, and that answer may not
be stored. It is never logged.
"""

from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Response
from mini_app_polis.logger import LOG_SUCCESS, get_logger, with_log_prefix
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import developer_access
from ..auth import Caller, require_scope
from ..database import get_db_session
from ..errors import Envelope, ErrorResponse, not_found, success, success_list
from ..models import DeveloperAccess, DeveloperKey, User
from ..services import notifications
from ..validation import NAME_MAX, NOTE_MAX, ZodModel
from ..zod_types import trimmed, zod_body

logger = get_logger()

router = APIRouter(prefix="/v1/developer-access", tags=["developer-access"])

URL_MAX = 500


def _web_address(value: str) -> str:
    """An absolute http or https address with a host, and no credentials."""
    try:
        parts = urlsplit(value)
        _ = parts.port  # raises for a port that is not one
    except ValueError:
        parts = None
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or "@" in parts.netloc
        or not value.isprintable()
        or any(c in ' <>"`\\' for c in value)
    ):
        raise ValueError("Must be a web address starting with https:// or http://")
    return value


class AccessBody(ZodModel):
    """Body of ``POST /v1/developer-access``."""

    platform_name: Annotated[str, trimmed(min_length=1, max_length=NAME_MAX)] = Field(
        ..., description="The platform's name, 1 to 100 characters after trimming."
    )
    platform_url: Annotated[
        str, trimmed(max_length=URL_MAX), AfterValidator(_web_address)
    ] = Field(..., description="Its web address, http or https, up to 500 characters.")
    purpose: Annotated[str, trimmed(min_length=1, max_length=NOTE_MAX)] = Field(
        ..., description="What it is for, 1 to 1000 characters after trimming."
    )


class KeyBody(ZodModel):
    """Body of ``POST /v1/developer-access/keys``."""

    label: Annotated[str, trimmed(min_length=1, max_length=NAME_MAX)] = Field(
        ...,
        description="What the account calls the key, 1 to 100 characters after trimming.",
    )


class AccessData(BaseModel):
    """What an account asked for, and where that stands."""

    platform_name: str = Field(..., description="The platform's name.")
    platform_url: str = Field(..., description="Its web address.")
    purpose: str = Field(..., description="What it is for.")
    status: developer_access.Status = Field(
        ..., description="requested, approved, declined or withdrawn."
    )
    requested_at: int = Field(..., description="Last asked, epoch ms.")
    decided_at: int | None = Field(
        ..., description="Last decided, epoch ms; null while a request waits."
    )


class AccessResponse(Envelope[AccessData]):
    """The caller's developer access."""

    data: AccessData = Field(..., description="The caller's developer access.")


class OwnAccessResponse(Envelope[AccessData | None]):
    """The caller's developer access, if they have asked for it."""

    data: AccessData | None = Field(
        ..., description="The caller's developer access; null if they never asked."
    )


class KeyData(BaseModel):
    """A key as its account sees it. Never the key itself."""

    id: str = Field(..., description="The key id, the part that is not secret.")
    label: str = Field(..., description="What the account calls it.")
    created_at: int = Field(..., description="Made, epoch ms.")
    last_used_at: int | None = Field(
        ..., description="Last used, epoch ms, to the hour; null: never."
    )


class NewKeyData(KeyData):
    """A key just made, with the key itself."""

    key: str = Field(
        ..., description="The key. In this answer only: it cannot be read again."
    )


class KeyListResponse(Envelope[list[KeyData]]):
    """The caller's keys, newest first."""

    data: list[KeyData] = Field(..., description="The keys.")


class NewKeyResponse(Envelope[NewKeyData]):
    """The key just made."""

    data: NewKeyData = Field(..., description="The key.")


AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope."},
}


def map_access(row: DeveloperAccess) -> dict[str, Any]:
    """A developer_access row on the wire."""
    return {
        "platform_name": row.platform_name,
        "platform_url": row.platform_url,
        "purpose": row.purpose,
        "status": row.status,
        "requested_at": row.requested_at,
        "decided_at": row.decided_at,
    }


def _map_key(row: DeveloperKey) -> dict[str, Any]:
    return {
        "id": row.id,
        "label": row.label,
        "created_at": row.created_at,
        "last_used_at": row.last_used_at,
    }


@router.get(
    "",
    response_model=OwnAccessResponse,
    summary="The caller's developer access",
    description=(
        "What the caller asked for and where it stands, or null if they never "
        "asked. Requires deejaytools.profile.write."
    ),
    responses=AUTH,
)
async def own_access(
    caller: Caller = Depends(require_scope("deejaytools.profile.write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """The caller's developer access."""
    row = await session.get(DeveloperAccess, caller.user_id)
    return success(map_access(row) if row is not None else None)


@router.post(
    "",
    status_code=201,
    response_model=AccessResponse,
    summary="Ask for developer access",
    description=(
        "Asks the owner of deejaytools to let the caller's platform in, and "
        "tells them on Discord. Again after a request was declined or access "
        "withdrawn. Requires deejaytools.profile.write."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid body."},
        409: {
            "model": ErrorResponse,
            "description": "A request is waiting, or access is on.",
        },
    },
)
async def ask(
    caller: Caller = Depends(require_scope("deejaytools.profile.write")),
    body: AccessBody = Depends(zod_body(AccessBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Ask for developer access."""
    await developer_access.request_access(
        session,
        caller.user_id,
        name=body.platform_name,
        url=body.platform_url,
        purpose=body.purpose,
    )
    await session.commit()
    row = await session.get_one(DeveloperAccess, caller.user_id)
    user = await session.get_one(User, caller.user_id)
    notifications.announce_developer_request(
        notifications.person_name(user.first_name, user.last_name),
        row.platform_name,
        row.platform_url,
        row.purpose,
    )
    return success(map_access(row))


@router.get(
    "/keys",
    response_model=KeyListResponse,
    summary="List the caller's developer keys",
    description=(
        "The caller's keys, newest first, never the keys themselves. Requires "
        "deejaytools.keys.write."
    ),
    responses=AUTH,
)
async def list_keys(
    caller: Caller = Depends(require_scope("deejaytools.keys.write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List the caller's developer keys."""
    rows = await session.execute(
        select(DeveloperKey)
        .where(DeveloperKey.user_id == caller.user_id)
        .order_by(DeveloperKey.created_at.desc(), DeveloperKey.id)
    )
    return success_list([_map_key(row) for row in rows.scalars()])


@router.post(
    "/keys",
    status_code=201,
    response_model=NewKeyResponse,
    summary="Make a developer key",
    description=(
        "Makes a key for the caller's platform, at most two at once. The key is "
        "in this answer only. Requires deejaytools.keys.write."
    ),
    responses={
        **AUTH,
        400: {"model": ErrorResponse, "description": "Invalid body."},
        409: {"model": ErrorResponse, "description": "The caller has two keys."},
    },
)
async def make_key(
    response: Response,
    caller: Caller = Depends(require_scope("deejaytools.keys.write")),
    body: KeyBody = Depends(zod_body(KeyBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Make a developer key."""
    row, key = await developer_access.add_key(session, caller.user_id, body.label)
    made = {**_map_key(row), "key": key}
    await session.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS, f"developer_key_made user={caller.user_id} key={made['id']}"
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    return success(made)


@router.delete(
    "/keys/{id}",
    response_model=None,  # 204: no body
    status_code=204,
    response_class=Response,
    summary="Remove a developer key",
    description=(
        "Ends one of the caller's keys at once. Requires deejaytools.keys.write."
    ),
    responses={
        **AUTH,
        404: {"model": ErrorResponse, "description": "No such key of the caller's."},
    },
)
async def remove_key(
    id: Annotated[str, Path(description="The key id.")],
    caller: Caller = Depends(require_scope("deejaytools.keys.write")),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Remove a developer key."""
    removed = (
        await session.execute(
            delete(DeveloperKey)
            .where(DeveloperKey.id == id, DeveloperKey.user_id == caller.user_id)
            .returning(DeveloperKey.id)
        )
    ).scalar_one_or_none()
    if removed is None:
        raise not_found("Key")
    await session.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS, f"developer_key_removed user={caller.user_id} key={removed}"
        )
    )
    return Response(status_code=204)
