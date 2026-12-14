"""The worker's contract (tests/fixtures/worker_contract.json) and the check
that a value has one of its shapes; shared by the unit and integration
tests that hold this API to it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CONTRACT: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "worker_contract.json").read_text()
)

_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "boolean": bool,
}


def mismatches(value: Any, shape: Any, at: str = "$") -> list[str]:
    """Where ``value`` differs from ``shape``; empty when it conforms.

    A type name is that type (an integer is never a bool), null is null, an
    object has exactly the shape's keys, a one-element list is a list of
    that shape, and any other literal is itself.
    """
    if isinstance(shape, str) and shape in _TYPES:
        ok = isinstance(value, _TYPES[shape]) and not (
            shape == "integer" and isinstance(value, bool)
        )
        return [] if ok else [f"{at}: {value!r} is not {shape}"]
    if shape is None:
        return [] if value is None else [f"{at}: {value!r} is not null"]
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return [f"{at}: {value!r} is not an object"]
        if set(value) != set(shape):
            return [f"{at}: keys {sorted(value)} are not {sorted(shape)}"]
        return [m for k in shape for m in mismatches(value[k], shape[k], f"{at}.{k}")]
    if isinstance(shape, list):
        if not isinstance(value, list):
            return [f"{at}: {value!r} is not a list"]
        return [
            m
            for i, item in enumerate(value)
            for m in mismatches(item, shape[0], f"{at}[{i}]")
        ]
    return [] if value == shape else [f"{at}: {value!r} is not {shape!r}"]
