"""Repository and run-scoped identity ports used by Milestone 1."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.approvals import (
    ApprovalCursor,
    ApprovalRequest,
    ApprovalResolutionOutcome,
    ApprovalResolutionType,
)
from agent_core.domain.evaluations import EvalCriterionScore, EvalScenarioRun, SavedEvalScenario
from agent_core.domain.messages import (
    ModelAttempt,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ProviderPin,
    ResolvedModel,
    StopReason,
)
from agent_core.domain.pending_inputs import PendingRunInput
from agent_core.domain.people import PeopleCopyCleanup
from agent_core.domain.persistence import (
    IdempotencyRecord,
    ModelCallRecord,
    ModelErrorKind,
    SessionHistory,
    TrajectoryProjection,
    UsageRollup,
    WorkerLease,
)
from agent_core.domain.policies import PolicyProfileRecord
from agent_core.domain.runs import (
    BudgetScope,
    Run,
    RunCheckpoint,
    RunKind,
    RunLimits,
    RunStatus,
    RunUsage,
    Step,
)
from agent_core.domain.sessions import Session, SessionCursor, TitleRequest
from agent_core.domain.tools import ToolInvocation, ToolInvocationStatus
from agent_core.domain.trajectory import ArtifactRef, ExportConsent, TrajectoryExport


class AgentRepository(Protocol):
    async def put(self, agent: AgentSpec) -> None: ...

    async def get_version(self, agent_id: UUID, agent_version: str) -> AgentSpec: ...

    async def latest_version(self, agent_id: UUID) -> AgentSpec: ...


class SessionRepository(Protocol):
    def admission(
        self, session_id: UUID, principal: Principal
    ) -> AbstractAsyncContextManager[Session]:
        """Serialize message admission and website selection for one owned session."""
        ...

    async def bind_browser_profile(
        self, session_id: UUID, principal: Principal, profile_id: UUID
    ) -> Session: ...

    async def create(self, session: Session) -> None: ...

    async def get(self, session_id: UUID, principal: Principal) -> Session: ...

    async def set_title_if_missing(
        self, session_id: UUID, principal: Principal, title: str
    ) -> Session: ...

    async def request_title(
        self, session_id: UUID, principal: Principal, requested_at: datetime
    ) -> bool:
        """Mark a regenerable title for the title pass; False when not eligible."""
        ...

    async def pending_title_requests(
        self, principal: Principal, *, limit: int
    ) -> list[TitleRequest]: ...

    async def write_generated_title(
        self, session_id: UUID, principal: Principal, *, expected_title: str, title: str
    ) -> bool:
        """Replace a regenerable title still equal to `expected_title`."""
        ...

    async def clear_title_request(
        self, session_id: UUID, principal: Principal, *, requested_at: datetime
    ) -> bool:
        """Clear the request only if no later reply moved it."""
        ...

    async def list(
        self,
        principal: Principal,
        *,
        limit: int,
        cursor: SessionCursor | None = None,
        exclude_operational: bool = False,
    ) -> list[Session]: ...

    async def close(
        self, session_id: UUID, principal: Principal, closed_at: datetime
    ) -> tuple[Session, bool]: ...


class RunRepository(Protocol):
    async def waiting_for_user(
        self, principal: Principal, *, limit: int, after_id: UUID | None = None
    ) -> list[Run]:
        """Bounded ascending-ID scan of one owner's suspended runs."""
        ...

    async def create(self, run: Run) -> None: ...

    async def get(self, run_id: UUID, principal: Principal) -> Run: ...

    async def active_for_session(self, session_id: UUID, principal: Principal) -> Run | None: ...

    async def has_higher_priority_work(self, principal: Principal, priority: int) -> bool: ...

    async def latest_for_session(self, session_id: UUID, principal: Principal) -> Run | None: ...

    async def latest_for_sessions(
        self, session_ids: list[UUID], principal: Principal
    ) -> dict[UUID, Run]: ...

    async def child_for_parent(
        self, parent_run_id: UUID, kind: RunKind, principal: Principal
    ) -> Run | None: ...

    async def request_cancellation(self, run_id: UUID, expected_status: RunStatus) -> Run: ...

    async def transition(
        self,
        run_id: UUID,
        expected_status: RunStatus,
        new_status: RunStatus,
        *,
        failure: object | None = None,
        final_message: str | None = None,
        lease: WorkerLease | None = None,
    ) -> Run: ...

    async def update_counters(self, run: Run, *, lease: WorkerLease | None = None) -> None: ...

    async def set_seed_event_sequence(
        self, run_id: UUID, sequence: int, *, scheduled_for: datetime | None = None
    ) -> None: ...

    async def set_waiting_limits(self, run_id: UUID, limits: RunLimits) -> Run:
        """ADR-0251: a run waiting for its owner takes a connected chat's limits."""
        ...

    async def set_provider_pin(self, run_id: UUID, pin: ProviderPin) -> None: ...


class ToolInvocationRepository(Protocol):
    async def create(
        self, invocation: ToolInvocation, *, lease: WorkerLease | None = None
    ) -> ToolInvocation: ...

    async def find_by_idempotency_key(
        self, run_id: UUID, idempotency_key: str
    ) -> ToolInvocation | None: ...

    async def has_succeeded(self, run_id: UUID, tool_name: str, principal: Principal) -> bool: ...

    async def has_uncertain_non_idempotent(
        self,
        run_id: UUID,
        *,
        tool_name: str,
        normalized_arguments_hash: str,
        principal: Principal,
    ) -> bool: ...

    async def transition(
        self,
        invocation_id: UUID,
        expected_status: ToolInvocationStatus,
        invocation: ToolInvocation,
        *,
        lease: WorkerLease | None = None,
    ) -> ToolInvocation: ...

    async def list_for_run(
        self, run_id: UUID, principal: Principal, *, tool_name: str | None = None
    ) -> list[ToolInvocation]: ...


class ApprovalRepository(Protocol):
    async def create(self, request: ApprovalRequest) -> ApprovalRequest: ...

    async def discard_pending(self, approval_id: UUID) -> None: ...

    async def get(self, approval_id: UUID, principal: Principal) -> ApprovalRequest: ...

    def lock_for_suspension(
        self, approval_id: UUID, principal: Principal
    ) -> AbstractAsyncContextManager[ApprovalRequest]: ...

    async def get_by_action(self, action_id: UUID) -> ApprovalRequest | None: ...

    async def record_revalidation(
        self, action_id: UUID, policy_version: str
    ) -> ApprovalRequest: ...

    async def list_pending(
        self,
        principal: Principal,
        run_id: UUID | None = None,
        session_id: UUID | None = None,
        limit: int = 50,
        cursor: ApprovalCursor | None = None,
    ) -> list[ApprovalRequest]: ...

    async def resolve(
        self,
        approval_id: UUID,
        principal: Principal,
        resolution: ApprovalResolutionType,
        reason: str | None,
        *,
        task_grant_id: UUID | None = None,
    ) -> ApprovalResolutionOutcome: ...

    async def expire_due(
        self, now: datetime, limit: int, *, tenant_id: str
    ) -> list[ApprovalRequest]: ...

    async def cancel_for_run(self, run_id: UUID) -> int: ...


class PolicyProfileRepository(Protocol):
    async def record(self, profile: PolicyProfileRecord) -> PolicyProfileRecord: ...

    async def get(self, policy_version: str) -> PolicyProfileRecord | None: ...


class PrincipalResolver(Protocol):
    async def for_run(self, run: Run) -> Principal: ...


class BudgetLedger(Protocol):
    def check(self, run: Run, scope: BudgetScope) -> None: ...

    async def record_model_usage(
        self,
        run: Run,
        usage: ModelUsage,
        *,
        step: Step,
        attempt: ModelAttempt | None = None,
        request: ModelRequest | None = None,
        resolved_model: ResolvedModel | None = None,
        model_turn: ModelTurn | None = None,
        registry_version: str | None = None,
        stop_reason: StopReason | None = None,
        error_kind: ModelErrorKind | None = None,
    ) -> None: ...

    async def record_tool_usage(self, run: Run, count: int, *, step: Step) -> None: ...

    async def refund_orchestration_turn(self, run: Run, *, step: Step) -> None: ...

    async def settle_bridged_calls(self, run: Run, *, step: Step) -> int: ...


class CheckpointRepository(Protocol):
    async def write(
        self,
        run_id: UUID,
        checkpoint: RunCheckpoint,
        *,
        full: bool,
        lease: WorkerLease | None = None,
    ) -> int: ...

    async def latest(self, run_id: UUID) -> RunCheckpoint | None: ...

    async def prune(self, run_id: UUID, *, terminal: bool) -> int: ...

    async def delete_nonterminal(self, run_id: UUID) -> int: ...


class IdempotencyRepository(Protocol):
    async def get(
        self, key: str, tenant_id: str, principal_id: str
    ) -> IdempotencyRecord | None: ...

    async def create(self, record: IdempotencyRecord) -> IdempotencyRecord: ...


class RunPendingInputRepository(Protocol):
    """Follow-ups a working run has not read yet, in arrival order (ADR-0324)."""

    async def add(self, pending: PendingRunInput) -> PendingRunInput: ...

    async def get(self, input_id: UUID, principal: Principal) -> PendingRunInput | None: ...

    async def list_for_run(self, run_id: UUID, principal: Principal) -> list[PendingRunInput]: ...

    async def delete(self, input_id: UUID, principal: Principal) -> bool: ...


class UsageRepository(Protocol):
    async def record_attempt(self, call: ModelCallRecord) -> None: ...

    async def run_usage(self, run_id: UUID) -> RunUsage: ...

    async def tenant_usage(
        self, tenant_id: str, *, since: datetime, until: datetime
    ) -> UsageRollup: ...


class CapabilityEvaluationRepository(Protocol):
    """Persist capability repeats without duplicating their ordinary run logs."""

    async def replace(
        self,
        run: EvalScenarioRun,
        criteria: Sequence[EvalCriterionScore],
    ) -> SavedEvalScenario: ...

    async def get_by_key(
        self,
        scenario_id: str,
        build_ref: str,
        judge_version: str,
        repeat_index: int,
    ) -> SavedEvalScenario | None: ...

    async def list_for_build(
        self,
        suite: str,
        build_ref: str,
        judge_version: str,
    ) -> list[SavedEvalScenario]: ...

    async def cost_since(self, since: datetime) -> Decimal: ...


class SessionHistoryRepository(Protocol):
    async def catch_up(self, session_id: UUID) -> SessionHistory: ...

    async def rebuild(self, session_id: UUID) -> SessionHistory: ...

    async def read(
        self, session_id: UUID, through_sequence: int | None = None
    ) -> SessionHistory: ...


class TrajectoryProjectionRepository(Protocol):
    async def catch_up(self, run_id: UUID) -> TrajectoryProjection | None: ...

    async def rebuild(self, run_id: UUID) -> TrajectoryProjection | None: ...

    async def read(self, run_id: UUID) -> TrajectoryProjection | None: ...


class ExportConsentRepository(Protocol):
    async def get(self, tenant_id: str, principal_id: str) -> ExportConsent | None: ...

    async def get_for_update(self, tenant_id: str, principal_id: str) -> ExportConsent | None: ...

    async def grant(self, consent: ExportConsent) -> ExportConsent: ...

    async def withdraw(
        self, tenant_id: str, principal_id: str, withdrawn_at: datetime
    ) -> ExportConsent: ...


class TrajectoryExportRepository(Protocol):
    async def get_for_run(self, run_id: UUID) -> TrajectoryExport | None: ...

    async def create(self, export: TrajectoryExport) -> TrajectoryExport: ...

    async def get_artifact(self, artifact_id: UUID, principal: Principal) -> ArtifactRef: ...

    async def expire_for_principal(
        self, tenant_id: str, principal_id: str, expired_at: datetime
    ) -> int: ...

    async def list_expired(self, now: datetime, *, limit: int) -> list[ArtifactRef]: ...

    async def delete_expired(self, artifact_id: UUID, *, now: datetime) -> bool: ...


class ArtifactRepository(Protocol):
    async def create(self, artifact: ArtifactRef) -> ArtifactRef: ...

    async def exists(self, artifact_id: UUID) -> bool: ...

    async def get(self, artifact_id: UUID, principal: Principal) -> ArtifactRef: ...

    async def list_for_run(self, run_id: UUID, principal: Principal) -> list[ArtifactRef]: ...

    async def list_generated(
        self, session_id: UUID, principal: Principal, *, offset: int, limit: int
    ) -> list[ArtifactRef]: ...

    async def retain_for_knowledge(
        self,
        artifact_id: UUID,
        principal: Principal,
        *,
        now: datetime | None = None,
        unchanged_from: ArtifactRef | None = None,
    ) -> ArtifactRef:
        """Keep a source for its document; with `now`, an expired one is not found.

        With `unchanged_from`, one whose expiry has changed since that read is not
        found either, so an erasure during an intake cannot be undone (ADR-0296).
        """
        ...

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
        """Bind live staging files to their draft session without knowledge admission."""
        ...

    async def retain_for_reply(
        self, artifact_ids: Sequence[UUID], principal: Principal, *, run_id: UUID
    ) -> list[ArtifactRef]:
        """Keep a run's exported files for the life of the conversation (ADR-0122).

        Only the owner's `sandbox_export` and `model_output` artifacts of that run
        qualify; any other id is `NotFoundError`. A People-erased run is fenced.
        """
        ...

    async def expire(
        self, artifact_id: UUID, principal: Principal, expired_at: datetime
    ) -> ArtifactRef: ...

    async def list_expired(self, now: datetime, *, limit: int) -> list[ArtifactRef]: ...

    async def delete_expired(self, artifact_id: UUID, *, now: datetime) -> bool: ...

    async def claim_upload(
        self,
        artifact_id: UUID,
        principal: Principal,
        *,
        session_id: UUID,
        run_id: UUID,
        auto_ingest: bool,
    ) -> ArtifactRef:
        """Bind an upload to the run of the message that sent it (ADR-0120).

        The first claim sets the run and removes the expiry; a later claim of
        the same upload changes nothing but may still mark it for ingestion.
        """
        ...

    async def pending_auto_ingest(
        self, principal: Principal, *, now: datetime, limit: int
    ) -> list[ArtifactRef]:
        """The owner's chat uploads awaiting ingestion whose backoff has elapsed.

        Oldest first, at most `limit`; an upload still in backoff is neither
        listed nor counted against the limit, and an artifact of any other
        origin is never listed (ADR-0284).
        """
        ...

    async def record_auto_ingest(
        self,
        artifact_id: UUID,
        principal: Principal,
        *,
        state: str,
        reason: str | None,
        attempts: int,
        not_before: str | None = None,
    ) -> ArtifactRef: ...


class MaintenanceRepository(Protocol):
    async def live_run_leases(self) -> frozenset[tuple[UUID, int]]: ...

    async def is_live_run_lease(self, run_id: UUID, lease_epoch: int) -> bool: ...

    async def projection_sessions(self, limit: int) -> list[UUID]: ...

    async def trajectory_runs(self, limit: int) -> list[UUID]: ...

    async def checkpoint_runs(self, limit: int) -> list[tuple[UUID, bool]]: ...

    async def pending_memory_sessions(
        self,
        principal: Principal,
        *,
        idle_before: datetime,
        ready_at: datetime,
        limit: int,
    ) -> list[UUID]: ...

    async def acquire_memory_session(self, principal: Principal, session_id: UUID) -> bool: ...

    async def release_memory_session(self, principal: Principal, session_id: UUID) -> None: ...


type PreparedCallErasure = Callable[[], Awaitable[dict[str, int]]]


class SessionDeletionRepository(Protocol):
    async def deleted_at(self, principal: Principal, session_id: UUID) -> datetime | None: ...

    async def erase_people_copies(
        self,
        principal: Principal,
        record_ids: list[UUID],
        erased_at: datetime,
        *,
        run_ids: Sequence[UUID] = (),
        purge_generated: bool = True,
    ) -> PeopleCopyCleanup: ...

    async def prepare_call_source_erasure(
        self, principal: Principal, call_id: str, erased_at: datetime
    ) -> PreparedCallErasure:
        """Fence owner session admission before acquiring the call lock in this transaction."""
        ...

    async def erase_call_source(
        self, principal: Principal, call_id: str, erased_at: datetime
    ) -> dict[str, int]: ...

    async def erase_email_source(
        self,
        principal: Principal,
        account_id: str,
        thread_id: str,
        message_ids: frozenset[str],
        erased_at: datetime,
    ) -> dict[str, int]: ...

    async def delete(
        self, session_id: UUID, principal: Principal, deleted_at: datetime
    ) -> bool: ...

    async def pending_artifacts(
        self,
        session_id: UUID,
        principal: Principal,
        *,
        limit: int,
    ) -> list[ArtifactRef]: ...

    async def acknowledge_artifact(
        self, session_id: UUID, artifact_id: UUID, principal: Principal
    ) -> None: ...

    async def pending_sessions(self, principal: Principal, *, limit: int) -> list[UUID]: ...
