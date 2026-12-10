"""Reducing a song's PCM to its waveform (services/audio_checks.py,
waveform_peaks), and the setting that says how many peaks it has."""

from __future__ import annotations

from array import array

import pytest
from pydantic import ValidationError

from api_deejaytools.config import Settings
from api_deejaytools.services.audio_checks import waveform_peaks


def _pcm(*samples: int) -> bytes:
    return array("h", samples).tobytes()


def test_each_peak_is_the_loudest_sample_of_its_stretch_in_order() -> None:
    pcm = _pcm(0, 100, -16384, 3, 32767, 0, 5, -8192)

    assert waveform_peaks(pcm, 4) == (0.003, 0.5, 1.0, 0.25)


def test_a_negative_full_scale_sample_is_one_not_more() -> None:
    assert waveform_peaks(_pcm(-32768), 1) == (1.0,)


def test_uneven_stretches_cover_every_sample() -> None:
    peaks = waveform_peaks(_pcm(*([0] * 9), 32767), 3)

    assert peaks is not None and len(peaks) == 3
    assert peaks[-1] == 1.0


def test_fewer_samples_than_peaks_gives_one_peak_a_sample() -> None:
    assert waveform_peaks(_pcm(16384, -32767), 200) == (0.5, 1.0)


def test_silence_is_all_zeros_not_missing() -> None:
    assert waveform_peaks(_pcm(*([0] * 100)), 10) == (0.0,) * 10


@pytest.mark.parametrize("pcm", [b"", b"\x01"])
def test_no_whole_sample_has_no_waveform(pcm: bytes) -> None:
    assert waveform_peaks(pcm, 10) is None


def test_a_trailing_half_sample_is_ignored() -> None:
    assert waveform_peaks(_pcm(16384) + b"\x7f", 1) == (0.5,)


def _settings(**values: object) -> Settings:
    return Settings(DEEJAYTOOLS_DATABASE_URL="postgresql://x/y", **values)


def test_the_peak_count_defaults_and_is_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEJAYTOOLS_WAVEFORM_PEAKS", raising=False)
    assert _settings().DEEJAYTOOLS_WAVEFORM_PEAKS == 200
    assert _settings(DEEJAYTOOLS_WAVEFORM_PEAKS=500).DEEJAYTOOLS_WAVEFORM_PEAKS == 500


@pytest.mark.parametrize("count", [0, 15, 2001])
def test_a_peak_count_out_of_range_is_refused(count: int) -> None:
    with pytest.raises(ValidationError):
        _settings(DEEJAYTOOLS_WAVEFORM_PEAKS=count)
