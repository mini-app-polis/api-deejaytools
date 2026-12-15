"""The in-process scheduler.

One pass (``run_tick``) advances session statuses, auto-fills the active queue
of every running floor trial, retries site feedback whose email failed
(``feedback_delivery``), posts the change feed of everyone quiet for a
minute (``activity_feed``), and finishes event purchases whose webhook never
came and emails their buyers (``event_purchases``).

The heavy work is deejaytools-worker-cog's (ADR-0020): song builds, Drive
jobs, song lengths, audio checks, the waveform backfill and the
deleted-event folder sweep. None of it runs here. The pass only wakes the
worker (``_wake_worker``): when a build, a Drive job or a song step is due,
it sends one message for it, and at most once per
``EVENT_FOLDER_SWEEP_INTERVAL_SECONDS`` it sends the folder sweep's. The
worker claims the work through ``routers/worker.py``.

The background loop runs a pass at startup and then every ``TICK_INTERVAL_MS``
(default 30 s); ``GET /internal/tick`` runs the same pass on demand. While
the service may sleep and nobody is using it, the loop skips its passes
(idle.py).

**When the loop runs.** Never with ``DISABLE_SCHEDULER=1`` (only
``"1"`` counts), and never when ``ENVIRONMENT`` is
``test``, so no test, and no suite that builds the app, ever starts a
background loop; tests drive ``run_tick`` directly. Only one scheduler may
run against the database (ADR-0007 point 5); this loop is that scheduler.

Several replicas are safe: session status updates are idempotent, the queue
fill locks each session row, feedback retries and event purchases are
claimed with SKIP LOCKED, the change feed is claimed under an advisory lock,
and a wake-up is deduplicated on the queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

import sentry_sdk
from mini_app_polis.logger import (
    LOG_FAILURE,
    LOG_START,
    LOG_WARNING,
    get_logger,
    with_log_prefix,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import idle
from ..config import Settings, get_settings
from ..database import get_sessionmaker
from . import (
    activity_feed,
    audio_checks,
    drive_jobs,
    event_purchases,
    feedback_delivery,
    notifications,
    session_tick,
    song_builds,
    song_lengths,
    song_waveforms,
    worker_queue,
)

logger = get_logger()

SHUTDOWN_GRACE_SECONDS = 5.0
"""How long shutdown waits for a pass in flight before cancelling it."""

EVENT_FOLDER_SWEEP_INTERVAL_SECONDS = 60 * 60
"""How often a pass wakes the worker for the deleted events' folder sweep:
the first pass, then the first pass an hour or more after the last one. The
sweep lists every event folder, so not on every tick."""

EVENT_FOLDER_SWEEP_LIMIT = 3
"""The most folders one sweep trashes; the worker's claim hands it this
limit. Each folder takes several Drive calls."""

EVENT_FOLDER_SWEEP_BACKLOG_SECONDS = 60
"""How soon the next sweep is due when the last one stopped at its limit, so
a backlog clears in minutes."""

_clock: Callable[[], float] = time.monotonic
_event_folder_sweep_at: float | None = None


def _event_folder_sweep_due() -> bool:
    """Whether this pass sweeps event folders; if so, the interval restarts."""
    global _event_folder_sweep_at
    now = _clock()
    if (
        _event_folder_sweep_at is not None
        and now - _event_folder_sweep_at < EVENT_FOLDER_SWEEP_INTERVAL_SECONDS
    ):
        return False
    _event_folder_sweep_at = now
    return True


def _event_folder_sweep_backlog() -> None:
    """The last sweep stopped at its limit: the next one is due in
    ``EVENT_FOLDER_SWEEP_BACKLOG_SECONDS``, not the full interval."""
    global _event_folder_sweep_at
    if _event_folder_sweep_at is not None:
        _event_folder_sweep_at -= (
            EVENT_FOLDER_SWEEP_INTERVAL_SECONDS - EVENT_FOLDER_SWEEP_BACKLOG_SECONDS
        )


def note_event_folder_sweep_backlog() -> None:
    """The worker's sweep stopped at its limit (routers/worker.py): the next
    one is due soon."""
    _event_folder_sweep_backlog()


def _session_factory() -> async_sessionmaker[AsyncSession]:
    """The app's sessionmaker, the one request handlers use."""
    return get_sessionmaker()


async def _wake_worker(
    db: AsyncSession,
    next_due: Callable[[AsyncSession], Awaitable[str | None]],
    message_type: str,
) -> None:
    """Send deejaytools-worker-cog one message when a song is due for a step
    or a build, deduplicated on the step and song, so a song still due next
    tick does not wake it twice within the queue's window."""
    song_id = await next_due(db)
    if song_id is not None:
        await worker_queue.send_async(
            worker_queue.song_message(message_type, song_id),
            f"{message_type.removeprefix('deejaytools.')}-{song_id}",
        )


async def run_tick() -> None:
    """One scheduler pass: session work, feedback email retries, the change
    feed, event purchases, then the worker's wake-ups. Never raises.

    The parts fail independently, in separate try blocks: a persistent
    failure in one must not stop the others. Each step gets its own fresh
    session.
    """
    maker = _session_factory()
    try:
        async with maker() as db:
            await session_tick.tick_session_statuses(db)
        async with maker() as db:
            await session_tick.fill_running_sessions(db)
    except Exception as exc:  # noqa: BLE001 - logged; the pass goes on
        logger.error(with_log_prefix(LOG_FAILURE, f"tick_failed: {exc!r}"))
        # Captured like the other steps, so the Discord report carries a
        # Sentry id to follow. Each step fails on every tick while its cause
        # lasts, so Discord hears once per run of failures
        # (report_fault_once); Sentry groups the repeats itself.
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", "sessions")
            event_id = sentry_sdk.capture_exception(exc)
        notifications.report_fault_once(
            "scheduler.sessions", "scheduler · sessions", exc, event_id=event_id
        )
    else:
        notifications.clear_fault("scheduler.sessions")

    try:
        # Before the Drive check: feedback email does not need Drive.
        async with maker() as db:
            await feedback_delivery.process_pending_feedback(db)
    except Exception as exc:  # noqa: BLE001 - logged and reported
        logger.error(with_log_prefix(LOG_FAILURE, f"feedback_tick_failed: {exc!r}"))
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", "feedback")
            event_id = sentry_sdk.capture_exception(exc)
        notifications.report_fault_once(
            "scheduler.feedback", "scheduler · feedback email", exc, event_id=event_id
        )
    else:
        notifications.clear_fault("scheduler.feedback")

    try:
        # Before the Drive check: the change feed does not need Drive.
        await activity_feed.post_due(maker)
    except Exception as exc:  # noqa: BLE001 - logged and reported
        logger.error(
            with_log_prefix(LOG_FAILURE, f"activity_feed_tick_failed: {exc!r}")
        )
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", "activity_feed")
            event_id = sentry_sdk.capture_exception(exc)
        notifications.report_fault_once(
            "scheduler.activity_feed",
            "scheduler · activity feed",
            exc,
            event_id=event_id,
        )
    else:
        notifications.clear_fault("scheduler.activity_feed")

    # Before the Drive check: a purchase does not need Drive. A payment found
    # here is emailed about in the same pass.
    try:
        async with maker() as db:
            await event_purchases.check_pending(db)
    except Exception as exc:  # noqa: BLE001 - logged and reported
        logger.error(
            with_log_prefix(LOG_FAILURE, f"event_purchases_tick_failed: {exc!r}")
        )
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", "event_purchases")
            event_id = sentry_sdk.capture_exception(exc)
        notifications.report_fault_once(
            "scheduler.event_purchases",
            "scheduler · event purchases",
            exc,
            event_id=event_id,
        )
    else:
        notifications.clear_fault("scheduler.event_purchases")

    try:
        async with maker() as db:
            await event_purchases.send_confirmations(db)
    except Exception as exc:  # noqa: BLE001 - logged and reported
        logger.error(
            with_log_prefix(LOG_FAILURE, f"event_purchase_emails_tick_failed: {exc!r}")
        )
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", "event_purchases")
            event_id = sentry_sdk.capture_exception(exc)
        notifications.report_fault_once(
            "scheduler.event_purchase_emails",
            "scheduler · event purchase emails",
            exc,
            event_id=event_id,
        )
    else:
        notifications.clear_fault("scheduler.event_purchase_emails")

    await _wake_for(
        "song_builds",
        "song builds",
        lambda db: _wake_worker(db, song_builds.next_due_song, worker_queue.SONG_BUILD),
    )
    await _wake_for("drive_jobs", "drive jobs", _wake_for_drive_job)
    await _wake_for(
        "song_lengths",
        "song lengths",
        lambda db: _wake_worker(
            db, song_lengths.next_due_song, worker_queue.SONG_LENGTH
        ),
    )
    await _wake_for(
        "audio_checks",
        "audio checks",
        lambda db: _wake_worker(
            db, audio_checks.next_due_song, worker_queue.AUDIO_CHECK
        ),
    )
    await _wake_for(
        "song_waveforms",
        "song waveforms",
        lambda db: _wake_worker(
            db, song_waveforms.next_due_song, worker_queue.WAVEFORM
        ),
    )

    if _event_folder_sweep_due():
        # The worker claims the sweep through /v1/worker/folder-sweep/claim.
        await worker_queue.send_async(
            worker_queue.folder_sweep_message(), f"folder-sweep-{int(time.time())}"
        )


async def _wake_for_drive_job(db: AsyncSession) -> None:
    """Wake the worker when a Drive job is due: a retry whose backoff ran
    out, a job whose lease did, or a new one whose own wake-up was not sent.
    A job not tried yet is deduplicated as its enqueue's message is (its
    id), a retry on its id and attempts."""
    due = await drive_jobs.next_due_job(db)
    if due is not None:
        kind, job_id, attempts = due
        await worker_queue.send_async(
            worker_queue.drive_job_message(kind, job_id),
            job_id if attempts == 0 else f"{job_id}-{attempts}",
        )


async def _wake_for(
    subsystem: str, label: str, wake: Callable[[AsyncSession], Awaitable[None]]
) -> None:
    """Run one wake-up in its own session, isolated and reported like every
    other step: a failure is logged, captured and posted once per run of
    failures."""
    try:
        async with _session_factory()() as db:
            await wake(db)
    except Exception as exc:  # noqa: BLE001 - logged and reported
        logger.error(with_log_prefix(LOG_FAILURE, f"{subsystem}_tick_failed: {exc!r}"))
        with sentry_sdk.new_scope() as scope:
            scope.set_level("error")
            scope.set_tag("subsystem", subsystem)
            event_id = sentry_sdk.capture_exception(exc)
        notifications.report_fault_once(
            f"scheduler.{subsystem}", f"scheduler · {label}", exc, event_id=event_id
        )
    else:
        notifications.clear_fault(f"scheduler.{subsystem}")


def scheduler_enabled(settings: Settings) -> bool:
    """Whether the background loop may run: not disabled, and not under test."""
    return not settings.DISABLE_SCHEDULER and settings.ENVIRONMENT != "test"


class Scheduler:
    """A background loop calling ``tick`` now and then every ``interval_ms``.

    A tick that comes due while the previous one is still running is skipped
    (overlap guard).
    """

    def __init__(
        self,
        interval_ms: int,
        tick: Callable[[], Awaitable[None]] | None = None,
        quiet: Callable[[], bool] = lambda: False,
    ) -> None:
        self.interval_ms = interval_ms
        #: True while passes should be skipped: the service may sleep (idle.py).
        self._quiet = quiet
        # Looked up per call, not bound here, so the pass is always the
        # module's current run_tick.
        self._tick = tick if tick is not None else (lambda: run_tick())
        self._running = False
        self._loop_task: asyncio.Task[None] | None = None
        self._tick_task: asyncio.Task[bool] | None = None

    @property
    def started(self) -> bool:
        """Whether the loop is running."""
        return self._loop_task is not None

    async def tick_once(self) -> bool:
        """Run one tick unless one is in flight; False when skipped."""
        if self._running:
            return False
        self._running = True
        try:
            await self._tick()
        finally:
            self._running = False
        return True

    def _fire(self) -> None:
        # Not awaited by the loop, so the interval keeps its cadence and a
        # slow pass is what the overlap guard sees.
        if self._running or self._quiet():
            return
        self._tick_task = asyncio.create_task(self.tick_once())

    async def _loop(self) -> None:
        while True:
            self._fire()
            await asyncio.sleep(self.interval_ms / 1000)

    def start(self) -> None:
        """Start the loop on the running event loop; the first tick runs now."""
        if self._loop_task is not None:
            return
        self._loop_task = asyncio.create_task(self._loop())
        logger.info(
            with_log_prefix(
                LOG_START, f"scheduler_started interval_ms={self.interval_ms}"
            )
        )

    async def stop(self) -> None:
        """Stop the loop, give a pass in flight a short grace, then cancel it."""
        if self._loop_task is None:
            return
        self._loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._loop_task
        self._loop_task = None
        tick = self._tick_task
        if tick is not None and not tick.done():
            try:
                await asyncio.wait_for(asyncio.shield(tick), SHUTDOWN_GRACE_SECONDS)
            except TimeoutError:
                tick.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tick
        logger.info(with_log_prefix(LOG_WARNING, "scheduler_stopped"))


def start_scheduler(settings: Settings | None = None) -> Scheduler | None:
    """Start the background loop if enabled; None when it is off."""
    settings = settings or get_settings()
    if not scheduler_enabled(settings):
        logger.info(
            with_log_prefix(
                LOG_WARNING,
                f"scheduler_disabled disable_scheduler={settings.DISABLE_SCHEDULER} "
                f"env={settings.ENVIRONMENT}",
            )
        )
        return None
    scheduler = Scheduler(settings.TICK_INTERVAL_MS, quiet=lambda: idle.quiet(settings))
    scheduler.start()
    return scheduler
