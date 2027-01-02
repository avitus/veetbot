"""One failing maintenance sweep never starves the sweeps around it.

runtime-loop.md, "Maintenance": a failure is logged and maintenance continues
with the later sweeps. The pass is one long sequence, so a sweep whose error
escapes would end the round before privacy and retention sweeps such as memory
expiry and People erasure, every round, for as long as it kept failing.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from agent_core.runtime.worker import MaintenanceWorker
from tests.contract.support import memory_uow_factory

SWEEPS = sorted(
    name
    for name in inspect.signature(MaintenanceWorker.__init__).parameters
    if name.startswith("sweep_")
)


@pytest.mark.parametrize("failing", SWEEPS)
async def test_a_failing_sweep_is_logged_and_every_other_sweep_still_runs(
    failing: str, caplog: pytest.LogCaptureFixture
) -> None:
    clock, uow_factory = await memory_uow_factory()
    ran: list[str] = []

    def recorder(name: str) -> Any:
        async def sweep(*_: object) -> int:
            ran.append(name)
            if name == failing:
                raise RuntimeError("dependency down")
            return 0

        return sweep

    worker = MaintenanceWorker(
        uow_factory=uow_factory, clock=clock, **{name: recorder(name) for name in SWEEPS}
    )
    try:
        await worker.run_once()
        # The two background slices start as tasks at the end of the pass.
        for _ in range(10):
            await asyncio.sleep(0)
    finally:
        worker.stop()

    assert sorted(ran) == SWEEPS
    assert [record for record in caplog.records if record.levelname in {"WARNING", "ERROR"}]


def test_the_sweep_census_is_not_empty() -> None:
    assert len(SWEEPS) >= 30 and "sweep_exports" in SWEEPS
