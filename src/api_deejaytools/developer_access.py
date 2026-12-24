"""Developer access: who may run a platform against this API (ADR-0021).

An account asks once, for one platform; an admin approves, declines or later
withdraws. Every step locks the account's ``developer_access`` row, and so
does making a key, so a key cannot be made while access is being withdrawn
and two requests cannot both make an account's last allowed key.

Nothing here commits: each function's writes are one transaction with the
route's commit.
"""

from __future__ import annotations

from typing import Literal

from identity.store import Issuer, PrincipalRole
from identity.store import Principal as PrincipalRow
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .auth import ROLE_DEVELOPER, ROLE_PLATFORM, ensure_principal
from .clock import now_ms
from .config import get_settings
from .developer_keys import DEVELOPER_KEY_ISSUER, make_developer_key
from .errors import conflict, forbidden, not_found
from .models import DeveloperAccess, DeveloperKey, User

Status = Literal["requested", "approved", "declined", "withdrawn"]

#: Live keys an account may have: the one in use, and the one replacing it.
MAX_KEYS = 2


async def _lock(session: AsyncSession, user_id: str) -> DeveloperAccess | None:
    """The account's row, as it is now, locked until the transaction ends."""
    return (
        await session.execute(
            select(DeveloperAccess)
            .where(DeveloperAccess.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _lock_in(
    session: AsyncSession, user_id: str, status: Status, otherwise: str
) -> DeveloperAccess:
    """The account's row, locked, when it is in ``status``; else 404 or 409."""
    row = await _lock(session, user_id)
    if row is None:
        raise not_found("Developer access")
    if row.status != status:
        raise conflict(otherwise)
    return row


def _decide(row: DeveloperAccess, status: Status, admin_id: str) -> None:
    row.status = status
    row.decided_at = now_ms()
    row.decided_by = admin_id


async def request_access(
    session: AsyncSession, user_id: str, *, name: str, url: str, purpose: str
) -> None:
    """Ask for access, for the first time or again after it was declined or
    withdrawn. 409 while a request waits or access is on, so one request
    is one message to the owner."""
    asked = {
        "platform_name": name,
        "platform_url": url,
        "purpose": purpose,
        "status": "requested",
        "requested_at": now_ms(),
        "decided_at": None,
        "decided_by": None,
    }
    taken = (
        await session.execute(
            insert(DeveloperAccess)
            .values(user_id=user_id, **asked)
            .on_conflict_do_update(
                index_elements=[DeveloperAccess.user_id],
                set_=asked,
                where=DeveloperAccess.status.in_(("declined", "withdrawn")),
            )
            .returning(DeveloperAccess.user_id)
        )
    ).scalar_one_or_none()
    if taken is None:
        raise conflict("You have already asked for developer access.")


async def approve(session: AsyncSession, user_id: str, admin_id: str) -> None:
    """Give the person ``deejaytools-developer`` and their platform a machine
    principal of its own with ``deejaytools-platform``."""
    row = await _lock_in(
        session, user_id, "requested", "This request has already been decided."
    )
    _decide(row, "approved", admin_id)
    email = (
        await session.execute(select(User.email).where(User.id == user_id))
    ).scalar_one()
    person = await ensure_principal(
        session,
        issuer=get_settings().DEEJAYTOOLS_CLERK_ISSUER or "",
        subject=user_id,
        email=email or None,
        granted_by=admin_id,
    )
    await session.execute(
        insert(Issuer)
        .values(
            issuer=DEVELOPER_KEY_ISSUER,
            display_name="deejaytools developer keys",
            jwks_url=None,
        )
        .on_conflict_do_nothing(index_elements=[Issuer.issuer])
    )
    platform = (
        await session.execute(
            insert(PrincipalRow)
            .values(
                kind="machine",
                issuer=DEVELOPER_KEY_ISSUER,
                subject=user_id,
                display_name=row.platform_name,
                email=None,
            )
            .on_conflict_do_update(
                index_elements=[PrincipalRow.issuer, PrincipalRow.subject],
                set_={"display_name": row.platform_name, "status": "active"},
            )
            .returning(PrincipalRow.id)
        )
    ).scalar_one()
    await session.execute(
        insert(PrincipalRole)
        .values(
            [
                {"principal_id": id_, "role_name": role, "granted_by": admin_id}
                for id_, role in ((person, ROLE_DEVELOPER), (platform, ROLE_PLATFORM))
            ]
        )
        .on_conflict_do_nothing(
            index_elements=[PrincipalRole.principal_id, PrincipalRole.role_name]
        )
    )


async def decline(session: AsyncSession, user_id: str, admin_id: str) -> None:
    """Refuse a request. The person may ask again."""
    row = await _lock_in(
        session, user_id, "requested", "This request has already been decided."
    )
    _decide(row, "declined", admin_id)


async def withdraw(session: AsyncSession, user_id: str, admin_id: str) -> None:
    """End access: every key of the account, the person's role, and the
    platform. Migration 048's trigger does the same for a deleted account."""
    row = await _lock_in(
        session, user_id, "approved", "This account does not have developer access."
    )
    _decide(row, "withdrawn", admin_id)
    await session.execute(delete(DeveloperKey).where(DeveloperKey.user_id == user_id))
    await session.execute(
        delete(PrincipalRole).where(
            PrincipalRole.role_name == ROLE_DEVELOPER,
            PrincipalRole.principal_id.in_(
                select(PrincipalRow.id).where(PrincipalRow.subject == user_id)
            ),
        )
    )
    await session.execute(
        update(PrincipalRow)
        .where(
            PrincipalRow.issuer == DEVELOPER_KEY_ISSUER,
            PrincipalRow.subject == user_id,
        )
        .values(status="suspended")
    )


async def add_key(
    session: AsyncSession, user_id: str, label: str
) -> tuple[DeveloperKey, str]:
    """Make a key for an approved account: its row, and the key itself."""
    access = await _lock(session, user_id)
    if access is None or access.status != "approved":
        raise forbidden()
    live = (
        await session.execute(
            select(func.count())
            .select_from(DeveloperKey)
            .where(DeveloperKey.user_id == user_id)
        )
    ).scalar_one()
    if live >= MAX_KEYS:
        raise conflict(
            f"You already have {MAX_KEYS} keys. Remove one before making another."
        )
    return await make_developer_key(session, user_id=user_id, label=label)
