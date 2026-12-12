"""Measuring files with ffprobe and ffmpeg (services/audio_checks.py).

Each test makes its file with ffmpeg: a 997 Hz tone at a known level, in a
known format. A stereo sine of peak amplitude A measures 20*log10(A) LUFS
(BS.1770), and its true peak is about the same in dBTP, so the expected
values follow from the amplitude.

CI installs FFmpeg (the pipeline's system-packages); without it the tests
here are skipped locally and fail in CI.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from api_deejaytools.audio_standard import evaluate, load_standard
from api_deejaytools.services import audio_checks
from api_deejaytools.services.audio_checks import (
    AudioMeasurement,
    measure,
    measure_file,
    measure_loudness,
    measure_waveform,
    probe,
)

if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
    if os.environ.get("CI"):
        pytest.fail("CI must install ffmpeg (system-packages)", pytrace=False)
    pytest.skip("ffmpeg is not installed", allow_module_level=True)

LEVEL_TOLERANCE = 0.3
"""dB or LU: FFmpeg prints a tenth, and a pure tone measures within that."""


def _tone(
    path: Path,
    *,
    amplitude: float,
    seconds: float = 12,
    rate: int = 48000,
    codec: list[str],
    channels: int = 2,
) -> Path:
    wave = f"{amplitude}*sin(2*PI*997*t)"
    expr = "|".join([wave] * channels)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={expr}:s={rate}:d={seconds}",
            *codec,
            str(path),
        ],
        check=True,
    )
    return path


def _db(amplitude: float) -> float:
    return 20 * math.log10(amplitude)


WAV_24 = ["-c:a", "pcm_s24le"]
AIFF_24 = ["-c:a", "pcm_s24be"]
FLAC_24 = ["-c:a", "flac", "-sample_fmt", "s32"]
MP3_320 = ["-c:a", "libmp3lame", "-b:a", "320k"]
AAC_256 = ["-c:a", "aac", "-b:a", "256k"]


@pytest.mark.parametrize(
    ("name", "codec", "expected"),
    [
        ("t.wav", WAV_24, {"codec": "pcm_s24le", "container": "wav", "bit_depth": 24}),
        (
            "t.aiff",
            AIFF_24,
            {"codec": "pcm_s24be", "container": "aiff", "bit_depth": 24},
        ),
        ("t.flac", FLAC_24, {"codec": "flac", "container": "flac", "bit_depth": 24}),
        ("t.mp3", MP3_320, {"codec": "mp3", "container": "mp3", "bit_depth": None}),
        ("t.m4a", AAC_256, {"codec": "aac", "bit_depth": None}),
    ],
)
def test_each_format_is_probed(tmp_path, name, codec, expected):
    path = _tone(tmp_path / name, amplitude=0.158, codec=codec)

    m = probe(path)

    assert m.error is None
    for field, value in expected.items():
        assert getattr(m, field) == value, field
    assert m.sample_rate_hz == 48000
    assert m.channels == 2
    assert m.duration_s == pytest.approx(12, abs=0.1)
    assert m.bitrate_bps is not None


def test_a_lossy_bitrate_is_the_streams(tmp_path):
    mp3 = probe(_tone(tmp_path / "t.mp3", amplitude=0.158, codec=MP3_320))
    aac = probe(_tone(tmp_path / "t.m4a", amplitude=0.158, codec=AAC_256))

    assert mp3.bitrate_bps == 320000
    # FFmpeg's AAC encoder stays under its target on a pure tone.
    assert aac.bitrate_bps is not None and aac.bitrate_bps <= 256000


def test_sample_rate_and_bit_depth_are_what_the_file_has(tmp_path):
    path = _tone(
        tmp_path / "t.wav", amplitude=0.158, rate=44100, codec=["-c:a", "pcm_s16le"]
    )

    m = probe(path)

    assert (m.sample_rate_hz, m.bit_depth) == (44100, 16)


@pytest.mark.parametrize("amplitude", [0.158, 0.5, 0.05])
def test_loudness_and_true_peak_of_a_tone_at_a_known_level(tmp_path, amplitude):
    path = _tone(tmp_path / "t.wav", amplitude=amplitude, codec=WAV_24)

    m = measure_loudness(path)

    assert m.error is None
    assert m.integrated_lufs == pytest.approx(_db(amplitude), abs=LEVEL_TOLERANCE)
    assert m.true_peak_dbtp == pytest.approx(_db(amplitude), abs=LEVEL_TOLERANCE)
    assert m.max_short_term_lufs == pytest.approx(_db(amplitude), abs=LEVEL_TOLERANCE)
    assert m.loudness_range_lu == pytest.approx(0, abs=LEVEL_TOLERANCE)


def test_the_maximum_short_term_loudness_is_the_loudest_stretch(tmp_path):
    quiet = _tone(tmp_path / "quiet.wav", amplitude=0.05, seconds=10, codec=WAV_24)
    loud = _tone(tmp_path / "loud.wav", amplitude=0.5, seconds=5, codec=WAV_24)
    joined = tmp_path / "joined.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(quiet),
            "-i",
            str(loud),
            "-filter_complex",
            "[0:a][1:a]concat=n=2:v=0:a=1",
            *WAV_24,
            str(joined),
        ],
        check=True,
    )

    m = measure_loudness(joined)

    assert m.max_short_term_lufs == pytest.approx(_db(0.5), abs=LEVEL_TOLERANCE)
    assert m.integrated_lufs is not None
    assert m.integrated_lufs < m.max_short_term_lufs


def test_a_conformant_file_passes_the_standard(tmp_path):
    standard = load_standard()
    target = next(r for r in standard.rules if r.id == "integrated_loudness")
    path = _tone(tmp_path / "t.wav", amplitude=10 ** (target.value / 20), codec=WAV_24)

    evaluation = evaluate(measure_file(path).for_standard("wav"), standard)

    assert evaluation.format_id == "wav"
    assert [r.rule_id for r in evaluation.flagged] == []


def test_a_loud_mp3_is_flagged_on_loudness_and_peak(tmp_path):
    path = _tone(tmp_path / "t.mp3", amplitude=0.9, codec=MP3_320)

    evaluation = evaluate(measure_file(path).for_standard("mp3"), load_standard())

    flagged = {r.rule_id for r in evaluation.flagged}
    assert {"integrated_loudness", "true_peak", "max_short_term_loudness"} <= flagged


def test_silence_has_no_loudness_rather_than_minus_infinity(tmp_path):
    path = _tone(tmp_path / "t.wav", amplitude=0, codec=WAV_24)

    m = measure_file(path)

    assert m.error is None
    assert m.integrated_lufs is None or m.integrated_lufs < -60
    assert m.true_peak_dbtp is None


def test_a_file_that_is_not_audio_is_an_error_result_not_an_exception(tmp_path):
    path = tmp_path / "t.mp3"
    path.write_bytes(b"not audio at all" * 100)

    m = measure_file(path)

    assert m.error is not None
    assert m.integrated_lufs is None


def test_a_missing_file_is_an_error_result(tmp_path):
    m = measure_file(tmp_path / "gone.wav")

    assert m.error is not None and "could not read" in m.error


def test_a_file_with_no_audio_stream_is_an_error_result(tmp_path):
    path = tmp_path / "t.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:d=1",
            str(path),
        ],
        check=True,
    )

    m = measure_file(path)

    assert m.error == "the file has no audio stream"
    assert m.container is not None


def test_missing_ffmpeg_is_an_error_result(tmp_path, monkeypatch):
    path = _tone(tmp_path / "t.wav", amplitude=0.158, codec=WAV_24)
    monkeypatch.setattr(audio_checks, "FFMPEG", "ffmpeg-that-is-not-installed")

    m = measure_file(path)

    assert m.error == "ffmpeg is not installed"
    assert m.codec == "pcm_s24le"


def test_missing_ffprobe_is_an_error_result(tmp_path, monkeypatch):
    path = _tone(tmp_path / "t.wav", amplitude=0.158, codec=WAV_24)
    monkeypatch.setattr(audio_checks, "FFPROBE", "ffprobe-that-is-not-installed")

    assert measure_file(path) == AudioMeasurement(error="ffprobe is not installed")


def test_a_timeout_is_an_error_result(tmp_path, monkeypatch):
    path = _tone(tmp_path / "t.wav", amplitude=0.158, codec=WAV_24)

    def _slow(args, timeout):
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(audio_checks, "_run", _slow)

    assert measure_file(path).error == "ffprobe timed out"
    assert measure_loudness(path).error == "ffmpeg timed out measuring loudness"


async def test_measure_runs_in_a_worker_thread(tmp_path):
    path = _tone(tmp_path / "t.flac", amplitude=0.158, codec=FLAC_24)

    m = await measure(path)

    assert m.codec == "flac"
    assert m.integrated_lufs == pytest.approx(_db(0.158), abs=LEVEL_TOLERANCE)


# --- waveform peaks ---------------------------------------------------------------


def _joined(tmp_path: Path, quiet: float, loud: float) -> Path:
    """Ten seconds at ``quiet`` then ten at ``loud``."""
    first = _tone(tmp_path / "a.wav", amplitude=quiet, seconds=10, codec=WAV_24)
    second = _tone(tmp_path / "b.wav", amplitude=loud, seconds=10, codec=WAV_24)
    joined = tmp_path / "joined.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(first),
            "-i",
            str(second),
            "-filter_complex",
            "[0:a][1:a]concat=n=2:v=0:a=1",
            *WAV_24,
            str(joined),
        ],
        check=True,
    )
    return joined


@pytest.mark.parametrize(
    ("name", "codec"),
    [("t.wav", WAV_24), ("t.flac", FLAC_24), ("t.mp3", MP3_320), ("t.m4a", AAC_256)],
)
def test_the_loudness_pass_gives_the_waveform_too(tmp_path, name, codec):
    path = _tone(tmp_path / name, amplitude=0.5, codec=codec)

    m = measure_loudness(path, peaks=60)

    assert m.error is None
    assert m.waveform_peaks is not None and len(m.waveform_peaks) == 60
    # Lossy codecs ring a little at the edges; the body is the tone's level.
    body = m.waveform_peaks[2:-2]
    assert all(p == pytest.approx(0.5, abs=0.03) for p in body)
    # The RMS of the same stretches, from the same pass: the sine's 0.5/√2.
    assert m.waveform_rms is not None and len(m.waveform_rms) == 60
    assert all(r == pytest.approx(0.354, abs=0.02) for r in m.waveform_rms[2:-2])
    assert m.integrated_lufs == pytest.approx(_db(0.5), abs=LEVEL_TOLERANCE)


def test_the_waveform_follows_the_song_in_order(tmp_path):
    m = measure_file(_joined(tmp_path, 0.05, 0.5), peaks=20)

    assert m.waveform_peaks is not None
    first, second = m.waveform_peaks[:10], m.waveform_peaks[10:]
    assert all(p == pytest.approx(0.05, abs=0.01) for p in first[:-1])
    assert all(p == pytest.approx(0.5, abs=0.02) for p in second[1:])


def test_the_waveform_costs_no_second_ffmpeg_run(tmp_path, monkeypatch):
    path = _tone(tmp_path / "t.wav", amplitude=0.158, codec=WAV_24)
    runs: list[str] = []
    run = audio_checks._run

    def counted(args, timeout):
        runs.append(args[0])
        return run(args, timeout)

    monkeypatch.setattr(audio_checks, "_run", counted)

    m = measure_file(path, peaks=30)

    assert runs == ["ffprobe", "ffmpeg"]
    assert m.waveform_peaks is not None and len(m.waveform_peaks) == 30
    assert m.waveform_rms is not None and len(m.waveform_rms) == 30
    assert m.integrated_lufs is not None


def test_without_peaks_asked_for_there_is_no_waveform(tmp_path):
    path = _tone(tmp_path / "t.wav", amplitude=0.158, codec=WAV_24)

    assert measure_file(path).waveform_peaks is None
    assert measure_loudness(path).waveform_peaks is None
    assert measure_file(path).waveform_rms is None


def test_silence_has_a_flat_waveform(tmp_path):
    path = _tone(tmp_path / "t.wav", amplitude=0, codec=WAV_24)

    m = measure_file(path, peaks=10)
    assert m.waveform_peaks == (0.0,) * 10
    assert m.waveform_rms == (0.0,) * 10


def test_a_waveform_alone_for_a_song_measured_before(tmp_path):
    path = _tone(tmp_path / "t.mp3", amplitude=0.5, codec=MP3_320)

    drawn = measure_waveform(path, 25)

    assert drawn is not None and len(drawn.peaks) == 25 and len(drawn.rms) == 25
    assert all(p == pytest.approx(0.5, abs=0.03) for p in drawn.peaks[2:-2])
    assert all(r == pytest.approx(0.354, abs=0.02) for r in drawn.rms[2:-2])


def test_a_waveform_of_a_file_that_is_not_audio_is_none(tmp_path, monkeypatch):
    path = tmp_path / "t.mp3"
    path.write_bytes(b"not audio at all" * 100)

    assert measure_waveform(path, 25) is None
    monkeypatch.setattr(audio_checks, "FFMPEG", "ffmpeg-that-is-not-installed")
    assert (
        measure_waveform(_tone(tmp_path / "t.wav", amplitude=0.1, codec=WAV_24), 25)
        is None
    )


async def test_measure_passes_the_peak_count_on(tmp_path):
    path = _tone(tmp_path / "t.flac", amplitude=0.158, codec=FLAC_24)

    m = await measure(path, peaks=12)

    assert m.waveform_peaks is not None and len(m.waveform_peaks) == 12
