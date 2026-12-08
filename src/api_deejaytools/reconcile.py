"""Reconciling an imported list with the one already stored.

An import here is always the whole list for its scope (an event's
registrations, one DJ's songs for a division): the person exports it again
after changing it in their own tool and sends it all. :func:`plan` works out
what that means for what is stored:

- **kept**: an incoming item whose key equals a stored item's key. The
  stored item keeps its id and everything attached to it. When a key repeats,
  stored items are matched to incoming ones in order, those the import says
  belong together (``prefer``) first.
- **renamed**: what is left on both sides, paired by the import's own rename
  rule (``rename_score``): a stored item that was edited in the person's
  tool rather than removed and added. It keeps its id and attachments and
  takes the new values. Each item is in at most one rename, the best-scoring
  pairs first. A rename whose stored or incoming item tied with another
  candidate is listed in :attr:`Plan.ambiguous`, for the person to confirm.
- **added** and **removed**: everything else.

The person sees the plan before it is applied, and may turn any rename into
a remove plus an add (``split``). The plan carries a :func:`fingerprint` of
the stored items it was made from; applying it after they changed is refused
(:func:`is_stale`), so a plan is never applied to a list it was not made for.

Pure: no database or HTTP code. Each import supplies its own key and rename
rule.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Generic, TypeVar

S = TypeVar("S")
I = TypeVar("I")  # noqa: E741 - the incoming item's type


@dataclass(frozen=True)
class Stored(Generic[S]):
    """A stored item: its id, its key, a version that changes whenever it is
    changed (``updated_at``), and the item itself for the rename rule."""

    id: str
    key: str
    version: str
    item: S


@dataclass(frozen=True)
class Incoming(Generic[I]):
    """An incoming item and its key. Its position is its index in the list."""

    key: str
    item: I


@dataclass(frozen=True)
class Rename:
    """A stored item (``stored_id``) taking the incoming item at ``index``."""

    stored_id: str
    index: int
    score: float


@dataclass
class Plan:
    """What applying an import would do. Indexes are positions in the
    incoming list; ids are stored items' ids."""

    kept: list[tuple[str, int]] = field(default_factory=list)
    renamed: list[Rename] = field(default_factory=list)
    added: list[int] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    """Stored ids of renames that tied with another candidate."""
    fingerprint: str = ""

    def counts(self) -> dict[str, int]:
        """How many of each kind: for the change feed and the preview."""
        return {
            "kept": len(self.kept),
            "renamed": len(self.renamed),
            "added": len(self.added),
            "removed": len(self.removed),
        }


def fingerprint(stored: Sequence[Stored[S]]) -> str:
    """A digest of the stored items a plan is made from: their ids, keys and
    versions, in order. Any change to the stored list changes it."""
    digest = hashlib.sha256()
    for item in stored:
        digest.update(f"{item.id}\x1f{item.key}\x1f{item.version}\x1e".encode())
    return digest.hexdigest()


def is_stale(plan_fingerprint: str, stored: Sequence[Stored[S]]) -> bool:
    """Whether the stored items changed since a plan with
    ``plan_fingerprint`` was made from them."""
    return plan_fingerprint != fingerprint(stored)


def plan(
    stored: Sequence[Stored[S]],
    incoming: Sequence[Incoming[I]],
    rename_score: Callable[[S, I], float | None],
    *,
    split: Collection[str] = (),
    prefer: Callable[[S, I], bool] | None = None,
) -> Plan:
    """The plan for replacing ``stored`` with ``incoming``.

    ``rename_score`` says how strongly a stored item and an incoming one are
    the same item renamed: a positive number, higher meaning surer, or None
    when they are not. ``split`` names stored ids whose rename the person
    turned into a remove plus an add; such an item is not paired again.
    ``prefer`` says which of several stored items with an incoming item's key
    is the one to keep for it; without one that it holds for, the first is.
    """
    result = Plan(fingerprint=fingerprint(stored))

    # Exact keys: the preferred pairs, then in order when a key repeats.
    by_key: dict[str, list[Stored[S]]] = defaultdict(list)
    for stored_item in stored:
        by_key[stored_item.key].append(stored_item)
    preferred: dict[int, str] = {}
    if prefer is not None:
        for index, incoming_item in enumerate(incoming):
            candidates = by_key.get(incoming_item.key, [])
            for place, stored_item in enumerate(candidates):
                if prefer(stored_item.item, incoming_item.item):
                    preferred[index] = candidates.pop(place).id
                    break
    unmatched_incoming: list[int] = []
    for index, incoming_item in enumerate(incoming):
        if index in preferred:
            result.kept.append((preferred[index], index))
        elif candidates := by_key.get(incoming_item.key, []):
            result.kept.append((candidates.pop(0).id, index))
        else:
            unmatched_incoming.append(index)
    kept_ids = {stored_id for stored_id, _ in result.kept}
    unmatched_stored = [entry for entry in stored if entry.id not in kept_ids]

    # Renames among what is left, best scores first.
    split_ids = set(split)
    pairs: list[tuple[float, int, int]] = []  # (score, stored position, incoming index)
    for position, candidate in enumerate(unmatched_stored):
        if candidate.id in split_ids:
            continue
        for index in unmatched_incoming:
            score = rename_score(candidate.item, incoming[index].item)
            if score is not None and score > 0:
                pairs.append((score, position, index))
    pairs.sort(key=lambda pair: (-pair[0], pair[1], pair[2]))
    taken_stored: set[int] = set()
    taken_incoming: set[int] = set()
    for score, position, index in pairs:
        if position in taken_stored or index in taken_incoming:
            continue
        taken_stored.add(position)
        taken_incoming.add(index)
        stored_id = unmatched_stored[position].id
        result.renamed.append(Rename(stored_id, index, score))
        tied = any(
            other_score == score
            and (other_position == position) != (other_index == index)
            for other_score, other_position, other_index in pairs
        )
        if tied:
            result.ambiguous.append(stored_id)
    result.renamed.sort(key=lambda rename: rename.index)

    result.added = [
        index for index in unmatched_incoming if index not in taken_incoming
    ]
    result.removed = [
        entry.id
        for position, entry in enumerate(unmatched_stored)
        if position not in taken_stored
    ]
    return result
