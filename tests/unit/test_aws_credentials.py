"""Which AWS key the boto3 clients use."""

from __future__ import annotations

import pytest

from api_deejaytools.config import Settings
from api_deejaytools.services.aws_credentials import aws_credentials

OWN = {"aws_access_key_id": "AKIA_OWN", "aws_secret_access_key": "own"}
SHARED = {"aws_access_key_id": "AKIA_SHARED", "aws_secret_access_key": "shared"}


@pytest.mark.parametrize(
    ("own", "shared", "expected"),
    [
        (("AKIA_OWN", "own"), ("AKIA_SHARED", "shared"), OWN),
        (("AKIA_OWN", "own"), (None, None), OWN),
        # Doppler holds a new name empty until its first key is made.
        (("", ""), ("AKIA_SHARED", "shared"), SHARED),
        (("AKIA_OWN", ""), ("AKIA_SHARED", "shared"), SHARED),
        ((None, None), ("AKIA_SHARED", None), {}),
        ((None, None), (None, None), {}),
    ],
)
def test_its_own_whole_key_comes_first_then_the_shared_one(
    own: tuple[str | None, str | None],
    shared: tuple[str | None, str | None],
    expected: dict[str, str],
) -> None:
    settings = Settings.model_construct(
        DEEJAYTOOLS_QUEUE_PRODUCER_KEY_ID=own[0],
        DEEJAYTOOLS_QUEUE_PRODUCER_SECRET=own[1],
        EVALUATION_QUEUE_PRODUCER_KEY_ID=shared[0],
        EVALUATION_QUEUE_PRODUCER_SECRET=shared[1],
    )
    assert aws_credentials(settings) == expected
