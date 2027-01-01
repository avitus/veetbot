"""ADR-0221: one call plan that cannot be read must not stop the other plans.

The sweep lists the waiting plans in the same order on every maintenance pass,
so a plan whose advance fails would otherwise hold back every plan behind it:
a retry is due minutes after the call it follows (docs/plan/bland-calling.md).
"""

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.persistence.schedules import InMemoryScheduleRepository
from agent_core.application.call_plans import CallPlanSweep
from agent_core.domain.call_plans import CALL_PLAN_STEP_EVENT
from agent_core.domain.calls import CallRecord
from agent_core.domain.runs import RunLimits, RunStatus
from agent_core.domain.schedules import (
    CallPlan,
    OccurrenceDisposition,
    OnceCadence,
    Schedule,
    ScheduleOccurrence,
    ScheduleRevision,
    ScheduleState,
)
from tests.contract.support import NOW, agent, ids, memory_uow_factory, principal, run, session

PLAN = CallPlan(retry_every_minutes=2, retry_until=NOW + timedelta(minutes=10))
UNREADABLE = UUID(int=0xA1)
WAITING = UUID(int=0xB2)


async def _waiting_plan(uow: Any, schedule_id: UUID) -> None:
    owner = principal()
    await uow.schedules.create(
        Schedule(
            id=schedule_id,
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            state=ScheduleState.ACTIVE,
            current_revision=1,
            next_fire_at=None,
            created_at=NOW,
            updated_at=NOW,
        ),
        ScheduleRevision(
            schedule_id=schedule_id,
            revision=1,
            title="Wake Cheryl",
            instruction="Call Cheryl and wake her for her hair appointment.",
            agent_id=agent().id,
            agent_version=agent().version,
            policy_profile=agent().policy_profile,
            requested_scopes=frozenset({"session.read"}),
            limits=RunLimits(
                max_steps=4, max_model_calls=4, max_tool_calls=4, max_cost=Decimal("1")
            ),
            run_timeout_seconds=60,
            cadence=OnceCadence(at=NOW),
            timezone=None,
            misfire_grace_seconds=60,
            max_consecutive_failures=3,
            created_by_principal_id=owner.principal_id,
            created_at=NOW,
            call_plan=PLAN,
        ),
    )


async def test_a_plan_that_cannot_advance_does_not_hold_back_the_next(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock, factory = await memory_uow_factory()
    owner = principal()
    first_call = run()
    async with factory() as uow:
        await uow.agents.put(agent())
        await _waiting_plan(uow, UNREADABLE)
        await _waiting_plan(uow, WAITING)
        await uow.runs.create(first_call)
        await uow.runs.transition(first_call.id, RunStatus.QUEUED, RunStatus.CANCELLED)
        await uow.schedule_occurrences.insert(
            ScheduleOccurrence(
                id=UUID(int=0xC3),
                schedule_id=WAITING,
                schedule_revision=1,
                nominal_fire_at=NOW,
                disposition=OccurrenceDisposition.MATERIALIZED,
                session_id=session().id,
                run_id=first_call.id,
                authority_version="1",
                materialized_at=NOW,
                created_at=NOW,
            )
        )
        await uow.calls.put(
            CallRecord(
                tenant_id=owner.tenant_id,
                principal_id=owner.principal_id,
                kind="dispatch",
                key=str(UUID(int=0xD4)),
                revision=1,
                payload={"run_id": str(first_call.id), "status": "no_answer"},
                created_at=NOW,
                updated_at=NOW,
            ),
            expected_revision=0,
        )
    original = InMemoryScheduleRepository.get_revision

    async def unreadable(self: Any, schedule_id: UUID, revision: int, reader: Any) -> Any:
        if schedule_id == UNREADABLE:
            raise RuntimeError("could not read the plan for Cheryl")
        return await original(self, schedule_id, revision, reader)

    monkeypatch.setattr(InMemoryScheduleRepository, "get_revision", unreadable)
    woken: list[bool] = []

    async def wake() -> None:
        woken.append(True)

    sweep = CallPlanSweep(
        uow_factory=factory, clock=clock, ids=ids(), principal=owner, wake_scheduler=wake
    )
    caplog.set_level(logging.WARNING, logger="agent_core.application.call_plans")

    assert await sweep.run_once() == 1

    async with factory() as uow:
        retrying = await uow.schedules.get(WAITING, owner)
        held = await uow.schedules.get(UNREADABLE, owner)
        steps = await uow.process_events.list(CALL_PLAN_STEP_EVENT)
    assert retrying.next_fire_at == NOW + timedelta(minutes=2)
    assert held.next_fire_at is None
    assert [step.payload["schedule_id"] for step in steps] == [str(WAITING)]
    assert woken == [True]
    failures = [
        record for record in caplog.records if record.getMessage() == "call_plan.advance_failed"
    ]
    assert [getattr(record, "schedule_id", None) for record in failures] == [str(UNREADABLE)]
    assert [getattr(record, "error_class", None) for record in failures] == ["RuntimeError"]
    # An exception can quote the instruction it failed on; the log names only its class.
    assert "Cheryl" not in caplog.text
