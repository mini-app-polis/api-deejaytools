"""What the FX runners and the worker's claim read from a row
(``_retag_target``, ``_place_target`` in services/drive_jobs/fx_jobs.py):
the tag values, names and folders, computed once for both."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from api_deejaytools.services.drive_jobs import fx_jobs
from api_deejaytools.services.drive_jobs.fx_jobs import tags_key
from api_deejaytools.services.tagging import FX_GENRE


def _song(**changes: Any) -> SimpleNamespace:
    row: dict[str, Any] = {
        "drive_file_id": "pool_1",
        "tagged_file_id": None,
        "tagged_with": None,
        "title": "Air/Horn",
        "mime_type": "audio/mpeg",
        "deleted_at": None,
        "event_id": None,
        "category_name": "Walk-on",
        "subcategory_name": "Judge",
    }
    return SimpleNamespace(**(row | changes))


def _event_fx(**changes: Any) -> SimpleNamespace:
    row: dict[str, Any] = {
        "drive_copy_file_id": None,
        "tagged_file_id": "tagged_1",
        "title": "Air/Horn",
        "mime_type": "audio/mpeg",
        "category_name": "Walk-on",
        "subcategory_name": None,
        "event_name": "Fling",
        "event_season_year": None,
        "event_start_date": "2026-11-01",
    }
    return SimpleNamespace(**(row | changes))


def test_a_retag_writes_the_title_the_category_as_artist_and_the_fx_genre() -> None:
    key = tags_key("Air/Horn", "Walk-on - Judge")
    assert fx_jobs._retag_target("fx_1", _song()) == {
        "fx_song_id": "fx_1",
        "source_file_id": "pool_1",
        "tags": {"title": "Air/Horn", "artist": "Walk-on - Judge", "genre": FX_GENRE},
        "mime_type": "audio/mpeg",
        "filename": "Air-Horn.mp3",
        "tag": f"fx_1:{fx_jobs._digest(key)}",
        "event_only": False,
        "tagged_with": key,
        "replaces": "",
    }


def test_a_retag_of_an_uncategorized_event_only_song_replacing_a_file() -> None:
    target = fx_jobs._retag_target(
        "fx_1",
        _song(
            category_name=None,
            subcategory_name=None,
            event_id="evt_1",
            tagged_file_id="tagged_0",
            tagged_with="old",
        ),
    )
    assert target is not None
    assert target["tags"]["artist"] == "Uncategorized"
    assert (target["event_only"], target["replaces"]) == (True, "tagged_0")


@pytest.mark.parametrize(
    "row",
    [
        None,
        _song(deleted_at=5),
        _song(drive_file_id=None),
        _song(
            tagged_file_id="tagged_1",
            tagged_with=tags_key("Air/Horn", "Walk-on - Judge"),
        ),
    ],
    ids=["gone", "removed", "not_stored_yet", "tagged_already"],
)
def test_a_retag_with_nothing_to_write(row: Any) -> None:
    assert fx_jobs._retag_target("fx_1", row) is None


def test_a_place_copies_into_the_events_category_folder() -> None:
    assert fx_jobs._place_target("efx_1", _event_fx()) == {
        "event_fx_id": "efx_1",
        "source_file_id": "tagged_1",
        "tag": "efx_1:tagged_1",
        "filename": "Air-Horn.mp3",
        # The event's season, from its date when it has none set.
        "season_year": "2027",
        "event_name": "Fling",
        "category": "Walk-on",
        "subcategory": "",
    }


@pytest.mark.parametrize(
    "row",
    [None, _event_fx(tagged_file_id=None), _event_fx(drive_copy_file_id="copy_1")],
    ids=["gone", "not_tagged_yet", "copied_already"],
)
def test_a_place_with_nothing_to_copy(row: Any) -> None:
    assert fx_jobs._place_target("efx_1", row) is None
