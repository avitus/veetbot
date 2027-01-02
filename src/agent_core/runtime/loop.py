"""The provider-neutral run loop; it computes an outcome and ends no run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol, cast
from uuid import UUID

from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.artifacts import (
    ARTIFACT_ATTACH,
    generated_in_chat,
    reply_attachments,
    reply_file_reference,
)
from agent_core.domain.browser import (
    BROWSER_AUTH_INTERRUPTION_MARKER,
    BrowserAuthenticationWait,
    BrowserObservation,
    BrowserProfileStatus,
    browser_origin,
)
from agent_core.domain.context import ContextPlan, WorkingState
from agent_core.domain.errors import (
    ApprovalRequiredError,
    BudgetExceededError,
    ChildRunRequiredError,
    ContextOverflow,
    NotFoundError,
    UserInputRequiredError,
)
from agent_core.domain.events import TOOL_RESULT_EVENTS, NewEvent
from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.failures import log_failure
from agent_core.domain.memory import RecallQuery
from agent_core.domain.messages import (
    AssistantMessage,
    ConversationItem,
    ModelAttempt,
    ModelCompletedEvent,
    ModelEvent,
    ModelFailedEvent,
    ModelFailure,
    ModelRequest,
    ModelTransientError,
    ModelTurn,
    ModelUsage,
    ReasoningEffort,
    ResolvedModel,
    StopReason,
    TextDeltaEvent,
    TextPart,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.pending_inputs import follow_up_derivation, settlement_payload
from agent_core.domain.persistence import WorkerLease
from agent_core.domain.policies import TrustLevel
from agent_core.domain.recall_execution import RecallExecutionPermit, recall_phase
from agent_core.domain.runs import (
    BudgetScope,
    FailureReason,
    OutcomeKind,
    ProviderContinuation,
    RecallWorkBudget,
    Run,
    RunCheckpoint,
    RunFailure,
    RunOutcome,
    Step,
)
from agent_core.domain.semantic_reader import reader_identity
from agent_core.domain.sessions import SESSION_BROWSER_PROFILE_METADATA_KEY
from agent_core.domain.tools import ToolInvocationStatus, ToolOutcome, ToolOutcomeStatus
from agent_core.model.streaming import ModelStreamError, validated_stream
from agent_core.ports.context import Compactor, PressureAwareContextBuilder, TokenEstimator
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.dispatch import CancellationToken
from agent_core.ports.models import ModelProvider, RunModelRouter
from agent_core.ports.notifications import RunNotificationProducer
from agent_core.ports.persistence import PromoteFollowUps, UnitOfWorkFactory
from agent_core.ports.repositories import BudgetLedger
from agent_core.runtime.compaction import summarize_events
from agent_core.runtime.response_text import response_text_stream
from agent_core.runtime.skill_draft_text import DraftSizeFeedback, draft_preparer

type ToolDispatch = Callable[..., Awaitable[list[ToolResultItem]]]
type ModelEventCallback = Callable[[Run, ModelEvent], Awaitable[None]]
type AddOpenQuestion = Callable[[WorkingState, str], WorkingState]


class RecallPreparation(Protocol):
    async def plan(self, run: Run, checkpoint: RunCheckpoint) -> Sequence[RecallQuery]: ...

    async def prepare(self, run: Run, queries: Sequence[RecallQuery]) -> None: ...


@dataclass(slots=True)
class RunContext:
    run: Run
    checkpoint: RunCheckpoint
    agent: AgentSpec
    principal: Principal
    context_builder: PressureAwareContextBuilder
    context_plan: ContextPlan
    compactor: Compactor
    token_estimator: TokenEstimator
    model_provider: ModelProvider
    resolved_model: ResolvedModel
    budgets: BudgetLedger
    uow_factory: UnitOfWorkFactory
    lease: WorkerLease | None
    clock: Clock
    ids: IdFactory
    token: CancellationToken
    dispatch_tools: ToolDispatch
    add_open_question: AddOpenQuestion
    model_router: RunModelRouter | None = None
    prepare_skill_markdown: Callable[[str, str], str] | None = None
    notification_producer: RunNotificationProducer | None = None
    finalization_write_probe: Callable[[str], None] | None = None
    # ADR-0324: how the terminal transition starts the next run, and what it started.
    promote_follow_ups: PromoteFollowUps | None = None
    promoted_run_id: UUID | None = None
    owner_call_chat: bool = False
    on_model_event: ModelEventCallback | None = None
    max_internal_attempts: int = 3
    identical_call_threshold: int = 5
    identical_denial_threshold: int = 3
    max_compactions_per_step: int = 2
    # ADR-0119: the owner's chat effort, when this run's model accepts it.
    reasoning_effort: ReasoningEffort | None = None
    # ADR-0144: a chat run asks for a reasoning summary its client can show.
    reasoning_summary: bool = False
    prepare_recall: RecallPreparation | None = None
    recall_permit: RecallExecutionPermit | None = None
    recall_elapsed_time: Callable[[], float] | None = None
    feed_report_workflow: dict[str, Any] | None = None


class CheckpointContext(Protocol):
    run: Run
    checkpoint: RunCheckpoint
    uow_factory: UnitOfWorkFactory
    lease: WorkerLease | None
    clock: Clock


async def _append_event(
    context: CheckpointContext, event_type: str, payload: dict[str, Any] | None = None
) -> None:
    async with context.uow_factory() as uow:
        await uow.events.append(
            NewEvent(
                session_id=context.run.session_id,
                run_id=context.run.id,
                event_type=event_type,
                actor_type="runtime",
                payload=payload or {},
            ),
            lease=context.lease,
        )


async def complete_reply(context: RunContext, message: AssistantMessage) -> AssistantMessage:
    """Record the final reply with every file the run exported (ADR-0122).

    One unit of work chooses the files, keeps them for the life of the
    conversation, and records the reply, so a fenced lease or an erasure fence
    rolls all three back together. The returned object is also the run's final
    message: `run.completed` repeats it, and a client that compares the two
    must see the same content.
    """

    reply = message
    async with context.uow_factory() as uow:
        exported = reply_attachments(
            await uow.artifacts.list_for_run(context.run.id, context.principal),
            now=context.clock.now(),
        )
        retained = []
        if exported:
            retained = await uow.artifacts.retain_for_reply(
                [artifact.id for artifact in exported],
                context.principal,
                run_id=context.run.id,
            )
        # Use durable successes, including bridge calls and calls before compaction.
        # Never retain or change the source run's expiry on a subsequent reply.
        if ARTIFACT_ATTACH in context.agent.enabled_tools:
            seen = {file.id for file in retained}
            selections = await uow.invocations.list_for_run(
                context.run.id, context.principal, tool_name=ARTIFACT_ATTACH
            )
            for call in selections:
                if call.status is not ToolInvocationStatus.SUCCEEDED or not call.structured_result:
                    continue
                artifact_id = UUID(call.structured_result["artifact_id"])
                if artifact_id in seen:
                    continue
                try:
                    original = await uow.artifacts.get(artifact_id, context.principal)
                except NotFoundError:
                    continue
                if generated_in_chat(original, context.run.session_id):
                    retained.append(original)
                    seen.add(artifact_id)
        if retained:
            reply = message.model_copy(
                update={
                    "content": [
                        *message.content,
                        *(reply_file_reference(artifact) for artifact in retained),
                    ]
                },
                deep=True,
            )
        await uow.events.append(
            NewEvent(
                session_id=context.run.session_id,
                run_id=context.run.id,
                event_type="assistant.message.completed",
                actor_type="runtime",
                payload={"message": reply.model_dump(mode="json")},
            ),
            lease=context.lease,
        )
    # Only a committed reply replaces the turn's copy in the checkpoint.
    conversation = context.checkpoint.conversation
    for index, item in enumerate(conversation):
        if item is message:
            conversation[index] = reply
    return reply


def _record_open_question(
    checkpoint: RunCheckpoint,
    question: str,
    add_open_question: AddOpenQuestion,
) -> WorkingState:
    raw = checkpoint.working_state.get("context")
    state = WorkingState() if raw is None else WorkingState.model_validate(raw)
    updated = add_open_question(state, question)
    checkpoint.working_state["context"] = updated.model_dump(mode="json")
    checkpoint.working_state["outstanding_question_text"] = question
    return updated


async def build_with_pressure(context: RunContext, step: Step) -> ModelRequest:
    """Measure, compact through a checkpoint write, and only then build."""

    while True:
        context.checkpoint.budget_state["context_model_id"] = (
            f"{context.resolved_model.provider}:{context.resolved_model.model}"
        )
        context.checkpoint.budget_state["context_seed_event_sequence"] = (
            context.run.seed_event_sequence
        )
        await prepare_recall(context)
        model_input = context.checkpoint
        report = None
        if (
            model_input.working_state.get("browser_workflow_report_only")
            and model_input.working_state.get("browser_workflow", {}).get("report")
            == "x_home_briefing"
        ):
            from agent_core.runtime.browser_feed import feed_report_checkpoint

            report = feed_report_checkpoint(model_input)
            model_input = report.checkpoint
        with recall_phase(context.recall_permit):
            assembled = await context.context_builder.assemble(
                context.run,
                model_input,
                context.agent,
                context.principal,
            )
        pressure = assembled.pressure
        limitation = assembled.request.metadata.get("recall_limitation")
        if limitation is not None and pressure.fits:
            # The turn went without automatic recall. The marker in context
            # tells the model; this event tells the operator (ADR-0282).
            await _append_event(
                context,
                "memory.recall.limited",
                {"step_number": step.step_number, "reason": limitation},
            )
        if pressure.yield_steps or not pressure.fits:
            await _append_event(
                context,
                "context.budget.pressure",
                {
                    "step_number": step.step_number,
                    "reason": pressure.reason,
                    "fits": pressure.fits,
                    "total_tokens": pressure.total_tokens,
                    "capacity_tokens": pressure.capacity_tokens,
                    "yield_steps": list(pressure.yield_steps),
                },
            )
        if pressure.fits or (
            assembled.optional_compaction and step.compactions >= context.max_compactions_per_step
        ):
            context.feed_report_workflow = (
                report.workflow_for(assembled.retained_tool_results) if report else None
            )
            return assembled.request
        if not pressure.compactable or step.compactions >= context.max_compactions_per_step:
            await _append_event(
                context,
                "context.budget.exceeded",
                {
                    "step_number": step.step_number,
                    "reason": pressure.reason,
                    "compactions": step.compactions,
                },
            )
            raise ContextOverflow(pressure.reason)

        async def summarize(evidence: str) -> str | None:
            if _synthesis_reserve_dimension(
                context.run, now=context.clock.now(), step_in_progress=True
            ):
                return None
            return await summarize_events(context, step, evidence)

        updated, result = await context.compactor.compact(
            context.checkpoint,
            context.context_plan.budget.model_copy(
                update={"history_tokens": pressure.history_budget_tokens}
            ),
            pressure.reason,
            summarize=summarize,
        )
        if assembled.optional_compaction:
            # Estimate the actual framed summary with the current model correction.
            # A discretionary refresh must never evict a request that already fits.
            candidate = model_input.model_copy(
                update={"active_compaction": updated.active_compaction}
            )
            with recall_phase(context.recall_permit):
                measured = await context.context_builder.measure(
                    context.run, candidate, context.agent, context.principal
                )
            if not measured.fits or measured.total_tokens >= pressure.total_tokens:
                context.feed_report_workflow = (
                    report.workflow_for(assembled.retained_tool_results) if report else None
                )
                return assembled.request
        context.checkpoint = updated
        step.compactions += 1
        await _append_event(
            context,
            "context.compacted",
            {
                "step_number": step.step_number,
                "reason": pressure.reason,
                "depth": result.depth,
                "source_event_ids": list(result.source_event_ids),
                "replaced_through_sequence": result.replaced_through_sequence,
                "tokens_before": result.tokens_before,
                "tokens_after": result.tokens_after,
                "compactor_version": result.compactor_version,
            },
        )
        await checkpoint(context, "compaction")


# Provider preparation (query vectors) and the searches it serves keep separate
# clocks: preparation may take at most RECALL_PREPARATION_SECONDS, and the
# searches get RECALL_SEARCH_SECONDS from the moment preparation returns. The
# durable reservation bounds both together per phase (ADR-0309). Legacy
# reservations keep ADR-0282's absolute run-wide deadline.
logger = logging.getLogger(__name__)

RECALL_PREPARATION_SECONDS = 5.0
RECALL_SEARCH_SECONDS = 10.0


async def prepare_recall(
    context: RunContext, *, pending_batch_budget: dict[str, int] | None = None
) -> None:
    """Reserve optional work durably; cache misses and resume cannot renew it."""
    if context.prepare_recall is None:
        return
    context.token.raise_if_cancelled()
    started = context.clock.now()
    execution_bound = bool(getattr(context.prepare_recall, "execution_budget", False))
    elapsed_time = context.recall_elapsed_time or (lambda: context.clock.now().timestamp())
    if execution_bound:
        context.recall_permit = RecallExecutionPermit(
            context.principal.tenant_id,
            context.principal.principal_id,
            context.run.session_id,
            context.run.id,
            0,
            started,
            context.clock.now,
            elapsed_time,
        )
    budget = context.checkpoint.recall_work
    deliberate = bool(context.checkpoint.pending_tool_calls)
    # A later build step refreshes the automatic round already reserved for
    # this run: fresh search clock, no new slots. New phase clocks are persisted.
    refresh = budget is not None and budget.automatic and not deliberate
    phase_clocks = execution_bound and (budget is None or budget.phase_key is not None)
    phase_key = (
        "deliberate:"
        + hashlib.sha256(
            json.dumps(
                sorted(call["call_id"] for call in context.checkpoint.pending_tool_calls)
            ).encode()
        ).hexdigest()
        if deliberate
        else f"automatic:{step_number_at(context.run.step_count, context.checkpoint)}"
    )
    if phase_clocks and budget is not None and budget.phase_key == phase_key:
        return  # A checkpointed phase cannot recreate a spent or lost execution permit.
    if not phase_clocks and budget is not None and started >= budget.deadline_at:
        return
    if budget is not None and not refresh and (budget.searches >= 4 or budget.rounds >= 2):
        return
    try:
        async with asyncio.timeout(1):
            queries = tuple(await context.prepare_recall.plan(context.run, context.checkpoint))
    except Exception as exc:
        # Execution-bound planning failure retains the zero-search permit for this
        # step. The run goes on; planning is part of preparation, so the operator
        # reads the same two records, told apart by their phase.
        if isinstance(exc, TimeoutError):
            logger.warning(
                "recall_preparation_timed_out",
                extra={
                    "run_id": str(context.run.id),
                    "step_number": context.run.step_count,
                    "recall_phase": "planning",
                },
            )
        else:
            log_failure(
                logger,
                "recall_preparation_failed",
                exc,
                phase="recall_planning",
                run_id=str(context.run.id),
                step_number=context.run.step_count,
            )
        return
    context.token.raise_if_cancelled()
    remaining = 4 - (0 if budget is None else budget.searches)
    reservation_seconds = (
        RECALL_PREPARATION_SECONDS + RECALL_SEARCH_SECONDS if execution_bound else 10
    )
    deadline = (
        started + timedelta(seconds=reservation_seconds)
        if budget is None or phase_clocks
        else budget.deadline_at
    )
    if phase_clocks and context.run.deadline_at is not None:
        deadline = min(deadline, context.run.deadline_at)
    slots = len(queries) * (2 if execution_bound and not deliberate else 1)
    if refresh:
        if not queries or context.clock.now() >= deadline:
            return
    elif not 1 <= slots <= remaining or context.clock.now() >= deadline:
        return
    if not refresh or phase_clocks:
        context.checkpoint.recall_work = RecallWorkBudget(
            searches=(0 if refresh else slots) + (0 if budget is None else budget.searches),
            rounds=(1 if deliberate else 0) + (0 if budget is None else budget.rounds),
            deadline_at=deadline,
            automatic=(not deliberate) or (budget is not None and budget.automatic),
            phase_key=phase_key if phase_clocks else None,
        )
        # This write is authoritative and must not be swallowed as optional work.
        await checkpoint(context, "memory_preparation", pending_batch_budget=pending_batch_budget)
    try:
        remaining_seconds = (deadline - context.clock.now()).total_seconds()
        if remaining_seconds > 0:
            # Preparation never spends the searches' own window. Existing
            # cleanup may take three seconds; it cannot admit new work.
            preparation_seconds = (
                min(RECALL_PREPARATION_SECONDS, remaining_seconds)
                if execution_bound
                else remaining_seconds + 3
            )
            async with asyncio.timeout(preparation_seconds):
                await context.prepare_recall.prepare(context.run, queries)
    except TimeoutError:
        logger.warning(
            "recall_preparation_timed_out",
            extra={"run_id": str(context.run.id), "step_number": context.run.step_count},
        )
    except Exception as exc:
        log_failure(
            logger,
            "recall_preparation_failed",
            exc,
            phase="recall_preparation",
            run_id=str(context.run.id),
            step_number=context.run.step_count,
        )
    context.token.raise_if_cancelled()
    if execution_bound:
        # The searches' clock starts now, inside the durable reservation.
        context.recall_permit = RecallExecutionPermit(
            context.principal.tenant_id,
            context.principal.principal_id,
            context.run.session_id,
            context.run.id,
            slots,
            min(deadline, context.clock.now() + timedelta(seconds=RECALL_SEARCH_SECONDS)),
            context.clock.now,
            elapsed_time,
        )


def _apply_context_origin_trust(checkpoint_state: RunCheckpoint, request: ModelRequest) -> None:
    try:
        checkpoint_state.context_origin_trust = TrustLevel(
            request.metadata.get("context_origin_trust", TrustLevel.USER.value)
        )
    except ValueError as exc:
        raise ContextOverflow("context builder returned an invalid trust marker") from exc


async def checkpoint(
    context: RunContext,
    trigger: str,
    *,
    pending_batch_budget: dict[str, int] | None = None,
) -> None:
    """Advance the materialized M1 checkpoint and record the checkpoint event."""

    previous = context.checkpoint.model_copy(deep=True)
    refunded = refunded_steps(context.checkpoint)
    context.checkpoint.budget_state = {
        "step_count": context.run.step_count,
        "model_call_count": context.run.model_call_count,
        "tool_call_count": context.run.tool_call_count,
        "usage": context.run.usage.model_dump(mode="json"),
        "context_model_id": (f"{context.resolved_model.provider}:{context.resolved_model.model}"),
        "context_seed_event_sequence": context.run.seed_event_sequence,
        "context_reader_sha256": reader_identity(
            context.resolved_model,
            reasoning_effort=context.reasoning_effort,
            reasoning_summary=context.reasoning_summary,
            registry_version=(
                None
                if context.checkpoint.provider_pin is None
                else context.checkpoint.provider_pin.registry_version
            ),
        ),
    }
    if refunded:
        # Absent until a step is refunded, so other runs' checkpoints are unchanged.
        context.checkpoint.budget_state[_REFUNDED_STEPS] = refunded
    if pending_batch_budget is not None:
        # A resumed batch still belongs to its proposing step until dispatch
        # finishes. Other usage and the new recall reservation remain current.
        context.checkpoint.budget_state.update(
            {key: pending_batch_budget[key] for key in ("step_count", "tool_call_count")}
        )
    context.checkpoint.version += 1
    context.checkpoint.status = context.run.status
    context.checkpoint.created_at = context.clock.now()
    full = (
        context.checkpoint.version == 1
        or context.checkpoint.version % 8 == 1
        or trigger in {"compaction", "suspended", "cancelled", "failed", "final"}
    )
    try:
        async with context.uow_factory() as uow:
            event = await uow.events.append(
                NewEvent(
                    session_id=context.run.session_id,
                    run_id=context.run.id,
                    event_type="run.checkpointed",
                    actor_type="runtime",
                    payload={
                        "version": context.checkpoint.version,
                        "trigger": trigger,
                        "full": full,
                        "recall_work": None
                        if context.checkpoint.recall_work is None
                        else context.checkpoint.recall_work.model_dump(mode="json"),
                        **(
                            {"runtime_tool_call": context.checkpoint.pending_tool_calls[0]}
                            if trigger in {"browser_recovery", "browser_workflow", "skill_draft"}
                            else {}
                        ),
                    },
                ),
                lease=context.lease,
            )
            context.checkpoint.last_event_sequence = event.sequence
            await uow.checkpoints.write(
                context.run.id,
                context.checkpoint,
                full=full,
                lease=context.lease,
            )
    except BaseException:
        context.checkpoint = previous
        raise


def _elapsed_ms(started_at: datetime, finished_at: datetime | None) -> int | None:
    """Whole milliseconds between two clock readings, or None when the second never came."""
    if finished_at is None:
        return None
    return max(0, round((finished_at - started_at).total_seconds() * 1000))


def _failure(
    context: RunContext,
    reason: FailureReason,
    error_class: str,
    message: str,
    step: Step | None,
    details: dict[str, Any] | None = None,
) -> RunOutcome:
    return RunOutcome(
        kind=OutcomeKind.FAILED,
        failure=RunFailure(
            reason=reason,
            error_class=error_class,
            message=message,
            step_number=None if step is None else step.step_number,
            attempt_number=None if step is None else step.attempt_count,
            occurred_at=context.clock.now(),
            details={} if details is None else details,
        ),
    )


def _provider_failure_details(error: ModelFailure) -> dict[str, Any]:
    details: dict[str, Any] = {"provider": error.provider}
    if error.provider_code is not None:
        details["provider_code"] = error.provider_code
    if error.http_status is not None:
        details["http_status"] = error.http_status
    if error.provider_parameter is not None:
        details["provider_parameter"] = error.provider_parameter
    return details


def select_final_message(turn: ModelTurn) -> AssistantMessage | None:
    if not turn.assistant_messages:
        return None
    return turn.assistant_messages[-1]


def _has_final_text(message: AssistantMessage | None) -> bool:
    return message is not None and any(
        isinstance(part, TextPart) and part.text for part in message.content
    )


# ADR-0130: how many times a run's identical-call counts may restart on new
# evidence, across all calls.
MAXIMUM_EVIDENCE_RESETS = 32


def apply_tool_evidence(working_state: dict[str, Any], calls: Sequence[ToolCallItem]) -> None:
    """ADR-0130: an identical call that observed something new restarts its
    count, at most MAXIMUM_EVIDENCE_RESETS times a run."""

    evidence = working_state.pop("tool_evidence", None)
    if not isinstance(evidence, dict):
        return
    counts = working_state.get("identical_calls")
    recorded = working_state.setdefault("identical_call_evidence", {})
    if not isinstance(counts, dict) or not isinstance(recorded, dict):
        return
    for call in calls:
        key = evidence.get(call.call_id)
        if not isinstance(key, str):
            continue
        fingerprint = f"{call.name}:{call.raw_arguments}"
        previous = recorded.get(fingerprint)
        recorded[fingerprint] = key
        if previous is None or previous == key:
            continue
        resets = int(working_state.get("identical_call_resets", 0))
        if int(counts.get(fingerprint, 0)) > 1 and resets < MAXIMUM_EVIDENCE_RESETS:
            counts[fingerprint] = 1
            working_state["identical_call_resets"] = resets + 1


def _synthesis_reserve_dimension(
    run: Run,
    *,
    now: datetime | None = None,
    step_in_progress: bool = False,
    before_model_attempt: bool = False,
) -> str | None:
    """Name the first run budget whose final-synthesis reserve began."""

    limits = run.limits
    remaining_tool_calls = limits.max_tool_calls - run.tool_call_count
    if remaining_tool_calls <= 0:
        # Exhaustion is not a reserve. Even all-zero reserves owe the model one
        # tool-free turn to answer from the evidence it already gathered.
        return "tool_calls"
    if not (
        limits.synthesis_reserve_steps
        or limits.synthesis_reserve_model_calls
        or limits.synthesis_reserve_tool_calls
        or limits.synthesis_reserve_cost
    ):
        return None
    if now is not None and run.deadline_at is not None:
        duration = (run.deadline_at - run.created_at).total_seconds()
        reserve = min(60.0, max(0.0, duration / 5))
        if (run.deadline_at - now).total_seconds() <= reserve:
            return "time"
    remaining_steps = limits.max_steps - run.step_count + int(step_in_progress)
    if remaining_steps <= limits.synthesis_reserve_steps:
        return "steps"
    # Charging this attempt advances the model-call count before dispatch.
    # Send the control now if that charge will activate the existing guard.
    remaining_model_calls = (
        limits.max_model_calls - run.model_call_count - int(before_model_attempt)
    )
    if remaining_model_calls <= limits.synthesis_reserve_model_calls:
        return "model_calls"
    if remaining_tool_calls <= limits.synthesis_reserve_tool_calls:
        return "tool_calls"
    if limits.max_cost is not None and (
        limits.max_cost - run.usage.cost <= limits.synthesis_reserve_cost
    ):
        return "cost"
    return None


def _loop_synthesis_needed(context: RunContext) -> bool:
    """Leave an answer opportunity before another unchanged call trips the breaker.

    Read the checkpoint counter after tool evidence has reset progressing calls,
    including a batch finished by approval or crash recovery.
    """

    counts = context.checkpoint.working_state.get("identical_calls", {})
    return isinstance(counts, dict) and any(
        int(count) >= context.identical_call_threshold - 1 for count in counts.values()
    )


def latest_tool_turn(
    conversation: Sequence[ConversationItem],
) -> tuple[list[ToolCallItem], set[str]]:
    """Return the most recent batch of calls and the IDs its trailing results answered."""
    end = len(conversation)
    while end and isinstance(conversation[end - 1], ToolResultItem):
        end -= 1
    start = end
    while start and isinstance(conversation[start - 1], ToolCallItem):
        start -= 1
    calls = [item for item in conversation[start:end] if isinstance(item, ToolCallItem)]
    answered = {item.call_id for item in conversation[end:] if isinstance(item, ToolResultItem)}
    return calls, answered


async def _just_dispatched_call(context: RunContext) -> bool:
    """A successful placement belongs to this run regardless of the outer tool batch."""
    if not context.owner_call_chat or not context.run.tool_call_count:
        return False
    async with context.uow_factory() as uow:
        return await uow.invocations.has_succeeded(
            context.run.id, "mcp.bland_call.start_call", context.principal
        )


def _synthesis_only_request(
    request: ModelRequest, dimension: str, workflow: dict[str, Any] | None = None
) -> ModelRequest:
    """Add a volatile platform control that protects final-synthesis headroom."""

    reason = (
        "Runtime control: repeated-tool synthesis is required because an identical "
        "tool call is one repetition away from the loop limit. Do not call tools. "
        "Synthesize the best-supported final answer from evidence already in the "
        "conversation, state any remaining gap, and explain that research stopped "
        "because it was repeating. Do not claim the unfinished work is complete."
        if dimension == "repeated_tool_calls"
        else (
            "Runtime control: the final-synthesis reserve is active "
            f"because the run {dimension} budget is exhausted. Do not call "
            "tools. Synthesize the best-supported final answer from evidence "
            "already in the conversation and state any remaining gap."
        )
    )
    if dimension == "call_dispatched":
        reason = (
            "The call was dispatched. Acknowledge it and finish this turn. "
            "The outcome will be collected after the call ends."
        )
    extra = ""
    if dimension == "browser_workflow" and workflow and workflow.get("report") == "x_home_briefing":
        from agent_core.runtime.browser_feed import feed_report_control

        extra = feed_report_control(workflow)
    control = UserMessage(
        content=[
            TextPart(
                text=(
                    "Runtime control: the reviewed browser workflow has stopped. Do not call tools "
                    "or repeat its actions. Report only what the existing evidence confirms, "
                    "and state any unverified outcome or remaining gap." + extra
                    if dimension == "browser_workflow"
                    else reason
                )
            )
        ],
        trust=TrustLevel.PLATFORM,
        principal_id=None,
    )
    return request.model_copy(
        update={"conversation": [*request.conversation, control], "tool_choice": "none"},
        deep=True,
    )


def _fit_tool_batch(
    run: Run,
    calls: list[ToolCallItem],
    *,
    used: int | None = None,
    now: datetime | None = None,
    step_in_progress: bool = False,
) -> tuple[list[ToolCallItem], list[tuple[ToolCallItem, ToolResultItem]]]:
    """Split a batch into the calls that fit the tool-call budget and refusals.

    A refused call never reaches the tool executor, so nothing runs
    unaccounted for; its result tells the model to answer from what it has.
    `used` is the tool-call count the batch was proposed under, for a resumed
    batch whose usage the run's own count may already include.
    An unfinished model turn uses the same step accounting as its dispatch guard.
    """

    count = run.tool_call_count if used is None else used
    remaining = max(0, run.limits.max_tool_calls - count)
    reserve = (
        _synthesis_reserve_dimension(run, now=now, step_in_progress=step_in_progress)
        if now is not None
        else None
    )
    answer_reserved = reserve in {"time", "cost"}
    if answer_reserved:
        remaining = 0
    fitted = calls[:remaining]
    refused: list[tuple[ToolCallItem, ToolResultItem]] = []
    for call in calls[remaining:]:
        outcome = ToolOutcome(
            status=ToolOutcomeStatus.FAILED,
            action=call.name,
            reason_code="tool.budget_exhausted",
            message=(
                f"Not performed. The remaining {reserve} is reserved for the final answer; "
                "answer from the evidence already gathered."
                if answer_reserved
                else "Not performed. The run's tool-call budget is exhausted; "
                "answer from the evidence already gathered."
            ),
            retryable=False,
            remediation="none",
        )
        refused.append(
            (
                call,
                ToolResultItem(
                    call_id=call.call_id,
                    content=[TextPart(text=outcome.model_dump_json())],
                    is_error=True,
                    trust=TrustLevel.PLATFORM,
                ),
            )
        )
    return fitted, refused


_REFUNDED_STEPS = "refunded_steps"


def refunded_steps(checkpoint_state: RunCheckpoint) -> int:
    """Return how many orchestration-only steps this run has been given back."""

    refunded = checkpoint_state.budget_state.get(_REFUNDED_STEPS, 0)
    return refunded if type(refunded) is int and refunded > 0 else 0


def step_number_at(step_count: int, checkpoint_state: RunCheckpoint) -> int:
    """Number a step so that a refund frees budget without reusing a number.

    The ledger gives a step back by lowering the run's step count (ADR-0342).
    Idempotency keys, per-step limits and the recall phase all read the step
    number, so the number adds back every step the checkpoint records as
    refunded. It equals the step count for a run that was never refunded.
    """

    return step_count + refunded_steps(checkpoint_state)


def meter_bridge(run: Run, step: Step, calls: Sequence[ToolCallItem]) -> None:
    """Give the bridge the room the tool-call limit has left beyond this batch.

    The room is for the whole step. Calls an earlier attempt of the step made
    are still on the run as unsettled, so they keep their place in it.
    """

    step.bridge_call_allowance = max(
        0, run.limits.max_tool_calls - run.tool_call_count - len(calls)
    )


def note_orchestration_turn(
    context: RunContext, step: Step, turn_calls: Sequence[ToolCallItem]
) -> bool:
    """Record an orchestration-only step in the checkpoint that is about to end it.

    Such a step called nothing but `sandbox.run_code`, and its scripts made at
    least one bridged call, in this attempt or an earlier one of the step. The
    count is written before the ledger refund: a stop between the two loses
    one refund, and can never repeat a step number or refund a step twice.
    """

    del step
    if not (
        context.run.usage.unsettled_bridged_calls
        and turn_calls
        and all(call.name == SANDBOX_RUN_CODE_TOOL_NAME for call in turn_calls)
    ):
        return False
    context.checkpoint.budget_state[_REFUNDED_STEPS] = refunded_steps(context.checkpoint) + 1
    return True


async def settle_bridged_calls(context: RunContext, step: Step, *, refund: bool) -> None:
    """Count a step's bridged calls, then give back an orchestration-only step.

    Each bridged call was recorded on the run when it was dispatched. Here the
    step's calls move into the tool-call count in one write. Both writes
    follow the checkpoint that ends the step. That checkpoint holds no pending
    batch, so the resume path's tool-usage watermark never has to tell a
    batch's own count from the calls its scripts made. A stop before this
    write leaves the calls on the run, and the next step counts them first.
    """

    await context.budgets.settle_bridged_calls(context.run, step=step)
    if refund:
        await context.budgets.refund_orchestration_turn(context.run, step=step)


async def _record_refusals(
    context: RunContext, refused: list[tuple[ToolCallItem, ToolResultItem]]
) -> None:
    """Append each budget refusal to the log, then to the conversation.

    A checkpoint stores its conversation as session history, which is built
    from events, so a refusal held only in memory leaves its call unanswered
    for every later reader of that history. A refusal is a pipeline failure,
    not a policy denial, so it is recorded as `tool.call.failed` in the shape
    of the tool pipeline's own refusals. It is not tool usage.
    """

    if not refused:
        return
    recorded: list[ToolResultItem] = []
    async with context.uow_factory() as uow:
        for call, result in refused:
            event = await uow.events.append(
                NewEvent(
                    session_id=context.run.session_id,
                    run_id=context.run.id,
                    event_type="tool.call.failed",
                    actor_type="runtime",
                    payload={
                        "name": call.name,
                        "call_id": call.call_id,
                        "reason_code": "tool.budget_exhausted",
                        "result_item": result.model_dump(mode="json"),
                    },
                ),
                lease=context.lease,
            )
            recorded.append(result.model_copy(update={"source_event_sequence": event.sequence}))
    context.checkpoint.conversation.extend(recorded)


async def with_event_sequences(
    context: RunContext, results: list[ToolResultItem]
) -> list[ToolResultItem]:
    """Give each new result the sequence of the event that recorded it (ADR-0258).

    History rebuilt from the log carries it already. Without it, a result of
    the current run truncates to ``event:pending`` and a working-state fact
    has nothing to cite. A replayed result recorded by an earlier attempt
    keeps none, as before.
    """

    if all(result.source_event_sequence is not None for result in results):
        return results
    async with context.uow_factory() as uow:
        events = await uow.events.list_after(
            context.run.session_id,
            context.checkpoint.last_event_sequence,
            context.principal,
            run_id=context.run.id,
        )
    recorded: dict[object, int] = {}
    # A repeated call identifier picks out no one event, so its results keep
    # none; the duplicate still fails the run before the next model request.
    ambiguous: set[object] = {
        result.call_id
        for index, result in enumerate(results)
        if any(other.call_id == result.call_id for other in results[:index])
    }
    for event in events:
        if event.event_type in TOOL_RESULT_EVENTS:
            call_id = event.payload.get("call_id")
            if call_id in recorded:
                ambiguous.add(call_id)
            recorded[call_id] = event.sequence
    return [
        result
        if result.source_event_sequence is not None
        or result.call_id not in recorded
        or result.call_id in ambiguous
        else result.model_copy(update={"source_event_sequence": recorded[result.call_id]})
        for result in results
    ]


def _denied_outcome(result: ToolResultItem) -> ToolOutcome | None:
    for part in result.content:
        if not isinstance(part, TextPart):
            continue
        try:
            outcome = ToolOutcome.model_validate_json(part.text)
        except ValueError:
            continue
        if outcome.status is ToolOutcomeStatus.DENIED:
            return outcome
    return None


def _reconcile_context_estimate(
    context: RunContext, request: ModelRequest, usage: ModelUsage
) -> None:
    raw_total = request.metadata.get("context_total_tokens")
    raw_reserve = request.metadata.get("context_reserve_tokens", "0")
    if raw_total is None or usage.input_tokens <= 0:
        return
    try:
        estimated = max(1, int(raw_total) - int(raw_reserve))
    except (TypeError, ValueError):
        return
    context.token_estimator.reconcile(
        f"{context.resolved_model.provider}:{context.resolved_model.model}",
        estimated,
        usage.input_tokens,
    )


async def _record_denials(
    context: RunContext,
    step: Step,
    calls: list[ToolCallItem],
    results: list[ToolResultItem],
) -> bool:
    denied = [
        (call, outcome)
        for call, result in zip(calls, results, strict=True)
        if (outcome := _denied_outcome(result)) is not None
    ]
    if not denied:
        return False
    async with context.uow_factory() as uow:
        invocations = await uow.invocations.list_for_run(context.run.id, context.principal)
    hashes = {
        invocation.call_id: invocation.normalized_arguments_hash
        for invocation in invocations
        if invocation.step_number == step.step_number
        and invocation.normalized_arguments_hash is not None
    }
    counters = context.checkpoint.working_state.setdefault("identical_denials", {})
    if not isinstance(counters, dict):
        raise RuntimeError("the identical-denial counter was malformed")
    tripped = False
    for call, outcome in denied:
        arguments_hash = hashes.get(call.call_id)
        if arguments_hash is None:
            canonical = json.dumps(
                call.arguments,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            arguments_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        key = json.dumps([call.name, arguments_hash, outcome.reason_code], separators=(",", ":"))
        count = int(counters.get(key, 0)) + 1
        counters[key] = count
        tripped = tripped or count >= context.identical_denial_threshold
    return tripped


async def recover_browser_failure(
    context: RunContext,
    step: Step,
    calls: list[ToolCallItem],
    results: list[ToolResultItem],
    *,
    allow_refresh: bool = True,
) -> None:
    """Queue a separate bounded read or owner question, never an action replay."""
    failures: set[str] = set()
    recovered_uncertain_action = False
    for call, result in zip(calls, results, strict=True):
        if call.name not in {"browser.observe", "browser.navigate", "browser.act"}:
            continue
        if call.call_id != result.call_id:
            continue
        if not result.is_error:
            for part in result.content[:1]:
                if isinstance(part, TextPart):
                    try:
                        observed = BrowserObservation.model_validate_json(part.text)
                    except ValueError:
                        continue
                    if observed.interruption == "needs_user":
                        failures.add("tool.browser.needs_user")
            continue
        for part in result.content[:1]:
            if not isinstance(part, TextPart):
                continue
            try:
                outcome = ToolOutcome.model_validate_json(part.text)
            except ValueError:
                continue
            if outcome.action == call.name:
                failures.add(outcome.reason_code)
                if (
                    call.name == "browser.act"
                    and outcome.status is ToolOutcomeStatus.UNCERTAIN
                    and outcome.reason_code == "tool.outcome_unknown"
                ):
                    # The previous worker recorded dispatch but could not save the result.
                    recovered_uncertain_action = True
                if (
                    call.name == "browser.act"
                    and outcome.reason_code == "tool.browser.outcome_unknown"
                    and any(
                        isinstance(hint, TextPart) and hint.text == BROWSER_AUTH_INTERRUPTION_MARKER
                        for hint in result.content[1:]
                    )
                ):
                    failures.add("tool.browser.needs_user")
    available = set(context.context_plan.tool_names) | set(context.context_plan.deferred_tool_names)
    if context.run.tool_call_count >= context.run.limits.max_tool_calls:
        return
    needs_user = bool(
        failures & {"tool.browser.authentication_required", "tool.browser.needs_user"}
    )
    wait = None
    if needs_user:
        name, counter, maximum = "conversation.ask_user", "browser_auth_interruptions", 2
        wait = await prepare_browser_auth_wait(context)
        if wait is not None:
            episode = f"{wait.profile_id}:{wait.generation}"
            if context.checkpoint.working_state.get("browser_auth_episode") == episode:
                return
        arguments: dict[str, Any] = {
            "question": (
                "Please sign in to this chat's website in Website Access on your device, "
                + (
                    "and I will continue automatically once sign-in is verified. "
                    if wait
                    else "then reply here to continue. "
                )
                + "Keep passwords, verification codes and CAPTCHA "
                "answers in the sign-in window. I will read fresh evidence before continuing; "
                "the interrupted operation will not be replayed."
            )
        }
    elif recovered_uncertain_action or failures & {
        "tool.browser.page_changed",
        "tool.browser.element_not_found",
    }:
        if not allow_refresh or any(call.call_id.startswith("browser-recovery:") for call in calls):
            return
        name, counter, maximum = "browser.observe", "browser_recovery_reads", 3
        arguments = {}
    else:
        return
    if name not in available:
        return
    count = context.checkpoint.working_state.get(counter, 0)
    if type(count) is not int or not 0 <= count < maximum:
        return
    context.checkpoint.working_state[counter] = count + 1
    call = ToolCallItem(
        call_id=f"browser-recovery:{context.ids.new_id()}",
        item_index=0,
        name=name,
        arguments=arguments,
        raw_arguments=json.dumps(arguments),
    )
    if needs_user:
        # Only the runtime can mark its question. A model can choose a similar
        # call ID or wording, including when a batch resumes after approval.
        context.checkpoint.working_state["browser_auth_call_id"] = call.call_id
        if wait is not None:
            context.checkpoint.working_state["browser_auth_episode"] = episode
            context.checkpoint.working_state["browser_auth_wait"] = wait.model_dump(mode="json")
    context.checkpoint.conversation.append(call)
    context.checkpoint.pending_tool_calls = [call.model_dump(mode="json")]
    await checkpoint(context, "browser_recovery")
    recovered = await context.dispatch_tools(
        run=context.run,
        checkpoint=context.checkpoint,
        tool_calls=[call],
        principal=context.principal,
        step=step,
        agent=context.agent,
        token=context.token,
        lease=context.lease,
    )
    await context.budgets.record_tool_usage(context.run, len(recovered), step=step)
    recovered = await with_event_sequences(context, recovered)
    context.checkpoint.conversation.extend(recovered)
    apply_tool_evidence(context.checkpoint.working_state, [call])
    context.checkpoint.pending_tool_calls = []
    # Only an authentication refusal from this read can lead to a question.
    # Its stale failures cannot lead to another recovery read.
    await recover_browser_failure(context, step, [call], recovered)


async def prepare_browser_auth_wait(context: RunContext) -> BrowserAuthenticationWait | None:
    try:
        async with context.uow_factory() as uow:
            session = await uow.sessions.get(context.run.session_id, context.principal)
            selected = session.metadata.get(SESSION_BROWSER_PROFILE_METADATA_KEY)
            if not isinstance(selected, str):
                return None
            profile = await uow.browser_profiles.get(UUID(selected), context.principal)
    except (ValueError, NotFoundError):
        return None
    if profile.status in {BrowserProfileStatus.PROVISIONING, BrowserProfileStatus.REVOKED}:
        return None
    resume_url = profile.allowed_origins[0] + "/"
    for item in reversed(context.checkpoint.conversation):
        candidate = None
        if isinstance(item, ToolCallItem) and item.name == "browser.navigate":
            candidate = item.arguments.get("url")
        elif isinstance(item, ToolResultItem) and not item.is_error:
            for part in item.content[:1]:
                if isinstance(part, TextPart):
                    try:
                        observed = BrowserObservation.model_validate_json(part.text)
                        if observed.interruption is None:
                            candidate = observed.url
                    except ValueError:
                        pass
        if isinstance(candidate, str):
            try:
                if browser_origin(candidate) in profile.allowed_origins:
                    resume_url = candidate
                    break
            except ValueError:
                pass
    now = context.clock.now()
    return BrowserAuthenticationWait(
        profile_id=profile.id,
        generation=profile.generation,
        started_at=now,
        resume_url=resume_url,
        expires_at=min(
            now + timedelta(minutes=15), context.run.deadline_at or now + timedelta(minutes=15)
        ),
    )


async def prepare_browser_connection_question(context: RunContext) -> None:
    if (
        context.checkpoint.working_state.get("browser_access_wait") is None
        or context.checkpoint.pending_tool_calls
        or context.checkpoint.working_state.get("outstanding_question_id") is not None
    ):
        return
    arguments = {
        "question": "Connect your X account using Website Access in this conversation. "
        "I will continue your follow request when it is connected."
    }
    call = ToolCallItem(
        call_id=f"browser-connection:{context.ids.new_id()}",
        item_index=0,
        name="conversation.ask_user",
        arguments=arguments,
        raw_arguments=json.dumps(arguments),
    )
    context.checkpoint.conversation.append(call)
    context.checkpoint.pending_tool_calls = [call.model_dump(mode="json")]
    await checkpoint(context, "browser_recovery")


async def _restore_sign_in_marker(context: RunContext) -> None:
    """Verify a pre-marker worker's pending question against its own checkpoint event."""
    saved = context.checkpoint
    working = saved.working_state
    raw = working.get("browser_auth_wait")
    if raw is None or "browser_auth_call_id" in working or len(saved.pending_tool_calls) != 1:
        return
    call = saved.pending_tool_calls[0]
    wait = BrowserAuthenticationWait.model_validate(raw)
    if (
        wait.question_id is not None
        or working.get("browser_auth_episode") != f"{wait.profile_id}:{wait.generation}"
        or call.get("name") != "conversation.ask_user"
        or not str(call.get("call_id")).startswith("browser-recovery:")
    ):
        return
    # The same recovery trigger is also used for connection questions. Neither
    # the prefix nor a leftover wait alone proves the runtime authored this call.
    cursor = saved.last_event_sequence + 1
    async with context.uow_factory() as uow:
        while True:
            event = await uow.events.latest_before(
                context.run.session_id,
                cursor,
                "run.checkpointed",
                context.principal,
                run_id=context.run.id,
            )
            if event is None or event.actor_type != "runtime":
                return
            if event.payload.get("trigger") == "memory_preparation":
                cursor = event.sequence
                continue
            if (
                event.payload.get("trigger") == "browser_recovery"
                and event.payload.get("runtime_tool_call") == call
            ):
                working["browser_auth_call_id"] = call["call_id"]
            return


async def suspend_for_question(context: RunContext, error: UserInputRequiredError) -> RunOutcome:
    """Publish the same question and sign-in metadata on initial and resumed dispatch."""
    pending = next(
        (
            call
            for call in context.checkpoint.pending_tool_calls
            if call.get("name") == "conversation.ask_user"
            and isinstance(call.get("arguments"), dict)
            and isinstance(call["arguments"].get("question"), str)
        ),
        None,
    )
    question = pending["arguments"]["question"] if pending else "The run is waiting for user input."
    state = _record_open_question(context.checkpoint, question, context.add_open_question)
    working = context.checkpoint.working_state
    await _restore_sign_in_marker(context)
    working["outstanding_question_id"] = str(error.question_id)
    suspension: dict[str, Any] = {
        "kind": "user",
        "question_id": str(error.question_id),
        "invocation_id": str(error.invocation_id),
    }
    if pending is not None and pending["call_id"] == working.get("browser_auth_call_id"):
        # ADR-0280: only the trusted wait identifies the login that resumes this run.
        sign_in: dict[str, str] = {}
        raw_wait = working.get("browser_auth_wait")
        if raw_wait is not None:
            wait = BrowserAuthenticationWait.model_validate(raw_wait).model_copy(
                update={"question_id": error.question_id}
            )
            working["browser_auth_wait"] = wait.model_dump(mode="json")
            sign_in["browser_profile_id"] = str(wait.profile_id)
            if wait.resume_url is not None:
                sign_in["origin"] = browser_origin(wait.resume_url)
            sign_in["expires_at"] = working["browser_auth_wait"]["expires_at"]
        if context.run.deadline_at is not None:
            sign_in["run_deadline_at"] = context.run.deadline_at.isoformat()
        suspension["sign_in"] = sign_in
    await _append_event(
        context,
        "context.working_state.updated",
        {
            "working_state": state.model_dump(mode="json"),
            "source": "runtime_question",
        },
    )
    await checkpoint(context, "suspended")
    return RunOutcome(kind=OutcomeKind.SUSPENDED, suspension=suspension)


async def _invoke_model(
    context: RunContext,
    step: Step,
    request: ModelRequest,
    initial_synthesis_reserve: str | None,
    *,
    retain_response: bool = True,
    allow_retries: bool = True,
    draft_feedback: DraftSizeFeedback | None = None,
) -> ModelTurn | RunOutcome:
    """Consume one bounded model attempt sequence and persist authoritative usage.

    A caller that validates the turn itself and must not store what it rejects
    passes ``retain_response=False``: the response event then keeps its tool
    names and stop reason but none of the returned text or arguments.
    Reserved callers pass ``allow_retries=False`` when another attempt needs
    separate admission; the request also caps provider-internal attempts.
    """

    maximum_attempts = context.max_internal_attempts if allow_retries else 1
    while step.attempt_count < maximum_attempts:
        context.budgets.check(context.run, BudgetScope.ATTEMPT)
        synthesis_reserve = initial_synthesis_reserve or _synthesis_reserve_dimension(
            context.run,
            now=context.clock.now(),
            step_in_progress=True,
            before_model_attempt=True,
        )
        attempt_request = (
            _synthesis_only_request(
                request,
                synthesis_reserve,
                context.feed_report_workflow
                or context.checkpoint.working_state.get("browser_workflow"),
            )
            if synthesis_reserve is not None
            else request
        )
        if context.reasoning_effort is not None and attempt_request.reasoning_effort is None:
            attempt_request = attempt_request.model_copy(
                update={"reasoning_effort": context.reasoning_effort}
            )
        if context.reasoning_summary and not attempt_request.reasoning_summary:
            attempt_request = attempt_request.model_copy(update={"reasoning_summary": True})
        step.attempt_count += 1
        attempt = ModelAttempt(
            attempt_id=context.ids.new_id(),
            run_id=context.run.id,
            step_number=step.step_number,
            attempt_number=step.attempt_count,
            started_at=context.clock.now(),
        )
        await _append_event(
            context,
            "model.request.started",
            {
                "attempt_id": str(attempt.attempt_id),
                "step_number": step.step_number,
                "prefix_sha256": attempt_request.metadata.get("prefix_sha256"),
                "context_epoch": attempt_request.metadata.get("context_epoch"),
                "context_total_tokens": attempt_request.metadata.get("context_total_tokens"),
                "context_capacity_tokens": attempt_request.metadata.get("context_capacity_tokens"),
                "context_reserve_tokens": attempt_request.metadata.get("context_reserve_tokens"),
                "reasoning_effort": (
                    None
                    if attempt_request.reasoning_effort is None
                    else attempt_request.reasoning_effort.value
                ),
            },
        )
        if attempt_request.recall_ranking is not None and attempt_request.recall_ranking.blocks:
            # The recall blocks that survived budgeting and reached this model
            # request are the only recollections the answer can be charged
            # for ignoring: the usage feedback reads this, never a trace's
            # returned set, which a dropped block or the prefix snapshot can
            # hold without the model ever seeing it.
            await _append_event(
                context,
                "memory.delivered",
                {
                    "attempt_id": str(attempt.attempt_id),
                    "step_number": step.step_number,
                    "trace_ids": [
                        str(block.trace_id) for block in attempt_request.recall_ranking.blocks
                    ],
                },
            )
        expected_sequence = 0
        terminal: ModelCompletedEvent | ModelFailedEvent | None = None
        if context.uow_factory.is_open():
            raise RuntimeError("model I/O cannot begin while a unit of work is open")
        # Timed on the run's clock from the moment the request is issued (ADR-0131).
        issued_at = context.clock.now()
        first_event_at: datetime | None = None
        first_text_at: datetime | None = None
        terminal_at = issued_at
        try:
            stream = cast(
                AsyncGenerator[ModelEvent, None],
                context.model_provider.stream(
                    attempt_request,
                    context.resolved_model,
                    attempt,
                ),
            )
            async with aclosing(stream):
                async for event in response_text_stream(
                    validated_stream(stream),
                    draft_preparer(
                        context.prepare_skill_markdown,
                        context.uow_factory,
                        context.principal.tenant_id,
                        context.context_plan.skill_pins,
                        context.checkpoint.working_state.get("skill_rewrite_command"),
                    ),
                    draft_feedback,
                ):
                    if event.sequence != expected_sequence:
                        return _failure(
                            context,
                            FailureReason.MODEL_PERMANENT_ERROR,
                            "ModelProtocolError",
                            "the normalized model stream had a sequence gap",
                            step,
                        )
                    expected_sequence += 1
                    observed_at = context.clock.now()
                    if first_event_at is None:
                        first_event_at = observed_at
                    if first_text_at is None and isinstance(event, TextDeltaEvent) and event.text:
                        first_text_at = observed_at
                    if context.on_model_event is not None:
                        # This callback is on the provider-consumption path and must
                        # return promptly; it must never perform unbounded I/O.
                        await context.on_model_event(context.run, event)
                    if isinstance(event, (ModelCompletedEvent, ModelFailedEvent)):
                        if terminal is not None:
                            return _failure(
                                context,
                                FailureReason.MODEL_PERMANENT_ERROR,
                                "ModelProtocolError",
                                "the normalized model stream had multiple terminal events",
                                step,
                            )
                        terminal = event
                        terminal_at = observed_at
        except ModelStreamError as exc:
            diagnostics = exc.diagnostic_details
            return _failure(
                context,
                FailureReason.MODEL_PERMANENT_ERROR,
                "ModelProtocolError",
                (
                    "The model output was blocked because it resembled a credential."
                    if diagnostics
                    else "the normalized model stream violated its contract"
                ),
                step,
                {"protocol_detail": str(exc), **diagnostics},
            )
        if terminal is None:
            return _failure(
                context,
                FailureReason.MODEL_PERMANENT_ERROR,
                "ModelProtocolError",
                "the normalized model stream ended without a terminal event",
                step,
            )
        if isinstance(terminal, ModelFailedEvent):
            provider_details = _provider_failure_details(terminal.error)
            await _append_event(
                context,
                "model.response.failed",
                {
                    "attempt_id": str(attempt.attempt_id),
                    "step_number": step.step_number,
                    "error_class": type(terminal.error).__name__,
                    **provider_details,
                },
            )
            failure_usage = (
                terminal.partial_turn.usage
                if terminal.partial_turn is not None
                else ModelUsage(provider=terminal.error.provider, model=terminal.error.model)
            )
            await context.budgets.record_model_usage(
                context.run,
                failure_usage,
                step=step,
                attempt=attempt,
                request=attempt_request,
                resolved_model=context.resolved_model,
                model_turn=terminal.partial_turn,
                registry_version=(
                    None
                    if context.checkpoint.provider_pin is None
                    else context.checkpoint.provider_pin.registry_version
                ),
                error_kind=(
                    "transient" if isinstance(terminal.error, ModelTransientError) else "permanent"
                ),
            )
            _reconcile_context_estimate(context, attempt_request, failure_usage)
            if (
                isinstance(terminal.error, ModelTransientError)
                and not terminal.error.stream_had_output
                and step.attempt_count < maximum_attempts
            ):
                continue
            reason = (
                FailureReason.MAX_ATTEMPTS_EXCEEDED
                if isinstance(terminal.error, ModelTransientError)
                else FailureReason.MODEL_PERMANENT_ERROR
            )
            return _failure(
                context,
                reason,
                type(terminal.error).__name__,
                terminal.error.message,
                step,
                provider_details,
            )
        # Record the source on each retained item before writing its event. It
        # survives a later build without recall, a resumed run and history replay.
        request_trust = attempt_request.metadata.get("context_origin_trust")
        retained: Sequence[AssistantMessage | ToolCallItem] = [
            *terminal.turn.assistant_messages,
            *terminal.turn.tool_calls,
        ]
        origin = TrustLevel(request_trust) if request_trust else None
        for item in retained:
            item.request_context_trust = origin
        await _append_event(
            context,
            "model.response.completed",
            {
                "attempt_id": str(attempt.attempt_id),
                "step_number": step.step_number,
                "stop_reason": terminal.stop_reason.value,
                "usage": terminal.turn.usage.model_dump(mode="json"),
                "internal_retry_count": terminal.internal_retry_count,
                "duration_ms": _elapsed_ms(issued_at, terminal_at),
                "time_to_first_event_ms": _elapsed_ms(issued_at, first_event_at),
                "time_to_first_text_ms": _elapsed_ms(issued_at, first_text_at),
                "tool_names": [call.name for call in terminal.turn.tool_calls],
                # This survives checkpoint loss and distinguishes an answered
                # batch from one whose usage was already committed.
                "tool_call_count_before_turn": context.run.tool_call_count,
                # Recovery must distinguish a newly crossed cost boundary from
                # a response that ignored an already tool-free request.
                "synthesis_reserve": synthesis_reserve,
                "conversation_items": [
                    item.model_dump(mode="json")
                    for item in [
                        *(terminal.turn.assistant_messages if terminal.turn.tool_calls else []),
                        *terminal.turn.tool_calls,
                    ]
                ]
                if retain_response
                else [],
            },
        )
        await context.budgets.record_model_usage(
            context.run,
            terminal.turn.usage,
            step=step,
            attempt=attempt,
            request=attempt_request,
            resolved_model=context.resolved_model,
            model_turn=terminal.turn,
            registry_version=(
                None
                if context.checkpoint.provider_pin is None
                else context.checkpoint.provider_pin.registry_version
            ),
            stop_reason=terminal.stop_reason,
        )
        _reconcile_context_estimate(context, attempt_request, terminal.turn.usage)
        if synthesis_reserve in {"time", "cost"} and terminal.turn.tool_calls:
            return _failure(
                context,
                FailureReason.BUDGET_EXCEEDED,
                "SynthesisReserveViolation",
                (
                    f"The model requested another tool while the remaining {synthesis_reserve} "
                    "was reserved for its answer."
                ),
                step,
                {"synthesis_reserve": synthesis_reserve},
            )
        if not terminal.turn.tool_calls and not _has_final_text(
            select_final_message(terminal.turn)
        ):
            if step.attempt_count < maximum_attempts:
                continue
            return _failure(
                context,
                FailureReason.EMPTY_MODEL_TURN,
                "EmptyModelTurn",
                "the model produced neither a message nor tool calls",
                step,
            )
        return terminal.turn
    return _failure(
        context,
        FailureReason.MAX_ATTEMPTS_EXCEEDED,
        "ModelTransientError",
        "the model attempt limit was reached",
        step,
    )


def guard_tool_turn(
    context: RunContext,
    calls: Sequence[ToolCallItem],
    step: Step,
    *,
    loop_synthesis: bool | None = None,
    requested_synthesis: str | None = None,
) -> RunOutcome | None:
    """Apply the same pre-dispatch guards to fresh and recovered model turns.

    Batch fitting checks elapsed time after the request, including on recovery,
    and records refusals so the model can still answer. A response that ignored
    an explicit time-synthesis instruction is rejected by `_query_model`.
    """

    if loop_synthesis is None:
        loop_synthesis = _loop_synthesis_needed(context)
    synthesis_reserve = _synthesis_reserve_dimension(
        context.run,
        step_in_progress=True,
    )
    if context.checkpoint.working_state.get("browser_workflow_report_only"):
        synthesis_reserve = "browser_workflow"
    if context.checkpoint.working_state.get("skill_rewrite_command"):
        return _failure(
            context,
            FailureReason.MODEL_PERMANENT_ERROR,
            "UnexpectedToolCall",
            "The model requested a tool while rewriting a skill draft for review.",
            step,
        )
    if requested_synthesis == "call_dispatched":
        return _failure(
            context,
            FailureReason.MODEL_PERMANENT_ERROR,
            "UnexpectedToolCall",
            "The model requested another tool during its dispatch acknowledgement.",
            step,
        )
    if requested_synthesis in {"time", "cost"}:
        synthesis_reserve = requested_synthesis
    if synthesis_reserve is not None and (
        synthesis_reserve != "cost" or requested_synthesis == "cost"
    ):
        return _failure(
            context,
            FailureReason.BUDGET_EXCEEDED,
            "SynthesisReserveViolation",
            "the model requested another tool inside its final synthesis reserve",
            step,
            {"synthesis_reserve": synthesis_reserve},
        )

    if synthesis_reserve == "cost":
        # This response's charge crossed the reserve. Batch fitting will record
        # refusals, then the next request gets its first synthesis opportunity.
        return None

    if loop_synthesis:
        return _failure(
            context,
            FailureReason.TOOL_LOOP_DETECTED,
            "ToolLoopDetected",
            "the model requested another tool during repeated-tool synthesis",
            step,
            {"identical_call_threshold": context.identical_call_threshold},
        )

    call_counts = context.checkpoint.working_state.setdefault("identical_calls", {})
    if not isinstance(call_counts, dict):
        return _failure(
            context,
            FailureReason.INTERNAL_ERROR,
            "WorkingStateError",
            "the identical-call counter was malformed",
            step,
        )
    for call in calls:
        fingerprint = f"{call.name}:{call.raw_arguments}"
        count = int(call_counts.get(fingerprint, 0)) + 1
        call_counts[fingerprint] = count
        if count >= context.identical_call_threshold:
            return _failure(
                context,
                FailureReason.TOOL_LOOP_DETECTED,
                "ToolLoopDetected",
                "the model repeated an identical tool call "
                f"{context.identical_call_threshold} times",
                step,
            )

    return None


async def read_follow_ups(context: RunContext) -> bool:
    """Move held follow-ups into the conversation, in arrival order (ADR-0324).

    Called at the top of a step, when every earlier tool call has its result, so
    the stored history keeps its call/result pairs. Each follow-up becomes one
    ordinary `user.message.created` in the transaction that deletes its row; its
    content is therefore never held in both places, and the derivation key
    makes a repeated read after a crash a no-op.
    """

    read: list[UserMessage] = []
    async with context.uow_factory() as uow:
        for pending in await uow.pending_inputs.list_for_run(context.run.id, context.principal):
            event = await uow.events.append(
                NewEvent(
                    session_id=context.run.session_id,
                    run_id=context.run.id,
                    event_type="user.message.created",
                    actor_type="principal",
                    actor_id=pending.principal_id,
                    payload={
                        "content": [part.model_dump(mode="json") for part in pending.content],
                        **settlement_payload(pending),
                    },
                    derivation_key=follow_up_derivation(pending.id),
                ),
                lease=context.lease,
            )
            await uow.pending_inputs.delete(pending.id, context.principal)
            read.append(
                UserMessage(
                    content=list(pending.content),
                    principal_id=pending.principal_id,
                    source_event_sequence=event.sequence,
                    follow_up=True,
                )
            )
    if not read:
        return False
    context.checkpoint.conversation.extend(read)
    # A later owner message supersedes consent given on the first (ADR-0172).
    context.checkpoint.working_state.pop("browser_access_wait", None)
    await checkpoint(context, "follow_up")
    return True


async def run_loop(context: RunContext) -> RunOutcome:
    """Run model/tool steps until a final answer, failure, or cancellation."""

    while True:
        context.token.raise_if_cancelled()
        synthesis_reserve = (
            "browser_workflow"
            if context.checkpoint.working_state.get("browser_workflow_report_only")
            else _synthesis_reserve_dimension(context.run, now=context.clock.now())
        )
        if await _just_dispatched_call(context):
            synthesis_reserve = "call_dispatched"
        context.budgets.check(context.run, BudgetScope.STEP)
        rewriting = context.checkpoint.working_state.get("skill_rewrite_command")
        if synthesis_reserve is None and not rewriting:
            # A run already writing its final answer leaves follow-ups for the
            # terminal transition to settle (ADR-0324).
            await read_follow_ups(context)
        if context.run.usage.unsettled_bridged_calls:
            # A stop fell between the checkpoint that ended the last step and
            # the write that counts its bridged calls (ADR-0342). No batch is
            # pending here, so they are counted before this step fits one.
            await context.budgets.settle_bridged_calls(
                context.run,
                step=Step(
                    run_id=context.run.id,
                    step_number=step_number_at(context.run.step_count, context.checkpoint),
                    started_at=context.clock.now(),
                ),
            )
        context.run.step_count += 1
        context.run.updated_at = context.clock.now()
        async with context.uow_factory() as uow:
            await uow.runs.update_counters(context.run, lease=context.lease)
        step = Step(
            run_id=context.run.id,
            step_number=step_number_at(context.run.step_count, context.checkpoint),
            started_at=context.clock.now(),
        )
        request = await build_with_pressure(context, step)
        _apply_context_origin_trust(context.checkpoint, request)
        loop_synthesis = _loop_synthesis_needed(context)
        if rewriting:
            request = request.model_copy(update={"tool_choice": "none"})
        feedback = DraftSizeFeedback()
        invoked = await _invoke_model(
            context,
            step,
            request,
            synthesis_reserve or ("repeated_tool_calls" if loop_synthesis else None),
            draft_feedback=feedback,
        )
        if isinstance(invoked, RunOutcome):
            return invoked
        turn = invoked
        if turn.stop_reason is StopReason.CANCELLED:
            return RunOutcome(kind=OutcomeKind.CANCELLED)
        context.token.raise_if_cancelled()
        if turn.tool_calls and turn.provider_reasoning_items:
            context.checkpoint.provider_continuation = ProviderContinuation(
                provider=context.resolved_model.provider,
                # The continuation is the provider-signed opaque reasoning block.
                # Provider response identifiers remain telemetry, not runtime input.
                previous_response_id=None,
                opaque_items=[
                    item.model_dump(mode="json") for item in turn.provider_reasoning_items
                ],
            )
        else:
            context.checkpoint.provider_continuation = None
        context.checkpoint.conversation.extend(turn.assistant_messages)
        context.checkpoint.conversation.extend(turn.tool_calls)
        if (
            feedback.drafts == 1
            and feedback.problem
            and not rewriting
            and not turn.tool_calls
            and turn.stop_reason is StopReason.END_TURN
            and synthesis_reserve is None
        ):
            try:
                context.budgets.check(context.run, BudgetScope.STEP)
                context.budgets.check(context.run, BudgetScope.ATTEMPT)
            except BudgetExceededError:
                pass  # Deliver the measured refusal when another step cannot run.
            else:
                context.checkpoint.working_state["skill_rewrite_command"] = feedback.command
                context.checkpoint.conversation.append(feedback.rewrite_instruction())
                await checkpoint(context, "model_response")
                continue
        await checkpoint(context, "model_response")

        if not turn.tool_calls:
            message = select_final_message(turn)
            if not _has_final_text(message):
                return _failure(
                    context,
                    FailureReason.EMPTY_MODEL_TURN,
                    "EmptyModelTurn",
                    "the model produced neither a message nor tool calls",
                    step,
                )
            assert message is not None
            message = await complete_reply(context, message)
            return RunOutcome(kind=OutcomeKind.COMPLETED, final_message=message)

        guarded = guard_tool_turn(
            context,
            turn.tool_calls,
            step,
            loop_synthesis=loop_synthesis,
            requested_synthesis=synthesis_reserve,
        )
        if guarded is not None:
            return guarded

        # Fit the batch to the remaining budget before anything runs. Refusals
        # join the log and the conversation now, so a resumed step re-dispatches
        # only the calls that fit and the model still receives a result for
        # every call.
        fitted_calls, refusals = _fit_tool_batch(
            context.run, turn.tool_calls, now=context.clock.now(), step_in_progress=True
        )
        await _record_refusals(context, refusals)
        context.checkpoint.pending_tool_calls = [
            call.model_dump(mode="json") for call in fitted_calls
        ]
        if not fitted_calls:
            await checkpoint(context, "tool_call")
            continue
        await checkpoint(context, "tool_pending")
        await prepare_recall(context)
        if context.uow_factory.is_open():
            raise RuntimeError("tool I/O cannot begin while a unit of work is open")
        meter_bridge(context.run, step, fitted_calls)
        try:
            with recall_phase(context.recall_permit):
                results = await context.dispatch_tools(
                    run=context.run,
                    checkpoint=context.checkpoint,
                    tool_calls=fitted_calls,
                    principal=context.principal,
                    step=step,
                    agent=context.agent,
                    token=context.token,
                    lease=context.lease,
                )
        except ApprovalRequiredError as exc:
            if exc.approval_id not in context.checkpoint.pending_approval_ids:
                context.checkpoint.pending_approval_ids.append(exc.approval_id)
            await checkpoint(context, "suspended")
            return RunOutcome(
                kind=OutcomeKind.SUSPENDED,
                suspension={
                    "kind": "approval",
                    "approval_id": str(exc.approval_id),
                },
            )
        except ChildRunRequiredError as exc:
            await checkpoint(context, "suspended")
            return RunOutcome(
                kind=OutcomeKind.SUSPENDED,
                suspension={
                    "kind": "child_run",
                    "delegation_id": str(exc.delegation_id),
                    "invocation_id": str(exc.invocation_id),
                    "child_run_ids": [str(child_id) for child_id in exc.child_run_ids],
                },
            )
        except UserInputRequiredError as exc:
            return await suspend_for_question(context, exc)
        step.tool_call_count = len(results)
        await context.budgets.record_tool_usage(context.run, len(results), step=step)
        results = await with_event_sequences(context, results)
        context.checkpoint.conversation.extend(results)
        apply_tool_evidence(context.checkpoint.working_state, fitted_calls)
        context.checkpoint.pending_tool_calls = []
        repeated_denial = await _record_denials(context, step, fitted_calls, results)
        try:
            await recover_browser_failure(context, step, fitted_calls, results)
        except UserInputRequiredError as exc:
            return await suspend_for_question(context, exc)
        orchestration_only = note_orchestration_turn(context, step, turn.tool_calls)
        await checkpoint(context, "tool_call")
        await settle_bridged_calls(context, step, refund=orchestration_only)
        if repeated_denial:
            return _failure(
                context,
                FailureReason.REPEATED_DENIAL,
                "ToolPolicyDenied",
                "the model repeated an identical denied action too many times",
                step,
            )
