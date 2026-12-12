"""A song on the wire, and the ownership checks the song routes share.

Kept outside the router so the upload route and admin routes reuse them.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .labels import partnership_label
from .models import ManagedPartnership, Partner, Song, User
from .song_audio_checks import AudioCheckData
from .zod_coerce import js_trim

LEGACY_PREFIX = "[Legacy] "


def is_legacy_song(processed_filename: str | None) -> bool:
    """Rows from the removed claim-legacy flow: a "[Legacy] " processed
    filename, no Drive file, no playable audio."""
    return processed_filename is not None and processed_filename.startswith(
        LEGACY_PREFIX
    )


def computed_song_display_name(song: Song) -> str | None:
    """Display name, else processed filename, else original filename, trimmed."""
    for value in (song.display_name, song.processed_filename, song.original_filename):
        trimmed = js_trim(value or "")
        if trimmed:
            return trimmed
    return None


def song_partnership_label(
    *,
    division: str | None,
    owner_first_name: str | None,
    owner_last_name: str | None,
    partner_first_name: str | None,
    partner_last_name: str | None,
    partner_kind: str | None,
    partner_role: str | None,
    managed_leader_first_name: str | None,
    managed_leader_last_name: str | None,
    managed_follower_first_name: str | None,
    managed_follower_last_name: str | None,
) -> str | None:
    """Who a song is for, ready to show: its managed partnership's leader &
    follower, a placeholder's own name, or owner and partner ordered by
    ``entity_name_pair`` (leader first; amateur first for ProAm FollowerAm).

    None when the song has neither a partner nor a managed partnership: the
    owner alone is not a partnership. ``partner_first_name`` and
    ``managed_leader_first_name`` are None when no row was joined.
    """
    if partner_first_name is None and managed_leader_first_name is None:
        return None
    return partnership_label(
        managed_leader_first=managed_leader_first_name,
        managed_leader_last=managed_leader_last_name,
        managed_follower_first=managed_follower_first_name,
        managed_follower_last=managed_follower_last_name,
        owner_first=owner_first_name,
        owner_last=owner_last_name,
        partner_first=partner_first_name,
        partner_last=partner_last_name,
        partner_kind=partner_kind,
        partner_role=partner_role,
        division=division,
    )


def map_song(
    song: Song,
    *,
    partner_first_name: str | None = None,
    partner_last_name: str | None = None,
    partner_kind: str | None = None,
    managed_leader_first_name: str | None = None,
    managed_leader_last_name: str | None = None,
    managed_follower_first_name: str | None = None,
    managed_follower_last_name: str | None = None,
    partnership_label: str | None = None,
    shared_with_me: bool = False,
) -> dict[str, Any]:
    """A songs row on the wire, with whichever joined names the caller loaded.

    Names not loaded are null, as the web app expects them: the single
    song routes join the partner only, so their managed_* names are null even
    when managed_partnership_id is set. ``partnership_label`` is null unless
    the caller built one (:func:`song_partnership_label`). ``shared_with_me``
    is true only when the caller reads the song as its linked partner
    (:func:`shared_with`).
    """
    return {
        "id": song.id,
        "user_id": song.user_id,
        "partner_id": song.partner_id,
        "display_name": computed_song_display_name(song),
        "original_filename": song.original_filename,
        "drive_file_id": song.drive_file_id,
        "drive_folder_id": song.drive_folder_id,
        "processed_filename": song.processed_filename,
        "division": song.division,
        "other_division": song.other_division,
        "routine_name": song.routine_name,
        "personal_descriptor": song.personal_descriptor,
        "season_year": song.season_year,
        "is_legacy": is_legacy_song(song.processed_filename),
        "created_at": song.created_at,
        "updated_at": song.updated_at,
        "partner_first_name": partner_first_name,
        "partner_last_name": partner_last_name,
        "partner_kind": partner_kind,
        "managed_partnership_id": song.managed_partnership_id,
        "managed_leader_first_name": managed_leader_first_name,
        "managed_leader_last_name": managed_leader_last_name,
        "managed_follower_first_name": managed_follower_first_name,
        "managed_follower_last_name": managed_follower_last_name,
        "partnership_label": partnership_label,
        "shared_with_me": shared_with_me,
    }


def shared_with(user_id: str) -> ColumnElement[bool]:
    """A song shared with ``user_id``: its partner is a person with that
    account, in the owner's own address book.

    The caller joins ``Partner`` on ``Partner.id == Song.partner_id``. A
    partner row is the owner's (``partners.user_id``), so a user linked on
    some other owner's partner row does not see this owner's songs. The
    owner is never their own linked partner, so an owned song never matches.
    The linked user's row exists: they are the caller.
    """
    return and_(
        Partner.linked_user_id == user_id,
        Partner.user_id == Song.user_id,
        Song.user_id != user_id,
    )


def owned_or_shared(user_id: str) -> ColumnElement[bool]:
    """A live song ``user_id`` owns, or one shared with them
    (:func:`shared_with`; join ``Partner`` the same way)."""
    return and_(
        Song.deleted_at.is_(None),
        or_(Song.user_id == user_id, shared_with(user_id)),
    )


async def load_song_with_partner(
    session: AsyncSession,
    song_id: str,
    *,
    user_id: str | None = None,
    viewer_id: str | None = None,
) -> dict[str, Any] | None:
    """One song joined to its partner's names, mapped; None if absent.

    With ``user_id``, only that user's live (not soft-deleted) song. With
    ``viewer_id``, a live song that user owns or that is shared with them as
    its linked partner, marked ``shared_with_me`` in the second case.
    """
    stmt = (
        select(
            Song,
            Partner.first_name,
            Partner.last_name,
            Partner.kind,
            Partner.partner_role,
            User.first_name,
            User.last_name,
            ManagedPartnership.leader_first_name,
            ManagedPartnership.leader_last_name,
            ManagedPartnership.follower_first_name,
            ManagedPartnership.follower_last_name,
        )
        .outerjoin(Partner, Partner.id == Song.partner_id)
        .outerjoin(User, User.id == Song.user_id)
        .outerjoin(
            ManagedPartnership,
            ManagedPartnership.id == Song.managed_partnership_id,
        )
        .where(Song.id == song_id)
    )
    if user_id is not None:
        stmt = stmt.where(Song.user_id == user_id, Song.deleted_at.is_(None))
    if viewer_id is not None:
        stmt = stmt.where(owned_or_shared(viewer_id))
    row = (await session.execute(stmt.limit(1))).first()
    if row is None:
        return None
    # The managed partnership is joined for the label only: these routes
    # return its names as null, as the web app expects.
    return map_song(
        row[0],
        partner_first_name=row[1],
        partner_last_name=row[2],
        partner_kind=row[3],
        partnership_label=song_partnership_label(
            division=row[0].division,
            owner_first_name=row[5],
            owner_last_name=row[6],
            partner_first_name=row[1],
            partner_last_name=row[2],
            partner_kind=row[3],
            partner_role=row[4],
            managed_leader_first_name=row[7],
            managed_leader_last_name=row[8],
            managed_follower_first_name=row[9],
            managed_follower_last_name=row[10],
        ),
        shared_with_me=viewer_id is not None and row[0].user_id != viewer_id,
    )


# Every song is for a partner (a real one or a placeholder) or a managed
# partnership.
NO_PARTNER_MSG = "A song needs a partner or a managed partnership"


async def assert_partner_owned(
    session: AsyncSession, user_id: str, partner_id: str | None
) -> bool:
    """True when no partner is named, or the named partner is the user's."""
    if not partner_id:
        return True
    found = await session.execute(
        select(Partner.id)
        .where(Partner.id == partner_id, Partner.user_id == user_id)
        .limit(1)
    )
    return found.first() is not None


async def assert_managed_partnership_owned(
    session: AsyncSession, user_id: str, managed_partnership_id: str | None
) -> bool:
    """True when none is named, or the named managed partnership is the
    user's (soft-deleted ones included)."""
    if not managed_partnership_id:
        return True
    found = await session.execute(
        select(ManagedPartnership.id)
        .where(
            ManagedPartnership.id == managed_partnership_id,
            ManagedPartnership.user_id == user_id,
        )
        .limit(1)
    )
    return found.first() is not None


class SongData(BaseModel):
    """A song as the API returns it."""

    id: str = Field(..., description="Song id.")
    user_id: str = Field(..., description="users.id of the owner.")
    partner_id: str | None = Field(None, description="Partner (or placeholder) id.")
    display_name: str | None = Field(
        None,
        description="Display name, else processed, else original filename.",
    )
    original_filename: str | None = Field(None, description="Uploaded filename.")
    drive_file_id: str | None = Field(None, description="Drive file id.")
    drive_folder_id: str | None = Field(None, description="Drive folder id.")
    processed_filename: str | None = Field(
        None, description="Normalized, versioned filename."
    )
    division: str | None = Field(None, description="Division.")
    other_division: str | None = Field(
        None, description="The typed division when division is Other, else null."
    )
    routine_name: str | None = Field(None, description="Routine name.")
    personal_descriptor: str | None = Field(None, description="Owner's descriptor.")
    season_year: str | None = Field(None, description="Season year.")
    is_legacy: bool = Field(..., description="A claimed legacy song with no file.")
    created_at: int = Field(..., description="Created, epoch ms.")
    updated_at: int = Field(..., description="Last updated, epoch ms.")
    partner_first_name: str | None = Field(None, description="Partner first name.")
    partner_last_name: str | None = Field(None, description="Partner last name.")
    partner_kind: str | None = Field(
        None, description="partner, or a placeholder kind (solo, team, other)."
    )
    managed_partnership_id: str | None = Field(
        None, description="Managed partnership the song is for."
    )
    managed_leader_first_name: str | None = Field(None, description="Leader first.")
    managed_leader_last_name: str | None = Field(None, description="Leader last.")
    managed_follower_first_name: str | None = Field(None, description="Follower first.")
    managed_follower_last_name: str | None = Field(None, description="Follower last.")
    partnership_label: str | None = Field(
        None,
        description=(
            "Who the song is for, ready to show: leader first (amateur first "
            "for ProAm FollowerAm), a placeholder's own name, or a managed "
            "partnership's leader & follower. Null with no partner and no "
            "managed partnership, and on routes that load no names."
        ),
    )
    shared_with_me: bool = Field(
        False,
        description=(
            "True when the caller is not the owner but the song's partner, "
            "linked to their account: they may read it, submit it to events "
            "and check it in, but only the owner may change or delete it."
        ),
    )
    audio_check: AudioCheckData | None = Field(
        None,
        description=(
            "The song's audio check against the music standard (ADR-0019): "
            "on the list and single reads, for the song's owner, and for "
            "every song when the caller holds deejaytools.audio-checks.read "
            "(admins). Null for anyone else and on other routes."
        ),
    )
