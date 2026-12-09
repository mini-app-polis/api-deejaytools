"""song_builds.wait_for_builds: it returns, whatever state the builds are in."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Iterator

import pytest

from api_deejaytools.services.song_builds import scheduling


@pytest.fixture(autouse=True)
def _no_builds() -> Iterator[None]:
    scheduling._in_flight.clear()
    yield
    scheduling._in_flight.clear()


async def test_a_finished_build_still_listed_does_not_hold_it_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build's own callback takes it off the list one turn of the loop after
    it finishes. Waiting in between must not depend on that turn: gathering
    finished tasks never gives the loop one."""

    async def build() -> bool:
        return True

    task = asyncio.ensure_future(build())
    await task
    scheduling._in_flight.add(task)

    gather, calls = asyncio.gather, itertools.count(1)

    def counted(*args: object, **kwargs: object) -> object:
        assert next(calls) < 10, "spinning on a finished build"
        return gather(*args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(scheduling.asyncio, "gather", counted)
    await scheduling.wait_for_builds()
    assert not scheduling._in_flight


async def test_it_waits_for_a_build_started_by_another() -> None:
    finished: list[str] = []

    async def second() -> bool:
        await asyncio.sleep(0)
        finished.append("second")
        return True

    async def first() -> bool:
        await asyncio.sleep(0)
        scheduling._in_flight.add(asyncio.ensure_future(second()))
        finished.append("first")
        return True

    scheduling._in_flight.add(asyncio.ensure_future(first()))
    await scheduling.wait_for_builds()
    assert finished == ["first", "second"]
