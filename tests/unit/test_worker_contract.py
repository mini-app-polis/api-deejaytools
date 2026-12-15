"""The messages that wake deejaytools-worker-cog are the ones its contract
pins (tests/fixtures/worker_contract.json), and read as the fleet's queue
envelope."""

from __future__ import annotations

from typing import Any

import pytest
from mini_app_polis.api.contract.queue import QueueMessage
from pydantic import ValidationError

from api_deejaytools.routers.worker import (
    RESULTS,
    AudioCheckResult,
    CompleteBody,
    CopyResult,
    EventFxResult,
    FxOriginalResult,
    FxTaggedResult,
    MoveSharesResult,
    ShareFolderResult,
    SongBuildDoneBody,
    SongBuildFileBody,
    SongLengthResult,
    WaveformResult,
)
from api_deejaytools.services import worker_queue
from api_deejaytools.services.drive_jobs import processor

from ..worker_contract import CONTRACT, mismatches

MESSAGES = CONTRACT["queue"]["messages"]


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("drive_job", worker_queue.drive_job_message("trash", "job-1")),
        ("folder_sweep", worker_queue.folder_sweep_message()),
        (
            "song_length",
            worker_queue.song_message(worker_queue.SONG_LENGTH, "song-1"),
        ),
        (
            "audio_check",
            worker_queue.song_message(worker_queue.AUDIO_CHECK, "song-1"),
        ),
        ("waveform", worker_queue.song_message(worker_queue.WAVEFORM, "song-1")),
        (
            "song_build",
            worker_queue.song_message(worker_queue.SONG_BUILD, "song-1"),
        ),
    ],
)
def test_each_message_is_the_one_the_worker_reads(
    name: str, message: dict[str, Any]
) -> None:
    assert mismatches(message, MESSAGES[name]) == []
    envelope = QueueMessage[dict[str, Any]].model_validate(message)
    assert envelope.type == MESSAGES[name]["type"]
    assert envelope.version == QueueMessage.VERSION


@pytest.mark.parametrize("kind", sorted(worker_queue.WORKER_KINDS))
def test_every_kind_handed_over_wakes_the_worker_the_same_way(kind: str) -> None:
    message = worker_queue.drive_job_message(kind, "job-1")
    assert mismatches(message, MESSAGES["drive_job"]) == []
    assert message["payload"]["job_type"] == kind


def test_the_queue_is_the_one_the_worker_listens_on() -> None:
    assert CONTRACT["queue"]["message_group"] == worker_queue.MESSAGE_GROUP


def test_only_kinds_the_worker_runs_are_handed_over() -> None:
    # The worker learns a kind (the contract names it) before the API hands
    # it over.
    assert worker_queue.WORKER_KINDS <= set(CONTRACT["queue"]["drive_job_kinds"])


def test_every_kind_with_a_claim_context_is_handed_over() -> None:
    assert processor.CONTEXT_KINDS <= worker_queue.WORKER_KINDS


def test_a_completion_carries_a_copy_only_when_given() -> None:
    assert CompleteBody.model_validate({}).result is None
    result = CompleteBody.model_validate({"result": {"file_id": "f1"}}).result
    assert isinstance(result, CopyResult)
    assert (result.file_id, result.reused) == ("f1", False)


@pytest.mark.parametrize("result", [{}, {"file_id": ""}, {"file_id": 1}])
def test_a_copy_result_needs_its_file_id(result: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CompleteBody.model_validate({"result": result})


def test_every_share_kind_is_handed_over_with_a_claim_context() -> None:
    assert processor.SHARE_KINDS <= processor.CONTEXT_KINDS
    assert processor.SHARE_KINDS <= worker_queue.WORKER_KINDS


def test_every_kind_completed_with_a_result_is_handed_over() -> None:
    assert set(RESULTS) <= worker_queue.WORKER_KINDS


def test_a_folder_share_completion_carries_its_folder() -> None:
    result = CompleteBody.model_validate({"result": {"folder_id": "folder_1"}}).result
    assert isinstance(result, ShareFolderResult)
    assert result.folder_id == "folder_1"


def test_a_move_completion_carries_each_moved_share() -> None:
    result = CompleteBody.model_validate(
        {
            "result": {
                "moved": [
                    {"kind": "folder", "file_id": "folder_1", "removed": 1},
                    {
                        "kind": "song_file",
                        "file_id": "song_1",
                        "removed": 0,
                        "shared": True,
                    },
                ]
            }
        }
    ).result
    assert isinstance(result, MoveSharesResult)
    assert [(m.kind, m.removed, m.shared) for m in result.moved] == [
        ("folder", 1, None),
        ("song_file", 0, True),
    ]


@pytest.mark.parametrize(
    "result",
    [
        {"folder_id": ""},
        {"folder_id": "f", "file_id": "g"},
        {"moved": [{"kind": "file", "file_id": "f", "removed": 1}]},
        {"moved": [{"kind": "folder", "file_id": "f", "removed": -1}]},
        {"moved": [{"kind": "folder", "file_id": "", "removed": 1}]},
    ],
)
def test_a_share_result_is_exactly_one_kinds(result: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CompleteBody.model_validate({"result": result})


def test_every_fx_kind_is_handed_over_with_a_claim_context_and_a_result() -> None:
    assert processor.FX_KINDS <= processor.CONTEXT_KINDS
    assert processor.FX_KINDS <= worker_queue.WORKER_KINDS
    assert processor.FX_KINDS <= set(RESULTS)


def test_the_kinds_completed_with_a_result_are_the_ones_the_route_requires() -> None:
    assert set(RESULTS) == processor.RESULT_KINDS


@pytest.mark.parametrize(
    ("result", "model"),
    [
        ({"original_file_id": "f1"}, FxOriginalResult),
        ({"file_id": "f1", "tagged_with": "k", "replaces": ""}, FxTaggedResult),
        ({"file_id": "f1", "tagged_with": "k", "replaces": "f0"}, FxTaggedResult),
        (
            {"file_id": "f1", "folder_id": "d1", "source_file_id": "t1"},
            EventFxResult,
        ),
        ({"file_id": "f1"}, CopyResult),
        ({"folder_id": "d1"}, ShareFolderResult),
    ],
)
def test_each_result_reads_as_its_own_kinds(
    result: dict[str, Any], model: type
) -> None:
    # Each result has its own keys, so a body is never read as another
    # kind's: the route's 400 depends on it.
    assert type(CompleteBody.model_validate({"result": result}).result) is model


@pytest.mark.parametrize(
    "result",
    [
        {"original_file_id": ""},
        {"original_file_id": "f1", "file_id": "f2"},
        {"file_id": "f1", "tagged_with": ""},
        {"file_id": "f1", "tagged_with": "", "replaces": ""},
        {"file_id": "f1", "folder_id": "d1"},
        {"file_id": "f1", "folder_id": "", "source_file_id": "t1"},
    ],
)
def test_an_fx_result_is_exactly_one_kinds(result: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CompleteBody.model_validate({"result": result})


@pytest.mark.parametrize(
    "prefix", ["/v1/worker/drive-jobs/", "/v1/worker/song-builds/"]
)
def test_the_staged_bytes_route_is_pinned(prefix: str) -> None:
    staged = [
        i
        for i in CONTRACT["interactions"]
        if i["path"].startswith(prefix) and i["path"].endswith("/staged")
    ]
    assert {(i["method"], i["status"]) for i in staged} == {("GET", 200), ("GET", 409)}


def test_a_song_build_completion_may_leave_the_length_unread() -> None:
    assert SongBuildDoneBody.model_validate({}).duration_ms is None


def test_a_song_build_claim_hands_out_its_file_or_none() -> None:
    # The worker uploads only when the claim names no file (ADR-0001: a
    # retry never uploads twice); the contract pins both.
    claims = [
        i["data"]["claim"]["drive_file_id"]
        for i in CONTRACT["interactions"]
        if i["path"] == "/v1/worker/song-builds/claim"
        and i["status"] == 200
        and i["data"]["claim"] is not None
    ]
    assert sorted(claims, key=str) == [None, "string"]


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


@pytest.mark.parametrize(
    ("model", "name"),
    [
        (SongLengthResult, "complete a song length"),
        (AudioCheckResult, "complete an audio check"),
        (WaveformResult, "complete a waveform"),
        (SongBuildDoneBody, "complete a song build"),
        (SongBuildFileBody, "record a song build's Drive file"),
    ],
)
def test_each_song_steps_completion_reads_the_contracts_body(
    model: type[Any], name: str
) -> None:
    (interaction,) = (i for i in CONTRACT["interactions"] if i["name"] == name)
    assert (
        model.model_validate(interaction["body"]).model_dump() == (interaction["body"])
    )


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (SongLengthResult, {}),
        (SongLengthResult, {"duration_ms": 0}),
        (SongLengthResult, {"duration_ms": 1000, "unread": True}),
        (WaveformResult, {"waveform_peaks": [0.5], "waveform_rms": [0.1, 0.2]}),
        (WaveformResult, {"waveform_peaks": [], "waveform_rms": []}),
        (WaveformResult, {"waveform_peaks": [1.5], "waveform_rms": [0.1]}),
        (AudioCheckResult, {"ai_status": "checked"}),
        (AudioCheckResult, {"sample_rate_hz": 0}),
        (AudioCheckResult, {"waveform_peaks": [-0.1]}),
        (SongBuildFileBody, {}),
        (SongBuildFileBody, {"file_id": ""}),
        (SongBuildFileBody, {"file_id": "f1", "folder_id": "d1"}),
        (SongBuildDoneBody, {"duration_ms": 0}),
        (SongBuildDoneBody, {"duration_ms": 1000, "built": True}),
    ],
)
def test_a_song_steps_result_is_exactly_its_shape(
    model: type[Any], body: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(body)


def test_an_audio_check_result_is_the_checks_measurement() -> None:
    result = AudioCheckResult.model_validate(
        {
            "extension": "mp3",
            "codec": "mp3",
            "integrated_lufs": -9.5,
            "waveform_peaks": [0.5, 0.25],
            "waveform_rms": [0.3, 0.1],
        }
    )
    measured = result.measurement()
    assert measured.codec == "mp3"
    assert measured.integrated_lufs == -9.5
    assert measured.waveform_peaks == (0.5, 0.25)
    assert measured.waveform_rms == (0.3, 0.1)
    assert measured.error is None and measured.sample_rate_hz is None


def test_an_audio_check_result_may_carry_only_its_error() -> None:
    measured = AudioCheckResult.model_validate({"error": "ffmpeg timed out"})
    assert measured.measurement().error == "ffmpeg timed out"
    assert measured.extension is None
