"""Provider-neutral conversation and model protocol types."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_core.domain.policies import TrustLevel

_SAFE_PROVIDER_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SAFE_PROVIDER_PARAMETER = re.compile(r"[A-Za-z0-9_.\[\]-]{1,128}")


def sanitize_provider_code(value: str | None) -> str | None:
    if value is None or _SAFE_PROVIDER_CODE.fullmatch(value):
        return value
    return "provider_error"


def sanitize_provider_parameter(value: str | None) -> str | None:
    if value is None or _SAFE_PROVIDER_PARAMETER.fullmatch(value):
        return value
    return None


class TextPart(BaseModel):
    kind: Literal["text"] = "text"
    text: str


class ImageReferencePart(BaseModel):
    kind: Literal["image"] = "image"
    artifact_id: UUID
    media_type: str
    detail: str = "auto"
    # Server-set facts of an admitted upload (ADR-0120); absent on older events.
    filename: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    page_count: int | None = Field(default=None, ge=0)


class FileReferencePart(BaseModel):
    kind: Literal["file"] = "file"
    artifact_id: UUID
    media_type: str
    filename: str | None = None
    # Server-set facts of an admitted upload (ADR-0120); absent on older events.
    size_bytes: int | None = Field(default=None, ge=0)
    page_count: int | None = Field(default=None, ge=0)


type ContentPart = TextPart | ImageReferencePart | FileReferencePart


class SystemMessage(BaseModel):
    kind: Literal["system"] = "system"
    content: list[ContentPart]
    trust: TrustLevel = TrustLevel.PLATFORM
    source_event_sequence: int | None = Field(default=None, ge=1)


class UserMessage(BaseModel):
    kind: Literal["user"] = "user"
    content: list[ContentPart]
    trust: TrustLevel = TrustLevel.USER
    principal_id: str | None = None
    source_event_sequence: int | None = Field(default=None, ge=1)
    # The envelope source a platform-rendered item names, such as
    # "records.catalog". Absent, it is left out of the serialized item so
    # every existing envelope nonce and prefix hash keeps its bytes.
    source: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # ADR-0324: the owner sent this while the run was working. Left out when
    # false, for the same reason as `source`.
    follow_up: bool = Field(default=False, exclude_if=lambda value: value is False)


class AssistantMessage(BaseModel):
    kind: Literal["assistant"] = "assistant"
    content: list[ContentPart]
    item_index: int = 0
    trust: TrustLevel = TrustLevel.EXTERNAL_UNTRUSTED
    # Runtime provenance for retained output. Older history has no source evidence.
    request_context_trust: TrustLevel | None = Field(default=None, exclude_if=lambda v: v is None)
    source_event_sequence: int | None = Field(default=None, ge=1)


class ToolCallItem(BaseModel):
    kind: Literal["tool_call"] = "tool_call"
    call_id: str
    item_index: int
    name: str
    arguments: dict[str, Any]
    raw_arguments: str
    parse_error: str | None = None
    # Runtime provenance for retained output. Older history has no source evidence.
    request_context_trust: TrustLevel | None = Field(default=None, exclude_if=lambda v: v is None)
    source_event_sequence: int | None = Field(default=None, ge=1)


class MemoryRecallUsage(BaseModel):
    """Builtin-produced counts bound to one exact memory presentation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    trace_id: UUID | None = None
    tokens: int = Field(ge=0, le=2000)
    items: int = Field(ge=0, le=20)
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    # Optional current-search equality key, recomputed from the authoritative
    # trace before it can suppress a redundant whole block during assembly.
    current_evidence_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    ranked_ids: tuple[UUID, ...] | None = Field(default=None, max_length=20)

    returned_ids: tuple[UUID, ...] | None = Field(default=None, max_length=20)

    @field_validator("ranked_ids", "returned_ids")
    @classmethod
    def distinct_ranks(cls, value: tuple[UUID, ...] | None) -> tuple[UUID, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("Recall ranking repeats an original")
        return value


class RecallRankingBlock(BaseModel):
    """One admitted whole block's observed pre-render ranking prefix."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    trace_id: UUID
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    ranked_ids: tuple[UUID, ...] = Field(max_length=20)


class ContextRecallRanking(BaseModel):
    """Content-free assembly observation, never evidence or a visibility grant."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    policy: Literal["assembly-priority@1"] = "assembly-priority@1"
    blocks: tuple[RecallRankingBlock, ...] = Field(max_length=4)
    ranked_ids: tuple[UUID, ...] = Field(max_length=20)

    @model_validator(mode="after")
    def observed_order(self) -> ContextRecallRanking:
        expected = tuple(dict.fromkeys(key for block in self.blocks for key in block.ranked_ids))[
            :20
        ]
        if (
            self.ranked_ids != expected
            or len({block.trace_id for block in self.blocks}) != len(self.blocks)
            or any(len(set(block.ranked_ids)) != len(block.ranked_ids) for block in self.blocks)
        ):
            raise ValueError("Recall assembly ordering is inconsistent")
        return self


class ToolResultItem(BaseModel):
    kind: Literal["tool_result"] = "tool_result"
    call_id: str
    content: list[ContentPart]
    # Canonical content remains available to source receipts and machine callers.
    # Context assembly selects this persisted, same-trust presentation when set.
    context_content: list[ContentPart] | None = None
    memory_recall: MemoryRecallUsage | None = None
    is_error: bool = False
    trust: TrustLevel = TrustLevel.INTERNAL_TOOL
    source_event_sequence: int | None = Field(default=None, ge=1)


class ProviderReasoningItem(BaseModel):
    kind: Literal["provider_reasoning"] = "provider_reasoning"
    item_index: int
    provider: str
    provider_payload: dict[str, Any]
    token_count: int | None = None
    trust_level: TrustLevel = TrustLevel.PLATFORM
    source_event_sequence: int | None = Field(default=None, ge=1)


type ConversationItem = (
    SystemMessage
    | UserMessage
    | AssistantMessage
    | ToolCallItem
    | ToolResultItem
    | ProviderReasoningItem
)


class PendingToolCall(BaseModel):
    call_id: str
    item_index: int
    name: str
    raw_arguments: str
    parse_error: str | None = None


class CostSource(StrEnum):
    PROVIDER_COST_API = "provider_cost_api"
    GENERATION_USAGE = "generation_usage"
    MODEL_CATALOG = "model_catalog"
    DOCS_SNAPSHOT = "docs_snapshot"
    CONFIG_OVERRIDE = "config_override"


class ReasoningSupport(StrEnum):
    NONE = "none"
    NATIVE = "native"
    IN_BAND = "in_band"


class ReasoningEffort(StrEnum):
    """How much a natively reasoning model thinks before answering (ADR-0119)."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class Capability(StrEnum):
    NATIVE_TOOL_CALLING = "native_tool_calling"
    PARALLEL_TOOL_CALLS = "parallel_tool_calls"
    IMAGES = "images"
    AUDIO = "audio"
    FILES = "files"
    REASONING = "reasoning"
    PROVIDER_MANAGED_STATE = "provider_managed_state"
    EXPLICIT_CACHE_CONTROL = "explicit_cache_control"
    STRUCTURED_OUTPUT = "structured_output"
    STREAMING = "streaming"


type CapabilitySet = frozenset[Capability]


class ModelUsage(BaseModel):
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    # The part of cache_write_input_tokens written with the one-hour TTL.
    cache_write_1h_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)
    cost: Decimal = Decimal("0")
    cost_source: CostSource = CostSource.CONFIG_OVERRIDE
    provider: str = "fake"
    model: str = "scripted"


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    STOP_SEQUENCE = "stop_sequence"
    CONTENT_FILTER = "content_filter"
    INCOMPLETE = "incomplete"
    CANCELLED = "cancelled"


class ProviderMetadata(BaseModel):
    """The closed, content-free metadata vocabulary shared by all adapters."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_api: Literal["responses", "messages", "chat_completions"]
    response_id: str | None = None
    request_id: str | None = None
    resolved_model: str | None = None
    previous_response_id: str | None = None
    cache_breakpoints_sent: int = Field(default=0, ge=0)
    cache_breakpoints_dropped: int = Field(default=0, ge=0)


class ModelTurn(BaseModel):
    assistant_messages: list[AssistantMessage] = Field(default_factory=list)
    tool_calls: list[ToolCallItem] = Field(default_factory=list)
    provider_reasoning_items: list[ProviderReasoningItem] = Field(default_factory=list)
    usage: ModelUsage = Field(default_factory=ModelUsage)
    stop_reason: StopReason
    provider_metadata: ProviderMetadata | None = None


class ModelError(BaseModel):
    kind: Literal["transient", "permanent", "protocol"]
    provider: str
    model: str
    attempt_id: UUID
    message: str
    provider_code: str | None = None
    http_status: int | None = None
    provider_parameter: str | None = None

    @field_validator("provider_code")
    @classmethod
    def provider_code_is_safe(cls, value: str | None) -> str | None:
        return sanitize_provider_code(value)

    @field_validator("provider_parameter")
    @classmethod
    def provider_parameter_is_safe(cls, value: str | None) -> str | None:
        return sanitize_provider_parameter(value)


class ModelTransientError(ModelError):
    kind: Literal["transient"] = "transient"
    retry_after: timedelta | None = None
    stream_had_output: bool = False


class ModelPermanentError(ModelError):
    kind: Literal["permanent"] = "permanent"


class ModelProtocolError(ModelError):
    kind: Literal["protocol"] = "protocol"
    detail: str


type ModelFailure = Annotated[
    ModelTransientError | ModelPermanentError | ModelProtocolError,
    Field(discriminator="kind"),
]


class ModelAttempt(BaseModel):
    attempt_id: UUID
    run_id: UUID
    step_number: int
    attempt_number: int
    started_at: datetime


# "1h" asks the provider to keep a cached prefix for an hour; the context engine
# chooses it per session shape (ADR-0132).
type CacheTtl = Literal["default", "1h"]


class CacheBreakpoint(BaseModel):
    boundary: str
    min_tokens: int = 1024
    ttl: CacheTtl = "default"
    # A request's history breakpoint names the index, in its conversation, of the
    # last item the cached prefix includes; None marks the conversation's final block.
    through_item: int | None = Field(default=None, ge=0)
    # Alternative boundary at a user/tool input, eligible for implicit lookback
    # even when a later request no longer carries this explicit marker.
    through_input_item: int | None = Field(default=None, ge=0)


class CacheHints(BaseModel):
    breakpoints: list[CacheBreakpoint] = Field(default_factory=list)
    session_key: str | None = Field(default=None, pattern=r"^session-[0-9a-f]{32}$")


class ModelRequest(BaseModel):
    model_policy: str
    conversation: list[ConversationItem]
    tools: list[Any]
    # None keeps the provider default; synthesis retains schemas for history replay.
    tool_choice: Literal["none"] | None = None
    response_schema: dict[str, Any] | None = None
    temperature: float | None = None
    maximum_output_tokens: int | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    recall_ranking: ContextRecallRanking | None = Field(default=None, exclude=True)
    cache_hints: CacheHints | None = None
    timeout_seconds: float = 600.0
    stream_idle_seconds: float = 60.0
    # None preserves adapter defaults; budgeted maintenance reserves each send.
    maximum_provider_attempts: int | None = Field(default=None, ge=1, le=3, strict=True)
    # None leaves the provider's own default in force.
    reasoning_effort: ReasoningEffort | None = None
    # Ask for a displayable summary of the reasoning, streamed live and never stored.
    reasoning_summary: bool = False


class ModelCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    native_tool_calling: bool = True
    parallel_tool_calls: bool = True
    images: bool = False
    audio: bool = False
    files: bool = False
    reasoning: ReasoningSupport = ReasoningSupport.NONE
    provider_managed_state: bool = False
    explicit_cache_control: bool = False
    structured_output: bool = True
    streaming: bool = True

    def enabled(self) -> CapabilitySet:
        values: set[Capability] = set()
        for capability in Capability:
            if capability is Capability.REASONING:
                if self.reasoning is not ReasoningSupport.NONE:
                    values.add(capability)
                continue
            if bool(getattr(self, capability.value)):
                values.add(capability)
        return frozenset(values)


class ModelLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context_window_tokens: int = Field(default=32768, gt=0)
    max_output_tokens: int = Field(default=4096, gt=0)
    default_output_reserve: int = Field(default=4096, gt=0)
    max_cache_breakpoints: int = Field(default=0, ge=0)
    max_tool_count: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_composed_limits(self) -> ModelLimits:
        if self.default_output_reserve > self.max_output_tokens:
            raise ValueError("default output reserve exceeds maximum output tokens")
        if self.max_output_tokens > self.context_window_tokens:
            raise ValueError("maximum output tokens exceed context window")
        return self


class ModelPricing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_per_mtok: Decimal = Field(default=Decimal("0"), ge=0)
    cached_input_per_mtok: Decimal = Field(default=Decimal("0"), ge=0)
    cache_write_per_mtok: Decimal | None = Field(default=None, ge=0)
    cache_write_1h_per_mtok: Decimal | None = Field(default=None, ge=0)
    output_per_mtok: Decimal = Field(default=Decimal("0"), ge=0)
    reasoning_per_mtok: Decimal | None = Field(default=None, ge=0)
    reasoning_priced_separately: bool = False
    source: CostSource = CostSource.MODEL_CATALOG
    effective_at: datetime | None = None


class ResolvedModel(BaseModel):
    provider: str
    model: str
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    limits: ModelLimits = Field(default_factory=ModelLimits)
    pricing: ModelPricing = Field(default_factory=ModelPricing)
    credential_ref: str = "fake"
    policy_name: str = "balanced"
    resolved_at: datetime
    display_name: str | None = None
    reasoning_efforts: tuple[ReasoningEffort, ...] = ()


class ProviderPin(BaseModel):
    run_id: UUID
    provider: str
    model: str
    registry_version: str
    pinned_at: datetime


class ModelEventBase(BaseModel):
    attempt_id: UUID
    run_id: UUID
    step_number: int
    sequence: int


class TextDeltaEvent(ModelEventBase):
    kind: Literal["text_delta"] = "text_delta"
    item_index: int
    text: str


class ReasoningDeltaEvent(ModelEventBase):
    kind: Literal["reasoning_delta"] = "reasoning_delta"
    item_index: int
    text: str
    is_summary: bool


class ToolCallDeltaEvent(ModelEventBase):
    kind: Literal["tool_call_delta"] = "tool_call_delta"
    item_index: int
    call_id: str | None
    name: str | None
    arguments_delta: str


class UsageEvent(ModelEventBase):
    kind: Literal["usage"] = "usage"
    usage: ModelUsage
    is_final: Literal[False] = False


class ModelCompletedEvent(ModelEventBase):
    kind: Literal["completed"] = "completed"
    turn: ModelTurn
    stop_reason: StopReason
    stop_sequence: str | None = None
    # Adapter-level retries made before any output (model-gateway.md, ADR-0131).
    internal_retry_count: int = Field(default=0, ge=0)


class ModelFailedEvent(ModelEventBase):
    kind: Literal["failed"] = "failed"
    error: ModelFailure
    partial_turn: ModelTurn | None = None


type ModelEvent = (
    TextDeltaEvent
    | ReasoningDeltaEvent
    | ToolCallDeltaEvent
    | UsageEvent
    | ModelCompletedEvent
    | ModelFailedEvent
)


class ScriptedToolCall(BaseModel):
    name: str
    arguments: dict[str, Any] | str
    call_id: str | None = None


class ScriptedTurn(BaseModel):
    text: str = ""
    reasoning: str = ""
    # A reasoning provider returns an opaque block the next request must carry
    # back. Scripting one is opt-in so existing turns keep no continuation.
    provider_reasoning_payload: dict[str, Any] | None = None
    tool_calls: list[ScriptedToolCall] = Field(default_factory=list)
    stop_reason: StopReason = StopReason.END_TURN
    usage: ModelUsage | None = None
    fail_with: ModelFailure | None = None
    delay_ms: int = 0
    context_contains: str | None = None


class FakeModelScript(BaseModel):
    turns: list[ScriptedTurn]
    compaction_turns: list[ScriptedTurn] = Field(default_factory=list, exclude_if=lambda v: not v)
    on_exhausted: Literal["error", "repeat_last"] = "error"
