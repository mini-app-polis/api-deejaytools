"""The music standard file and the pure evaluator (audio_standard.py).

Thresholds are read from the shipped standard, never repeated here, so a
change to the standard's values needs no change to these tests.
"""

from __future__ import annotations

import io
import json
import tokenize
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from api_deejaytools import audio_standard
from api_deejaytools.audio_standard import (
    AudioFormat,
    Measurements,
    Standard,
    ThresholdRule,
    detect_format,
    evaluate,
    load_standard,
)

STANDARD = load_standard()
THRESHOLD_RULES = [r for r in STANDARD.rules if isinstance(r, ThresholdRule)]
WHOLE_NUMBER_MEASUREMENTS = {"sample_rate_hz", "bit_depth", "bitrate_bps"}


def _format(kind: str | None) -> AudioFormat:
    return next(f for f in STANDARD.formats if kind in (None, f.kind))


def _measurements_for(fmt: AudioFormat) -> Measurements:
    """A file of ``fmt`` that meets every threshold rule."""
    values: dict[str, float] = {}
    for rule in THRESHOLD_RULES:
        if rule.applies_to in ("all", fmt.kind):
            values[rule.measurement] = rule.value
    return Measurements(
        codec=fmt.codecs[0].replace("*", "s24le"),
        container=fmt.containers[0],
        extension=fmt.extensions[0],
        **values,
    )


def _status(evaluation, rule_id: str) -> str:
    return next(r.status for r in evaluation.results if r.rule_id == rule_id)


def _cases(rule: ThresholdRule) -> list[tuple[str, float, str]]:
    """(name, measured, expected status) at, just inside and just outside."""
    # Whole numbers for counts (Hz, bits, bits a second); a tenth of a
    # decibel or LU for loudness, the precision FFmpeg reports.
    step = 1.0 if rule.measurement in WHOLE_NUMBER_MEASUREMENTS else 0.1
    if rule.check == "equals":
        return [
            ("at", rule.value, "pass"),
            ("just below", rule.value - step, "flag"),
            ("just above", rule.value + step, "flag"),
        ]
    if rule.check == "at_least":
        return [
            ("at", rule.value, "pass"),
            ("just inside", rule.value + step, "pass"),
            ("just outside", rule.value - step, "flag"),
        ]
    if rule.check == "at_most":
        return [
            ("at", rule.value, "pass"),
            ("just inside", rule.value - step, "pass"),
            ("just outside", rule.value + step, "flag"),
        ]
    assert rule.tolerance is not None
    return [
        ("at the low edge", rule.value - rule.tolerance, "pass"),
        ("at the high edge", rule.value + rule.tolerance, "pass"),
        ("just inside low", rule.value - rule.tolerance + step, "pass"),
        ("just inside high", rule.value + rule.tolerance - step, "pass"),
        ("just outside low", rule.value - rule.tolerance - step, "flag"),
        ("just outside high", rule.value + rule.tolerance + step, "flag"),
    ]


@pytest.mark.parametrize(
    ("rule", "name", "measured", "expected"),
    [
        pytest.param(rule, name, measured, expected, id=f"{rule.id}-{name}")
        for rule in THRESHOLD_RULES
        for name, measured, expected in _cases(rule)
    ],
)
def test_each_threshold_rule_at_inside_and_outside_its_threshold(
    rule, name, measured, expected
):
    fmt = _format(None if rule.applies_to == "all" else rule.applies_to)
    m = replace(_measurements_for(fmt), **{rule.measurement: measured})

    evaluation = evaluate(m, STANDARD)

    assert _status(evaluation, rule.id) == expected
    others = [r for r in evaluation.results if r.rule_id != rule.id]
    assert all(r.status == "pass" for r in others)


def test_the_shipped_standard_loads_and_has_every_check_kind():
    assert STANDARD.version
    assert {r.check for r in STANDARD.rules} >= {
        "known_format",
        "extension_matches",
        "equals",
        "at_least",
        "at_most",
        "within",
    }
    assert {f.kind for f in STANDARD.formats} == {"lossless", "lossy"}


@pytest.mark.parametrize("fmt", STANDARD.formats, ids=lambda f: f.id)
def test_a_conformant_file_of_each_format_passes_every_rule(fmt):
    evaluation = evaluate(_measurements_for(fmt), STANDARD)

    assert evaluation.format_id == fmt.id
    assert evaluation.format_kind == fmt.kind
    assert evaluation.standard_version == STANDARD.version
    assert evaluation.flagged == ()
    assert all(r.status == "pass" for r in evaluation.results)
    applies = {r.id for r in STANDARD.rules if r.applies_to in ("all", fmt.kind)}
    assert {r.rule_id for r in evaluation.results} == applies


def test_rules_for_the_other_kind_of_format_do_not_apply():
    lossless = evaluate(_measurements_for(_format("lossless")), STANDARD)
    lossy = evaluate(_measurements_for(_format("lossy")), STANDARD)

    lossy_only = {r.id for r in STANDARD.rules if r.applies_to == "lossy"}
    lossless_only = {r.id for r in STANDARD.rules if r.applies_to == "lossless"}
    assert not lossy_only & {r.rule_id for r in lossless.results}
    assert not lossless_only & {r.rule_id for r in lossy.results}


def test_an_extension_that_is_not_the_detected_formats_is_flagged():
    mp3 = _format("lossy")
    other = next(e for f in STANDARD.formats for e in f.extensions if e != mp3.id)
    m = replace(_measurements_for(mp3), extension=f".{other.upper()}")

    evaluation = evaluate(m, STANDARD)

    assert _status(evaluation, "extension") == "flag"
    assert [r.rule_id for r in evaluation.flagged] == ["extension"]
    result = next(r for r in evaluation.results if r.rule_id == "extension")
    assert result.measured == other


def test_the_extension_is_compared_without_its_dot_or_case():
    fmt = _format("lossless")
    m = replace(_measurements_for(fmt), extension=f".{fmt.extensions[0].upper()}")

    assert _status(evaluate(m, STANDARD), "extension") == "pass"


def test_an_unknown_format_is_flagged_and_judged_only_on_the_rules_for_every_file():
    m = replace(
        _measurements_for(_format(None)), codec="opus", container="ogg", extension="ogg"
    )

    evaluation = evaluate(m, STANDARD)

    assert evaluation.format_id is None
    assert _status(evaluation, "format") == "flag"
    assert _status(evaluation, "extension") == "unmeasured"
    assert {r.rule_id for r in evaluation.results} == {
        r.id for r in STANDARD.rules if r.applies_to == "all"
    }


def test_a_comma_separated_container_name_matches_any_of_its_names():
    aac = next(f for f in STANDARD.formats if len(f.containers) > 1)
    m = Measurements(codec=aac.codecs[0], container="mov,mp4,m4a,3gp,3g2,mj2")

    assert detect_format(m, STANDARD) == aac


def test_wav_and_aiff_share_a_codec_and_are_told_apart_by_container():
    wav = next(f for f in STANDARD.formats if f.id == "wav")
    aiff = next(f for f in STANDARD.formats if f.id == "aiff")

    assert (
        detect_format(Measurements(codec="pcm_s24le", container="wav"), STANDARD) == wav
    )
    assert (
        detect_format(Measurements(codec="pcm_s24be", container="aiff"), STANDARD)
        == aiff
    )


def test_missing_measurements_are_unmeasured_never_passed_or_flagged():
    evaluation = evaluate(Measurements(), STANDARD)

    assert evaluation.format_id is None
    assert evaluation.results
    assert all(r.status == "unmeasured" for r in evaluation.results)
    assert evaluation.flagged == ()


def test_a_threshold_result_carries_the_target_it_was_judged_against():
    rule = next(r for r in THRESHOLD_RULES if r.check == "within")
    fmt = _format(None)
    m = replace(
        _measurements_for(fmt), **{rule.measurement: rule.value + 5 * rule.tolerance}
    )

    result = next(r for r in evaluate(m, STANDARD).results if r.rule_id == rule.id)

    assert (result.status, result.value, result.tolerance, result.unit) == (
        "flag",
        rule.value,
        rule.tolerance,
        rule.unit,
    )
    assert result.measured == rule.value + 5 * rule.tolerance


def test_a_newer_standard_judges_the_same_measurements_again():
    rule = next(r for r in THRESHOLD_RULES if r.check == "at_most")
    fmt = _format(None)
    m = replace(_measurements_for(fmt), **{rule.measurement: rule.value})
    stricter_rule = rule.model_copy(update={"value": rule.value - 1})
    newer = STANDARD.model_copy(
        update={
            "version": STANDARD.version + "-next",
            "rules": tuple(stricter_rule if r is rule else r for r in STANDARD.rules),
        }
    )

    before, after = evaluate(m, STANDARD), evaluate(m, newer)

    assert (before.standard_version, _status(before, rule.id)) == (
        STANDARD.version,
        "pass",
    )
    assert (after.standard_version, _status(after, rule.id)) == (
        newer.version,
        "flag",
    )


def _raw() -> dict:
    return json.loads(audio_standard.STANDARD_PATH.read_text(encoding="utf-8"))


def _threshold_index(raw: dict, check: str) -> int:
    return next(i for i, r in enumerate(raw["rules"]) if r["check"] == check)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda raw: raw["rules"].append(dict(raw["rules"][0])), "duplicate rule ids"),
        (
            lambda raw: raw["formats"].append(dict(raw["formats"][0])),
            "duplicate format ids",
        ),
        (
            lambda raw: raw["rules"][_threshold_index(raw, "within")].pop("tolerance"),
            "tolerance",
        ),
        (
            lambda raw: raw["rules"][_threshold_index(raw, "at_most")].update(
                tolerance=1
            ),
            "tolerance",
        ),
        (lambda raw: raw["rules"][0].update(check="louder_than"), "check"),
        (
            lambda raw: raw["rules"][_threshold_index(raw, "at_most")].update(
                measurement="tempo"
            ),
            "measurement",
        ),
        (lambda raw: raw["rules"][0].update(threshold=3), "threshold"),
    ],
)
def test_a_malformed_standard_is_refused(change, message):
    raw = _raw()
    change(raw)

    with pytest.raises(ValidationError, match=message):
        Standard.model_validate(raw)


def test_load_standard_reads_a_standard_from_a_given_file(tmp_path: Path):
    raw = _raw()
    raw["version"] = "test-1"
    path = tmp_path / "standard.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    assert load_standard(path).version == "test-1"


def test_no_threshold_value_is_written_in_the_module():
    source = Path(audio_standard.__file__).read_text(encoding="utf-8")
    numbers = {
        abs(float(token.string))
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.NUMBER
    }
    thresholds = {abs(r.value) for r in THRESHOLD_RULES} | {
        r.tolerance for r in THRESHOLD_RULES if r.tolerance is not None
    }

    # 0 and 1 are counts and lengths in the module (min_length=1), so a
    # threshold of 0 or 1 cannot be told apart from them by value.
    assert not numbers & (thresholds - {0.0, 1.0})
