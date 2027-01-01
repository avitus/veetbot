"""One failing projection, trajectory or export sweep must not starve the maintenance pass."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest

from agent_core.runtime.worker import MaintenanceWorker
from tests.contract.support import memory_uow_factory

BROKEN_ID = UUID("00000000-0000-0000-0000-000000000041")
HEALTHY_ID = UUID("00000000-0000-0000-0000-000000000042")
PRIVATE_TEXT = "row 17 of private-session-content could not be projected"


async def test_failed_session_projection_does_not_block_other_sessions_or_later_sweeps(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock, factory = await memory_uow_factory()
    caught_up: list[UUID] = []
    async with factory() as uow:

        async def selected_sessions(limit: int) -> list[UUID]:
            return [BROKEN_ID, HEALTHY_ID][:limit]

        async def catch_up(session_id: UUID) -> None:
            if session_id == BROKEN_ID:
                raise RuntimeError(PRIVATE_TEXT)
            caught_up.append(session_id)

        monkeypatch.setattr(uow.maintenance, "projection_sessions", selected_sessions)
        monkeypatch.setattr(uow.history, "catch_up", catch_up)

    approval_sweeps = 0

    async def sweep_approvals() -> int:
        nonlocal approval_sweeps
        approval_sweeps += 1
        return 0

    worker = MaintenanceWorker(uow_factory=factory, clock=clock, sweep_approvals=sweep_approvals)
    await worker.run_once()

    assert caught_up == [HEALTHY_ID]
    assert approval_sweeps == 1
    assert "session projection catch-up failed" in caplog.text
    assert str(BROKEN_ID) in caplog.text
    assert "RuntimeError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text


async def test_failed_trajectory_projection_does_not_block_other_runs_or_later_sweeps(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock, factory = await memory_uow_factory()
    caught_up: list[UUID] = []
    async with factory() as uow:

        async def selected_runs(limit: int) -> list[UUID]:
            return [BROKEN_ID, HEALTHY_ID][:limit]

        async def catch_up(run_id: UUID) -> None:
            if run_id == BROKEN_ID:
                raise RuntimeError(PRIVATE_TEXT)
            caught_up.append(run_id)

        monkeypatch.setattr(uow.maintenance, "trajectory_runs", selected_runs)
        monkeypatch.setattr(uow.trajectory, "catch_up", catch_up)

    memory_sweeps = 0

    async def consolidate() -> int:
        nonlocal memory_sweeps
        memory_sweeps += 1
        return 0

    worker = MaintenanceWorker(
        uow_factory=factory, clock=clock, sweep_memory_consolidation=consolidate
    )
    await worker.run_once()

    assert caught_up == [HEALTHY_ID]
    assert memory_sweeps == 1
    assert "trajectory projection catch-up failed" in caplog.text
    assert str(BROKEN_ID) in caplog.text
    assert "RuntimeError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text


async def test_unexpected_export_sweep_failure_does_not_block_later_sweeps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock, factory = await memory_uow_factory()

    async def sweep_exports() -> int:
        # Not an ArtifactSweepError: the object store itself was unreachable.
        raise ConnectionError("object store unreachable")

    artifact_sweeps = 0

    async def sweep_artifacts() -> int:
        nonlocal artifact_sweeps
        artifact_sweeps += 1
        return 0

    worker = MaintenanceWorker(
        uow_factory=factory,
        clock=clock,
        sweep_exports=sweep_exports,
        sweep_artifacts=sweep_artifacts,
    )
    await worker.run_once()

    assert artifact_sweeps == 1
    assert "trajectory artifact sweep failed" in caplog.text


@pytest.mark.parametrize("projection", ["history", "trajectory"])
async def test_projection_cancellation_stops_maintenance(
    monkeypatch: pytest.MonkeyPatch, projection: str
) -> None:
    clock, factory = await memory_uow_factory()
    async with factory() as uow:

        async def selected(limit: int) -> list[UUID]:
            return [BROKEN_ID][:limit]

        async def cancelled(identifier: UUID) -> None:
            raise asyncio.CancelledError

        selector = "projection_sessions" if projection == "history" else "trajectory_runs"
        monkeypatch.setattr(uow.maintenance, selector, selected)
        monkeypatch.setattr(getattr(uow, projection), "catch_up", cancelled)

    async def sweep_approvals() -> int:
        pytest.fail("shutdown must not start a later sweep")

    worker = MaintenanceWorker(uow_factory=factory, clock=clock, sweep_approvals=sweep_approvals)
    with pytest.raises(asyncio.CancelledError):
        await worker.run_once()
