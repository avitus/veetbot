"""A heartbeat that cannot reach the database is a missed heartbeat, not a lost run.

event-log-and-persistence.md, "Leases, and the worker that is not dead": the
lease is refreshed at one third of its duration, "so two consecutive missed
heartbeats do not lose the run". A third consecutive miss lands when the lease
has lapsed, so the worker then abandons the attempt to the lease reaper, as it
did before on the first. Exhausted PostgreSQL connections are the stated
exception: the worker abandons the attempt at once and stops renewing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from types import TracebackType
from typing import cast

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.domain.errors import DatabaseCapacityError
from agent_core.domain.events import NewEvent
from agent_core.domain.persistence import ClaimedRun, WorkerLease
from agent_core.domain.runs import CancelReason, RunStatus
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.runtime.cancellation import RunCancellationToken
from agent_core.runtime.executor import RunExecutor
from agent_core.runtime.worker import DurableWorker
from tests.contract.support import NOW, RUN_ID, run

LEASE = WorkerLease(run_id=RUN_ID, worker_id="worker-1", lease_epoch=7)
CLAIMED = ClaimedRun(run=run(status=RunStatus.RUNNING), lease=LEASE)
PRIVATE_TEXT = "connection to 10.0.0.5 reset while updating run lease"
type Beat = tuple[bool, bool] | Exception


def _reset() -> Exception:
    return ConnectionError(PRIVATE_TEXT)


class _Queue:
    def __init__(self, beats: list[Beat]) -> None:
        self._claimed: ClaimedRun | None = CLAIMED
        self._beats = beats
        self.attempts = 0

    async def claim(self, worker_id: str, classes: tuple[int, ...]) -> ClaimedRun | None:
        del worker_id, classes
        claimed, self._claimed = self._claimed, None
        return claimed

    async def heartbeat(self, lease: WorkerLease) -> tuple[bool, bool]:
        assert lease == LEASE
        self.attempts += 1
        beat = self._beats.pop(0) if self._beats else (True, False)
        if isinstance(beat, Exception):
            raise beat
        return beat


class _Events:
    async def append(self, event: NewEvent, *, lease: WorkerLease | None = None) -> None:
        del event, lease


class _UnitOfWork:
    def __init__(self, queue: _Queue) -> None:
        self.queue = queue
        self.events = _Events()

    async def __aenter__(self) -> _UnitOfWork:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


class _Executor:
    """Stands in for the run loop.

    It works until the queue has seen `until` heartbeat attempts, or, with no
    count, until its token is cancelled.
    """

    def __init__(self, clock: FixedClock, queue: _Queue, until: int | None) -> None:
        self._clock = clock
        self._queue = queue
        self._until = until
        self.finished = False
        self.interrupted = False
        self.observed: CancelReason | None = None

    async def execute_claimed(
        self,
        claimed: ClaimedRun,
        *,
        on_token: Callable[[object, RunCancellationToken], None],
    ) -> None:
        token = RunCancellationToken(self._clock, None)
        on_token(claimed.run.id, token)
        try:
            if self._until is None:
                await token.wait()
            while self._until is not None and self._queue.attempts < self._until:
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            self.interrupted = True
            raise
        self.observed = token.reason
        self.finished = True


def _worker(beats: list[Beat], *, until: int | None) -> tuple[DurableWorker, _Executor, _Queue]:
    clock = FixedClock(NOW)
    queue = _Queue(beats)
    unit = _UnitOfWork(queue)
    executor = _Executor(clock, queue, until)

    async def wait(seconds: float) -> None:
        del seconds
        await asyncio.sleep(0)

    worker = DurableWorker(
        uow_factory=cast(UnitOfWorkFactory, lambda: unit),
        executor=cast(RunExecutor, executor),
        clock=clock,
        worker_id="worker-1",
        lease_seconds=30,
        heartbeat_wait=wait,
    )
    return worker, executor, queue


@pytest.mark.parametrize("misses", [1, 2])
async def test_missed_heartbeats_inside_the_lease_do_not_lose_the_run(
    misses: int, caplog: pytest.LogCaptureFixture
) -> None:
    worker, executor, queue = _worker([_reset() for _ in range(misses)], until=misses + 1)
    caplog.set_level(logging.WARNING, logger="agent_core.runtime.worker")

    assert await worker.run_once() is True

    assert executor.finished is True
    assert executor.interrupted is False
    assert executor.observed is None
    assert queue.attempts >= misses + 1
    records = [
        entry for entry in caplog.records if entry.message == "durable_worker_heartbeat_missed"
    ]
    assert [entry.__dict__["consecutive_misses"] for entry in records] == list(range(1, misses + 1))
    assert all(entry.levelno == logging.WARNING for entry in records)
    assert records[0].__dict__["error_class"] == "ConnectionError"
    assert records[0].__dict__["run_id"] == str(RUN_ID)
    assert records[0].__dict__["worker_id"] == "worker-1"
    assert PRIVATE_TEXT not in caplog.text


async def test_a_renewed_lease_restores_the_whole_allowance() -> None:
    beats: list[Beat] = [_reset(), _reset(), (True, False), _reset(), _reset(), (True, False)]
    worker, executor, _queue = _worker(beats, until=6)

    assert await worker.run_once() is True

    assert executor.finished is True
    assert executor.interrupted is False


async def test_a_third_consecutive_miss_abandons_the_attempt_to_the_lease_reaper() -> None:
    worker, executor, queue = _worker([_reset(), _reset(), _reset()], until=100)

    with pytest.raises(ConnectionError):
        await worker.run_once()

    assert queue.attempts == 3
    assert executor.interrupted is True
    assert executor.finished is False


async def test_exhausted_database_connections_abandon_the_attempt_at_once() -> None:
    worker, executor, queue = _worker(
        [DatabaseCapacityError("PostgreSQL connection capacity exhausted")], until=100
    )

    with pytest.raises(DatabaseCapacityError):
        await worker.run_once()

    assert queue.attempts == 1
    assert executor.interrupted is True


async def test_a_lost_lease_after_a_missed_heartbeat_still_fences_the_run() -> None:
    worker, executor, queue = _worker([_reset(), (False, False)], until=None)

    assert await worker.run_once() is True

    assert queue.attempts == 2
    assert executor.observed is CancelReason.FENCED
    assert executor.interrupted is False
