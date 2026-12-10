"""``/v1/audio-check-files/{token}/{filename}``: one file, for SH Labs to fetch.

SH Labs' AI detection takes the audio as a URL (ADR-0019). The API makes a
short-lived link to the one file (services/audio_links.py) and serves it
here: a stored song streamed from its Drive file, or a file on the API's own
disk. The filename, such as ``audio.m4a``, is there for SH Labs, which takes
URLs of audio files; it is not read. Gated by the token alone, which only SH Labs is given; an unknown or
expired token is a 404. Not in the OpenAPI document: the web app never calls
it.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db_session
from ..errors import not_found
from ..models import Song
from ..services import drive
from ..services.audio_format import detect_audio_format
from ..services.audio_links import resolve_link

# The literal path, as services/audio_links.PATH builds the links: the
# conformance rules read a router's prefix from its source.
router = APIRouter(prefix="/v1/audio-check-files", tags=["audio-checks"])

#: Not cached by Cloudflare or anything between: each link is for one fetch.
_NO_STORE = {"Cache-Control": "no-store"}


@router.get(
    "/{token}",
    include_in_schema=False,
    summary="One file, at a short-lived link for AI detection",
    description=(
        "Serves the one file a short-lived link was made for, for SH Labs' AI "
        "detection to fetch (ADR-0019): a stored song streamed from Drive, or "
        "a file on the API's disk. Gated by the token alone; 404 when the "
        "link is unknown or expired, or the file is gone."
    ),
    response_model=None,
)
async def get_audio_check_file(
    token: str = Path(..., min_length=16, max_length=128),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Serve the file the link with ``token`` was made for; 404 otherwise."""
    target = await resolve_link(session, token)
    if target is None:
        raise not_found("File")
    if target.file_path is not None:
        if not target.file_path.is_file():
            raise not_found("File")
        return FileResponse(target.file_path, headers=_NO_STORE)
    file_id = (
        await session.execute(
            select(Song.drive_file_id).where(
                Song.id == target.song_id, Song.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if not file_id:
        raise not_found("File")
    data = await drive.download_file(str(file_id))
    return Response(
        content=data,
        media_type=detect_audio_format(data) or "application/octet-stream",
        headers=_NO_STORE,
    )


@router.get(
    "/{token}/{filename}",
    include_in_schema=False,
    summary="One file, at a short-lived link for AI detection",
    description=(
        "Serves the one file a short-lived link was made for, for SH Labs' AI "
        "detection to fetch (ADR-0019). The filename names the file's format "
        "for SH Labs and is not read. Gated by the token alone; 404 when the "
        "link is unknown or expired, or the file is gone."
    ),
    response_model=None,
)
async def get_named_audio_check_file(
    token: str = Path(..., min_length=16, max_length=128),
    filename: str = Path(..., max_length=64),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Serve the link's file at a URL that names its format, for SH Labs."""
    del filename  # names the format for SH Labs; the token decides the file
    return await get_audio_check_file(token=token, session=session)
