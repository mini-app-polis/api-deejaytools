"""The divisions an event runs (ADR-0018).

An event chooses its divisions from the shared list (``domain.DIVISION_GROUPS``)
and can add its own. One that has chosen none runs the whole shared list.
Every event offers Other, last, whatever it chose.

:func:`load_event_divisions` is the single definition of an event's divisions:
submissions, sessions, check-ins, the event's entry list and registration
matching all read it, never ``DIVISIONS`` directly for an event.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .domain import (
    CHOOSABLE_DIVISIONS,
    DIVISION_GROUPS,
    OTHER_DIVISION,
    OTHER_DIVISION_MAX_LENGTH,
)
from .errors import bad_request
from .models import (
    Checkin,
    EventDivision,
    EventSongSubmission,
    Run,
    Session,
    SessionDivision,
    Song,
)
from .zod_coerce import js_trim


@dataclass(frozen=True)
class EventDivisions:
    """An event's divisions, in display order.

    ``groups``: the chosen shared divisions in the shared list's groups, then
    the event's own in one group, then Other. ``divisions``: the same, flat.
    ``chosen``: whether the event chose its divisions; when false, ``shared``
    is the whole shared list and ``own`` is empty.
    """

    groups: tuple[tuple[str, ...], ...]
    divisions: tuple[str, ...]
    shared: tuple[str, ...]
    own: tuple[str, ...]
    chosen: bool

    def runs(self, division: str) -> bool:
        """Whether the event runs ``division``, exactly as spelled."""
        return division in self.divisions

    def position(self, division: str) -> int:
        """Display position; a division the event does not run sorts last."""
        name = js_trim(division)
        return (
            self.divisions.index(name)
            if name in self.divisions
            else len(self.divisions)
        )

    def as_wire(self) -> dict[str, object]:
        """The response body of ``GET /v1/events/{id}/divisions``."""
        return {
            "groups": [list(g) for g in self.groups],
            "divisions": list(self.divisions),
            "shared": list(self.shared),
            "own": list(self.own),
            "chosen": self.chosen,
        }


def build_event_divisions(shared: Iterable[str], own: Iterable[str]) -> EventDivisions:
    """The divisions an event runs, from what it chose. Nothing chosen: the
    whole shared list."""
    shared_set = {js_trim(d) for d in shared}
    own_list = tuple(js_trim(d) for d in own)
    chosen = bool(shared_set or own_list)
    if not chosen:
        shared_set = set(CHOOSABLE_DIVISIONS)
    groups: list[tuple[str, ...]] = []
    for group in DIVISION_GROUPS:
        kept = tuple(d for d in group if d in shared_set and d != OTHER_DIVISION)
        if kept:
            groups.append(kept)
    if own_list:
        groups.append(own_list)
    groups.append((OTHER_DIVISION,))
    flat = tuple(d for g in groups for d in g)
    return EventDivisions(
        groups=tuple(groups),
        divisions=flat,
        shared=tuple(d for d in CHOOSABLE_DIVISIONS if d in shared_set),
        own=own_list,
        chosen=chosen,
    )


SHARED_DIVISIONS = build_event_divisions((), ())
"""What an event that chose nothing runs."""


async def load_event_divisions(
    db: AsyncSession, event_id: str | None
) -> EventDivisions:
    """The divisions ``event_id`` runs; the shared list for no event."""
    if not event_id:
        return SHARED_DIVISIONS
    rows = (
        await db.execute(
            select(
                EventDivision.division_name,
                EventDivision.is_own,
                EventDivision.sort_order,
                EventDivision.created_at,
            ).where(EventDivision.event_id == event_id)
        )
    ).all()
    shared = [r.division_name for r in rows if not r.is_own]
    own = [
        r.division_name
        for r in sorted(
            (r for r in rows if r.is_own), key=lambda r: (r.sort_order, r.created_at)
        )
    ]
    return build_event_divisions(shared, own)


def not_run_message(division: str) -> str:
    """The 400 message for a division the event does not run."""
    return (
        f"This event doesn't run {division or 'that division'}. "
        "Choose one of its divisions."
    )


def typed_other_division(division: str | None, other: str | None) -> str | None:
    """The typed division to store with ``division``: required (trimmed, at
    most 100 characters) for Other, and dropped for any other division."""
    if js_trim(division or "") != OTHER_DIVISION:
        return None
    typed = js_trim(other or "")
    if not typed:
        raise bad_request("other_division is required when the division is Other")
    if len(typed) > OTHER_DIVISION_MAX_LENGTH:
        raise bad_request(
            f"other_division is at most {OTHER_DIVISION_MAX_LENGTH} characters"
        )
    if typed.casefold() == OTHER_DIVISION.casefold():
        raise bad_request("other_division must name the division")
    return typed


async def divisions_in_use(
    db: AsyncSession, event_id: str, names: Iterable[str]
) -> dict[str, list[str]]:
    """For each of ``names`` the event still uses, what uses it: its song
    submissions (by the division they count as), its sessions, and their
    check-ins and runs."""
    wanted = {js_trim(n) for n in names}
    if not wanted:
        return {}
    uses: dict[str, list[str]] = {}

    def note(name: str, what: str) -> None:
        if name in wanted and what not in uses.setdefault(name, []):
            uses[name].append(what)

    effective = func.btrim(
        func.coalesce(EventSongSubmission.division, Song.division, "")
    )
    for (name,) in (
        await db.execute(
            select(effective)
            .select_from(EventSongSubmission)
            .join(Song, Song.id == EventSongSubmission.song_id)
            .where(EventSongSubmission.event_id == event_id)
            .distinct()
        )
    ).all():
        note(name, "song submissions")

    session_ids = select(Session.id).where(Session.event_id == event_id)
    for (name,) in (
        await db.execute(
            select(SessionDivision.division_name)
            .where(SessionDivision.session_id.in_(session_ids))
            .distinct()
        )
    ).all():
        note(name, "sessions")
    for (name,) in (
        await db.execute(
            select(Checkin.division_name)
            .where(Checkin.session_id.in_(session_ids))
            .distinct()
        )
    ).all():
        note(name, "check-ins")
    for (name,) in (
        await db.execute(
            select(Run.division_name)
            .where(
                or_(
                    Run.event_id == event_id,
                    and_(Run.event_id.is_(None), Run.session_id.in_(session_ids)),
                )
            )
            .distinct()
        )
    ).all():
        note(name, "runs")
    return {name: uses[name] for name in sorted(uses)}
