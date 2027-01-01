"""The shared email experience application boundary.

HTTP and native clients read projections here. Only typed runtime tasks perform
remote work; email bodies never become fabricated owner messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from email.utils import getaddresses
from typing import Any, Literal, cast
from uuid import UUID, uuid5

from agent_core.application.authorization import require_scope
from agent_core.application.email_draft_files import EmailDraftFiles
from agent_core.application.email_junk import admit_pilot
from agent_core.application.email_reader import reading_body
from agent_core.application.email_subscriptions import EmailSubscriptions, SubscriptionRequest
from agent_core.application.errors import EmailFeedbackTargetError
from agent_core.application.session_service import bootstrap_session
from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.approvals import ApprovalStatus
from agent_core.domain.argument_views import approval_argument_view
from agent_core.domain.canonical import canonical_json, canonical_value
from agent_core.domain.context import TaskState, WorkingState
from agent_core.domain.email import (
    EMAIL_ARRIVAL_DAILY_CAP,
    EMAIL_ARRIVAL_MAX_FAILURES_COUNTED,
    EMAIL_ARRIVAL_MAX_WAIT_SECONDS,
    EMAIL_EMPTY_CHECK_RETENTION_DAYS,
    EMAIL_HISTORY_DAYS,
    EMAIL_LEARNING_SHARE,
    EMAIL_POLICY_VERSION,
    EMAIL_QUEUE_ALLOWANCE_SECONDS,
    EMAIL_SLICE_RESERVATION,
    TRIAGE_BUDGET_HELD_REASON,
    TRIAGE_QUEUED_REASON,
    EmailAccount,
    EmailArchiveConsent,
    EmailArchiveOperation,
    EmailArrival,
    EmailAttachment,
    EmailAttachmentSelection,
    EmailBudgetLimits,
    EmailDraft,
    EmailDraftEdit,
    EmailDraftStatus,
    EmailFeedback,
    EmailImportBudget,
    EmailLearningState,
    EmailMessage,
    EmailOperation,
    EmailRecord,
    EmailSendConsent,
    EmailTask,
    EmailThread,
    EmailTriageMode,
    EmailValue,
    addresses,
    apply_feedback,
    archive_result_matches,
    assessment_priority,
    body_cutoff,
    draft_expired,
    expedite_thread,
    feedback_matches,
    own_reply_floor,
    pending_review_status,
    retained_thread,
    send_arguments_digest,
    send_gesture,
    send_message_arguments,
)
from agent_core.domain.email_drafting import (
    DRAFT_ATTACHMENT_BYTES,
    DraftAttachment,
    draft_transport_fits,
)
from agent_core.domain.email_junk import JunkAuthorization, JunkPilotUnavailableError
from agent_core.domain.errors import (
    AuthorizationError,
    BudgetExceededError,
    ConflictError,
    NotFoundError,
)
from agent_core.domain.events import NewEvent
from agent_core.domain.memory import (
    BeliefType,
    MemoryAuthority,
    MemoryStatus,
    RecallQuery,
    Sensitivity,
)
from agent_core.domain.persistence import WorkerLease
from agent_core.domain.policies import TrustLevel
from agent_core.domain.runs import TERMINAL_RUN_STATUSES, Run, RunStatus
from agent_core.domain.sessions import Session, SessionStatus
from agent_core.domain.skills import SessionSkillCatalog
from agent_core.domain.tools import ToolInvocationStatus
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.email import EmailStore
from agent_core.ports.persistence import CheckpointSeeder, RepositoryUnitOfWork, UnitOfWorkFactory
from agent_core.ports.skills import SkillCatalog

logger = logging.getLogger(__name__)

# Conversations one owner gesture marks per store read.
EMAIL_PLACEMENT_BATCH = 100

# Inbox omits conversations ranked below this; Needs you still lists them (ADR-0329).
INBOX_RELEVANCE_FLOOR = 0.1
# Other threads one piece of person or topic feedback lengthens memories in at
# once, newest first (ADR-0340). The rest follow at their own next assessment.
FEEDBACK_FOLLOW_THREADS = 250
# The judgments that say what a thread's memories are worth (ADR-0340). Only
# these, given or undone, re-rate memories; a judgment about replies does not.
IMPORTANCE_JUDGMENTS = frozenset({"important", "less_important"})


async def records(store: EmailStore, principal: Principal, kind: str) -> AsyncIterator[EmailRecord]:
    after: str | None = None
    while page := await store.list(principal, kind, after=after):
        for row in page:
            yield row
        after = page[-1].key


async def thread_summaries(store: EmailStore, principal: Principal) -> AsyncIterator[EmailThread]:
    """Yield message-free conversations for listing; never save one back."""
    after: str | None = None
    while page := await store.list_thread_summaries(principal, after=after):
        for row in page:
            yield EmailThread.model_validate(row.payload)
        after = page[-1].key


class ThreadSummaryCache:
    """Validated message-free conversations, re-read only where a mark changed (ADR-0318).

    Every list scanned and validated the whole mailbox. Marks are compared on
    every read, so a list is exactly as current as that scan; what is kept is
    the same per-owner projection, never message content.
    """

    owners = 4

    def __init__(self) -> None:
        self._kept: dict[tuple[str, str], dict[str, tuple[str, EmailThread, str]]] = {}
        self._reading: dict[tuple[str, str], asyncio.Lock] = {}

    async def read(self, store: EmailStore, principal: Principal) -> list[EmailThread]:
        """Current conversations in key order; never mutate or save one back."""
        return [thread for thread, _ in await self.read_versioned(store, principal)]

    async def read_versioned(
        self, store: EmailStore, principal: Principal
    ) -> list[tuple[EmailThread, str]]:
        """Pair each summary with a reusable content digest, excluding access timestamps."""
        owner = (principal.tenant_id, principal.principal_id)
        async with self._reading.setdefault(owner, asyncio.Lock()):
            kept = self._kept.get(owner, {})
            marks: dict[str, str] = {}
            after: str | None = None
            while page := await store.list_thread_marks(principal, after=after):
                marks.update(page)
                after = page[-1][0]
            current = {
                key: kept[key] for key, mark in marks.items() if kept.get(key, ("",))[0] == mark
            }
            stale = [key for key in marks if key not in current]
            for start in range(0, len(stale), 1000):
                for row in await store.get_thread_summaries(principal, stale[start : start + 1000]):
                    thread = EmailThread.model_validate(row.payload)
                    current[row.key] = (marks[row.key], thread, summary_digest(thread))
            self._kept.pop(owner, None)
            self._kept[owner] = current
            while len(self._kept) > self.owners:
                del self._kept[next(iter(self._kept))]
            return [(current[key][1], current[key][2]) for key in marks if key in current]

    async def forget(self, principal: Principal, keys: Sequence[str]) -> None:
        """Drop erased threads, after any list of this owner already in flight."""
        owner = (principal.tenant_id, principal.principal_id)
        async with self._reading.setdefault(owner, asyncio.Lock()):
            kept = self._kept.get(owner, {})
            for key in keys:
                kept.pop(key, None)


async def task_records(
    store: EmailStore,
    principal: Principal,
    *,
    created_since: datetime | None = None,
    send_draft: EmailDraft | None = None,
) -> AsyncIterator[EmailRecord]:
    """Read the send draft's linked task, or unsettled tasks and the accounting window."""
    if send_draft is not None:
        # Admission writes the task and draft.run_id together under the email lock.
        if send_draft.run_id is not None:
            row = await store.get(principal, "task", str(send_draft.run_id))
            if row is not None and row.payload.get("settled_cost") is None:
                yield row
        return
    after: str | None = None
    while page := await store.list_tasks(principal, created_since=created_since, after=after):
        for row in page:
            yield row
        after = page[-1].key


async def read_value[Value: EmailValue](
    store: EmailStore, principal: Principal, kind: str, key: str, model: type[Value]
) -> Value | None:
    row = await store.get(principal, kind, key)
    return None if row is None else model.model_validate(row.payload)


async def save_value(
    store: EmailStore,
    principal: Principal,
    kind: str,
    key: str,
    value: EmailValue,
    now: datetime,
) -> EmailRecord:
    """Caller holds the principal lock for read-modify-write sequences."""
    previous = await store.get(principal, kind, key)
    revision = 0 if previous is None else previous.revision
    return await store.put(
        EmailRecord(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            kind=kind,
            key=key,
            revision=revision + 1,
            payload=value.model_dump(mode="json"),
            created_at=now if previous is None else previous.created_at,
            updated_at=now,
        ),
        expected_revision=revision,
    )


@dataclass
class PreparedSession:
    """A thread session's catalog, opened before the owner lock was taken."""

    session_id: UUID
    catalog: SessionSkillCatalog
    claimed: bool = False


def archive_gesture(
    task_id: UUID, thread_id: UUID | None, consent: EmailArchiveConsent
) -> dict[str, object]:
    """The authenticated gesture event; a plain archive's payload predates spam (ADR-0165)."""
    payload: dict[str, object] = {
        "task_id": str(task_id),
        "thread_id": str(thread_id),
        "archived": consent.archived,
        "consent_digest": consent.digest,
    }
    if consent.spam:
        payload["spam"] = True
    return payload


def thread_summary(thread: EmailThread) -> dict[str, object]:
    return thread.model_dump(
        mode="json",
        exclude={
            "messages",
            "provider_thread_id",
            "source_fingerprint",
            "last_accessed_at",
            "own_reply_floor",
            "arrival",
        },
    )


def summary_digest(thread: EmailThread) -> str:
    """Hash the complete public row only when its source or effective feedback changes."""
    return hashlib.sha256(
        json.dumps(thread_summary(thread), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def draft_body_fingerprint(body: str) -> str:
    """Ignore transport-only whitespace while retaining substantive draft lineage."""
    normalized = "\n".join(
        line.rstrip() for line in body.replace("\r\n", "\n").splitlines()
    ).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()


def expired_body(record: EmailRecord, cutoff: datetime) -> EmailThread | EmailDraft | None:
    """Return a replacement only when this stored body needs retention cleanup."""
    if record.kind == "thread":
        thread = EmailThread.model_validate(record.payload)
        retained = retained_thread(thread, cutoff)
        return None if retained is thread else retained
    draft = EmailDraft.model_validate(record.payload)
    return (
        draft.model_copy(update={"body": "", "attachments": []})
        if (draft.body or draft.attachments) and draft_expired(draft, cutoff)
        else None
    )


def _retention_deferred(code: str, kind: str, error: Exception) -> None:
    """Name a record a retention pass put off; its error can quote mail, so only the class."""
    logger.warning(code, extra={"record_kind": kind, "error_class": type(error).__name__})


class EmailExperienceService:
    """Coordinate owner-scoped mail projections, governed tasks, and feedback."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        ids: IdFactory,
        account_ids: tuple[str, ...],
        budget_limits: EmailBudgetLimits,
        agent: AgentSpec,
        dispatch: Callable[[UUID], Awaitable[None]],
        seed_checkpoint: CheckpointSeeder,
        catalogs: SkillCatalog | None = None,
        activate_session: Callable[[UUID], Awaitable[None]] | None = None,
        close_session: Callable[[UUID], Awaitable[None]] | None = None,
        release_session_transports: Callable[[UUID], Awaitable[None]] | None = None,
        forget_source: Callable[[Principal, str, str, frozenset[str]], Awaitable[None]]
        | None = None,
        rerate_memories: Callable[[Principal, str, str], Awaitable[None]] | None = None,
        lengthen_memories: Callable[[Principal, Sequence[tuple[str, str]]], Awaitable[None]]
        | None = None,
        cleanup_artifacts: Callable[[], Awaitable[None]] | None = None,
        cancel_parked_run: Callable[[RepositoryUnitOfWork, Run, str], Awaitable[Run]] | None = None,
        resolve_archive_approval: Callable[[Principal, UUID, WorkerLease | None], Awaitable[None]]
        | None = None,
        resolve_send_approval: Callable[[Principal, UUID, WorkerLease | None], Awaitable[None]]
        | None = None,
        triage_mode: EmailTriageMode = EmailTriageMode.OFF,
        send_undo_seconds: int = 10,
        owner_timezone: str | None = None,
        archive_self_approval_enabled: bool = True,
        current_archive_principal: Callable[[], Principal] | None = None,
        unsubscribe_enabled: bool = False,
        unsubscribe_grace_days: int = 10,
        read_image: Callable[[str], Awaitable[bytes]] | None = None,
        draft_files: EmailDraftFiles | None = None,
    ) -> None:
        """Wire ordinary run policy, account bindings, and finite email allowances."""
        self.draft_files = draft_files
        self.read_image = read_image
        self._image_slots = asyncio.Semaphore(4)
        self._summaries = ThreadSummaryCache()
        self.uow_factory = uow_factory
        self.clock = clock
        self.ids = ids
        self.account_ids = account_ids
        self.budget_limits = budget_limits
        self.triage_mode = triage_mode
        self.agent = agent
        self.dispatch = dispatch
        self.seed_checkpoint = seed_checkpoint
        self.catalogs = catalogs
        self.activate_session = activate_session
        self.close_session = close_session
        self.release_session_transports = release_session_transports or close_session
        self.forget_source = forget_source
        self.rerate_memories = rerate_memories
        self.lengthen_memories = lengthen_memories
        self.cleanup_artifacts = cleanup_artifacts
        self.cancel_parked_run = cancel_parked_run
        self.resolve_archive_approval = resolve_archive_approval
        self.resolve_send_approval = resolve_send_approval
        self.send_undo_seconds = send_undo_seconds
        self.owner_timezone = owner_timezone
        self.archive_self_approval_enabled = archive_self_approval_enabled
        self.current_archive_principal = current_archive_principal
        self._arrival_refused_at: datetime | None = None
        self.account_servers = {
            account_id: {
                mode: f"gmail_{mode}" if index == 0 else f"gmail_{account_id}_{mode}"
                for mode in ("read", "write", "send")
            }
            for index, account_id in enumerate(account_ids)
        }
        self.subscriptions = EmailSubscriptions(
            self, enabled=unsubscribe_enabled, grace=timedelta(days=unsubscribe_grace_days)
        )

    async def accounts(self, principal: Principal) -> dict[str, object]:
        require_scope(principal, "email.read")
        items: list[dict[str, object]] = []
        async with self.uow_factory() as uow:
            for account_id in self.account_ids:
                if f"mcp.{self.account_servers[account_id]['read']}.use" not in principal.scopes:
                    continue
                account = await read_value(
                    uow.email, principal, "account", account_id, EmailAccount
                )
                if account is None:
                    account = EmailAccount(
                        id=account_id, label=account_id.replace("_", " ").title()
                    )
                items.append(
                    {
                        **account.model_dump(mode="json", exclude={"triage_budget_held"}),
                        "read_server_id": self.account_servers[account_id]["read"],
                        "send_server_id": self.account_servers[account_id]["send"],
                        "write_server_id": self.account_servers[account_id].get("write"),
                        "archive_supported": self._archive_supported(principal, account_id),
                        "unsubscribe_supported": self.subscriptions.supported(
                            principal, account_id
                        ),
                        "spam_supported": self.subscriptions.enabled
                        and self._archive_supported(principal, account_id),
                    }
                )
        return {"items": items, "next_cursor": None}

    async def _feedback(self, store: EmailStore, principal: Principal) -> list[EmailFeedback]:
        return [
            EmailFeedback.model_validate(row.payload)
            async for row in records(store, principal, "feedback")
        ]

    async def thread_record(
        self, store: EmailStore, principal: Principal, thread_id: UUID
    ) -> EmailThread:
        """Read an account-authorized thread through the caller's unit of work."""
        return await self._thread(store, principal, thread_id)

    def _waiting_as_shown(self, thread: EmailThread, account: EmailAccount | None) -> EmailThread:
        """Present a waiting arrival: its current wait, or nothing of triage once it is off.

        Turning triage off stops expedited treatment at once, so a read no
        longer shows a stored nomination or the wait it explained. The stored
        conversation is untouched and is assessed as ordinary mail.
        """
        if self.triage_mode != EmailTriageMode.OFF:
            return pending_review_status(thread, account)
        arrival = thread.arrival
        if arrival is None or not arrival.expedited or arrival.assessed_at is not None:
            return thread
        return thread.model_copy(
            update={
                "arrival": arrival.model_copy(update={"expedited": False}),
                "reason": EmailThread.model_fields["reason"].default
                if thread.reason in {TRIAGE_BUDGET_HELD_REASON, TRIAGE_QUEUED_REASON}
                else thread.reason,
            }
        )

    async def _thread(
        self, store: EmailStore, principal: Principal, thread_id: UUID
    ) -> EmailThread:
        """Read one authorized conversation; bodies past the window are withheld."""
        return (await self._thread_with_record(store, principal, thread_id))[1]

    async def _thread_with_record(
        self, store: EmailStore, principal: Principal, thread_id: UUID
    ) -> tuple[EmailRecord, EmailThread]:
        """Keep the locked record revision for access bookkeeping without rereading bodies."""
        record = await store.get(principal, "thread", str(thread_id))
        if record is None:
            raise NotFoundError("email thread not found")
        thread = EmailThread.model_validate(record.payload)
        self._authorize_account(principal, thread.account_id)
        # Maintenance may not have swept yet; its delay cannot expose an expired body.
        return record, retained_thread(thread, body_cutoff(self.clock.now()))

    def _authorize_account(self, principal: Principal, account_id: str) -> None:
        if account_id not in self.account_servers:
            raise NotFoundError("email account is not available")
        require_scope(principal, f"mcp.{self.account_servers[account_id]['read']}.use")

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
    ) -> dict[str, object]:
        """List scoped email summaries after archive reconciliation, expiry, and owner feedback."""
        require_scope(principal, "email.read")
        if not 1 <= limit <= 100 or (cursor is not None and not cursor.isdecimal()):
            raise ValueError("email page is malformed")
        async with self.uow_factory() as uow:
            feedback = await self._feedback(uow.email, principal)
            pending_accounts: dict[str, EmailAccount | None] = {}
            threads = []
            for stored, digest in await self._summaries.read_versioned(uow.email, principal):
                if (
                    stored.account_id not in self.account_servers
                    or f"mcp.{self.account_servers[stored.account_id]['read']}.use"
                    not in principal.scopes
                ):
                    continue
                if (
                    stored.arrival
                    and stored.arrival.expedited
                    and stored.arrival.assessed_at is None
                    and stored.account_id not in pending_accounts
                ):
                    pending_accounts[stored.account_id] = await read_value(
                        uow.email, principal, "account", stored.account_id, EmailAccount
                    )
                threads.append((stored, digest))
        eligible: list[EmailThread] = []
        digests: dict[UUID, str] = {}
        counts = {"priority": 0, "inbox": 0, "needs_you": 0, "handled": 0, "suspected_spam": 0}
        for stored, digest in threads:
            thread = stored
            if (
                thread.archive_operation is not None
                and thread.archive_operation.status == "pending"
            ):
                async with self.uow_factory() as uow, uow.email.lock(principal):
                    # Re-read after acquiring the mutation lock; the scan is only a snapshot.
                    current = await read_value(
                        uow.email, principal, "thread", str(thread.id), EmailThread
                    )
                    if current is None:
                        continue
                    thread = await self._reconcile_archive_in(uow, principal, current)
            thread = self._waiting_as_shown(thread, pending_accounts.get(thread.account_id))
            thread = apply_feedback(thread, feedback, now=self.clock.now())
            if (
                thread.account_id not in self.account_servers
                or f"mcp.{self.account_servers[thread.account_id]['read']}.use"
                not in principal.scopes
            ):
                continue
            priority = thread.in_important()
            provisional = (
                thread.arrival is not None
                and thread.arrival.expedited
                and thread.arrival.assessed_at is None
                and not thread.in_spam
                and thread.dismissed_revision != thread.revision
                and not any(
                    f.judgment == "less_important" and feedback_matches(f, thread) for f in feedback
                )
            )
            if account_id is not None and account_id != thread.account_id:
                continue
            if (
                text
                and text.casefold()
                not in (
                    thread.subject + " " + " ".join(thread.senders) + " " + thread.summary
                ).casefold()
            ):
                continue
            handled = thread.dismissed_revision == thread.revision
            collections = {
                "priority": priority,
                "suspected_spam": thread.in_inbox
                and thread.suspected_spam
                and not thread.spam_cleared
                and not thread.in_spam,
                "inbox": thread.in_inbox
                and (thread.priority >= INBOX_RELEVANCE_FLOOR or provisional),
                "needs_you": thread.in_inbox and thread.needs_reply and not handled,
                "handled": thread.in_inbox and handled,
            }
            for collection, matches in collections.items():
                counts[collection] += int(matches)
            if (view == "priority" and not priority) or (view == "other" and priority):
                continue
            if view in collections and not collections[view]:
                continue
            eligible.append(thread)
            digests[thread.id] = digest if thread is stored else summary_digest(thread)
        if view in {"priority", "other", "all"}:
            # The rank selects Important, Other mail and search results (ADR-0234).
            eligible.sort(
                key=lambda item: (-item.priority, -item.updated_at.timestamp(), str(item.id))
            )
        else:
            # Inbox and its collections page by latest activity, so a page is
            # never Important's top-ranked conversations again (ADR-0326).
            eligible.sort(
                key=lambda item: (-item.updated_at.timestamp(), -item.priority, str(item.id))
            )
        start = int(cursor or "0")
        page = eligible[start : start + limit]
        return {
            "snapshot_version": hashlib.sha256(
                json.dumps(
                    [
                        "email-list@1",
                        principal.tenant_id,
                        principal.principal_id,
                        sorted(principal.scopes),
                        view,
                        account_id,
                        text,
                        counts,
                        [digests[thread.id] for thread in eligible],
                    ],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest(),
            "items": [thread_summary(thread) for thread in page],
            "next_cursor": str(start + limit) if start + limit < len(eligible) else None,
            "collection_counts": counts,
            "total_count": len(eligible),
        }

    async def image(
        self, principal: Principal, thread_id: UUID, message_id: str, index: int
    ) -> bytes:
        """Load only an image referenced by this owner's still-retained message."""
        require_scope(principal, "email.read")
        async with self.uow_factory() as uow:
            thread = await self._thread(uow.email, principal, thread_id)
            message = next((item for item in thread.messages if item.id == message_id), None)
            urls: list[str] = []
            if message is not None:
                reading_body(message.reader_html, image_urls=urls)
            if index < 0 or index >= len(urls) or self.read_image is None:
                raise ValueError("This image is unavailable. Refresh the email and try again.")
            url = urls[index]
            assert message is not None
            source = message.reader_html
        async with self._image_slots:
            async with self.uow_factory() as uow:
                current = await self._thread(uow.email, principal, thread_id)
                if not any(
                    item.id == message_id and item.reader_html == source
                    for item in current.messages
                ):
                    raise ValueError("The email source changed while the image was loading.")
            content = await self.read_image(url)
        async with self.uow_factory() as uow:
            current = await self._thread(uow.email, principal, thread_id)
            if not any(
                item.id == message_id and item.reader_html == source for item in current.messages
            ):
                raise ValueError("The email source changed while the image was loading.")
        return content

    async def thread(self, principal: Principal, thread_id: UUID) -> dict[str, object]:
        """Read a scoped thread with its current attention state and draft projection."""
        require_scope(principal, "email.read")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            record, original = await self._thread_with_record(uow.email, principal, thread_id)
            reconciled = await self._reconcile_archive_in(uow, principal, original)
            now = self.clock.now()
            thread = reconciled.model_copy(update={"last_accessed_at": now})
            if reconciled is original:
                await uow.email.put(
                    record.model_copy(
                        update={
                            "revision": record.revision + 1,
                            "payload": thread.model_dump(mode="json"),
                            "updated_at": now,
                        }
                    ),
                    expected_revision=record.revision,
                )
            else:
                # Archive recovery may have written a newer durable revision.
                await save_value(uow.email, principal, "thread", str(thread.id), thread, now)
            if thread.arrival and thread.arrival.expedited and thread.arrival.assessed_at is None:
                account = await read_value(
                    uow.email, principal, "account", thread.account_id, EmailAccount
                )
                thread = self._waiting_as_shown(thread, account)
            selected = apply_feedback(
                thread, await self._feedback(uow.email, principal), now=self.clock.now()
            )
            result = selected.model_dump(mode="json", exclude={"own_reply_floor", "arrival"})
            draft = (
                None
                if thread.draft_id is None
                else await self._retained_draft(uow.email, principal, thread.draft_id)
            )
            result["draft"] = None if draft is None else draft.model_dump(mode="json")
            result["preparation_stage"] = None
            if thread.session_id is not None:
                active_run = await uow.runs.active_for_session(thread.session_id, principal)
                task = (
                    None
                    if active_run is None
                    else await read_value(
                        uow.email, principal, "task", str(active_run.id), EmailTask
                    )
                )
                if task is not None and task.kind == "draft" and task.thread_id == thread.id:
                    result["preparation_stage"] = task.stage

            result["subscription"] = await self.subscriptions.thread_block(
                uow.email, principal, thread
            )
            return result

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
    ) -> dict[str, object]:
        """Persist replay-safe owner feedback for one supported thread, person, or topic."""
        require_scope(principal, "email.write")
        now = self.clock.now()
        encoded = json.dumps(
            [str(thread_id), target, judgment, explanation, target_value, expected_revision]
        )
        request_digest = hashlib.sha256(encoded.encode()).hexdigest()
        async with self.uow_factory() as uow, uow.email.lock(principal):
            thread = await self._thread(uow.email, principal, thread_id)
            key = (
                None
                if idempotency_key is None
                else hashlib.sha256(idempotency_key.encode()).hexdigest()
            )
            replay = None if key is None else await uow.email.get(principal, "feedback_replay", key)
            if replay is not None and replay.payload.get("request_digest") != request_digest:
                raise ConflictError("idempotency key was used for different feedback")
            item: EmailFeedback | None
            if replay is not None:
                feedback_id = str(replay.payload["feedback_id"])
                item = await read_value(
                    uow.email, principal, "feedback", feedback_id, EmailFeedback
                )
            else:
                item = await self._save_feedback(
                    uow.email,
                    principal,
                    thread,
                    target=target,
                    judgment=judgment,
                    explanation=explanation,
                    target_value=target_value,
                    expected_revision=expected_revision,
                    replay=None if key is None else (key, request_digest),
                    now=now,
                )
                feedback_id = str(item.id)
            if item and item.undone_at is None and item.judgment == "important":
                await self._record_feedback_placements(uow, principal, thread, item)
            result: dict[str, object] = {
                "feedback_id": feedback_id,
                "thread": thread_summary(
                    apply_feedback(
                        thread, await self._feedback(uow.email, principal), now=self.clock.now()
                    )
                ),
            }
        # A replayed request re-rates too: the first one may have ended after its
        # feedback committed and before the memories followed.
        await self._memories_follow(principal, thread, item, judgment)
        return result

    async def _record_feedback_placements(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        thread: EmailThread,
        item: EmailFeedback,
    ) -> None:
        """Record new collection memberships in the transaction applying the owner's judgment."""
        feedback = await self._feedback(uow.email, principal)
        candidates = [thread]
        if item.target != "thread":
            candidates = [
                candidate
                async for candidate in thread_summaries(uow.email, principal)
                if candidate.arrival
                and candidate.arrival.important_at is None
                and candidate.account_id in self.account_servers
                and f"mcp.{self.account_servers[candidate.account_id]['read']}.use"
                in principal.scopes
                and feedback_matches(item, candidate)
                and apply_feedback(candidate, feedback, now=self.clock.now()).in_important()
            ]
        placed = [
            str(candidate.id)
            for candidate in candidates
            if candidate.arrival
            and not candidate.arrival.important_at
            and candidate.source_session_ids
        ]
        cutoff = body_cutoff(self.clock.now())
        for start in range(0, len(placed), EMAIL_PLACEMENT_BATCH):
            # One read per batch serves each whole conversation and the revision
            # its save needs; the account scope was checked while selecting.
            for row in await uow.email.get_threads(
                principal, placed[start : start + EMAIL_PLACEMENT_BATCH]
            ):
                current = retained_thread(EmailThread.model_validate(row.payload), cutoff)
                marked = await self._mark_important(
                    uow,
                    current,
                    feedback,
                    current.source_session_ids[-1],
                    None,
                    None,
                    "owner_feedback",
                )
                if marked is not current:
                    await uow.email.put(
                        row.model_copy(
                            update={
                                "revision": row.revision + 1,
                                "payload": marked.model_dump(mode="json"),
                                "updated_at": self.clock.now(),
                            }
                        ),
                        expected_revision=row.revision,
                    )

    async def _save_feedback(
        self,
        store: EmailStore,
        principal: Principal,
        thread: EmailThread,
        *,
        target: Literal["thread", "person", "topic"],
        judgment: Literal["important", "less_important", "needs_reply", "no_reply_needed"],
        explanation: str | None,
        target_value: str | None,
        expected_revision: int | None,
        replay: tuple[str, str] | None,
        now: datetime,
    ) -> EmailFeedback:
        """Write one feedback record and its replay receipt; returns the record."""
        if expected_revision is not None and thread.revision != expected_revision:
            raise ConflictError("email thread changed")
        values = (
            [str(thread.id)]
            if target == "thread"
            else addresses(thread.senders)
            if target == "person"
            else thread.topics
        )
        if target_value is not None:
            target_value = addresses([target_value])[0] if target == "person" else target_value
            if target_value not in values:
                raise EmailFeedbackTargetError("feedback target is not supported by this thread")
            values = [target_value]
        if len(values) != 1:
            raise EmailFeedbackTargetError("choose the specific person or topic for this feedback")
        item = EmailFeedback(
            id=self.ids.new_id(),
            thread_id=thread.id,
            target=target,
            judgment=judgment,
            target_values=values,
            explanation=explanation,
            created_at=now,
        )
        await save_value(store, principal, "feedback", str(item.id), item, now)
        await self._bump_profile(store, principal)
        if replay is not None:
            key, request_digest = replay
            await store.put(
                EmailRecord(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    kind="feedback_replay",
                    key=key,
                    revision=1,
                    payload={"feedback_id": str(item.id), "request_digest": request_digest},
                    created_at=now,
                    updated_at=now,
                ),
                expected_revision=0,
            )
        return item

    async def _memories_follow(
        self,
        principal: Principal,
        thread: EmailThread,
        feedback: EmailFeedback | None,
        judgment: str,
    ) -> None:
        """Let email memories follow the owner's importance judgment at once (ADR-0340).

        Only Important and Less important, given or undone, say what a
        thread's memories are worth. A judgment about replies says nothing of
        that and re-rates nothing: it must not carry out, as if it were the
        owner's word on importance, whatever else is waiting for the thread,
        such as an assessment saved while learning is paused.

        The feedback is already committed. A refused re-rating never fails it:
        a retry of the request, a repeated undo, or the next assessment of the
        thread re-rates again.

        The thread the feedback was given on is re-rated in full. Importance
        feedback on a person or a topic also rates every other thread it
        matches, and their memories gain at once what it gives them: a longer
        retention, or first-class standing. That pass never shortens and never
        demotes; what the feedback takes away there waits for each thread's
        next assessment or the owner's command. The feedback's own thread is
        then re-rated once more: a memory the pass put back takes its standing
        from the message that formed it, which may sit in this thread and was
        read before the memory came back.
        """
        if self.rerate_memories is None or judgment not in IMPORTANCE_JUDGMENTS:
            return
        with suppress(ConflictError, NotFoundError):
            await self.rerate_memories(principal, thread.account_id, thread.provider_thread_id)
        if self.lengthen_memories is None or feedback is None or feedback.target == "thread":
            return
        try:
            async with self.uow_factory() as uow:
                summaries = await self._summaries.read(uow.email, principal)
            # An undone record matches nothing; the threads it rated are the ones to visit.
            given = feedback.model_copy(update={"undone_at": None})
            others = sorted(
                (
                    stored
                    for stored in summaries
                    if stored.id != thread.id and feedback_matches(given, stored)
                ),
                key=lambda stored: stored.updated_at,
                reverse=True,
            )[:FEEDBACK_FOLLOW_THREADS]
            if others:
                try:
                    await self.lengthen_memories(
                        principal,
                        [(stored.account_id, stored.provider_thread_id) for stored in others],
                    )
                finally:
                    # The pass commits page by page, so a failure part of the way
                    # leaves the earlier pages' restorations in place. They still
                    # take their standing from this thread's messages.
                    await self.rerate_memories(
                        principal, thread.account_id, thread.provider_thread_id
                    )
        except Exception:
            # The pass is a courtesy to an already committed judgment; a retry,
            # each thread's next assessment or the owner's command makes it up.
            logger.warning("email_memory_follow_deferred")

    async def undo_feedback(self, principal: Principal, feedback_id: UUID) -> dict[str, object]:
        """Undo one feedback record and rebuild the thread projection from surviving evidence."""
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            item = await read_value(
                uow.email, principal, "feedback", str(feedback_id), EmailFeedback
            )
            if item is None:
                raise NotFoundError("email feedback not found")
            if item.undone_at is None:
                await save_value(
                    uow.email,
                    principal,
                    "feedback",
                    str(item.id),
                    item.model_copy(update={"undone_at": self.clock.now()}),
                    self.clock.now(),
                )
                await self._bump_profile(uow.email, principal)
            thread = await self._thread(uow.email, principal, item.thread_id)
            if item.judgment == "less_important":
                await self._record_feedback_placements(
                    uow, principal, thread, item.model_copy(update={"undone_at": None})
                )
            summary = thread_summary(
                apply_feedback(
                    thread, await self._feedback(uow.email, principal), now=self.clock.now()
                )
            )
        # A repeated undo writes nothing and re-rates again: the first one may have
        # ended after it committed and before the memories followed.
        await self._memories_follow(principal, thread, item, item.judgment)
        return summary

    async def _draft(self, store: EmailStore, principal: Principal, draft_id: UUID) -> EmailDraft:
        """Read one authorized draft; a settled body past the window is withheld."""
        draft = await read_value(store, principal, "draft", str(draft_id), EmailDraft)
        if draft is None:
            raise NotFoundError("email draft not found")
        self._authorize_account(principal, draft.account_id)
        if (draft.body or draft.attachments) and draft_expired(
            draft, body_cutoff(self.clock.now())
        ):
            return draft.model_copy(update={"body": "", "attachments": []})
        return draft

    async def draft(self, principal: Principal, draft_id: UUID) -> EmailDraft:
        require_scope(principal, "email.read")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            draft = await self._retained_draft(uow.email, principal, draft_id)
            if draft is None:
                raise NotFoundError("email draft not found")
            return draft

    async def validate_draft_attachments(
        self, uow: RepositoryUnitOfWork, principal: Principal, draft: EmailDraft
    ) -> None:
        """Verify retained bytes before consent and before taking a dispatch claim."""
        if not draft.attachments:
            return
        if not draft_transport_fits(draft.body, (item.size_bytes for item in draft.attachments)):
            raise ConflictError("The attachments exceed the encoded email size limit.")
        if self.draft_files is None:
            raise ConflictError("Reply attachments are unavailable.")
        for row in await self.draft_files.validate(uow, principal, draft):
            await self.draft_files.read(row)

    async def settle_draft_attachments(
        self, uow: RepositoryUnitOfWork, principal: Principal, draft: EmailDraft
    ) -> None:
        """Settled files expire after thirty days without extending prior erasure."""
        settled_at = (
            draft.updated_at
            if draft.status in {EmailDraftStatus.SENT, EmailDraftStatus.DISCARDED}
            else self.clock.now()
        )
        deadline = settled_at + timedelta(days=30)
        files = {item.artifact_id: item for item in draft.attachments}
        async for record in records(uow.email, principal, "draft_revision"):
            if str(record.payload.get("id")) == str(draft.id):
                version = EmailDraft.model_validate(record.payload)
                files.update({item.artifact_id: item for item in version.attachments})
        for item in files.values():
            try:
                row = await uow.artifacts.get(item.artifact_id, principal)
            except NotFoundError:
                continue
            await uow.artifacts.expire(
                item.artifact_id,
                principal,
                min(deadline, row.expires_at) if row.expires_at else deadline,
            )

    async def retry_draft_attachment_cleanup(self, principal: Principal, draft_id: UUID) -> None:
        """Retry retention independently of a durably recorded send result."""
        async with self.uow_factory() as uow, uow.email.lock(principal):
            pending = await uow.email.get(principal, "draft_attachment_cleanup", str(draft_id))
            if pending is None:
                return
            draft = await read_value(uow.email, principal, "draft", str(draft_id), EmailDraft)
            if draft is not None:
                settled = draft.model_copy(
                    update={
                        "updated_at": datetime.fromisoformat(str(pending.payload["settled_at"]))
                    }
                )
                await self.settle_draft_attachments(uow, principal, settled)
            await uow.email.delete(
                principal,
                "draft_attachment_cleanup",
                str(draft_id),
                expected_revision=pending.revision,
            )

    async def _retained_draft(
        self, store: EmailStore, principal: Principal, draft_id: UUID
    ) -> EmailDraft | None:
        """Apply retention to one authorized draft without visiting other mail."""
        draft = await read_value(store, principal, "draft", str(draft_id), EmailDraft)
        if draft is None:
            return None
        self._authorize_account(principal, draft.account_id)
        if (draft.body or draft.attachments) and draft_expired(
            draft, body_cutoff(self.clock.now())
        ):
            draft = draft.model_copy(update={"body": "", "attachments": []})
            await save_value(store, principal, "draft", str(draft.id), draft, self.clock.now())
        return draft

    async def _archive_draft(
        self, store: EmailStore, principal: Principal, draft: EmailDraft, *, conflict: bool = False
    ) -> None:
        key = f"{draft.id}:{draft.revision:012d}" + (
            f":conflict:{self.ids.new_id()}" if conflict else ""
        )
        if await store.get(principal, "draft_revision", key) is None:
            await save_value(store, principal, "draft_revision", key, draft, self.clock.now())
        if draft.body:
            await self._put_data(
                store,
                principal,
                "draft_lineage",
                f"{draft.id}:{draft_body_fingerprint(draft.body)}",
                {
                    "account_id": draft.account_id,
                    "thread_id": str(draft.thread_id),
                    "body_digest": draft_body_fingerprint(draft.body),
                },
            )

    async def edit_draft(
        self,
        principal: Principal,
        draft_id: UUID,
        edit: EmailDraftEdit,
        *,
        idempotency_key: str | None = None,
    ) -> EmailDraft:
        """Save one owner edit as a new revision, preserving both versions on a conflict."""
        require_scope(principal, "email.write")
        if any(c in edit.subject for c in "\r\n\x00"):
            raise ValueError("subject contains a header delimiter")
        values: dict[str, Any] = {
            "to": addresses(edit.to),
            "cc": addresses(edit.cc),
            "bcc": addresses(edit.bcc),
            "subject": edit.subject,
            "body": edit.body,
        }
        conflict = False
        replay_key = (
            None
            if idempotency_key is None
            else hashlib.sha256(idempotency_key.encode()).hexdigest()
        )
        digest = hashlib.sha256((str(draft_id) + edit.model_dump_json()).encode()).hexdigest()
        async with self.uow_factory() as uow, uow.email.lock(principal):
            current = await self._draft(uow.email, principal, draft_id)
            replay = (
                None
                if replay_key is None
                else await uow.email.get(principal, "draft_edit_replay", replay_key)
            )
            if replay is not None:
                if replay.payload["request_digest"] != digest:
                    raise ConflictError("idempotency key was used for a different draft edit")
                previous = await read_value(
                    uow.email,
                    principal,
                    "draft_revision",
                    str(replay.payload["revision_key"]),
                    EmailDraft,
                )
                if previous is None:
                    raise ConflictError("the previous draft revision is no longer retained")
                return previous
            if current.status in {
                EmailDraftStatus.SENDING,
                EmailDraftStatus.SENT,
                EmailDraftStatus.UNCERTAIN,
                EmailDraftStatus.DISCARDED,
            }:
                raise ConflictError(
                    "This draft is being sent or was already sent, so it can no longer change."
                )
            thread = await self._thread(uow.email, principal, current.thread_id)
            if current.stale and edit.source_revision != thread.revision:
                raise ConflictError(
                    "New mail arrived on this thread. Read it, then save your reply again."
                )
            if edit.attachment_ids is not None:
                base = current
                if edit.expected_revision != current.revision:
                    retained_base = await read_value(
                        uow.email,
                        principal,
                        "draft_revision",
                        f"{current.id}:{edit.expected_revision:012d}",
                        EmailDraft,
                    )
                    if retained_base is None:
                        raise ConflictError("The edited draft revision is no longer retained.")
                    base = retained_base
                available = {item.artifact_id: item for item in base.attachments}
                if len(set(edit.attachment_ids)) != len(edit.attachment_ids) or any(
                    identifier not in available for identifier in edit.attachment_ids
                ):
                    raise ValueError("an edit can only retain or remove the draft's attachments")
                values["attachments"] = [
                    available[identifier] for identifier in edit.attachment_ids
                ]
            updated = current.model_copy(
                update={
                    **values,
                    "revision": current.revision + 1,
                    "source_revision": thread.revision,
                    "stale": False,
                    "owner_edited": True,
                    "status": EmailDraftStatus.READY,
                    "approval_id": None,
                    "run_id": None,
                    # A new revision is a new action; no earlier attempt owns it.
                    "send_claim_id": None,
                    "updated_at": self.clock.now(),
                }
            )
            updated = updated.model_copy(
                update={
                    "send_tool_name": f"mcp.{self.account_servers[updated.account_id]['send']}."
                    + ("send_attached_message" if updated.attachments else "send_message")
                }
            )
            await self._archive_draft(uow.email, principal, current)
            conflict = current.revision != edit.expected_revision
            await self._archive_draft(uow.email, principal, updated, conflict=conflict)
            if not conflict:
                await self._cancel_obsolete_send(uow, principal, current, editing=True)
                await self._learn_owner_edit(uow.email, principal, current, updated)
                await save_value(
                    uow.email, principal, "draft", str(updated.id), updated, self.clock.now()
                )
                if replay_key is not None:
                    await self._put_data(
                        uow.email,
                        principal,
                        "draft_edit_replay",
                        replay_key,
                        {
                            "request_digest": digest,
                            "revision_key": f"{updated.id}:{updated.revision:012d}",
                        },
                    )
        if conflict:
            raise ConflictError(
                "draft changed on another device; both edits were preserved",
                reason="email_draft_revision_conflict",
            )
        return updated

    async def _learn_owner_edit(
        self,
        store: EmailStore,
        principal: Principal,
        previous: EmailDraft,
        current: EmailDraft,
    ) -> None:
        if (await self._learning_state(store, principal)).paused:
            return
        original, revised = previous.body.split(), current.body.split()
        changes = [
            " ".join(revised[j1:j2])
            for op, _, _, j1, j2 in SequenceMatcher(
                None, original, revised, autojunk=False
            ).get_opcodes()
            if op in {"insert", "replace"}
        ]
        excerpt = "\n".join(part for part in changes if len(part) >= 15).strip()[:2000]
        if not excerpt or not current.to:
            return
        await self._put_data(
            store,
            principal,
            "style",
            f"draft:{current.id}:{current.revision}",
            {
                "account_id": current.account_id,
                "thread_id": str(current.thread_id),
                "draft_id": str(current.id),
                "draft_revision": current.revision,
                "sent_at": self.clock.now().isoformat(),
                "recipients": current.to,
                "excerpt": excerpt,
                "authorship": "owner_edit_delta",
                "independent": True,
            },
        )
        await self._prune_styles(store, principal)
        await self._bump_profile(store, principal)

    async def _cancel_obsolete_send(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        draft: EmailDraft,
        *,
        editing: bool = False,
    ) -> None:
        """Cancel a parked send the draft no longer stands for; a running one refuses edits."""
        if draft.run_id is None:
            return
        try:
            run = await uow.runs.get(draft.run_id, principal)
        except NotFoundError:
            return
        task = await read_value(uow.email, principal, "task", str(run.id), EmailTask)
        if task is None or task.kind != "send" or run.status in TERMINAL_RUN_STATUSES:
            return
        if run.status in {RunStatus.QUEUED, RunStatus.WAITING_FOR_APPROVAL}:
            if self.cancel_parked_run is None:
                raise ConflictError("send cancellation is unavailable")
            await self.cancel_parked_run(uow, run, principal.principal_id)
        elif editing:
            raise ConflictError(
                "This reply is being checked for sending. Try the edit again in a moment."
            )

    async def draft_revisions(self, principal: Principal, draft_id: UUID) -> dict[str, object]:
        require_scope(principal, "email.read")
        async with self.uow_factory() as uow:
            draft = await self._draft(uow.email, principal, draft_id)
            if draft_expired(draft, body_cutoff(self.clock.now())):
                return {"items": [], "next_cursor": None}
            revisions = [
                row.payload
                async for row in records(uow.email, principal, "draft_revision")
                if row.key.startswith(f"{draft_id}:")
            ]
        return {"items": revisions, "next_cursor": None}

    async def _bound_session(
        self, uow: RepositoryUnitOfWork, principal: Principal, thread: EmailThread
    ) -> Session | None:
        if thread.session_id is None:
            return None
        session = await uow.sessions.get(thread.session_id, principal)
        if (
            session.status is SessionStatus.ACTIVE
            and session.metadata.get("email_account_servers") == self.account_servers
        ):
            return session
        # Manifest/default changes select a fresh capability binding. Old
        # sessions remain intact so historical observations keep their identity.
        return None

    @asynccontextmanager
    async def _prepared_session(
        self, principal: Principal, thread_id: UUID | None
    ) -> AsyncIterator[PreparedSession | None]:
        """Discover MCP prompts for a new thread session before the owner lock is taken.

        Enter this before the locked unit of work so that an unclaimed catalog is
        released only after the lock is released.
        """
        if thread_id is None or self.catalogs is None:
            yield None
            return
        async with self.uow_factory() as uow:
            thread = await self._thread(uow.email, principal, thread_id)
            bound = await self._bound_session(uow, principal, thread)
        if bound is not None:
            yield None
            return
        session_id = self.ids.new_id()
        prepared: PreparedSession | None = None
        try:
            prepared = PreparedSession(
                session_id, await self.catalogs.open(session_id, self.agent, principal)
            )
            yield prepared
        finally:
            if prepared is None or not prepared.claimed:
                await self._release_session(session_id)

    async def _session_in(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        thread: EmailThread | None,
        prepared: PreparedSession | None = None,
        *,
        send_for: EmailThread | None = None,
    ) -> Session:
        if thread is not None:
            bound = await self._bound_session(uow, principal, thread)
            if bound is not None:
                return bound
        catalog: SessionSkillCatalog | None
        if thread is None:
            # Typed operational work never renders a skill catalog, so it must
            # not start MCP servers while the owner lock is held (ADR-0103).
            session_id, catalog = await bootstrap_session(
                uow, self.ids, None, self.close_session, self.agent, principal
            )
        elif prepared is not None and not prepared.claimed:
            prepared.claimed = True
            session_id, catalog = prepared.session_id, prepared.catalog
            uow.on_rollback(lambda: self._release_session(session_id))
        else:
            # Reached without a catalog service, or when the bound session closed
            # after the unlocked check; this rare path discovers in place.
            session_id, catalog = await bootstrap_session(
                uow, self.ids, self.catalogs, self.close_session, self.agent, principal
            )
        now = self.clock.now()
        metadata: dict[str, Any] = {"email_account_servers": self.account_servers}
        if thread is None:
            metadata["email_operational"] = True
        # A failed send opens its reply. Only a conversation session binds the thread to Chat.
        linked_thread = thread or send_for
        if linked_thread is not None:
            metadata.update(
                email_thread_id=str(linked_thread.id), email_account_id=linked_thread.account_id
            )
        session = Session(
            id=session_id,
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            agent_id=self.agent.id,
            agent_version=self.agent.version,
            status=SessionStatus.ACTIVE,
            title=None if thread is None else thread.subject[:64],
            metadata=metadata,
            created_at=now,
            updated_at=now,
        )
        await uow.sessions.create(session)
        await uow.events.append(
            NewEvent(
                session_id=session.id,
                run_id=None,
                event_type="session.created",
                payload_schema_version=2,
                actor_type="application",
                payload={
                    "agent_id": str(self.agent.id),
                    "title": session.title,
                    "skill_pins": []
                    if catalog is None
                    else [pin.model_dump(mode="json") for pin in catalog.pins],
                    "dropped_skills": [] if catalog is None else list(catalog.dropped_names),
                },
            )
        )
        if thread is not None:
            state = WorkingState(
                tasks=[
                    TaskState(
                        task_id=f"email:{thread.id}",
                        description=json.dumps(
                            {
                                "selected_email_thread_id": str(thread.id),
                                "account_id": thread.account_id,
                                "context_reader": "email.context",
                                "feedback_service": "email.feedback",
                            },
                            sort_keys=True,
                        ),
                        trust_level=TrustLevel.EXTERNAL_UNTRUSTED,
                        updated_at=now,
                    )
                ]
            )
            await uow.events.append(
                NewEvent(
                    session_id=session.id,
                    run_id=None,
                    event_type="context.working_state.updated",
                    actor_type="application",
                    payload={
                        "working_state": state.model_dump(mode="json"),
                        "source": "email_thread_binding",
                    },
                )
            )
            await save_value(
                uow.email,
                principal,
                "thread",
                str(thread.id),
                thread.model_copy(update={"session_id": session.id}),
                now,
            )
        return session

    async def _check_budget(
        self,
        store: EmailStore,
        principal: Principal,
        amount: Decimal,
        *,
        share: Decimal = Decimal("1"),
        daily_cap: Decimal | None = None,
        protect_arrivals: bool = True,
    ) -> None:
        """Count actual or conservative charges once, and retain live reservations."""
        now = self.clock.now().astimezone(UTC)
        daily_limit = self.budget_limits.daily_cost * share
        monthly_limit = self.budget_limits.monthly_cost * share
        if daily_cap is not None:
            daily_limit = min(daily_limit, daily_cap)
        daily_spent = Decimal("0")
        monthly_spent = Decimal("0")
        reserved = Decimal("0")
        daily_estimated = Decimal("0")
        monthly_estimated = Decimal("0")
        settled: list[tuple[datetime, Decimal]] = []
        spent_by_day: dict[str, Decimal] = {}
        async for record in task_records(store, principal, created_since=now - timedelta(days=30)):
            task = EmailTask.model_validate(record.payload)
            charge = task.settled_cost if task.settled_cost is not None else task.budget_charge
            if charge is None:
                reserved += task.reservation
            else:
                created = task.created_at.astimezone(UTC)
                # Unknown actual usage stays queryable for later reconciliation,
                # even after its conservative budget charge leaves the window.
                if created < now - timedelta(days=30):
                    continue
                settled.append((created, charge))
                day = created.date().isoformat()
                spent_by_day[day] = spent_by_day.get(day, Decimal("0")) + charge
                monthly_spent += charge
                if task.settled_cost is None:
                    monthly_estimated += charge
                if created.date() == now.date():
                    daily_spent += charge
                    if task.settled_cost is None:
                        daily_estimated += charge
        async for record in records(store, principal, "people_import_budget"):
            imported = EmailImportBudget.model_validate(record.payload)
            if imported.settled_cost is None:
                reserved += imported.reservation
            elif record.created_at >= now - timedelta(days=30):
                created = record.created_at.astimezone(UTC)
                settled.append((created, imported.settled_cost))
                day = created.date().isoformat()
                spent_by_day[day] = spent_by_day.get(day, Decimal(0)) + imported.settled_cost
                monthly_spent += imported.settled_cost
                if created.date() == now.date():
                    daily_spent += imported.settled_cost
        configured_daily_limit = daily_limit
        protected = protect_arrivals and self.triage_mode != EmailTriageMode.OFF and share == 1
        reserve = min(
            EMAIL_SLICE_RESERVATION, self.agent.limits.max_cost or EMAIL_SLICE_RESERVATION
        )

        def daily_limit_for(spent_that_day: Decimal) -> Decimal:
            """The day's limit, which depends on what that day has already counted."""
            if not protected:
                return configured_daily_limit
            # Foreground and People work also count against the server check's
            # daily cap. Protect its last slot while a background check can use it.
            if spent_that_day + reserved < EMAIL_ARRIVAL_DAILY_CAP:
                return min(configured_daily_limit, EMAIL_ARRIVAL_DAILY_CAP) - reserve
            return configured_daily_limit - reserve

        daily_limit = daily_limit_for(daily_spent)
        if protected:
            monthly_limit -= reserve
        if (
            daily_spent + reserved + amount <= daily_limit
            and monthly_spent + reserved + amount <= monthly_limit
        ):
            return
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        # Do not promise that midnight renews a rolling-month or unresolved hold.
        candidates = sorted(
            {
                midnight,
                *(created + timedelta(days=30, microseconds=1) for created, _ in settled),
            }
        )
        retry_at = now + timedelta(hours=1)
        settled.sort()
        monthly = monthly_spent
        expired = 0
        for candidate in candidates:
            if candidate <= now:
                continue
            daily = spent_by_day.get(candidate.date().isoformat(), Decimal("0"))
            while expired < len(settled) and settled[expired][0] < candidate - timedelta(days=30):
                monthly -= settled[expired][1]
                expired += 1
            # The same gate, with that day's own spending: a stale limit could
            # name a time the next attempt refuses again.
            if (
                daily + reserved + amount <= daily_limit_for(daily)
                and monthly + reserved + amount <= monthly_limit
            ):
                retry_at = candidate
                break
        raise BudgetExceededError(
            "email_aggregate_cost",
            f"Automatic email work is paused. Today: ${daily_spent:.2f} counted, "
            f"${reserved:.2f} reserved, ${daily_limit:.2f} limit. "
            f"Rolling 30 days: ${monthly_spent:.2f} counted, "
            f"${monthly_limit:.2f} limit. "
            f"The next batch needs ${amount:.2f} available. "
            "Cached mail and editing remain available.",
            details={
                "daily_spent": str(daily_spent),
                "daily_estimated": str(daily_estimated),
                "daily_reserved": str(reserved),
                "daily_limit": str(daily_limit),
                "monthly_spent": str(monthly_spent),
                "monthly_estimated": str(monthly_estimated),
                "monthly_reserved": str(reserved),
                "monthly_limit": str(monthly_limit),
                "next_reservation": str(amount),
                "retry_at": retry_at.isoformat(),
            },
        )

    async def _refresh_scope(
        self, store: EmailStore, principal: Principal, amount: Decimal
    ) -> Literal["full", "new_mail"]:
        """Hold background learning to its share so new mail keeps the rest (ADR-0256)."""
        try:
            await self._check_budget(store, principal, amount, share=EMAIL_LEARNING_SHARE)
        except BudgetExceededError:
            await self._check_budget(store, principal, amount, protect_arrivals=False)
            return "new_mail"
        return "full"

    async def submit_task(
        self,
        principal: Principal,
        *,
        kind: Literal["refresh", "draft", "send", "archive", "subscription", "attachment"],
        thread_id: UUID | None = None,
        draft_id: UUID | None = None,
        expected_revision: int | None = None,
        instruction: str | None = None,
        idempotency_key: str | None = None,
        archived: bool | None = None,
        subscription: SubscriptionRequest | None = None,
        spam: bool = False,
        source_revision: int | None = None,
        consented: bool = False,
        arrival_check: bool = False,
        attachment: EmailAttachmentSelection | None = None,
    ) -> EmailOperation:
        """Authorize, coalesce, and reserve an email task before durable dispatch."""
        # Typed owner gestures: no model, no catalog, no automatic-email dollars.
        gesture = kind in {"archive", "subscription"}
        # ADR-0296: also a typed gesture, but its file belongs in the thread's own chat.
        thread_gesture = kind == "attachment"
        for scope in ("email.write", "run.write", "session.write"):
            require_scope(principal, scope)
        now = self.clock.now()
        operational = kind == "refresh" or gesture or consented
        session_thread_id = None if operational else thread_id
        if draft_id is not None and not operational:
            async with self.uow_factory() as uow:
                session_thread_id = (await self._draft(uow.email, principal, draft_id)).thread_id
        async with (
            self._prepared_session(principal, session_thread_id) as prepared,
            self.uow_factory() as uow,
            uow.email.lock(principal),
        ):
            thread = (
                None if thread_id is None else await self._thread(uow.email, principal, thread_id)
            )
            draft = None if draft_id is None else await self._draft(uow.email, principal, draft_id)
            if draft is not None:
                thread = await self._thread(uow.email, principal, draft.thread_id)
                thread_id = thread.id
            if subscription is not None and idempotency_key is not None:
                # A retried gesture replays its durable result. Eligibility is not
                # re-judged first: the original may already have settled the sender.
                early = await self._replayed_in(
                    uow,
                    principal,
                    hashlib.sha256(idempotency_key.encode()).hexdigest(),
                    hashlib.sha256(
                        json.dumps([kind, "None", "None", None, None, subscription.digest]).encode()
                    ).hexdigest(),
                )
                if early is not None:
                    return early
            accounts = (
                await self.subscriptions.accounts_in(uow, principal, subscription)
                if subscription is not None
                else [
                    account
                    for account in self.account_ids
                    if account in self.account_servers
                    and f"mcp.{self.account_servers[account]['read']}.use" in principal.scopes
                ]
                if thread is None
                else [thread.account_id]
            )
            if not accounts or any(account not in self.account_servers for account in accounts):
                raise ConflictError("No configured email account is available for this operation")
            for account in accounts:
                require_scope(principal, f"mcp.{self.account_servers[account]['read']}.use")
                if kind == "send":
                    require_scope(principal, f"mcp.{self.account_servers[account]['send']}.use")
                if kind == "send" and consented:
                    self._require_send(principal, account)
                if kind == "archive":
                    self._require_archive(principal, account)
            intent = [kind, str(thread_id), str(draft_id), expected_revision, instruction]
            if consented:
                intent.extend(["consent", source_revision])
            if kind == "archive":
                intent.append(archived)
                if spam:
                    intent.append("spam")
            if subscription is not None:
                intent.append(subscription.digest)
            if attachment is not None:
                intent.extend(
                    [attachment.message_id, attachment.attachment_index, attachment.filename]
                )
            digest = hashlib.sha256(json.dumps(intent).encode()).hexdigest()
            replay_key = (
                None
                if idempotency_key is None
                else hashlib.sha256(idempotency_key.encode()).hexdigest()
            )
            replay = (
                None
                if replay_key is None
                else await uow.email.get(principal, "task_replay", replay_key)
            )
            if replay is not None:
                replayed = await self._replayed_in(uow, principal, replay_key or "", digest)
                assert replayed is not None
                return replayed
            if kind == "archive":
                if (
                    thread is None
                    or type(archived) is not bool
                    or type(expected_revision) is not int
                    or not thread.inbox_gesture_current(expected_revision)
                ):
                    raise ConflictError("the thread changed; review it before changing Inbox state")
                thread = await self._reconcile_archive_in(uow, principal, thread)
                previous_archive = thread.archive_operation
                if previous_archive is not None:
                    if previous_archive.status == "uncertain":
                        raise ConflictError(
                            "check Gmail before retrying an uncertain archive operation"
                        )
                    if previous_archive.status == "pending":
                        if (
                            previous_archive.target_archived != archived
                            or previous_archive.target_spam != spam
                        ):
                            raise ConflictError("wait for the current Inbox operation to finish")
                        prior_run = await uow.runs.get(previous_archive.run_id, principal)
                        if replay_key is not None:
                            await self._archive_replay_in(
                                uow.email, principal, replay_key, digest, prior_run.id, now
                            )
                        return EmailOperation(
                            operation_id=previous_archive.operation_id,
                            run_id=prior_run.id,
                            status=prior_run.status.value,
                            replayed=True,
                        )
                if spam and archived == thread.in_spam:
                    raise ConflictError(
                        "this conversation is already in Spam"
                        if archived
                        else "only a conversation in Spam can be restored"
                    )
            paid_refresh_active = False
            async for row in task_records(
                uow.email, principal, send_draft=draft if consented else None
            ):
                old = EmailTask.model_validate(row.payload)
                try:
                    run = await uow.runs.get(old.run_id, principal)
                except NotFoundError:
                    await self._account_uncertain_task_in(uow, principal, old, reason="missing_run")
                    continue
                if run.status in TERMINAL_RUN_STATUSES:
                    await self._settle_task_in(uow, principal, old, run)
                    continue
                if (
                    old.send_consent
                    and old.thread_id == thread_id
                    and kind in {"draft", "attachment"}
                ):
                    raise ConflictError(
                        "Veetbot is still working on this thread. Try again in a moment."
                    )
                # Subscription batches never coalesce: a sender already in flight
                # conflicts on its own pending state instead.
                if (
                    kind == "subscription"
                    or old.kind != kind
                    or (
                        kind != "refresh"
                        and (old.thread_id != thread_id or old.draft_id != draft_id)
                    )
                    or old.attachment != attachment
                ):
                    continue
                if (
                    kind == "refresh"
                    and self.triage_mode != EmailTriageMode.OFF
                    and old.discovery_complete
                    and old.scope != "discovery"
                ):
                    # The paid worker released discovery and will never write its cursor again.
                    paid_refresh_active = True
                    continue
                if kind == "send" and old.expected_revision != expected_revision:
                    raise ConflictError(
                        "An earlier version of this reply is already on its way to being sent."
                    )
                # A press and an older client's proposal are different requests:
                # neither is answered with the other's run (ADR-0279).
                if kind == "send" and consented and old.send_consent is None:
                    raise ConflictError(
                        "This reply already has a send waiting for your approval. "
                        "Approve or deny that first."
                    )
                if kind == "send" and not consented and old.send_consent is not None:
                    raise ConflictError("This reply is already on its way. Undo it first.")
                if (
                    kind == "send"
                    and consented
                    and old.send_consent is not None
                    and old.send_consent.source_revision != source_revision
                ):
                    raise ConflictError(
                        "New mail arrived on this thread. Read it, then send again."
                    )
                if (
                    kind == "archive"
                    and old.archive_consent is not None
                    and (
                        old.archive_consent.archived != archived or old.archive_consent.spam != spam
                    )
                ):
                    raise ConflictError("wait for the current Inbox operation to finish")
                if kind in {"archive", "attachment"} and replay_key is not None:
                    await self._archive_replay_in(
                        uow.email, principal, replay_key, digest, old.run_id, now
                    )
                return EmailOperation(
                    operation_id=old.id,
                    run_id=old.run_id,
                    status=run.status.value,
                    replayed=True,
                )
            if draft is not None:
                assert thread is not None
                await self.validate_draft_attachments(uow, principal, draft)
                if consented and (source_revision != thread.revision or draft.stale):
                    raise ConflictError(
                        "New mail arrived on this thread. Read it, then send again."
                    )
                if (
                    draft.revision != expected_revision
                    or draft.stale
                    or draft.source_revision != thread.revision
                ):
                    raise ConflictError(
                        "New mail arrived or the reply changed. Check the thread, then send again."
                    )
                if draft.status in {
                    EmailDraftStatus.SENDING,
                    EmailDraftStatus.SENT,
                    EmailDraftStatus.UNCERTAIN,
                    EmailDraftStatus.DISCARDED,
                }:
                    raise ConflictError("This reply was already sent or discarded.")
            reservation = (
                Decimal("0")
                if kind == "send" or gesture or thread_gesture
                else min(
                    EMAIL_SLICE_RESERVATION,
                    self.agent.limits.max_cost or EMAIL_SLICE_RESERVATION,
                )
            )
            admitted: Literal["full", "new_mail", "arrivals", "discovery", "expedited"] = "full"
            budget_held = False
            triage = kind == "refresh" and self.triage_mode != EmailTriageMode.OFF
            try:
                if paid_refresh_active:
                    admitted = "discovery"
                elif arrival_check:
                    await self._check_budget(
                        uow.email,
                        principal,
                        reservation,
                        daily_cap=EMAIL_ARRIVAL_DAILY_CAP,
                        protect_arrivals=False,
                    )
                    admitted = "arrivals"
                elif kind == "refresh":
                    admitted = await self._refresh_scope(uow.email, principal, reservation)
                elif not operational and not thread_gesture:
                    await self._check_budget(uow.email, principal, reservation)
                if triage and admitted != "discovery":
                    # Leave the final paid slice in each allowance for expedited arrivals.
                    try:
                        await self._check_budget(
                            uow.email,
                            principal,
                            reservation,
                            protect_arrivals=True,
                            daily_cap=EMAIL_ARRIVAL_DAILY_CAP if arrival_check else None,
                        )
                    except BudgetExceededError:
                        admitted = "expedited"
            except BudgetExceededError:
                if not triage:
                    raise
                budget_held = True
                admitted = "discovery"
            if admitted == "discovery":
                reservation = Decimal("0")
            session = await self._session_in(
                uow,
                principal,
                None if operational else thread,
                prepared,
                send_for=thread if consented else None,
            )
            busy_session_id = thread.session_id if consented and thread is not None else session.id
            if (
                busy_session_id is not None
                and await uow.runs.active_for_session(busy_session_id, principal) is not None
            ):
                raise ConflictError(
                    "Veetbot is still working on this thread. Try again in a moment."
                )
            # A batch may send mail and page a sender's Inbox after its one-click request.
            slice_seconds = timedelta(seconds=300 if kind == "subscription" else 120)
            # A refresh or draft's own time starts at its first claim, with this bound on
            # the wait too. A gesture's consent lapses too soon for it to wait (ADR-0295).
            windowed = kind in {"refresh", "draft"}
            latest = now + slice_seconds
            if windowed:
                latest += timedelta(seconds=EMAIL_QUEUE_ALLOWANCE_SECONDS)
            deadline = (
                self.agent.limits.deadline_at
                if kind == "send"
                else min(latest, self.agent.limits.deadline_at or latest)
            )
            limits = self.agent.limits.model_copy(
                deep=True,
                update={
                    "max_cost": reservation if reservation else self.agent.limits.max_cost,
                    "deadline_at": deadline,
                    "execution_seconds": (int(slice_seconds.total_seconds()) if windowed else None),
                },
            )
            run = Run(
                id=self.ids.new_id(),
                session_id=session.id,
                tenant_id=principal.tenant_id,
                principal_scopes=set(principal.scopes),
                agent_id=session.agent_id,
                agent_version=session.agent_version,
                status=RunStatus.QUEUED,
                limits=limits,
                # The owner waits on a gesture or a send; neither may queue
                # behind minutes-long refreshes in the asynchronous lane.
                priority=0 if gesture or thread_gesture or kind == "send" else 10,
                scheduled_for=now,
                deadline_at=deadline,
                created_at=now,
                updated_at=now,
            )
            if uow.queue is None:
                await uow.runs.create(run)
            else:
                await uow.queue.enqueue(run, priority=run.priority, scheduled_for=now)
            task = EmailTask(
                id=self.ids.new_id(),
                run_id=run.id,
                session_id=session.id,
                kind=kind,
                account_ids=accounts,
                thread_id=thread_id,
                draft_id=draft_id,
                expected_revision=expected_revision,
                instruction=instruction,
                attachment=attachment,
                created_at=now,
                reservation=reservation,
                scope=admitted,
                arrival_check=arrival_check if kind == "refresh" else None,
                budget_held=budget_held,
                triage_mode=self.triage_mode if triage else EmailTriageMode.OFF,
                archive_consent=(
                    EmailArchiveConsent(
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        account_id=thread.account_id,
                        provider_thread_id=thread.provider_thread_id,
                        read_server_id=self.account_servers[thread.account_id]["read"],
                        write_server_id=self.account_servers[thread.account_id]["write"],
                        # The revision the owner was looking at (ADR-0337).
                        expected_revision=thread.revision
                        if expected_revision is None
                        else expected_revision,
                        archived=archived,
                        expires_at=now + timedelta(seconds=120),
                        spam=spam,
                    )
                    if kind == "archive" and thread is not None and archived is not None
                    else None
                ),
            )
            if subscription is not None:
                task = task.model_copy(
                    update={
                        "subscription_consent": await self.subscriptions.consent_in(
                            uow, principal, subscription, task.id, run.id, now
                        )
                    }
                )
            if task.archive_consent is not None and thread is not None:
                await save_value(
                    uow.email,
                    principal,
                    "thread",
                    str(thread.id),
                    thread.model_copy(
                        update={
                            "archive_operation": EmailArchiveOperation(
                                operation_id=task.id,
                                run_id=run.id,
                                target_archived=task.archive_consent.archived,
                                target_spam=task.archive_consent.spam,
                            )
                        }
                    ),
                    now,
                )
            if replay_key is not None:
                await uow.email.put(
                    EmailRecord(
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        kind="task_replay",
                        key=replay_key,
                        revision=1,
                        payload={"run_id": str(run.id), "request_digest": digest},
                        created_at=now,
                        updated_at=now,
                    ),
                    expected_revision=0,
                )
            event = await uow.events.append(
                NewEvent(
                    session_id=session.id,
                    run_id=run.id,
                    event_type="email.task.requested",
                    actor_type="application",
                    payload={"task_id": str(task.id), "kind": kind},
                    derivation_key=f"email-task:{task.id}",
                )
            )
            if thread_gesture:
                # The saved file is on this chat's reply, so the chat must show in Chat.
                await uow.events.append(
                    NewEvent(
                        session_id=session.id,
                        run_id=None,
                        event_type="email.discussion.opened",
                        actor_type="principal",
                        actor_id=principal.principal_id,
                        payload={},
                        derivation_key=f"email-discussion:{session.id}",
                    )
                )
            if task.archive_consent is not None:
                await uow.events.append(
                    NewEvent(
                        session_id=session.id,
                        run_id=run.id,
                        event_type="email.archive.requested",
                        actor_type="principal",
                        actor_id=principal.principal_id,
                        payload=archive_gesture(task.id, thread_id, task.archive_consent),
                        derivation_key=f"email-archive:{task.id}",
                    )
                )
            if task.subscription_consent is not None:
                await uow.events.append(
                    NewEvent(
                        session_id=session.id,
                        run_id=run.id,
                        event_type="email.subscription.requested",
                        actor_type="principal",
                        actor_id=principal.principal_id,
                        payload=self.subscriptions.gesture_payload(task),
                        derivation_key=f"email-subscription:{task.id}",
                    )
                )
            await uow.events.append(
                NewEvent(
                    session_id=session.id,
                    run_id=run.id,
                    event_type="run.queued",
                    actor_type="application",
                    payload={"run_id": str(run.id), "priority": run.priority},
                )
            )
            await self.seed_checkpoint(uow, run, event.sequence, None, principal)
            # Start Undo after checkpointing. The worker sees the queue, consent and draft
            # together at commit, with the same deadline in each.
            undo_until = None
            if consented:
                assert draft is not None and thread is not None
                admitted_at = self.clock.now()
                undo_until = admitted_at + timedelta(seconds=self.send_undo_seconds)
                consent = EmailSendConsent(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    account_id=draft.account_id,
                    provider_thread_id=thread.provider_thread_id,
                    read_server_id=self.account_servers[draft.account_id]["read"],
                    send_server_id=self.account_servers[draft.account_id]["send"],
                    draft_id=draft.id,
                    draft_revision=draft.revision,
                    source_revision=thread.revision,
                    arguments_digest=send_arguments_digest(
                        send_message_arguments(draft, thread.provider_thread_id)
                    ),
                    expires_at=now + timedelta(seconds=600),
                    undo_until=undo_until,
                    with_attachments=bool(draft.attachments),
                )
                task = task.model_copy(update={"send_consent": consent})
                await uow.events.append(
                    NewEvent(
                        session_id=session.id,
                        run_id=run.id,
                        event_type="email.send.requested",
                        actor_type="principal",
                        actor_id=principal.principal_id,
                        payload=send_gesture(task.id, consent),
                        derivation_key=f"email-send:{task.id}",
                    )
                )
            await uow.runs.set_seed_event_sequence(run.id, event.sequence, scheduled_for=undo_until)
            await save_value(uow.email, principal, "task", str(run.id), task, now)
            updated_draft = None
            if draft is not None:
                updated_draft = draft.model_copy(
                    update={
                        "run_id": run.id,
                        "session_id": draft.session_id if consented else session.id,
                        "status": EmailDraftStatus.GENERATING
                        if kind == "draft"
                        else EmailDraftStatus.SENDING
                        if consented
                        else EmailDraftStatus.AWAITING_APPROVAL,
                        "send_undo_until": undo_until,
                    }
                )
                await save_value(uow.email, principal, "draft", str(draft.id), updated_draft, now)
        if self.activate_session is not None and not consented:
            await self.activate_session(session.id)
        if kind == "refresh" or gesture:
            # Admission has pinned the ordinary catalog. The worker opens its
            # own transports; keeping the API's copies leaks a process roster
            # for every foreground poll.
            await self._release_session(session.id)
        await self.dispatch(run.id)
        async with self.uow_factory() as uow:
            final_run = await uow.runs.get(run.id, principal)
        return EmailOperation(
            operation_id=task.id,
            run_id=run.id,
            status=final_run.status.value,
            queued_draft=updated_draft
            if consented and final_run.status is RunStatus.QUEUED
            else None,
        )

    async def admit_arrival_check(self, principal: Principal) -> EmailOperation | None:
        """Admit one due server check for new mail; a refusal stays quiet (ADR-0286)."""
        now = self.clock.now()
        # A refusal writes no task, so its wait lives here; a restart costs one more try.
        if self._arrival_refused_at is not None and now - self._arrival_refused_at < timedelta(
            seconds=self.budget_limits.check_interval_seconds
        ):
            return None
        if not await self._arrival_check_due(principal):
            return None
        try:
            return await self.submit_task(principal, kind="refresh", arrival_check=True)
        except BudgetExceededError:
            self._arrival_refused_at = now
            logger.info("email_arrival_check_refused")
            return None

    async def _arrival_check_due(self, principal: Principal) -> bool:
        """Read the wait from durable tasks: any recent refresh defers, failures widen it."""
        now = self.clock.now()
        interval = self.budget_limits.check_interval_seconds
        async with self.uow_factory() as uow:
            recent = [
                task
                async for row in task_records(
                    uow.email, principal, created_since=now - timedelta(days=1)
                )
                if (task := EmailTask.model_validate(row.payload)).kind == "refresh"
            ]
            recent.sort(key=lambda task: task.created_at, reverse=True)
            failures = 0
            for task in recent[:EMAIL_ARRIVAL_MAX_FAILURES_COUNTED]:
                # A failed foreground refresh defers a check but is not a failed check.
                failed = 1 if task.server_check else 0
                try:
                    run = await uow.runs.get(task.run_id, principal)
                except NotFoundError:
                    failures += failed
                    continue
                if run.status not in TERMINAL_RUN_STATUSES:
                    if self.triage_mode != EmailTriageMode.OFF and task.discovery_complete:
                        continue
                    return False
                # A completed refresh resets the count, unless it is a check charged
                # conservatively, which counts as a failure.
                if run.status is RunStatus.COMPLETED and (
                    not task.server_check or task.budget_charge is None
                ):
                    break
                failures += failed
        if not recent:
            return True
        wait = min(interval * 2**failures, max(interval, EMAIL_ARRIVAL_MAX_WAIT_SECONDS))
        return now - recent[0].created_at >= timedelta(seconds=wait)

    async def prune_empty_checks(self, principal: Principal, *, limit: int = 100) -> int:
        """Remove server checks that found nothing, so they neither pile up nor slow admission."""
        now = self.clock.now()
        cutoff = now - timedelta(days=EMAIL_EMPTY_CHECK_RETENTION_DAYS)
        async with self.uow_factory() as uow:
            expired = await uow.email.list_empty_checks(
                principal, created_before=cutoff, limit=limit
            )
        removed = 0
        for row in expired:
            try:
                task = EmailTask.model_validate(row.payload)
                try:
                    async with self.uow_factory() as uow:
                        await uow.session_deletions.delete(task.session_id, principal, now)
                except NotFoundError:
                    pass
                async with self.uow_factory() as uow, uow.email.lock(principal):
                    current = await uow.email.get(principal, "task", str(task.run_id))
                    if current is not None:
                        await uow.email.delete(
                            principal, "task", str(task.run_id), expected_revision=current.revision
                        )
                        removed += 1
            except Exception as error:
                # Checks are read in key order every pass, so one that cannot be
                # removed must not hold back the checks behind it.
                _retention_deferred("email_empty_check_removal_deferred", "task", error)
        return removed

    async def _replayed_in(
        self, uow: RepositoryUnitOfWork, principal: Principal, replay_key: str, digest: str
    ) -> EmailOperation | None:
        """The durable result an idempotency key already names, if any."""
        replay = await uow.email.get(principal, "task_replay", replay_key)
        if replay is None:
            return None
        if replay.payload["request_digest"] != digest:
            raise ConflictError("idempotency key was used for a different email operation")
        old = await read_value(
            uow.email, principal, "task", str(replay.payload["run_id"]), EmailTask
        )
        if old is None:
            raise ConflictError("email operation has been erased")
        run = await uow.runs.get(old.run_id, principal)
        return EmailOperation(
            operation_id=old.id, run_id=old.run_id, status=run.status.value, replayed=True
        )

    async def operation(self, principal: Principal, operation_id: UUID) -> EmailOperation:
        require_scope(principal, "email.read")
        require_scope(principal, "run.read")
        async with self.uow_factory() as uow:
            async for row in records(uow.email, principal, "task"):
                task = EmailTask.model_validate(row.payload)
                if task.id == operation_id:
                    run = await uow.runs.get(task.run_id, principal)
                    return EmailOperation(
                        operation_id=task.id, run_id=task.run_id, status=run.status.value
                    )
        raise NotFoundError("email operation not found")

    def _archive_supported(self, principal: Principal, account_id: str) -> bool:
        """Advertise only a configured action this principal can explicitly approve."""
        server = self.account_servers.get(account_id, {}).get("write")
        return bool(
            self.resolve_archive_approval is not None
            and self.archive_self_approval_enabled
            and server is not None
            and {
                "email.read",
                "email.write",
                "run.write",
                "session.write",
                "approval.resolve",
                f"mcp.{server}.use",
            }.issubset(principal.scopes)
        )

    async def _archive_replay_in(
        self,
        store: EmailStore,
        principal: Principal,
        key: str,
        digest: str,
        run_id: UUID,
        now: datetime,
    ) -> None:
        """Bind every accepted coalesced gesture key before returning its existing action."""
        await store.put(
            EmailRecord(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                kind="task_replay",
                key=key,
                revision=1,
                payload={"run_id": str(run_id), "request_digest": digest},
                created_at=now,
                updated_at=now,
            ),
            expected_revision=0,
        )

    def _require_archive(self, principal: Principal, account_id: str) -> None:
        """Preflight current authority before storing an owner consent or queue row."""
        for scope in (
            "email.read",
            "email.write",
            "run.write",
            "session.write",
            "approval.resolve",
        ):
            require_scope(principal, scope)
        self._authorize_account(principal, account_id)
        server = self.account_servers.get(account_id, {}).get("write")
        if server is None or self.resolve_archive_approval is None:
            raise ConflictError("Gmail archive is unavailable for this account")
        require_scope(principal, f"mcp.{server}.use")
        if not self.archive_self_approval_enabled:
            raise AuthorizationError("approval requires a distinct resolver")

    def _require_send(self, principal: Principal, account_id: str) -> None:
        """Preflight current authority before storing a send consent (ADR-0279)."""
        for scope in (
            "email.read",
            "email.write",
            "run.write",
            "session.write",
            "approval.resolve",
        ):
            require_scope(principal, scope)
        self._authorize_account(principal, account_id)
        server = self.account_servers.get(account_id, {}).get("send")
        if server is None or self.resolve_send_approval is None:
            raise ConflictError("One-press send is unavailable for this account")
        require_scope(principal, f"mcp.{server}.use")
        if not self.archive_self_approval_enabled:
            raise AuthorizationError("approval requires a distinct resolver")

    async def send(
        self,
        principal: Principal,
        draft_id: UUID,
        *,
        expected_revision: int,
        source_revision: int,
        idempotency_key: str,
    ) -> EmailOperation:
        """Admit one consented send of an exact draft revision at the displayed thread revision."""
        if (
            type(expected_revision) is not int
            or type(source_revision) is not int
            or not idempotency_key
            or len(idempotency_key) > 200
        ):
            raise ValueError("invalid send request")
        return await self.submit_task(
            principal,
            kind="send",
            draft_id=draft_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            source_revision=source_revision,
            consented=True,
        )

    async def undo_send(
        self,
        principal: Principal,
        draft_id: UUID,
        *,
        expected_revision: int,
        run_id: UUID,
    ) -> EmailDraft:
        """Cancel a send still parked in its undo window; a claimed send is on its way.

        `run_id` names the send being taken back, so a delayed or repeated Undo meant
        for an earlier press cannot cancel a later press of the unchanged draft.
        """
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            draft = await self._draft(uow.email, principal, draft_id)
            if draft.revision != expected_revision:
                raise ConflictError("The reply changed. Refresh the thread and try again.")
            if draft.run_id is None and draft.status is EmailDraftStatus.READY:
                # Already back in editing: a repeated Undo changes nothing.
                return draft
            if draft.run_id != run_id:
                raise ConflictError("That send is no longer the one on this reply.")
            run = None if draft.run_id is None else await uow.runs.get(draft.run_id, principal)
            task = (
                None
                if run is None
                else await read_value(uow.email, principal, "task", str(run.id), EmailTask)
            )
            if (
                run is None
                or task is None
                or task.send_consent is None
                or draft.send_undo_until is None
                or self.clock.now() >= draft.send_undo_until
                or run.status is not RunStatus.QUEUED
                or self.cancel_parked_run is None
            ):
                raise ConflictError("This reply is already on its way and can't be undone.")
            await self.cancel_parked_run(uow, run, principal.principal_id)
            restored = draft.model_copy(
                update={
                    "status": EmailDraftStatus.READY,
                    "run_id": None,
                    "approval_id": None,
                    "send_claim_id": None,
                    "send_undo_until": None,
                    "updated_at": self.clock.now(),
                }
            )
            await save_value(
                uow.email, principal, "draft", str(draft.id), restored, self.clock.now()
            )
            return restored

    async def validate_send(
        self,
        principal: Principal,
        run: Run,
        lease: WorkerLease | None,
    ) -> EmailTask:
        """Revalidate the owner's press immediately before each undispatched attempt."""
        principal = self._archive_authority(principal)
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            task = await read_value(uow.email, principal, "task", str(run.id), EmailTask)
            if task is None or task.kind != "send" or task.draft_id is None:
                raise ConflictError("send request is unavailable")
            consent = task.send_consent
            if consent is None or (consent.tenant_id, consent.principal_id) != (
                principal.tenant_id,
                principal.principal_id,
            ):
                raise ConflictError("send request does not belong to this owner")
            self._require_send(principal, consent.account_id)
            draft = await self._draft(uow.email, principal, task.draft_id)
            thread = await self._thread(uow.email, principal, draft.thread_id)
            servers = self.account_servers.get(consent.account_id, {})
            if (
                task.session_id != run.session_id
                or task.account_ids != [consent.account_id]
                or task.expected_revision != consent.draft_revision
                or draft.id != consent.draft_id
                or draft.revision != consent.draft_revision
                or draft.stale
                or draft.source_revision != thread.revision
                or thread.revision != consent.source_revision
                or draft.account_id != consent.account_id
                or thread.provider_thread_id != consent.provider_thread_id
                or draft.run_id != run.id
                or consent.expires_at <= self.clock.now()
                or servers.get("read") != consent.read_server_id
                or servers.get("send") != consent.send_server_id
                or send_arguments_digest(send_message_arguments(draft, thread.provider_thread_id))
                != consent.arguments_digest
            ):
                raise ConflictError(
                    "New mail arrived or the reply changed before it was sent, so nothing "
                    "went out. Read the thread, then send again."
                )
            session = await uow.sessions.get(run.session_id, principal)
            if session.metadata.get("email_account_servers") != self.account_servers:
                raise ConflictError("send account configuration changed")
            event = await uow.events.get_by_derivation(f"email-send:{task.id}", principal)
            if (
                event is None
                or event.run_id != run.id
                or event.actor_type != "principal"
                or event.actor_id != principal.principal_id
                or event.payload != send_gesture(task.id, consent)
            ):
                raise ConflictError("send consent has no matching authenticated gesture")
            for invocation in await uow.invocations.list_for_run(run.id, principal):
                if not invocation.tool_name.endswith((".send_message", ".send_attached_message")):
                    continue
                approval = await uow.approvals.get_by_action(invocation.id)
                if invocation.tool_name != consent.tool_name or (
                    approval is not None
                    and (approval.expires_at is None or approval.expires_at <= self.clock.now())
                ):
                    raise ConflictError("the frozen send invocation expired or changed")
            return task

    async def approve_send(
        self,
        principal: Principal,
        run: Run,
        lease: WorkerLease | None,
        approval_id: UUID,
    ) -> None:
        """Consume the press through ordinary one-time approval resolution (ADR-0279)."""
        task = await self.validate_send(principal, run, lease)
        consent = task.send_consent
        assert consent is not None and task.draft_id is not None
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            draft = await self._draft(uow.email, principal, task.draft_id)
            arguments = send_message_arguments(draft, consent.provider_thread_id)
            # Approval arguments are a shortened/redacted presentation, not the action.
            # Bind the full normalized invocation and its hash to the consented draft.
            normalized = cast(dict[str, Any], canonical_value(arguments))
            arguments_hash = hashlib.sha256(canonical_json(arguments).encode("utf-8")).hexdigest()
            approval = await uow.approvals.get(approval_id, principal)
            invocations = await uow.invocations.list_for_run(run.id, principal)
            expected_call = "email-" + hashlib.sha256(f"{run.id}:send".encode()).hexdigest()[:32]
            invocation = next((i for i in invocations if i.id == approval.tool_invocation_id), None)
            if (
                approval.run_id != run.id
                or approval.session_id != run.session_id
                or approval.tool_name != consent.tool_name
                or approval.status not in {ApprovalStatus.PENDING, ApprovalStatus.APPROVED}
                or approval.expires_at is None
                or approval.expires_at <= self.clock.now()
                or invocation is None
                or invocation.call_id != expected_call
                or invocation.tool_name != consent.tool_name
                or invocation.normalized_arguments != normalized
                or invocation.normalized_arguments_hash != arguments_hash
                or approval.normalized_arguments_hash != arguments_hash
                or approval.arguments != approval_argument_view(normalized)
            ):
                raise ConflictError("approval does not match the consented send")
            await uow.events.append(
                NewEvent(
                    session_id=run.session_id,
                    run_id=run.id,
                    event_type="approval.requested",
                    actor_type="runtime",
                    payload={"approval_id": str(approval.id)},
                    derivation_key=f"email-send-approval:{approval.id}",
                ),
                lease=lease,
            )
        assert self.resolve_send_approval is not None
        await self.resolve_send_approval(self._archive_authority(principal), approval_id, lease)

    async def archive(
        self,
        principal: Principal,
        thread_id: UUID,
        expected_revision: int,
        *,
        archived: bool,
        idempotency_key: str,
    ) -> EmailOperation:
        """Admit exactly one explicit Inbox transition; legacy dismiss remains local."""
        if type(archived) is not bool or not idempotency_key or len(idempotency_key) > 200:
            raise ValueError("invalid archive request")
        return await self.submit_task(
            principal,
            kind="archive",
            thread_id=thread_id,
            expected_revision=expected_revision,
            archived=archived,
            idempotency_key=idempotency_key,
        )

    async def save_attachment(
        self,
        principal: Principal,
        thread_id: UUID,
        *,
        message_id: str,
        attachment_index: int,
        filename: str,
        idempotency_key: str,
    ) -> EmailOperation:
        """Admit one press on Save for an attachment this thread lists (ADR-0296)."""
        require_scope(principal, "artifact.write")
        if not idempotency_key or len(idempotency_key) > 200:
            raise ValueError("invalid save request")
        selection = EmailAttachmentSelection(
            message_id=message_id, attachment_index=attachment_index, filename=filename
        )
        async with self.uow_factory() as uow:
            thread = await self._thread(uow.email, principal, thread_id)
            # A retry returns what its key admitted, whatever a sync has since changed.
            replay = await uow.email.get(
                principal, "task_replay", hashlib.sha256(idempotency_key.encode()).hexdigest()
            )
        listed = next((m.attachments for m in thread.messages if m.id == message_id), [])
        if replay is None and (
            attachment_index >= len(listed) or listed[attachment_index].filename != filename
        ):
            raise NotFoundError("email attachment not found")
        return await self.submit_task(
            principal,
            kind="attachment",
            thread_id=thread_id,
            attachment=selection,
            idempotency_key=idempotency_key,
        )

    async def report_thread_spam(
        self,
        principal: Principal,
        thread_id: UUID,
        expected_revision: int,
        *,
        spam: bool,
        idempotency_key: str,
    ) -> EmailOperation:
        """Admit Report spam or Not spam for one thread as Archive's gesture (ADR-0165)."""
        if type(spam) is not bool or not idempotency_key or len(idempotency_key) > 200:
            raise ValueError("invalid spam request")
        if not self.subscriptions.enabled:
            raise NotFoundError("email thread not found")
        return await self.submit_task(
            principal,
            kind="archive",
            thread_id=thread_id,
            expected_revision=expected_revision,
            archived=spam,
            idempotency_key=idempotency_key,
            spam=True,
        )

    async def clear_spam_flag(
        self, principal: Principal, thread_id: UUID, *, cleared: bool
    ) -> dict[str, object]:
        """Record the owner's Not spam on a flagged thread; no mailbox changes (ADR-0165)."""
        require_scope(principal, "email.write")
        if type(cleared) is not bool:
            raise ValueError("invalid spam flag request")
        if not self.subscriptions.enabled:
            raise NotFoundError("email thread not found")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            thread = await self._thread(uow.email, principal, thread_id)
            prior_assessment = await uow.email.get(principal, "assessment", str(thread.id))
            bypassed = bool(prior_assessment and prior_assessment.payload.get("junk_bypassed"))
            if cleared and bypassed:
                thread = thread.model_copy(
                    update={
                        "assessment_version": "",
                        "priority": 0.7,
                        "reason": "Kept by you; full assessment pending.",
                    }
                )
                await self._bump_profile(uow.email, principal)
            thread = thread.model_copy(
                update={
                    "spam_cleared": cleared,
                    "suspected_spam": thread.suspected_spam and not cleared,
                }
            )
            if thread.arrival and thread.arrival.important_at is None and thread.source_session_ids:
                thread = await self._mark_important(
                    uow,
                    thread,
                    await self._feedback(uow.email, principal),
                    thread.source_session_ids[-1],
                    None,
                    None,
                    "owner_restore",
                )
            now = self.clock.now()
            await save_value(uow.email, principal, "thread", str(thread.id), thread, now)
            assessment = await uow.email.get(principal, "assessment", str(thread.id))
            if cleared and assessment is not None and assessment.payload.get("suspected_spam"):
                await self._put_data(
                    uow.email,
                    principal,
                    "assessment",
                    str(thread.id),
                    {**assessment.payload, "suspected_spam": False},
                )
            return thread_summary(
                apply_feedback(thread, await self._feedback(uow.email, principal), now=now)
            )

    async def validate_archive(
        self,
        principal: Principal,
        run: Run,
        lease: WorkerLease | None,
    ) -> EmailTask:
        """Revalidate immutable consent immediately before each undispatched attempt."""
        principal = self._archive_authority(principal)
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            task = await read_value(uow.email, principal, "task", str(run.id), EmailTask)
            if task is None or task.kind != "archive" or task.thread_id is None:
                raise ConflictError("archive request is unavailable")
            consent = task.archive_consent
            if consent is None or (consent.tenant_id, consent.principal_id) != (
                principal.tenant_id,
                principal.principal_id,
            ):
                raise ConflictError("archive request does not belong to this owner")
            self._require_archive(principal, consent.account_id)
            thread = await self._thread(uow.email, principal, task.thread_id)
            if (
                task.session_id != run.session_id
                or task.account_ids != [consent.account_id]
                or task.expected_revision != consent.expected_revision
                or consent.expires_at <= self.clock.now()
                or not thread.inbox_gesture_current(consent.expected_revision)
                or thread.account_id != consent.account_id
                or thread.provider_thread_id != consent.provider_thread_id
                or self.account_servers[consent.account_id].get("read") != consent.read_server_id
                or self.account_servers[consent.account_id].get("write") != consent.write_server_id
                or thread.archive_operation is None
                or thread.archive_operation.run_id != run.id
            ):
                raise ConflictError("archive request expired or the source changed")
            session = await uow.sessions.get(run.session_id, principal)
            if session.metadata.get("email_account_servers") != self.account_servers:
                raise ConflictError("archive account configuration changed")
            event = await uow.events.get_by_derivation(f"email-archive:{task.id}", principal)
            if (
                event is None
                or event.run_id != run.id
                or event.actor_type != "principal"
                or event.actor_id != principal.principal_id
                or event.payload != archive_gesture(task.id, task.thread_id, consent)
            ):
                raise ConflictError("archive consent has no matching authenticated gesture")
            for invocation in await uow.invocations.list_for_run(run.id, principal):
                if not invocation.tool_name.endswith(".modify_labels"):
                    continue
                approval = await uow.approvals.get_by_action(invocation.id)
                if (
                    invocation.tool_name != consent.tool_name
                    or invocation.normalized_arguments != consent.arguments
                    or (
                        approval is not None
                        and (approval.expires_at is None or approval.expires_at <= self.clock.now())
                    )
                ):
                    raise ConflictError("the frozen archive invocation expired or changed")
            return task

    def _archive_authority(self, principal: Principal) -> Principal:
        """Intersect admission scopes with the current configured owner authority."""
        if self.current_archive_principal is None:
            raise AuthorizationError("current archive authority is unavailable")
        current = self.current_archive_principal()
        if (current.tenant_id, current.principal_id) != (
            principal.tenant_id,
            principal.principal_id,
        ):
            raise AuthorizationError("archive owner authority changed")
        return principal.model_copy(
            update={
                "scopes": principal.scopes & current.scopes,
                "roles": principal.roles & current.roles,
            }
        )

    async def approve_archive(
        self,
        principal: Principal,
        run: Run,
        lease: WorkerLease | None,
        approval_id: UUID,
    ) -> None:
        """Consume the authenticated gesture through ordinary one-time approval resolution."""
        task = await self.validate_archive(principal, run, lease)
        consent = task.archive_consent
        assert consent is not None
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            approval = await uow.approvals.get(approval_id, principal)
            invocations = await uow.invocations.list_for_run(run.id, principal)
            expected_call = "email-" + hashlib.sha256(f"{run.id}:archive".encode()).hexdigest()[:32]
            invocation = next((i for i in invocations if i.id == approval.tool_invocation_id), None)
            if (
                approval.run_id != run.id
                or approval.session_id != run.session_id
                or approval.tool_name != consent.tool_name
                or approval.status not in {ApprovalStatus.PENDING, ApprovalStatus.APPROVED}
                or approval.expires_at is None
                or approval.expires_at <= self.clock.now()
                or invocation is None
                or invocation.call_id != expected_call
                or invocation.tool_name != consent.tool_name
                or invocation.normalized_arguments != consent.arguments
                or approval.arguments != consent.arguments
                or approval.normalized_arguments_hash != invocation.normalized_arguments_hash
            ):
                raise ConflictError("approval does not match the requested archive action")
            await uow.events.append(
                NewEvent(
                    session_id=run.session_id,
                    run_id=run.id,
                    event_type="approval.requested",
                    actor_type="runtime",
                    payload={"approval_id": str(approval.id)},
                    derivation_key=f"email-archive-approval:{approval.id}",
                ),
                lease=lease,
            )
        assert self.resolve_archive_approval is not None
        await self.resolve_archive_approval(self._archive_authority(principal), approval_id, lease)

    async def finish_archive(
        self,
        principal: Principal,
        run: Run,
        lease: WorkerLease | None,
        *,
        status: Literal["completed", "failed", "uncertain"],
    ) -> None:
        """Project a confirmed result without overwriting newer source material."""
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            task = await read_value(uow.email, principal, "task", str(run.id), EmailTask)
            if task is None or task.thread_id is None:
                return
            thread = await read_value(
                uow.email, principal, "thread", str(task.thread_id), EmailThread
            )
            if (
                thread is None
                or thread.archive_operation is None
                or thread.archive_operation.run_id != run.id
            ):
                return
            if status == "failed":
                await uow.approvals.cancel_for_run(run.id)
            await self._archive_result_in(uow, principal, thread, task, status)

    async def _archive_result_in(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        thread: EmailThread,
        task: EmailTask,
        status: Literal["completed", "failed", "uncertain"],
    ) -> EmailThread:
        """Retain safe operation status; only confirmed same-revision writes affect labels."""
        operation = thread.archive_operation
        assert operation is not None
        error = (
            "The outcome is uncertain. Check Gmail before another change."
            if status == "uncertain"
            else "Inbox state could not be changed. Try again."
            if status == "failed"
            else None
        )
        update: dict[str, Any] = {
            "archive_operation": operation.model_copy(update={"status": status, "error": error})
        }
        if (
            status == "completed"
            and task.expected_revision is not None
            and thread.inbox_gesture_current(task.expected_revision)
        ):
            archived = operation.target_archived
            arrives, leaves = ("SPAM", "INBOX") if archived else ("INBOX", "SPAM")

            def moved(labels: list[str]) -> list[str]:
                if operation.target_spam:
                    return [label for label in dict.fromkeys([*labels, arrives]) if label != leaves]
                if archived:
                    return [label for label in labels if label != "INBOX"]
                return list(dict.fromkeys([*labels, "INBOX"]))

            update["in_inbox"] = not archived
            update["messages"] = [
                m.model_copy(update={"labels": moved(m.labels)}) for m in thread.messages
            ]
            if operation.target_spam:
                update["in_spam"] = archived
                if not archived:
                    # Not spam is the owner's verdict; later assessments never flag it again.
                    update.update(spam_cleared=True, suspected_spam=False)
        thread = thread.model_copy(update=update)
        if thread.arrival and thread.in_inbox and thread.arrival.important_at is None:
            thread = await self._mark_important(
                uow,
                thread,
                await self._feedback(uow.email, principal),
                task.session_id,
                None,
                None,
                "owner_restore",
            )
        await save_value(uow.email, principal, "thread", str(thread.id), thread, self.clock.now())
        return thread

    async def _reconcile_archive_in(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        thread: EmailThread,
    ) -> EmailThread:
        """Recover terminal/crashed operation display from durable invocation evidence."""
        operation = thread.archive_operation
        if operation is None or operation.status != "pending":
            return thread
        try:
            run = await uow.runs.get(operation.run_id, principal)
        except NotFoundError:
            return thread
        if run.status not in TERMINAL_RUN_STATUSES:
            return thread
        task = await read_value(uow.email, principal, "task", str(run.id), EmailTask)
        if task is None:
            return thread
        writes = [
            i
            for i in await uow.invocations.list_for_run(run.id, principal)
            if i.tool_name.endswith(".modify_labels")
        ]
        status: Literal["completed", "failed", "uncertain"] = "failed"
        if task.archive_consent is not None and any(
            i.status is ToolInvocationStatus.SUCCEEDED
            and i.call_id
            == "email-" + hashlib.sha256(f"{run.id}:archive".encode()).hexdigest()[:32]
            and i.tool_name == task.archive_consent.tool_name
            and i.normalized_arguments == task.archive_consent.arguments
            and archive_result_matches(task.archive_consent, i.structured_result)
            for i in writes
        ):
            status = "completed"
        elif any(
            i.status is ToolInvocationStatus.UNCERTAIN
            or i.status is ToolInvocationStatus.SUCCEEDED
            or (i.status is ToolInvocationStatus.RUNNING and i.effect_sent_at is not None)
            for i in writes
        ):
            status = "uncertain"
        return await self._archive_result_in(uow, principal, thread, task, status)

    async def get_task(self, principal: Principal, run_id: UUID) -> EmailTask | None:
        async with self.uow_factory() as uow:
            return await read_value(uow.email, principal, "task", str(run_id), EmailTask)

    async def save_task(self, principal: Principal, task: EmailTask) -> None:
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await save_value(uow.email, principal, "task", str(task.run_id), task, self.clock.now())

    async def settle(self, principal: Principal, run_id: UUID) -> None:
        """Release ended resources; distinguish actual usage from budget estimates."""
        task = await self.get_task(principal, run_id)
        if task is not None and (
            task.kind in {"refresh", "archive", "subscription", "attachment"} or task.send_consent
        ):
            async with self.uow_factory() as uow:
                try:
                    run: Run | None = await uow.runs.get(run_id, principal)
                    task_owns_session = (
                        task.send_consent is None
                        or (await uow.sessions.get(task.session_id, principal)).metadata.get(
                            "email_operational"
                        )
                        is True
                    )
                except NotFoundError:
                    run = None
                    task_owns_session = task.send_consent is None
            if task_owns_session and (run is None or run.status in TERMINAL_RUN_STATUSES):
                # Release even when provider usage still needs reconciliation.
                # Durable session/events and all source receipts remain intact.
                await self._release_session(task.session_id)
        async with self.uow_factory() as uow, uow.email.lock(principal):
            task = await read_value(uow.email, principal, "task", str(run_id), EmailTask)
            if task is None or task.settled_cost is not None:
                return
            try:
                run = await uow.runs.get(run_id, principal)
            except NotFoundError:
                await self._account_uncertain_task_in(uow, principal, task, reason="missing_run")
                return
            if run.status in TERMINAL_RUN_STATUSES:
                await self._settle_task_in(uow, principal, task, run)

    async def _account_uncertain_task_in(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        task: EmailTask,
        *,
        reason: Literal["incomplete_usage", "missing_run"],
        recorded_cost: Decimal = Decimal("0"),
    ) -> None:
        """Close an ended hold without claiming unknown usage was free (ADR-0173)."""
        updated = task.model_copy(
            update={
                "budget_charge": max(
                    task.reservation, recorded_cost, task.budget_charge or Decimal("0")
                ),
                "budget_charge_reason": reason,
                "stage": "cost_reconciliation_required",
            }
        )
        if updated != task:
            await save_value(
                uow.email, principal, "task", str(task.run_id), updated, self.clock.now()
            )

    async def _settle_task_in(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        task: EmailTask,
        run: Run,
    ) -> None:
        """Reconcile a terminal task while the caller holds the principal lock."""
        events = await uow.events.list_after(run.session_id, 0, principal, run_id=run.id)
        started: set[UUID] = set()
        observed: set[UUID] = set()
        known: set[UUID] = set()
        malformed = False
        junk_started = {
            e.payload.get("fingerprint")
            for e in events
            if e.event_type in {"email.junk.started", "email.triage.positive.started"}
        }
        junk_known = {
            e.payload.get("fingerprint")
            for e in events
            if e.event_type in {"email.junk.completed", "email.triage.positive.completed"}
            and e.payload.get("usage_known") is True
        }
        if junk_started != junk_known or None in junk_started:
            malformed = True
        for event in events:
            if event.event_type not in {
                "model.request.started",
                "model.response.completed",
                "model.response.failed",
            }:
                continue
            raw_attempt_id = event.payload.get("attempt_id")
            if not isinstance(raw_attempt_id, str):
                malformed = True
                continue
            try:
                attempt_id = UUID(raw_attempt_id)
            except ValueError:
                malformed = True
                continue
            observed.add(attempt_id)
            if event.event_type == "model.request.started":
                started.add(attempt_id)
            elif event.event_type == "model.response.completed" or (
                event.payload.get("error_class") == "ModelPermanentError"
                and event.payload.get("http_status") == 400
                and event.payload.get("provider_code") == "invalid_json_schema"
            ):
                known.add(attempt_id)
        # Terminal events precede durable usage. Unknown failures can record a
        # synthetic zero, so both accounting and a proven outcome are required.
        if (
            malformed
            or observed != started
            or started - known
            or (run.usage.model_calls != len(started))
        ):
            await self._account_uncertain_task_in(
                uow, principal, task, reason="incomplete_usage", recorded_cost=run.usage.cost
            )
            return
        updated = task.model_copy(
            update={"settled_cost": run.usage.cost, "stage": run.status.value.lower()}
        )
        await save_value(uow.email, principal, "task", str(run.id), updated, self.clock.now())

    async def _release_session(self, session_id: UUID) -> None:
        """Release process-local catalog and transports while preserving durable evidence."""
        try:
            if self.close_session is not None:
                await self.close_session(session_id)
        finally:
            if self.catalogs is not None:
                await self.catalogs.discard(session_id)

    async def _learning_state(self, store: EmailStore, principal: Principal) -> EmailLearningState:
        return (
            await read_value(store, principal, "learning", "shared", EmailLearningState)
            or EmailLearningState()
        )

    async def _bump_profile(self, store: EmailStore, principal: Principal) -> EmailLearningState:
        state = await self._learning_state(store, principal)
        state = state.model_copy(update={"profile_revision": state.profile_revision + 1})
        await save_value(store, principal, "learning", "shared", state, self.clock.now())
        return state

    async def learning(self, principal: Principal) -> EmailLearningState:
        require_scope(principal, "email.read")
        return await self._learning_summary(principal)

    async def _learning_summary(self, principal: Principal) -> EmailLearningState:
        async with self.uow_factory() as uow:
            state = await self._learning_state(uow.email, principal)
            return await self._summarize_learning(uow.email, principal, state)

    async def _summarize_learning(
        self, store: EmailStore, principal: Principal, state: EmailLearningState
    ) -> EmailLearningState:
        examples = [row async for row in records(store, principal, "style")]
        accounts = [
            EmailAccount.model_validate(row.payload)
            async for row in records(store, principal, "account")
        ]
        excluded = [row async for row in records(store, principal, "excluded_source")]
        return state.model_copy(
            update={
                "style_examples": len(examples),
                "excluded_sources": len(excluded),
                "history_processed": sum(account.history_processed for account in accounts),
                "history_complete": bool(accounts)
                and all(account.history_complete for account in accounts),
            }
        )

    async def pause_learning(self, principal: Principal, paused: bool) -> EmailLearningState:
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            state = await self._learning_state(uow.email, principal)
            state = state.model_copy(update={"paused": paused})
            await save_value(uow.email, principal, "learning", "shared", state, self.clock.now())
        return await self._learning_summary(principal)

    async def reset_learning(
        self, principal: Principal, scope: Literal["preferences", "style", "all"]
    ) -> EmailLearningState:
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            kinds = (
                ["style"]
                if scope == "style"
                else ["feedback", "relationship"]
                if scope == "preferences"
                else ["style", "feedback", "relationship"]
            )
            for kind in kinds:
                for row in [row async for row in records(uow.email, principal, kind)]:
                    await uow.email.delete(principal, kind, row.key, expected_revision=row.revision)
            # A watermark prevents resetting historical learning from immediately
            # relearning the same evidence on the next unchanged refresh.
            for kind in (
                ["style_reset"]
                if scope == "style"
                else ["preferences_reset"]
                if scope == "preferences"
                else ["style_reset", "preferences_reset"]
            ):
                await self._put_data(
                    uow.email,
                    principal,
                    kind,
                    "shared",
                    {"reset_at": self.clock.now().isoformat()},
                )
            await self._bump_profile(uow.email, principal)
        return await self._learning_summary(principal)

    async def _put_data(
        self,
        store: EmailStore,
        principal: Principal,
        kind: str,
        key: str,
        payload: dict[str, object],
    ) -> None:
        old = await store.get(principal, kind, key)
        now = self.clock.now()
        await store.put(
            EmailRecord(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                kind=kind,
                key=key,
                revision=1 if old is None else old.revision + 1,
                payload=payload,
                created_at=now if old is None else old.created_at,
                updated_at=now,
            ),
            expected_revision=0 if old is None else old.revision,
        )

    async def learning_context(
        self, principal: Principal, thread: EmailThread | None
    ) -> dict[str, object]:
        """Assemble bounded owner evidence and a fingerprint of assessment-relevant inputs."""
        async with self.uow_factory() as uow:
            state = await self._learning_state(uow.email, principal)
            feedback = await self._feedback(uow.email, principal)
            examples = [
                row.payload
                async for row in records(uow.email, principal, "style")
                if str(row.payload.get("account_id")) in self.account_servers
                and f"mcp.{self.account_servers[str(row.payload['account_id'])]['read']}.use"
                in principal.scopes
            ]
            relationships = [
                row.payload async for row in records(uow.email, principal, "relationship")
            ]
            subscription_kept = (
                False
                if thread is None
                else await self.subscriptions.protects_from_junk(uow.email, principal, thread)
            )
            shared_memories = (
                [] if thread is None else await self._relationship_evidence(uow, principal, thread)
            )
        correspondents = set() if thread is None else set(addresses(thread.senders))
        weighted_counts: dict[str, float] = {}
        now = self.clock.now()
        for evidence in relationships:
            occurred = datetime.fromisoformat(str(evidence["sent_at"]))
            weight = 0.5 ** (max(0, (now - occurred).total_seconds()) / (180 * 86400))
            for recipient in cast(list[str], evidence["recipients"]):
                if isinstance(recipient, str) and recipient in correspondents:
                    weighted_counts[recipient] = weighted_counts.get(recipient, 0) + weight
        examples.sort(
            key=lambda item: (
                bool(correspondents & set(cast(list[str], item.get("recipients", [])))),
                item.get("authorship") in {"owner_endorsed", "owner_edit_delta"},
                str(item["sent_at"]),
            ),
            reverse=True,
        )
        result: dict[str, object] = {
            "profile_revision": state.profile_revision,
            "paused": state.paused,
            "junk_subscription_kept": subscription_kept,
            "junk_protected_topics": sorted(
                {
                    topic
                    for f in feedback
                    if f.undone_at is None
                    and f.target == "topic"
                    and f.judgment in {"important", "needs_reply"}
                    for topic in f.target_values
                }
            ),
            "owner_feedback": [
                {**item.model_dump(mode="json"), "explanation": (item.explanation or "")[:1000]}
                for item in sorted(feedback, key=lambda value: (value.created_at, str(value.id)))
                if thread is not None and item.undone_at is None and feedback_matches(item, thread)
            ][-12:],
            "reply_partner_counts": weighted_counts,
            "shared_memories": [
                {
                    **item,
                    "statement": str(item["statement"])[:1000],
                    "truncated": len(str(item["statement"])) > 1000,
                }
                for item in shared_memories[:5]
            ],
            "style_examples": examples[:5],
            "style_summary": (
                "Learn phrasing and structure from these attributed examples; "
                "facts and decisions remain specific to their source thread."
            ),
        }
        relevant = {
            "owner_feedback": result["owner_feedback"],
            "shared_memories": result["shared_memories"],
            "relationships": sorted(
                (
                    json.dumps(item, sort_keys=True)
                    for item in relationships
                    if correspondents.intersection(cast(list[str], item["recipients"]))
                ),
            ),
        }
        if result["junk_protected_topics"]:
            relevant["junk_protected_topics"] = result["junk_protected_topics"]
        result["assessment_context"] = hashlib.sha256(
            json.dumps(relevant, sort_keys=True).encode()
        ).hexdigest()
        return result

    async def _archive_observed_in(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        thread: EmailThread,
        normalized: dict[str, object],
        source_session_id: UUID,
        run: Run | None,
    ) -> EmailArchiveOperation | None:
        """Settle uncertainty only from complete, later provider receipts in this refresh."""
        operation = thread.archive_operation
        if operation is None or operation.status != "uncertain" or run is None:
            return operation
        if source_session_id != run.session_id or not normalized.get("complete"):
            return operation
        read_server = self.account_servers[thread.account_id]["read"]
        if not {"email.read", f"mcp.{read_server}.use"} <= principal.scopes:
            return operation
        task = await read_value(uow.email, principal, "task", str(run.id), EmailTask)
        session = await uow.sessions.get(run.session_id, principal)
        if (
            task is None
            or task.kind != "refresh"
            or task.session_id != run.session_id
            or thread.account_id not in task.account_ids
            or session.metadata.get("email_operational") is not True
            or session.metadata.get("email_account_servers") != self.account_servers
        ):
            return operation
        prior_task = await read_value(
            uow.email, principal, "task", str(operation.run_id), EmailTask
        )
        consent = None if prior_task is None else prior_task.archive_consent
        if (
            prior_task is None
            or prior_task.kind != "archive"
            or consent is None
            or prior_task.id != operation.operation_id
            or prior_task.thread_id != thread.id
            or consent.tenant_id != principal.tenant_id
            or consent.principal_id != principal.principal_id
            or consent.account_id != thread.account_id
            or consent.provider_thread_id != thread.provider_thread_id
            or consent.archived != operation.target_archived
            or consent.spam != operation.target_spam
        ):
            return operation
        try:
            prior_run = await uow.runs.get(operation.run_id, principal)
        except NotFoundError:
            return operation
        if prior_run.status not in TERMINAL_RUN_STATUSES:
            return operation
        call_id = "email-" + hashlib.sha256(f"{operation.run_id}:archive".encode()).hexdigest()[:32]
        writes = [
            item
            for item in await uow.invocations.list_for_run(operation.run_id, principal)
            if item.call_id == call_id
            and item.tool_name == consent.tool_name
            and item.normalized_arguments == consent.arguments
            and item.effect_sent_at is not None
        ]
        if len(writes) != 1:
            return operation
        # Starting after the final write receipt excludes reads already in flight
        # when Gmail accepted (or may have accepted) the mutation.
        written_at = max(writes[0].updated_at, cast(datetime, writes[0].effect_sent_at))
        reads = {
            item.call_id: item for item in await uow.invocations.list_for_run(run.id, principal)
        }
        events = {
            event.sequence: event
            for event in await uow.events.list_after(
                run.session_id, 0, principal, run_id=run.id, created_at_or_after=written_at
            )
            if event.event_type == "tool.call.completed"
        }
        raw_messages = normalized.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return operation
        labels: dict[str, list[str]] = {}
        for raw in raw_messages:
            if not isinstance(raw, dict) or raw.get("_header_session_id") != str(run.session_id):
                return operation
            sequence = raw.get("_header_event_sequence")
            event = events.get(sequence) if type(sequence) is int else None
            read = None if event is None else reads.get(str(event.payload.get("call_id")))
            page = None if read is None else read.structured_result
            if (
                read is None
                or event is None
                or read.status is not ToolInvocationStatus.SUCCEEDED
                or read.session_id != run.session_id
                or read.created_at <= written_at
                or event.created_at <= written_at
                or read.server_id != read_server
                or read.tool_name != f"mcp.{read_server}.get_thread_page"
                or event.payload.get("name") != read.tool_name
                or (read.normalized_arguments or {}).get("thread_id") != thread.provider_thread_id
                or page is None
                or page.get("source_changed")
                or page.get("thread_id") != thread.provider_thread_id
                or page.get("history_id") != normalized.get("history_id")
                or type(page.get("total_messages")) is not int
                or page.get("total_messages") != len(raw_messages)
                or not isinstance(page.get("messages"), list)
            ):
                return operation
            matching = [
                item
                for item in page["messages"]
                if isinstance(item, dict) and item.get("id") == raw.get("id")
            ]
            if (
                len(matching) != 1
                or matching[0].get("thread_id") != thread.provider_thread_id
                or matching[0].get("label_ids") != raw.get("label_ids")
                or not isinstance(raw.get("label_ids"), list)
                or not all(isinstance(label, str) for label in raw["label_ids"])
                or raw.get("id") in labels
            ):
                return operation
            labels[str(raw["id"])] = raw["label_ids"]
        observed_inbox = any("INBOX" in value for value in labels.values())
        if observed_inbox == operation.target_archived:
            return operation
        if operation.target_spam and (
            any("SPAM" in value for value in labels.values()) != operation.target_archived
        ):
            return operation
        return operation.model_copy(update={"status": "completed", "error": None})

    async def import_thread(
        self,
        principal: Principal,
        account_id: str,
        normalized: dict[str, object],
        source_session_id: UUID,
        *,
        run: Run | None = None,
        lease: WorkerLease | None = None,
        observed_at: datetime | None = None,
        budget_held: bool = False,
        learn_history: bool = True,
        reply_partners: set[str] | None = None,
    ) -> EmailThread:
        """Persist one fully identified provider observation; never synthesize evidence time."""
        if account_id not in self.account_servers or normalized.get("source_changed"):
            raise ConflictError("email source changed or account is unavailable")
        provider_id = str(normalized.get("thread_id", ""))
        raw_messages = normalized.get("messages")
        if not provider_id or not isinstance(raw_messages, list):
            raise ValueError("email thread identity is incomplete")
        messages: list[EmailMessage] = []
        for raw in raw_messages:
            if (
                not isinstance(raw, dict)
                or not raw.get("id")
                or raw.get("thread_id") != provider_id
            ):
                raise ValueError("email message identity does not match its thread")
            sent_at = datetime.fromtimestamp(int(str(raw["internal_date"])) / 1000, tz=UTC)

            def parsed(field: str, raw: dict[str, Any] = raw) -> list[str]:
                """Normalize one provider address header for stable source comparison."""
                value = raw.get(field, "")
                return addresses([address for _, address in getaddresses([str(value)]) if address])

            attachments = [
                EmailAttachment.model_validate(item)
                for item in raw.get("attachments", [])
                if isinstance(item, dict)
            ]
            messages.append(
                EmailMessage(
                    id=str(raw["id"]),
                    sender=str(raw.get("from", "")),
                    to=parsed("to"),
                    cc=parsed("cc"),
                    subject=str(raw.get("subject", "")),
                    body=str(raw.get("body", "")),
                    reader_html=str(raw.get("reader_html", "")),
                    body_offset=int(raw.get("body_offset", 0)),
                    sent_at=sent_at,
                    complete=bool(raw.get("body_complete"))
                    and bool(raw.get("headers_complete"))
                    and not raw.get("body_offset", 0),
                    attachments=attachments,
                    reply_to=parsed("reply_to"),
                    message_id_header=str(raw.get("message_id_header", "")) or None,
                    in_reply_to=str(raw.get("in_reply_to", "")) or None,
                    references=str(raw.get("references", "")).split(),
                    labels=list(raw.get("label_ids", [])),
                    direction="sent" if raw.get("direction") == "sent" else "received",
                    sender_check=raw["sender_check"]
                    if raw.get("sender_check") in {"pass", "fail"}
                    else "none",
                )
            )
        messages.sort(key=lambda item: (item.sent_at, item.id))
        # Like labels, Gmail's sender check is mailbox metadata, not content (ADR-0165).
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "messages": [
                        message.model_dump(mode="json", exclude={"sender_check", "reader_html"})
                        for message in messages
                    ],
                    "complete": normalized.get("complete", False),
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        complete = bool(normalized.get("complete")) and all(
            message.complete for message in messages
        )
        in_inbox = any("INBOX" in message.labels for message in messages)
        in_spam = any("SPAM" in message.labels for message in messages)
        source_key = hashlib.sha256(f"{account_id}:{provider_id}".encode()).hexdigest()
        now = self.clock.now()
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            if await uow.email.get(principal, "excluded_source", source_key) is not None:
                raise ConflictError("this email source is excluded from learning and retention")
            index = await uow.email.get(principal, "thread_source", source_key)
            previous = (
                None
                if index is None
                else await read_value(
                    uow.email, principal, "thread", str(index.payload["thread_id"]), EmailThread
                )
            )
            if previous is not None:
                # An unswept expired body is not current content; the fetched copy replaces it.
                previous = retained_thread(previous, body_cutoff(now))
            archive_operation = (
                None
                if previous is None
                else await self._archive_observed_in(
                    uow, principal, previous, normalized, source_session_id, run
                )
            )
            # An uncertain Not spam that a fresh read now confirms is the owner's verdict.
            restored_from_spam = (
                archive_operation is not None
                and archive_operation.status == "completed"
                and archive_operation.target_spam
                and not archive_operation.target_archived
            )
            if previous is not None and (
                previous.source_fingerprint == fingerprint
                or (
                    previous.complete == complete
                    and [
                        message.model_dump(exclude={"labels", "sender_check", "reader_html"})
                        for message in previous.messages
                    ]
                    == [
                        message.model_dump(exclude={"labels", "sender_check", "reader_html"})
                        for message in messages
                    ]
                )
            ):
                # Keep legacy label-bearing fingerprints stable: assessments and
                # semantic evidence are keyed to that existing content identity.
                updated = previous.model_copy(
                    update={
                        "messages": messages,
                        "in_inbox": in_inbox,
                        "in_spam": in_spam,
                        "archive_operation": archive_operation,
                        "spam_cleared": previous.spam_cleared or restored_from_spam,
                        "assessment_version": ""
                        if any(
                            before.sender_check != after.sender_check
                            for before, after in zip(previous.messages, messages, strict=True)
                        )
                        else previous.assessment_version,
                    }
                )
                known = updated.arrival
                # Mail cached by a historical import has no arrival. Its first live
                # observation starts one while its content still awaits assessment,
                # under the rule that admits newly read mail below.
                first_seen = (
                    known is None
                    and observed_at is not None
                    and not updated.assessment_version
                    and bool(messages)
                    and messages[-1].direction == "received"
                    and messages[-1].sent_at >= now - timedelta(days=7)
                    and in_inbox
                )
                if observed_at is not None and (known is not None or first_seen):
                    feedback = await self._feedback(uow.email, principal)
                    expedited = self.triage_mode != EmailTriageMode.OFF and expedite_thread(
                        updated, reply_partners or set(), feedback
                    )
                    arrival = known or EmailArrival(
                        id=uuid5(updated.id, messages[-1].id),
                        message_id=messages[-1].id,
                        received_at=messages[-1].sent_at,
                        discovered_at=observed_at,
                        expedited=expedited,
                    )
                    arrival = arrival.model_copy(
                        update={
                            "expedited": expedited,
                            "budget_held": budget_held and arrival.assessed_at is None,
                        }
                    )
                    updated = updated.model_copy(update={"arrival": arrival})
                    if known is None:
                        # The receipt lives in this session, so an owner action
                        # times itself here even if the import's session is gone.
                        updated = updated.model_copy(
                            update={
                                "source_session_ids": [
                                    *(
                                        s
                                        for s in updated.source_session_ids
                                        if s != source_session_id
                                    ),
                                    source_session_id,
                                ]
                            }
                        )
                    if arrival.assessed_at is None:
                        if expedited:
                            updated = updated.model_copy(
                                update={
                                    "reason": TRIAGE_BUDGET_HELD_REASON
                                    if budget_held
                                    else TRIAGE_QUEUED_REASON
                                }
                            )
                        elif updated.reason in {TRIAGE_BUDGET_HELD_REASON, TRIAGE_QUEUED_REASON}:
                            # The nomination is gone; so is the wait only it explained.
                            updated = updated.model_copy(
                                update={"reason": EmailThread.model_fields["reason"].default}
                            )
                    if known is None:
                        await self._discovered(uow, updated, arrival, source_session_id, run, lease)
                    updated = await self._mark_important(
                        uow, updated, feedback, source_session_id, run, lease, "mailbox_change"
                    )
                if previous == updated:
                    if learn_history:
                        await self._learn_history(
                            uow.email, principal, previous, automatic=run is not None
                        )
                    return previous
                await save_value(uow.email, principal, "thread", str(updated.id), updated, now)
                return updated
            thread = EmailThread(
                id=self.ids.new_id() if previous is None else previous.id,
                account_id=account_id,
                provider_thread_id=provider_id,
                subject=messages[-1].subject if messages else "Removed conversation",
                senders=list(
                    dict.fromkeys(
                        message.sender for message in messages if message.direction == "received"
                    )
                ),
                updated_at=max((message.sent_at for message in messages), default=now),
                revision=1 if previous is None else previous.revision + 1,
                own_reply_floor=None
                if previous is None
                else own_reply_floor(previous, messages, complete),
                draft_id=None if previous is None else previous.draft_id,
                session_id=None if previous is None else previous.session_id,
                complete=complete,
                messages=messages,
                source_fingerprint=fingerprint,
                last_accessed_at=now,
                in_inbox=in_inbox,
                in_spam=in_spam,
                spam_cleared=previous is not None and (previous.spam_cleared or restored_from_spam),
                archive_operation=archive_operation,
                source_session_ids=list(
                    dict.fromkeys(
                        [
                            *([] if previous is None else previous.source_session_ids),
                            source_session_id,
                        ]
                    )
                ),
                summary="Assessment pending"
                if messages
                else "Conversation removed from the account",
            )
            if (
                observed_at is not None
                and messages
                and messages[-1].direction == "received"
                and messages[-1].sent_at >= now - timedelta(days=7)
                and in_inbox
            ):
                feedback = await self._feedback(uow.email, principal)
                latest = messages[-1]
                previous_arrival = previous.arrival if previous is not None else None
                # An older inbound message can become newest again after deletion.
                # Bind its measurement to the retained local thread, including across retries.
                arrival = EmailArrival(
                    id=uuid5(thread.id, latest.id),
                    message_id=latest.id,
                    received_at=latest.sent_at,
                    discovered_at=observed_at,
                    expedited=self.triage_mode != EmailTriageMode.OFF
                    and expedite_thread(thread, reply_partners or set(), feedback),
                    budget_held=budget_held,
                )
                if previous_arrival and previous_arrival.message_id == latest.id:
                    arrival = arrival.model_copy(
                        update={
                            "discovered_at": previous_arrival.discovered_at,
                            "important_at": previous_arrival.important_at,
                        }
                    )
                thread = thread.model_copy(
                    update={
                        "arrival": arrival,
                        "reason": (
                            TRIAGE_BUDGET_HELD_REASON if budget_held else TRIAGE_QUEUED_REASON
                        )
                        if arrival.expedited
                        else thread.reason,
                    }
                )
                # Older pages enrich the conversation. Preserve the rating while its
                # newest evidence remains identical and accessible in the expanded page.
                if (
                    previous
                    and previous_arrival
                    and previous_arrival.id == arrival.id
                    and normalized.get("newest_first")
                    and previous.messages
                    and previous.messages[-1].model_dump(exclude={"labels", "reader_html"})
                    == latest.model_dump(exclude={"labels", "reader_html"})
                    and previous_arrival.assessed_at
                    and not thread.in_spam
                ):
                    prior = await uow.email.get(principal, "assessment", str(thread.id))
                    quotes = prior.payload.get("supported_evidence") if prior else None
                    if (
                        prior
                        and prior.payload.get("grounded")
                        and isinstance(quotes, list)
                        and quotes
                        and all(
                            isinstance(quote, str)
                            and (quote in latest.body or quote in latest.subject)
                            for quote in quotes
                        )
                    ):
                        first_start = previous_arrival.assessment_started_at
                        thread = thread.model_copy(
                            update={
                                **{
                                    field: getattr(previous, field)
                                    for field in (
                                        "summary",
                                        "reason",
                                        "priority",
                                        "topics",
                                        "suspected_spam",
                                        "attention_expires_at",
                                        "profile_revision",
                                        "assessment_version",
                                        "reply_blocked_reason",
                                    )
                                },
                                # The reply the kept assessment asked for, under the
                                # rule that assessment applied: a reply needs the
                                # whole thread, so the request returns with it.
                                "needs_reply": prior.payload.get("needs_reply") is True
                                and thread.complete,
                                "dismissed_revision": thread.revision
                                if previous.dismissed_revision == previous.revision
                                else None,
                                "arrival": arrival.model_copy(
                                    update={
                                        "assessed_at": previous_arrival.assessed_at,
                                        "assessment_started_at": first_start,
                                        "budget_held": False,
                                    }
                                ),
                            }
                        )
                if previous_arrival is None or previous_arrival.id != arrival.id:
                    await self._discovered(uow, thread, arrival, source_session_id, run, lease)
                thread = await self._mark_important(
                    uow, thread, feedback, source_session_id, run, lease, "discovery"
                )
            elif (
                observed_at is None
                and previous is not None
                and previous.arrival is not None
                and messages
                and messages[-1].id == previous.arrival.message_id
            ):
                # A historical import observes nothing new. While the arrival's
                # message is still the newest, its measured wait goes on, as it
                # does when an older message is removed.
                waiting = previous.arrival.expedited and previous.arrival.assessed_at is None
                thread = thread.model_copy(
                    update={
                        "arrival": previous.arrival,
                        "reason": previous.reason
                        if waiting
                        and previous.reason in {TRIAGE_BUDGET_HELD_REASON, TRIAGE_QUEUED_REASON}
                        else thread.reason,
                    }
                )
            if thread.draft_id is not None:
                draft = await read_value(
                    uow.email, principal, "draft", str(thread.draft_id), EmailDraft
                )
                if draft is not None and draft.status not in {
                    EmailDraftStatus.SENT,
                    EmailDraftStatus.UNCERTAIN,
                }:
                    # A claimed send belongs to its worker: it may already have
                    # crossed the provider boundary before a requeue, so its own
                    # recovery and freshness checks settle it (ADR-0279).
                    if draft.send_claim_id is None:
                        await self._cancel_obsolete_send(uow, principal, draft)
                    update: dict[str, Any] = {"stale": True}
                    if draft.status is EmailDraftStatus.SENDING and draft.send_claim_id is None:
                        # The parked one-press send was just cancelled; no worker
                        # will run to return the draft, so return it here (ADR-0279).
                        update.update(
                            status=EmailDraftStatus.READY,
                            run_id=None,
                            approval_id=None,
                            send_undo_until=None,
                        )
                    await save_value(
                        uow.email,
                        principal,
                        "draft",
                        str(draft.id),
                        draft.model_copy(update=update),
                        now,
                    )
            await save_value(uow.email, principal, "thread", str(thread.id), thread, now)
            await self._put_data(
                uow.email,
                principal,
                "thread_source",
                source_key,
                {
                    "thread_id": str(thread.id),
                    "observed_message_ids": sorted(
                        {message.id for message in messages} | set()
                        if index is None
                        else {message.id for message in messages}
                        | set(cast(list[str], index.payload.get("observed_message_ids", [])))
                    ),
                },
            )
            if learn_history:
                await self._learn_history(uow.email, principal, thread, automatic=run is not None)
            return thread

    async def _discovered(
        self,
        uow: RepositoryUnitOfWork,
        thread: EmailThread,
        arrival: EmailArrival,
        session_id: UUID,
        run: Run | None,
        lease: WorkerLease | None,
    ) -> None:
        """Record the receipt that starts an arrival's measured wait."""
        await uow.events.append(
            NewEvent(
                session_id=session_id,
                run_id=run.id if run else None,
                event_type="email.triage.discovered",
                actor_type="application",
                payload={
                    "arrival_id": str(arrival.id),
                    "account_id": thread.account_id,
                    "mode": self.triage_mode,
                    "received_at": arrival.received_at.isoformat(),
                    "discovered_at": arrival.discovered_at.isoformat(),
                    "expedited": arrival.expedited,
                    "budget_held": arrival.budget_held,
                },
            ),
            lease=lease,
        )

    async def _learn_history(
        self,
        store: EmailStore,
        principal: Principal,
        thread: EmailThread,
        *,
        automatic: bool = False,
    ) -> None:
        """Learn eligible owner-authored Sent evidence without duplicating source contributions."""
        if not any(message.direction == "sent" and message.complete for message in thread.messages):
            # Nothing here can teach style or correspondence; skip the draft scans.
            return
        state = await self._learning_state(store, principal)
        if state.paused:
            return
        account = await read_value(store, principal, "account", thread.account_id, EmailAccount)
        if account is None or account.email_address is None:
            return
        owned = set(addresses(account.verified_addresses or [account.email_address]))
        drafts = [
            EmailDraft.model_validate(row.payload)
            async for row in records(store, principal, "draft_revision")
        ]
        drafts.extend(
            [
                EmailDraft.model_validate(row.payload)
                async for row in records(store, principal, "draft")
            ]
        )
        generated = {draft_body_fingerprint(draft.body) for draft in drafts if draft.body}
        generated.update(
            [
                str(row.payload["body_digest"])
                async for row in records(store, principal, "draft_lineage")
            ]
        )
        style_reset = await store.get(principal, "style_reset", "shared")
        preferences_reset = await store.get(principal, "preferences_reset", "shared")
        changed = False
        for message in thread.messages:
            if (
                (
                    automatic
                    and message.sent_at < self.clock.now() - timedelta(days=EMAIL_HISTORY_DAYS)
                )
                or message.direction != "sent"
                or not message.complete
                or not owned.intersection(addresses([message.sender]))
            ):
                continue
            digest = draft_body_fingerprint(message.body)
            if digest in generated:
                continue
            recipients = [
                address for address in addresses([*message.to, *message.cc]) if address not in owned
            ]
            if not recipients:
                continue
            lines: list[str] = []
            for line in message.body.splitlines():
                if re.match(
                    r"^(On .+wrote:|From:|[-_]{2,}|Sent from my |Begin forwarded message:)",
                    line,
                    re.IGNORECASE,
                ):
                    break
                if not line.lstrip().startswith(">"):
                    lines.append(line)
            excerpt = "\n".join(lines).strip()[:2000]
            if len(excerpt) < 15 or any(
                token in excerpt.casefold()
                for token in ("unsubscribe", "automatic reply", "out of office")
            ):
                continue
            key = hashlib.sha256(f"{thread.account_id}:{message.id}".encode()).hexdigest()
            data = {
                "account_id": thread.account_id,
                "thread_id": str(thread.id),
                "message_id": message.id,
                "sent_at": message.sent_at.isoformat(),
                "recipients": recipients,
                "excerpt": excerpt,
                "authorship": "historical_sent_attributed",
                "independent": True,
            }
            if (
                style_reset is None or message.sent_at > style_reset.updated_at
            ) and await store.get(principal, "style", key) is None:
                await self._put_data(store, principal, "style", key, data)
                changed = True
            relationship_key = hashlib.sha256(
                f"{thread.account_id}:{thread.provider_thread_id}".encode()
            ).hexdigest()
            if (
                preferences_reset is None or message.sent_at > preferences_reset.updated_at
            ) and await store.get(principal, "relationship", relationship_key) is None:
                await self._put_data(
                    store,
                    principal,
                    "relationship",
                    relationship_key,
                    {key: value for key, value in data.items() if key != "excerpt"},
                )
                changed = True
        await self._prune_styles(store, principal)
        if changed:
            await self._bump_profile(store, principal)

    async def _prune_styles(self, store: EmailStore, principal: Principal) -> None:
        examples = [row async for row in records(store, principal, "style")]
        examples.sort(
            key=lambda row: (
                row.payload.get("authorship") in {"owner_endorsed", "owner_edit_delta"},
                str(row.payload["sent_at"]),
            ),
            reverse=True,
        )
        recipient_counts: dict[str, int] = {}
        kept = 0
        for example in examples:
            recipient = cast(list[str], example.payload["recipients"])[0]
            if kept >= 500 or recipient_counts.get(recipient, 0) >= 10:
                await store.delete(
                    principal, "style", example.key, expected_revision=example.revision
                )
            else:
                kept += 1
                recipient_counts[recipient] = recipient_counts.get(recipient, 0) + 1

    async def _mark_important(
        self,
        uow: RepositoryUnitOfWork,
        thread: EmailThread,
        feedback: list[EmailFeedback],
        session_id: UUID,
        run: Run | None,
        lease: WorkerLease | None,
        cause: str,
    ) -> EmailThread:
        """Record the first server-visible Important membership for this inbound message."""
        arrival = thread.arrival
        now = self.clock.now()
        if (
            arrival is None
            or arrival.important_at is not None
            or not apply_feedback(thread, feedback, now=now).in_important()
        ):
            return thread
        # A run's own session exists. An owner action names the thread's source
        # sessions, which the owner may since have deleted: the placement then
        # stands on the arrival record, and the timing event goes to the newest
        # source session that survives, or nowhere when none does.
        sessions = (
            [session_id]
            if run is not None
            else list(dict.fromkeys([session_id, *reversed(thread.source_session_ids)]))
        )
        for candidate in sessions:
            try:
                await uow.events.append(
                    NewEvent(
                        session_id=candidate,
                        run_id=run.id if run else None,
                        event_type="email.triage.important",
                        actor_type="application",
                        payload={
                            "account_id": thread.account_id,
                            "cause": cause,
                            "arrival_id": str(arrival.id),
                            "mode": self.triage_mode,
                            "received_at": arrival.received_at.isoformat(),
                            "discovered_at": arrival.discovered_at.isoformat(),
                            "assessment_started_at": arrival.assessment_started_at.isoformat()
                            if arrival.assessment_started_at
                            else None,
                            "important_at": now.isoformat(),
                            "elapsed_ms": int((now - arrival.received_at).total_seconds() * 1000),
                        },
                    ),
                    lease=lease,
                )
            except NotFoundError:
                if run is not None:
                    raise
                continue
            break
        return thread.model_copy(
            update={"arrival": arrival.model_copy(update={"important_at": now})}
        )

    async def save_assessment(
        self,
        principal: Principal,
        thread_id: UUID,
        source_revision: int,
        assessment: dict[str, object],
        *,
        run: Run | None = None,
        lease: WorkerLease | None = None,
        junk_pilot: JunkAuthorization | None = None,
    ) -> EmailThread:
        """Validate and save features against the current source and owner-profile revisions."""
        async with self.uow_factory() as uow, uow.email.lock(principal):
            await self._fence(uow, run, lease)
            thread = await self._thread(uow.email, principal, thread_id)
            state = await self._learning_state(uow.email, principal)
            if (
                thread.revision != source_revision
                or assessment.get("profile_revision") != state.profile_revision
            ):
                raise ConflictError(
                    "email source or learning changed during assessment",
                    reason="email_assessment_stale",
                )

            def score(name: str) -> float:
                """Validate one normalized importance feature before saving the assessment."""
                value = assessment.get(name, 0)
                if not isinstance(value, (int, float)) or not 0 <= value <= 1:
                    raise ValueError("email assessment feature is invalid")
                return float(value)

            expiry_value = assessment.get("attention_expires_at")
            expires_at = None
            if expiry_value is not None:
                if isinstance(expiry_value, datetime):
                    expires_at = expiry_value
                elif isinstance(expiry_value, str):
                    expires_at = datetime.fromisoformat(expiry_value)
                else:
                    raise ValueError("email attention expiry is invalid")
                if expires_at.tzinfo is None or expires_at.utcoffset() is None:
                    raise ValueError("email attention expiry requires a timezone")
                expires_at = expires_at.astimezone(UTC)

            content = score("content_importance")
            relationship = score("relationship_importance")
            senders = set(addresses(thread.senders))
            replies = 0.0
            async for row in records(uow.email, principal, "relationship"):
                if senders.intersection(cast(list[str], row.payload["recipients"])):
                    age = max(
                        0,
                        (
                            self.clock.now() - datetime.fromisoformat(str(row.payload["sent_at"]))
                        ).total_seconds(),
                    )
                    replies += 0.5 ** (age / (180 * 86400))
            memory_evidence = await self._relationship_evidence(uow, principal, thread)
            admitted_ids = {str(item["id"]) for item in memory_evidence}
            proposed_ids = assessment.get("relationship_memory_ids", [])
            if not isinstance(proposed_ids, list) or not all(
                isinstance(item, str) for item in proposed_ids
            ):
                raise ValueError("relationship memory references are malformed")
            supported = bool(admitted_ids.intersection(proposed_ids))
            relationship = min(relationship, 1.0 if supported else min(1.0, replies / 5))
            if assessment.get("junk_bypassed"):
                if assessment.get("junk_pilot_policy") and junk_pilot is None:
                    raise JunkPilotUnavailableError("email junk pilot authorization is missing")
                subscription_kept = await self.subscriptions.protects_from_junk(
                    uow.email, principal, thread
                )
                feedback = await self._feedback(uow.email, principal)
                if (
                    thread.spam_cleared
                    or replies > 0
                    or admitted_ids
                    or subscription_kept
                    or any(
                        f.undone_at is None
                        and f.judgment in {"important", "needs_reply"}
                        and feedback_matches(f, thread)
                        for f in feedback
                    )
                ):
                    raise ConflictError(
                        "email protection changed during junk screening",
                        reason="email_assessment_stale",
                    )
            urgency = score("urgency")
            priority = assessment_priority(
                content, relationship, urgency, bulk=bool(assessment.get("bulk"))
            )
            # ADR-0165: protection keyed to an address needs a verified address.
            received = [m for m in thread.messages if m.direction == "received"]
            protected = (replies > 0 or supported) and (
                not received or received[-1].sender_check != "fail"
            )
            suspected_spam = (
                self.subscriptions.enabled
                and assessment.get("spam") is True
                and assessment.get("grounded") is True
                and not thread.spam_cleared
                and not protected
            )
            # ADR-0340: the rating is kept with the assessment, because a new
            # message resets the thread's own rating until it is assessed again.
            assessment = {**assessment, "suspected_spam": suspected_spam, "priority": priority}
            topics = assessment.get("topics", [])
            if (
                not isinstance(topics, list)
                or any(not isinstance(topic, str) for topic in topics)
                or len(topics) > 20
            ):
                raise ValueError("email assessment topics are invalid")
            thread = thread.model_copy(
                update={
                    "summary": str(assessment.get("summary", ""))[:2000],
                    "reason": str(assessment.get("reason", ""))[:2000],
                    "priority": priority,
                    "topics": topics,
                    "needs_reply": assessment.get("needs_reply") is True
                    and thread.complete
                    and bool(thread.messages)
                    and thread.messages[-1].direction != "sent",
                    "reply_blocked_reason": assessment.get("reply_blocked_reason"),
                    "profile_revision": state.profile_revision,
                    "assessment_version": EMAIL_POLICY_VERSION,
                    "attention_expires_at": expires_at,
                    "suspected_spam": suspected_spam,
                }
            )
            feedback = await self._feedback(uow.email, principal)
            if thread.arrival:
                if run and assessment.get("started_at"):
                    await uow.events.append(
                        NewEvent(
                            session_id=run.session_id,
                            run_id=run.id,
                            event_type="email.triage.assessed",
                            actor_type="application",
                            payload={
                                "arrival_id": str(thread.arrival.id),
                                "account_id": thread.account_id,
                                "started_at": str(assessment["started_at"]),
                                "grounded": bool(assessment.get("grounded")),
                                "cost": assessment.get("assessment_cost"),
                                "mode": self.triage_mode,
                            },
                            derivation_key=f"email-assessed:{run.id}:{thread.arrival.id}:{assessment['started_at']}",
                        ),
                        lease=lease,
                    )
                thread = thread.model_copy(
                    update={
                        "arrival": thread.arrival.model_copy(
                            update={
                                "assessed_at": thread.arrival.assessed_at or self.clock.now(),
                                "budget_held": False,
                                "assessment_started_at": thread.arrival.assessment_started_at
                                or (
                                    datetime.fromisoformat(str(assessment["started_at"]))
                                    if assessment.get("started_at")
                                    else None
                                ),
                            }
                        )
                    }
                )
                if run or thread.source_session_ids:
                    thread = await self._mark_important(
                        uow,
                        thread,
                        feedback,
                        run.session_id if run else thread.source_session_ids[-1],
                        run,
                        lease,
                        "assessment",
                    )
            if assessment.get("junk_bypassed") and junk_pilot is not None:
                await admit_pilot(uow.email, principal, thread, junk_pilot, self.clock.now())
            await save_value(
                uow.email, principal, "thread", str(thread.id), thread, self.clock.now()
            )
            await self._put_data(uow.email, principal, "assessment", str(thread.id), assessment)
            return apply_feedback(thread, feedback, now=self.clock.now())

    async def _reply_envelope(
        self, store: EmailStore, principal: Principal, thread: EmailThread
    ) -> tuple[EmailMessage, list[str], list[str]]:
        """Use the same verified envelope for owner and generated compositions."""
        if not thread.complete or not thread.messages:
            raise ConflictError("a reply requires a complete current thread")
        account = await read_value(store, principal, "account", thread.account_id, EmailAccount)
        if account is None or not account.email_address:
            raise ConflictError("verify the sending account before preparing a draft")
        own = set(addresses(account.verified_addresses or [account.email_address]))
        target = thread.messages[-1]
        if target.direction == "sent":
            raise ConflictError("the latest message is already an outgoing reply")
        to = [
            address
            for address in addresses(target.reply_to or [target.sender])
            if address not in own
        ]
        cc = [
            address
            for address in addresses([*target.to, *target.cc])
            if address not in own and address not in to
        ]
        if not to or not target.message_id_header:
            raise ConflictError("the source lacks a verified reply target or Message-ID header")
        return target, to, cc

    async def select_reply(
        self,
        principal: Principal,
        thread_id: UUID,
        *,
        kind: Literal["manual", "veetbot"],
        source_revision: int,
        expected_revision: int | None,
        idempotency_key: str | None = None,
    ) -> EmailDraft:
        """Select a saved composition or start a blank reply, without remote work."""
        require_scope(principal, "email.read")
        require_scope(principal, "email.write")
        digest = hashlib.sha256(
            f"{thread_id}:{kind}:{source_revision}:{expected_revision}".encode()
        ).hexdigest()
        replay_key = (
            None
            if idempotency_key is None
            else hashlib.sha256(f"reply:{idempotency_key}".encode()).hexdigest()
        )
        async with self.uow_factory() as uow, uow.email.lock(principal):
            thread = await self._thread(uow.email, principal, thread_id)
            replay = (
                None
                if replay_key is None
                else await uow.email.get(principal, "draft_edit_replay", replay_key)
            )
            if replay is not None:
                if replay.payload["request_digest"] != digest:
                    raise ConflictError("idempotency key was used for another reply selection")
                previous = await read_value(
                    uow.email,
                    principal,
                    "draft_revision",
                    str(replay.payload["revision_key"]),
                    EmailDraft,
                )
                if previous is None or draft_expired(previous, body_cutoff(self.clock.now())):
                    raise ConflictError("the previous reply revision is no longer retained")
                return previous
            if thread.revision != source_revision:
                raise ConflictError("New mail arrived. Read the conversation before replying.")
            current = (
                None
                if thread.draft_id is None
                else await self._draft(uow.email, principal, thread.draft_id)
            )
            if (None if current is None else current.revision) != expected_revision:
                raise ConflictError(
                    "The draft changed on another device. Refresh before switching."
                )
            if current is not None and current.status not in {
                EmailDraftStatus.READY,
                EmailDraftStatus.FAILED,
                EmailDraftStatus.DISCARDED,
                EmailDraftStatus.SENT,
            }:
                raise ConflictError("Finish the current draft action before switching replies.")
            active = current is not None and current.status not in {
                EmailDraftStatus.DISCARDED,
                EmailDraftStatus.SENT,
            }
            if active and current is not None and current.stale:
                raise ConflictError("Read the new mail and review your reply before switching.")
            target, to, cc = await self._reply_envelope(uow.email, principal, thread)
            assert target.message_id_header is not None
            selected = (
                current if active and current is not None and current.composition == kind else None
            )
            if selected is None and active and current is not None:
                candidates = [
                    EmailDraft.model_validate(row.payload)
                    async for row in records(uow.email, principal, "draft_revision")
                    if row.key.startswith(f"{current.id}:")
                    and ":conflict:" not in row.key
                    and row.payload.get("composition", "veetbot") == kind
                ]
                selected = max(candidates, key=lambda value: value.revision, default=None)
            if selected is None and kind == "veetbot":
                raise NotFoundError("No Veetbot draft exists for this reply.")
            if selected is None:
                selected = EmailDraft(
                    id=self.ids.new_id() if not active or current is None else current.id,
                    thread_id=thread.id,
                    account_id=thread.account_id,
                    source_revision=thread.revision,
                    composition="manual",
                    to=to,
                    cc=cc,
                    subject=target.subject
                    if target.subject.casefold().startswith("re:")
                    else f"Re: {target.subject}",
                    body="",
                    owner_edited=True,
                    session_id=thread.session_id,
                    updated_at=self.clock.now(),
                    in_reply_to=target.message_id_header,
                    references=list(dict.fromkeys([*target.references, target.message_id_header])),
                    provider_thread_id=thread.provider_thread_id,
                    send_tool_name=f"mcp.{self.account_servers[thread.account_id]['send']}.send_message",
                )
            if current is None or selected != current:
                if current is not None:
                    await self._archive_draft(uow.email, principal, current)
                selected = selected.model_copy(
                    update={
                        "revision": current.revision + 1 if active and current is not None else 1,
                        "status": EmailDraftStatus.READY,
                        "run_id": None,
                        "approval_id": None,
                        "send_claim_id": None,
                        "send_undo_until": None,
                        "stale": selected.source_revision != thread.revision,
                        "updated_at": self.clock.now(),
                    }
                )
                await save_value(
                    uow.email, principal, "draft", str(selected.id), selected, self.clock.now()
                )
                await save_value(
                    uow.email,
                    principal,
                    "thread",
                    str(thread.id),
                    thread.model_copy(update={"draft_id": selected.id}),
                    self.clock.now(),
                )
            await self._archive_draft(uow.email, principal, selected)
            if replay_key is not None:
                await self._put_data(
                    uow.email,
                    principal,
                    "draft_edit_replay",
                    replay_key,
                    {
                        "request_digest": digest,
                        "revision_key": f"{selected.id}:{selected.revision:012d}",
                    },
                )
            return selected

    async def save_generated_draft(
        self,
        principal: Principal,
        thread_id: UUID,
        source_revision: int,
        body: str,
        *,
        run_id: UUID,
        instruction: str | None = None,
        run: Run | None = None,
        lease: WorkerLease | None = None,
        attachments: list[DraftAttachment] | None = None,
        expected_draft_revision: int | None = None,
    ) -> EmailDraft:
        if not body.strip() or len(body) > 500_000:
            raise ValueError("generated draft body is empty or too large")
        async with (
            self._prepared_session(principal, thread_id) as prepared,
            self.uow_factory() as uow,
            uow.email.lock(principal),
        ):
            await self._fence(uow, run, lease)
            thread = await self._thread(uow.email, principal, thread_id)
            if (
                thread.revision != source_revision
                or not thread.complete
                or not thread.messages
                # Only automatic proposals obey the assessment's reply abstention.
                # An owner-requested task supplies an instruction, including "".
                or (thread.reply_blocked_reason and instruction is None)
            ):
                raise ConflictError(
                    "a draft requires a complete, current thread and the missing decision"
                )
            target, to, cc = await self._reply_envelope(uow.email, principal, thread)
            assert target.message_id_header is not None
            old = (
                None
                if thread.draft_id is None
                else await read_value(
                    uow.email, principal, "draft", str(thread.draft_id), EmailDraft
                )
            )
            if (
                expected_draft_revision is not None
                and (old.revision if old else 0) != expected_draft_revision
            ):
                if (
                    old is not None
                    and old.revision == expected_draft_revision + 1
                    and old.run_id == run_id
                    and old.composition == "veetbot"
                    and old.status == EmailDraftStatus.READY
                    and not old.owner_edited
                    and not old.stale
                    and old.source_revision == source_revision
                    and old.body == body
                    and old.attachments == (attachments or [])
                    and old.to == to
                    and old.cc == cc
                    and not old.bcc
                    and old.in_reply_to == target.message_id_header
                ):
                    await self.validate_draft_attachments(uow, principal, old)
                    return old
                raise ConflictError(
                    "The draft changed during preparation; your edits are preserved."
                )
            if old is not None and old.status != EmailDraftStatus.DISCARDED and instruction is None:
                return old
            if old is not None and old.status not in {
                EmailDraftStatus.READY,
                EmailDraftStatus.FAILED,
                EmailDraftStatus.DISCARDED,
            }:
                raise ConflictError("finish the current draft action before regenerating")
            session = await self._session_in(uow, principal, thread, prepared)
            new_session = session.id != thread.session_id
            state = await self._learning_state(uow.email, principal)
            draft = EmailDraft(
                id=self.ids.new_id()
                if old is None or old.status == EmailDraftStatus.DISCARDED
                else old.id,
                revision=1
                if old is None or old.status == EmailDraftStatus.DISCARDED
                else old.revision + 1,
                thread_id=thread.id,
                account_id=thread.account_id,
                source_revision=thread.revision,
                profile_revision=state.profile_revision,
                to=to,
                cc=cc,
                subject=target.subject
                if target.subject.casefold().startswith("re:")
                else f"Re: {target.subject}",
                body=body,
                attachments=attachments or [],
                session_id=session.id,
                run_id=run_id,
                updated_at=self.clock.now(),
                in_reply_to=target.message_id_header,
                references=list(dict.fromkeys([*target.references, target.message_id_header])),
                generated_body_digest=hashlib.sha256(body.encode()).hexdigest(),
                provider_thread_id=thread.provider_thread_id,
                send_tool_name=f"mcp.{self.account_servers[thread.account_id]['send']}."
                + ("send_attached_message" if attachments else "send_message"),
            )
            if old is not None:
                await self._archive_draft(uow.email, principal, old)
            if draft.attachments:
                if (
                    self.draft_files is None
                    or sum(item.size_bytes for item in draft.attachments) > DRAFT_ATTACHMENT_BYTES
                ):
                    raise ConflictError(
                        "Draft attachments are unavailable or exceed the size limit."
                    )
                await uow.artifacts.retain_for_email_draft(
                    [
                        item.artifact_id
                        for item in draft.attachments
                        if old is None or item not in old.attachments
                    ],
                    principal,
                    run_id=run_id,
                    session_id=session.id,
                    thread_id=thread.id,
                    now=self.clock.now(),
                )
                await self.draft_files.validate(uow, principal, draft)
            await save_value(uow.email, principal, "draft", str(draft.id), draft, self.clock.now())
            await self._archive_draft(uow.email, principal, draft)
            await save_value(
                uow.email,
                principal,
                "thread",
                str(thread.id),
                thread.model_copy(
                    update={
                        "draft_id": draft.id,
                        "session_id": session.id,
                        "preparation_issue": None,
                    }
                ),
                self.clock.now(),
            )
        try:
            if self.activate_session is not None:
                await self.activate_session(session.id)
        finally:
            # Automatic drafts own a separate session, not the refresh run's.
            # Keep its durable pins but release this otherwise unused roster.
            if new_session and self.release_session_transports is not None:
                await self.release_session_transports(session.id)
        return draft

    async def _fence(
        self, uow: RepositoryUnitOfWork, run: Run | None, lease: WorkerLease | None
    ) -> None:
        if run is None:
            if lease is not None:
                raise ValueError("a fenced email projection requires its run")
            return
        await uow.events.append(
            NewEvent(
                session_id=run.session_id,
                run_id=run.id,
                event_type="email.projection.updated",
                actor_type="runtime",
                payload={},
            ),
            lease=lease,
        )

    async def _relationship_evidence(
        self, uow: RepositoryUnitOfWork, principal: Principal, thread: EmailThread
    ) -> list[dict[str, object]]:
        senders = addresses(thread.senders)
        if not senders:
            return []
        now = self.clock.now()
        candidates = await uow.memories.query(
            RecallQuery(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                current_scope="general",
                text=" ".join(senders),
                budget_tokens=2000,
                max_items=20,
                min_score=0,
                belief_types=[BeliefType.RELATIONSHIP, BeliefType.FACT],
                sensitivity_ceiling=Sensitivity.INTERNAL,
            )
        )
        admitted: list[dict[str, object]] = []
        for belief in candidates:
            if (
                belief.status is not MemoryStatus.ACTIVE
                or belief.valid_from > now
                or (belief.valid_to is not None and belief.valid_to <= now)
                or (belief.expires_at is not None and belief.expires_at <= now)
            ):
                continue
            if not any(
                sender in (belief.subject + " " + belief.statement).casefold() for sender in senders
            ):
                continue
            active_deal = bool(
                re.search(
                    r"(?:active|prospective|potential|likely|considering|diligence).{0,40}(?:invest|deal)|"
                    r"(?:invest|deal).{0,40}(?:discussion|diligence|consider|active)",
                    belief.subject + " " + belief.statement,
                    re.IGNORECASE,
                )
            )
            if (
                belief.authority is MemoryAuthority.INFERRED
                and belief.last_evidence_at < now - timedelta(days=90 if active_deal else 180)
            ):
                continue
            admitted.append(
                {
                    "id": str(belief.id),
                    "subject": belief.subject,
                    "statement": belief.statement,
                    "authority": belief.authority.value,
                    "last_evidence_at": belief.last_evidence_at.isoformat(),
                }
            )
        return admitted

    async def discussion(self, principal: Principal, thread_id: UUID) -> dict[str, object]:
        require_scope(principal, "email.write")
        require_scope(principal, "session.write")
        async with (
            self._prepared_session(principal, thread_id) as prepared,
            self.uow_factory() as uow,
            uow.email.lock(principal),
        ):
            thread = await self._thread(uow.email, principal, thread_id)
            session = await self._session_in(uow, principal, thread, prepared)
            await uow.events.append(
                NewEvent(
                    session_id=session.id,
                    run_id=None,
                    event_type="email.discussion.opened",
                    actor_type="principal",
                    actor_id=principal.principal_id,
                    payload={},
                    derivation_key=f"email-discussion:{session.id}",
                )
            )
            result = thread_summary(thread.model_copy(update={"session_id": session.id}))
        if self.activate_session is not None:
            await self.activate_session(session.id)
        return result

    async def dismiss(
        self,
        principal: Principal,
        thread_id: UUID,
        expected_revision: int,
        *,
        dismissed: bool = True,
    ) -> dict[str, object]:
        """Update revision-scoped handled state without changing mail or learning."""
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            thread = await self._thread(uow.email, principal, thread_id)
            if thread.revision != expected_revision:
                raise ConflictError("the thread changed; review its new content")
            dismissed_revision = thread.revision if dismissed else None
            # The answer is the conversation as every list shows it: the stored
            # thread under the owner's surviving importance feedback.
            feedback = await self._feedback(uow.email, principal)
            if thread.dismissed_revision == dismissed_revision:
                return thread_summary(apply_feedback(thread, feedback, now=self.clock.now()))
            thread = thread.model_copy(update={"dismissed_revision": dismissed_revision})
            if thread.arrival and thread.arrival.important_at is None and thread.source_session_ids:
                thread = await self._mark_important(
                    uow,
                    thread,
                    feedback,
                    thread.source_session_ids[-1],
                    None,
                    None,
                    "owner_restore",
                )
            now = self.clock.now()
            await save_value(uow.email, principal, "thread", str(thread.id), thread, now)
            return thread_summary(apply_feedback(thread, feedback, now=now))

    async def discard_draft(
        self, principal: Principal, draft_id: UUID, expected_revision: int
    ) -> EmailDraft:
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            draft = await self._draft(uow.email, principal, draft_id)
            if draft.revision != expected_revision or draft.status in {
                EmailDraftStatus.SENDING,
                EmailDraftStatus.UNCERTAIN,
            }:
                raise ConflictError("the draft changed or its send is unresolved")
            if draft.status is EmailDraftStatus.DISCARDED:
                return draft
            await self.settle_draft_attachments(uow, principal, draft)
            draft = draft.model_copy(
                update={"status": EmailDraftStatus.DISCARDED, "updated_at": self.clock.now()}
            )
            await save_value(uow.email, principal, "draft", str(draft.id), draft, self.clock.now())
            return draft

    async def exclude_source(
        self, principal: Principal, thread_id: UUID, expected_revision: int
    ) -> dict[str, object]:
        require_scope(principal, "email.write")
        now = self.clock.now()
        async with self.uow_factory() as uow, uow.email.lock(principal):
            thread = await read_value(uow.email, principal, "thread", str(thread_id), EmailThread)
            if thread is None:
                exclusions = [
                    row
                    async for row in records(uow.email, principal, "excluded_source")
                    if row.payload.get("thread_id") == str(thread_id)
                ]
                if not exclusions:
                    raise NotFoundError("email source not found")
                data = exclusions[0].payload
                account_id = str(data["account_id"])
                provider_id = str(data["provider_thread_id"])
                message_ids = frozenset(cast(list[str], data["message_ids"]))
                audit_session_id = UUID(str(data["audit_session_id"]))
                source_key = exclusions[0].key
            else:
                self._authorize_account(principal, thread.account_id)
                if thread.revision != expected_revision:
                    raise ConflictError("the source changed; review it before excluding it")
                if thread.draft_id is not None:
                    draft = await read_value(
                        uow.email, principal, "draft", str(thread.draft_id), EmailDraft
                    )
                    if (
                        draft
                        and draft.status is EmailDraftStatus.SENDING
                        and draft.run_id is not None
                    ):
                        task = await read_value(
                            uow.email, principal, "task", str(draft.run_id), EmailTask
                        )
                        if (
                            task
                            and await uow.runs.active_for_session(task.session_id, principal)
                            is not None
                        ):
                            raise ConflictError(
                                "finish or cancel the active thread run before excluding its source"
                            )
                if (
                    thread.session_id is not None
                    and await uow.runs.active_for_session(thread.session_id, principal) is not None
                ):
                    raise ConflictError(
                        "finish or cancel the active thread run before excluding its source"
                    )
                account_id, provider_id = thread.account_id, thread.provider_thread_id
                message_ids = frozenset(message.id for message in thread.messages)
                audit_session = await self._session_in(uow, principal, None)
                audit_session_id = audit_session.id
                source_key = hashlib.sha256(f"{account_id}:{provider_id}".encode()).hexdigest()
                source_index = await uow.email.get(principal, "thread_source", source_key)
                historical_ids = (
                    set()
                    if source_index is None
                    else set(cast(list[str], source_index.payload.get("observed_message_ids", [])))
                )
                receipts = {
                    str(row.payload["message_id"])
                    async for row in records(uow.email, principal, "semantic_source")
                    if row.payload.get("account_id") == account_id
                    and row.payload.get("provider_thread_id") == provider_id
                }
                message_ids |= frozenset(historical_ids | receipts)
                data = {
                    "account_id": account_id,
                    "provider_thread_id": provider_id,
                    "thread_id": str(thread_id),
                    "message_ids": sorted(message_ids),
                    "audit_session_id": str(audit_session_id),
                    "status": "cleanup_pending",
                }
                await self._put_data(uow.email, principal, "excluded_source", source_key, data)
            self._authorize_account(principal, account_id)
            counts = await uow.session_deletions.erase_email_source(
                principal, account_id, provider_id, message_ids, now
            )
            # Other conversations may contain a proposal derived from this source.
            # Revoke its revision and wording while preserving unrelated file copies.
            for kind in ("draft", "draft_revision"):
                for row in [entry async for entry in records(uow.email, principal, kind)]:
                    proposal = EmailDraft.model_validate(row.payload)
                    remaining_files = [
                        item
                        for item in proposal.attachments
                        if not (
                            item.account_id == account_id and item.source_thread_id == provider_id
                        )
                    ]
                    if len(remaining_files) == len(proposal.attachments):
                        continue
                    if proposal.run_id is not None:
                        await uow.approvals.cancel_for_run(proposal.run_id)
                    await save_value(
                        uow.email,
                        principal,
                        kind,
                        row.key,
                        proposal.model_copy(
                            update={
                                "attachments": remaining_files,
                                "body": "",
                                "stale": True,
                                "revision": proposal.revision + 1
                                if kind == "draft"
                                and proposal.status
                                not in {
                                    EmailDraftStatus.SENDING,
                                    EmailDraftStatus.UNCERTAIN,
                                    EmailDraftStatus.SENT,
                                }
                                else proposal.revision,
                                "approval_id": None,
                                **(
                                    {}
                                    if proposal.status
                                    in {
                                        EmailDraftStatus.SENDING,
                                        EmailDraftStatus.UNCERTAIN,
                                        EmailDraftStatus.SENT,
                                    }
                                    else {
                                        "send_claim_id": None,
                                        "send_undo_until": None,
                                        "status": EmailDraftStatus.READY,
                                    }
                                ),
                                "updated_at": now,
                            }
                        ),
                        now,
                    )
            draft_ids: set[str] = set()
            for row in [row async for row in records(uow.email, principal, "draft")]:
                if row.payload.get("thread_id") == str(thread_id):
                    draft_ids.add(row.key)
                    await uow.email.delete(
                        principal, "draft", row.key, expected_revision=row.revision
                    )
            for kind in ("draft_revision", "draft_lineage", "style", "relationship", "assessment"):
                for row in [row async for row in records(uow.email, principal, kind)]:
                    if row.payload.get("thread_id") == str(thread_id) or (
                        kind == "assessment" and row.key == str(thread_id)
                    ):
                        await uow.email.delete(
                            principal, kind, row.key, expected_revision=row.revision
                        )
            # A saved file's selection names it; the task's record outlives its run.
            for row in [row async for row in records(uow.email, principal, "task")]:
                if row.payload.get("thread_id") == str(thread_id) and row.payload.get("attachment"):
                    task = EmailTask.model_validate(row.payload)
                    await save_value(
                        uow.email,
                        principal,
                        "task",
                        row.key,
                        task.model_copy(update={"attachment": None}),
                        now,
                    )
            for row in [row async for row in records(uow.email, principal, "draft_edit_replay")]:
                if str(row.payload.get("revision_key", "")).split(":")[0] in draft_ids:
                    await uow.email.delete(
                        principal, "draft_edit_replay", row.key, expected_revision=row.revision
                    )
            await self.subscriptions.forget_thread_in(
                uow.email, principal, account_id, provider_id, message_ids
            )
            for kind, key in (
                ("thread", str(thread_id)),
                ("positive_screen", str(thread_id)),
                ("thread_source", source_key),
            ):
                current_record = await uow.email.get(principal, kind, key)
                if current_record is not None:
                    await uow.email.delete(
                        principal, kind, key, expected_revision=current_record.revision
                    )
            await self._bump_profile(uow.email, principal)
        await self._summaries.forget(principal, [str(thread_id)])
        if self.forget_source is not None:
            await self.forget_source(principal, account_id, provider_id, message_ids)
        if self.cleanup_artifacts is not None:
            await self.cleanup_artifacts()
        async with self.uow_factory() as uow, uow.email.lock(principal):
            remaining = await uow.session_deletions.erase_email_source(
                principal, account_id, provider_id, message_ids, now
            )
            status = (
                "cleanup_pending"
                if remaining.get("pending_artifacts", 0)
                or remaining.get("pending_people_cleanup", 0)
                else "erased"
            )
            await self._put_data(
                uow.email, principal, "excluded_source", source_key, {**data, "status": status}
            )
            await uow.events.append(
                NewEvent(
                    session_id=audit_session_id,
                    run_id=None,
                    event_type="email.source.erased",
                    actor_type="principal",
                    actor_id=principal.principal_id,
                    payload={"source_id": source_key, "status": status, "counts": counts},
                    derivation_key=f"email-source-erased:{source_key}:{status}",
                )
            )
        return {
            "source_id": source_key,
            "status": status,
            "pending_artifacts": remaining.get("pending_artifacts", 0),
            "pending_people_cleanup": remaining.get("pending_people_cleanup", 0),
        }

    async def _cache_records(self, principal: Principal, kind: str) -> AsyncIterator[EmailRecord]:
        """Page maintenance scans without retaining a transaction or mutation lock."""
        after: str | None = None
        while True:
            async with self.uow_factory() as uow:
                page = await uow.email.list(principal, kind, after=after, limit=100)
            if not page:
                return
            for row in page:
                yield row
            after = page[-1].key

    async def expire_cache(self, principal: Principal) -> int:
        """Scan outside the lock; recheck each candidate in a short mutation transaction."""
        async for pending in self._cache_records(principal, "draft_attachment_cleanup"):
            try:
                await self.retry_draft_attachment_cleanup(principal, UUID(pending.key))
            except Exception:
                # Keep the durable retry record; independent retention must continue.
                logger.warning("email_draft_attachment_cleanup_deferred")
        cutoff = body_cutoff(self.clock.now())
        removed = 0
        expired: set[str] = set()
        # Each scan reads its records in key order on every pass. A record that
        # cannot be read or erased is put off alone, so it never ends the pass
        # for the records behind it.
        for kind in ("thread", "draft"):
            async for row in self._cache_records(principal, kind):
                try:
                    if kind == "draft" and draft_expired(
                        EmailDraft.model_validate(row.payload), cutoff
                    ):
                        expired.add(row.key)
                    if expired_body(row, cutoff) is None:
                        continue
                    async with self.uow_factory() as uow, uow.email.lock(principal):
                        current = await uow.email.get(principal, kind, row.key)
                        replacement = None if current is None else expired_body(current, cutoff)
                        if replacement is not None:
                            await save_value(
                                uow.email, principal, kind, row.key, replacement, self.clock.now()
                            )
                            removed += 1
                except Exception as error:
                    _retention_deferred("email_cache_retention_deferred", kind, error)
        async for row in self._cache_records(principal, "draft_revision"):
            try:
                if str(row.payload["id"]) not in expired:
                    continue
                async with self.uow_factory() as uow, uow.email.lock(principal):
                    draft = await read_value(
                        uow.email, principal, "draft", str(row.payload["id"]), EmailDraft
                    )
                    current = await uow.email.get(principal, "draft_revision", row.key)
                    if draft is not None and draft_expired(draft, cutoff) and current is not None:
                        await uow.email.delete(
                            principal,
                            "draft_revision",
                            row.key,
                            expected_revision=current.revision,
                        )
                        removed += 1
            except Exception as error:
                _retention_deferred("email_cache_retention_deferred", "draft_revision", error)
        return removed

    async def endorse_style(
        self, principal: Principal, draft_id: UUID, expected_revision: int
    ) -> EmailLearningState:
        """Use an explicitly chosen revision as style evidence, never sent authorship."""
        require_scope(principal, "email.write")
        async with self.uow_factory() as uow, uow.email.lock(principal):
            draft = await self._draft(uow.email, principal, draft_id)
            if draft.revision != expected_revision:
                raise ConflictError("the draft changed; review its wording before endorsing it")
            key = f"endorsed:{draft.id}:{draft.revision}"
            if await uow.email.get(principal, "style", key) is None:
                excerpt = draft.body.strip()[:2000]
                if not excerpt or not draft.to:
                    raise ValueError("a writing example needs wording and a recipient context")
                await self._put_data(
                    uow.email,
                    principal,
                    "style",
                    key,
                    {
                        "account_id": draft.account_id,
                        "thread_id": str(draft.thread_id),
                        "draft_id": str(draft.id),
                        "draft_revision": draft.revision,
                        "sent_at": self.clock.now().isoformat(),
                        "recipients": draft.to,
                        "excerpt": excerpt,
                        "authorship": "owner_endorsed",
                        "independent": False,
                    },
                )
                await self._prune_styles(uow.email, principal)
                await self._bump_profile(uow.email, principal)
            state = await self._learning_state(uow.email, principal)
            return await self._summarize_learning(uow.email, principal, state)
