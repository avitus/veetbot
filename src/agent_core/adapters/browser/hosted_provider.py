"""Profile-bound hosted browser provider."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from uuid import UUID

from agent_core.adapters.browser.hosted_sessions import BrowserSessionObservation
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS,
    MAXIMUM_BROWSER_LEASE_SECONDS,
    BrowserAction,
    BrowserActionConsequence,
    BrowserActionContext,
    BrowserActionKind,
    BrowserDispatchConstraint,
    BrowserElement,
    BrowserLease,
    BrowserObservation,
    BrowserObservationExpansion,
    BrowserObservationFacts,
    BrowserProfile,
    BrowserProfileStatus,
    BrowserProviderError,
    BrowserRunState,
    BrowserSnapshot,
    browser_origin,
    normalize_browser_origin,
)
from agent_core.domain.browser_classification import classify_browser_action
from agent_core.domain.browser_diagnostics import browser_phase, browser_phase_call
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_upload import BrowserImageFile
from agent_core.domain.errors import AgentCoreError
from agent_core.domain.tools import ToolExecutionContext
from agent_core.ports.browser import GRANT_NOT_APPLICABLE
from agent_core.ports.browser_sessions import (
    BrowserAcquisitionReleaser,
    BrowserSessionAcquirer,
    BrowserSessionControlPlane,
    BrowserSessionPage,
    expand_browser_session,
    extract_browser_session,
)
from agent_core.ports.browser_upload import BrowserImageSessionUploader

ProfileLoader = Callable[[Principal, UUID], Awaitable[BrowserProfile]]
ProfileSelector = Callable[[ToolExecutionContext], Awaitable[UUID]]
RunStateReader = Callable[[UUID], Awaitable[BrowserRunState]]

logger = logging.getLogger(__name__)

# Upkeep renews a lease this close to expiry (ADR-0127).
# A close or release whose browser stopped but whose state was not kept (ADR-0387).
PROFILE_NOT_SAVED = "tool.browser.profile_not_saved"
_RENEWAL_WINDOW = timedelta(minutes=5)
_RENEWABLE_RUN_STATES = frozenset(
    {BrowserRunState.RUNNING, BrowserRunState.RESUMING, BrowserRunState.AWAITING_APPROVAL}
)
# Failures that mean the service no longer honours, or cannot be asked about,
# the lease itself rather than refusing one request.
_LEASE_FAILURES = frozenset(
    {"tool.browser.profile_unavailable", "tool.browser.provider_unavailable"}
)
# Refusals the runtime gives before it dispatches an action; the lease and its
# action sequence are unchanged. GRANT_NOT_APPLICABLE (ADR-0129) also ends the
# cached observation, so the model must observe again (D16).
_ACTION_REFUSALS = frozenset(
    {
        "tool.browser.needs_user",
        "tool.browser.authentication_required",
        "tool.browser.page_changed",
        "tool.browser.element_not_found",
        "tool.browser.action_not_allowed",
        "tool.browser.url_disallowed",
        GRANT_NOT_APPLICABLE,
    }
)


# A started acquisition may outlive the tool call that began it by at most this
# long from its start: a browser launch and the service's thirty-second account
# check, twice over (ADR-0387).
ACQUISITION_CEILING_SECONDS = 60.0


def _run_attempt_horizon(context: ToolExecutionContext, now: datetime) -> datetime:
    """The deadline a lease owned by this call's run attempt may request.

    `context.deadline_at` bounds only the current tool call; a lease bounded by
    it would expire before the next call and replace the page the run opened.
    """

    horizon = now + timedelta(seconds=MAXIMUM_BROWSER_LEASE_SECONDS)
    if context.run_deadline_at is not None:
        horizon = min(horizon, context.run_deadline_at)
    return max(horizon, context.deadline_at)


# Failures that say nothing of whether the service published a lease: an
# answer the worker could not read, or a status it did not expect. The name is
# still released, never taken for a refusal (ADR-0387).
_PUBLICATION_UNKNOWN = frozenset(
    {"tool.browser.output_invalid", "tool.browser.provider_unavailable"}
)


@dataclass
class _PendingAcquisition:
    """A lease request the run attempt keeps when its tool call ends first (ADR-0387)."""

    scope: tuple[UUID, int]
    task: asyncio.Task[BrowserLease]
    started_at: datetime
    run_deadline_at: datetime | None
    # The name this acquisition was sent under, when the service takes one.
    acquisition_id: str | None
    # The service instance the provider last heard from when it sent the name.
    issued_under: str | None = None
    # How many times the name was sent: a retry follows an answer that was lost.
    sends: list[int] = field(default_factory=lambda: [0])


@dataclass(frozen=True, slots=True)
class _Unanswered:
    """An attempt's acquisitions that ended with no answer; the service may hold a lease.

    A later one may have joined the lease an earlier one started, and every
    name that joined holds it until the last is released, so releasing earlier
    names spares it;
    a reattached attempt hands its earlier names on to be released.
    """

    run_id: UUID
    attempt_number: int
    acquisition_ids: tuple[str, ...]
    started_at: datetime
    # The service instance each name was sent under, in the same order: another
    # instance cannot know what an earlier one did with it (ADR-0387).
    issued_under: tuple[str | None, ...] = ()

    def issued_under_of(self, index: int) -> str | None:
        return self.issued_under[index] if index < len(self.issued_under) else None

    def from_index(self, index: int) -> _Unanswered:
        """The names from `index` on, each still with its own instance."""
        return replace(
            self,
            acquisition_ids=self.acquisition_ids[index:],
            issued_under=tuple(
                self.issued_under_of(at) for at in range(index, len(self.acquisition_ids))
            ),
        )

    def settled_by(self, now: datetime) -> bool:
        # No lease of it can outlive the longest lease lifetime (ADR-0387).
        return now >= self.started_at + timedelta(seconds=MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS)

    def reported_by(self, now: datetime) -> bool:
        # The service reports a failed save for an hour after its browser
        # stopped, which is at most a lease lifetime after it began (ADR-0387).
        return now >= self.started_at + timedelta(
            seconds=2 * MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS
        )


class _OwedReleases:
    """The names a provider's acquisitions were sent under that it still owes (ADR-0387).

    A name is owed once its acquisition ends without an answer the attempt
    adopted: its answer was lost, it was cancelled, or a lease it won was
    never handed to a call. While its attempt may still reattach, its names
    wait in `uncertain`, one attempt at a time, and a newer name of the same
    attempt is added to them. Once that attempt is over they are retired to
    `unreleased`, released by name at each cleanup, and dropped, reported
    not saved, when the service can no longer report their outcome.
    """

    def __init__(self) -> None:
        self.uncertain: _Unanswered | None = None
        self.unreleased: list[_Unanswered] = []

    @property
    def owes(self) -> bool:
        return self.uncertain is not None or bool(self.unreleased)

    def reserves(self, now: datetime) -> bool:
        """Whether a lease of any owed name may still exist on the service."""
        return (self.uncertain is not None and not self.uncertain.settled_by(now)) or any(
            not entry.reported_by(now) for entry in self.unreleased
        )

    def note(self, pending: _PendingAcquisition, acquisition_id: str) -> None:
        """Owe the name of an acquisition that ended without an answer."""
        earlier = self.uncertain
        if earlier is not None and _attempt_of(earlier) == pending.scope:
            # The same attempt again: it may have joined the earlier one's lease.
            # The newest may have published last, so the horizon is its own.
            self.uncertain = replace(
                earlier,
                acquisition_ids=(*earlier.acquisition_ids, acquisition_id),
                started_at=max(earlier.started_at, pending.started_at),
                issued_under=(
                    *(
                        earlier.issued_under_of(index)
                        for index in range(len(earlier.acquisition_ids))
                    ),
                    pending.issued_under,
                ),
            )
            return
        self.retire()
        self.uncertain = _Unanswered(
            pending.scope[0],
            pending.scope[1],
            (acquisition_id,),
            pending.started_at,
            (pending.issued_under,),
        )

    def owe_unadopted(self, pending: _PendingAcquisition, acquisition_id: str) -> None:
        """Owe the release of a lease that was answered but that no call adopted."""
        self.unreleased.append(
            _Unanswered(
                pending.scope[0],
                pending.scope[1],
                (acquisition_id,),
                pending.started_at,
                (pending.issued_under,),
            )
        )

    def retire(self, *, unless: tuple[UUID, int] | None = None) -> None:
        """The attempt is over: its unanswered names are released from now on.

        `unless` is an attempt about to acquire again, whose own names wait
        to be reattached rather than released.
        """
        if self.uncertain is not None and _attempt_of(self.uncertain) != unless:
            self.unreleased.append(self.uncertain)
            self.uncertain = None

    def retire_run(self, run_id: UUID) -> None:
        if self.uncertain is not None and self.uncertain.run_id == run_id:
            self.retire()

    def drop_reported(self, now: datetime) -> bool:
        """Drop releases whose outcome the service can no longer report; whether any were."""
        dropped = any(entry.reported_by(now) for entry in self.unreleased)
        self.unreleased = [entry for entry in self.unreleased if not entry.reported_by(now)]
        return dropped


def _attempt_of(unanswered: _Unanswered) -> tuple[UUID, int]:
    return (unanswered.run_id, unanswered.attempt_number)


class _CleanupReport:
    """What one cleanup pass owes its caller: the last unsaved result, and how to fail.

    A strict pass raises the first failure, or an unsaved result found
    before it in its place; any other pass logs and stops quietly (ADR-0387).
    """

    def __init__(self, *, strict: bool) -> None:
        self.strict = strict
        self.unsaved: BrowserProviderError | None = None

    def not_saved(self, error: BrowserProviderError) -> None:
        logger.warning("browser_profile_not_saved")
        self.unsaved = error

    def give_up(self, error: Exception) -> None:
        """Stop the pass at this failure; a strict pass raises it."""
        if self.strict:
            if self.unsaved is not None:
                raise self.unsaved from error
            raise error

    def finish(self) -> None:
        if self.unsaved is not None and self.strict:
            raise self.unsaved


@dataclass
class _SessionBinding:
    profile_id: UUID
    provider: HostedBrowserProvider
    deadline_at: datetime


class HostedBrowserProvider:
    name = "hosted-playwright"

    def __init__(
        self,
        *,
        principal: Principal,
        profile_id: UUID,
        allowed_origins: tuple[str, ...],
        profiles: ProfileLoader,
        sessions: BrowserSessionControlPlane,
        now: Callable[[], datetime],
        run_state: RunStateReader | None = None,
        acquire_session: BrowserSessionAcquirer | None = None,
    ) -> None:
        normalized = tuple(normalize_browser_origin(origin) for origin in allowed_origins)
        if not normalized or len(set(normalized)) != len(normalized):
            raise ValueError("hosted browser provider requires unique origins")
        self._principal = principal.model_copy(deep=True)
        self._profile_id = profile_id
        self._allowed_origins = normalized
        self._profiles = profiles
        self._sessions = sessions
        self._now = now
        self._run_state = run_state
        self._acquire_session = acquire_session
        self._lease: BrowserLease | None = None
        self._lease_scope: tuple[UUID, int] | None = None
        self._lease_acquired_at: datetime | None = None
        self._run_deadline_at: datetime | None = None
        self._renewal_exhausted = False
        self._sequence = 0
        self._observation: BrowserObservation | None = None
        # ADR-0129: element facts for the cached observation's revision.
        self._facts: BrowserObservationFacts | None = None
        # Leases this provider gave up on but has not yet closed on the service.
        self._unclosed: list[str] = []
        # The run attempt's acquisition while no lease has come back from it yet.
        self._pending: _PendingAcquisition | None = None
        # Names the service may hold a lease by that this provider has no
        # reference to: released once their attempt is over (ADR-0387).
        self._owed = _OwedReleases()
        self._lock = asyncio.Lock()

    @property
    def profile_id(self) -> UUID:
        """The trusted profile this fixed provider will acquire."""
        return self._profile_id

    @property
    def lease_run_id(self) -> UUID | None:
        if self._lease_scope is not None:
            return self._lease_scope[0]
        if self._pending is not None:
            return self._pending.scope[0]
        # An attempt whose acquisition went unanswered may still hold a lease.
        uncertain = self._owed.uncertain
        return None if uncertain is None else uncertain.run_id

    @property
    def owes_reference_close(self) -> bool:
        """Whether a close by lease reference is still owed (ADR-0387)."""
        return bool(self._unclosed)

    @property
    def owes_report(self) -> bool:
        """Whether any name is still owed a release or its unsaved result a report.

        An acquisition whose answer was lost is owed its release even once its
        hour is over, and whether or not its run's state could be read.
        """
        return self._owed.owes

    @property
    def holds_lease(self) -> bool:
        return (
            self._lease is not None
            or bool(self._unclosed)
            or self._pending is not None
            or self._owed.reserves(self._now())
        )

    def allows(self, url: str) -> bool:
        try:
            return browser_origin(url) in self._allowed_origins
        except ValueError:
            return False

    async def bind_execution(self, context: ToolExecutionContext) -> None:
        if not _owns_execution(self._principal, context):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        async with self._lock:
            scope = (context.run_id, context.attempt_number)
            try:
                profile = await self._profiles(self._principal, self._profile_id)
            except (AgentCoreError, OSError) as exc:
                await self._close_locked(strict=False, keep=scope)
                raise BrowserProviderError(
                    "tool.browser.profile_unavailable",
                    retryable=False,
                ) from exc
            await self._require_ready_profile(profile, keep=scope)
            # One lease serves every call of a run attempt while it outlives the
            # call; an expired lease is replaced, and renewal is the upkeep's job.
            if (
                self._lease is not None
                and self._lease_scope == scope
                and self._lease.expires_at >= context.deadline_at
            ):
                return
            await self._refuse_while_the_holder_needs_the_page(context)
            pending = self._pending
            if pending is not None and (pending.scope != scope or _ended_without_lease(pending)):
                await self._drop_pending_locked()
                pending = None
            lease: BrowserLease | None = None
            if pending is not None:
                # The call before this one timed out while this browser was starting.
                with browser_phase("acquisition", "orchestrator"):
                    lease = await self._lease_of(pending)
                if lease.expires_at < context.deadline_at:
                    # The won lease would end within this call; replace it as a held
                    # lease is replaced.
                    self._owe_unadopted_locked(pending, lease)
                    lease = None
                    pending = None
            if pending is None:
                # Close the previous lease, and any given up earlier, before a new
                # acquisition, so the next call starts from a fresh page. This
                # attempt's own unanswered acquisition is not released: the new
                # request reattaches to whatever it left.
                await self._close_locked(keep=scope)
                provider_ref = profile.provider_ref
                assert provider_ref is not None
                now = self._now()
                deadline_at = _run_attempt_horizon(context, now)

                sessions = self._sessions
                acquisition_id = (
                    secrets.token_urlsafe(32)
                    if isinstance(sessions, BrowserAcquisitionReleaser)
                    else None
                )
                # The instance last heard from, read before the name is sent.
                instance = getattr(sessions, "serving_instance", None)
                issued_under = instance if isinstance(instance, str) else None
                sends = [0]

                async def acquire() -> BrowserLease:
                    sends[0] += 1
                    if isinstance(sessions, BrowserAcquisitionReleaser):
                        return await sessions.acquire(
                            profile.id,
                            self._principal,
                            provider_ref,
                            run_id=context.run_id,
                            attempt_number=context.attempt_number,
                            deadline_at=deadline_at,
                            acquisition_id=acquisition_id,
                        )
                    return await sessions.acquire(
                        profile.id,
                        self._principal,
                        provider_ref,
                        run_id=context.run_id,
                        attempt_number=context.attempt_number,
                        deadline_at=deadline_at,
                    )

                task = asyncio.create_task(self._acquire_within_ceiling(acquire, context))
                # An outcome no call waited for is read by the attempt's next call.
                task.add_done_callback(_retrieve)
                pending = _PendingAcquisition(
                    scope, task, now, context.run_deadline_at, acquisition_id, issued_under, sends
                )
                self._pending = pending
                lease = await self._lease_of(pending)
            assert lease is not None
            # The attempt reattached: its lease is known again. Its earlier
            # names are still released, since one may yet be on its way and
            # publish later; the newest name still holds the lease it
            # joined, so releasing an earlier one spares it (ADR-0387).
            if self._owed.uncertain is not None and _attempt_of(self._owed.uncertain) == scope:
                self._owed.retire()
            self._lease = lease
            self._lease_scope = scope
            self._lease_acquired_at = pending.started_at
            self._run_deadline_at = pending.run_deadline_at
            # A run resumed in another process reattaches to its own live lease
            # and continues the action sequence its earlier worker left.
            self._sequence = self._lease.sequence

    async def _acquire_within_ceiling(
        self,
        acquire: Callable[[], Awaitable[BrowserLease]],
        context: ToolExecutionContext,
    ) -> BrowserLease:
        """Run one acquisition for the run attempt, whichever of its calls waits for it."""

        # The ceiling's own expiry surfaces as TimeoutError only once its context
        # exits, so it is caught outside; an inner timeout propagates unchanged.
        ceiling = asyncio.timeout(ACQUISITION_CEILING_SECONDS)
        try:
            async with ceiling:
                if self._acquire_session is None:
                    return await acquire()
                return await self._acquire_session(acquire, context)
        except TimeoutError as error:
            if not ceiling.expired():
                raise
            raise BrowserProviderError(
                "tool.browser.provider_unavailable", retryable=True
            ) from error

    async def _lease_of(self, pending: _PendingAcquisition) -> BrowserLease:
        """Wait for the attempt's acquisition without tying its life to this call.

        A call that is cancelled, as its timeout cancels it, leaves the request
        running for the attempt's next call (ADR-0387). Any other outcome ends it.
        """

        try:
            lease = await asyncio.shield(pending.task)
        except asyncio.CancelledError:
            if pending.task.cancelled() and self._pending is pending:
                self._pending = None
                self._note_unanswered(pending)
            raise
        except BaseException:
            if self._pending is pending:
                self._pending = None
                self._note_unanswered(pending)
            raise
        if self._pending is pending:
            self._pending = None
        return lease

    async def _drop_pending_locked(self) -> None:
        """Stop the kept acquisition and queue any lease it already won for closing."""

        pending = self._pending
        if pending is None:
            return
        pending.task.cancel()
        # The record stays until any lease it won is queued, so a cleanup that is
        # itself cancelled here leaves that lease for the next cleanup to close.
        await asyncio.wait({pending.task})
        if self._pending is pending:
            self._pending = None
        if pending.task.cancelled() or pending.task.exception() is not None:
            self._note_unanswered(pending)
            return
        self._owe_unadopted_locked(pending, pending.task.result())

    def _owe_unadopted_locked(self, pending: _PendingAcquisition, lease: BrowserLease) -> None:
        """Owe the close of a lease no call was ever handed (ADR-0387).

        A lease the service took by name is released by that name, never by
        its reference: a later binding of the same attempt may join that lease,
        and releasing the name then only takes its hold away, where closing
        the reference would end the page the joiner uses. A lease a service
        that took no name answered, as an image rolled back to before named
        acquisitions, is left to its expiry, as before ADR-0387: that image
        hands a resumed worker of the same attempt this very reference, so
        closing it could stop a browser another worker adopted.
        """

        if pending.acquisition_id is not None and lease.acquired_by_name:
            self._owed.owe_unadopted(pending, pending.acquisition_id)

    async def navigate(self, url: str) -> BrowserObservation:
        if not self.allows(url):
            raise BrowserProviderError("tool.browser.url_disallowed", retryable=False)
        async with self._lock:
            lease = self._required_lease()
            try:
                page = await self._sessions.navigate(lease.lease_ref, url)
            except BrowserProviderError as error:
                if error.reason_code in _LEASE_FAILURES:
                    await self._close_locked(strict=False)
                raise
            except Exception:
                await self._close_locked(strict=False)
                raise
            return self._cache_page(page)

    async def observe(self) -> BrowserObservation:
        async with self._lock:
            lease = self._required_lease()
            try:
                page = await self._sessions.observe(lease.lease_ref)
            except BrowserProviderError as error:
                if error.reason_code in _LEASE_FAILURES:
                    await self._close_locked(strict=False)
                raise
            except Exception:
                await self._close_locked(strict=False)
                raise
            return self._cache_page(page)

    async def expand(self, request: BrowserObservationExpansion) -> BrowserObservation:
        async with self._lock:
            lease = self._required_lease()
            try:
                page = await expand_browser_session(self._sessions, lease.lease_ref, request)
            except BrowserProviderError as error:
                if error.reason_code in _LEASE_FAILURES:
                    await self._close_locked(strict=False)
                elif error.reason_code == "tool.browser.page_changed":
                    self._observation = None
                    self._facts = None
                raise
            except Exception:
                await self._close_locked(strict=False)
                raise
            return self._cache_page(page)

    async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
        async with self._lock:
            lease = self._required_lease()
            try:
                page = await extract_browser_session(self._sessions, lease.lease_ref, request)
            except BrowserProviderError as error:
                if error.reason_code in _LEASE_FAILURES:
                    await self._close_locked(strict=False)
                elif error.reason_code == "tool.browser.page_changed":
                    self._observation = None
                    self._facts = None
                raise
            except Exception:
                await self._close_locked(strict=False)
                raise
            return self._cache_page(page)

    async def act(
        self,
        action: BrowserAction,
        *,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        return await self._mutate(action, constraint=constraint)

    async def upload(self, action: BrowserAction, image: BrowserImageFile) -> BrowserObservation:
        return await self._mutate(action, image=image)

    async def _mutate(
        self,
        action: BrowserAction,
        *,
        constraint: BrowserDispatchConstraint | None = None,
        image: BrowserImageFile | None = None,
    ) -> BrowserObservation:
        async with self._lock:
            lease = self._required_lease()
            sequence = self._sequence + 1
            try:
                if image is not None:
                    if not isinstance(self._sessions, BrowserImageSessionUploader):
                        raise BrowserProviderError(
                            "tool.browser.action_not_allowed", retryable=False
                        )
                    page = await self._sessions.upload(
                        lease.lease_ref, action, image, sequence=sequence
                    )
                else:
                    page = (
                        await self._sessions.act(lease.lease_ref, action, sequence=sequence)
                        if constraint is None
                        else await self._sessions.act(
                            lease.lease_ref, action, sequence=sequence, constraint=constraint
                        )
                    )
            except BrowserProviderError as error:
                if error.reason_code in _ACTION_REFUSALS:
                    if error.reason_code in {
                        GRANT_NOT_APPLICABLE,
                        "tool.browser.needs_user",
                        "tool.browser.authentication_required",
                    }:
                        # D16: the lease and sequence stay; the observation the
                        # refused action named does not.
                        self._observation = None
                        self._facts = None
                    raise
                # Without a definite refusal the action may have landed and the
                # service's sequence moved on: give the lease up, never retry.
                await self._close_locked(strict=False)
                if error.reason_code == "tool.browser.profile_unavailable":
                    raise
                raise BrowserProviderError(
                    "tool.browser.outcome_unknown",
                    retryable=False,
                ) from error
            except asyncio.CancelledError:
                self._abandon_locked()
                raise
            except Exception as exc:
                await self._close_locked(strict=False)
                raise BrowserProviderError(
                    "tool.browser.outcome_unknown",
                    retryable=False,
                ) from exc
            self._sequence = sequence
            return self._cache_page(page)

    async def action_context(self, action: BrowserAction) -> BrowserActionContext:
        async with self._lock:
            observation = self._observation
            if observation is None or observation.revision != action.expected_revision:
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            element = next((item for item in observation.elements if item.ref == action.ref), None)
            if element is None:
                raise BrowserProviderError("tool.browser.element_not_found", retryable=False)
            return BrowserActionContext(
                origin=browser_origin(observation.url),
                role=element.role,
                name=element.name,
                consequence=_classify_consequence(action, element),
                revision=observation.revision,
                ref=element.ref,
            )

    def snapshot(self) -> BrowserSnapshot | None:
        """The cached observation and its facts (ADR-0129); never model-visible."""

        if self._observation is None:
            return None
        return BrowserSnapshot(observation=self._observation, facts=self._facts)

    async def snapshot_in_session(self, session_id: UUID) -> BrowserSnapshot | None:
        """A pinned provider serves the whole deployment; an action's revision
        decides whether its cached page still describes it."""

        del session_id
        async with self._lock:
            return self.snapshot()

    async def release_run(self, run_id: UUID) -> None:
        """Close, and so seal, the lease an ended run held; leave any other run's."""

        async with self._lock:
            if self._pending is not None and self._pending.scope[0] == run_id:
                await self._drop_pending_locked()
            if self._lease_scope is not None and self._lease_scope[0] == run_id:
                self._abandon_locked()
            self._owed.retire_run(run_id)
            await self._settle_locked(strict=True)

    async def maintain_leases(self) -> None:
        """Release or renew the held lease as its run requires (ADR-0127).

        An ended run's lease is closed. A lease whose run is running, queued to
        resume, or parked on its own approval is renewed within five minutes of
        expiry, in steps of at most fifteen minutes, never past an hour or the
        run's own deadline.
        """

        async with self._lock:
            pending = self._pending
            if (
                pending is not None
                and self._run_state is not None
                and await self._run_state(pending.scope[0]) is BrowserRunState.ENDED
            ):
                # No call of an ended run will come back for the browser it started.
                await self._drop_pending_locked()
            uncertain = self._owed.uncertain
            if (
                uncertain is not None
                and self._run_state is not None
                and await self._run_state(uncertain.run_id) is BrowserRunState.ENDED
            ):
                self._owed.retire()
            await self._settle_locked(strict=False)
            lease, scope = self._lease, self._lease_scope
            if lease is None or scope is None or self._lease_acquired_at is None:
                return
            now = self._now()
            if lease.expires_at <= now:
                # The service discards an expired lease itself, unsealed.
                self._forget_locked()
                return
            if self._run_state is None:
                return
            state = await self._run_state(scope[0])
            if state is BrowserRunState.ENDED:
                await self._close_locked(strict=False)
                return
            if (
                state not in _RENEWABLE_RUN_STATES
                or self._renewal_exhausted
                or lease.expires_at - now > _RENEWAL_WINDOW
            ):
                return
            target = min(
                now + timedelta(seconds=MAXIMUM_BROWSER_LEASE_SECONDS),
                self._lease_acquired_at + timedelta(seconds=MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS),
            )
            if self._run_deadline_at is not None:
                target = min(target, self._run_deadline_at)
            if target <= lease.expires_at:
                return
            try:
                renewed = await self._sessions.renew(lease.lease_ref, deadline_at=target)
            except BrowserProviderError as error:
                if error.reason_code == "tool.browser.profile_unavailable":
                    # Expired or revoked on the service, which already closed it.
                    self._forget_locked()
                    return
                raise
            self._renewal_exhausted = renewed.expires_at <= lease.expires_at
            self._lease = renewed

    @browser_phase_call("cleanup", "orchestrator")
    async def close(self) -> None:
        async with self._lock:
            await self._close_locked()

    async def settle_owed(self, still_selected: Callable[[], bool]) -> None:
        """Release and report only the names an ended binding still owes.

        Checked and settled under this provider's lock, which an acquisition
        also holds, so a renewal of the binding either came first, and nothing
        is settled here, or waits: neither its lease nor a pending acquisition
        is ever closed by this (ADR-0387).
        """
        async with self._lock:
            if not still_selected() or self._lease is not None or self._pending is not None:
                return
            self._owed.retire()
            await self._settle_locked(strict=False)

    async def _require_ready_profile(
        self, profile: BrowserProfile, *, keep: tuple[UUID, int] | None = None
    ) -> None:
        if (
            profile.id != self._profile_id
            or profile.tenant_id != self._principal.tenant_id
            or profile.principal_id != self._principal.principal_id
            or profile.allowed_origins != self._allowed_origins
            or profile.provider_name != "hosted-isolated"
            or profile.provider_ref is None
        ):
            await self._close_locked(strict=False, keep=keep)
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        if profile.status is BrowserProfileStatus.AUTHENTICATION_REQUIRED:
            await self._close_locked(strict=False, keep=keep)
            raise BrowserProviderError("tool.browser.authentication_required", retryable=False)
        if profile.status is BrowserProfileStatus.NEEDS_USER:
            await self._close_locked(strict=False, keep=keep)
            raise BrowserProviderError("tool.browser.needs_user", retryable=False)
        if profile.status is not BrowserProfileStatus.READY:
            await self._close_locked(strict=False, keep=keep)
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)

    async def _refuse_while_the_holder_needs_the_page(
        self,
        context: ToolExecutionContext,
    ) -> None:
        """Keep another run's live lease from a newcomer while that run needs it."""

        pending = self._pending
        if pending is not None and _ended_without_lease(pending):
            # It failed with no call waiting: what it left is an unanswered
            # acquisition of its run, which the checks below protect.
            self._pending = None
            self._note_unanswered(pending)
            pending = None
        if (
            pending is not None
            and pending.scope[0] != context.run_id
            and _reserves_profile(pending, self._now())
            and self._run_state is not None
            and await self._run_state(pending.scope[0]) is not BrowserRunState.ENDED
        ):
            # The browser a live run is still starting is that run's (ADR-0387).
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        uncertain = self._owed.uncertain
        if (
            uncertain is not None
            and uncertain.run_id != context.run_id
            and not uncertain.settled_by(self._now())
            and self._run_state is not None
            and await self._run_state(uncertain.run_id) is not BrowserRunState.ENDED
        ):
            # A live run's unanswered acquisition may have published its lease:
            # only that run's end releases it, never another run's start.
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        lease, scope = self._lease, self._lease_scope
        if (
            lease is None
            or scope is None
            or scope[0] == context.run_id
            or self._run_state is None
            or lease.expires_at <= self._now()
        ):
            return
        if await self._run_state(scope[0]) is not BrowserRunState.ENDED:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)

    def _required_lease(self) -> BrowserLease:
        if self._lease is None:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        return self._lease

    def _validated_observation(self, observation: BrowserObservation) -> BrowserObservation:
        if not self.allows(observation.url):
            raise BrowserProviderError("tool.browser.output_invalid", retryable=False)
        return observation

    def _cache_page(self, page: BrowserSessionPage) -> BrowserObservation:
        """Cache a page's observation and, when they describe it, its facts."""

        if isinstance(page, BrowserSessionObservation):
            page = page.snapshot()
        if isinstance(page, BrowserSnapshot):
            observation, facts = page.observation, page.facts
        else:
            observation, facts = page, None
        self._observation = self._validated_observation(observation)
        self._facts = (
            facts if facts is not None and facts.revision == observation.revision else None
        )
        return self._observation

    def _forget_locked(self) -> None:
        self._lease = None
        self._lease_scope = None
        self._lease_acquired_at = None
        self._run_deadline_at = None
        self._renewal_exhausted = False
        self._sequence = 0
        self._observation = None
        self._facts = None

    def _abandon_locked(self) -> None:
        """Stop using the lease now and queue it for closing; no I/O."""

        lease = self._lease
        self._forget_locked()
        if lease is not None and lease.expires_at > self._now():
            self._unclosed.append(lease.lease_ref)

    async def _settle_locked(self, *, strict: bool) -> None:
        """Land every close by reference and release by name this provider owes."""
        report = _CleanupReport(strict=strict)
        # A release whose outcome the service can no longer report is over, and
        # never answered, so its save is unconfirmed: ending the retries
        # confirms nothing, however long its browser took to stop. Judged first,
        # so no close still failing hides it (ADR-0387).
        if self._owed.drop_reported(self._now()):
            report.not_saved(BrowserProviderError(PROFILE_NOT_SAVED, retryable=False))
        if await self._close_unclosed(report) and await self._release_owed(report):
            report.finish()

    async def _close_unclosed(self, report: _CleanupReport) -> bool:
        """Close each lease given up by reference; whether all are closed."""
        while self._unclosed:
            try:
                await self._sessions.close(self._unclosed[0])
            except BrowserProviderError as error:
                if error.reason_code != PROFILE_NOT_SAVED:
                    report.give_up(error)
                    return False
                # The browser has stopped and only its state was lost, which no
                # retry recovers: the close is over, and reported once (ADR-0387).
                report.not_saved(error)
            except Exception as error:
                report.give_up(error)
                return False
            self._unclosed.pop(0)
        return True

    async def _release_owed(self, report: _CleanupReport) -> bool:
        """Release every owed name, oldest first; whether all are settled."""
        sessions = self._sessions
        while self._owed.unreleased:
            entry = self._owed.unreleased[0]
            if isinstance(sessions, BrowserAcquisitionReleaser):
                # A delayed earlier request may have joined the lease this
                # attempt adopted since: its release must leave that page open.
                kept = (
                    self._lease.lease_ref
                    if self._lease is not None and self._lease_scope == _attempt_of(entry)
                    else None
                )
                for index, acquisition_id in enumerate(entry.acquisition_ids):
                    try:
                        await sessions.release_acquisition(
                            acquisition_id,
                            keep_lease_ref=kept,
                            issued_under=entry.issued_under_of(index),
                        )
                    except BrowserProviderError as error:
                        if error.reason_code == PROFILE_NOT_SAVED:
                            report.not_saved(error)
                            continue
                        # Only the names not yet released are owed.
                        self._owed.unreleased[0] = entry.from_index(index)
                        report.give_up(error)
                        return False
                    except Exception as error:
                        self._owed.unreleased[0] = entry.from_index(index)
                        report.give_up(error)
                        return False
            self._owed.unreleased.pop(0)
        return True

    async def _close_locked(
        self, *, strict: bool = True, keep: tuple[UUID, int] | None = None
    ) -> None:
        """End the lease, any kept acquisition, and the releases they owe.

        `keep` is the attempt the caller is about to acquire for: its own
        unanswered acquisition stays to be reattached rather than released.
        """
        await self._drop_pending_locked()
        self._abandon_locked()
        self._owed.retire(unless=keep)
        await self._settle_locked(strict=strict)

    def _note_unanswered(self, pending: _PendingAcquisition) -> None:
        """Remember an attempt whose acquisition ended without a lease coming back."""

        task = pending.task
        if task.done() and not task.cancelled():
            error = task.exception()
            if (
                isinstance(error, BrowserProviderError)
                and not error.retryable
                and error.reason_code not in _PUBLICATION_UNKNOWN
                and pending.sends[0] <= 1
            ):
                # A refusal the service answered: it published no lease. A
                # refused retry proves nothing about the earlier send whose
                # answer was lost, so its name is still released (ADR-0387).
                return
        if pending.acquisition_id is None:
            # A service that takes no name cannot be asked to release one.
            return
        self._owed.note(pending, pending.acquisition_id)


def _reserves_profile(pending: _PendingAcquisition, now: datetime) -> bool:
    """An acquisition still in flight, or the unexpired lease it won, is its run's."""

    task = pending.task
    if not task.done():
        return True
    if task.cancelled() or task.exception() is not None:
        return False
    return task.result().expires_at > now


def _ended_without_lease(pending: _PendingAcquisition) -> bool:
    task = pending.task
    return task.done() and (task.cancelled() or task.exception() is not None)


def _retrieve(task: asyncio.Task[BrowserLease]) -> None:
    """Read a finished acquisition's failure so the event loop does not report it unread."""

    if not task.cancelled():
        task.exception()


def _owns_execution(owner: Principal, context: ToolExecutionContext) -> bool:
    """Scheduled runs retain owner identity with explicitly narrower authority."""

    caller = context.principal
    return (
        context.tenant_id == caller.tenant_id == owner.tenant_id
        and caller.principal_id == owner.principal_id
        and caller.scopes <= owner.scopes
        and caller.roles <= owner.roles
    )


class SessionBoundHostedBrowserProvider:
    """Resolve a trusted profile from session metadata before each tool invocation."""

    name = "hosted-session-bound-playwright"

    def __init__(
        self,
        *,
        principal: Principal,
        profiles: ProfileLoader,
        profile_selector: ProfileSelector,
        sessions: BrowserSessionControlPlane,
        now: Callable[[], datetime],
        run_state: RunStateReader | None = None,
        acquire_session: BrowserSessionAcquirer | None = None,
    ) -> None:
        self._principal = principal.model_copy(deep=True)
        self._profiles = profiles
        self._profile_selector = profile_selector
        self._sessions = sessions
        self._now = now
        self._run_state = run_state
        self._acquire_session = acquire_session
        self._bindings: dict[UUID, _SessionBinding] = {}
        # Providers a session switched away from, until their release completes.
        self._retiring: list[HostedBrowserProvider] = []
        self._current: ContextVar[HostedBrowserProvider | None] = ContextVar(
            "session_bound_hosted_browser_provider",
            default=None,
        )
        self._lock = asyncio.Lock()

    async def bind_execution(self, context: ToolExecutionContext) -> None:
        if not _owns_execution(self._principal, context):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        try:
            profile_id = await self._profile_selector(context)
        except (AgentCoreError, OSError, ValueError) as exc:
            raise BrowserProviderError(
                "tool.browser.profile_unavailable",
                retryable=False,
            ) from exc

        providers_to_close: list[HostedBrowserProvider] = []
        others: list[_SessionBinding] = []
        unreported: list[tuple[UUID, _SessionBinding, datetime]] = []
        async with self._lock:
            now = self._now()
            for session_id, other in tuple(self._bindings.items()):
                if session_id == context.session_id:
                    continue
                if other.deadline_at <= now and not other.provider.holds_lease:
                    if other.provider.owes_report:
                        # Settled before it is forgotten, so a release given
                        # up unanswered is still reported unsaved (ADR-0387).
                        unreported.append((session_id, other, other.deadline_at))
                    else:
                        del self._bindings[session_id]
                else:
                    others.append(other)
        for session_id, other, selected_until in unreported:
            await self._settle_then_forget(session_id, other, selected_until)
        async with self._lock:
            binding = self._bindings.get(context.session_id)
            if binding is None or binding.profile_id != profile_id:
                previous = binding
                try:
                    profile = await self._profiles(self._principal, profile_id)
                except (AgentCoreError, OSError) as exc:
                    raise BrowserProviderError(
                        "tool.browser.profile_unavailable",
                        retryable=False,
                    ) from exc
                binding = _SessionBinding(
                    profile_id=profile_id,
                    provider=HostedBrowserProvider(
                        principal=self._principal,
                        profile_id=profile_id,
                        allowed_origins=profile.allowed_origins,
                        profiles=self._profiles,
                        sessions=self._sessions,
                        now=self._now,
                        run_state=self._run_state,
                        acquire_session=self._acquire_session,
                    ),
                    deadline_at=_run_attempt_horizon(context, now),
                )
                # Retired only with its successor installed, in one step, so a
                # switch that fails leaves the old provider bound and in use.
                self._bindings[context.session_id] = binding
                if previous is not None:
                    providers_to_close.append(previous.provider)
                    self._retiring.append(previous.provider)
            else:
                binding.deadline_at = max(binding.deadline_at, _run_attempt_horizon(context, now))

        for provider in providers_to_close:
            await provider.close()
            await self._forget_retired(provider)
        # A lease another session's ended run still holds would refuse this
        # session the profile, or a later login, until it expired.
        for other in others:
            await self._release_if_ended(other, now)
        await self._settle_retired_profile(profile_id, binding.provider)
        await binding.provider.bind_execution(context)
        self._current.set(binding.provider)

    async def _settle_then_forget(
        self, session_id: UUID, binding: _SessionBinding, selected_until: datetime
    ) -> None:
        """Report an ended binding's given-up releases, then forget it once nothing is owed.

        A call of that session that renewed the binding while it settled keeps
        it: it is forgotten only as the ended binding it was chosen as.
        """

        def still_selected() -> bool:
            return (
                self._bindings.get(session_id) is binding and binding.deadline_at == selected_until
            )

        try:
            await binding.provider.settle_owed(still_selected)
        except Exception as exc:
            # Its unsaved result is logged as it is reported; this call is
            # another session's and is not failed by it.
            logger.warning(
                "browser_lease_release_failed",
                extra={"error_class": type(exc).__name__},
            )
        async with self._lock:
            if (
                self._bindings.get(session_id) is binding
                and binding.deadline_at == selected_until
                and not binding.provider.holds_lease
                and not binding.provider.owes_report
            ):
                del self._bindings[session_id]

    async def _settle_retired_profile(
        self, profile_id: UUID, current: HostedBrowserProvider
    ) -> None:
        """Land a retired binding's owed close of this profile before acquiring it.

        Its close is by lease reference, and a binding of the same run attempt
        acquiring the profile would join that very lease: retried afterwards,
        the old close would stop the page the new binding uses (ADR-0387).
        """

        async with self._lock:
            owed = [
                provider
                for provider in self._retiring
                if provider is not current and provider.profile_id == profile_id
            ]
        for provider in owed:
            try:
                await provider.close()
            except BrowserProviderError as error:
                if error.reason_code != PROFILE_NOT_SAVED or provider.owes_reference_close:
                    # An unconfirmed save is reported, but a close by reference
                    # still owed would stop the page a new binding joins.
                    raise BrowserProviderError(
                        "tool.browser.provider_unavailable", retryable=True
                    ) from error
            except Exception as exc:
                raise BrowserProviderError(
                    "tool.browser.provider_unavailable", retryable=True
                ) from exc
            await self._forget_retired(provider)

    def allows(self, url: str) -> bool:
        provider = self._current.get()
        return provider is not None and provider.allows(url)

    async def navigate(self, url: str) -> BrowserObservation:
        return await self._required_provider().navigate(url)

    async def observe(self) -> BrowserObservation:
        return await self._required_provider().observe()

    async def expand(self, request: BrowserObservationExpansion) -> BrowserObservation:
        return await self._required_provider().expand(request)

    async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
        return await self._required_provider().extract(request)

    async def act(
        self,
        action: BrowserAction,
        *,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        return await self._required_provider().act(action, constraint=constraint)

    async def action_context(self, action: BrowserAction) -> BrowserActionContext:
        return await self._required_provider().action_context(action)

    async def upload(self, action: BrowserAction, image: BrowserImageFile) -> BrowserObservation:
        return await self._required_provider().upload(action, image)

    async def snapshot_in_session(self, session_id: UUID) -> BrowserSnapshot | None:
        """One session's cached observation and facts, whichever session's call
        bound this provider last (ADR-0129)."""

        async with self._lock:
            binding = self._bindings.get(session_id)
        return None if binding is None else binding.provider.snapshot()

    async def action_context_in_session(
        self, session_id: UUID, action: BrowserAction
    ) -> BrowserActionContext | None:
        async with self._lock:
            binding = self._bindings.get(session_id)
        if binding is None:
            return None
        return await binding.provider.action_context(action)

    async def release_run(self, run_id: UUID) -> None:
        await self._retire_pending()
        async with self._lock:
            providers = [binding.provider for binding in self._bindings.values()]
        failure: Exception | None = None
        for provider in providers:
            try:
                await provider.release_run(run_id)
            except Exception as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    async def maintain_leases(self) -> None:
        """Release or renew every session's lease as its run requires."""

        await self._retire_pending()
        async with self._lock:
            now = self._now()
            bindings = tuple(self._bindings.items())
        for _session_id, binding in bindings:
            try:
                await binding.provider.maintain_leases()
            except Exception as exc:
                logger.warning(
                    "browser_lease_upkeep_failed",
                    extra={"error_class": type(exc).__name__},
                )
        async with self._lock:
            for session_id, binding in bindings:
                if (
                    self._bindings.get(session_id) is binding
                    and binding.deadline_at <= now
                    and not binding.provider.holds_lease
                    and not binding.provider.owes_report
                ):
                    del self._bindings[session_id]

    @browser_phase_call("cleanup", "orchestrator")
    async def close(self) -> None:
        async with self._lock:
            providers = [binding.provider for binding in self._bindings.values()]
            providers.extend(p for p in self._retiring if p not in providers)
            # Each stays retiring until its own cleanup finishes, so a close
            # cancelled midway leaves every unfinished one for the next pass.
            self._retiring.extend(p for p in providers if p not in self._retiring)
            self._bindings.clear()
            self._current.set(None)
        failure: Exception | None = None
        for provider in providers:
            # Every binding is closed whatever another's close reported.
            try:
                await provider.close()
            except Exception as exc:
                failure = failure or exc
            await self._forget_retired(provider)
        if failure is not None:
            raise failure

    async def _retire_pending(self) -> None:
        """Finish closing providers a session switch could not finish closing."""

        async with self._lock:
            retiring = tuple(self._retiring)
        for provider in retiring:
            try:
                await provider.close()
            except Exception as exc:
                logger.warning(
                    "browser_lease_release_failed",
                    extra={"error_class": type(exc).__name__},
                )
                continue
            await self._forget_retired(provider)

    async def _forget_retired(self, provider: HostedBrowserProvider) -> None:
        async with self._lock:
            if not provider.holds_lease and not provider.owes_report and provider in self._retiring:
                self._retiring.remove(provider)

    async def _release_if_ended(self, binding: _SessionBinding, now: datetime) -> None:
        run_id = binding.provider.lease_run_id
        if run_id is None:
            return
        try:
            if self._run_state is None:
                ended = binding.deadline_at <= now
            else:
                ended = await self._run_state(run_id) is BrowserRunState.ENDED
            if ended:
                await binding.provider.release_run(run_id)
        except Exception as exc:
            logger.warning(
                "browser_lease_release_failed",
                extra={"error_class": type(exc).__name__},
            )

    def _required_provider(self) -> HostedBrowserProvider:
        provider = self._current.get()
        if provider is None:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        return provider


def _classify_consequence(
    action: BrowserAction,
    element: BrowserElement,
) -> BrowserActionConsequence:
    """The shared classifier over what the worker's cached observation shows."""

    return classify_browser_action(
        kind=action.kind,
        role=element.role,
        labels=(element.name,),
        facts=None,
        option_texts=(action.value,)
        if action.kind is BrowserActionKind.SELECT and action.value is not None
        else (),
    )
