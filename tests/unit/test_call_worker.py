"""The call reconciliation loop outlives a failed pass and logs only a fixed code.

Reconciliation recovers missed callbacks and incomplete outbound results
(``docs/plan/bland-calling.md``), so one failed pass must not end the loop, and
an exception that may carry a provider body or a credential must not be logged.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

import pytest

from agent_core.application.call_worker import CallWorker

LOGGER = "agent_core.application.call_worker"
PROVIDER_DETAIL = "provider body naming a caller and a bearer value"


class _Service:
    """Reconciliation that fails as scripted, then stops the worker that runs it."""

    def __init__(self, *, failures: int, stop_after: int) -> None:
        self.passes = 0
        self.failures = failures
        self.stop_after = stop_after
        self.worker: CallWorker | None = None

    async def reconcile(self) -> None:
        self.passes += 1
        assert self.worker is not None
        if self.passes >= self.stop_after:
            self.worker.stop()
        if self.passes <= self.failures:
            raise RuntimeError(PROVIDER_DETAIL)


def _worker(service: _Service) -> CallWorker:
    worker = CallWorker(cast(Any, service))
    service.worker = worker
    return worker


async def test_a_failed_pass_is_logged_as_a_fixed_code_and_ends_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = _Service(failures=1, stop_after=1)
    worker = _worker(service)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await asyncio.wait_for(worker.run_forever(), 5)

    assert service.passes == 1
    [record] = [record for record in caplog.records if record.name == LOGGER]
    assert record.getMessage() == "calling.reconciliation_failed"
    # Neither the message nor a traceback carries what the provider said.
    assert record.exc_info is None
    assert PROVIDER_DETAIL not in caplog.text


async def test_a_stop_between_passes_ends_the_wait_at_once() -> None:
    service = _Service(failures=0, stop_after=10)
    worker = _worker(service)
    running = asyncio.create_task(worker.run_forever())
    for _ in range(50):
        if service.passes:
            break
        await asyncio.sleep(0)
    assert service.passes == 1

    worker.stop()

    # The loop's ten-second pause is not served out.
    await asyncio.wait_for(running, 1)
    assert service.passes == 1


async def test_a_worker_stopped_before_it_starts_reconciles_nothing() -> None:
    service = _Service(failures=0, stop_after=10)
    worker = _worker(service)
    worker.stop()

    await asyncio.wait_for(worker.run_forever(), 1)

    assert service.passes == 0
