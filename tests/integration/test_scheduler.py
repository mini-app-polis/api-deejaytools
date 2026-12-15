"""The scheduler (services/scheduler.py): one pass, the loop, and when it runs."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from api_deejaytools import main
from api_deejaytools.config import Settings, get_settings
from api_deejaytools.services import (
    activity_feed,
    audio_checks,
    drive_jobs,
    event_purchases,
    feedback_delivery,
    scheduler,
    session_tick,
    song_builds,
    song_lengths,
    song_waveforms,
    worker_queue,
)

# --- fakes ----------------------------------------------------------------------


class FakeSession:
    def __init__(self, n: int) -> None:
        self.n = n
        self.closed = False


class FakeMaker:
    """Hands out numbered sessions, so each step's session can be told apart."""

    def __init__(self) -> None:
        self.made: list[FakeSession] = []

    def __call__(self) -> Any:
        @contextlib.asynccontextmanager
        async def cm() -> AsyncIterator[FakeSession]:
            s = FakeSession(len(self.made))
            self.made.append(s)
            try:
                yield s
            finally:
                s.closed = True

        return cm()


class Logs:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def info(self, m: str, *a: Any, **k: Any) -> None:
        self.lines.append(("info", m))

    def warning(self, m: str, *a: Any, **k: Any) -> None:
        self.lines.append(("warning", m))

    def error(self, m: str, *a: Any, **k: Any) -> None:
        self.lines.append(("error", m))


class Sentry:
    def __init__(self) -> None:
        self.captured: list[tuple[BaseException, dict[str, str]]] = []
        self.tags: dict[str, str] = {}

    @contextlib.contextmanager
    def new_scope(self) -> Iterator[Any]:
        outer = self

        class S:
            def set_level(self, level: str) -> None:
                outer.tags["level"] = level

            def set_tag(self, k: str, v: str) -> None:
                outer.tags[k] = v

        yield S()

    def capture_exception(self, exc: BaseException) -> None:
        self.captured.append((exc, dict(self.tags)))


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the ten steps with recorders; each can be told to raise. The
    event folder sweep is due on the first pass."""
    state: dict[str, Any] = {"calls": [], "raise": set(), "maker": FakeMaker()}

    state["swept"] = []

    def step(name: str) -> Any:
        async def run(db: FakeSession, **kwargs: Any) -> Any:
            state["calls"].append((name, db.n))
            if name in state["raise"]:
                raise RuntimeError(f"{name} broke")
            if name == "sweep":
                state["sweep_kwargs"] = kwargs
                return state["swept"]
            return 0

        return run

    async def feed(maker: FakeMaker, **kwargs: Any) -> int:
        async with maker() as db:
            return await step("feed")(db)

    monkeypatch.setattr(activity_feed, "post_due", feed)
    monkeypatch.setattr(session_tick, "tick_session_statuses", step("statuses"))
    monkeypatch.setattr(session_tick, "fill_running_sessions", step("fill"))
    monkeypatch.setattr(feedback_delivery, "process_pending_feedback", step("feedback"))
    monkeypatch.setattr(event_purchases, "check_pending", step("purchases"))
    monkeypatch.setattr(event_purchases, "send_confirmations", step("receipts"))
    monkeypatch.setattr(song_builds, "process_song_uploads", step("builds"))
    monkeypatch.setattr(drive_jobs, "process_drive_jobs", step("drive"))
    monkeypatch.setattr(drive_jobs, "sweep_event_folders", step("sweep"))
    monkeypatch.setattr(song_lengths, "measure_song_lengths", step("lengths"))
    monkeypatch.setattr(audio_checks, "check_songs", step("audio"))
    monkeypatch.setattr(song_waveforms, "backfill_waveforms", step("waveforms"))
    monkeypatch.setattr(scheduler, "_event_folder_sweep_at", None)
    monkeypatch.setattr(scheduler, "_session_factory", lambda: state["maker"])
    monkeypatch.setattr(scheduler.drive, "drive_configured", lambda: True)
    state["logs"] = Logs()
    state["sentry"] = Sentry()
    monkeypatch.setattr(scheduler, "logger", state["logs"])
    monkeypatch.setattr(scheduler, "sentry_sdk", state["sentry"])
    return state


# --- run_tick -------------------------------------------------------------------


async def test_tick_runs_sessions_then_drive_each_in_its_own_session(
    steps: dict[str, Any],
) -> None:
    await scheduler.run_tick()
    assert steps["calls"] == [
        ("statuses", 0),
        ("fill", 1),
        ("feedback", 2),
        ("feed", 3),
        ("purchases", 4),
        ("receipts", 5),
        ("builds", 6),
        ("drive", 7),
        ("lengths", 8),
        ("audio", 9),
        ("waveforms", 10),
        ("sweep", 11),
    ]
    assert all(s.closed for s in steps["maker"].made)


async def test_session_failure_does_not_stop_drive_work(steps: dict[str, Any]) -> None:
    steps["raise"].add("statuses")
    await scheduler.run_tick()
    # The session steps share one try block.
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "tick_failed" in errors[0]
    assert "drive_jobs_tick_failed" not in errors[0]
    # Reported like the other steps, so its Discord fault has a Sentry id.
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "statuses broke"
    assert tags == {"level": "error", "subsystem": "sessions"}


async def test_drive_failure_is_logged_and_reported(steps: dict[str, Any]) -> None:
    steps["raise"].add("drive")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "drive_jobs_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "drive broke"
    assert tags == {"level": "error", "subsystem": "drive_jobs"}


async def test_build_failure_is_isolated_and_reported(steps: dict[str, Any]) -> None:
    steps["raise"].add("builds")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "song_builds_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "builds broke"
    assert tags == {"level": "error", "subsystem": "song_builds"}


async def test_song_length_failure_is_isolated_and_reported(
    steps: dict[str, Any],
) -> None:
    steps["raise"].add("lengths")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "song_lengths_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "lengths broke"
    assert tags == {"level": "error", "subsystem": "song_lengths"}


async def test_audio_check_failure_is_isolated_and_reported(
    steps: dict[str, Any],
) -> None:
    steps["raise"].add("audio")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "audio_checks_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "audio broke"
    assert tags == {"level": "error", "subsystem": "audio_checks"}


async def test_waveform_backfill_failure_is_isolated_and_reported(
    steps: dict[str, Any],
) -> None:
    steps["raise"].add("waveforms")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "song_waveforms_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "waveforms broke"
    assert tags == {"level": "error", "subsystem": "song_waveforms"}


async def test_feedback_failure_is_isolated_and_reported(
    steps: dict[str, Any],
) -> None:
    steps["raise"].add("feedback")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "feedback_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "feedback broke"
    assert tags == {"level": "error", "subsystem": "feedback"}


async def test_activity_feed_failure_is_isolated_and_reported(
    steps: dict[str, Any],
) -> None:
    steps["raise"].add("feed")
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "activity_feed_tick_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "feed broke"
    assert tags == {"level": "error", "subsystem": "activity_feed"}


async def test_both_halves_failing_never_raises(steps: dict[str, Any]) -> None:
    steps["raise"].update(
        {
            "fill",
            "feedback",
            "feed",
            "builds",
            "drive",
            "lengths",
            "audio",
            "waveforms",
            "sweep",
        }
    )
    await scheduler.run_tick()
    assert [c[0] for c in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "builds",
        "drive",
        "lengths",
        "audio",
        "waveforms",
        "sweep",
    ]


async def test_event_folder_sweep_runs_at_most_once_an_interval(
    steps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(scheduler, "_clock", lambda: now[0])
    await scheduler.run_tick()
    now[0] += scheduler.EVENT_FOLDER_SWEEP_INTERVAL_SECONDS - 1
    await scheduler.run_tick()
    now[0] += 1
    await scheduler.run_tick()
    sweeps = [c for c in steps["calls"] if c[0] == "sweep"]
    assert len(sweeps) == 2
    assert [c[0] for c in steps["calls"]].count("drive") == 3


async def test_a_sweep_at_its_limit_is_due_again_soon(
    steps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(scheduler, "_clock", lambda: now[0])
    # A backlog: the sweep trashes as many as it may.
    steps["swept"] = ["folder"] * scheduler.EVENT_FOLDER_SWEEP_LIMIT
    await scheduler.run_tick()
    assert steps["sweep_kwargs"] == {"limit": scheduler.EVENT_FOLDER_SWEEP_LIMIT}
    now[0] += scheduler.EVENT_FOLDER_SWEEP_BACKLOG_SECONDS - 1
    await scheduler.run_tick()
    now[0] += 1
    await scheduler.run_tick()
    # The backlog is cleared: back to the full interval.
    steps["swept"] = []
    now[0] += scheduler.EVENT_FOLDER_SWEEP_BACKLOG_SECONDS
    await scheduler.run_tick()
    sweeps = [c for c in steps["calls"] if c[0] == "sweep"]
    assert len(sweeps) == 3


async def test_event_folder_sweep_failure_is_logged_and_reported(
    steps: dict[str, Any],
) -> None:
    steps["raise"].add("sweep")
    await scheduler.run_tick()
    errors = [m for lvl, m in steps["logs"].lines if lvl == "error"]
    assert len(errors) == 1 and "event_folder_sweep_failed" in errors[0]
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "sweep broke"
    assert tags == {"level": "error", "subsystem": "drive_folders"}


async def test_a_sweep_handed_to_the_worker_wakes_it_instead(
    steps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[dict[str, Any], str]] = []

    async def fake_send(message: dict[str, Any], dedup_id: str) -> bool:
        sent.append((message, dedup_id))
        return True

    monkeypatch.setattr(worker_queue, "send_async", fake_send)
    monkeypatch.setattr(get_settings(), "WORKER_FOLDER_SWEEP", True)
    await scheduler.run_tick()
    assert "sweep" not in [c[0] for c in steps["calls"]]
    ((message, dedup_id),) = sent
    assert message == worker_queue.folder_sweep_message()
    assert dedup_id.startswith("folder-sweep-")


SONG_STEPS = [
    ("WORKER_SONG_LENGTHS", song_lengths, "lengths", worker_queue.SONG_LENGTH),
    ("WORKER_AUDIO_CHECKS", audio_checks, "audio", worker_queue.AUDIO_CHECK),
    ("WORKER_WAVEFORMS", song_waveforms, "waveforms", worker_queue.WAVEFORM),
    ("WORKER_SONG_BUILDS", song_builds, "builds", worker_queue.SONG_BUILD),
]


@pytest.mark.parametrize(
    ("switch", "module", "step", "message_type"),
    SONG_STEPS,
    ids=[s[2] for s in SONG_STEPS],
)
@pytest.mark.parametrize("due", ["song-1", None])
async def test_a_song_step_handed_to_the_worker_wakes_it_when_a_song_is_due(
    steps: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    module: Any,
    step: str,
    message_type: str,
    due: str | None,
) -> None:
    sent: list[tuple[dict[str, Any], str]] = []

    async def fake_send(message: dict[str, Any], dedup_id: str) -> bool:
        sent.append((message, dedup_id))
        return True

    async def next_due(db: Any) -> str | None:
        steps["calls"].append((f"{step}-due", db.n))
        return due

    monkeypatch.setattr(worker_queue, "send_async", fake_send)
    monkeypatch.setattr(module, "next_due_song", next_due)
    monkeypatch.setattr(get_settings(), switch, True)
    await scheduler.run_tick()
    names = [c[0] for c in steps["calls"]]
    # The step does not run here; the other song steps still do.
    assert step not in names and f"{step}-due" in names
    assert {"lengths", "audio", "waveforms"} - {step} <= set(names)
    if due is None:
        assert sent == []
    else:
        ((message, dedup_id),) = sent
        assert message == worker_queue.song_message(message_type, "song-1")
        assert dedup_id == f"{message_type.removeprefix('deejaytools.')}-song-1"


async def test_a_failed_wake_up_is_reported_as_the_steps_failure(
    steps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def next_due(db: Any) -> str | None:
        raise RuntimeError("lengths broke")

    monkeypatch.setattr(song_lengths, "next_due_song", next_due)
    monkeypatch.setattr(get_settings(), "WORKER_SONG_LENGTHS", True)
    await scheduler.run_tick()
    ((exc, tags),) = steps["sentry"].captured
    assert str(exc) == "lengths broke"
    assert tags["subsystem"] == "song_lengths"


def test_the_worker_backlog_brings_the_next_sweep_forward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scheduler, "_event_folder_sweep_at", 5000.0)
    scheduler.note_event_folder_sweep_backlog()
    assert scheduler._event_folder_sweep_at == 5000.0 - (
        scheduler.EVENT_FOLDER_SWEEP_INTERVAL_SECONDS
        - scheduler.EVENT_FOLDER_SWEEP_BACKLOG_SECONDS
    )


# --- the loop -------------------------------------------------------------------


async def test_drive_work_waits_when_drive_is_not_configured(
    steps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Failing them would burn their retries before Drive is configured.
    monkeypatch.setattr(scheduler.drive, "drive_configured", lambda: False)
    monkeypatch.setattr(scheduler, "_drive_skip_logged", False)
    await scheduler.run_tick()
    await scheduler.run_tick()
    # Feedback email and the change feed do not need Drive, so they still run.
    assert [name for name, _ in steps["calls"]] == [
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
        "statuses",
        "fill",
        "feedback",
        "feed",
        "purchases",
        "receipts",
    ]
    warnings = [m for level, m in steps["logs"].lines if level == "warning"]
    assert len(warnings) == 1 and "drive_work_skipped" in warnings[0]  # once


async def test_overlap_guard_skips_a_tick_while_one_runs() -> None:
    gate = asyncio.Event()
    runs = 0

    async def slow() -> None:
        nonlocal runs
        runs += 1
        await gate.wait()

    s = scheduler.Scheduler(1000, tick=slow)
    first = asyncio.create_task(s.tick_once())
    await asyncio.sleep(0)
    assert await s.tick_once() is False
    gate.set()
    assert await first is True
    assert await s.tick_once() is True
    assert runs == 2


async def test_loop_ticks_at_start_and_on_the_interval_without_overlap() -> None:
    gate = asyncio.Event()
    starts = 0

    async def tick() -> None:
        nonlocal starts
        starts += 1
        await gate.wait()

    s = scheduler.Scheduler(10, tick=tick)
    s.start()
    await asyncio.sleep(0.005)
    assert starts == 1  # the startup pass, without waiting an interval
    await asyncio.sleep(0.06)
    assert starts == 1  # several intervals passed; all skipped while it ran
    gate.set()
    await asyncio.sleep(0.05)
    assert starts >= 2
    await s.stop()
    assert not s.started
    after = starts
    await asyncio.sleep(0.05)
    assert starts == after


async def test_stop_waits_briefly_then_cancels_a_hung_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scheduler, "SHUTDOWN_GRACE_SECONDS", 0.05)
    cancelled = asyncio.Event()

    async def hung() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    s = scheduler.Scheduler(1000, tick=hung)
    s.start()
    await asyncio.sleep(0.01)
    await asyncio.wait_for(s.stop(), 1)
    assert cancelled.is_set()


async def test_stop_lets_a_quick_tick_finish() -> None:
    finished = asyncio.Event()

    async def quick() -> None:
        await asyncio.sleep(0.02)
        finished.set()

    s = scheduler.Scheduler(1000, tick=quick)
    s.start()
    await asyncio.sleep(0.005)
    await s.stop()
    assert finished.is_set()


async def test_default_tick_is_run_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = asyncio.Event()

    async def fake() -> None:
        ran.set()

    monkeypatch.setattr(scheduler, "run_tick", fake)
    assert await scheduler.Scheduler(1000).tick_once() is True
    assert ran.is_set()


# --- when it runs ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "disabled"),
    [("1", True), ("0", False), ("true", False), ("", False), (" 1", False)],
)
def test_disable_scheduler_is_on_only_for_exactly_1(
    monkeypatch: pytest.MonkeyPatch, raw: str, disabled: bool
) -> None:
    monkeypatch.setenv("DISABLE_SCHEDULER", raw)
    assert Settings().DISABLE_SCHEDULER is disabled


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISABLE_SCHEDULER", raising=False)
    monkeypatch.delenv("TICK_INTERVAL_MS", raising=False)
    monkeypatch.delenv("TICK_SECRET", raising=False)
    monkeypatch.delenv("TICK_SECRET_PREVIOUS", raising=False)
    s = Settings(_env_file=None)
    assert (
        s.DISABLE_SCHEDULER,
        s.TICK_INTERVAL_MS,
        s.TICK_SECRET,
        s.TICK_SECRET_PREVIOUS,
    ) == (False, 30000, None, None)


def _settings(**over: Any) -> Settings:
    s = get_settings().model_copy()
    for k, v in over.items():
        setattr(s, k, v)
    return s


def test_enabled_only_outside_tests_and_without_the_flag() -> None:
    assert scheduler.scheduler_enabled(
        _settings(ENVIRONMENT="production", DISABLE_SCHEDULER=False)
    )
    assert not scheduler.scheduler_enabled(
        _settings(ENVIRONMENT="production", DISABLE_SCHEDULER=True)
    )
    assert not scheduler.scheduler_enabled(
        _settings(ENVIRONMENT="test", DISABLE_SCHEDULER=False)
    )


def test_start_scheduler_returns_none_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: Any) -> None:
        raise AssertionError("must not start")

    monkeypatch.setattr(scheduler.Scheduler, "start", boom)
    assert scheduler.start_scheduler(_settings(DISABLE_SCHEDULER=True)) is None
    assert scheduler.start_scheduler(_settings(ENVIRONMENT="test")) is None


async def test_app_lifespan_never_starts_the_loop_under_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(self: Any) -> None:
        raise AssertionError("must not start")

    monkeypatch.setattr(scheduler.Scheduler, "start", boom)
    assert get_settings().ENVIRONMENT == "test"
    async with main.app.router.lifespan_context(main.app):
        pass


async def test_app_lifespan_starts_and_stops_the_loop_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "DISABLE_SCHEDULER", False)
    monkeypatch.setattr(settings, "TICK_INTERVAL_MS", 60_000)
    ticks = 0

    async def fake_tick() -> None:
        nonlocal ticks
        ticks += 1

    monkeypatch.setattr(scheduler, "run_tick", fake_tick)
    started: list[scheduler.Scheduler] = []
    real_start = scheduler.Scheduler.start

    def spy(self: scheduler.Scheduler) -> None:
        started.append(self)
        real_start(self)

    monkeypatch.setattr(scheduler.Scheduler, "start", spy)
    async with main.app.router.lifespan_context(main.app):
        await asyncio.sleep(0.01)
        assert len(started) == 1 and started[0].started
        assert started[0].interval_ms == 60_000
    assert ticks == 1
    assert not started[0].started
