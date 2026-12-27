"""Principal-explicit application service contracts shared by entry points."""

from __future__ import annotations

import builtins
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from agent_core.application.cockpit_installation import WidgetScheduleCreation
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import (
    BrowserActionKind,
    BrowserAuthenticationMode,
    BrowserAuthenticationView,
    BrowserGrantView,
    BrowserProfileView,
)
from agent_core.domain.browser_request_grants import RequestGrantEcho
from agent_core.domain.browser_task_grants import (
    BrowserTaskGrantView,
    BrowserTaskScopePolicy,
    TaskGrantEcho,
)
from agent_core.domain.cockpit import DeviceClass
from agent_core.domain.cockpit_views import (
    CockpitChangeView,
    CockpitDeviceFailure,
    CockpitLayoutView,
    CockpitLayoutWrite,
    CockpitSettingsView,
    CockpitSnapshotView,
    CockpitWidgetDetailView,
)
from agent_core.domain.credentials import SecretValue
from agent_core.domain.derived_memory import DerivedMemoryView
from agent_core.domain.devices import DeviceInvocationStatus, DeviceRegistration
from agent_core.domain.dreaming import DreamingSchedule, DreamingStatus, ForwardDreamingBoundary
from agent_core.domain.dreaming_recovery import LegacyAttributionManifest, LegacyRecoveryResult
from agent_core.domain.email import EmailDraft, EmailDraftEdit, EmailLearningState, EmailOperation
from agent_core.domain.folders import FolderProposalState
from agent_core.domain.mcp import (
    MCPServerAccess,
    MCPServerList,
    MCPServerView,
    MCPSignInStart,
)
from agent_core.domain.memory import (
    BeliefType,
    MemoryReviewOutcome,
    MemoryStatus,
    ReviewReason,
    Sensitivity,
)
from agent_core.domain.model_settings import ModelChoice, ModelSettingsView
from agent_core.domain.notifications import NotificationSyncRequest, NotificationSyncResult
from agent_core.domain.people import (
    PeopleErasure,
    PeopleOperation,
    PeopleRelationshipFilter,
    Person,
)
from agent_core.domain.people_imports import (
    PeopleImportCancel,
    PeopleImportRequest,
    PeopleImportView,
)
from agent_core.domain.people_views import (
    CreatePerson,
    LegacyPeopleLinkResult,
    MergeSuggestionDetail,
    MergeSuggestionPage,
    OwnerKinshipRepairReport,
    PeopleCorrectionRequest,
    PeopleCorrectionResult,
    PeopleCounts,
    PeopleDedupeReport,
    PeopleErasureView,
    PeopleEvidenceView,
    PeopleForgetRequest,
    PeopleIdentityRequest,
    PeoplePage,
    PeopleSectionPage,
    PeopleSectionQuery,
    PersonProfile,
    ResolveMergeSuggestion,
    UpdatePerson,
)
from agent_core.domain.persona import (
    KeepPersonaField,
    PersonaBoundaryList,
    PersonaEntryDraft,
    PersonaNominationState,
    PersonaPreview,
    PersonaTrait,
)
from agent_core.domain.recall_questions import (
    QuestionImportOutcome,
    QuestionRecordOutcome,
    QuestionResult,
    QuestionSplit,
    QuestionStatus,
    RecallQuestion,
    RecallQuestionContent,
    RecallQuestionHistory,
    RecallQuestionList,
    RecallQuestionView,
)
from agent_core.domain.reconsolidation_views import OperationKind, OperationState, OperationView
from agent_core.domain.schedules import (
    ScheduleDefinition,
    ScheduleDefinitionPatch,
    ScheduleOccurrence,
    ScheduleRecord,
    ScheduleState,
)
from agent_core.domain.surfaces import IssuedPairingCode, Pairing
from agent_core.domain.views import (
    ApprovalFilters,
    ApprovalView,
    ArtifactContent,
    ArtifactView,
    CancelResult,
    ContentBlock,
    DeviceIngestResult,
    DeviceInvocationResultView,
    DeviceInvocationView,
    DeviceRegistrationResult,
    DeviceView,
    FolderProposalView,
    FolderView,
    MemoryCountsView,
    MemoryEvidenceView,
    MemoryView,
    NotificationInboxItem,
    Page,
    PersonaNominationView,
    PersonaView,
    RunView,
    SessionMessageView,
    SessionView,
    StreamFrame,
    SubmitResult,
    TestNotificationResult,
    WebsiteOfferView,
)
from agent_core.ports.cockpit import CockpitAsset


class SessionService(Protocol):
    async def create(
        self,
        principal: Principal,
        agent_id: str,
        metadata: dict[str, object],
        browser_profile_id: UUID | None = None,
    ) -> SessionView: ...

    async def get(self, principal: Principal, session_id: UUID) -> SessionView: ...

    async def list(
        self, principal: Principal, limit: int, cursor: str | None
    ) -> Page[SessionView]: ...

    async def messages(
        self,
        principal: Principal,
        session_id: UUID,
        limit: int,
        cursor: str | None,
    ) -> Page[SessionMessageView]: ...

    async def delete(self, principal: Principal, session_id: UUID) -> None: ...

    async def close(self, principal: Principal, session_id: UUID) -> SessionView: ...


class RunService(Protocol):
    async def connect_browser(
        self,
        principal: Principal,
        session_id: UUID,
        profile_id: UUID,
        *,
        offer_id: UUID | None = None,
    ) -> SubmitResult | None: ...

    async def website_offer(
        self, principal: Principal, session_id: UUID
    ) -> WebsiteOfferView | None: ...

    async def submit(
        self,
        principal: Principal,
        session_id: UUID,
        content: list[ContentBlock],
        idempotency_key: str | None,
        trace_id: str | None,
        *,
        browser_profile_id: UUID | None = None,
    ) -> SubmitResult: ...

    async def get(self, principal: Principal, run_id: UUID) -> RunView: ...

    async def cancel(self, principal: Principal, run_id: UUID) -> CancelResult: ...

    async def deliver_input(
        self,
        principal: Principal,
        run_id: UUID,
        content: list[ContentBlock],
        question_id: UUID | None,
    ) -> SubmitResult: ...

    def stream(
        self,
        principal: Principal,
        run_id: UUID,
        after_sequence: int | None,
    ) -> AsyncIterator[StreamFrame]: ...


class BrowserTaskGrantService(Protocol):
    """ADR-0129: read and stop the owner's task grants; there is no create."""

    async def list(
        self,
        principal: Principal,
        *,
        session_id: UUID | None,
        status: Literal["active", "all"],
        limit: int,
        cursor: str | None,
    ) -> Page[BrowserTaskGrantView]: ...

    async def get(self, principal: Principal, grant_id: UUID) -> BrowserTaskGrantView: ...

    async def revoke(self, principal: Principal, grant_id: UUID) -> BrowserTaskGrantView: ...

    async def get_scopes(self, principal: Principal) -> BrowserTaskScopePolicy: ...

    async def update_scopes(
        self, principal: Principal, requested: BrowserTaskScopePolicy
    ) -> BrowserTaskScopePolicy: ...


class ApprovalService(Protocol):
    async def list(
        self,
        principal: Principal,
        filters: ApprovalFilters,
        limit: int,
        cursor: str | None,
    ) -> Page[ApprovalView]: ...

    async def get(self, principal: Principal, approval_id: UUID) -> ApprovalView: ...

    async def resolve(
        self,
        principal: Principal,
        approval_id: UUID,
        decision: ApprovalResolutionType,
        reason: str | None,
        *,
        task_grant: TaskGrantEcho | None = None,
        request_grant: RequestGrantEcho | None = None,
    ) -> ApprovalView: ...


class ArtifactService(Protocol):
    async def get(self, principal: Principal, artifact_id: UUID) -> ArtifactView: ...

    async def open_content(self, principal: Principal, artifact_id: UUID) -> ArtifactContent: ...

    async def upload(
        self,
        principal: Principal,
        session_id: UUID,
        *,
        content: bytes,
        filename: str,
        declared_media_type: str,
        idempotency_key: str | None,
    ) -> tuple[ArtifactView, bool]:
        """Store one chat attachment unclaimed; the flag is whether it replayed (ADR-0120)."""
        ...


class BrowserProfileService(Protocol):
    async def create(
        self,
        principal: Principal,
        allowed_origins: tuple[str, ...],
        idempotency_key: str | None = None,
    ) -> BrowserProfileView: ...

    async def get(self, principal: Principal, profile_id: UUID) -> BrowserProfileView: ...

    async def list(
        self,
        principal: Principal,
        limit: int,
        cursor: str | None,
    ) -> Page[BrowserProfileView]: ...

    async def revoke(self, principal: Principal, profile_id: UUID) -> BrowserProfileView: ...

    async def delete(self, principal: Principal, profile_id: UUID) -> None: ...

    async def begin_authentication(
        self,
        principal: Principal,
        profile_id: UUID,
        *,
        login_url: str,
        mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE,
    ) -> BrowserAuthenticationView: ...

    async def list_authentications(
        self,
        principal: Principal,
        profile_id: UUID,
    ) -> builtins.list[BrowserAuthenticationView]: ...

    async def authentication_status(
        self,
        principal: Principal,
        authentication_id: UUID,
    ) -> BrowserAuthenticationView: ...

    async def cancel_authentication(
        self,
        principal: Principal,
        authentication_id: UUID,
    ) -> BrowserAuthenticationView: ...


class BrowserGrantService(Protocol):
    async def create(
        self,
        principal: Principal,
        *,
        profile_id: UUID,
        allowed_origins: tuple[str, ...],
        action_kinds: tuple[BrowserActionKind, ...],
        element_roles: tuple[str, ...],
        element_names: tuple[str, ...],
        purpose: str | None,
        starts_at: datetime,
        expires_at: datetime,
        idempotency_key: str | None = None,
    ) -> BrowserGrantView: ...

    async def get(self, principal: Principal, grant_id: UUID) -> BrowserGrantView: ...

    async def list(
        self,
        principal: Principal,
        *,
        profile_id: UUID | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[BrowserGrantView]: ...

    async def revoke(self, principal: Principal, grant_id: UUID) -> BrowserGrantView: ...

    async def delete(self, principal: Principal, grant_id: UUID) -> None: ...


class ScheduleService(Protocol):
    async def create(
        self,
        principal: Principal,
        definition: ScheduleDefinition,
        idempotency_key: str,
        *,
        installation: WidgetScheduleCreation | None = None,
    ) -> ScheduleRecord: ...

    async def get(self, principal: Principal, schedule_id: UUID) -> ScheduleRecord: ...

    async def list(
        self,
        principal: Principal,
        limit: int,
        cursor: str | None,
        *,
        states: frozenset[ScheduleState] | None = None,
    ) -> Page[ScheduleRecord]: ...

    async def update(
        self,
        principal: Principal,
        schedule_id: UUID,
        expected_revision: int,
        definition: ScheduleDefinition,
    ) -> ScheduleRecord: ...

    async def patch(
        self,
        principal: Principal,
        schedule_id: UUID,
        expected_revision: int,
        patch: ScheduleDefinitionPatch,
        idempotency_key: str,
    ) -> ScheduleRecord: ...

    async def pause(
        self, principal: Principal, schedule_id: UUID, expected_revision: int
    ) -> ScheduleRecord: ...

    async def resume(
        self, principal: Principal, schedule_id: UUID, expected_revision: int
    ) -> ScheduleRecord: ...

    async def cancel(
        self, principal: Principal, schedule_id: UUID, expected_revision: int
    ) -> ScheduleRecord: ...

    async def list_occurrences(
        self,
        principal: Principal,
        schedule_id: UUID,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[ScheduleOccurrence]: ...


class DeviceService(Protocol):
    async def register(
        self,
        principal: Principal,
        registration: DeviceRegistration,
        idempotency_key: str | None = None,
    ) -> DeviceRegistrationResult: ...

    async def get(self, principal: Principal, device_id: UUID) -> DeviceView: ...

    async def list(
        self, principal: Principal, limit: int, cursor: str | None
    ) -> Page[DeviceView]: ...

    async def revoke(self, principal: Principal, device_id: UUID) -> DeviceView: ...

    async def delete(self, principal: Principal, device_id: UUID) -> None: ...

    async def enqueue_test_notification(
        self,
        principal: Principal,
        device_id: UUID,
        idempotency_key: str,
    ) -> TestNotificationResult: ...

    async def list_pending_invocations(
        self,
        principal: Principal,
        device_id: UUID,
    ) -> builtins.list[DeviceInvocationView]: ...

    async def record_invocation_result(
        self,
        principal: Principal,
        device_id: UUID,
        invocation_id: UUID,
        status: DeviceInvocationStatus,
    ) -> DeviceInvocationResultView: ...


class DeviceIngestService(Protocol):
    async def ingest(
        self,
        principal: Principal,
        device_id: UUID,
        *,
        channel: str,
        sender: str,
        body: str,
        received_at: datetime,
    ) -> DeviceIngestResult: ...


class NotificationService(Protocol):
    async def sync(
        self, principal: Principal, request: NotificationSyncRequest
    ) -> NotificationSyncResult: ...

    async def list(
        self, principal: Principal, limit: int, cursor: str | None
    ) -> Page[NotificationInboxItem]: ...


class SurfaceService(Protocol):
    async def list(self, principal: Principal) -> builtins.list[DeviceView]: ...

    async def get(self, principal: Principal, surface_id: UUID) -> DeviceView: ...

    async def issue_code(
        self,
        principal: Principal,
        surface_id: UUID,
        *,
        granted_scopes: frozenset[str],
        label: str | None,
        idempotency_key: str,
    ) -> IssuedPairingCode: ...

    async def list_pairings(
        self, principal: Principal, surface_id: UUID
    ) -> builtins.list[Pairing]: ...

    async def revoke_pairing(self, principal: Principal, pairing_id: UUID) -> Pairing: ...

    async def delete_pairing(self, principal: Principal, pairing_id: UUID) -> None: ...


class ReconsolidationService(Protocol):
    async def recover_legacy_dreaming(
        self,
        principal: Principal,
        manifest: LegacyAttributionManifest,
        *,
        confirm: bool = False,
    ) -> LegacyRecoveryResult: ...

    async def enable_forward_dreaming(self, principal: Principal) -> ForwardDreamingBoundary: ...

    async def dreaming_status(self, principal: Principal) -> DreamingStatus: ...
    async def pause_dreaming(
        self, principal: Principal, *, paused: bool, expected_revision: int
    ) -> DreamingSchedule: ...
    async def decide(
        self,
        principal: Principal,
        operation_id: UUID,
        *,
        ceiling: Sensitivity,
        expected_revision: int,
        decision: Literal["approved", "rejected"],
        key: str,
    ) -> OperationView: ...

    async def get(
        self, principal: Principal, operation_id: UUID, *, ceiling: Sensitivity
    ) -> OperationView: ...
    async def list(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        kind: OperationKind | None = None,
        state: OperationState | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[OperationView]: ...
    async def undo(
        self,
        principal: Principal,
        operation_id: UUID,
        *,
        ceiling: Sensitivity,
        expected_revision: int,
        key: str,
    ) -> OperationView: ...


class MemoryReadService(Protocol):
    async def list(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        statuses: builtins.list[MemoryStatus] | None,
        belief_types: builtins.list[BeliefType] | None,
        subject: str | None,
        session_id: UUID | None,
        text: str | None,
        limit: int,
        cursor: str | None,
        flagged: bool | None = None,
        include_derived: bool = False,
        review_reason: ReviewReason | None = None,
    ) -> Page[MemoryView | DerivedMemoryView]: ...

    async def get(
        self, principal: Principal, memory_id: UUID, *, ceiling: Sensitivity
    ) -> MemoryView | DerivedMemoryView: ...

    # ADR-0224 parts B and C.
    async def evidence(
        self, principal: Principal, memory_id: UUID, *, ceiling: Sensitivity
    ) -> MemoryEvidenceView: ...

    async def counts(
        self, principal: Principal, *, ceiling: Sensitivity, include_derived: bool = False
    ) -> MemoryCountsView: ...

    # The two write routes of ADR-0117 (review gains `changed` in ADR-0224);
    # every other memory change stays on the CLI.
    async def delete(
        self, principal: Principal, memory_id: UUID, *, ceiling: Sensitivity, key: str
    ) -> None: ...

    async def review(
        self,
        principal: Principal,
        memory_id: UUID,
        outcome: MemoryReviewOutcome,
        *,
        ceiling: Sensitivity,
        key: str,
        replacement_statement: str | None = None,
        expected_updated_at: datetime | None = None,
    ) -> MemoryView | DerivedMemoryView: ...


class PeopleErasureOperations(Protocol):
    """Operator recovery remains available when People capture is disabled."""

    async def export(
        self,
        principal: Principal,
        receipt_id: UUID,
    ) -> tuple[PeopleErasure, list[PeopleErasure]]: ...

    async def reapply(
        self,
        principal: Principal,
        receipt: PeopleErasure,
        parts: list[PeopleErasure],
        *,
        session_id: UUID,
    ) -> PeopleErasureView: ...

    async def get(
        self,
        principal: Principal,
        receipt_id: UUID,
        *,
        ceiling: Sensitivity,
    ) -> PeopleErasureView: ...


class CockpitService(Protocol):
    """The Cockpit board, its stream and the owner's changes (docs/plan/cockpit.md)."""

    async def snapshot(self, principal: Principal) -> CockpitSnapshotView: ...

    def stream(self, principal: Principal, after: int | None) -> AsyncIterator[StreamFrame]: ...

    async def asset(self, principal: Principal, sha256: str) -> CockpitAsset: ...

    async def widget(self, principal: Principal, slug: str) -> CockpitWidgetDetailView: ...

    async def report_failure(
        self, principal: Principal, slug: str, report: CockpitDeviceFailure
    ) -> None: ...

    async def put_settings(
        self, principal: Principal, slug: str, values: dict[str, str | int | float | bool]
    ) -> CockpitSettingsView: ...

    async def put_layout(
        self, principal: Principal, device_class: DeviceClass, request: CockpitLayoutWrite
    ) -> CockpitLayoutView: ...

    async def revert(
        self, principal: Principal, slug: str, revision_id: UUID
    ) -> CockpitChangeView: ...

    async def delete(self, principal: Principal, slug: str) -> CockpitChangeView: ...

    async def restore(self, principal: Principal, slug: str) -> CockpitChangeView: ...


class PeopleService(Protocol):
    async def link_existing(
        self, principal: Principal, *, limit: int = 100, cursor: str | None = None
    ) -> LegacyPeopleLinkResult: ...
    async def link_kinship(
        self, principal: Principal, *, confirm: bool
    ) -> OwnerKinshipRepairReport: ...
    async def list_imports(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[PeopleImportView]: ...

    async def create_import(
        self, principal: Principal, request: PeopleImportRequest, *, key: str, ceiling: Sensitivity
    ) -> PeopleImportView: ...
    async def get_import(
        self, principal: Principal, job_id: UUID, *, ceiling: Sensitivity
    ) -> PeopleImportView: ...
    async def cancel_import(
        self,
        principal: Principal,
        job_id: UUID,
        request: PeopleImportCancel,
        *,
        ceiling: Sensitivity,
        key: str,
    ) -> PeopleImportView: ...

    async def forget(
        self,
        principal: Principal,
        person_id: UUID,
        request: PeopleForgetRequest,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> PeopleErasureView: ...

    async def correct(
        self,
        principal: Principal,
        person_id: UUID,
        request: PeopleCorrectionRequest,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> PeopleCorrectionResult: ...

    async def identity_operation(
        self,
        principal: Principal,
        request: PeopleIdentityRequest,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> PeopleOperation: ...
    async def merge_suggestions(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        limit: int = 50,
        cursor: str | None = None,
    ) -> MergeSuggestionPage: ...
    async def resolve_merge_suggestion(
        self,
        principal: Principal,
        suggestion_id: UUID,
        request: ResolveMergeSuggestion,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> MergeSuggestionDetail: ...
    async def dedupe(self, principal: Principal, *, apply: bool) -> PeopleDedupeReport: ...
    async def operation(
        self, principal: Principal, operation_id: UUID, *, ceiling: Sensitivity
    ) -> PeopleOperation | PeopleErasureView: ...

    async def section(
        self,
        principal: Principal,
        person_id: UUID,
        request: PeopleSectionQuery,
        *,
        ceiling: Sensitivity,
    ) -> PeopleSectionPage: ...
    async def evidence(
        self, principal: Principal, person_id: UUID, reference: UUID, *, ceiling: Sensitivity
    ) -> PeopleEvidenceView: ...

    async def create(
        self, principal: Principal, request: CreatePerson, *, key: str, ceiling: Sensitivity
    ) -> Person: ...
    async def update(
        self,
        principal: Principal,
        person_id: UUID,
        request: UpdatePerson,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> Person: ...
    async def get(
        self, principal: Principal, person_id: UUID, *, ceiling: Sensitivity
    ) -> PersonProfile: ...
    async def list(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        text: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        as_of: datetime | None = None,
        state: str | None = None,
        pinned: bool | None = None,
        sort: str = "id",
        relationship: PeopleRelationshipFilter | None = None,
        states: Sequence[str] | None = None,
        review: bool = False,
        open_threads: bool = False,
    ) -> PeoplePage: ...
    async def counts(self, principal: Principal, *, ceiling: Sensitivity) -> PeopleCounts: ...
    async def present[
        P: (Person, PeoplePage, PersonProfile, MergeSuggestionDetail, MergeSuggestionPage)
    ](
        self,
        principal: Principal,
        result: P,
        *,
        ceiling: Sensitivity,
        as_of: datetime | None = None,
    ) -> P: ...


class ModelSettingsService(Protocol):
    async def get(self, principal: Principal) -> ModelSettingsView: ...

    async def update(
        self,
        principal: Principal,
        *,
        expected_version: int,
        chat: ModelChoice,
        memory: ModelChoice,
    ) -> ModelSettingsView: ...


class MCPServerSettings(Protocol):
    """Owner-added MCP servers from Settings (ADR-0255)."""

    async def list(self, principal: Principal) -> MCPServerList: ...

    async def add(
        self, principal: Principal, server_id: str, url: str, access: MCPServerAccess
    ) -> tuple[MCPServerView, bool]: ...

    async def update_access(
        self, principal: Principal, server_id: str, access: MCPServerAccess
    ) -> MCPServerView: ...

    async def remove(self, principal: Principal, server_id: str) -> None: ...

    async def begin_sign_in(
        self, principal: Principal, server_id: str, *, data_use_confirmed: bool = False
    ) -> MCPSignInStart: ...

    async def sign_out(self, principal: Principal, server_id: str) -> None: ...

    async def complete_sign_in(
        self, state: str | None, code: str | None, error: str | None
    ) -> tuple[str | None, Literal["signed_in", "failed", "expired", "superseded"]]: ...

    async def sweep_sign_ins(self) -> int:
        """Tell the owner of each sign-in that is about to end or has ended (ADR-0384)."""
        ...


class PersonaService(Protocol):
    async def get(self, principal: Principal) -> PersonaView: ...

    async def history(self, principal: Principal, *, limit: int) -> Page[PersonaView]: ...

    async def update(
        self,
        principal: Principal,
        *,
        expected_version: int,
        entries: builtins.list[PersonaEntryDraft],
        voice: str | KeepPersonaField | None = ...,
        traits: Sequence[PersonaTrait] | KeepPersonaField = ...,
    ) -> PersonaView: ...

    # ADR-0226 parts C and D.
    async def preview(
        self, principal: Principal, *, voice: str | None, traits: Sequence[PersonaTrait]
    ) -> PersonaPreview: ...

    async def boundaries(self, principal: Principal) -> PersonaBoundaryList: ...

    async def nominations(
        self,
        principal: Principal,
        *,
        state: PersonaNominationState | None,
    ) -> Page[PersonaNominationView]: ...

    async def affirm(self, principal: Principal, nomination_id: UUID) -> PersonaView: ...

    async def decline(self, principal: Principal, nomination_id: UUID) -> PersonaNominationView: ...


class FolderService(Protocol):
    async def create(self, principal: Principal, *, name: str) -> FolderView: ...

    async def list(self, principal: Principal) -> Page[FolderView]: ...

    async def get(self, principal: Principal, folder_id: UUID) -> FolderView: ...

    async def rename(self, principal: Principal, folder_id: UUID, *, name: str) -> FolderView: ...

    async def delete(self, principal: Principal, folder_id: UUID) -> None: ...

    async def move_session(
        self, principal: Principal, session_id: UUID, *, folder_id: UUID | None
    ) -> SessionView: ...

    async def proposals(
        self, principal: Principal, *, state: FolderProposalState | None
    ) -> Page[FolderProposalView]: ...

    async def accept(
        self, principal: Principal, proposal_id: UUID, *, name: str | None = None
    ) -> FolderProposalView: ...

    async def decline(self, principal: Principal, proposal_id: UUID) -> FolderProposalView: ...


class EmailSubscriptionService(Protocol):
    """The bulk-sender census and its three owner gestures (Milestone 31)."""

    async def browse(
        self,
        principal: Principal,
        *,
        account_id: str | None = None,
        state: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, object]: ...

    async def keep(
        self, principal: Principal, subscription_id: str, expected_revision: int, *, kept: bool
    ) -> dict[str, object]: ...

    async def unsubscribe(
        self,
        principal: Principal,
        targets: list[tuple[str, str, int]],
        *,
        archive_existing: bool,
        idempotency_key: str,
    ) -> EmailOperation: ...

    async def spam(
        self,
        principal: Principal,
        subscription_id: str,
        expected_revision: int,
        *,
        spam: bool,
        idempotency_key: str,
    ) -> EmailOperation: ...

    async def report_thread_spam(
        self,
        principal: Principal,
        thread_id: UUID,
        expected_revision: int,
        *,
        spam: bool,
        idempotency_key: str,
    ) -> EmailOperation: ...

    async def clear_spam_flag(
        self, principal: Principal, thread_id: UUID, *, cleared: bool
    ) -> dict[str, object]: ...


class EmailService(Protocol):
    """Email projections and commands; entry points cannot reach repositories."""

    @property
    def subscriptions(self) -> EmailSubscriptionService: ...

    async def accounts(self, principal: Principal) -> dict[str, object]: ...

    async def threads(
        self,
        principal: Principal,
        *,
        view: Literal[
            "priority", "other", "all", "inbox", "needs_you", "handled", "suspected_spam"
        ] = "priority",
        account_id: str | None = None,
        text: str | None = None,
        cursor: str | None = None,
        limit: int = 5,
    ) -> dict[str, object]: ...

    async def thread(self, principal: Principal, thread_id: UUID) -> dict[str, object]: ...

    async def image(
        self, principal: Principal, thread_id: UUID, message_id: str, index: int
    ) -> bytes:
        """Fetch one retained image by index after authorization and explicit consent."""
        ...

    async def feedback(
        self,
        principal: Principal,
        *,
        thread_id: UUID,
        target: Literal["thread", "person", "topic"],
        judgment: Literal["important", "less_important", "needs_reply", "no_reply_needed"],
        explanation: str | None = None,
        target_value: str | None = None,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]: ...

    async def undo_feedback(self, principal: Principal, feedback_id: UUID) -> dict[str, object]: ...

    async def draft(self, principal: Principal, draft_id: UUID) -> EmailDraft: ...

    async def edit_draft(
        self,
        principal: Principal,
        draft_id: UUID,
        edit: EmailDraftEdit,
        *,
        idempotency_key: str | None = None,
    ) -> EmailDraft: ...

    async def select_reply(
        self,
        principal: Principal,
        thread_id: UUID,
        *,
        kind: Literal["manual", "veetbot"],
        source_revision: int,
        expected_revision: int | None,
        idempotency_key: str | None = None,
    ) -> EmailDraft: ...

    async def draft_revisions(self, principal: Principal, draft_id: UUID) -> dict[str, object]: ...

    async def submit_task(
        self,
        principal: Principal,
        *,
        kind: Literal["refresh", "draft", "send"],
        thread_id: UUID | None = None,
        draft_id: UUID | None = None,
        expected_revision: int | None = None,
        instruction: str | None = None,
        idempotency_key: str | None = None,
    ) -> EmailOperation: ...

    async def operation(self, principal: Principal, operation_id: UUID) -> EmailOperation: ...

    async def save_attachment(
        self,
        principal: Principal,
        thread_id: UUID,
        *,
        message_id: str,
        attachment_index: int,
        filename: str,
        idempotency_key: str,
    ) -> EmailOperation: ...

    async def send(
        self,
        principal: Principal,
        draft_id: UUID,
        *,
        expected_revision: int,
        source_revision: int,
        idempotency_key: str,
    ) -> EmailOperation: ...

    async def undo_send(
        self,
        principal: Principal,
        draft_id: UUID,
        *,
        expected_revision: int,
        run_id: UUID,
    ) -> EmailDraft: ...

    async def archive(
        self,
        principal: Principal,
        thread_id: UUID,
        expected_revision: int,
        *,
        archived: bool,
        idempotency_key: str,
    ) -> EmailOperation: ...

    async def learning(self, principal: Principal) -> EmailLearningState: ...

    async def pause_learning(self, principal: Principal, paused: bool) -> EmailLearningState: ...

    async def reset_learning(
        self, principal: Principal, scope: Literal["preferences", "style", "all"]
    ) -> EmailLearningState: ...

    async def discussion(self, principal: Principal, thread_id: UUID) -> dict[str, object]: ...

    async def dismiss(
        self,
        principal: Principal,
        thread_id: UUID,
        expected_revision: int,
        *,
        dismissed: bool = True,
    ) -> dict[str, object]:
        """Set or clear handled state, rejecting a stale expected thread revision."""
        ...

    async def discard_draft(
        self, principal: Principal, draft_id: UUID, expected_revision: int
    ) -> EmailDraft: ...

    async def exclude_source(
        self, principal: Principal, thread_id: UUID, expected_revision: int
    ) -> dict[str, object]: ...

    async def endorse_style(
        self, principal: Principal, draft_id: UUID, expected_revision: int
    ) -> EmailLearningState: ...


class CallingService(Protocol):
    async def list_calls(
        self, principal: Principal, *, limit: int = 10, cursor: str | None = None
    ) -> dict[str, Any]: ...

    async def get_call(self, principal: Principal, call_id: str) -> dict[str, Any]: ...

    async def stop(self, principal: Principal, call_id: str) -> dict[str, Any]: ...

    async def delete(self, principal: Principal, call_id: str) -> dict[str, Any]: ...


class CallIngressService(Protocol):
    async def receive(self, body: bytes, signature: str, secret: str) -> bool: ...


class IntegrationSecretSettings(Protocol):
    async def list(self, principal: Principal) -> list[dict[str, object]]: ...

    async def put(
        self,
        principal: Principal,
        key_id: UUID,
        *,
        label: str,
        origin: str,
        auth_scheme: Literal["bearer", "x-api-key"],
        value: SecretValue,
        expected_revision: int,
    ) -> dict[str, object]: ...

    async def delete(self, principal: Principal, key_id: UUID, expected_revision: int) -> None: ...


class RecallQuestionService(Protocol):
    """The owner's recall question set (ADR-0339)."""

    async def list_questions(
        self,
        principal: Principal,
        *,
        split: QuestionSplit | None = None,
        status: QuestionStatus | None = None,
    ) -> RecallQuestionList: ...

    async def create(
        self,
        principal: Principal,
        *,
        key: str,
        split: QuestionSplit,
        content: RecallQuestionContent,
    ) -> RecallQuestionView: ...

    async def edit(
        self,
        principal: Principal,
        question_id: UUID,
        *,
        expected_revision: int,
        content: RecallQuestionContent,
    ) -> RecallQuestionView: ...

    async def set_status(
        self,
        principal: Principal,
        question_id: UUID,
        *,
        expected_revision: int,
        status: QuestionStatus,
    ) -> RecallQuestionView: ...

    async def history(self, principal: Principal, question_id: UUID) -> RecallQuestionHistory: ...

    async def stored_questions(
        self, principal: Principal, *, split: QuestionSplit | None = None
    ) -> list[RecallQuestion]: ...

    async def import_questions(
        self,
        principal: Principal,
        *,
        split: QuestionSplit,
        items: Sequence[tuple[str, RecallQuestionContent]],
    ) -> QuestionImportOutcome: ...

    async def record_results(
        self, principal: Principal, results: Mapping[str, QuestionResult]
    ) -> QuestionRecordOutcome: ...
