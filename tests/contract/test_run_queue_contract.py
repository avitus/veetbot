"""Shared run-queue contract: claim order, eligibility, leases and fencing.

``docs/plan/event-log-and-persistence.md`` ("The run queue") states the
behavior: a claim takes the lowest priority class among the caller's eligible
classes and the oldest run within it, never a run scheduled for later, and
every later write is conditional on the claim's own lease epoch.

The queue has one shipped adapter, ``PostgresRunQueue``; the in-memory
composition dispatches in process and has no queue. The functions here are
therefore run by ``tests/integration/test_repository_contracts_postgres.py``,
inside a unit of work that is rolled back.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.domain.errors import ConflictError, WorkerFencedError
from agent_core.domain.persistence import WorkerLease
from agent_core.domain.runs import Run, RunStatus
from agent_core.ports.dispatch import RunQueue

# Builds a run that is not stored yet, in a session of its own, created at the
# clock's current instant.
type NewRun = Callable[[], Awaitable[Run]]
type Contract = Callable[[RunQueue, FixedClock, NewRun], Awaitable[None]]

INTERACTIVE = 0
ASYNC = 10
MAINTENANCE = 20
# Longer than any configured lease or requeue backoff.
LONG_AFTER = timedelta(days=1)


async def assert_claim_takes_the_lowest_class_then_the_oldest_run(
    queue: RunQueue, clock: FixedClock, new_run: NewRun
) -> None:
    background = await new_run()
    await queue.enqueue(background, priority=ASYNC, scheduled_for=None)
    clock.advance(timedelta(seconds=1))
    first = await new_run()
    await queue.enqueue(first, priority=INTERACTIVE, scheduled_for=None)
    clock.advance(timedelta(seconds=1))
    second = await new_run()
    await queue.enqueue(second, priority=INTERACTIVE, scheduled_for=None)

    # A worker with no free class, or only classes holding no work, claims nothing.
    assert await queue.claim("worker-idle", ()) is None
    assert await queue.claim("worker-maintenance", (MAINTENANCE,)) is None

    claimed = await queue.claim("worker-a", (INTERACTIVE, ASYNC))
    assert claimed is not None
    # The older background run does not block the interactive class.
    assert claimed.run.id == first.id
    assert claimed.run.status is RunStatus.RUNNING
    assert claimed.run.lease_owner == "worker-a"
    assert claimed.run.attempts == 1
    assert claimed.lease == WorkerLease(run_id=first.id, worker_id="worker-a", lease_epoch=1)

    # A worker whose only free class is the background one skips the waiting turn.
    reserved = await queue.claim("worker-b", (ASYNC,))
    assert reserved is not None and reserved.run.id == background.id
    remaining = await queue.claim("worker-c", (INTERACTIVE, ASYNC))
    assert remaining is not None and remaining.run.id == second.id
    assert await queue.claim("worker-d", (INTERACTIVE, ASYNC, MAINTENANCE)) is None


async def assert_a_run_scheduled_for_later_is_not_claimed_early(
    queue: RunQueue, clock: FixedClock, new_run: NewRun
) -> None:
    run = await new_run()
    await queue.enqueue(run, priority=INTERACTIVE, scheduled_for=clock.now() + timedelta(minutes=1))

    assert await queue.claim("worker-a", (INTERACTIVE,)) is None
    clock.advance(timedelta(seconds=59))
    assert await queue.claim("worker-a", (INTERACTIVE,)) is None

    clock.advance(timedelta(seconds=1))
    claimed = await queue.claim("worker-a", (INTERACTIVE,))
    assert claimed is not None
    assert claimed.run.id == run.id
    assert claimed.run.scheduled_for is None


async def assert_one_run_is_enqueued_and_claimed_once(
    queue: RunQueue, clock: FixedClock, new_run: NewRun
) -> None:
    run = await new_run()
    await queue.enqueue(run, priority=INTERACTIVE, scheduled_for=None)
    with pytest.raises(ConflictError):
        await queue.enqueue(run, priority=INTERACTIVE, scheduled_for=None)

    claimed = await queue.claim("worker-a", (INTERACTIVE,))
    assert claimed is not None and claimed.run.id == run.id
    assert await queue.claim("worker-b", (INTERACTIVE,)) is None
    # Its owner keeps the lease alive; nothing is reclaimed from a live worker.
    assert await queue.heartbeat(claimed.lease) == (True, False)
    assert await queue.reclaim_expired(10) == 0


async def assert_a_reclaimed_lease_is_fenced_out(
    queue: RunQueue, clock: FixedClock, new_run: NewRun
) -> None:
    run = await new_run()
    await queue.enqueue(run, priority=INTERACTIVE, scheduled_for=None)
    stale = await queue.claim("worker-a", (INTERACTIVE,))
    assert stale is not None

    clock.advance(LONG_AFTER)
    assert await queue.reclaim_expired(10) == 1
    assert await queue.reclaim_expired(10) == 0
    # The first worker is not dead, only late: it learns it lost the run.
    assert await queue.heartbeat(stale.lease) == (False, False)
    with pytest.raises(WorkerFencedError):
        await queue.release(stale.lease, RunStatus.RUNNING)

    clock.advance(LONG_AFTER)
    current = await queue.claim("worker-b", (INTERACTIVE,))
    assert current is not None
    assert current.run.id == run.id
    assert current.run.attempts == 2
    assert current.lease.lease_epoch == stale.lease.lease_epoch + 1

    assert await queue.heartbeat(stale.lease) == (False, False)
    with pytest.raises(WorkerFencedError):
        await queue.release(stale.lease, RunStatus.RUNNING)
    assert await queue.heartbeat(current.lease) == (True, False)

    # A release names the status its holder left the run in; any other is refused
    # without being mistaken for fencing.
    with pytest.raises(ConflictError) as mismatch:
        await queue.release(current.lease, RunStatus.COMPLETED)
    assert not isinstance(mismatch.value, WorkerFencedError)
    await queue.release(current.lease, RunStatus.RUNNING)
    assert await queue.heartbeat(current.lease) == (False, False)


CONTRACTS: tuple[Contract, ...] = (
    assert_claim_takes_the_lowest_class_then_the_oldest_run,
    assert_a_run_scheduled_for_later_is_not_claimed_early,
    assert_one_run_is_enqueued_and_claimed_once,
    assert_a_reclaimed_lease_is_fenced_out,
)
