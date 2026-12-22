"""Durable approval requests and guarded resolution outcomes."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_core.domain.browser_request_grants import BrowserRequestGrantOffer
from agent_core.domain.browser_task_grants import (
    RESEARCH_NOT_COVERED_REASONS,
    BrowserTaskGrantOffer,
    TaskGrantNotCovered,
)
from agent_core.domain.job_request_grants import JobRequestGrantOffer
from agent_core.domain.magicpath_request_grants import MagicPathRequestGrantOffer
from agent_core.domain.policies import ActionKind, PolicyDecision, RiskLevel
from agent_core.domain.script_request_grants import ScriptRequestGrantOffer


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class ApprovalResolutionType(StrEnum):
    APPROVE_ONCE = "approve_once"
    # ADR-0129: approve the pending browser action once and create a
    # session-bound task grant from the approval's offer.
    APPROVE_FOR_TASK = "approve_for_task"
    # ADR-0302: approve the pending browser action and allow the rest of the
    # request on the chat's signed-in website; the approval is the grant.
    APPROVE_FOR_REQUEST = "approve_for_request"
    DENY = "deny"


# Resolutions that approve the pending action. Every other resolution denies.
APPROVING_RESOLUTIONS = frozenset(
    {
        ApprovalResolutionType.APPROVE_ONCE,
        ApprovalResolutionType.APPROVE_FOR_TASK,
        ApprovalResolutionType.APPROVE_FOR_REQUEST,
    }
)


def approval_status_for(resolution: ApprovalResolutionType) -> ApprovalStatus:
    """The stored status a resolution produces (ADR-0129: both approvals approve)."""

    return ApprovalStatus.APPROVED if resolution in APPROVING_RESOLUTIONS else ApprovalStatus.DENIED


def approval_resolution_document(
    resolution: ApprovalResolutionType, reason: str | None, task_grant_id: UUID | None
) -> dict[str, Any]:
    """The persisted resolution record; only a task approval names its grant."""

    document: dict[str, Any] = {"resolution": resolution.value, "reason": reason}
    if task_grant_id is not None:
        document["task_grant_id"] = str(task_grant_id)
    return document


class ApprovalResolutionState(StrEnum):
    APPLIED = "applied"
    ALREADY_RESOLVED_IDENTICALLY = "already_resolved_identically"
    ALREADY_RESOLVED_DIFFERENTLY = "already_resolved_differently"


class ApprovalRequest(BaseModel):
    id: UUID
    tenant_id: str
    principal_id: str
    session_id: UUID
    run_id: UUID
    action_kind: ActionKind
    action_id: UUID
    tool_invocation_id: UUID | None = None
    status: ApprovalStatus
    action_summary: str
    tool_name: str | None = None
    arguments: dict[str, Any]
    # SHA-256 of each argument the view truncated for length, so a client holding
    # the original can still verify it exactly. Absent for short and for
    # sensitivity-redacted values. Older records carry none.
    argument_digests: dict[str, str] = Field(default_factory=dict)
    normalized_arguments_hash: str
    required_scopes: set[str]
    agent_version: str
    risk: RiskLevel
    policy_reason: str
    policy_reason_text: str | None = None
    policy_decision: PolicyDecision
    policy_version: str
    revalidated_policy_version: str | None = None
    resolution: ApprovalResolutionType | None = None
    resolution_reason: str | None = None
    expires_at: datetime | None = None
    created_at: datetime
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    # ADR-0129: the server-authored task-grant offer shown on a browser.act
    # card, why the session's active grant did not cover the action, and the
    # grant an approve_for_task resolution created. Older records carry none.
    task_grant_offer: BrowserTaskGrantOffer | None = None
    task_grant_not_covered: TaskGrantNotCovered | None = None
    task_grant_id: UUID | None = None
    # ADR-0302: the request-approval offer on a browser.act card. Older
    # records carry none.
    request_grant_offer: BrowserRequestGrantOffer | None = None
    request_offer_refused: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # ADR-0344: the request-approval offer on a job card. Older records carry none.
    job_request_grant_offer: JobRequestGrantOffer | None = None
    # The Apple card echoes tool_name from this wire field for both script
    # (ADR-0342) and MagicPath (ADR-0358) request offers.
    script_request_grant_offer: ScriptRequestGrantOffer | MagicPathRequestGrantOffer | None = None
    # ADR-0263: why research authorization refused the action, from a closed
    # content-free list. Stored for diagnosis; responses do not carry it.
    research_not_covered: str | None = None

    @field_validator("request_offer_refused")
    @classmethod
    def request_offer_reason_is_closed(cls, value: str | None) -> str | None:
        if (
            value is not None
            and value not in RESEARCH_NOT_COVERED_REASONS
            and value
            not in {
                "ineligible",
                "disabled",
                "unavailable",
                "link_outside_origin",
                "form_outside_origin",
            }
        ):
            raise ValueError("request offer reason is not in the closed list")
        return value

    @field_validator("research_not_covered")
    @classmethod
    def research_reason_is_closed(cls, value: str | None) -> str | None:
        if value is not None and value not in RESEARCH_NOT_COVERED_REASONS:
            raise ValueError("research reason is not in the closed list")
        return value


class ApprovalPresentation(BaseModel):
    """How a tool describes a pending action on its approval card (ADR-0129).

    ``summary`` holds only server-authored words and trusted values; page or
    model text appears only in ``arguments``. An offer lets the owner allow
    the task, not just the action.
    """

    model_config = ConfigDict(frozen=True)

    summary: str
    arguments: dict[str, Any]
    task_grant_offer: BrowserTaskGrantOffer | None = None
    request_grant_offer: BrowserRequestGrantOffer | None = None
    request_offer_refused: str | None = Field(default=None, exclude_if=lambda value: value is None)
    job_request_grant_offer: JobRequestGrantOffer | None = None


class ApprovalResolutionOutcome(BaseModel):
    state: ApprovalResolutionState
    approval: ApprovalRequest


class ApprovalCursor(BaseModel):
    """Repository-level keyset cursor after API decoding."""

    created_at: datetime
    id: UUID
