"""Publish approved PRs and verified repairs from the outbox (ADRs 0281 and 0373).

The tool records the owner's approved proposal in PostgreSQL. This worker runs
in the maintenance role, the only one holding the GitHub key, and publishes each
due draft outside any transaction. Publishing is idempotent, so a draft whose
outcome could not be saved is simply published again and finds its pull request or repair commit.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from uuid import uuid5

from agent_core.application.repair_publication import RepairBranchPublication
from agent_core.domain.code import (
    REPAIR_BRANCH,
    CodeDraft,
    CodeDraftState,
    CodeProposal,
    CodeReceipt,
    draft_digest,
    repair_publication_result_key,
)
from agent_core.domain.errors import ConflictError
from agent_core.domain.events import ProcessEvent
from agent_core.domain.notifications import (
    NOTIFICATION_TITLES,
    NewNotification,
    NotificationKind,
    NotificationPayload,
    NotificationSeverity,
)
from agent_core.ports.cockpit import WidgetRepositoryUnavailableError
from agent_core.ports.code import (
    CodeProposalPublisher,
    EquivalentRepairError,
    PublishedRepairChangedError,
    RepairPreflightUnavailableError,
    RepairWriteUnconfirmedError,
)
from agent_core.ports.determinism import Clock
from agent_core.ports.persistence import UnitOfWorkFactory

logger = logging.getLogger(__name__)

_BATCH = 20
_RETRY_BASE_SECONDS = 15
_RETRY_MAX_SECONDS = 900
_PUBLICATION_ERROR = "publication_error"
_REFUSED = "proposal_refused"
# About four hours at the backoff's cap; then the owner's chat decides what to do.
_MAXIMUM_ATTEMPTS = 20


def _failure_category(error: Exception) -> str:
    """A bounded name for the failure, never its text, which may quote GitHub.

    The same rule as the Cockpit's `_retry_reason`, plus the adapter's refusal.
    """

    if isinstance(error, RepairPreflightUnavailableError):
        return "github_preflight_unavailable"
    if isinstance(error, RepairWriteUnconfirmedError):
        return "branch_unconfirmed"
    if isinstance(error, ConflictError):
        return _REFUSED
    if not isinstance(error, WidgetRepositoryUnavailableError):
        return _PUBLICATION_ERROR
    text = str(error)
    status = re.match(r"GitHub answered ([1-5][0-9]{2}) to ", text)
    if status:
        return f"github_http_{status[1]}"
    if "token" in text.lower():
        return "github_authentication"
    if text.startswith("GitHub did not answer"):
        return "github_unreachable"
    return _PUBLICATION_ERROR


class CodeProposalWorker:
    """Publish due drafts one at a time; each settles or retries on its own."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        publisher: CodeProposalPublisher,
        publication_guard: Callable[[], AbstractAsyncContextManager[bool]] | None = None,
        repair: RepairBranchPublication | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._publisher = publisher
        self._repair = repair
        self._guard = publication_guard
        if repair is not None and publication_guard is None:
            raise ValueError("Repair publication requires an exclusive sweep guard.")

    async def run_once(self) -> int:
        """Attempt every due draft once; return how many became proposed."""

        if self._guard is None:
            return await self._sweep()
        async with self._guard() as acquired:
            return await self._sweep() if acquired else 0

    async def _sweep(self) -> int:
        if self._repair is not None:
            await self._repair.flush_rejections()
        async with self._uow_factory() as uow:
            due = await uow.code_drafts.due_proposals(self._clock.now(), limit=_BATCH)
        proposed = 0
        for draft in due:
            try:
                proposed += await self._attempt(draft)
            except ConflictError:
                # The draft moved while it was publishing. If it is still due, the
                # next pass finds the same branch and pull request.
                logger.info("code_proposal_version_moved", extra={"draft_id": str(draft.id)})
            except Exception:
                logger.exception("code_proposal_settle_failed", extra={"draft_id": str(draft.id)})
        return proposed

    async def _attempt(self, draft: CodeDraft) -> int:
        """Publish one draft and save the outcome; return 1 when it became proposed."""
        proposal = draft.proposal
        if proposal is None:
            logger.warning("code_proposal_missing", extra={"draft_id": str(draft.id)})
            return 0
        try:
            if proposal.branch == REPAIR_BRANCH:
                if self._repair is None:
                    raise WidgetRepositoryUnavailableError("Repair publication is unavailable.")

                def dispatched(guarded: CodeDraft) -> None:
                    nonlocal draft, proposal
                    draft = guarded
                    assert guarded.proposal is not None
                    proposal = guarded.proposal

                sha = await self._repair.publish(draft, dispatched)
                opened = proposal.model_copy(update={"commit_sha": sha, "last_error": None})
            else:
                opened = self._opened(proposal, await self._publisher.publish(draft))
        except EquivalentRepairError as existing:
            if proposal.branch != REPAIR_BRANCH:
                raise
            opened = proposal.model_copy(
                update={"commit_sha": existing.commit_sha, "last_error": "already_present"}
            )
        except PublishedRepairChangedError as changed:
            opened = proposal.model_copy(
                update={
                    "commit_sha": changed.commit_sha,
                    "last_error": "branch_changed",
                }
            )
        except Exception as error:
            category = _failure_category(error)
            reservation = proposal.reserved_ref
            if proposal.branch == REPAIR_BRANCH and category not in (
                _REFUSED,
                "github_preflight_unavailable",
            ):
                # Only the durable ref reservation makes an unknown error ambiguous.
                category = "branch_unconfirmed" if reservation else "github_preflight_unavailable"
            logger.warning(
                "code_proposal_publish_failed",
                extra={"draft_id": str(draft.id), "category": category},
                exc_info=category == _PUBLICATION_ERROR,
            )
            if (
                proposal.branch == REPAIR_BRANCH
                and category != _REFUSED
                and (category == "branch_unconfirmed" or proposal.attempts + 1 >= _MAXIMUM_ATTEMPTS)
            ):
                if category == "github_preflight_unavailable":
                    pending = proposal.model_copy(
                        update={
                            "last_error": category,
                            "attempts": _MAXIMUM_ATTEMPTS,
                            "next_attempt_at": self._clock.now() + timedelta(hours=6),
                        }
                    )
                    await self._save(draft, CodeDraftState.PROPOSING, pending)
                    return 0
                # Stop writing. A delayed lookup can settle an ambiguous ref update
                # without spending another write attempt or sending duplicate alerts.
                pending = proposal.model_copy(
                    update={
                        "last_error": f"ref_waiting:{reservation[0]}:{reservation[1]}"
                        if reservation
                        else "branch_unconfirmed",
                        "attempts": max(proposal.attempts, _MAXIMUM_ATTEMPTS),
                        "next_attempt_at": self._clock.now() + timedelta(hours=6),
                    }
                )
                await self._save(draft, CodeDraftState.PROPOSING, pending)
                return 0
            retried = self._retried(proposal, category)
            # A refusal cannot succeed later, and an outage must not retry forever. The
            # draft goes back to the chat with its reason, and nothing was merged.
            gave_up = category == _REFUSED or retried.attempts >= _MAXIMUM_ATTEMPTS
            state = CodeDraftState.OPEN if gave_up else CodeDraftState.PROPOSING
            await self._save(draft, state, retried)
            return 0
        await self._save(draft, CodeDraftState.PROPOSED, opened)
        return 1

    @staticmethod
    def _opened(proposal: CodeProposal, receipt: CodeReceipt) -> CodeProposal:
        return proposal.model_copy(
            update={
                "last_error": None,
                "commit_sha": receipt.commit_sha,
                "pull_number": receipt.pull_number,
                "pull_url": receipt.pull_url,
            }
        )

    def _retried(self, proposal: CodeProposal, category: str) -> CodeProposal:
        delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2 ** min(proposal.attempts, 16))
        return proposal.model_copy(
            update={
                "attempts": proposal.attempts + 1,
                "next_attempt_at": self._clock.now() + timedelta(seconds=delay),
                "last_error": category,
            }
        )

    async def _save(self, draft: CodeDraft, state: CodeDraftState, proposal: CodeProposal) -> None:
        async with self._uow_factory() as uow:
            await uow.code_drafts.put(
                draft.model_copy(
                    update={
                        "state": state,
                        "proposal": proposal,
                        "version": draft.version + 1,
                        "updated_at": self._clock.now(),
                    }
                ),
                expected_version=draft.version,
            )
            waiting = state == CodeDraftState.PROPOSING and proposal.attempts >= _MAXIMUM_ATTEMPTS
            if proposal.branch == REPAIR_BRANCH and (waiting or state != CodeDraftState.PROPOSING):
                if proposal.last_error == "already_present":
                    reason = "already_present"
                elif proposal.last_error == "branch_changed":
                    reason = "branch_changed"
                elif proposal.commit_sha:
                    reason = "branch_pushed"
                elif proposal.last_error == "github_preflight_unavailable":
                    reason = "branch_waiting"
                elif proposal.last_error == _REFUSED:
                    reason = "branch_blocked"
                else:
                    reason = "branch_unconfirmed"
                now = self._clock.now()
                if not waiting:
                    digest = draft_digest(draft)
                    key = repair_publication_result_key(draft.slug, digest)
                    await uow.process_events.append(
                        ProcessEvent(
                            id=uuid5(draft.id, key),
                            event_type="ops.repair.publication.settled",
                            created_at=now,
                            derivation_key=key,
                            actor_type="operator",
                            actor_id=draft.principal_id,
                            payload={
                                "tenant_id": draft.tenant_id,
                                "principal_id": draft.principal_id,
                                "slug": draft.slug,
                                "digest": digest,
                                "release_id": draft.base_release,
                                "reason": reason,
                                "commit_sha": proposal.commit_sha,
                            },
                        )
                    )
                if (
                    waiting
                    and draft.proposal
                    and draft.proposal.attempts >= _MAXIMUM_ATTEMPTS
                    and draft.proposal.last_error == proposal.last_error
                ):
                    return
                notification_id = uuid5(draft.id, reason) if waiting else draft.id
                dedupe_key = f"ops.repair.publication:{notification_id}"
                kind = NotificationKind.OPS_ALERT
                await uow.notification_outbox.enqueue(
                    NewNotification(
                        id=notification_id,
                        tenant_id=draft.tenant_id,
                        principal_id=draft.principal_id,
                        kind=kind,
                        priority=10,
                        dedupe_key=dedupe_key,
                        payload=NotificationPayload(
                            kind=kind,
                            title=NOTIFICATION_TITLES[kind],
                            notification_id=notification_id,
                            signal="incident_repair",
                            severity=NotificationSeverity.INFO
                            if reason in ("branch_pushed", "already_present")
                            else NotificationSeverity.WARN,
                            reason_code=f"ops.repair.{reason}",
                            release_id=draft.base_release,
                        ),
                        expires_at=now + timedelta(hours=24),
                        next_attempt_at=now,
                        created_at=now,
                    )
                )
