"""Values from a request that reach a path or a regular expression."""

from __future__ import annotations

import math
import time
from pathlib import Path

import pytest

from api_deejaytools.routers.song_uploads import _staging_dir
from api_deejaytools.zod_coerce import js_number

UPLOAD_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def test_staging_dir_is_directly_in_its_base() -> None:
    base = Path("/tmp/dj-upload-chunks")
    assert _staging_dir(base, "user_1", UPLOAD_ID) == base / f"user_1_{UPLOAD_ID}"


@pytest.mark.parametrize("user_id", ["../x", "a/b", "/etc/x", "x/../../y"])
def test_staging_dir_refuses_a_name_that_leaves_its_base(user_id: str) -> None:
    with pytest.raises(Exception, match="Invalid upload_id"):
        _staging_dir(Path("/tmp/dj-upload-chunks"), user_id, UPLOAD_ID)


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("1", 1.0),
        ("1.", 1.0),
        ("1.5", 1.5),
        (".5", 0.5),
        ("-2e3", -2000.0),
        ("007", 7.0),
    ],
)
def test_js_number_reads_decimals(text: str, number: float) -> None:
    assert js_number(text) == number


@pytest.mark.parametrize("text", ["0" * 50_000 + "x", "0" + "00" * 25_000 + "."])
def test_js_number_is_quick_on_long_runs_of_digits(text: str) -> None:
    started = time.monotonic()
    result = js_number(text)
    assert time.monotonic() - started < 1
    assert math.isnan(result) or result == 0.0
