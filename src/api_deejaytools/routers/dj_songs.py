"""``/v1/events/{id}/dj-songs``: DJ song lists (ADR-0016).

Each DJ, and each event manager, keeps a list of the songs they plan to play
at an event, by division, and sees which of them another person at the same
event also has: only the other entry's song text and how sure the match is,
never who has it or for which division. They also see when someone else has
songs for the same round of a division (:func:`_rounds_of_others`), which stops
nothing. The event's managers (and admins)
see every list, every match, and the songs one person planned twice.

- Keeping one's own list takes event-scoped ``deejaytools.dj-songs.write``:
  the event's DJs and event managers, and admins. A person changes only their
  own entries, but an admin may keep the list of one of the event's DJs or
  event managers for them, by naming them (``on_behalf_of_user_id``).
- Reading every list takes event-scoped ``deejaytools.dj-songs.read``: the
  event's managers, and admins.

A list comes in from the person's DJ software: ``POST .../dj-songs/parse``
reads an export or a paste (``mini_app_polis.music.parse_playlist``) without
saving anything; the person reviews and fixes the rows; then
``POST .../dj-songs/import/preview`` plans what importing them would do, and
``PUT .../dj-songs/import`` applies it. Each song says the division, round and
heat it is for, so one import may cover several; it is the whole list for each
round of a division it names, and leaves the division's other rounds, and other
divisions, alone. Each division goes
through the shared reconcile engine (``reconcile.py``): kept entries keep
their hand edits, a renamed song (the same file, or a likely match) is the
same entry with its new name, the rest are added or removed.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Annotated, Any, ClassVar, Literal, get_args

import sentry_sdk
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from mini_app_polis.logger import LOG_FAILURE, get_logger, with_log_prefix
from mini_app_polis.music import (
    PLAYLIST_FORMATS,
    MatchLevel,
    match_key,
    parse_playlist,
)
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import Caller, EventRef, authorize_delegation, require_event_scope
from ..clock import now_ms
from ..database import get_db_session
from ..dj_songs import (
    SAME_FILE_SCORE,
    MatchEntry,
    SongRef,
    find_matches,
    import_key,
    matches_by_entry,
    matches_of,
    rename_score,
    song_text,
)
from ..errors import (
    Envelope,
    ErrorCode,
    ErrorResponse,
    api_error,
    conflict,
    error_body,
    success,
    success_list,
)
from ..models import DjSongEntry, Event, EventStaffGrant, User
from ..reconcile import Incoming, Plan, Rename, Stored, plan
from ..services import change_feed
from ..validation import ZodModel
from ..zod_types import trimmed, zod_body

logger = get_logger()

router = APIRouter(prefix="/v1/events", tags=["dj-songs"])

THIS_EVENT = EventRef(source="path", name="id")

#: Most songs one import may carry, and one paste or file may hold.
MAX_ENTRIES = 2000
MAX_TEXT = 2_000_000

STALE_PLAN_MESSAGE = (
    "Your list changed since this import was previewed; preview it again."
)

Division = Annotated[str, trimmed(min_length=1, max_length=200)]
Tag = Annotated[str, trimmed(max_length=100)]
#: A contest's rounds. Heats are numbered within one.
Round = Literal["prelims", "quarterfinals", "semifinals", "finals"]
#: Where each round goes in a division's list; songs with none go last.
ROUND_ORDER: dict[str | None, int] = {
    name: place for place, name in enumerate((*get_args(Round), None))
}
Heat = Annotated[int, Field(ge=1, le=999)]
Title = Annotated[str, trimmed(min_length=1, max_length=300)]
Artist = Annotated[str, trimmed(max_length=300)]
Remix = Annotated[str, trimmed(max_length=200)]
EventId = Annotated[str, Path(description="Event id.")]
EntryId = Annotated[str, Path(description="DJ song entry id.")]
OnBehalfOf = Annotated[
    str | None,
    Query(
        description=(
            "Admins only: whose list it is, one of the event's DJs or event "
            "managers. Absent: the caller's own."
        )
    ),
]

#: The staff roles that keep a list: those that carry dj-songs.write.
LIST_ROLES = ("dj", "event-manager")

ON_BEHALF = (
    " An admin may send on_behalf_of_user_id to do this on the list of one of "
    "the event's DJs or event managers (404 for anyone else)."
)

AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token."},
    403: {"model": ErrorResponse, "description": "Lacks the scope on the event."},
    404: {"model": ErrorResponse, "description": "No such event."},
    500: {"model": ErrorResponse, "description": "The query or write failed."},
}
BODY: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Invalid body."},
}


# ---------------------------------------------------------------------------
# Wire models
# ---------------------------------------------------------------------------


class ParseBody(ZodModel):
    """Body of ``POST .../dj-songs/parse``."""

    text: Annotated[str, trimmed(min_length=1, max_length=MAX_TEXT)] = Field(
        ..., description="The exported file's text, or rows pasted from DJ software."
    )
    filename: Annotated[str, trimmed(max_length=300)] | None = Field(
        None,
        description="The file's name, when it came from a file: helps tell its format.",
    )
    format: Annotated[str, trimmed(max_length=20)] | None = Field(
        None,
        description=f"Force a format: one of {', '.join(PLAYLIST_FORMATS)}.",
    )


class ParsedSong(BaseModel):
    """One song read from a list."""

    line: int = Field(..., description="1-based line it starts on.")
    raw: str = Field(..., description="The line as the DJ software wrote it.")
    title: str = Field(..., description="Title.")
    artist: str = Field(..., description="Artist; empty when none.")
    remix: str = Field(..., description="Remix or version; empty when none.")
    path: str = Field(..., description="Song file path; empty when the list has none.")


class UnreadableData(BaseModel):
    """A line that looked like a song but gave no title."""

    line: int = Field(..., description="1-based line.")
    text: str = Field(..., description="The line.")
    reason: str = Field(..., description="Why it could not be read.")


class ParsedListData(BaseModel):
    """What a list held: its songs, in order, and the rest."""

    format: str = Field(
        ..., description=f"The format read: {', '.join(PLAYLIST_FORMATS)}."
    )
    entries: list[ParsedSong] = Field(..., description="The songs, in order.")
    unreadable: list[UnreadableData] = Field(
        ..., description="Lines it could not read."
    )
    skipped: int = Field(..., description="Placeholders left out (silence, dash rows).")
    notes: list[str] = Field(
        ..., description="Remarks, such as a guessed column order."
    )


class ParsedListResponse(Envelope[ParsedListData]):
    """A parsed list."""

    data: ParsedListData = Field(..., description="The list.")


class ImportSong(ZodModel):
    """One song of an import, as the person reviewed it, and what it is for."""

    _NULLABLE: ClassVar[frozenset[str]] = frozenset({"round", "heat"})

    division: Division | None = Field(
        None, description="The division it is for. Absent: the import's."
    )
    level: Tag | None = Field(
        None, description="Level, as the event names it. Read with division."
    )
    contest_type: Tag | None = Field(
        None,
        description="Contest type, as the event names it. Read with division.",
    )
    round: Round | None = Field(
        None,
        description=(
            "Round; null for none. The import replaces only the rounds its songs "
            "name. Absent on any of a division's songs: it replaces the "
            "division's whole list, and a kept song keeps its round."
        ),
    )
    heat: Heat | None = Field(
        None,
        description="Heat number; null for none. Absent: a kept song keeps its heat.",
    )
    title: Title = Field(..., description="Title.")
    artist: Artist = Field("", description="Artist.")
    remix: Remix = Field("", description="Remix or version.")
    raw: Annotated[str, trimmed(max_length=4000)] = Field(
        "", description="The line it came from."
    )
    path: Annotated[str, trimmed(max_length=1000)] = Field(
        "", description="Song file path, when the list carried one."
    )


class ImportBody(ZodModel):
    """Body of ``PUT .../dj-songs/import`` and of its preview: the whole list,
    in order, for each round of a division it names."""

    division: Division | None = Field(
        None,
        description=(
            "The division of every song that names none. With no songs for it, "
            "its list is emptied."
        ),
    )
    level: Tag | None = Field(None, description="Level, as the event names it.")
    contest_type: Tag | None = Field(
        None, description="Contest type, as the event names it (e.g. Jack & Jill)."
    )
    entries: list[ImportSong] = Field(
        ...,
        max_length=MAX_ENTRIES,
        description="The whole list of each round of a division named, in order.",
    )
    fingerprint: Annotated[str, trimmed(max_length=128)] | None = Field(
        None,
        description="The preview's fingerprint: refuses (409) a list changed since.",
    )
    split: list[Annotated[str, trimmed(min_length=1, max_length=64)]] = Field(
        default_factory=list,
        max_length=MAX_ENTRIES,
        description="Entries the preview proposed as renamed to remove and add instead.",
    )

    @model_validator(mode="after")
    def _every_song_has_a_division(self) -> ImportBody:
        if self.division is None and (
            not self.entries or any(song.division is None for song in self.entries)
        ):
            raise ValueError("division: required, on the import or on every song")
        return self


class AddBody(ZodModel):
    """Body of ``POST .../dj-songs``: one song added by hand."""

    _NULLABLE: ClassVar[frozenset[str]] = frozenset({"round", "heat"})

    division: Division = Field(..., description="Division.")
    level: Tag | None = Field(None, description="Level.")
    contest_type: Tag | None = Field(None, description="Contest type.")
    round: Round | None = Field(None, description="Round; null for none.")
    heat: Heat | None = Field(None, description="Heat number; null for none.")
    title: Title = Field(..., description="Title.")
    artist: Artist = Field("", description="Artist.")
    remix: Remix = Field("", description="Remix or version.")


class PatchBody(ZodModel):
    """Body of ``PATCH .../dj-songs/{entry_id}``: fields not sent stay."""

    _NULLABLE: ClassVar[frozenset[str]] = frozenset({"round", "heat"})

    division: Division | None = Field(None, description="Division.")
    level: Tag | None = Field(None, description="Level; empty clears it.")
    contest_type: Tag | None = Field(None, description="Contest type; empty clears it.")
    round: Round | None = Field(None, description="Round; null clears it.")
    heat: Heat | None = Field(None, description="Heat number; null clears it.")
    title: Title | None = Field(None, description="Title.")
    artist: Artist | None = Field(None, description="Artist.")
    remix: Remix | None = Field(None, description="Remix or version.")


class OtherMatch(BaseModel):
    """Another person's entry that may be the same song: only its text."""

    level: str = Field(..., description="exact, likely or possible.")
    text: str = Field(..., description="The other entry's song text, as entered.")


class OwnMatch(BaseModel):
    """Another of the caller's own entries that may be the same song."""

    level: str = Field(..., description="exact, likely or possible.")
    id: str = Field(..., description="The other entry's id.")
    text: str = Field(..., description="The other entry's song text.")
    division: str = Field(..., description="The division it is for.")
    round: Round | None = Field(None, description="Round; null for none.")
    heat: int | None = Field(None, description="Heat number; null for none.")


class MySongData(BaseModel):
    """One of the caller's entries, with what may match it."""

    id: str = Field(..., description="Entry id.")
    event_id: str = Field(..., description="Event id.")
    division: str = Field(..., description="Division.")
    level: str | None = Field(None, description="Level.")
    contest_type: str | None = Field(None, description="Contest type.")
    round: Round | None = Field(None, description="Round; null for none.")
    heat: int | None = Field(None, description="Heat number; null for none.")
    position: int = Field(..., description="Order within the division's list, from 0.")
    title: str = Field(..., description="Title.")
    artist: str = Field(..., description="Artist.")
    remix: str = Field(..., description="Remix or version.")
    matches: list[OtherMatch] = Field(
        ...,
        description="Other people's entries at the event that may be the same song.",
    )
    own_matches: list[OwnMatch] = Field(
        ...,
        description="The caller's other entries at the event that may be the same song.",
    )
    round_shared: bool = Field(
        ...,
        description="Whether someone else has songs for its division and round.",
    )
    created_at: int = Field(..., description="Added, epoch ms.")
    updated_at: int = Field(..., description="Last changed, epoch ms.")


class MySongResponse(Envelope[MySongData]):
    """One entry."""

    data: MySongData = Field(..., description="The entry.")


class MySongListResponse(Envelope[list[MySongData]]):
    """The caller's entries, by division then position."""

    data: list[MySongData] = Field(..., description="The entries.")


class DjRef(BaseModel):
    """Whose list an entry is on."""

    id: str = Field(..., description="User id.")
    name: str = Field(..., description="Display name, else first and last name.")


class EventSongData(BaseModel):
    """One entry on any list at the event, for its managers."""

    id: str = Field(..., description="Entry id.")
    dj: DjRef = Field(..., description="Whose list it is on.")
    division: str = Field(..., description="Division.")
    level: str | None = Field(None, description="Level.")
    contest_type: str | None = Field(None, description="Contest type.")
    round: Round | None = Field(None, description="Round; null for none.")
    heat: int | None = Field(None, description="Heat number; null for none.")
    position: int = Field(..., description="Order within that list's division.")
    title: str = Field(..., description="Title.")
    artist: str = Field(..., description="Artist.")
    remix: str = Field(..., description="Remix or version.")
    updated_at: int = Field(..., description="Last changed, epoch ms.")


class EventMatchData(BaseModel):
    """Two entries that may be the same song."""

    level: str = Field(..., description="exact, likely or possible.")
    a: str = Field(..., description="One entry's id.")
    b: str = Field(..., description="The other's id.")


class EventSongsData(BaseModel):
    """Every list at the event, and the matches across them."""

    entries: list[EventSongData] = Field(
        ..., description="Every entry, by DJ, division, position."
    )
    matches: list[EventMatchData] = Field(
        ..., description="Matches between different people, strongest first."
    )
    own_matches: list[EventMatchData] = Field(
        ...,
        description="Songs one person may have planned twice, strongest first.",
    )


class EventSongsResponse(Envelope[EventSongsData]):
    """Every list at the event."""

    data: EventSongsData = Field(..., description="The lists.")


class PlanSong(BaseModel):
    """A song in an import plan."""

    title: str = Field(..., description="Title.")
    artist: str = Field(..., description="Artist.")
    remix: str = Field(..., description="Remix.")
    division: str = Field(..., description="The division it is for.")
    round: Round | None = Field(None, description="Round; null for none.")
    heat: int | None = Field(None, description="Heat number; null for none.")


class PlanMove(PlanSong):
    """An entry the import leaves as it is but for its round or heat."""

    id: str = Field(..., description="Entry id.")
    from_round: Round | None = Field(None, description="Its round now; null for none.")
    from_heat: int | None = Field(None, description="Its heat now; null for none.")


class PlanRename(BaseModel):
    """An entry the import renames: it keeps its id."""

    id: str = Field(..., description="Entry id.")
    position: int = Field(..., description="Its position in the import.")
    from_: PlanSong = Field(..., alias="from", description="As on the list now.")
    to: PlanSong = Field(..., description="As imported.")
    ambiguous: bool = Field(..., description="Another song was as close a match.")


class PlanAdd(PlanSong):
    """A song the import adds."""

    position: int = Field(..., description="Its position in the import.")


class PlanRemove(PlanSong):
    """An entry the import removes."""

    id: str = Field(..., description="Entry id.")


class PlanRound(BaseModel):
    """A round of a division."""

    division: str = Field(..., description="Division.")
    round: Round | None = Field(None, description="Round; null for none.")


class PlanCounts(BaseModel):
    """How many of each kind."""

    kept: int = Field(..., description="Unchanged.")
    moved: int = Field(..., description="Unchanged but for their round or heat.")
    renamed: int = Field(..., description="Renamed.")
    added: int = Field(..., description="New.")
    removed: int = Field(..., description="Removed.")


class ImportPlanData(BaseModel):
    """What an import would do, across every division it names."""

    fingerprint: str = Field(..., description="Send back with the import.")
    counts: PlanCounts = Field(..., description="How many of each kind.")
    moved: list[PlanMove] = Field(
        ..., description="Entries given another round or heat."
    )
    renamed: list[PlanRename] = Field(..., description="Renamed entries.")
    added: list[PlanAdd] = Field(..., description="New entries.")
    removed: list[PlanRemove] = Field(..., description="Removed entries.")
    shared_rounds: list[PlanRound] = Field(
        ...,
        description="The rounds the import's songs go to that someone else has songs for.",
    )


class ImportPlanResponse(Envelope[ImportPlanData]):
    """An import plan."""

    data: ImportPlanData = Field(..., description="The plan.")


class RoundSharedData(BaseModel):
    """Whether someone else has songs for a division and round."""

    shared: bool = Field(..., description="True when another person has some.")


class RoundSharedResponse(Envelope[RoundSharedData]):
    """Whether a round is shared."""

    data: RoundSharedData = Field(..., description="The answer.")


class SongCheckData(BaseModel):
    """Who may already have a song at the event."""

    matches: list[OtherMatch] = Field(
        ..., description="Other people's entries that may be it, strongest first."
    )
    own_matches: list[OwnMatch] = Field(
        ..., description="The caller's own entries that may be it, strongest first."
    )


class SongCheckResponse(Envelope[SongCheckData]):
    """A song check."""

    data: SongCheckData = Field(..., description="What may match.")


class DeletedData(BaseModel):
    """A delete's answer."""

    deleted: bool = Field(..., description="Always true.")


class DeletedResponse(Envelope[DeletedData]):
    """A delete's answer."""

    data: DeletedData = Field(..., description="Deleted.")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _internal(what: str, exc: Exception) -> JSONResponse:
    sentry_sdk.capture_exception(exc)
    logger.error(with_log_prefix(LOG_FAILURE, f"{what}: {exc!r}"))
    return JSONResponse(
        status_code=500, content=error_body(ErrorCode.INTERNAL, "Internal server error")
    )


async def _require_event(session: AsyncSession, event_id: str) -> None:
    found = (
        await session.execute(select(Event.id).where(Event.id == event_id).limit(1))
    ).scalar_one_or_none()
    if found is None:
        raise api_error(404, ErrorCode.NOT_FOUND, "Event not found")


async def _list_owner(
    session: AsyncSession,
    request: Request,
    caller: Caller,
    event_id: str,
    on_behalf_of: str | None,
) -> str:
    """Whose list the request is about: the caller's own, or the one an admin
    names."""
    if not on_behalf_of or on_behalf_of == caller.user_id:
        return caller.user_id
    # With no event, only the delegation scope held through a role allows:
    # admins, and not the event's own staff.
    await authorize_delegation(caller, on_behalf_of, session, request)
    found = (
        await session.execute(
            select(EventStaffGrant.user_id)
            .where(
                EventStaffGrant.event_id == event_id,
                EventStaffGrant.user_id == on_behalf_of,
                EventStaffGrant.role.in_(LIST_ROLES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if found is None:
        raise api_error(
            404, ErrorCode.NOT_FOUND, "Not a DJ or event manager at this event"
        )
    return on_behalf_of


def _blank_to_none(value: str | None) -> str | None:
    return value if value else None


def _division_key(division: str) -> Any:
    return func.lower(DjSongEntry.division) == division.casefold()


async def _event_entries(session: AsyncSession, event_id: str) -> list[DjSongEntry]:
    return list(
        (
            await session.execute(
                select(DjSongEntry)
                .where(DjSongEntry.event_id == event_id)
                .order_by(
                    DjSongEntry.user_id,
                    func.lower(DjSongEntry.division),
                    DjSongEntry.position,
                )
            )
        )
        .scalars()
        .all()
    )


def _match_entry(row: DjSongEntry) -> MatchEntry:
    return MatchEntry(
        id=row.id,
        user_id=row.user_id,
        title=row.title,
        artist=row.artist,
        level=row.level,
        contest_type=row.contest_type,
    )


#: A division, compared ignoring case, and a round (None: songs with none).
_RoundKey = tuple[str, str | None]


def _round_key(division: str, round_: str | None) -> _RoundKey:
    return division.casefold(), round_


async def _rounds_of_others(
    session: AsyncSession, event_id: str, user_id: str
) -> set[_RoundKey]:
    """The rounds anyone but ``user_id`` has songs for at the event. Songs with
    no round are a group of their own, and heats are not told apart."""
    found = await session.execute(
        select(DjSongEntry.division, DjSongEntry.round)
        .where(DjSongEntry.event_id == event_id, DjSongEntry.user_id != user_id)
        .distinct()
    )
    return {_round_key(division, round_) for division, round_ in found}


def _my_song(
    row: DjSongEntry,
    matches: list[dict[str, str]],
    own_matches: list[dict[str, Any]],
    round_shared: bool,
) -> dict[str, Any]:
    return {
        "id": row.id,
        "event_id": row.event_id,
        "division": row.division,
        "level": row.level,
        "contest_type": row.contest_type,
        "round": row.round,
        "heat": row.heat,
        "position": row.position,
        "title": row.title,
        "artist": row.artist,
        "remix": row.remix,
        "matches": matches,
        "own_matches": own_matches,
        "round_shared": round_shared,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _other_match(row: DjSongEntry, level: MatchLevel) -> dict[str, str]:
    """Another person's entry as the caller may see it: its text only."""
    return {
        "level": level.value,
        "text": song_text(row.title, row.artist, row.remix),
    }


def _own_match(row: DjSongEntry, level: MatchLevel) -> dict[str, Any]:
    """One of the caller's own entries, with what it is for."""
    return {
        "level": level.value,
        "id": row.id,
        "text": song_text(row.title, row.artist, row.remix),
        "division": row.division,
        "round": row.round,
        "heat": row.heat,
    }


async def _my_songs(
    session: AsyncSession, event_id: str, user_id: str
) -> list[dict[str, Any]]:
    """The caller's entries with their matches (only the text of other
    people's, and where each is for the caller's own) and whether someone else
    has songs for the same round."""
    rows = await _event_entries(session, event_id)
    by_id = {row.id: row for row in rows}
    found = matches_by_entry(find_matches([_match_entry(row) for row in rows]))
    mine = [row for row in rows if row.user_id == user_id]
    others = {
        _round_key(row.division, row.round) for row in rows if row.user_id != user_id
    }
    repeated = matches_by_entry(
        find_matches([_match_entry(row) for row in mine], own=True)
    )
    mine.sort(key=lambda row: (row.division.casefold(), row.position))
    out = []
    for row in mine:
        matches = [
            _other_match(other, level)
            for other_id, level in found.get(row.id, [])
            if (other := by_id[other_id]).user_id != user_id
        ]
        own_matches = [
            _own_match(other, level)
            for other_id, level in repeated.get(row.id, [])
            if (other := by_id[other_id])
        ]
        shared = _round_key(row.division, row.round) in others
        out.append(_my_song(row, matches, own_matches, shared))
    return out


async def _own_entry(
    session: AsyncSession, event_id: str, entry_id: str, owner: str
) -> DjSongEntry:
    row = await session.get(DjSongEntry, entry_id)
    if row is None or row.event_id != event_id:
        raise api_error(404, ErrorCode.NOT_FOUND, "Song not found")
    if row.user_id != owner:
        raise api_error(403, ErrorCode.FORBIDDEN, "Only its owner can change this song")
    return row


def _stored(rows: list[DjSongEntry]) -> list[Stored[DjSongEntry]]:
    return [
        Stored(id=row.id, key=row.import_key, version=str(row.updated_at), item=row)
        for row in rows
    ]


def _rename(row: DjSongEntry, song: ImportSong) -> float | None:
    return rename_score(
        SongRef(row.title, row.artist, row.source_path),
        SongRef(song.title, song.artist, song.path or None),
    )


async def _division_list(
    session: AsyncSession, event_id: str, user_id: str, division: str
) -> list[DjSongEntry]:
    return list(
        (
            await session.execute(
                select(DjSongEntry)
                .where(
                    DjSongEntry.event_id == event_id,
                    DjSongEntry.user_id == user_id,
                    _division_key(division),
                )
                .order_by(DjSongEntry.position)
            )
        )
        .scalars()
        .all()
    )


def _changed_at_source(row: DjSongEntry, song: ImportSong) -> bool:
    """Whether a kept entry's song changed in the DJ software since it was
    imported (same file, new title): its line differs and so do its values.
    An unchanged line keeps the entry's hand edits."""
    return song.raw != row.raw_text and (
        song.title,
        song.artist,
        song.remix,
    ) != (row.title, row.artist, row.remix)


def _classify(
    result: Plan, rows: dict[str, DjSongEntry], incoming: list[Incoming[ImportSong]]
) -> tuple[list[tuple[str, int]], list[Rename]]:
    """The plan's kept entries split into those left as they are and those
    whose song has a new name at the source (kept by file path), which take the
    imported values like a rename."""
    kept: list[tuple[str, int]] = []
    renamed = list(result.renamed)
    for stored_id, index in result.kept:
        if _changed_at_source(rows[stored_id], incoming[index].item):
            renamed.append(Rename(stored_id, index, SAME_FILE_SCORE))
        else:
            kept.append((stored_id, index))
    renamed.sort(key=lambda rename: rename.index)
    return kept, renamed


#: A song's round and heat.
_Slot = tuple[str | None, int | None]


@dataclass
class _ListPlan:
    """What an import does to one division's list."""

    division: str
    level: str | None
    contest_type: str | None
    songs: list[ImportSong] = field(default_factory=list)
    """The songs for it, in order."""
    positions: list[int] = field(default_factory=list)
    """Each song's position in the whole import."""
    rows: dict[str, DjSongEntry] = field(default_factory=dict)
    """The entries it reconciles with, by id."""
    others: list[DjSongEntry] = field(default_factory=list)
    """The division's entries it leaves alone, in order."""
    kept: list[tuple[str, int]] = field(default_factory=list)
    renamed: list[Rename] = field(default_factory=list)
    result: Plan = field(default_factory=Plan)

    def key(self, index: int) -> str:
        """The identity across re-imports of the song at ``index``."""
        song = self.songs[index]
        return import_key(song.title, song.artist, song.path)

    def cover(self, rows: list[DjSongEntry]) -> None:
        """Split the division's entries into those the songs replace, which are
        the ones in the rounds they name, and the others.

        Songs with no round are a group like a round, except that one of them
        is taken into a named round that has the same song and lacks an entry
        for it: it is that song given its round, not a second one. With no
        songs, or one that does not say its round, the whole list is replaced.
        """
        covered = rows
        if self.songs and all("round" in s.model_fields_set for s in self.songs):
            rounds = {song.round for song in self.songs}
            covered = [row for row in rows if row.round in rounds]
            if None not in rounds:
                lacking = Counter(self.key(index) for index in range(len(self.songs)))
                lacking.subtract(row.import_key for row in covered)
                for row in rows:
                    if row.round is None and lacking[row.import_key] > 0:
                        lacking[row.import_key] -= 1
                        covered.append(row)
        self.rows = {row.id: row for row in covered}
        self.others = [row for row in rows if row.id not in self.rows]

    def place(self) -> list[int]:
        """Each song's position in the division's list, giving the entries left
        alone theirs: the import's order, or, around other rounds, round by
        round."""
        if not self.others:
            return list(range(len(self.songs)))
        # cover: with entries left alone, every song says its round.
        order: list[tuple[int, DjSongEntry | int]] = [
            *((ROUND_ORDER[row.round], row) for row in self.others),
            *((ROUND_ORDER[song.round], i) for i, song in enumerate(self.songs)),
        ]
        order.sort(key=lambda item: item[0])
        places = [0] * len(self.songs)
        for position, (_, item) in enumerate(order):
            if isinstance(item, int):
                places[item] = position
            else:
                item.position = position
        return places

    def slot(self, row: DjSongEntry, index: int) -> _Slot:
        """The round and heat ``row`` has once it takes the song at ``index``."""
        song = self.songs[index]
        sent = song.model_fields_set
        return (
            song.round if "round" in sent else row.round,
            song.heat if "heat" in sent else row.heat,
        )

    def rounds(self) -> list[str | None]:
        """The rounds its songs go to, in order."""
        rounds: set[str | None] = {
            self.songs[index].round for index in self.result.added
        }
        rounds |= {self.slot(self.rows[id_], index)[0] for id_, index in self.kept}
        rounds |= {self.slot(self.rows[r.stored_id], r.index)[0] for r in self.renamed}
        return sorted(rounds, key=lambda name: ROUND_ORDER[name])

    def moves(self, stored_id: str, index: int) -> bool:
        """Whether a kept entry is given another round or heat."""
        row = self.rows[stored_id]
        return self.slot(row, index) != (row.round, row.heat)


def _lists(body: ImportBody) -> list[_ListPlan]:
    """The import's songs by division (compared ignoring case), in the order
    the divisions first appear. A division is spelled, and has the level and
    contest type, as its first song says."""
    lists: dict[str, _ListPlan] = {}
    for position, song in enumerate(body.entries):
        own = song if song.division is not None else body
        # _every_song_has_a_division: one of the two names it.
        division = own.division or ""
        target = lists.setdefault(
            division.casefold(),
            _ListPlan(
                division,
                _blank_to_none(own.level),
                _blank_to_none(own.contest_type),
            ),
        )
        target.songs.append(song)
        target.positions.append(position)
    if body.division is not None:
        lists.setdefault(
            body.division.casefold(),
            _ListPlan(
                body.division,
                _blank_to_none(body.level),
                _blank_to_none(body.contest_type),
            ),
        )
    return list(lists.values())


async def _plan_import(
    session: AsyncSession, event_id: str, user_id: str, body: ImportBody
) -> list[_ListPlan]:
    """Plan each division's list on its own: the same song may be planned for
    two contests, and each is its own entry."""
    lists = _lists(body)
    for target in lists:
        target.cover(await _division_list(session, event_id, user_id, target.division))
        incoming = [
            Incoming(key=target.key(index), item=song)
            for index, song in enumerate(target.songs)
        ]
        target.result = plan(
            _stored(list(target.rows.values())),
            incoming,
            _rename,
            split=body.split,
            prefer=lambda row, song: row.round == song.round,
        )
        target.kept, target.renamed = _classify(target.result, target.rows, incoming)
    return lists


def _import_fingerprint(lists: list[_ListPlan]) -> str:
    """One fingerprint for every list an import touches, whatever order its
    songs name them in."""
    digest = hashlib.sha256()
    for target in sorted(lists, key=lambda target: target.division.casefold()):
        digest.update(
            f"{target.division.casefold()}\x1f{target.result.fingerprint}\x1e".encode()
        )
    return digest.hexdigest()


def _import_counts(lists: Iterable[_ListPlan]) -> dict[str, int]:
    counts = {"kept": 0, "moved": 0, "renamed": 0, "added": 0, "removed": 0}
    for target in lists:
        moved = sum(target.moves(*kept) for kept in target.kept)
        counts["kept"] += len(target.kept) - moved
        counts["moved"] += moved
        counts["renamed"] += len(target.renamed)
        counts["added"] += len(target.result.added)
        counts["removed"] += len(target.result.removed)
    return counts


def _plan_song(
    song: DjSongEntry | ImportSong, division: str, slot: _Slot
) -> dict[str, Any]:
    round_, heat = slot
    return {
        "title": song.title,
        "artist": song.artist,
        "remix": song.remix,
        "division": division,
        "round": round_,
        "heat": heat,
    }


async def _apply_list(
    session: AsyncSession, event_id: str, user_id: str, target: _ListPlan, now: int
) -> None:
    """Make one division's list what its plan says."""
    places = target.place()
    for stored_id, index in target.kept:
        row = target.rows[stored_id]
        row.round, row.heat = target.slot(row, index)
        row.position = places[index]
        row.division = target.division
        row.level = target.level
        row.contest_type = target.contest_type
        row.updated_at = now
    for rename in target.renamed:
        song = target.songs[rename.index]
        row = target.rows[rename.stored_id]
        row.round, row.heat = target.slot(row, rename.index)
        row.position = places[rename.index]
        row.division = target.division
        row.level = target.level
        row.contest_type = target.contest_type
        row.title = song.title
        row.artist = song.artist
        row.remix = song.remix
        row.raw_text = song.raw
        row.source_path = song.path or None
        row.import_key = target.key(rename.index)
        row.match_key = match_key(song.title, song.artist)
        row.updated_at = now
    for index in target.result.added:
        song = target.songs[index]
        session.add(
            DjSongEntry(
                id=str(uuid.uuid4()),
                event_id=event_id,
                user_id=user_id,
                division=target.division,
                level=target.level,
                contest_type=target.contest_type,
                round=song.round,
                heat=song.heat,
                position=places[index],
                title=song.title,
                artist=song.artist,
                remix=song.remix,
                raw_text=song.raw,
                source_path=song.path or None,
                import_key=target.key(index),
                match_key=match_key(song.title, song.artist),
                created_at=now,
                updated_at=now,
            )
        )
    if target.result.removed:
        await session.execute(
            delete(DjSongEntry).where(DjSongEntry.id.in_(target.result.removed))
        )


async def _next_position(
    session: AsyncSession, event_id: str, user_id: str, division: str
) -> int:
    """The end of a division's list."""
    last = (
        await session.execute(
            select(func.max(DjSongEntry.position)).where(
                DjSongEntry.event_id == event_id,
                DjSongEntry.user_id == user_id,
                _division_key(division),
            )
        )
    ).scalar_one_or_none()
    return last + 1 if last is not None else 0


# ---------------------------------------------------------------------------
# Routes: one's own list
# ---------------------------------------------------------------------------


@router.post(
    "/{id}/dj-songs/parse",
    response_model=ParsedListResponse,
    summary="Read a song list exported or pasted from DJ software",
    description=(
        "Reads a VirtualDJ .m3u or .csv export, another .m3u, a CSV with title "
        "and artist columns, rows pasted from DJ software or plain "
        "'Title - Artist' lines into songs, and lists the lines it could not "
        "read. Saves nothing. Requires deejaytools.dj-songs.write on the event."
    ),
    responses={**AUTH, **BODY},
)
async def parse_dj_songs(
    id: EventId,
    _caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    body: ParseBody = Depends(zod_body(ParseBody)),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Parse a list without saving it."""
    await _require_event(session, id)
    if body.format is not None and body.format not in PLAYLIST_FORMATS:
        raise api_error(
            400,
            ErrorCode.VALIDATION_ERROR,
            f"format must be one of {', '.join(PLAYLIST_FORMATS)}",
        )
    parsed = parse_playlist(
        body.text,
        format=body.format,  # type: ignore[arg-type]
        filename=body.filename,
    )
    return success(
        {
            "format": parsed.format,
            "entries": [
                {
                    "line": e.line,
                    "raw": e.raw,
                    "title": e.title,
                    "artist": e.artist,
                    "remix": e.remix,
                    "path": e.path,
                }
                for e in parsed.entries
            ],
            "unreadable": [
                {"line": u.line, "text": u.text, "reason": u.reason}
                for u in parsed.unreadable
            ],
            "skipped": parsed.skipped,
            "notes": list(parsed.notes),
        }
    )


@router.get(
    "/{id}/dj-songs/mine",
    response_model=MySongListResponse,
    summary="The caller's song list at an event, with what may match",
    description=(
        "The caller's entries at the event, by division then position, each "
        "with the other people's entries at the event that may be the same "
        "song: only that entry's song text and the match level (exact, likely "
        "or possible), never whose it is or its division. own_matches are "
        "the caller's own other entries that may be the same song, with the "
        "division, round and heat of each. round_shared says whether someone "
        "else has songs for the same division and round, never who. Requires "
        "deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses=AUTH,
)
async def my_dj_songs(
    id: EventId,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """List the caller's songs at the event."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    try:
        return success_list(await _my_songs(session, id, owner))
    except SQLAlchemyError as exc:
        return _internal(f"dj_songs_mine_failed event={id}", exc)


@router.get(
    "/{id}/dj-songs/check",
    response_model=SongCheckResponse,
    summary="Whether a song is already on a list at the event",
    description=(
        "For the caller to know before planning a song; saves nothing. matches "
        "are other people's entries at the event that may be the song: only "
        "the entry's song text and the match level (exact, likely or "
        "possible), never whose it is or its division. own_matches are the "
        "caller's own, with the division, round and heat of each. Without an "
        "artist, a song with the same or nearly the same title is a possible "
        "match. Requires "
        "deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses={**AUTH, **BODY},
)
async def check_dj_song(
    id: EventId,
    request: Request,
    title: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=300),
        Query(description="Title."),
    ],
    artist: Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=300),
        Query(description="Artist; may be left out."),
    ] = "",
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Check one song against every list at the event."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    try:
        by_id = {row.id: row for row in await _event_entries(session, id)}
        found = [
            (by_id[entry_id], level)
            for entry_id, level in matches_of(
                title, artist, map(_match_entry, by_id.values())
            )
        ]
        return success(
            {
                "matches": [
                    _other_match(row, level)
                    for row, level in found
                    if row.user_id != owner
                ],
                "own_matches": [
                    _own_match(row, level)
                    for row, level in found
                    if row.user_id == owner
                ],
            }
        )
    except SQLAlchemyError as exc:
        return _internal(f"dj_song_check_failed event={id}", exc)


@router.get(
    "/{id}/dj-songs/round-shared",
    response_model=RoundSharedResponse,
    summary="Whether someone else has songs for a division and round",
    description=(
        "For the caller to know before adding songs there: whether anyone else "
        "at the event has songs for the division (compared ignoring case) and "
        "round, never who or which. Without round, songs with no round. "
        "Requires deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses={**AUTH, **BODY},
)
async def dj_songs_round_shared(
    id: EventId,
    request: Request,
    division: Annotated[
        str, Query(min_length=1, max_length=200, description="Division.")
    ],
    round: Annotated[
        Round | None, Query(description="Round; absent for songs with none.")
    ] = None,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Whether someone else has songs for a round."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    try:
        others = await _rounds_of_others(session, id, owner)
        return success({"shared": _round_key(division.strip(), round) in others})
    except SQLAlchemyError as exc:
        return _internal(f"dj_songs_round_shared_failed event={id}", exc)


@router.post(
    "/{id}/dj-songs/import/preview",
    response_model=ImportPlanResponse,
    response_model_by_alias=True,
    summary="Preview importing the caller's songs",
    description=(
        "What PUT .../dj-songs/import would do with the same body, changing "
        "nothing: the caller's entries for each round of a division the import "
        "names kept, given another round or heat, renamed (the same file, or a likely match "
        "on title and artist), added and removed, and the fingerprint to send with the import. shared_rounds are the rounds "
        "its songs go to that someone else also has songs for, never who: "
        "they do not stop the import. Requires "
        "deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses={**AUTH, **BODY},
)
async def preview_dj_songs_import(
    id: EventId,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    body: ImportBody = Depends(zod_body(ImportBody)),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Preview an import."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    try:
        lists = await _plan_import(session, id, owner, body)
        others = await _rounds_of_others(session, id, owner)
        moved: list[dict[str, Any]] = []
        renamed: list[dict[str, Any]] = []
        added: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        for target in lists:
            ambiguous = set(target.result.ambiguous)
            for stored_id, index in target.kept:
                row = target.rows[stored_id]
                if target.moves(stored_id, index):
                    moved.append(
                        {
                            "id": stored_id,
                            "from_round": row.round,
                            "from_heat": row.heat,
                            **_plan_song(row, target.division, target.slot(row, index)),
                        }
                    )
            for r in target.renamed:
                row = target.rows[r.stored_id]
                renamed.append(
                    {
                        "id": r.stored_id,
                        "position": target.positions[r.index],
                        "from": _plan_song(row, row.division, (row.round, row.heat)),
                        "to": _plan_song(
                            target.songs[r.index],
                            target.division,
                            target.slot(row, r.index),
                        ),
                        "ambiguous": r.stored_id in ambiguous,
                    }
                )
            for index in target.result.added:
                song = target.songs[index]
                added.append(
                    {
                        "position": target.positions[index],
                        **_plan_song(song, target.division, (song.round, song.heat)),
                    }
                )
            for stored_id in target.result.removed:
                row = target.rows[stored_id]
                removed.append(
                    {
                        "id": stored_id,
                        **_plan_song(row, row.division, (row.round, row.heat)),
                    }
                )
        return success(
            {
                "fingerprint": _import_fingerprint(lists),
                "counts": _import_counts(lists),
                "moved": moved,
                "renamed": renamed,
                "added": added,
                "removed": removed,
                "shared_rounds": [
                    {"division": target.division, "round": round_}
                    for target in lists
                    for round_ in target.rounds()
                    if _round_key(target.division, round_) in others
                ],
            }
        )
    except SQLAlchemyError as exc:
        return _internal(f"dj_songs_preview_failed event={id}", exc)


@router.put(
    "/{id}/dj-songs/import",
    response_model=MySongListResponse,
    summary="Import the caller's songs",
    description=(
        "Each song names the division, round and heat it is for (or takes the "
        "import's division). Replaces the caller's list for each round of a "
        "division named, and leaves the division's other rounds alone; songs "
        "with no round are a group of their own, but one that is also in the "
        "import for a round is given that round. When a song leaves its round "
        "out, its division's whole list is replaced. As the preview plans it: kept entries keep their hand edits, renamed "
        "ones take the imported name, the rest are added or removed. Only the "
        "caller's own entries for those rounds are touched. With the "
        "preview's fingerprint, a list changed since is refused (409); split "
        "turns proposed renames into a remove and an add. Answers the "
        "caller's whole list at the event, as GET .../dj-songs/mine. Requires "
        "deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses={
        **AUTH,
        **BODY,
        409: {"model": ErrorResponse, "description": "List changed since the preview."},
    },
)
async def import_dj_songs(
    id: EventId,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    body: ImportBody = Depends(zod_body(ImportBody)),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Import the caller's songs."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    now = now_ms()
    try:
        lists = await _plan_import(session, id, owner, body)
        if body.fingerprint and body.fingerprint != _import_fingerprint(lists):
            raise conflict(STALE_PLAN_MESSAGE)
        counts = _import_counts(lists)
        for target in lists:
            await _apply_list(session, id, owner, target, now)
        change_feed.record(
            session,
            "dj_song_entries",
            change_feed.SUMMARY,
            {
                "event_id": id,
                "kind": "import",
                "division": ", ".join(target.division for target in lists),
                **counts,
                **({"for_user_id": owner} if owner != caller.user_id else {}),
            },
            covers=["dj_song_entries"],
        )
        await session.commit()
        return success_list(await _my_songs(session, id, owner))
    except SQLAlchemyError as exc:
        await session.rollback()
        return _internal(f"dj_songs_import_failed event={id} user={owner}", exc)


@router.post(
    "/{id}/dj-songs",
    status_code=201,
    response_model=MySongResponse,
    summary="Add one song to the caller's list by hand",
    description=(
        "Adds a song at the end of the caller's list for the division. "
        "Requires deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses={**AUTH, **BODY},
)
async def add_dj_song(
    id: EventId,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    body: AddBody = Depends(zod_body(AddBody)),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Add a song by hand."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    now = now_ms()
    try:
        row = DjSongEntry(
            id=str(uuid.uuid4()),
            event_id=id,
            user_id=owner,
            division=body.division,
            level=_blank_to_none(body.level),
            contest_type=_blank_to_none(body.contest_type),
            round=body.round,
            heat=body.heat,
            position=await _next_position(session, id, owner, body.division),
            title=body.title,
            artist=body.artist,
            remix=body.remix,
            raw_text="",
            source_path=None,
            import_key=import_key(body.title, body.artist, None),
            match_key=match_key(body.title, body.artist),
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.commit()
        mine = await _my_songs(session, id, owner)
        return success(next(song for song in mine if song["id"] == row.id))
    except SQLAlchemyError as exc:
        await session.rollback()
        return _internal(f"dj_song_add_failed event={id}", exc)


@router.patch(
    "/{id}/dj-songs/{entry_id}",
    response_model=MySongResponse,
    summary="Edit one of the caller's songs",
    description=(
        "Changes the fields sent; the rest stay. An empty level or contest "
        "type, or a null round or heat, clears it; another division puts it at the "
        "end of that list. Only the song's owner may change it (403 for "
        "anyone else's). Its identity across re-imports is unchanged, so a "
        "hand edit survives importing the list again. Requires "
        "deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses={**AUTH, **BODY},
)
async def patch_dj_song(
    id: EventId,
    entry_id: EntryId,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    body: PatchBody = Depends(zod_body(PatchBody)),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Edit one of the caller's songs."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    row = await _own_entry(session, id, entry_id, owner)
    sent = body.model_fields_set
    try:
        if "division" in sent and body.division is not None:
            if body.division.casefold() != row.division.casefold():
                row.position = await _next_position(session, id, owner, body.division)
            row.division = body.division
        if "level" in sent:
            row.level = _blank_to_none(body.level)
        if "contest_type" in sent:
            row.contest_type = _blank_to_none(body.contest_type)
        if "round" in sent:
            row.round = body.round
        if "heat" in sent:
            row.heat = body.heat
        if "title" in sent and body.title is not None:
            row.title = body.title
        if "artist" in sent and body.artist is not None:
            row.artist = body.artist
        if "remix" in sent and body.remix is not None:
            row.remix = body.remix
        row.match_key = match_key(row.title, row.artist)
        row.updated_at = now_ms()
        await session.commit()
        mine = await _my_songs(session, id, owner)
        return success(next(song for song in mine if song["id"] == row.id))
    except SQLAlchemyError as exc:
        await session.rollback()
        return _internal(f"dj_song_patch_failed entry={entry_id}", exc)


@router.delete(
    "/{id}/dj-songs/{entry_id}",
    response_model=DeletedResponse,
    summary="Remove one of the caller's songs",
    description=(
        "Only the song's owner may remove it (403 for anyone else's). "
        "Requires deejaytools.dj-songs.write on the event." + ON_BEHALF
    ),
    responses=AUTH,
)
async def delete_dj_song(
    id: EventId,
    entry_id: EntryId,
    request: Request,
    caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.write", THIS_EVENT)
    ),
    on_behalf_of_user_id: OnBehalfOf = None,
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Remove one of the caller's songs."""
    await _require_event(session, id)
    owner = await _list_owner(session, request, caller, id, on_behalf_of_user_id)
    row = await _own_entry(session, id, entry_id, owner)
    try:
        await session.delete(row)
        await session.commit()
        return success({"deleted": True})
    except SQLAlchemyError as exc:
        await session.rollback()
        return _internal(f"dj_song_delete_failed entry={entry_id}", exc)


# ---------------------------------------------------------------------------
# Routes: every list, for the event's managers
# ---------------------------------------------------------------------------


@router.get(
    "/{id}/dj-songs",
    response_model=EventSongsResponse,
    summary="Every DJ's song list at an event, and the matches across them",
    description=(
        "Every entry at the event, with whose list it is on, by person, "
        "division and position, and every pair of entries by different "
        "people that may be the same song (exact, likely or possible), "
        "strongest first. own_matches are the pairs on one person's own "
        "lists. Matching is across the whole event. Requires "
        "deejaytools.dj-songs.read on the event: its event managers and "
        "admins."
    ),
    responses=AUTH,
)
async def event_dj_songs(
    id: EventId,
    _caller: Caller = Depends(
        require_event_scope("deejaytools.dj-songs.read", THIS_EVENT)
    ),
    session: AsyncSession = Depends(get_db_session),
) -> Any:
    """Every list at the event."""
    await _require_event(session, id)
    try:
        rows = await _event_entries(session, id)
        user_ids = sorted({row.user_id for row in rows})
        names: dict[str, str] = {}
        if user_ids:
            for user in (
                (await session.execute(select(User).where(User.id.in_(user_ids))))
                .scalars()
                .all()
            ):
                full = " ".join(p for p in (user.first_name, user.last_name) if p)
                names[user.id] = (user.display_name or "").strip() or full or "Unnamed"
        entries = [
            {
                "id": row.id,
                "dj": {"id": row.user_id, "name": names.get(row.user_id, "Unnamed")},
                "division": row.division,
                "level": row.level,
                "contest_type": row.contest_type,
                "round": row.round,
                "heat": row.heat,
                "position": row.position,
                "title": row.title,
                "artist": row.artist,
                "remix": row.remix,
                "updated_at": row.updated_at,
            }
            for row in rows
        ]
        compared = [_match_entry(row) for row in rows]
        matches, own_matches = (
            [
                {"level": m.level.value, "a": m.a, "b": m.b}
                for m in find_matches(compared, own=own)
            ]
            for own in (False, True)
        )
        return success(
            {"entries": entries, "matches": matches, "own_matches": own_matches}
        )
    except SQLAlchemyError as exc:
        return _internal(f"dj_songs_event_failed event={id}", exc)
