"""The single Milestone 1 tool invocation pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol, cast
from uuid import UUID

from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.approval_copy import approval_reason, generic_action_summary
from agent_core.domain.approvals import ApprovalPresentation, ApprovalRequest, ApprovalStatus
from agent_core.domain.argument_views import approval_argument_digests, approval_argument_view
from agent_core.domain.artifacts import ArtifactOrigin
from agent_core.domain.browser_act_views import (
    RESEARCH_AUTHORIZATION_KIND,
    RESEARCH_REASON_PREFIX,
    TASK_GRANT_AUTHORIZATION_KIND,
)
from agent_core.domain.browser_diagnostics import (
    BrowserDiagnostics,
    browser_failure_category,
    browser_phase,
    browser_phase_call,
    collect_browser_diagnostics,
)
from agent_core.domain.browser_projection import browser_context_projection
from agent_core.domain.browser_request_grants import BrowserRequestGrantOffer
from agent_core.domain.browser_task_grants import (
    RESEARCH_NOT_COVERED_REASONS,
    TASK_GRANT_NOT_COVERED_REASONS,
    BrowserTaskGrantOffer,
    TaskGrantNotCovered,
)
from agent_core.domain.calls import (
    CALL_AWAITING_ADMISSION,
    CALL_DISPATCH_INTERRUPTED,
    OWNER_CALL_AUTHORIZATION_KIND,
    CallRecord,
)
from agent_core.domain.captures import (
    CAPTURE_METADATA_KEY,
    CAPTURE_READER_TOOL_NAME,
    CaptureSections,
    capture_text,
    reader_call,
)
from agent_core.domain.delegations import Delegation, DelegationRequest
from agent_core.domain.devices import FOLDER_WRITE_NAME, folder_permission
from agent_core.domain.email_subscriptions import UNSUBSCRIBE_TARGET_KIND
from agent_core.domain.errors import (
    ApprovalRequiredError,
    BudgetExceededError,
    ChildRunRequiredError,
    ConflictError,
    DatabaseCapacityError,
    DelegationValidationError,
    NotFoundError,
    RunCancelledError,
    ToolStatementNotGroundedError,
    ToolTrustRejectedError,
    ToolValidationError,
    UserInputRequiredError,
    WorkspaceEscape,
)
from agent_core.domain.events import (
    BRIDGED_CALL_ID_PREFIX,
    TOOL_CALL_DENIED_PAYLOAD_VERSION,
    EventEnvelope,
    NewEvent,
)
from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.failures import log_context, log_failure
from agent_core.domain.job_request_grants import (
    JOB_REQUEST_GRANT_AUTHORIZATION_KIND,
    JobRequestGrantOffer,
)
from agent_core.domain.magicpath_request_grants import MAGICPATH_TOOLS, MagicPathRequestGrantOffer
from agent_core.domain.mcp import is_email_server_id
from agent_core.domain.memory import (
    _RECALL_FUNCTION_WORDS,
    MINIMUM_LEXICAL_TERM_LENGTH,
    lexical_tokens,
)
from agent_core.domain.messages import (
    AssistantMessage,
    ContentPart,
    FileReferencePart,
    ImageReferencePart,
    TextPart,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.persistence import WorkerLease
from agent_core.domain.policies import (
    POLICY_DECISION_RANK,
    ActionKind,
    AuthorizationTurn,
    ExecutionTarget,
    IdempotencyClass,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run, RunCheckpoint, Step
from agent_core.domain.skills import LoadedSkillBody, skill_draft_call_id
from agent_core.domain.tool_output import content_bytes, output_excerpt
from agent_core.domain.tools import (
    ToolExecutionContext,
    ToolFailure,
    ToolFailureKind,
    ToolInvocation,
    ToolInvocationStatus,
    ToolKind,
    ToolOutcome,
    ToolOutcomeStatus,
    ToolResult,
    ToolSource,
    ToolSpec,
    deferred_definition_text,
)
from agent_core.mcp.configuration import is_email_attachment_tool
from agent_core.policy.revalidation import revalidation_denial_reason
from agent_core.ports.artifacts import ArtifactWriterProvider
from agent_core.ports.credentials import CredentialResolver, UnavailableCredentialResolver
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.dispatch import CancellationToken
from agent_core.ports.execution import WorkspaceFactory
from agent_core.ports.live_events import LiveEventBroadcaster
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory
from agent_core.ports.policies import PolicyEngine, StandingAuthorizer
from agent_core.ports.repositories import ToolInvocationRepository
from agent_core.ports.tools import Tool, ToolRegistry
from agent_core.tools.browser_progress import publish_browser_progress
from agent_core.tools.context_update import WORKING_STATE_TOOL_NAME
from agent_core.tools.delegate_run import DELEGATE_RUN_TOOL_NAME
from agent_core.tools.export_continuation import complete_export, continuation_hint
from agent_core.tools.messages import message_for
from agent_core.tools.skill_load import SKILL_LOAD_TOOL_NAME
from agent_core.tools.skill_manage import SKILL_MANAGE_TOOL_NAME
from agent_core.tools.tool_call import (
    TOOL_CALL_INPUT_SCHEMA,
    TOOL_CALL_TOOL_NAME,
    resolve_deferred_target,
)
from agent_core.tools.validation import (
    argument_failure_fields,
    validate_and_normalize,
    validate_output,
)

logger = logging.getLogger(__name__)

PIPELINE_STEP_SEQUENCE = tuple(range(1, 15))
_BRIDGE_APPROVAL = "bridge_approval"
_BRIDGE_REPLAY = "bridge_replay"
# Builtins whose constructed target dials out; each kind is pinned at registration.
_NETWORK_TARGET_KINDS = frozenset({"web_provider", "browser_provider", UNSUBSCRIBE_TARGET_KIND})


class DelegationStarter(Protocol):
    """Materialize one delegation for a suspending delegate.run invocation."""

    async def materialize(
        self,
        *,
        request: DelegationRequest,
        run: Run,
        agent: AgentSpec,
        principal: Principal,
        invocation: ToolInvocation,
        pinned_tools: Mapping[str, ToolSpec],
        lease: WorkerLease | None = None,
    ) -> Delegation: ...


# The helpers moved to the domain so the policy package can use them; these names
# remain for the modules and tests that read them from here.
_approval_argument_view = approval_argument_view
_approval_argument_digests = approval_argument_digests
# No model-callable tool reads a capture back (tool-system.md); a marker that
# only names the artifact sent a model hunting for it in the sandbox (ADR-0260).
_CAPTURE_NOTE = ", kept for the owner; no tool, sandbox or workspace can open it"


def _reader_note(artifact_id: UUID, sections: int) -> str:
    """ADR-0261: the marker is the reader's advertisement, so it prints the call."""

    call = reader_call(artifact_id)
    return f', {sections} sections; read one with tool.call {call}, or pass "find" to search it'


def _capture_reader_reachable(checkpoint: RunCheckpoint, agent: AgentSpec) -> bool:
    """Whether this run can call artifact.read_capture through tool.call."""

    return all(
        name in checkpoint.pinned_tool_specs and name in agent.enabled_tools
        for name in (CAPTURE_READER_TOOL_NAME, TOOL_CALL_TOOL_NAME)
    )


class _UnavailableCollaborator:
    def __getattr__(self, name: str) -> object:
        raise RuntimeError(f"collaborator {name!r} is unavailable in the Milestone 1 tier")


class ToolRecoveryAction(StrEnum):
    RETURN_OUTCOME = "return_outcome"
    RESUME_AUTHORIZATION = "resume_authorization"
    RESUME_APPROVAL = "resume_approval"
    REEXECUTE = "reexecute"
    REPLAY_IDEMPOTENCY_KEY = "replay_idempotency_key"
    MARK_UNCERTAIN = "mark_uncertain"


@dataclass(slots=True)
class _KeyLockEntry:
    lock: asyncio.Lock
    users: int = 0


@dataclass(frozen=True, slots=True)
class PipelineTrace:
    run_id: UUID
    call_id: str
    tool_name: str
    tool_source: ToolSource
    steps: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _PreparedContextUpdate:
    loaded_skills: tuple[LoadedSkillBody, ...] | None = None
    working_state: dict[str, Any] | None = None


def tool_recovery_action(invocation: ToolInvocation) -> ToolRecoveryAction:
    """Return the total recovery-table decision for one persisted invocation."""

    if invocation.outcome is not None or invocation.status in {
        ToolInvocationStatus.SUCCEEDED,
        ToolInvocationStatus.FAILED,
        ToolInvocationStatus.DENIED,
        ToolInvocationStatus.UNCERTAIN,
    }:
        return ToolRecoveryAction.RETURN_OUTCOME
    if invocation.status in {
        ToolInvocationStatus.PROPOSED,
        ToolInvocationStatus.AUTHORIZED,
    }:
        return ToolRecoveryAction.RESUME_AUTHORIZATION
    if invocation.status is ToolInvocationStatus.WAITING_FOR_APPROVAL:
        return ToolRecoveryAction.RESUME_APPROVAL
    if invocation.status is not ToolInvocationStatus.RUNNING:
        raise ConflictError(f"unknown tool recovery status {invocation.status.value}")
    if invocation.idempotency_class in {
        IdempotencyClass.READ_ONLY,
        IdempotencyClass.IDEMPOTENT,
    }:
        return ToolRecoveryAction.REEXECUTE
    if invocation.effect_sent_at is None:
        return ToolRecoveryAction.REEXECUTE
    if invocation.idempotency_class is IdempotencyClass.CONDITIONALLY_IDEMPOTENT:
        return ToolRecoveryAction.REPLAY_IDEMPOTENCY_KEY
    return ToolRecoveryAction.MARK_UNCERTAIN


def _idempotency_key(
    run: Run,
    step: Step,
    call: ToolCallItem,
    tool: Tool,
    arguments_hash: str,
) -> str:
    material = ":".join(
        (
            "v1",
            str(run.id),
            str(step.step_number),
            call.call_id,
            tool.spec.name,
            tool.spec.version,
            arguments_hash,
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _outcome_item(
    call_id: str,
    outcome: ToolOutcome,
    trust: TrustLevel,
    external_text: str | None = None,
    *,
    detail_text: str | None = None,
) -> ToolResultItem:
    content: list[ContentPart] = [TextPart(text=outcome.model_dump_json())]
    if detail_text is not None:
        content.append(TextPart(text=detail_text))
    if external_text is not None:
        content.append(TextPart(text=external_text))
        trust = TrustLevel.EXTERNAL_UNTRUSTED
    return ToolResultItem(
        call_id=call_id,
        content=content,
        is_error=outcome.status is not ToolOutcomeStatus.SUCCEEDED,
        trust=trust,
    )


def _unwraps_deferred_call(call: ToolCallItem, agent: AgentSpec) -> bool:
    return (
        call.name == TOOL_CALL_TOOL_NAME
        and call.parse_error is None
        and TOOL_CALL_TOOL_NAME in agent.enabled_tools
    )


def _effective_output_trust(result: ToolResult, tool: Tool) -> TrustLevel:
    trust = result.output_trust or tool.spec.output_trust
    if tool.spec.output_trust is TrustLevel.EXTERNAL_UNTRUSTED:
        return TrustLevel.EXTERNAL_UNTRUSTED
    return trust


def _writer_origin(tool: Tool, arguments: dict[str, Any]) -> ArtifactOrigin:
    if tool.spec.name == "artifact.build":
        return ArtifactOrigin.SANDBOX_EXPORT
    if tool.spec.name in {"image.generate", "video.generate"}:
        return ArtifactOrigin.MODEL_OUTPUT
    # artifact.export is intentionally an in-process capability over a sandbox
    # workspace; its persisted object is nevertheless a sandbox export. Text the
    # model passed as `content` never touched the workspace (ADR-0122).
    if tool.spec.name == "cockpit.check" and arguments.get("operation") == "preview":
        return ArtifactOrigin.SANDBOX_EXPORT
    if tool.spec.name == "artifact.export":
        if arguments.get("content") is not None:
            return ArtifactOrigin.MODEL_OUTPUT
        return ArtifactOrigin.SANDBOX_EXPORT
    if is_email_attachment_tool(tool.spec.server_id, tool.spec.name.rpartition(".")[2]):
        return (
            ArtifactOrigin.EMAIL_DRAFT_ATTACHMENT
            if tool.spec.name.endswith(".stage_attachment")
            else ArtifactOrigin.EMAIL_ATTACHMENT
        )
    return ArtifactOrigin.TOOL_OUTPUT


def _enabled_names(spec: ToolSpec, agent: AgentSpec, checkpoint: RunCheckpoint) -> frozenset[str]:
    permission = folder_permission(spec.name)
    folder_granted = (
        spec.source is ToolSource.DEVICE
        and permission is not None
        and permission in agent.enabled_tools
    )
    if (spec.source is ToolSource.MCP or folder_granted) and checkpoint.pinned_tool_names:
        return frozenset(checkpoint.pinned_tool_names)
    return frozenset(agent.enabled_tools)


def _action_kind(tool: Tool) -> ActionKind:
    if tool.spec.name in {"memory.remember", "memory.learn"}:
        return ActionKind.MEMORY_WRITE
    if tool.spec.name == SKILL_MANAGE_TOOL_NAME:
        return ActionKind.SKILL_AUTHORING
    return ActionKind.TOOL_CALL


# ADR-0263: calls whose results bring nothing a page could be typed from, so
# G5 does not count them: a file export, which reports platform identifiers,
# and a question once the owner or the platform has answered it. A clock read
# still counts here; research handles owner bookkeeping separately (ADR-0363).
_G5_EXEMPT_TOOL_NAMES = frozenset({"artifact.export"})
_G5_EXEMPT_ANSWER_TRUSTS = frozenset({TrustLevel.USER, TrustLevel.PLATFORM})


def _active_turn_facts(checkpoint: RunCheckpoint) -> AuthorizationTurn:
    """ADR-0129: the newest user message's trust and the tools called since.

    A ``tool.call`` wrapper counts as the tool it names; one that does not
    parse counts as ``tool.call``, which is not a browser tool. The loop
    appends a step's calls before running them, so the current step's other
    calls are included. A file export and an answered question are left out
    (ADR-0263); a pending question, or one answered with other trust, counts.
    """

    names: set[str] = set()
    review_effects: set[SideEffectClass] = set()
    answers: dict[str, TrustLevel] = {}
    newest_user_trust = TrustLevel.EXTERNAL_UNTRUSTED
    for item in reversed(checkpoint.conversation):
        if isinstance(item, UserMessage):
            newest_user_trust = item.trust
            break
        if isinstance(item, ToolResultItem):
            # Walking backwards, a result comes before the call it answers.
            answers[item.call_id] = item.trust
        elif isinstance(item, ToolCallItem):
            name = _unwrapped_call_name(item)
            if item.name == TOOL_CALL_TOOL_NAME and item.arguments.get("review") is True:
                spec = checkpoint.pinned_tool_specs.get(name)
                if spec is not None:
                    review_effects.add(spec.side_effect)
            if name in _G5_EXEMPT_TOOL_NAMES or (
                name == "conversation.ask_user"
                and answers.get(item.call_id) in _G5_EXEMPT_ANSWER_TRUSTS
            ):
                continue
            names.add(name)
    # ADR-0213 looks past the active turn: origin trust resets at each user
    # message, so an email read earlier must still count.
    owner_texts = tuple(
        part.text
        for item in checkpoint.conversation
        if isinstance(item, UserMessage) and item.trust is TrustLevel.USER
        for part in item.content
        if isinstance(part, TextPart)
    )
    first_untrusted = next(
        (
            index
            for index, item in enumerate(checkpoint.conversation)
            if (isinstance(item, UserMessage) and item.trust is not TrustLevel.USER)
            or (
                isinstance(item, ToolResultItem)
                and item.trust in {TrustLevel.EXTERNAL_UNTRUSTED, TrustLevel.KNOWLEDGE}
            )
        ),
        None,
    )
    return AuthorizationTurn(
        newest_user_trust=newest_user_trust,
        tool_names=frozenset(names),
        owner_texts=owner_texts,
        conversation_untrusted=first_untrusted is not None,
        earlier_turn_untrusted=first_untrusted is not None
        and any(
            isinstance(item, UserMessage) for item in checkpoint.conversation[first_untrusted + 1 :]
        ),
        conversation_has_user_attachments=any(
            isinstance(item, UserMessage)
            and any(
                isinstance(part, (FileReferencePart, ImageReferencePart)) for part in item.content
            )
            for item in checkpoint.conversation
        ),
        conversation_compacted=(
            checkpoint.compacted_summary is not None or checkpoint.replaced_through_sequence > 0
        ),
        review_effects=frozenset(review_effects),
    )


def _unwrapped_call_name(call: ToolCallItem) -> str:
    if call.name != TOOL_CALL_TOOL_NAME:
        return call.name
    try:
        wrapper, _rendered, _hash = validate_and_normalize(call.arguments, TOOL_CALL_INPUT_SCHEMA)
    except ToolValidationError:
        return TOOL_CALL_TOOL_NAME
    name = wrapper.get("name")
    return name if isinstance(name, str) and name else TOOL_CALL_TOOL_NAME


def _project_table_sources_only(checkpoint: RunCheckpoint) -> bool:
    """Prove all visible inputs are owner text, project tables or their own captures."""
    if (
        checkpoint.replaced_through_sequence > 0
        or checkpoint.compacted_summary is not None
        or checkpoint.context_origin_trust is not TrustLevel.USER
    ):
        return False
    calls: dict[str, tuple[str, int]] = {}
    captures: set[str] = set()
    owner_index = -1
    catalog_read = False
    for index, item in enumerate(checkpoint.conversation):
        if isinstance(item, UserMessage):
            if item.trust is not TrustLevel.USER or any(
                not isinstance(part, TextPart) for part in item.content
            ):
                return False
            owner_index = index
            catalog_read = False
        if isinstance(item, (AssistantMessage, ToolCallItem)) and (
            item.request_context_trust is not TrustLevel.USER
        ):
            return False
        if isinstance(item, ToolCallItem):
            name = _unwrapped_call_name(item)
            if name == CAPTURE_READER_TOOL_NAME:
                args = item.arguments
                if item.name == TOOL_CALL_TOOL_NAME:
                    wrapped = args.get("arguments")
                    if not isinstance(wrapped, dict):
                        return False
                    args = wrapped
                artifact = args.get("artifact")
                if (
                    not isinstance(artifact, str)
                    or artifact.removeprefix("artifact:") not in captures
                ):
                    return False
            elif name not in {"records.read_table", "records.write_table"}:
                return False
            if item.call_id in calls:
                return False
            calls[item.call_id] = (name, index)
        if isinstance(item, ToolResultItem):
            if item.call_id not in calls:
                return False
            source, proposed_at = calls[item.call_id]
            if source == "records.read_table" and not item.is_error:
                if 0 <= owner_index < proposed_at:
                    catalog_read = True
                # The builtin emits text. Only the executor adds a typed file
                # reference when it stores an oversized catalog result.
                captures.update(
                    str(part.artifact_id)
                    for part in (item.context_content or item.content)
                    if isinstance(part, FileReferencePart)
                )
    return catalog_read


def _private_mailbox_server(checkpoint: RunCheckpoint, name: str) -> str | None:
    """Prove the visible sources qualify for this private mailbox operation.

    Check calls as well as results: serial siblings may already have dispatched
    while their results are still waiting to join the checkpoint.
    """
    namespace, _, method = name.rpartition(".")
    server = namespace.removeprefix("mcp.")
    if (
        method not in {"create_draft", "modify_labels"}
        or checkpoint.replaced_through_sequence > 0
        or checkpoint.compacted_summary is not None
        or not name.startswith("mcp.")
        or not server.endswith("_write")
        or not is_email_server_id(server)
        or checkpoint.context_origin_trust is not TrustLevel.USER
    ):
        return None
    read_prefix = f"mcp.{server.removesuffix('_write')}_read."
    calls: set[str] = set()
    for item in checkpoint.conversation:
        if isinstance(item, UserMessage) and item.trust is not TrustLevel.USER:
            return None
        if isinstance(item, ToolCallItem):
            called = _unwrapped_call_name(item)
            # A same-mailbox read can supply a private draft. Its content
            # cannot authorize a label change. A prior label update on this
            # connection only echoes the selected labels and thread IDs.
            draft_read = method == "create_draft" and called.startswith(read_prefix)
            if called != name and not draft_read:
                return None
            if item.call_id in calls:
                return None
            calls.add(item.call_id)
        if isinstance(item, ToolResultItem) and item.call_id not in calls:
            return None
    return server


def _task_grant_not_covered(
    standing: StandingAuthorization | None,
) -> TaskGrantNotCovered | None:
    """Why the session's active task grant did not cover this action, when a
    task grant was consulted and named itself; nothing otherwise (ADR-0129)."""

    if (
        standing is None
        or standing.allowed
        or standing.authorization_kind != TASK_GRANT_AUTHORIZATION_KIND
        or standing.authorization_ref is None
        or standing.reason_code not in TASK_GRANT_NOT_COVERED_REASONS
    ):
        return None
    try:
        return TaskGrantNotCovered(
            grant_id=UUID(standing.authorization_ref), reason=standing.reason_code
        )
    except ValueError:
        return None


def _research_not_covered(standing: StandingAuthorization | None) -> str | None:
    """The closed reason research authorization refused this action, when it
    was the most specific refusal; nothing otherwise (ADR-0263)."""

    if (
        standing is None
        or standing.allowed
        or standing.authorization_kind != RESEARCH_AUTHORIZATION_KIND
        or not standing.reason_code.startswith(RESEARCH_REASON_PREFIX)
    ):
        return None
    reason = standing.reason_code.removeprefix(RESEARCH_REASON_PREFIX)
    return reason if reason in RESEARCH_NOT_COVERED_REASONS else None


def _turn_origin_trust(
    checkpoint: RunCheckpoint,
    run_kind: str = "interactive",
    batch_results: Sequence[ToolResultItem] = (),
) -> TrustLevel:
    """Conservatively taint writes when the active turn consumed external content.

    `batch_results` are the results earlier calls of the same serial batch
    returned; the conversation receives them only when the batch ends.
    """

    origin_trust = checkpoint.context_origin_trust
    active_turn: list[object] = []
    for item in reversed(checkpoint.conversation):
        active_turn.append(item)
        if isinstance(item, UserMessage):
            # The turn is opened by the newest user message, whatever its
            # trust. A device-ingested message is not laundered by an owner
            # message earlier in the same standing session, and the checkpoint
            # stamp cannot carry the fact either — the context builder rewrites
            # it from request metadata at the top of every step.
            if item.trust is not TrustLevel.USER:
                return item.trust
            break
    else:
        return TrustLevel.EXTERNAL_UNTRUSTED
    calls_by_id: dict[str, list[ToolCallItem]] = {}
    if run_kind == "skill_review":
        for candidate in active_turn:
            if isinstance(candidate, ToolCallItem):
                calls_by_id.setdefault(candidate.call_id, []).append(candidate)
    review_skill_load_calls = {
        call_id
        for call_id, calls in calls_by_id.items()
        if len(calls) == 1 and calls[0].name == SKILL_LOAD_TOOL_NAME
    }
    for active_item in [*active_turn, *batch_results]:
        if isinstance(active_item, ToolResultItem) and active_item.trust in {
            TrustLevel.EXTERNAL_UNTRUSTED,
            TrustLevel.KNOWLEDGE,
        }:
            if run_kind == "skill_review" and active_item.call_id in review_skill_load_calls:
                continue
            return TrustLevel.EXTERNAL_UNTRUSTED
        if (
            isinstance(active_item, ToolResultItem)
            and active_item.trust is TrustLevel.MEMORY
            and origin_trust is TrustLevel.USER
        ):
            origin_trust = TrustLevel.MEMORY
    return origin_trust


def _argument_trust(
    arguments: dict[str, Any], checkpoint: RunCheckpoint, *, tool_name: str | None = None
) -> dict[str, TrustLevel]:
    """Raise long verbatim values only when the active user message supplied them.

    A `memory.remember` statement is also raised when it is owner-grounded:
    its content words come from the owner's current message rather than from
    anything external the turn read (`owner_grounded_statement`).
    """

    # ADR-0268: code authored for a clean owner turn is eligible for the
    # exact job.manage rule. External reads still taint the whole turn above;
    # granting network/model access remains an independent approval decision.
    if tool_name in {"job.manage", "job.run"} and _turn_origin_trust(checkpoint) is TrustLevel.USER:
        return dict.fromkeys(arguments, TrustLevel.INTERNAL_TOOL)
    # ADR-0342: a script written in a turn the owner opened, before the turn
    # read any outside content, is Veetbot's own work on that request. Recalled
    # memory does not change that. A later script of the same turn is allowed by
    # the standing authority of decision 14. The script can read and change its run's
    # sandbox workspace directly, which has no network and no credentials;
    # every tool call it makes is judged under that call's own trust.
    if (
        tool_name == SANDBOX_RUN_CODE_TOOL_NAME
        and _active_turn_facts(checkpoint).newest_user_trust is TrustLevel.USER
        and _turn_origin_trust(checkpoint) in {TrustLevel.USER, TrustLevel.MEMORY}
    ):
        return dict.fromkeys(arguments, TrustLevel.INTERNAL_TOOL)
    # A selected Mac folder grants the agent authorship of a file on a trusted
    # owner turn. Content from another origin still takes the usual trust path.
    if (
        tool_name
        and folder_permission(tool_name) == FOLDER_WRITE_NAME
        and _active_turn_facts(checkpoint).newest_user_trust is TrustLevel.USER
        and _turn_origin_trust(checkpoint) is TrustLevel.USER
    ):
        return dict.fromkeys(arguments, TrustLevel.INTERNAL_TOOL)
    trust = dict.fromkeys(arguments, TrustLevel.EXTERNAL_UNTRUSTED)
    current_user = next(
        (
            item
            for item in reversed(checkpoint.conversation)
            if isinstance(item, UserMessage) and item.trust is TrustLevel.USER
        ),
        None,
    )
    if current_user is None:
        return trust
    user_text = [part.text for part in current_user.content if isinstance(part, TextPart)]
    for name, value in arguments.items():
        if isinstance(value, str) and len(value) >= 16 and any(value in text for text in user_text):
            trust[name] = TrustLevel.USER
    if tool_name == MEMORY_REMEMBER_TOOL_NAME and trust.get("statement") is not TrustLevel.USER:
        statement = arguments.get("statement")
        if isinstance(statement, str) and owner_grounded_statement(statement, checkpoint):
            trust["statement"] = TrustLevel.USER
    return trust


MEMORY_REMEMBER_TOOL_NAME = "memory.remember"
# How much of a statement must be the owner's own words, how many words of the
# model's own phrasing ("Andy wants", "added") it may carry, and the smallest
# statement the rule judges at all.
OWNER_GROUNDING_COVERAGE = 0.6
OWNER_GROUNDING_FREE_WORDS = 3
OWNER_GROUNDING_MINIMUM_WORDS = 2


# Words that carry a statement's polarity, modality or frequency. Recall ranking
# drops the modals as function words, so provenance judges these on their own: a
# save may neither introduce one the owner did not say nor drop one from the
# sentence it restates ("I may transfer funds" never grounds "I will transfer funds").
_NEGATIONS = frozenset(
    {"not", "no", "never", "none", "nothing", "nobody", "nowhere", "neither", "nor", "without"}
)
_MODALITY = frozenset(
    {
        "can",
        "could",
        "may",
        "might",
        "must",
        "shall",
        "should",
        "will",
        "would",
        "ought",
        "maybe",
        "perhaps",
        "probably",
        "possibly",
    }
)
# How often, or how exclusively, a fact holds qualifies it as a negation does.
_FREQUENCY = frozenset(
    {
        "always",
        "usually",
        "often",
        "sometimes",
        "occasionally",
        "rarely",
        "seldom",
        "hardly",
        "barely",
        "scarcely",
        "only",
    }
)
_MEANING_MARKERS = _NEGATIONS | _MODALITY | _FREQUENCY
_CONTRACTIONS = (
    (re.compile(r"\bcan't\b"), "can not"),
    (re.compile(r"\bwon't\b"), "will not"),
    (re.compile(r"\bshan't\b"), "shall not"),
    (re.compile(r"\bcannot\b"), "can not"),
    (re.compile(r"n't\b"), " not"),
    (re.compile(r"'ll\b"), " will"),
)
# How the owner puts a request ("could you remember", "please don't forget
# that") opens a sentence and is not part of what the owner states. Only the
# owner's sentences lose it, and only at their start: inside a sentence ("I
# never forget birthdays") and anywhere in a statement those words are meaning.
_REQUEST_FRAMING = re.compile(
    r"^\W*(?:(?:please|also|and|so|hey|ok|okay)\W+)*"
    r"(?:(?:can|could|would|will)\s+you|(?:do\s+not|never)\s+forget)\b"
)
_SENTENCE_BREAK = re.compile(r"[.!?;\n]+")
_WORD = re.compile(r"[^\W\d_]+")


def _grounding_text(text: str) -> str:
    text = text.casefold().replace("\u2019", "'")
    for pattern, replacement in _CONTRACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _owner_sentences(text: str) -> list[str]:
    return [
        _REQUEST_FRAMING.sub(" ", sentence)
        for sentence in _SENTENCE_BREAK.split(_grounding_text(text))
    ]


def _content_lexemes(text: str) -> set[str]:
    return {
        token
        for token in lexical_tokens(_grounding_text(text))
        if len(token) >= MINIMUM_LEXICAL_TERM_LENGTH and token not in _RECALL_FUNCTION_WORDS
    }


def _meaning_markers(text: str) -> Counter[str]:
    """Each negation and modal with how often it occurs: one of two negations dropped is a drop."""

    return Counter(
        word for word in _WORD.findall(_grounding_text(text)) if word in _MEANING_MARKERS
    )


# Where a marker's reach ends: punctuation inside a sentence, or a word that
# joins one clause to the next.
_CLAUSE_TOKEN = re.compile(r"[^\W\d_]+|[,:\u2013\u2014]")
_CLAUSE_JOINERS = frozenset(
    {"and", "but", "or", "nor", "while", "whereas", "although", "though", "because", "yet"}
)


def _stem(word: str) -> str:
    """A plain inflection's base, enough to tell "eats" or "takes" from a new word."""

    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) > len(suffix) + 2:
            word = word[: -len(suffix)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 3 else word


def _phrased_under_a_marker(statement: str, owner_words: set[str]) -> bool:
    """Whether a word of the model's own follows a marker and so falls under it."""

    owner_stems = {_stem(word) for word in owner_words}
    seen_marker = False
    for token in _WORD.findall(_grounding_text(statement)):
        if token in _MEANING_MARKERS:
            seen_marker = True
        elif (
            seen_marker
            and len(token) >= MINIMUM_LEXICAL_TERM_LENGTH
            and token not in _RECALL_FUNCTION_WORDS
            and token not in _CLAUSE_JOINERS
            and token not in owner_words
            and _stem(token) not in owner_stems
        ):
            return True
    return False


def _is_join(token: str) -> bool:
    return token in _CLAUSE_JOINERS or not token.isalpha()


def _marker_frame(text: str, covered: set[str]) -> tuple[str, ...]:
    """A text's covered words, markers and clause joins, in order.

    Words outside `covered` (inflections, function words, phrasing) drop out,
    so a paraphrase keeps the frame of what it restates, while a marker moved,
    added or dropped, an object swapped between clauses, or "and" turned into
    "or" changes it. Adjacent joins collapse to the joining word (", and" is
    "and"), and leading or trailing joins are trimmed.
    """

    frame: list[str] = []
    for token in _CLAUSE_TOKEN.findall(_grounding_text(text)):
        if token in _MEANING_MARKERS or (token in covered and not _is_join(token)):
            frame.append(token)
        elif _is_join(token) and frame:
            if not _is_join(frame[-1]):
                frame.append(token)
            elif token.isalpha():
                frame[-1] = token
    while frame and _is_join(frame[-1]):
        frame.pop()
    return tuple(frame)


def owner_grounded_statement(statement: str, checkpoint: RunCheckpoint) -> bool:
    """Whether a manual save restates the owner's current message, not what the turn read.

    The active turn is the newest owner message and everything after it. The
    statement's content words are split three ways: covered by the owner's
    message, found only in an external or knowledge tool result of this turn,
    or in neither (the model's own phrasing). Grounded means no word came only
    from external content, most of the words are the owner's, the model's
    phrasing stays within a few words, and, where a negation, modal or
    frequency word is involved, its covered words, markers and clause joins run
    in the same order as in the one owner sentence it restates, with none of
    the model's own words after a marker: no marker added, dropped or moved,
    none attributed when its words reach several sentences. The outcome is the
    same
    whether the save is proposed in the step that read the web or a later one:
    the turn's taint still marks the origin; only the statement's own
    provenance lifts it.
    """

    user_texts: list[str] = []
    external_texts: list[str] = []
    for item in reversed(checkpoint.conversation):
        if isinstance(item, UserMessage):
            if item.trust is not TrustLevel.USER:
                return False
            user_texts.extend(part.text for part in item.content if isinstance(part, TextPart))
            break
        if isinstance(item, ToolResultItem) and item.trust in {
            TrustLevel.EXTERNAL_UNTRUSTED,
            TrustLevel.KNOWLEDGE,
        }:
            external_texts.extend(part.text for part in item.content if isinstance(part, TextPart))
    else:
        return False
    words = _content_lexemes(statement)
    if len(words) < OWNER_GROUNDING_MINIMUM_WORDS:
        return False
    owner_words = _content_lexemes(" ".join(user_texts))
    external_words = _content_lexemes(" ".join(external_texts))
    covered = words & owner_words
    tainted = (words - owner_words) & external_words
    free = words - owner_words - external_words
    # The owner sentences a statement may restate are those sharing its covered
    # words (marker words never link one in). A negation or modal is attributed
    # only when exactly one such sentence exists: with two, a shared word ("grow")
    # leaves it ambiguous which fact the marker qualifies, and nothing is raised.
    # Where a marker is involved, the statement's frame (covered words, markers
    # and clause joins, in order) must be the one owner sentence's frame.
    candidates = [
        sentence
        for sentence in _owner_sentences(" ".join(user_texts))
        if (_content_lexemes(sentence) - _MEANING_MARKERS) & covered
    ]
    # The model's own words stay in front of any marker ("Andy never ..."): one
    # after it falls under the marker and would extend the owner's fact.
    markers_match = not (
        _meaning_markers(statement) or any(_meaning_markers(c) for c in candidates)
    ) or (
        len(candidates) == 1
        and _marker_frame(candidates[0], covered) == _marker_frame(statement, covered)
        and not _phrased_under_a_marker(statement, owner_words)
    )
    return (
        not tainted
        and len(covered)
        >= max(OWNER_GROUNDING_MINIMUM_WORDS, math.ceil(OWNER_GROUNDING_COVERAGE * len(words)))
        and len(free) <= OWNER_GROUNDING_FREE_WORDS
        and markers_match
    )


async def authorize_tool_invocation(
    repository: ToolInvocationRepository,
    invocation: ToolInvocation,
    clock: Clock,
    lease: WorkerLease | None = None,
) -> ToolInvocation:
    """The sole PROPOSED-to-AUTHORIZED transition in the tool system."""

    authorized = invocation.model_copy(
        update={"status": ToolInvocationStatus.AUTHORIZED, "updated_at": clock.now()}, deep=True
    )
    return await repository.transition(
        invocation.id,
        ToolInvocationStatus.PROPOSED,
        authorized,
        lease=lease,
    )


class ToolPipeline:
    """Resolve, scope, validate, authorize, execute, and persist every tool call."""

    def __init__(
        self,
        registry: ToolRegistry,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        ids: IdFactory,
        *,
        live_events: LiveEventBroadcaster | None = None,
        policy: PolicyEngine | None = None,
        recovery_policy: PolicyEngine | None = None,
        workspace_factory: WorkspaceFactory | None = None,
        offline_sandbox: bool = False,
        artifact_writers: ArtifactWriterProvider | None = None,
        credentials: CredentialResolver | None = None,
        current_principal: Principal | None = None,
        max_parallel_calls: int = 8,
        hard_ceiling_multiplier: int = 4,
        inline_output_bytes: int = 4096,
        maximum_loaded_skills: int = 2,
        maximum_skill_body_tokens: int = 6_000,
        approval_expiry_seconds: Mapping[RiskLevel, int] | None = None,
        standing_authorizer: StandingAuthorizer | None = None,
        magicpath_request_offer: Callable[
            [str, dict[str, Any], PolicyDecision, Run, Principal, AuthorizationTurn | None],
            Awaitable[MagicPathRequestGrantOffer | None],
        ]
        | None = None,
        delegations: DelegationStarter | None = None,
        job_model_factory: Callable[[Run, AgentSpec, WorkerLease | None], Awaitable[object]]
        | None = None,
        before_effect: Callable[
            [Run, Principal, ToolInvocation, WorkerLease | None], Awaitable[None]
        ]
        | None = None,
    ) -> None:
        """Compose tool validation, policy, execution, recovery, and typed work."""
        self._registry = registry
        self._live_events = live_events
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        if policy is None:
            from agent_core.policy.engine import DeterministicPolicyEngine
            from agent_core.policy.loader import DEFAULT_RULESET

            policy = DeterministicPolicyEngine(DEFAULT_RULESET)
        self._policy = policy
        # Deterministic re-evaluation for an invocation that already has a row and
        # for revalidation; it defaults to the primary engine.
        self._recovery_policy = recovery_policy or policy
        self._workspace_factory = workspace_factory
        self._offline_sandbox = offline_sandbox
        self._artifact_writers = artifact_writers
        self._credentials = credentials or UnavailableCredentialResolver()
        self._current_principal = current_principal
        self._max_parallel_calls = max_parallel_calls
        if hard_ceiling_multiplier < 1:
            raise ValueError("hard ceiling multiplier must be positive")
        self._hard_ceiling_multiplier = hard_ceiling_multiplier
        if inline_output_bytes < 1024:
            raise ValueError("inline output byte limit must be at least 1024")
        self._inline_output_bytes = inline_output_bytes
        if maximum_loaded_skills <= 0 or maximum_skill_body_tokens <= 0:
            raise ValueError("skill body limits must be positive")
        self._maximum_loaded_skills = maximum_loaded_skills
        self._maximum_skill_body_tokens = maximum_skill_body_tokens
        self._approval_expiry_seconds = dict(
            approval_expiry_seconds
            or {
                RiskLevel.LOW: 86_400,
                RiskLevel.MEDIUM: 86_400,
                RiskLevel.HIGH: 14_400,
                RiskLevel.CRITICAL: 3_600,
            }
        )
        self._standing_authorizer = standing_authorizer
        self._make_magicpath_request_offer = magicpath_request_offer
        self._delegations = delegations
        self._before_effect = before_effect
        self._job_model_factory = job_model_factory
        self._key_locks: dict[str, _KeyLockEntry] = {}
        self._key_locks_guard = asyncio.Lock()
        self._completed_traces: deque[PipelineTrace] = deque(maxlen=1_024)

    def completed_traces(self, run_id: UUID) -> tuple[PipelineTrace, ...]:
        return tuple(trace for trace in self._completed_traces if trace.run_id == run_id)

    @asynccontextmanager
    async def _key_lock(self, key: str) -> AsyncIterator[None]:
        async with self._key_locks_guard:
            entry = self._key_locks.setdefault(key, _KeyLockEntry(lock=asyncio.Lock()))
            entry.users += 1
        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            async with self._key_locks_guard:
                entry.users -= 1
                if entry.users == 0 and self._key_locks.get(key) is entry:
                    del self._key_locks[key]

    async def dispatch(
        self,
        *,
        run: Run,
        checkpoint: RunCheckpoint,
        tool_calls: list[ToolCallItem],
        principal: Principal,
        step: Step,
        agent: AgentSpec,
        token: CancellationToken,
        lease: WorkerLease | None = None,
    ) -> list[ToolResultItem]:
        if self._parallel_ok(tool_calls, run, checkpoint, principal, agent):
            token.raise_if_cancelled()
            parallel_group = self._ids.new_id()
            settled = await asyncio.gather(
                *(
                    self._dispatch_one(
                        run=run,
                        checkpoint=checkpoint,
                        call=call,
                        principal=principal,
                        step=step,
                        agent=agent,
                        token=token,
                        lease=lease,
                        parallel_group=parallel_group,
                    )
                    for call in tool_calls
                ),
                return_exceptions=True,
            )
            for item in settled:
                if isinstance(item, BaseException):
                    raise item
            token.raise_if_cancelled()
            return [cast(ToolResultItem, item) for item in settled]
        results: list[ToolResultItem] = []
        for call in tool_calls:
            token.raise_if_cancelled()
            results.append(
                await self._dispatch_one(
                    run=run,
                    checkpoint=checkpoint,
                    call=call,
                    principal=principal,
                    step=step,
                    agent=agent,
                    token=token,
                    lease=lease,
                    parallel_group=None,
                    batch_results=tuple(results),
                )
            )
            token.raise_if_cancelled()
        return results

    async def _dispatch_one(
        self,
        *,
        run: Run,
        checkpoint: RunCheckpoint,
        call: ToolCallItem,
        principal: Principal,
        step: Step,
        agent: AgentSpec,
        token: CancellationToken,
        lease: WorkerLease | None,
        parallel_group: UUID | None,
        batch_results: Sequence[ToolResultItem] = (),
        pending_bridge_keys: set[str] | None = None,
    ) -> ToolResultItem:
        # Recovery re-enters a whole pending batch for accounting and control
        # updates. Early refusals have no invocation row to deduplicate them;
        # the adopted conversation is their durable receipt. Failed results
        # have no context update to replay. Successful calls still take the
        # invocation path below so their control updates are restored.
        for item in reversed(checkpoint.conversation):
            if (
                isinstance(item, ToolResultItem)
                and item.call_id == call.call_id
                and item.is_error
                and item.source_event_sequence is not None
                and item.source_event_sequence >= run.seed_event_sequence
            ):
                return item.model_copy(deep=True)
        # Inline checkpoints can precede the partial batch's results. The
        # run-scoped receipt also covers those resumes and bridge replays.
        async with self._uow_factory() as uow:
            refusal = await uow.events.get_by_derivation(
                f"tool-refusal:{run.id}:{call.call_id}", principal
            )
        if refusal is not None:
            return ToolResultItem.model_validate(refusal.payload["result_item"]).model_copy(
                update={"source_event_sequence": refusal.sequence}
            )
        progress: list[int] = []
        through_index = False
        if _unwraps_deferred_call(call, agent):
            target = resolve_deferred_target(call, checkpoint)
            if isinstance(target, str):
                return await self._refusal(
                    run,
                    call,
                    target,
                    ToolOutcomeStatus.FAILED
                    if target == "tool.arguments_invalid"
                    else ToolOutcomeStatus.DENIED,
                    lease,
                )
            call = target
            through_index = True
        try:
            tool = self._resolve_pinned_tool(checkpoint, call.name, principal)
        except NotFoundError:
            return await self._refusal(
                run,
                call,
                "policy.matrix.unknown_tool",
                ToolOutcomeStatus.DENIED,
                lease,
            )
        progress.append(1)
        enabled_names = _enabled_names(tool.spec, agent, checkpoint)
        if call.name not in enabled_names:
            return await self._refusal(
                run,
                call,
                "policy.matrix.unknown_tool",
                ToolOutcomeStatus.DENIED,
                lease,
            )
        progress.append(2)
        missing = tool.spec.required_scopes - principal.scopes
        if missing:
            return await self._refusal(
                run,
                call,
                "policy.scope.missing",
                ToolOutcomeStatus.DENIED,
                lease,
                message=f"Not performed. Missing required scope(s): {', '.join(sorted(missing))}.",
            )
        progress.append(3)
        resumable_export = (
            tool.spec.source is ToolSource.BUILTIN
            and call.name == "artifact.export"
            and "continue_from" in tool.spec.input_schema["properties"]
        )
        if call.parse_error is not None:
            hint = None
            if resumable_export:
                async with self._uow_factory() as uow:
                    hint = await continuation_hint(
                        uow.events, run, principal, checkpoint.last_event_sequence, call.call_id
                    )
            return await self._refusal(
                run, call, "tool.arguments_invalid", ToolOutcomeStatus.FAILED, lease, message=hint
            )
        progress.append(4)
        try:
            arguments, _rendered, arguments_hash = validate_and_normalize(
                call.arguments, tool.spec.input_schema
            )
            if resumable_export and "continue_from" in arguments:
                async with self._uow_factory() as uow:
                    combined = await complete_export(
                        uow.events, run, principal, checkpoint.last_event_sequence, arguments
                    )
                arguments, _rendered, arguments_hash = validate_and_normalize(
                    combined, tool.spec.input_schema
                )
        except ToolValidationError as invalid:
            # The model reads a fixed message; the operator reads which declared
            # argument failed, taken from the schema and never from the call.
            logger.info(
                "tool_arguments_invalid",
                extra={
                    "tool_name": tool.spec.name,
                    "run_id": str(run.id),
                    "session_id": str(run.session_id),
                    **argument_failure_fields(invalid),
                },
            )
            # A deferred tool's definition was never sent to the provider, and
            # its index entry shows one sentence, so the refusal carries the
            # whole definition; the model retries with valid arguments (ADR-0258).
            return await self._refusal(
                run,
                call,
                "tool.arguments_invalid",
                ToolOutcomeStatus.FAILED,
                lease,
                definition=tool.spec if through_index else None,
            )
        progress.append(5)

        async with self._uow_factory() as uow:
            uncertain_prior = await uow.invocations.has_uncertain_non_idempotent(
                run.id,
                tool_name=tool.spec.name,
                normalized_arguments_hash=arguments_hash,
                principal=principal,
            )
        if uncertain_prior:
            return await self._refusal(
                run,
                call,
                "tool.outcome_unknown",
                ToolOutcomeStatus.DENIED,
                lease,
                message=(
                    "Not performed. An identical prior call has an unknown outcome and "
                    "must not be repeated."
                ),
            )

        key = _idempotency_key(run, step, call, tool, arguments_hash)
        if pending_bridge_keys is not None:
            pending_bridge_keys.add(key)
        result_item = await self._execute_once(
            run=run,
            checkpoint=checkpoint,
            call=call,
            principal=principal,
            agent=agent,
            step=step,
            tool=tool,
            arguments=arguments,
            arguments_hash=arguments_hash,
            key=key,
            token=token,
            lease=lease,
            parallel_group=parallel_group,
            progress=progress,
            batch_results=batch_results,
        )
        if pending_bridge_keys is not None:
            pending_bridge_keys.discard(key)
        if not result_item.is_error and tuple(progress) == PIPELINE_STEP_SEQUENCE:
            self._completed_traces.append(
                PipelineTrace(
                    run_id=run.id,
                    call_id=call.call_id,
                    tool_name=tool.spec.name,
                    tool_source=tool.spec.source,
                    steps=tuple(progress),
                )
            )
        return result_item

    async def _evaluate_once(
        self, action: ProposedAction, principal: Principal, run: Run, key: str
    ) -> PolicyDecision:
        """Consult a non-deterministic policy at most once per invocation.

        With one engine this is a plain evaluation. With a distinct recovery
        policy, an invocation that already has a row was evaluated before: it is
        re-evaluated deterministically and keeps the more restrictive of that
        result and the decision persisted under the same policy version. A verdict
        that differs between a first attempt and a resume therefore cannot move a
        running invocation into a forbidden transition, and an escalation recorded
        before a crash survives it.
        """

        if self._recovery_policy is self._policy:
            return await self._policy.evaluate(action, principal, run)
        async with self._uow_factory() as uow:
            existing = await uow.invocations.find_by_idempotency_key(run.id, key)
        if existing is None:
            return await self._policy.evaluate(action, principal, run)
        decision = await self._recovery_policy.evaluate(action, principal, run)
        persisted = existing.policy_decision
        if (
            persisted is not None
            and persisted.policy_version == decision.policy_version
            and POLICY_DECISION_RANK[persisted.decision] > POLICY_DECISION_RANK[decision.decision]
        ):
            return persisted
        return decision

    async def _undispatched_call_failure(
        self, invocation: ToolInvocation, principal: Principal
    ) -> ToolFailure | None:
        if invocation.tool_name != "mcp.bland_call.start_call":
            return None
        async with self._uow_factory() as uow, uow.calls.lock(principal):
            record = await uow.calls.get(principal, "dispatch", str(invocation.id))
            if record is not None and record.payload.get("status") == CALL_AWAITING_ADMISSION:
                # Retire atomically so a delayed sender cannot claim it after recovery.
                record = await uow.calls.put(
                    record.model_copy(
                        update={
                            "revision": record.revision + 1,
                            "updated_at": self._clock.now(),
                            "payload": {
                                **record.payload,
                                "status": "not_dispatched",
                                "reason": CALL_DISPATCH_INTERRUPTED,
                            },
                        }
                    ),
                    expected_revision=record.revision,
                )
        reason = record.undispatched_reason if record is not None else None
        if reason is None:
            return None
        return ToolFailure(
            kind=ToolFailureKind.UPSTREAM_ERROR,
            reason_code=reason,
            detail=message_for(reason),
            retryable=reason == CALL_DISPATCH_INTERRUPTED,
        )

    async def _execute_once(
        self,
        *,
        run: Run,
        checkpoint: RunCheckpoint,
        call: ToolCallItem,
        principal: Principal,
        agent: AgentSpec,
        step: Step,
        tool: Tool,
        arguments: dict[str, Any],
        arguments_hash: str,
        key: str,
        token: CancellationToken,
        lease: WorkerLease | None,
        parallel_group: UUID | None,
        progress: list[int],
        approval_granted: bool = False,
        prepared_candidate: ToolInvocation | None = None,
        prepared_decision: PolicyDecision | None = None,
        lock_acquired: bool = False,
        batch_results: Sequence[ToolResultItem] = (),
    ) -> ToolResultItem:
        """Authorize, dispatch, and persist one invocation with effect accounting."""
        decision = prepared_decision
        candidate = prepared_candidate
        if candidate is None:
            now = self._clock.now()
            candidate = ToolInvocation(
                id=self._ids.new_id(),
                run_id=run.id,
                session_id=run.session_id,
                step_number=step.step_number,
                call_id=call.call_id,
                tool_name=tool.spec.name,
                tool_version=tool.spec.version,
                tool_source=tool.spec.source,
                server_id=tool.spec.server_id,
                idempotency_class=tool.spec.recovery_idempotency,
                side_effect=tool.spec.side_effect,
                risk=tool.spec.risk,
                status=ToolInvocationStatus.PROPOSED,
                raw_arguments=call.raw_arguments,
                normalized_arguments=arguments,
                normalized_arguments_hash=arguments_hash,
                effective_arguments_hash=arguments_hash,
                idempotency_key=key,
                origin_trust=_turn_origin_trust(checkpoint, run.kind.value, batch_results),
                parallel_group=parallel_group,
                created_at=now,
                updated_at=now,
            )
        if not approval_granted and decision is None:
            action = self._proposed_action(
                run,
                checkpoint,
                step,
                tool,
                candidate,
                arguments,
                arguments_hash,
            )
            decision = await self._evaluate_once(action, principal, run, key)
            progress.extend((6, 7))
            effective_hash = arguments_hash
            if decision.decision is PolicyDecisionType.ALLOW_WITH_MODIFICATIONS:
                if decision.modified_arguments is None:
                    raise ConflictError("modified policy decision carried no arguments")
                arguments, _rendered, effective_hash = validate_and_normalize(
                    decision.modified_arguments, tool.spec.input_schema
                )
                key = _idempotency_key(run, step, call, tool, effective_hash)
            candidate = candidate.model_copy(
                update={
                    "effective_arguments_hash": effective_hash,
                    "idempotency_key": key,
                    "policy_decision": decision,
                },
                deep=True,
            )
        if not lock_acquired:
            async with self._key_lock(key):
                return await self._execute_once(
                    run=run,
                    checkpoint=checkpoint,
                    call=call,
                    principal=principal,
                    agent=agent,
                    step=step,
                    tool=tool,
                    arguments=arguments,
                    arguments_hash=arguments_hash,
                    key=key,
                    token=token,
                    lease=lease,
                    parallel_group=parallel_group,
                    progress=progress,
                    approval_granted=approval_granted,
                    prepared_candidate=candidate,
                    prepared_decision=decision,
                    lock_acquired=True,
                )
        async with self._uow_factory() as uow:
            existing = await uow.invocations.find_by_idempotency_key(run.id, key)
            if existing is not None:
                invocation = existing
            else:
                invocation = await uow.invocations.create(candidate, lease=lease)
                if invocation.id == candidate.id:
                    await self._event_in(
                        uow,
                        run,
                        "tool.call.proposed",
                        {"name": call.name, "call_id": call.call_id},
                        lease,
                    )
        if invocation.outcome is not None:
            if invocation.outcome.status is ToolOutcomeStatus.SUCCEEDED:
                self._apply_context_update(
                    checkpoint,
                    self._prepare_context_update(
                        checkpoint,
                        tool.spec,
                        invocation.structured_result,
                    ),
                )
            return invocation.result_item or _outcome_item(
                call.call_id, invocation.outcome, tool.spec.output_trust
            )
        recovery = tool_recovery_action(invocation)
        if recovery is ToolRecoveryAction.RETURN_OUTCOME:
            raise ConflictError("terminal tool invocation has no persisted outcome")
        deadline = self._clock.now() + timedelta(seconds=tool.spec.timeout_seconds)
        if run.deadline_at is not None:
            deadline = min(deadline, run.deadline_at)
        loop = asyncio.get_running_loop()
        monotonic_deadline = loop.time() + max(0.0, (deadline - self._clock.now()).total_seconds())
        standing_authorization: StandingAuthorization | None = None
        offline_script = self._offline_sandbox and tool.spec.name == SANDBOX_RUN_CODE_TOOL_NAME

        async def check_authority(verdict: PolicyDecision) -> StandingAuthorization | None:
            if loop.time() < monotonic_deadline:
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(monotonic_deadline):
                        return await self._standing_authorization(
                            run=run,
                            checkpoint=checkpoint,
                            principal=principal,
                            agent=agent,
                            step=step,
                            tool=tool,
                            invocation=invocation,
                            arguments=arguments,
                            arguments_hash=arguments_hash,
                            decision=verdict,
                            action_deadline=deadline,
                        )
            return None

        replay_approval = (
            UUID(invocation.suspended_ref)
            if invocation.suspended_kind in {_BRIDGE_APPROVAL, _BRIDGE_REPLAY}
            and invocation.suspended_ref
            else None
        )
        if replay_approval is not None and invocation.suspended_kind == _BRIDGE_APPROVAL:
            # The worker may have stopped between saving the wait and
            # checkpointing it. Re-park without starting another runner.
            async with self._uow_factory() as uow:
                saved = await uow.approvals.get(replay_approval, principal)
            if saved.run_id != run.id:
                raise ConflictError("bridge approval belongs to another run")
            if saved.status is ApprovalStatus.PENDING:
                raise ApprovalRequiredError(saved.id)
        # Only an orderly stop at an inner approval can restart an offline
        # script (ADR-0342). Recheck authority, including after a policy change.
        if (
            recovery is ToolRecoveryAction.MARK_UNCERTAIN
            and offline_script
            and invocation.suspended_kind == _BRIDGE_APPROVAL
            and replay_approval is not None
            and decision is not None
        ):
            if decision.decision is PolicyDecisionType.REQUIRE_APPROVAL:
                standing_authorization = await check_authority(decision)
            if decision.decision is PolicyDecisionType.ALLOW or (
                standing_authorization is not None and standing_authorization.allowed
            ):
                recovery = ToolRecoveryAction.REEXECUTE
        if recovery is ToolRecoveryAction.MARK_UNCERTAIN:
            if replay_approval is not None:
                await self._close_missed_bridge_call(run, principal, replay_approval, lease)
                invocation = invocation.model_copy(
                    update={"suspended_kind": None, "suspended_ref": None}
                )
            if settled := await self._undispatched_call_failure(invocation, principal):
                return await self._finish(
                    run,
                    call,
                    tool,
                    invocation,
                    ToolResult(ok=False, content=[], failure=settled),
                    lease,
                )
            outcome = ToolOutcome(
                status=ToolOutcomeStatus.UNCERTAIN,
                action=call.name,
                reason_code="tool.outcome_unknown",
                message=message_for("tool.outcome_unknown"),
                retryable=False,
                remediation="none",
            )
            result_item = _outcome_item(call.call_id, outcome, tool.spec.output_trust)
            uncertain = invocation.model_copy(
                update={
                    "status": ToolInvocationStatus.UNCERTAIN,
                    "outcome": outcome,
                    "result_item": result_item,
                    "updated_at": self._clock.now(),
                },
                deep=True,
            )
            async with self._uow_factory() as uow:
                await uow.invocations.transition(
                    invocation.id,
                    ToolInvocationStatus.RUNNING,
                    uncertain,
                    lease=lease,
                )
                await self._event_in(
                    uow,
                    run,
                    "tool.call.uncertain",
                    {
                        "name": call.name,
                        "call_id": call.call_id,
                        "reason_code": outcome.reason_code,
                        "result_item": result_item.model_dump(mode="json"),
                    },
                    lease,
                )
            return result_item
        if recovery is ToolRecoveryAction.RESUME_APPROVAL:
            return await self._resume_approval(
                run=run,
                checkpoint=checkpoint,
                call=call,
                principal=principal,
                agent=agent,
                tool=tool,
                invocation=invocation,
                arguments=arguments,
                arguments_hash=arguments_hash,
                token=token,
                step=step,
                key=key,
                lease=lease,
                progress=progress,
            )
        if recovery not in {
            ToolRecoveryAction.RESUME_AUTHORIZATION,
            ToolRecoveryAction.REEXECUTE,
            ToolRecoveryAction.REPLAY_IDEMPOTENCY_KEY,
        }:
            raise AssertionError(f"unhandled tool recovery action {recovery.value}")

        if not approval_granted and standing_authorization is None:
            if decision is None:
                raise AssertionError("policy decision was not evaluated")
            invocation = invocation.model_copy(update={"policy_decision": decision}, deep=True)
            if decision.decision is PolicyDecisionType.DENY:
                return await self._deny_invocation(
                    run, invocation, decision.reason_code, lease, tool.spec.output_trust
                )
            if decision.decision is PolicyDecisionType.REQUIRE_APPROVAL:
                standing_authorization = await check_authority(decision)
                if standing_authorization is None or not standing_authorization.allowed:
                    approval = await self._request_approval(
                        run,
                        call,
                        principal,
                        agent,
                        tool,
                        invocation,
                        decision,
                        lease,
                        token=token,
                        turn=_active_turn_facts(checkpoint),
                        standing=standing_authorization,
                    )
                    raise ApprovalRequiredError(approval.id)

        if invocation.status is ToolInvocationStatus.PROPOSED:
            async with self._uow_factory() as uow:
                invocation = await authorize_tool_invocation(
                    uow.invocations, invocation, self._clock, lease
                )
                authorization_payload: dict[str, object] = {
                    "name": call.name,
                    "call_id": call.call_id,
                }
                if standing_authorization is not None:
                    authorization_payload.update(
                        {
                            "authorization_kind": standing_authorization.authorization_kind,
                            "authorization_ref": standing_authorization.authorization_ref,
                            "authorization_reason": standing_authorization.reason_code,
                        }
                    )
                    # ADR-0129 G7: which use of a task grant this was, and the
                    # view of the unreviewed action it authorized.
                    if standing_authorization.use_ordinal is not None:
                        authorization_payload["authorization_use"] = (
                            standing_authorization.use_ordinal
                        )
                    if standing_authorization.authorization_view is not None:
                        authorization_payload["authorization_view"] = (
                            standing_authorization.authorization_view
                        )
                await self._event_in(
                    uow,
                    run,
                    "tool.call.authorized",
                    authorization_payload,
                    lease,
                )
        if invocation.status is ToolInvocationStatus.AUTHORIZED and progress[-1] == 7:
            progress.append(8)
        if invocation.status is ToolInvocationStatus.AUTHORIZED:
            running = invocation.model_copy(
                update={"status": ToolInvocationStatus.RUNNING, "updated_at": self._clock.now()},
                deep=True,
            )
            async with self._uow_factory() as uow:
                invocation = await uow.invocations.transition(
                    invocation.id,
                    ToolInvocationStatus.AUTHORIZED,
                    running,
                    lease=lease,
                )
                await self._event_in(
                    uow,
                    run,
                    "tool.call.started",
                    {"name": call.name, "call_id": call.call_id},
                    lease,
                )
        if invocation.status is ToolInvocationStatus.RUNNING and progress[-1] == 8:
            progress.append(9)
        if invocation.status is not ToolInvocationStatus.RUNNING:
            raise ConflictError(f"cannot recover tool invocation in {invocation.status.value}")

        if tool.spec.name == "conversation.ask_user":
            question_id = invocation.id
            if invocation.suspended_kind is None:
                suspended = invocation.model_copy(
                    update={
                        "suspended_kind": "user_input",
                        "suspended_ref": str(question_id),
                        "updated_at": self._clock.now(),
                    },
                    deep=True,
                )
                async with self._uow_factory() as uow:
                    invocation = await uow.invocations.transition(
                        invocation.id,
                        ToolInvocationStatus.RUNNING,
                        suspended,
                        lease=lease,
                    )
            elif invocation.suspended_kind != "user_input" or invocation.suspended_ref != str(
                question_id
            ):
                raise ConflictError("ask-user invocation has an invalid suspension marker")
            raise UserInputRequiredError(question_id, invocation.id)

        if tool.spec.name == DELEGATE_RUN_TOOL_NAME:
            if invocation.suspended_kind not in (None, "child_run"):
                raise ConflictError("delegate invocation has an invalid suspension marker")
            if self._delegations is None:
                return await self._finish(
                    run,
                    call,
                    tool,
                    invocation,
                    ToolResult(
                        ok=False,
                        content=[],
                        failure=ToolFailure(
                            kind=ToolFailureKind.TRANSPORT,
                            reason_code="tool.unavailable",
                            detail="delegation is not enabled in this deployment",
                            retryable=False,
                        ),
                    ),
                    lease,
                )
            try:
                delegation_request = DelegationRequest.model_validate(arguments)
            except ValueError as error:
                return await self._finish(
                    run,
                    call,
                    tool,
                    invocation,
                    ToolResult(
                        ok=False,
                        content=[],
                        failure=ToolFailure(
                            kind=ToolFailureKind.INVALID_ARGUMENTS,
                            reason_code="delegation.brief_invalid",
                            detail=f"delegation request failed validation: {error}",
                            retryable=False,
                        ),
                    ),
                    lease,
                )
            try:
                delegation = await self._delegations.materialize(
                    request=delegation_request,
                    run=run,
                    agent=agent,
                    principal=principal,
                    invocation=invocation,
                    pinned_tools=checkpoint.pinned_tool_specs,
                    lease=lease,
                )
            except DelegationValidationError as error:
                return await self._finish(
                    run,
                    call,
                    tool,
                    invocation,
                    ToolResult(
                        ok=False,
                        content=[],
                        failure=ToolFailure(
                            kind=ToolFailureKind.INVALID_ARGUMENTS,
                            reason_code=error.reason,
                            detail=str(error),
                            retryable=False,
                        ),
                    ),
                    lease,
                )
            raise ChildRunRequiredError(
                delegation.id,
                invocation.id,
                [
                    child.child_run_id
                    for child in delegation.children
                    if child.child_run_id is not None
                ],
            )

        effect_guard = asyncio.Lock()
        effect_authorized = False

        owner_call_seed = (
            run.seed_event_sequence
            if tool.spec.name == "mcp.bland_call.start_call"
            and standing_authorization is not None
            and standing_authorization.authorization_kind == OWNER_CALL_AUTHORIZATION_KIND
            else None
        )

        async def mark_effect_sent() -> None:
            nonlocal invocation, effect_authorized
            async with effect_guard:
                if not effect_authorized:
                    if self._before_effect is not None:
                        await self._before_effect(run, principal, invocation, lease)
                    effect_authorized = True
                if invocation.suspended_kind == _BRIDGE_APPROVAL:
                    # Consume before starting the runner. A crash from here on
                    # must not inherit permission to restart the script.
                    async with self._uow_factory() as uow:
                        invocation = await uow.invocations.transition(
                            invocation.id,
                            ToolInvocationStatus.RUNNING,
                            invocation.model_copy(
                                update={
                                    # Retain the decision solely for crash cleanup.
                                    "suspended_kind": _BRIDGE_REPLAY,
                                    "updated_at": self._clock.now(),
                                }
                            ),
                            lease=lease,
                        )
                if invocation.effect_sent_at is not None:
                    return
                marked_at = self._clock.now()
                pending = invocation.model_copy(
                    update={"effect_sent_at": marked_at, "updated_at": marked_at},
                    deep=True,
                )
                async with self._uow_factory() as uow:
                    if pending.tool_name == "mcp.bland_call.start_call":
                        # The same commit as the watermark proves this call is still unsent.
                        async with uow.calls.lock(principal):
                            dispatch_key = str(pending.id)
                            if await uow.calls.get(principal, "dispatch", dispatch_key) is None:
                                await uow.calls.put(
                                    CallRecord(
                                        tenant_id=principal.tenant_id,
                                        principal_id=principal.principal_id,
                                        kind="dispatch",
                                        key=dispatch_key,
                                        revision=1,
                                        payload={
                                            "active": False,
                                            "status": CALL_AWAITING_ADMISSION,
                                            "run_id": str(run.id),
                                            "session_id": str(run.session_id),
                                        },
                                        created_at=marked_at,
                                        updated_at=marked_at,
                                    ),
                                    expected_revision=0,
                                )
                    invocation = await uow.invocations.transition(
                        pending.id,
                        ToolInvocationStatus.RUNNING,
                        pending,
                        lease=lease,
                    )

        # A script's earlier bridge results reach no conversation, so they join
        # the batch's in the trust of each later bridge call (ADR-0277).
        bridge_results: list[ToolResultItem] = []
        bridge_approval: UUID | None = None
        pending_bridge_keys: set[str] = set()
        execution_timed_out = False
        can_suspend_script = offline_script and not approval_granted
        hold_deadline = monotonic_deadline
        if can_suspend_script and "timeout_seconds" in arguments:
            hold_deadline = min(hold_deadline, loop.time() + int(arguments["timeout_seconds"]))

        async def bridge_dispatch(
            name: str, bridge_arguments: dict[str, Any], bridge_call_id: str
        ) -> dict[str, Any]:
            nonlocal bridge_approval
            suspended = {
                "status": "suspended",
                "reason_code": "bridge.approval_hold_expired",
                "retryable": False,
            }
            if bridge_approval is not None:
                return suspended
            # A script may write a tool's name the way the model is shown it;
            # everything below sees the tool's own name (ADR-0342 decision 12).
            name = _script_tool_name(name, checkpoint.pinned_tool_names)
            # The session names a call by its position in its script. The
            # pipeline names it by what was asked for there as well, so its
            # invocation, a recorded refusal and its charge all follow one
            # identity (ADR-0342). A script executed again that asks for
            # something else at a position is then making a new call.
            bridge_call = ToolCallItem(
                call_id=_bridged_call_identity(bridge_call_id, name, bridge_arguments),
                item_index=0,
                name=name,
                arguments=bridge_arguments,
                raw_arguments=json.dumps(
                    bridge_arguments, ensure_ascii=False, separators=(",", ":")
                ),
            )
            # A script has no conversation to carry a control update or a
            # suspension, and a sandbox tool would start a second execution in
            # the workspace this one still holds (ADR-0342).
            try:
                bridged = self._resolve_pinned_tool(checkpoint, name, principal)
            except NotFoundError:
                bridged = None
            if bridged is not None and (
                bridged.spec.kind is ToolKind.CONTROL or bridged.spec.target_kind == "sandbox"
            ):
                return {
                    "status": "denied",
                    "reason_code": "bridge.tool_not_bridgeable",
                    "retryable": False,
                }
            # A bridged call counts against the run's tool-call limit. The loop
            # states the room the step has; the refusal reads like a direct
            # call's. The call is recorded on the run before it is dispatched,
            # so a pause or a stop cannot lose it. Only the same call at the
            # same position is a repeat.
            charged_as = bridge_call.call_id
            if (
                step.bridge_call_allowance is not None
                and charged_as not in run.usage.unsettled_bridged_calls
            ):
                if len(run.usage.unsettled_bridged_calls) >= step.bridge_call_allowance:
                    return {
                        "status": "failed",
                        "reason_code": "tool.budget_exhausted",
                        "retryable": False,
                    }
                await self._record_bridged_call(run, charged_as, lease)
            approval_poll_seconds = 0.2
            while True:
                token.raise_if_cancelled()
                try:
                    item = await self._dispatch_one(
                        run=run,
                        checkpoint=checkpoint,
                        call=bridge_call,
                        principal=principal,
                        step=step,
                        agent=agent,
                        token=token,
                        lease=lease,
                        parallel_group=None,
                        batch_results=(*batch_results, *bridge_results),
                        pending_bridge_keys=pending_bridge_keys if can_suspend_script else None,
                    )
                    break
                except ApprovalRequiredError as pending:
                    # The enclosing call and command clocks started before the
                    # bridge hold. Stop polling before either can strand the card.
                    if can_suspend_script and loop.time() + approval_poll_seconds >= hold_deadline:
                        bridge_approval = pending.approval_id
                        return suspended
                    await asyncio.sleep(approval_poll_seconds)
                    approval_poll_seconds = min(2.0, approval_poll_seconds * 2)
            bridge_results.append(item)
            if not item.is_error:
                return {
                    "status": "succeeded",
                    "result": [part.model_dump(mode="json") for part in item.content],
                    "retryable": False,
                }
            if item.content and isinstance(item.content[0], TextPart):
                try:
                    outcome = ToolOutcome.model_validate_json(item.content[0].text)
                except ValueError:
                    pass
                else:
                    response: dict[str, Any] = {
                        "status": outcome.status.value,
                        "reason_code": outcome.reason_code,
                        "retryable": outcome.retryable,
                    }
                    # Only the public, untrusted repair text that the tool
                    # already returned. Never forward exception details.
                    if name in {"job.manage", "cockpit.prepare"}:
                        response["feedback"] = (
                            item.content[1].text[:2000]
                            if len(item.content) > 1
                            and isinstance(item.content[1], TextPart)
                            and item.trust is TrustLevel.EXTERNAL_UNTRUSTED
                            else outcome.message
                        )
                    return response
            return {
                "status": "failed",
                "reason_code": "bridge.invalid_tool_result",
                "retryable": False,
            }

        effective_timeout = max(
            0.0,
            min(
                (deadline - self._clock.now()).total_seconds(),
                monotonic_deadline - loop.time(),
            ),
        )
        monotonic_deadline = min(monotonic_deadline, loop.time() + effective_timeout)
        execution_context = ToolExecutionContext(
            invocation_id=invocation.id,
            call_id=call.call_id,
            run_id=run.id,
            session_id=run.session_id,
            tenant_id=run.tenant_id,
            principal=principal,
            step_number=step.step_number,
            attempt_number=1,
            lease_epoch=run.lease_epoch if lease is None else lease.lease_epoch,
            idempotency_key=key,
            deadline_at=deadline,
            run_deadline_at=run.deadline_at,
            dispatch_constraint=(
                standing_authorization.dispatch_constraint
                if standing_authorization is not None and standing_authorization.allowed
                else None
            ),
            required_mcp_catalog_hash=(
                tool.spec.version
                if standing_authorization is not None
                and (
                    standing_authorization.reason_code == "owner.request.highlight_reel"
                    or standing_authorization.required_mcp_signed_in_at is not None
                )
                else None
            ),
            required_mcp_signed_in_at=(
                standing_authorization.required_mcp_signed_in_at if standing_authorization else None
            ),
            required_mcp_request=(
                standing_authorization.required_mcp_request if standing_authorization else None
            ),
            request_approval_id=_job_request_approval_id(standing_authorization),
            owner_call_seed_sequence=owner_call_seed,
            owner_call_expires_at=(
                standing_authorization.owner_call_expires_at if standing_authorization else None
            ),
            owner_call_brief=(
                standing_authorization.owner_call_brief if standing_authorization else None
            ),
            timeout_seconds=effective_timeout,
            monotonic_deadline=monotonic_deadline,
            maximum_output_bytes=tool.spec.maximum_output_bytes,
            target=ExecutionTarget(
                kind=tool.spec.target_kind,
                isolated=tool.spec.target_kind in {"sandbox", "browser_provider"},
                network_enabled=tool.spec.target_kind in _NETWORK_TARGET_KINDS,
                device_id=tool.spec.device_id,
            ),
            workspace=(
                None
                if self._workspace_factory is None
                or (
                    tool.spec.target_kind != "sandbox"
                    and tool.spec.side_effect
                    not in {SideEffectClass.WORKSPACE_READ, SideEffectClass.WORKSPACE_WRITE}
                )
                else self._workspace_factory.for_run(
                    run.tenant_id, run.id, run.lease_epoch if lease is None else lease.lease_epoch
                )
            ),
            artifacts=(
                _UnavailableCollaborator()
                if self._artifact_writers is None
                else self._artifact_writers.for_run(
                    tenant_id=run.tenant_id,
                    principal_id=principal.principal_id,
                    session_id=run.session_id,
                    run_id=run.id,
                    origin=_writer_origin(tool, arguments),
                )
            ),
            credentials=(
                UnavailableCredentialResolver()
                if tool.spec.target_kind == "sandbox"
                else self._credentials
            ),
            bridge_dispatch=(bridge_dispatch if tool.spec.target_kind == "sandbox" else None),
            job_model=(
                await self._job_model_factory(run, agent, lease)
                if tool.spec.target_kind == "job" and self._job_model_factory is not None
                else None
            ),
            working_state=deepcopy(checkpoint.working_state),
            loaded_skills=tuple(body.model_dump(mode="json") for body in checkpoint.loaded_skills),
            available_tools=frozenset(checkpoint.pinned_tool_names or agent.enabled_tools),
            origin_trust=invocation.origin_trust,
            argument_trust=_argument_trust(arguments, checkpoint, tool_name=tool.spec.name),
            run_kind=run.kind.value,
            cancellation=token,
            mark_effect_sent=mark_effect_sent,
        )
        if self._uow_factory.is_open():
            raise RuntimeError("tool execution cannot begin while a unit of work is open")
        if progress[-1] == 9:
            progress.append(10)
        browser_operation = tool.spec.target_kind == "browser_provider" and tool.spec.name in {
            "browser.navigate",
            "browser.observe",
            "browser.act",
            "browser.upload",
        }
        async with AsyncExitStack() as activity:
            activity.enter_context(
                log_context(
                    run_id=str(run.id),
                    session_id=str(run.session_id),
                    tenant_id=run.tenant_id,
                    tool_invocation_id=str(invocation.id),
                )
            )
            on_progress = await activity.enter_async_context(
                publish_browser_progress(
                    self._live_events if browser_operation else None,
                    session_id=run.session_id,
                    run_id=run.id,
                    call_id=call.call_id,
                    name=tool.spec.name,
                )
            )
            diagnostics = activity.enter_context(
                collect_browser_diagnostics(
                    clock=loop.time,
                    enabled=browser_operation,
                    on_progress=on_progress,
                )
            )
            try:
                if effective_timeout <= 0:
                    raise TimeoutError
                async with asyncio.timeout_at(monotonic_deadline):
                    if tool.spec.side_effect is not SideEffectClass.NONE:
                        await mark_effect_sent()
                    try:
                        with browser_phase("operation", "orchestrator") as phase:
                            result = await tool.execute(arguments, execution_context)
                            if result.failure is not None:
                                phase.outcome = "failed"
                                phase.failure = browser_failure_category(result.failure.reason_code)
                    except ToolTrustRejectedError as trust_error:
                        result = ToolResult(
                            ok=False,
                            content=[],
                            failure=ToolFailure(
                                kind=ToolFailureKind.INVALID_ARGUMENTS,
                                reason_code=(
                                    "tool.memory.statement_not_owner_grounded"
                                    if isinstance(trust_error, ToolStatementNotGroundedError)
                                    else "tool.memory.manual_trust_rejected"
                                    if tool.spec.name == "memory.remember"
                                    else "tool.trust_rejected"
                                ),
                                detail="tool rejected content with insufficient provenance trust",
                                retryable=False,
                            ),
                        )
                    except ToolValidationError:
                        result = ToolResult(
                            ok=False,
                            content=[],
                            failure=ToolFailure(
                                kind=ToolFailureKind.INVALID_ARGUMENTS,
                                reason_code="tool.arguments_invalid",
                                detail="tool rejected the validated arguments",
                                retryable=False,
                            ),
                        )
                if result.ok:
                    validate_output(result.structured, tool.spec.output_schema)
                    if progress[-1] == 10:
                        progress.append(11)
                if result.ok:
                    result = await self._artifactize_large_output(
                        result=result,
                        tool=tool,
                        run=run,
                        principal=principal,
                        capture_reader=_capture_reader_reachable(checkpoint, agent),
                    )
                    if progress[-1] == 11:
                        progress.append(12)
                if result.ok:
                    validate_output(result.structured, tool.spec.output_schema)
            except TimeoutError:
                execution_timed_out = True
                media_generation = tool.spec.name in {"image.generate", "video.generate"}
                settled = await self._undispatched_call_failure(invocation, principal)
                timeout_uncertain = (
                    invocation.effect_sent_at is not None
                    and invocation.idempotency_class is IdempotencyClass.NON_IDEMPOTENT
                    and not media_generation
                    and settled is None
                )
                browser_uncertain = timeout_uncertain and browser_operation
                result = ToolResult(
                    ok=False,
                    content=[],
                    failure=ToolFailure(
                        kind=(
                            ToolFailureKind.OUTCOME_UNKNOWN
                            if timeout_uncertain
                            else ToolFailureKind.TIMEOUT
                        ),
                        reason_code=(
                            "tool.browser.outcome_unknown"
                            if browser_uncertain
                            else "tool.outcome_unknown"
                            if timeout_uncertain
                            else "tool.media.timeout"
                            if media_generation
                            else "tool.timeout"
                        ),
                        detail="tool timeout elapsed",
                        retryable=not (media_generation or timeout_uncertain),
                    ),
                )
                if settled is not None and settled.reason_code != CALL_DISPATCH_INTERRUPTED:
                    result = ToolResult(ok=False, content=[], failure=settled)
            except WorkspaceEscape:
                result = ToolResult(
                    ok=False,
                    content=[],
                    failure=ToolFailure(
                        kind=ToolFailureKind.INVALID_ARGUMENTS,
                        reason_code="tool.arguments_invalid",
                        detail="workspace path failed containment validation",
                        retryable=False,
                    ),
                )
            except ToolValidationError:
                result = ToolResult(
                    ok=False,
                    content=[],
                    failure=ToolFailure(
                        kind=ToolFailureKind.OUTPUT_INVALID,
                        reason_code="tool.output_invalid",
                        detail="tool output schema validation failed",
                        retryable=False,
                    ),
                )
            except (RunCancelledError, BudgetExceededError, DatabaseCapacityError, NotFoundError):
                raise
            # Tool implementation failures are deliberately normalized at this boundary.
            except Exception as exc:
                # Exception text may contain private upstream bodies or credentials.
                log_failure(
                    logger,
                    "tool_execution_failed",
                    exc,
                    phase="tool",
                    diagnostic_id=str(self._ids.new_id()),
                    tool_name=tool.spec.name,
                    run_id=str(run.id),
                    session_id=str(run.session_id),
                    tool_invocation_id=str(invocation.id),
                )
                result = ToolResult(
                    ok=False,
                    content=[],
                    failure=ToolFailure(
                        kind=ToolFailureKind.INTERNAL,
                        reason_code="tool.internal_error",
                        detail="tool raised an unexpected exception",
                        retryable=False,
                    ),
                )
        # A deadline can interrupt dispatch after the inner transaction commits,
        # before it raises ApprovalRequiredError. Recover only this script's
        # unfinished calls, and only a durable wait, never an uncertain effect.
        if (
            bridge_approval is None
            and pending_bridge_keys
            and (
                execution_timed_out
                or (result.structured is not None and result.structured.get("timed_out") is True)
            )
        ):
            token.raise_if_cancelled()
            async with self._uow_factory() as uow:
                for inner_key in sorted(pending_bridge_keys):
                    inner = await uow.invocations.find_by_idempotency_key(run.id, inner_key)
                    if (
                        inner is not None
                        and inner.status is ToolInvocationStatus.WAITING_FOR_APPROVAL
                        and inner.suspended_kind == "approval"
                        and inner.suspended_ref
                    ):
                        # A timeout in revalidation leaves the decided invocation
                        # waiting. It cannot spend the same restart a second time.
                        saved_id = UUID(inner.suspended_ref)
                        if saved_id == replay_approval:
                            continue
                        bridge_approval = saved_id
                        break
        if (
            replay_approval is not None
            and bridge_approval != replay_approval
            and await self._close_missed_bridge_call(run, principal, replay_approval, lease)
            and (
                result.failure is None or result.failure.kind is not ToolFailureKind.OUTCOME_UNKNOWN
            )
        ):
            result = ToolResult(
                ok=False,
                content=[],
                failure=ToolFailure(
                    kind=ToolFailureKind.INTERNAL,
                    reason_code="bridge.action_not_replayed",
                    detail=message_for("bridge.action_not_replayed"),
                    retryable=False,
                ),
            )
        if bridge_approval is not None:
            token.raise_if_cancelled()
            async with self._uow_factory() as uow:
                await uow.invocations.transition(
                    invocation.id,
                    ToolInvocationStatus.RUNNING,
                    invocation.model_copy(
                        update={
                            "suspended_kind": _BRIDGE_APPROVAL,
                            "suspended_ref": str(bridge_approval),
                            "updated_at": self._clock.now(),
                        }
                    ),
                    lease=lease,
                )
            raise ApprovalRequiredError(bridge_approval)
        if replay_approval is not None:
            invocation = invocation.model_copy(
                update={"suspended_kind": None, "suspended_ref": None}
            )
        if (
            result.failure is not None
            and invocation.tool_name == "mcp.bland_call.start_call"
            and result.failure.kind is not ToolFailureKind.TIMEOUT
        ):
            # A tool can fail before its interceptor is reached. Close its unsent
            # entry as well; preserve specific transport and validation errors.
            settled = await self._undispatched_call_failure(invocation, principal)
            if settled is not None and (
                result.failure.kind is ToolFailureKind.OUTCOME_UNKNOWN
                or result.failure.external_text == settled.reason_code
            ):
                result = ToolResult(ok=False, content=[], failure=settled)
        prepared_update = _PreparedContextUpdate()
        if result.ok:
            try:
                prepared_update = self._prepare_context_update(
                    checkpoint,
                    tool.spec,
                    result.structured,
                )
            except (ConflictError, ValueError):
                result = ToolResult(
                    ok=False,
                    content=[],
                    failure=ToolFailure(
                        kind=ToolFailureKind.OUTPUT_INVALID,
                        reason_code="tool.output_invalid",
                        detail="control tool returned an invalid context update",
                        retryable=False,
                    ),
                )
        result_item = await self._finish(
            run,
            call,
            tool,
            invocation,
            result,
            lease,
            browser_diagnostics=diagnostics.snapshot() if browser_operation else None,
        )
        if progress[-1] == 12:
            progress.extend((13, 14))
        if result.ok:
            self._apply_context_update(checkpoint, prepared_update)
            if result.evidence_key is not None:
                # ADR-0130: the loop reads what this call observed, once the
                # batch completes; it never reaches the model or a stored row.
                evidence = checkpoint.working_state.setdefault("tool_evidence", {})
                if isinstance(evidence, dict):
                    evidence[call.call_id] = result.evidence_key
        return result_item

    @browser_phase_call("projection", "orchestrator")
    async def _artifactize_large_output(
        self,
        *,
        result: ToolResult,
        tool: Tool,
        run: Run,
        principal: Principal,
        capture_reader: bool = False,
    ) -> ToolResult:
        result = result.model_copy(update={"context_content": None})
        rendered = content_bytes(result.content)
        # Each reader returns a bounded page. Excerpting it again would lose
        # the page boundary and write a redundant capture (ADRs 0261 and 0408).
        budget = (
            tool.spec.maximum_output_bytes
            if tool.spec.name in {CAPTURE_READER_TOOL_NAME, "artifact.read", "artifact.list"}
            else min(tool.spec.maximum_output_bytes, self._inline_output_bytes)
        )
        if len(rendered) <= budget:
            result.metrics["output_bytes"] = len(rendered)
            return result
        if self._artifact_writers is None:
            return ToolResult(
                ok=False,
                content=[],
                failure=ToolFailure(
                    kind=ToolFailureKind.OUTPUT_TOO_LARGE,
                    reason_code="tool.output_invalid",
                    detail="tool output exceeded its inline byte limit",
                    retryable=False,
                ),
            )
        hard_ceiling = tool.spec.maximum_output_bytes * self._hard_ceiling_multiplier
        artifact_bytes = rendered[:hard_ceiling]
        partial_capture = len(artifact_bytes) < len(rendered)
        structured = None if result.structured is None else dict(result.structured)
        if structured is not None and len(rendered) > tool.spec.maximum_output_bytes:
            structured_budget = tool.spec.maximum_output_bytes
            for key in ("stdout", "stderr"):
                value = structured.get(key)
                if isinstance(value, str) and len(value.encode("utf-8")) > structured_budget // 2:
                    structured[key] = (
                        value.encode("utf-8")[: structured_budget // 4].decode(
                            "utf-8", errors="ignore"
                        )
                        + "\n[TRUNCATED]"
                    )
        # Validate the bounded structured candidate before creating a durable
        # artifact, so a schema failure cannot leave an unreferenced object.
        validate_output(structured, tool.spec.output_schema)

        async def stream() -> AsyncIterator[bytes]:
            yield artifact_bytes

        trust = _effective_output_trust(result, tool)
        writer = self._artifact_writers.for_run(
            tenant_id=run.tenant_id,
            principal_id=principal.principal_id,
            session_id=run.session_id,
            run_id=run.id,
            origin=ArtifactOrigin.TOOL_OUTPUT,
        )
        filename = f"{tool.spec.name.replace('.', '-')}-output"
        filename += ".partial.json" if partial_capture else ".json"
        media_type = "application/octet-stream" if partial_capture else "application/json"
        capture_label = (
            f"captured first {len(artifact_bytes):,} of {len(rendered):,} bytes"
            if partial_capture
            else "full output"
        )
        # Only an untrusted capture opens for the reader (ADR-0261); any other
        # marker says that nothing can open it (ADR-0260).
        sections = (
            CaptureSections(
                capture_text(artifact_bytes), artifact_id=UUID(int=0), tool=tool.spec.name
            ).count
            if capture_reader and trust is TrustLevel.EXTERNAL_UNTRUSTED
            else None
        )

        def note(artifact_id: UUID) -> str:
            return _CAPTURE_NOTE if sections is None else _reader_note(artifact_id, sections)

        # Reject a tiny per-tool limit before creating an orphaned capture.
        try:
            output_excerpt(
                rendered,
                budget=budget,
                location=f"artifact:{UUID(int=0)}",
                capture_label=capture_label,
                note=note(UUID(int=0)),
                reference=FileReferencePart(
                    artifact_id=UUID(int=0), media_type=media_type, filename=filename
                ),
            )
        except ValueError:
            return ToolResult(
                ok=False,
                content=[],
                failure=ToolFailure(
                    kind=ToolFailureKind.OUTPUT_TOO_LARGE,
                    reason_code="tool.output_invalid",
                    detail="tool byte limit cannot hold an artifact reference",
                    retryable=False,
                ),
            )
        ref = await writer.create(
            stream(),
            filename,
            media_type,
            trust,
            metadata={
                CAPTURE_METADATA_KEY: {
                    "tool": tool.spec.name,
                    "required_scopes": sorted(tool.spec.required_scopes),
                }
            },
        )
        reference = FileReferencePart(
            artifact_id=ref.artifact_id,
            media_type=ref.media_type,
            filename=filename,
        )

        excerpt = output_excerpt(
            rendered,
            budget=budget,
            location=f"artifact:{ref.artifact_id}",
            capture_label=capture_label,
            note=note(ref.artifact_id),
            reference=reference,
        )
        if (
            result.ok
            and tool.spec.name in {"browser.navigate", "browser.observe", "browser.act"}
            and tool.spec.target_kind == "browser_provider"
            and structured is not None
            and not partial_capture
        ):
            projected = browser_context_projection(structured, budget=budget, reference=reference)
            if projected is not None:
                excerpt = projected
        # Preserve the pre-existing canonical result for provenance validators
        # and machine callers. Only a per-tool oversize result loses canonical
        # inline bytes, exactly as it did before the smaller context allowance.
        canonical_fits = len(rendered) <= tool.spec.maximum_output_bytes
        return result.model_copy(
            update={
                "content": result.content if canonical_fits else excerpt,
                "context_content": excerpt if canonical_fits else None,
                "structured": structured,
                "artifacts": [
                    *result.artifacts,
                    {
                        "artifact_id": str(ref.artifact_id),
                        "sha256": ref.sha256,
                        "size_bytes": ref.size_bytes,
                        "media_type": ref.media_type,
                        "role": "truncated_output",
                    },
                ],
                "metrics": {
                    "output_bytes": len(rendered),
                    "captured_bytes": len(artifact_bytes),
                    "discarded_bytes": len(rendered) - len(artifact_bytes),
                    "truncated": 1,
                },
            },
            deep=True,
        )

    def _proposed_action(
        self,
        run: Run,
        checkpoint: RunCheckpoint,
        step: Step,
        tool: Tool,
        invocation: ToolInvocation,
        arguments: dict[str, Any],
        arguments_hash: str,
    ) -> ProposedAction:
        return ProposedAction(
            kind=_action_kind(tool),
            action_id=invocation.id,
            tenant_id=run.tenant_id,
            session_id=run.session_id,
            run_id=run.id,
            step_number=step.step_number,
            name=tool.spec.name,
            version=tool.spec.version,
            summary=f"Run {tool.spec.name} with validated arguments.",
            side_effect=tool.spec.side_effect,
            risk=tool.spec.risk,
            idempotency=tool.spec.idempotency,
            required_scopes=set(tool.spec.required_scopes),
            arguments=arguments,
            normalized_arguments_hash=arguments_hash,
            argument_trust=_argument_trust(arguments, checkpoint, tool_name=tool.spec.name),
            origin_trust=invocation.origin_trust,
            newest_user_trust=_active_turn_facts(checkpoint).newest_user_trust,
            submitted_skill_draft=(
                tool.spec.name == SKILL_MANAGE_TOOL_NAME
                and invocation.call_id == skill_draft_call_id(run.id)
            ),
            target=ExecutionTarget(
                kind=tool.spec.target_kind,
                isolated=tool.spec.target_kind in {"sandbox", "browser_provider"},
                network_enabled=tool.spec.target_kind in _NETWORK_TARGET_KINDS,
                device_id=tool.spec.device_id,
                server_id=tool.spec.server_id,
            ),
            evaluated_at=self._clock.now(),
        )

    async def _standing_authorization(
        self,
        *,
        run: Run,
        checkpoint: RunCheckpoint,
        principal: Principal,
        agent: AgentSpec,
        step: Step,
        tool: Tool,
        invocation: ToolInvocation,
        arguments: dict[str, Any],
        arguments_hash: str,
        decision: PolicyDecision,
        action_deadline: datetime,
    ) -> StandingAuthorization | None:
        if self._standing_authorizer is None:
            return None
        action = self._proposed_action(
            run,
            checkpoint,
            step,
            tool,
            invocation,
            arguments,
            arguments_hash,
        )
        if action.submitted_skill_draft:
            return None
        turn = _active_turn_facts(checkpoint)
        if action.side_effect in turn.review_effects:
            return None
        if action.name == "records.write_table":
            turn = turn.model_copy(
                update={"project_table_sources_only": _project_table_sources_only(checkpoint)}
            )
        mailbox = _private_mailbox_server(checkpoint, action.name)
        if mailbox is not None:
            turn = turn.model_copy(update={"private_mailbox_server": mailbox})
        try:
            authorization = await self._standing_authorizer.authorize(
                action=action,
                decision=decision,
                principal=principal,
                run=run,
                agent_version=agent.version,
                action_deadline=action_deadline,
                turn=turn,
            )
        except DatabaseCapacityError:
            raise
        except Exception:
            logger.exception(
                "standing_authorization_failed",
                extra={"tool_name": tool.spec.name},
            )
            return None
        if authorization.allowed and (
            authorization.authorization_kind is None or authorization.authorization_ref is None
        ):
            logger.error(
                "standing_authorization_missing_evidence",
                extra={"tool_name": tool.spec.name},
            )
            return None
        return authorization

    async def _record_bridged_call(
        self, run: Run, bridge_call_id: str, lease: WorkerLease | None
    ) -> None:
        """Record a bridged call on the run until its step is settled (ADR-0342).

        The identity is added before the first await, so two calls dispatched
        together cannot both take the last place the limit has.
        """

        previous = run.usage
        run.usage = previous.model_copy(
            update={"unsettled_bridged_calls": [*previous.unsettled_bridged_calls, bridge_call_id]},
            deep=True,
        )
        try:
            async with self._uow_factory() as uow:
                await uow.runs.update_counters(run, lease=lease)
        except BaseException:
            run.usage = run.usage.model_copy(
                update={
                    "unsettled_bridged_calls": [
                        recorded
                        for recorded in run.usage.unsettled_bridged_calls
                        if recorded != bridge_call_id
                    ]
                },
                deep=True,
            )
            raise

    async def _tool_request_offer(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        decision: PolicyDecision,
        run: Run,
        principal: Principal,
        turn: AuthorizationTurn | None,
    ) -> MagicPathRequestGrantOffer | None:
        """Build a tool-name offer for the card, falling back to ordinary approval."""

        make = self._make_magicpath_request_offer
        if make is None or tool.spec.name not in MAGICPATH_TOOLS:
            return None
        try:
            return await make(tool.spec.name, arguments, decision, run, principal, turn)
        except (RunCancelledError, BudgetExceededError, DatabaseCapacityError):
            raise
        except Exception:
            logger.exception("tool_request_offer_failed", extra={"tool_name": tool.spec.name})
            return None

    async def _request_approval(
        self,
        run: Run,
        call: ToolCallItem,
        principal: Principal,
        agent: AgentSpec,
        tool: Tool,
        invocation: ToolInvocation,
        decision: PolicyDecision,
        lease: WorkerLease | None,
        *,
        token: CancellationToken,
        turn: AuthorizationTurn | None = None,
        standing: StandingAuthorization | None = None,
    ) -> ApprovalRequest:
        """Persist a decision card only while the run can still accept a response."""
        if invocation.normalized_arguments is None or invocation.normalized_arguments_hash is None:
            raise ConflictError("approval action has no normalized arguments")
        token.raise_if_cancelled()
        action_summary = generic_action_summary(tool.spec)
        approval_arguments = dict(invocation.normalized_arguments)
        offer: BrowserTaskGrantOffer | None = None
        request_offer: BrowserRequestGrantOffer | None = None
        request_offer_refused: str | None = None
        job_request_offer: JobRequestGrantOffer | None = None
        not_covered = _task_grant_not_covered(standing)
        in_session = getattr(tool, "approval_view_in_session", None)
        approval_view = getattr(tool, "approval_view", None)
        try:
            if in_session is not None:
                presentation = cast(
                    ApprovalPresentation,
                    await in_session(
                        approval_arguments,
                        run=run,
                        principal=principal,
                        turn=turn,
                        not_covered=not_covered,
                    ),
                )
                action_summary = presentation.summary
                approval_arguments = dict(presentation.arguments)
                offer = presentation.task_grant_offer
                request_offer = presentation.request_grant_offer
                request_offer_refused = presentation.request_offer_refused
                job_request_offer = presentation.job_request_grant_offer
            elif approval_view is not None:
                action_summary, approval_arguments = await approval_view(
                    approval_arguments,
                    tenant_id=run.tenant_id,
                )
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            # A presenter that fails keeps the legacy card and makes no offer.
            logger.exception(
                "approval_view_failed",
                extra={"tool_name": tool.spec.name},
            )
            action_summary = generic_action_summary(tool.spec)
            approval_arguments = dict(invocation.normalized_arguments)
            offer = None
            request_offer = None
            job_request_offer = None
        script_request_offer = await self._tool_request_offer(
            tool, invocation.normalized_arguments, decision, run, principal, turn
        )
        token.raise_if_cancelled()
        now = self._clock.now()
        approval = ApprovalRequest(
            id=self._ids.new_id(),
            tenant_id=run.tenant_id,
            principal_id=principal.principal_id,
            session_id=run.session_id,
            run_id=run.id,
            action_kind=_action_kind(tool),
            action_id=invocation.id,
            tool_invocation_id=invocation.id,
            status=ApprovalStatus.PENDING,
            action_summary=action_summary,
            tool_name=tool.spec.name,
            arguments=_approval_argument_view(approval_arguments),
            argument_digests=_approval_argument_digests(approval_arguments),
            normalized_arguments_hash=invocation.normalized_arguments_hash,
            required_scopes=set(tool.spec.required_scopes),
            agent_version=agent.version,
            risk=tool.spec.risk,
            policy_reason=decision.reason_code,
            policy_reason_text=approval_reason(decision, tool.spec.side_effect),
            policy_decision=decision,
            policy_version=decision.policy_version,
            expires_at=min(
                now + timedelta(seconds=self._approval_expiry_seconds[tool.spec.risk]),
                run.deadline_at or datetime.max.replace(tzinfo=now.tzinfo),
            ),
            created_at=now,
            task_grant_offer=offer,
            request_grant_offer=request_offer,
            request_offer_refused=request_offer_refused,
            job_request_grant_offer=job_request_offer,
            script_request_grant_offer=script_request_offer,
            task_grant_not_covered=not_covered,
            research_not_covered=_research_not_covered(standing),
        )
        waiting = invocation.model_copy(
            update={
                "status": ToolInvocationStatus.WAITING_FOR_APPROVAL,
                "policy_decision": decision,
                "suspended_kind": "approval",
                "suspended_ref": str(approval.id),
                "updated_at": now,
            },
            deep=True,
        )
        async with self._uow_factory() as uow:
            created = await uow.approvals.create(approval)
            try:
                await uow.invocations.transition(
                    invocation.id, invocation.status, waiting, lease=lease
                )
            except BaseException:
                with suppress(BaseException):
                    await uow.approvals.discard_pending(created.id)
                raise
        return created

    async def _resume_approval(
        self,
        *,
        run: Run,
        checkpoint: RunCheckpoint,
        call: ToolCallItem,
        principal: Principal,
        agent: AgentSpec,
        tool: Tool,
        invocation: ToolInvocation,
        arguments: dict[str, Any],
        arguments_hash: str,
        token: CancellationToken,
        step: Step,
        key: str,
        lease: WorkerLease | None,
        progress: list[int],
    ) -> ToolResultItem:
        async with self._uow_factory() as uow:
            approval = await uow.approvals.get_by_action(invocation.id)
        if approval is None:
            raise ConflictError("waiting invocation has no approval")
        if approval.status is ApprovalStatus.PENDING:
            raise ApprovalRequiredError(approval.id)
        if approval.status is not ApprovalStatus.APPROVED:
            reason = {
                ApprovalStatus.DENIED: "approval.denied",
                ApprovalStatus.EXPIRED: "approval.expired",
                ApprovalStatus.CANCELLED: "approval.cancelled",
            }[approval.status]
            return await self._deny_invocation(
                run, invocation, reason, lease, tool.spec.output_trust
            )
        current = principal
        if self._current_principal is not None:
            if (
                self._current_principal.tenant_id != principal.tenant_id
                or self._current_principal.principal_id != principal.principal_id
            ):
                raise ConflictError("approval principal does not match the run principal")
            current = principal.model_copy(
                update={
                    "scopes": principal.scopes & self._current_principal.scopes,
                },
                deep=True,
            )
        action = self._proposed_action(
            run,
            checkpoint,
            step,
            tool,
            invocation,
            arguments,
            arguments_hash,
        )
        # The owner has approved these exact bytes. A secondary signal whose only
        # power is to summon the owner is not asked again; the recovery policy is
        # the deterministic engine.
        revalidated = await self._recovery_policy.evaluate(action, current, run)
        async with self._uow_factory() as uow:
            approval = await uow.approvals.record_revalidation(
                invocation.id, revalidated.policy_version
            )
        denial_reason = revalidation_denial_reason(
            approval,
            arguments_hash=arguments_hash,
            principal_scopes=current.scopes,
            agent_version=agent.version,
            policy_version=revalidated.policy_version,
            policy_decision=revalidated.decision,
        )
        if denial_reason is not None:
            return await self._deny_invocation(
                run, invocation, denial_reason, lease, tool.spec.output_trust
            )
        approved = invocation.model_copy(
            update={
                "status": ToolInvocationStatus.AUTHORIZED,
                "policy_decision": revalidated,
                "suspended_kind": None,
                "suspended_ref": None,
                "updated_at": self._clock.now(),
            },
            deep=True,
        )
        async with self._uow_factory() as uow:
            invocation = await uow.invocations.transition(
                invocation.id,
                ToolInvocationStatus.WAITING_FOR_APPROVAL,
                approved,
                lease=lease,
            )
            await self._event_in(
                uow,
                run,
                "tool.call.authorized",
                {"name": call.name, "call_id": call.call_id},
                lease,
            )
        return await self._execute_once(
            run=run,
            checkpoint=checkpoint,
            call=call,
            principal=current,
            agent=agent,
            step=step,
            tool=tool,
            arguments=arguments,
            arguments_hash=arguments_hash,
            key=key,
            token=token,
            lease=lease,
            approval_granted=True,
            parallel_group=invocation.parallel_group,
            progress=progress,
            lock_acquired=True,
        )

    def _parallel_ok(
        self,
        calls: list[ToolCallItem],
        run: Run,
        checkpoint: RunCheckpoint,
        principal: Principal,
        agent: AgentSpec,
    ) -> bool:
        if (
            len(calls) <= 1
            or len(calls) > self._max_parallel_calls
            or run.tool_call_count + len(calls) > run.limits.max_tool_calls
        ):
            return False
        read_only_effects = {
            SideEffectClass.NONE,
            SideEffectClass.WORKSPACE_READ,
            SideEffectClass.NETWORK_READ,
        }
        enabled_names: frozenset[str]
        for wrapped in calls:
            call = wrapped
            if _unwraps_deferred_call(wrapped, agent):
                target = resolve_deferred_target(wrapped, checkpoint)
                if isinstance(target, str):
                    return False
                call = target
            try:
                tool = self._resolve_pinned_tool(checkpoint, call.name, principal)
            except NotFoundError:
                return False
            enabled_names = _enabled_names(tool.spec, agent, checkpoint)
            if (
                call.name not in enabled_names
                or not tool.spec.required_scopes.issubset(principal.scopes)
                or tool.spec.side_effect not in read_only_effects
                or not tool.spec.allow_parallel
                or tool.spec.recovery_idempotency is not IdempotencyClass.READ_ONLY
            ):
                return False
        return True

    def _resolve_pinned_tool(
        self,
        checkpoint: RunCheckpoint,
        name: str,
        principal: Principal,
    ) -> Tool:
        pinned = checkpoint.pinned_tool_specs.get(name)
        return self._registry.get(
            name,
            pinned.version if pinned is not None else checkpoint.pinned_tool_versions.get(name),
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            source=None if pinned is None else pinned.source,
            server_id=None if pinned is None else pinned.server_id,
            device_id=None if pinned is None else pinned.device_id,
        )

    async def _close_missed_bridge_call(
        self, run: Run, principal: Principal, approval_id: UUID, lease: WorkerLease | None
    ) -> bool:
        """A different replay path must not leave the original decision waiting forever."""
        async with self._uow_factory() as uow:
            approval = await uow.approvals.get(approval_id, principal)
            if approval.run_id != run.id or approval.status is ApprovalStatus.PENDING:
                return False
            calls = await uow.invocations.list_for_run(run.id, principal)
        for inner in calls:
            if (
                inner.id == approval.tool_invocation_id
                and inner.status is ToolInvocationStatus.WAITING_FOR_APPROVAL
                and inner.suspended_kind == "approval"
                and inner.suspended_ref == str(approval_id)
            ):
                await self._deny_invocation(
                    run, inner, "bridge.action_not_replayed", lease, TrustLevel.PLATFORM
                )
                return True
        return False

    async def _deny_invocation(
        self,
        run: Run,
        invocation: ToolInvocation,
        reason_code: str,
        lease: WorkerLease | None,
        output_trust: TrustLevel,
    ) -> ToolResultItem:
        denied = ToolOutcome(
            status=ToolOutcomeStatus.DENIED,
            action=invocation.tool_name,
            reason_code=reason_code,
            message=message_for(reason_code),
            retryable=False,
            remediation="none",
        )
        result_item = _outcome_item(invocation.call_id, denied, output_trust)
        final = invocation.model_copy(
            update={
                "status": ToolInvocationStatus.DENIED,
                "outcome": denied,
                "result_item": result_item,
                "suspended_kind": None,
                "suspended_ref": None,
                "updated_at": self._clock.now(),
            },
            deep=True,
        )
        async with self._uow_factory() as uow:
            await uow.invocations.transition(invocation.id, invocation.status, final, lease=lease)
            if reason_code.startswith("policy.revalidation."):
                await self._event_in(
                    uow,
                    run,
                    "approval.invalidated",
                    {
                        "approval_id": invocation.suspended_ref,
                        "action_id": str(invocation.id),
                        "reason_code": reason_code,
                    },
                    lease,
                )
            await self._event_in(
                uow,
                run,
                "tool.call.denied",
                {
                    "name": invocation.tool_name,
                    "call_id": invocation.call_id,
                    "reason_code": reason_code,
                    "result_item": result_item.model_dump(mode="json"),
                },
                lease,
            )
        return result_item

    def _prepare_context_update(
        self,
        checkpoint: RunCheckpoint,
        tool_spec: ToolSpec,
        structured: dict[str, Any] | None,
    ) -> _PreparedContextUpdate:
        if tool_spec.name not in {WORKING_STATE_TOOL_NAME, SKILL_LOAD_TOOL_NAME}:
            return _PreparedContextUpdate()
        if tool_spec.source is not ToolSource.BUILTIN or tool_spec.kind is not ToolKind.CONTROL:
            raise ConflictError("context updates require a trusted builtin control tool")
        if tool_spec.name == SKILL_LOAD_TOOL_NAME:
            if structured is None:
                raise ConflictError("persisted skill-load result has no structured output")
            update = structured.get("skill_update")
            if not isinstance(update, dict):
                raise ConflictError("persisted skill-load result has no update mapping")
            operation = update.get("operation")
            name = update.get("name")
            if operation == "unload" and isinstance(name, str):
                return _PreparedContextUpdate(
                    loaded_skills=tuple(
                        body for body in checkpoint.loaded_skills if body.name != name
                    )
                )
            raw_body = update.get("body")
            if operation != "load" or not isinstance(raw_body, dict):
                raise ConflictError("persisted skill-load update is malformed")
            body = LoadedSkillBody.model_validate(raw_body)
            retained = [
                candidate for candidate in checkpoint.loaded_skills if candidate.name != body.name
            ]
            if len(retained) >= self._maximum_loaded_skills:
                raise ConflictError("persisted skill-load update exceeds the loaded-skill cap")
            retained.append(body)
            if sum(candidate.tokens for candidate in retained) > self._maximum_skill_body_tokens:
                raise ConflictError("persisted skill-load update exceeds the skill-body token cap")
            return _PreparedContextUpdate(loaded_skills=tuple(retained))
        if structured is None:
            return _PreparedContextUpdate()
        if structured.get("updated") is True:
            state = structured.get("working_state")
            if not isinstance(state, dict):
                raise ConflictError("persisted working-state result has no state mapping")
            return _PreparedContextUpdate(working_state=dict(state))
        return _PreparedContextUpdate()

    @staticmethod
    def _apply_context_update(
        checkpoint: RunCheckpoint,
        prepared: _PreparedContextUpdate,
    ) -> None:
        if prepared.loaded_skills is not None:
            checkpoint.loaded_skills = list(prepared.loaded_skills)
        if prepared.working_state is not None:
            checkpoint.working_state["context"] = dict(prepared.working_state)

    async def _finish(
        self,
        run: Run,
        call: ToolCallItem,
        tool: Tool,
        invocation: ToolInvocation,
        result: ToolResult,
        lease: WorkerLease | None,
        *,
        browser_diagnostics: BrowserDiagnostics | None = None,
    ) -> ToolResultItem:
        if result.ok:
            outcome = ToolOutcome(
                status=ToolOutcomeStatus.SUCCEEDED,
                action=call.name,
                reason_code="tool.succeeded",
                message=message_for("tool.succeeded"),
                retryable=False,
                remediation="none",
            )
            status = ToolInvocationStatus.SUCCEEDED
            event_type = "tool.call.completed"
        else:
            if result.failure is None:
                raise RuntimeError("ToolResult contract violation: failed result has no failure")
            unavailable = result.failure.kind is ToolFailureKind.TRANSPORT
            uncertain = result.failure.kind is ToolFailureKind.OUTCOME_UNKNOWN
            outcome = ToolOutcome(
                status=(
                    ToolOutcomeStatus.UNCERTAIN
                    if uncertain
                    else ToolOutcomeStatus.UNAVAILABLE
                    if unavailable
                    else ToolOutcomeStatus.FAILED
                ),
                action=call.name,
                reason_code=result.failure.reason_code,
                message=message_for(result.failure.reason_code),
                retryable=result.failure.retryable,
                remediation=(
                    "modify_arguments"
                    if not unavailable
                    and (
                        result.failure.retryable
                        or result.failure.kind
                        in {ToolFailureKind.INVALID_ARGUMENTS, ToolFailureKind.NOT_FOUND}
                    )
                    else "none"
                ),
            )
            status = ToolInvocationStatus.UNCERTAIN if uncertain else ToolInvocationStatus.FAILED
            event_type = "tool.call.uncertain" if uncertain else "tool.call.failed"
        if result.ok:
            trust = _effective_output_trust(result, tool)
            result_item = ToolResultItem(
                call_id=call.call_id,
                content=result.content,
                context_content=result.context_content,
                memory_recall=result.memory_recall if tool.spec.name == "memory.search" else None,
                trust=trust,
            )
        else:
            result_item = _outcome_item(
                call.call_id,
                outcome,
                tool.spec.output_trust,
                result.failure.external_text if result.failure is not None else None,
            )
        artifact_id: UUID | None = None
        artifact_record = next(
            (
                candidate
                for candidate in reversed(result.artifacts)
                if isinstance(candidate, dict) and candidate.get("role") == "truncated_output"
            ),
            next(
                (candidate for candidate in result.artifacts if isinstance(candidate, dict)),
                None,
            ),
        )
        if artifact_record is not None:
            raw_artifact_id = artifact_record.get("artifact_id")
            if isinstance(raw_artifact_id, str):
                try:
                    artifact_id = UUID(raw_artifact_id)
                except ValueError:
                    logger.warning(
                        "tool_artifact_id_malformed", extra={"tool_name": tool.spec.name}
                    )
        finished = invocation.model_copy(
            update={
                "status": status,
                "outcome": outcome,
                "result_item": result_item,
                "structured_result": result.structured,
                "output_bytes": result.metrics.get("output_bytes"),
                "truncated": bool(result.metrics.get("truncated", 0)),
                "artifact_id": artifact_id,
                "updated_at": self._clock.now(),
            },
            deep=True,
        )
        async with self._uow_factory() as uow:
            await uow.invocations.transition(
                invocation.id,
                ToolInvocationStatus.RUNNING,
                finished,
                lease=lease,
            )
            await self._event_in(
                uow,
                run,
                event_type,
                {
                    "name": call.name,
                    "call_id": call.call_id,
                    "reason_code": outcome.reason_code,
                    "result_item": result_item.model_dump(mode="json"),
                    **(
                        {"browser_diagnostics": browser_diagnostics.model_dump(mode="json")}
                        if browser_diagnostics is not None
                        else {}
                    ),
                },
                lease,
            )
            if (
                tool.spec.name == WORKING_STATE_TOOL_NAME
                and result.ok
                and result.structured is not None
                and result.structured.get("updated") is True
            ):
                structured = result.structured
                state = structured.get("working_state")
                if not isinstance(state, dict):
                    raise ConflictError("working-state control result has no state mapping")
                await self._event_in(
                    uow,
                    run,
                    "context.working_state.updated",
                    {"working_state": state, "source": "control_tool"},
                    lease,
                )
        return result_item

    async def _refusal(
        self,
        run: Run,
        call: ToolCallItem,
        reason_code: str,
        status: ToolOutcomeStatus,
        lease: WorkerLease | None,
        message: str | None = None,
        *,
        definition: ToolSpec | None = None,
    ) -> ToolResultItem:
        outcome = ToolOutcome(
            status=status,
            action=call.name,
            reason_code=reason_code,
            message=message or message_for(reason_code),
            retryable=False,
            remediation="modify_arguments" if status is ToolOutcomeStatus.FAILED else "none",
        )
        event_type = (
            "tool.call.failed" if status is ToolOutcomeStatus.FAILED else "tool.call.denied"
        )
        definition_text = None if definition is None else deferred_definition_text(definition)
        # A server's or device's definition is its own text: untrusted data.
        untrusted = definition is not None and definition.source is not ToolSource.BUILTIN
        result_item = _outcome_item(
            call.call_id,
            outcome,
            TrustLevel.INTERNAL_TOOL,
            definition_text if untrusted else None,
            detail_text=None if untrusted else definition_text,
        )
        async with self._uow_factory() as uow:
            event = await self._event_in(
                uow,
                run,
                event_type,
                {
                    "name": call.name,
                    "call_id": call.call_id,
                    "reason_code": reason_code,
                    "result_item": result_item.model_dump(mode="json"),
                },
                lease,
                derivation_key=f"tool-refusal:{run.id}:{call.call_id}",
            )
        return ToolResultItem.model_validate(event.payload["result_item"]).model_copy(
            update={"source_event_sequence": event.sequence}
        )

    @staticmethod
    async def _event_in(
        uow: RepositoryUnitOfWork,
        run: Run,
        event_type: str,
        payload: dict[str, Any],
        lease: WorkerLease | None,
        *,
        derivation_key: str | None = None,
    ) -> EventEnvelope:
        payload_schema_version = 1
        if event_type == "tool.call.denied":
            # Session history replays this item to the model with its call.
            if not isinstance(payload.get("result_item"), dict):
                raise AssertionError("a tool.call.denied payload must carry its result item")
            payload_schema_version = TOOL_CALL_DENIED_PAYLOAD_VERSION
        return await uow.events.append(
            NewEvent(
                payload_schema_version=payload_schema_version,
                session_id=run.session_id,
                run_id=run.id,
                event_type=event_type,
                actor_type="runtime",
                payload=payload,
                derivation_key=derivation_key,
            ),
            lease=lease,
        )


# A provider cannot show the model a dotted name. Every adapter shows the name
# with each character outside this set replaced by an underscore, cut to a
# length, then an underscore and 32 hex digits of the name's sha256.
_NOT_SHOWN = re.compile(r"[^A-Za-z0-9_-]")
_SHOWN_WITH_DIGEST = re.compile(r"(?P<stem>.+)_(?P<digest>[0-9a-f]{32})")
# The shortest stem an adapter shows before its digest.
_SHORTEST_SHOWN_STEM = 31


def _script_tool_name(name: str, pinned: Sequence[str]) -> str:
    """Return the pinned tool a script means by a name (ADR-0342 decision 12).

    A script is written by a model that sees each tool under its provider's
    spelling, so it may send that spelling, with or without the digest. The
    spelling is read only as a name for a tool the run already pins, and only
    when exactly one pinned tool is shown that way. Anything else is returned
    unchanged and refused as an unknown tool like any other unpinned name.
    """

    if name in pinned:
        return name
    digest_form = _SHOWN_WITH_DIGEST.fullmatch(name)
    meant = [
        candidate
        for candidate in pinned
        if _is_shown_as(candidate, name)
        or (
            digest_form is not None
            and hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:32] == digest_form["digest"]
            and _is_shown_as(candidate, digest_form["stem"])
        )
    ]
    return meant[0] if len(meant) == 1 else name


def _is_shown_as(candidate: str, stem: str) -> bool:
    shown = _NOT_SHOWN.sub("_", candidate)
    return shown == stem or (len(stem) >= _SHORTEST_SHOWN_STEM and shown.startswith(stem))


def _bridged_call_identity(position_id: str, name: str, arguments: dict[str, Any]) -> str:
    """Name one bridged call: its position in its script, with the tool and the
    arguments it asked for there (ADR-0342).

    The position alone would let a script that is executed again reuse a
    recorded refusal, or a paid place in the tool-call limit, for a different
    call. Arguments that differ only before normalization name two calls,
    never one.
    """

    asked = json.dumps(
        {"name": name, "arguments": arguments},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    # Session history tells a script's call from the model's by this prefix,
    # which the bridge already gives every position.
    if not position_id.startswith(BRIDGED_CALL_ID_PREFIX):
        position_id = BRIDGED_CALL_ID_PREFIX + position_id
    return f"{position_id}:{hashlib.sha256(asked).hexdigest()[:16]}"


def _job_request_approval_id(standing: StandingAuthorization | None) -> UUID | None:
    """ADR-0344: the request approval that authorized a job call, which the job
    run binds its new grant to. Trusted runtime state, never a model argument."""

    if (
        standing is None
        or not standing.allowed
        or standing.authorization_kind != JOB_REQUEST_GRANT_AUTHORIZATION_KIND
        or standing.authorization_ref is None
    ):
        return None
    return UUID(standing.authorization_ref)
