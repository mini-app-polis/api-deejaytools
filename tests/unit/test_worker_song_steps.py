"""What a song step's claim hands the worker from the song's names
(services/song_waveforms.py, services/audio_checks.py; ADR-0020)."""

from __future__ import annotations

import pytest

from api_deejaytools.models import Song
from api_deejaytools.services import audio_checks, song_leases, song_waveforms


@pytest.mark.parametrize(
    ("filename", "suffix"),
    [("Routine.wav", ".wav"), ("a.b.MP3", ".MP3"), ("Routine", ".bin"), (None, ".bin")],
)
def test_a_waveform_claim_names_the_suffix_the_backfill_decodes_under(
    filename: str | None, suffix: str
) -> None:
    assert song_waveforms.file_suffix(filename) == suffix


@pytest.mark.parametrize(
    ("processed", "original", "extension"),
    [
        ("Routine.WAV", "upload.mp3", "wav"),
        (None, "upload.mp3", "mp3"),
        ("Routine", None, None),
        (None, None, None),
    ],
)
def test_an_audio_check_claim_names_the_extension_the_names_give(
    processed: str | None, original: str | None, extension: str | None
) -> None:
    song = Song(id="s1", processed_filename=processed, original_filename=original)
    assert audio_checks.stored_extension(song) == extension


def test_a_failed_audio_check_is_stored_as_the_workers_error() -> None:
    measured = audio_checks.failed_measurement("drive answered 503")
    assert measured.error is not None and "drive answered 503" in measured.error
    assert measured.codec is None and measured.waveform_peaks is None


def test_each_step_leases_under_its_own_name() -> None:
    steps = {song_leases.SONG_LENGTH, song_leases.AUDIO_CHECK, song_leases.WAVEFORM}
    assert len(steps) == 3
    assert all(":" not in step for step in steps)


def test_a_song_lease_outlasts_the_slowest_decode() -> None:
    assert song_leases.LEASE_MS > audio_checks.LOUDNESS_TIMEOUT_S * 1000
