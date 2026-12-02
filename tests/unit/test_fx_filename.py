"""The name of an event's copy of an FX song (ADR-0015)."""

from __future__ import annotations

import pytest

from api_deejaytools.services.drive_jobs.fx_jobs import fx_copy_filename


@pytest.mark.parametrize(
    ("title", "mime_type", "expected"),
    [
        ("Air Horn", "audio/mpeg", "Air Horn.mp3"),
        ("  Air   Horn ", "audio/wav", "Air Horn.wav"),
        ("Rewind/Pull Up", "audio/flac", "Rewind-Pull Up.flac"),
        ("Walk On.m4a", "audio/mp4", "Walk On.m4a"),
        ("Walk On.MP3", "audio/mpeg", "Walk On.MP3"),
        ("No format", None, "No format"),
    ],
)
def test_the_copy_is_named_by_its_title_and_format(
    title: str, mime_type: str | None, expected: str
) -> None:
    assert fx_copy_filename(title, mime_type) == expected
