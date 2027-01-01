"""Bounded, typed Email work on the ordinary run/tool/model execution path."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID

from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalStatus
from agent_core.domain.cache import session_cache_key
from agent_core.domain.correspondence import (
    CORRESPONDENCE_SUMMARIES_PER_SLICE,
    CORRESPONDENCE_SUMMARY_DEADLINE_SECONDS,
    EmailCorrespondenceSummary,
)
from agent_core.domain.email import (
    EMAIL_ARRIVAL_DAYS,
    EMAIL_HISTORY_DAYS,
    EMAIL_POLICY_VERSION,
    EmailAccount,
    EmailAssessment,
    EmailDraft,
    EmailDraftStatus,
    EmailFeedback,
    EmailRecord,
    EmailSyncState,
    EmailTask,
    EmailThread,
    EmailTriageMode,
    EmailValue,
    apply_feedback,
    archive_result_matches,
    body_cutoff,
    retained_thread,
    send_message_arguments,
    triage_nomination,
)
from agent_core.domain.email_drafting import (
    DraftPreparationError,
)
from agent_core.domain.email_drafting import (
    EmailModelResultError as EmailModelResultError,
)
from agent_core.domain.email_drafting import (
    EmailToolError as EmailToolError,
)
from agent_core.domain.email_junk import JunkPilotUnavailableError, junk_request
from agent_core.domain.email_memory import (
    RERATING_PENDING,
    EmailRerateReport,
    rerating_attempts,
    rerating_due,
    rerating_put_off,
    rerating_settled,
)
from agent_core.domain.email_people import EmailPeopleAssessment, email_people_schema
from agent_core.domain.email_semantics import (
    EmailSemanticFact,
    EmailSemanticSource,
    semantic_source_key,
    thread_source_key,
)
from agent_core.domain.email_triage import merge_history_signal
from agent_core.domain.errors import (
    ApprovalRequiredError,
    ArtifactStorageError,
    AuthorizationError,
    BudgetExceededError,
    ConflictError,
    ContextOverflow,
    NotFoundError,
    ToolTrustRejectedError,
    ToolValidationError,
)
from agent_core.domain.events import NewEvent
from agent_core.domain.failures import log_failure
from agent_core.domain.messages import (
    AssistantMessage,
    CacheHints,
    ModelRequest,
    TextPart,
    ToolCallItem,
)
from agent_core.domain.policies import TrustLevel
from agent_core.domain.runs import (
    BudgetScope,
    FailureReason,
    OutcomeKind,
    RunFailure,
    RunOutcome,
    Step,
)
from agent_core.domain.tools import ToolInvocation, ToolInvocationStatus, ToolSource, ToolSpec
from agent_core.ports.email import EmailContextRenderer, EmailRuntimeServices, EmailSemanticPort
from agent_core.ports.persistence import RepositoryUnitOfWork
from agent_core.ports.tools import ToolRegistry
from agent_core.runtime.email_assessment import assessment_instruction
from agent_core.runtime.email_correspondence import (
    CORRESPONDENCE_SUMMARY_INSTRUCTION,
    correspondence_summary_evidence,
)
from agent_core.runtime.email_junk import EmailJunkFilter
from agent_core.runtime.email_research import DraftResearch
from agent_core.runtime.email_state import read_value, records, save_value, thread_summaries
from agent_core.runtime.email_subscription_tasks import run_subscription, subscription_modes
from agent_core.runtime.loop import (
    RunContext,
    _invoke_model,
    checkpoint,
    complete_reply,
    select_final_message,
)

EMAIL_MESSAGE_WINDOW = 100
EMAIL_BODY_WINDOW_BYTES = 512 * 1024
EMAIL_ASSESSMENT_PASSAGE_CHARACTERS = 8192
EMAIL_CHANGE_EVENT_LIMIT = 1000
EMAIL_CHANGE_PAGE_LIMIT = 10
# Saved assessments one slice follows up when their memories never followed them.
RERATING_RESUME_LIMIT = 20
# Marked assessments one store read returns; a mailbox rarely holds more than a few.
RERATING_MARK_PAGE = 1000
EMAIL_HISTORY_POLICY = "email-history@2:90d"
# Assessments once embedded the whole provider-registry revision, so any edit to
# any model profile re-paid for ninety days of mail. Those rows remain current.
LEGACY_REGISTRY_SEGMENT = re.compile(r"unrouted|[A-Za-z0-9_.-]+@[0-9a-f]{12}\+r[0-9a-f]{8}")
# Initial server modes; drafting prepares a read server only for source recovery.
EMAIL_TASK_SERVER_MODES: dict[str, tuple[str, ...]] = {
    "refresh": ("read",),
    "archive": ("read", "write"),
    "send": ("read", "send"),
    "draft": (),
    # A consented batch starts only what its mechanisms call; see ``subscription_modes``.
    "subscription": (),
    "attachment": ("read",),
}

type ServerPreparation = Callable[[UUID, Principal, frozenset[str]], Awaitable[None]]


class EmailSourceUnavailableError(EmailToolError):
    """A bounded source refresh could not establish complete evidence for drafting."""


class _ModelOutcomeError(Exception):
    def __init__(self, outcome: RunOutcome) -> None:
        self.outcome = outcome


def _finished(text: str) -> RunOutcome:
    return RunOutcome(
        kind=OutcomeKind.COMPLETED, final_message=AssistantMessage(content=[TextPart(text=text)])
    )


def _response_schema(model: type[EmailValue]) -> dict[str, Any]:
    """Require explicit nulls/empty lists in structured model responses.

    Domain defaults remain available for stored values, but strict response
    schemas require every property, including properties in referenced facts.
    """
    if model is EmailPeopleAssessment:
        return email_people_schema()
    schema = model.model_json_schema()

    def require_properties(value: Any) -> None:
        if isinstance(value, dict):
            value.pop("default", None)
            if value.get("type") == "object":
                value["required"] = list(value.get("properties", {}))
            for child in value.values():
                require_properties(child)
        elif isinstance(value, list):
            for child in value:
                require_properties(child)

    require_properties(schema)
    return schema


class EmailTaskRunner:
    def __init__(
        self,
        service: EmailRuntimeServices,
        registry: ToolRegistry,
        *,
        semantic_factory: Callable[[RunContext], EmailSemanticPort],
        junk_filter: EmailJunkFilter | None = None,
        render_context: EmailContextRenderer,
        prepare_servers: ServerPreparation,
    ) -> None:
        """Bind governed email services and the optional preliminary junk screen."""
        self.service = service
        self.registry = registry
        self.semantic_factory = semantic_factory
        self.junk_filter = junk_filter
        self.render_context = render_context
        self.prepare_servers = prepare_servers

    async def __call__(self, context: RunContext) -> RunOutcome | None:
        """Validate task ownership and account bindings before executing its typed workflow."""
        task = await self.service.get_task(context.principal, context.run.id)
        if task is None:
            return None
        if task.session_id != context.run.session_id:
            raise ConflictError("email task does not belong to this run session")
        async with context.uow_factory() as uow:
            session = await uow.sessions.get(task.session_id, context.principal)
        configured = session.metadata.get("email_account_servers")
        if configured != self.service.account_servers:
            raise ConflictError("email task account configuration has changed")
        # Typed work starts only the servers its task kind calls (ADR-0104).
        servers = frozenset(
            server
            for account_id in task.account_ids
            for mode in (
                subscription_modes(task, account_id)
                if task.kind == "subscription"
                else EMAIL_TASK_SERVER_MODES[task.kind]
            )
            if (server := self.service.account_servers[account_id].get(mode)) is not None
        )
        if servers:
            await self.prepare_servers(task.session_id, context.principal, servers)
        semantics = self.semantic_factory(context)
        io = _TaskIO(
            context,
            task,
            self.registry,
            self.service,
            semantics,
            self.render_context,
            prepare_servers=self.prepare_servers,
            junk_filter=self.junk_filter,
        )
        try:
            await io.recover_reads()
            if task.kind == "archive":
                return await io.archive()
            if task.kind == "attachment":
                return await io.save_attachment()
            if task.kind == "subscription":
                return await run_subscription(io)
            if task.kind == "refresh":
                await io.refresh()
                return _finished(
                    "Email refresh finished. Account coverage shows any remaining work."
                )
            if task.kind == "draft":
                if task.thread_id is None:
                    raise ConflictError("draft task has no source thread")
                await io.generate_draft(task.thread_id, task.instruction or "")
                return _finished("The email draft is ready for review.")
            return await io.send()
        except _ModelOutcomeError as exc:
            return exc.outcome
        except DraftPreparationError as exc:
            return RunOutcome(
                kind=OutcomeKind.FAILED,
                failure=RunFailure(
                    reason=FailureReason.DEPENDENCY_UNAVAILABLE,
                    error_class=type(exc).__name__,
                    message=str(exc),
                    details={"reason_code": "email.preparation_unavailable"},
                    occurred_at=context.clock.now(),
                    step_number=context.run.step_count,
                ),
            )
        except EmailSourceUnavailableError as exc:
            details = log_failure(
                logging.getLogger(__name__),
                "email_source_unavailable",
                exc,
                phase="email_source",
                diagnostic_id=str(context.ids.new_id()),
                run_id=str(context.run.id),
            )
            return RunOutcome(
                kind=OutcomeKind.FAILED,
                failure=RunFailure(
                    reason=FailureReason.DEPENDENCY_UNAVAILABLE,
                    error_class=type(exc).__name__,
                    message=(
                        "The mailbox conversation could not be refreshed completely. "
                        "Your existing draft is preserved. Check account access and try again."
                    ),
                    details={**details, "reason_code": "email.source_unavailable"},
                    occurred_at=context.clock.now(),
                    step_number=context.run.step_count,
                ),
            )


def _sent_at(message: dict[str, Any]) -> datetime:
    """The provider's time for a message; ``ValueError`` when it names no instant."""
    try:
        return datetime.fromtimestamp(int(message["internal_date"]) / 1000, tz=UTC)
    except (TypeError, OverflowError, OSError) as exc:
        # A count no calendar holds is reported three ways, and each is invalid evidence.
        raise ValueError("provider message date is not an instant") from exc


class _TaskIO:
    def __init__(
        self,
        context: RunContext,
        task: EmailTask,
        registry: ToolRegistry,
        service: EmailRuntimeServices,
        semantics: EmailSemanticPort,
        render_context: EmailContextRenderer,
        prepare_servers: ServerPreparation | None = None,
        junk_filter: EmailJunkFilter | None = None,
    ) -> None:
        """Keep this bounded slice's task state, provider interfaces and recovery context."""
        self.prepare_servers = prepare_servers
        self.context = context
        self.task = task
        self.registry = registry
        self.service = service
        self.semantics = semantics
        self.render_context = render_context
        self.junk_filter = junk_filter
        self.serial = 0
        self.imported: dict[UUID, EmailThread] = {}
        # Provider threads whose retained window this slice's discovery waited on.
        self.window_waiting: set[tuple[str, str]] = set()
        # Full windows only Inbox catch-up reached: no Gmail change waits on them.
        self.catch_up_windows: set[tuple[str, str]] = set()
        # Anything a new-mail slice or server check saw that makes it more than an empty look.
        self.found_work = False
        self.triage = task.triage_mode != EmailTriageMode.OFF
        self.partners: set[str] = set()
        self.preferences: list[EmailFeedback] = []
        self.fast_reads: set[tuple[str, str]] = set()
        self.observed: dict[tuple[str, str], datetime] = {}
        counts = context.checkpoint.working_state.setdefault("email_read_counts", {})
        if not isinstance(counts, dict):
            raise ConflictError("email read counters are malformed")
        self.full_reads: dict[str, int] = counts

    async def _step(self) -> Step:
        c = self.context
        c.token.raise_if_cancelled()
        c.budgets.check(c.run, BudgetScope.STEP)
        c.budgets.check(c.run, BudgetScope.TOOL_CALL)
        c.run.step_count += 1
        c.run.updated_at = c.clock.now()
        async with c.uow_factory() as uow:
            await uow.runs.update_counters(c.run, lease=c.lease)
        return Step(run_id=c.run.id, step_number=c.run.step_count, started_at=c.clock.now())

    async def _invocation(self, call_id: str) -> ToolInvocation | None:
        c = self.context
        async with c.uow_factory() as uow:
            return next(
                (
                    item
                    for item in await uow.invocations.list_for_run(c.run.id, c.principal)
                    if item.call_id == call_id
                ),
                None,
            )

    async def recover_reads(self) -> None:
        """Finish durable pending read accounting before admitting new work."""
        calls = self.context.checkpoint.working_state.get("email_calls", {})
        for key, saved in tuple(calls.items()):
            if key in {"send", "archive"} or saved["accounted"]:
                continue
            call = ToolCallItem.model_validate(saved["call"])
            if key.startswith("research:"):
                server = call.name.split(".")[1] if call.name.startswith("mcp.") else None
                if server is not None and self.prepare_servers is not None:
                    await self.prepare_servers(
                        self.context.run.session_id, self.context.principal, frozenset({server})
                    )
                with suppress(EmailToolError):
                    await self._dispatch(call.name, server, call.arguments, key)
                continue
            for account_id in self.task.account_ids:
                prefix = f"mcp.{self.service.account_servers[account_id]['read']}."
                if not call.name.startswith(prefix):
                    continue
                with suppress(EmailToolError):
                    await self.call(
                        account_id, call.name.removeprefix(prefix), call.arguments, operation=key
                    )
                break

    async def _account_call(self, saved: dict[str, Any], step: Step) -> None:
        c = self.context
        if saved["accounted"]:
            return
        before = saved["before"]
        if c.run.tool_call_count == before:
            await c.budgets.record_tool_usage(c.run, 1, step=step)
        elif c.run.tool_call_count != before + 1:
            raise ConflictError("email call usage watermark does not match")
        saved["accounted"] = True

    async def call(
        self,
        account_id: str,
        remote: str,
        arguments: dict[str, Any],
        *,
        operation: str | None = None,
    ) -> dict[str, Any]:
        mode = (
            "send"
            if remote in {"send_message", "send_attached_message"}
            else "write"
            if remote == "modify_labels"
            else "read"
        )
        server = self.service.account_servers[account_id][mode]
        if account_id not in self.task.account_ids:
            raise ConflictError("email task cannot use an unrelated account")
        value = await self._dispatch(f"mcp.{server}.{remote}", server, arguments, operation)
        if remote == "get_thread_page":
            await self._register_sources(account_id, value)
        return value

    async def call_builtin(
        self, name: str, arguments: dict[str, Any], *, operation: str
    ) -> dict[str, Any]:
        """Invoke one first-party builtin through the same frozen, governed pipeline."""
        return await self._dispatch(name, None, arguments, operation)

    async def _dispatch(
        self,
        name: str,
        server: str | None,
        arguments: dict[str, Any],
        operation: str | None,
    ) -> dict[str, Any]:
        c = self.context
        c.token.raise_if_cancelled()
        remote = name.rsplit(".", 1)[-1]
        account_id = next(
            (
                account
                for account, servers in self.service.account_servers.items()
                if server is not None and server in servers.values()
            ),
            "",
        )
        permitted = {
            spec.name: spec
            for spec in self.registry.specs_for_session(c.agent, c.principal, None, None)
        }
        spec = permitted.get(name)
        if spec is None or (
            spec.source is not ToolSource.BUILTIN
            if server is None
            else spec.source is not ToolSource.MCP or spec.server_id != server
        ):
            raise EmailToolError("The configured email tool is unavailable.")
        pins = c.checkpoint.working_state.setdefault("email_tool_pins", {})
        if not isinstance(pins, dict):
            raise ConflictError("email tool pins are malformed")
        old = pins.get(name)
        if old is not None and ToolSpec.model_validate(old) != spec:
            raise ConflictError("the email tool changed during this run")
        pins[name] = spec.model_dump(mode="json")
        self.serial += 1
        key = operation or f"read:{c.checkpoint.version}:{self.serial}"
        calls = c.checkpoint.working_state.setdefault("email_calls", {})
        if not isinstance(calls, dict):
            raise ConflictError("email call state is malformed")
        saved = calls.get(key)
        if saved is None:
            if remote in {"get_thread_page", "get_message_body"}:
                count = self.full_reads.get(account_id, 0)
                if count >= 10:
                    raise EmailToolError("This slice reached its bounded email read limit.")
                self.full_reads[account_id] = count + 1
            step = await self._step()
            call_id = "email-" + hashlib.sha256(f"{c.run.id}:{key}".encode()).hexdigest()[:32]
            call = ToolCallItem(
                call_id=call_id,
                item_index=0,
                name=name,
                arguments=arguments,
                raw_arguments=json.dumps(arguments, sort_keys=True, separators=(",", ":")),
            )
            saved = {
                "call": call.model_dump(mode="json"),
                "step": step.step_number,
                "before": c.run.tool_call_count,
                "accounted": False,
            }
            calls[key] = saved
        else:
            call = ToolCallItem.model_validate(saved["call"])
            if call.name != name or call.arguments != arguments:
                raise ConflictError("the frozen email action changed")
            step = Step(run_id=c.run.id, step_number=saved["step"], started_at=c.clock.now())
            prior = await self._invocation(call.call_id)
            if prior is not None and prior.status in {
                ToolInvocationStatus.PROPOSED,
                ToolInvocationStatus.AUTHORIZED,
                ToolInvocationStatus.WAITING_FOR_APPROVAL,
            }:
                # Freshness reads on approval resume consume tools after the
                # original proposal. The proposal itself has not consumed one.
                saved["before"] = c.run.tool_call_count
        c.checkpoint.pending_tool_calls = [call.model_dump(mode="json")]
        await checkpoint(c, "email_tool_pending")
        # A separate copy prevents application-only pins from changing the
        # ordinary ContextPlan checkpoint even on policy suspension or a crash.
        dispatch_state = c.checkpoint.model_copy(deep=True)
        dispatch_state.pinned_tool_names = [
            *dispatch_state.pinned_tool_names,
            *[pin for pin in pins if pin not in dispatch_state.pinned_tool_names],
        ]
        dispatch_state.pinned_tool_specs.update(
            {pin: ToolSpec.model_validate(value) for pin, value in pins.items()}
        )
        dispatch_state.pinned_tool_versions.update(
            {pin: ToolSpec.model_validate(value).version for pin, value in pins.items()}
        )
        result = (
            await c.dispatch_tools(
                run=c.run,
                checkpoint=dispatch_state,
                tool_calls=[call],
                principal=c.principal,
                step=step,
                agent=c.agent,
                token=c.token,
                lease=c.lease,
            )
        )[0]
        await self._account_call(saved, step)
        c.checkpoint.pending_tool_calls = []
        c.checkpoint.pending_approval_ids = []
        await checkpoint(c, "email_tool_completed")
        invocation = await self._invocation(call.call_id)
        if (
            result.is_error
            or invocation is None
            or invocation.status is not ToolInvocationStatus.SUCCEEDED
        ):
            raise EmailToolError("The email operation could not be completed.")
        value = invocation.structured_result
        if value is None:
            text = "\n".join(part.text for part in result.content if isinstance(part, TextPart))
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise EmailToolError("The email tool returned an invalid result.") from exc
        if not isinstance(value, dict):
            raise EmailToolError("The email tool returned an invalid result.")
        if name == "memory.search":
            value = {
                **value,
                "rendered": "\n".join(
                    part.text for part in result.content if isinstance(part, TextPart)
                ),
            }
        # Original tool-event provenance is resolved independently of model output.
        async with c.uow_factory() as uow:
            event = await uow.events.latest_before(
                c.run.session_id,
                c.checkpoint.last_event_sequence + 1,
                "tool.call.completed",
                c.principal,
            )
        if event is not None and event.payload.get("call_id") == call.call_id:
            value = {**value, "source_event_sequence": event.sequence, "source_tool_name": name}
        return value

    async def _register_sources(self, account_id: str, value: dict[str, Any]) -> None:
        """Register complete source receipts, excluding older automatic-refresh messages."""
        sequence, tool_name = value.get("source_event_sequence"), value.get("source_tool_name")
        if not isinstance(sequence, int) or not isinstance(tool_name, str):
            return
        for message in value.get("messages", []):
            if self.task.kind == "refresh" and not self._recent(message):
                continue
            if (
                (not message.get("body_complete") and not message.get("body_available"))
                or not message.get("headers_complete")
                or not message.get("body")
            ):
                continue
            try:
                source = EmailSemanticSource(
                    account_id=account_id,
                    provider_thread_id=value["thread_id"],
                    message_id=message["id"],
                    session_id=self.context.run.session_id,
                    source_event_sequence=sequence,
                    tool_name=tool_name,
                    sender=message["from"],
                    body=message["body"],
                    sent_at=_sent_at(message),
                )
                await self.semantics.register_source(
                    source, run=self.context.run, lease=self.context.lease
                )
            except (KeyError, ValueError, ToolTrustRejectedError, ConflictError):
                # Invalid/excluded memory evidence never blocks ordinary mailbox viewing.
                continue

    async def _register_body(
        self, account_id: str, provider_id: str, header: dict[str, Any], body: dict[str, Any]
    ) -> None:
        """Register an eligible body passage with its original headers and source provenance."""
        if self.task.kind == "refresh" and not self._recent(header):
            return
        if not body.get("body") or not header.get("headers_complete"):
            return
        try:
            source = EmailSemanticSource(
                account_id=account_id,
                provider_thread_id=provider_id,
                message_id=header["id"],
                session_id=self.context.run.session_id,
                source_event_sequence=body["source_event_sequence"],
                tool_name=body["source_tool_name"],
                header_session_id=UUID(header["_header_session_id"]),
                header_event_sequence=header["_header_event_sequence"],
                body_offset=body["offset"],
                sender=header["from"],
                body=body["body"],
                sent_at=_sent_at(header),
            )
            await self.semantics.register_source(
                source, run=self.context.run, lease=self.context.lease
            )
        except (KeyError, ValueError, ToolTrustRejectedError, ConflictError):
            return

    async def _write_fence(self, uow: RepositoryUnitOfWork) -> None:
        c = self.context
        c.token.raise_if_cancelled()
        await uow.events.append(
            NewEvent(
                session_id=c.run.session_id,
                run_id=c.run.id,
                event_type="email.task.progress",
                actor_type="runtime",
                payload={"kind": self.task.kind},
            ),
            lease=c.lease,
        )

    async def _save(self, kind: str, key: str, value: EmailValue) -> None:
        c = self.context
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            await save_value(uow.email, c.principal, kind, key, value, c.clock.now())

    async def _state(self, account_id: str) -> tuple[EmailAccount, EmailSyncState]:
        """Load discovery state, migrate legacy cursors, and advance idle rolling-window bounds."""
        c = self.context
        async with c.uow_factory() as uow:
            account = await read_value(uow.email, c.principal, "account", account_id, EmailAccount)
            sync = await read_value(uow.email, c.principal, "sync", account_id, EmailSyncState)
        account = account or EmailAccount(id=account_id, label=account_id.replace("_", " ").title())
        sync = sync or EmailSyncState(anchor=c.clock.now().date().isoformat())
        if sync.history_policy != EMAIL_HISTORY_POLICY or sync.history_since is None:
            # Old cursors were bound to unbounded queries. Restart discovery once,
            # keeping cached source identities and learning intact.
            account = account.model_copy(
                update={
                    "inbox_complete": False,
                    "inbox_cursor": None,
                    "inbox_reached_at": None,
                    "history_complete": False,
                    "history_cursor": None,
                    "history_window": 0,
                    "history_processed": 0,
                }
            )
            sync = EmailSyncState(
                anchor=c.clock.now().date().isoformat(),
                history_policy=EMAIL_HISTORY_POLICY,
                history_since=int((c.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)).timestamp()),
            )
        elif not (
            account.inbox_cursor
            or account.history_cursor
            or sync.inbox_page_open
            or sync.history_page_open
            or sync.inbox_pending
            or sync.history_pending
        ):
            cutoff = int((c.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)).timestamp())
            if cutoff > sync.history_since:
                sync.history_since = cutoff
                sync.anchor = c.clock.now().date().isoformat()
                sync.inbox_next = sync.history_next = None
                # Completed discovery already covers this narrower window. New
                # mail arrives through history deltas; do not rescan every poll.
        if sync.history_since is not None:
            since = datetime.fromtimestamp(sync.history_since, tz=UTC)
            if account.catch_up_since != since:
                account = account.model_copy(update={"catch_up_since": since})
        return account, sync

    def _recent(self, message: dict[str, Any]) -> bool:
        """Check provider message time against the current automatic-email history boundary."""
        try:
            sent_at = _sent_at(message)
        except (KeyError, ValueError):
            return False
        return sent_at >= self.context.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)

    async def _save_sync(self, account: EmailAccount, sync: EmailSyncState) -> None:
        c = self.context
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            await save_value(uow.email, c.principal, "sync", account.id, sync, c.clock.now())
            await save_value(uow.email, c.principal, "account", account.id, account, c.clock.now())

    async def read_thread(
        self,
        account_id: str,
        provider_id: str,
        *,
        fresh: bool = False,
        progress_override: dict[str, Any] | None = None,
        read_limit: int = 10,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Read a bounded thread window while retaining resumable page and body progress."""
        c = self.context
        progress_key = hashlib.sha256(f"{account_id}:{provider_id}".encode()).hexdigest()
        async with c.uow_factory() as uow:
            row = (
                None if fresh else await uow.email.get(c.principal, "thread_progress", progress_key)
            )
        progress: dict[str, Any] = progress_override or ({} if row is None else dict(row.payload))
        previous = progress.get("messages", [])
        if previous and (
            len(previous) >= EMAIL_MESSAGE_WINDOW
            or len(json.dumps(progress, ensure_ascii=False).encode()) >= EMAIL_BODY_WINDOW_BYTES
        ):
            if fresh:
                return {**progress, "complete": False, "content_limited": True}, False
            if not await self._window_analyzed(account_id, provider_id):
                self.window_waiting.add((account_id, provider_id))
                return {**progress, "complete": False}, True
            newest = (
                max(previous, key=lambda m: (int(m["internal_date"]), m["id"]))
                if progress.get("newest_first")
                else None
            )
            previous = [
                {
                    **item,
                    "body": "",
                    "reader_html": "",
                    "body_offset": item["next_body_offset"],
                    "body_complete": False,
                }
                for item in previous
                if item.get("body_available", True) and item.get("next_body_offset") is not None
            ]
            body_pending = bool(previous)
            if newest and not any(m["id"] == newest["id"] for m in previous):
                previous.append(newest)
            progress = {
                **progress,
                "messages": previous,
                "body_pending": body_pending,
                "window_partial": True,
            }
        token = progress.get("next_page_token")
        if progress.get("body_pending"):
            result = dict(progress)
        else:
            page = await self.call(
                account_id,
                "get_thread_page",
                {
                    "thread_id": provider_id,
                    "max_messages": 10,
                    **(
                        {"newest_first": True}
                        if not token and (account_id, provider_id) in self.fast_reads
                        else {}
                    ),
                    **({"page_token": token} if token else {}),
                },
            )
            if page.get("source_changed"):
                result = {}
            elif page.get("thread_missing") is True:
                # Gmail no longer has the conversation; nothing remains to read.
                if not fresh:
                    await self._erase_progress(progress_key)
                return {"thread_id": provider_id, "thread_missing": True}, False
            else:
                if progress and progress.get("history_id") != page.get("history_id"):
                    previous = []
                page_messages = [
                    {
                        **item,
                        "_header_session_id": str(c.run.session_id),
                        "_header_event_sequence": page.get("source_event_sequence"),
                    }
                    for item in page["messages"]
                ]
                result = {**progress, **page, "messages": [*previous, *page_messages]}
                if not token and (account_id, provider_id) in self.fast_reads:
                    result["newest_first"] = True
        if not result:
            await self._erase_progress(progress_key)
            return None, True
        messages = result["messages"]
        if self.task.kind == "refresh":
            for item in messages:
                if not self._recent(item) and item.get("next_body_offset") is not None:
                    item["next_body_offset"] = None
                    item["body_available"] = False
        pending_body = next(
            (
                item
                for item in messages
                if item.get("body_available", True) and item.get("next_body_offset") is not None
            ),
            None,
        )
        if pending_body is not None and self.full_reads.get(account_id, 0) < read_limit:
            body = await self.call(
                account_id,
                "get_message_body",
                {
                    "message_id": pending_body["id"],
                    "offset": pending_body["next_body_offset"],
                    "max_bytes": 65536,
                    "expected_history_id": pending_body["history_id"],
                },
            )
            if body.get("source_changed"):
                await self._erase_progress(progress_key)
                return None, True
            await self._register_body(account_id, provider_id, pending_body, body)
            pending_body.update(
                body=pending_body["body"] + body["body"],
                next_body_offset=body.get("next_offset"),
                body_complete=body["complete"],
            )
        pending = bool(result.get("next_page_token")) or any(
            item.get("next_body_offset") is not None and item.get("body_available", True)
            for item in messages
        )
        # A retained window is bounded by one provider page beyond the threshold.
        # Every passage is assessed before that window is evicted; the provider
        # cursor and unfinished body offsets continue into a later active slice.
        result["complete"] = (
            not pending
            and not result.get("window_partial")
            and all(
                item.get("body_complete", False) and item.get("headers_complete", False)
                for item in messages
            )
        )
        result["body_pending"] = any(
            item.get("next_body_offset") is not None and item.get("body_available", True)
            for item in messages
        )
        if pending and not fresh:
            async with c.uow_factory() as uow, uow.email.lock(c.principal):
                await self._write_fence(uow)
                prior = await uow.email.get(c.principal, "thread_progress", progress_key)
                revision = 0 if prior is None else prior.revision
                await uow.email.put(
                    EmailRecord(
                        tenant_id=c.principal.tenant_id,
                        principal_id=c.principal.principal_id,
                        kind="thread_progress",
                        key=progress_key,
                        revision=revision + 1,
                        payload=result,
                        created_at=c.clock.now() if prior is None else prior.created_at,
                        updated_at=c.clock.now(),
                    ),
                    expected_revision=revision,
                )
        elif not fresh:
            await self._erase_progress(progress_key)
        return result, pending

    async def _expired_inbox(self, account_id: str) -> list[EmailThread]:
        """Inbox conversations whose cached bodies must be fetched again."""
        c = self.context
        cutoff = body_cutoff(c.clock.now())
        expired: list[EmailThread] = []
        async with c.uow_factory() as uow:
            async for summary in thread_summaries(uow.email, c.principal):
                if summary.account_id != account_id or not summary.in_inbox:
                    continue
                if summary.source_fingerprint and summary.last_accessed_at > cutoff:
                    continue
                if summary.source_fingerprint:
                    # Past the window but not yet swept: only the bodies decide.
                    thread = await read_value(
                        uow.email, c.principal, "thread", str(summary.id), EmailThread
                    )
                    if thread is None or retained_thread(thread, cutoff).source_fingerprint:
                        continue
                expired.append(summary)
        return expired

    async def _window_analyzed(self, account_id: str, provider_id: str) -> bool:
        """Check whether eligible cached passages have completed analysis for this window."""
        key = hashlib.sha256(f"{account_id}:{provider_id}".encode()).hexdigest()
        c = self.context
        async with c.uow_factory() as uow:
            index = await uow.email.get(c.principal, "thread_source", key)
            if index is None:
                return False
            thread = await read_value(
                uow.email, c.principal, "thread", str(index.payload["thread_id"]), EmailThread
            )
            if thread is None:
                return False
            thread = retained_thread(thread, body_cutoff(c.clock.now()))
            if not any(
                message.body
                and message.sent_at >= c.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)
                for message in thread.messages
            ):
                return True
            assessment = await uow.email.get(c.principal, "assessment", str(thread.id))
        return assessment is not None and (
            assessment.payload.get("source_fingerprint") == thread.source_fingerprint
            and self._model_current(assessment.payload.get("model_revision"))
            and self._junk_current(assessment.payload, thread)
            and assessment.payload.get("analysis_complete") is True
            # A rejected result keeps its passage for the one promised retry.
            and assessment.payload.get("retry_pending") is not True
        )

    async def _erase_progress(self, key: str) -> None:
        c = self.context
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            old = await uow.email.get(c.principal, "thread_progress", key)
            if old is not None:
                await uow.email.delete(
                    c.principal, "thread_progress", key, expected_revision=old.revision
                )

    async def _import(
        self,
        account_id: str,
        provider_id: str,
        *,
        historical: bool = False,
        read_limit: int | None = None,
    ) -> tuple[bool, EmailThread | None]:
        """Import one provider thread; report completion and the thread it produced."""
        key = hashlib.sha256(f"{account_id}:{provider_id}".encode()).hexdigest()
        async with self.context.uow_factory() as uow:
            if await uow.email.get(self.context.principal, "excluded_source", key) is not None:
                return True, None
        read_limit = read_limit or (10 if historical else 8)
        if self.full_reads.get(account_id, 0) >= read_limit:
            return False, None
        value, pending = await self.read_thread(account_id, provider_id, read_limit=read_limit)
        thread = None
        if value is not None and value.get("thread_missing") is True:
            # Remove what was cached, exactly as deletions of its messages would.
            await self._remove_message(account_id, provider_id, None)
        elif value is not None:
            thread = await self.service.import_thread(
                self.context.principal,
                account_id,
                value,
                self.context.run.session_id,
                run=self.context.run,
                lease=self.context.lease,
                observed_at=(
                    self.observed.get((account_id, provider_id), self.context.clock.now())
                    if not historical
                    else None
                ),
                budget_held=self.task.budget_held,
                learn_history=self.task.scope != "discovery",
                reply_partners=self.partners,
            )
            self.imported[thread.id] = thread
            await self._census_read(account_id, value)
        return not pending, thread

    def _ready_for_full_assessment(self) -> bool:
        return any(
            t.arrival
            and t.arrival.expedited
            and t.arrival.assessed_at is None
            and t.messages
            and t.messages[-1].body
            for t in self.imported.values()
        )

    async def refresh(self) -> None:
        """Advance bounded discovery, assessment, and eligible automatic drafts."""
        c = self.context
        # Above the learning share only new mail is read and ranked (ADR-0256, ADR-0298).
        # A server check also skips expired bodies and unsubscribe evidence (ADR-0286).
        arrival_check = self.task.scope in {"arrivals", "discovery", "expedited"}
        if self.triage:
            async with c.uow_factory() as uow:
                self.partners = {
                    address
                    async for row in records(uow.email, c.principal, "relationship")
                    for address in cast(list[str], row.payload["recipients"])
                }
                self.preferences = [
                    EmailFeedback.model_validate(row.payload)
                    async for row in records(uow.email, c.principal, "feedback")
                ]
        new_mail_only = self.task.scope != "full"
        for account_id in self.task.account_ids:
            if self.task.discovery_complete:
                break
            account, sync = await self._state(account_id)
            if self.triage:
                account = account.model_copy(update={"triage_budget_held": self.task.budget_held})
            try:
                profile = await self.call(account_id, "get_profile", {})
                if (
                    account.email_address
                    and account.email_address.casefold() != str(profile["email_address"]).casefold()
                ):
                    raise EmailToolError("The configured mailbox identity has changed.")
                account = account.model_copy(
                    update={
                        "email_address": profile["email_address"],
                        "verified_addresses": profile["verified_addresses"],
                        "status": "syncing",
                        "error": None,
                        "history_id": account.history_id or profile["history_id"],
                    }
                )
                await self._save_sync(account, sync)
                # New mail first; an unfinished catch-up keeps the rest of the read budget.
                account, sync = await self._changes(
                    account, sync, read_limit=8 if account.inbox_complete or new_mail_only else 4
                )
                if account.history_id is None:
                    # A resync re-lists the inbox below; resume changes from before that listing.
                    account = account.model_copy(update={"history_id": profile["history_id"]})
                    await self._save_sync(account, sync)
                # A pass's first page is the newest Inbox mail, which a
                # resynchronization must recover even in a server check. A
                # new-mail slice continues later pages with the reads new mail
                # left, since reading them calls no model (ADR-0326).
                catch_up = (not arrival_check or account.inbox_cursor is None) and not (
                    self.task.scope != "discovery" and self._ready_for_full_assessment()
                )
                if not account.inbox_complete and not sync.inbox_page_open and catch_up:
                    page = await self.call(
                        account_id,
                        "search_threads",
                        {
                            "query": f"in:inbox after:{sync.history_since} -in:spam -in:trash",
                            "max_results": 25,
                            **(
                                {"page_token": account.inbox_cursor} if account.inbox_cursor else {}
                            ),
                        },
                    )
                    await self._census(account_id, page)
                    sync.inbox_pending = list(
                        dict.fromkeys(item["thread_id"] for item in page["threads"])
                    )
                    sync.inbox_next = page.get("next_page_token")
                    sync.inbox_page_open = True
                    await self._save_sync(account, sync)
                # Reserve historical progress even if the current inbox stays busy.
                change_windows = set(self.window_waiting)
                for provider_id in list(sync.inbox_pending) if catch_up else []:
                    if self.full_reads.get(account_id, 0) >= 8:
                        break
                    completed, thread = await self._import(account_id, provider_id)
                    # A window catch-up filled waits for a full slice; a new-mail
                    # slice must not rank old mail on its account (ADR-0326).
                    self.catch_up_windows |= self.window_waiting - change_windows
                    if not completed:
                        continue
                    if thread is not None and (
                        account.inbox_reached_at is None
                        or thread.updated_at < account.inbox_reached_at
                    ):
                        account = account.model_copy(update={"inbox_reached_at": thread.updated_at})
                    sync.inbox_pending.remove(provider_id)
                    await self._save_sync(account, sync)
                if sync.inbox_page_open and not sync.inbox_pending:
                    account = account.model_copy(
                        update={
                            "inbox_cursor": sync.inbox_next,
                            "inbox_complete": sync.inbox_next is None,
                        }
                    )
                    sync.inbox_page_open = False
                    await self._save_sync(account, sync)
                urgent = self._ready_for_full_assessment()
                expired = [] if arrival_check or urgent else await self._expired_inbox(account_id)
                for thread in sorted(expired, key=lambda item: -item.priority):
                    if not (await self._import(account_id, thread.provider_thread_id))[0]:
                        break
                if not urgent and not new_mail_only and not account.history_complete:
                    learning = await self.service.learning_context(c.principal, None)
                    if not learning.get("paused", False):
                        account, sync = await self._history(account, sync)
                current_complete = (
                    account.inbox_complete and not sync.change_pending and not sync.change_cursor
                )
                account = account.model_copy(
                    update={
                        "status": "ready" if current_complete else "syncing",
                        "last_synced_at": c.clock.now()
                        if current_complete
                        else account.last_synced_at,
                        "error": None,
                    }
                )
                await self._save_sync(account, sync)
            except EmailToolError:
                self.found_work = True
                latest, sync = await self._state(account_id)
                await self._save_sync(
                    latest.model_copy(
                        update={
                            "status": "unavailable",
                            "error": (
                                "Mailbox refresh is incomplete; cached mail remains available."
                            ),
                        }
                    ),
                    sync,
                )
        if self.task.scope == "discovery":
            if not (self.found_work or self.imported or any(self.full_reads.values())):
                await self._record_empty_look()
            return
        if self.triage and not self.task.discovery_complete:
            self.task = self.task.model_copy(update={"discovery_complete": True})
            await self._save("task", str(c.run.id), self.task)
        if new_mail_only or any(
            t.arrival and t.arrival.expedited and t.arrival.assessed_at is None
            for t in self.imported.values()
        ):
            # Without new mail a slice above the learning share has nothing to pay for (ADR-0298).
            assessed = await self._assess_arrivals()
            if not arrival_check:
                await self._verify_subscriptions()
            # A followed-up re-rating that changed memories counts as work found: its
            # audit event sits in this slice's session, which an empty look loses.
            if not (assessed or self.found_work or self.imported or any(self.full_reads.values())):
                await self._record_empty_look()
            return
        # Cached mail also reranks after a profile change without another Gmail read.
        cutoff = body_cutoff(c.clock.now())
        async with c.uow_factory() as uow:
            candidates = [
                retained_thread(EmailThread.model_validate(row.payload), cutoff)
                async for row in records(uow.email, c.principal, "thread")
            ]
            assessments = {
                row.key: row async for row in records(uow.email, c.principal, "assessment")
            }
        learning = await self.service.learning_context(c.principal, None)
        revision = int(str(learning.get("profile_revision", 0)))
        await self._resume_reratings(assessments.values())

        def assessment_order(thread: EmailThread) -> tuple[bool, float, float, str]:
            """Prioritize the oldest unfinished assessments with deterministic tie breaking."""
            prior = assessments.get(str(thread.id))
            # Discovery cannot pass a retained window until it is analyzed, so that
            # window goes first. A rejected result's single retry runs in the next slice.
            return (
                (thread.account_id, thread.provider_thread_id) not in self.window_waiting,
                float("-inf")
                if prior is None or prior.payload.get("retry_pending") is True
                else prior.updated_at.timestamp(),
                -thread.updated_at.timestamp(),
                str(thread.id),
            )

        pending = sorted(
            (
                thread
                for thread in candidates
                if thread.account_id in self.task.account_ids
                and any(
                    message.body
                    and message.sent_at >= c.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)
                    for message in thread.messages
                )
                and not self._assessment_current(thread, assessments.get(str(thread.id)), revision)
            ),
            key=assessment_order,
        )
        # Preserve current-inbox priority while reserving one analysis slot for
        # older mail. Oldest assessment first prevents continuing profile changes
        # from monopolizing every slice with the same newest conversations.
        foreground = [thread for thread in pending if thread.in_inbox]
        historical = [thread for thread in pending if not thread.in_inbox]
        if new_mail_only:
            # A window discovery waits on holds new mail back, Inbox or not.
            selected = sorted(
                (
                    thread
                    for thread in pending
                    if thread.in_inbox
                    or (thread.account_id, thread.provider_thread_id) in self.window_waiting
                ),
                key=lambda thread: (
                    (thread.account_id, thread.provider_thread_id) not in self.window_waiting,
                    -thread.updated_at.timestamp(),
                ),
            )
        else:
            if self.triage:
                foreground.sort(
                    key=lambda t: (
                        not (t.arrival and t.arrival.expedited and t.arrival.assessed_at is None)
                    )
                )
            selected = foreground[:3] + historical[:1]
            selected_ids = {thread.id for thread in selected}
            selected.extend(thread for thread in pending if thread.id not in selected_ids)
        for thread in selected[:4]:
            learning = await self.service.learning_context(c.principal, thread)
            try:
                await self.assess(thread, learning)
            except ConflictError as exc:
                if exc.reason != "email_assessment_stale":
                    raise
                # Owner edits and new source evidence win a save race. Keep the
                # attempt charged; a fresh foreground slice can assess it again.
                continue
        async with c.uow_factory() as uow:
            feedback = await self.service._feedback(uow.email, c.principal)
            candidates = [
                apply_feedback(
                    retained_thread(EmailThread.model_validate(row.payload), cutoff),
                    feedback,
                    now=c.clock.now(),
                )
                async for row in records(uow.email, c.principal, "thread")
            ]
            assessments = {
                row.key: row async for row in records(uow.email, c.principal, "assessment")
            }
        learning = await self.service.learning_context(c.principal, None)
        revision = int(str(learning.get("profile_revision", 0)))
        for thread in self._draft_candidates(candidates, assessments, revision):
            if thread.draft_id is None:
                # A rejected proposal leaves only this thread undrafted.
                with suppress(EmailModelResultError, DraftPreparationError):
                    await self.generate_draft(thread.id)
        await self._verify_subscriptions()
        if not new_mail_only:
            await self._summarize_correspondence()

    async def _assess_arrivals(self) -> bool:
        """Assess and draft only mail with new evidence, and say whether any was (ADR-0286).

        A profile, model or prompt revision alone leaves a conversation for
        full slices, so the cost follows arriving mail, not the backlog (ADR-0298).
        """
        c = self.context
        now = c.clock.now()
        since = now - timedelta(days=EMAIL_ARRIVAL_DAYS)
        cutoff = body_cutoff(now)

        def waiting(thread: EmailThread) -> bool:
            key = (thread.account_id, thread.provider_thread_id)
            return key in self.window_waiting and key not in self.catch_up_windows

        def arrival(thread: EmailThread, prior: EmailRecord | None, reading: bool) -> bool:
            """One pass per source ranks a conversation; later passes wait for a full slice.

            Each page read changes the fingerprint without new mail, so a read under way
            waits for its end, when the newest message is there to rank. A full window a
            change waits on keeps its passes: mail behind it stays unread.
            """
            if (
                reading
                and not waiting(thread)
                and not (
                    self.triage
                    and thread.arrival
                    and thread.arrival.expedited
                    and thread.arrival.assessed_at is None
                )
            ):
                return False
            return (
                prior is None
                or prior.payload.get("source_fingerprint") != thread.source_fingerprint
                or prior.payload.get("retry_pending") is True
                or (waiting(thread) and prior.payload.get("analysis_complete") is not True)
            )

        assessed: list[UUID] = []
        if self.triage and self.task.scope != "expedited":
            # Admit one freshly fetched high-signal message before scanning the mailbox.
            # Remaining slots still serve older expedited and ordinary arrivals.
            for thread in self.imported.values():
                if (
                    thread.arrival
                    and thread.arrival.expedited
                    and thread.arrival.assessed_at is None
                    and thread.messages
                    and thread.messages[-1].body
                    and thread.in_inbox
                ):
                    await self._assess_arrival(thread)
                    assessed.append(thread.id)
                    break
        async with c.uow_factory() as uow:
            recent = [
                summary
                async for summary in thread_summaries(uow.email, c.principal)
                if summary.account_id in self.task.account_ids
                and summary.id not in assessed
                and ((summary.in_inbox and summary.updated_at >= since) or waiting(summary))
            ]
        if self.triage and not assessed:
            waiting_fast = sorted(
                (
                    t
                    for t in recent
                    if t.arrival
                    and t.arrival.expedited
                    and t.arrival.assessed_at is None
                    and t.in_inbox
                ),
                key=lambda t: t.arrival.discovered_at if t.arrival else t.updated_at,
            )
            for summary in waiting_fast:
                async with c.uow_factory() as uow:
                    stored = await read_value(
                        uow.email, c.principal, "thread", str(summary.id), EmailThread
                    )
                if stored:
                    candidate = retained_thread(stored, cutoff)
                    if candidate.messages and candidate.messages[-1].body:
                        await self._assess_arrival(candidate)
                        assessed.append(candidate.id)
                        break
            recent = [t for t in recent if t.id not in assessed]
        async with c.uow_factory() as uow:
            priors = {
                summary.id: await uow.email.get(c.principal, "assessment", str(summary.id))
                for summary in recent
            }
            selected = [
                summary
                for summary in recent
                if arrival(
                    summary,
                    priors[summary.id],
                    await uow.email.get(
                        c.principal,
                        "thread_progress",
                        hashlib.sha256(
                            f"{summary.account_id}:{summary.provider_thread_id}".encode()
                        ).hexdigest(),
                    )
                    is not None,
                )
            ]
        # Marks are looked for among all saved assessments, not only this shortlist:
        # a conversation archived since its assessment was saved is not in it.
        if not self.triage:
            await self._resume_reratings()
        selected.sort(key=lambda thread: (not waiting(thread), -thread.updated_at.timestamp()))
        if self.triage:
            expedited = [
                s
                for s in selected
                if s.arrival and s.arrival.expedited and s.arrival.assessed_at is None
            ]
            expedited.sort(key=lambda s: s.arrival.discovered_at if s.arrival else s.updated_at)
            promoted = {s.id for s in expedited}
            ordinary = [s for s in selected if s.id not in promoted]
            # Three fast slots and one oldest pending arrival under sustained load.
            ordinary.sort(
                key=lambda s: (s.arrival.discovered_at if s.arrival else s.updated_at, s.updated_at)
            )
            selected = (
                expedited
                if self.task.scope == "expedited"
                else expedited[: 3 - len(assessed)]
                + ordinary[:1]
                + expedited[3 - len(assessed) :]
                + ordinary[1:]
            )
        for summary in selected:
            if len(assessed) >= 4:
                break
            async with c.uow_factory() as uow:
                stored = await read_value(
                    uow.email, c.principal, "thread", str(summary.id), EmailThread
                )
            if stored is None:
                continue
            thread = retained_thread(stored, cutoff)
            if not any(
                message.body and message.sent_at >= now - timedelta(days=EMAIL_HISTORY_DAYS)
                for message in thread.messages
            ):
                continue
            assessed.append(thread.id)
            await self._assess_arrival(thread)
        if assessed and self.task.scope != "expedited":
            await self._draft_assessed(assessed, cutoff)
        if self.triage and self.task.scope != "expedited":
            await self._resume_reratings()
        return bool(assessed)

    async def _assess_arrival(self, thread: EmailThread) -> None:
        learning = await self.service.learning_context(self.context.principal, thread)
        try:
            await self.assess(thread, learning)
        except ConflictError as exc:
            if exc.reason != "email_assessment_stale":
                raise

    async def _record_empty_look(self) -> None:
        """Mark a slice that found nothing, so it forms no memory and is later removed."""
        c = self.context
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            await save_value(
                uow.email,
                c.principal,
                "task",
                str(c.run.id),
                self.task.model_copy(update={"empty_check": True}),
                c.clock.now(),
            )

    async def _draft_assessed(self, assessed: list[UUID], cutoff: datetime) -> None:
        """Prepare automatic drafts for this check's own conversations only."""
        c = self.context
        async with c.uow_factory() as uow:
            feedback = await self.service._feedback(uow.email, c.principal)
            candidates = []
            assessments = {}
            for thread_id in assessed:
                stored = await read_value(
                    uow.email, c.principal, "thread", str(thread_id), EmailThread
                )
                row = await uow.email.get(c.principal, "assessment", str(thread_id))
                if stored is None or row is None:
                    continue
                candidates.append(
                    apply_feedback(retained_thread(stored, cutoff), feedback, now=c.clock.now())
                )
                assessments[str(thread_id)] = row
        learning = await self.service.learning_context(c.principal, None)
        revision = int(str(learning.get("profile_revision", 0)))
        for thread in self._draft_candidates(candidates, assessments, revision):
            if thread.draft_id is None:
                with suppress(EmailModelResultError, DraftPreparationError):
                    await self.generate_draft(thread.id)

    def _assessment_current(
        self, thread: EmailThread, prior: EmailRecord | None, revision: int
    ) -> bool:
        """Require matching source, model, policy, profile, and completed analysis."""
        return (
            thread.assessment_version == EMAIL_POLICY_VERSION
            and thread.profile_revision == revision
            and prior is not None
            and self._junk_current(prior.payload, thread)
            # Relationship memory can change without an email-profile bump.
            # Revisit bypasses in the existing four-thread bounded rotation;
            # assess() reuses the receipt when protections remain unchanged.
            and not prior.payload.get("junk_bypassed")
            and prior.payload.get("analysis_complete") is True
            and prior.payload.get("retry_pending") is not True
            and self._model_current(prior.payload.get("model_revision"))
            and prior.payload.get("source_fingerprint") == thread.source_fingerprint
        )

    def _draft_candidates(
        self,
        candidates: list[EmailThread],
        assessments: dict[str, EmailRecord],
        revision: int,
    ) -> list[EmailThread]:
        """The three highest-priority conversations eligible for an automatic draft."""
        c = self.context
        eligible = [
            thread
            for thread in candidates
            if thread.account_id in self.task.account_ids
            and thread.in_inbox
            and thread.priority >= 0.7
            and thread.needs_reply
            and thread.complete
            and all(
                message.sent_at >= c.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)
                for message in thread.messages
            )
            and not thread.reply_blocked_reason
            and thread.dismissed_revision != thread.revision
            and self._assessment_current(thread, assessments.get(str(thread.id)), revision)
        ]
        return sorted(eligible, key=lambda item: (-item.priority, -item.updated_at.timestamp()))[:3]

    async def _summarize_correspondence(self) -> None:
        """Give observed exchanges a short summary, newest first (ADR-0126).

        Assessment, drafts and subscription verification come first, so a summary
        backlog never starves them. A summary is one metered call on one verified
        passage; an invalid result is recorded, never kept.
        """
        c = self.context
        learning = await self.service.learning_context(c.principal, None)
        if learning.get("paused"):
            return
        work = await self.semantics.next_correspondence_summaries(
            self.task.account_ids, limit=CORRESPONDENCE_SUMMARIES_PER_SLICE
        )
        model = f"{c.resolved_model.provider}:{c.resolved_model.model}"
        for item in work:
            if (
                c.run.deadline_at is not None
                and (c.run.deadline_at - c.clock.now()).total_seconds()
                < CORRESPONDENCE_SUMMARY_DEADLINE_SECONDS
            ):
                return
            result: EmailCorrespondenceSummary | None
            try:
                value = await self.model(
                    CORRESPONDENCE_SUMMARY_INSTRUCTION,
                    correspondence_summary_evidence(item),
                    EmailCorrespondenceSummary,
                )
                result = value if isinstance(value, EmailCorrespondenceSummary) else None
            except EmailModelResultError:
                result = None
            except BudgetExceededError:
                # Summaries come last: a spent slice ends them, never the refresh.
                return
            except _ModelOutcomeError as exc:
                if exc.outcome.kind is not OutcomeKind.FAILED:
                    raise
                return
            await self.semantics.record_correspondence_summary(
                item, result, model=model, run=c.run, lease=c.lease
            )

    async def _census(self, account_id: str, page: dict[str, Any]) -> None:
        """Fold the summaries this slice already read; the census issues no query."""
        c = self.context
        threads = page.get("threads")
        if isinstance(threads, list):
            await self.service.subscriptions.observe(
                c.principal,
                account_id,
                [item for item in threads if isinstance(item, dict)],
                run=c.run,
                lease=c.lease,
            )

    async def _census_read(self, account_id: str, value: dict[str, Any]) -> None:
        """Fold a conversation this slice read, exactly as its search summary would fold.

        A caught-up account learns of new mail only through Gmail's change feed,
        which lists no summaries, so without this no new sender would ever form a
        record. The block comes from the newest received message; the labels, like
        a summary's, from the newest message of all.
        """
        messages = sorted(
            (item for item in value.get("messages", []) if isinstance(item, dict)),
            key=lambda item: (int(str(item.get("internal_date") or 0)), str(item.get("id", ""))),
        )
        received = [item for item in messages if "SENT" not in item.get("label_ids", [])]
        if not received:
            return
        newest = received[-1]
        offered = newest.get("unsubscribe_offer")
        list_id = newest.get("list_id")
        # Messages from an earlier read server name no offer; neither offer nor list is no record.
        if not isinstance(offered, str) or (offered == "none" and not list_id):
            return
        summary = {
            "thread_id": str(value.get("thread_id", "")),
            "label_ids": list(messages[-1].get("label_ids", [])),
            "bulk": {
                "message_id": str(newest.get("id", "")),
                "from": str(newest.get("from", "")),
                "date": str(newest.get("date", "")),
                "list_id": str(list_id or ""),
                "unsubscribe": offered,
            },
        }
        await self._census(account_id, {"threads": [summary]})

    async def _verify_subscriptions(self) -> None:
        """Read unsubscribe evidence with whatever bounded headroom the slice has left.

        It runs after mailbox synchronization, assessment and drafting so it can
        never starve them, and before the optional correspondence summaries so
        their backlog cannot starve it. It stops quietly: an unverified sender
        simply stays unselectable.
        """
        c = self.context
        for account_id in self.task.account_ids:
            with suppress(EmailToolError, ConflictError):
                await self.service.subscriptions.sweep(
                    c.principal, account_id, run=c.run, lease=c.lease
                )
                pending = await self.service.subscriptions.unverified(c.principal, account_id)
                for subscription_id, message_id in pending:
                    limits = c.run.limits
                    if (
                        limits.max_tool_calls - c.run.tool_call_count <= 2
                        or limits.max_steps - c.run.step_count <= 2
                    ):
                        return
                    self.found_work = True
                    block = await self.call(
                        account_id, "get_unsubscribe", {"message_id": message_id}
                    )
                    await self.service.subscriptions.apply_verification(
                        c.principal, subscription_id, block, run=c.run, lease=c.lease
                    )

    async def _changes(
        self, account: EmailAccount, sync: EmailSyncState, *, read_limit: int = 8
    ) -> tuple[EmailAccount, EmailSyncState]:
        """Page through one account's changes within this slice's read limit."""
        c = self.context
        further = False
        # An exhausted history page may still have unread threads. Admit the
        # next delta from its watermark before draining those retained reads.
        sync.change_page_open = False
        while not sync.change_page_open:
            if further:
                # A backlog keeps paging in this slice. Each further page spends one of
                # the account's reads, so pages and reads stay within the slice bound.
                if self.full_reads.get(account.id, 0) >= read_limit:
                    return account, sync
                self.full_reads[account.id] = self.full_reads.get(account.id, 0) + 1
            further = True
            sync.change_start = sync.change_start or sync.change_history or account.history_id
            page = await self.call(
                account.id,
                "sync_changes",
                {
                    "start_history_id": sync.change_start,
                    "max_results": 50,
                    **({"page_token": sync.change_cursor} if sync.change_cursor else {}),
                },
            )
            discovered = {
                hashlib.sha256(
                    json.dumps([item["thread_id"], item["message_id"]]).encode()
                ).hexdigest()
                for item in page["changes"]
            }
            if page["changes"] or page["resync_required"]:
                self.found_work = True
            if (
                page["resync_required"]
                or len(discovered | sync.change_events.keys()) > EMAIL_CHANGE_EVENT_LIMIT
                # A backlog this long resynchronizes; the re-listing reads newest mail first.
                or (
                    page.get("next_page_token") is not None
                    and sync.change_pages + 1 >= EMAIL_CHANGE_PAGE_LIMIT
                )
            ):
                account = account.model_copy(
                    update={
                        "inbox_complete": False,
                        "inbox_cursor": None,
                        "inbox_reached_at": None,
                        "history_id": None,
                    }
                )
                sync.inbox_pending = []
                sync.inbox_next = None
                sync.inbox_page_open = False
                sync.change_pending = []
                sync.change_events = {}
                sync.change_cursor = sync.change_history = sync.change_start = None
                sync.change_next = None
                sync.change_page_open = False
                sync.change_pages = 0
                await self._save_sync(account, sync)
                return account, sync
            changed: set[str] = set()
            for change in page["changes"]:
                sync.change_sequence += 1
                key = hashlib.sha256(
                    json.dumps([change["thread_id"], change["message_id"]]).encode()
                ).hexdigest()
                proposed = {
                    "thread_id": str(change["thread_id"]),
                    "message_id": str(change["message_id"]),
                    "kind": str(change["kind"]),
                    "history_id": str(change.get("history_id", "")),
                    "sequence": str(sync.change_sequence),
                }
                previous = sync.change_events.get(key)
                winner = proposed
                if previous is not None:
                    old_revision, new_revision = previous["history_id"], proposed["history_id"]
                    if (
                        old_revision.isdigit()
                        and new_revision.isdigit()
                        and (
                            int(old_revision) > int(new_revision)
                            or (
                                int(old_revision) == int(new_revision)
                                and previous["kind"] == "message_deleted"
                            )
                        )
                    ):
                        winner = previous
                sync.change_events[key] = (
                    merge_history_signal(
                        winner, previous, proposed, change.get("label_ids", []), c.clock.now()
                    )
                    if self.triage
                    else winner
                )
                changed.add(key)
            for key in changed:
                change = sync.change_events[key]
                if change["kind"] == "message_deleted":
                    await self._remove_message(
                        account.id, change["thread_id"], change["message_id"]
                    )
            # Read the most recently changed conversations first.
            latest: dict[str, int] = {}
            for change in sync.change_events.values():
                if change["kind"] != "message_deleted":
                    latest[change["thread_id"]] = max(
                        latest.get(change["thread_id"], 0), int(change["sequence"])
                    )
            sync.change_pending = sorted(latest, key=lambda thread_id: -latest[thread_id])
            sync.change_next = page.get("next_page_token")
            sync.change_history = page["history_id"]
            sync.change_cursor = sync.change_next
            sync.change_page_open = sync.change_next is None
            # Later pages may delete a target that no longer exists; collect their
            # final message state before reading live threads. Keep the admitted
            # history watermark until every page is read.
            sync.change_pages = 0 if sync.change_page_open else sync.change_pages + 1
            if sync.change_page_open:
                sync.change_start = None
            await self._save_sync(account, sync)
            # Leave reads for already discovered arrivals during a long page chain.
            # A live provider read revalidates its labels before provisional placement.
            if (
                self.triage
                and sync.change_pending
                and sync.change_cursor
                and self.full_reads.get(account.id, 0) >= read_limit - 2
            ):
                break
        if self.triage and sync.change_pending:
            sync.change_pending = await self._triage_read_order(account.id, sync)
        ordinary_read = False
        for provider_id in list(sync.change_pending[:50]):
            ordinary = (account.id, provider_id) not in self.fast_reads
            # Preserve an aged ordinary slot, then release the cursor to the next
            # check. Further routine provider reads would delay the ranking write.
            if (
                self.triage
                and self.task.scope != "discovery"
                and ordinary
                and ordinary_read
                and self._ready_for_full_assessment()
            ):
                break
            ordinary_read |= ordinary
            if self.full_reads.get(account.id, 0) >= read_limit:
                break
            try:
                completed, _ = await self._import(account.id, provider_id, read_limit=read_limit)
            except EmailToolError:
                # A deletion may also arrive after the captured tail. Retain live
                # work and admit its later delta on the next slice; a generic
                # provider rejection is never evidence that the thread was deleted.
                sync.change_page_open = False
                await self._save_sync(account, sync)
                raise
            if not completed:
                continue
            sync.change_pending.remove(provider_id)
            sync.change_events = {
                key: value
                for key, value in sync.change_events.items()
                if value["thread_id"] != provider_id
            }
            await self._save_sync(account, sync)
        if not sync.change_pending and not sync.change_cursor:
            account = account.model_copy(update={"history_id": sync.change_history})
            sync.change_page_open = False
            sync.change_events = {}
            await self._save_sync(account, sync)
        return account, sync

    async def _triage_read_order(self, account: str, sync: EmailSyncState) -> list[str]:
        """Choose reads from this snapshot, retaining original observation age across polls."""
        first_sequence: dict[str, int] = {}
        inbound: set[str] = set()
        preferred: set[str] = set()
        for change in sync.change_events.values():
            tid = change["thread_id"]
            key = (account, tid)
            seq = int(change.get("first_sequence", change["sequence"]))
            first_sequence[tid] = min(first_sequence.get(tid, seq), seq)
            observed = (
                datetime.fromisoformat(change["first_seen"])
                if "first_seen" in change
                else self.context.clock.now()
            )
            self.observed[key] = min(self.observed.get(key, observed), observed)
            labels = set(change.get("labels", "").split())
            if (
                change.get("inbound") != "1"
                or labels.intersection({"SPAM", "TRASH", "SENT"})
                or change.get("removed_inbox") == "1"
            ):
                continue
            inbound.add(key[1])
            if {"IMPORTANT", "INBOX"} <= labels:
                preferred.add(key[1])
        if inbound and (self.partners or self.preferences):
            keys = [hashlib.sha256(f"{account}:{tid}".encode()).hexdigest() for tid in inbound]
            async with self.context.uow_factory() as uow:
                ids = await uow.email.thread_ids_for_sources(self.context.principal, keys)
                cached = await uow.email.get_thread_summaries(self.context.principal, ids)
            for row in cached:
                summary = EmailThread.model_validate(row.payload)
                tid = summary.provider_thread_id
                if triage_nomination(summary, self.partners, self.preferences, tid in preferred):
                    preferred.add(tid)
                else:
                    preferred.discard(tid)
        self.fast_reads.update((account, tid) for tid in preferred)
        quick = [tid for tid in sync.change_pending if tid in preferred]
        quick.sort(key=lambda tid: self.observed[(account, tid)])
        ordinary = [tid for tid in sync.change_pending if tid not in preferred]
        ordinary.sort(
            key=lambda tid: (
                self.observed.get((account, tid), self.context.clock.now()),
                first_sequence[tid],
            )
        )
        return quick[:3] + ordinary[:1] + quick[3:] + ordinary[1:]

    async def _remove_message(
        self, account_id: str, provider_id: str, message_id: str | None
    ) -> None:
        """Remove a deleted source message, or all of them when ``message_id`` is None."""
        c = self.context
        key = hashlib.sha256(f"{account_id}:{provider_id}".encode()).hexdigest()
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            index = await uow.email.get(c.principal, "thread_source", key)
            if index is None:
                return
            thread = await read_value(
                uow.email, c.principal, "thread", str(index.payload["thread_id"]), EmailThread
            )
            if thread is None or not any(
                message_id in {None, message.id} for message in thread.messages
            ):
                return
            thread = retained_thread(thread, body_cutoff(c.clock.now()))
            messages = [
                message
                for message in thread.messages
                if message_id is not None and message.id != message_id
            ]
            complete = (
                thread.complete and bool(messages) and all(message.complete for message in messages)
            )
            fingerprint = hashlib.sha256(
                json.dumps(
                    {
                        "messages": [
                            message.model_dump(mode="json", exclude={"sender_check", "reader_html"})
                            for message in messages
                        ],
                        "complete": complete,
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            updated = thread.model_copy(
                update={
                    "messages": messages,
                    "complete": complete,
                    "revision": thread.revision + 1,
                    "arrival": thread.arrival
                    if thread.arrival and message_id and message_id != thread.arrival.message_id
                    else None,
                    "own_reply_floor": None,
                    "source_fingerprint": fingerprint,
                    "in_inbox": any("INBOX" in message.labels for message in messages),
                    "in_spam": any("SPAM" in message.labels for message in messages),
                    "priority": 0,
                    "needs_reply": False,
                    "suspected_spam": False,
                    "assessment_version": "",
                    "attention_expires_at": None,
                    "summary": "Assessment pending"
                    if messages
                    else "Conversation removed from the account",
                }
            )
            await save_value(
                uow.email, c.principal, "thread", str(thread.id), updated, c.clock.now()
            )
            if thread.draft_id is not None:
                draft = await read_value(
                    uow.email, c.principal, "draft", str(thread.draft_id), EmailDraft
                )
                if draft is not None and draft.status not in {
                    EmailDraftStatus.SENT,
                    EmailDraftStatus.UNCERTAIN,
                }:
                    await save_value(
                        uow.email,
                        c.principal,
                        "draft",
                        str(draft.id),
                        draft.model_copy(update={"stale": True}),
                        c.clock.now(),
                    )
            progress = await uow.email.get(c.principal, "thread_progress", key)
            if progress is not None:
                await uow.email.delete(
                    c.principal, "thread_progress", key, expected_revision=progress.revision
                )

    async def _history(
        self, account: EmailAccount, sync: EmailSyncState
    ) -> tuple[EmailAccount, EmailSyncState]:
        """Advance one query-bound history page and checkpoint completed source imports."""
        if account.history_window > 0:
            return account.model_copy(update={"history_complete": True}), sync
        query = f"after:{sync.history_since}"
        if not sync.history_page_open:
            page = await self.call(
                account.id,
                "search_threads",
                {
                    "query": f"{query} -in:spam -in:trash",
                    "max_results": 25,
                    **({"page_token": account.history_cursor} if account.history_cursor else {}),
                },
            )
            await self._census(account.id, page)
            sync.history_pending = list(
                dict.fromkeys(item["thread_id"] for item in page["threads"])
            )
            sync.history_next = page.get("next_page_token")
            sync.history_page_open = True
            await self._save_sync(account, sync)
        starting_reads = self.full_reads.get(account.id, 0)
        for provider_id in list(sync.history_pending):
            if self.full_reads.get(account.id, 0) >= min(10, starting_reads + 2):
                break
            if not (await self._import(account.id, provider_id, historical=True))[0]:
                continue
            sync.history_pending.remove(provider_id)
            account = account.model_copy(
                update={"history_processed": account.history_processed + 1}
            )
            await self._save_sync(account, sync)
        if not sync.history_pending:
            end = sync.history_next is None
            account = account.model_copy(
                update={
                    "history_cursor": sync.history_next,
                    "history_window": account.history_window + (1 if end else 0),
                    "history_complete": end,
                }
            )
            sync.history_page_open = False
            await self._save_sync(account, sync)
        return account, sync

    async def model(
        self, instruction: str, data: dict[str, Any], schema: type[EmailValue]
    ) -> EmailValue:
        c = self.context
        step = await self._step()
        prefix, conversation = self.render_context(c.agent, c.context_plan, instruction, data)
        response_schema = _response_schema(schema)
        model_id = f"{c.resolved_model.provider}:{c.resolved_model.model}"
        estimate = c.token_estimator.estimate(
            conversation, model_id
        ) + c.token_estimator.estimate_text(json.dumps(response_schema), model_id)
        reserve = min(
            c.context_plan.budget.reserve_output_tokens, c.resolved_model.limits.max_output_tokens
        )
        if estimate + reserve > c.resolved_model.limits.context_window_tokens:
            raise ContextOverflow(
                f"email evidence exceeds the model context budget: {estimate}+{reserve}/"
                f"{c.resolved_model.limits.context_window_tokens}"
            )
        digest = hashlib.sha256(
            json.dumps([item.model_dump(mode="json") for item in prefix], sort_keys=True).encode()
        ).hexdigest()
        request = ModelRequest(
            model_policy=c.agent.model_policy,
            cache_hints=CacheHints(
                session_key=session_cache_key(c.run.tenant_id, c.run.session_id)
            ),
            conversation=conversation,
            tools=[],
            response_schema=response_schema,
            maximum_output_tokens=reserve,
            maximum_provider_attempts=1,
            metadata={
                "prefix_sha256": digest,
                "context_total_tokens": str(estimate + reserve),
                "context_capacity_tokens": str(c.resolved_model.limits.context_window_tokens),
                "context_reserve_tokens": str(reserve),
                "context_origin_trust": TrustLevel.EXTERNAL_UNTRUSTED.value,
                "email_policy_version": EMAIL_POLICY_VERSION,
            },
            timeout_seconds=min(60, max(1, (c.run.deadline_at - c.clock.now()).total_seconds()))
            if c.run.deadline_at
            else 60,
        )
        c.checkpoint.context_origin_trust = TrustLevel.EXTERNAL_UNTRUSTED
        # A rejected result keeps no text, so the response event keeps none of it.
        # An uncertain attempt cannot renew the slice reservation by retrying.
        invoked = await _invoke_model(
            c, step, request, None, retain_response=False, allow_retries=False
        )
        if isinstance(invoked, RunOutcome):
            raise _ModelOutcomeError(invoked)
        # The completed attempt is already accounted, whatever its result holds.
        await checkpoint(c, "email_model_completed")
        if invoked.tool_calls:
            raise EmailModelResultError("The model returned tools instead of an email result.")
        message = select_final_message(invoked)
        if message is None:
            raise EmailModelResultError("The model returned no email result.")
        text = "\n".join(part.text for part in message.content if isinstance(part, TextPart))
        try:
            return schema.model_validate_json(text)
        except ValueError:
            # Validation errors quote their input, which can repeat private mail.
            raise EmailModelResultError("The model returned an invalid email result.") from None

    def _model_revision(self) -> str:
        """Identify the email model and assessment prompt, not unrelated registry edits."""
        c = self.context
        # ADR-0165 added the spam verdict: both revisions move past every earlier value.
        revision = "email-assessment@6" if self.semantics.people_enabled else "email-assessment@5"
        return f"{c.resolved_model.provider}:{c.resolved_model.model}:{revision}"

    def _model_current(self, stored: object) -> bool:
        """Match this model and prompt, with or without a legacy registry segment."""
        current = self._model_revision()
        if not isinstance(stored, str) or stored == current:
            return stored == current
        model, _, revision = current.rpartition(":")
        segment = stored.removeprefix(f"{model}:").removesuffix(f":{revision}")
        return (
            stored == f"{model}:{segment}:{revision}"
            and LEGACY_REGISTRY_SEGMENT.fullmatch(segment) is not None
        )

    def _junk_current(self, prior: dict[str, Any], thread: EmailThread) -> bool:
        """Invalidate prior bypasses when mode, policy or admission evidence changes."""
        if not prior.get("junk_bypassed"):
            return True
        return (
            not (self.triage and thread.arrival and thread.arrival.expedited)
            and self.junk_filter is not None
            and self.junk_filter.enabled
            and self.junk_filter.bypass(
                prior.get("junk_screen"),
                principal=self.context.principal,
                account_id=thread.account_id,
                now=self.context.clock.now(),
            )
            and prior.get("junk_filter_revision") == self.junk_filter.revision
        )

    async def assess(self, thread: EmailThread, learning: dict[str, Any]) -> None:
        """Reuse current evidence or assess the next eligible passage through the governed model."""
        async with self.context.uow_factory() as uow:
            prior = await uow.email.get(self.context.principal, "assessment", str(thread.id))
        previous = {} if prior is None else prior.payload
        same_source = (
            previous.get("source_fingerprint") == thread.source_fingerprint
            and self._model_current(previous.get("model_revision"))
            and self._junk_current(previous, thread)
        )
        if (
            previous.get("junk_bypassed")
            and junk_request(thread, learning, self.context.clock.now()) is None
        ):
            same_source = False
        retrying = same_source and previous.get("retry_pending") is True
        if (
            same_source
            and not retrying
            and thread.assessment_version == EMAIL_POLICY_VERSION
            and previous.get("analysis_complete") is True
            and previous.get("assessment_context") == learning.get("assessment_context")
            and isinstance(learning.get("assessment_context"), str)
        ):
            try:
                await self.service.save_assessment(
                    self.context.principal,
                    thread.id,
                    thread.revision,
                    self._owing_rerating(
                        {
                            **previous,
                            "profile_revision": learning["profile_revision"],
                            "started_at": None,
                        }
                    ),
                    run=self.context.run,
                    lease=self.context.lease,
                    junk_pilot=None if self.junk_filter is None else self.junk_filter.pilot,
                )
            except JunkPilotUnavailableError:
                same_source = False
            else:
                # ADR-0340: every saved assessment is followed by a re-rating.
                if self.semantics.enabled and not learning.get("paused"):
                    await self._rerate_memories(thread)
                return
        receipt = (
            None
            if self.junk_filter is None
            or (self.triage and thread.arrival and thread.arrival.expedited)
            else await self.junk_filter.screen(self.context, thread, learning, previous)
        )
        if self.junk_filter is not None and self.junk_filter.bypass(
            receipt,
            principal=self.context.principal,
            account_id=thread.account_id,
            now=self.context.clock.now(),
        ):
            assert receipt is not None
            category = receipt["raw_category"] if self.junk_filter.pilot else receipt["category"]
            try:
                await self.service.save_assessment(
                    self.context.principal,
                    thread.id,
                    thread.revision,
                    {
                        **self._owing_rerating({}),
                        "summary": "Filtered promotional bulk"
                        if category == "bulk"
                        else "Filtered likely junk",
                        "reason": ("Junk first pass. Mark Important to restore full assessment."),
                        "topics": [],
                        "content_importance": 0,
                        "relationship_importance": 0,
                        "urgency": 0,
                        "needs_reply": False,
                        "bulk": True,
                        "spam": False,
                        "grounded": False,
                        "junk_screen": receipt,
                        "junk_bypassed": True,
                        "junk_pilot_policy": (
                            self.junk_filter.pilot.policy if self.junk_filter.pilot else None
                        ),
                        "junk_filter_revision": self.junk_filter.revision,
                        "assessment_context": learning.get("assessment_context"),
                        "profile_revision": int(str(learning.get("profile_revision", 0))),
                        "analysis_complete": True,
                        "retry_pending": False,
                        "source_fingerprint": thread.source_fingerprint,
                        "model_revision": self._model_revision(),
                    },
                    run=self.context.run,
                    lease=self.context.lease,
                    junk_pilot=None if self.junk_filter is None else self.junk_filter.pilot,
                )
            except JunkPilotUnavailableError:
                pass
            else:
                # The first pass reads no passage, so its zero rating shortens
                # nothing; an owner reply or mark the thread now shows still counts.
                if self.semantics.enabled and not learning.get("paused"):
                    await self._rerate_memories(thread)
                return
        cursor = int(str(previous.get("analysis_cursor", 0))) if same_source else 0
        segments = [
            (message, start)
            for message in reversed(thread.messages)
            if message.body
            and message.sent_at >= self.context.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)
            for start in range(0, len(message.body), EMAIL_ASSESSMENT_PASSAGE_CHARACTERS)
        ]
        if not segments:
            return
        was_complete = same_source and previous.get("analysis_complete") is True
        selected_index = 0 if was_complete else min(cursor, len(segments) - 1)
        message, offset = segments[selected_index]
        selected = message.model_dump(mode="json", exclude={"reader_html"})
        selected.update(
            body=message.body[offset : offset + EMAIL_ASSESSMENT_PASSAGE_CHARACTERS],
            body_offset_characters=offset,
        )
        visible = [selected]
        if message.id != thread.messages[-1].id or offset:
            latest = thread.messages[-1].model_dump(mode="json", exclude={"reader_html"})
            latest.update(
                body=thread.messages[-1].body[:EMAIL_ASSESSMENT_PASSAGE_CHARACTERS],
                body_offset_characters=0,
            )
            visible.insert(0, latest)
        evidence = {
            "thread": {
                "id": str(thread.id),
                "account_id": thread.account_id,
                "subject": thread.subject,
                "source_complete": thread.complete,
                "context_complete": len(segments) == 1,
                "messages": visible,
            },
            "learning": {
                key: value
                for key, value in learning.items()
                if key in {"owner_feedback", "reply_partner_counts", "shared_memories"}
            },
        }
        next_cursor = len(segments) if was_complete else selected_index + 1
        rejected = False
        started_at = self.context.clock.now()
        starting_cost = self.context.run.usage.cost
        if thread.arrival is not None:
            async with self.context.uow_factory() as uow:
                await uow.events.append(
                    NewEvent(
                        session_id=self.context.run.session_id,
                        run_id=self.context.run.id,
                        actor_type="runtime",
                        event_type="email.triage.assessment_started",
                        payload={
                            "arrival_id": str(thread.arrival.id),
                            "account_id": thread.account_id,
                            "started_at": started_at.isoformat(),
                        },
                    ),
                    lease=self.context.lease,
                )
        try:
            assessment = await self.model(
                assessment_instruction(
                    self.context.clock.now(), people_enabled=self.semantics.people_enabled
                ),
                evidence,
                EmailPeopleAssessment if self.semantics.people_enabled else EmailAssessment,
            )
        except EmailModelResultError:
            # A rejected result is no evidence. Abstain for this thread as for an
            # ungrounded one, and let the rest of the slice continue.
            rejected = True
            assessment = EmailAssessment(
                summary="",
                reason="",
                topics=[],
                content_importance=0,
                relationship_importance=0,
                urgency=0,
                needs_reply=False,
                bulk=False,
            )
        assert isinstance(assessment, EmailAssessment)
        value = assessment.model_dump(mode="json")
        if thread.arrival is not None:
            value["started_at"] = started_at.isoformat()
            value["assessment_cost"] = str(self.context.run.usage.cost - starting_cost)
        if receipt is not None:
            value["junk_screen"] = receipt
        quotes = assessment.supported_evidence
        visible_text = [thread.subject, *(str(item["body"]) for item in visible)]
        grounded = bool(quotes) and all(
            0 < len(quote) <= 2048 and any(quote in text for text in visible_text)
            for quote in quotes
        )
        if not grounded:
            # An invalid model claim is not positive importance or reply evidence.
            # Keep the source discoverable while caching an explicit abstention,
            # so the same bad extraction does not consume every refresh budget.
            value.update(
                summary="Review the original conversation.",
                reason=(
                    "Automatic assessment returned an invalid result."
                    if rejected
                    else "Automatic assessment could not be grounded in the retrieved text."
                ),
                topics=[],
                content_importance=0,
                urgency=0,
                needs_reply=False,
                spam=False,
                attention_expires_at=None,
                supported_evidence=[],
            )
        # A first rejection keeps its analysis position for one retry of the
        # same passage; a second is cached like any other abstention.
        retry = rejected and not retrying
        value.update(
            grounded=grounded,
            assessment_context=learning.get("assessment_context"),
            profile_revision=int(str(learning.get("profile_revision", 0))),
            analysis_cursor=cursor if retry else next_cursor,
            analysis_complete=was_complete if retry else next_cursor >= len(segments),
            retry_pending=retry,
            source_fingerprint=thread.source_fingerprint,
            model_revision=self._model_revision(),
        )
        saved = await self.service.save_assessment(
            self.context.principal,
            thread.id,
            thread.revision,
            self._owing_rerating(value),
            run=self.context.run,
            lease=self.context.lease,
        )
        if (
            self.task.triage_mode == EmailTriageMode.SHADOW
            and self.junk_filter is not None
            and receipt
            and receipt.get("status") == "completed"
            and receipt.get("raw_category") == "keep"
            and thread.arrival
            and thread.arrival.assessed_at is None
        ):
            await self.junk_filter.screen(self.context, thread, learning, previous, positive=True)
        if self.semantics.enabled and not learning.get("paused"):
            facts = [
                fact
                for fact in (
                    assessment.people_facts
                    if isinstance(assessment, EmailPeopleAssessment)
                    else assessment.semantic_facts
                )
                if any(
                    fact.message_id == item["id"] and fact.quote in item["body"] for item in visible
                )
            ]
            skipped = await self._bulk_reason(saved, assessment) if facts else None
            if skipped is None:
                await self._form_semantics(thread, facts)
            else:
                await self._record_skipped(thread, skipped, len(facts))
            await self._rerate_memories(thread)

    async def _rerate_memories(self, thread: EmailThread) -> EmailRerateReport | None:
        """Let the thread's memories follow the rating just saved (ADR-0340).

        A refused re-rating, such as an erased source, never ends the refresh.
        A rating saved without a grounded reading (a rejected or ungrounded
        result, or a junk first pass) lengthens on what the thread shows and
        shortens nothing; the re-rating reads that from the saved assessment.
        Returns the re-rating's report, or None when it was refused.
        """
        try:
            return await self.semantics.rerate_thread(
                thread.account_id,
                thread.provider_thread_id,
                run=self.context.run,
                lease=self.context.lease,
            )
        except (ConflictError, NotFoundError, ToolTrustRejectedError, ToolValidationError):
            return None

    def _owing_rerating(self, assessment: dict[str, Any]) -> dict[str, Any]:
        """An assessment about to be saved, marked as owing its memories a re-rating.

        The re-rating clears the mark in its own transaction. A refresh that
        stops between the save and the re-rating, or a pause that holds the
        memories still, leaves the mark for a later refresh to act on. A new
        save starts afresh: failed follow-ups of the one it replaces are not
        counted against it.
        """
        owed = rerating_settled(assessment)
        return {**owed, RERATING_PENDING: True} if self.semantics.people_enabled else owed

    async def _resume_reratings(self, saved: Iterable[EmailRecord] | None = None) -> None:
        """Follow up saved assessments whose memories never followed them (ADR-0340).

        Such an assessment is current, so nothing would visit its thread again.
        The marks are looked for among every saved assessment, whatever its
        freshness and wherever its conversation now is: one archived since
        the save is in no shortlist of arriving mail, and above the learning
        share no full slice comes to find it. A bounded number of this
        task's accounts' marks are followed up in one slice.

        A mailbox holds thousands of saved assessments and a handful of
        marks, and new-mail slices run many times an hour. So without a
        reading of its own this asks the store for the marked assessments
        only, which the store selects before anything is transferred.
        `saved` is the caller's reading of all saved assessments when it has
        already made one, as a full slice has.

        A follow-up can leave the mark standing: the re-rating was refused,
        or the thread has changed since the assessment read it. That debt is
        then put off for a while, longer each time, and debts with fewer
        failures behind them go first. Twenty that keep failing therefore
        cannot hold back the twenty-first.

        A re-rating that finds learning paused once it holds the mailbox lock
        tried nothing. It is not counted, the mark keeps its time, and the
        slice follows up nothing more.

        A follow-up that changes memories leaves an audit event in this
        slice's session, so the slice is then more than an empty look.
        """
        if not self.semantics.people_enabled:
            return
        c = self.context
        now = c.clock.now()
        async with c.uow_factory() as uow:
            rows: Iterable[EmailRecord]
            if saved is None:
                marked: list[EmailRecord] = []
                after: str | None = None
                while True:
                    page = await uow.email.list_pending_reratings(
                        c.principal, after=after, limit=RERATING_MARK_PAGE
                    )
                    marked += page
                    if len(page) < RERATING_MARK_PAGE:
                        break
                    after = page[-1].key
                rows = marked
            else:
                rows = saved
            due = sorted(
                (rerating_attempts(row.payload), row.key)
                for row in rows
                if row.payload.get(RERATING_PENDING) is True and rerating_due(row.payload, now)
            )
            keys = [key for _, key in due]
            threads: dict[str, EmailThread] = {}
            for start in range(0, len(keys), 500):
                # Message-free rows: enough to say whose mailbox each conversation is in.
                for row in await uow.email.get_thread_summaries(
                    c.principal, keys[start : start + 500]
                ):
                    thread = EmailThread.model_validate(row.payload)
                    if thread.account_id in self.task.account_ids:
                        threads[row.key] = thread
        owing = [threads[key] for key in keys if key in threads][:RERATING_RESUME_LIMIT]
        if not owing:
            return
        learning = await self.service.learning_context(c.principal, None)
        if learning.get("paused"):
            # An early exit only: the re-rating reads the pause again under its lock.
            return
        for thread in owing:
            report = await self._rerate_memories(thread)
            if report is not None and report.paused:
                return
            if report is not None and report.changed:
                self.found_work = True
            await self._put_off_rerating(thread)

    async def _put_off_rerating(self, thread: EmailThread) -> None:
        """Count a follow-up that left its assessment's mark standing, and put the next one off.

        The record's own time is left as it was: the order assessments are
        taken in depends on it, and nothing was assessed here.
        """
        c = self.context
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            row = await uow.email.get(c.principal, "assessment", str(thread.id))
            if row is None or row.payload.get(RERATING_PENDING) is not True:
                return
            await self._write_fence(uow)
            await uow.email.put(
                row.model_copy(
                    update={
                        "revision": row.revision + 1,
                        "payload": rerating_put_off(row.payload, c.clock.now()),
                    }
                ),
                expected_revision=row.revision,
            )

    async def _bulk_reason(self, thread: EmailThread, assessment: EmailAssessment) -> str | None:
        """Why bulk mail forms nothing (ADR-0116): the census first, then the verdict.

        Suspected spam forms nothing either (ADR-0165); the saved thread carries the
        flag after protection and the owner's clearing have been applied.
        """
        async with self.context.uow_factory() as uow:
            key = thread_source_key(thread.account_id, thread.provider_thread_id)
            if await uow.email.get(self.context.principal, "subscription_thread", key) is not None:
                return "bulk_sender"
        if assessment.bulk:
            return "bulk_assessment"
        return "spam_assessment" if thread.suspected_spam else None

    async def _record_skipped(self, thread: EmailThread, reason: str, facts: int) -> None:
        """Leave a content-free trace so memory diagnostics can explain the absence."""
        c = self.context
        async with c.uow_factory() as uow:
            await uow.events.append(
                NewEvent(
                    session_id=c.run.session_id,
                    run_id=c.run.id,
                    event_type="email.semantic.skipped",
                    actor_type="runtime",
                    payload={
                        "account_id": thread.account_id,
                        "thread_id": str(thread.id),
                        "reason": reason,
                        "facts": facts,
                    },
                ),
                lease=c.lease,
            )

    async def _form_semantics(self, thread: EmailThread, facts: list[EmailSemanticFact]) -> None:
        """Form eligible correspondence memories from exact, recent message evidence."""
        for message in thread.messages:
            if message.sent_at < self.context.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS):
                continue
            proposed = [fact for fact in facts if fact.message_id == message.id]
            if not proposed or not message.body:
                continue
            key = semantic_source_key(thread.account_id, thread.provider_thread_id, message.id)
            async with self.context.uow_factory() as uow:
                link = await uow.email.get(self.context.principal, "semantic_source", key)
            if link is None or link.payload.get("excluded"):
                continue
            occurrences = link.payload.get("occurrences")
            if not isinstance(occurrences, list):
                continue
            by_offset = {
                int(item.get("body_offset", 0)): item
                for item in occurrences
                if isinstance(item, dict)
            }
            offsets = sorted(by_offset)
            encoded = message.body.encode()
            for index, offset in enumerate(offsets):
                if offset < message.body_offset or offset >= message.body_offset + len(encoded):
                    continue
                end = (
                    offsets[index + 1]
                    if index + 1 < len(offsets)
                    else message.body_offset + len(encoded)
                )
                passage = encoded[offset - message.body_offset : end - message.body_offset].decode(
                    "utf-8", errors="strict"
                )
                supported = [fact for fact in proposed if fact.quote in passage]
                if not supported:
                    continue
                occurrence = by_offset[offset]
                try:
                    source = EmailSemanticSource(
                        account_id=thread.account_id,
                        provider_thread_id=thread.provider_thread_id,
                        message_id=message.id,
                        session_id=UUID(str(occurrence["session_id"])),
                        source_event_sequence=occurrence["event_sequence"],
                        tool_name=occurrence["tool_name"],
                        header_event_sequence=occurrence.get("header_event_sequence"),
                        header_session_id=UUID(occurrence["header_session_id"])
                        if occurrence.get("header_session_id")
                        else None,
                        body_offset=offset,
                        sender=message.sender,
                        body=passage,
                        sent_at=message.sent_at,
                    )
                    await self.semantics.form(
                        source,
                        supported,
                        scope="general",
                        run_id=self.context.run.id,
                        run=self.context.run,
                        lease=self.context.lease,
                    )
                except (
                    ValueError,
                    ToolTrustRejectedError,
                    ToolValidationError,
                    ConflictError,
                ):
                    continue

    async def generate_draft(self, thread_id: UUID, instruction: str | None = None) -> None:
        """Refresh missing source evidence before generating a versioned draft through
        governed tools.
        """
        c = self.context
        async with c.uow_factory() as uow:
            thread = await self.service._thread(uow.email, c.principal, thread_id)
        try:
            if not thread.complete:
                if self.prepare_servers is None:
                    raise EmailToolError(
                        "The complete conversation is required before generating a reply."
                    )
                server = self.service.account_servers[thread.account_id]["read"]
                await self.prepare_servers(c.run.session_id, c.principal, frozenset({server}))
                profile = await self.call(thread.account_id, "get_profile", {})
                async with c.uow_factory() as uow:
                    account = await read_value(
                        uow.email, c.principal, "account", thread.account_id, EmailAccount
                    )
                if (
                    account is None
                    or not account.email_address
                    or account.email_address.casefold()
                    != str(profile.get("email_address", "")).casefold()
                ):
                    raise EmailToolError("The mailbox identity cannot be verified.")
                observed, pending = await self.read_thread(
                    thread.account_id, thread.provider_thread_id, fresh=True
                )
                while (
                    observed is not None
                    and pending
                    and self.full_reads.get(thread.account_id, 0) < 10
                ):
                    observed, pending = await self.read_thread(
                        thread.account_id,
                        thread.provider_thread_id,
                        fresh=True,
                        progress_override=observed,
                    )
                if (
                    observed is None
                    or pending
                    or not observed.get("complete")
                    or observed.get("thread_id") != thread.provider_thread_id
                ):
                    raise EmailToolError(
                        "A complete fresh conversation could not be retrieved. "
                        "The existing draft is preserved."
                    )
                thread = await self.service.import_thread(
                    c.principal,
                    thread.account_id,
                    observed,
                    c.run.session_id,
                    run=c.run,
                    lease=c.lease,
                )
                if not thread.complete:
                    raise EmailToolError(
                        "The complete conversation is required before generating a reply."
                    )
        except EmailToolError as exc:
            raise EmailSourceUnavailableError("Draft source recovery is unavailable.") from exc
        learning = await self.service.learning_context(c.principal, thread)
        research = DraftResearch(self, thread, instruction)
        try:
            body, attachments, expected_revision = await research.prepare(learning)
        except (EmailToolError, DraftPreparationError) as exc:
            issue = (
                str(exc)
                if isinstance(exc, DraftPreparationError)
                else (
                    "Reply research could not retrieve the required evidence. "
                    "Check account access and try again. Existing edits are preserved."
                )
            )
            async with c.uow_factory() as uow, uow.email.lock(c.principal):
                await self._write_fence(uow)
                current = await self.service._thread(uow.email, c.principal, thread.id)
                if current.revision == thread.revision:
                    await save_value(
                        uow.email,
                        c.principal,
                        "thread",
                        str(thread.id),
                        current.model_copy(update={"preparation_issue": issue}),
                        c.clock.now(),
                    )
            if isinstance(exc, EmailModelResultError):
                raise
            raise DraftPreparationError(issue) from exc
        await self.service.save_generated_draft(
            c.principal,
            thread.id,
            thread.revision,
            body,
            run_id=c.run.id,
            instruction=instruction,
            run=c.run,
            lease=c.lease,
            attachments=attachments,
            expected_draft_revision=expected_revision,
        )
        await research.progress("ready_for_review")

    async def save_attachment(self) -> RunOutcome:
        """Store one attachment and put it on the thread chat's reply (ADR-0296)."""
        selection = self.task.attachment
        if selection is None:
            raise ConflictError("attachment task has no selection")
        await self.call(
            self.task.account_ids[0],
            "fetch_attachment",
            selection.model_dump(mode="json"),
            operation="attachment",
        )
        # The sender's file name stays out of this text; the file chip shows it.
        message = AssistantMessage(content=[TextPart(text="Saved this attachment from the email.")])
        return RunOutcome(
            kind=OutcomeKind.COMPLETED,
            final_message=await complete_reply(self.context, message),
        )

    async def archive(self) -> RunOutcome:
        """Execute one frozen owner gesture through ordinary approval and write recovery."""
        c = self.context
        consent = self.task.archive_consent
        if consent is None or self.task.thread_id is None:
            raise ConflictError("archive task has no owner consent")
        saved = c.checkpoint.working_state.get("email_calls", {}).get("archive")
        prior = None if saved is None else await self._invocation(saved["call"]["call_id"])
        if (
            prior is not None
            and prior.status is ToolInvocationStatus.RUNNING
            and prior.effect_sent_at is not None
        ):
            # Recovery must normalize an already-dispatched write before expiry,
            # changed credentials, or mailbox reads can turn it into a retry.
            assert saved is not None
            with suppress(EmailToolError):
                await self.call(
                    consent.account_id,
                    "modify_labels",
                    saved["call"]["arguments"],
                    operation="archive",
                )
            prior = await self._invocation(saved["call"]["call_id"])
            if prior is not None and prior.status is ToolInvocationStatus.RUNNING:
                return await self._finish_archive(prior)
        if prior is not None and prior.status in {
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.UNCERTAIN,
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.DENIED,
        }:
            assert saved is not None
            await self._account_call(
                saved, Step(run_id=c.run.id, step_number=saved["step"], started_at=c.clock.now())
            )
            return await self._finish_archive(prior)
        try:
            await self.service.validate_archive(c.principal, c.run, c.lease)
            profile = await self.call(consent.account_id, "get_profile", {})
            async with c.uow_factory() as uow:
                account = await read_value(
                    uow.email, c.principal, "account", consent.account_id, EmailAccount
                )
            if (
                account is None
                or not account.email_address
                or account.email_address.casefold()
                != str(profile.get("email_address", "")).casefold()
            ):
                raise EmailToolError("The mailbox identity cannot be verified.")
            # Inbox changes target the Gmail conversation, including unseen
            # incoming messages. Validate identity with one bounded page without
            # replacing cached content or requiring every body to be downloaded.
            observed = await self.call(
                consent.account_id,
                "get_thread_page",
                {"thread_id": consent.provider_thread_id, "max_messages": 1},
            )
            if (
                observed.get("source_changed")
                or observed.get("thread_id") != consent.provider_thread_id
                or not isinstance(observed.get("messages"), list)
                or not observed["messages"]
                or type(observed.get("total_messages")) is not int
                or observed["total_messages"] < 1
            ):
                raise EmailToolError("The mailbox conversation cannot be verified.")
            await self.service.validate_archive(c.principal, c.run, c.lease)
            try:
                await self.call(
                    consent.account_id, "modify_labels", consent.arguments, operation="archive"
                )
            except ApprovalRequiredError as exc:
                await self.service.approve_archive(c.principal, c.run, c.lease, exc.approval_id)
                # Resolution never creates a standing grant: time, scope and
                # source checks also apply to the previously approved invocation.
                await self.service.validate_archive(c.principal, c.run, c.lease)
                await self.call(
                    consent.account_id, "modify_labels", consent.arguments, operation="archive"
                )
        except (EmailToolError, ConflictError, AuthorizationError):
            pass
        saved = c.checkpoint.working_state.get("email_calls", {}).get("archive")
        invocation = None if saved is None else await self._invocation(saved["call"]["call_id"])
        return await self._finish_archive(invocation)

    async def _finish_archive(self, invocation: ToolInvocation | None) -> RunOutcome:
        """Classify the exact receipt; an ambiguous dispatch never becomes retryable."""
        c = self.context
        consent = self.task.archive_consent
        assert consent is not None
        status: Literal["completed", "failed", "uncertain"]
        if (
            invocation is not None
            and invocation.status is ToolInvocationStatus.SUCCEEDED
            and archive_result_matches(consent, invocation.structured_result)
        ):
            status = "completed"
        elif invocation is not None and (
            invocation.status in {ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.UNCERTAIN}
            or (
                invocation.status is ToolInvocationStatus.RUNNING
                and invocation.effect_sent_at is not None
            )
        ):
            status = "uncertain"
        else:
            status = "failed"
        await self.service.finish_archive(c.principal, c.run, c.lease, status=status)
        c.checkpoint.pending_tool_calls = []
        c.checkpoint.pending_approval_ids = []
        return _finished(
            "Inbox state updated."
            if status == "completed"
            else "The Inbox outcome is uncertain. Check Gmail before another change."
            if status == "uncertain"
            else "Inbox state was not changed. Review the email before trying again."
        )

    async def send(self) -> RunOutcome:
        """Send one frozen draft revision: recover a prior dispatch, or read, claim, send once."""
        c = self.context
        if self.task.draft_id is None:
            raise ConflictError("send task has no draft")
        async with c.uow_factory() as uow:
            draft = await self.service._draft(uow.email, c.principal, self.task.draft_id)
            thread = await self.service._thread(uow.email, c.principal, draft.thread_id)
        send_state = c.checkpoint.working_state.get("email_calls", {}).get("send")
        prior = (
            None if send_state is None else await self._invocation(send_state["call"]["call_id"])
        )
        if (
            prior is not None
            and prior.status is ToolInvocationStatus.RUNNING
            and prior.effect_sent_at is not None
        ):
            # Dispatch may already have crossed the provider boundary. Recover
            # that exact persisted invocation before any new mailbox read can
            # fail and incorrectly make the draft available for another send.
            assert send_state is not None
            with suppress(EmailToolError):
                await self.call(
                    draft.account_id,
                    draft.send_tool_name.rsplit(".", 1)[-1]
                    if draft.send_tool_name
                    else "send_message",
                    send_state["call"]["arguments"],
                    operation="send",
                )
            prior = await self._invocation(send_state["call"]["call_id"])
        if prior is not None and prior.status in {
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.UNCERTAIN,
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.DENIED,
        }:
            assert send_state is not None
            await self._account_call(
                send_state,
                Step(run_id=c.run.id, step_number=send_state["step"], started_at=c.clock.now()),
            )
            return await self._finish_send(prior)
        consent = self.task.send_consent
        approved = False
        if consent is not None:
            # The press is the approval (ADR-0279): revalidate it, then read the
            # mailbox once and claim exactly as an approved send does.
            try:
                await self.service.validate_send(c.principal, c.run, c.lease)
            except (ConflictError, AuthorizationError) as exc:
                return await self._abandon_consented_send(str(exc))
            approved = True
        elif draft.approval_id is not None:
            async with c.uow_factory() as uow:
                approval = await uow.approvals.get(draft.approval_id, c.principal)
            approved = approval.status is ApprovalStatus.APPROVED and approval.run_id == c.run.id
        if approved:
            # The owner is waiting on the proposal, so the mailbox is read once:
            # after Final Send, before the claim (email-experience.md:567-571).
            # The approval itself froze the exact value the identity check and
            # fresh read now validate.
            deferred = await self._verify_mailbox_before_send(draft, thread)
            if deferred is not None:
                return deferred
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            current = await self.service._draft(uow.email, c.principal, draft.id)
            source = await self.service._thread(uow.email, c.principal, draft.thread_id)
            if (
                current.revision != self.task.expected_revision
                or current.source_revision != source.revision
                or current.stale
                or current.status
                in {
                    EmailDraftStatus.SENT,
                    EmailDraftStatus.UNCERTAIN,
                    EmailDraftStatus.DISCARDED,
                }
            ):
                await uow.approvals.cancel_for_run(c.run.id)
                c.checkpoint.pending_tool_calls = []
                c.checkpoint.pending_approval_ids = []
                changed = True
            else:
                changed = False
                draft = current
                # The claim is taken in the same transaction as the freshness check,
                # so no import can reset the draft between validating and claiming.
                if approved:
                    try:
                        await self.service.validate_draft_attachments(uow, c.principal, draft)
                    except (ArtifactStorageError, AuthorizationError, ConflictError, NotFoundError):
                        await uow.approvals.cancel_for_run(c.run.id)
                        c.checkpoint.pending_tool_calls = []
                        c.checkpoint.pending_approval_ids = []
                        await save_value(
                            uow.email,
                            c.principal,
                            "draft",
                            str(draft.id),
                            draft.model_copy(
                                update={
                                    "status": EmailDraftStatus.FAILED,
                                    "send_claim_id": None,
                                    "send_undo_until": None,
                                    "approval_id": None,
                                }
                            ),
                            c.clock.now(),
                        )
                        return _finished(
                            "An attachment is unavailable. Nothing was sent; "
                            "the draft is preserved."
                        )
                    if draft.send_claim_id not in {None, self.task.id}:
                        raise ConflictError(
                            "the draft is already claimed by another send operation"
                        )
                    draft = draft.model_copy(
                        update={
                            "status": EmailDraftStatus.SENDING,
                            "send_claim_id": self.task.id,
                            "send_undo_until": None,
                        }
                    )
                    await save_value(
                        uow.email, c.principal, "draft", str(draft.id), draft, c.clock.now()
                    )
        if changed:
            reason = (
                "New mail arrived or the reply changed before it was sent, so nothing "
                "went out. Read the thread, then send again."
            )
            # The draft lock is released above; a consented draft returns to editing.
            if consent is not None:
                return await self._abandon_consented_send(reason)
            return _finished(reason)
        arguments = send_message_arguments(draft, thread.provider_thread_id)
        try:
            await self.call(
                draft.account_id,
                "send_attached_message" if draft.attachments else "send_message",
                arguments,
                operation="send",
            )
        except ApprovalRequiredError as exc:
            if consent is None:
                await self._draft_status(
                    EmailDraftStatus.AWAITING_APPROVAL, approval_id=exc.approval_id
                )
                raise
            # The owner already pressed Send: the consumer resolves this exact
            # approval once, and the press is checked again before dispatch.
            try:
                await self.service.approve_send(c.principal, c.run, c.lease, exc.approval_id)
                await self.service.validate_send(c.principal, c.run, c.lease)
            except (ConflictError, AuthorizationError) as refused:
                async with c.uow_factory() as uow:
                    await uow.approvals.cancel_for_run(c.run.id)
                c.checkpoint.pending_tool_calls = []
                c.checkpoint.pending_approval_ids = []
                return await self._abandon_consented_send(str(refused))
            # Dispatch sits outside that handler: once the message may have left,
            # a conflict in accounting must never make the draft editable again.
            with suppress(EmailToolError):
                await self.call(
                    draft.account_id,
                    "send_attached_message" if draft.attachments else "send_message",
                    arguments,
                    operation="send",
                )
        except EmailToolError:
            pass
        state = c.checkpoint.working_state.get("email_calls", {}).get("send")
        invocation = None if state is None else await self._invocation(state["call"]["call_id"])
        if invocation is None:
            await self._draft_status(EmailDraftStatus.FAILED)
            return _finished("The email was not sent; the draft is preserved.")
        return await self._finish_send(invocation)

    async def _verify_mailbox_before_send(
        self, draft: EmailDraft, thread: EmailThread
    ) -> RunOutcome | None:
        """Check the mailbox identity and import a complete fresh thread, or defer the send."""
        c = self.context
        try:
            profile = await self.call(draft.account_id, "get_profile", {})
            async with c.uow_factory() as uow:
                account = await read_value(
                    uow.email, c.principal, "account", draft.account_id, EmailAccount
                )
            if (
                account is None
                or account.email_address is None
                or account.email_address.casefold() != str(profile["email_address"]).casefold()
            ):
                raise EmailToolError("The mailbox identity cannot be verified.")
            observed, pending = await self.read_thread(
                draft.account_id, thread.provider_thread_id, fresh=True
            )
            while (
                observed is not None and pending and self.full_reads.get(draft.account_id, 0) < 10
            ):
                observed, pending = await self.read_thread(
                    draft.account_id,
                    thread.provider_thread_id,
                    fresh=True,
                    progress_override=observed,
                )
            if observed is None or pending or not observed.get("complete"):
                raise EmailToolError("A complete fresh conversation could not be retrieved.")
            await self.service.import_thread(
                c.principal, draft.account_id, observed, c.run.session_id, run=c.run, lease=c.lease
            )
        except EmailToolError:
            await self._draft_status(EmailDraftStatus.READY)
            return _finished(
                "Gmail could not be checked, so nothing was sent. Your reply is kept; try again."
            )
        return None

    async def _abandon_consented_send(self, reason: str) -> RunOutcome:
        """A press whose message or thread changed sends nothing; the draft returns to editing."""
        await self._draft_status(EmailDraftStatus.READY)
        return _finished(reason)

    async def _draft_status(
        self, status: EmailDraftStatus, *, approval_id: UUID | None = None
    ) -> None:
        """Record this run's outcome on its own draft revision; another run's draft is untouched."""
        c = self.context
        assert self.task.draft_id is not None
        async with c.uow_factory() as uow, uow.email.lock(c.principal):
            await self._write_fence(uow)
            draft = await self.service._draft(uow.email, c.principal, self.task.draft_id)
            if draft.run_id != c.run.id or draft.revision != self.task.expected_revision:
                return
            await save_value(
                uow.email,
                c.principal,
                "draft",
                str(draft.id),
                draft.model_copy(
                    update={
                        "status": status,
                        "approval_id": approval_id or draft.approval_id,
                        # Whatever settled the send, the undo window is over, and a
                        # draft back in editing keeps no claim from the attempt.
                        "send_undo_until": None,
                        "send_claim_id": (
                            draft.send_claim_id
                            if status
                            in {
                                EmailDraftStatus.SENDING,
                                EmailDraftStatus.SENT,
                                EmailDraftStatus.UNCERTAIN,
                            }
                            else None
                        ),
                        "updated_at": c.clock.now(),
                    }
                ),
                c.clock.now(),
            )

            if status is EmailDraftStatus.SENT:
                prior = await uow.email.get(c.principal, "draft_attachment_cleanup", str(draft.id))
                revision = 0 if prior is None else prior.revision
                await uow.email.put(
                    EmailRecord(
                        tenant_id=c.principal.tenant_id,
                        principal_id=c.principal.principal_id,
                        kind="draft_attachment_cleanup",
                        key=str(draft.id),
                        revision=revision + 1,
                        payload=prior.payload
                        if prior is not None
                        else {"draft_id": str(draft.id), "settled_at": c.clock.now().isoformat()},
                        created_at=c.clock.now() if prior is None else prior.created_at,
                        updated_at=c.clock.now(),
                    ),
                    expected_revision=revision,
                )

        if status is EmailDraftStatus.SENT:
            # Sending is already committed. Retention maintenance retries cleanup
            # independently, so a storage outage cannot change the send result.
            # The persisted cleanup record remains for retention maintenance.
            with suppress(Exception):
                await self.service.retry_draft_attachment_cleanup(c.principal, self.task.draft_id)

    async def _finish_send(self, invocation: ToolInvocation) -> RunOutcome:
        status = (
            EmailDraftStatus.SENT
            if invocation.status is ToolInvocationStatus.SUCCEEDED
            else EmailDraftStatus.UNCERTAIN
            if invocation.status in {ToolInvocationStatus.UNCERTAIN, ToolInvocationStatus.RUNNING}
            else EmailDraftStatus.FAILED
        )
        await self._draft_status(status)
        self.context.checkpoint.pending_tool_calls = []
        self.context.checkpoint.pending_approval_ids = []
        return _finished(
            "Email sent."
            if status is EmailDraftStatus.SENT
            else "The send outcome is uncertain. Check Gmail before trying another send."
            if status is EmailDraftStatus.UNCERTAIN
            else "The email was not sent; the draft is preserved."
        )
