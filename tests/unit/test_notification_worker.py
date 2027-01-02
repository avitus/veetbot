"""Cancelling the notification loop ends it; it is never logged as a failure.

``tests/unit/test_worker_loop_resilience.py`` covers the loop outliving a failed
scan and a failed wakeup. A cancellation is not a failure to outlive: shutdown
must end the loop at once, in a scan or in the wait between scans
(``docs/plan/notifications-and-devices.md``).
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.application.notification_worker import NotificationWorker
from tests.contract.support import NOW

LOGGER = "agent_core.application.notification_worker"


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


async def test_cancelling_a_scan_ends_the_loop_without_logging_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scanning = asyncio.Event()

    async def dispatch() -> int:
        scanning.set()
        await asyncio.Event().wait()
        return 0

    worker = NotificationWorker(
        dispatch_once=dispatch, clock=FixedClock(NOW), fallback_poll_seconds=30
    )
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        running = asyncio.create_task(worker.run_forever())
        await asyncio.wait_for(scanning.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    assert _logged(caplog) == []


async def test_cancelling_the_wait_between_scans_ends_the_loop_without_a_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scans = 0
    waiting = asyncio.Event()

    async def dispatch() -> int:
        nonlocal scans
        scans += 1
        return 0

    async def wakeup(_timeout_seconds: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    worker = NotificationWorker(
        dispatch_once=dispatch,
        clock=FixedClock(NOW),
        fallback_poll_seconds=30,
        wait_for_wakeup=wakeup,
    )
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        running = asyncio.create_task(worker.run_forever())
        await asyncio.wait_for(waiting.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    # The cancelled wait is not mistaken for a broken listener and polled around.
    assert scans == 1
    assert _logged(caplog) == []
