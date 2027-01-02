"""Shared stop contract for every shipped worker service.

``WorkerService`` is the seam each role's entry point drives: it installs
``stop`` as the SIGINT and SIGTERM handler and awaits ``run_forever``
(``agent_core.cli.main._run_worker_service``). A service that ignores a stop
request never lets its process exit. Every shipped service therefore passes
the same two invariants, and the subject list is checked against the classes
the production package actually ships.
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest

import agent_core
from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.telegram import InMemoryTelegramPollLock, TelegramPoller, TelegramUpdate
from agent_core.application.call_worker import CallWorker
from agent_core.application.calling import CallService
from agent_core.application.notification_worker import NotificationWorker
from agent_core.application.surface_worker import SurfaceWorker
from agent_core.bootstrap import Composition, build
from agent_core.ports.dispatch import WorkerService
from tests.contract.support import NOW
from tests.integration.m2_support import memory_settings


class _Probe:
    """Counts loop iterations and, once armed, requests a stop from inside one."""

    def __init__(self) -> None:
        self.iterations = 0
        self.stop: Callable[[], None] | None = None

    def tick(self) -> None:
        self.iterations += 1
        if self.stop is not None:
            self.stop()


type Subject = Callable[[_Probe, AsyncExitStack], Awaitable[WorkerService]]


async def _composition(stack: AsyncExitStack) -> Composition:
    settings = replace(memory_settings(), schedule_worker_enabled=True)
    return await stack.enter_async_context(
        build(settings=settings, storage="memory", fixed_clock_at=NOW)
    )


def _counting(service: WorkerService, probe: _Probe, result: object) -> WorkerService:
    """Count the iterations the shipped loop drives, without running a real one."""

    async def run_once() -> object:
        probe.tick()
        return result

    # The composed workers' loops call ``self.run_once()``; only the iteration
    # body is replaced, so the loop under contract is the production one.
    setattr(service, "run_once", run_once)  # noqa: B010
    return service


async def _interactive_worker(probe: _Probe, stack: AsyncExitStack) -> WorkerService:
    composition = await _composition(stack)
    return _counting(composition.worker_factory("contract-interactive"), probe, False)


async def _async_worker(probe: _Probe, stack: AsyncExitStack) -> WorkerService:
    composition = await _composition(stack)
    return _counting(composition.async_worker_factory("contract-async"), probe, False)


async def _maintenance_worker(probe: _Probe, stack: AsyncExitStack) -> WorkerService:
    composition = await _composition(stack)
    return _counting(composition.maintenance_factory(), probe, 0)


async def _schedule_worker(probe: _Probe, stack: AsyncExitStack) -> WorkerService:
    composition = await _composition(stack)
    return _counting(composition.schedule_worker_factory(), probe, 0)


async def _notification_worker(probe: _Probe, _stack: AsyncExitStack) -> WorkerService:
    async def dispatch() -> int:
        probe.tick()
        return 0

    return NotificationWorker(
        dispatch_once=dispatch, clock=FixedClock(NOW), fallback_poll_seconds=30
    )


async def _surface_worker(probe: _Probe, _stack: AsyncExitStack) -> WorkerService:
    async def dispatch() -> int:
        probe.tick()
        return 0

    return SurfaceWorker(dispatch_once=dispatch, clock=FixedClock(NOW), fallback_poll_seconds=30)


async def _call_worker(probe: _Probe, _stack: AsyncExitStack) -> WorkerService:
    class Reconciler:
        async def reconcile(self) -> None:
            probe.tick()

    return CallWorker(cast(CallService, Reconciler()))


async def _telegram_poller(probe: _Probe, stack: AsyncExitStack) -> WorkerService:
    class Transport:
        async def delete_webhook(self) -> bool:
            return True

        async def get_updates(
            self, *, surface_id: UUID, offset: int, timeout_seconds: int
        ) -> tuple[TelegramUpdate, ...]:
            probe.tick()
            return ()

    async def latest() -> int | None:
        return None

    async def unexpected(update: object) -> object:
        raise AssertionError(f"nothing should be ingested: {update!r}")

    poller = TelegramPoller(
        surface_id=UUID(int=1),
        transport=Transport(),
        latest_committed_update_id=latest,
        ingest=unexpected,
        record_unreadable=unexpected,
        poll_lock=InMemoryTelegramPollLock(),
        timeout_seconds=30,
        fallback_poll_seconds=30,
    )
    stack.push_async_callback(poller.aclose)
    return poller


SUBJECTS: dict[str, Subject] = {
    "DurableWorker[interactive]": _interactive_worker,
    "DurableWorker[async]": _async_worker,
    "MaintenanceWorker": _maintenance_worker,
    "ScheduleWorker": _schedule_worker,
    "NotificationWorker": _notification_worker,
    "SurfaceWorker": _surface_worker,
    "CallWorker": _call_worker,
    "TelegramPoller": _telegram_poller,
}


def _shipped_worker_services() -> set[str]:
    """Every production class that offers both ``stop`` and ``run_forever``."""

    shipped: set[str] = set()
    for path in Path(agent_core.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if not isinstance(node, ast.ClassDef):
                continue
            if any(ast.unparse(base).endswith("Protocol") for base in node.bases):
                continue
            methods = {
                member.name
                for member in node.body
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            if {"stop", "run_forever"} <= methods:
                shipped.add(node.name)
    return shipped


def test_every_shipped_worker_service_is_a_contract_subject() -> None:
    assert _shipped_worker_services() == {name.partition("[")[0] for name in SUBJECTS}


@pytest.mark.parametrize("subject", SUBJECTS.values(), ids=SUBJECTS.keys())
async def test_a_stop_requested_before_the_loop_starts_runs_no_iteration(
    subject: Subject,
) -> None:
    probe = _Probe()
    async with AsyncExitStack() as stack:
        service = await subject(probe, stack)
        assert type(service).__name__ in _shipped_worker_services()

        service.stop()
        await asyncio.wait_for(service.run_forever(), timeout=5)

    assert probe.iterations == 0


@pytest.mark.parametrize("subject", SUBJECTS.values(), ids=SUBJECTS.keys())
async def test_a_stop_requested_inside_an_iteration_ends_the_loop_after_it(
    subject: Subject,
) -> None:
    probe = _Probe()
    async with AsyncExitStack() as stack:
        service = await subject(probe, stack)
        probe.stop = service.stop

        await asyncio.wait_for(service.run_forever(), timeout=5)
        # A second request, as from a repeated signal, is harmless.
        service.stop()

    assert probe.iterations == 1
