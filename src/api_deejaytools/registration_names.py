"""How two written dancer names compare, and when a re-imported registration
entry is an entry already on the list with its names corrected.

:func:`name_closeness` is the web app's ``nameCloseness``
(``src/lib/eventRegistrations.ts``), so the API and the app agree on what a
"close" name is: ``exact`` apart from case, accents, punctuation and spacing;
``close`` when the names differ by a typo or a shortened first name.

:func:`registration_rename_score` is the registration import's rename rule
for the reconcile engine (:mod:`..reconcile`).

:func:`division_for_registration` is the web app's ``divisionForRegistration``
(same file): the deejaytools division a registration's division name stands
for, so an add-only import can tell two names for one division apart from
two divisions.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Literal

NameCloseness = Literal["exact", "close", "none"]

_NOT_LETTER_OR_DIGIT = re.compile(r"[^\w]+|_+")

#: Score for each name compared: an exact name counts more than a close one.
EXACT_SCORE = 2
CLOSE_SCORE = 1


def plain(text: str | None) -> str:
    """Lower case, accents removed, every run of other characters one space."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(_NOT_LETTER_OR_DIGIT.sub(" ", bare.lower()).split())


#: Keyword rules, most specific first: the first that matches names the
#: division. Mirrors ``DIVISION_RULES`` in the web app.
DIVISION_RULES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), division)
    for pattern, division in (
        (r"\bpro ?am\b.*\bleader\b", "ProAm LeaderAm"),
        (r"\bpro ?am\b.*\bfollow", "ProAm FollowerAm"),
        (r"\b(rising star|rst)\b.*\bshowcase\b", "Rising Star Showcase"),
        (r"\b(rising star|rst)\b", "Rising Star Classic"),
        (r"\b(novint|novice|intermediate|next ?gen)\b", "NextGen"),
        (r"\bsophisticated\b", "Sophisticated"),
        (r"\bmasters?\b", "Masters"),
        (r"\byoung adults?\b", "Young Adult"),
        (r"\bjuniors?\b", "Juniors"),
        (r"\bshag\b", "Carolina Shag Divisions"),
        (r"\bteams?\b", "Teams"),
        (r"\bcabaret\b", "Cabaret"),
        (r"\bexhibition\b", "Exhibition"),
        (r"\bshowcase\b", "Showcase"),
        (r"\bclassic\b", "Classic"),
    )
)


def division_for_registration(name: str, divisions: Sequence[str]) -> str | None:
    """The division of ``divisions`` that registration division ``name``
    stands for, or None when none is recognised."""
    key = plain(name)
    for division in divisions:
        if plain(division) == key:
            return division
    for pattern, division in DIVISION_RULES:
        if pattern.search(key):
            return division if division in divisions else None
    return None


def _edit_distance(a: str, b: str) -> int:
    """Optimal string alignment distance: a swap of neighbours is one edit."""
    if a == b:
        return 0
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def _similar(a: str, b: str) -> bool:
    """Close enough to be the same word: a typo allowed in longer words."""
    if a == b:
        return True
    longest = max(len(a), len(b))
    if longest < 4:
        return False
    return _edit_distance(a, b) <= (2 if longest >= 7 else 1)


def _almost_same_name(pa: str, pb: str) -> bool:
    ta = pa.split(" ")
    tb = pb.split(" ")
    if len(ta) >= 2 and len(tb) >= 2:
        first_a, first_b = ta[0], tb[0]
        first_ok = _similar(first_a, first_b) or (
            min(len(first_a), len(first_b)) >= 3
            and (first_a.startswith(first_b) or first_b.startswith(first_a))
        )
        return first_ok and _similar("".join(ta[1:]), "".join(tb[1:]))
    return _similar(pa.replace(" ", ""), pb.replace(" ", ""))


def name_closeness(a: str | None, b: str | None) -> NameCloseness:
    """``exact``, ``close`` or ``none``: see the module docstring."""
    pa = plain(a)
    pb = plain(b)
    if not pa or not pb:
        return "none"
    if pa == pb or pa.replace(" ", "") == pb.replace(" ", ""):
        return "exact"
    return "close" if _almost_same_name(pa, pb) else "none"


def _pair_score(stored: list[str], incoming: list[str]) -> int | None:
    total = 0
    for a, b in zip(stored, incoming, strict=True):
        closeness = name_closeness(a, b)
        if closeness == "none":
            return None
        total += EXACT_SCORE if closeness == "exact" else CLOSE_SCORE
    return total


def registration_rename_score(
    stored: tuple[str, str, str | None],
    incoming: tuple[str, str, str | None],
) -> float | None:
    """How surely ``incoming`` is ``stored`` with its names corrected, each
    ``(division, dancer_1, dancer_2)``; None when it is not.

    The division must be the same (case, accents and spacing ignored), the
    entries must name the same number of dancers, and every name must be
    exact or close to one on the other side, in either order. Higher is
    surer: two exact names in swapped order score above one exact and one
    close.
    """
    division_a, *names_a = stored
    division_b, *names_b = incoming
    if plain(division_a) != plain(division_b):
        return None
    left = [name for name in names_a if name and plain(name)]
    right = [name for name in names_b if name and plain(name)]
    if not left or len(left) != len(right):
        return None
    scores = [_pair_score(left, right)]
    if len(right) == 2:
        scores.append(_pair_score(left, list(reversed(right))))
    best = max((score for score in scores if score is not None), default=None)
    return float(best) if best is not None else None
