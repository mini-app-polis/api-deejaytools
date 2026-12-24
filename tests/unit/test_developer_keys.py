"""Reading a presented developer key (developer_keys.read_key, ADR-0021)."""

from __future__ import annotations

import hashlib

import pytest
from identity.errors import CredentialInvalid

from api_deejaytools.developer_keys import read_key

ID = "0123456789abcdef"
# A secret may hold the separator itself.
KEY = f"djt_{ID}_{'a_-B' * 10}xyz"


def test_the_id_and_the_hash_of_the_whole_key_are_read() -> None:
    presented = read_key(KEY)
    assert presented.key_id == ID
    assert presented.key_hash == hashlib.sha256(KEY.encode()).hexdigest()
    assert presented.key_hash not in repr(presented)


@pytest.mark.parametrize(
    "credential",
    [
        "",
        "djt_",
        KEY[:-1],
        KEY + "x",
        KEY + "\n",
        " " + KEY,
        KEY.replace("djt_", "DJT_"),
        KEY.replace(ID, ID.upper()),
        KEY.replace(ID, "0123456789abcde\x00"),
        KEY[:-1] + "é",
        "header.payload.signature",
    ],
)
def test_anything_else_is_refused_and_not_repeated(credential: str) -> None:
    with pytest.raises(CredentialInvalid) as refused:
        read_key(credential)
    assert str(refused.value) == "not a developer key"
