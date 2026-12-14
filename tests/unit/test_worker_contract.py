"""The messages that wake deejaytools-worker-cog are the ones its contract
pins (tests/fixtures/worker_contract.json), and read as the fleet's queue
envelope."""

from __future__ import annotations

from typing import Any

import pytest
from mini_app_polis.api.contract.queue import QueueMessage

from api_deejaytools.services import worker_queue

from ..worker_contract import CONTRACT, mismatches

MESSAGES = CONTRACT["queue"]["messages"]


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("drive_job", worker_queue.drive_job_message("trash", "job-1")),
        ("folder_sweep", worker_queue.folder_sweep_message()),
    ],
)
def test_each_message_is_the_one_the_worker_reads(
    name: str, message: dict[str, Any]
) -> None:
    assert mismatches(message, MESSAGES[name]) == []
    envelope = QueueMessage[dict[str, Any]].model_validate(message)
    assert envelope.type == MESSAGES[name]["type"]
    assert envelope.version == QueueMessage.VERSION


def test_the_queue_is_the_one_the_worker_listens_on() -> None:
    assert CONTRACT["queue"]["message_group"] == worker_queue.MESSAGE_GROUP


def test_only_kinds_the_worker_runs_are_handed_over() -> None:
    # The worker learns a kind (the contract names it) before the API hands
    # it over.
    assert worker_queue.WORKER_KINDS <= set(CONTRACT["queue"]["drive_job_kinds"])


@pytest.mark.parametrize(
    ("value", "shape", "ok"),
    [
        (1, "integer", True),
        (True, "integer", False),
        ("x", "string", True),
        (None, None, True),
        ({"a": 1}, {"a": "integer"}, True),
        ({"a": 1, "b": 2}, {"a": "integer"}, False),
        ([{"a": "x"}], [{"a": "string"}], True),
        ([1], ["string"], False),
        ("v", "v", True),
    ],
)
def test_the_shape_check(value: Any, shape: Any, ok: bool) -> None:
    assert (mismatches(value, shape) == []) is ok
