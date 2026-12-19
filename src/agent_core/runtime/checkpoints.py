"""Shared checkpoint seeding for submission and checkpoint-loss recovery."""

from __future__ import annotations

from agent_core.domain.agents import Principal
from agent_core.domain.context import Fact, TaskState, TaskStatus, WorkingState
from agent_core.domain.events import NewEvent
from agent_core.domain.persistence import WorkerLease
from agent_core.domain.runs import RecallWorkBudget, Run, RunCheckpoint
from agent_core.ports.determinism import Clock
from agent_core.ports.persistence import RepositoryUnitOfWork, ScheduleUnitOfWork


class DurableCheckpointSeeder:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    async def __call__(
        self,
        uow: RepositoryUnitOfWork | ScheduleUnitOfWork,
        run: Run,
        through_sequence: int | None,
        lease: WorkerLease | None,
        principal: Principal,
    ) -> RunCheckpoint:
        history = await uow.history.catch_up(run.session_id)
        event_head = history.through_sequence
        through = history.through_sequence if through_sequence is None else through_sequence
        history = await uow.history.read(run.session_id, through)
        state = WorkingState()
        event = await uow.events.latest_before(
            run.session_id,
            through + 1,
            "context.working_state.updated",
            principal,
        )
        if event is not None:
            raw_state = event.payload.get("working_state")
            if isinstance(raw_state, dict):
                state = WorkingState.model_validate(raw_state)
        entries: list[Fact | TaskState] = [*state.established_facts, *state.tasks]
        cited = {sequence for entry in entries for sequence in entry.source_event_ids}
        eligible = {sequence for sequence in cited if sequence <= through}
        retained = (
            await uow.events.existing_sequences(
                run.session_id, eligible, principal, require_unerased=True
            )
            if eligible
            else set()
        )
        # A stale snapshot can repeat an erased fact in an uncited field.
        lost_evidence = cited != retained
        carried = state.model_copy(
            update={
                **(
                    {"objective": None, "constraints": [], "open_questions": []}
                    if lost_evidence
                    else {}
                ),
                "tasks": [
                    task.model_copy(deep=True)
                    for task in state.tasks
                    if task.status is not TaskStatus.COMPLETED
                    and retained.issuperset(task.source_event_ids)
                    and (not lost_evidence or task.source_event_ids)
                ],
                "established_facts": [
                    fact
                    for fact in state.established_facts
                    if retained.issuperset(fact.source_event_ids)
                ],
                "next_action": None,
            },
            deep=True,
        )
        working_container: dict[str, object] = {}
        if carried != WorkingState():
            working_container["context"] = carried.model_dump(mode="json")
        reservation = await uow.events.latest_before(
            run.session_id,
            event_head + 1,
            "run.checkpointed",
            principal,
            run_id=run.id,
        )
        recall_work = (
            None
            if reservation is None or reservation.payload.get("recall_work") is None
            else RecallWorkBudget.model_validate(reservation.payload["recall_work"])
        )
        checkpoint = RunCheckpoint(
            run_id=run.id,
            version=1,
            status=run.status,
            conversation=[item.model_copy(deep=True) for item in history.items],
            working_state=working_container,
            recall_work=recall_work,
            budget_state={
                "step_count": run.step_count,
                "model_call_count": run.model_call_count,
                "tool_call_count": run.tool_call_count,
                "usage": run.usage.model_dump(mode="json"),
                # The lost checkpoint counted the run's refunds. The run row
                # counts them too, in the write that lowers the step count,
                # so a recovered batch keeps the step number it was proposed
                # under (ADR-0342).
                **(
                    {"refunded_steps": run.usage.refunded_steps} if run.usage.refunded_steps else {}
                ),
            },
            created_at=self._clock.now(),
        )
        event = await uow.events.append(
            NewEvent(
                session_id=run.session_id,
                run_id=run.id,
                event_type="run.checkpointed",
                actor_type="runtime" if lease is not None else "application",
                payload={
                    "version": 1,
                    "trigger": "seed",
                    "full": True,
                    "recall_work": None
                    if recall_work is None
                    else recall_work.model_dump(mode="json"),
                },
            ),
            lease=lease,
        )
        checkpoint.last_event_sequence = event.sequence
        await uow.checkpoints.write(run.id, checkpoint, full=True, lease=lease)
        return checkpoint
