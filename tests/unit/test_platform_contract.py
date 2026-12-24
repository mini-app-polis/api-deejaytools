"""The platform routes' contract with the people who run platforms (ADR-0021).

``CONTRACT`` is what they have been told: each route's fields and types. A
route may gain a field, added here with it, and never lose or change one; that
takes a new version of the route. A new field is checked against the rule
that nothing about a person is in any answer.
"""

from __future__ import annotations

from typing import Any

import pytest

from api_deejaytools.main import app

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
NULLABLE_STRING = {"anyOf": [{"type": "string"}, {"type": "null"}]}
STRINGS = {"type": "array", "items": STRING}

EVENT = {
    "id": STRING,
    "name": STRING,
    "start_date": STRING,
    "end_date": STRING,
    "timezone": STRING,
    "season_year": STRING,
    "series": NULLABLE_STRING,
    "status": STRING,
}
SESSION = {
    "id": STRING,
    "name": STRING,
    "date": NULLABLE_STRING,
    "checkin_opens_at": INTEGER,
    "floor_trial_starts_at": INTEGER,
    "floor_trial_ends_at": INTEGER,
    "status": STRING,
    "divisions": STRINGS,
}
#: Path to (whether ``data`` is a list, the fields of it or of each item).
CONTRACT: dict[str, tuple[bool, dict[str, Any]]] = {
    "/v1/platform/events": (True, EVENT),
    "/v1/platform/events/{id}": (False, EVENT),
    "/v1/platform/events/{id}/divisions": (
        False,
        {"groups": {"type": "array", "items": STRINGS}},
    ),
    "/v1/platform/events/{id}/sessions": (True, SESSION),
}


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    app.openapi_schema = None
    return app.openapi()


def _resolved(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    ref = node.get("$ref")
    if ref is None:
        return node
    found: dict[str, Any] = schema["components"]["schemas"][ref.rsplit("/", 1)[1]]
    return found


def _type_only(node: dict[str, Any]) -> dict[str, Any]:
    kept = {k: v for k, v in node.items() if k in ("type", "anyOf")}
    if "items" in node:
        kept["items"] = _type_only(node["items"])
    return kept


def test_a_platform_may_only_read_and_only_these_routes(schema: dict[str, Any]) -> None:
    found = {
        path: set(operations)
        for path, operations in schema["paths"].items()
        if path.startswith("/v1/platform")
    }
    assert found == {path: {"get"} for path in CONTRACT}


@pytest.mark.parametrize("path", CONTRACT)
def test_each_route_answers_with_exactly_the_agreed_fields(
    schema: dict[str, Any], path: str
) -> None:
    is_list, fields = CONTRACT[path]
    answer = schema["paths"][path]["get"]["responses"]["200"]["content"]
    data = _resolved(schema, answer["application/json"]["schema"])["properties"]["data"]
    if is_list:
        assert data["type"] == "array"
        data = data["items"]
    model = _resolved(schema, data)
    assert {k: _type_only(v) for k, v in model["properties"].items()} == fields
    # Always there, null included, so a platform can rely on each.
    assert set(model["required"]) == set(fields)
