"""Short-lived links to one file, for AI detection (ADR-0019).

SH Labs fetches the audio it checks from a URL and takes no upload. A link
made here serves one file, a stored song or a file on the API's own disk,
at ``/v1/audio-check-files/{token}/audio.{extension}`` until it expires, a
few minutes later. SH Labs takes URLs of audio files (MP3, WAV, M4A, MP4
or FLAC), so the link names the file's real format.
Drive sharing is never changed: the API streams the song itself.

Only the token's SHA-256 is stored (``audio_check_links``, migration 034),
so the database alone cannot be used to fetch a file. Making a link deletes
the expired ones.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..clock import now_ms
from ..models import AudioCheckLink

LINK_TTL_MS = 10 * 60 * 1000
"""How long a link serves its file: long enough for SH Labs to fetch it,
which it does within its 5-10 s answer, with room for its retries."""

PATH = "/v1/audio-check-files"
"""Where the links are served (routers/audio_check_files.py)."""


@dataclass(frozen=True, slots=True)
class LinkTarget:
    """What a link serves: a stored song or a file on disk."""

    song_id: str | None = None
    file_path: Path | None = None


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_link(
    db: AsyncSession,
    *,
    public_url: str,
    song_id: str | None = None,
    file_path: Path | None = None,
    extension: str | None = None,
    ttl_ms: int = LINK_TTL_MS,
) -> str:
    """A link to the song or the file, valid ``ttl_ms``; the full URL.

    Exactly one of ``song_id`` and ``file_path``. The link ends in
    ``audio.{extension}`` when the extension is known. Commits.
    """
    if (song_id is None) == (file_path is None):
        raise ValueError("a link serves either a song or a file")
    now = now_ms()
    await db.execute(delete(AudioCheckLink).where(AudioCheckLink.expires_at < now))
    token = secrets.token_urlsafe(32)
    db.add(
        AudioCheckLink(
            token_sha256=_digest(token),
            song_id=song_id,
            file_path=str(file_path) if file_path is not None else None,
            expires_at=now + ttl_ms,
            created_at=now,
        )
    )
    await db.commit()
    link = f"{public_url.rstrip('/')}{PATH}/{token}"
    return f"{link}/audio.{extension}" if extension else link


async def resolve_link(db: AsyncSession, token: str) -> LinkTarget | None:
    """What the link with ``token`` serves; None when there is no such link
    or it has expired."""
    row = (
        await db.execute(
            select(AudioCheckLink.song_id, AudioCheckLink.file_path).where(
                AudioCheckLink.token_sha256 == _digest(token),
                AudioCheckLink.expires_at >= now_ms(),
            )
        )
    ).first()
    if row is None:
        return None
    song_id, file_path = row
    return LinkTarget(
        song_id=song_id, file_path=Path(file_path) if file_path is not None else None
    )
