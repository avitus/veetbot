"""ADR-0221: the maintenance sweep advances each call plan from its call's closed result.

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


async def _waiting_plan(uow: Any, schedule_id: UUID, plan: CallPlan = PLAN) -> None:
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
            call_plan=plan,
        ),
    )


def _record(kind: str, key: str, payload: dict[str, object], *, settled: Any = NOW) -> CallRecord:
    owner = principal()
    return CallRecord(
        tenant_id=owner.tenant_id,
        principal_id=owner.principal_id,
        kind=kind,
        key=key,
        revision=1,
        payload=payload,
        created_at=NOW,
        updated_at=settled,
    )


async def _first_call(uow: Any, schedule_id: UUID, dispatch: CallRecord) -> None:
    """The plan's first occurrence: a finished run and the dispatch it placed."""
    first_call = run()
    await uow.runs.create(first_call)
    await uow.runs.transition(first_call.id, RunStatus.QUEUED, RunStatus.CANCELLED)
    await uow.schedule_occurrences.insert(
        ScheduleOccurrence(
            id=UUID(int=0xC3),
            schedule_id=schedule_id,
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
    await uow.calls.put(dispatch, expected_revision=0)


@pytest.mark.parametrize("recorded", [True, False])
async def test_the_follow_up_counts_from_when_the_answered_call_ended(recorded: bool) -> None:
    """Its start plus its length when the call was recorded, else when its status settled."""
    clock, factory = await memory_uow_factory()
    owner = principal()
    settled = NOW + timedelta(minutes=1)
    call_id = str(UUID(int=0xD5))
    async with factory() as uow:
        await uow.agents.put(agent())
        await _waiting_plan(uow, WAITING, CallPlan(follow_up_after_answer_minutes=5))
        await _first_call(
            uow,
            WAITING,
            _record(
                "dispatch",
                str(UUID(int=0xD4)),
                {"run_id": str(run().id), "status": "completed", "provider_call_id": call_id},
                settled=settled,
            ),
        )
        if recorded:
            await uow.calls.put(
                _record("call", call_id, {"created_at": NOW.isoformat(), "duration_minutes": 1.5}),
                expected_revision=0,
            )
    sweep = CallPlanSweep(uow_factory=factory, clock=clock, ids=ids(), principal=owner)

    assert await sweep.run_once() == 1

    async with factory() as uow:
        following_up = await uow.schedules.get(WAITING, owner)
    ended = NOW + timedelta(minutes=1.5) if recorded else settled
    assert following_up.next_fire_at == ended + timedelta(minutes=5)


async def test_a_plan_that_cannot_advance_does_not_hold_back_the_next(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock, factory = await memory_uow_factory()
    owner = principal()
    async with factory() as uow:
        await uow.agents.put(agent())
        await _waiting_plan(uow, UNREADABLE)
        await _waiting_plan(uow, WAITING)
        await _first_call(
            uow,
            WAITING,
            _record(
                "dispatch", str(UUID(int=0xD4)), {"run_id": str(run().id), "status": "no_answer"}
            ),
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
