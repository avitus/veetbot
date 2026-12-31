"""Contract-backed single-process repositories for the Milestone 1 slice."""

from __future__ import annotations

import asyncio
import builtins
from collections import defaultdict, deque
from collections.abc import AsyncIterator, MutableMapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from agent_core.adapters.memory.reconsolidation_index import ReconsolidationIndex
from agent_core.adapters.memory.transactions import MemoryTransaction
from agent_core.adapters.persistence.people_erasure import ORIGINAL_EVENTS, redact
from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.approvals import (
    ApprovalCursor,
    ApprovalRequest,
    ApprovalResolutionOutcome,
    ApprovalResolutionState,
    ApprovalResolutionType,
    ApprovalStatus,
    approval_status_for,
)
from agent_core.domain.artifacts import (
    AUTO_INGEST_ORIGINS,
    REPLY_ATTACHMENT_ORIGINS,
    auto_ingest_due,
    auto_ingest_metadata,
    claimed_upload,
    generated_in_chat,
)
from agent_core.domain.errors import ConflictError, NotFoundError, RunCancelledError
from agent_core.domain.evaluations import EvalCriterionScore, EvalScenarioRun, SavedEvalScenario
from agent_core.domain.events import (
    CONVERSATION_MESSAGE_EVENTS,
    EventEnvelope,
    NewEvent,
    ProcessEvent,
    advances_session_activity,
    history_items,
    is_context_only_seed_event,
)
from agent_core.domain.folders import (
    FolderProposal,
    FolderProposalState,
    FolderWithdrawalReason,
    ThreadFolder,
    folder_name_key,
    normalize_folder_name,
)
from agent_core.domain.memory import Sensitivity
from agent_core.domain.memory_sources import (
    OwnerSourceExcerpt,
    admitted_excerpt,
    source_admission_digest,
)
from agent_core.domain.messages import ProviderPin
from agent_core.domain.model_settings import ModelSettings
from agent_core.domain.pending_inputs import PendingRunInput
from agent_core.domain.persistence import (
    IdempotencyRecord,
    ModelCallRecord,
    SessionHistory,
    TrajectoryProjection,
    UsageRollup,
    WorkerLease,
)
from agent_core.domain.persona import (
    PersonaDocument,
    PersonaNomination,
    PersonaNominationState,
)
from agent_core.domain.policies import IdempotencyClass, PolicyProfileRecord
from agent_core.domain.runs import (
    TERMINAL_RUN_STATUSES,
    Run,
    RunCheckpoint,
    RunFailure,
    RunKind,
    RunLimits,
    RunStatus,
    RunUsage,
)
from agent_core.domain.sessions import (
    PEOPLE_OPERATIONAL_SESSION_PURPOSES,
    REGENERABLE_TITLE_SOURCES,
    SESSION_COCKPIT_REFRESH_METADATA_KEY,
    SESSION_EMAIL_OPERATIONAL_METADATA_KEY,
    SESSION_EMAIL_THREAD_ID_METADATA_KEY,
    SESSION_PURPOSE_METADATA_KEY,
    Session,
    SessionCursor,
    SessionStatus,
    SessionTitleSource,
    TitleRequest,
    conversation_title,
)
from agent_core.domain.tools import (
    ALLOWED_TOOL_TRANSITIONS,
    ToolInvocation,
    ToolInvocationStatus,
)
from agent_core.domain.trajectory import ArtifactRef, ExportConsent, TrajectoryExport
from agent_core.ports.determinism import Clock
from agent_core.ports.events import EventRepository
from agent_core.ports.memory import MemoryStore
from agent_core.ports.repositories import RunRepository, SessionRepository
from agent_core.runtime.state_machine import require_transition

MEMORY_ADAPTER_CAPABILITIES = frozenset(
    {
        "single_process_serialization",
        "tenant_scope",
        "monotonic_event_sequence",
        "append_only_events",
        "guarded_transitions",
        "idempotency_lookup",
    }
)
MEMORY_ADAPTER_GAPS = frozenset(
    {
        "cross_process_durability",
        "cross_repository_transactions",
        "crash_recovery",
        "concurrent_idempotency_deduplication",
    }
)


def _memory_formation_ready(event: EventEnvelope, ready_at: datetime) -> bool:
    raw_not_before = event.payload.get("not_before")
    if raw_not_before is None:
        return event.created_at <= ready_at
    if not isinstance(raw_not_before, str):
        return False
    try:
        not_before = datetime.fromisoformat(raw_not_before)
    except ValueError:
        return False
    if not_before.utcoffset() is None:
        return False
    return not_before <= ready_at


class InMemoryAgentRepository:
    def __init__(self) -> None:
        self._agents: dict[tuple[UUID, str], AgentSpec] = {}
        self._latest: dict[UUID, str] = {}
        self._lock = asyncio.Lock()

    async def put(self, agent: AgentSpec) -> None:
        async with self._lock:
            key = (agent.id, agent.version)
            existing = self._agents.get(key)
            if existing is not None and existing != agent:
                raise ConflictError("agent version already exists with different content")
            self._agents[key] = agent.model_copy(deep=True)
            self._latest[agent.id] = agent.version

    async def get_version(self, agent_id: UUID, agent_version: str) -> AgentSpec:
        async with self._lock:
            try:
                return self._agents[(agent_id, agent_version)].model_copy(deep=True)
            except KeyError as exc:
                raise NotFoundError("agent version not found") from exc

    async def latest_version(self, agent_id: UUID) -> AgentSpec:
        async with self._lock:
            try:
                version = self._latest[agent_id]
                return self._agents[(agent_id, version)].model_copy(deep=True)
            except KeyError as exc:
                raise NotFoundError("agent not found") from exc


class InMemorySessionRepository:
    @asynccontextmanager
    async def admission(self, session_id: UUID, principal: Principal) -> AsyncIterator[Session]:
        lock = self._admission_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            yield await self.get(session_id, principal)

    async def bind_browser_profile(
        self, session_id: UUID, principal: Principal, profile_id: UUID
    ) -> Session:
        async with self._lock:
            session = self._owned(session_id, principal)
            if session is None:
                raise NotFoundError("session not found")
            session = session.model_copy(
                update={"metadata": {**session.metadata, "browser_profile_id": str(profile_id)}},
                deep=True,
            )
            self._sessions[session_id] = session
            return session.model_copy(deep=True)

    def __init__(self) -> None:
        self._admission_locks: dict[UUID, asyncio.Lock] = {}
        self._sessions: dict[UUID, Session] = {}
        self._chat_sessions: set[UUID] = set()
        # Internal title state (ADR-0155); neither is part of `Session`.
        self._title_sources: dict[UUID, SessionTitleSource] = {}
        self._title_requests: dict[UUID, datetime] = {}
        self._lock = asyncio.Lock()

    async def create(self, session: Session) -> None:
        async with self._lock:
            if session.id in self._sessions:
                raise ConflictError("session already exists")
            self._sessions[session.id] = session.model_copy(deep=True)
            if session.title is not None:
                self._title_sources[session.id] = SessionTitleSource.FIXED

    def _owned(self, session_id: UUID, principal: Principal) -> Session | None:
        session = self._sessions.get(session_id)
        if session is None or (
            session.tenant_id != principal.tenant_id
            or session.principal_id != principal.principal_id
        ):
            return None
        return session

    async def get(self, session_id: UUID, principal: Principal) -> Session:
        async with self._lock:
            try:
                session = self._sessions[session_id]
            except KeyError as exc:
                raise NotFoundError("session not found") from exc
            if (
                session.tenant_id != principal.tenant_id
                or session.principal_id != principal.principal_id
            ):
                raise NotFoundError("session not found")
            return session.model_copy(deep=True)

    async def set_title_if_missing(
        self, session_id: UUID, principal: Principal, title: str
    ) -> Session:
        normalized = conversation_title(title)
        if normalized is None:
            raise ValueError("session title must contain text")
        async with self._lock:
            try:
                session = self._sessions[session_id]
            except KeyError as exc:
                raise NotFoundError("session not found") from exc
            if (
                session.tenant_id != principal.tenant_id
                or session.principal_id != principal.principal_id
            ):
                raise NotFoundError("session not found")
            if session.title is None:
                session = session.model_copy(update={"title": normalized}, deep=True)
                self._sessions[session_id] = session
                self._title_sources[session_id] = SessionTitleSource.FIRST_MESSAGE
            return session.model_copy(deep=True)

    async def request_title(
        self, session_id: UUID, principal: Principal, requested_at: datetime
    ) -> bool:
        async with self._lock:
            session = self._owned(session_id, principal)
            if (
                session is None
                or session.title is None
                or self._title_sources.get(session_id) not in REGENERABLE_TITLE_SOURCES
            ):
                return False
            self._title_requests[session_id] = requested_at
            return True

    async def pending_title_requests(
        self, principal: Principal, *, limit: int
    ) -> list[TitleRequest]:
        async with self._lock:
            pending = [
                TitleRequest(
                    session_id=session_id,
                    title=session.title,
                    title_source=source,
                    requested_at=requested_at,
                )
                for session_id, requested_at in self._title_requests.items()
                if (session := self._owned(session_id, principal)) is not None
                and session.title is not None
                and (source := self._title_sources.get(session_id)) in REGENERABLE_TITLE_SOURCES
            ]
        pending.sort(key=lambda request: (request.requested_at, request.session_id.int))
        return pending[:limit]

    async def write_generated_title(
        self, session_id: UUID, principal: Principal, *, expected_title: str, title: str
    ) -> bool:
        normalized = conversation_title(title)
        if normalized is None:
            raise ValueError("session title must contain text")
        async with self._lock:
            session = self._owned(session_id, principal)
            if (
                session is None
                or session.title != expected_title
                or self._title_sources.get(session_id) not in REGENERABLE_TITLE_SOURCES
            ):
                return False
            self._sessions[session_id] = session.model_copy(update={"title": normalized}, deep=True)
            self._title_sources[session_id] = SessionTitleSource.GENERATED
            return True

    async def clear_title_request(
        self, session_id: UUID, principal: Principal, *, requested_at: datetime
    ) -> bool:
        async with self._lock:
            if (
                self._owned(session_id, principal) is None
                or self._title_requests.get(session_id) != requested_at
            ):
                return False
            del self._title_requests[session_id]
            return True

    async def list(
        self,
        principal: Principal,
        *,
        limit: int,
        cursor: SessionCursor | None = None,
        exclude_operational: bool = False,
    ) -> list[Session]:
        """List owned sessions, applying operational visibility before pagination."""
        async with self._lock:
            rows = [
                session.model_copy(deep=True)
                for session in self._sessions.values()
                if session.tenant_id == principal.tenant_id
                and session.principal_id == principal.principal_id
                and (
                    not exclude_operational
                    or (
                        session.metadata.get(SESSION_EMAIL_OPERATIONAL_METADATA_KEY) is not True
                        and session.metadata.get(SESSION_COCKPIT_REFRESH_METADATA_KEY) is not True
                        and session.metadata.get(SESSION_PURPOSE_METADATA_KEY)
                        not in PEOPLE_OPERATIONAL_SESSION_PURPOSES
                        and (
                            SESSION_EMAIL_THREAD_ID_METADATA_KEY not in session.metadata
                            or session.id in self._chat_sessions
                        )
                    )
                )
                and (
                    cursor is None
                    or session.updated_at < cursor.updated_at
                    or (session.updated_at == cursor.updated_at and session.id.int < cursor.id.int)
                )
            ]
        rows.sort(key=lambda session: (session.updated_at, session.id.int), reverse=True)
        return rows[:limit]

    async def touch(self, session_id: UUID, touched_at: datetime) -> None:
        async with self._lock:
            try:
                session = self._sessions[session_id]
            except KeyError as exc:
                raise NotFoundError("session not found") from exc
            self._sessions[session_id] = session.model_copy(
                update={"updated_at": max(session.updated_at, touched_at)}
            )

    async def close(
        self, session_id: UUID, principal: Principal, closed_at: datetime
    ) -> tuple[Session, bool]:
        async with self._lock:
            try:
                session = self._sessions[session_id]
            except KeyError as exc:
                raise NotFoundError("session not found") from exc
            if (
                session.tenant_id != principal.tenant_id
                or session.principal_id != principal.principal_id
            ):
                raise NotFoundError("session not found")
            if session.status is not SessionStatus.ACTIVE:
                return session.model_copy(deep=True), False
            updated = session.model_copy(
                update={"status": SessionStatus.CLOSED, "updated_at": closed_at}, deep=True
            )
            self._sessions[session_id] = updated
            return updated.model_copy(deep=True), True


class InMemoryRunRepository:
    async def waiting_for_user(
        self, principal: Principal, *, limit: int, after_id: UUID | None = None
    ) -> list[Run]:
        if limit <= 0:
            return []
        async with self._lock:
            candidates = sorted(
                (
                    row.model_copy(deep=True)
                    for row in self._runs.values()
                    if row.status is RunStatus.WAITING_FOR_USER
                    and (after_id is None or row.id.int > after_id.int)
                ),
                key=lambda row: row.id.int,
            )
        rows = []
        for row in candidates:
            try:
                await self._sessions.get(row.session_id, principal)
            except NotFoundError:
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows

    def __init__(self, sessions: SessionRepository, clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock
        self._runs: dict[UUID, Run] = {}
        self._people_erased_runs: dict[UUID, datetime] = {}
        self._lock = asyncio.Lock()

    async def create(self, run: Run) -> None:
        async with self._lock:
            if run.id in self._runs:
                raise ConflictError("run already exists")
            if run.status not in TERMINAL_RUN_STATUSES and any(
                candidate.session_id == run.session_id
                and candidate.status not in TERMINAL_RUN_STATUSES
                for candidate in self._runs.values()
            ):
                raise ConflictError("session already has an active run")
            if (
                run.parent_run_id is not None
                and run.kind is RunKind.SKILL_REVIEW
                and any(
                    candidate.parent_run_id == run.parent_run_id and candidate.kind is run.kind
                    for candidate in self._runs.values()
                )
            ):
                raise ConflictError("parent already has a child run of this kind")
            self._runs[run.id] = run.model_copy(deep=True)

    async def get(self, run_id: UUID, principal: Principal) -> Run:
        async with self._lock:
            try:
                run = self._runs[run_id].model_copy(deep=True)
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
        await self._sessions.get(run.session_id, principal)
        return run

    async def has_higher_priority_work(self, principal: Principal, priority: int) -> bool:
        async with self._lock:
            sessions = {
                row.session_id
                for row in self._runs.values()
                if row.priority < priority
                and row.status in {RunStatus.QUEUED, RunStatus.RUNNING}
                and (row.scheduled_for is None or row.scheduled_for <= self._clock.now())
            }
        for session_id in sessions:
            try:
                await self._sessions.get(session_id, principal)
            except NotFoundError:
                continue
            return True
        return False

    async def active_for_session(self, session_id: UUID, principal: Principal) -> Run | None:
        await self._sessions.get(session_id, principal)
        async with self._lock:
            rows = [
                run.model_copy(deep=True)
                for run in self._runs.values()
                if run.session_id == session_id and run.status not in TERMINAL_RUN_STATUSES
            ]
        if len(rows) > 1:
            raise ConflictError("session has multiple active runs")
        return rows[0] if rows else None

    async def latest_for_session(self, session_id: UUID, principal: Principal) -> Run | None:
        await self._sessions.get(session_id, principal)
        async with self._lock:
            rows = [
                run.model_copy(deep=True)
                for run in self._runs.values()
                if run.session_id == session_id
            ]
        return max(rows, key=lambda run: (run.created_at, run.id.int), default=None)

    async def latest_for_sessions(
        self, session_ids: list[UUID], principal: Principal
    ) -> dict[UUID, Run]:
        authorized_ids: set[UUID] = set()
        for session_id in session_ids:
            try:
                await self._sessions.get(session_id, principal)
            except NotFoundError:
                continue
            authorized_ids.add(session_id)
        async with self._lock:
            latest: dict[UUID, Run] = {}
            for run in self._runs.values():
                if run.session_id not in authorized_ids:
                    continue
                current = latest.get(run.session_id)
                if current is None or (run.created_at, run.id.int) > (
                    current.created_at,
                    current.id.int,
                ):
                    latest[run.session_id] = run.model_copy(deep=True)
        return latest

    async def child_for_parent(
        self, parent_run_id: UUID, kind: RunKind, principal: Principal
    ) -> Run | None:
        async with self._lock:
            matching = [
                run.model_copy(deep=True)
                for run in self._runs.values()
                if run.parent_run_id == parent_run_id and run.kind is kind
            ]
        if not matching:
            return None
        if len(matching) > 1:
            raise ConflictError("parent has multiple child runs of one kind")
        await self._sessions.get(matching[0].session_id, principal)
        return matching[0]

    async def request_cancellation(self, run_id: UUID, expected_status: RunStatus) -> Run:
        async with self._lock:
            try:
                current = self._runs[run_id]
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
            if current.status is not expected_status:
                raise ConflictError(
                    f"cancellation request expected {expected_status.value}, "
                    f"found {current.status.value}"
                )
            updated = current.model_copy(
                update={
                    "cancel_requested_at": current.cancel_requested_at or self._clock.now(),
                    "updated_at": self._clock.now(),
                },
                deep=True,
            )
            self._runs[run_id] = updated
            return updated.model_copy(deep=True)

    async def transition(
        self,
        run_id: UUID,
        expected_status: RunStatus,
        new_status: RunStatus,
        *,
        failure: object | None = None,
        final_message: str | None = None,
        lease: WorkerLease | None = None,
    ) -> Run:
        if lease is not None:
            raise NotImplementedError("the in-memory repository does not support worker leases")
        async with self._lock:
            try:
                current = self._runs[run_id]
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
            if current.status is not expected_status:
                raise ConflictError(
                    f"expected {expected_status.value}, found {current.status.value}"
                )
            require_transition(current.status, new_status)
            typed_failure = None if failure is None else RunFailure.model_validate(failure)
            if run_id in self._people_erased_runs:
                final_message = None
                typed_failure = None
            # Inline dispatch has no queue claim. Give each attempt its own
            # sandbox lifetime, including the attempt after an approval pause.
            epoch = current.lease_epoch
            if expected_status is RunStatus.QUEUED and new_status is RunStatus.RUNNING:
                epoch += 1
            updated = current.model_copy(
                update={
                    "lease_epoch": epoch,
                    "status": new_status,
                    "failure": typed_failure,
                    "final_message": final_message,
                    "updated_at": self._clock.now(),
                },
                deep=True,
            )
            self._runs[run_id] = updated
            return updated.model_copy(deep=True)

    async def update_counters(self, run: Run, *, lease: WorkerLease | None = None) -> None:
        if lease is not None:
            raise NotImplementedError("the in-memory repository does not support worker leases")
        async with self._lock:
            try:
                current = self._runs[run.id]
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
            if current.status is not run.status:
                raise ConflictError("counter update may not change run status")
            updated = current.model_copy(
                update={
                    "step_count": run.step_count,
                    "model_call_count": run.model_call_count,
                    "tool_call_count": run.tool_call_count,
                    "usage": run.usage.model_copy(deep=True),
                    "updated_at": run.updated_at,
                },
                deep=True,
            )
            supplied = run
            if run.cancel_requested_at is None and current.cancel_requested_at is not None:
                # Account for an in-flight model response without overwriting
                # the cancellation requested after the worker read this run.
                supplied = run.model_copy(
                    update={"cancel_requested_at": current.cancel_requested_at}
                )
            if supplied != updated:
                raise ConflictError("counter update may change only counters and usage")
            self._runs[run.id] = updated

    async def set_waiting_limits(self, run_id: UUID, limits: RunLimits) -> Run:
        async with self._lock:
            try:
                current = self._runs[run_id]
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
            if current.status is not RunStatus.WAITING_FOR_USER:
                raise ConflictError("only a run waiting for its owner takes new limits")
            if limits.deadline_at != current.deadline_at:
                raise ConflictError("new limits cannot move the run's deadline")
            updated = current.model_copy(
                update={"limits": limits.model_copy(deep=True), "updated_at": self._clock.now()}
            )
            self._runs[run_id] = updated
            return updated.model_copy(deep=True)

    async def set_seed_event_sequence(
        self, run_id: UUID, sequence: int, *, scheduled_for: datetime | None = None
    ) -> None:
        async with self._lock:
            try:
                current = self._runs[run_id]
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
            if current.seed_event_sequence != 0:
                raise ConflictError("run seed sequence was already assigned")
            self._runs[run_id] = current.model_copy(
                update={
                    "seed_event_sequence": sequence,
                    "updated_at": self._clock.now(),
                    "scheduled_for": scheduled_for
                    if scheduled_for is not None
                    else current.scheduled_for,
                },
                deep=True,
            )

    async def set_provider_pin(self, run_id: UUID, pin: ProviderPin) -> None:
        typed = ProviderPin.model_validate(pin)
        async with self._lock:
            try:
                current = self._runs[run_id]
            except KeyError as exc:
                raise NotFoundError("run not found") from exc
            if current.provider_pin is not None and current.provider_pin != typed:
                raise ConflictError("run provider pin is immutable")
            self._runs[run_id] = current.model_copy(
                update={"provider_pin": typed, "updated_at": self._clock.now()},
                deep=True,
            )


class InMemoryEventRepository:
    async def dreaming_cutover_event_id(self) -> int:
        async with self._lock:
            return self._next_id - 1

    _memory_source_index: ReconsolidationIndex | None

    async def memory_source(
        self,
        session_id: UUID,
        sequence: int,
        principal: Principal,
        *,
        surface_id: str,
        ceiling: Sensitivity,
    ) -> OwnerSourceExcerpt | None:
        index = self._memory_source_index
        if index is None or surface_id != "private" or ceiling is not Sensitivity.RESTRICTED:
            return None
        owner = (principal.tenant_id, principal.principal_id)
        key = (*owner, session_id, sequence)
        async with index.transaction.owner(owner):
            digest = index.source_permits.get(key)
            deadline = index.source_deadlines.get(key)
            if (
                digest is None
                or index.source_fences.get(key)
                or (deadline is not None and deadline <= self._clock.now())
            ):
                return None
            try:
                await self._sessions.get(session_id, principal)
            except NotFoundError:
                return None
            async with self._lock:
                event = next(
                    (e for e in self._events.get(session_id, ()) if e.sequence == sequence), None
                )
                return (
                    None
                    if event is None
                    else admitted_excerpt(event, principal.principal_id, digest)
                )

    def bind_memory_sources(self, index: ReconsolidationIndex) -> None:
        if self._memory_source_index is not None and self._memory_source_index is not index:
            raise ValueError("Memory source admission is already bound")
        self._memory_source_index = index

    def __init__(self, sessions: InMemorySessionRepository, clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock
        self._events: dict[UUID, list[EventEnvelope]] = defaultdict(list)
        self._derived: dict[str, EventEnvelope] = {}
        self._people_erased_runs: dict[UUID, datetime] = {}
        self._next_id = 1
        self._lock = asyncio.Lock()
        self._memory_source_index = None

    async def append(self, event: NewEvent, *, lease: WorkerLease | None = None) -> EventEnvelope:
        if lease is not None:
            raise NotImplementedError("the in-memory repository does not support worker leases")
        occurred_at = self._clock.now()
        async with self._lock:
            if event.run_id in self._people_erased_runs and event.event_type not in ORIGINAL_EVENTS:
                event = event.model_copy(update={"payload": redact(event.payload)}, deep=True)
            if event.derivation_key is not None:
                existing = self._derived.get(event.derivation_key)
                if existing is not None:
                    return existing.model_copy(deep=True)
            if event.session_id not in self._sessions._sessions:
                raise NotFoundError("session not found")
            stream = self._events[event.session_id]
            envelope = EventEnvelope(
                id=self._next_id,
                sequence=len(stream) + 1,
                created_at=occurred_at,
                **event.model_dump(),
            )
            self._next_id += 1
            stream.append(envelope)
            owner = self._sessions._sessions[event.session_id]
            digest = source_admission_digest(event, owner.principal_id)
            if digest is not None and self._memory_source_index is not None:
                self._memory_source_index.source_permits[
                    owner.tenant_id, owner.principal_id, event.session_id, envelope.sequence
                ] = digest
            if event.derivation_key is not None:
                self._derived[event.derivation_key] = envelope
        if event.actor_type == "principal" and event.event_type in {
            "email.discussion.opened",
            "user.message.created",
        }:
            self._sessions._chat_sessions.add(event.session_id)
        if advances_session_activity(event):
            await self._sessions.touch(event.session_id, occurred_at)
        return envelope.model_copy(deep=True)

    async def list_window(
        self,
        principal: Principal,
        *,
        session_ids: Sequence[UUID],
        since: datetime,
        until: datetime,
        after: tuple[datetime, int] | None = None,
        limit: int = 256,
    ) -> list[EventEnvelope]:
        from agent_core.domain.events import validate_event_window

        validate_event_window(session_ids, since, until, after, limit)
        for session_id in session_ids:
            await self._sessions.get(session_id, principal)
        async with self._lock:
            records = [
                event
                for session_id in session_ids
                for event in self._events[session_id]
                if since <= event.created_at < until
                and (after is None or (event.created_at, event.id) > after)
            ]
            records.sort(key=lambda event: (event.created_at, event.id))
            return [event.model_copy(deep=True) for event in records[:limit]]

    async def list_after(
        self,
        session_id: UUID,
        sequence: int,
        principal: Principal,
        *,
        run_id: UUID | None = None,
        created_at_or_after: datetime | None = None,
        created_before: datetime | None = None,
        limit: int | None = None,
    ) -> list[EventEnvelope]:
        if limit is not None and limit < 0:
            raise ValueError("limit must be nonnegative")
        await self._sessions.get(session_id, principal)
        async with self._lock:
            matching = [
                event.model_copy(deep=True)
                for event in self._events[session_id]
                if event.sequence > sequence
                and (run_id is None or event.run_id == run_id)
                and (created_at_or_after is None or event.created_at >= created_at_or_after)
                and (created_before is None or event.created_at < created_before)
            ]
            return matching if limit is None else matching[:limit]

    async def latest_before(
        self,
        session_id: UUID,
        sequence: int,
        event_type: str,
        principal: Principal,
        *,
        run_id: UUID | None = None,
    ) -> EventEnvelope | None:
        """Select the newest eligible event without letting another run obscure it."""
        await self._sessions.get(session_id, principal)
        async with self._lock:
            return next(
                (
                    event.model_copy(deep=True)
                    for event in reversed(self._events[session_id])
                    if event.sequence < sequence
                    and event.event_type == event_type
                    and (run_id is None or event.run_id == run_id)
                ),
                None,
            )

    async def list_conversation_after(
        self,
        session_id: UUID,
        sequence: int,
        principal: Principal,
        *,
        limit: int,
    ) -> list[EventEnvelope]:
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        await self._sessions.get(session_id, principal)
        async with self._lock:
            return [
                event.model_copy(deep=True)
                for event in self._events[session_id]
                if event.sequence > sequence
                and event.event_type in CONVERSATION_MESSAGE_EVENTS
                and not is_context_only_seed_event(event)
            ][:limit]

    async def existing_sequences(
        self,
        session_id: UUID,
        sequences: set[int],
        principal: Principal,
        *,
        require_unerased: bool = False,
    ) -> set[int]:
        await self._sessions.get(session_id, principal)
        async with self._lock:
            return {
                event.sequence
                for event in self._events[session_id]
                if event.sequence in sequences
                and (not require_unerased or event.payload.get("source_erased") is not True)
            }

    async def get_by_derivation(
        self, derivation_key: str, principal: Principal
    ) -> EventEnvelope | None:
        async with self._lock:
            event = self._derived.get(derivation_key)
            copied = None if event is None else event.model_copy(deep=True)
        if copied is None:
            return None
        await self._sessions.get(copied.session_id, principal)
        return copied

    async def raw_list(self, session_id: UUID, sequence: int = 0) -> list[EventEnvelope]:
        """Support the in-process projection without bypassing its lock."""

        async with self._lock:
            return [
                event.model_copy(deep=True)
                for event in self._events[session_id]
                if event.sequence > sequence
            ]

    async def raw_for_run(self, run_id: UUID) -> list[EventEnvelope]:
        async with self._lock:
            return sorted(
                (
                    event.model_copy(deep=True)
                    for stream in self._events.values()
                    for event in stream
                    if event.run_id == run_id
                ),
                key=lambda event: (event.sequence, event.id),
            )


class InMemoryProcessEventRepository:
    def __init__(self, transaction: MemoryTransaction | None = None) -> None:
        self._transaction = transaction
        self._pending: dict[str, tuple[asyncio.Task[object] | None, asyncio.Event]] = {}
        self._events: MutableMapping[str, ProcessEvent] = (
            transaction.mapping() if transaction is not None else {}
        )

    def _visible(self, key: str) -> bool:
        pending = self._pending.get(key)
        return pending is None or pending[0] is asyncio.current_task()

    def _get(self, key: str) -> ProcessEvent | None:
        return self._events.get(key) if self._visible(key) else None

    async def append(self, event: ProcessEvent) -> ProcessEvent:
        event = event.model_copy(deep=True)
        key = event.derivation_key
        # No suspension between claiming a free key and registering both exits.
        # After a rollback, only the first waiter claims the now vacant key.
        while not self._visible(key):
            await self._pending[key][1].wait()
        existing = self._events.get(key)
        if existing is not None:
            if existing.model_dump(exclude={"created_at"}) != event.model_dump(
                exclude={"created_at"}
            ):
                raise ConflictError("process event derivation identifies different content")
            return existing.model_copy(deep=True)

        self._events[key] = event
        if self._transaction is not None:
            ready = asyncio.Event()
            self._pending[key] = (asyncio.current_task(), ready)

            def release() -> None:
                del self._pending[key]
                ready.set()

            self._transaction.remember(release)
            self._transaction.on_commit(release)
        return event.model_copy(deep=True)

    async def get_by_derivation(self, derivation_key: str) -> ProcessEvent | None:
        event = self._get(derivation_key)
        return None if event is None else event.model_copy(deep=True)

    async def list(self, event_type: str | None = None) -> list[ProcessEvent]:
        rows = [
            event.model_copy(deep=True)
            for event in self._events.values()
            if self._visible(event.derivation_key)
            if event_type is None or event.event_type == event_type
        ]
        return sorted(rows, key=lambda event: (event.created_at, event.id.int))

    async def unfinished(
        self, principal: Principal, event_type: str
    ) -> builtins.list[ProcessEvent]:
        return [
            event.model_copy(deep=True)
            for event in self._events.values()
            if self._visible(event.derivation_key)
            if event.event_type == event_type
            and event.payload.get("tenant_id") == principal.tenant_id
            and event.payload.get("principal_id") == principal.principal_id
            and self._get(event.derivation_key + ":finished") is None
        ]

    async def list_filtered(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        session_id: UUID | None,
        event_types: frozenset[str],
        limit: int,
    ) -> builtins.list[ProcessEvent]:
        if not event_types:
            raise ValueError("process event types cannot be empty")
        if limit <= 0:
            raise ValueError("process event limit must be positive")
        rows = [
            event.model_copy(deep=True)
            for event in self._events.values()
            if self._visible(event.derivation_key)
            if event.event_type in event_types
            and event.payload.get("tenant_id") == tenant_id
            and event.payload.get("principal_id") == principal_id
            and (session_id is None or event.payload.get("session_id") == str(session_id))
        ]
        rows.sort(key=lambda event: (event.created_at, event.id.int), reverse=True)
        return list(reversed(rows[:limit]))


class InMemoryToolInvocationRepository:
    def __init__(self, runs: RunRepository) -> None:
        self._runs = runs
        self._invocations: dict[UUID, ToolInvocation] = {}
        self._people_erased_runs: dict[UUID, datetime] = {}
        self._idempotency: dict[tuple[UUID, str], UUID] = {}
        self._lock = asyncio.Lock()

    async def create(
        self, invocation: ToolInvocation, *, lease: WorkerLease | None = None
    ) -> ToolInvocation:
        if lease is not None:
            raise NotImplementedError("the in-memory repository does not support worker leases")
        async with self._lock:
            if invocation.run_id in self._people_erased_runs:
                raise RunCancelledError("People erasure fenced tool invocation writes")
            if invocation.id in self._invocations:
                raise ConflictError("tool invocation already exists")
            key = (invocation.run_id, invocation.idempotency_key)
            existing_id = self._idempotency.get(key)
            if existing_id is not None:
                return self._invocations[existing_id].model_copy(deep=True)
            self._invocations[invocation.id] = invocation.model_copy(deep=True)
            self._idempotency[key] = invocation.id
            return invocation.model_copy(deep=True)

    async def find_by_idempotency_key(
        self, run_id: UUID, idempotency_key: str
    ) -> ToolInvocation | None:
        async with self._lock:
            invocation_id = self._idempotency.get((run_id, idempotency_key))
            if invocation_id is None:
                return None
            return self._invocations[invocation_id].model_copy(deep=True)

    async def has_succeeded(self, run_id: UUID, tool_name: str, principal: Principal) -> bool:
        await self._runs.get(run_id, principal)
        async with self._lock:
            return any(
                row.run_id == run_id
                and row.tool_name == tool_name
                and row.status is ToolInvocationStatus.SUCCEEDED
                for row in self._invocations.values()
            )

    async def has_uncertain_non_idempotent(
        self,
        run_id: UUID,
        *,
        tool_name: str,
        normalized_arguments_hash: str,
        principal: Principal,
    ) -> bool:
        """Return whether an identical ambiguous mutation already exists."""

        await self._runs.get(run_id, principal)
        async with self._lock:
            return any(
                invocation.run_id == run_id
                and invocation.status is ToolInvocationStatus.UNCERTAIN
                and invocation.idempotency_class
                not in {IdempotencyClass.READ_ONLY, IdempotencyClass.IDEMPOTENT}
                and invocation.tool_name == tool_name
                and invocation.normalized_arguments_hash == normalized_arguments_hash
                for invocation in self._invocations.values()
            )

    async def transition(
        self,
        invocation_id: UUID,
        expected_status: ToolInvocationStatus,
        invocation: ToolInvocation,
        *,
        lease: WorkerLease | None = None,
    ) -> ToolInvocation:
        if lease is not None:
            raise NotImplementedError("the in-memory repository does not support worker leases")
        async with self._lock:
            try:
                current = self._invocations[invocation_id]
            except KeyError as exc:
                raise NotFoundError("tool invocation not found") from exc
            if current.status is not expected_status:
                raise ConflictError(
                    f"expected {expected_status.value}, found {current.status.value}"
                )
            if invocation.id != invocation_id or invocation.run_id != current.run_id:
                raise ConflictError("tool invocation identity cannot change")
            if current.run_id in self._people_erased_runs:
                raise RunCancelledError("People erasure fenced tool invocation writes")
            if invocation.status not in ALLOWED_TOOL_TRANSITIONS[current.status]:
                raise ConflictError(
                    f"invalid tool transition {current.status.value}->{invocation.status.value}"
                )
            updated = current.model_copy(
                update={
                    "status": invocation.status,
                    "effect_sent_at": invocation.effect_sent_at,
                    "effective_arguments_hash": invocation.effective_arguments_hash,
                    "suspended_kind": invocation.suspended_kind,
                    "suspended_ref": invocation.suspended_ref,
                    "policy_decision": (
                        None
                        if invocation.policy_decision is None
                        else invocation.policy_decision.model_copy(deep=True)
                    ),
                    "structured_result": (
                        None
                        if invocation.structured_result is None
                        else dict(invocation.structured_result)
                    ),
                    "output_bytes": invocation.output_bytes,
                    "truncated": invocation.truncated,
                    "artifact_id": invocation.artifact_id,
                    "outcome": (
                        None
                        if invocation.outcome is None
                        else invocation.outcome.model_copy(deep=True)
                    ),
                    "result_item": (
                        None
                        if invocation.result_item is None
                        else invocation.result_item.model_copy(deep=True)
                    ),
                    "updated_at": invocation.updated_at,
                },
                deep=True,
            )
            if invocation != updated:
                raise ConflictError("tool transition may not change immutable fields")
            self._invocations[invocation_id] = updated
            return updated.model_copy(deep=True)

    async def list_for_run(
        self, run_id: UUID, principal: Principal, *, tool_name: str | None = None
    ) -> list[ToolInvocation]:
        await self._runs.get(run_id, principal)
        async with self._lock:
            rows = [
                invocation.model_copy(deep=True)
                for invocation in self._invocations.values()
                if invocation.run_id == run_id
                and (tool_name is None or invocation.tool_name == tool_name)
            ]
            return sorted(rows, key=lambda row: (row.step_number, row.created_at, row.id.int))


class InMemoryApprovalRepository:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._approvals: dict[UUID, ApprovalRequest] = {}
        self._actions: dict[UUID, UUID] = {}
        self._lock = asyncio.Lock()

    async def create(self, request: ApprovalRequest) -> ApprovalRequest:
        async with self._lock:
            if request.id in self._approvals or request.action_id in self._actions:
                raise ConflictError("approval already exists for action")
            self._approvals[request.id] = request.model_copy(deep=True)
            self._actions[request.action_id] = request.id
            return request.model_copy(deep=True)

    async def discard_pending(self, approval_id: UUID) -> None:
        async with self._lock:
            request = self._approvals.get(approval_id)
            if request is None:
                return
            if request.status is not ApprovalStatus.PENDING:
                raise ConflictError("only a pending approval can be discarded")
            del self._approvals[approval_id]
            self._actions.pop(request.action_id, None)

    @staticmethod
    def _visible(request: ApprovalRequest, principal: Principal) -> bool:
        return request.tenant_id == principal.tenant_id

    async def get(self, approval_id: UUID, principal: Principal) -> ApprovalRequest:
        async with self.lock_for_suspension(approval_id, principal) as approval:
            return approval

    @asynccontextmanager
    async def lock_for_suspension(
        self, approval_id: UUID, principal: Principal
    ) -> AsyncIterator[ApprovalRequest]:
        async with self._lock:
            request = self._approvals.get(approval_id)
            if request is None or not self._visible(request, principal):
                raise NotFoundError("approval not found")
            yield request.model_copy(deep=True)

    async def get_by_action(self, action_id: UUID) -> ApprovalRequest | None:
        async with self._lock:
            approval_id = self._actions.get(action_id)
            if approval_id is None:
                return None
            return self._approvals[approval_id].model_copy(deep=True)

    async def record_revalidation(self, action_id: UUID, policy_version: str) -> ApprovalRequest:
        async with self._lock:
            approval_id = self._actions.get(action_id)
            if approval_id is None:
                raise NotFoundError("approval not found")
            request = self._approvals[approval_id]
            updated = request.model_copy(
                update={"revalidated_policy_version": policy_version}, deep=True
            )
            self._approvals[approval_id] = updated
            return updated.model_copy(deep=True)

    async def list_pending(
        self,
        principal: Principal,
        run_id: UUID | None = None,
        session_id: UUID | None = None,
        limit: int = 50,
        cursor: ApprovalCursor | None = None,
    ) -> list[ApprovalRequest]:
        async with self._lock:
            rows = [
                request.model_copy(deep=True)
                for request in self._approvals.values()
                if request.status is ApprovalStatus.PENDING
                and self._visible(request, principal)
                and (run_id is None or request.run_id == run_id)
                and (session_id is None or request.session_id == session_id)
                and (
                    cursor is None
                    or (request.created_at, request.id.int) < (cursor.created_at, cursor.id.int)
                )
            ]
        return sorted(rows, key=lambda row: (row.created_at, row.id.int), reverse=True)[:limit]

    async def resolve(
        self,
        approval_id: UUID,
        principal: Principal,
        resolution: ApprovalResolutionType,
        reason: str | None,
        *,
        task_grant_id: UUID | None = None,
    ) -> ApprovalResolutionOutcome:
        async with self._lock:
            request = self._approvals.get(approval_id)
            if request is None or not self._visible(request, principal):
                raise NotFoundError("approval not found")
            if request.status is not ApprovalStatus.PENDING:
                state = (
                    ApprovalResolutionState.ALREADY_RESOLVED_IDENTICALLY
                    if request.resolution is resolution
                    else ApprovalResolutionState.ALREADY_RESOLVED_DIFFERENTLY
                )
                return ApprovalResolutionOutcome(
                    state=state, approval=request.model_copy(deep=True)
                )
            updated = request.model_copy(
                update={
                    "status": approval_status_for(resolution),
                    "resolution": resolution,
                    "resolution_reason": reason,
                    "task_grant_id": task_grant_id,
                    "resolved_at": self._clock.now(),
                    "resolved_by": principal.principal_id,
                },
                deep=True,
            )
            self._approvals[approval_id] = updated
            return ApprovalResolutionOutcome(
                state=ApprovalResolutionState.APPLIED,
                approval=updated.model_copy(deep=True),
            )

    async def expire_due(
        self, now: datetime, limit: int, *, tenant_id: str
    ) -> list[ApprovalRequest]:
        async with self._lock:
            due = sorted(
                (
                    request
                    for request in self._approvals.values()
                    if request.status is ApprovalStatus.PENDING
                    and request.tenant_id == tenant_id
                    and request.expires_at is not None
                    and request.expires_at <= now
                ),
                key=lambda row: (row.expires_at or row.created_at, row.id.int),
            )[:limit]
            result: list[ApprovalRequest] = []
            for request in due:
                updated = request.model_copy(
                    update={"status": ApprovalStatus.EXPIRED, "resolved_at": now}, deep=True
                )
                self._approvals[request.id] = updated
                result.append(updated.model_copy(deep=True))
            return result

    async def cancel_for_run(self, run_id: UUID) -> int:
        async with self._lock:
            count = 0
            for approval_id, request in tuple(self._approvals.items()):
                if request.run_id == run_id and request.status is ApprovalStatus.PENDING:
                    self._approvals[approval_id] = request.model_copy(
                        update={
                            "status": ApprovalStatus.CANCELLED,
                            "resolved_at": self._clock.now(),
                        },
                        deep=True,
                    )
                    count += 1
            return count


class InMemoryPolicyProfileRepository:
    def __init__(self) -> None:
        self._profiles: dict[str, PolicyProfileRecord] = {}
        self._lock = asyncio.Lock()

    async def record(self, profile: PolicyProfileRecord) -> PolicyProfileRecord:
        async with self._lock:
            existing = self._profiles.get(profile.policy_version)
            if existing is not None and existing != profile:
                immutable = {"loaded_at", "loaded_by"}
                if existing.model_dump(exclude=immutable) != profile.model_dump(exclude=immutable):
                    raise ConflictError("policy version identifies different rules")
                return existing.model_copy(deep=True)
            self._profiles[profile.policy_version] = profile.model_copy(deep=True)
            return profile.model_copy(deep=True)

    async def get(self, policy_version: str) -> PolicyProfileRecord | None:
        async with self._lock:
            profile = self._profiles.get(policy_version)
            return None if profile is None else profile.model_copy(deep=True)


class InMemoryCheckpointRepository:
    def __init__(self) -> None:
        self._checkpoints: dict[UUID, list[tuple[RunCheckpoint, bool]]] = defaultdict(list)
        self._people_erased_runs: dict[UUID, datetime] = {}
        self._lock = asyncio.Lock()

    async def write(
        self,
        run_id: UUID,
        checkpoint: RunCheckpoint,
        *,
        full: bool,
        lease: WorkerLease | None = None,
    ) -> int:
        if lease is not None:
            raise NotImplementedError("the in-memory repository does not support worker leases")
        async with self._lock:
            if run_id in self._people_erased_runs:
                if checkpoint.status in TERMINAL_RUN_STATUSES:
                    # Finalization may advance the run without restoring its
                    # erased checkpoint contents or creating a resumable state.
                    return checkpoint.version
                raise RunCancelledError("People erasure fenced checkpoint writes")
            rows = self._checkpoints[run_id]
            expected = rows[-1][0].version + 1 if rows else 1
            if checkpoint.version != expected:
                raise ConflictError(f"checkpoint version must be {expected}")
            rows.append((checkpoint.model_copy(deep=True), full))
            return checkpoint.version

    async def latest(self, run_id: UUID) -> RunCheckpoint | None:
        async with self._lock:
            rows = self._checkpoints[run_id]
            return None if not rows else rows[-1][0].model_copy(deep=True)

    async def prune(self, run_id: UUID, *, terminal: bool) -> int:
        async with self._lock:
            rows = self._checkpoints[run_id]
            if len(rows) <= 1:
                return 0
            latest_full = next(
                (index for index in range(len(rows) - 1, -1, -1) if rows[index][1]),
                None,
            )
            if latest_full is None:
                raise ConflictError("checkpoint chain has no full snapshot")
            if terminal:
                checkpoint, full = rows[-1]
                if not full or checkpoint.status not in TERMINAL_RUN_STATUSES:
                    raise ConflictError(
                        "terminal checkpoint retention requires a final full snapshot"
                    )
                keep_from = len(rows) - 1
            else:
                keep_from = latest_full
            removed = keep_from
            self._checkpoints[run_id] = rows[keep_from:]
            return removed

    async def delete_nonterminal(self, run_id: UUID) -> int:
        async with self._lock:
            rows = self._checkpoints[run_id]
            if rows and rows[-1][0].status in TERMINAL_RUN_STATUSES:
                raise ConflictError("delete_nonterminal refuses a terminal run")
            rows = self._checkpoints.pop(run_id, [])
            return len(rows)


class InMemoryIdempotencyRepository:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._records: dict[tuple[str, str, str], IdempotencyRecord] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str, tenant_id: str, principal_id: str) -> IdempotencyRecord | None:
        async with self._lock:
            scoped_key = (tenant_id, principal_id, key)
            record = self._records.get(scoped_key)
            if record is None or record.expires_at <= self._clock.now():
                return None
            return record.model_copy(deep=True)

    async def create(self, record: IdempotencyRecord) -> IdempotencyRecord:
        async with self._lock:
            scoped_key = (record.tenant_id, record.principal_id, record.key)
            existing = self._records.get(scoped_key)
            if existing is not None and existing.expires_at <= self._clock.now():
                del self._records[scoped_key]
                existing = None
            if existing is not None:
                if existing.request_hash != record.request_hash:
                    raise ConflictError("idempotency key was reused with a different request")
                return existing.model_copy(deep=True)
            self._records[scoped_key] = record.model_copy(deep=True)
            return record.model_copy(deep=True)


class InMemoryRunPendingInputRepository:
    """The follow-up inbox; list order is arrival order (ADR-0324)."""

    def __init__(self) -> None:
        self._inputs: list[PendingRunInput] = []
        self._lock = asyncio.Lock()

    async def add(self, pending: PendingRunInput) -> PendingRunInput:
        async with self._lock:
            self._inputs.append(pending.model_copy(deep=True))
            return pending.model_copy(deep=True)

    async def get(self, input_id: UUID, principal: Principal) -> PendingRunInput | None:
        async with self._lock:
            for pending in self._inputs:
                if pending.id == input_id and pending.tenant_id == principal.tenant_id:
                    return pending.model_copy(deep=True)
            return None

    async def list_for_run(self, run_id: UUID, principal: Principal) -> list[PendingRunInput]:
        async with self._lock:
            return [
                pending.model_copy(deep=True)
                for pending in self._inputs
                if pending.run_id == run_id and pending.tenant_id == principal.tenant_id
            ]

    async def delete(self, input_id: UUID, principal: Principal) -> bool:
        async with self._lock:
            kept = [
                pending
                for pending in self._inputs
                if pending.id != input_id or pending.tenant_id != principal.tenant_id
            ]
            removed = len(kept) != len(self._inputs)
            self._inputs = kept
            return removed


class InMemoryUsageRepository:
    def __init__(self, runs: InMemoryRunRepository) -> None:
        self._runs = runs
        self._calls: dict[UUID, ModelCallRecord] = {}
        self._lock = asyncio.Lock()

    async def record_attempt(self, call: ModelCallRecord) -> None:
        async with self._lock:
            self._calls.setdefault(call.attempt_id, call.model_copy(deep=True))

    async def run_usage(self, run_id: UUID) -> RunUsage:
        async with self._lock:
            calls = [call for call in self._calls.values() if call.run_id == run_id]
            reasoning = [
                call.usage.reasoning_tokens
                for call in calls
                if call.usage.reasoning_tokens is not None
            ]
            return RunUsage(
                input_tokens=sum(call.usage.input_tokens for call in calls),
                cached_input_tokens=sum(call.usage.cached_input_tokens for call in calls),
                cache_write_input_tokens=sum(call.usage.cache_write_input_tokens for call in calls),
                output_tokens=sum(call.usage.output_tokens for call in calls),
                reasoning_tokens=sum(reasoning) if reasoning else None,
                model_calls=len(calls),
                cost=sum((call.cost for call in calls), Decimal("0")),
            )

    async def tenant_usage(
        self, tenant_id: str, *, since: datetime, until: datetime
    ) -> UsageRollup:
        async with self._lock:
            calls = [
                call
                for call in self._calls.values()
                if call.tenant_id == tenant_id and since <= call.started_at < until
            ]
            reasoning = [
                call.usage.reasoning_tokens
                for call in calls
                if call.usage.reasoning_tokens is not None
            ]
            return UsageRollup(
                input_tokens=sum(call.usage.input_tokens for call in calls),
                cached_input_tokens=sum(call.usage.cached_input_tokens for call in calls),
                cache_write_input_tokens=sum(call.usage.cache_write_input_tokens for call in calls),
                output_tokens=sum(call.usage.output_tokens for call in calls),
                reasoning_tokens=sum(reasoning) if reasoning else None,
                cost=sum((call.cost for call in calls), Decimal("0")),
            )


class InMemorySessionHistoryRepository:
    def __init__(self, events: InMemoryEventRepository) -> None:
        self._events = events

    @staticmethod
    def _project(session_id: UUID, events: list[EventEnvelope]) -> SessionHistory:
        items = [item for event in events for item in history_items(event)]
        return SessionHistory(
            session_id=session_id,
            through_sequence=events[-1].sequence if events else 0,
            items=items,
            builder_version="session-history-memory@3",
        )

    async def catch_up(self, session_id: UUID) -> SessionHistory:
        return self._project(session_id, await self._events.raw_list(session_id))

    async def rebuild(self, session_id: UUID) -> SessionHistory:
        return await self.catch_up(session_id)

    async def read(self, session_id: UUID, through_sequence: int | None = None) -> SessionHistory:
        events = await self._events.raw_list(session_id)
        history = self._project(session_id, events)
        if through_sequence is None or through_sequence >= history.through_sequence:
            return history
        truncated = self._project(
            session_id, [event for event in events if event.sequence <= through_sequence]
        )
        return truncated.model_copy(update={"through_sequence": through_sequence})


class InMemoryTrajectoryProjectionRepository:
    def __init__(self, events: InMemoryEventRepository) -> None:
        self._events = events

    async def catch_up(self, run_id: UUID) -> TrajectoryProjection | None:
        events = await self._events.raw_for_run(run_id)
        if not events:
            return None
        return TrajectoryProjection(
            run_id=run_id,
            first_sequence=events[0].sequence,
            last_sequence=events[-1].sequence,
            terminal=any(
                event.event_type
                in {f"run.{status.value.lower()}" for status in TERMINAL_RUN_STATUSES}
                for event in events
            ),
            builder_version="trajectory@1",
            updated_at=events[-1].created_at,
        )

    async def rebuild(self, run_id: UUID) -> TrajectoryProjection | None:
        return await self.catch_up(run_id)

    async def read(self, run_id: UUID) -> TrajectoryProjection | None:
        return await self.catch_up(run_id)


class InMemoryExportConsentRepository:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], ExportConsent] = {}
        self._lock = asyncio.Lock()

    async def get(self, tenant_id: str, principal_id: str) -> ExportConsent | None:
        async with self._lock:
            row = self._rows.get((tenant_id, principal_id))
            return None if row is None else row.model_copy(deep=True)

    async def get_for_update(self, tenant_id: str, principal_id: str) -> ExportConsent | None:
        return await self.get(tenant_id, principal_id)

    async def grant(self, consent: ExportConsent) -> ExportConsent:
        async with self._lock:
            key = (consent.tenant_id, consent.principal_id)
            existing = self._rows.get(key)
            if existing is not None and existing.active:
                return existing.model_copy(deep=True)
            self._rows[key] = consent.model_copy(deep=True)
            return consent.model_copy(deep=True)

    async def withdraw(
        self, tenant_id: str, principal_id: str, withdrawn_at: datetime
    ) -> ExportConsent:
        async with self._lock:
            key = (tenant_id, principal_id)
            existing = self._rows.get(key)
            if existing is None:
                raise NotFoundError("export consent not found")
            if existing.withdrawn_at is not None:
                return existing.model_copy(deep=True)
            updated = existing.model_copy(update={"withdrawn_at": withdrawn_at})
            self._rows[key] = updated
            return updated.model_copy(deep=True)


class InMemoryTrajectoryExportRepository:
    def __init__(self) -> None:
        self._rows: dict[UUID, TrajectoryExport] = {}
        self._people_erased_runs: dict[UUID, datetime] = {}
        self._lock = asyncio.Lock()

    async def get_for_run(self, run_id: UUID) -> TrajectoryExport | None:
        async with self._lock:
            row = self._rows.get(run_id)
            return None if row is None else row.model_copy(deep=True)

    async def create(self, export: TrajectoryExport) -> TrajectoryExport:
        async with self._lock:
            if (erased_at := self._people_erased_runs.get(export.run_id)) is not None:
                export = export.model_copy(
                    update={
                        "artifact": export.artifact.model_copy(update={"expires_at": erased_at})
                    }
                )
            existing = self._rows.get(export.run_id)
            if existing is not None:
                return existing.model_copy(deep=True)
            self._rows[export.run_id] = export.model_copy(deep=True)
            return export.model_copy(deep=True)

    async def get_artifact(self, artifact_id: UUID, principal: Principal) -> ArtifactRef:
        async with self._lock:
            for row in self._rows.values():
                artifact = row.artifact
                if (
                    artifact.id == artifact_id
                    and artifact.tenant_id == principal.tenant_id
                    and artifact.principal_id == principal.principal_id
                ):
                    return artifact.model_copy(deep=True)
        raise NotFoundError("artifact not found")

    async def expire_for_principal(
        self, tenant_id: str, principal_id: str, expired_at: datetime
    ) -> int:
        changed = 0
        async with self._lock:
            for run_id, row in list(self._rows.items()):
                if row.tenant_id != tenant_id or row.principal_id != principal_id:
                    continue
                if row.artifact.expires_at is None or row.artifact.expires_at <= expired_at:
                    continue
                artifact = row.artifact.model_copy(update={"expires_at": expired_at})
                self._rows[run_id] = row.model_copy(update={"artifact": artifact})
                changed += 1
        return changed

    async def list_expired(self, now: datetime, *, limit: int) -> list[ArtifactRef]:
        expired: list[ArtifactRef] = []
        async with self._lock:
            for row in self._rows.values():
                if len(expired) >= limit:
                    break
                if row.artifact.expires_at is not None and row.artifact.expires_at <= now:
                    expired.append(row.artifact.model_copy(deep=True))
        return expired

    async def delete_expired(self, artifact_id: UUID, *, now: datetime) -> bool:
        async with self._lock:
            for run_id, row in list(self._rows.items()):
                if (
                    row.artifact.id == artifact_id
                    and row.artifact.expires_at is not None
                    and row.artifact.expires_at <= now
                ):
                    del self._rows[run_id]
                    return True
        return False


class InMemoryArtifactRepository:
    def __init__(self) -> None:
        self._rows: dict[UUID, ArtifactRef] = {}
        self._people_erased_runs: dict[UUID, datetime] = {}
        self._lock = asyncio.Lock()

    async def create(self, artifact: ArtifactRef) -> ArtifactRef:
        async with self._lock:
            if artifact.run_id is not None and artifact.origin != "upload":
                erased_at = self._people_erased_runs.get(artifact.run_id)
                if erased_at is not None:
                    artifact = artifact.model_copy(update={"expires_at": erased_at})
            existing = self._rows.get(artifact.id)
            if existing is not None and existing != artifact:
                raise ConflictError("artifact id already exists with different metadata")
            self._rows[artifact.id] = artifact.model_copy(deep=True)
            return artifact.model_copy(deep=True)

    async def exists(self, artifact_id: UUID) -> bool:
        async with self._lock:
            return artifact_id in self._rows

    async def get(self, artifact_id: UUID, principal: Principal) -> ArtifactRef:
        async with self._lock:
            artifact = self._rows.get(artifact_id)
            if artifact is not None and (
                artifact.tenant_id == principal.tenant_id
                and artifact.principal_id == principal.principal_id
            ):
                return artifact.model_copy(deep=True)
        raise NotFoundError("artifact not found")

    async def list_for_run(self, run_id: UUID, principal: Principal) -> list[ArtifactRef]:
        async with self._lock:
            artifacts = [
                artifact
                for artifact in self._rows.values()
                if artifact.run_id == run_id
                and artifact.tenant_id == principal.tenant_id
                and artifact.principal_id == principal.principal_id
            ]
        artifacts.sort(key=lambda artifact: (artifact.created_at, artifact.id))
        return [artifact.model_copy(deep=True) for artifact in artifacts]

    async def list_generated(
        self, session_id: UUID, principal: Principal, *, offset: int, limit: int
    ) -> list[ArtifactRef]:
        async with self._lock:
            rows = [
                row
                for row in self._rows.values()
                if row.tenant_id == principal.tenant_id
                and row.principal_id == principal.principal_id
                and generated_in_chat(row, session_id)
            ]
            rows.sort(key=lambda row: (row.created_at, row.id), reverse=True)
            return [row.model_copy(deep=True) for row in rows[offset : offset + limit]]

    async def retain_for_knowledge(
        self,
        artifact_id: UUID,
        principal: Principal,
        *,
        now: datetime | None = None,
        unchanged_from: ArtifactRef | None = None,
    ) -> ArtifactRef:
        async with self._lock:
            artifact = self._rows.get(artifact_id)
            if artifact is None or (
                artifact.tenant_id != principal.tenant_id
                or artifact.principal_id != principal.principal_id
                or (
                    now is not None
                    and artifact.expires_at is not None
                    and artifact.expires_at <= now
                )
                or (unchanged_from is not None and artifact.expires_at != unchanged_from.expires_at)
            ):
                raise NotFoundError("artifact not found")
            if artifact.origin != "upload" and artifact.run_id in self._people_erased_runs:
                raise RunCancelledError("People erasure fenced knowledge retention")
            retained = artifact.model_copy(
                update={"origin": "knowledge_source", "expires_at": None}, deep=True
            )
            self._rows[artifact_id] = retained
            return retained.model_copy(deep=True)

    async def retain_for_email_draft(
        self,
        artifact_ids: Sequence[UUID],
        principal: Principal,
        *,
        run_id: UUID,
        session_id: UUID,
        thread_id: UUID,
        now: datetime,
    ) -> list[ArtifactRef]:
        """Retain only this draft's live staging files under the artifact lock."""
        async with self._lock:
            retained: list[ArtifactRef] = []
            for identifier in dict.fromkeys(artifact_ids):
                item = self._rows.get(identifier)
                if (
                    item is None
                    or item.tenant_id != principal.tenant_id
                    or item.principal_id != principal.principal_id
                    or item.run_id != run_id
                    or run_id in self._people_erased_runs
                    or item.origin != "email_draft_attachment"
                    or item.metadata.get("email_draft_thread") != str(thread_id)
                    or (item.expires_at is not None and item.expires_at <= now)
                ):
                    raise NotFoundError("draft attachment not found")
                retained.append(
                    item.model_copy(
                        update={"session_id": session_id, "expires_at": None}, deep=True
                    )
                )
            for item in retained:
                self._rows[item.id] = item
            return [item.model_copy(deep=True) for item in retained]

    async def retain_for_reply(
        self, artifact_ids: Sequence[UUID], principal: Principal, *, run_id: UUID
    ) -> list[ArtifactRef]:
        async with self._lock:
            if run_id in self._people_erased_runs:
                raise RunCancelledError("People erasure fenced reply attachments")
            retained: list[ArtifactRef] = []
            for artifact_id in dict.fromkeys(artifact_ids):
                artifact = self._rows.get(artifact_id)
                if (
                    artifact is None
                    or artifact.tenant_id != principal.tenant_id
                    or artifact.principal_id != principal.principal_id
                    or artifact.run_id != run_id
                    or artifact.origin not in REPLY_ATTACHMENT_ORIGINS
                ):
                    raise NotFoundError("artifact not found")
                retained.append(artifact.model_copy(update={"expires_at": None}, deep=True))
            for artifact in retained:
                self._rows[artifact.id] = artifact
            return [artifact.model_copy(deep=True) for artifact in retained]

    async def expire(
        self, artifact_id: UUID, principal: Principal, expired_at: datetime
    ) -> ArtifactRef:
        async with self._lock:
            artifact = self._rows.get(artifact_id)
            if artifact is None or (
                artifact.tenant_id != principal.tenant_id
                or artifact.principal_id != principal.principal_id
            ):
                raise NotFoundError("artifact not found")
            if artifact.origin != "upload" and artifact.run_id in self._people_erased_runs:
                expired_at = min(expired_at, self._people_erased_runs[artifact.run_id])
            expired = artifact.model_copy(update={"expires_at": expired_at}, deep=True)
            self._rows[artifact_id] = expired
            return expired.model_copy(deep=True)

    async def list_expired(self, now: datetime, *, limit: int) -> list[ArtifactRef]:
        async with self._lock:
            expired = [
                artifact
                for artifact in self._rows.values()
                if artifact.origin != "trajectory_export"
                and artifact.expires_at is not None
                and artifact.expires_at <= now
            ]
            return [
                artifact.model_copy(deep=True)
                for artifact in sorted(
                    expired,
                    key=lambda item: (item.expires_at, item.id),
                )
            ][:limit]

    async def delete_expired(self, artifact_id: UUID, *, now: datetime) -> bool:
        async with self._lock:
            artifact = self._rows.get(artifact_id)
            if (
                artifact is None
                or artifact.origin == "trajectory_export"
                or artifact.expires_at is None
                or artifact.expires_at > now
            ):
                return False
            del self._rows[artifact_id]
            return True

    async def claim_upload(
        self,
        artifact_id: UUID,
        principal: Principal,
        *,
        session_id: UUID,
        run_id: UUID,
        auto_ingest: bool,
    ) -> ArtifactRef:
        async with self._lock:
            artifact = self._rows.get(artifact_id)
            if (
                artifact is None
                or artifact.tenant_id != principal.tenant_id
                or artifact.principal_id != principal.principal_id
                or artifact.session_id != session_id
                or artifact.origin not in {"upload", "knowledge_source"}
            ):
                raise NotFoundError("artifact not found")
            claimed = claimed_upload(artifact, run_id=run_id, auto_ingest=auto_ingest)
            self._rows[artifact_id] = claimed
            return claimed.model_copy(deep=True)

    async def pending_auto_ingest(
        self, principal: Principal, *, now: datetime, limit: int
    ) -> list[ArtifactRef]:
        async with self._lock:
            pending = [
                artifact
                for artifact in self._rows.values()
                if artifact.tenant_id == principal.tenant_id
                and artifact.principal_id == principal.principal_id
                and artifact.origin in AUTO_INGEST_ORIGINS
                and artifact.metadata.get("auto_ingest") == "pending"
                # A file deleted or erased while pending never reaches knowledge (ADR-0296).
                and (artifact.expires_at is None or artifact.expires_at > now)
                and auto_ingest_due(artifact.metadata, now)
            ]
        pending.sort(key=lambda artifact: (artifact.created_at, artifact.id))
        return [artifact.model_copy(deep=True) for artifact in pending[:limit]]

    async def record_auto_ingest(
        self,
        artifact_id: UUID,
        principal: Principal,
        *,
        state: str,
        reason: str | None,
        attempts: int,
        not_before: str | None = None,
    ) -> ArtifactRef:
        async with self._lock:
            artifact = self._rows.get(artifact_id)
            if artifact is None or (
                artifact.tenant_id != principal.tenant_id
                or artifact.principal_id != principal.principal_id
            ):
                raise NotFoundError("artifact not found")
            recorded = artifact.model_copy(
                update={
                    "metadata": auto_ingest_metadata(
                        artifact.metadata,
                        state=state,
                        reason=reason,
                        attempts=attempts,
                        not_before=not_before,
                    )
                },
                deep=True,
            )
            self._rows[artifact_id] = recorded
            return recorded.model_copy(deep=True)


class InMemoryMaintenanceRepository:
    def __init__(
        self,
        sessions: SessionRepository | None = None,
        events: EventRepository | None = None,
        memories: MemoryStore | None = None,
    ) -> None:
        self._sessions = sessions
        self._events = events
        self._memories = memories
        self._memory_claims: set[tuple[str, str, UUID]] = set()
        self._memory_claim_lock = asyncio.Lock()

    async def live_run_leases(self) -> frozenset[tuple[UUID, int]]:
        return frozenset()

    async def is_live_run_lease(self, run_id: UUID, lease_epoch: int) -> bool:
        del run_id, lease_epoch
        return False

    async def projection_sessions(self, limit: int) -> list[UUID]:
        del limit
        return []

    async def checkpoint_runs(self, limit: int) -> list[tuple[UUID, bool]]:
        del limit
        return []

    async def trajectory_runs(self, limit: int) -> list[UUID]:
        del limit
        return []

    async def pending_memory_sessions(
        self,
        principal: Principal,
        *,
        idle_before: datetime,
        ready_at: datetime,
        limit: int,
    ) -> list[UUID]:
        if limit <= 0:
            return []
        if self._sessions is None or self._events is None or self._memories is None:
            return []
        pending: deque[UUID] = deque(maxlen=limit)
        cursor: SessionCursor | None = None
        while True:
            page = await self._sessions.list(principal, limit=256, cursor=cursor)
            for session in page:
                if session.updated_at > idle_before:
                    continue
                watermark = await self._memories.consolidation_watermark(session.id, principal)
                events = await self._events.list_after(session.id, watermark, principal)
                formation_requests = [
                    event for event in events if event.event_type == "memory.formation.requested"
                ]
                if formation_requests and _memory_formation_ready(formation_requests[-1], ready_at):
                    pending.append(session.id)
            if len(page) < 256:
                break
            last = page[-1]
            cursor = SessionCursor(updated_at=last.updated_at, id=last.id)
        return list(reversed(pending))

    async def acquire_memory_session(self, principal: Principal, session_id: UUID) -> bool:
        key = (principal.tenant_id, principal.principal_id, session_id)
        async with self._memory_claim_lock:
            if key in self._memory_claims:
                return False
            self._memory_claims.add(key)
            return True

    async def release_memory_session(self, principal: Principal, session_id: UUID) -> None:
        key = (principal.tenant_id, principal.principal_id, session_id)
        async with self._memory_claim_lock:
            self._memory_claims.discard(key)


class InMemoryCapabilityEvaluationRepository:
    """Single-process capability result store with build-key replacement."""

    def __init__(self) -> None:
        self._runs: dict[tuple[str, str, str, int], EvalScenarioRun] = {}
        self._scores: dict[UUID, list[EvalCriterionScore]] = {}
        self._attempt_costs: dict[UUID, tuple[datetime, Decimal]] = {}
        self._lock = asyncio.Lock()

    async def replace(
        self,
        run: EvalScenarioRun,
        criteria: Sequence[EvalCriterionScore],
    ) -> SavedEvalScenario:
        key = (run.scenario_id, run.build_ref, run.judge_version, run.repeat_index)
        if len({score.criterion for score in criteria}) != len(criteria):
            raise ConflictError("criterion names must be unique within a scenario run")
        async with self._lock:
            previous = self._runs.get(key)
            stored_run = run.model_copy(
                update={"id": previous.id if previous is not None else run.id}, deep=True
            )
            stored_scores = [
                score.model_copy(update={"scenario_run_id": stored_run.id}, deep=True)
                for score in criteria
            ]
            self._runs[key] = stored_run
            self._scores[stored_run.id] = stored_scores
            self._attempt_costs.setdefault(run.id, (run.started_at, run.cost_usd))
            return SavedEvalScenario(
                run=stored_run.model_copy(deep=True),
                criteria=[score.model_copy(deep=True) for score in stored_scores],
                replaced=previous is not None,
            )

    async def get_by_key(
        self,
        scenario_id: str,
        build_ref: str,
        judge_version: str,
        repeat_index: int,
    ) -> SavedEvalScenario | None:
        key = (scenario_id, build_ref, judge_version, repeat_index)
        async with self._lock:
            run = self._runs.get(key)
            if run is None:
                return None
            return SavedEvalScenario(
                run=run.model_copy(deep=True),
                criteria=[score.model_copy(deep=True) for score in self._scores.get(run.id, [])],
            )

    async def list_for_build(
        self,
        suite: str,
        build_ref: str,
        judge_version: str,
    ) -> list[SavedEvalScenario]:
        async with self._lock:
            rows = sorted(
                (
                    run
                    for run in self._runs.values()
                    if run.suite == suite
                    and run.build_ref == build_ref
                    and run.judge_version == judge_version
                ),
                key=lambda item: (item.scenario_id, item.repeat_index),
            )
            return [
                SavedEvalScenario(
                    run=run.model_copy(deep=True),
                    criteria=[
                        score.model_copy(deep=True) for score in self._scores.get(run.id, [])
                    ],
                )
                for run in rows
            ]

    async def cost_since(self, since: datetime) -> Decimal:
        async with self._lock:
            return sum(
                (cost for started_at, cost in self._attempt_costs.values() if started_at >= since),
                start=Decimal("0"),
            )


class InMemoryFolderStore:
    """Contract-backed folder, membership, and proposal store."""

    def __init__(self) -> None:
        self._folders: dict[UUID, ThreadFolder] = {}
        # session_id -> (folder_id, tenant_id, principal_id, added_at)
        self._memberships: dict[UUID, tuple[UUID, str, str, datetime]] = {}
        self._proposals: dict[UUID, FolderProposal] = {}
        self._lock = asyncio.Lock()

    def _owned_folder(self, folder_id: UUID, principal: Principal) -> ThreadFolder:
        folder = self._folders.get(folder_id)
        if (
            folder is None
            or folder.tenant_id != principal.tenant_id
            or folder.principal_id != principal.principal_id
        ):
            raise NotFoundError(f"folder {folder_id} not found")
        return folder

    def _name_taken(
        self, tenant_id: str, principal_id: str, key: str, *, except_id: UUID | None = None
    ) -> bool:
        return any(
            folder.tenant_id == tenant_id
            and folder.principal_id == principal_id
            and folder.id != except_id
            and folder_name_key(folder.name) == key
            for folder in self._folders.values()
        )

    def _owned_membership(
        self, session_id: UUID, principal: Principal
    ) -> tuple[UUID, str, str, datetime] | None:
        membership = self._memberships.get(session_id)
        if (
            membership is None
            or membership[1] != principal.tenant_id
            or membership[2] != principal.principal_id
        ):
            return None
        return membership

    async def create_folder(self, folder: ThreadFolder) -> ThreadFolder:
        async with self._lock:
            if folder.id in self._folders:
                raise ConflictError(f"folder {folder.id} already exists", reason="folder_exists")
            if self._name_taken(
                folder.tenant_id, folder.principal_id, folder_name_key(folder.name)
            ):
                raise ConflictError(
                    f"folder name {folder.name!r} is taken", reason="folder_name_taken"
                )
            self._folders[folder.id] = folder
            return folder

    async def get_folder(self, folder_id: UUID, principal: Principal) -> ThreadFolder:
        async with self._lock:
            return self._owned_folder(folder_id, principal)

    async def list_folders(self, principal: Principal) -> list[ThreadFolder]:
        async with self._lock:
            rows = [
                folder
                for folder in self._folders.values()
                if folder.tenant_id == principal.tenant_id
                and folder.principal_id == principal.principal_id
            ]
            return sorted(rows, key=lambda folder: (folder_name_key(folder.name), folder.id.int))

    async def count_folders(self, principal: Principal) -> int:
        return len(await self.list_folders(principal))

    async def thread_counts(self, principal: Principal) -> dict[UUID, int]:
        async with self._lock:
            counts = {
                folder.id: 0
                for folder in self._folders.values()
                if folder.tenant_id == principal.tenant_id
                and folder.principal_id == principal.principal_id
            }
            for folder_id, tenant_id, principal_id, _added_at in self._memberships.values():
                if (
                    folder_id in counts
                    and tenant_id == principal.tenant_id
                    and principal_id == principal.principal_id
                ):
                    counts[folder_id] += 1
            return counts

    async def rename_folder(
        self,
        folder_id: UUID,
        principal: Principal,
        *,
        name: str,
        updated_at: datetime,
    ) -> ThreadFolder:
        async with self._lock:
            folder = self._owned_folder(folder_id, principal)
            normalized = normalize_folder_name(name)
            if self._name_taken(
                folder.tenant_id,
                folder.principal_id,
                folder_name_key(normalized),
                except_id=folder.id,
            ):
                raise ConflictError(
                    f"folder name {normalized!r} is taken", reason="folder_name_taken"
                )
            renamed = folder.model_copy(update={"name": normalized, "updated_at": updated_at})
            self._folders[folder_id] = renamed
            return renamed

    async def delete_folder(self, folder_id: UUID, principal: Principal) -> None:
        async with self._lock:
            self._owned_folder(folder_id, principal)
            del self._folders[folder_id]
            for session_id in [
                session_id
                for session_id, membership in self._memberships.items()
                if membership[0] == folder_id
            ]:
                del self._memberships[session_id]

    async def folder_of(
        self, session_ids: Sequence[UUID], principal: Principal
    ) -> dict[UUID, UUID]:
        async with self._lock:
            result: dict[UUID, UUID] = {}
            for session_id in session_ids:
                membership = self._owned_membership(session_id, principal)
                if membership is not None:
                    result[session_id] = membership[0]
            return result

    async def members_of(self, folder_id: UUID, principal: Principal) -> list[UUID]:
        async with self._lock:
            self._owned_folder(folder_id, principal)
            rows = [
                (membership[3], session_id.int, session_id)
                for session_id, membership in self._memberships.items()
                if membership[0] == folder_id
            ]
            return [session_id for _added_at, _order, session_id in sorted(rows)]

    async def set_membership(
        self,
        session_id: UUID,
        principal: Principal,
        *,
        folder_id: UUID | None,
        added_at: datetime,
    ) -> UUID | None:
        async with self._lock:
            if folder_id is not None:
                self._owned_folder(folder_id, principal)
            previous = self._owned_membership(session_id, principal)
            previous_folder = previous[0] if previous is not None else None
            if folder_id is None:
                if previous is not None:
                    del self._memberships[session_id]
                return previous_folder
            if previous_folder == folder_id:
                return previous_folder
            self._memberships[session_id] = (
                folder_id,
                principal.tenant_id,
                principal.principal_id,
                added_at,
            )
            return previous_folder

    async def propose(self, proposal: FolderProposal) -> FolderProposal:
        async with self._lock:
            for existing in self._proposals.values():
                if (
                    existing.tenant_id != proposal.tenant_id
                    or existing.principal_id != proposal.principal_id
                    or existing.content_key != proposal.content_key
                ):
                    continue
                if existing.state is FolderProposalState.PROPOSED:
                    return existing
                if existing.state in (
                    FolderProposalState.DECLINED,
                    FolderProposalState.ACCEPTED,
                ):
                    raise ConflictError(
                        f"grouping {proposal.content_key} has a durable {existing.state} proposal",
                        reason="proposal_key_durable",
                    )
            self._proposals[proposal.id] = proposal
            return proposal

    async def get_proposal(self, proposal_id: UUID, principal: Principal) -> FolderProposal:
        async with self._lock:
            return self._owned_proposal(proposal_id, principal)

    def _owned_proposal(self, proposal_id: UUID, principal: Principal) -> FolderProposal:
        proposal = self._proposals.get(proposal_id)
        if (
            proposal is None
            or proposal.tenant_id != principal.tenant_id
            or proposal.principal_id != principal.principal_id
        ):
            raise NotFoundError(f"folder proposal {proposal_id} not found")
        return proposal

    async def list_proposals(
        self,
        principal: Principal,
        *,
        state: FolderProposalState | None = None,
    ) -> list[FolderProposal]:
        async with self._lock:
            rows = [
                proposal
                for proposal in self._proposals.values()
                if proposal.tenant_id == principal.tenant_id
                and proposal.principal_id == principal.principal_id
                and (state is None or proposal.state is state)
            ]
            return sorted(
                rows, key=lambda proposal: (-proposal.created_at.timestamp(), proposal.id.int)
            )

    async def resolve_proposal(
        self,
        proposal_id: UUID,
        principal: Principal,
        *,
        state: FolderProposalState,
        resolved_at: datetime,
        resulting_folder_id: UUID | None = None,
        withdrawal_reason: FolderWithdrawalReason | None = None,
    ) -> FolderProposal:
        async with self._lock:
            proposal = self._owned_proposal(proposal_id, principal)
            if proposal.state is not FolderProposalState.PROPOSED:
                raise ConflictError(
                    f"folder proposal {proposal_id} is already {proposal.state}",
                    reason="proposal_resolved",
                )
            resolved = FolderProposal.model_validate(
                {
                    **proposal.model_dump(),
                    "state": state,
                    "resolved_at": resolved_at,
                    "resulting_folder_id": resulting_folder_id,
                    "withdrawal_reason": withdrawal_reason,
                }
            )
            self._proposals[proposal_id] = resolved
            return resolved


class InMemoryModelSettingsStore:
    """Contract-backed owner model settings (ADR-0119)."""

    def __init__(self) -> None:
        self._versions: dict[tuple[str, str], list[ModelSettings]] = defaultdict(list)
        self._lock = asyncio.Lock()

    async def current(self, principal: Principal) -> ModelSettings | None:
        async with self._lock:
            versions = self._versions.get((principal.tenant_id, principal.principal_id), [])
            return versions[-1] if versions else None

    async def append_version(
        self, settings: ModelSettings, *, expected_version: int
    ) -> ModelSettings:
        async with self._lock:
            versions = self._versions[(settings.tenant_id, settings.principal_id)]
            head = versions[-1].version if versions else 0
            if expected_version != head:
                raise ConflictError(
                    f"model settings expected version {expected_version} but head is {head}"
                )
            if settings.version != head + 1:
                raise ConflictError(
                    f"model settings version {settings.version} does not follow head {head}"
                )
            versions.append(settings)
            return settings


class InMemoryPersonaStore:
    """Contract-backed persona document and nomination store."""

    def __init__(self) -> None:
        self._documents: dict[tuple[str, str], list[PersonaDocument]] = defaultdict(list)
        self._nominations: dict[UUID, PersonaNomination] = {}
        self._lock = asyncio.Lock()

    async def active(self, principal: Principal) -> PersonaDocument | None:
        async with self._lock:
            versions = self._documents.get((principal.tenant_id, principal.principal_id), [])
            return versions[-1] if versions else None

    async def history(self, principal: Principal, *, limit: int = 50) -> list[PersonaDocument]:
        async with self._lock:
            versions = self._documents.get((principal.tenant_id, principal.principal_id), [])
            return list(reversed(versions))[:limit]

    async def append_version(
        self, document: PersonaDocument, *, expected_version: int
    ) -> PersonaDocument:
        async with self._lock:
            versions = self._documents[(document.tenant_id, document.principal_id)]
            head = versions[-1].version if versions else 0
            if expected_version != head:
                raise ConflictError(
                    f"persona expected version {expected_version} but head is {head}"
                )
            if document.version != head + 1:
                raise ConflictError(
                    f"persona version {document.version} does not follow head {head}"
                )
            versions.append(document)
            return document

    async def nominate(self, nomination: PersonaNomination) -> PersonaNomination:
        async with self._lock:
            for existing in self._nominations.values():
                if (
                    existing.tenant_id != nomination.tenant_id
                    or existing.principal_id != nomination.principal_id
                    or existing.belief_id != nomination.belief_id
                ):
                    continue
                if existing.state is PersonaNominationState.NOMINATED:
                    return existing
                if existing.state in (
                    PersonaNominationState.DECLINED,
                    PersonaNominationState.AFFIRMED,
                ):
                    raise ConflictError(
                        f"belief {nomination.belief_id} has a durable {existing.state} nomination"
                    )
            self._nominations[nomination.id] = nomination
            return nomination

    async def get_nomination(self, nomination_id: UUID, principal: Principal) -> PersonaNomination:
        async with self._lock:
            return self._owned_nomination(nomination_id, principal)

    def _owned_nomination(self, nomination_id: UUID, principal: Principal) -> PersonaNomination:
        nomination = self._nominations.get(nomination_id)
        if (
            nomination is None
            or nomination.tenant_id != principal.tenant_id
            or nomination.principal_id != principal.principal_id
        ):
            raise NotFoundError(f"persona nomination {nomination_id} not found")
        return nomination

    async def list_nominations(
        self,
        principal: Principal,
        *,
        state: PersonaNominationState | None = None,
    ) -> list[PersonaNomination]:
        async with self._lock:
            rows = [
                nomination
                for nomination in self._nominations.values()
                if nomination.tenant_id == principal.tenant_id
                and nomination.principal_id == principal.principal_id
                and (state is None or nomination.state is state)
            ]
            return sorted(rows, key=lambda nomination: nomination.nominated_at, reverse=True)

    async def resolve_nomination(
        self,
        nomination_id: UUID,
        principal: Principal,
        *,
        state: PersonaNominationState,
        resolved_at: datetime,
        affirmed_version: int | None = None,
    ) -> PersonaNomination:
        async with self._lock:
            nomination = self._owned_nomination(nomination_id, principal)
            if nomination.state is not PersonaNominationState.NOMINATED:
                raise ConflictError(
                    f"persona nomination {nomination_id} is already {nomination.state}"
                )
            # Validated construction rather than model_copy: the resolution
            # boundary is where an out-of-range affirmed version must die.
            resolved = PersonaNomination.model_validate(
                {
                    **nomination.model_dump(),
                    "state": state,
                    "resolved_at": resolved_at,
                    "affirmed_version": affirmed_version,
                }
            )
            self._nominations[nomination_id] = resolved
            return resolved
