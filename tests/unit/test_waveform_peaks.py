"""Reducing a song's PCM to its waveform (services/audio_checks.py,
waveform_peaks and waveform_rms), and the setting that says how many points
it has."""

from __future__ import annotations

import math
from array import array

import pytest
from pydantic import ValidationError

from api_deejaytools.config import Settings
from api_deejaytools.services.audio_checks import (
    Waveform,
    waveform,
    waveform_peaks,
    waveform_rms,
)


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


# --- RMS ---------------------------------------------------------------------------


def _sine(amplitude: float, samples: int, period: int = 80) -> bytes:
    """A sine at ``amplitude`` of full scale, whole periods of ``period``
    samples (100 Hz at the waveform's 8 kHz)."""
    return _pcm(
        *(
            round(amplitude * 32767 * math.sin(2 * math.pi * i / period))
            for i in range(samples)
        )
    )


def test_the_rms_of_silence_is_zero() -> None:
    assert waveform_rms(_pcm(*([0] * 800)), 8) == (0.0,) * 8


def test_the_rms_of_a_full_scale_square_wave_is_one() -> None:
    square = _pcm(*([32767, -32767] * 400))
    assert waveform_rms(square, 8) == (1.0,) * 8
    # The most negative sample is more than full scale: still one, not more.
    assert waveform_rms(_pcm(*([32767, -32768] * 400)), 8) == (1.0,) * 8


def test_the_rms_of_a_sine_at_half_scale_is_half_over_root_two() -> None:
    rms = waveform_rms(_sine(0.5, 8000), 10)

    assert rms is not None and len(rms) == 10
    # Linear, as a fraction of full scale: 0.5 / sqrt(2), not normalised, not dB.
    assert all(r == pytest.approx(0.354, abs=0.001) for r in rms)
    assert waveform_peaks(_sine(0.5, 8000), 10) == (0.5,) * 10


def test_rms_follows_the_peaks_stretches_in_order() -> None:
    pcm = _pcm(*([0] * 400)) + _sine(0.5, 400) + _pcm(*([16384, -16384] * 200))

    peaks = waveform_peaks(pcm, 3)
    rms = waveform_rms(pcm, 3)

    assert peaks == (0.0, 0.5, 0.5)
    assert rms is not None and rms[0] == 0.0 and rms[2] == 0.5
    assert rms[1] == pytest.approx(0.354, abs=0.001)


@pytest.mark.parametrize("count", [1, 3, 200, 5000])
def test_rms_has_as_many_points_as_the_peaks(count: int) -> None:
    pcm = _sine(0.25, 1234)
    peaks, rms = waveform_peaks(pcm, count), waveform_rms(pcm, count)
    assert peaks is not None and rms is not None
    assert len(rms) == len(peaks)
    # Never above the peak of its own stretch.
    assert all(r <= p for r, p in zip(rms, peaks, strict=True))


@pytest.mark.parametrize("pcm", [b"", b"\x01"])
def test_no_whole_sample_has_no_rms_and_no_waveform(pcm: bytes) -> None:
    assert waveform_rms(pcm, 10) is None
    assert waveform(pcm, 10) is None


def test_the_waveform_is_both_from_one_pcm() -> None:
    pcm = _pcm(*([32767, -32767] * 100))
    assert waveform(pcm, 2) == Waveform(peaks=(1.0, 1.0), rms=(1.0, 1.0))


def _settings(**values: object) -> Settings:
    return Settings(DEEJAYTOOLS_DATABASE_URL="postgresql://x/y", **values)


def test_the_peak_count_defaults_and_is_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEEJAYTOOLS_WAVEFORM_PEAKS", raising=False)
    assert _settings().DEEJAYTOOLS_WAVEFORM_PEAKS == 800
    assert _settings(DEEJAYTOOLS_WAVEFORM_PEAKS=500).DEEJAYTOOLS_WAVEFORM_PEAKS == 500


@pytest.mark.parametrize("count", [0, 15, 2001])
def test_a_peak_count_out_of_range_is_refused(count: int) -> None:
    with pytest.raises(ValidationError):
        _settings(DEEJAYTOOLS_WAVEFORM_PEAKS=count)
