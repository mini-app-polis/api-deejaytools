"""An event's divisions, Other and its typed division (ADR-0018)."""

from __future__ import annotations

import pytest

from api_deejaytools.domain import (
    CHOOSABLE_DIVISIONS,
    DIVISION_GROUPS,
    OTHER_DIVISION,
    division_label,
)
from api_deejaytools.errors import ApiError
from api_deejaytools.event_divisions import (
    SHARED_DIVISIONS,
    build_event_divisions,
    typed_other_division,
)


def test_other_is_the_last_shared_division_and_is_not_choosable() -> None:
    assert DIVISION_GROUPS[-1] == (OTHER_DIVISION,)
    assert OTHER_DIVISION not in CHOOSABLE_DIVISIONS


def test_nothing_chosen_is_the_whole_shared_list() -> None:
    assert SHARED_DIVISIONS.chosen is False
    assert SHARED_DIVISIONS.groups == DIVISION_GROUPS
    assert SHARED_DIVISIONS.own == ()


def test_chosen_shared_keep_their_groups_and_own_come_before_other() -> None:
    got = build_event_divisions(["Masters", "Classic", "Teams"], ["Pro", "Am"])
    assert got.chosen is True
    assert got.groups == (
        ("Classic",),
        ("Masters",),
        ("Teams",),
        ("Pro", "Am"),
        ("Other",),
    )
    assert got.divisions == ("Classic", "Masters", "Teams", "Pro", "Am", "Other")
    assert got.shared == ("Classic", "Masters", "Teams")


def test_own_only_still_offers_other() -> None:
    got = build_event_divisions([], ["Pro"])
    assert got.chosen is True
    assert got.divisions == ("Pro", "Other")
    assert got.shared == ()


def test_runs_and_position() -> None:
    got = build_event_divisions(["Classic"], ["Pro"])
    assert got.runs("Classic")
    assert not got.runs(" Classic ")
    assert got.runs("Other")
    assert not got.runs("Showcase")
    assert got.position("Pro") == 1
    assert got.position("Showcase") == 3


@pytest.mark.parametrize(
    ("division", "other", "label"),
    [
        ("Other", "Pro Showcase", "Pro Showcase"),
        ("Other", "  ", "Other"),
        ("Other", None, "Other"),
        (" Classic ", "ignored", "Classic"),
        (None, None, ""),
    ],
)
def test_division_label(division: str | None, other: str | None, label: str) -> None:
    assert division_label(division, other) == label


def test_typed_other_division_is_required_for_other_only() -> None:
    assert typed_other_division("Other", "  Pro Showcase ") == "Pro Showcase"
    assert typed_other_division("Classic", "Pro Showcase") is None
    assert typed_other_division(None, None) is None
    for bad in (None, "", "   ", "other", "x" * 101):
        with pytest.raises(ApiError):
            typed_other_division("Other", bad)


def test_the_in_use_message_names_only_what_uses_it() -> None:
    from api_deejaytools.event_divisions import in_use_message

    assert in_use_message({"Masters": ["check-ins"]}) == (
        "Still in use, so they can't be removed: Masters (check-ins). "
        "Move or withdraw those check-ins first."
    )
    assert in_use_message(
        {"Classic": ["song submissions"], "Masters": ["check-ins", "runs"]}
    ) == (
        "Still in use, so they can't be removed: Classic (song submissions); "
        "Masters (check-ins, runs). Move or withdraw those entries and "
        "check-ins first."
    )
    # Runs alone: nothing to move or withdraw, and no entries named.
    message = in_use_message({"Masters": ["runs"]})
    assert message == "Still in use, so they can't be removed: Masters (runs)."
    assert "entries" not in message


@pytest.mark.parametrize("state", ["priority", "standard", "not_eligible"])
def test_a_session_division_takes_each_of_three_states(state: str) -> None:
    from api_deejaytools.routers.sessions import DivisionItem

    item = DivisionItem.model_validate({"division_name": "Classic", "state": state})
    assert item.state == state


def test_a_session_division_refuses_any_other_state_and_the_old_flag() -> None:
    from pydantic import ValidationError

    from api_deejaytools.routers.sessions import DivisionItem

    with pytest.raises(ValidationError):
        DivisionItem.model_validate({"division_name": "Classic", "state": "eligible"})
    # The old flag is refused, not dropped as other unknown keys are: an old
    # client would otherwise make every division standard without knowing.
    for flag in (True, False):
        with pytest.raises(ValidationError, match="is_priority is no longer accepted"):
            DivisionItem.model_validate(
                {"division_name": "Classic", "is_priority": flag}
            )
    assert DivisionItem.model_validate({"division_name": "Classic"}).state is None
