"""Registration name closeness and the registration import's rename rule.

``name_closeness`` cases mirror the web app's ``nameCloseness`` tests
(src/lib/eventRegistrations.test.ts), so both sides agree.
"""

from __future__ import annotations

import pytest

from api_deejaytools.registration_names import (
    division_for_registration,
    name_closeness,
    plain,
    registration_rename_score,
)


@pytest.mark.parametrize(
    ("a", "b", "closeness"),
    [
        ("Ada Lovelace", "ada  lovelace", "exact"),
        ("José Núñez", "Jose Nunez", "exact"),
        ("Mary-Jo Smith", "Mary Jo Smith", "exact"),
        ("MaryJo Smith", "Mary Jo Smith", "exact"),
        ("Ada Lovelace", "Ada Lovelase", "close"),
        ("Christopher Lee", "Chris Lee", "close"),
        ("Ada Lovelace", "Adah Lovelace", "close"),
        ("Bob", "Bab", "none"),
        ("Robert", "Rboert", "close"),
        ("Ada Lovelace", "Grace Hopper", "none"),
        ("", "Ada", "none"),
        ("Ada Lovelace", "Ada Lovelaceeee", "none"),
    ],
)
def test_name_closeness(a: str, b: str, closeness: str) -> None:
    assert name_closeness(a, b) == closeness


def test_plain() -> None:
    assert plain("  Zoë_O'Neil!! ") == "zoe o neil"
    assert plain(None) == ""


def test_corrected_name_is_a_rename() -> None:
    assert (
        registration_rename_score(
            ("Classic", "Ada Lovelace", "Bob Jones"),
            ("classic", "Ada Lovelace", "Bob Jonnes"),
        )
        == 3.0
    )


def test_swapped_names_score_above_a_corrected_one() -> None:
    swapped = registration_rename_score(
        ("Classic", "Ada Lovelace", "Bob Jones"),
        ("Classic", "Bob Jones", "Ada Lovelace"),
    )
    corrected = registration_rename_score(
        ("Classic", "Ada Lovelace", "Bob Jones"),
        ("Classic", "Ada Lovelace", "Bob Jonnes"),
    )
    assert swapped == 4.0
    assert corrected is not None and swapped > corrected


def test_team_name_corrected() -> None:
    assert (
        registration_rename_score(
            ("Teams", "Future WOW", None), ("Teams", "Futur WOW", "")
        )
        == 1.0
    )


@pytest.mark.parametrize(
    ("stored", "incoming"),
    [
        # Another division is another entry.
        (
            ("Classic", "Ada Lovelace", "Bob Jones"),
            ("Showcase", "Ada Lovelace", "Bob Jones"),
        ),
        # A different partner.
        (
            ("Classic", "Ada Lovelace", "Bob Jones"),
            ("Classic", "Ada Lovelace", "Cy Dee"),
        ),
        # A couple and a single entry.
        (("Classic", "Ada Lovelace", "Bob Jones"), ("Classic", "Ada Lovelace", None)),
        (("Classic", "", None), ("Classic", "", None)),
    ],
)
def test_not_a_rename(
    stored: tuple[str, str, str | None], incoming: tuple[str, str, str | None]
) -> None:
    assert registration_rename_score(stored, incoming) is None


DIVISIONS = ("Rising Star Classic", "NextGen", "ProAm LeaderAm", "Classic", "Other")


@pytest.mark.parametrize(
    ("name", "division"),
    [
        ("NextGen", "NextGen"),
        ("nextgen", "NextGen"),
        ("Novice/Intermediate Routines", "NextGen"),
        ("NovInt", "NextGen"),
        ("Rising Star", "Rising Star Classic"),
        ("ProAm Leader-Am", "ProAm LeaderAm"),
        ("Classic Routines", "Classic"),
        ("Masters", None),
        ("Something else", None),
    ],
)
def test_division_for_registration(name: str, division: str | None) -> None:
    assert division_for_registration(name, DIVISIONS) == division
