"""An approved platform: its principal, and keys made by the service's own
function (ADR-0021)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import asyncpg

from api_deejaytools.database import get_sessionmaker
from api_deejaytools.developer_keys import DEVELOPER_KEY_ISSUER, make_developer_key

from .conftest import bearer


@dataclass(frozen=True)
class Platform:
    """An account's platform with one key."""

    id: str
    principal_id: Any
    key_id: str
    key: str

    @property
    def headers(self) -> dict[str, str]:
        return bearer(self.key)


async def make_key(user_id: str, label: str = "server") -> tuple[str, str]:
    """A key on the account, as the service makes one: its id and itself."""
    async with get_sessionmaker()() as session:
        row, key = await make_developer_key(session, user_id=user_id, label=label)
        await session.commit()
        return row.id, key


async def platform(db: asyncpg.Connection, owner: Any) -> Platform:
    """The platform of a synced person's account, as an approval leaves it."""
    await db.execute(
        "INSERT INTO identity_issuers (issuer) VALUES ($1) ON CONFLICT DO NOTHING",
        DEVELOPER_KEY_ISSUER,
    )
    principal_id = await db.fetchval(
        "INSERT INTO identity_principals (kind, issuer, subject, display_name)"
        " VALUES ('machine', $1, $2, 'Circuit') RETURNING id",
        DEVELOPER_KEY_ISSUER,
        owner.id,
    )
    await db.execute(
        "INSERT INTO identity_principal_roles (principal_id, role_name)"
        " VALUES ($1, 'deejaytools-platform')",
        principal_id,
    )
    key_id, key = await make_key(owner.id)
    return Platform(owner.id, principal_id, key_id, key)
