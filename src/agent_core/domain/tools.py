"""Tool declarations, invocation state, and pipeline outcomes."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, PlainSerializer, model_validator

from agent_core.domain.browser import BrowserDispatchConstraint
from agent_core.domain.messages import ContentPart, MemoryRecallUsage, ToolResultItem
from agent_core.domain.policies import (
    ExecutionTarget,
    IdempotencyClass,
    MCPRequestConstraint,
    PolicyDecision,
    RiskLevel,
    SideEffectClass,
    TrustLevel,
)

if TYPE_CHECKING:
    from agent_core.domain.agents import Principal


class ToolKind(StrEnum):
    CAPABILITY = "capability"
    CONTROL = "control"


class ToolSource(StrEnum):
    BUILTIN = "builtin"
    MCP = "mcp"
    DEVICE = "device"
    SANDBOX = "sandbox"


def _sorted_scopes(scopes: set[str]) -> list[str]:
    return sorted(scopes)


# A set iterates in an order that depends on the process's hash seed and on how
# it was built, and every copy or reload rebuilds it. Its JSON form is sorted
# because the frozen prefix and tool schema hashes are taken over JSON dumps
# (ADR-0134).
ScopeSet = Annotated[set[str], PlainSerializer(_sorted_scopes, when_used="json")]


class ToolSpec(BaseModel):
    name: str
    version: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    side_effect: SideEffectClass
    risk: RiskLevel
    idempotency: IdempotencyClass
    required_scopes: ScopeSet = Field(default_factory=set)
    timeout_seconds: int
    maximum_output_bytes: int
    allow_parallel: bool
    prevent_replay_after_dispatch: bool = Field(default=False, exclude_if=lambda value: not value)
    kind: ToolKind = ToolKind.CAPABILITY
    target_kind: str = "in_process"
    output_trust: TrustLevel
    source: ToolSource = ToolSource.BUILTIN
    server_id: str | None = None
    device_id: str | None = None
    deprecated: bool = False
    model_visible: bool = True

    @property
    def recovery_idempotency(self) -> IdempotencyClass:
        """A private read can start local work that needs a definitive acknowledgement."""
        return (
            IdempotencyClass.NON_IDEMPOTENT
            if self.prevent_replay_after_dispatch
            else self.idempotency
        )


def deferred_definition_text(spec: ToolSpec) -> str:
    """The definition a deferred tool's one-line index entry abbreviates (ADR-0258).

    An invalid call through ``tool.call`` answers with it, and the context
    builder keeps a definition answer whole by recognizing exactly this text.
    """

    schema = json.dumps(
        spec.input_schema, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return f"Definition of {spec.name}.\nDescription: {spec.description}\nInput schema: {schema}"


class ToolFailureKind(StrEnum):
    INVALID_ARGUMENTS = "invalid_arguments"
    NOT_FOUND = "not_found"
    PERMISSION = "permission"
    TIMEOUT = "timeout"
    OUTPUT_TOO_LARGE = "output_too_large"
    OUTPUT_INVALID = "output_invalid"
    UPSTREAM_ERROR = "upstream_error"
    TRANSPORT = "transport"
    OUTCOME_UNKNOWN = "outcome_unknown"
    INTERNAL = "internal"


class ToolFailure(BaseModel):
    kind: ToolFailureKind
    reason_code: str
    detail: str
    retryable: bool
    external_text: str | None = None


class ToolResult(BaseModel):
    ok: bool
    content: list[ContentPart]
    # Set only by the pipeline, never accepted from an upstream tool.
    context_content: list[ContentPart] | None = Field(default=None, exclude=True)
    memory_recall: MemoryRecallUsage | None = Field(default=None, exclude=True)
    structured: dict[str, Any] | None = None
    artifacts: list[Any] = Field(default_factory=list)
    failure: ToolFailure | None = None
    output_trust: TrustLevel | None = None
    metrics: dict[str, int] = Field(default_factory=dict)
    # ADR-0130: a digest the platform computes from what a successful result
    # observed. The loop breaker reads it; it is never model-visible and never
    # serialized, so no stored result or event carries it.
    evidence_key: str | None = Field(default=None, exclude=True, max_length=64)

    @model_validator(mode="after")
    def success_and_failure_are_consistent(self) -> ToolResult:
        if self.ok == (self.failure is not None):
            raise ValueError("successful results have no failure; failed results require one")
        return self


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    invocation_id: UUID
    call_id: str
    run_id: UUID
    session_id: UUID
    tenant_id: str
    principal: Principal
    step_number: int
    attempt_number: int
    lease_epoch: int
    idempotency_key: str
    deadline_at: datetime
    timeout_seconds: float
    maximum_output_bytes: int
    target: ExecutionTarget
    workspace: object | None
    artifacts: object
    credentials: object
    bridge_dispatch: object | None
    working_state: dict[str, Any]
    # Kept structural here to preserve the domain-to-ports dependency boundary;
    # runtime construction supplies an object satisfying CancellationToken.
    cancellation: object
    mark_effect_sent: Callable[[], Awaitable[None]]
    job_model: object | None = None
    loaded_skills: tuple[dict[str, Any], ...] = ()
    available_tools: frozenset[str] = frozenset()
    origin_trust: TrustLevel = TrustLevel.EXTERNAL_UNTRUSTED
    argument_trust: dict[str, TrustLevel] = field(default_factory=dict)
    run_kind: str = "interactive"
    # The pinned run's own deadline, if any. `deadline_at` bounds one call; a
    # resource the whole run attempt holds, such as a hosted browser lease, is
    # bounded by this instead. Trusted runtime state, never a model argument.
    run_deadline_at: datetime | None = None
    # ADR-0129: the constraint a standing or task grant attached when it
    # authorized this call. Trusted runtime state, never a model argument.
    dispatch_constraint: BrowserDispatchConstraint | None = None
    # ADR-0344: the request approval that authorized this job call, if one did.
    # Trusted runtime state, never a model argument.
    request_approval_id: UUID | None = None
    owner_call_brief: str | None = field(default=None, repr=False)
    owner_call_expires_at: datetime | None = None
    # The last dispatch gate compares this grant's seed with admitted owner inputs.
    owner_call_seed_sequence: int | None = None
    # The event-loop time at which the pipeline stops this call. `timeout_seconds`
    # was measured before the call's pre-effect work, so a tool that must finish
    # inside the limit counts down to this instead. Trusted runtime state.
    monotonic_deadline: float | None = None
    # Owner-authorized previews bind the executing transport to the admitted catalog.
    required_mcp_catalog_hash: str | None = None
    required_mcp_signed_in_at: datetime | None = None
    required_mcp_request: MCPRequestConstraint | None = None


class ToolOutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"
    UNCERTAIN = "uncertain"


class ToolOutcome(BaseModel):
    status: ToolOutcomeStatus
    action: str
    reason_code: str
    message: str
    retryable: bool
    remediation: Literal["none", "modify_arguments", "request_approval"]


class ToolInvocationStatus(StrEnum):
    PROPOSED = "PROPOSED"
    AUTHORIZED = "AUTHORIZED"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    DENIED = "DENIED"
    UNCERTAIN = "UNCERTAIN"


ALLOWED_TOOL_TRANSITIONS: dict[ToolInvocationStatus, frozenset[ToolInvocationStatus]] = {
    ToolInvocationStatus.PROPOSED: frozenset(
        {
            ToolInvocationStatus.AUTHORIZED,
            ToolInvocationStatus.WAITING_FOR_APPROVAL,
            ToolInvocationStatus.DENIED,
        }
    ),
    ToolInvocationStatus.AUTHORIZED: frozenset(
        {ToolInvocationStatus.RUNNING, ToolInvocationStatus.WAITING_FOR_APPROVAL}
    ),
    ToolInvocationStatus.WAITING_FOR_APPROVAL: frozenset(
        {ToolInvocationStatus.AUTHORIZED, ToolInvocationStatus.DENIED}
    ),
    ToolInvocationStatus.RUNNING: frozenset(
        {
            ToolInvocationStatus.RUNNING,
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.UNCERTAIN,
        }
    ),
    ToolInvocationStatus.SUCCEEDED: frozenset(),
    ToolInvocationStatus.FAILED: frozenset(),
    ToolInvocationStatus.DENIED: frozenset(),
    ToolInvocationStatus.UNCERTAIN: frozenset(),
}


class ToolInvocation(BaseModel):
    id: UUID
    run_id: UUID
    session_id: UUID
    step_number: int
    call_id: str
    tool_name: str
    tool_version: str
    tool_source: ToolSource = ToolSource.BUILTIN
    server_id: str | None = None
    idempotency_class: IdempotencyClass = IdempotencyClass.READ_ONLY
    side_effect: SideEffectClass
    risk: RiskLevel
    attempt_number: int = 1
    status: ToolInvocationStatus
    raw_arguments: str
    normalized_arguments: dict[str, Any] | None = None
    normalized_arguments_hash: str | None = None
    effective_arguments_hash: str | None = None
    idempotency_key: str
    effect_sent_at: datetime | None = None
    suspended_kind: str | None = None
    suspended_ref: str | None = None
    output_bytes: int | None = None
    truncated: bool = False
    artifact_id: UUID | None = None
    origin_trust: TrustLevel = TrustLevel.EXTERNAL_UNTRUSTED
    parallel_group: UUID | None = None
    outcome: ToolOutcome | None = None
    policy_decision: PolicyDecision | None = None
    structured_result: dict[str, Any] | None = None
    result_item: ToolResultItem | None = None
    created_at: datetime
    updated_at: datetime
