"""FastAPI route table over principal-explicit application services."""

import asyncio
import logging
import unicodedata
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, cast
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from agent_core.api.attachments import attachments_router
from agent_core.api.auth import Authenticator
from agent_core.api.boundary import MalformedRequestError
from agent_core.api.browser_task_grants import browser_task_grants_router
from agent_core.api.calls import call_router
from agent_core.api.cockpit import cockpit_router
from agent_core.api.dreaming import dreaming_router
from agent_core.api.email import email_router
from agent_core.api.email_subscriptions import email_subscriptions_router
from agent_core.api.errors import API_ERROR_STATUS, details_for, mapping_for
from agent_core.api.integration_secrets import integration_secrets_router
from agent_core.api.mcp_servers import mcp_servers_router
from agent_core.api.middleware import (
    PayloadTooLargeError,
    RequestBoundaryMiddleware,
    body_limit_message,
)
from agent_core.api.model_settings import model_settings_router
from agent_core.api.people import people_router
from agent_core.api.recall_questions import recall_questions_router
from agent_core.api.reconsolidation import reconsolidation_router
from agent_core.api.sse import EventStreamResponse, encode_sse, heartbeat
from agent_core.application.errors import (
    BrowserLoginURLValidationError,
    EmailFeedbackTargetError,
    MemoryCursorError,
    SessionMessageCursorError,
    SessionMetadataValidationError,
)
from agent_core.application.services import (
    ApprovalService,
    ArtifactService,
    BrowserGrantService,
    BrowserProfileService,
    CallingService,
    CockpitService,
    DeviceIngestService,
    DeviceService,
    EmailService,
    FolderService,
    MCPServerSettings,
    MemoryReadService,
    ModelSettingsService,
    NotificationService,
    PeopleService,
    PersonaService,
    RecallQuestionService,
    ReconsolidationService,
    RunService,
    ScheduleService,
    SessionService,
    SurfaceService,
)
from agent_core.config import Settings
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import (
    BrowserActionKind,
    BrowserAuthenticationMode,
    BrowserAuthenticationView,
    BrowserGrantView,
    BrowserProfileView,
    normalize_browser_origin,
)
from agent_core.domain.browser_request_grants import RequestGrantEcho
from agent_core.domain.browser_task_grants import TaskGrantEcho
from agent_core.domain.derived_memory import DerivedMemoryView
from agent_core.domain.devices import (
    MAX_FOLDER_CAPABILITIES,
    DeviceInvocationStatus,
    DeviceKind,
    DeviceRegistration,
    PushEnvironment,
    PushProvider,
    device_capability_issue,
    device_routing_issue,
)
from agent_core.domain.errors import AgentCoreError, DeviceValidationError, ScheduleValidationError
from agent_core.domain.failures import log_failure
from agent_core.domain.folders import FolderProposalState
from agent_core.domain.memory import (
    BeliefType,
    MemoryReviewOutcome,
    MemoryStatus,
    ReviewReason,
    Sensitivity,
)
from agent_core.domain.notifications import (
    NotificationKind,
    NotificationSyncRequest,
    NotificationSyncResult,
)
from agent_core.domain.persona import (
    KEEP_PERSONA_FIELD,
    PERSONA_MAX_ENTRIES,
    PERSONA_MAX_TRAITS,
    PERSONA_VOICE_MAX_CHARS,
    PersonaBoundaryList,
    PersonaEntryDraft,
    PersonaNominationState,
    PersonaPreview,
    PersonaTrait,
)
from agent_core.domain.schedules import (
    ScheduleDefinition,
    ScheduleDraft,
    ScheduleOccurrence,
    ScheduleRecord,
    ScheduleState,
)
from agent_core.domain.views import (
    ApprovalFilters,
    ApprovalView,
    ArtifactView,
    ContentBlock,
    DeviceIngestResult,
    DeviceInvocationList,
    DeviceInvocationResultView,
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
    SurfacePairingView,
    TestNotificationResult,
)
from agent_core.ports.determinism import Clock

logger = logging.getLogger(__name__)
IDEMPOTENCY_KEY_MAX_LENGTH = 255
APPROVAL_REASON_MAX_LENGTH = 4096
# What a principal-scoped body carrying user content tells caches to do with it.
PRIVATE_NO_STORE = "private, no-store"


def _content_disposition(filename: str) -> str:
    safe_name = "".join(
        "_" if character in '/\\"' or unicodedata.category(character) == "Cc" else character
        for character in filename
    ).strip()
    safe_name = safe_name or "artifact"
    fallback = unicodedata.normalize("NFKD", safe_name).encode("ascii", "ignore").decode()
    fallback = "".join(
        "_" if character in '/\\"' or unicodedata.category(character) == "Cc" else character
        for character in fallback
    ).strip()
    fallback = fallback or "artifact"
    encoded = quote(safe_name, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _matches_etag(header: str | None, sha256: str) -> bool:
    if header is None:
        return False
    for raw in header.split(","):
        candidate = raw.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == "*" or candidate.strip('"') == sha256:
            return True
    return False


class ApplicationServices(Protocol):
    @property
    def sessions(self) -> SessionService: ...

    @property
    def runs(self) -> RunService: ...

    @property
    def approvals(self) -> ApprovalService: ...

    @property
    def artifacts(self) -> ArtifactService: ...

    @property
    def browser_profiles(self) -> BrowserProfileService: ...

    @property
    def browser_grants(self) -> BrowserGrantService: ...

    @property
    def schedules(self) -> ScheduleService: ...

    @property
    def devices(self) -> DeviceService: ...

    @property
    def device_ingest(self) -> DeviceIngestService: ...

    @property
    def notifications(self) -> NotificationService: ...

    @property
    def surfaces(self) -> SurfaceService: ...

    @property
    def memory(self) -> MemoryReadService: ...

    @property
    def reconsolidation(self) -> ReconsolidationService | None: ...

    @property
    def persona(self) -> PersonaService: ...

    @property
    def model_settings(self) -> ModelSettingsService | None: ...

    @property
    def recall_questions(self) -> RecallQuestionService | None: ...

    @property
    def folders(self) -> FolderService: ...

    @property
    def email(self) -> EmailService: ...

    @property
    def calls(self) -> CallingService | None: ...

    @property
    def people(self) -> PeopleService | None: ...

    @property
    def cockpit(self) -> CockpitService | None: ...

    @property
    def mcp_servers(self) -> MCPServerSettings | None: ...


class UpdatePersonaEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=500)
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    source_belief_id: UUID | None = None
    # ADR-0226 part B: a switched-off entry is kept but not rendered.
    enabled: bool = True


class UpdatePersonaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0)
    entries: list[UpdatePersonaEntryRequest] = Field(max_length=PERSONA_MAX_ENTRIES)
    # ADR-0226 part A. Omitted keeps the current value; null clears the voice.
    voice: str | None = Field(default=None, max_length=PERSONA_VOICE_MAX_CHARS)
    traits: list[PersonaTrait] = Field(default_factory=list, max_length=PERSONA_MAX_TRAITS)


class PersonaPreviewRequest(BaseModel):
    """The unsaved voice and traits a sample reply is generated for (ADR-0226 part C)."""

    model_config = ConfigDict(extra="forbid")

    voice: str | None = Field(default=None, max_length=PERSONA_VOICE_MAX_CHARS)
    traits: list[PersonaTrait] = Field(default_factory=list, max_length=PERSONA_MAX_TRAITS)


class FolderNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256)


class SetSessionFolderRequest(BaseModel):
    """`folder_id` is required so a client cannot unfile by omitting it."""

    model_config = ConfigDict(extra="forbid")

    folder_id: UUID | None


class AcceptFolderProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256)


class MemoryReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: MemoryReviewOutcome
    # ADR-0224: `changed` carries the owner's wording; no other outcome may.
    # Length and content are checked after trimming by the service, so a
    # refusal never echoes the submitted text.
    replacement_statement: str | None = Field(default=None, max_length=4000)
    expected_updated_at: datetime | None = None

    @model_validator(mode="after")
    def _replacement_only_when_changed(self) -> "MemoryReviewRequest":
        changed = self.outcome is MemoryReviewOutcome.CHANGED
        if changed != (self.replacement_statement is not None):
            raise ValueError("replacement_statement belongs to the changed outcome only")
        return self


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1)
    metadata: dict[str, object] = Field(default_factory=dict)
    browser_profile_id: UUID | None = None


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: list[ContentBlock] = Field(min_length=1)


class ConnectBrowserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    browser_profile_id: UUID
    # ADR-0251: accepting an open offer also continues the owner's request.
    offer_id: UUID | None = None


class OwnerMessageRequest(MessageRequest):
    browser_profile_id: UUID | None = None


class InputRequest(MessageRequest):
    question_id: UUID | None = None


class ResolveApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: ApprovalResolutionType
    reason: str | None = Field(default=None, max_length=APPROVAL_REASON_MAX_LENGTH)
    # ADR-0129: the offer's origin and prefix, repeated exactly when the owner
    # allows the action for the task.
    task_grant: TaskGrantEcho | None = None
    # ADR-0302: the offer's profile, repeated exactly when the owner allows
    # the rest of the request.
    request_grant: RequestGrantEcho | None = None

    @model_validator(mode="after")
    def _task_grant_only_with_approve_for_task(self) -> "ResolveApprovalRequest":
        if (self.task_grant is not None) != (
            self.decision is ApprovalResolutionType.APPROVE_FOR_TASK
        ):
            raise ValueError("task_grant is required exactly with approve_for_task")
        if (self.request_grant is not None) != (
            self.decision is ApprovalResolutionType.APPROVE_FOR_REQUEST
        ):
            raise ValueError("request_grant is required exactly with approve_for_request")
        return self


class CreateBrowserProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_origins: tuple[str, ...] = Field(min_length=1, max_length=64)

    @field_validator("allowed_origins")
    @classmethod
    def _normalize_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(normalize_browser_origin(origin) for origin in value)
        if len(set(normalized)) != len(normalized):
            raise ValueError("browser origins must be unique")
        return normalized


class BeginBrowserAuthenticationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_url: str = Field(min_length=1, max_length=4096)
    # ADR-0128: "device" hands a session from the owner's own client to the
    # isolated service; "remote" (the default) drives its headed browser.
    mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE


class CreateBrowserGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: UUID
    allowed_origins: tuple[str, ...] = Field(min_length=1, max_length=64)
    action_kinds: tuple[BrowserActionKind, ...] = Field(min_length=1, max_length=6)
    element_roles: tuple[str, ...] = Field(default=(), max_length=64)
    element_names: tuple[str, ...] = Field(default=(), max_length=64)
    purpose: str | None = Field(default=None, min_length=1, max_length=255)
    starts_at: datetime
    expires_at: datetime

    @field_validator("allowed_origins")
    @classmethod
    def _normalize_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(normalize_browser_origin(origin) for origin in value)
        if len(set(normalized)) != len(normalized):
            raise ValueError("browser origins must be unique")
        return normalized

    @model_validator(mode="after")
    def _ordered_window(self) -> "CreateBrowserGrantRequest":
        if self.expires_at <= self.starts_at:
            raise ValueError("expires_at must be after starts_at")
        return self


class UpdateScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    definition: ScheduleDefinition


class CreateScheduleDraftRequest(BaseModel):
    """The owner's plain-words description and their device's time zone."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)
    timezone: str = Field(min_length=1, max_length=64)
    # ADR-0342 decision 13: this client shows the script approval before saving.
    offer_script_approval: bool = False


class ScheduleRunNowService(Protocol):
    async def materialize_manual(
        self,
        principal: Principal,
        schedule_id: UUID,
        *,
        expected_revision: int,
        request_key: str,
    ) -> tuple[ScheduleOccurrence, bool]: ...


class ScheduleDraftService(Protocol):
    async def draft(
        self,
        principal: Principal,
        *,
        text: str,
        timezone: str,
        offer_script_approval: bool = False,
    ) -> ScheduleDraft: ...


class ScheduleScriptOfferService(Protocol):
    async def offered(self, principal: Principal, record: ScheduleRecord) -> ScheduleRecord: ...


class ExpectedScheduleRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)


class CreatePairingCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    granted_scopes: frozenset[str] = Field(min_length=1)
    label: str | None = Field(default=None, min_length=1, max_length=255)


class DeviceRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_device_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    kind: str = Field(min_length=1, max_length=32)
    platform: str = Field(min_length=1, max_length=64)
    app_bundle_id: str | None = Field(default=None, min_length=1, max_length=255)
    push_provider: str | None = Field(default=None, min_length=1, max_length=32)
    push_token: str | None = Field(default=None, min_length=1, max_length=8192)
    push_environment: str | None = Field(default=None, min_length=1, max_length=32)
    muted_kinds: tuple[str, ...] = Field(default=(), max_length=len(NotificationKind))
    capabilities: tuple[str, ...] = Field(default=(), max_length=MAX_FOLDER_CAPABILITIES)

    @field_validator("capabilities")
    @classmethod
    def unique_capabilities(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values):
            raise ValueError("Device capabilities must be unique.")
        return values

    def registration(self) -> DeviceRegistration:
        kind = _required_device_enum(DeviceKind, self.kind, "device.kind_unknown")
        provider = _optional_device_enum(
            PushProvider,
            self.push_provider,
            "device.push_provider_unknown",
        )
        environment = _optional_device_enum(
            PushEnvironment,
            self.push_environment,
            "device.push_environment_unknown",
        )
        muted = frozenset(
            _required_device_enum(NotificationKind, value, "device.muted_kind_unknown")
            for value in self.muted_kinds
        )
        if len(muted) != len(self.muted_kinds):
            raise DeviceValidationError(
                "device.muted_kind_duplicate",
                "muted notification kinds must be unique",
            )
        capabilities = frozenset(self.capabilities)
        if len(capabilities) != len(self.capabilities):
            raise DeviceValidationError(
                "device.capability_duplicate",
                "device capabilities must be unique",
            )
        issue = device_routing_issue(
            kind=kind,
            provider=provider,
            token_present=self.push_token is not None,
            environment=environment,
            app_bundle_id_present=self.app_bundle_id is not None,
        ) or device_capability_issue(kind=kind, capabilities=capabilities, platform=self.platform)
        if issue is not None:
            raise DeviceValidationError(issue.reason_code, issue.message)
        return DeviceRegistration(
            client_device_id=self.client_device_id,
            name=self.name,
            kind=kind,
            platform=self.platform,
            app_bundle_id=self.app_bundle_id,
            push_provider=provider,
            push_token=None if self.push_token is None else SecretStr(self.push_token),
            push_environment=environment,
            muted_kinds=muted,
            capabilities=capabilities,
        )


class DeviceInvocationResultRequest(BaseModel):
    """The single terminal outcome a device may post for one invocation.

    Four tokens, not three: a client that watched its own deadline pass reports
    `expired` rather than inventing a failure the owner never saw.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["sent", "cancelled", "failed", "expired"]
    output: str | None = None

    def terminal_status(self) -> DeviceInvocationStatus:
        return DeviceInvocationStatus(self.status)


class DeviceMessageRequest(BaseModel):
    """One message captured on the owner's device, as the client posts it."""

    model_config = ConfigDict(extra="forbid")

    channel: str = Field(min_length=1, max_length=64)
    sender: str = Field(min_length=1, max_length=64)
    body: str = Field(min_length=1, max_length=4000)
    received_at: datetime

    @field_validator("received_at")
    @classmethod
    def received_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("received_at must carry a UTC offset")
        return value


def _required_device_enum[T: StrEnum](enum_type: type[T], value: str, reason: str) -> T:
    try:
        return enum_type(value)
    except ValueError as exc:
        raise DeviceValidationError(reason, f"unsupported device value: {value}") from exc


def _optional_device_enum[T: StrEnum](
    enum_type: type[T], value: str | None, reason: str
) -> T | None:
    if value is None:
        return None
    return _required_device_enum(enum_type, value, reason)


class ScheduleListItem(BaseModel):
    id: UUID
    state: ScheduleState
    pause_reason: str | None
    current_revision: int
    next_fire_at: object | None
    title: str
    instruction_preview: str
    cadence: dict[str, object]
    created_at: object
    updated_at: object


def _schedule_summary(record: ScheduleRecord) -> ScheduleListItem:
    instruction = record.revision.instruction
    preview = instruction if len(instruction) <= 200 else f"{instruction[:199]}…"
    return ScheduleListItem(
        id=record.schedule.id,
        state=record.schedule.state,
        pause_reason=(
            None if record.schedule.pause_reason is None else record.schedule.pause_reason.value
        ),
        current_revision=record.schedule.current_revision,
        next_fire_at=record.schedule.next_fire_at,
        title=record.revision.title,
        instruction_preview=preview,
        cadence=record.revision.cadence.model_dump(mode="json"),
        created_at=record.schedule.created_at,
        updated_at=record.schedule.updated_at,
    )


def _request_id(request: Request) -> str:
    return str(request.state.request_id)


def _error_response(
    request: Request,
    *,
    code: str,
    status: int,
    message: str,
    details: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    if request.url.path.startswith(
        (
            "/v1/email/",
            "/v1/calls",
            "/v1/dreaming",
            "/v1/memory-reconsolidations",
            "/v1/recall-questions",
            "/v1/integration-secrets",
        )
    ):
        # Unhandled errors are rendered outside the ordinary request middleware.
        headers = {**(headers or {}), "Cache-Control": PRIVATE_NO_STORE}
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
                "request_id": _request_id(request),
            }
        },
        headers=headers,
    )


def create_app(
    services: ApplicationServices,
    settings: Settings,
    principal: Principal,
    new_request_id: Callable[[], str],
    readiness_probe: Callable[[], Awaitable[bool]],
    *,
    clock: Clock | None = None,
) -> FastAPI:
    """Compose authenticated API routes, request boundaries, and public error handlers."""
    app = FastAPI(
        title="Agent Core API",
        version="0.1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    auth = Authenticator(settings, principal, clock)
    app.add_middleware(
        RequestBoundaryMiddleware,
        new_request_id=new_request_id,
        early_authenticate=auth.authenticate_scope,
        uploads_enabled=settings.attachment_uploads_enabled,
    )

    def internal_failure(request: Request, exc: Exception) -> JSONResponse:
        """Log only failure identity and return a content-free internal-error response."""
        # Exception text can contain private request or model content, and the
        # request id is the only handle support has, so the log must carry it.
        log_failure(
            logger,
            "api_request_failed",
            exc,
            phase="api",
            diagnostic_id=new_request_id(),
            request_id=_request_id(request),
            release_id=settings.release_id,
        )
        return _error_response(
            request,
            code="internal_error",
            status=500,
            message="An internal error prevented the request from completing.",
        )

    @app.exception_handler(AgentCoreError)
    async def domain_error(request: Request, exc: AgentCoreError) -> JSONResponse:
        """Map domain failures to public error codes, details, and authentication headers."""
        mapping = mapping_for(exc)
        if mapping.code == "internal_error":
            # A typed failure outside the code table is no more public than any other.
            return internal_failure(request, exc)
        headers = {"WWW-Authenticate": "Bearer"} if mapping.status == 401 else None
        return _error_response(
            request,
            code=mapping.code,
            status=mapping.status,
            message=str(exc) or "The request could not be completed.",
            details=details_for(exc, mapping.code),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        # `message` is a log surface, not a contract (rule 2): it may name
        # where a request went wrong, but never a value the client sent or
        # did not send. Build locations from `loc` alone — never `msg`,
        # `input`, or `ctx`, any of which can embed a submitted value.
        # `details` stays `{}`; populating it is a closed-vocabulary,
        # version-bump decision this handler does not make (rule 3).
        """Report invalid field locations without exposing submitted values."""
        locations: list[str] = []
        for error in [] if request.url.path.startswith("/v1/integration-secrets") else exc.errors():
            location = ".".join(str(part) for part in error["loc"])
            if location and location not in locations:
                locations.append(location)
        base = "The request body or parameters are malformed"
        message = f"{base}: {', '.join(locations)}." if locations else f"{base}."
        code = (
            "validation_error"
            if request.url.path.startswith("/v1/memory-reconsolidations")
            else "malformed_request"
        )
        return _error_response(request, code=code, status=400, message=message)

    @app.exception_handler(MalformedRequestError)
    async def malformed_request_error(request: Request, exc: MalformedRequestError) -> JSONResponse:
        """Return the stable malformed-request envelope for application validation failures."""
        return _error_response(
            request,
            code="malformed_request",
            status=API_ERROR_STATUS["malformed_request"],
            message=str(exc) or "The request is malformed.",
        )

    @app.exception_handler(EmailFeedbackTargetError)
    async def email_feedback_target_error(
        request: Request, exc: EmailFeedbackTargetError
    ) -> JSONResponse:
        # This guidance is fixed; neither submitted values nor mail content cross the boundary.
        """Return an actionable target-selection error without echoing email content."""
        return _error_response(
            request,
            code="malformed_request",
            status=API_ERROR_STATUS["malformed_request"],
            message=(
                "Choose an available person or content topic, or apply feedback to This thread."
            ),
        )

    @app.exception_handler(PayloadTooLargeError)
    async def payload_too_large(request: Request, exc: PayloadTooLargeError) -> JSONResponse:
        """Report the request size limit without including any rejected body content."""
        return _error_response(
            request,
            code="payload_too_large",
            status=API_ERROR_STATUS["payload_too_large"],
            message=body_limit_message(exc.limit_bytes),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Normalize missing routes and unsupported HTTP requests into public errors."""
        code = "not_found" if exc.status_code == 404 else "malformed_request"
        status = 404 if exc.status_code == 404 else 400
        return _error_response(
            request,
            code=code,
            status=status,
            message="The requested resource was not found."
            if status == 404
            else "The HTTP request is not supported.",
        )

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        """Report any failure outside the taxonomy without its exception text."""
        return internal_failure(request, exc)

    def secured(scope: str) -> object:
        """Build the authentication dependency for one exact route scope."""
        return Depends(auth.require(scope))

    @app.post(
        "/v1/sessions",
        status_code=201,
        openapi_extra={"required_scope": "session.write"},
    )
    async def create_session(
        body: CreateSessionRequest,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> SessionView:
        """Create a principal-owned session with the requested agent and browser binding."""
        try:
            return await services.sessions.create(
                authenticated,
                body.agent_id,
                body.metadata,
                browser_profile_id=body.browser_profile_id,
            )
        except SessionMetadataValidationError as exc:
            raise MalformedRequestError("session metadata is malformed") from exc

    @app.get(
        "/v1/sessions",
        openapi_extra={"required_scope": "session.read"},
    )
    async def list_sessions(
        authenticated: Annotated[Principal, secured("session.read")],
        limit: Annotated[int, Query(ge=1)] = 50,
        cursor: str | None = None,
    ) -> Page[SessionView]:
        """Page through the authenticated principal's session index."""
        try:
            return await services.sessions.list(authenticated, limit, cursor)
        except ValueError as exc:
            raise MalformedRequestError("session cursor is malformed") from exc

    @app.get(
        "/v1/sessions/{session_id}",
        openapi_extra={"required_scope": "session.read"},
    )
    async def get_session(
        session_id: UUID,
        authenticated: Annotated[Principal, secured("session.read")],
    ) -> SessionView:
        """Read one session after principal ownership checks."""
        return await services.sessions.get(authenticated, session_id)

    @app.delete(
        "/v1/sessions/{session_id}",
        status_code=204,
        openapi_extra={"required_scope": "session.write"},
    )
    async def delete_session(
        session_id: UUID,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> Response:
        """Delete the scoped session through the shared application service."""
        await services.sessions.delete(authenticated, session_id)
        return Response(status_code=204)

    @app.put(
        "/v1/sessions/{session_id}/website",
        openapi_extra={"required_scope": "session.write"},
    )
    async def connect_session_website(
        session_id: UUID,
        body: ConnectBrowserRequest,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> dict[str, object]:
        resumed = await services.runs.connect_browser(
            authenticated, session_id, body.browser_profile_id, offer_id=body.offer_id
        )
        return {"run_id": str(resumed.run_id) if resumed else None}

    @app.get(
        "/v1/sessions/{session_id}/website-offer",
        openapi_extra={"required_scope": "browser.profile.read"},
    )
    async def read_session_website_offer(
        session_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.read")],
    ) -> dict[str, object]:
        """ADR-0251: the open offer to connect a website the owner named."""
        offer = await services.runs.website_offer(authenticated, session_id)
        return {"offer": None if offer is None else offer.model_dump(mode="json")}

    @app.get(
        "/v1/sessions/{session_id}/messages",
        openapi_extra={"required_scope": "session.read"},
    )
    async def list_session_messages(
        session_id: UUID,
        authenticated: Annotated[Principal, secured("session.read")],
        limit: Annotated[int, Query(ge=1)] = 100,
        cursor: str | None = None,
    ) -> Page[SessionMessageView]:
        """Page through persisted messages from an owned session."""
        try:
            return await services.sessions.messages(
                authenticated,
                session_id,
                limit,
                cursor,
            )
        except SessionMessageCursorError as exc:
            raise MalformedRequestError("session message cursor is malformed") from exc

    @app.post(
        "/v1/sessions/{session_id}/messages",
        openapi_extra={"required_scope": "run.write"},
    )
    async def submit_message(
        session_id: UUID,
        body: OwnerMessageRequest,
        authenticated: Annotated[Principal, secured("run.write")],
        idempotency_key: Annotated[
            str | None,
            Header(alias="Idempotency-Key", max_length=IDEMPOTENCY_KEY_MAX_LENGTH),
        ] = None,
    ) -> Response:
        """Submit an owner message through idempotent run admission."""
        result = await services.runs.submit(
            authenticated,
            session_id,
            body.content,
            idempotency_key,
            None,
            **(
                {"browser_profile_id": body.browser_profile_id}
                if body.browser_profile_id is not None
                else {}
            ),
        )
        return JSONResponse(
            status_code=200 if result.replayed else 202,
            content=result.model_dump(mode="json", exclude_none=True),
        )

    @app.get(
        "/v1/runs/{run_id}",
        openapi_extra={"required_scope": "run.read"},
    )
    async def get_run(
        run_id: UUID,
        authenticated: Annotated[Principal, secured("run.read")],
    ) -> RunView:
        """Read the authenticated principal's durable run projection."""
        return await services.runs.get(authenticated, run_id)

    @app.get(
        "/v1/runs/{run_id}/events",
        openapi_extra={"required_scope": "run.read"},
    )
    async def stream_events(
        run_id: UUID,
        authenticated: Annotated[Principal, secured("run.read")],
        last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    ) -> EventStreamResponse:
        """Validate stream access and replay position before sending any event bytes."""
        try:
            after = None if last_event_id is None else int(last_event_id)
        except ValueError as exc:
            raise MalformedRequestError("Last-Event-ID must be an integer") from exc
        if after is not None and after < 0:
            raise MalformedRequestError("Last-Event-ID must not be negative")
        # Complete all checks before the response sends its first byte.
        await services.runs.get(authenticated, run_id)

        async def frames() -> AsyncGenerator[bytes, None]:
            """Emit events and idle heartbeats, cleaning up the stream on disconnect."""
            iterator = cast(
                AsyncGenerator[StreamFrame, None],
                services.runs.stream(authenticated, run_id, after).__aiter__(),
            )
            pending: asyncio.Task[StreamFrame] | None = None

            async def next_frame() -> StreamFrame:
                """Await one source event without restarting its iterator during a heartbeat."""
                return await iterator.__anext__()

            try:
                while True:
                    if pending is None:
                        pending = asyncio.create_task(next_frame())
                    done, _ = await asyncio.wait({pending}, timeout=15.0)
                    if not done:
                        yield heartbeat()
                        continue
                    try:
                        frame = pending.result()
                    except StopAsyncIteration:
                        return
                    pending = None
                    yield encode_sse(frame)
            finally:
                if pending is not None:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration):
                        await pending
                await iterator.aclose()

        return EventStreamResponse(frames(), headers={"Cache-Control": "no-cache"})

    @app.post(
        "/v1/runs/{run_id}/cancel",
        openapi_extra={"required_scope": "run.cancel"},
    )
    async def cancel_run(
        run_id: UUID,
        authenticated: Annotated[Principal, secured("run.cancel")],
    ) -> Response:
        """Request cancellation of an owned run through its lifecycle service."""
        result = await services.runs.cancel(authenticated, run_id)
        return JSONResponse(
            status_code=202 if result.accepted else 200,
            content=result.run.model_dump(mode="json"),
        )

    @app.post(
        "/v1/runs/{run_id}/input",
        status_code=202,
        response_model_exclude_none=True,
        openapi_extra={"required_scope": "run.write"},
    )
    async def deliver_input(
        run_id: UUID,
        body: InputRequest,
        authenticated: Annotated[Principal, secured("run.write")],
    ) -> SubmitResult:
        """Deliver a scoped answer to the run's pending user-input request."""
        return await services.runs.deliver_input(
            authenticated, run_id, body.content, body.question_id
        )

    @app.get(
        "/v1/approvals",
        openapi_extra={"required_scope": "approval.read"},
    )
    async def list_approvals(
        authenticated: Annotated[Principal, secured("approval.read")],
        status: Literal["pending"] = "pending",
        run_id: UUID | None = None,
        session_id: UUID | None = None,
        limit: Annotated[int, Query(ge=1)] = 50,
        cursor: str | None = None,
    ) -> Page[ApprovalView]:
        """List approvals visible to the authenticated principal."""
        return await services.approvals.list(
            authenticated,
            ApprovalFilters(status=status, run_id=run_id, session_id=session_id),
            limit,
            cursor,
        )

    @app.get(
        "/v1/approvals/{approval_id}",
        openapi_extra={"required_scope": "approval.read"},
    )
    async def get_approval(
        approval_id: UUID,
        authenticated: Annotated[Principal, secured("approval.read")],
    ) -> ApprovalView:
        """Read one owned approval and its current decision state."""
        return await services.approvals.get(authenticated, approval_id)

    @app.post(
        "/v1/approvals/{approval_id}/resolve",
        openapi_extra={"required_scope": "approval.resolve"},
    )
    async def resolve_approval(
        approval_id: UUID,
        body: ResolveApprovalRequest,
        authenticated: Annotated[Principal, secured("approval.resolve")],
    ) -> ApprovalView:
        """Resolve the exact approval through the governed decision service."""
        if body.request_grant is not None:
            return await services.approvals.resolve(
                authenticated,
                approval_id,
                body.decision,
                body.reason,
                request_grant=body.request_grant,
            )
        return await services.approvals.resolve(
            authenticated, approval_id, body.decision, body.reason, task_grant=body.task_grant
        )

    @app.get(
        "/v1/artifacts/{artifact_id}",
        openapi_extra={"required_scope": "artifact.read"},
    )
    async def get_artifact(
        artifact_id: UUID,
        authenticated: Annotated[Principal, secured("artifact.read")],
    ) -> ArtifactView:
        """Read scoped artifact metadata without returning file content."""
        return await services.artifacts.get(authenticated, artifact_id)

    @app.get(
        "/v1/artifacts/{artifact_id}/content",
        openapi_extra={"required_scope": "artifact.read"},
    )
    async def get_artifact_content(
        artifact_id: UUID,
        authenticated: Annotated[Principal, secured("artifact.read")],
        if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
    ) -> Response:
        """Serve an owned artifact as bounded attachment content."""
        content = await services.artifacts.open_content(authenticated, artifact_id)
        artifact = content.artifact
        private_cache_headers = {
            "Cache-Control": PRIVATE_NO_STORE,
            "ETag": f'"{artifact.sha256}"',
        }
        if _matches_etag(if_none_match, artifact.sha256):
            return Response(status_code=304, headers=private_cache_headers)
        stream = await content.open()
        return StreamingResponse(
            stream,
            media_type=artifact.media_type,
            headers={
                "Content-Length": str(artifact.size_bytes),
                "Content-Disposition": _content_disposition(artifact.name),
                **private_cache_headers,
            },
        )

    @app.post(
        "/v1/browser-profiles",
        status_code=201,
        openapi_extra={"required_scope": "browser.profile.write"},
    )
    async def create_browser_profile(
        body: CreateBrowserProfileRequest,
        authenticated: Annotated[Principal, secured("browser.profile.write")],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=IDEMPOTENCY_KEY_MAX_LENGTH),
        ],
    ) -> BrowserProfileView:
        """Create owned browser-profile metadata with the requested exact origins."""
        return await services.browser_profiles.create(
            authenticated,
            body.allowed_origins,
            idempotency_key,
        )

    @app.get(
        "/v1/browser-profiles",
        openapi_extra={"required_scope": "browser.profile.read"},
    )
    async def list_browser_profiles(
        authenticated: Annotated[Principal, secured("browser.profile.read")],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> Page[BrowserProfileView]:
        """List public metadata for the principal's browser profiles."""
        try:
            return await services.browser_profiles.list(authenticated, limit, cursor)
        except ValueError as exc:
            raise MalformedRequestError("browser profile cursor is malformed") from exc

    @app.get(
        "/v1/browser-profiles/{profile_id}",
        openapi_extra={"required_scope": "browser.profile.read"},
    )
    async def get_browser_profile(
        profile_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.read")],
    ) -> BrowserProfileView:
        """Read one owned browser profile without exposing provider material."""
        return await services.browser_profiles.get(authenticated, profile_id)

    @app.post(
        "/v1/browser-profiles/{profile_id}/revoke",
        openapi_extra={"required_scope": "browser.profile.write"},
    )
    async def revoke_browser_profile(
        profile_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.write")],
    ) -> BrowserProfileView:
        """Revoke the principal's profile through its lifecycle service."""
        return await services.browser_profiles.revoke(authenticated, profile_id)

    @app.delete(
        "/v1/browser-profiles/{profile_id}",
        status_code=204,
        openapi_extra={"required_scope": "browser.profile.write"},
    )
    async def delete_browser_profile(
        profile_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.write")],
    ) -> Response:
        """Delete an owned profile through the application control plane."""
        await services.browser_profiles.delete(authenticated, profile_id)
        return Response(status_code=204)

    @app.post(
        "/v1/browser-profiles/{profile_id}/authentication-ceremonies",
        status_code=201,
        openapi_extra={"required_scope": "browser.profile.write"},
    )
    async def begin_browser_authentication(
        profile_id: UUID,
        body: BeginBrowserAuthenticationRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("browser.profile.write")],
    ) -> BrowserAuthenticationView:
        """Create a scoped login ceremony and return its one-time launch response."""
        try:
            launched = await services.browser_profiles.begin_authentication(
                authenticated,
                profile_id,
                login_url=body.login_url,
                mode=body.mode,
            )
        except BrowserLoginURLValidationError as exc:
            raise MalformedRequestError(str(exc)) from exc
        # The launch URL carries a capability that can write profile material
        # in device mode; no cache may keep it (ADR-0128, S4).
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return launched

    @app.get(
        "/v1/browser-profiles/{profile_id}/authentication-ceremonies",
        openapi_extra={"required_scope": "browser.profile.read"},
    )
    async def list_browser_authentications(
        profile_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.read")],
    ) -> list[BrowserAuthenticationView]:
        """List secret-free authentication ceremony metadata for an owned profile."""
        return await services.browser_profiles.list_authentications(
            authenticated,
            profile_id,
        )

    @app.get(
        "/v1/browser-authentication-ceremonies/{authentication_id}",
        openapi_extra={"required_scope": "browser.profile.read"},
    )
    async def get_browser_authentication(
        authentication_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.read")],
    ) -> BrowserAuthenticationView:
        """Read the current status of an owned authentication ceremony."""
        return await services.browser_profiles.authentication_status(
            authenticated,
            authentication_id,
        )

    @app.post(
        "/v1/browser-authentication-ceremonies/{authentication_id}/cancel",
        openapi_extra={"required_scope": "browser.profile.write"},
    )
    async def cancel_browser_authentication(
        authentication_id: UUID,
        authenticated: Annotated[Principal, secured("browser.profile.write")],
    ) -> BrowserAuthenticationView:
        """Cancel an owned login ceremony through the browser control plane."""
        return await services.browser_profiles.cancel_authentication(
            authenticated,
            authentication_id,
        )

    @app.post(
        "/v1/browser-grants",
        status_code=201,
        openapi_extra={"required_scope": "browser.grant.write"},
    )
    async def create_browser_grant(
        body: CreateBrowserGrantRequest,
        authenticated: Annotated[Principal, secured("browser.grant.write")],
        idempotency_key: Annotated[
            str,
            Header(alias="Idempotency-Key", min_length=1, max_length=IDEMPOTENCY_KEY_MAX_LENGTH),
        ],
    ) -> BrowserGrantView:
        """Create a scoped standing grant with explicit origin and operation restrictions."""
        return await services.browser_grants.create(
            authenticated,
            profile_id=body.profile_id,
            allowed_origins=body.allowed_origins,
            action_kinds=body.action_kinds,
            element_roles=body.element_roles,
            element_names=body.element_names,
            purpose=body.purpose,
            starts_at=body.starts_at,
            expires_at=body.expires_at,
            idempotency_key=idempotency_key,
        )

    @app.get(
        "/v1/browser-grants",
        openapi_extra={"required_scope": "browser.grant.read"},
    )
    async def list_browser_grants(
        authenticated: Annotated[Principal, secured("browser.grant.read")],
        profile_id: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> Page[BrowserGrantView]:
        """List standing browser grants under principal and optional profile scope."""
        try:
            return await services.browser_grants.list(
                authenticated,
                profile_id=profile_id,
                limit=limit,
                cursor=cursor,
            )
        except ValueError as exc:
            raise MalformedRequestError("browser grant cursor is malformed") from exc

    @app.get(
        "/v1/browser-grants/{grant_id}",
        openapi_extra={"required_scope": "browser.grant.read"},
    )
    async def get_browser_grant(
        grant_id: UUID,
        authenticated: Annotated[Principal, secured("browser.grant.read")],
    ) -> BrowserGrantView:
        """Read one owned standing browser grant."""
        return await services.browser_grants.get(authenticated, grant_id)

    @app.post(
        "/v1/browser-grants/{grant_id}/revoke",
        openapi_extra={"required_scope": "browser.grant.write"},
    )
    async def revoke_browser_grant(
        grant_id: UUID,
        authenticated: Annotated[Principal, secured("browser.grant.write")],
    ) -> BrowserGrantView:
        """Revoke the principal's standing browser authority for one grant."""
        return await services.browser_grants.revoke(authenticated, grant_id)

    @app.delete(
        "/v1/browser-grants/{grant_id}",
        status_code=204,
        openapi_extra={"required_scope": "browser.grant.write"},
    )
    async def delete_browser_grant(
        grant_id: UUID,
        authenticated: Annotated[Principal, secured("browser.grant.write")],
    ) -> Response:
        """Delete an owned standing browser grant through the application service."""
        await services.browser_grants.delete(authenticated, grant_id)
        return Response(status_code=204)

    schedule_router = APIRouter()

    async def _schedule_as_read(principal: Principal, record: ScheduleRecord) -> ScheduleRecord:
        """Say on a returned schedule whether the app may offer the script approval."""
        offers: ScheduleScriptOfferService | None = getattr(
            services, "schedule_script_offers", None
        )
        return record if offers is None else await offers.offered(principal, record)

    @schedule_router.post(
        "/v1/schedules",
        openapi_extra={"required_scope": "schedule.write"},
    )
    async def create_schedule(
        body: ScheduleDefinition,
        authenticated: Annotated[Principal, secured("schedule.write")],
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                max_length=IDEMPOTENCY_KEY_MAX_LENGTH,
            ),
        ],
    ) -> Response:
        """Admit an owned schedule with an idempotency key and finite execution settings."""
        result = await _schedule_as_read(
            authenticated, await services.schedules.create(authenticated, body, idempotency_key)
        )
        return JSONResponse(
            status_code=200 if result.replayed else 201,
            content=result.model_dump(mode="json", exclude={"replayed"}),
        )

    @schedule_router.post(
        "/v1/schedules/drafts",
        openapi_extra={"required_scope": "schedule.write"},
    )
    async def draft_schedule(
        body: CreateScheduleDraftRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("schedule.write")],
    ) -> ScheduleDraft:
        """Read a plain-words description into an unsaved schedule draft (ADR-0225 B)."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        drafter: ScheduleDraftService | None = getattr(services, "schedule_drafts", None)
        if drafter is None:
            raise ScheduleValidationError(
                "schedule.drafts_unavailable", "this server cannot read schedules from plain words"
            )
        return await drafter.draft(
            authenticated,
            text=body.text,
            timezone=body.timezone,
            offer_script_approval=body.offer_script_approval,
        )

    @schedule_router.get(
        "/v1/schedules",
        openapi_extra={"required_scope": "schedule.read"},
    )
    async def list_schedules(
        authenticated: Annotated[Principal, secured("schedule.read")],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
        state: Annotated[list[ScheduleState] | None, Query()] = None,
    ) -> Page[ScheduleListItem]:
        """Page through the principal's schedules with the requested state filter."""
        try:
            page = await services.schedules.list(
                authenticated,
                limit,
                cursor,
                states=None if state is None else frozenset(state),
            )
        except ValueError as exc:
            raise MalformedRequestError("schedule cursor is malformed") from exc
        return Page(
            items=[_schedule_summary(record) for record in page.items],
            next_cursor=page.next_cursor,
        )

    @schedule_router.get(
        "/v1/schedules/{schedule_id}",
        openapi_extra={"required_scope": "schedule.read"},
    )
    async def get_schedule(
        schedule_id: UUID,
        authenticated: Annotated[Principal, secured("schedule.read")],
    ) -> ScheduleRecord:
        """Read one owned schedule with its current revision."""
        return await _schedule_as_read(
            authenticated, await services.schedules.get(authenticated, schedule_id)
        )

    @schedule_router.patch(
        "/v1/schedules/{schedule_id}",
        openapi_extra={"required_scope": "schedule.write"},
    )
    async def update_schedule(
        schedule_id: UUID,
        body: UpdateScheduleRequest,
        authenticated: Annotated[Principal, secured("schedule.write")],
    ) -> ScheduleRecord:
        """Update an owned schedule under its expected revision."""
        return await _schedule_as_read(
            authenticated,
            await services.schedules.update(
                authenticated,
                schedule_id,
                body.expected_revision,
                body.definition,
            ),
        )

    @schedule_router.post(
        "/v1/schedules/{schedule_id}/pause",
        openapi_extra={"required_scope": "schedule.write"},
    )
    async def pause_schedule(
        schedule_id: UUID,
        body: ExpectedScheduleRevisionRequest,
        authenticated: Annotated[Principal, secured("schedule.write")],
    ) -> ScheduleRecord:
        """Pause future firing of an owned schedule at the expected revision."""
        return await _schedule_as_read(
            authenticated,
            await services.schedules.pause(authenticated, schedule_id, body.expected_revision),
        )

    @schedule_router.post(
        "/v1/schedules/{schedule_id}/resume",
        openapi_extra={"required_scope": "schedule.write"},
    )
    async def resume_schedule(
        schedule_id: UUID,
        body: ExpectedScheduleRevisionRequest,
        authenticated: Annotated[Principal, secured("schedule.write")],
    ) -> ScheduleRecord:
        """Resume an owned schedule through its governed lifecycle operation."""
        return await _schedule_as_read(
            authenticated,
            await services.schedules.resume(authenticated, schedule_id, body.expected_revision),
        )

    @schedule_router.delete(
        "/v1/schedules/{schedule_id}",
        openapi_extra={"required_scope": "schedule.cancel"},
    )
    async def cancel_schedule(
        schedule_id: UUID,
        expected_revision: Annotated[int, Query(ge=1)],
        authenticated: Annotated[Principal, secured("schedule.cancel")],
    ) -> ScheduleRecord:
        """Cancel future occurrences of an owned schedule at the expected revision."""
        return await services.schedules.cancel(authenticated, schedule_id, expected_revision)

    @schedule_router.post(
        "/v1/schedules/{schedule_id}/run",
        openapi_extra={"required_scope": "schedule.run"},
    )
    async def run_schedule_now(
        schedule_id: UUID,
        body: ExpectedScheduleRevisionRequest,
        authenticated: Annotated[Principal, secured("schedule.run")],
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                max_length=IDEMPOTENCY_KEY_MAX_LENGTH,
            ),
        ],
    ) -> Response:
        """Start one owner-requested run of a recurring schedule now (ADR-0225 C)."""
        runner: ScheduleRunNowService | None = getattr(services, "schedule_runs", None)
        if runner is None:
            raise ScheduleValidationError(
                "schedule.run_now_unavailable", "this server cannot run schedules on request"
            )
        occurrence, replayed = await runner.materialize_manual(
            authenticated,
            schedule_id,
            expected_revision=body.expected_revision,
            request_key=idempotency_key,
        )
        return JSONResponse(
            status_code=200 if replayed else 201,
            content=occurrence.model_dump(mode="json"),
        )

    @schedule_router.get(
        "/v1/schedules/{schedule_id}/occurrences",
        openapi_extra={"required_scope": "schedule.read"},
    )
    async def list_schedule_occurrences(
        schedule_id: UUID,
        authenticated: Annotated[Principal, secured("schedule.read")],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> Page[ScheduleOccurrence]:
        """Page through occurrence history for an owned schedule."""
        try:
            return await services.schedules.list_occurrences(
                authenticated,
                schedule_id,
                limit=limit,
                cursor=cursor,
            )
        except ValueError as exc:
            raise MalformedRequestError("schedule occurrence cursor is malformed") from exc

    if settings.schedule_api_enabled:
        app.include_router(schedule_router)

    surface_router = APIRouter()

    @surface_router.get(
        "/v1/surfaces",
        openapi_extra={"required_scope": "surface.read"},
    )
    async def list_surfaces(
        response: Response,
        authenticated: Annotated[Principal, secured("surface.read")],
    ) -> list[DeviceView]:
        """List inbound surfaces visible to the authenticated principal."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.surfaces.list(authenticated)

    @surface_router.get(
        "/v1/surfaces/{surface_id}",
        openapi_extra={"required_scope": "surface.read"},
    )
    async def get_surface(
        surface_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("surface.read")],
    ) -> DeviceView:
        """Read one inbound surface through principal-scoped access."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.surfaces.get(authenticated, surface_id)

    @surface_router.post(
        "/v1/surfaces/{surface_id}/pairing-codes",
        status_code=201,
        openapi_extra={"required_scope": "surface.write"},
    )
    async def issue_surface_pairing_code(
        surface_id: UUID,
        body: CreatePairingCodeRequest,
        authenticated: Annotated[Principal, secured("surface.write")],
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                max_length=IDEMPOTENCY_KEY_MAX_LENGTH,
            ),
        ],
    ) -> Response:
        """Issue an idempotent pairing code once in a non-cacheable response."""
        issued = await services.surfaces.issue_code(
            authenticated,
            surface_id,
            granted_scopes=body.granted_scopes,
            label=body.label,
            idempotency_key=idempotency_key,
        )
        record = issued.record
        return JSONResponse(
            status_code=201,
            content={
                "id": str(record.id),
                "surface_id": str(record.surface_id),
                "granted_scopes": sorted(record.granted_scopes),
                "label": record.label,
                "expires_at": record.expires_at.isoformat(),
                "max_attempts": record.max_attempts,
                "code": issued.code.get_secret_value(),
            },
            headers={"Cache-Control": PRIVATE_NO_STORE},
        )

    @surface_router.get(
        "/v1/surfaces/{surface_id}/pairings",
        openapi_extra={"required_scope": "surface.read"},
    )
    async def list_surface_pairings(
        surface_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("surface.read")],
    ) -> list[SurfacePairingView]:
        """List the principal's pairings for an inbound surface."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        pairings = await services.surfaces.list_pairings(authenticated, surface_id)
        return [SurfacePairingView.of(pairing) for pairing in pairings]

    @surface_router.post(
        "/v1/surfaces/pairings/{pairing_id}/revoke",
        openapi_extra={"required_scope": "surface.write"},
    )
    async def revoke_surface_pairing(
        pairing_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("surface.write")],
    ) -> SurfacePairingView:
        """Revoke one owned inbound pairing and its granted authority."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return SurfacePairingView.of(
            await services.surfaces.revoke_pairing(authenticated, pairing_id)
        )

    @surface_router.delete(
        "/v1/surfaces/pairings/{pairing_id}",
        status_code=204,
        openapi_extra={"required_scope": "surface.write"},
    )
    async def delete_surface_pairing(
        pairing_id: UUID,
        authenticated: Annotated[Principal, secured("surface.write")],
    ) -> Response:
        """Delete one owned inbound pairing through the surface service."""
        await services.surfaces.delete_pairing(authenticated, pairing_id)
        return Response(status_code=204)

    if settings.surface_api_enabled:
        app.include_router(surface_router)

    notification_router = APIRouter()

    @notification_router.post(
        "/v1/devices",
        openapi_extra={"required_scope": "device.write"},
    )
    async def register_device(
        body: DeviceRegistrationRequest,
        authenticated: Annotated[Principal, secured("device.write")],
        idempotency_key: Annotated[
            str | None,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                max_length=IDEMPOTENCY_KEY_MAX_LENGTH,
            ),
        ] = None,
    ) -> Response:
        """Register or refresh a device for the authenticated principal."""
        result = await services.devices.register(
            authenticated,
            body.registration(),
            idempotency_key,
        )
        return JSONResponse(
            status_code=200 if result.replayed else 201,
            content=result.device.model_dump(mode="json"),
        )

    @notification_router.get(
        "/v1/devices",
        openapi_extra={"required_scope": "device.read"},
    )
    async def list_devices(
        authenticated: Annotated[Principal, secured("device.read")],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> Page[DeviceView]:
        """Page through the principal's registered devices."""
        try:
            return await services.devices.list(authenticated, limit, cursor)
        except ValueError as exc:
            raise MalformedRequestError("device cursor is malformed") from exc

    @notification_router.get(
        "/v1/devices/{device_id}",
        openapi_extra={"required_scope": "device.read"},
    )
    async def get_device(
        device_id: UUID,
        authenticated: Annotated[Principal, secured("device.read")],
    ) -> DeviceView:
        """Read the public projection of one owned device."""
        return await services.devices.get(authenticated, device_id)

    @notification_router.post(
        "/v1/devices/{device_id}/revoke",
        openapi_extra={"required_scope": "device.write"},
    )
    async def revoke_device(
        device_id: UUID,
        authenticated: Annotated[Principal, secured("device.write")],
    ) -> DeviceView:
        """Revoke an owned device through the device lifecycle service."""
        return await services.devices.revoke(authenticated, device_id)

    @notification_router.delete(
        "/v1/devices/{device_id}",
        status_code=204,
        openapi_extra={"required_scope": "device.write"},
    )
    async def delete_device(
        device_id: UUID,
        authenticated: Annotated[Principal, secured("device.write")],
    ) -> Response:
        """Delete an owned device through the shared application boundary."""
        await services.devices.delete(authenticated, device_id)
        return Response(status_code=204)

    @notification_router.post(
        "/v1/devices/{device_id}/test-notification",
        openapi_extra={"required_scope": "device.write"},
    )
    async def enqueue_test_notification(
        device_id: UUID,
        authenticated: Annotated[Principal, secured("device.write")],
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                max_length=IDEMPOTENCY_KEY_MAX_LENGTH,
            ),
        ],
    ) -> Response:
        """Admit a content-free device test notification with idempotent replay semantics."""
        result: TestNotificationResult = await services.devices.enqueue_test_notification(
            authenticated,
            device_id,
            idempotency_key,
        )
        return JSONResponse(
            status_code=200 if result.replayed else 202,
            content=result.model_dump(mode="json", exclude={"replayed"}),
        )

    @notification_router.get(
        "/v1/notifications",
        openapi_extra={"required_scope": "notification.read"},
    )
    async def list_notifications(
        authenticated: Annotated[Principal, secured("notification.read")],
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> Page[NotificationInboxItem]:
        """Page through the principal's notification inbox using a validated cursor."""
        try:
            return await services.notifications.list(authenticated, limit, cursor)
        except ValueError as exc:
            raise MalformedRequestError("notification cursor is malformed") from exc

    @notification_router.post(
        "/v1/notifications/sync",
        openapi_extra={"required_scope": "notification.write"},
    )
    async def sync_notifications(
        body: NotificationSyncRequest,
        authenticated: Annotated[Principal, secured("notification.write")],
    ) -> NotificationSyncResult:
        """Acknowledge viewed terminal results and reconcile delivered alerts."""
        return await services.notifications.sync(authenticated, body)

    if settings.notification_api_enabled:
        app.include_router(notification_router)

    device_channel_router = APIRouter()

    @device_channel_router.get(
        "/v1/devices/{device_id}/invocations",
        openapi_extra={"required_scope": "device.read"},
    )
    async def list_device_invocations(
        response: Response,
        device_id: UUID,
        authenticated: Annotated[Principal, secured("device.read")],
    ) -> DeviceInvocationList:
        """Return pending device invocations in a private, non-cacheable response."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return DeviceInvocationList(
            invocations=await services.devices.list_pending_invocations(authenticated, device_id)
        )

    @device_channel_router.post(
        "/v1/devices/{device_id}/invocations/{invocation_id}/result",
        openapi_extra={"required_scope": "device.write"},
    )
    async def record_device_invocation_result(
        device_id: UUID,
        invocation_id: UUID,
        body: DeviceInvocationResultRequest,
        authenticated: Annotated[Principal, secured("device.write")],
    ) -> DeviceInvocationResultView:
        """Record the terminal result of an invocation for the owned device."""
        return await services.devices.record_invocation_result(
            authenticated,
            device_id,
            invocation_id,
            body.terminal_status(),
            output=body.output,
        )

    sms_router = APIRouter()

    @sms_router.post(
        "/v1/devices/{device_id}/messages",
        status_code=202,
        openapi_extra={"required_scope": "device.write"},
    )
    async def ingest_device_message(
        device_id: UUID,
        body: DeviceMessageRequest,
        authenticated: Annotated[Principal, secured("device.write")],
    ) -> DeviceIngestResult:
        """Admit a device-channel message through the scoped ingestion service."""
        return await services.device_ingest.ingest(
            authenticated,
            device_id,
            channel=body.channel,
            sender=body.sender,
            body=body.body,
            received_at=body.received_at,
        )

    if settings.device_channel_enabled:
        app.include_router(device_channel_router)
        if settings.device_sms_enabled:
            app.include_router(sms_router)

    memory_router = APIRouter()

    @memory_router.get(
        "/v1/memories",
        openapi_extra={"required_scope": "memory.read"},
    )
    async def list_memories(
        response: Response,
        authenticated: Annotated[Principal, secured("memory.read")],
        ceiling: Sensitivity,
        limit: Annotated[int, Query(ge=1)] = 50,
        cursor: str | None = None,
        status: Annotated[list[MemoryStatus] | None, Query()] = None,
        belief_type: Annotated[list[BeliefType] | None, Query()] = None,
        subject: str | None = None,
        session_id: UUID | None = None,
        text: str | None = None,
        flagged: bool | None = None,
        include_derived: bool = False,
        review_reason: ReviewReason | None = None,
    ) -> Page[MemoryView | DerivedMemoryView]:
        # A belief body is principal-scoped and sensitivity-bearing, so no
        # shared or on-disk cache may keep it; the artifact content route
        # carries the same header for the same reason.
        """Page through the scoped memory projection with the requested filters."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        # Pagination rule 3 clamps an oversized limit rather than rejecting
        # it; the domain query bounds `limit` at 200, so the clamp happens
        # here, before that value is ever used to construct it.
        try:
            return await services.memory.list(
                authenticated,
                ceiling=ceiling,
                statuses=status,
                belief_types=belief_type,
                subject=subject,
                session_id=session_id,
                text=text,
                limit=min(limit, 200),
                cursor=cursor,
                flagged=flagged,
                include_derived=include_derived,
                review_reason=review_reason,
            )
        except MemoryCursorError as exc:
            raise MalformedRequestError("memory cursor is malformed") from exc

    # ADR-0224 part C. Mounted before `/v1/memories/{memory_id}` so "counts"
    # never parses as an identifier.
    @memory_router.get(
        "/v1/memories/counts",
        openapi_extra={"required_scope": "memory.read"},
    )
    async def count_memories(
        response: Response,
        authenticated: Annotated[Principal, secured("memory.read")],
        ceiling: Sensitivity,
        include_derived: bool = False,
    ) -> MemoryCountsView:
        """Count live, flagged, per-status and per-type beliefs under the list's predicates."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        try:
            return await services.memory.counts(
                authenticated, ceiling=ceiling, include_derived=include_derived
            )
        except MemoryCursorError as exc:
            raise MalformedRequestError("derived memory counts are unavailable") from exc

    @memory_router.get(
        "/v1/memories/{memory_id}",
        openapi_extra={"required_scope": "memory.read"},
    )
    async def get_memory(
        memory_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("memory.read")],
        ceiling: Sensitivity,
    ) -> MemoryView | DerivedMemoryView:
        """Read one memory through the principal's allowed retrieval ceiling."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.memory.get(authenticated, memory_id, ceiling=ceiling)

    @memory_router.get(
        "/v1/memories/{memory_id}/evidence",
        openapi_extra={"required_scope": "memory.read"},
    )
    async def memory_evidence(
        memory_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("memory.read")],
        ceiling: Sensitivity,
    ) -> MemoryEvidenceView:
        """Up to five cited sources; only the owner's own words carry an excerpt (ADR-0224)."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.memory.evidence(authenticated, memory_id, ceiling=ceiling)

    # The two writes of ADR-0117. Both take the caller's ceiling, so a belief
    # above it is as absent to a write as it is to a read, and a bounded
    # idempotency key, so a retried request replays rather than repeats.
    @memory_router.delete(
        "/v1/memories/{memory_id}",
        status_code=204,
        openapi_extra={"required_scope": "memory.write"},
    )
    async def delete_memory(
        memory_id: UUID,
        authenticated: Annotated[Principal, secured("memory.write")],
        ceiling: Sensitivity,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=1, max_length=200)
        ],
    ) -> Response:
        """Delete one belief through the governed path; its statement cannot re-form."""
        await services.memory.delete(authenticated, memory_id, ceiling=ceiling, key=idempotency_key)
        return Response(status_code=204, headers={"Cache-Control": PRIVATE_NO_STORE})

    @memory_router.post(
        "/v1/memories/{memory_id}/review",
        openapi_extra={"required_scope": "memory.write"},
    )
    async def review_memory(
        memory_id: UUID,
        body: MemoryReviewRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("memory.write")],
        ceiling: Sensitivity,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=1, max_length=200)
        ],
    ) -> MemoryView | DerivedMemoryView:
        """Apply one review outcome; `changed` returns the replacement's view."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.memory.review(
            authenticated,
            memory_id,
            body.outcome,
            ceiling=ceiling,
            key=idempotency_key,
            replacement_statement=body.replacement_statement,
            expected_updated_at=body.expected_updated_at,
        )

    if settings.people_enabled and services.people is not None:
        app.include_router(people_router(services.people, secured))
    # Milestone 35: absent unless AGENT_COCKPIT_ENABLED=1 (docs/plan/cockpit.md).
    if settings.cockpit_enabled and services.cockpit is not None:
        app.include_router(
            cockpit_router(services.cockpit, secured, getattr(services, "schedule_runs", None))
        )

    if settings.memory_api_enabled:
        app.include_router(memory_router)
        if settings.memory_reconsolidation_api_enabled and services.reconsolidation is not None:
            app.include_router(reconsolidation_router(services.reconsolidation, secured))
            if settings.memory_dreaming_review_enabled:
                app.include_router(
                    dreaming_router(
                        services.reconsolidation, secured, settings, clock, services.sessions
                    )
                )

    persona_router = APIRouter()

    @persona_router.get(
        "/v1/persona",
        openapi_extra={"required_scope": "persona.read"},
    )
    async def get_persona(
        response: Response,
        authenticated: Annotated[Principal, secured("persona.read")],
    ) -> PersonaView:
        # The persona is the owner's standing instruction text; no shared or
        # on-disk cache may keep it, exactly as a belief body.
        """Read the principal's trusted persona surface."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.get(authenticated)

    @persona_router.put(
        "/v1/persona",
        openapi_extra={"required_scope": "persona.write"},
    )
    async def update_persona(
        request: UpdatePersonaRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("persona.write")],
    ) -> PersonaView:
        """Update trusted persona text under the expected revision and idempotency key."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.update(
            authenticated,
            expected_version=request.expected_version,
            entries=[
                PersonaEntryDraft(
                    text=entry.text,
                    sensitivity=entry.sensitivity,
                    source_belief_id=entry.source_belief_id,
                    enabled=entry.enabled,
                )
                for entry in request.entries
            ],
            voice=request.voice if "voice" in request.model_fields_set else KEEP_PERSONA_FIELD,
            traits=request.traits if "traits" in request.model_fields_set else KEEP_PERSONA_FIELD,
        )

    @persona_router.post(
        "/v1/persona/preview",
        openapi_extra={"required_scope": "persona.write"},
    )
    async def preview_persona(
        request: PersonaPreviewRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("persona.write")],
    ) -> PersonaPreview:
        """One example reply in an unsaved voice; generated, never saved (ADR-0226)."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.preview(
            authenticated, voice=request.voice, traits=request.traits
        )

    @persona_router.get(
        "/v1/persona/boundaries",
        openapi_extra={"required_scope": "persona.read"},
    )
    async def persona_boundaries(
        response: Response,
        authenticated: Annotated[Principal, secured("persona.read")],
    ) -> PersonaBoundaryList:
        """The fixed rules the persona cannot change, each with what enforces it."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.boundaries(authenticated)

    @persona_router.get(
        "/v1/persona/history",
        openapi_extra={"required_scope": "persona.read"},
    )
    async def persona_history(
        response: Response,
        authenticated: Annotated[Principal, secured("persona.read")],
        limit: Annotated[int, Query(ge=1)] = 50,
    ) -> Page[PersonaView]:
        """Read the principal's versioned persona history."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.history(authenticated, limit=min(limit, 200))

    @persona_router.get(
        "/v1/persona/nominations",
        openapi_extra={"required_scope": "persona.read"},
    )
    async def persona_nominations(
        response: Response,
        authenticated: Annotated[Principal, secured("persona.read")],
        state: PersonaNominationState | None = None,
    ) -> Page[PersonaNominationView]:
        """List the principal's persona promotion candidates with an optional state filter."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.nominations(authenticated, state=state)

    @persona_router.post(
        "/v1/persona/nominations/{nomination_id}/affirm",
        openapi_extra={"required_scope": "persona.write"},
    )
    async def affirm_persona_nomination(
        nomination_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("persona.write")],
    ) -> PersonaView:
        """Explicitly affirm a nomination through the trusted persona promotion service."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.affirm(authenticated, nomination_id)

    @persona_router.post(
        "/v1/persona/nominations/{nomination_id}/decline",
        openapi_extra={"required_scope": "persona.write"},
    )
    async def decline_persona_nomination(
        nomination_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("persona.write")],
    ) -> PersonaNominationView:
        """Decline an owned persona nomination without promoting its content."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.persona.decline(authenticated, nomination_id)

    if settings.persona_api_enabled:
        app.include_router(persona_router)

    folder_router = APIRouter()

    @folder_router.post(
        "/v1/folders",
        status_code=201,
        openapi_extra={"required_scope": "session.write"},
    )
    async def create_folder(
        body: FolderNameRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> FolderView:
        """Create an owner-named folder for chat conversations."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.create(authenticated, name=body.name)

    @folder_router.get(
        "/v1/folders",
        openapi_extra={"required_scope": "session.read"},
    )
    async def list_folders(
        response: Response,
        authenticated: Annotated[Principal, secured("session.read")],
    ) -> Page[FolderView]:
        """List the principal's folders with their conversation counts."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.list(authenticated)

    # The proposal routes precede the folder-identifier routes so that
    # `proposals` is never parsed as a folder identifier.
    @folder_router.get(
        "/v1/folders/proposals",
        openapi_extra={"required_scope": "session.read"},
    )
    async def list_folder_proposals(
        response: Response,
        authenticated: Annotated[Principal, secured("session.read")],
        state: FolderProposalState | None = FolderProposalState.PROPOSED,
    ) -> Page[FolderProposalView]:
        """List grouping proposals, open ones by default."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.proposals(authenticated, state=state)

    @folder_router.post(
        "/v1/folders/proposals/{proposal_id}/accept",
        openapi_extra={"required_scope": "session.write"},
    )
    async def accept_folder_proposal(
        proposal_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("session.write")],
        body: AcceptFolderProposalRequest | None = None,
    ) -> FolderProposalView:
        """File the proposal's conversations under the owner's explicit acceptance."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.accept(
            authenticated, proposal_id, name=None if body is None else body.name
        )

    @folder_router.post(
        "/v1/folders/proposals/{proposal_id}/decline",
        openapi_extra={"required_scope": "session.write"},
    )
    async def decline_folder_proposal(
        proposal_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> FolderProposalView:
        """Decline a proposal durably; the grouping is never offered again."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.decline(authenticated, proposal_id)

    @folder_router.get(
        "/v1/folders/{folder_id}",
        openapi_extra={"required_scope": "session.read"},
    )
    async def get_folder(
        folder_id: UUID,
        response: Response,
        authenticated: Annotated[Principal, secured("session.read")],
    ) -> FolderView:
        """Read one owned folder."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.get(authenticated, folder_id)

    @folder_router.patch(
        "/v1/folders/{folder_id}",
        openapi_extra={"required_scope": "session.write"},
    )
    async def rename_folder(
        folder_id: UUID,
        body: FolderNameRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> FolderView:
        """Rename an owned folder; membership is untouched."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.rename(authenticated, folder_id, name=body.name)

    @folder_router.delete(
        "/v1/folders/{folder_id}",
        status_code=204,
        openapi_extra={"required_scope": "session.write"},
    )
    async def delete_folder(
        folder_id: UUID,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> Response:
        """Delete an owned folder; its conversations return to the unfiled state."""
        await services.folders.delete(authenticated, folder_id)
        return Response(status_code=204)

    @folder_router.put(
        "/v1/sessions/{session_id}/folder",
        openapi_extra={"required_scope": "session.write"},
    )
    async def set_session_folder(
        session_id: UUID,
        body: SetSessionFolderRequest,
        response: Response,
        authenticated: Annotated[Principal, secured("session.write")],
    ) -> SessionView:
        """File a chat conversation in a folder, or unfile it with an explicit null."""
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        return await services.folders.move_session(
            authenticated, session_id, folder_id=body.folder_id
        )

    if settings.thread_folders_api_enabled:
        app.include_router(folder_router)

    @app.get("/health/live", openapi_extra={"required_scope": None})
    async def health_live(response: Response) -> dict[str, str]:
        """Return the process liveness signal without exposing operational detail."""
        if settings.release_id is not None:
            response.headers["X-Veetbot-Release"] = settings.release_id
        return {"status": "ok"}

    @app.get("/health/ready", openapi_extra={"required_scope": None})
    async def health_ready() -> Response:
        """Run the readiness probe and expose only its availability result."""
        try:
            ready = await readiness_probe()
        except Exception as exc:
            # A probe that cannot answer is an unready service, never a third body.
            logger.warning("readiness_probe_failed", extra={"error_class": type(exc).__name__})
            ready = False
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "not_ready"},
            headers=(
                {"X-Veetbot-Release": settings.release_id}
                if settings.release_id is not None
                else None
            ),
        )

    model_settings = getattr(services, "model_settings", None)
    if model_settings is not None:
        app.include_router(model_settings_router(model_settings, secured))
    recall_questions = getattr(services, "recall_questions", None)
    if recall_questions is not None:
        app.include_router(recall_questions_router(recall_questions, secured))
    if settings.email_mode_enabled:
        app.include_router(email_router(services.email, secured))
    if settings.email_mode_enabled and settings.email_unsubscribe_enabled:
        app.include_router(email_subscriptions_router(services.email.subscriptions, secured))
    if settings.call_enabled and services.calls is not None:
        app.include_router(call_router(services.calls, secured))
    if settings.attachment_uploads_enabled:
        app.include_router(attachments_router(services.artifacts, secured))
    task_grants = getattr(services, "browser_task_grants", None)
    if settings.browser_task_grants_enabled and task_grants is not None:
        app.include_router(browser_task_grants_router(task_grants, secured))
    integration_secrets = getattr(services, "integration_secrets", None)
    if settings.integration_secrets_enabled and integration_secrets is not None:
        app.include_router(integration_secrets_router(integration_secrets, secured))
    owner_mcp_servers = getattr(services, "mcp_servers", None)
    if settings.mcp_servers_enabled and owner_mcp_servers is not None:
        app.include_router(mcp_servers_router(owner_mcp_servers, secured))

    return app
