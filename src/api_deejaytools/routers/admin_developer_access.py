"""``/v1/admin/developer-access``: deciding who runs a platform (ADR-0021).

The list is behind ``deejaytools.users.read``, the decisions behind
``deejaytools.users.write``: each gives or takes a person's role, as the role
change beside them does (admin_users.py). An admin sees how many keys an
account has and when one was last used, never a key or its hash.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from mini_app_polis.logger import LOG_SUCCESS, get_logger, with_log_prefix
from pydantic import Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import developer_access
from ..auth import Caller, require_scope
from ..database import get_db_session
from ..errors import Envelope, ErrorResponse, success, success_list
from ..models import DeveloperAccess, DeveloperKey, User
from .developer_access import AUTH, AccessData, map_access

logger = get_logger()

router = APIRouter(prefix="/v1/admin/developer-access", tags=["admin-developer-access"])


class AdminAccessData(AccessData):
    """An account's developer access, as an admin sees it."""

    user_id: str = Field(..., description="The account's users.id.")
    email: str = Field(..., description="The account's email address.")
    first_name: str | None = Field(..., description="First name.")
    last_name: str | None = Field(..., description="Last name.")
    key_count: int = Field(..., description="Live keys.")
    last_used_at: int | None = Field(
        ..., description="When any live key was last used, epoch ms; null: never."
    )


class AdminAccessResponse(Envelope[AdminAccessData]):
    """One account's developer access."""

    data: AdminAccessData = Field(..., description="The account's access.")


class AdminAccessListResponse(Envelope[list[AdminAccessData]]):
    """Every account that has asked, waiting requests first."""

    data: list[AdminAccessData] = Field(..., description="The accounts.")


UserId = Annotated[str, Path(description="The account's users.id.")]
DECIDES: dict[int | str, dict[str, Any]] = {
    **AUTH,
    404: {"model": ErrorResponse, "description": "The account never asked."},
    409: {"model": ErrorResponse, "description": "Not in the state this decides."},
}


async def _read(
    session: AsyncSession, user_id: str | None = None
) -> list[dict[str, Any]]:
    query = (
        select(
            DeveloperAccess,
            User.email,
            User.first_name,
            User.last_name,
            func.count(DeveloperKey.id).label("key_count"),
            func.max(DeveloperKey.last_used_at).label("last_used_at"),
        )
        .join(User, User.id == DeveloperAccess.user_id)
        .outerjoin(DeveloperKey, DeveloperKey.user_id == DeveloperAccess.user_id)
        .group_by(DeveloperAccess.user_id, User.id)
        .order_by(
            case((DeveloperAccess.status == "requested", 0), else_=1),
            DeveloperAccess.requested_at.desc(),
            DeveloperAccess.user_id,
        )
    )
    if user_id is not None:
        query = query.where(DeveloperAccess.user_id == user_id)
    return [
        {
            **map_access(row.DeveloperAccess),
            "user_id": row.DeveloperAccess.user_id,
            "email": row.email,
            "first_name": row.first_name,
            "last_name": row.last_name,
            "key_count": row.key_count,
            "last_used_at": row.last_used_at,
        }
        for row in await session.execute(query)
    ]


async def _decided(
    session: AsyncSession, user_id: str, admin_id: str, what: str
) -> dict[str, Any]:
    """Commit a decision, log it, and answer with the account as it is now."""
    await session.commit()
    logger.info(
        with_log_prefix(
            LOG_SUCCESS, f"developer_access_{what} user={user_id} by={admin_id}"
        )
    )
    (row,) = await _read(session, user_id)
    return success(row)


@router.get(
    "",
    response_model=AdminAccessListResponse,
    summary="List developer access",
    description=(
        "Every account that has asked for developer access, waiting requests "
        "first, then newest request first. Requires deejaytools.users.read."
    ),
    responses=AUTH,
)
async def list_access(
    _caller: Caller = Depends(require_scope("deejaytools.users.read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List developer access."""
    return success_list(await _read(session))


@router.post(
    "/{user_id}/approve",
    response_model=AdminAccessResponse,
    summary="Approve a request for developer access",
    description=(
        "Lets the person make keys and their platform read event information, "
        "in one transaction. Requires deejaytools.users.write."
    ),
    responses=DECIDES,
)
async def approve(
    user_id: UserId,
    caller: Caller = Depends(require_scope("deejaytools.users.write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Approve a request."""
    await developer_access.approve(session, user_id, caller.user_id)
    return await _decided(session, user_id, caller.user_id, "approved")


@router.post(
    "/{user_id}/decline",
    response_model=AdminAccessResponse,
    summary="Decline a request for developer access",
    description="The person may ask again. Requires deejaytools.users.write.",
    responses=DECIDES,
)
async def decline(
    user_id: UserId,
    caller: Caller = Depends(require_scope("deejaytools.users.write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Decline a request."""
    await developer_access.decline(session, user_id, caller.user_id)
    return await _decided(session, user_id, caller.user_id, "declined")


@router.post(
    "/{user_id}/withdraw",
    response_model=AdminAccessResponse,
    summary="Withdraw developer access",
    description=(
        "Deletes every key of the account, takes the person's developer role "
        "and suspends the platform, in one transaction. The rest of the account "
        "is left as it is. Requires deejaytools.users.write."
    ),
    responses=DECIDES,
)
async def withdraw(
    user_id: UserId,
    caller: Caller = Depends(require_scope("deejaytools.users.write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Withdraw developer access."""
    await developer_access.withdraw(session, user_id, caller.user_id)
    return await _decided(session, user_id, caller.user_id, "withdrawn")
