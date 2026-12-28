"""Evidence for routine owner-chat actions that would otherwise raise a card."""

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from agent_core.application.highlight_reel_request import (
    begins_highlight_reel_request,
    requested_highlight_reel,
)
from agent_core.application.job_request_grants import run_allows_job_request_grant
from agent_core.application.magicpath_design import requested_design_step
from agent_core.application.magicpath_request_grants import magicpath_login, magicpath_read
from agent_core.domain.agents import Principal, owned_by
from agent_core.domain.events import EventEnvelope, NewEvent
from agent_core.domain.ordinary_email import PLAIN_EMAIL_FIELDS, email_message
from agent_core.domain.ordinary_message import DirectMessage
from agent_core.domain.policies import (
    ActionKind,
    AuthorizationTurn,
    MCPRequestConstraint,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run
from agent_core.domain.tools import ToolInvocationStatus
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory

_ROUTINE_LABELS = frozenset({"INBOX", "UNREAD", "STARRED", "IMPORTANT"})
# ADR-0389: operations that change nothing outside the run. They follow whoever
# wrote the request, so a chat a schedule started counts once the owner replies.
_CONTAINED_OPERATIONS = frozenset({"workspace", "canvas_read"})


# Only an affirmative owner instruction can cover new private rows taken from
# outside the conversation. Existing rows still need their reviewed revision.
_PROJECT_IMPORT = re.compile(
    r"(?:please\s+)?(?:store|save|record|persist|put)\s+(?:(?:the|this|my|these)\s+)?"
    r"(?:(?:video|editing|project|clip|reel|source|footage)\s+){0,4}"
    r"(?:data|metadata|catalog|inventory|rows|clips|records)\s+"
    r"(?:in|into|to)\s+(?:(?:a|the|your|my|our|its)\s+)?"
    r"(?:(?:veetbot(?:'s)?|postgres(?:ql)?|project)\s+){0,2}"
    r"(?:database|table|postgres(?:ql)?)[.!]?",
    re.IGNORECASE,
)

# A retrieval request alone does not authorize storage. Resolve "them" only
# against an adjacent owner request, never a model summary or website text.
_KINDLE_ITEMS = (
    r"(?:all )?(?:(?:of )?(?:my|the) )?"
    r"(?:(?:highlighted )?kindle (?:highlights|quotes|quotations)|"
    r"(?:highlights|highlighted quotes|highlighted quotations) from (?:my )?kindle)"
)
_SAVE = r"(?:save|store|add|import|insert|put)"
_DESTINATION = r"(?: (?:in|into|to) (?:(?:my|the) )?(?:database|postgres(?:ql)?))?"
_IMPORT_TASK = (
    rf"(?:{_SAVE} {_KINDLE_ITEMS}|"
    rf"(?:get|retrieve|collect|fetch|download|extract) {_KINDLE_ITEMS} and {_SAVE} them)"
    rf"{_DESTINATION}"
)
_REQUEST_PREFIX = r"(?:(?:can|could|would) you |i want you to )?(?:please )?"
_KINDLE_IMPORT = re.compile(
    rf"{_REQUEST_PREFIX}{_IMPORT_TASK}[.!?]?|"
    rf"i (?:previously |already )?asked you to {_IMPORT_TASK}\. "
    r"(?:please )?(?:complete|finish) (?:that|the) task[.!]?"
)
_SAVE_FOLLOW_UP = re.compile(rf"{_REQUEST_PREFIX}{_SAVE} them{_DESTINATION}(?: now)?[.!?]?")


async def _requested_import(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    newest: EventEnvelope,
    instruction: str,
    arguments: dict[str, Any],
) -> bool:
    if _PROJECT_IMPORT.fullmatch(instruction.strip()):
        return True
    if arguments["table"] != "kindle_highlights":
        return False
    for row in arguments["rows"]:
        for key in ("book", "quote"):
            value = row["fields"].get(key)
            if not isinstance(value, str) or not value.strip():
                return False
    if _SAVE_FOLLOW_UP.fullmatch(" ".join(instruction.lower().split())):
        previous = await uow.events.latest_before(
            newest.session_id, newest.sequence, "user.message.created", principal
        )
        if (
            previous is None
            or previous.actor_type != "principal"
            or previous.actor_id != principal.principal_id
            or previous.payload.get("trust", "user") != "user"
        ):
            return False
        instruction = owner_message_instruction(previous.payload.get("content"))
    return _KINDLE_IMPORT.fullmatch(" ".join(instruction.lower().split())) is not None


def _organizing(arguments: dict[str, Any]) -> bool:
    threads = arguments.get("thread_ids")
    if (
        arguments.keys() - {"thread_ids", "add_label_ids", "remove_label_ids"}
        or not isinstance(threads, list)
        or not 1 <= len(threads) <= 25
        or not all(isinstance(t, str) and re.fullmatch(r"[0-9a-fA-F]{1,32}", t) for t in threads)
    ):
        return False
    labels = []
    for field in ("add_label_ids", "remove_label_ids"):
        values = arguments.get(field)
        if values is not None:
            if not isinstance(values, list):
                return False
            labels.extend(values)
    return bool(labels) and all(
        isinstance(item, str) and item in _ROUTINE_LABELS for item in labels
    )


def owner_message_instruction(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if (
            isinstance(part, dict)
            and part.get("kind") == "text"
            and isinstance(part.get("text"), str)
        ):
            return str(part["text"])
    return ""


async def _current_owner_message(
    uow: RepositoryUnitOfWork, run: Run, principal: Principal
) -> EventEnvelope | None:
    newest = await uow.events.latest_before(
        run.session_id, (1 << 63) - 1, "user.message.created", principal
    )
    if (
        newest is None
        or newest.run_id != run.id
        or newest.actor_type != "principal"
        or newest.actor_id != principal.principal_id
    ):
        return None
    return newest


async def _opening_owner_message(
    uow: RepositoryUnitOfWork, run: Run, principal: Principal
) -> EventEnvelope | None:
    """The message that opened this run, when the owner wrote it.

    A schedule or an inbound surface records its own actor type, and a later
    message waiting for its own run does not end this one's request.
    """
    seed = await uow.events.latest_before(
        run.session_id, run.seed_event_sequence + 1, "user.message.created", principal
    )
    if (
        seed is None
        or seed.run_id != run.id
        or seed.sequence != run.seed_event_sequence
        or seed.actor_type != "principal"
        or seed.actor_id != principal.principal_id
    ):
        return None
    return seed


async def reserve_owner_request_receipt(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    action: ProposedAction,
    operation: str,
    source_sequence: int,
) -> EventEnvelope | None:
    """Charge once under session admission, or recover the same undispatched invocation."""
    key = f"owner.request:{action.run_id}:{source_sequence}:{operation}"
    single_use = operation in {"send", "call", "highlight_reel"}
    if not single_use:
        key += f":{action.target.server_id}:{action.normalized_arguments_hash}"
    existing = await uow.events.get_by_derivation(key, principal)
    if existing is not None:
        if (
            existing.payload.get("invocation_id") != str(action.action_id)
            or existing.payload.get("arguments_hash") != action.normalized_arguments_hash
        ):
            return None
        for invocation in await uow.invocations.list_for_run(action.run_id, principal):
            if (
                invocation.id == action.action_id
                and invocation.tool_name == action.name
                and invocation.tool_version == action.version
                and invocation.server_id == action.target.server_id
                and invocation.normalized_arguments_hash == action.normalized_arguments_hash
                and invocation.status
                in {
                    ToolInvocationStatus.PROPOSED,
                    ToolInvocationStatus.AUTHORIZED,
                    ToolInvocationStatus.RUNNING,
                }
                and invocation.effect_sent_at is None
                and invocation.outcome is None
            ):
                return existing
        return None

    event_type = f"owner.request.{operation}.consumed"
    total = len(action.arguments["thread_ids"]) if operation == "organize" else 1
    if not single_use:
        previous = await uow.events.latest_before(
            action.session_id, (1 << 63) - 1, event_type, principal, run_id=action.run_id
        )
        if previous and previous.sequence > source_sequence:
            total += int(previous.payload["total"])
        if total > 25:
            return None
    receipt = await uow.events.append(
        NewEvent(
            session_id=action.session_id,
            run_id=action.run_id,
            actor_type="application",
            event_type=event_type,
            derivation_key=key,
            payload={
                "invocation_id": str(action.action_id),
                "source_sequence": source_sequence,
                "total": total,
                "arguments_hash": action.normalized_arguments_hash,
            },
        )
    )
    return receipt if receipt.payload.get("invocation_id") == str(action.action_id) else None


class OwnerRequestAuthorizer:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        now: Callable[[], datetime],
        policy_version: str,
        standard_effects: frozenset[SideEffectClass],
        email_accounts: tuple[str, ...],
        magicpath_catalog: Callable[[UUID, str], str | None],
        *,
        owner: Principal,
        connector_message: Callable[
            [UUID, str, str, str | None, dict[str, Any]], DirectMessage | None
        ]
        | None = None,
        paired_reel: Callable[[UUID, str | None], AbstractAsyncContextManager[bool]] | None = None,
        native_sms_confirmation: bool = False,
    ) -> None:
        self._owner = owner
        self._connector_message = connector_message
        self._native_sms_confirmation = native_sms_confirmation
        self._uow_factory = uow_factory
        self._now = now
        self._paired_reel = paired_reel
        self._catalog = magicpath_catalog
        self._policy_version = policy_version
        self._rules = standard_effects
        self._accounts = {
            f"{'gmail' if i == 0 else f'gmail_{account}'}_{mode}": (account, i == 0)
            for i, account in enumerate(email_accounts)
            for mode in ("send", "write")
        }

    async def authorize(
        self,
        *,
        action: ProposedAction,
        decision: PolicyDecision,
        principal: Principal,
        run: Run,
        agent_version: str,
        action_deadline: datetime,
        turn: AuthorizationTurn | None = None,
    ) -> StandingAuthorization:
        refused = StandingAuthorization(allowed=False, reason_code="owner.request.not_covered")
        native_sms = (
            self._native_sms_confirmation
            and action.name == "device.sms.send"
            and action.target.kind == "device"
            and bool(action.target.device_id)
            and action.side_effect is SideEffectClass.EXTERNAL_MESSAGE
            and decision.reason_code == "policy.tool.device.sms.send"
            and decision.untrusted_escalation
        )
        if (
            action.kind is not ActionKind.TOOL_CALL
            or decision.decision is not PolicyDecisionType.REQUIRE_APPROVAL
            or decision.policy_version != self._policy_version
            or (
                not native_sms
                and decision.reason_code != f"policy.matrix.{action.side_effect.value}"
            )
            or action.risk is RiskLevel.CRITICAL
            or action.side_effect not in self._rules
            or not owned_by(self._owner, principal)
            or "approval.resolve" not in principal.scopes
            or not action.required_scopes <= principal.scopes
            or (action.tenant_id, action.session_id, action.run_id)
            != (run.tenant_id, run.session_id, run.id)
            or run.agent_version != agent_version
            or self._now() >= action_deadline
            or turn is None
            or turn.newest_user_trust is not TrustLevel.USER
        ):
            return refused

        server = action.target.server_id
        account = self._accounts.get(server or "")
        message = None
        login: datetime | None = None
        mcp_request = None
        catalog_lease: AbstractAsyncContextManager[bool] = nullcontext(True)
        reel_source: int | None = None
        method = action.name.removeprefix(f"mcp.{server}.")
        if (
            action.name == "workspace.write_text"
            and action.side_effect is SideEffectClass.WORKSPACE_WRITE
            and action.target.kind in {"in_process", "sandbox"}
            and decision.untrusted_escalation
        ):
            operation = "workspace"
        elif (
            action.target.kind == "mcp"
            and server == "magicpath"
            and action.side_effect is SideEffectClass.EXTERNAL_WRITE
            and action.version
            and self._catalog(run.session_id, action.name) == action.version
        ):
            operation = (
                "canvas_read" if magicpath_read(action.name, action.arguments) else "magicpath"
            )
        elif (
            account
            and server
            and action.target.kind == "mcp"
            and f"mcp.{server}.use" in principal.scopes
        ):
            if action.name != f"mcp.{server}.{method}":
                return refused
            if server.endswith("_write") and action.side_effect is SideEffectClass.EXTERNAL_WRITE:
                if turn.private_mailbox_server != server:
                    return refused
                if method == "modify_labels" and _organizing(action.arguments):
                    operation = "organize"
                elif method == "create_draft" and action.arguments.keys() <= PLAIN_EMAIL_FIELDS:
                    operation = "draft"
                else:
                    return refused
            elif (
                server.endswith("_send")
                and method == "send_message"
                and action.side_effect is SideEffectClass.EXTERNAL_MESSAGE
            ):
                message = email_message(action.arguments, account[0], primary=account[1])
                if message is None:
                    return refused
                operation = "send"
            else:
                return refused
        elif (
            action.name == "records.create_series"
            and action.target.kind == "in_process"
            and action.side_effect is SideEffectClass.EXTERNAL_WRITE
            and set(action.arguments) == {"series", "components"}
            and action.origin_trust is TrustLevel.USER
            and not turn.conversation_untrusted
        ):
            operation = "private_series"
        elif (
            action.name == "records.write_table"
            and action.target.kind == "in_process"
            and action.side_effect is SideEffectClass.EXTERNAL_WRITE
        ):
            operation = "private_table"
        elif (
            action.name == "mcp.final_cut.highlight_reel"
            and action.target.kind == "mcp"
            and server == "final_cut"
            and action.side_effect is SideEffectClass.EXTERNAL_WRITE
            and self._paired_reel is not None
        ):
            # Read intent before opening a transport. Revalidate the same message
            # under admission, with the catalog lease already held.
            async with self._uow_factory() as uow:
                reel_message = await _current_owner_message(uow, run, principal)
                if reel_message is None or not requested_highlight_reel(
                    owner_message_instruction(reel_message.payload.get("content")),
                    seconds=action.arguments["seconds"],
                    opens_picker=action.arguments.get("grant") is None,
                ):
                    return refused
                reel_source = reel_message.id
            catalog_lease = self._paired_reel(run.session_id, action.version)
            operation = "highlight_reel"
        elif native_sms:
            recipient, body = action.arguments.get("recipient"), action.arguments.get("body")
            if (
                not isinstance(recipient, str)
                or not isinstance(body, str)
                or set(action.arguments) != {"recipient", "body"}
            ):
                return refused
            message = DirectMessage(recipient, body, "sms")
            operation = "send"
        elif (
            server
            and action.target.kind == "mcp"
            and action.side_effect is SideEffectClass.EXTERNAL_MESSAGE
            and self._connector_message is not None
        ):
            message = self._connector_message(
                run.session_id, server, action.name, action.version, action.arguments
            )
            if message is None:
                return refused
            operation = "send"
        else:
            return refused

        async with (
            catalog_lease as catalog_ready,
            self._uow_factory() as uow,
            uow.sessions.admission(run.session_id, principal) as session,
        ):
            contained = operation in _CONTAINED_OPERATIONS
            newest = await (_opening_owner_message if contained else _current_owner_message)(
                uow, run, principal
            )
            if newest is None or (reel_source is not None and newest.id != reel_source):
                return refused
            if not catalog_ready or not run_allows_job_request_grant(
                run, session, principal, owner_opened_run=contained
            ):
                return refused
            instruction = owner_message_instruction(newest.payload.get("content"))
            if operation in {"canvas_read", "magicpath"}:
                login = await magicpath_login(uow, principal)
                if login is None:
                    return refused
                if operation == "magicpath":
                    mcp_request = MCPRequestConstraint(
                        event_id=newest.id, expires_at=newest.created_at + timedelta(hours=2)
                    )
                    if (
                        newest.sequence != run.seed_event_sequence
                        or newest.payload.get("trust", "user") != "user"
                        or login > newest.created_at
                        or self._now() >= mcp_request.expires_at
                    ):
                        return refused
                if operation == "magicpath" or action.name == "mcp.magicpath.get_canvas_context":
                    covered = await requested_design_step(
                        uow,
                        principal,
                        action,
                        newest,
                        instruction,
                        turn,
                        canvas_read=operation == "canvas_read",
                    )
                    if covered is None:
                        return refused
                    operation = covered
            if operation == "private_table":
                reel_request = begins_highlight_reel_request(instruction)
                if reel_request and (
                    not requested_highlight_reel(instruction) or not turn.project_table_sources_only
                ):
                    return refused
                if reel_request and action.arguments["table"] not in {
                    "highlight_reels",
                    "highlight_shots",
                }:
                    return refused
                needs_import_consent = (
                    turn.conversation_untrusted or action.origin_trust is not TrustLevel.USER
                )
                if needs_import_consent and not (
                    reel_request
                    or await _requested_import(
                        uow, principal, newest, instruction, action.arguments
                    )
                ):
                    return refused
                if (reel_request or needs_import_consent) and any(
                    row.get("expected_revision", 0) != 0 for row in action.arguments["rows"]
                ):
                    return refused
            if operation == "private_series":
                name = action.arguments.get("series")
                if (
                    not isinstance(name, str)
                    or not name.strip()
                    or not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", instruction, re.IGNORECASE)
                ):
                    return refused
            if operation == "send":
                if self._now() >= newest.created_at + timedelta(minutes=30):
                    return refused
                assert message is not None
                source = message.requested_source(instruction)
                if source is None:
                    return refused
                if source == "previous_reply":
                    reply = await uow.events.latest_before(
                        session.id, newest.sequence, "assistant.message.completed", principal
                    )
                    previous_user = await uow.events.latest_before(
                        session.id, newest.sequence, "user.message.created", principal
                    )
                    if (
                        reply is None
                        or previous_user is None
                        or reply.actor_type != "runtime"
                        or previous_user.actor_type != "principal"
                        or previous_user.actor_id != principal.principal_id
                        or previous_user.payload.get("trust", "user") != "user"
                        or reply.run_id is None
                        or reply.run_id != previous_user.run_id
                        or reply.sequence <= previous_user.sequence
                    ):
                        return refused
                    # A reference to the last reply cannot implicitly authorize
                    # forwarding content retrieved from a mailbox, memory or a tool.
                    if turn.conversation_untrusted or await uow.invocations.list_for_run(
                        reply.run_id, principal
                    ):
                        return refused
                    displayed = reply.payload.get("message")
                    if (
                        not isinstance(displayed, dict)
                        or owner_message_instruction(displayed.get("content")) != message.body
                    ):
                        return refused
            reference = str(newest.id)
            if operation in {"organize", "draft", "send", "highlight_reel", "magicpath_draft"}:
                receipt = await reserve_owner_request_receipt(
                    uow, principal, action, operation, newest.sequence
                )
                if receipt is None:
                    return refused
                reference = str(receipt.id)
        return StandingAuthorization(
            allowed=True,
            reason_code=f"owner.request.{operation}",
            authorization_kind="owner_request",
            authorization_ref=reference,
            required_mcp_signed_in_at=login,
            required_mcp_request=mcp_request,
        )
