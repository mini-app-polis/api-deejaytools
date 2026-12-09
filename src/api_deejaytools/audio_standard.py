"""The competition music standard, and how a song's measurements are judged against it.

The thresholds live in ``audio_standard.json``, never here: this module only
reads that file and compares. A check flags and never rejects — the result
says which rules a file meets, and nothing refuses an upload because of it.

:func:`evaluate` is pure: measurements and a standard in, results out, with
no FFmpeg and no I/O, so stored measurements can be judged again against a
newer standard without analysing the file twice. Each result carries the
version of the standard it was judged against.
"""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: The standard the service judges songs against.
STANDARD_PATH = Path(__file__).with_name("audio_standard.json")

FormatKind = Literal["lossless", "lossy"]
Severity = Literal["flag", "note"]
Status = Literal["pass", "flag", "unmeasured"]

#: The measurements a rule may compare, as named on :class:`Measurements`.
MeasurementName = Literal[
    "sample_rate_hz",
    "bit_depth",
    "bitrate_bps",
    "integrated_lufs",
    "true_peak_dbtp",
    "max_short_term_lufs",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AudioFormat(_Frozen):
    """A file format the standard knows, matched by codec and container."""

    id: str
    kind: FormatKind
    #: ffprobe codec names; shell-style patterns (``pcm_*``).
    codecs: tuple[str, ...] = Field(min_length=1)
    #: ffprobe format names; a comma-separated ffprobe name matches any one.
    containers: tuple[str, ...] = Field(min_length=1)
    #: Extensions, lower case without the dot.
    extensions: tuple[str, ...] = Field(min_length=1)


class _Rule(_Frozen):
    id: str
    label: str
    applies_to: Literal["all", "lossless", "lossy"]
    severity: Severity


class FormatRule(_Rule):
    """The file is one of the standard's formats."""

    check: Literal["known_format"]


class ExtensionRule(_Rule):
    """The file's extension is one its detected format uses."""

    check: Literal["extension_matches"]


class ThresholdRule(_Rule):
    """A measurement compared with a value from the standard.

    ``equals`` and ``at_least``/``at_most`` compare with ``value``;
    ``within`` passes from ``value - tolerance`` to ``value + tolerance``.
    Every bound is inclusive.
    """

    check: Literal["equals", "at_least", "at_most", "within"]
    measurement: MeasurementName
    value: float
    tolerance: float | None = Field(default=None, ge=0)
    unit: str

    @model_validator(mode="after")
    def _tolerance_only_for_within(self) -> ThresholdRule:
        if (self.check == "within") != (self.tolerance is not None):
            raise ValueError(
                f"rule {self.id}: tolerance is for 'within' rules only, and they need one"
            )
        return self


Rule = Annotated[
    FormatRule | ExtensionRule | ThresholdRule, Field(discriminator="check")
]


class Standard(_Frozen):
    """One version of the music standard (``audio_standard.json``)."""

    version: str = Field(min_length=1)
    name: str
    formats: tuple[AudioFormat, ...] = Field(min_length=1)
    rules: tuple[Rule, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Standard:
        for kind, ids in (
            ("format", [f.id for f in self.formats]),
            ("rule", [r.id for r in self.rules]),
        ):
            duplicates = sorted({i for i in ids if ids.count(i) > 1})
            if duplicates:
                raise ValueError(f"duplicate {kind} ids: {', '.join(duplicates)}")
        return self


@cache
def load_standard(path: Path = STANDARD_PATH) -> Standard:
    """Read and validate the standard file. Raises if it is malformed."""
    return Standard.model_validate(json.loads(path.read_text(encoding="utf-8")))


@dataclass(frozen=True, slots=True)
class Measurements:
    """What was measured of one file. ``None`` where it could not be measured.

    ``codec`` and ``container`` are ffprobe's names (``pcm_s24le``, ``wav``);
    ``extension`` is the file name's, with or without the dot.
    """

    codec: str | None = None
    container: str | None = None
    extension: str | None = None
    sample_rate_hz: float | None = None
    bit_depth: float | None = None
    bitrate_bps: float | None = None
    integrated_lufs: float | None = None
    true_peak_dbtp: float | None = None
    max_short_term_lufs: float | None = None


@dataclass(frozen=True, slots=True)
class RuleResult:
    """One rule's outcome for one file.

    ``measured`` is the value compared (the extension or format id for the
    format rules); ``status`` is ``unmeasured`` when the value is missing, so
    a file the measuring could not read is never reported as passing or
    failing a rule it was not judged on.
    """

    rule_id: str
    label: str
    severity: Severity
    status: Status
    measured: float | str | None
    check: str
    value: float | None = None
    tolerance: float | None = None
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class Evaluation:
    """Every applicable rule's result, and the standard they were judged by."""

    standard_version: str
    format_id: str | None
    format_kind: FormatKind | None
    results: tuple[RuleResult, ...]

    @property
    def flagged(self) -> tuple[RuleResult, ...]:
        """The results that flag the file."""
        return tuple(
            r for r in self.results if r.status == "flag" and r.severity == "flag"
        )


def detect_format(measurements: Measurements, standard: Standard) -> AudioFormat | None:
    """The standard's format the codec and container belong to, if any."""
    codec = (measurements.codec or "").lower()
    containers = {
        c.strip()
        for c in (measurements.container or "").lower().split(",")
        if c.strip()
    }
    if not codec or not containers:
        return None
    for fmt in standard.formats:
        if any(
            fnmatch.fnmatchcase(codec, pattern) for pattern in fmt.codecs
        ) and containers & set(fmt.containers):
            return fmt
    return None


def _normalise_extension(extension: str | None) -> str | None:
    if not extension:
        return None
    return extension.lower().removeprefix(".") or None


def _compare(rule: ThresholdRule, measured: float) -> bool:
    if rule.check == "equals":
        return measured == rule.value
    if rule.check == "at_least":
        return measured >= rule.value
    if rule.check == "at_most":
        return measured <= rule.value
    # within: the validator guarantees a tolerance.
    assert rule.tolerance is not None
    return rule.value - rule.tolerance <= measured <= rule.value + rule.tolerance


def _result(
    rule: FormatRule | ExtensionRule | ThresholdRule,
    status: Status,
    measured: float | str | None,
) -> RuleResult:
    threshold = rule if isinstance(rule, ThresholdRule) else None
    return RuleResult(
        rule_id=rule.id,
        label=rule.label,
        severity=rule.severity,
        status=status,
        measured=measured,
        check=rule.check,
        value=threshold.value if threshold else None,
        tolerance=threshold.tolerance if threshold else None,
        unit=threshold.unit if threshold else None,
    )


def evaluate(measurements: Measurements, standard: Standard) -> Evaluation:
    """Judge one file's measurements against ``standard``.

    Rules for one kind of format (lossless or lossy) apply only once the
    format is known; an unknown format is flagged by the format rule and
    judged on the rules for every file.
    """
    fmt = detect_format(measurements, standard)
    extension = _normalise_extension(measurements.extension)
    results: list[RuleResult] = []
    for rule in standard.rules:
        if rule.applies_to != "all" and (fmt is None or fmt.kind != rule.applies_to):
            continue
        if isinstance(rule, FormatRule):
            if not measurements.codec or not measurements.container:
                results.append(_result(rule, "unmeasured", None))
            else:
                results.append(
                    _result(
                        rule,
                        "pass" if fmt else "flag",
                        fmt.id if fmt else measurements.codec,
                    )
                )
        elif isinstance(rule, ExtensionRule):
            if fmt is None or extension is None:
                results.append(_result(rule, "unmeasured", extension))
            else:
                results.append(
                    _result(
                        rule,
                        "pass" if extension in fmt.extensions else "flag",
                        extension,
                    )
                )
        else:
            measured = getattr(measurements, rule.measurement)
            if measured is None:
                results.append(_result(rule, "unmeasured", None))
            else:
                results.append(
                    _result(
                        rule, "pass" if _compare(rule, measured) else "flag", measured
                    )
                )
    return Evaluation(
        standard_version=standard.version,
        format_id=fmt.id if fmt else None,
        format_kind=fmt.kind if fmt else None,
        results=tuple(results),
    )
