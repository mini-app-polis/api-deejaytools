"""The OpenAPI document says what the API really does."""

from __future__ import annotations

from typing import Any

import pytest

from api_deejaytools.main import app


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    app.openapi_schema = None
    return app.openapi()


def _operations(schema: dict[str, Any]) -> list[dict[str, Any]]:
    return [op for path in schema["paths"].values() for op in path.values()]


def test_a_refused_request_is_advertised_as_400_not_422(schema: dict[str, Any]) -> None:
    assert not [
        op["operationId"] for op in _operations(schema) if "422" in op["responses"]
    ]
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    sync = schema["paths"]["/v1/auth/sync"]["post"]
    assert sync["responses"]["400"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorEnvelope"
    }


@pytest.mark.parametrize(
    ("path", "names"),
    [
        ("/v1/sessions", {"event_id"}),
        ("/v1/runs", {"session_id", "event_id", "limit"}),
        ("/v1/events/{id}/people", {"q"}),
    ],
)
def test_query_parameters_are_documented(
    schema: dict[str, Any], path: str, names: set[str]
) -> None:
    params = schema["paths"][path]["get"].get("parameters", [])
    assert {p["name"] for p in params if p["in"] == "query"} >= names


STAFF_ROLE_ENUM = ["coordinator", "dj", "routines", "event-manager"]


@pytest.mark.parametrize("method", ["put", "delete"])
def test_the_staff_routes_take_every_staff_role(
    schema: dict[str, Any], method: str
) -> None:
    op = schema["paths"]["/v1/events/{id}/staff/{user_id}/{role}"][method]
    (role,) = (p for p in op["parameters"] if p["name"] == "role")
    assert role["schema"]["enum"] == STAFF_ROLE_ENUM


def test_me_and_the_staff_list_name_every_staff_role(schema: dict[str, Any]) -> None:
    components = schema["components"]["schemas"]
    for name in ("EventRoleData", "StaffGrantData"):
        assert components[name]["properties"]["role"]["enum"] == STAFF_ROLE_ENUM


@pytest.mark.parametrize("suffix", ["", "/divisions", "/fx"])
def test_the_drive_folder_routes_name_their_own_scope(
    schema: dict[str, Any], suffix: str
) -> None:
    op = schema["paths"][f"/v1/events/{{id}}/drive-folder{suffix}"]["get"]
    assert "deejaytools.drive-folder.read" in op["description"]
    assert "deejaytools.queue.read" not in op["description"]


def test_a_session_division_has_a_state_in_place_of_the_flag(
    schema: dict[str, Any],
) -> None:
    components = schema["components"]["schemas"]
    for name in ("DivisionItem", "DivisionData"):
        props = components[name]["properties"]
        assert "is_priority" not in props
        state = props["state"]
        options = state.get("anyOf", [state])
        enums = [o["enum"] for o in options if "enum" in o]
        assert enums == [["priority", "standard", "not_eligible"]]


def test_an_audio_check_carries_waveform_rms_beside_its_peaks(
    schema: dict[str, Any],
) -> None:
    props = schema["components"]["schemas"]["AudioCheckData"]["properties"]
    for name in ("waveform_peaks", "waveform_rms"):
        options = props[name]["anyOf"]
        assert {"type": "null"} in options, name
        assert {"items": {"type": "number"}, "type": "array"} in options, name


def test_a_submission_may_ask_to_replace_the_callers_own(
    schema: dict[str, Any],
) -> None:
    props = schema["components"]["schemas"]["CreateSubmissionBody"]["properties"]
    assert {"type": "boolean"} in props["replace"]["anyOf"]
    post = schema["paths"]["/v1/event-song-submissions"]["post"]
    assert "details.submission" in post["description"]
    assert "can_replace" in post["description"]
