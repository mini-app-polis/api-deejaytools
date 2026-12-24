"""What the developer access routes may say of a key (ADR-0021): the key
itself in the answer that makes it and nowhere else, its hash never."""

from __future__ import annotations

from typing import Any

import pytest

from api_deejaytools.main import app
from api_deejaytools.routers.admin_developer_access import AdminAccessData
from api_deejaytools.routers.developer_access import (
    AccessData,
    KeyData,
    NewKeyData,
    _web_address,
)
from api_deejaytools.services.notifications import _one_line

ACCESS = {
    "platform_name",
    "platform_url",
    "purpose",
    "status",
    "requested_at",
    "decided_at",
}
ACCOUNT = {
    "user_id",
    "email",
    "first_name",
    "last_name",
    "key_count",
    "last_used_at",
}
KEY = {"id", "label", "created_at", "last_used_at"}


@pytest.mark.parametrize(
    ("model", "fields"),
    [
        (AccessData, ACCESS),
        (AdminAccessData, ACCESS | ACCOUNT),
        (KeyData, KEY),
        (NewKeyData, KEY | {"key"}),
    ],
)
def test_each_answer_has_exactly_these_fields(model: Any, fields: set[str]) -> None:
    schema = model.model_json_schema()
    assert set(schema["properties"]) == fields
    assert set(schema["required"]) == fields


def test_only_making_a_key_answers_with_one() -> None:
    app.openapi_schema = None
    schema = app.openapi()
    answering = [
        (method, path)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        for response in operation["responses"].values()
        if "NewKeyResponse" in str(response.get("content"))
    ]
    assert answering == [("post", "/v1/developer-access/keys")]


@pytest.mark.parametrize(
    "url",
    [
        "https://circuit.example/",
        "http://localhost:3000/a?b=c#d",
        "HTTPS://Circuit.example",
        "https://münchen.example/",
    ],
)
def test_a_web_address_is_kept_as_typed(url: str) -> None:
    assert _web_address(url) == url


def test_typed_text_is_one_escaped_line() -> None:
    assert _one_line(" a\r\n# b\u2028*c* ") == r"a # b \*c\*"
