"""Durable Milestone 4 approval parking and restart verification."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from agent_core.bootstrap import build
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.runs import RunStatus
from agent_core.domain.tools import ToolInvocationStatus
from agent_core.runtime.worker import DurableWorker
from tests.contract.support import networked_sandbox
from tests.integration.m2_support import database_settings


async def test_approval_resumes_after_worker_and_composition_restart() -> None:
    proposed = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="demo.external_write",
                        arguments={"destination": "demo", "content": "restart-safe"},
                        call_id="durable-approval",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    async with build(
        settings=database_settings(), storage="postgres", script=proposed
    ) as composition:
        run_id = await composition.runs.submit("record a durable external write")
        first_worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="approval-worker-before-restart",
        )
        assert await first_worker.run_once()
        parked = await composition.runs.get(run_id)
        assert parked.status is RunStatus.WAITING_FOR_APPROVAL
        assert parked.lease_owner is None
        assert parked.lease_expires_at is None

    resumed_script = FakeModelScript(
        turns=[ScriptedTurn(text="done", stop_reason=StopReason.END_TURN)]
    )
    async with build(
        settings=database_settings(), storage="postgres", script=resumed_script
    ) as composition:
        approval = (await composition.approvals.list_pending(run_id=run_id))[0]
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        resumed_worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="approval-worker-after-restart",
        )
        assert await resumed_worker.run_once()
        completed = await composition.runs.get(run_id)
        async with composition.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(
                run_id,
                Principal(tenant_id="local", principal_id="local-user"),
            )

    assert completed.status is RunStatus.COMPLETED
    assert completed.final_message == "done"
    assert len(invocations) == 1
    assert invocations[0].status is ToolInvocationStatus.SUCCEEDED
    assert invocations[0].structured_result is not None
    assert invocations[0].structured_result["byte_count"] == 12


async def test_sandbox_approval_resumes_on_a_different_worker_composition(
    tmp_path: Path,
) -> None:
    # ADR-0389: the sandbox tool still asks where the sandbox has a network.
    settings = replace(database_settings(), config_dir=networked_sandbox(tmp_path))
    proposed = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="sandbox.run_command",
                        arguments={"command": ["python", "-c", "print(sum(range(1, 101)))"]},
                        call_id="durable-sandbox-approval",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    async with build(settings=settings, storage="postgres", script=proposed) as composition:
        run_id = await composition.runs.submit("run an isolated calculation")
        first_worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="sandbox-worker-before-approval",
        )
        assert await first_worker.run_once()
        parked = await composition.runs.get(run_id)
        assert parked.status is RunStatus.WAITING_FOR_APPROVAL

    resumed_script = FakeModelScript(
        turns=[ScriptedTurn(text="sandbox complete", stop_reason=StopReason.END_TURN)]
    )
    async with build(settings=settings, storage="postgres", script=resumed_script) as composition:
        approval = (await composition.approvals.list_pending(run_id=run_id))[0]
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        second_worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="sandbox-worker-after-approval",
        )
        assert await second_worker.run_once()
        completed = await composition.runs.get(run_id)
        async with composition.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(
                run_id,
                Principal(tenant_id="local", principal_id="local-user"),
            )

    assert completed.status is RunStatus.COMPLETED
    assert completed.final_message == "sandbox complete"
    assert len(invocations) == 1
    assert invocations[0].status is ToolInvocationStatus.SUCCEEDED
    assert invocations[0].structured_result is not None
    assert invocations[0].structured_result["exit_code"] == 0


async def test_active_run_cancellation_is_persisted_and_observed_by_worker() -> None:
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                text="this response must be cancelled",
                stop_reason=StopReason.END_TURN,
                delay_ms=1000,
            )
        ]
    )
    async with build(
        settings=database_settings(), storage="postgres", script=script
    ) as composition:
        run_id = await composition.runs.submit("cancel this active run")
        worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="cancellation-worker",
            lease_seconds=0.3,
            heartbeat_divisor=3,
        )
        work = asyncio.create_task(worker.run_once())
        for _attempt in range(100):
            active = await composition.runs.get(run_id)
            if active.status is RunStatus.RUNNING:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("worker did not claim the cancellation fixture")

        requested = await composition.runs.cancel(run_id)
        assert requested.status is RunStatus.RUNNING
        assert requested.cancel_requested_at is not None
        assert await work
        cancelled = await composition.runs.get(run_id)
        events = await composition.runs.events(run_id)

    assert cancelled.status is RunStatus.CANCELLED
    assert [event.event_type for event in events].count("run.cancelled") == 1
