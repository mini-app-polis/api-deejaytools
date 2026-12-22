"""Small domain rules shared across routes.

Each is a single definition here; do not reimplement them locally.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from .zod_coerce import js_trim

# Source of truth for division order and grouping; DIVISIONS is its flat
# order.
DIVISION_GROUPS: tuple[tuple[str, ...], ...] = (
    ("Classic", "Showcase", "Rising Star Classic", "Rising Star Showcase"),
    ("ProAm LeaderAm", "ProAm FollowerAm", "NextGen"),
    ("Sophisticated", "Masters", "Juniors", "Young Adult"),
    ("Exhibition",),
    ("Carolina Shag Divisions",),
    ("Teams", "Cabaret"),
    ("Other",),
)
DIVISIONS: tuple[str, ...] = tuple(d for group in DIVISION_GROUPS for d in group)

# Every event offers Other, last; choosing it means typing the division
# (ADR-0018). An event chooses its divisions from the rest of the list.
OTHER_DIVISION = "Other"
CHOOSABLE_DIVISIONS: tuple[str, ...] = tuple(
    d for d in DIVISIONS if d != OTHER_DIVISION
)
OTHER_DIVISION_MAX_LENGTH = 100


def division_label(division: str | None, other_division: str | None) -> str:
    """What a division reads as: the typed division for Other, when there is
    one, else the division itself, trimmed."""
    name = js_trim(division or "")
    if name == OTHER_DIVISION:
        return js_trim(other_division or "") or name
    return name


DEFAULT_TIMEZONE = "America/Chicago"

# Seasons roll over on October 1: October to December belong to the next
# calendar year's season (ADR-0011; the web app applies the same rule).
SEASON_ROLLOVER_MONTH = 10


def song_entity_key(
    user_id: str, partner_id: str | None, managed_partnership_id: str | None
) -> str:
    """The competing entity a song belongs to: managed partnership, else
    partner, else the user alone."""
    if managed_partnership_id:
        return f"mp:{managed_partnership_id}"
    if partner_id:
        return f"pt:{partner_id}"
    return f"us:{user_id}"


def full_name(*parts: str | None) -> str:
    """Join name parts, skipping empty ones, as ``[a, b].filter(Boolean).join(" ")``."""
    return js_trim(" ".join(p for p in parts if p))


def event_dates(start_date: str, end_date: str) -> str:
    """An event's dates as people read them: "Nov 26–29, 2026", "Jan 5, 2027",
    "Aug 24 – Oct 2, 2026" or "Dec 30, 2026 – Jan 2, 2027", as the web app
    shows them. As stored when either is malformed."""
    try:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except ValueError:
        return start_date if start_date == end_date else f"{start_date} – {end_date}"
    first = f"{calendar.month_abbr[start.month]} {start.day}"
    last = f"{calendar.month_abbr[end.month]} {end.day}, {end.year}"
    if start == end:
        return last
    if start.year != end.year:
        return f"{first}, {start.year} – {last}"
    if start.month != end.month:
        return f"{first} – {last}"
    return f"{first}–{end.day}, {end.year}"


def is_follower_am_division(division: str | None) -> bool:
    """Divisions ordered amateur-first because the follower is the amateur."""
    return js_trim(division or "") == "ProAm FollowerAm"


def entity_name_pair(
    *,
    owner_name: str,
    partner_name: str | None = None,
    partner_kind: str | None = None,
    partner_role: str | None = None,
    managed_leader: str | None = None,
    managed_follower: str | None = None,
    division: str | None = None,
) -> tuple[str, str | None]:
    """(first, second) names of a song's competing entity.

    A managed partnership is its leader and follower; a placeholder partner
    (team, solo, other) is just its own name; a real partner is ordered leader
    then follower by ``partner_role``. ProAm divisions read amateur then pro:
    LeaderAm already is, FollowerAm swaps.
    """
    first: str
    second: str | None
    if managed_leader is not None:
        first, second = managed_leader, managed_follower or None
    elif not partner_name:
        first, second = owner_name, None
    elif partner_kind and partner_kind != "partner":
        first, second = partner_name, None
    elif partner_role == "leader":
        first, second = partner_name, owner_name or None
    else:
        first, second = owner_name, partner_name
    if second is not None and is_follower_am_division(division):
        return second, first
    return first, second


def entity_display(first: str, second: str | None) -> str:
    """``first & second``, or ``first`` alone."""
    return f"{first} & {second}" if second else first


def season_year_for(year: int, month: int) -> str:
    """The season a calendar month belongs to (ADR-0011)."""
    return str(year + 1 if month >= SEASON_ROLLOVER_MONTH else year)


def season_year_from_date_string(date_str: str) -> str:
    """Season year for a YYYY-MM-DD string, read from its fields (no timezone)."""
    year_str, _, rest = date_str.partition("-")
    month_str = rest.partition("-")[0]
    try:
        year, month = int(year_str), int(month_str)
    except ValueError as exc:
        raise ValueError(f"Invalid date string for season year: {date_str}") from exc
    return season_year_for(year, month)


# Names zoneinfo can list that Intl (ICU) refuses: system files, not zones.
_NOT_ZONES = frozenset({"factory", "localtime", "posixrules"})
_NOT_ZONE_PREFIXES = ("posix/", "right/")

# Intl's UTC offset zones: +HH, +HHMM or +HH:MM, hours 00-23.
_OFFSET = re.compile(r"([+-])([01][0-9]|2[0-3])(?::?([0-5][0-9]))?")


@lru_cache(maxsize=1)
def _zone_names() -> dict[str, str]:
    names = {
        name.lower(): name
        for name in available_timezones()
        if name.lower() not in _NOT_ZONES and not name.startswith(_NOT_ZONE_PREFIXES)
    }
    names.setdefault("utc", "UTC")
    return names


def _offset(name: str) -> timezone | None:
    match = _OFFSET.fullmatch(name)
    if match is None:
        return None
    sign, hours, minutes = match.groups()
    delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
    return timezone(-delta if sign == "-" else delta)


def canonical_timezone(name: str) -> str | None:
    """The IANA name for ``name``, matched case-insensitively as Intl matches
    it, the offset itself for an offset zone (``+05:00``, ``-0330``), or None
    if Intl would refuse it."""
    if _offset(name) is not None:
        return name
    return _zone_names().get(name.lower())


def _zone(name: str) -> tzinfo:
    offset = _offset(name)
    if offset is not None:
        return offset
    canonical = canonical_timezone(name)
    if canonical is None:
        raise ValueError(f"unknown timezone {name!r}")
    return ZoneInfo(canonical)


def today_in_zone(timezone: str) -> str:
    """Today's date in ``timezone`` as YYYY-MM-DD; UTC if the zone is unusable."""
    try:
        return datetime.now(_zone(timezone)).strftime("%Y-%m-%d")
    except ValueError:
        return datetime.now(UTC).strftime("%Y-%m-%d")


def ms_to_date_in_zone(ms: float, timezone: str) -> str:
    """Epoch milliseconds as YYYY-MM-DD in ``timezone``; UTC if the zone is unusable."""
    zone: tzinfo
    try:
        zone = _zone(timezone)
    except ValueError:
        zone = UTC
    return datetime.fromtimestamp(ms / 1000, zone).strftime("%Y-%m-%d")


# ICU root collation order, as JavaScript's localeCompare applies it under
# Node 22: the ASCII punctuation and symbols, and the combining accents.
_ICU_PUNCTUATION = " _-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$"
_PUNCTUATION_RANK = {c: i for i, c in enumerate(_ICU_PUNCTUATION)}
_ICU_ACCENTS = (
    "34f,332,313,343,314,301,341,300,340,306,302,30c,30a,342,308,344,30b,303,"
    "307,338,327,328,304,30d,30e,312,315,31a,33d,33e,33f,346,34a,34b,34c,350,"
    "351,352,357,35b,35d,35e,316,317,318,319,31c,31d,31e,31f,320,329,32a,32b,"
    "32c,32f,333,33a,33b,33c,347,348,349,34d,34e,353,354,355,356,359,35a,35c,"
    "35f,362,336,337,335,305,309,30f,310,311,31b,321,322,323,324,325,326,32d,"
    "32e,330,331,334,339,345,358,360,361,363,368,369,364,36a,365,36b,366,36c,"
    "36d,367,36e,36f"
)
_ACCENT_RANK = {chr(int(h, 16)): i for i, h in enumerate(_ICU_ACCENTS.split(","))}


def _primary(char: str) -> tuple[int, int, str]:
    # Whitespace, punctuation and symbols, then digits, then letters (and
    # anything else); punctuation in ICU's order, the rest by code point.
    category = unicodedata.category(char)
    if category[0] in "ZPSC":
        return 0, _PUNCTUATION_RANK.get(char, len(_ICU_PUNCTUATION)), char
    if category == "Nd":
        return 1, 0, char
    return 2, 0, char


def locale_key(
    text: str,
) -> tuple[
    tuple[tuple[int, int, str], ...], tuple[tuple[int, ...], ...], tuple[int, ...]
]:
    """Sort key approximating JavaScript's default ``localeCompare`` (ICU root
    collation) in three levels: base letters (punctuation before digits
    before letters, case and accents ignored), then accents, then case with
    lowercase first."""
    primary: list[tuple[int, int, str]] = []
    secondary: list[tuple[int, ...]] = []
    tertiary: list[int] = []
    for char in text:
        decomposed = unicodedata.normalize("NFKD", char)
        base = "".join(c for c in decomposed if not unicodedata.combining(c))
        marks = "".join(c for c in decomposed if unicodedata.combining(c))
        for b in base.casefold():
            primary.append(_primary(b))
        secondary.append(tuple(_ACCENT_RANK.get(m, len(_ACCENT_RANK)) for m in marks))
        tertiary.append(1 if base != base.lower() else 0)
    return tuple(primary), tuple(secondary), tuple(tertiary)
