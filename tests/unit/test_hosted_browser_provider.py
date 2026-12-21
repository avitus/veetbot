"""Hosted provider binds model-visible tools to trusted profile leases."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from agent_core.adapters.browser.hosted_provider import (
    ACQUISITION_CEILING_SECONDS,
    HostedBrowserProvider,
    RunStateReader,
    SessionBoundHostedBrowserProvider,
    _Unanswered,
)
from agent_core.adapters.browser.hosted_sessions import HostedBrowserSessionControlPlane
from agent_core.adapters.credentials import MappingCredentialResolver
from agent_core.browser_control_plane.filesystem import FilesystemEncryptedProfileStore
from agent_core.browser_control_plane.ports import StaticProfileKeyring
from agent_core.browser_control_plane.service import HostedProfileLifecycleService
from agent_core.browser_control_plane.sessions import HostedProfileSessionService
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserDispatchConstraint,
    BrowserElement,
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserLease,
    BrowserObservation,
    BrowserObservationFacts,
    BrowserProfile,
    BrowserProfileStatus,
    BrowserProviderError,
    BrowserRunState,
    BrowserSnapshot,
)
from agent_core.domain.errors import NotFoundError
from agent_core.domain.tools import ToolExecutionContext
from agent_core.ports.browser import browser_action_context_in_session, browser_snapshot_in_session
from agent_core.ports.browser_sessions import BrowserSessionControlPlane
from agent_core.tools.browser_navigate import BrowserNavigateTool
from tests.contract.support import NOW, RUN_ID, SESSION_ID, principal, tool_context
from tests.contract.test_hosted_profile_session_service_contract import FakeSessionRuntime

PROFILE_ID = UUID("00000000-0000-0000-0000-0000000000e7")
PROVIDER_REF = "opaque-hosted-provider-reference-0000000001"
LEASE_CAP = timedelta(minutes=15)


def profile(status: BrowserProfileStatus = BrowserProfileStatus.READY) -> BrowserProfile:
    return BrowserProfile(
        id=PROFILE_ID,
        tenant_id=principal().tenant_id,
        principal_id=principal().principal_id,
        provider_name="hosted-isolated",
        provider_ref=PROVIDER_REF,
        allowed_origins=("https://example.org",),
        status=status,
        generation=2,
        encryption_key_version="key-v1",
        created_at=NOW,
        updated_at=NOW,
    )


@dataclass
class FakeSessions:
    acquisitions: list[tuple[UUID, UUID, int]] = field(default_factory=list)
    deadlines: list[datetime] = field(default_factory=list)
    renewals: list[datetime] = field(default_factory=list)
    closes: list[str] = field(default_factory=list)
    sequence: list[int] = field(default_factory=list)
    act_started: asyncio.Event = field(default_factory=asyncio.Event)
    act_gate: asyncio.Event | None = None
    constraints: list[BrowserDispatchConstraint | None] = field(default_factory=list)

    async def acquire(
        self,
        profile_id: UUID,
        owner: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
    ) -> BrowserLease:
        del owner, provider_ref
        self.acquisitions.append((profile_id, run_id, attempt_number))
        self.deadlines.append(deadline_at)
        return BrowserLease(
            lease_ref=f"lease-reference-{run_id}-{len(self.acquisitions):016d}",
            expires_at=deadline_at,
        )

    async def navigate(self, lease_ref: str, url: str) -> BrowserObservation:
        del lease_ref
        return BrowserObservation(
            url=url,
            revision="revision-1",
            elements=(BrowserElement(ref="revision-1:0", role="button", name="Continue"),),
        )

    async def observe(self, lease_ref: str) -> BrowserObservation:
        del lease_ref
        return BrowserObservation(url="https://example.org/current", revision="revision-1")

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        del lease_ref, action
        self.constraints.append(constraint)
        self.act_started.set()
        if self.act_gate is not None:
            await self.act_gate.wait()
        self.sequence.append(sequence)
        return BrowserObservation(url="https://example.org/current", revision="revision-2")

    async def renew(self, lease_ref: str, *, deadline_at: datetime) -> BrowserLease:
        self.renewals.append(deadline_at)
        return BrowserLease(lease_ref=lease_ref, expires_at=deadline_at)

    async def close(self, lease_ref: str) -> None:
        self.closes.append(lease_ref)


def lease_ref(acquisition: int, run_id: UUID = RUN_ID) -> str:
    return f"lease-reference-{run_id}-{acquisition:016d}"


def call_at(
    moment: datetime,
    *,
    session_id: UUID = SESSION_ID,
    run_id: UUID = RUN_ID,
    run_deadline_at: datetime | None = None,
) -> ToolExecutionContext:
    """One browser tool call, made at `moment`, of the contract run by default."""

    return replace(
        tool_context(),
        deadline_at=moment + timedelta(seconds=30),
        session_id=session_id,
        run_id=run_id,
        run_deadline_at=run_deadline_at,
    )


def run_states(states: dict[UUID, BrowserRunState]) -> RunStateReader:
    async def read(run_id: UUID) -> BrowserRunState:
        return states.get(run_id, BrowserRunState.ENDED)

    return read


CLICK = BrowserAction(
    kind=BrowserActionKind.CLICK,
    expected_revision="revision-1",
    ref="revision-1:0",
)


@dataclass
class LossySessions:
    """The real session service behind a link that can drop one answer."""

    service: HostedProfileSessionService
    lose: set[str] = field(default_factory=set)
    releases: list[str] = field(default_factory=list)
    release_down: bool = False
    # The instance the link last heard from, when a test sets one.
    instance: str | None = None
    # How a lost answer fails: by default as a link that dropped it.
    lost_as: BrowserProviderError = field(
        default_factory=lambda: BrowserProviderError(
            "tool.browser.provider_unavailable", retryable=True
        )
    )

    @property
    def serving_instance(self) -> str | None:
        return self.instance if self.instance is not None else self.service.serving_instance

    def _answer(self, operation: str) -> None:
        if operation in self.lose:
            self.lose.discard(operation)
            raise self.lost_as

    async def acquire(
        self,
        profile_id: UUID,
        owner: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        acquisition_id: str | None = None,
    ) -> BrowserLease:
        lease = await self.service.acquire(
            profile_id,
            owner,
            provider_ref,
            run_id=run_id,
            attempt_number=attempt_number,
            deadline_at=deadline_at,
            acquisition_id=acquisition_id,
        )
        self._answer("acquire")
        return lease

    async def navigate(self, lease_ref: str, url: str) -> BrowserObservation:
        observation = await self.service.navigate(lease_ref, url)
        self._answer("navigate")
        return observation

    async def observe(self, lease_ref: str) -> BrowserObservation:
        observation = await self.service.observe(lease_ref)
        self._answer("observe")
        return observation

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        # The in-process service learns the constraint in Track R (ADR-0129 R2).
        assert constraint is None
        observation = await self.service.act(lease_ref, action, sequence=sequence)
        self._answer("act")
        return observation

    async def renew(self, lease_ref: str, *, deadline_at: datetime) -> BrowserLease:
        lease = await self.service.renew(lease_ref, deadline_at=deadline_at)
        self._answer("renew")
        return lease

    async def close(self, lease_ref: str) -> None:
        await self.service.close(lease_ref)

    async def release_acquisition(
        self,
        acquisition_id: str,
        *,
        keep_lease_ref: str | None = None,
        issued_under: str | None = None,
    ) -> None:
        self.releases.append(acquisition_id)
        if self.release_down:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        await self.service.release_acquisition(
            acquisition_id, keep_lease_ref=keep_lease_ref, issued_under=issued_under
        )


@dataclass
class HostedService:
    """The isolated session service over a real encrypted store, restartable."""

    store: FilesystemEncryptedProfileStore
    clock: list[datetime] = field(default_factory=lambda: [NOW])
    runtimes: list[FakeSessionRuntime] = field(default_factory=list)
    sessions: LossySessions = field(init=False)

    def __post_init__(self) -> None:
        self.sessions = LossySessions(self._service())

    def _service(self) -> HostedProfileSessionService:
        def runtime_factory(tenant_id: str) -> FakeSessionRuntime:
            assert tenant_id == principal().tenant_id
            runtime = FakeSessionRuntime()
            self.runtimes.append(runtime)
            return runtime

        return HostedProfileSessionService(
            self.store,
            runtime_factory=runtime_factory,
            now=self.now,
            process_secret=b"synthetic-provider-process-secret-32b",
            ceremony_base_url="https://browser-login.example.test",
        )

    def now(self) -> datetime:
        return self.clock[0]

    def restart(self) -> None:
        """A service restart invalidates every outstanding lease."""

        self.sessions.service = self._service()


async def hosted_service(tmp_path: Path) -> HostedService:
    store = FilesystemEncryptedProfileStore(
        tmp_path / "profiles",
        StaticProfileKeyring(
            {"key-v1": hashlib.sha256(b"synthetic-provider-key").digest()},
            current_version="key-v1",
        ),
    )
    await HostedProfileLifecycleService(store, reference_factory=lambda: PROVIDER_REF).provision(
        PROFILE_ID, principal(), ("https://example.org",)
    )
    return HostedService(store)


def ready_provider(
    sessions: BrowserSessionControlPlane,
    now: Callable[[], datetime] = lambda: NOW,
    run_state: RunStateReader | None = None,
) -> HostedBrowserProvider:
    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        assert owner == principal()
        assert profile_id == PROFILE_ID
        return profile()

    return HostedBrowserProvider(
        principal=principal(),
        profile_id=PROFILE_ID,
        allowed_origins=("https://example.org",),
        profiles=load,
        sessions=sessions,
        now=now,
        run_state=run_state,
    )


async def test_hosted_provider_keeps_one_lease_per_run_attempt_and_rotates_between_attempts() -> (
    None
):
    sessions = FakeSessions()
    provider = ready_provider(sessions)
    first = replace(tool_context(), deadline_at=NOW + timedelta(minutes=5))
    extended = replace(first, deadline_at=first.deadline_at + timedelta(minutes=1))
    second = replace(
        first,
        run_id=UUID("00000000-0000-0000-0000-0000000000e8"),
        attempt_number=2,
    )

    await provider.bind_execution(first)
    await provider.navigate("https://example.org/lesson")
    await provider.bind_execution(first)
    await provider.act(
        BrowserAction(
            kind=BrowserActionKind.CLICK,
            expected_revision="revision-1",
            ref="revision-1:0",
        )
    )
    await provider.bind_execution(extended)
    await provider.act(
        BrowserAction(
            kind=BrowserActionKind.CLICK,
            expected_revision="revision-2",
            ref="revision-2:0",
        )
    )
    await provider.bind_execution(second)

    # A later call of the same attempt keeps the lease and its action sequence;
    # only a new run attempt replaces it.
    assert sessions.acquisitions == [
        (PROFILE_ID, first.run_id, 1),
        (PROFILE_ID, second.run_id, 2),
    ]
    assert sessions.deadlines == [NOW + LEASE_CAP, NOW + LEASE_CAP]
    assert sessions.sequence == [1, 2]
    assert len(sessions.closes) == 1


async def test_hosted_provider_keeps_the_run_attempt_lease_from_navigation_to_action() -> None:
    """A later call's own deadline must not replace the browser the run attempt opened."""
    sessions = FakeSessions()
    provider = ready_provider(sessions)
    navigate_call = replace(tool_context(), deadline_at=NOW + timedelta(seconds=30))
    act_call = replace(
        navigate_call,
        invocation_id=UUID(int=71),
        call_id="call-act",
        step_number=2,
        deadline_at=NOW + timedelta(minutes=2, seconds=30),
    )
    action = BrowserAction(
        kind=BrowserActionKind.CLICK,
        expected_revision="revision-1",
        ref="revision-1:0",
    )

    await provider.bind_execution(navigate_call)
    await provider.navigate("https://example.org/lesson")
    await provider.bind_execution(act_call)
    context = await provider.action_context(action)
    await provider.act(action)

    assert context.revision == "revision-1"
    assert sessions.acquisitions == [(PROFILE_ID, navigate_call.run_id, 1)]
    assert sessions.closes == []
    assert sessions.sequence == [1]


@dataclass
class SettledPageSessions(FakeSessions):
    """Each act returns the page it settled on, with a new revision and refs."""

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        await super().act(lease_ref, action, sequence=sequence, constraint=constraint)
        revision = f"revision-{sequence + 1}"
        return BrowserObservation(
            url="https://example.org/lesson",
            revision=revision,
            elements=(BrowserElement(ref=f"{revision}:0", role="button", name="Continue"),),
        )


async def test_cancelled_navigation_does_not_retire_the_hosted_lease() -> None:
    """Reuse the same hosted lease and action sequence after cancelled navigation."""

    class CancelledNavigationSessions(FakeSessions):
        """Simulate navigation cancelled by an unsaved-draft dialog."""

        async def navigate(self, lease_ref: str, url: str) -> BrowserObservation:
            """Return the non-retryable cancellation without invalidating the session."""
            raise BrowserProviderError("tool.browser.navigation_cancelled", retryable=False)

    sessions = CancelledNavigationSessions()
    provider = ready_provider(sessions)
    await provider.bind_execution(call_at(NOW))
    with pytest.raises(BrowserProviderError) as cancelled:
        await provider.navigate("https://example.org/intent/post")
    assert cancelled.value.reason_code == "tool.browser.navigation_cancelled"
    await provider.bind_execution(call_at(NOW + timedelta(seconds=10)))
    assert (await provider.observe()).revision == "revision-1"
    await provider.act(CLICK)
    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1)]
    assert sessions.closes == []
    assert sessions.sequence == [1]


@dataclass
class SlowAcquisitionSessions(FakeSessions):
    """Hold acquisition open, as a slow browser start and account check do."""

    started: asyncio.Event = field(default_factory=asyncio.Event)
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    cancelled: int = 0
    failures: list[BrowserProviderError] = field(default_factory=list)

    async def acquire(
        self,
        profile_id: UUID,
        owner: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
    ) -> BrowserLease:
        self.calls += 1
        self.started.set()
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.failures:
            raise self.failures.pop(0)
        return await super().acquire(
            profile_id,
            owner,
            provider_ref,
            run_id=run_id,
            attempt_number=attempt_number,
            deadline_at=deadline_at,
        )


@dataclass
class NamedSlowAcquisitionSessions(SlowAcquisitionSessions):
    """A slow acquisition from a service that takes names, as the current one does."""

    released: list[str] = field(default_factory=list)

    @property
    def serving_instance(self) -> str | None:
        return None

    async def acquire(
        self,
        profile_id: UUID,
        owner: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        acquisition_id: str | None = None,
    ) -> BrowserLease:
        lease = await super().acquire(
            profile_id,
            owner,
            provider_ref,
            run_id=run_id,
            attempt_number=attempt_number,
            deadline_at=deadline_at,
        )
        return lease.model_copy(update={"acquired_by_name": acquisition_id is not None})

    async def release_acquisition(
        self,
        acquisition_id: str,
        *,
        keep_lease_ref: str | None = None,
        issued_under: str | None = None,
    ) -> None:
        del keep_lease_ref, issued_under
        self.released.append(acquisition_id)


async def _time_out_the_first_call(
    provider: HostedBrowserProvider, sessions: SlowAcquisitionSessions
) -> None:
    """Start an acquisition and cancel its tool call, as the call's timeout does."""

    call = asyncio.create_task(provider.bind_execution(call_at(NOW)))
    await sessions.started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


async def _settled(sessions: SlowAcquisitionSessions) -> None:
    """Let the acquisition no call is waiting for finish."""

    sessions.gate.set()
    for _ in range(10):
        await asyncio.sleep(0)


async def test_an_acquisition_outlives_the_tool_call_that_started_it() -> None:
    """ADR-0387: the lease is the run attempt's, so a call's timeout keeps its start."""

    sessions = SlowAcquisitionSessions()
    provider = ready_provider(sessions)

    await _time_out_the_first_call(provider, sessions)
    assert sessions.cancelled == 0
    assert provider.holds_lease

    retry = asyncio.create_task(provider.bind_execution(call_at(NOW + timedelta(seconds=31))))
    await asyncio.sleep(0)
    sessions.gate.set()
    await retry
    await provider.navigate("https://example.org/lesson")

    # The repeated call joined the browser already starting; it began no second one.
    assert sessions.calls == 1
    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1)]
    assert sessions.closes == []


async def test_a_run_that_ends_stops_the_acquisition_no_call_is_waiting_for() -> None:
    sessions = SlowAcquisitionSessions()
    provider = ready_provider(sessions)
    await _time_out_the_first_call(provider, sessions)

    await provider.release_run(RUN_ID)

    assert sessions.cancelled == 1
    assert not provider.holds_lease


async def test_lease_upkeep_releases_a_lease_acquired_after_its_run_ended() -> None:
    sessions = NamedSlowAcquisitionSessions()
    states = {RUN_ID: BrowserRunState.RUNNING}
    provider = ready_provider(sessions, run_state=run_states(states))
    await _time_out_the_first_call(provider, sessions)
    await _settled(sessions)

    await provider.maintain_leases()
    assert sessions.released == []
    states[RUN_ID] = BrowserRunState.ENDED
    await provider.maintain_leases()

    # Released by its name, as a late named lease is (ADR-0387).
    assert len(sessions.released) == 1
    assert sessions.closes == []
    assert not provider.holds_lease


async def test_a_failed_unattended_acquisition_does_not_fail_the_next_call() -> None:
    sessions = SlowAcquisitionSessions(
        failures=[BrowserProviderError("tool.browser.provider_unavailable", retryable=True)]
    )
    provider = ready_provider(sessions)
    await _time_out_the_first_call(provider, sessions)
    await _settled(sessions)

    await provider.bind_execution(call_at(NOW + timedelta(seconds=31)))

    assert sessions.calls == 2
    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1)]


async def test_a_new_run_attempt_replaces_the_acquisition_of_the_attempt_before() -> None:
    sessions = SlowAcquisitionSessions()
    provider = ready_provider(sessions)
    await _time_out_the_first_call(provider, sessions)

    sessions.gate.set()
    await provider.bind_execution(replace(call_at(NOW), attempt_number=2))

    assert sessions.cancelled == 1
    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 2)]


async def test_another_run_waits_for_a_run_whose_browser_is_still_starting() -> None:
    other = UUID("00000000-0000-0000-0000-0000000000e9")
    sessions = SlowAcquisitionSessions()
    states = {RUN_ID: BrowserRunState.RUNNING, other: BrowserRunState.RUNNING}
    provider = ready_provider(sessions, run_state=run_states(states))
    await _time_out_the_first_call(provider, sessions)

    with pytest.raises(BrowserProviderError) as refused:
        await provider.bind_execution(call_at(NOW, run_id=other))
    assert refused.value.reason_code == "tool.browser.profile_unavailable"
    assert sessions.cancelled == 0

    states[RUN_ID] = BrowserRunState.ENDED
    sessions.gate.set()
    await provider.bind_execution(call_at(NOW, run_id=other))

    assert sessions.cancelled == 1
    assert sessions.acquisitions == [(PROFILE_ID, other, 1)]


async def test_a_failed_acquisition_of_a_live_run_does_not_hold_the_profile() -> None:
    """Only an acquisition still in flight, or the lease it won, is the run's."""

    other = UUID("00000000-0000-0000-0000-0000000000e9")
    sessions = SlowAcquisitionSessions(
        failures=[BrowserProviderError("tool.browser.provider_unavailable", retryable=True)]
    )
    states = {RUN_ID: BrowserRunState.RUNNING, other: BrowserRunState.RUNNING}
    provider = ready_provider(sessions, run_state=run_states(states))
    await _time_out_the_first_call(provider, sessions)
    await _settled(sessions)

    await provider.bind_execution(call_at(NOW, run_id=other))

    assert sessions.acquisitions == [(PROFILE_ID, other, 1)]


async def test_a_joined_lease_that_expired_is_replaced() -> None:
    sessions = SlowAcquisitionSessions()
    clock = [NOW]
    provider = ready_provider(sessions, now=lambda: clock[0])
    await _time_out_the_first_call(provider, sessions)
    await _settled(sessions)

    # The won lease ran out before any call of its attempt came back for it.
    clock[0] = NOW + LEASE_CAP + timedelta(minutes=1)
    await provider.bind_execution(call_at(clock[0]))

    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1), (PROFILE_ID, RUN_ID, 1)]
    assert sessions.deadlines[-1] == clock[0] + LEASE_CAP


async def test_the_acquisition_ceiling_fails_as_a_retryable_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_core.adapters.browser.hosted_provider.ACQUISITION_CEILING_SECONDS", 0.01
    )
    sessions = SlowAcquisitionSessions()
    provider = ready_provider(sessions)

    with pytest.raises(BrowserProviderError) as failed:
        await provider.bind_execution(call_at(NOW))

    assert failed.value.reason_code == "tool.browser.provider_unavailable"
    assert failed.value.retryable
    assert sessions.cancelled == 1


async def test_a_cancelled_cleanup_leaves_a_won_lease_for_the_next_cleanup() -> None:
    sessions = NamedSlowAcquisitionSessions()
    provider = ready_provider(sessions)
    await _time_out_the_first_call(provider, sessions)
    await _settled(sessions)

    cleanup = asyncio.create_task(provider.release_run(RUN_ID))
    await asyncio.sleep(0)
    cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cleanup
    assert provider.holds_lease

    await provider.release_run(RUN_ID)

    # Released by its name, as a late named lease is (ADR-0387).
    assert len(sessions.released) == 1
    assert sessions.closes == []
    assert not provider.holds_lease


async def test_a_won_lease_that_expired_unclaimed_does_not_hold_the_profile() -> None:
    other = UUID("00000000-0000-0000-0000-0000000000e9")
    sessions = SlowAcquisitionSessions()
    clock = [NOW]
    states = {RUN_ID: BrowserRunState.RUNNING, other: BrowserRunState.RUNNING}
    provider = ready_provider(sessions, now=lambda: clock[0], run_state=run_states(states))
    await _time_out_the_first_call(provider, sessions)
    await _settled(sessions)

    clock[0] = NOW + LEASE_CAP + timedelta(minutes=1)
    await provider.bind_execution(call_at(clock[0], run_id=other))

    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1), (PROFILE_ID, other, 1)]


async def test_a_session_switch_interrupted_in_cleanup_still_releases_the_old_lease() -> None:
    """The retired provider stays reachable until its release is complete."""

    second_profile = UUID("00000000-0000-0000-0000-0000000000e6")
    sessions = NamedSlowAcquisitionSessions()
    selected = [PROFILE_ID]

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        return profile().model_copy(update={"id": profile_id})

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return selected[0]

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
    )
    first = asyncio.create_task(provider.bind_execution(call_at(NOW)))
    await sessions.started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await _settled(sessions)

    selected[0] = second_profile
    switching = asyncio.create_task(provider.bind_execution(call_at(NOW)))
    await asyncio.sleep(0)
    switching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await switching
    assert sessions.released == []

    await provider.maintain_leases()

    # Released by its name, as a late named lease is (ADR-0387).
    assert len(sessions.released) == 1
    assert sessions.closes == []


async def test_a_session_switch_that_fails_keeps_the_old_provider_in_use() -> None:
    """Only a switch whose replacement is installed retires the provider it leaves."""

    second_profile = UUID("00000000-0000-0000-0000-0000000000e6")
    sessions = FakeSessions()
    selected = [PROFILE_ID]

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        if profile_id == second_profile:
            raise NotFoundError("browser profile not found")
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return selected[0]

    states = {RUN_ID: BrowserRunState.RUNNING}
    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
        run_state=run_states(states),
    )
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")

    selected[0] = second_profile
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    await provider.maintain_leases()

    assert sessions.closes == []
    selected[0] = PROFILE_ID
    await provider.bind_execution(call_at(NOW))
    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1)]


async def test_navigation_required_keeps_the_ready_profile_lease_for_navigation() -> None:
    """Navigate after a blank-page read without reacquiring or closing the lease."""

    class BlankPageSessions(FakeSessions):
        async def observe(self, lease_ref: str) -> BrowserObservation:
            raise BrowserProviderError("tool.browser.navigation_required", retryable=False)

    sessions = BlankPageSessions()
    provider = ready_provider(sessions)
    await provider.bind_execution(call_at(NOW))
    with pytest.raises(BrowserProviderError, match="navigation_required"):
        await provider.observe()
    await provider.bind_execution(call_at(NOW + timedelta(seconds=10)))
    assert (await provider.navigate("https://example.org/account")).url.endswith("/account")
    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1)]
    assert sessions.closes == []


async def test_an_act_can_follow_an_act_on_its_returned_revision() -> None:
    """ADR-0130 decision 6 in hosted mode: act on the page act returned, no observe."""

    sessions = SettledPageSessions()
    provider = ready_provider(sessions)
    call = replace(tool_context(), deadline_at=NOW + timedelta(seconds=30))
    second = BrowserAction(
        kind=BrowserActionKind.CLICK, expected_revision="revision-2", ref="revision-2:0"
    )

    await provider.bind_execution(call)
    await provider.navigate("https://example.org/lesson")
    await provider.action_context(CLICK)
    returned = await provider.act(CLICK)
    context = await provider.action_context(second)
    await provider.act(second)

    assert returned.revision == "revision-2"
    assert (context.revision, context.ref) == ("revision-2", "revision-2:0")
    assert sessions.sequence == [1, 2]
    assert len(sessions.acquisitions) == 1


async def test_hosted_provider_bounds_the_lease_by_a_nearer_run_deadline() -> None:
    sessions = FakeSessions()
    provider = ready_provider(sessions)
    run_deadline = NOW + timedelta(minutes=4)

    await provider.bind_execution(
        replace(
            tool_context(),
            deadline_at=NOW + timedelta(seconds=30),
            run_deadline_at=run_deadline,
        )
    )

    assert sessions.deadlines == [run_deadline]


async def test_hosted_provider_replaces_an_expired_lease_without_renewing_it() -> None:
    sessions = FakeSessions()
    clock = [NOW]
    provider = ready_provider(sessions, now=lambda: clock[0])

    await provider.bind_execution(replace(tool_context(), deadline_at=NOW + timedelta(seconds=30)))
    clock[0] = NOW + LEASE_CAP
    await provider.bind_execution(
        replace(tool_context(), deadline_at=clock[0] + timedelta(seconds=30))
    )

    assert sessions.acquisitions == [
        (PROFILE_ID, tool_context().run_id, 1),
        (PROFILE_ID, tool_context().run_id, 1),
    ]
    assert sessions.deadlines == [NOW + LEASE_CAP, NOW + 2 * LEASE_CAP]
    # The service discards an expired lease itself, without sealing its state,
    # so the provider does not ask it to close one.
    assert sessions.closes == []


async def test_hosted_provider_releases_only_the_lease_of_the_run_that_ended() -> None:
    sessions = FakeSessions()
    provider = ready_provider(sessions)
    call = replace(tool_context(), deadline_at=NOW + timedelta(seconds=30))

    await provider.bind_execution(call)
    await provider.release_run(UUID("00000000-0000-0000-0000-0000000000e8"))
    assert sessions.closes == []

    await provider.release_run(call.run_id)
    await provider.release_run(call.run_id)
    assert len(sessions.closes) == 1
    with pytest.raises(BrowserProviderError) as raised:
        await provider.observe()
    assert raised.value.reason_code == "tool.browser.profile_unavailable"


async def test_hosted_provider_reattaches_when_the_acquire_answer_is_lost(
    tmp_path: Path,
) -> None:
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    # The retry comes later, so a chat run asks for a later fifteen-minute horizon.
    hosted.clock[0] = NOW + timedelta(seconds=40)

    await provider.bind_execution(call_at(hosted.now()))
    observation = await provider.navigate("https://example.org/lesson")
    await provider.release_run(RUN_ID)

    assert observation.url == "https://example.org/lesson"
    assert len(hosted.runtimes) == 1
    assert hosted.runtimes[0].closed


@pytest.mark.parametrize("ending", ["release_run", "lease_upkeep", "next_run"])
async def test_a_lease_whose_acquire_answer_was_lost_is_released_when_its_attempt_ends(
    tmp_path: Path, ending: str
) -> None:
    """No call of the attempt comes back for it, so no reference ever reaches the provider."""
    hosted = await hosted_service(tmp_path)
    states = {RUN_ID: BrowserRunState.RUNNING}
    provider = ready_provider(hosted.sessions, now=hosted.now, run_state=run_states(states))
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    assert provider.holds_lease

    if ending == "release_run":
        await provider.release_run(RUN_ID)
    elif ending == "lease_upkeep":
        states[RUN_ID] = BrowserRunState.ENDED
        await provider.maintain_leases()
    else:
        states[RUN_ID] = BrowserRunState.ENDED
        await provider.bind_execution(call_at(NOW, run_id=OTHER_RUN_ID))

    assert hosted.runtimes[0].closed
    assert provider.holds_lease is (ending == "next_run")


async def test_another_run_never_releases_a_live_runs_unanswered_attempt(
    tmp_path: Path,
) -> None:
    """The live run's lease may exist; only that run's own end may release it."""
    hosted = await hosted_service(tmp_path)
    states = {RUN_ID: BrowserRunState.RUNNING, OTHER_RUN_ID: BrowserRunState.RUNNING}
    provider = ready_provider(hosted.sessions, now=hosted.now, run_state=run_states(states))
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))

    with pytest.raises(BrowserProviderError) as refused:
        await provider.bind_execution(call_at(NOW, run_id=OTHER_RUN_ID))
    await provider.bind_execution(call_at(NOW))
    observation = await provider.navigate("https://example.org/lesson")

    assert refused.value.reason_code == "tool.browser.profile_unavailable"
    assert observation.url == "https://example.org/lesson"
    assert len(hosted.runtimes) == 1 and not hosted.runtimes[0].closed


async def test_a_second_unanswered_acquisition_of_an_attempt_keeps_the_first(
    tmp_path: Path,
) -> None:
    """The second joined the first's lease; releasing the first would close it."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    for _ in range(2):
        hosted.sessions.lose.add("acquire")
        with pytest.raises(BrowserProviderError):
            await provider.bind_execution(call_at(NOW))

    await provider.bind_execution(call_at(NOW))
    observation = await provider.navigate("https://example.org/lesson")

    assert observation.url == "https://example.org/lesson"
    assert hosted.sessions.releases == []
    assert len(hosted.runtimes) == 1 and not hosted.runtimes[0].closed


async def test_an_owed_release_ends_once_the_service_could_no_longer_report_it(
    tmp_path: Path,
) -> None:
    """A release the service cannot take is not owed forever, only while it could answer."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    hosted.sessions.release_down = True
    with pytest.raises(BrowserProviderError):
        await provider.release_run(RUN_ID)
    assert provider.holds_lease

    hosted.clock[0] = NOW + timedelta(hours=1, seconds=1)
    await provider.maintain_leases()
    # The lease is gone, but a failed save of it is still reported for an hour.
    assert provider.holds_lease
    hosted.clock[0] = NOW + timedelta(hours=2, seconds=1)
    await provider.maintain_leases()

    assert not provider.holds_lease


async def test_another_run_never_releases_a_live_runs_failed_unawaited_acquisition(
    tmp_path: Path,
) -> None:
    """The acquisition failed after its tool call had already given up waiting."""
    hosted = await hosted_service(tmp_path)
    states = {RUN_ID: BrowserRunState.RUNNING, OTHER_RUN_ID: BrowserRunState.RUNNING}
    provider = ready_provider(hosted.sessions, now=hosted.now, run_state=run_states(states))
    release = asyncio.Event()
    original = hosted.sessions.acquire

    async def slow_then_lost(*args: Any, **kwargs: Any) -> BrowserLease:
        await release.wait()
        hosted.sessions.lose.add("acquire")
        return await original(*args, **kwargs)

    hosted.sessions.acquire = slow_then_lost  # type: ignore[method-assign]
    call = asyncio.create_task(provider.bind_execution(call_at(NOW)))
    await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    kept = provider._pending
    assert kept is not None
    release.set()
    await asyncio.wait({kept.task})
    assert kept.task.exception() is not None

    with pytest.raises(BrowserProviderError) as refused:
        await provider.bind_execution(call_at(NOW, run_id=OTHER_RUN_ID))

    assert refused.value.reason_code == "tool.browser.profile_unavailable"
    assert hosted.sessions.releases == []
    assert not hosted.runtimes[0].closed


async def test_a_later_unanswered_acquisition_extends_the_release_horizon(
    tmp_path: Path,
) -> None:
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    hosted.clock[0] = NOW + timedelta(minutes=59)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(hosted.now()))
    hosted.clock[0] = NOW + timedelta(minutes=61)

    await provider.release_run(RUN_ID)

    assert len(hosted.sessions.releases) == 2
    assert not provider.holds_lease


async def test_an_unanswered_attempt_names_its_run_for_cross_session_release(
    tmp_path: Path,
) -> None:
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))

    assert provider.lease_run_id == RUN_ID


@pytest.mark.parametrize("failure", ["service_restart", "lost_answer"])
async def test_hosted_provider_drops_a_lease_it_can_no_longer_trust(
    tmp_path: Path,
    failure: str,
) -> None:
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")
    if failure == "service_restart":
        hosted.restart()
    else:
        hosted.sessions.lose.add("observe")

    with pytest.raises(BrowserProviderError):
        await provider.observe()
    await provider.bind_execution(call_at(NOW + timedelta(seconds=10)))
    observation = await provider.navigate("https://example.org/lesson")

    assert observation.url == "https://example.org/lesson"
    assert len(hosted.runtimes) == 2


async def test_hosted_provider_retires_the_lease_when_an_action_answer_is_lost(
    tmp_path: Path,
) -> None:
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")
    hosted.sessions.lose.add("act")

    with pytest.raises(BrowserProviderError) as raised:
        await provider.act(CLICK)
    assert raised.value.reason_code == "tool.browser.outcome_unknown"
    await provider.bind_execution(call_at(NOW + timedelta(seconds=10)))
    await provider.navigate("https://example.org/lesson")
    await provider.act(CLICK)

    # The lost action did land; the next one starts a fresh, in-step lease.
    assert [len(runtime.actions) for runtime in hosted.runtimes] == [1, 1]
    assert hosted.runtimes[0].closed


async def test_hosted_provider_retires_the_lease_when_an_action_is_abandoned() -> None:
    sessions = FakeSessions(act_gate=asyncio.Event())
    provider = ready_provider(sessions)
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")
    acting = asyncio.create_task(provider.act(CLICK))
    await sessions.act_started.wait()

    acting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acting
    await provider.bind_execution(call_at(NOW + timedelta(seconds=10)))

    assert sessions.acquisitions == [(PROFILE_ID, RUN_ID, 1), (PROFILE_ID, RUN_ID, 1)]
    assert sessions.closes == [lease_ref(1)]


async def test_lease_upkeep_releases_a_lease_once_its_run_has_ended() -> None:
    sessions = FakeSessions()
    states = {RUN_ID: BrowserRunState.AWAITING_APPROVAL}
    provider = ready_provider(sessions, run_state=run_states(states))
    await provider.bind_execution(call_at(NOW))

    await provider.maintain_leases()
    assert sessions.closes == []
    # Cancelled while parked, by another process that cannot reach this lease.
    states[RUN_ID] = BrowserRunState.ENDED
    await provider.maintain_leases()

    assert sessions.closes == [lease_ref(1)]


async def test_lease_upkeep_renews_while_the_run_needs_the_browser_for_at_most_an_hour() -> None:
    sessions = FakeSessions()
    clock = [NOW]
    states = {RUN_ID: BrowserRunState.RUNNING}
    provider = ready_provider(sessions, now=lambda: clock[0], run_state=run_states(states))
    await provider.bind_execution(call_at(NOW))

    for minute in range(1, 71):
        clock[0] = NOW + timedelta(minutes=minute)
        if minute == 20:
            states[RUN_ID] = BrowserRunState.AWAITING_APPROVAL
        await provider.maintain_leases()

    # Renewed in fifteen-minute steps five minutes before each expiry, never
    # past sixty minutes; the expired lease is then dropped, not closed.
    assert sessions.renewals == [
        NOW + timedelta(minutes=minutes) for minutes in (25, 35, 45, 55, 60)
    ]
    assert sessions.closes == []
    await provider.bind_execution(call_at(clock[0]))
    assert len(sessions.acquisitions) == 2


async def test_lease_upkeep_never_renews_past_the_run_deadline() -> None:
    sessions = FakeSessions()
    clock = [NOW]
    provider = ready_provider(
        sessions,
        now=lambda: clock[0],
        run_state=run_states({RUN_ID: BrowserRunState.RUNNING}),
    )
    await provider.bind_execution(call_at(NOW, run_deadline_at=NOW + timedelta(minutes=20)))

    clock[0] = NOW + timedelta(minutes=11)
    await provider.maintain_leases()
    clock[0] = NOW + timedelta(minutes=16)
    await provider.maintain_leases()

    assert sessions.renewals == [NOW + timedelta(minutes=20)]


async def test_lease_upkeep_renews_while_an_approved_run_waits_in_the_queue() -> None:
    sessions = FakeSessions()
    clock = [NOW]
    provider = ready_provider(
        sessions,
        now=lambda: clock[0],
        run_state=run_states({RUN_ID: BrowserRunState.RESUMING}),
    )
    await provider.bind_execution(call_at(NOW))

    clock[0] = NOW + timedelta(minutes=11)
    await provider.maintain_leases()

    assert sessions.renewals == [NOW + timedelta(minutes=26)]


async def test_a_run_resumed_in_another_worker_continues_its_lease_and_action_sequence(
    tmp_path: Path,
) -> None:
    hosted = await hosted_service(tmp_path)
    first_worker = ready_provider(hosted.sessions, now=hosted.now)
    await first_worker.bind_execution(call_at(NOW))
    await first_worker.navigate("https://example.org/lesson")
    await first_worker.act(CLICK)
    # The first worker is lost; another worker's provider resumes the run.
    second_worker = ready_provider(hosted.sessions, now=hosted.now)

    await second_worker.bind_execution(call_at(NOW + timedelta(seconds=40)))
    await second_worker.act(
        BrowserAction(
            kind=BrowserActionKind.CLICK,
            expected_revision="revision-2",
            ref="revision-2:0",
        )
    )

    assert len(hosted.runtimes) == 1
    assert len(hosted.runtimes[0].actions) == 2


OTHER_RUN_ID = UUID("00000000-0000-0000-0000-0000000000eb")


@pytest.mark.parametrize(
    "holder",
    [
        BrowserRunState.RUNNING,
        BrowserRunState.RESUMING,
        BrowserRunState.AWAITING_APPROVAL,
    ],
)
async def test_another_run_cannot_take_the_page_of_a_run_that_still_needs_it(
    holder: BrowserRunState,
) -> None:
    sessions = FakeSessions()
    states = {RUN_ID: holder}
    provider = ready_provider(sessions, run_state=run_states(states))
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")

    with pytest.raises(BrowserProviderError) as raised:
        await provider.bind_execution(call_at(NOW, run_id=OTHER_RUN_ID))
    assert raised.value.reason_code == "tool.browser.profile_unavailable"
    assert sessions.closes == []
    # Once the holder is done, the newcomer seals and replaces its lease.
    states[RUN_ID] = BrowserRunState.ENDED
    await provider.bind_execution(call_at(NOW, run_id=OTHER_RUN_ID))

    assert sessions.closes == [lease_ref(1)]
    assert sessions.acquisitions[-1] == (PROFILE_ID, OTHER_RUN_ID, 1)


async def test_another_run_replaces_a_holders_lease_once_it_has_expired() -> None:
    sessions = FakeSessions()
    clock = [NOW]
    provider = ready_provider(
        sessions,
        now=lambda: clock[0],
        run_state=run_states({RUN_ID: BrowserRunState.AWAITING_APPROVAL}),
    )
    await provider.bind_execution(call_at(NOW))
    clock[0] = NOW + LEASE_CAP

    await provider.bind_execution(call_at(clock[0], run_id=OTHER_RUN_ID))

    assert sessions.acquisitions[-1] == (PROFILE_ID, OTHER_RUN_ID, 1)


async def test_lease_upkeep_never_renews_the_lease_of_an_ended_run() -> None:
    sessions = FakeSessions()
    clock = [NOW]
    provider = ready_provider(
        sessions,
        now=lambda: clock[0],
        run_state=run_states({RUN_ID: BrowserRunState.ENDED}),
    )
    await provider.bind_execution(call_at(NOW))

    clock[0] = NOW + timedelta(minutes=11)
    await provider.maintain_leases()

    assert sessions.renewals == []
    assert sessions.closes == [lease_ref(1)]


@pytest.mark.parametrize(
    "status,reason",
    [
        (BrowserProfileStatus.AUTHENTICATION_REQUIRED, "tool.browser.authentication_required"),
        (BrowserProfileStatus.NEEDS_USER, "tool.browser.needs_user"),
        (BrowserProfileStatus.REVOKED, "tool.browser.profile_unavailable"),
    ],
)
async def test_hosted_provider_refuses_non_ready_profile(
    status: BrowserProfileStatus,
    reason: str,
) -> None:
    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile(status)

    provider = HostedBrowserProvider(
        principal=principal(),
        profile_id=PROFILE_ID,
        allowed_origins=("https://example.org",),
        profiles=load,
        sessions=FakeSessions(),
        now=lambda: NOW,
    )

    with pytest.raises(BrowserProviderError) as raised:
        await provider.bind_execution(
            replace(tool_context(), deadline_at=NOW + timedelta(minutes=5))
        )

    assert raised.value.reason_code == reason


async def test_hosted_provider_normalizes_missing_profile_without_leaking_repository_state() -> (
    None
):
    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        raise NotFoundError("browser profile not found")

    provider = HostedBrowserProvider(
        principal=principal(),
        profile_id=PROFILE_ID,
        allowed_origins=("https://example.org",),
        profiles=load,
        sessions=FakeSessions(),
        now=lambda: NOW,
    )

    with pytest.raises(BrowserProviderError) as raised:
        await provider.bind_execution(
            replace(tool_context(), deadline_at=NOW + timedelta(minutes=5))
        )

    assert raised.value.reason_code == "tool.browser.profile_unavailable"
    assert raised.value.retryable is False


async def test_session_bound_provider_resolves_profile_before_enforcing_its_origins() -> None:
    sessions = FakeSessions()
    selected_contexts: list[ToolExecutionContext] = []

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        assert owner == principal()
        assert profile_id == PROFILE_ID
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        selected_contexts.append(context)
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
    )
    context = replace(tool_context(), deadline_at=NOW + timedelta(minutes=5))

    result = await BrowserNavigateTool(provider).execute(
        {"url": "https://example.org/account"},
        context,
    )

    assert result.ok
    assert selected_contexts == [context]
    assert sessions.acquisitions == [(PROFILE_ID, context.run_id, context.attempt_number)]


async def test_session_bound_provider_keeps_a_live_run_lease_until_that_run_ends() -> None:
    sessions = FakeSessions()
    clock = [NOW]

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: clock[0],
    )
    first = replace(tool_context(), deadline_at=NOW + timedelta(seconds=30))
    await provider.bind_execution(first)
    # Another session's call arrives after the first call's own deadline.
    clock[0] = NOW + timedelta(minutes=2)
    await provider.bind_execution(
        replace(
            tool_context(),
            session_id=UUID("00000000-0000-0000-0000-0000000000e9"),
            run_id=UUID("00000000-0000-0000-0000-0000000000ea"),
            deadline_at=clock[0] + timedelta(seconds=30),
        )
    )
    assert sessions.closes == []

    await provider.release_run(first.run_id)

    assert sessions.closes == [f"lease-reference-{first.run_id}-{1:016d}"]


async def test_session_bound_provider_releases_another_sessions_lease_once_its_run_ended() -> None:
    sessions = FakeSessions()
    states = {RUN_ID: BrowserRunState.AWAITING_APPROVAL}

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
        run_state=run_states(states),
    )
    await provider.bind_execution(call_at(NOW))
    # The parked run is cancelled from the API process; this worker's next
    # browser call, in another session, must not wait out the lease.
    states[RUN_ID] = BrowserRunState.ENDED
    await provider.bind_execution(
        call_at(
            NOW + timedelta(seconds=10),
            session_id=UUID("00000000-0000-0000-0000-0000000000e9"),
            run_id=UUID("00000000-0000-0000-0000-0000000000ea"),
        )
    )

    assert sessions.closes == [lease_ref(1)]


@dataclass
class RefusingSessions(FakeSessions):
    """The isolated runtime refuses a grant-authorized act before dispatch."""

    refusals: list[str] = field(default_factory=list)

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        if self.refusals:
            self.act_started.set()
            raise BrowserProviderError(self.refusals.pop(0), retryable=False)
        return await super().act(lease_ref, action, sequence=sequence, constraint=constraint)


@pytest.mark.parametrize(
    "reason", ["tool.browser.grant_not_applicable", "tool.browser.element_not_found"]
)
async def test_action_refusal_keeps_the_lease_and_sequence(reason: str) -> None:
    """Pre-dispatch refusals preserve observation and the next action sequence."""

    sessions = RefusingSessions(refusals=[reason])
    provider = ready_provider(sessions)
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")

    with pytest.raises(BrowserProviderError) as refused:
        await provider.act(CLICK)

    assert (refused.value.reason_code, sessions.closes) == (
        reason,
        [],
    )
    await provider.observe()
    await provider.act(CLICK)
    assert len(sessions.acquisitions) == 1
    assert sessions.sequence == [1]


async def test_grant_refusal_discards_the_cached_observation() -> None:
    """D16: the model must observe again before it can act or be granted."""

    sessions = RefusingSessions(refusals=["tool.browser.grant_not_applicable"])
    provider = ready_provider(sessions)
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")

    with pytest.raises(BrowserProviderError):
        await provider.act(CLICK)
    with pytest.raises(BrowserProviderError) as stale:
        await provider.action_context(CLICK)

    assert stale.value.reason_code == "tool.browser.page_changed"
    assert provider.snapshot() is None


FACTS = BrowserElementFacts(field_kind=BrowserFieldKind.NONE)


@dataclass
class FactSessions(FakeSessions):
    """A newer service: every page carries element facts beside it."""

    async def navigate(self, lease_ref: str, url: str) -> BrowserSnapshot:  # type: ignore[override]
        observation = await super().navigate(lease_ref, url)
        revision = f"revision-{url.rsplit('/', 1)[-1]}"
        observation = observation.model_copy(
            update={
                "revision": revision,
                "elements": (BrowserElement(ref=f"{revision}:0", role="button", name="Continue"),),
            }
        )
        return BrowserSnapshot(
            observation=observation,
            facts=BrowserObservationFacts(revision=revision, elements={f"{revision}:0": FACTS}),
        )


async def test_facts_are_cached_beside_the_observation_per_session() -> None:
    sessions = FactSessions()

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
    )
    other_session = UUID("00000000-0000-0000-0000-0000000000f5")
    first = call_at(NOW)
    second = call_at(NOW, session_id=other_session, run_id=UUID(int=0xF6))
    await provider.bind_execution(first)
    returned = await provider.navigate("https://example.org/a")
    await provider.bind_execution(second)
    await provider.navigate("https://example.org/b")

    mine = await browser_snapshot_in_session(provider, SESSION_ID)
    theirs = await browser_snapshot_in_session(provider, other_session)
    context = await browser_action_context_in_session(
        provider,
        SESSION_ID,
        BrowserAction(
            kind=BrowserActionKind.CLICK, expected_revision="revision-a", ref="revision-a:0"
        ),
    )

    assert isinstance(returned, BrowserObservation)
    assert mine is not None and theirs is not None
    assert (mine.observation.revision, theirs.observation.revision) == ("revision-a", "revision-b")
    assert mine.facts is not None and mine.facts.elements == {"revision-a:0": FACTS}
    assert context is not None and context.revision == "revision-a"
    assert await browser_snapshot_in_session(provider, UUID(int=0xF7)) is None


async def test_act_sends_the_constraint_in_the_request_body() -> None:
    """ADR-0129 section 8.4: the constraint rides in the act body, and only
    when a grant authorized the act."""

    bodies: list[dict[str, object]] = []

    def service(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith(":acquire"):
            return httpx.Response(
                200,
                json={
                    "lease_ref": "lease-reference-" + "1" * 32,
                    "expires_at": body["deadline_at"],
                },
            )
        page = {
            "url": "https://example.org/lesson",
            "revision": "revision-1",
            "elements": [{"ref": "revision-1:0", "role": "button", "name": "Continue"}],
        }
        if request.url.path.endswith(":act"):
            bodies.append(body)
        return httpx.Response(200, json=page)

    constraint = BrowserDispatchConstraint(
        grant_kind="task",
        origins=("https://example.org",),
        path_prefix="/lesson",
        not_after=NOW + timedelta(minutes=30),
        consequence_ceiling="unknown",
        max_text_characters=256,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as client:
        provider = ready_provider(
            HostedBrowserSessionControlPlane(
                base_url="https://browser.example.test",
                credentials=MappingCredentialResolver({"browser_profile_control_plane": "test"}),
                client=client,
            )
        )
        await provider.bind_execution(call_at(NOW))
        await provider.navigate("https://example.org/lesson")
        await provider.act(CLICK, constraint=constraint)
        await provider.act(CLICK)

    assert [body.get("constraint") for body in bodies] == [
        constraint.model_dump(mode="json"),
        None,
    ]
    assert "constraint" not in bodies[1]
    assert [body["sequence"] for body in bodies] == [1, 2]


@pytest.mark.parametrize("session_bound", [False, True])
@pytest.mark.parametrize("authority", ["restricted", "foreign", "tenant", "expanded"])
async def test_browser_binding_accepts_only_same_owner_with_no_broader_authority(
    session_bound: bool, authority: str
) -> None:
    owner = principal()
    sessions = FakeSessions()

    async def load(requested_owner: Principal, requested_id: UUID) -> BrowserProfile:
        assert requested_owner == owner
        assert requested_id == PROFILE_ID
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider: HostedBrowserProvider | SessionBoundHostedBrowserProvider
    if session_bound:
        provider = SessionBoundHostedBrowserProvider(
            principal=owner,
            profiles=load,
            profile_selector=select,
            sessions=sessions,
            now=lambda: NOW,
        )
    else:
        provider = HostedBrowserProvider(
            principal=owner,
            profile_id=PROFILE_ID,
            allowed_origins=profile().allowed_origins,
            profiles=load,
            sessions=sessions,
            now=lambda: NOW,
        )
    restricted = owner.model_copy(update={"scopes": set(), "roles": set()})
    if authority == "foreign":
        restricted = restricted.model_copy(update={"principal_id": "another-owner"})
    if authority == "tenant":
        restricted = restricted.model_copy(update={"tenant_id": "another-tenant"})
    if authority == "expanded":
        restricted = restricted.model_copy(update={"scopes": owner.scopes | {"ungranted.scope"}})
    context = replace(tool_context(), principal=restricted)
    try:
        if authority == "restricted":
            await provider.bind_execution(context)
            assert len(sessions.acquisitions) == 1
        else:
            with pytest.raises(BrowserProviderError, match=r"tool\.browser\.profile_unavailable"):
                await provider.bind_execution(context)
            assert sessions.acquisitions == []
    finally:
        await provider.close()


async def test_expansion_caches_new_facts_without_advancing_the_action_sequence() -> None:
    from agent_core.domain.browser import BrowserObservationExpansion

    class ExpandingSessions(FakeSessions):
        async def expand(
            self, lease_ref: str, request: BrowserObservationExpansion
        ) -> BrowserSnapshot:
            assert lease_ref and request.after == "revision-1:0"
            observation = await self.navigate(lease_ref, "https://example.org/lesson")
            observation = observation.model_copy(update={"revision": "expanded"})
            return BrowserSnapshot(
                observation=observation,
                facts=BrowserObservationFacts(
                    revision="expanded",
                    elements={
                        "revision-1:0": BrowserElementFacts(field_kind=BrowserFieldKind.NONE)
                    },
                ),
            )

    sessions = ExpandingSessions()
    provider = ready_provider(sessions)
    await provider.bind_execution(tool_context())
    expanded = await provider.expand(BrowserObservationExpansion(after="revision-1:0"))
    assert expanded.revision == "expanded"
    assert not sessions.sequence and len(sessions.acquisitions) == 1
    snapshot = provider.snapshot()
    assert snapshot is not None and snapshot.facts is not None
    assert snapshot.facts.revision == "expanded"


async def test_extraction_caches_new_facts_without_advancing_the_action_sequence() -> None:
    from agent_core.domain.browser_extraction import BrowserExtractionRequest
    from tests.unit.test_browser_extraction import extracted_page, extraction_arguments

    class ExpandingSessions(FakeSessions):
        async def extract(
            self, lease_ref: str, request: BrowserExtractionRequest
        ) -> BrowserSnapshot:
            assert lease_ref and request.expected_revision == "revision-1"
            observation = extracted_page(request, "expanded")
            return BrowserSnapshot(
                observation=observation,
                facts=BrowserObservationFacts(
                    revision="expanded",
                    elements={
                        "revision-1:0": BrowserElementFacts(field_kind=BrowserFieldKind.NONE)
                    },
                ),
            )

    sessions = ExpandingSessions()
    provider = ready_provider(sessions)
    await provider.bind_execution(tool_context())
    expanded = await provider.extract(
        BrowserExtractionRequest.model_validate(extraction_arguments()["extract"])
    )
    assert expanded.revision == "expanded"
    assert not sessions.sequence and len(sessions.acquisitions) == 1
    snapshot = provider.snapshot()
    assert snapshot is not None and snapshot.facts is not None
    assert snapshot.facts.revision == "expanded"


async def test_a_service_that_takes_no_acquisition_name_still_serves_the_worker() -> None:
    """A browser-service image rolled back alone answers the name with 400 (ADR-0387)."""
    paths: list[str] = []

    async def service(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        paths.append(request.url.path)
        if request.url.path.endswith(":acquire"):
            if "acquisition_id" in body:
                return httpx.Response(
                    400, json={"error": {"code": "invalid_request", "message": "x"}}
                )
            return httpx.Response(
                200,
                json={"lease_ref": "lease-reference-" + "r" * 32, "expires_at": NOW.isoformat()},
            )
        if request.url.path.endswith(":release-acquisition"):
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}})
        page = {"url": "https://example.org/lesson", "revision": "revision-1", "elements": []}
        return httpx.Response(200, json=page)

    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as client:
        provider = ready_provider(
            HostedBrowserSessionControlPlane(
                base_url="https://browser.example.test",
                credentials=MappingCredentialResolver({"browser_profile_control_plane": "test"}),
                client=client,
            ),
            now=lambda: NOW - timedelta(minutes=1),
        )
        await provider.bind_execution(call_at(NOW - timedelta(minutes=1)))
        observation = await provider.navigate("https://example.org/lesson")
        sessions = provider._sessions
        assert isinstance(sessions, HostedBrowserSessionControlPlane)
        await sessions.release_acquisition("acquisition-" + "z" * 32)

    assert observation.url == "https://example.org/lesson"
    assert [path.rsplit(":", 1)[1] for path in paths[:2]] == ["acquire", "acquire"]


async def test_a_restored_service_gets_named_acquisitions_again() -> None:
    """The fallback is per request, so a name-capable image is named once it is back."""
    legacy = [True]
    named: list[bool] = []

    async def service(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "acquisition_id" in body and legacy[0]:
            return httpx.Response(400, json={"error": {"code": "invalid_request", "message": "x"}})
        named.append("acquisition_id" in body)
        return httpx.Response(
            200,
            json={"lease_ref": "lease-reference-" + "r" * 32, "expires_at": NOW.isoformat()},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as client:
        sessions = HostedBrowserSessionControlPlane(
            base_url="https://browser.example.test",
            credentials=MappingCredentialResolver({"browser_profile_control_plane": "test"}),
            client=client,
        )

        async def acquire() -> None:
            await sessions.acquire(
                PROFILE_ID,
                principal(),
                "provider-reference-" + "p" * 32,
                run_id=RUN_ID,
                attempt_number=1,
                deadline_at=NOW + timedelta(minutes=5),
                acquisition_id=secrets.token_urlsafe(32),
            )

        await acquire()
        legacy[0] = False
        await acquire()

    assert named == [False, True]


async def test_a_close_that_could_not_save_is_reported_once_and_never_retried(
    tmp_path: Path,
) -> None:
    """The browser has stopped; only its state was lost, which no retry recovers."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")
    closes: list[str] = []
    service_close = hosted.sessions.service.close

    async def counted_close(lease_ref: str) -> None:
        closes.append(lease_ref)
        await service_close(lease_ref)

    hosted.sessions.close = counted_close  # type: ignore[method-assign]

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    hosted.sessions.service._store.write = refused_write  # type: ignore[method-assign, assignment]

    with pytest.raises(BrowserProviderError) as failed:
        await provider.release_run(RUN_ID)
    await provider.release_run(RUN_ID)

    assert failed.value.reason_code == "tool.browser.profile_not_saved"
    assert len(closes) == 1
    assert not provider.holds_lease
    assert hosted.runtimes[0].closed


async def test_a_session_close_closes_every_binding_whatever_one_reports() -> None:
    """A failed save in one session's browser never leaves another's browser open."""
    from agent_core.adapters.browser.hosted_provider import _SessionBinding

    closed: list[str] = []

    @dataclass
    class Binding:
        name: str
        error: Exception | None = None
        holds_lease: bool = False
        owes_report: bool = False

        async def close(self) -> None:
            closed.append(self.name)
            if self.error is not None:
                raise self.error

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        return profile().model_copy(update={"id": profile_id})

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=FakeSessions(),
        now=lambda: NOW,
    )
    unsaved = BrowserProviderError("tool.browser.profile_not_saved", retryable=False)
    provider._bindings = {
        UUID(int=1): _SessionBinding(PROFILE_ID, Binding("a", unsaved), NOW),  # type: ignore[arg-type]
        UUID(int=2): _SessionBinding(PROFILE_ID, Binding("b"), NOW),  # type: ignore[arg-type]
    }

    with pytest.raises(BrowserProviderError) as failed:
        await provider.close()

    assert failed.value.reason_code == "tool.browser.profile_not_saved"
    assert closed == ["a", "b"]


async def test_a_late_acquisition_no_call_adopted_is_released_by_name(tmp_path: Path) -> None:
    """Its reference is never kept: a later binding that joins the lease would hold it too."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    release = asyncio.Event()
    original = hosted.sessions.acquire
    closes: list[str] = []

    async def slow(*args: Any, **kwargs: Any) -> BrowserLease:
        await release.wait()
        return await original(*args, **kwargs)

    async def counted_close(lease_ref: str) -> None:
        closes.append(lease_ref)
        await hosted.sessions.service.close(lease_ref)

    hosted.sessions.acquire = slow  # type: ignore[method-assign]
    hosted.sessions.close = counted_close  # type: ignore[method-assign]
    call = asyncio.create_task(provider.bind_execution(call_at(NOW)))
    await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    kept = provider._pending
    assert kept is not None
    release.set()
    await asyncio.wait({kept.task})
    assert kept.task.exception() is None

    await provider.release_run(RUN_ID)

    assert closes == []
    assert len(hosted.sessions.releases) == 1
    assert hosted.runtimes[0].closed


async def test_a_late_unnamed_answer_from_a_rolled_back_service_is_left_to_its_expiry() -> None:
    """That image hands a resumed worker the same reference: closing it could stop its page."""
    paths: list[str] = []
    bodies: list[dict[str, object]] = []
    answer, retried = asyncio.Event(), asyncio.Event()
    lease_ref = "lease-reference-" + "r" * 32

    async def service(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        paths.append(request.url.path.rsplit(":", 1)[1])
        bodies.append(body)
        if request.url.path.endswith(":acquire"):
            if "acquisition_id" in body:
                return httpx.Response(
                    400, json={"error": {"code": "invalid_request", "message": "x"}}
                )
            retried.set()
            await answer.wait()
            return httpx.Response(
                200,
                json={
                    "lease_ref": lease_ref,
                    "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
                },
            )
        if request.url.path.endswith(":release-acquisition"):
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}})
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as client:
        provider = ready_provider(
            HostedBrowserSessionControlPlane(
                base_url="https://browser.example.test",
                credentials=MappingCredentialResolver({"browser_profile_control_plane": "test"}),
                client=client,
            ),
            now=lambda: NOW,
        )
        call = asyncio.create_task(provider.bind_execution(call_at(NOW)))
        waiting = asyncio.create_task(retried.wait())
        done, _ = await asyncio.wait({waiting, call}, timeout=2)
        assert waiting in done, "the unnamed retry was never sent"
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        kept = provider._pending
        assert kept is not None
        answer.set()
        await asyncio.wait({kept.task})
        assert kept.task.exception() is None

        await provider.release_run(RUN_ID)

    assert "close" not in paths
    assert not provider.holds_lease


@dataclass
class FlakyCloseSessions(FakeSessions):
    """A close that fails before reaching the service, while it is down."""

    close_down: bool = False
    calls: list[str] = field(default_factory=list)

    async def acquire(self, profile_id: UUID, *args: Any, **kwargs: Any) -> BrowserLease:
        self.calls.append(f"acquire:{profile_id}")
        return await super().acquire(profile_id, *args, **kwargs)

    async def close(self, lease_ref: str) -> None:
        if self.close_down:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        self.calls.append(f"close:{lease_ref}")
        await super().close(lease_ref)


async def test_switching_back_never_acquires_before_the_old_bindings_close_lands() -> None:
    """A retired binding's owed close would close the lease a replacement joins."""
    second_profile = UUID("00000000-0000-0000-0000-0000000000e6")
    sessions = FlakyCloseSessions()
    selected = [PROFILE_ID]

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        return profile().model_copy(update={"id": profile_id})

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return selected[0]

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
    )
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")
    first_lease = lease_ref(1)
    sessions.close_down = True
    selected[0] = second_profile
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))

    selected[0] = PROFILE_ID
    with pytest.raises(BrowserProviderError) as refused:
        await provider.bind_execution(call_at(NOW))
    assert refused.value.retryable
    assert sessions.calls.count(f"acquire:{PROFILE_ID}") == 1

    sessions.close_down = False
    await provider.bind_execution(call_at(NOW))
    landed = sessions.calls.index(f"close:{first_lease}")
    assert landed < len(sessions.calls) - 1
    assert sessions.calls[-1] == f"acquire:{PROFILE_ID}"


async def test_a_cancelled_session_close_keeps_every_unfinished_binding() -> None:
    """Cleanup interrupted midway still owns what it did not finish."""
    from agent_core.adapters.browser.hosted_provider import _SessionBinding

    blocked = asyncio.Event()

    @dataclass
    class Binding:
        name: str
        block: bool = False
        holds_lease: bool = True

        async def close(self) -> None:
            if self.block:
                blocked.set()
                await asyncio.Event().wait()
            self.holds_lease = False

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        return profile().model_copy(update={"id": profile_id})

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=FakeSessions(),
        now=lambda: NOW,
    )
    first, second = Binding("a", block=True), Binding("b")
    provider._bindings = {
        UUID(int=1): _SessionBinding(PROFILE_ID, first, NOW),  # type: ignore[arg-type]
        UUID(int=2): _SessionBinding(PROFILE_ID, second, NOW),  # type: ignore[arg-type]
    }
    closing = asyncio.create_task(provider.close())
    await blocked.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert provider._retiring == [first, second]  # type: ignore[comparison-overlap]


async def test_an_acquisition_may_be_answered_for_as_long_as_the_worker_waits() -> None:
    """A browser start outlasts the client's ordinary read timeout (ADR-0387)."""
    reads: dict[str, float | None] = {}

    async def service(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions["timeout"]
        reads[request.url.path.rsplit(":", 1)[1]] = timeout["read"]
        if request.url.path.endswith(":acquire"):
            return httpx.Response(
                200,
                json={
                    "lease_ref": "lease-reference-" + "r" * 32,
                    "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
                },
            )
        page = {"url": "https://example.org/lesson", "revision": "revision-1", "elements": []}
        return httpx.Response(200, json=page)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(service), timeout=httpx.Timeout(30.0, connect=5.0)
    ) as client:
        provider = ready_provider(
            HostedBrowserSessionControlPlane(
                base_url="https://browser.example.test",
                credentials=MappingCredentialResolver({"browser_profile_control_plane": "test"}),
                client=client,
            ),
            now=lambda: NOW,
        )
        await provider.bind_execution(call_at(NOW))
        await provider.navigate("https://example.org/lesson")

    acquire_read = reads["acquire"]
    assert acquire_read is not None
    assert acquire_read >= ACQUISITION_CEILING_SECONDS
    assert reads["navigate"] == 30.0


async def test_a_reattached_attempt_still_releases_the_names_that_went_unanswered(
    tmp_path: Path,
) -> None:
    """A later name winning proves nothing of an earlier request still on its way."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    unanswered = provider._owed.uncertain
    assert unanswered is not None
    earlier = unanswered.acquisition_ids

    await provider.bind_execution(call_at(NOW))
    await provider.release_run(RUN_ID)

    assert set(earlier) <= set(hosted.sessions.releases)
    assert not provider.holds_lease


async def test_an_answer_the_worker_could_not_read_still_releases_its_name(
    tmp_path: Path,
) -> None:
    """An unreadable answer is no refusal: the service may have published a lease."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lost_as = BrowserProviderError("tool.browser.output_invalid", retryable=False)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))

    await provider.release_run(RUN_ID)

    assert len(hosted.sessions.releases) == 1
    assert hosted.sessions.service._leases == {}


async def test_a_release_is_still_asked_while_the_service_can_report_its_save(
    tmp_path: Path,
) -> None:
    """Past the lease's own hour the service still holds a failed save's outcome."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    hosted.clock[0] = NOW + timedelta(minutes=61)

    await provider.release_run(RUN_ID)

    assert len(hosted.sessions.releases) == 1


async def test_a_release_given_up_unanswered_is_reported_as_unconfirmed(
    tmp_path: Path,
) -> None:
    """Ending the retries is no confirmation: the save is reported unconfirmed."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    hosted.sessions.release_down = True
    with pytest.raises(BrowserProviderError):
        await provider.release_run(RUN_ID)
    hosted.clock[0] = NOW + timedelta(hours=2, seconds=1)

    with pytest.raises(BrowserProviderError) as given_up:
        await provider.release_run(RUN_ID)

    assert given_up.value.reason_code == "tool.browser.profile_not_saved"
    assert not provider.holds_lease
    sent = len(hosted.sessions.releases)
    # Reported once and gone: the next cleanup asks the service nothing more.
    await provider.release_run(RUN_ID)
    assert len(hosted.sessions.releases) == sent


async def test_a_blocked_close_never_hides_a_release_given_up_unanswered(
    tmp_path: Path,
) -> None:
    """The unconfirmed save is reported even while a close by reference fails."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    hosted.sessions.release_down = True
    with pytest.raises(BrowserProviderError):
        await provider.release_run(RUN_ID)

    closes: list[str] = []

    async def refused_once(lease_ref: str) -> None:
        closes.append(lease_ref)
        if len(closes) == 1:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    hosted.sessions.close = refused_once  # type: ignore[method-assign]
    synthetic = "synthetic-lease-ref-" + "z" * 32
    provider._unclosed.append(synthetic)
    hosted.clock[0] = NOW + timedelta(hours=2, seconds=1)

    with pytest.raises(BrowserProviderError) as given_up:
        await provider.release_run(RUN_ID)

    assert given_up.value.reason_code == "tool.browser.profile_not_saved"
    assert closes == [synthetic]
    assert provider._owed.unreleased == []
    sent = len(hosted.sessions.releases)
    # The close is retried on its own; the expired release is never sent again.
    await provider.release_run(RUN_ID)
    assert closes == [synthetic, synthetic]
    assert len(hosted.sessions.releases) == sent


async def test_a_failing_release_never_hides_a_release_given_up_unanswered(
    tmp_path: Path,
) -> None:
    """Another name's release still failing keeps its place, and the report stands."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    expired = _Unanswered(RUN_ID, 1, ("acquisition-x-" + "x" * 32,), NOW)
    fresh = _Unanswered(RUN_ID, 1, ("acquisition-y-" + "y" * 32,), NOW + timedelta(hours=2))
    provider._owed.unreleased.extend([expired, fresh])
    hosted.sessions.release_down = True
    hosted.clock[0] = NOW + timedelta(hours=2, seconds=1)

    with pytest.raises(BrowserProviderError) as given_up:
        await provider.release_run(RUN_ID)

    assert given_up.value.reason_code == "tool.browser.profile_not_saved"
    assert [entry.acquisition_ids for entry in provider._owed.unreleased] == [fresh.acquisition_ids]


async def test_a_retired_close_still_owed_is_landed_before_the_profile_is_acquired() -> None:
    """An unconfirmed save is reported, but the page's close by reference is still owed."""
    second_profile = UUID("00000000-0000-0000-0000-0000000000e6")
    sessions = FlakyCloseSessions()
    selected = [PROFILE_ID]

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        return profile().model_copy(update={"id": profile_id})

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return selected[0]

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: NOW,
    )
    await provider.bind_execution(call_at(NOW))
    await provider.navigate("https://example.org/lesson")
    sessions.close_down = True
    selected[0] = second_profile
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    retired = provider._retiring[0]
    assert retired._unclosed

    async def unconfirmed(*, strict: bool = True) -> None:
        del strict
        raise BrowserProviderError("tool.browser.profile_not_saved", retryable=False)

    retired.close = unconfirmed  # type: ignore[method-assign]
    selected[0] = PROFILE_ID
    with pytest.raises(BrowserProviderError) as refused:
        await provider.bind_execution(call_at(NOW))

    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert refused.value.retryable
    assert sessions.calls.count(f"acquire:{PROFILE_ID}") == 1
    assert retired in provider._retiring


async def test_releasing_an_earlier_name_never_closes_the_page_a_retry_adopted(
    tmp_path: Path,
) -> None:
    """A delayed earlier request may join the adopted lease; its release spares it."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    original = hosted.sessions.acquire
    resume = asyncio.Event()
    delayed: list[asyncio.Task[BrowserLease]] = []

    async def lost_then_delayed(*args: Any, **kwargs: Any) -> BrowserLease:
        hosted.sessions.acquire = original  # type: ignore[method-assign]

        async def arrives_late() -> BrowserLease:
            await resume.wait()
            return await hosted.sessions.service.acquire(*args, **kwargs)

        delayed.append(asyncio.create_task(arrives_late()))
        raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    hosted.sessions.acquire = lost_then_delayed  # type: ignore[method-assign]
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    await provider.bind_execution(call_at(NOW))
    resume.set()
    await asyncio.wait_for(delayed[0], timeout=2)

    await provider.maintain_leases()

    observation = await provider.navigate("https://example.org/lesson")
    assert observation.url == "https://example.org/lesson"
    assert hosted.sessions.releases


def test_the_browser_proxy_waits_for_an_acquisition_as_long_as_the_worker() -> None:
    """The proxy in front of the service must not end a start the worker still awaits."""
    import re

    from agent_core.adapters.browser.hosted_sessions import ACQUISITION_READ_SECONDS

    nginx = (Path(__file__).resolve().parents[2] / "nginx/veetbot.conf").read_text()
    browser = nginx.split("live/browser.veetbot.com/fullchain.pem;", 1)[1].split("\nserver {", 1)[0]
    assert "location = /v1/browser-sessions:acquire {" in browser
    acquire = browser.split("location = /v1/browser-sessions:acquire {", 1)[1].split("\n    }", 1)[
        0
    ]
    read = re.search(r"proxy_read_timeout (\d+)s;", acquire)
    assert read is not None
    assert int(read.group(1)) > ACQUISITION_READ_SECONDS
    assert "proxy_pass http://127.0.0.1:8081;" in acquire
    assert "proxy_buffering off;" in acquire
    catch_all = browser.split("    location / {", 1)[1]
    assert "proxy_read_timeout 45s;" in catch_all


async def test_each_released_name_says_which_instance_it_was_sent_to(tmp_path: Path) -> None:
    """The service judges an unknown name by the instance it was sent to, name by name."""
    hosted = await hosted_service(tmp_path)
    provider = ready_provider(hosted.sessions, now=hosted.now)
    sent: list[tuple[str, str | None]] = []
    original = hosted.sessions.service.release_acquisition

    async def recorded(acquisition_id: str, **kwargs: Any) -> None:
        sent.append((acquisition_id, kwargs.get("issued_under")))
        await original(acquisition_id, **kwargs)

    hosted.sessions.service.release_acquisition = recorded  # type: ignore[method-assign]
    hosted.sessions.instance = "instance-one"
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    hosted.clock[0] = NOW + timedelta(minutes=2)
    hosted.sessions.instance = "instance-two"
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(hosted.now()))

    await provider.release_run(RUN_ID)

    assert [under for _name, under in sent] == ["instance-one", "instance-two"]
    assert len({name for name, _under in sent}) == 2


async def test_an_expired_binding_reports_a_release_given_up_before_it_is_forgotten(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pruning another session's ended binding never drops an unreported unsaved result."""
    sessions = FakeSessions()
    clock = [NOW]

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    provider = SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=lambda: clock[0],
    )
    await provider.bind_execution(call_at(NOW))
    ended = provider._bindings[SESSION_ID]
    await ended.provider.close()
    ended.provider._owed.unreleased.append(
        _Unanswered(RUN_ID, 1, ("acquisition-x-" + "x" * 32,), NOW)
    )
    clock[0] = NOW + timedelta(hours=2, seconds=1)
    assert not ended.provider.holds_lease

    with caplog.at_level(logging.WARNING):
        await provider.bind_execution(
            call_at(clock[0], session_id=UUID("00000000-0000-0000-0000-0000000000e7"))
        )

    assert "browser_profile_not_saved" in caplog.messages
    assert SESSION_ID not in provider._bindings
    assert ended.provider._owed.unreleased == []


def _session_bound(
    sessions: BrowserSessionControlPlane,
    now: Callable[[], datetime],
    run_state: RunStateReader | None = None,
) -> SessionBoundHostedBrowserProvider:
    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile()

    async def select(context: ToolExecutionContext) -> UUID:
        del context
        return PROFILE_ID

    return SessionBoundHostedBrowserProvider(
        principal=principal(),
        profiles=load,
        profile_selector=select,
        sessions=sessions,
        now=now,
        run_state=run_state,
    )


async def test_an_ended_binding_with_a_lost_acquisition_releases_it_before_it_is_forgotten(
    tmp_path: Path,
) -> None:
    """A binding past its hour still owes the name whose answer was lost."""
    hosted = await hosted_service(tmp_path)

    async def unreadable(run_id: UUID) -> BrowserRunState:
        del run_id
        raise RuntimeError("run state unavailable")

    provider = _session_bound(hosted.sessions, hosted.now, run_state=unreadable)
    hosted.sessions.lose.add("acquire")
    with pytest.raises(BrowserProviderError):
        await provider.bind_execution(call_at(NOW))
    ended = provider._bindings[SESSION_ID].provider
    assert ended._owed.uncertain is not None
    hosted.sessions.lose.discard("acquire")
    hosted.clock[0] = NOW + timedelta(hours=1, seconds=1)
    assert not ended.holds_lease

    await provider.bind_execution(
        call_at(
            hosted.clock[0],
            session_id=UUID("00000000-0000-0000-0000-0000000000e9"),
            run_id=OTHER_RUN_ID,
        )
    )

    assert len(hosted.sessions.releases) == 1
    assert SESSION_ID not in provider._bindings


async def test_a_binding_refreshed_while_it_settles_stays_bound() -> None:
    """A call of the ended session renews its binding mid-settlement: it is kept."""
    sessions = FakeSessions()
    clock = [NOW]
    provider = _session_bound(sessions, lambda: clock[0])
    await provider.bind_execution(call_at(NOW))
    ended = provider._bindings[SESSION_ID]
    await ended.provider.close()
    ended.provider._owed.unreleased.append(
        _Unanswered(RUN_ID, 1, ("acquisition-x-" + "x" * 32,), NOW)
    )
    clock[0] = NOW + timedelta(hours=2, seconds=1)

    original = ended.provider._settle_locked

    async def renewed_while_settling(*, strict: bool) -> None:
        ended.deadline_at = clock[0] + timedelta(minutes=5)
        await original(strict=strict)

    ended.provider._settle_locked = renewed_while_settling  # type: ignore[method-assign]
    await provider.bind_execution(
        call_at(clock[0], session_id=UUID("00000000-0000-0000-0000-0000000000e9"))
    )

    assert provider._bindings.get(SESSION_ID) is ended


async def test_settling_an_ended_binding_never_closes_the_browser_its_renewal_acquired() -> None:
    """Renewed after it was chosen for settlement, its new lease is left alone."""
    sessions = FakeSessions()
    clock = [NOW]
    provider = _session_bound(sessions, lambda: clock[0])
    await provider.bind_execution(call_at(NOW))
    ended = provider._bindings[SESSION_ID]
    await ended.provider.close()
    clock[0] = NOW + timedelta(hours=2, seconds=1)
    selected_until = ended.deadline_at
    # The session's own call renews it, and its provider acquires a new lease,
    # before the settlement chosen earlier runs; the old release is still owed.
    await provider.bind_execution(call_at(clock[0], run_id=OTHER_RUN_ID))
    assert ended.provider._lease is not None
    ended.provider._owed.unreleased.append(
        _Unanswered(RUN_ID, 1, ("acquisition-x-" + "x" * 32,), NOW)
    )
    closed_before = list(sessions.closes)

    await provider._settle_then_forget(SESSION_ID, ended, selected_until)

    assert sessions.closes == closed_before
    assert ended.provider._lease is not None
    assert provider._bindings.get(SESSION_ID) is ended


async def test_session_shutdown_keeps_a_provider_that_still_owes_a_report() -> None:
    """A release failing at its deadline is still reported by a later pass."""
    sessions = FakeSessions()
    clock = [NOW]
    provider = _session_bound(sessions, lambda: clock[0])
    await provider.bind_execution(call_at(NOW))
    bound = provider._bindings[SESSION_ID].provider
    await bound.close()
    clock[0] = NOW + timedelta(hours=2, seconds=1)

    async def failed_at_its_deadline() -> None:
        # The release was sent in time and failed after it: still queued.
        bound._owed.unreleased.append(_Unanswered(RUN_ID, 1, ("acquisition-x-" + "x" * 32,), NOW))
        raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    bound.close = failed_at_its_deadline  # type: ignore[method-assign]
    with pytest.raises(BrowserProviderError):
        await provider.close()

    assert not bound.holds_lease
    assert bound in provider._retiring


@dataclass
class RetriedThenRefusedSessions(NamedSlowAcquisitionSessions):
    """The first send's answer is lost; the retry reaches an instance that refuses it."""

    sends: list[str] = field(default_factory=list)

    async def acquire(
        self,
        profile_id: UUID,
        owner: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        acquisition_id: str | None = None,
    ) -> BrowserLease:
        del profile_id, owner, provider_ref, run_id, attempt_number, deadline_at
        assert acquisition_id is not None
        self.sends.append(acquisition_id)
        if len(self.sends) == 1:
            # The first instance may have published a lease before the link dropped.
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)


async def test_a_retry_refused_after_a_lost_answer_still_owes_the_first_send() -> None:
    """A refusal of the retry proves nothing about the send whose answer was lost."""
    sessions = RetriedThenRefusedSessions()

    async def retry_once(
        acquire: Callable[[], Awaitable[BrowserLease]], context: ToolExecutionContext
    ) -> BrowserLease:
        del context
        try:
            return await acquire()
        except BrowserProviderError as error:
            if not error.retryable:
                raise
            return await acquire()

    async def load(owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner, profile_id
        return profile()

    provider = HostedBrowserProvider(
        principal=principal(),
        profile_id=PROFILE_ID,
        allowed_origins=("https://example.org",),
        profiles=load,
        sessions=sessions,
        now=lambda: NOW,
        acquire_session=retry_once,
    )

    with pytest.raises(BrowserProviderError) as refused:
        await provider.bind_execution(call_at(NOW))
    assert refused.value.reason_code == "tool.browser.profile_unavailable"
    assert len(sessions.sends) == 2

    assert provider.owes_report
    await provider.close()
    assert sessions.released == sessions.sends[:1]
