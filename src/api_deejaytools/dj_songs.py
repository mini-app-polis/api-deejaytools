"""DJ song lists (ADR-0016): keys, the re-import rename rule, and matching.

Every DJ (and event manager) at an event keeps a list of the songs they plan
to play, by division, for coordinating with the event's other DJs. This
module holds what the routes (``routers/dj_songs.py``) share and is pure: no
database or HTTP code.

- :func:`import_key`: an entry's identity across re-imports. The song file's
  path when the list carried one (it stays the same when a DJ retitles the
  song in their software), else the normalized title and artist as imported.
- :func:`rename_score`: the re-import rename rule for the reconcile engine
  (:mod:`.reconcile`): the same file, or a likely match on title and artist.
- :func:`find_matches`: every pair of entries by different people at an
  event (or, with ``own``, by the same person) that look like the same song, with how sure the match is
  (:func:`mini_app_polis.music.match_level`). Matching is across the whole
  event for now; :data:`MATCH_SCOPE` is the one place that changes when it
  is limited to the same level or contest type.
- :func:`matches_of`: the entries that look like one song, to check it before
  it is on anyone's list.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from mini_app_polis.music import MatchLevel, match_key, match_level
from mini_app_polis.music.matching import fold

#: What two entries must share to be compared: only the event, for now.
MatchScope = Literal["event", "level", "contest_type"]
MATCH_SCOPE: MatchScope = "event"

#: Rename scores: the same file is surest, then an exact, then a likely match.
SAME_FILE_SCORE = 10.0
EXACT_SCORE = 3.0
LIKELY_SCORE = 2.0

#: Title words shorter than this do not put two entries in the same block
#: for fuzzy comparison ("a", "of", "me").
_MIN_BLOCK_WORD = 3

#: A title word shared by more entries than this ("love", "you") says too
#: little to compare them all: such a block is skipped. Exact keys are
#: always compared.
_MAX_WORD_BLOCK = 150


def _path_key(path: str) -> str:
    return " ".join(path.strip().replace("\\", "/").casefold().split())


def import_key(title: str, artist: str, path: str | None) -> str:
    """An entry's identity across re-imports of its list."""
    if path and path.strip():
        return f"path:{_path_key(path)}"
    return f"song:{match_key(title, artist)}"


@dataclass(frozen=True)
class SongRef:
    """What the rename rule and matching need of an entry."""

    title: str
    artist: str
    path: str | None = None


def rename_score(stored: SongRef, incoming: SongRef) -> float | None:
    """How surely ``incoming`` is ``stored`` renamed; None when it is not."""
    if (
        stored.path
        and incoming.path
        and _path_key(stored.path) == _path_key(incoming.path)
    ):
        return SAME_FILE_SCORE
    level = match_level(
        (stored.title, stored.artist), (incoming.title, incoming.artist)
    )
    if level is MatchLevel.EXACT:
        return EXACT_SCORE
    if level is MatchLevel.LIKELY:
        return LIKELY_SCORE
    return None


#: Match levels, strongest first.
_STRENGTH = {MatchLevel.EXACT: 0, MatchLevel.LIKELY: 1, MatchLevel.POSSIBLE: 2}


@dataclass(frozen=True)
class MatchEntry:
    """An entry as matching sees it."""

    id: str
    user_id: str
    title: str
    artist: str
    level: str | None = None
    contest_type: str | None = None


@dataclass(frozen=True)
class Match:
    """Two entries that look like the same song."""

    a: str
    b: str
    level: MatchLevel


def _scope_key(entry: MatchEntry, scope: MatchScope) -> str:
    if scope == "level":
        return fold(entry.level or "")
    if scope == "contest_type":
        return fold(entry.contest_type or "")
    return ""


def _block_words(title: str) -> set[str]:
    return {word for word in fold(title).split() if len(word) >= _MIN_BLOCK_WORD}


def find_matches(
    entries: Sequence[MatchEntry],
    *,
    scope: MatchScope = MATCH_SCOPE,
    own: bool = False,
) -> list[Match]:
    """Every pair of entries by different people that may be the same song,
    strongest first. With ``own``, every pair by the same person instead: a
    song they planned twice.

    Only pairs that share an exact key, or a title word few entries have, are
    compared, so an event's few thousand entries are not compared every one
    with every one.
    """
    by_scope: dict[str, list[MatchEntry]] = defaultdict(list)
    for entry in entries:
        by_scope[_scope_key(entry, scope)].append(entry)

    found: dict[tuple[str, str], MatchLevel] = {}
    for group in by_scope.values():
        blocks: dict[str, list[int]] = defaultdict(list)
        for index, entry in enumerate(group):
            blocks[f"key:{match_key(entry.title, entry.artist)}"].append(index)
            for word in _block_words(entry.title):
                blocks[f"word:{word}"].append(index)
        compared: set[tuple[int, int]] = set()
        for name, members in blocks.items():
            if name.startswith("word:") and len(members) > _MAX_WORD_BLOCK:
                continue
            for i, j in itertools.combinations(members, 2):
                pair = (i, j) if i < j else (j, i)
                if pair in compared:
                    continue
                compared.add(pair)
                a, b = group[pair[0]], group[pair[1]]
                if (a.user_id == b.user_id) != own:
                    continue
                level = match_level((a.title, a.artist), (b.title, b.artist))
                if level is MatchLevel.NONE:
                    continue
                ids = (a.id, b.id) if a.id < b.id else (b.id, a.id)
                found[ids] = level
    return sorted(
        (Match(a, b, level) for (a, b), level in found.items()),
        key=lambda m: (_STRENGTH[m.level], m.a, m.b),
    )


def matches_of(
    title: str, artist: str, entries: Iterable[MatchEntry]
) -> list[tuple[str, MatchLevel]]:
    """The entries that may be the song ``title`` by ``artist``, strongest
    first: each one's id and the level. Without an artist, a song with the same
    or nearly the same title is a possible match, whoever it is by."""
    found: list[tuple[str, MatchLevel]] = []
    for entry in entries:
        any_artist = bool(entry.artist) and not artist
        level = match_level(
            (title, entry.artist if any_artist else artist),
            (entry.title, entry.artist),
        )
        if level is not MatchLevel.NONE:
            found.append((entry.id, MatchLevel.POSSIBLE if any_artist else level))
    return sorted(found, key=lambda match: _STRENGTH[match[1]])


def matches_by_entry(
    matches: Iterable[Match],
) -> dict[str, list[tuple[str, MatchLevel]]]:
    """Each entry's matches: the other entry's id and the level."""
    out: dict[str, list[tuple[str, MatchLevel]]] = defaultdict(list)
    for match in matches:
        out[match.a].append((match.b, match.level))
        out[match.b].append((match.a, match.level))
    return out


def song_text(title: str, artist: str, remix: str = "") -> str:
    """An entry as one line of text: ``Title (Remix) - Artist``."""
    text = f"{title} ({remix})" if remix else title
    return f"{text} - {artist}" if artist else text
