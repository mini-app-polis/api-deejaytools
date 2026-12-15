"""Waking deejaytools-worker-cog: one message on its SQS FIFO queue.

The worker (ADR-0020) does the work handed to it through the routes in
``routers/worker.py``; the API keeps the rows, the claims and the leases. A
message only wakes the worker: the row is the job. So a send is best
effort, and a failed or skipped one leaves the work for the worker's next
claim, never lost.

Which work is the worker's is decided per job type by a switch, off unless
set (``WORKER_DRIVE_JOBS``, ``WORKER_FOLDER_SWEEP``, ``WORKER_SONG_LENGTHS``,
``WORKER_AUDIO_CHECKS``, ``WORKER_WAVEFORMS``, ``WORKER_SONG_BUILDS``). ``WORKER_KINDS`` are
the Drive job kinds ``WORKER_DRIVE_JOBS`` hands over; a kind joins it once
its runner is split into what the worker does and what the API records.

Every message is the fleet's queue envelope, ``{type, version, payload}``,
in one message group (the queue is FIFO with one group), deduplicated on the
job's id. The client is made as ``services.cloudwatch`` makes its own, with
the fleet's API identity (``EVALUATION_QUEUE_PRODUCER_*``).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import boto3
from mini_app_polis.environment import is_production
from mini_app_polis.logger import LOG_FAILURE, LOG_WARNING, get_logger, with_log_prefix
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings

logger = get_logger()

WORKER_KINDS: frozenset[str] = frozenset(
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
"""The Drive job kinds ``WORKER_DRIVE_JOBS`` hands to the worker."""

MESSAGE_GROUP = "deejaytools-worker"
MESSAGE_VERSION = 1
DRIVE_JOB = "deejaytools.drive-job"
FOLDER_SWEEP = "deejaytools.folder-sweep"
SONG_LENGTH = "deejaytools.song-length"
AUDIO_CHECK = "deejaytools.audio-check"
WAVEFORM = "deejaytools.waveform"
SONG_BUILD = "deejaytools.song-build"

#: The fleet's AWS account and the worker's queue, which infra declares. In
#: production an unset ``DEEJAYTOOLS_WORKER_QUEUE_URL`` resolves to this
#: queue, as api-kaianolevine-com resolves its cogs' queues; elsewhere it
#: stays unset (no development queue exists).
AWS_ACCOUNT_ID = "400200465748"
QUEUE_NAME = "deejaytools-worker-jobs.fifo"

_client: Any = None
_unset_logged = False
_pending: set[asyncio.Task[bool]] = set()


def worker_kinds(settings: Settings | None = None) -> frozenset[str]:
    """The Drive job kinds the worker runs now: none while the switch is off."""
    settings = settings or get_settings()
    return WORKER_KINDS if settings.WORKER_DRIVE_JOBS else frozenset()


def drive_job_message(kind: str, job_id: str) -> dict[str, Any]:
    """The message that wakes the worker for one Drive job."""
    return {
        "type": DRIVE_JOB,
        "version": MESSAGE_VERSION,
        "payload": {"job_type": kind, "job_id": job_id},
    }


def folder_sweep_message() -> dict[str, Any]:
    """The message that wakes the worker for the deleted-event folder sweep."""
    return {
        "type": FOLDER_SWEEP,
        "version": MESSAGE_VERSION,
        "payload": {"job_type": "folder_sweep"},
    }


def song_message(type_: str, song_id: str) -> dict[str, Any]:
    """The message that wakes the worker for a song step (``SONG_LENGTH``,
    ``AUDIO_CHECK``, ``WAVEFORM`` or ``SONG_BUILD``) with ``song_id`` due."""
    return {
        "type": type_,
        "version": MESSAGE_VERSION,
        "payload": {
            "job_type": type_.removeprefix("deejaytools.").replace("-", "_"),
            "song_id": song_id,
        },
    }


def client_factory(settings: Settings) -> Any:
    """An SQS client for this API's region, as ``cloudwatch.client_factory``
    makes its own; with no key configured, boto3's default chain applies."""
    credentials: dict[str, str] = {}
    if (
        settings.EVALUATION_QUEUE_PRODUCER_KEY_ID
        and settings.EVALUATION_QUEUE_PRODUCER_SECRET
    ):
        credentials = {
            "aws_access_key_id": settings.EVALUATION_QUEUE_PRODUCER_KEY_ID,
            "aws_secret_access_key": settings.EVALUATION_QUEUE_PRODUCER_SECRET,
        }
    return boto3.client("sqs", region_name=settings.AWS_REGION, **credentials)


def reset() -> None:
    """Forget the client and the logged-once state (tests)."""
    global _client, _unset_logged
    _client = None
    _unset_logged = False


def queue_url(settings: Settings) -> str | None:
    """The queue to send to: the setting, else production's queue in
    production, else None."""
    configured = (settings.DEEJAYTOOLS_WORKER_QUEUE_URL or "").strip()
    if configured:
        return configured
    if is_production():
        return (
            f"https://sqs.{settings.AWS_REGION}.amazonaws.com/"
            f"{AWS_ACCOUNT_ID}/{QUEUE_NAME}"
        )
    return None


def send(message: dict[str, Any], dedup_id: str) -> bool:
    """Send one message; True when it was sent. Never raises.

    With no queue (:func:`queue_url`) nothing is sent, logged once. A failed send is logged: the worker finds the work on its next
    claim.
    """
    global _client, _unset_logged
    settings = get_settings()
    url = queue_url(settings)
    if not url:
        if not _unset_logged:
            _unset_logged = True
            logger.warning(
                with_log_prefix(
                    LOG_WARNING,
                    "worker_queue_unset: DEEJAYTOOLS_WORKER_QUEUE_URL is unset; "
                    "the worker finds its work on its next claim",
                )
            )
        return False
    try:
        if _client is None:
            _client = client_factory(settings)
        _client.send_message(
            QueueUrl=url,
            MessageBody=json.dumps(message),
            MessageGroupId=MESSAGE_GROUP,
            MessageDeduplicationId=dedup_id,
        )
    except Exception as exc:  # noqa: BLE001 - the row is the job; see above
        logger.error(
            with_log_prefix(
                LOG_FAILURE,
                f"worker_queue_send_failed type={message.get('type')} "
                f"dedup={dedup_id}: {exc!r}",
            )
        )
        return False
    return True


async def send_async(message: dict[str, Any], dedup_id: str) -> bool:
    """``send``, off the event loop."""
    return await asyncio.to_thread(send, message, dedup_id)


def send_after_commit(
    session: AsyncSession, message: dict[str, Any], dedup_id: str
) -> None:
    """Send ``message`` once ``session`` next commits, so the worker is never
    woken for a row that is not there yet. The send runs in the background;
    ``wait_for_sends`` awaits the ones in flight."""

    def _after_commit(_session: Any) -> None:
        send_in_background(message, dedup_id)

    event.listen(session.sync_session, "after_commit", _after_commit, once=True)


def send_in_background(message: dict[str, Any], dedup_id: str) -> None:
    """Send ``message`` without waiting for it, for a row already committed;
    ``wait_for_sends`` awaits the ones in flight."""
    task = asyncio.get_running_loop().create_task(send_async(message, dedup_id))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def wait_for_sends() -> None:
    """Await every send still in flight (tests, shutdown)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)
