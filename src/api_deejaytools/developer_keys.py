"""Developer keys: what a platform other people run presents (ADR-0021).

A key is ``djt_<key id>_<secret>``. ``developer_keys`` keeps its SHA-256
hash and never the key, so a copy of the database holds nothing that works.
A key belongs to a deejaytools account and proves that account's platform:
a machine principal under ``DEVELOPER_KEY_ISSUER`` whose subject is the
account's user id. It never proves the person.

This is the service's own verifier, not the ``identity`` library's, whose
machine keys live in configuration only. It gives back the library's
``VerifiedSubject``, and everything after that is the library's.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field

from identity.errors import CredentialInvalid
from identity.types import VerifiedSubject
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .clock import now_ms
from .models import DeveloperKey

DEVELOPER_KEY_ISSUER = "deejaytools-developer-key"

#: The claim of the ``VerifiedSubject`` that names the key, for the log.
KEY_ID_CLAIM = "key_id"

HOUR_MS = 60 * 60 * 1000

# A 16-digit hex id, then 32 random bytes as unpadded base64url.
_KEY = re.compile(r"djt_([0-9a-f]{16})_[A-Za-z0-9_-]{43}")

# Compared against when no key has the id, so an unknown id takes the same
# comparison as a wrong secret.
_NO_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class PresentedKey:
    """What is looked up of a presented key: its id and hash, not the key."""

    key_id: str
    key_hash: str = field(repr=False)


def _hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("ascii")).hexdigest()


def read_key(api_key: str) -> PresentedKey:
    """The id and hash of a presented key.

    Raises ``CredentialInvalid`` for anything not shaped like a developer
    key, without asking the database.
    """
    shaped = _KEY.fullmatch(api_key)
    if shaped is None:
        raise CredentialInvalid("not a developer key")
    return PresentedKey(shaped.group(1), _hash(api_key))


async def make_developer_key(
    session: AsyncSession, *, user_id: str, label: str
) -> tuple[DeveloperKey, str]:
    """Add a key to an account; returns its row and the key itself.

    The key is only ever available here. Does not commit, and decides
    nothing about who may have a key or how many: ``developer_access.add_key``
    does, for a person's own keys.
    """
    key_id = secrets.token_hex(8)
    api_key = f"djt_{key_id}_{secrets.token_urlsafe(32)}"
    row = DeveloperKey(
        id=key_id,
        user_id=user_id,
        label=label,
        key_hash=_hash(api_key),
        created_at=now_ms(),
    )
    session.add(row)
    await session.flush()
    return row, api_key


async def verify_developer_key(
    presented: PresentedKey, session: AsyncSession
) -> VerifiedSubject:
    """The platform a presented key proves; raises ``CredentialInvalid``.

    The hashes are compared in constant time. A key that matches is stamped
    as used, to the hour, so a busy one is written at most once an hour;
    that write is committed.
    """
    row = (
        await session.execute(
            select(DeveloperKey.user_id, DeveloperKey.key_hash).where(
                DeveloperKey.id == presented.key_id
            )
        )
    ).one_or_none()
    stored = row.key_hash if row is not None else _NO_HASH
    if not hmac.compare_digest(presented.key_hash, stored) or row is None:
        raise CredentialInvalid(f"no live developer key matches id {presented.key_id}")
    hour = now_ms() // HOUR_MS * HOUR_MS
    await session.execute(
        update(DeveloperKey)
        .where(
            DeveloperKey.id == presented.key_id,
            or_(DeveloperKey.last_used_at.is_(None), DeveloperKey.last_used_at < hour),
        )
        .values(last_used_at=hour)
    )
    await session.commit()
    return VerifiedSubject(
        issuer=DEVELOPER_KEY_ISSUER,
        subject=row.user_id,
        kind="machine",
        claims={KEY_ID_CLAIM: presented.key_id},
    )
