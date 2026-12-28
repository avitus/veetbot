"""Policy vocabulary and deterministic decision inputs."""

from __future__ import annotations

from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_core.domain.browser import BrowserDispatchConstraint


class TrustLevel(StrEnum):
    PLATFORM = "platform"
    TRUSTED_CONFIGURATION = "trusted_configuration"
    USER = "user"
    INTERNAL_TOOL = "internal_tool"
    EXTERNAL_UNTRUSTED = "external_untrusted"
    MEMORY = "memory"
    KNOWLEDGE = "knowledge"


class SideEffectClass(StrEnum):
    NONE = "none"
    WORKSPACE_READ = "workspace_read"
    WORKSPACE_WRITE = "workspace_write"
    NETWORK_READ = "network_read"
    CODE_EXECUTION = "code_execution"
    PACKAGE_INSTALL = "package_install"
    SANDBOX_NETWORK = "sandbox_network"
    EXTERNAL_MESSAGE = "external_message"
    EXTERNAL_WRITE = "external_write"
    EXTERNAL_DELETE = "external_delete"
    FINANCIAL = "financial"
    PUBLICATION = "publication"
    CREDENTIAL_ACCESS = "credential_access"
    HOST_ACCESS = "host_access"
    PRIVILEGED = "privileged"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class IdempotencyClass(StrEnum):
    READ_ONLY = "read_only"
    IDEMPOTENT = "idempotent"
    CONDITIONALLY_IDEMPOTENT = "conditionally_idempotent"
    NON_IDEMPOTENT = "non_idempotent"


class ExecutionTarget(BaseModel):
    kind: str
    isolated: bool
    network_enabled: bool
    device_id: str | None = None
    server_id: str | None = None


class PolicyDecisionType(StrEnum):
    ALLOW = "allow"
    ALLOW_WITH_MODIFICATIONS = "allow_with_modifications"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class PolicyDecisionRank(IntEnum):
    ALLOW = 0
    ALLOW_WITH_MODIFICATIONS = 1
    REQUIRE_APPROVAL = 2
    DENY = 3


# Restrictiveness is a total ordering; combination is `max` by rank.
POLICY_DECISION_RANK: dict[PolicyDecisionType, PolicyDecisionRank] = {
    PolicyDecisionType.ALLOW: PolicyDecisionRank.ALLOW,
    PolicyDecisionType.ALLOW_WITH_MODIFICATIONS: PolicyDecisionRank.ALLOW_WITH_MODIFICATIONS,
    PolicyDecisionType.REQUIRE_APPROVAL: PolicyDecisionRank.REQUIRE_APPROVAL,
    PolicyDecisionType.DENY: PolicyDecisionRank.DENY,
}


class PolicyCondition(StrEnum):
    PATH_INSIDE_WORKSPACE = "path_inside_workspace"
    HOST_ON_ALLOWLIST = "host_on_allowlist"
    TARGET_ISOLATED = "target_isolated"
    BOUNDED_BROWSER_SCROLL = "bounded_browser_scroll"


class HardlineRuleKind(StrEnum):
    SIDE_EFFECT = "side_effect"
    COMMAND_REGEX = "command_regex"
    PROTECTED_PATH = "protected_path"
    NETWORK_RANGE = "network_range"
    TRUST_FLOW = "trust_flow"


class ActionKind(StrEnum):
    TOOL_CALL = "tool_call"
    MEMORY_WRITE = "memory_write"
    SKILL_AUTHORING = "skill_authoring"
    ARTIFACT_EXPORT = "artifact_export"


class ProposedAction(BaseModel):
    kind: ActionKind
    action_id: UUID
    tenant_id: str
    session_id: UUID
    run_id: UUID
    step_number: int
    name: str
    version: str | None = None
    summary: str
    side_effect: SideEffectClass
    risk: RiskLevel
    idempotency: IdempotencyClass
    required_scopes: set[str] = Field(default_factory=set)
    arguments: dict[str, Any]
    normalized_arguments_hash: str
    argument_trust: dict[str, TrustLevel] = Field(default_factory=dict)
    origin_trust: TrustLevel
    # Trusted pipeline fact, distinct from the taint introduced by later tool results.
    newest_user_trust: TrustLevel | None = None
    # The owner explicitly submitted this draft for one approval (ADR-0362).
    submitted_skill_draft: bool = Field(default=False, exclude_if=lambda value: not value)
    target: ExecutionTarget
    evaluated_at: datetime


class PolicyDecision(BaseModel):
    decision: PolicyDecisionType
    reason_code: str
    explanation: str
    modified_arguments: dict[str, Any] | None = None
    policy_version: str
    # ADR-0260: the trust overlay, not the class's own row, raised this
    # decision to approval. Older stored decisions carry none.
    untrusted_escalation: bool = False


class AdvisoryVerdictType(StrEnum):
    """What an advisor may say. There is no allow: an advisor can only escalate."""

    ABSTAIN = "abstain"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class AdvisoryVerdict(BaseModel):
    """A verdict with the identifiers of the signals that fired; it carries no content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: AdvisoryVerdictType
    signals: tuple[str, ...] = ()
    advisor_version: str = Field(min_length=1, max_length=128)


class MCPRequestConstraint(BaseModel):
    """The exact session message and deadline that authorize an MCP dispatch."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    event_id: int
    expires_at: datetime


class StandingAuthorization(BaseModel):
    """Auditable authority that may satisfy an approval-required decision."""

    allowed: bool
    reason_code: str = Field(min_length=1, max_length=128)
    authorization_kind: str | None = Field(default=None, min_length=1, max_length=128)
    authorization_ref: str | None = Field(default=None, min_length=1, max_length=255)
    # ADR-0129: what the runtime rechecks before a grant-authorized dispatch,
    # which use of the grant this was, and the approval view of the action.
    dispatch_constraint: BrowserDispatchConstraint | None = None
    required_mcp_signed_in_at: datetime | None = None
    required_mcp_request: MCPRequestConstraint | None = None
    owner_call_brief: str | None = Field(default=None, max_length=4000, repr=False)
    owner_call_expires_at: datetime | None = None
    use_ordinal: int | None = Field(default=None, ge=1)
    authorization_view: dict[str, Any] | None = None

    @model_validator(mode="after")
    def allowed_authority_has_auditable_evidence(self) -> StandingAuthorization:
        if self.allowed and (self.authorization_kind is None or self.authorization_ref is None):
            raise ValueError("allowed standing authority requires audit evidence")
        if (self.owner_call_brief is None) != (self.owner_call_expires_at is None):
            raise ValueError("an explicit call brief requires its consent deadline")
        if not self.allowed and (
            self.dispatch_constraint is not None
            or self.required_mcp_signed_in_at is not None
            or self.required_mcp_request is not None
            or self.owner_call_brief is not None
            or self.use_ordinal is not None
            or self.authorization_view is not None
        ):
            raise ValueError("a denial carries no constraint, use, or authorized view")
        return self


class AuthorizationTurn(BaseModel):
    """What a standing authorizer may know about the run's active turn (ADR-0129).

    The executor computes it from the checkpoint: the trust of the newest user
    message, and the unwrapped name of every tool call since that message,
    including the other calls of the current step.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    newest_user_trust: TrustLevel
    tool_names: frozenset[str] = frozenset()
    # ADR-0213: the owner's own words anywhere in the conversation, and whether
    # any earlier or current item came from outside the owner.
    owner_texts: tuple[str, ...] = ()
    conversation_untrusted: bool = False
    # Current-turn lookups can be necessary to establish a private destination.
    earlier_turn_untrusted: bool = False
    # Upload ownership does not establish who authored the attachment content.
    conversation_has_user_attachments: bool = False
    # Compaction dropped earlier items, so the two flags above cannot vouch for them.
    conversation_compacted: bool = False
    # ADR-0363: the executor checked the chat's sources for this mailbox operation.
    private_mailbox_server: str | None = None
    project_table_sources_only: bool = False
    # A contextual risk flagged by a tool.call in this owner turn can only restrict consent.
    review_effects: frozenset[SideEffectClass] = frozenset()


class PolicyRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    side_effect: SideEffectClass
    decision: PolicyDecisionType
    condition: PolicyCondition | None = None
    otherwise: PolicyDecisionType | None = None


class ToolPolicyRule(BaseModel):
    """A matrix entry keyed on one tool name instead of a side-effect class.

    The side-effect matrix stays total: an entry decides for the one tool it
    names, and every other tool in the class keeps the class's decision. A
    profile uses one for a tool whose own mechanism already carries the control
    the class demands.

    `human_confirms_arguments` is a separate, explicit claim: this tool shows
    the arguments to the human who completes the action, so the argument half of
    the trust overlay would refuse what that human is looking at. Only a rule
    declaring it gets that suppression, apart from the explicitly permitted
    bounded-scroll gesture (ADR-0168). The origin half always applies and
    follows the trust table's "May authorize" column, which is defense in depth
    rather than a containment boundary: origin trust is scoped to the active
    turn, so it does not survive the next user message.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(min_length=1, max_length=96)
    decision: PolicyDecisionType
    condition: PolicyCondition | None = None
    otherwise: PolicyDecisionType | None = None
    human_confirms_arguments: bool = False


class HardlineRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    kind: HardlineRuleKind
    applies_to: tuple[SideEffectClass, ...]
    message_code: str
    near_miss: str
    pattern: str | None = None
    paths: tuple[str, ...] = ()
    cidrs: tuple[str, ...] = ()
    source: str | None = None


class LoadedRuleset(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str
    profile_name: str
    profile_sha256: str
    hardline_sha256: str
    rules: tuple[PolicyRule, ...]
    tool_rules: tuple[ToolPolicyRule, ...] = ()
    hardline: tuple[HardlineRule, ...]
    default_effect: PolicyDecisionType
    unknown_tool_decision: PolicyDecisionType
    external_untrusted_requires_approval: bool = True
    self_approval_enabled: bool = True
    # The advisory layer enforces only when the profile says so; the value is
    # part of the hashed document, so enforcing is visible in `policy_version`.
    advisory_enabled: bool = False
    approval_expiry_seconds: tuple[tuple[RiskLevel, int], ...]


class PolicyProfileRecord(BaseModel):
    policy_version: str
    profile_name: str
    profile_sha256: str
    hardline_sha256: str
    rule_count: int
    loaded_at: datetime
    loaded_by: str
