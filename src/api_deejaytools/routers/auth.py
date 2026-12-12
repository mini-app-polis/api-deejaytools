"""``/v1/auth`` — sync and the caller's own record (docs/API.md).

Both routes here are authenticated-only (see ``auth``'s module docstring):
they verify the credential and require no scope. The credential is the
``Authorization: Bearer`` header common-python-utils' client sends (AUTH-002).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from identity.types import VerifiedSubject
from mini_app_polis.logger import (
    LOG_SUCCESS,
    LOG_WARNING,
    get_logger,
    with_log_prefix,
)
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import (
    Caller,
    StaffRole,
    provision_principal,
    require_scope,
    resolve_principal,
    verify_bearer,
    wire_role,
)
from ..clock import now_ms
from ..database import get_db_session
from ..db_errors import is_unique_violation
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    success,
    user_not_synced,
)
from ..models import User
from ..partner_links import link_rows_to_account
from ..services.drive_jobs import MOVE_USER_SHARES, add_drive_job
from ..staff import event_roles_for
from ..validation import Email, ZodModel
from ..zod_coerce import js_trim
from ..zod_types import documents_zod_body, parse_zod_body, zod_body

logger = get_logger()

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class SyncBody(ZodModel):
    """Body of ``POST /v1/auth/sync``. Field names are the web app's (camelCase)."""

    email: Email = Field(
        ...,
        description=(
            "The caller's email address, stored only when the session token "
            "carries no email claim."
        ),
    )
    firstName: str | None = Field(None, description="First name, at creation only.")
    lastName: str | None = Field(None, description="Last name, at creation only.")
    displayName: str | None = Field(None, description="Display name, at creation only.")


def _trimmed_name(value: str) -> str:
    value = js_trim(value)
    if not 1 <= len(value) <= 100:
        raise ValueError("must be 1 to 100 characters after trimming")
    return value


TrimmedName = Annotated[str, AfterValidator(_trimmed_name)]


class UpdateProfileBody(ZodModel):
    """Body of ``PATCH /v1/auth/me``: zod's ``string().trim().min(1).max(100)``."""

    firstName: TrimmedName = Field(..., description="First name, trimmed.")
    lastName: TrimmedName = Field(..., description="Last name, trimmed.")


class UserData(BaseModel):
    """A user as ``/v1/auth`` returns it."""

    id: str = Field(..., description="Clerk user id (the JWT sub).")
    email: str = Field(..., description="Email address.")
    display_name: str | None = Field(None, description="Display name.")
    first_name: str | None = Field(None, description="First name.")
    last_name: str | None = Field(None, description="Last name.")
    role: Literal["user", "admin"] = Field(
        ..., description="'admin' when the caller holds deejaytools-admin."
    )
    created_at: int = Field(..., description="Created, epoch milliseconds.")
    updated_at: int = Field(..., description="Last updated, epoch milliseconds.")


class UserResponse(Envelope[UserData]):
    """Success envelope carrying one user."""

    data: UserData = Field(..., description="The caller's record.")


class EventRoleData(BaseModel):
    """One staff role the caller holds on one event (ADR-0012)."""

    event_id: str = Field(..., description="Event id.")
    role: StaffRole = Field(
        ..., description="coordinator, dj, routines or event-manager."
    )


class MeData(UserData):
    """The caller's record as ``GET /v1/auth/me`` returns it."""

    event_roles: list[EventRoleData] = Field(
        ...,
        description=(
            "The caller's per-event staff roles, by event; empty when none. "
            "Independent of role, which stays user or admin."
        ),
    )


class MeResponse(Envelope[MeData]):
    """Success envelope carrying the caller's record and event roles."""

    data: MeData = Field(..., description="The caller's record.")


def _user_data(row: User, role: Literal["user", "admin"]) -> dict[str, Any]:
    return {
        "id": row.id,
        "email": row.email,
        "display_name": row.display_name,
        "first_name": row.first_name,
        "last_name": row.last_name,
        "role": role,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


#: The session-token claims that may carry the caller's email, in order.
_EMAIL_CLAIMS = ("email", "primary_email_address", "email_address")


def _normal_email(email: str | None) -> str:
    """An address as Drive compares it: trimmed and lowercased."""
    return js_trim(email or "").lower()


def _email_for(subject: VerifiedSubject, body_email: str) -> str:
    """The email to store for the caller: the issuer's, when it says one.

    A body is not a source of identity: a caller holding a valid token can
    put any address in it, and the stored email drives Drive sharing, the
    couple rule and staff lookups. The signed claim outranks it. The body is
    the fallback only while the session token carries no email claim
    (Clerk's default token has none until the instance's session token is
    customized), and that fallback is logged so it can be seen and retired.
    """
    for key in _EMAIL_CLAIMS:
        value = subject.claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    logger.warning(
        with_log_prefix(
            LOG_WARNING,
            f"auth_sync_email_from_body user={subject.subject} "
            "(no email claim on the session token)",
        )
    )
    return body_email


@router.post(
    "/sync",
    response_model=UserResponse,
    summary="Create or refresh the caller's user record",
    description=(
        "Upserts the caller's users row and provisions their principal "
        "(deejaytools-dancer) in one transaction. The email stored is the "
        "session token's email claim; the body's email is used only when the "
        "token carries none. On conflict only email and "
        "updated_at change; names are user-managed after creation. "
        "Unlinked partner rows in other users' books whose email is the "
        "caller's are linked to the caller's account. When the stored email "
        "changes, a Drive job moves the caller's event-folder and song-file "
        "access from the old address to the new one. "
        "Authenticated-only: a verified credential, no scope."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid token."},
        409: {
            "model": ErrorResponse,
            "description": "The email belongs to another sign-in's users row.",
        },
    },
)
@documents_zod_body(SyncBody)
async def sync(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Upsert the users row and provision the principal.

    The body is validated before the token is checked, so a bad body answers
    400 even without a token — the contract's order.
    """
    body = await parse_zod_body(request, SyncBody)
    subject = await verify_bearer(authorization)
    # Names the caller in a Discord fault report (its changes are not fed):
    # the verified Clerk subject, never the body's email — unverified text
    # the caller chose, and personal data in a shared channel.
    request.state.caller = subject.subject
    email = _email_for(subject, body.email)
    now = now_ms()
    # The email before this sync: Drive access was shared with it, and moves
    # to the new one when it changed.
    previous_email = (
        await session.execute(select(User.email).where(User.id == subject.subject))
    ).scalar_one_or_none()
    try:
        await session.execute(
            insert(User)
            .values(
                id=subject.subject,
                email=email,
                first_name=body.firstName,
                last_name=body.lastName,
                display_name=body.displayName,
                created_at=now,
                updated_at=now,
            )
            # Names are user-managed after account creation; sync must not
            # overwrite them.
            .on_conflict_do_update(
                index_elements=[User.id],
                set_={"email": email, "updated_at": now},
            )
        )
    except IntegrityError as exc:
        await session.rollback()
        # The email already belongs to another users row: a Clerk account
        # deleted and re-created, or an email changed in Clerk to one an old
        # row still holds. Refused rather than handed the other row's data.
        if is_unique_violation(exc, "users_email_unique"):
            logger.warning(
                with_log_prefix(
                    LOG_WARNING, f"auth_sync_email_conflict user={subject.subject}"
                )
            )
            raise api_error(
                409,
                ErrorCode.EMAIL_BELONGS_TO_ANOTHER_ACCOUNT,
                "This email address is already linked to a different sign-in. "
                "Contact an organizer to have your account moved to this sign-in.",
            ) from exc
        raise

    row = await session.get(User, subject.subject)
    if row is None:
        raise api_error(500, ErrorCode.INTERNAL, "Failed to load user")
    await provision_principal(subject, session)
    # Partners added under this email before the account existed, or before
    # it had this email, are linked to it now.
    await link_rows_to_account(session, row.id, row.email)
    old = _normal_email(previous_email)
    if old and old != _normal_email(row.email):
        add_drive_job(session, MOVE_USER_SHARES, user_id=row.id, previous_email=old)
        logger.info(
            with_log_prefix(
                LOG_SUCCESS, f"auth_sync_email_changed user={row.id} drive_move_queued"
            )
        )
    await session.commit()

    principal = await resolve_principal(subject, session)
    return success(_user_data(row, wire_role(principal)))


@router.get(
    "/me",
    response_model=MeResponse,
    summary="The caller's user record",
    description=(
        "Returns the caller's users row, with role derived from their "
        "principal's grants, and the staff roles they hold per event "
        "(event_roles). A valid token with no users row answers 401 "
        "USER_NOT_SYNCED. Authenticated-only: a verified credential, no scope."
    ),
    responses={
        401: {
            "model": ErrorResponse,
            "description": "Missing or invalid token, or not yet synced.",
        },
    },
)
async def me(
    authorization: str | None = Header(default=None, alias="Authorization"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Return the caller's record."""
    subject = await verify_bearer(authorization)
    row = await session.get(User, subject.subject)
    if row is None:
        raise user_not_synced()
    principal = await resolve_principal(subject, session)
    return success(
        {
            **_user_data(row, wire_role(principal)),
            "event_roles": await event_roles_for(session, row.id),
        }
    )


@router.patch(
    "/me",
    response_model=UserResponse,
    summary="Update the caller's name",
    description="Sets first and last name. Requires deejaytools.profile.write.",
    responses={
        401: {"model": ErrorResponse, "description": "Missing token, or not synced."},
        404: {"model": ErrorResponse, "description": "The users row is gone."},
    },
)
async def update_me(
    caller: Caller = Depends(require_scope("deejaytools.profile.write")),
    body: UpdateProfileBody = Depends(zod_body(UpdateProfileBody)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Update the caller's first and last name."""
    row = await session.get(User, caller.user_id)
    if row is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "User not found")
    row.first_name = body.firstName
    row.last_name = body.lastName
    row.updated_at = now_ms()
    await session.commit()
    return success(_user_data(row, wire_role(caller.principal)))
