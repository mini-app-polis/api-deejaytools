"""Waking deejaytools-worker-cog: which kinds are its, the messages, and the
best-effort send (services/worker_queue.py, ADR-0020)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, get_args

import pytest

from api_deejaytools.config import Settings, get_settings
from api_deejaytools.services import worker_queue
from api_deejaytools.services.drive_jobs import DriveJobKind

QUEUE_URL = (
    "https://sqs.us-east-1.amazonaws.com/123456789012/deejaytools-worker-jobs.fifo"
)


class FakeSqs:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("sqs down")
        self.sent.append(kwargs)
        return {"MessageId": "m-1"}


class Logs:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def warning(self, msg: str, *a: Any, **k: Any) -> None:
        self.lines.append(("warning", msg))

    def error(self, msg: str, *a: Any, **k: Any) -> None:
        self.lines.append(("error", msg))


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    worker_queue.reset()
    yield
    worker_queue.reset()


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> Logs:
    logs = Logs()
    monkeypatch.setattr(worker_queue, "logger", logs)
    return logs


@pytest.fixture
def sqs(monkeypatch: pytest.MonkeyPatch) -> FakeSqs:
    fake = FakeSqs()
    monkeypatch.setattr(worker_queue, "client_factory", lambda settings: fake)
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WORKER_QUEUE_URL", QUEUE_URL)
    return fake


def test_no_kind_is_the_workers_while_the_switch_is_off() -> None:
    settings = Settings.model_construct(WORKER_DRIVE_JOBS=False)
    assert worker_queue.worker_kinds(settings) == frozenset()


def test_the_switch_hands_over_the_worker_kinds() -> None:
    settings = Settings.model_construct(WORKER_DRIVE_JOBS=True)
    assert worker_queue.worker_kinds(settings) == frozenset(
        {
            "trash",
            "copy",
            "rename",
            "move",
            "share_event_folder",
            "unshare_event_folder",
            "share_song",
            "move_user_shares",
            "build_fx_song",
            "retag_fx_song",
            "place_event_fx",
        }
    )


def test_every_drive_job_kind_is_handed_over() -> None:
    assert worker_queue.WORKER_KINDS == frozenset(get_args(DriveJobKind))


def test_the_switches_are_off_by_default() -> None:
    fields = Settings.model_fields
    assert fields["WORKER_DRIVE_JOBS"].default is False
    assert fields["WORKER_FOLDER_SWEEP"].default is False
    assert fields["WORKER_SONG_LENGTHS"].default is False
    assert fields["WORKER_AUDIO_CHECKS"].default is False
    assert fields["WORKER_WAVEFORMS"].default is False
    assert fields["WORKER_SONG_BUILDS"].default is False
    assert fields["DEEJAYTOOLS_WORKER_QUEUE_URL"].default is None


def test_a_send_goes_to_the_fifo_queue_in_one_group(sqs: FakeSqs) -> None:
    message = worker_queue.drive_job_message("trash", "job-1")
    assert worker_queue.send(message, "job-1") is True
    assert sqs.sent == [
        {
            "QueueUrl": QUEUE_URL,
            "MessageBody": json.dumps(message),
            "MessageGroupId": "deejaytools-worker",
            "MessageDeduplicationId": "job-1",
        }
    ]


def test_no_queue_url_sends_nothing_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, logs: Logs
) -> None:
    monkeypatch.setattr(get_settings(), "DEEJAYTOOLS_WORKER_QUEUE_URL", None)
    monkeypatch.setattr(
        worker_queue, "client_factory", lambda settings: pytest.fail("no client")
    )
    message = worker_queue.folder_sweep_message()
    assert worker_queue.send(message, "a") is False
    assert worker_queue.send(message, "b") is False
    assert [m for _, m in logs.lines if "worker_queue_unset" in m] != []
    assert len(logs.lines) == 1


def test_production_resolves_the_queue_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_QUEUE_URL", None)
    monkeypatch.setattr(worker_queue, "is_production", lambda: True)
    assert worker_queue.queue_url(settings) == (
        f"https://sqs.{settings.AWS_REGION}.amazonaws.com/"
        "400200465748/deejaytools-worker-jobs.fifo"
    )
    monkeypatch.setattr(worker_queue, "is_production", lambda: False)
    assert worker_queue.queue_url(settings) is None
    monkeypatch.setattr(settings, "DEEJAYTOOLS_WORKER_QUEUE_URL", QUEUE_URL)
    assert worker_queue.queue_url(settings) == QUEUE_URL


def test_a_failed_send_is_logged_never_raised(sqs: FakeSqs, logs: Logs) -> None:
    sqs.fail = True
    assert worker_queue.send(worker_queue.folder_sweep_message(), "x") is False
    assert logs.lines[0][0] == "error"
    assert "worker_queue_send_failed" in logs.lines[0][1]


async def test_send_async_sends_off_the_loop(sqs: FakeSqs) -> None:
    assert await worker_queue.send_async(worker_queue.folder_sweep_message(), "s")
    assert sqs.sent[0]["MessageDeduplicationId"] == "s"


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        worker_queue.boto3,
        "client",
        lambda service, **kw: calls.append((service, kw)) or object(),
    )
    return calls


def test_the_client_uses_the_producer_key(
    made: list[tuple[str, dict[str, Any]]],
) -> None:
    settings = Settings.model_construct(
        AWS_REGION="us-east-2",
        EVALUATION_QUEUE_PRODUCER_KEY_ID="AKIA_TEST",
        EVALUATION_QUEUE_PRODUCER_SECRET="secret",
    )
    worker_queue.client_factory(settings)
    assert made == [
        (
            "sqs",
            {
                "region_name": "us-east-2",
                "aws_access_key_id": "AKIA_TEST",
                "aws_secret_access_key": "secret",
            },
        )
    ]


def test_without_a_key_the_default_chain_applies(
    made: list[tuple[str, dict[str, Any]]],
) -> None:
    settings = Settings.model_construct(
        AWS_REGION="us-east-1",
        EVALUATION_QUEUE_PRODUCER_KEY_ID=None,
        EVALUATION_QUEUE_PRODUCER_SECRET=None,
    )
    worker_queue.client_factory(settings)
    assert made == [("sqs", {"region_name": "us-east-1"})]


@pytest.mark.parametrize(
    ("message_type", "job_type"),
    [
        (worker_queue.SONG_LENGTH, "song_length"),
        (worker_queue.AUDIO_CHECK, "audio_check"),
        (worker_queue.WAVEFORM, "waveform"),
        (worker_queue.SONG_BUILD, "song_build"),
    ],
)
def test_a_song_step_message_names_its_step_and_song(
    message_type: str, job_type: str
) -> None:
    assert worker_queue.song_message(message_type, "song-1") == {
        "type": message_type,
        "version": worker_queue.MESSAGE_VERSION,
        "payload": {"job_type": job_type, "song_id": "song-1"},
    }
