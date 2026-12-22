"""Domain rules and the zod-compatible validation types."""

from __future__ import annotations

from typing import ClassVar

import pytest
from pydantic import ValidationError

from api_deejaytools.domain import (
    DIVISIONS,
    canonical_timezone,
    entity_display,
    entity_name_pair,
    event_dates,
    ms_to_date_in_zone,
    season_year_from_date_string,
    song_entity_key,
)
from api_deejaytools.submissions import resolve_submission_filename
from api_deejaytools.validation import Email, JsInt, JsNumber, ZodModel


def test_divisions_flat_order() -> None:
    assert DIVISIONS[:3] == ("Classic", "Showcase", "Rising Star Classic")
    assert DIVISIONS[-1] == "Other"
    assert len(DIVISIONS) == 16


def test_novint_routines_is_nextgen_and_superstar_is_off_the_shared_list() -> None:
    assert "NextGen" in DIVISIONS
    assert DIVISIONS.index("NextGen") == DIVISIONS.index("ProAm FollowerAm") + 1
    assert "NovInt Routines" not in DIVISIONS
    assert "Superstar" not in DIVISIONS


@pytest.mark.parametrize(
    ("start", "end", "read"),
    [
        ("2026-06-15", "2026-06-15", "Jun 15, 2026"),
        ("2026-07-01", "2026-07-05", "Jul 1–5, 2026"),
        ("2026-08-24", "2026-10-02", "Aug 24 – Oct 2, 2026"),
        ("2026-12-30", "2027-01-02", "Dec 30, 2026 – Jan 2, 2027"),
        ("nope", "nope", "nope"),
        ("nope", "later", "nope – later"),
    ],
)
def test_event_dates_read_as_the_site_shows_them(
    start: str, end: str, read: str
) -> None:
    assert event_dates(start, end) == read


def test_song_entity_key_precedence() -> None:
    assert song_entity_key("u", "p", "m") == "mp:m"
    assert song_entity_key("u", "p", None) == "pt:p"
    assert song_entity_key("u", None, None) == "us:u"


def test_entity_name_pair() -> None:
    def label(**kw: object) -> str:
        return entity_display(*entity_name_pair(owner_name="Ada L", **kw))  # type: ignore[arg-type]

    assert label() == "Ada L"
    # Real partners read leader then follower, whichever side owns the song.
    assert label(partner_name="Bo F", partner_kind="partner") == "Ada L & Bo F"
    assert (
        label(partner_name="Lee L", partner_kind="partner", partner_role="leader")
        == "Lee L & Ada L"
    )
    # A team (or other placeholder) is its own name, never the owner's.
    assert label(partner_name="Jt Swing", partner_kind="team") == "Jt Swing"
    assert label(partner_name="Jt Swing", partner_kind="team", division="Teams") == (
        "Jt Swing"
    )
    # A managed partnership is its own couple, never the owner.
    assert label(managed_leader="Ma Lead", managed_follower="Mi Fol") == (
        "Ma Lead & Mi Fol"
    )
    assert label(managed_leader="Ma Lead", managed_follower="") == "Ma Lead"
    # ProAm reads am then pro.
    assert (
        label(partner_name="Pro F", partner_kind="partner", division="ProAm LeaderAm")
        == "Ada L & Pro F"
    )
    assert (
        label(
            partner_name="Pro L",
            partner_kind="partner",
            partner_role="leader",
            division="ProAm FollowerAm",
        )
        == "Ada L & Pro L"
    )
    assert (
        label(
            managed_leader="Pro L",
            managed_follower="Am F",
            division=" ProAm FollowerAm ",
        )
        == "Am F & Pro L"
    )


@pytest.mark.parametrize(
    ("date", "season"),
    [("2026-09-30", "2026"), ("2026-10-01", "2027"), ("2026-12-31", "2027")],
)
def test_season_year(date: str, season: str) -> None:
    assert season_year_from_date_string(date) == season


def test_timezones() -> None:
    assert canonical_timezone("america/chicago") == "America/Chicago"
    assert canonical_timezone("UTC") == "UTC"
    assert canonical_timezone("Mars/Olympus") is None
    # 2026-01-01T03:00Z is still Dec 31 in Chicago.
    assert ms_to_date_in_zone(1767236400000, "America/Chicago") == "2025-12-31"
    assert ms_to_date_in_zone(1767236400000, "bogus") == "2026-01-01"


class Body(ZodModel):
    _NULLABLE: ClassVar[frozenset[str]] = frozenset({"note"})

    email: Email
    count: JsInt | None = None
    at: JsNumber | None = None
    flag: bool | None = None
    note: str | None = None


def test_zod_model_behaviour() -> None:
    ok = Body.model_validate(
        {"email": "a@b.test", "count": 5.0, "at": 1.0, "note": None, "extra": 1}
    )
    assert (ok.count, ok.at, ok.note) == (5, 1, None)
    assert isinstance(ok.at, int)
    assert ok.model_fields_set == {"email", "count", "at", "note"}

    for bad in (
        {"email": "a@b.test", "count": "5"},  # no coercion
        {"email": "a@b.test", "count": 1.5},  # not an integer
        {"email": "a@b.test", "flag": "true"},  # no coercion
        {"email": "a@b.test", "count": None},  # optional is not nullable
        {"email": "not-an-email"},
        {"email": "a@localhost"},
    ):
        with pytest.raises(ValidationError):
            Body.model_validate(bad)


# --- submission filenames -------------------------------------------------------


@pytest.mark.parametrize(
    ("processed", "song_division", "division", "expected"),
    [
        # The submission's division replaces the song's in the name.
        (
            "Ada_Bob_Sophisticated_2027_Blue_v01.mp3",
            "Sophisticated",
            "Masters",
            "Ada_Bob_Masters_2027_Blue_v01.mp3",
        ),
        # Divisions are written as the upload writes them: alphanumerics only.
        (
            "Ada_Bob_Classic_2027_v02.mp3",
            "Classic",
            "ProAm LeaderAm",
            "Ada_Bob_ProAmLeaderAm_2027_v02.mp3",
        ),
        # A solo name, no extension.
        ("Ada_Classic_2027_v01", "Classic", "Masters", "Ada_Masters_2027_v01"),
        # Only the division segment, never the leading name.
        (
            "Classic_Bob_Classic_2027_v01.mp3",
            "Classic",
            "Masters",
            "Classic_Bob_Masters_2027_v01.mp3",
        ),
        # Same division, no override, or no segment to swap: unchanged.
        ("Ada_Classic_2027_v01.mp3", "Classic", "Classic", "Ada_Classic_2027_v01.mp3"),
        ("Ada_Classic_2027_v01.mp3", "Classic", None, "Ada_Classic_2027_v01.mp3"),
        ("Ada_2027_v01.mp3", None, "Masters", "Ada_2027_v01.mp3"),
        (
            "Ada_Showcase_2027_v01.mp3",
            "Classic",
            "Masters",
            "Ada_Showcase_2027_v01.mp3",
        ),
    ],
)
def test_submission_filename_names_the_entered_division(
    processed: str, song_division: str | None, division: str | None, expected: str
) -> None:
    assert (
        resolve_submission_filename(
            processed_filename=processed,
            original_filename="track.mp3",
            song_id="song_1",
            song_division=song_division,
            division=division,
        )
        == expected
    )


def test_submission_filename_falls_back_without_a_division_swap() -> None:
    # The original filename was never built from a division: kept as it is.
    assert (
        resolve_submission_filename(
            processed_filename=None,
            original_filename=" Classic_track.mp3 ",
            song_id="song_1",
            song_division="Classic",
            division="Masters",
        )
        == "Classic_track.mp3"
    )
    assert (
        resolve_submission_filename(
            processed_filename=" ",
            original_filename=None,
            song_id="song_1",
        )
        == "song_1"
    )


def test_only_who_submitted_every_holder_may_replace_the_slot() -> None:
    from api_deejaytools.submissions import SlotHolder, can_replace

    mine = SlotHolder("s1", "song1", "alice")
    also_mine = SlotHolder("s2", "song2", "alice")
    partners = SlotHolder("s3", "song3", "bob")
    assert can_replace([mine], "alice") is True
    assert can_replace([mine, also_mine], "alice") is True
    assert can_replace([mine, partners], "alice") is False
    assert can_replace([partners], "alice") is False
    assert can_replace([], "alice") is False
