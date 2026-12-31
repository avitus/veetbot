"""Exclusive hosted browser leases and direct authentication ceremonies."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import pytest

from agent_core.browser_control_plane import sessions as sessions_module
from agent_core.browser_control_plane.filesystem import FilesystemEncryptedProfileStore
from agent_core.browser_control_plane.handoff import DeviceSessionHandoff
from agent_core.browser_control_plane.log_redaction import (
    ExceptionDetailFilter,
    profile_service_log_config,
)
from agent_core.browser_control_plane.models import (
    ProfileMaterialIdentity,
    ProfileMaterialMetadata,
)
from agent_core.browser_control_plane.ports import StaticProfileKeyring
from agent_core.browser_control_plane.service import HostedProfileLifecycleService
from agent_core.browser_control_plane.sessions import (
    MAXIMUM_LIVE_BROWSERS,
    MAXIMUM_REMEMBERED_RELEASES,
    CeremonyCapabilityRejected,
    DeviceHandoffInvalid,
    DeviceSessionRejected,
    HostedProfileSessionService,
)
from agent_core.browser_control_plane.verification import BrowserVerificationCatalog
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserAuthenticationMode,
    BrowserAuthenticationStatus,
    BrowserDispatchConstraint,
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserInteractiveEvent,
    BrowserLabelSource,
    BrowserLease,
    BrowserObservation,
    BrowserObservationFacts,
    BrowserPageEvidence,
    BrowserProviderError,
    BrowserVerificationStage,
    ignore_verification_stage,
)
from agent_core.domain.errors import ConflictError
from tests.contract.support import NOW, principal

PROFILE_ID = UUID("00000000-0000-0000-0000-0000000000f4")
RUN_ID = UUID("00000000-0000-0000-0000-0000000000f5")
PROVIDER_REF = "opaque-session-reference-0000000000000001"


NO_SESSION = b'{"format_version":1}'
SIGNED_OUT = BrowserPageEvidence(on_allowed_origin=True, path="/log-in", challenge_visible=True)


@dataclass
class HandoffScenario:
    """What a device handoff's two verification loads see (ADR-0128 section 4.4)."""

    with_session: BrowserPageEvidence | BaseException | str | None = None
    without_session: BrowserPageEvidence | BaseException | str | None = SIGNED_OUT
    start_error: Exception | None = None
    storage_error: Exception | None = None
    gate: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    # The signed-out browser's start waits on this, if set, and records cancellation.
    signed_out_start_gate: asyncio.Event | None = None
    signed_out_start_cancelled: bool = False
    # The stages each load reports, in order, before its outcome.
    stages: tuple[BrowserVerificationStage, ...] = (BrowserVerificationStage.NAVIGATE,)
    # The signed-out load holds the event loop this long before it returns.
    signed_out_blocks_seconds: float = 0
    with_observation: BrowserObservation | None = None
    without_observation: BrowserObservation | None = None
    # What the signed-in page shows by its second look, if not what its load saw.
    with_session_later: BrowserPageEvidence | None = None


@dataclass
class FakeSessionRuntime:
    initial_material: bytes | None = None
    allowed_origins: tuple[str, ...] = ()
    headed: bool = False
    sealed_material: bytes = b'{"format_version":1,"sealed":true}'
    authentication: BrowserAuthenticationStatus = BrowserAuthenticationStatus.READY
    closed: bool = False
    actions: list[BrowserAction] = field(default_factory=list)
    observe_started: asyncio.Event | None = None
    observe_release: asyncio.Event | None = None
    navigate_error: Exception | None = None
    # The page loaded, but reading it for an agent failed.
    read_error: Exception | None = None
    observe_error: Exception | None = None
    # Device-handoff verification: what each load shows, keyed by whether the
    # runtime started with a session, and the failures a scenario injects.
    scenario: HandoffScenario | None = None
    evidence_urls: list[str] = field(default_factory=list)
    settle_limits: list[float | None] = field(default_factory=list)
    challenge_deadlines: list[float | None] = field(default_factory=list)
    later_looks: list[str] = field(default_factory=list)
    later_look_requests: list[tuple[float, float]] = field(default_factory=list)
    status_delay_seconds: float = 0.0
    # Successive answers to authentication_status, then ``authentication``.
    authentication_samples: list[BrowserAuthenticationStatus] = field(default_factory=list)
    status_checks: int = 0
    # ADR-0129: the facts this runtime reports, by observation revision.
    known_facts: dict[str, BrowserObservationFacts] = field(default_factory=dict)
    # ADR-0129: every grant-constrained act, with the service clock it carried.
    constrained: list[tuple[BrowserDispatchConstraint, datetime]] = field(default_factory=list)

    def set_interactive_authentication(self) -> None:
        """The fake has no automatic login guard to bypass for its ceremony."""

    async def start(
        self,
        material: bytes,
        allowed_origins: tuple[str, ...],
        *,
        headed: bool,
    ) -> None:
        self.initial_material = material
        self.allowed_origins = allowed_origins
        self.headed = headed
        scenario = self.scenario
        if scenario is not None and scenario.signed_out_start_gate is not None:
            if material == NO_SESSION:
                try:
                    await scenario.signed_out_start_gate.wait()
                except asyncio.CancelledError:
                    scenario.signed_out_start_cancelled = True
                    raise
            elif scenario.start_error is not None:
                raise scenario.start_error
        elif scenario is not None and scenario.start_error is not None:
            raise scenario.start_error

    async def navigate(self, url: str) -> BrowserObservation:
        """Simulate the browser navigation result needed by this failure-path regression."""
        if self.navigate_error is not None:
            raise self.navigate_error
        if self.read_error is not None:
            raise self.read_error
        return BrowserObservation(url=url, revision="revision-1", text="safe observation")

    async def open_for_sign_in(self, url: str) -> None:
        del url
        if self.navigate_error is not None:
            raise self.navigate_error

    async def page_url(self) -> str:
        return (await self._current_page()).url

    async def observe(self) -> BrowserObservation:
        if self.observe_error is not None:
            raise self.observe_error
        return await self._current_page()

    async def _current_page(self) -> BrowserObservation:
        if self.observe_started is not None:
            self.observe_started.set()
        if self.observe_release is not None:
            await self.observe_release.wait()
        if self.scenario is not None:
            override = (
                self.scenario.with_observation
                if self.signed_in
                else self.scenario.without_observation
            )
            if override is not None:
                return override
        return BrowserObservation(
            url=self.allowed_origins[0] + "/current",
            revision="revision-1",
        )

    async def act(self, action: BrowserAction) -> BrowserObservation:
        self.actions.append(action)
        return BrowserObservation(
            url=self.allowed_origins[0] + "/current",
            revision="revision-2",
        )

    async def act_within_grant(
        self,
        action: BrowserAction,
        constraint: BrowserDispatchConstraint,
        *,
        now: datetime,
    ) -> BrowserObservation:
        self.constrained.append((constraint, now))
        return await self.act(action)

    @property
    def signed_in(self) -> bool:
        return self.initial_material not in {None, NO_SESSION}

    def facts(self, revision: str) -> BrowserObservationFacts | None:
        return self.known_facts.get(revision)

    async def load_page_evidence(
        self,
        url: str,
        *,
        on_stage: Callable[[BrowserVerificationStage], None] = ignore_verification_stage,
        challenge_deadline: float | None = None,
        settle_seconds: float | None = None,
        empty_session: bool = False,
    ) -> BrowserPageEvidence:
        self.evidence_urls.append(url)
        self.settle_limits.append(settle_seconds)
        self.challenge_deadlines.append(challenge_deadline)
        scenario = self.scenario or HandoffScenario()
        if scenario.gate is not None:
            scenario.started.set()
            await scenario.gate.wait()
        for stage in scenario.stages:
            on_stage(stage)
        outcome = scenario.with_session if self.signed_in else scenario.without_session
        if outcome == "hang":
            await asyncio.sleep(3600)
        if not self.signed_in and scenario.signed_out_blocks_seconds:
            time.sleep(scenario.signed_out_blocks_seconds)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is None:
            return BrowserPageEvidence(
                on_allowed_origin=True, path=urlsplit(url).path or "/", challenge_visible=False
            )
        assert isinstance(outcome, BrowserPageEvidence)
        return outcome

    async def look_again_by(
        self, url: str, *, observed_seconds: float, deadline: float
    ) -> BrowserPageEvidence:
        self.later_looks.append(url)
        self.later_look_requests.append((observed_seconds, deadline))
        if self.scenario is not None and self.scenario.with_session_later is not None:
            return self.scenario.with_session_later
        return BrowserPageEvidence(
            on_allowed_origin=True,
            path=urlsplit(url).path or "/",
            challenge_visible=False,
            observed_seconds=observed_seconds,
        )

    async def storage_state(self) -> bytes:
        if self.scenario is not None and self.scenario.storage_error is not None:
            raise self.scenario.storage_error
        return self.sealed_material

    async def authentication_status(self) -> BrowserAuthenticationStatus:
        self.status_checks += 1
        await asyncio.sleep(self.status_delay_seconds)
        if self.authentication_samples:
            return self.authentication_samples.pop(0)
        return self.authentication

    async def interactive_frame(self) -> bytes:
        return b"synthetic-png-frame"

    async def interactive_event(self, event: BrowserInteractiveEvent) -> None:
        del event

    async def close(self) -> None:
        self.closed = True


def services(
    tmp_path: Path,
    *,
    first_navigate_error: Exception | None = None,
    scenario: HandoffScenario | None = None,
    verification_seconds: float = 30.0,
    verification: BrowserVerificationCatalog | None = None,
) -> tuple[
    HostedProfileLifecycleService,
    HostedProfileSessionService,
    list[FakeSessionRuntime],
    list[datetime],
]:
    """Build isolated hosted-session fixtures for the shared authentication contract."""
    keyring = StaticProfileKeyring(
        {"key-v1": hashlib.sha256(b"synthetic-session-key").digest()},
        current_version="key-v1",
    )
    store = FilesystemEncryptedProfileStore(tmp_path / "profiles", keyring)
    runtimes: list[FakeSessionRuntime] = []
    times = [NOW]

    def runtime_factory(tenant_id: str) -> FakeSessionRuntime:
        """Create and retain a fake browser runtime for lifecycle assertions."""
        assert tenant_id == principal().tenant_id
        runtime = FakeSessionRuntime(
            navigate_error=first_navigate_error if not runtimes else None,
            scenario=scenario,
        )
        runtimes.append(runtime)
        return runtime

    sessions = HostedProfileSessionService(
        store,
        runtime_factory=runtime_factory,
        now=lambda: times[0],
        process_secret=b"synthetic-process-secret-with-32-bytes",
        ceremony_base_url="https://browser-login.example.test",
        verification_seconds=verification_seconds,
        verification=verification,
        sweep_sample_seconds=0,
    )
    lifecycle = HostedProfileLifecycleService(
        store,
        reference_factory=lambda: PROVIDER_REF,
        invalidate_profile=sessions.invalidate_profile,
    )
    return lifecycle, sessions, runtimes, times


async def provision(lifecycle: HostedProfileLifecycleService) -> None:
    await lifecycle.provision(PROFILE_ID, principal(), ("https://example.org",))


async def test_remote_ready_claim_requires_a_protected_page(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=HandoffScenario(with_session=None, without_session=None)
    )
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/public"
    )
    assert runtimes[0].authentication is BrowserAuthenticationStatus.READY
    result = await sessions.refresh_authentication(ceremony.id, principal())
    assert result.status is not BrowserAuthenticationStatus.READY, (
        "a public page and storage are not sign-in proof"
    )
    assert not runtimes[0].closed


async def test_hosted_session_lease_is_scoped_exclusive_and_seals_server_side(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)

    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )
    replay = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )
    with pytest.raises(ConflictError):
        await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=UUID("00000000-0000-0000-0000-0000000000f6"),
            attempt_number=1,
            deadline_at=NOW + timedelta(minutes=10),
            acquisition_id=secrets.token_urlsafe(32),
        )

    observed = await sessions.navigate(lease.lease_ref, "https://example.org/lesson")
    await sessions.act(
        lease.lease_ref,
        BrowserAction(
            kind=BrowserActionKind.CLICK,
            expected_revision="revision-1",
            ref="revision-1:0",
        ),
        sequence=1,
    )
    await sessions.close(lease.lease_ref)

    assert replay.lease_ref == lease.lease_ref
    assert observed.url == "https://example.org/lesson"
    assert runtimes[0].initial_material is not None
    assert runtimes[0].closed is True
    assert PROVIDER_REF not in repr(lease)


async def test_a_run_attempt_lease_runs_in_a_headed_browser(tmp_path: Path) -> None:
    """A website that refuses a headless browser still serves the owner's agent (ADR-0145)."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)

    await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )

    assert runtimes[0].headed is True


async def test_revocation_fences_and_closes_live_lease(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )

    await lifecycle.revoke(PROFILE_ID, principal(), PROVIDER_REF)

    assert runtimes[0].closed is True
    with pytest.raises(BrowserProviderError) as raised:
        await sessions.observe(lease.lease_ref)
    assert raised.value.reason_code == "tool.browser.profile_unavailable"


async def test_expired_lease_fails_without_sealing_client_material(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(seconds=1),
        acquisition_id=secrets.token_urlsafe(32),
    )
    times[0] = NOW + timedelta(seconds=2)

    with pytest.raises(BrowserProviderError) as raised:
        await sessions.observe(lease.lease_ref)

    assert raised.value.reason_code == "tool.browser.profile_unavailable"
    assert runtimes[-1].closed is True


async def test_expired_lease_waits_for_an_active_operation_before_closing(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(seconds=1),
        acquisition_id=secrets.token_urlsafe(32),
    )
    runtime = runtimes[-1]
    runtime.observe_started = asyncio.Event()
    runtime.observe_release = asyncio.Event()
    active = asyncio.create_task(sessions.observe(lease.lease_ref))
    await runtime.observe_started.wait()
    times[0] = NOW + timedelta(seconds=2)

    expiry = asyncio.create_task(sessions.observe(lease.lease_ref))
    await asyncio.sleep(0)

    assert runtime.closed is False
    runtime.observe_release.set()
    await active
    with pytest.raises(BrowserProviderError):
        await expiry
    assert runtime.closed is True


async def test_repeated_acquire_for_the_same_attempt_reattaches_to_its_live_lease(
    tmp_path: Path,
) -> None:
    """A retry whose first response was lost gets the live lease, not a conflict."""
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    first = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=15),
        acquisition_id=secrets.token_urlsafe(32),
    )
    times[0] = NOW + timedelta(seconds=40)

    retried = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=times[0] + timedelta(minutes=15),
        acquisition_id=secrets.token_urlsafe(32),
    )

    assert retried == first
    assert len(runtimes) == 1
    with pytest.raises(ConflictError):
        await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RUN_ID,
            attempt_number=2,
            deadline_at=times[0] + timedelta(minutes=15),
            acquisition_id=secrets.token_urlsafe(32),
        )


async def test_reattaching_to_a_lease_continues_its_action_sequence(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=15),
        acquisition_id=secrets.token_urlsafe(32),
    )
    await sessions.act(
        lease.lease_ref,
        BrowserAction(
            kind=BrowserActionKind.CLICK,
            expected_revision="revision-1",
            ref="revision-1:0",
        ),
        sequence=1,
    )
    times[0] = NOW + timedelta(seconds=40)

    reattached = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=times[0] + timedelta(minutes=15),
        acquisition_id=secrets.token_urlsafe(32),
    )

    assert lease.sequence == 0
    assert reattached.lease_ref == lease.lease_ref
    assert reattached.sequence == 1
    assert len(runtimes) == 1


async def test_closing_an_expired_lease_does_not_seal_its_state(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(seconds=1),
        acquisition_id=secrets.token_urlsafe(32),
    )
    # A used lease, whose close saves the browser state (ADR-0387).
    await sessions.navigate(lease.lease_ref, "https://example.org/lesson")
    times[0] = NOW + timedelta(seconds=2)

    # A queued close retried after expiry reaches the service before any sweep.
    # The browser stops unsaved, which the close reports rather than confirms.
    with pytest.raises(BrowserProviderError) as unsaved:
        await sessions.close(lease.lease_ref)
    assert unsaved.value.reason_code == "tool.browser.profile_not_saved"
    await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=UUID("00000000-0000-0000-0000-0000000000f6"),
        attempt_number=1,
        deadline_at=times[0] + timedelta(minutes=5),
        acquisition_id=secrets.token_urlsafe(32),
    )

    assert runtimes[0].closed is True
    assert runtimes[1].initial_material == runtimes[0].initial_material
    assert runtimes[1].initial_material != runtimes[0].sealed_material


async def test_lease_renews_in_fifteen_minute_steps_for_at_most_an_hour(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=15),
        acquisition_id=secrets.token_urlsafe(32),
    )

    times[0] = NOW + timedelta(minutes=10)
    first = await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(hours=2))
    expiries = [first.expires_at]
    for minute in (20, 30, 40, 50, 55):
        times[0] = NOW + timedelta(minutes=minute)
        renewed = await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(hours=2))
        expiries.append(renewed.expires_at)
    await sessions.observe(lease.lease_ref)

    # Each request adds at most fifteen minutes; the lease never outlives an hour.
    assert first == BrowserLease(lease_ref=lease.lease_ref, expires_at=NOW + timedelta(minutes=25))
    assert expiries == [NOW + timedelta(minutes=minutes) for minutes in (25, 35, 45, 55, 60, 60)]
    times[0] = NOW + timedelta(minutes=60)
    with pytest.raises(BrowserProviderError) as raised:
        await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(hours=2))
    assert raised.value.reason_code == "tool.browser.profile_unavailable"
    assert runtimes[0].closed is True


async def test_renewal_cannot_checkpoint_a_lease_that_expired_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/notebook")
    writes = record_writes(sessions)
    require = sessions._require_lease

    async def expire_before_extension(lease_ref: str) -> Any:
        state = await require(lease_ref)
        times[0] = lease.expires_at
        return state

    monkeypatch.setattr(sessions, "_require_lease", expire_before_extension)
    with pytest.raises(BrowserProviderError, match="profile_unavailable"):
        await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(hours=1))
    with pytest.raises(BrowserProviderError, match="profile_not_saved"):
        await sessions.close(lease.lease_ref)
    assert runtimes[0].closed
    assert writes == []


async def test_lease_renewal_is_refused_once_the_profile_is_revoked(tmp_path: Path) -> None:
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=15),
        acquisition_id=secrets.token_urlsafe(32),
    )

    await lifecycle.revoke(PROFILE_ID, principal(), PROVIDER_REF)

    with pytest.raises(BrowserProviderError) as raised:
        await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=30))
    assert raised.value.reason_code == "tool.browser.profile_unavailable"


async def assert_authentication_ceremony_is_direct_single_use_and_runtime_decided(
    tmp_path: Path,
    runtime_status: BrowserAuthenticationStatus,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)

    ceremony = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )
    runtimes[0].authentication = runtime_status
    public_before = await sessions.authentication_status(ceremony.id, principal())
    result = await sessions.refresh_authentication(ceremony.id, principal())

    assert ceremony.launch_url is not None
    assert "#capability=" in ceremony.launch_url
    assert public_before.launch_url is None
    assert result.status is runtime_status
    assert "capability" not in result.model_dump_json()
    if runtime_status is BrowserAuthenticationStatus.READY:
        assert runtimes[0].closed is True


async def test_a_sign_in_finishes_on_a_page_too_busy_for_an_agent_to_read(
    tmp_path: Path,
) -> None:
    """Finishing only needs where the owner landed, not a reading of the page."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    runtimes[0].authentication = BrowserAuthenticationStatus.READY
    runtimes[0].observe_error = BrowserProviderError("tool.browser.page_changed", retryable=False)

    result = await sessions.refresh_authentication(ceremony.id, principal())

    assert result.status is BrowserAuthenticationStatus.READY


@pytest.mark.parametrize(
    "runtime_status",
    [
        BrowserAuthenticationStatus.READY,
        BrowserAuthenticationStatus.NEEDS_USER,
        BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED,
    ],
)
async def test_authentication_ceremony_is_direct_single_use_and_runtime_decided(
    tmp_path: Path,
    runtime_status: BrowserAuthenticationStatus,
) -> None:
    await assert_authentication_ceremony_is_direct_single_use_and_runtime_decided(
        tmp_path,
        runtime_status=runtime_status,
    )


async def test_restarted_service_never_reissues_a_ceremony_capability(tmp_path: Path) -> None:
    """A capability that can write profile material must never repeat (ADR-0128 D3).

    A restarted service keeps its store and process secret, so a capability
    derived from them and a per-process counter would be issued again.
    """

    lifecycle, first, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    before = await first.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )
    await first.cancel_authentication(before.id, principal())
    _lifecycle, restarted, _restarted_runtimes, _restarted_times = services(tmp_path)

    after = await restarted.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )

    assert before.launch_url is not None and after.launch_url is not None
    before_capability = before.launch_url.split("#capability=", 1)[1]
    after_capability = after.launch_url.split("#capability=", 1)[1]
    assert before_capability != after_capability
    assert before.id != after.id
    assert len(after_capability) == 43


async def test_authentication_scope_mismatch_and_caller_asserted_success_are_absent(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )
    foreign = principal().model_copy(update={"principal_id": "principal-b"})

    with pytest.raises(ConflictError):
        await sessions.authentication_status(ceremony.id, foreign)

    public_methods = {
        name
        for name in dir(sessions)
        if not name.startswith("_") and callable(getattr(sessions, name))
    }
    assert "complete_authentication" not in public_methods
    assert "submit_credential" not in public_methods


async def assert_authentication_cancellation_is_scoped_idempotent_and_closes_runtime(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )

    cancelled = await sessions.cancel_authentication(ceremony.id, principal())
    replay = await sessions.cancel_authentication(ceremony.id, principal())

    assert cancelled.status is BrowserAuthenticationStatus.CANCELLED
    assert replay == cancelled
    assert runtimes[0].closed is True


async def test_authentication_cancellation_is_scoped_idempotent_and_closes_runtime(
    tmp_path: Path,
) -> None:
    await assert_authentication_cancellation_is_scoped_idempotent_and_closes_runtime(tmp_path)


async def test_terminal_outcome_is_retained_for_a_day(tmp_path: Path) -> None:
    """ADR-0128 D16: an outcome no client read in minutes is still there for a day."""

    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )
    times[0] = ceremony.expires_at + timedelta(seconds=1)

    expired = await sessions.authentication_status(ceremony.id, principal())
    replay = await sessions.cancel_authentication(ceremony.id, principal())

    assert expired.status is BrowserAuthenticationStatus.EXPIRED
    assert replay == expired

    times[0] += timedelta(minutes=5, seconds=1)
    try:
        after_minutes = await sessions.authentication_status(ceremony.id, principal())
    except ConflictError:
        pytest.fail("a finished ceremony was forgotten after five minutes")
    times[0] = expired.expires_at + timedelta(seconds=1) + timedelta(hours=23, minutes=59)
    after_a_day_less_a_minute = await sessions.authentication_status(ceremony.id, principal())
    times[0] += timedelta(minutes=1)
    with pytest.raises(ConflictError):
        await sessions.authentication_status(ceremony.id, principal())

    assert after_minutes == expired
    assert after_a_day_less_a_minute == expired


@pytest.mark.parametrize(
    ("launch_error", "expected_reason", "expected_retryable"),
    [
        (
            BrowserProviderError("tool.browser.url_disallowed", retryable=False),
            "tool.browser.url_disallowed",
            False,
        ),
        (
            RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://example.org/"),
            "tool.browser.provider_unavailable",
            True,
        ),
    ],
)
async def test_authentication_launch_navigation_failure_is_stable_and_discards_runtime(
    tmp_path: Path,
    launch_error: Exception,
    expected_reason: str,
    expected_retryable: bool,
) -> None:
    """A refused redirect or a lost browser leaves no raw text and no dead ceremony."""

    lifecycle, sessions, runtimes, _times = services(tmp_path, first_navigate_error=launch_error)
    await provision(lifecycle)

    with pytest.raises(BrowserProviderError) as raised:
        await sessions.begin_authentication(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            login_url="https://example.org/login",
        )
    retried = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )

    assert raised.value.reason_code == expected_reason
    assert raised.value.retryable is expected_retryable
    assert "ERR_TUNNEL" not in str(raised.value)
    assert runtimes[0].closed is True
    assert retried.launch_url is not None
    assert len(runtimes) == 2
    assert runtimes[1].closed is False


async def test_a_sign_in_page_that_cannot_be_read_still_opens_for_the_owner(
    tmp_path: Path,
) -> None:
    """Production, 2026-11-02: Chase's page kept moving, and reading it ended the sign-in."""

    lifecycle, _unused, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    keyring = StaticProfileKeyring(
        {"key-v1": hashlib.sha256(b"synthetic-session-key").digest()},
        current_version="key-v1",
    )

    def moving_page(tenant_id: str) -> FakeSessionRuntime:
        del tenant_id
        runtime = FakeSessionRuntime(
            read_error=BrowserProviderError("tool.browser.page_changed", retryable=False)
        )
        runtimes.append(runtime)
        return runtime

    sessions = HostedProfileSessionService(
        FilesystemEncryptedProfileStore(tmp_path / "profiles", keyring),
        runtime_factory=moving_page,
        now=lambda: NOW,
        process_secret=b"synthetic-process-secret-with-32-bytes",
        ceremony_base_url="https://browser-login.example.test",
    )

    ceremony = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/login",
    )

    assert ceremony.launch_url is not None
    assert ceremony.status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    assert runtimes[-1].closed is False


# --- ADR-0128: device sign-in handoff --------------------------------------

SESSION_SENTINEL = "device-session-sentinel-value"


def device_handoff(**overrides: object) -> DeviceSessionHandoff:
    body: dict[str, object] = {
        "confirmed_url": "https://example.org/learn#unit",
        "cookies": [
            {
                "name": "session",
                "value": SESSION_SENTINEL,
                "domain": ".example.org",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "tracker",
                "value": "foreign",
                "domain": ".example.net",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": True,
                "sameSite": "None",
            },
        ],
        "origins": [
            {"origin": "https://example.org", "localStorage": [{"name": "k", "value": "v"}]}
        ],
    }
    body.update(overrides)
    return DeviceSessionHandoff.model_validate(body)


async def begin_device(sessions: HostedProfileSessionService) -> tuple[UUID, str]:
    view = await sessions.begin_authentication(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        login_url="https://example.org/",
        mode=BrowserAuthenticationMode.DEVICE,
    )
    assert view.launch_url is not None
    return view.id, view.launch_url.split("#capability=", 1)[1]


async def sealed_material(sessions: HostedProfileSessionService) -> bytes:
    store = sessions._store  # noqa: SLF001 - the contract inspects what was sealed
    metadata = await store.find_by_profile(PROFILE_ID)
    assert metadata is not None
    return await store.load(metadata.identity())


def record_writes(sessions: HostedProfileSessionService) -> list[bytes]:
    writes: list[bytes] = []
    store = sessions._store  # noqa: SLF001 - the contract records sealing
    original = store.write

    async def write(identity: ProfileMaterialIdentity, material: bytes) -> ProfileMaterialMetadata:
        writes.append(material)
        return await original(identity, material)

    store.write = write  # type: ignore[method-assign]
    return writes


async def verification_started(scenario: HandoffScenario, task: asyncio.Task[Any]) -> None:
    """Wait until a handoff's verification loads begin, or its task ends first."""

    started = asyncio.ensure_future(scenario.started.wait())
    await asyncio.wait({started, task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    started.cancel()
    assert scenario.started.is_set(), "the handoff never began verifying"


async def ceremony_status(
    sessions: HostedProfileSessionService, ceremony_id: UUID
) -> BrowserAuthenticationStatus:
    return (await sessions.authentication_status(ceremony_id, principal())).status


async def assert_device_handoff_is_single_use_scope_filtered_and_service_decided(
    tmp_path: Path,
) -> None:
    """Gate 9 (ADR-0128): one handoff, filtered to the profile, decided by the service."""

    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    assert runtimes == []

    await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY
    assert await sealed_material(sessions) == b'{"format_version":1,"sealed":true}'
    with_session, without_session = runtimes
    seeded = json.loads(with_session.initial_material or b"{}")
    assert [cookie["domain"] for cookie in seeded["storage_state"]["cookies"]] == [".example.org"]
    assert without_session.initial_material == NO_SESSION
    assert (
        with_session.evidence_urls == without_session.evidence_urls == ["https://example.org/learn"]
    )
    assert with_session.closed and without_session.closed
    with pytest.raises(CeremonyCapabilityRejected):
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    assert len(runtimes) == 2

    _lifecycle, unconfirmed, _runtimes, _times = services(
        tmp_path / "unconfirmed", scenario=HandoffScenario(without_session=None)
    )
    await provision(_lifecycle)
    other_id, other_capability = await begin_device(unconfirmed)
    with pytest.raises(DeviceSessionRejected) as rejected:
        await unconfirmed.accept_device_session(other_id, other_capability, device_handoff())
    assert rejected.value.code == "session_unconfirmed"


async def test_device_handoff_is_single_use_scope_filtered_and_service_decided(
    tmp_path: Path,
) -> None:
    await assert_device_handoff_is_single_use_scope_filtered_and_service_decided(tmp_path)


async def test_device_verification_loads_both_pages_in_headed_browsers(tmp_path: Path) -> None:
    """The signed-out control must be the browser the session will be used in (ADR-0145)."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    with_session, without_session = runtimes
    assert with_session.headed is True
    assert without_session.headed is True


async def more_profiles(
    sessions: HostedProfileSessionService, count: int
) -> list[tuple[UUID, str]]:
    """Provision further profiles for the same owner, each with its own reference."""
    references = [f"opaque-session-reference-{index:016d}" for index in range(2, 2 + count)]
    pending = iter(references)
    lifecycle = HostedProfileLifecycleService(
        sessions._store,  # noqa: SLF001 - the same store the service reads
        reference_factory=lambda: next(pending),
        invalidate_profile=sessions.invalidate_profile,
    )
    profiles = [UUID(int=0xB000 + index) for index in range(count)]
    for profile_id in profiles:
        await lifecycle.provision(profile_id, principal(), ("https://example.org",))
    return list(zip(profiles, references, strict=True))


async def lease_for(
    sessions: HostedProfileSessionService, profile: tuple[UUID, str]
) -> BrowserLease:
    profile_id, reference = profile
    return await sessions.acquire(
        profile_id,
        principal(),
        reference,
        run_id=UUID(int=profile_id.int + 0x100),
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )


async def test_a_browser_beyond_the_service_limit_is_refused_until_one_closes(
    tmp_path: Path,
) -> None:
    """Headed browsers share one container: a fourth would risk all of them (ADR-0145)."""
    _lifecycle, sessions, runtimes, _times = services(tmp_path)
    profiles = await more_profiles(sessions, MAXIMUM_LIVE_BROWSERS + 1)
    leases = [await lease_for(sessions, profile) for profile in profiles[:MAXIMUM_LIVE_BROWSERS]]

    with pytest.raises(BrowserProviderError) as refused:
        await lease_for(sessions, profiles[-1])

    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert refused.value.retryable is True
    assert len(runtimes) == MAXIMUM_LIVE_BROWSERS

    await sessions.close(leases[0].lease_ref)
    await lease_for(sessions, profiles[-1])

    assert len(runtimes) == MAXIMUM_LIVE_BROWSERS + 1


async def test_a_remote_ceremony_counts_against_the_browser_limit(tmp_path: Path) -> None:
    _lifecycle, sessions, runtimes, _times = services(tmp_path)
    profiles = await more_profiles(sessions, MAXIMUM_LIVE_BROWSERS + 1)
    for profile in profiles[: MAXIMUM_LIVE_BROWSERS - 1]:
        await lease_for(sessions, profile)
    ceremony_profile, ceremony_reference = profiles[MAXIMUM_LIVE_BROWSERS - 1]
    await sessions.begin_authentication(
        ceremony_profile, principal(), ceremony_reference, login_url="https://example.org/"
    )

    with pytest.raises(BrowserProviderError) as refused:
        await sessions.begin_authentication(
            profiles[-1][0], principal(), profiles[-1][1], login_url="https://example.org/"
        )
    with pytest.raises(BrowserProviderError):
        await lease_for(sessions, profiles[-1])

    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert len(runtimes) == MAXIMUM_LIVE_BROWSERS


async def test_remote_verification_reserves_both_control_browsers(tmp_path: Path) -> None:
    """The remote sign-in browser and its two verification loads share the cap."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    profiles = await more_profiles(sessions, 1)
    lease = await lease_for(sessions, profiles[0])
    ceremony_id = await begin_remote(sessions)
    with pytest.raises(BrowserProviderError, match="provider_unavailable"):
        await sessions.refresh_authentication(ceremony_id, principal())
    assert len(runtimes) == 2
    await sessions.close(lease.lease_ref)
    ready = await sessions.refresh_authentication(ceremony_id, principal())
    assert ready.status is BrowserAuthenticationStatus.READY
    assert all(runtime.closed for runtime in runtimes)


async def test_surface_poll_during_remote_verification_does_not_deadlock(tmp_path: Path) -> None:
    """A frame poll cannot hold admission while waiting for verification's page lock."""
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    view = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert view.launch_url is not None
    capability = view.launch_url.split("#capability=", 1)[1]
    verifying = asyncio.create_task(sessions.refresh_authentication(view.id, principal()))
    await scenario.started.wait()
    frame = asyncio.create_task(sessions.authentication_frame(view.id, capability))
    await asyncio.sleep(0.01)
    assert scenario.gate is not None
    scenario.gate.set()
    try:
        results = await asyncio.wait_for(
            asyncio.gather(verifying, frame, return_exceptions=True), timeout=1
        )
    finally:
        verifying.cancel()
        frame.cancel()
        await asyncio.gather(verifying, frame, return_exceptions=True)
    assert not isinstance(results[0], BaseException)
    assert results[0].status is BrowserAuthenticationStatus.READY


async def test_a_verification_without_room_for_both_browsers_is_unavailable(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    profiles = await more_profiles(sessions, MAXIMUM_LIVE_BROWSERS - 1)
    leases = [await lease_for(sessions, profile) for profile in profiles]
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(BrowserProviderError) as refused:
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED
    assert len(runtimes) == MAXIMUM_LIVE_BROWSERS - 1
    assert writes == []

    await sessions.close(leases[0].lease_ref)
    retry_id, retry_capability = await begin_device(sessions)
    await sessions.accept_device_session(retry_id, retry_capability, device_handoff())

    assert await ceremony_status(sessions, retry_id) is BrowserAuthenticationStatus.READY


async def test_concurrent_device_handoffs_consume_the_capability_once(tmp_path: Path) -> None:
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    first = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, first)
    with pytest.raises(CeremonyCapabilityRejected):
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    assert scenario.gate is not None
    scenario.gate.set()
    await first

    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY
    assert len(runtimes) == 2


@pytest.mark.parametrize(
    ("with_session", "without_session"),
    [
        pytest.param(None, SIGNED_OUT, id="signed-out-page-shows-a-challenge"),
        pytest.param(
            None,
            BrowserPageEvidence(on_allowed_origin=True, path="/", challenge_visible=False),
            id="signed-out-page-moves",
        ),
        pytest.param(
            None,
            BrowserPageEvidence(on_allowed_origin=False, path="/", challenge_visible=False),
            id="signed-out-page-leaves-the-origins",
        ),
        pytest.param(
            BrowserPageEvidence(
                on_allowed_origin=True, path="/learn/unit-1", challenge_visible=False
            ),
            SIGNED_OUT,
            id="descendant-path-stays",
        ),
        pytest.param(
            BrowserPageEvidence(on_allowed_origin=True, path="/learn/", challenge_visible=False),
            SIGNED_OUT,
            id="trailing-slash-stays",
        ),
    ],
)
async def test_a_session_the_site_tells_apart_is_ready(
    tmp_path: Path,
    with_session: BrowserPageEvidence | None,
    without_session: BrowserPageEvidence,
) -> None:
    scenario = HandoffScenario(with_session=with_session, without_session=without_session)
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY


@pytest.mark.parametrize(
    ("with_session", "without_session", "code"),
    [
        pytest.param(SIGNED_OUT, SIGNED_OUT, "session_signed_out", id="challenge"),
        pytest.param(
            BrowserPageEvidence(on_allowed_origin=True, path="/home", challenge_visible=False),
            SIGNED_OUT,
            "session_signed_out",
            id="moved",
        ),
        pytest.param(
            BrowserPageEvidence(on_allowed_origin=True, path="/learner", challenge_visible=False),
            SIGNED_OUT,
            "session_signed_out",
            id="sibling-path-is-not-a-descendant",
        ),
        pytest.param(
            BrowserPageEvidence(on_allowed_origin=False, path="/learn", challenge_visible=False),
            SIGNED_OUT,
            "session_signed_out",
            id="off-origin",
        ),
        pytest.param(None, None, "session_unconfirmed", id="same-without-a-session"),
    ],
)
async def test_a_session_the_site_does_not_confirm_is_cancelled_and_never_sealed(
    tmp_path: Path,
    with_session: BrowserPageEvidence | None,
    without_session: BrowserPageEvidence | None,
    code: str,
) -> None:
    scenario = HandoffScenario(with_session=with_session, without_session=without_session)
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    before = await sealed_material(sessions)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(DeviceSessionRejected) as rejected:
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert rejected.value.code == code
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED
    assert writes == []
    assert await sealed_material(sessions) == before
    assert len(runtimes) == 2 and all(runtime.closed for runtime in runtimes)


async def test_only_the_signed_out_control_waits_for_a_sign_in_form(tmp_path: Path) -> None:
    """A slow form must not read as "same without a session", and a signed-in page never waits."""
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=HandoffScenario())
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    signed_in, signed_out = runtimes
    assert signed_in.challenge_deadlines == [None]
    deadline = signed_out.challenge_deadlines[0]
    assert deadline is not None
    assert 0 < deadline - asyncio.get_running_loop().time() <= 30.0 - 5.0


@pytest.mark.parametrize(
    "later",
    [
        pytest.param(
            BrowserPageEvidence(on_allowed_origin=True, path="/learn", challenge_visible=True),
            id="draws-a-form",
        ),
        pytest.param(
            BrowserPageEvidence(on_allowed_origin=True, path="/log-in", challenge_visible=False),
            id="moves-away",
        ),
    ],
)
async def test_what_both_copies_do_late_is_never_proof_of_a_session(
    tmp_path: Path, later: BrowserPageEvidence
) -> None:
    """The control's wait must not make two identical signed-out pages look different."""
    scenario = HandoffScenario(with_session_later=later)
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    before = await sealed_material(sessions)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(DeviceSessionRejected) as rejected:
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert rejected.value.code == "session_signed_out"
    assert writes == []
    assert await sealed_material(sessions) == before
    assert len(runtimes[0].later_looks) == 1


async def test_a_remote_check_looks_again_at_the_signed_in_copy_before_saving(
    tmp_path: Path,
) -> None:
    scenario = HandoffScenario(
        with_session_later=BrowserPageEvidence(
            on_allowed_origin=True, path="/account", challenge_visible=True
        )
    )
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/account"
    )

    result = await sessions.refresh_authentication(ceremony.id, principal())

    assert result.status is not BrowserAuthenticationStatus.READY
    assert [runtime.later_looks for runtime in runtimes if runtime.later_looks]


async def test_a_signed_in_copy_watched_for_too_short_a_time_proves_nothing(
    tmp_path: Path,
) -> None:
    """Browsers load at different speeds, so each page's age is measured from its own load."""
    scenario = HandoffScenario(
        without_session=BrowserPageEvidence(
            on_allowed_origin=True, path="/log-in", challenge_visible=True, observed_seconds=10.0
        ),
        with_session_later=BrowserPageEvidence(
            on_allowed_origin=True, path="/learn", challenge_visible=False, observed_seconds=12.9
        ),
    )
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    before = await sealed_material(sessions)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(DeviceSessionRejected) as rejected:
        await sessions.accept_device_session(
            ceremony_id, capability, device_handoff(confirmed_url="https://example.org/learn")
        )

    assert rejected.value.code == "session_unconfirmed"
    assert runtimes[0].later_look_requests[0][0] == 13.0
    assert writes == []
    assert await sealed_material(sessions) == before


async def test_a_remote_check_keeps_one_limit_from_its_first_step(tmp_path: Path) -> None:
    """Time spent before the two loads comes out of their budget, so a result still arrives."""
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=HandoffScenario(), verification_seconds=6.0
    )
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/account"
    )
    runtimes[0].status_delay_seconds = 0.3

    began = asyncio.get_running_loop().time()
    await sessions.refresh_authentication(ceremony.id, principal())

    control_deadlines = [
        deadline for runtime in runtimes for deadline in runtime.challenge_deadlines if deadline
    ]
    look_deadlines = [
        deadline for runtime in runtimes for _age, deadline in runtime.later_look_requests
    ]
    assert len(control_deadlines) == 1 and len(look_deadlines) == 1
    assert control_deadlines[0] - began <= 6.0 - 5.0 + 0.1
    assert look_deadlines[0] - began <= 6.0 - 2.0 + 0.1


async def test_only_a_pair_that_would_pass_looks_again(tmp_path: Path) -> None:
    """A verdict the first look already settles costs no more time."""
    scenario = HandoffScenario(without_session=None)
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(DeviceSessionRejected):
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert all(runtime.later_looks == [] for runtime in runtimes)


async def test_a_rejected_remote_check_logs_what_each_load_saw_without_an_address(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=HandoffScenario(with_session=None, without_session=None)
    )
    await provision(lifecycle)
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/account"
    )

    with caplog.at_level(logging.INFO):
        await sessions.refresh_authentication(ceremony.id, principal())

    assert (
        "session check rejected (session_unconfirmed): with_session challenge=False stayed=True; "
        "without_session challenge=False stayed=True"
    ) in caplog.text
    assert "/account" not in caplog.text
    assert runtimes[-1].challenge_deadlines[0] is not None


async def test_a_handoff_with_nothing_in_scope_is_empty(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    foreign_only = device_handoff(
        cookies=[
            {
                "name": "tracker",
                "value": "foreign",
                "domain": ".example.net",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        origins=[{"origin": "https://example.net", "localStorage": [{"name": "k", "value": "v"}]}],
    )

    with pytest.raises(DeviceSessionRejected) as rejected:
        await sessions.accept_device_session(ceremony_id, capability, foreign_only)

    assert rejected.value.code == "session_empty"
    assert runtimes == []
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(HandoffScenario(start_error=RuntimeError("private start")), id="start"),
        pytest.param(HandoffScenario(with_session="hang"), id="evidence-hangs"),
        pytest.param(
            HandoffScenario(
                without_session=BrowserProviderError(
                    "tool.browser.provider_unavailable", retryable=True
                )
            ),
            id="signed-out-load-fails",
        ),
        pytest.param(
            HandoffScenario(storage_error=ValueError("browser profile material exceeds its bound")),
            id="state-over-2-mib",
        ),
    ],
)
async def test_a_verification_that_cannot_finish_is_unavailable_and_writes_nothing(
    tmp_path: Path,
    scenario: HandoffScenario,
) -> None:
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=scenario, verification_seconds=0.1
    )
    await provision(lifecycle)
    before = await sealed_material(sessions)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(BrowserProviderError) as raised:
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert "private" not in str(raised.value)
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED
    assert writes == []
    assert await sealed_material(sessions) == before
    assert runtimes and all(runtime.closed for runtime in runtimes)


# --- ADR-0128 amendment: an unfinished verification says where it stopped ----

VERIFICATION_LOGGER = "agent_core.browser_control_plane.sessions"
VERIFICATION_MESSAGE = "device verification did not finish (%s) after %.1f s"
FAILURE_SENTINEL = "verification-failure-sentinel"
SETTLING = (
    BrowserVerificationStage.NAVIGATE,
    BrowserVerificationStage.IDLE,
    BrowserVerificationStage.INSPECT,
    BrowserVerificationStage.SETTLE,
)


def verification_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == VERIFICATION_LOGGER]


def everything_in(record: logging.LogRecord) -> str:
    """All a handler or formatter could print from one record."""

    return " ".join((record.getMessage(), repr(record.args), repr(vars(record))))


@pytest.mark.parametrize(
    ("scenario", "loads", "deadline"),
    [
        pytest.param(
            HandoffScenario(with_session="hang", stages=SETTLING),
            "with_session=settle",
            True,
            id="signed-in-page-never-settles",
        ),
        pytest.param(
            HandoffScenario(without_session="hang"),
            "without_session=navigate",
            True,
            id="signed-out-load-hangs",
        ),
        pytest.param(
            HandoffScenario(with_session="hang", without_session="hang", stages=SETTLING),
            "with_session=settle without_session=settle",
            True,
            id="both-loads-hang",
        ),
        pytest.param(
            HandoffScenario(signed_out_start_gate=asyncio.Event()),
            "without_session=start",
            True,
            id="signed-out-browser-never-starts",
        ),
        pytest.param(
            HandoffScenario(start_error=RuntimeError(FAILURE_SENTINEL)),
            "with_session=start without_session=start",
            False,
            id="browsers-fail-to-start",
        ),
        pytest.param(
            HandoffScenario(
                with_session="hang",
                without_session=RuntimeError(f"net::ERR at /{FAILURE_SENTINEL}"),
                stages=SETTLING,
            ),
            "without_session=settle",
            False,
            id="a-failed-load-is-named-alone",
        ),
        pytest.param(
            HandoffScenario(storage_error=ValueError(FAILURE_SENTINEL)),
            "with_session=capture",
            False,
            id="state-cannot-be-captured",
        ),
        pytest.param(
            # Both loads end in the loop turn the deadline expires in, so the
            # deadline is delivered after them and before the capture begins.
            HandoffScenario(signed_out_blocks_seconds=0.15),
            "with_session=capture",
            True,
            id="deadline-falls-between-the-loads-and-the-capture",
        ),
    ],
)
async def test_a_verification_that_cannot_finish_logs_only_its_load_stage_and_elapsed_seconds(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    scenario: HandoffScenario,
    loads: str,
    deadline: bool,
) -> None:
    """Production, 2026-10-01: two x.com handoffs ended 409 after thirty seconds, and
    nothing on the service said which load ran out the clock, or where."""

    caplog.set_level(logging.DEBUG)
    lifecycle, sessions, _runtimes, _times = services(
        tmp_path, scenario=scenario, verification_seconds=0.1
    )
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(BrowserProviderError) as raised:
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    records = verification_records(caplog)
    assert [record.msg for record in records] == [VERIFICATION_MESSAGE]
    (record,) = records
    assert record.levelno == logging.WARNING
    assert isinstance(record.args, tuple)
    named, elapsed = record.args
    assert named == loads
    assert isinstance(elapsed, float)
    assert (0.1 if deadline else 0.0) <= elapsed < 5
    assert (record.exc_info, record.exc_text, record.stack_info) == (None, None, None)
    for withheld in (
        SESSION_SENTINEL,
        FAILURE_SENTINEL,
        capability,
        str(ceremony_id),
        str(PROFILE_ID),
        "example.org",
        "/learn",
    ):
        assert withheld not in everything_in(record)
    # What the service's own log configuration prints, exception filter included.
    assert ExceptionDetailFilter().filter(record) is True
    line = logging.Formatter(profile_service_log_config()["formatters"]["service"]["format"])
    assert re.fullmatch(
        rf"WARNING {re.escape(VERIFICATION_LOGGER)} "
        rf"device verification did not finish \({loads}\) after \d+\.\d s",
        line.format(record),
    )


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(HandoffScenario(), id="ready"),
        pytest.param(HandoffScenario(with_session=SIGNED_OUT), id="signed-out"),
        pytest.param(HandoffScenario(without_session=None), id="unconfirmed"),
    ],
)
async def test_a_verification_that_reaches_a_verdict_logs_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, scenario: HandoffScenario
) -> None:
    caplog.set_level(logging.DEBUG)
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    with suppress(DeviceSessionRejected):
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert verification_records(caplog) == []


async def test_a_load_cannot_report_a_stage_outside_the_vocabulary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Whatever a runtime passes as its stage, only a known stage reaches the log."""

    caplog.set_level(logging.DEBUG)
    unknown: Any = f"https://example.org/{FAILURE_SENTINEL}"
    scenario = HandoffScenario(
        with_session="hang", stages=(BrowserVerificationStage.NAVIGATE, unknown)
    )
    lifecycle, sessions, _runtimes, _times = services(
        tmp_path, scenario=scenario, verification_seconds=0.1
    )
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(BrowserProviderError):
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    records = verification_records(caplog)
    assert [record.msg for record in records] == [VERIFICATION_MESSAGE]
    assert isinstance(records[0].args, tuple)
    assert records[0].args[0] == "with_session=navigate without_session=navigate"
    assert FAILURE_SENTINEL not in everything_in(records[0])


async def test_a_failed_load_stops_the_other_before_its_browser_is_closed(
    tmp_path: Path,
) -> None:
    """A browser still starting when its sibling fails must not outlive close()."""

    scenario = HandoffScenario(
        start_error=RuntimeError("the signed-in browser failed to start"),
        signed_out_start_gate=asyncio.Event(),
    )
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(BrowserProviderError) as raised:
        await asyncio.wait_for(
            sessions.accept_device_session(ceremony_id, capability, device_handoff()), 5
        )

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert scenario.signed_out_start_cancelled is True
    assert all(runtime.closed for runtime in runtimes)


async def test_revocation_during_verification_wins_and_nothing_is_written(tmp_path: Path) -> None:
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)
    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, verifying)

    await lifecycle.revoke(PROFILE_ID, principal(), PROVIDER_REF)
    assert scenario.gate is not None
    scenario.gate.set()

    with pytest.raises(BrowserProviderError) as raised:
        await verifying
    assert raised.value.reason_code == "tool.browser.profile_unavailable"
    assert writes == []
    assert all(runtime.closed for runtime in runtimes)


async def test_cancel_during_verification_wins_and_nothing_is_written(tmp_path: Path) -> None:
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)
    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, verifying)

    cancelled = await sessions.cancel_authentication(ceremony_id, principal())
    assert scenario.gate is not None
    scenario.gate.set()

    assert cancelled.status is BrowserAuthenticationStatus.CANCELLED
    with pytest.raises(CeremonyCapabilityRejected):
        await verifying
    assert writes == []
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED


async def test_a_verifying_ceremony_is_never_expired_by_time_alone(tmp_path: Path) -> None:
    """Its own budget ends a verification; lazy expiry skips a spent capability."""

    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, _runtimes, times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, verifying)
    times[0] = NOW + timedelta(minutes=6)

    during = await ceremony_status(sessions, ceremony_id)
    assert scenario.gate is not None
    scenario.gate.set()
    await verifying

    assert during is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY


async def test_open_or_verifying_device_ceremonies_exclude_leases_and_begins(
    tmp_path: Path,
) -> None:
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    async def acquire() -> BrowserLease:
        return await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RUN_ID,
            attempt_number=1,
            deadline_at=NOW + timedelta(minutes=10),
            acquisition_id=secrets.token_urlsafe(32),
        )

    with pytest.raises(ConflictError):
        await acquire()
    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, verifying)
    with pytest.raises(ConflictError):
        await acquire()
    with pytest.raises(ConflictError):
        await begin_device(sessions)
    assert scenario.gate is not None
    scenario.gate.set()
    await verifying

    await acquire()
    with pytest.raises(ConflictError):
        await begin_device(sessions)


async def test_an_off_origin_confirmed_page_is_invalid_and_spends_nothing(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)

    with pytest.raises(DeviceHandoffInvalid):
        await sessions.accept_device_session(
            ceremony_id, capability, device_handoff(confirmed_url="https://example.net/learn")
        )
    assert runtimes == []
    await sessions.accept_device_session(ceremony_id, capability, device_handoff())

    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY


async def test_surface_capabilities_are_bound_to_their_mode_and_operation(tmp_path: Path) -> None:
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    device_id, device_capability = await begin_device(sessions)

    assert await sessions.authenticate_surface(device_id, device_capability, "handoff")
    assert not await sessions.authenticate_surface(device_id, device_capability, "frame")
    assert not await sessions.authenticate_surface(device_id, device_capability, "events")
    assert not await sessions.authenticate_surface(device_id, "x" * 43, "handoff")
    await sessions.cancel_authentication(device_id, principal())
    assert not await sessions.authenticate_surface(device_id, device_capability, "handoff")

    remote = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert remote.launch_url is not None
    remote_capability = remote.launch_url.split("#capability=", 1)[1]
    assert await sessions.authenticate_surface(remote.id, remote_capability, "frame")
    assert await sessions.authenticate_surface(remote.id, remote_capability, "events")
    assert not await sessions.authenticate_surface(remote.id, remote_capability, "handoff")
    await sessions.cancel_authentication(remote.id, principal())

    later_id, later_capability = await begin_device(sessions)
    times[0] = NOW + timedelta(minutes=5)
    assert not await sessions.authenticate_surface(later_id, later_capability, "handoff")


async def test_a_spent_device_capability_no_longer_authenticates(tmp_path: Path) -> None:
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, verifying)

    during = await sessions.authenticate_surface(ceremony_id, capability, "handoff")
    assert scenario.gate is not None
    scenario.gate.set()
    await verifying

    assert during is False


async def test_terminal_ceremonies_are_capped_at_1024(tmp_path: Path) -> None:
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    first_id, _capability = await begin_device(sessions)
    await sessions.cancel_authentication(first_id, principal())
    last_id = first_id
    for _ in range(1024):
        last_id, _capability = await begin_device(sessions)
        await sessions.cancel_authentication(last_id, principal())

    assert await ceremony_status(sessions, last_id) is BrowserAuthenticationStatus.CANCELLED
    with pytest.raises(ConflictError):
        await ceremony_status(sessions, first_id)


# --- ADR-0128 D16: remote outcomes are not lost ------------------------------


async def begin_remote(sessions: HostedProfileSessionService) -> UUID:
    view = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    return view.id


async def test_remote_ready_is_never_visible_when_sealing_fails(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id = await begin_remote(sessions)

    async def fail_write(
        identity: ProfileMaterialIdentity, material: bytes
    ) -> ProfileMaterialMetadata:
        del identity, material
        raise OSError("unavailable storage")

    sessions._store.write = fail_write  # type: ignore[method-assign]  # noqa: SLF001
    with pytest.raises(OSError, match="unavailable storage"):
        await sessions.refresh_authentication(ceremony_id, principal())
    assert await ceremony_status(sessions, ceremony_id) is not BrowserAuthenticationStatus.READY
    assert all(runtime.closed for runtime in runtimes)


async def test_sweep_seals_a_remote_ceremony_ready_on_two_samples(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id = await begin_remote(sessions)
    runtime = runtimes[0]
    runtime.authentication = BrowserAuthenticationStatus.READY
    times[0] = NOW + timedelta(minutes=5) - timedelta(seconds=15)

    await sessions.sweep()

    assert runtime.status_checks == 2
    assert writes == [runtime.sealed_material]
    assert runtime.closed is True
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY


async def test_sweep_does_not_seal_on_one_sample(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id = await begin_remote(sessions)
    runtime = runtimes[0]
    runtime.authentication_samples = [BrowserAuthenticationStatus.READY]
    runtime.authentication = BrowserAuthenticationStatus.NEEDS_USER
    times[0] = NOW + timedelta(minutes=5) - timedelta(seconds=15)

    await sessions.sweep()
    await sessions.sweep()

    assert runtime.status_checks == 2
    assert writes == []
    assert runtime.closed is False
    status = await ceremony_status(sessions, ceremony_id)
    assert status is not BrowserAuthenticationStatus.READY


async def test_sweep_samples_only_in_the_last_twenty_seconds(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    await begin_remote(sessions)
    runtime = runtimes[0]
    runtime.authentication = BrowserAuthenticationStatus.READY
    times[0] = NOW + timedelta(minutes=5) - timedelta(seconds=21)

    await sessions.sweep()

    assert runtime.status_checks == 0
    assert runtime.closed is False


async def test_sweep_closes_expired_runtimes_without_traffic(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id = await begin_remote(sessions)
    ceremony_runtime = runtimes[0]
    ceremony_runtime.authentication = BrowserAuthenticationStatus.NEEDS_USER
    times[0] = NOW + timedelta(minutes=6)

    await sessions.sweep()

    assert ceremony_runtime.closed is True
    terminal = sessions._terminal_ceremonies[ceremony_id]  # noqa: SLF001 - no traffic arrived
    assert terminal.status is BrowserAuthenticationStatus.EXPIRED

    await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=times[0] + timedelta(minutes=1),
        acquisition_id=secrets.token_urlsafe(32),
    )
    lease_runtime = runtimes[-1]
    times[0] += timedelta(minutes=2)

    await sessions.sweep()

    assert lease_runtime.closed is True
    assert sessions._leases == {}  # noqa: SLF001 - no traffic arrived


async def test_a_swept_ceremony_never_serves_two_callers_at_once(tmp_path: Path) -> None:
    """The sweep and a status refresh take turns on the headed page."""

    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    ceremony_id = await begin_remote(sessions)
    runtime = runtimes[0]
    active = 0
    overlapped = False
    original = runtime.authentication_status

    async def exclusive_status() -> BrowserAuthenticationStatus:
        nonlocal active, overlapped
        active += 1
        overlapped = overlapped or active > 1
        await asyncio.sleep(0.01)
        try:
            return await original()
        finally:
            active -= 1

    runtime.authentication_status = exclusive_status  # type: ignore[method-assign]
    runtime.authentication = BrowserAuthenticationStatus.NEEDS_USER
    times[0] = NOW + timedelta(minutes=5) - timedelta(seconds=15)

    await asyncio.gather(
        sessions.sweep(), sessions.refresh_authentication(ceremony_id, principal())
    )

    assert overlapped is False


async def verifying_past_the_limit(
    tmp_path: Path, **scenario_fields: Any
) -> tuple[HandoffScenario, HostedProfileSessionService, list[FakeSessionRuntime], Any, UUID, str]:
    """A remote sign-in whose status is ready, five seconds from its limit."""

    scenario = HandoffScenario(gate=asyncio.Event(), **scenario_fields)
    lifecycle, sessions, runtimes, times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    view = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert view.launch_url is not None
    times[0] = NOW + timedelta(minutes=5) - timedelta(seconds=5)
    sessions._sweep_sample_seconds = 0  # noqa: SLF001 - two samples, no wait between them
    return scenario, sessions, runtimes, times, view.id, view.launch_url.split("#capability=", 1)[1]


async def surface_runs_into_the_limit(
    sessions: HostedProfileSessionService, ceremony_id: UUID, capability: str, times: Any
) -> None:
    """The browser surface's once-a-second frame request is what runs into the limit."""
    assert await sessions.authenticate_surface(ceremony_id, capability) is True
    times[0] += timedelta(seconds=6)
    assert await sessions.authenticate_surface(ceremony_id, capability) is False


async def test_a_status_check_saves_a_sign_in_the_limit_overtakes(tmp_path: Path) -> None:
    """Production, 2026-11-03: Chase was signed in with seconds left, and expiry discarded it."""
    scenario, sessions, runtimes, times, ceremony_id, capability = await verifying_past_the_limit(
        tmp_path
    )
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await scenario.started.wait()
    await surface_runs_into_the_limit(sessions, ceremony_id, capability, times)
    assert runtimes[0].closed is False
    assert scenario.gate is not None
    scenario.gate.set()

    view = await asyncio.wait_for(checking, timeout=2)

    assert view.status is BrowserAuthenticationStatus.READY
    assert runtimes[0].closed is True


async def test_the_sweep_saves_a_sign_in_the_limit_overtakes(tmp_path: Path) -> None:
    scenario, sessions, runtimes, times, ceremony_id, capability = await verifying_past_the_limit(
        tmp_path
    )
    sweeping = asyncio.create_task(sessions.sweep())
    await scenario.started.wait()
    await surface_runs_into_the_limit(sessions, ceremony_id, capability, times)
    assert runtimes[0].closed is False
    assert scenario.gate is not None
    scenario.gate.set()
    await asyncio.wait_for(sweeping, timeout=2)

    view = await sessions.authentication_status(ceremony_id, principal())

    assert view.status is BrowserAuthenticationStatus.READY
    assert runtimes[0].closed is True


async def test_a_status_check_waiting_on_the_sweep_reads_its_outcome(tmp_path: Path) -> None:
    """The sweep closes the page when it saves; the waiting check must not touch it."""
    scenario, sessions, runtimes, _times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path
    )
    sweeping = asyncio.create_task(sessions.sweep())
    await scenario.started.wait()
    original = runtimes[0].authentication_status

    async def open_page_only() -> BrowserAuthenticationStatus:
        assert runtimes[0].closed is False
        return await original()

    runtimes[0].authentication_status = open_page_only  # type: ignore[method-assign]
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await asyncio.sleep(0)
    assert scenario.gate is not None
    scenario.gate.set()
    await asyncio.wait_for(sweeping, timeout=2)

    view = await asyncio.wait_for(checking, timeout=2)

    assert view.status is BrowserAuthenticationStatus.READY


async def test_a_refused_session_expires_when_its_late_verification_ends(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path, with_session=SIGNED_OUT
    )
    sweeping = asyncio.create_task(sessions.sweep())
    await scenario.started.wait()
    times[0] += timedelta(seconds=6)
    assert scenario.gate is not None
    scenario.gate.set()
    await asyncio.wait_for(sweeping, timeout=2)
    assert runtimes[0].closed is False

    await sessions.sweep()

    view = await sessions.authentication_status(ceremony_id, principal())
    assert view.status is BrowserAuthenticationStatus.EXPIRED
    assert runtimes[0].closed is True
    logged = {
        (record.getMessage(), record.__dict__.get("failure_type")) for record in caplog.records
    }
    assert ("remote sign-in session not confirmed", "session_signed_out") in logged
    assert ("sign-in ceremony expired", "authentication_required") in logged


async def test_a_sweep_that_fails_says_what_failed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    (
        _scenario,
        sessions,
        runtimes,
        _times,
        _ceremony_id,
        _capability,
    ) = await verifying_past_the_limit(tmp_path)

    async def unavailable() -> BrowserAuthenticationStatus:
        raise RuntimeError("private page detail")

    runtimes[0].authentication_status = unavailable  # type: ignore[method-assign]

    await sessions.sweep()

    reasons = [
        record.__dict__.get("failure_type")
        for record in caplog.records
        if record.getMessage() == "remote sign-in sweep failed"
    ]
    assert reasons == ["RuntimeError"]
    assert "private page detail" not in caplog.text


async def sweep_between_samples(
    sessions: HostedProfileSessionService, runtime: FakeSessionRuntime
) -> asyncio.Task[None]:
    """A sweep that has taken its first sample and is waiting to take the second."""
    sessions._sweep_sample_seconds = 0.25  # noqa: SLF001 - long enough to act inside the wait
    checks = runtime.status_checks
    sweeping = asyncio.create_task(sessions.sweep())
    while runtime.status_checks == checks:
        await asyncio.sleep(0)
    return sweeping


async def test_the_sweep_saves_a_sign_in_the_limit_overtakes_between_samples(
    tmp_path: Path,
) -> None:
    scenario, sessions, runtimes, times, ceremony_id, capability = await verifying_past_the_limit(
        tmp_path
    )
    assert scenario.gate is not None
    scenario.gate.set()
    sweeping = await sweep_between_samples(sessions, runtimes[0])
    await surface_runs_into_the_limit(sessions, ceremony_id, capability, times)
    assert runtimes[0].closed is False
    await asyncio.wait_for(sweeping, timeout=2)

    view = await sessions.authentication_status(ceremony_id, principal())

    assert view.status is BrowserAuthenticationStatus.READY


async def test_a_status_check_inside_the_sweeps_wait_keeps_the_limit_off(tmp_path: Path) -> None:
    """Both are deciding; the check finishing first must not end the sweep's protection."""
    scenario, sessions, runtimes, times, ceremony_id, capability = await verifying_past_the_limit(
        tmp_path
    )
    assert scenario.gate is not None
    scenario.gate.set()
    runtimes[0].authentication_samples = [
        BrowserAuthenticationStatus.READY,
        BrowserAuthenticationStatus.NEEDS_USER,
        BrowserAuthenticationStatus.READY,
    ]
    sweeping = await sweep_between_samples(sessions, runtimes[0])
    checked = await sessions.refresh_authentication(ceremony_id, principal())
    assert checked.status is BrowserAuthenticationStatus.NEEDS_USER
    await surface_runs_into_the_limit(sessions, ceremony_id, capability, times)
    assert runtimes[0].closed is False
    await asyncio.wait_for(sweeping, timeout=2)

    view = await sessions.authentication_status(ceremony_id, principal())

    assert view.status is BrowserAuthenticationStatus.READY


async def test_a_status_check_past_the_limit_leaves_the_sweep_deciding(tmp_path: Path) -> None:
    scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path
    )
    assert scenario.gate is not None
    scenario.gate.set()
    sweeping = await sweep_between_samples(sessions, runtimes[0])
    checks = runtimes[0].status_checks
    times[0] += timedelta(seconds=6)

    checked = await sessions.refresh_authentication(ceremony_id, principal())

    assert checked.status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    assert runtimes[0].status_checks == checks
    assert runtimes[0].closed is False
    await asyncio.wait_for(sweeping, timeout=2)
    view = await sessions.authentication_status(ceremony_id, principal())
    assert view.status is BrowserAuthenticationStatus.READY


async def test_a_stuck_sample_does_not_hold_off_the_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    _scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path
    )
    sessions._verification_seconds = 0.01  # noqa: SLF001 - the budget the sample runs out of

    async def stuck() -> BrowserAuthenticationStatus:
        await asyncio.Event().wait()
        raise AssertionError("never answers")

    runtimes[0].authentication_status = stuck  # type: ignore[method-assign]

    await asyncio.wait_for(sessions.sweep(), timeout=2)
    times[0] += timedelta(seconds=6)

    view = await sessions.authentication_status(ceremony_id, principal())
    assert view.status is BrowserAuthenticationStatus.EXPIRED
    assert runtimes[0].closed is True
    assert [
        record.__dict__.get("failure_type")
        for record in caplog.records
        if record.getMessage() == "remote sign-in sweep failed"
    ] == ["TimeoutError"]


async def test_the_sweep_reads_a_status_check_that_finished_before_its_turn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Between its last sample and its verification, a queued check can save and close the page."""
    caplog.set_level(logging.INFO)
    scenario, sessions, runtimes, _times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path
    )
    assert scenario.gate is not None
    scenario.gate.set()
    second_sample = asyncio.Event()
    release = asyncio.Event()
    original = runtimes[0].authentication_status

    async def held_second_sample() -> BrowserAuthenticationStatus:
        if runtimes[0].status_checks == 1:
            second_sample.set()
            await release.wait()
        return await original()

    runtimes[0].authentication_status = held_second_sample  # type: ignore[method-assign]
    sweeping = asyncio.create_task(sessions.sweep())
    await asyncio.wait_for(second_sample.wait(), timeout=2)
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()

    view = await asyncio.wait_for(checking, timeout=2)
    await asyncio.wait_for(sweeping, timeout=2)

    assert view.status is BrowserAuthenticationStatus.READY
    assert len(runtimes) == 3, "one page and the check's two verification browsers"
    assert "remote sign-in sweep failed" not in caplog.text


async def test_a_sweep_kept_waiting_past_the_limit_starts_no_verification(tmp_path: Path) -> None:
    """It was due in time, but its first sample only got its turn after the limit."""
    scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path, with_session=SIGNED_OUT
    )
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await scenario.started.wait()
    checks = runtimes[0].status_checks
    sweeping = asyncio.create_task(sessions.sweep())
    for _ in range(5):
        await asyncio.sleep(0)
    times[0] += timedelta(seconds=6)
    assert scenario.gate is not None
    scenario.gate.set()

    await asyncio.wait_for(checking, timeout=2)
    await asyncio.wait_for(sweeping, timeout=2)

    assert runtimes[0].status_checks == checks
    assert len(runtimes) == 3, "one page and the check's two verification browsers"
    view = await sessions.authentication_status(ceremony_id, principal())
    assert view.status is BrowserAuthenticationStatus.EXPIRED


async def test_a_sweep_kept_waiting_keeps_its_whole_budget(tmp_path: Path) -> None:
    """The budget is for deciding, and starts at the first check, not in the queue before it."""
    scenario, sessions, runtimes, _times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path
    )
    sessions._verification_seconds = 0.4  # noqa: SLF001 - shorter than the queue plus the check
    page = sessions._ceremonies[ceremony_id].runtime_lock  # noqa: SLF001 - the page is held
    await page.acquire()
    sweeping = asyncio.create_task(sessions.sweep())
    await asyncio.sleep(0.3)
    page.release()
    await scenario.started.wait()
    await asyncio.sleep(0.2)
    assert scenario.gate is not None
    scenario.gate.set()
    await asyncio.wait_for(sweeping, timeout=2)

    view = await sessions.authentication_status(ceremony_id, principal())

    assert view.status is BrowserAuthenticationStatus.READY
    assert runtimes[0].closed is True


async def test_a_sweep_waiting_on_a_stuck_page_does_not_hold_off_the_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    _scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path
    )
    sessions._verification_seconds = 0.01  # noqa: SLF001 - the budget the wait runs out of
    page = sessions._ceremonies[ceremony_id].runtime_lock  # noqa: SLF001 - the page never frees
    await page.acquire()

    await asyncio.wait_for(sessions.sweep(), timeout=2)
    times[0] += timedelta(seconds=6)

    view = await sessions.authentication_status(ceremony_id, principal())
    assert view.status is BrowserAuthenticationStatus.EXPIRED
    assert runtimes[0].closed is True
    assert [
        record.__dict__.get("failure_type")
        for record in caplog.records
        if record.getMessage() == "remote sign-in sweep failed"
    ] == ["TimeoutError"]


async def test_a_status_check_queued_past_the_limit_starts_no_verification(tmp_path: Path) -> None:
    """Only the verification already under way outlives the limit."""
    scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path, with_session=SIGNED_OUT
    )
    first = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await scenario.started.wait()
    queued = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    for _ in range(5):
        await asyncio.sleep(0)
    times[0] += timedelta(seconds=6)
    assert scenario.gate is not None
    scenario.gate.set()

    unconfirmed = await asyncio.wait_for(first, timeout=2)
    view = await asyncio.wait_for(queued, timeout=2)

    assert unconfirmed.status is BrowserAuthenticationStatus.NEEDS_USER
    assert view.status is BrowserAuthenticationStatus.EXPIRED
    assert runtimes[0].closed is True
    assert len(runtimes) == 3, "one page and the first check's two verification browsers"


async def test_the_sweep_starts_nothing_on_a_ceremony_past_its_limit(tmp_path: Path) -> None:
    scenario, sessions, runtimes, times, ceremony_id, _capability = await verifying_past_the_limit(
        tmp_path, with_session=SIGNED_OUT
    )
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await scenario.started.wait()
    times[0] += timedelta(seconds=6)
    sweeping = asyncio.create_task(sessions.sweep())
    for _ in range(5):
        await asyncio.sleep(0)
    assert scenario.gate is not None
    scenario.gate.set()

    await asyncio.wait_for(checking, timeout=2)
    await asyncio.wait_for(sweeping, timeout=2)

    assert len(runtimes) == 3, "one page and the check's two verification browsers"


# --- ADR-0129: element facts beside the observation --------------------------


def many_facts(revision: str, count: int) -> BrowserObservationFacts:
    labels = {source: source.value[0] * 256 for source in BrowserLabelSource}
    return BrowserObservationFacts(
        revision=revision,
        elements={
            f"{revision}:{index}": BrowserElementFacts(
                field_kind=BrowserFieldKind.NONE, labels=labels, context_name="c" * 128
            )
            for index in range(count)
        },
    )


async def test_navigate_observe_and_act_carry_the_facts_of_their_revision(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )
    runtime = runtimes[0]
    runtime.known_facts = {"revision-1": many_facts("revision-1", 1)}

    navigated = await sessions.navigate_snapshot(lease.lease_ref, "https://example.org/lesson")
    observed = await sessions.observe_snapshot(lease.lease_ref)
    acted = await sessions.act_snapshot(
        lease.lease_ref,
        BrowserAction(
            kind=BrowserActionKind.CLICK, expected_revision="revision-1", ref="revision-1:0"
        ),
        sequence=1,
    )

    assert navigated.facts == runtime.known_facts["revision-1"]
    assert observed.facts == runtime.known_facts["revision-1"]
    assert acted.observation.revision == "revision-2"
    assert acted.facts is None


async def test_facts_beyond_64_kib_are_dropped_in_element_order(tmp_path: Path) -> None:
    """An element without facts is never covered; the budget never truncates one."""

    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=secrets.token_urlsafe(32),
    )
    everything = many_facts("revision-1", 256)
    runtimes[0].known_facts = {"revision-1": everything}

    snapshot = await sessions.navigate_snapshot(lease.lease_ref, "https://example.org/lesson")

    assert snapshot.facts is not None
    kept = list(snapshot.facts.elements)
    assert 0 < len(kept) < 256
    assert kept == list(everything.elements)[: len(kept)]
    assert all(snapshot.facts.elements[ref] == everything.elements[ref] for ref in kept)
    assert len(snapshot.facts.model_dump_json().encode()) <= 64 * 1024


async def test_a_closing_lease_keeps_the_profile_until_its_seal_is_written(
    tmp_path: Path,
) -> None:
    """A sign-in admitted while a closing lease still owes its write would be overwritten."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=UUID("00000000-0000-0000-0000-0000000000a1"),
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=5),
        acquisition_id=secrets.token_urlsafe(32),
    )
    # A used lease, whose close saves the browser state (ADR-0387).
    await sessions.navigate(lease.lease_ref, "https://example.org/lesson")
    sealing, release = asyncio.Event(), asyncio.Event()
    runtime = runtimes[0]
    sealed = runtime.sealed_material

    async def slow_storage_state() -> bytes:
        sealing.set()
        await release.wait()
        return sealed

    runtime.storage_state = slow_storage_state  # type: ignore[method-assign]
    closing = asyncio.create_task(sessions.close(lease.lease_ref))
    await sealing.wait()

    with pytest.raises(ConflictError):
        await sessions.begin_authentication(
            PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
        )
    with pytest.raises(ConflictError):
        await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=UUID("00000000-0000-0000-0000-0000000000a2"),
            attempt_number=1,
            deadline_at=NOW + timedelta(minutes=5),
            acquisition_id=secrets.token_urlsafe(32),
        )

    release.set()
    await closing
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert ceremony.profile_id == PROFILE_ID


async def test_a_cancelled_close_still_finishes_and_frees_its_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service owns the close; the request that began it can be cancelled."""
    monkeypatch.setattr("agent_core.browser_control_plane.sessions.LEASE_SEAL_SECONDS", 0.05)
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=UUID("00000000-0000-0000-0000-0000000000a1"),
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=5),
        acquisition_id=secrets.token_urlsafe(32),
    )
    # A used lease, whose close saves the browser state (ADR-0387).
    await sessions.navigate(lease.lease_ref, "https://example.org/lesson")
    sealing = asyncio.Event()

    async def stalled_storage_state() -> bytes:
        sealing.set()
        await asyncio.Event().wait()
        return b""

    runtimes[0].storage_state = stalled_storage_state  # type: ignore[method-assign]
    closing = asyncio.create_task(sessions.close(lease.lease_ref))
    await sealing.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    # A retried close waits for the same close rather than acknowledging early.
    with pytest.raises(BrowserProviderError) as unsaved:
        await asyncio.wait_for(sessions.close(lease.lease_ref), timeout=2)
    # The state read never finished, so nothing was kept, and the close says so.
    assert unsaved.value.reason_code == "tool.browser.profile_not_saved"

    assert runtimes[0].closed
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert ceremony.profile_id == PROFILE_ID


async def test_a_slow_browser_shutdown_is_never_cut_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cutting it short would drop handles to a browser still running."""
    monkeypatch.setattr("agent_core.browser_control_plane.sessions.LEASE_SEAL_SECONDS", 0.05)
    sessions, runtimes, lease = await _leased(tmp_path)
    stopping, stop = asyncio.Event(), asyncio.Event()
    original_close = runtimes[0].close

    async def slow_close() -> None:
        stopping.set()
        await stop.wait()
        await original_close()

    runtimes[0].close = slow_close  # type: ignore[method-assign]
    closing = asyncio.create_task(sessions.close(lease.lease_ref))
    await stopping.wait()
    await asyncio.sleep(0.2)

    assert not closing.done()
    with pytest.raises(ConflictError):
        await sessions.begin_authentication(
            PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
        )
    stop.set()
    await asyncio.wait_for(closing, timeout=2)
    assert runtimes[0].closed
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert ceremony.profile_id == PROFILE_ID


async def _leased(
    tmp_path: Path,
) -> tuple[HostedProfileSessionService, list[FakeSessionRuntime], BrowserLease]:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=UUID("00000000-0000-0000-0000-0000000000a1"),
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=5),
        acquisition_id=secrets.token_urlsafe(32),
    )
    # A used lease, whose close saves the browser state (ADR-0387).
    await sessions.navigate(lease.lease_ref, "https://example.org/lesson")
    return sessions, runtimes, lease


async def test_a_close_whose_browser_hangs_is_bounded_and_frees_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_core.browser_control_plane.sessions.LEASE_SEAL_SECONDS", 0.05)
    sessions, runtimes, lease = await _leased(tmp_path)

    async def hung_storage_state() -> bytes:
        await asyncio.Event().wait()
        return b""

    runtimes[0].storage_state = hung_storage_state  # type: ignore[method-assign]

    with pytest.raises(BrowserProviderError) as unsaved:
        await asyncio.wait_for(sessions.close(lease.lease_ref), timeout=2)
    # The state read never finished, so nothing was kept, and the close says so.
    assert unsaved.value.reason_code == "tool.browser.profile_not_saved"

    assert runtimes[0].closed
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert ceremony.profile_id == PROFILE_ID


async def test_a_started_seal_write_keeps_the_profile_until_it_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write no cancellation can stop is fenced by keeping the profile reserved."""
    sessions, runtimes, lease = await _leased(tmp_path)
    store = sessions._store
    writing, landed = asyncio.Event(), asyncio.Event()
    original = store.write
    writes = 0

    async def slow_write(identity: Any, material: bytes) -> Any:
        nonlocal writes
        writes += 1
        writing.set()
        await landed.wait()
        return await original(identity, material)

    monkeypatch.setattr(store, "write", slow_write)
    closing = asyncio.create_task(sessions.close(lease.lease_ref))
    await writing.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    with pytest.raises(ConflictError):
        await sessions.begin_authentication(
            PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
        )
    landed.set()
    # A retry joins the service-owned close, including the real store I/O.
    await asyncio.wait_for(sessions.close(lease.lease_ref), timeout=2)
    assert writes == 1
    assert runtimes[0].closed
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert ceremony.profile_id == PROFILE_ID


async def test_a_retried_close_never_closes_a_later_lease_of_the_same_attempt(
    tmp_path: Path,
) -> None:
    """Its acknowledgement was lost, so the close is retried after a replacement."""
    sessions, runtimes, first = await _leased(tmp_path)
    await sessions.close(first.lease_ref)
    replacement = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=UUID("00000000-0000-0000-0000-0000000000a1"),
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=5),
        acquisition_id=secrets.token_urlsafe(32),
    )

    await sessions.close(first.lease_ref)

    assert replacement.lease_ref != first.lease_ref
    assert not runtimes[1].closed
    observation = await sessions.navigate(replacement.lease_ref, "https://example.org/lesson")
    assert observation.url == "https://example.org/lesson"


NAME_A = "acquisition-a-" + "a" * 32
NAME_B = "acquisition-b-" + "b" * 32
NAME_C = "acquisition-c-" + "c" * 32
RELEASED_RUN = UUID("00000000-0000-0000-0000-0000000000a1")


async def _acquire_named(sessions: HostedProfileSessionService, name: str) -> BrowserLease:
    return await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RELEASED_RUN,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=5),
        acquisition_id=name,
    )


async def test_releasing_an_acquisition_closes_its_lease_and_admits_a_new_one(
    tmp_path: Path,
) -> None:
    """The same attempt may select the profile again under a new name."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    first = await _acquire_named(sessions, NAME_A)

    await sessions.release_acquisition(NAME_A)
    again = await _acquire_named(sessions, NAME_B)

    assert runtimes[0].closed
    assert again.lease_ref != first.lease_ref
    assert not runtimes[1].closed


async def test_a_retried_release_never_closes_a_later_lease_of_the_attempt(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    await sessions.release_acquisition(NAME_A)
    replacement = await _acquire_named(sessions, NAME_B)

    await sessions.release_acquisition(NAME_A)

    assert not runtimes[1].closed
    observation = await sessions.navigate(replacement.lease_ref, "https://example.org/lesson")
    assert observation.url == "https://example.org/lesson"


async def test_a_joined_lease_closes_once_every_name_holding_it_is_released(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    joined = await _acquire_named(sessions, NAME_B)

    await sessions.release_acquisition(NAME_B)
    assert not runtimes[0].closed
    await sessions.release_acquisition(NAME_A)

    assert runtimes[0].closed
    with pytest.raises(BrowserProviderError):
        await sessions.navigate(joined.lease_ref, "https://example.org/lesson")


async def test_an_unknown_acquisition_is_released_without_effect(tmp_path: Path) -> None:
    sessions, runtimes, _lease = await _leased(tmp_path)

    # Sent to this instance, which never saw it: it held nothing here.
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    assert not runtimes[0].closed


async def test_releasing_an_acquisition_fences_it_while_in_flight(tmp_path: Path) -> None:
    """Released before, or while, the acquisition reads the profile: it publishes none."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    started, proceed = asyncio.Event(), asyncio.Event()
    original_load = sessions._store.load

    async def slow_load(identity: Any) -> bytes:
        started.set()
        await proceed.wait()
        return await original_load(identity)

    sessions._store.load = slow_load  # type: ignore[method-assign]
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    await started.wait()
    await sessions.release_acquisition(NAME_A)
    proceed.set()

    with pytest.raises(BrowserProviderError):
        await acquiring
    assert all(runtime.closed for runtime in runtimes)
    with pytest.raises(BrowserProviderError):
        await _acquire_named(sessions, NAME_A)


@pytest.mark.parametrize("failing", ["storage_state", "write"])
async def test_a_failed_seal_still_stops_the_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A browser no lease tracks would hold sign-in material and capacity unseen."""
    sessions, runtimes, lease = await _leased(tmp_path)

    async def refused(*_args: object) -> Any:
        raise ConflictError("browser profile material is revoked")

    if failing == "storage_state":
        runtimes[0].storage_state = refused  # type: ignore[method-assign]
    else:
        monkeypatch.setattr(sessions._store, "write", refused)

    with pytest.raises(BrowserProviderError) as failed:
        await sessions.close(lease.lease_ref)
    assert failed.value.reason_code == "tool.browser.profile_not_saved"

    assert runtimes[0].closed


async def test_a_browser_that_never_starts_is_stopped_and_frees_its_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_core.browser_control_plane.sessions.BROWSER_START_SECONDS", 0.05)
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory

    def hanging_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)

        async def never_starts(*_args: object, **_kwargs: object) -> None:
            await asyncio.Event().wait()

        runtime.start = never_starts  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = hanging_factory

    with pytest.raises(BrowserProviderError) as failed:
        await asyncio.wait_for(_acquire_named(sessions, NAME_A), timeout=2)

    assert failed.value.retryable
    assert runtimes[0].closed
    sessions._runtime_factory = original_factory
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    assert ceremony.profile_id == PROFILE_ID


async def test_a_joining_acquisition_takes_the_lease_from_the_name_it_joined(
    tmp_path: Path,
) -> None:
    """A retired binding's release of the earlier name spares the binding that joined."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    joined = await _acquire_named(sessions, NAME_B)

    await sessions.release_acquisition(NAME_A)

    assert not runtimes[0].closed
    observation = await sessions.navigate(joined.lease_ref, "https://example.org/lesson")
    assert observation.url == "https://example.org/lesson"


async def test_a_retried_release_waits_for_the_close_it_began(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    stopping, stop = asyncio.Event(), asyncio.Event()
    original_close = runtimes[0].close

    async def slow_close() -> None:
        stopping.set()
        await stop.wait()
        await original_close()

    runtimes[0].close = slow_close  # type: ignore[method-assign]
    first = asyncio.create_task(sessions.release_acquisition(NAME_A))
    await stopping.wait()
    first.cancel()  # its acknowledgement is lost
    retried = asyncio.create_task(sessions.release_acquisition(NAME_A))
    await asyncio.sleep(0.05)

    assert not retried.done()
    stop.set()
    await asyncio.wait_for(retried, timeout=2)
    assert runtimes[0].closed


async def test_remembered_releases_are_bounded_but_an_in_flight_fence_is_kept(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    started, proceed = asyncio.Event(), asyncio.Event()
    original_load = sessions._store.load

    async def slow_load(identity: Any) -> bytes:
        started.set()
        await proceed.wait()
        return await original_load(identity)

    sessions._store.load = slow_load  # type: ignore[method-assign]
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    await started.wait()
    await sessions.release_acquisition(NAME_A)
    for index in range(MAXIMUM_REMEMBERED_RELEASES - 1):
        await sessions.release_acquisition(
            f"unknown-acquisition-{index:032d}", issued_under=sessions.serving_instance
        )
    # Past the bound a release is refused, retryably, rather than displacing one.
    with pytest.raises(BrowserProviderError) as full:
        await sessions.release_acquisition(
            "unknown-acquisition-" + "f" * 32, issued_under=sessions.serving_instance
        )
    proceed.set()

    assert full.value.reason_code == "tool.browser.provider_unavailable"
    assert full.value.retryable
    assert len(sessions._names.remembered) == MAXIMUM_REMEMBERED_RELEASES
    with pytest.raises(BrowserProviderError):
        await acquiring
    assert all(runtime.closed for runtime in runtimes)


async def test_no_other_release_displaces_one_whose_request_is_still_on_its_way(
    tmp_path: Path,
) -> None:
    """A release answered before its request arrives keeps that request out for its hour."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    for index in range(MAXIMUM_REMEMBERED_RELEASES + 5):
        with suppress(BrowserProviderError):
            await sessions.release_acquisition(
                f"unrelated-acquisition-{index:032d}", issued_under=sessions.serving_instance
            )

    with pytest.raises(BrowserProviderError) as delayed:
        await _acquire_named(sessions, NAME_A)
    assert delayed.value.reason_code == "tool.browser.profile_unavailable"
    assert runtimes == []


async def test_a_full_release_table_never_blocks_closing_a_live_browser(
    tmp_path: Path,
) -> None:
    """The bound protects requests still on their way, not a name holding a browser."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    for index in range(MAXIMUM_REMEMBERED_RELEASES):
        await sessions.release_acquisition(
            f"unrelated-acquisition-{index:032d}", issued_under=sessions.serving_instance
        )

    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    assert all(runtime.closed for runtime in runtimes)
    assert sessions._leases == {}


async def _fill_release_table(sessions: HostedProfileSessionService) -> None:
    for index in range(MAXIMUM_REMEMBERED_RELEASES):
        await sessions.release_acquisition(
            f"unrelated-acquisition-{index:032d}", issued_under=sessions.serving_instance
        )


async def test_a_live_name_released_at_a_full_table_stays_fenced(tmp_path: Path) -> None:
    """Its browser is closed, and a repeat of its request never starts another."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    await _fill_release_table(sessions)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    with pytest.raises(BrowserProviderError) as repeated:
        await _acquire_named(sessions, NAME_A)
    assert repeated.value.reason_code == "tool.browser.profile_unavailable"
    assert len(runtimes) == 1


async def test_a_retried_release_at_a_full_table_hears_its_close_outcome(
    tmp_path: Path,
) -> None:
    """The browser stopped and the answer was lost: the retry is told what happened."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/x")
    await _fill_release_table(sessions)
    for _attempt in range(2):
        with pytest.raises(BrowserProviderError) as told:
            await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
        assert told.value.reason_code == "tool.browser.profile_not_saved"


async def test_an_in_flight_name_released_at_a_full_table_stays_fenced_after_it_ends(
    tmp_path: Path,
) -> None:
    """The fence outlives the request, so a repeat of it never starts a browser."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    started, proceed = asyncio.Event(), asyncio.Event()
    original_load = sessions._store.load

    async def slow_load(identity: Any) -> bytes:
        started.set()
        await proceed.wait()
        return await original_load(identity)

    await _fill_release_table(sessions)
    sessions._store.load = slow_load  # type: ignore[method-assign]
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    releasing: asyncio.Task[None] | None = None
    try:
        reading = asyncio.create_task(started.wait())
        await asyncio.wait({reading, acquiring}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        reading.cancel()
        if acquiring.done():
            acquiring.result()
        assert started.is_set()
        releasing = asyncio.create_task(
            sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
        )
        proceed.set()
        await asyncio.wait_for(releasing, timeout=5)
        with pytest.raises(BrowserProviderError):
            await asyncio.wait_for(acquiring, timeout=5)
    finally:
        proceed.set()
        for task in (acquiring, releasing):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (acquiring, releasing) if task is not None),
            return_exceptions=True,
        )
    sessions._store.load = original_load  # type: ignore[method-assign]

    with pytest.raises(BrowserProviderError) as repeated:
        await _acquire_named(sessions, NAME_A)
    assert repeated.value.reason_code == "tool.browser.profile_unavailable"
    assert all(runtime.closed for runtime in runtimes)


async def test_a_name_released_at_full_tables_stays_fenced_for_its_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both tables full, no later name displaces a released one's fence."""
    monkeypatch.setattr(sessions_module, "SEEN_NAMES_LIMIT", 1)
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _fill_release_table(sessions)
    await _acquire_named(sessions, NAME_A)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    with pytest.raises(BrowserProviderError) as later:
        await _acquire_named(sessions, NAME_B)
    assert later.value.retryable

    with pytest.raises(BrowserProviderError) as repeated:
        await _acquire_named(sessions, NAME_A)
    assert repeated.value.reason_code == "tool.browser.profile_unavailable"
    assert len(runtimes) == 1


async def test_a_name_holding_a_live_browser_is_never_refused_its_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At full tables, a holder of the page is still heard, and the page closed."""
    monkeypatch.setattr(sessions_module, "SEEN_NAMES_LIMIT", 1)
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _fill_release_table(sessions)
    await _acquire_named(sessions, NAME_A)
    with pytest.raises(BrowserProviderError) as joining:
        await _acquire_named(sessions, NAME_B)
    assert joining.value.retryable

    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    assert all(runtime.closed for runtime in runtimes)
    assert sessions._leases == {}


async def test_forgetting_a_name_by_time_changes_the_instance_token(tmp_path: Path) -> None:
    """A name forgotten once it is past asking about is unknown, as one forgotten for room is."""
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.close(lease.lease_ref)
    before = sessions.serving_instance
    # Past the two hours the worker may still ask about it.
    times[0] = NOW + timedelta(hours=2, seconds=1)

    with pytest.raises(BrowserProviderError) as forgotten:
        await sessions.release_acquisition(NAME_A, issued_under=before)
    assert forgotten.value.reason_code == "tool.browser.profile_not_saved"
    assert sessions.serving_instance != before
    # A name sent under the token now serving, which never arrived, held nothing.
    await sessions.release_acquisition(NAME_B, issued_under=sessions.serving_instance)


async def test_a_release_by_an_earlier_name_waits_for_the_close_running_on_its_lease(
    tmp_path: Path,
) -> None:
    """Another holder's close is running: the earlier name hears its outcome."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    writing, refuse = asyncio.Event(), asyncio.Event()

    async def slow_refused_write(*_args: object, **_kwargs: object) -> None:
        writing.set()
        await refuse.wait()
        raise OSError("disk full")

    sessions._store.write = slow_refused_write  # type: ignore[method-assign, assignment]
    await _acquire_named(sessions, NAME_A)
    joined = await _acquire_named(sessions, NAME_B)
    await sessions.navigate(joined.lease_ref, "https://example.org/x")
    closing = asyncio.create_task(sessions.close(joined.lease_ref))
    try:
        await asyncio.wait_for(writing.wait(), timeout=5)
        releasing = asyncio.create_task(
            sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
        )
        await asyncio.sleep(0)
        refuse.set()
        with pytest.raises(BrowserProviderError) as told:
            await asyncio.wait_for(releasing, timeout=5)
    finally:
        refuse.set()
        await asyncio.gather(closing, return_exceptions=True)
    assert told.value.reason_code == "tool.browser.profile_not_saved"


async def test_a_failed_save_is_reported_to_a_release_for_as_long_as_its_name(
    tmp_path: Path,
) -> None:
    """The failure outlives its first hour, as the name does, so no retry hears success."""
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/x")
    with pytest.raises(BrowserProviderError) as first:
        await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    assert first.value.reason_code == "tool.browser.profile_not_saved"
    times[0] = NOW + timedelta(hours=1, seconds=1)

    with pytest.raises(BrowserProviderError) as retried:
        await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    assert retried.value.reason_code == "tool.browser.profile_not_saved"


async def test_late_release_keeps_the_failed_save_until_its_own_expiry(tmp_path: Path) -> None:
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    issued_under = sessions.serving_instance
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/x")

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    with pytest.raises(BrowserProviderError, match="profile_not_saved"):
        await sessions.close(lease.lease_ref)

    # The first release came an hour after the close. Its retry outlives the close record.
    for hours in (1, 2):
        times[0] = NOW + timedelta(hours=hours, seconds=1)
        with pytest.raises(BrowserProviderError, match="profile_not_saved"):
            await sessions.release_acquisition(NAME_A, issued_under=issued_under)
    assert not sessions._unsaved
    times[0] = NOW + timedelta(hours=3, seconds=1)
    sessions._forget_expired_locked()
    assert not sessions._names.released_seen


async def test_a_name_never_answers_to_a_second_lease(tmp_path: Path) -> None:
    """Its first lease closed by reference, a repeat of the name starts no other."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.close(lease.lease_ref)

    with pytest.raises(BrowserProviderError) as repeated:
        await _acquire_named(sessions, NAME_A)
    assert repeated.value.reason_code == "tool.browser.profile_unavailable"
    assert len(runtimes) == 1


async def test_a_later_join_never_hides_a_failed_save_from_the_name_it_joined(
    tmp_path: Path,
) -> None:
    """The later holder closes the page; the earlier name still hears its outcome."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    await _acquire_named(sessions, NAME_A)
    joined = await _acquire_named(sessions, NAME_B)
    await sessions.navigate(joined.lease_ref, "https://example.org/x")
    with pytest.raises(BrowserProviderError):
        await sessions.close(joined.lease_ref)

    with pytest.raises(BrowserProviderError) as told:
        await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    assert told.value.reason_code == "tool.browser.profile_not_saved"


async def test_the_names_one_lease_holds_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Joining a live lease admits no browser, so its names are capped on their own."""
    monkeypatch.setattr(sessions_module, "MAXIMUM_NAMES_PER_LEASE", 2)
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    await _acquire_named(sessions, NAME_B)

    with pytest.raises(BrowserProviderError) as refused:
        await _acquire_named(sessions, "acquisition-c-" + "c" * 32)
    assert refused.value.reason_code == "tool.browser.profile_unavailable"
    assert len(runtimes) == 1
    # A name already holding it may still repeat.
    await _acquire_named(sessions, NAME_A)


async def test_a_late_join_by_an_earlier_name_never_takes_the_page_from_its_holder(
    tmp_path: Path,
) -> None:
    """A retired worker's delayed request joins the lease; releasing its name spares it."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    adopted = await _acquire_named(sessions, NAME_B)
    await _acquire_named(sessions, NAME_A)

    # The retired worker never heard an answer, so it knows no reference to it.
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    observation = await sessions.navigate(adopted.lease_ref, "https://example.org/lesson")
    assert observation.url == "https://example.org/lesson"
    assert not any(runtime.closed for runtime in runtimes)
    await sessions.release_acquisition(NAME_B, issued_under=sessions.serving_instance)
    assert all(runtime.closed for runtime in runtimes)


async def test_a_release_never_closes_a_lease_taken_over_after_it_chose(tmp_path: Path) -> None:
    """Wherever a join lands in a release, its lease is a new one or stays usable."""
    kept_the_lease: set[bool] = set()
    for lead in range(-4, 5):
        lifecycle, sessions, runtimes, _times = services(tmp_path / str(lead))
        await provision(lifecycle)
        first = await _acquire_named(sessions, NAME_A)
        scan = sessions._expire
        ready, proceed = asyncio.Event(), asyncio.Event()

        async def held_scan(
            answer_by: float | None = None,
            scan: Any = scan,
            ready: asyncio.Event = ready,
            proceed: asyncio.Event = proceed,
        ) -> None:
            # The join's next step is the service lock it reads the lease under.
            await scan(answer_by)
            ready.set()
            await proceed.wait()

        sessions._expire = held_scan  # type: ignore[method-assign]
        joining = asyncio.create_task(_acquire_named(sessions, NAME_B))
        await asyncio.wait_for(ready.wait(), timeout=2)
        # The lead moves the join's turn across the release, one loop turn at a time.
        if lead > 0:
            proceed.set()
        releasing = None if lead > 0 else asyncio.create_task(sessions.release_acquisition(NAME_A))
        for _ in range(abs(lead)):
            await asyncio.sleep(0)
        proceed.set()
        await (releasing or sessions.release_acquisition(NAME_A))
        try:
            joined = await joining
        except ConflictError:
            # The release won, and its close still held the profile.
            joined = await _acquire_named(sessions, NAME_C)
        kept = joined.lease_ref == first.lease_ref
        kept_the_lease.add(kept)
        assert runtimes[0].closed is not kept
        observation = await sessions.navigate(joined.lease_ref, "https://example.org/lesson")
        assert observation.url == "https://example.org/lesson"
    assert kept_the_lease == {True, False}


@pytest.mark.parametrize("teardown", ["expiry", "revocation"])
async def test_an_automatic_teardown_is_a_close_a_release_waits_for(
    tmp_path: Path, teardown: str
) -> None:
    """An expired or revoked lease's browser stays counted until it has stopped."""
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    stopping, stop = asyncio.Event(), asyncio.Event()
    original_close = runtimes[0].close

    async def slow_close() -> None:
        stopping.set()
        await stop.wait()
        await original_close()

    runtimes[0].close = slow_close  # type: ignore[method-assign]
    if teardown == "expiry":
        times[0] = NOW + timedelta(minutes=6)
        tearing = asyncio.create_task(sessions._expire())
    else:
        tearing = asyncio.create_task(sessions.invalidate_profile(PROFILE_ID))
    await stopping.wait()
    released = asyncio.create_task(sessions.release_acquisition(NAME_A))
    await asyncio.sleep(0.05)

    assert not released.done()
    assert len(sessions._closing) == 1
    stop.set()
    await asyncio.wait_for(asyncio.gather(tearing, released), timeout=2)
    assert runtimes[0].closed
    assert not sessions._closing


async def test_releasing_an_acquisition_closes_without_writing_the_profile(
    tmp_path: Path,
) -> None:
    """Its caller never read the answer, so the page was never used: nothing to save."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    writes: list[object] = []
    original_write = sessions._store.write

    async def counted_write(*args: Any, **kwargs: Any) -> Any:
        writes.append(args)
        return await original_write(*args, **kwargs)

    sessions._store.write = counted_write  # type: ignore[method-assign]
    await sessions.release_acquisition(NAME_A)

    assert writes == []
    assert runtimes[0].closed


async def test_releasing_a_used_lease_it_joined_still_saves_the_profile(tmp_path: Path) -> None:
    """The joining caller never saw the page, but the earlier holder used it."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    first = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(first.lease_ref, "https://example.org/lesson")
    await _acquire_named(sessions, NAME_B)
    writes = record_writes(sessions)

    await sessions.release_acquisition(NAME_B)
    await sessions.release_acquisition(NAME_A)

    assert len(writes) == 1


async def test_closing_a_lease_no_one_used_writes_nothing(tmp_path: Path) -> None:
    """A browser that finished starting after its tool call gave up was never used."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    writes = record_writes(sessions)

    await sessions.close(lease.lease_ref)

    assert writes == []
    assert runtimes[0].closed


async def test_invalidating_a_profile_keeps_a_running_closes_reservation(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    stopping, stop = asyncio.Event(), asyncio.Event()
    original_close = runtimes[0].close

    async def slow_close() -> None:
        stopping.set()
        await stop.wait()
        await original_close()

    runtimes[0].close = slow_close  # type: ignore[method-assign]
    closing = asyncio.create_task(sessions.close(lease.lease_ref))
    await stopping.wait()
    invalidating = asyncio.create_task(sessions.invalidate_profile(PROFILE_ID))
    await asyncio.sleep(0.05)

    with pytest.raises(ConflictError):
        await _acquire_named(sessions, NAME_B)
    # Revocation and deletion answer only once the signed-in browser has stopped.
    assert not invalidating.done()
    stop.set()
    await asyncio.wait_for(asyncio.gather(closing, invalidating), timeout=2)


async def test_a_failed_save_is_reported_by_the_close_and_its_retry(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/lesson")

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    for _ in range(2):
        with pytest.raises(BrowserProviderError) as failed:
            await sessions.close(lease.lease_ref)
        assert failed.value.reason_code == "tool.browser.profile_not_saved"
        assert not failed.value.retryable
    assert runtimes[0].closed


@pytest.mark.parametrize("operation", ["navigate", "observe", "renew"])
async def test_a_teardown_found_by_a_lease_check_never_holds_the_service_lock(
    tmp_path: Path, operation: str
) -> None:
    """Other profiles proceed while a lease the check rejected is still stopping."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    stopping, stop = asyncio.Event(), asyncio.Event()
    original_close = runtimes[0].close

    async def slow_close() -> None:
        stopping.set()
        await stop.wait()
        await original_close()

    runtimes[0].close = slow_close  # type: ignore[method-assign]
    # Revoked in the store only, so the lease check is what finds it.
    metadata = await sessions._store.find_by_profile(PROFILE_ID)
    assert metadata is not None
    await sessions._store.revoke(metadata.identity())
    checks: dict[str, Callable[[], Coroutine[Any, Any, object]]] = {
        "navigate": lambda: sessions.navigate(lease.lease_ref, "https://example.org/x"),
        "observe": lambda: sessions.observe(lease.lease_ref),
        "renew": lambda: sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=9)),
    }
    checked = asyncio.create_task(checks[operation]())
    await stopping.wait()

    assert not sessions._lock.locked()
    stop.set()
    # A prompt shutdown ends the wait at once: its close can take the lock to finish.
    with pytest.raises(BrowserProviderError):
        await asyncio.wait_for(checked, timeout=1)
    assert sessions._closing == {}


async def test_renewal_and_refused_actions_never_mark_a_lease_used(tmp_path: Path) -> None:
    """Only an operation that reaches the page gives a close something to save."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=10))
    with pytest.raises(ConflictError):
        await sessions.act(
            lease.lease_ref,
            BrowserAction(
                kind=BrowserActionKind.CLICK, expected_revision="revision-1", ref="revision-1:0"
            ),
            sequence=7,
        )
    with pytest.raises(BrowserProviderError):
        await sessions.navigate(lease.lease_ref, "https://elsewhere.example/")
    writes = record_writes(sessions)

    await sessions.close(lease.lease_ref)

    assert writes == []


async def test_a_failed_save_is_remembered_from_when_the_browser_stopped(
    tmp_path: Path,
) -> None:
    """A shutdown that takes most of an hour still leaves its retry the full hour."""
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/lesson")

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    async def slow_close() -> None:
        times[0] = NOW + timedelta(minutes=59)

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    runtimes[0].close = slow_close  # type: ignore[method-assign]
    with pytest.raises(BrowserProviderError):
        await sessions.close(lease.lease_ref)
    times[0] = NOW + timedelta(minutes=118)

    with pytest.raises(BrowserProviderError) as retried:
        await sessions.close(lease.lease_ref)
    assert retried.value.reason_code == "tool.browser.profile_not_saved"


async def test_revocation_waits_for_a_browser_still_starting(tmp_path: Path) -> None:
    """A starting browser has loaded the session: revocation ends the start at once
    and answers once that browser has stopped."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory
    starting, stopped = asyncio.Event(), asyncio.Event()

    def slow_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_start, original_close = runtime.start, runtime.close

        async def hung_start(*args: Any, **kwargs: Any) -> None:
            await original_start(*args, **kwargs)
            starting.set()
            await asyncio.Event().wait()

        async def slow_close() -> None:
            await stopped.wait()
            await original_close()

        runtime.start = hung_start  # type: ignore[method-assign]
        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_factory
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    await asyncio.wait_for(starting.wait(), timeout=2)
    revoking = asyncio.create_task(sessions.invalidate_profile(PROFILE_ID))
    await asyncio.sleep(0.05)

    # The start is over, but its browser has not stopped yet.
    assert not revoking.done()
    stopped.set()
    await asyncio.wait_for(revoking, timeout=2)
    assert runtimes[0].closed
    with pytest.raises(BrowserProviderError) as refused:
        await asyncio.wait_for(acquiring, timeout=2)
    assert refused.value.reason_code == "tool.browser.profile_unavailable"


@pytest.mark.parametrize("teardown", ["raises", "cancelled"])
async def test_a_start_that_publishes_nothing_never_strands_revocation(
    tmp_path: Path, teardown: str
) -> None:
    """However the unpublished browser's shutdown ends, it stops and revocation passes."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory
    closing, finish = asyncio.Event(), asyncio.Event()

    def failing_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_close = runtime.close

        async def refused_start(*_args: Any, **_kwargs: Any) -> None:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

        async def slow_close() -> None:
            closing.set()
            await finish.wait()
            await original_close()
            if teardown == "raises":
                raise RuntimeError("shutdown failed")

        runtime.start = refused_start  # type: ignore[method-assign]
        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = failing_factory
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    try:
        await asyncio.wait_for(closing.wait(), timeout=2)
    except TimeoutError:
        finish.set()
        acquiring.cancel()
        await asyncio.gather(acquiring, return_exceptions=True)
        pytest.fail("the unpublished browser was never shut down")
    if teardown == "cancelled":
        acquiring.cancel()
        await asyncio.sleep(0)
    revoking = asyncio.create_task(sessions.invalidate_profile(PROFILE_ID))
    await asyncio.sleep(0.05)

    # Revocation passes only once the browser has stopped.
    assert not revoking.done()
    finish.set()
    with pytest.raises((BrowserProviderError, asyncio.CancelledError)):
        await acquiring
    await asyncio.wait_for(revoking, timeout=2)
    assert runtimes[0].closed
    assert sessions._starting == {}
    assert PROFILE_ID not in sessions._pending_acquisitions


async def test_a_full_seen_table_refuses_a_new_name_and_forgets_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binding is kept its whole two hours: a name past the bound waits for room."""
    monkeypatch.setattr(sessions_module, "SEEN_NAMES_LIMIT", 1)
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    sent_under = sessions.serving_instance
    await _acquire_named(sessions, NAME_A)
    await sessions.release_acquisition(NAME_A, issued_under=sent_under)

    with pytest.raises(BrowserProviderError) as refused:
        await _acquire_named(sessions, NAME_B)
    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert refused.value.retryable
    assert len(runtimes) == 1
    assert sessions.serving_instance == sent_under
    # The kept binding still fences a repeat of the released name.
    with pytest.raises(BrowserProviderError) as repeated:
        await _acquire_named(sessions, NAME_A)
    assert repeated.value.reason_code == "tool.browser.profile_unavailable"

    # Once A's two hours are over, there is room again.
    times[0] = NOW + timedelta(hours=2, seconds=1)
    await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RELEASED_RUN,
        attempt_number=1,
        deadline_at=times[0] + timedelta(minutes=5),
        acquisition_id=NAME_B,
    )
    assert len(runtimes) == 2


async def test_deletion_admits_no_new_browser_before_the_material_is_gone(tmp_path: Path) -> None:
    """A browser started while deletion waits would load material about to be removed."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    store = sessions._store
    original_delete = store.delete
    deleting, proceed = asyncio.Event(), asyncio.Event()

    async def slow_delete(identity: Any) -> None:
        deleting.set()
        await proceed.wait()
        await original_delete(identity)

    store.delete = slow_delete  # type: ignore[method-assign]
    removing = asyncio.create_task(lifecycle.delete(PROFILE_ID, principal(), PROVIDER_REF))
    await asyncio.wait_for(deleting.wait(), timeout=2)
    try:
        with pytest.raises(BrowserProviderError) as refused:
            await _acquire_named(sessions, NAME_A)
        assert refused.value.reason_code == "tool.browser.profile_unavailable"
        assert runtimes == []
    finally:
        proceed.set()
        await asyncio.wait_for(removing, timeout=2)


@pytest.mark.parametrize("asker", ["close", "release", "revoke"])
async def test_a_stalled_shutdown_is_answered_as_retryable_and_keeps_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asker: str
) -> None:
    """A close whose browser will not stop answers in bounded time; a retry joins it."""
    monkeypatch.setattr(
        "agent_core.browser_control_plane.sessions.CLOSE_ANSWER_SECONDS", 0.1, raising=False
    )
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/x")
    stop = asyncio.Event()
    original_close = runtimes[0].close

    async def stalled_close() -> None:
        await stop.wait()
        await original_close()

    runtimes[0].close = stalled_close  # type: ignore[method-assign]
    asks: dict[str, Callable[[], Coroutine[Any, Any, None]]] = {
        "close": lambda: sessions.close(lease.lease_ref),
        "release": lambda: sessions.release_acquisition(NAME_A),
        "revoke": lambda: sessions.invalidate_profile(PROFILE_ID),
    }

    with pytest.raises(BrowserProviderError) as unfinished:
        await asyncio.wait_for(asks[asker](), timeout=2)
    assert unfinished.value.reason_code == "tool.browser.provider_unavailable"
    assert unfinished.value.retryable
    # The browser has not stopped: the profile stays reserved and the close runs on.
    with pytest.raises(ConflictError):
        await _acquire_named(sessions, NAME_B)
    assert len(sessions._closing) == 1

    stop.set()
    await asyncio.wait_for(asks[asker](), timeout=2)
    assert runtimes[0].closed
    assert sessions._closing == {}


async def test_expiry_lets_an_admitted_operation_finish_before_the_browser_stops(
    tmp_path: Path,
) -> None:
    """Refusing new work on an expired lease never cuts off work already under way."""
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    reached, finish = asyncio.Event(), asyncio.Event()
    original_navigate = runtimes[0].navigate

    async def slow_navigate(url: str) -> BrowserObservation:
        reached.set()
        await finish.wait()
        return await original_navigate(url)

    runtimes[0].navigate = slow_navigate  # type: ignore[method-assign]
    navigating = asyncio.create_task(sessions.navigate(lease.lease_ref, "https://example.org/x"))
    await asyncio.wait_for(reached.wait(), timeout=2)
    times[0] = lease.expires_at + timedelta(seconds=1)
    expiring = asyncio.create_task(sessions._expire())
    await asyncio.sleep(0.05)

    assert not runtimes[0].closed
    finish.set()
    observation = await asyncio.wait_for(navigating, timeout=2)
    await asyncio.wait_for(expiring, timeout=2)
    assert observation.url == "https://example.org/x"
    await asyncio.wait_for(
        asyncio.gather(*(task for _s, task, _m in sessions._closing.values())), 2
    )
    assert runtimes[0].closed


async def test_a_sign_in_browser_stops_outside_the_service_lock_and_keeps_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revocation answers in bounded time while a cancelled sign-in's browser stops."""
    monkeypatch.setattr(
        "agent_core.browser_control_plane.sessions.CLOSE_ANSWER_SECONDS", 0.1, raising=False
    )
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    stopping, stop = asyncio.Event(), asyncio.Event()
    original_close = runtimes[-1].close

    async def stalled_close() -> None:
        stopping.set()
        await stop.wait()
        await original_close()

    runtimes[-1].close = stalled_close  # type: ignore[method-assign]
    revoking = asyncio.create_task(sessions.invalidate_profile(PROFILE_ID))
    await asyncio.wait_for(stopping.wait(), timeout=2)

    assert not sessions._lock.locked()
    with pytest.raises(BrowserProviderError) as unfinished:
        await asyncio.wait_for(revoking, timeout=2)
    assert unfinished.value.retryable
    # Until the sign-in's browser stops, the profile admits no lease.
    with pytest.raises(ConflictError):
        await _acquire_named(sessions, NAME_B)

    stop.set()
    await asyncio.wait_for(sessions.invalidate_profile(PROFILE_ID), timeout=2)
    assert runtimes[-1].closed
    await _acquire_named(sessions, NAME_B)


@pytest.mark.parametrize("asker", ["close", "release", "revoke"])
async def test_waiting_for_the_service_lock_counts_against_the_answer_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asker: str
) -> None:
    """A request held behind the service lock still answers within its bound."""
    monkeypatch.setattr(
        "agent_core.browser_control_plane.sessions.CLOSE_ANSWER_SECONDS", 0.1, raising=False
    )
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    asks: dict[str, Callable[[], Coroutine[Any, Any, None]]] = {
        "close": lambda: sessions.close(lease.lease_ref),
        "release": lambda: sessions.release_acquisition(NAME_A),
        "revoke": lambda: sessions.invalidate_profile(PROFILE_ID),
    }
    await sessions._lock.acquire()
    try:
        with pytest.raises(BrowserProviderError) as unfinished:
            await asyncio.wait_for(asks[asker](), timeout=2)
    finally:
        sessions._lock.release()
    assert unfinished.value.reason_code == "tool.browser.provider_unavailable"
    assert unfinished.value.retryable
    await asyncio.wait_for(asks[asker](), timeout=2)


async def test_a_failed_save_is_reported_for_its_hour_however_many_follow(
    tmp_path: Path,
) -> None:
    """A retry never hears success for a save that failed, within its hour."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    first: BrowserLease | None = None
    for attempt in range(1, MAXIMUM_REMEMBERED_RELEASES + 3):
        lease = await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RELEASED_RUN,
            attempt_number=attempt,
            deadline_at=NOW + timedelta(minutes=5),
            acquisition_id=f"acquisition-{attempt:04d}-" + "n" * 32,
        )
        first = first or lease
        await sessions.navigate(lease.lease_ref, "https://example.org/x")
        with pytest.raises(BrowserProviderError):
            await sessions.close(lease.lease_ref)

    assert first is not None
    with pytest.raises(BrowserProviderError) as retried:
        await sessions.close(first.lease_ref)
    assert retried.value.reason_code == "tool.browser.profile_not_saved"
    with pytest.raises(BrowserProviderError) as released:
        await sessions.release_acquisition("acquisition-0001-" + "n" * 32)
    assert released.value.reason_code == "tool.browser.profile_not_saved"


async def test_a_lease_being_closed_refuses_an_operation_still_queued_for_it(
    tmp_path: Path,
) -> None:
    """Once its close is asked for, only the operation already running finishes."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    _key, state = sessions._find_lease(lease.lease_ref)
    assert state is not None
    navigations: list[str] = []
    original_navigate = runtimes[0].navigate

    async def counted_navigate(url: str) -> BrowserObservation:
        navigations.append(url)
        return await original_navigate(url)

    runtimes[0].navigate = counted_navigate  # type: ignore[method-assign]
    validated, marked = asyncio.Event(), asyncio.Event()
    original_require, original_close_locked = sessions._require_lease, sessions._close_locked

    async def checked_require(lease_ref: str) -> Any:
        found = await original_require(lease_ref)
        validated.set()
        return found

    def checked_close_locked(*args: Any, **kwargs: Any) -> Any:
        closing_task = original_close_locked(*args, **kwargs)
        marked.set()
        return closing_task

    sessions._require_lease = checked_require  # type: ignore[method-assign]
    sessions._close_locked = checked_close_locked  # type: ignore[method-assign]
    # An operation already running holds the lease lock.
    await state.lock.acquire()
    try:
        queued = asyncio.create_task(sessions.navigate(lease.lease_ref, "https://example.org/x"))
        await asyncio.wait_for(validated.wait(), timeout=2)
        closing = asyncio.create_task(sessions.close(lease.lease_ref))
        await asyncio.wait_for(marked.wait(), timeout=2)
        assert state.closed
    finally:
        state.lock.release()

    with pytest.raises(BrowserProviderError) as refused:
        await asyncio.wait_for(queued, timeout=2)
    assert refused.value.reason_code == "tool.browser.profile_unavailable"
    await asyncio.wait_for(closing, timeout=2)
    assert navigations == []


async def test_revocation_leaves_no_waiter_behind_when_it_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its wait for a starting browser is its own, and ends with the request."""
    monkeypatch.setattr("agent_core.browser_control_plane.sessions.CLOSE_ANSWER_SECONDS", 0.1)
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory
    starting, stopped = asyncio.Event(), asyncio.Event()

    def slow_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_start, original_close = runtime.start, runtime.close

        async def hung_start(*args: Any, **kwargs: Any) -> None:
            await original_start(*args, **kwargs)
            starting.set()
            await asyncio.Event().wait()

        async def slow_close() -> None:
            await stopped.wait()
            await original_close()

        runtime.start = hung_start  # type: ignore[method-assign]
        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_factory
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    await asyncio.wait_for(starting.wait(), timeout=2)

    def event_waiters() -> list[asyncio.Task[Any]]:
        return [
            task
            for task in asyncio.all_tasks()
            if not task.done() and "Event.wait" in repr(task.get_coro())
        ]

    try:
        with pytest.raises(BrowserProviderError):
            await sessions.invalidate_profile(PROFILE_ID)
        await asyncio.sleep(0)
        assert event_waiters() == []
    finally:
        stopped.set()
        with suppress(BrowserProviderError):
            await asyncio.wait_for(acquiring, timeout=2)


async def test_a_repeat_of_a_name_in_flight_is_answered_as_retryable(tmp_path: Path) -> None:
    """Its first request may still publish: the repeat must not read as a refusal."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory
    starting, proceed = asyncio.Event(), asyncio.Event()

    def slow_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_start = runtime.start

        async def slow_start(*args: Any, **kwargs: Any) -> None:
            await original_start(*args, **kwargs)
            starting.set()
            await proceed.wait()

        runtime.start = slow_start  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_factory
    first = asyncio.create_task(_acquire_named(sessions, NAME_A))
    await asyncio.wait_for(starting.wait(), timeout=2)
    try:
        with pytest.raises(BrowserProviderError) as repeated:
            await _acquire_named(sessions, NAME_A)
        assert repeated.value.reason_code == "tool.browser.provider_unavailable"
        assert repeated.value.retryable
    finally:
        proceed.set()
    lease = await asyncio.wait_for(first, timeout=2)
    # Retried once the first has answered, the name joins the lease it published.
    again = await _acquire_named(sessions, NAME_A)
    assert again.lease_ref == lease.lease_ref
    assert len(runtimes) == 1


async def test_a_cancel_shares_one_answer_bound_with_the_expiry_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stalled expiry and a stalled sign-in stop never add up past the bound."""
    bound = 0.5
    monkeypatch.setattr("agent_core.browser_control_plane.sessions.CLOSE_ANSWER_SECONDS", bound)
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    other = UUID(int=99552)
    lifecycle._reference_factory = lambda: "opaque-other-session-reference-0000003"
    provisioned = await lifecycle.provision(other, principal(), ("https://example.org",))
    lease = await sessions.acquire(
        other,
        principal(),
        provisioned.provider_ref,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=1),
        acquisition_id=secrets.token_urlsafe(32),
    )
    ceremony = await sessions.begin_authentication(
        PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
    )
    stop = asyncio.Event()
    for runtime in runtimes:
        original_close = runtime.close

        async def stalled_close(original: Any = original_close) -> None:
            await stop.wait()
            await original()

        runtime.close = stalled_close  # type: ignore[method-assign]
    times[0] = lease.expires_at + timedelta(seconds=1)
    began = asyncio.get_running_loop().time()
    try:
        with pytest.raises(BrowserProviderError) as unfinished:
            await asyncio.wait_for(sessions.cancel_authentication(ceremony.id, principal()), 5)
        elapsed = asyncio.get_running_loop().time() - began
        assert unfinished.value.retryable
        assert elapsed < bound * 1.6
    finally:
        stop.set()


async def test_releasing_a_name_still_starting_answers_once_its_browser_stopped(
    tmp_path: Path,
) -> None:
    """The release ends the start, and a successor finds the profile free."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory
    starting = asyncio.Event()

    def slow_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_start = runtime.start

        async def hung_start(*args: Any, **kwargs: Any) -> None:
            await original_start(*args, **kwargs)
            starting.set()
            await asyncio.Event().wait()

        runtime.start = hung_start  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_factory
    acquiring = asyncio.create_task(_acquire_named(sessions, NAME_A))
    await asyncio.wait_for(starting.wait(), timeout=2)

    await asyncio.wait_for(sessions.release_acquisition(NAME_A), timeout=2)

    assert runtimes[0].closed
    with pytest.raises(BrowserProviderError):
        await asyncio.wait_for(acquiring, timeout=2)
    sessions._runtime_factory = original_factory
    await _acquire_named(sessions, NAME_B)


@pytest.mark.parametrize("save", ["failed", "kept"])
async def test_a_close_retried_after_a_restart_never_reports_a_save_it_cannot_confirm(
    tmp_path: Path,
    save: str,
) -> None:
    """A restarted service has no record of the close, so it confirms no save."""
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    if save == "failed":

        async def refused_write(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/x")
    if save == "failed":
        with pytest.raises(BrowserProviderError):
            await sessions.close(lease.lease_ref)
    else:
        await sessions.close(lease.lease_ref)
        # The same service still knows the save it kept.
        await sessions.close(lease.lease_ref)
    restarted = HostedProfileSessionService(
        sessions._store,
        runtime_factory=sessions._runtime_factory,
        now=sessions._now,
        process_secret=b"synthetic-process-secret-with-32-bytes",
        ceremony_base_url="https://browser-login.example.test",
        sweep_sample_seconds=0,
    )

    with pytest.raises(BrowserProviderError) as retried:
        await restarted.close(lease.lease_ref)
    assert retried.value.reason_code == "tool.browser.profile_not_saved"


@pytest.mark.parametrize("stop", ["expiry", "revocation"])
@pytest.mark.parametrize("used", [True, False])
async def test_a_browser_stopped_without_saving_is_never_reported_as_saved(
    tmp_path: Path,
    stop: str,
    used: bool,
) -> None:
    """Expiry and revocation stop a browser unsaved: a used one's changes are not confirmed."""
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    if used:
        await sessions.navigate(lease.lease_ref, "https://example.org/x")
    if stop == "expiry":
        times[0] = NOW + timedelta(minutes=10)
        await sessions._expire()
    else:
        await lifecycle.revoke(PROFILE_ID, principal(), PROVIDER_REF)
    assert sessions._find_lease(lease.lease_ref) == (None, None)

    if used:
        with pytest.raises(BrowserProviderError) as retried:
            await sessions.close(lease.lease_ref)
        assert retried.value.reason_code == "tool.browser.profile_not_saved"
    else:
        # Nothing reached the page, so there was nothing to save.
        await sessions.close(lease.lease_ref)


async def test_a_name_released_after_a_restart_never_reports_a_save_it_cannot_confirm(
    tmp_path: Path,
) -> None:
    """A name sent to an earlier instance may have held a used lease: its save is unknown.

    The instance a name was sent to is the service's own token, never a clock
    the worker and the service would have to agree on.
    """
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)

    async def refused_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    sessions._store.write = refused_write  # type: ignore[method-assign, assignment]
    sent_under = sessions.serving_instance
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/x")
    with pytest.raises(BrowserProviderError):
        await sessions.release_acquisition(NAME_A, issued_under=sent_under)
    # The new instance starts earlier by the clock than the name was sent.
    times[0] = NOW - timedelta(minutes=5)
    restarted = HostedProfileSessionService(
        sessions._store,
        runtime_factory=sessions._runtime_factory,
        now=sessions._now,
        process_secret=b"synthetic-process-secret-with-32-bytes",
        ceremony_base_url="https://browser-login.example.test",
        sweep_sample_seconds=0,
    )
    assert restarted.serving_instance != sent_under

    for issued_under in (sent_under, None):
        with pytest.raises(BrowserProviderError) as retried:
            await restarted.release_acquisition(NAME_A, issued_under=issued_under)
        assert retried.value.reason_code == "tool.browser.profile_not_saved"
    # A name sent to this instance, which it never saw, held nothing here.
    await restarted.release_acquisition(NAME_B, issued_under=restarted.serving_instance)


async def test_refused_acquisitions_never_change_what_other_releases_are_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name refused before it could hold anything is not kept, nor moves the token."""
    monkeypatch.setattr(sessions_module, "SEEN_NAMES_LIMIT", 1)
    lifecycle, sessions, _runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    sent_under = sessions.serving_instance
    for index in range(3):
        with pytest.raises((BrowserProviderError, ConflictError)):
            await sessions.acquire(
                PROFILE_ID,
                principal(),
                PROVIDER_REF,
                run_id=RELEASED_RUN,
                attempt_number=1,
                deadline_at=NOW - timedelta(minutes=1),
                acquisition_id=f"refused-acquisition-{index:032d}",
            )

    assert sessions.serving_instance == sent_under
    assert len(sessions._names.seen) == 0
    # An unrelated name that never arrived is still known to have held nothing.
    await sessions.release_acquisition(NAME_B, issued_under=sent_under)


async def test_names_an_instance_forgets_never_report_a_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The names an instance keeps are bounded, and one it forgot is no confirmed save."""
    monkeypatch.setattr(sessions_module, "SEEN_NAMES_LIMIT", 2)
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    sent_under = sessions.serving_instance
    # Closed by its reference, so its name was never released: once forgotten,
    # nothing is kept of it.
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.close(lease.lease_ref)
    times[0] = NOW + timedelta(hours=2, seconds=1)
    for name in ("acquisition-c-" + "c" * 32, "acquisition-d-" + "d" * 32):
        await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RELEASED_RUN,
            attempt_number=1,
            deadline_at=times[0] + timedelta(minutes=5),
            acquisition_id=name,
        )
        await sessions.release_acquisition(name, issued_under=sessions.serving_instance)

    assert len(sessions._names.seen) <= 2
    with pytest.raises(BrowserProviderError) as forgotten:
        await sessions.release_acquisition(NAME_A, issued_under=sent_under)
    assert forgotten.value.reason_code == "tool.browser.profile_not_saved"
    # A name sent since, which this instance never saw, still held nothing.
    await sessions.release_acquisition(NAME_B, issued_under=sessions.serving_instance)


async def test_a_repeated_name_sent_to_another_instance_starts_no_lease(tmp_path: Path) -> None:
    """After a restart, a repeat of a name an earlier instance bound binds no successor."""
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    first_sent_under = sessions.serving_instance
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.close(lease.lease_ref)
    restarted = HostedProfileSessionService(
        sessions._store,
        runtime_factory=sessions._runtime_factory,
        now=sessions._now,
        process_secret=b"synthetic-process-secret-with-32-bytes",
        ceremony_base_url="https://browser-login.example.test",
        sweep_sample_seconds=0,
    )

    with pytest.raises(BrowserProviderError) as repeated:
        await restarted.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RELEASED_RUN,
            attempt_number=1,
            deadline_at=NOW + timedelta(minutes=5),
            acquisition_id=NAME_A,
            issued_under=first_sent_under,
        )
    assert repeated.value.reason_code == "tool.browser.profile_unavailable"
    assert len(runtimes) == 1
    # A repeat first sent to this instance, which never arrived, is admitted.
    await restarted.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RELEASED_RUN,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=5),
        acquisition_id=NAME_B,
        issued_under=restarted.serving_instance,
    )


async def test_repeating_a_release_never_extends_how_long_it_is_kept(tmp_path: Path) -> None:
    """A released name is kept two hours from its first release, however often it is asked."""
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    times[0] = NOW + timedelta(hours=1, minutes=59)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    times[0] = NOW + timedelta(hours=2, seconds=1)
    sessions._forget_expired_locked()
    assert len(sessions._names.released_seen) == 0


async def test_retrying_a_release_never_extends_its_hour(tmp_path: Path) -> None:
    """A kept release is kept an hour from its first request, however often retried."""
    lifecycle, sessions, _runtimes, times = services(tmp_path)
    await provision(lifecycle)
    await _acquire_named(sessions, NAME_A)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)
    times[0] = NOW + timedelta(minutes=59)
    await sessions.release_acquisition(NAME_A, issued_under=sessions.serving_instance)

    times[0] = NOW + timedelta(hours=1, seconds=1)
    sessions._names.forget_old_releases()
    assert len(sessions._names.remembered) == 0


async def test_a_long_approval_wait_keeps_the_session_refreshed_before_expiry(
    tmp_path: Path,
) -> None:
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/notebook")
    refreshed = runtimes[0].sealed_material

    # A successful read rotated the session. Upkeep runs while the owner is away.
    times[0] += timedelta(minutes=4)
    renewed = await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(hours=2))
    assert not runtimes[0].closed
    assert renewed.lease_ref == lease.lease_ref
    assert renewed.sequence == lease.sequence
    runtimes[0].sealed_material = b"must never be captured after expiry"
    times[0] = renewed.expires_at + timedelta(hours=9)
    with pytest.raises(BrowserProviderError, match="profile_not_saved"):
        await sessions.close(lease.lease_ref)

    next_lease = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RUN_ID,
        attempt_number=1,
        deadline_at=times[0] + timedelta(minutes=5),
        acquisition_id=NAME_B,
    )
    assert runtimes[1].initial_material == refreshed
    await sessions.close(next_lease.lease_ref)


async def test_renewal_skips_a_failed_page_and_a_repeated_deadline(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    writes = record_writes(sessions)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/notebook")
    await sessions.renew(lease.lease_ref, deadline_at=lease.expires_at)
    runtimes[0].observe_error = BrowserProviderError("tool.browser.needs_user", retryable=False)
    with pytest.raises(BrowserProviderError):
        await sessions.observe(lease.lease_ref)
    await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=10))
    assert writes == []
    await lifecycle.revoke(PROFILE_ID, principal(), PROVIDER_REF)


async def test_renewal_skips_an_interrupted_action(tmp_path: Path) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    writes = record_writes(sessions)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/notebook")
    act = runtimes[0].act

    async def challenged(action: BrowserAction) -> BrowserObservation:
        return (await act(action)).model_copy(update={"interruption": "needs_user"})

    runtimes[0].act = challenged  # type: ignore[method-assign]
    result = await sessions.act(
        lease.lease_ref,
        BrowserAction(
            kind=BrowserActionKind.CLICK, expected_revision="revision-1", ref="revision-1:0"
        ),
        sequence=1,
    )
    assert result.interruption == "needs_user"
    await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=10))
    assert writes == []
    await lifecycle.revoke(PROFILE_ID, principal(), PROVIDER_REF)


async def test_checkpoint_failure_leaves_renewal_and_final_save_available(tmp_path: Path) -> None:
    scenario = HandoffScenario(storage_error=OSError("capture failed"))
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/notebook")
    renewed = await sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=10))
    assert renewed.expires_at > lease.expires_at
    assert writes == []
    scenario.storage_error = None
    await sessions.close(lease.lease_ref)
    assert writes == [runtimes[0].sealed_material]


@pytest.mark.parametrize("slow_write", [False, True])
async def test_a_cancelled_renewal_cannot_overwrite_the_final_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow_write: bool
) -> None:
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    lease = await _acquire_named(sessions, NAME_A)
    await sessions.navigate(lease.lease_ref, "https://example.org/notebook")
    writes = record_writes(sessions)
    write = sessions._store.write
    started, release = asyncio.Event(), asyncio.Event()

    async def pause(identity: ProfileMaterialIdentity, material: bytes) -> ProfileMaterialMetadata:
        started.set()
        await release.wait()
        return await write(identity, material)

    sessions._store.write = pause  # type: ignore[method-assign]
    renewal = asyncio.create_task(
        sessions.renew(lease.lease_ref, deadline_at=NOW + timedelta(minutes=10))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    renewal.cancel()
    with pytest.raises(asyncio.CancelledError):
        await renewal
    original = runtimes[0].sealed_material
    runtimes[0].sealed_material = b"newer session"
    if slow_write:
        monkeypatch.setattr(sessions_module, "LEASE_SEAL_SECONDS", 0.02)
        monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.1)
        with pytest.raises(BrowserProviderError, match="provider_unavailable") as unfinished:
            await sessions.close(lease.lease_ref)
        assert unfinished.value.retryable
        assert not runtimes[0].closed
    close = asyncio.create_task(sessions.close(lease.lease_ref))
    await asyncio.sleep(0)
    release.set()
    await close
    assert writes == [original, b"newer session"]


async def test_a_failed_start_answers_while_its_shutdown_is_stalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is bounded; the profile stays reserved until the browser stops."""
    monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.05)
    lifecycle, sessions, runtimes, _times = services(tmp_path)
    await provision(lifecycle)
    original_factory = sessions._runtime_factory
    stopped = asyncio.Event()

    def stalled_factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_close = runtime.close

        async def refused_start(*_args: Any, **_kwargs: Any) -> None:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

        async def slow_close() -> None:
            await stopped.wait()
            await original_close()

        runtime.start = refused_start  # type: ignore[method-assign]
        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = stalled_factory
    try:
        with pytest.raises(BrowserProviderError) as failed:
            await asyncio.wait_for(_acquire_named(sessions, NAME_A), timeout=2)
        assert failed.value.retryable
        assert not runtimes[0].closed
        with pytest.raises(ConflictError):
            await _acquire_named(sessions, NAME_B)
    finally:
        stopped.set()
        await asyncio.gather(*sessions._ending_starts)
    assert runtimes[0].closed
    assert PROFILE_ID not in sessions._pending_acquisitions


async def test_a_lease_that_expires_during_the_expiry_wait_is_not_joined(tmp_path: Path) -> None:
    """The scan can outlast the lease it spared, waiting for another browser to stop."""
    lifecycle, sessions, runtimes, times = services(tmp_path)
    await provision(lifecycle)
    ending = await _acquire_named(sessions, NAME_A)
    scan = sessions._expire

    async def slow_scan(answer_by: float | None = None) -> None:
        await scan(answer_by)
        times[0] = NOW + timedelta(minutes=5)

    sessions._expire = slow_scan  # type: ignore[method-assign]
    fresh = await sessions.acquire(
        PROFILE_ID,
        principal(),
        PROVIDER_REF,
        run_id=RELEASED_RUN,
        attempt_number=1,
        deadline_at=NOW + timedelta(minutes=10),
        acquisition_id=NAME_B,
    )
    assert fresh.lease_ref != ending.lease_ref
    assert [runtime.closed for runtime in runtimes] == [True, False]


@pytest.mark.parametrize("ending", ["revoke", "cancel"])
async def test_ending_a_device_check_answers_only_once_both_browsers_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """One of them is signed in: until both stop they count, and a retry waits for them."""
    monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.05)
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)
    original_factory = sessions._runtime_factory
    stopped = asyncio.Event()

    def slow_to_stop(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_close = runtime.close

        async def slow_close() -> None:
            await stopped.wait()
            await original_close()

        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_to_stop

    async def end() -> None:
        if ending == "revoke":
            await sessions.invalidate_profile(PROFILE_ID)
        else:
            await sessions.cancel_authentication(ceremony_id, principal())

    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    try:
        await verification_started(scenario, verifying)
        for _attempt in range(2):
            with pytest.raises(BrowserProviderError) as unfinished:
                await asyncio.wait_for(end(), timeout=2)
            assert unfinished.value.reason_code == "tool.browser.provider_unavailable"
            assert unfinished.value.retryable
            assert sessions._live_browsers_locked() == 2
            with pytest.raises(ConflictError):
                await begin_device(sessions)
    finally:
        stopped.set()
        results = await asyncio.gather(verifying, return_exceptions=True)
    await asyncio.wait_for(end(), timeout=2)
    assert isinstance(results[0], (CeremonyCapabilityRejected, BrowserProviderError))
    assert [runtime.closed for runtime in runtimes] == [True, True]
    assert sessions._live_browsers_locked() == 0
    assert writes == []
    assert (await begin_device(sessions))[0] != ceremony_id


async def test_a_caller_leaving_a_device_check_never_cuts_its_shutdown_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.05)
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    original_factory = sessions._runtime_factory
    closing, stopped = asyncio.Event(), asyncio.Event()

    def slow_to_stop(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_close = runtime.close

        async def slow_close() -> None:
            closing.set()
            await stopped.wait()
            await original_close()

        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_to_stop
    verifying = asyncio.create_task(
        sessions.accept_device_session(ceremony_id, capability, device_handoff())
    )
    await verification_started(scenario, verifying)
    verifying.cancel()
    await asyncio.wait_for(closing.wait(), timeout=2)
    verifying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await verifying
    assert sessions._live_browsers_locked() == 2
    stopped.set()
    async with asyncio.timeout(2):
        while sessions._live_browsers_locked():
            await asyncio.sleep(0.001)
    assert [runtime.closed for runtime in runtimes] == [True, True]


async def test_a_caller_that_left_is_not_signed_in_by_a_write_about_to_start(
    tmp_path: Path,
) -> None:
    """The check can be resumed for its last read before it hears it was ended."""
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=HandoffScenario())
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id, capability = await begin_device(sessions)
    find = sessions._store.find_by_profile
    reads = 0

    async def left_during_the_last_read(profile_id: UUID) -> ProfileMaterialMetadata | None:
        nonlocal reads
        found = await find(profile_id)
        reads += 1
        if reads == 2:
            sessions._verifications[ceremony_id].ended.set()
        return found

    sessions._store.find_by_profile = left_during_the_last_read  # type: ignore[method-assign]
    with pytest.raises(CeremonyCapabilityRejected):
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    assert writes == []
    assert [runtime.closed for runtime in runtimes] == [True, True]
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED


async def test_a_ready_sign_in_whose_check_is_still_stopping_refuses_a_lease_retryably(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner is signed in: the next browser call must wait, not fail for good."""
    monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.05)
    lifecycle, sessions, _runtimes, _times = services(tmp_path, scenario=HandoffScenario())
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    original_factory = sessions._runtime_factory
    stopped = asyncio.Event()

    def slow_to_stop(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_close = runtime.close

        async def slow_close() -> None:
            await stopped.wait()
            await original_close()

        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = slow_to_stop
    await asyncio.wait_for(
        sessions.accept_device_session(ceremony_id, capability, device_handoff()), timeout=2
    )
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY
    with pytest.raises(BrowserProviderError) as refused:
        await _acquire_named(sessions, NAME_A)
    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert refused.value.retryable

    check = sessions._verifications[ceremony_id].task
    assert check is not None
    stopped.set()
    await asyncio.wait_for(check, timeout=2)
    assert (await _acquire_named(sessions, NAME_B)).lease_ref


def _slow_to_stop(sessions: HostedProfileSessionService) -> asyncio.Event:
    """Browsers started from now on stop only once the returned event is set."""
    original_factory = sessions._runtime_factory
    stopped = asyncio.Event()

    def factory(tenant_id: str) -> Any:
        runtime = original_factory(tenant_id)
        original_close = runtime.close

        async def slow_close() -> None:
            await stopped.wait()
            await original_close()

        runtime.close = slow_close  # type: ignore[method-assign]
        return runtime

    sessions._runtime_factory = factory
    return stopped


@pytest.mark.parametrize("checked_by", ["refresh", "sweep"])
@pytest.mark.parametrize("ending", ["revoke", "cancel"])
async def test_ending_a_remote_check_answers_only_once_both_browsers_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str, checked_by: str
) -> None:
    """The check's own pair is signed in too, beside the page the owner used."""
    monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.05)
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id = await begin_remote(sessions)
    stopped = _slow_to_stop(sessions)

    async def end() -> None:
        if ending == "revoke":
            await sessions.invalidate_profile(PROFILE_ID)
        else:
            await sessions.cancel_authentication(ceremony_id, principal())

    checking: asyncio.Task[Any]
    if checked_by == "sweep":
        times[0] = NOW + timedelta(minutes=4, seconds=50)
        checking = asyncio.create_task(sessions.sweep())
    else:
        checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    try:
        await verification_started(scenario, checking)
        for _attempt in range(2):
            with pytest.raises(BrowserProviderError) as unfinished:
                await asyncio.wait_for(end(), timeout=2)
            assert unfinished.value.reason_code == "tool.browser.provider_unavailable"
            assert unfinished.value.retryable
            assert sessions._live_browsers_locked() >= 2
            with pytest.raises(ConflictError):
                await begin_device(sessions)
        # The check ends at once: its caller need not wait for the page to settle.
        [answer] = await asyncio.wait_for(
            asyncio.gather(checking, return_exceptions=True), timeout=2
        )
        if checked_by == "sweep":
            assert answer is None
        else:
            assert not isinstance(answer, BaseException)
            assert answer.status is BrowserAuthenticationStatus.CANCELLED
    finally:
        stopped.set()
        assert scenario.gate is not None
        scenario.gate.set()
        await asyncio.gather(checking, return_exceptions=True)
    await asyncio.wait_for(end(), timeout=2)
    assert [runtime.closed for runtime in runtimes] == [True, True, True]
    assert sessions._live_browsers_locked() == 0
    assert writes == []
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.CANCELLED
    assert (await begin_device(sessions))[0] != ceremony_id


async def test_the_sweep_waits_out_a_check_its_caller_left(tmp_path: Path) -> None:
    """The sweep tries once: refused, it would let a finished sign-in expire unsaved."""
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id = await begin_remote(sessions)
    stopped = _slow_to_stop(sessions)
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await verification_started(scenario, checking)
    checking.cancel()
    with pytest.raises(asyncio.CancelledError):
        # The caller waits for the browsers too, until it is cancelled again.
        await asyncio.sleep(0)
        checking.cancel()
        await asyncio.wait_for(checking, timeout=2)

    assert scenario.gate is not None
    scenario.gate.set()
    times[0] = NOW + timedelta(minutes=4, seconds=50)
    sweeping = asyncio.create_task(sessions.sweep())
    await asyncio.wait({sweeping}, timeout=0.2)
    assert len(runtimes) == 3
    stopped.set()
    await asyncio.wait_for(sweeping, timeout=5)
    assert len(writes) == 1
    assert [runtime.closed for runtime in runtimes] == [True] * 5
    assert await ceremony_status(sessions, ceremony_id) is BrowserAuthenticationStatus.READY


async def test_a_caller_leaving_a_remote_check_never_cuts_its_shutdown_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sign-in stays open, but no second check starts beside the first one's browsers."""
    monkeypatch.setattr(sessions_module, "CLOSE_ANSWER_SECONDS", 0.05)
    scenario = HandoffScenario(gate=asyncio.Event())
    lifecycle, sessions, runtimes, _times = services(tmp_path, scenario=scenario)
    await provision(lifecycle)
    writes = record_writes(sessions)
    ceremony_id = await begin_remote(sessions)
    stopped = _slow_to_stop(sessions)
    checking = asyncio.create_task(sessions.refresh_authentication(ceremony_id, principal()))
    await verification_started(scenario, checking)
    checking.cancel()
    await asyncio.sleep(0)
    checking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(checking, timeout=2)

    assert sessions._live_browsers_locked() == 3
    with pytest.raises(BrowserProviderError) as busy:
        await asyncio.wait_for(sessions.refresh_authentication(ceremony_id, principal()), timeout=2)
    assert busy.value.retryable
    assert len(runtimes) == 3
    stopped.set()
    async with asyncio.timeout(2):
        while sessions._live_browsers_locked() > 1:
            await asyncio.sleep(0.001)
    assert [runtime.closed for runtime in runtimes] == [False, True, True]
    assert writes == []
    assert scenario.gate is not None
    scenario.gate.set()
    ready = await sessions.refresh_authentication(ceremony_id, principal())
    assert ready.status is BrowserAuthenticationStatus.READY
