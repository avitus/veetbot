"""Exclusive session and direct-authentication service for hosted profiles."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal, NoReturn, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from agent_core.browser_control_plane.handoff import (
    DeviceSessionHandoff,
    confirmed_url_in_scope,
    device_session_material,
)
from agent_core.browser_control_plane.models import (
    ProfileMaterialIdentity,
    ProfileMaterialMetadata,
)
from agent_core.browser_control_plane.ports import EncryptedProfileStore
from agent_core.browser_control_plane.verification import (
    BrowserSiteVerification,
    BrowserVerificationCatalog,
)
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS,
    MAXIMUM_BROWSER_LEASE_SECONDS,
    BrowserAction,
    BrowserAuthenticationMode,
    BrowserAuthenticationStatus,
    BrowserAuthenticationView,
    BrowserDispatchConstraint,
    BrowserElementFacts,
    BrowserInteractiveEvent,
    BrowserLease,
    BrowserObservation,
    BrowserObservationExpansion,
    BrowserObservationFacts,
    BrowserPageEvidence,
    BrowserProviderError,
    BrowserSnapshot,
    BrowserVerificationStage,
    browser_origin,
    require_service_origin,
)
from agent_core.domain.browser_diagnostics import browser_phase_call
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_upload import BrowserImageFile
from agent_core.domain.errors import ConflictError
from agent_core.ports.browser import expand_browser_observation, extract_browser_observation
from agent_core.ports.browser_upload import upload_browser_image

MAXIMUM_LEASE_SECONDS = MAXIMUM_BROWSER_LEASE_SECONDS
MAXIMUM_LEASE_LIFETIME_SECONDS = MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS
AUTHENTICATION_CEREMONY_SECONDS = 5 * 60
# A device handoff's two verification loads end within this budget (ADR-0128).
DEVICE_VERIFICATION_SECONDS = 30.0
# How long a configured site's signed-in page may load before the account it shows
# decides (ADR-0388). A live feed may keep a request open for good.
ACCOUNT_SETTLE_SECONDS = 3.0
_ACCOUNT_POLL_SECONDS = 0.5
# The signed-out control stops looking for a sign-in form this long before the
# check's limit, which leaves the time to read the session it is checking (ADR-0297).
SIGNED_OUT_CONTROL_RESERVE_SECONDS = 5.0
# A pair passes only if the signed-in page has been watched for this much longer
# than the control's page was, each measured from its own load (ADR-0297).
SIGNED_IN_EXTRA_OBSERVATION_SECONDS = 3.0
# Reading the session being saved still has to fit inside the check's limit.
SIGNED_IN_SECOND_LOOK_RESERVE_SECONDS = 2.0
# Headed browsers alive at once, each budgeted a third of the container (ADR-0145).
MAXIMUM_LIVE_BROWSERS = 3
# Element facts beside one observation are cut to this many serialized bytes.
MAXIMUM_FACTS_BYTES = 64 * 1024
# Finished ceremonies kept for idempotent status reads, oldest dropped first.
MAXIMUM_TERMINAL_CEREMONIES = 1_024
# An outcome no client has read yet is kept this long (ADR-0128 D16).
TERMINAL_CEREMONY_RETENTION_SECONDS = 24 * 60 * 60
# The sweep checks an open remote ceremony in its last seconds of life.
SWEEP_WINDOW_SECONDS = 20
# A browser that has not started in this long is stopped, and the acquisition
# fails as retryable: no caller waits longer (ADR-0387).
BROWSER_START_SECONDS = 60.0
# Releases of acquisitions not in flight, kept for a request still on its way,
# each for its hour: past this many a new release is refused, retryably, so
# none answered is ever displaced by another (ADR-0387).
MAXIMUM_REMEMBERED_RELEASES = 256
# A healthy close waits this long for the lease's in-flight action and the
# browser's storage state; a close that cannot read the state in time closes
# the lease unsealed. A write or a browser shutdown that outlasts it is logged
# as stalled and left to finish: neither is ever cut short (ADR-0387).
LEASE_SEAL_SECONDS = 30.0
# A request waiting for a close, a release or a revocation answers within this,
# before the worker's own thirty-second read gives up. A browser still stopping
# then is answered as retryable: its close runs on, the profile stays reserved
# until the browser has stopped, and a retry waits for the same close.
CLOSE_ANSWER_SECONDS = 25.0
# The acquisition names one instance keeps, for the hour a lease of one can
# live. Forgetting one starts a new instance token, so every name sent under the
# earlier one is judged unknown rather than confirmed (ADR-0387).
SEEN_NAMES_LIMIT = 4096
# How long a close's outcome, an admitted name and its release are kept: the
# two hours a worker may still ask, the lease's hour and the hour after its
# stop, so no record expires while its name is still known (ADR-0387).
OUTCOME_KEPT_SECONDS = 2 * MAXIMUM_LEASE_LIFETIME_SECONDS
# The names one lease answers to: a join admits no browser, so its own bound.
MAXIMUM_NAMES_PER_LEASE = 32
_NO_SESSION_MATERIAL = b'{"format_version":1}'
SurfaceOperation = Literal["frame", "events", "handoff"]
_LOGGER = logging.getLogger(__name__)


class CeremonyCapabilityRejected(Exception):  # noqa: N818 - a refusal, not a fault
    """The ceremony capability is missing, wrong, spent, expired or for another mode."""


class DeviceHandoffInvalid(Exception):  # noqa: N818 - a refusal, not a fault
    """The handoff is well formed but its confirmed page is outside the profile."""


class DeviceSessionRejected(Exception):  # noqa: N818 - a refusal, not a fault
    """Verification decided the handed-off session cannot be sealed (ADR-0128)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class _LeaseScope:
    profile_id: UUID
    tenant_id: str
    principal_id: str
    provider_ref: str
    run_id: UUID
    attempt_number: int
    # The first expiry; with the rest of the scope it derives the lease reference.
    expires_at: datetime


@dataclass(slots=True)
class _LeaseState:
    scope: _LeaseScope
    identity: ProfileMaterialIdentity
    runtime: BrowserSessionRuntime
    acquired_at: datetime
    # The live expiry, which renewal extends.
    expires_at: datetime
    entry_url: str | None = None
    sequence: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    # Keyed digests of the acquisitions holding this lease (ADR-0387).
    acquisitions: set[bytes] = field(default_factory=set)
    # Every name it was ever answered to, released or not: a failed save is
    # reported to each of them.
    names: set[bytes] = field(default_factory=set)
    # This lease's own reference: a later lease of the same run attempt gets
    # another, so a retried close of this one can never close that one.
    lease_ref: str = ""
    # Whether any operation reached the page: a browser no one used has
    # nothing to save, so its close writes nothing (ADR-0387).
    used: bool = False
    # Only a completed page operation permits a live checkpoint (ADR-0393).
    can_checkpoint: bool = False
    checkpoint: asyncio.Task[None] | None = None

    def begin_operation(self) -> None:
        self.used = True
        self.can_checkpoint = False

    def snapshot(self, observation: BrowserObservation) -> BrowserSnapshot:
        result = BrowserSnapshot(
            observation=observation, facts=_bounded_facts(self.runtime.facts(observation.revision))
        )
        self.can_checkpoint = observation.interruption is None
        return result

    def join(self, named: bytes) -> None:
        """Add an acquisition of this lease's attempt to its holders (ADR-0387).

        Every name that joined holds the lease, and it closes when the last
        of them is released.
        """
        self.names.add(named)
        self.acquisitions.add(named)

    def kept_after_release(self, named: bytes) -> bool:
        """Take the name's hold away; whether another name still holds the page (ADR-0387)."""
        if len(self.acquisitions) > 1:
            self.acquisitions.discard(named)
            return True
        return False


@dataclass(slots=True)
class _Start:
    """A browser one acquisition is starting: its reservation, until it publishes or stops."""

    marker: object
    started: asyncio.Event
    revoked: asyncio.Event
    runtime: BrowserSessionRuntime | None = None
    published: bool = False


@dataclass(slots=True)
class _ReleasedName:
    until: datetime
    unsaved: bool = False


class _AcquisitionNames:
    """Every acquisition name one instance answers to, and its bounds (ADR-0387).

    Names are keyed digests. A name is, in order:

    - in flight (`acquiring`) while a request of it runs; one of those may be
      fenced, released while still running, and then publishes no lease;
    - seen (`seen`) once the service admitted it: it may hold a lease or
      start a browser, kept two hours and at most `SEEN_NAMES_LIMIT` of them;
      a new name past that bound is refused, and none is forgotten early;
    - released: an admitted name is kept fenced two hours from its first
      release (`released_seen`), whatever the seen table forgets; any release
      is also remembered for its hour (`remembered`), at most
      `MAXIMUM_REMEMBERED_RELEASES`, for a request of it still on its way.

    The instance token names what this instance has seen: it changes when
    a seen name is forgotten, so a name sent under an earlier token is never
    confirmed. All of it is read and changed under the service lock.
    """

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self.acquiring: set[bytes] = set()
        self.fenced: set[bytes] = set()
        self.remembered: OrderedDict[bytes, datetime] = OrderedDict()
        self.seen: OrderedDict[bytes, datetime] = OrderedDict()
        self.released_seen: OrderedDict[bytes, _ReleasedName] = OrderedDict()
        # The starts named acquisitions are making: a release ends its own.
        self.starts: dict[bytes, tuple[asyncio.Event, asyncio.Event]] = {}
        self._instance = secrets.token_urlsafe(16)
        self._epoch = 0

    @property
    def token(self) -> str:
        return f"{self._instance}.{self._epoch}"

    def forget_expired(self, now: datetime) -> None:
        """Forget seen and released names whose two hours are over."""
        while self.seen:
            _name, until = next(iter(self.seen.items()))
            if until > now:
                break
            self.seen.popitem(last=False)
            # Forgotten by time as by room: what it held is unknown (ADR-0387).
            self._epoch += 1
        while self.released_seen:
            _name, release = next(iter(self.released_seen.items()))
            if release.until > now:
                break
            self.released_seen.popitem(last=False)

    def forget_old_releases(self) -> None:
        """Forget expired releases; they are kept oldest first, so only the front is read."""
        now = self._now()
        while self.remembered:
            _named, until = next(iter(self.remembered.items()))
            if until > now:
                return
            self.remembered.popitem(last=False)

    def admitted(self, named: bytes) -> bool:
        return named in self.seen or named in self.released_seen

    def unconfirmed(self, named: bytes, issued_under: str | None) -> bool:
        """Never seen here, and not sent under this instance's token.

        An earlier instance, or a name this one forgot, may have held a used
        lease by it whose save nothing here can confirm (ADR-0387).
        """
        return not self.admitted(named) and (
            issued_under is None
            or not hmac.compare_digest(issued_under.encode(), self.token.encode())
        )

    def recently_released(self, named: bytes) -> bool:
        self.forget_old_releases()
        return named in self.remembered

    def released(self, named: bytes) -> bool:
        """Released, so it binds no lease: fenced in flight, admitted, or remembered."""
        return named in self.fenced or named in self.released_seen or self.recently_released(named)

    def begin(self, named: bytes, issued_under: str | None) -> None:
        """Admit a request of this name into flight, or refuse it before any effect.

        `issued_under`, sent only on a repeat, is the token the caller heard
        before it first sent the name: a name this instance never saw, first
        sent under another, may have been bound by an earlier instance.
        """
        if issued_under is not None and self.unconfirmed(named, issued_under):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        if self.recently_released(named):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        if named in self.acquiring:
            # Its first request may still publish a lease, so the repeat
            # is no refusal: retried once that request has answered, it
            # joins the lease it published (ADR-0387).
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        self.acquiring.add(named)

    def end(self, named: bytes) -> None:
        """A request of this name has answered: its fence, if any, has done its work."""
        self.acquiring.discard(named)
        self.fenced.discard(named)

    def bound_elsewhere(self, named: bytes, lease: _LeaseState | None) -> bool:
        """Seen, but not among the names of the profile's live lease.

        A name answers to the one lease it was first answered with: a repeat
        after that lease closed never starts or joins another, so no release
        meant for it can close a successor.
        """
        return named in self.seen and (lease is None or named not in lease.names)

    def make_room(self, named: bytes) -> None:
        """Refuse, retryably and before any effect, a new name the table has no room for.

        No name is forgotten before its two hours are over, so a name keeps
        the one lease it was answered with for as long as it may be asked
        about (ADR-0387).
        """
        if named not in self.seen and len(self.seen) >= SEEN_NAMES_LIMIT:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    def see(self, named: bytes) -> None:
        """Keep a name that can now hold a lease, for the two hours it may be asked about.

        That is the hour a lease of it can live and the hour after a stop for
        which a failed save is reported, the window a worker keeps its release
        owed. Only an owned, admitted acquisition is kept, so a refused
        request never changes what another caller's release is told.
        """
        self.seen[named] = self._now() + timedelta(seconds=OUTCOME_KEPT_SECONDS)
        self.seen.move_to_end(named)

    def end_start(self, named: bytes, started: asyncio.Event) -> None:
        if self.starts.get(named, (None,))[0] is started:
            self.starts.pop(named)

    def release(self, named: bytes, *, holds_something: bool) -> None:
        """Record a release, or refuse it, retryably and before any effect.

        A name the service admitted (one it still keeps, one released since,
        or one holding a lease, starting a browser or waiting on a close) is
        never refused for room: it is fenced, and kept two hours from its
        first release, which a repeat never extends. Any other is refused
        only once the remembered releases are full, since each kept one
        still keeps another's request out.
        """
        admitted = self.admitted(named) or holds_something
        if not admitted and not self._can_remember(named):
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        if named in self.acquiring:
            # Never forgotten while it runs, whatever its hour.
            self.fenced.add(named)
        if admitted and named not in self.released_seen:
            self.released_seen[named] = _ReleasedName(
                self._now() + timedelta(seconds=OUTCOME_KEPT_SECONDS)
            )
        if self._can_remember(named) and named not in self.remembered:
            # Kept for its hour: a retry keeps the hour of the first release.
            self.remembered[named] = self._now() + timedelta(seconds=MAXIMUM_LEASE_LIFETIME_SECONDS)

    def _can_remember(self, named: bytes) -> bool:
        self.forget_old_releases()
        return named in self.remembered or len(self.remembered) < MAXIMUM_REMEMBERED_RELEASES


class _VerificationEnded(Exception):  # noqa: N818 - an outcome, not a fault
    """A cancel, a revocation or the check's caller leaving ended it."""


@dataclass(slots=True)
class _Verification:
    """A sign-in's check, owned by the service until both its browsers stop (ADR-0387)."""

    profile_id: UUID
    marker: object
    # Set to end the check at once: a cancel, a revocation or its caller leaving.
    ended: asyncio.Event
    # The verdict, known before the browsers have stopped: a remote check's is
    # the state to seal, while a device check has sealed its own.
    verdict: asyncio.Future[bytes | None]
    task: asyncio.Task[None] | None = None
    runtimes: tuple[BrowserSessionRuntime, ...] = ()
    loads: tuple[asyncio.Task[BrowserPageEvidence], ...] = ()


@dataclass(slots=True)
class _CeremonyState:
    id: UUID
    profile_id: UUID
    tenant_id: str
    principal_id: str
    identity: ProfileMaterialIdentity
    expires_at: datetime
    # A device ceremony has no browser until its handoff is verified (ADR-0128).
    runtime: BrowserSessionRuntime | None
    status: BrowserAuthenticationStatus
    capability_digest: bytes
    mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE
    # A device handoff is being processed: the capability is spent.
    consumed: bool = False
    # The sweep has sampled this remote ceremony near its expiry (ADR-0128 D16).
    swept: bool = False
    # How many status checks and sweeps are deciding this remote ceremony's outcome.
    verifying: int = 0
    # Serializes calls into the headed page: sweep, refresh, frame and events.
    runtime_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class _VerificationLoad:
    """How far one of a handoff's two loads got: all its diagnostic may say (ADR-0128)."""

    name: Literal["with_session", "without_session"]
    stage: BrowserVerificationStage = BrowserVerificationStage.START
    finished: bool = False
    failed: bool = False

    def enter(self, stage: BrowserVerificationStage) -> None:
        # A runtime's value outside the vocabulary fails its load, unrecorded.
        self.stage = BrowserVerificationStage(stage)


@dataclass(frozen=True, slots=True)
class _TerminalCeremonyState:
    id: UUID
    profile_id: UUID
    tenant_id: str
    principal_id: str
    expires_at: datetime
    retained_until: datetime
    status: BrowserAuthenticationStatus


class BrowserSessionRuntime(Protocol):
    def set_interactive_authentication(self) -> None: ...

    async def start(
        self,
        material: bytes,
        allowed_origins: tuple[str, ...],
        *,
        headed: bool,
    ) -> None: ...

    async def navigate(self, url: str) -> BrowserObservation: ...

    async def open_for_sign_in(self, url: str) -> None: ...

    async def page_url(self) -> str: ...

    async def observe(self) -> BrowserObservation: ...

    async def act(self, action: BrowserAction) -> BrowserObservation: ...

    async def act_within_grant(
        self,
        action: BrowserAction,
        constraint: BrowserDispatchConstraint,
        *,
        now: datetime,
    ) -> BrowserObservation: ...

    async def load_page_evidence(
        self,
        url: str,
        *,
        on_stage: Callable[[BrowserVerificationStage], None],
        challenge_deadline: float | None = None,
        settle_seconds: float | None = None,
        empty_session: bool = False,
    ) -> BrowserPageEvidence: ...

    def facts(self, revision: str) -> BrowserObservationFacts | None: ...

    async def look_again_by(
        self, url: str, *, observed_seconds: float, deadline: float
    ) -> BrowserPageEvidence: ...

    async def storage_state(self) -> bytes: ...

    async def authentication_status(self) -> BrowserAuthenticationStatus: ...

    async def interactive_frame(self) -> bytes: ...

    async def interactive_event(self, event: BrowserInteractiveEvent) -> None: ...

    async def close(self) -> None: ...


class HostedProfileSessionService:
    def __init__(
        self,
        store: EncryptedProfileStore,
        *,
        runtime_factory: Callable[[str], BrowserSessionRuntime],
        now: Callable[[], datetime],
        process_secret: bytes,
        ceremony_base_url: str,
        device_sign_in_enabled: bool = True,
        verification_seconds: float = DEVICE_VERIFICATION_SECONDS,
        verification: BrowserVerificationCatalog | None = None,
        sweep_sample_seconds: float = 2.5,
    ) -> None:
        normalized_ceremony_origin = require_service_origin(
            ceremony_base_url,
            message="authentication ceremony requires one HTTPS origin",
        )
        if len(process_secret) < 32:
            raise ValueError("profile session process secret is too short")
        self._store = store
        self._runtime_factory = runtime_factory
        self._now = now
        self._process_secret = bytes(process_secret)
        self._ceremony_base_url = normalized_ceremony_origin
        self._device_sign_in_enabled = device_sign_in_enabled
        self._verification_seconds = verification_seconds
        self._verification = verification or BrowserVerificationCatalog()
        self._sweep_sample_seconds = sweep_sample_seconds
        self._leases: dict[bytes, _LeaseState] = {}
        self._ceremonies: dict[UUID, _CeremonyState] = {}
        self._terminal_ceremonies: dict[UUID, _TerminalCeremonyState] = {}
        self._lock = asyncio.Lock()
        self._verification_browsers = 0
        self._pending_acquisitions: dict[UUID, object] = {}
        # Every acquisition name this instance answers to (ADR-0387).
        self._names = _AcquisitionNames(now)
        # Closes in progress, by lease key, owned by the service rather than by
        # the request that began them, so no cancellation can cut one short.
        self._closing: dict[bytes, tuple[_LeaseState, asyncio.Task[bool], object]] = {}
        # Acquisitions still starting a browser, by profile, each set once its
        # browser is published or has stopped: revocation waits for them.
        self._starting: dict[UUID, dict[asyncio.Event, asyncio.Event]] = {}
        # The service-owned ends of those starts, kept until each has finished.
        self._ending_starts: set[asyncio.Task[None]] = set()
        # Sign-in browsers still stopping, by ceremony, with their profile.
        self._ceremony_stops: dict[UUID, tuple[UUID, asyncio.Task[None], object]] = {}
        # Sign-ins being checked, device or remote, by ceremony, until the
        # check's browsers stop.
        self._verifications: dict[UUID, _Verification] = {}
        # Closes whose save failed, for the close and a retry of it to report:
        # the browser has stopped, but its state was not kept (ADR-0387).
        self._unsaved: OrderedDict[bytes, tuple[datetime, frozenset[bytes]]] = OrderedDict()
        # Closes whose save was kept, for the same hour: only these confirm a
        # save to a retry. A close this process has no record of, as after a
        # restart, confirms none (ADR-0387).
        self._saved: OrderedDict[bytes, datetime] = OrderedDict()

    @property
    def serving_instance(self) -> str:
        """This instance's token, which every authenticated answer carries.

        It changes when the instance forgets a name, so only a name sent under
        the current token and never seen is known to have held nothing (ADR-0387).
        """
        return self._names.token

    @browser_phase_call("acquisition", "hosted")
    async def acquire(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        acquisition_id: str,
        issued_under: str | None = None,
    ) -> BrowserLease:
        """Verify and publish an owned run-attempt lease within its remaining lifetime.

        `acquisition_id` names this request: the lease it is answered with, or
        joins, is closed once every name holding it is released (ADR-0387).
        `issued_under`, sent only on a repeat, is the instance token the caller
        last heard before it first sent the name: a name this instance never
        saw, first sent under another, may have been bound by an earlier
        instance, so it binds no lease here.
        """
        named = self._acquisition_digest(acquisition_id)
        async with self._lock:
            self._forget_expired_locked()
            self._names.begin(named, issued_under)
        try:
            return await self._acquire_once(
                profile_id,
                principal,
                provider_ref,
                run_id=run_id,
                attempt_number=attempt_number,
                deadline_at=deadline_at,
                named=named,
            )
        finally:
            self._names.end(named)

    async def _acquire_once(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        named: bytes,
    ) -> BrowserLease:
        if attempt_number < 1:
            raise ConflictError("profile lease attempt is invalid")
        now = self._now()
        expires_at = min(deadline_at, now + timedelta(seconds=MAXIMUM_LEASE_SECONDS))
        if expires_at <= now:
            raise ConflictError("profile lease deadline has elapsed")
        metadata = await self._owned_metadata(profile_id, principal, provider_ref)
        if metadata.revoked:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        scope = _LeaseScope(
            profile_id=profile_id,
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            provider_ref=provider_ref,
            run_id=run_id,
            attempt_number=attempt_number,
            expires_at=expires_at,
        )
        lease_ref = self._lease_ref(scope, instance=secrets.token_hex(16))
        await self._expire()
        if self._ends_a_lease(profile_id):
            # It expired while other browsers were stopping. The second scan
            # closes it and waits for it, so this request may start its own.
            await self._expire()
        async with self._lock:
            joined = self._join_locked(scope, named)
            if joined is not None:
                return joined
            start = self._reserve_start_locked(profile_id, named)
        try:
            # Revocation ends a start at once: the browser has loaded the
            # session, and revocation answers only once it has stopped.
            definition = await self._unless_revoked(
                start.revoked, self._bring_up(start, metadata, principal.tenant_id, expires_at)
            )
            async with self._lock:
                await self._publish_locked(
                    start, scope, metadata, principal, lease_ref, now, named, definition
                )
        finally:
            # The service owns the end of a start, as it owns a close: a
            # cancelled caller cannot cut the browser's shutdown short, nor
            # leave a revocation waiting on a start no task will finish.
            ending = asyncio.create_task(self._end_start(profile_id, start, named=named))
            self._ending_starts.add(ending)
            ending.add_done_callback(self._ending_starts.discard)
            # The answer never waits past its bound on a stalled shutdown: the
            # profile and capacity stay reserved until the browser stops.
            if not await self._stopped_within((ending,)):
                _LOGGER.warning("browser_close_unfinished", extra={"phase": "start"})
        return BrowserLease(lease_ref=lease_ref, expires_at=expires_at)

    def _ends_a_lease(self, profile_id: UUID) -> bool:
        lease = self._lease_for_profile(profile_id)
        return lease is not None and lease.expires_at <= self._now()

    def _join_locked(self, scope: _LeaseScope, named: bytes) -> BrowserLease | None:
        """Refuse a released or rebound name; join the attempt's live lease, if any.

        A repeat for the same run attempt, whose earlier answer may have been
        lost, is that attempt's lease whatever horizon it asks for. A name
        answers only to the lease it was first answered with (ADR-0387).
        """
        if self._released_by_name_locked(named):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        existing = self._lease_for_profile(scope.profile_id)
        if self._names.bound_elsewhere(named, existing):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        if existing is None:
            return None
        if replace(existing.scope, expires_at=scope.expires_at) != scope:
            raise ConflictError("browser profile already has an active lease")
        if named not in existing.names and len(existing.names) >= MAXIMUM_NAMES_PER_LEASE:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        if existing.expires_at <= self._now():
            # It expired since the scan. Its close keeps the profile reserved,
            # so a retry gets a new one.
            self._close_locked(self._lookup_digest(existing.lease_ref), existing, seal=False)
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        self._forget_expired_locked()
        self._names.make_room(named)
        self._names.see(named)
        existing.join(named)
        return BrowserLease(
            lease_ref=existing.lease_ref,
            expires_at=existing.expires_at,
            sequence=existing.sequence,
        )

    def _reserve_start_locked(self, profile_id: UUID, named: bytes) -> _Start:
        """Reserve the profile and a browser for a new lease, or refuse before any effect."""
        if self._active_ceremony_for_profile(profile_id) is not None:
            raise ConflictError("browser profile has an active authentication ceremony")
        pending = self._pending_acquisitions.get(profile_id)
        if any(check.marker is pending for check in self._verifications.values()):
            # Its sign-in is decided and may be ready; only its browsers remain.
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        if pending is not None:
            raise ConflictError("browser profile already has a pending lease")
        self._forget_expired_locked()
        self._names.make_room(named)
        self._admit_browsers_locked(1)
        start = _Start(marker=object(), started=asyncio.Event(), revoked=asyncio.Event())
        self._names.see(named)
        # Its release ends the start, as revocation does.
        self._names.starts[named] = (start.started, start.revoked)
        self._pending_acquisitions[profile_id] = start.marker
        self._verification_browsers += 1
        self._starting.setdefault(profile_id, {})[start.started] = start.revoked
        return start

    async def _bring_up(
        self,
        start: _Start,
        metadata: ProfileMaterialMetadata,
        tenant_id: str,
        expires_at: datetime,
    ) -> BrowserSiteVerification | None:
        """Start the browser with the profile's session and check the site still knows it."""
        material = await self._store.load(metadata.identity())
        runtime = start.runtime = self._runtime_factory(tenant_id)
        try:
            async with asyncio.timeout(BROWSER_START_SECONDS):
                await runtime.start(material, metadata.allowed_origins, headed=True)
        except TimeoutError:
            _LOGGER.warning("browser_start_timed_out")
            raise BrowserProviderError(
                "tool.browser.provider_unavailable", retryable=True
            ) from None
        definition = next(
            (site for site in self._verification.sites if site.profile_id == metadata.profile_id),
            None,
        )
        if definition is None:
            return None
        if definition.origin not in metadata.allowed_origins:
            raise BrowserProviderError("tool.browser.authentication_required", retryable=False)
        load = _VerificationLoad("with_session")
        began = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(
                min(
                    self._verification_seconds,
                    max(0.0, (expires_at - self._now()).total_seconds()),
                )
            ):
                evidence = await runtime.load_page_evidence(
                    definition.origin + definition.protected_path,
                    on_stage=load.enter,
                    settle_seconds=ACCOUNT_SETTLE_SECONDS,
                )
                # Until the account shows, a busy page is still settling.
                load.enter(
                    BrowserVerificationStage.CAPTURE
                    if evidence.settled
                    else BrowserVerificationStage.SETTLE
                )
                if (
                    not evidence.on_allowed_origin
                    or evidence.challenge_visible
                    or evidence.security_challenge_seen
                    or not await self._confirms_loaded_site(definition, runtime, evidence)
                ):
                    raise BrowserProviderError(
                        "tool.browser.authentication_required", retryable=False
                    )
        except (TimeoutError, asyncio.CancelledError):
            # Its budget or its caller ended the check: a stage name and
            # a number are the whole record, as for a device (ADR-0387).
            _LOGGER.warning(
                "lease verification did not finish (%s) after %.1f s",
                load.stage.value,
                asyncio.get_running_loop().time() - began,
            )
            raise
        return definition

    async def _publish_locked(
        self,
        start: _Start,
        scope: _LeaseScope,
        metadata: ProfileMaterialMetadata,
        principal: Principal,
        lease_ref: str,
        acquired_at: datetime,
        named: bytes,
        definition: BrowserSiteVerification | None,
    ) -> None:
        """Publish the started browser as the lease, unless anything ended it meanwhile."""
        profile_id = scope.profile_id
        identity = metadata.identity()
        runtime = start.runtime
        assert runtime is not None
        current = await self._owned_metadata(profile_id, principal, scope.provider_ref)
        if (
            current.revoked
            or current.identity() != identity
            or self._pending_acquisitions.get(profile_id) is not start.marker
            or scope.expires_at <= self._now()
            or self._released_by_name_locked(named)
        ):
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        state = _LeaseState(
            scope=scope,
            identity=identity,
            runtime=runtime,
            acquired_at=acquired_at,
            expires_at=scope.expires_at,
            lease_ref=lease_ref,
            entry_url=(
                definition.origin + definition.protected_path if definition is not None else None
            ),
        )
        state.join(named)
        self._leases[self._lookup_digest(lease_ref)] = state
        start.published = True
        self._verification_browsers -= 1
        self._pending_acquisitions.pop(profile_id)

    async def _end_start(self, profile_id: UUID, start: _Start, *, named: bytes) -> None:
        """Stop a browser that published no lease, then let revocation pass.

        A shutdown that raises is logged and counted as stopped, as a lease's
        close is: the runtime tears down each of its parts on its own, so no
        later owner could stop more of it (ADR-0387).
        """

        try:
            if start.runtime is not None and not start.published:
                try:
                    await self._watched(start.runtime.close(), "shutdown")
                except Exception as exc:
                    _LOGGER.warning(
                        "browser_start_close_failed", extra={"error_class": type(exc).__name__}
                    )
        finally:
            try:
                async with self._lock:
                    if not start.published:
                        # Capacity remains reserved until the browser has stopped.
                        self._verification_browsers -= 1
                        if self._pending_acquisitions.get(profile_id) is start.marker:
                            self._pending_acquisitions.pop(profile_id)
                    waiting = self._starting.get(profile_id, {})
                    waiting.pop(start.started, None)
                    self._names.end_start(named, start.started)
                    if not waiting:
                        self._starting.pop(profile_id, None)
            finally:
                start.started.set()

    async def navigate(self, lease_ref: str, url: str) -> BrowserObservation:
        return (await self.navigate_snapshot(lease_ref, url)).observation

    async def observe(self, lease_ref: str) -> BrowserObservation:
        return (await self.observe_snapshot(lease_ref)).observation

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserObservation:
        snapshot = await self.act_snapshot(
            lease_ref, action, sequence=sequence, constraint=constraint
        )
        return snapshot.observation

    async def navigate_snapshot(self, lease_ref: str, url: str) -> BrowserSnapshot:
        """Navigate, returning the observation and its element facts (ADR-0129)."""
        state = await self._require_lease(lease_ref)
        if browser_origin(url) not in state.identity.allowed_origins:
            raise BrowserProviderError("tool.browser.url_disallowed", retryable=False)
        async with state.lock:
            if state.closed:
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            target = url
            requested = urlsplit(url)
            if (
                state.entry_url is not None
                and browser_origin(url) == browser_origin(state.entry_url)
                and requested.path in {"", "/"}
                and not requested.query
                and not requested.fragment
            ):
                target = state.entry_url
            state.begin_operation()
            return state.snapshot(await state.runtime.navigate(target))

    async def observe_snapshot(
        self,
        lease_ref: str,
        expansion: BrowserObservationExpansion | None = None,
        extraction: BrowserExtractionRequest | None = None,
    ) -> BrowserSnapshot:
        state = await self._require_lease(lease_ref)
        async with state.lock:
            if state.closed:
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            if extraction is not None and expansion is not None:
                raise BrowserProviderError("tool.browser.action_not_allowed", retryable=False)
            state.begin_operation()
            observation = (
                await extract_browser_observation(state.runtime, extraction)
                if extraction is not None
                else (
                    await state.runtime.observe()
                    if expansion is None
                    else await expand_browser_observation(state.runtime, expansion)
                )
            )
            return state.snapshot(observation)

    async def act_snapshot(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
        image: BrowserImageFile | None = None,
    ) -> BrowserSnapshot:
        """Act once on the lease; a grant's constraint can only refuse (ADR-0129).

        Inside the lease lock and after the sequence check, a constraint that
        has expired or names an origin outside the lease is refused, and the
        runtime rechecks the live page under it. Every refusal leaves the
        sequence where it was.
        """
        state = await self._require_lease(lease_ref)
        async with state.lock:
            if state.closed:
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            if sequence != state.sequence + 1:
                raise ConflictError("browser lease action sequence is invalid")
            now = self._now()
            if constraint is not None and (
                now >= constraint.not_after
                or not set(constraint.origins) <= set(state.identity.allowed_origins)
            ):
                raise BrowserProviderError("tool.browser.grant_not_applicable", retryable=False)
            if image is not None and constraint is not None:
                raise BrowserProviderError("tool.browser.grant_not_applicable", retryable=False)
            # A dispatch has begun: whatever it does next, the page may change.
            state.begin_operation()
            try:
                if image is not None:
                    observation = await upload_browser_image(state.runtime, action, image)
                elif constraint is None:
                    observation = await state.runtime.act(action)
                else:
                    observation = await state.runtime.act_within_grant(action, constraint, now=now)
            except BrowserProviderError:
                raise
            except Exception as exc:
                raise BrowserProviderError(
                    "tool.browser.outcome_unknown",
                    retryable=False,
                ) from exc
            state.sequence = sequence
            return state.snapshot(observation)

    async def renew(self, lease_ref: str, *, deadline_at: datetime) -> BrowserLease:
        """Extend a live lease by at most fifteen minutes, never past an hour.

        An expired or revoked lease is closed, unsealed, and refused.
        """

        state = await self._require_lease(lease_ref)
        async with self._lock:
            if state.closed:
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            now = self._now()
            # Validation released the service lock. Expiry while waiting to
            # reacquire it must fence this lease before any extension or save.
            if state.expires_at <= now:
                self._close_locked(self._lookup_digest(lease_ref), state, seal=False)
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            extended = min(
                deadline_at,
                now + timedelta(seconds=MAXIMUM_LEASE_SECONDS),
                state.acquired_at + timedelta(seconds=MAXIMUM_LEASE_LIFETIME_SECONDS),
            )
            if extended > state.expires_at:
                state.expires_at = extended
                if (
                    state.can_checkpoint
                    and not state.lock.locked()
                    and (state.checkpoint is None or state.checkpoint.done())
                ):
                    state.checkpoint = asyncio.create_task(self._checkpoint(state))
            lease = BrowserLease(
                lease_ref=lease_ref,
                expires_at=state.expires_at,
                sequence=state.sequence,
            )
        # A slow save must not stall upkeep of other profiles. The service owns
        # the task even if the renewal request goes away during a disk write.
        if state.checkpoint is not None:
            await asyncio.wait({state.checkpoint}, timeout=2)
        return lease

    async def _checkpoint(self, state: _LeaseState) -> None:
        """Keep a refreshed session while the lease is healthy, before a long wait."""
        # A page operation may have started since renewal scheduled this task.
        # Never queue a checkpoint behind it, since close joins the checkpoint.
        if state.lock.locked():
            return
        try:
            async with state.lock:
                if state.closed or not state.can_checkpoint or state.expires_at <= self._now():
                    return
                async with asyncio.timeout(LEASE_SEAL_SECONDS):
                    material = await state.runtime.storage_state()
                # Close and revoke can fence the lease during capture. A write
                # already admitted must finish before close can save newer state.
                if not state.closed and state.expires_at > self._now():
                    await self._watched(self._store.write(state.identity, material), "checkpoint")
        except Exception as exc:
            _LOGGER.warning(
                "browser_lease_checkpoint_failed", extra={"error_class": type(exc).__name__}
            )

    async def close(self, lease_ref: str) -> None:
        """Close a lease, sealing a healthy one; returns once the close has finished.

        The close runs as the service's own task: a request cancelled while it
        runs leaves it running, and a retried close waits for the same one. A
        failed save is reported to the closes that waited for it and to every
        retry for two hours, as is a close this instance has no record of
        (ADR-0387).
        """
        answer_by = self._answer_deadline()
        async with self._locked_by(answer_by):
            key, state = self._find_lease(lease_ref)
            if key is None:
                key = self._lookup_digest(lease_ref)
            closing = self._close_locked(key, state)
        saved = True
        if closing is not None:
            await self._answer_once_stopped((closing,), answer_by)
            saved = closing.result()
        async with self._locked_by(answer_by):
            self._forget_expired_locked()
            # Only a kept save on record confirms one.
            unsaved = not saved or key not in self._saved
        if unsaved:
            raise BrowserProviderError("tool.browser.profile_not_saved", retryable=False)

    def _forget_expired_locked(self) -> None:
        """Forget close outcomes and names whose two hours are over."""
        now = self._now()
        while self._saved:
            _key, until = next(iter(self._saved.items()))
            if until > now:
                break
            self._saved.popitem(last=False)
        self._names.forget_expired(now)
        while self._unsaved:
            _key, (until, names) = next(iter(self._unsaved.items()))
            if until > now:
                return
            # A late release can outlive the close. Keep its failed outcome on
            # the existing fence without renewing either retention window.
            for name in names:
                if (release := self._names.released_seen.get(name)) is not None:
                    release.unsaved = True
            self._unsaved.popitem(last=False)

    def _close_locked(
        self, key: bytes, state: _LeaseState | None, *, seal: bool = True
    ) -> asyncio.Task[bool] | None:
        """Begin the lease's close, or find the one running; under the service lock.

        Every teardown is one of these closes, so a browser counts against
        capacity, and a release waits for it, until it has stopped. Only a
        close asked for, of a lease still live that some operation used,
        writes the profile.
        """

        entry = self._closing.get(key)
        if entry is not None:
            return entry[1]
        if state is None:
            return None
        self._leases.pop(key)
        # From here every operation not yet running on the page is refused;
        # one already running finishes before the browser stops.
        state.closed = True
        sealing = object()
        expired = state.expires_at <= self._now()
        # Until the browser has stopped the profile stays reserved, so no lease
        # or sign-in admitted meanwhile meets this one's write.
        self._pending_acquisitions.setdefault(state.scope.profile_id, sealing)
        closing = asyncio.create_task(
            self._close_owned(key, state, sealing, seal=seal and not expired)
        )
        self._closing[key] = (state, closing, sealing)
        return closing

    async def _close_owned(
        self, key: bytes, state: _LeaseState, sealing: object, *, seal: bool
    ) -> bool:
        """Seal if asked and the lease was used, stop the browser; whether its state was kept.

        A failed save is reported to every close waiting now and, from the
        moment the browser has stopped, to a retry for an hour (ADR-0387).
        """
        profile_id = state.scope.profile_id
        saved = True
        try:
            try:
                if seal:
                    saved = await self._seal(state)
            except Exception as exc:
                # A store that refuses the write, as for a profile revoked
                # meanwhile, still leaves a browser to stop; the close reports it.
                saved = False
                _LOGGER.warning(
                    "browser_lease_seal_failed", extra={"error_class": type(exc).__name__}
                )
            finally:
                # An expired lease closes without sealing, whoever asks and when.
                # An operation already admitted finishes first: what it did on
                # the site is answered, never cut off. Any later one is refused.
                state.closed = True
                async with state.lock:
                    try:
                        await self._watched(state.runtime.close(), "shutdown")
                    except Exception as exc:
                        _LOGGER.warning(
                            "browser_lease_close_failed",
                            extra={"error_class": type(exc).__name__},
                        )
        finally:
            async with self._lock:
                self._closing.pop(key, None)
                self._end_seal(profile_id, sealing)
                if saved and (seal or not state.used):
                    # Only a kept save, or a lease nothing used, confirms one: a
                    # used browser stopped unsaved by expiry or revocation is an
                    # intentional stop, never a save (ADR-0387).
                    self._saved[key] = self._now() + timedelta(seconds=OUTCOME_KEPT_SECONDS)
                    self._forget_expired_locked()
                else:
                    self._unsaved[key] = (
                        self._now() + timedelta(seconds=OUTCOME_KEPT_SECONDS),
                        frozenset(state.names),
                    )
                    # Kept for its whole two hours, with no count bound: a retry must
                    # never hear success for a save that failed. Each entry is
                    # one lease's digest and names, and every lease took a
                    # browser start, so an hour's failures stay small.
                    self._forget_expired_locked()
        return saved

    async def _seal(self, state: _LeaseState) -> bool:
        """Write a used browser's storage state into the profile; whether it was kept.

        Whether the lease was used is read under its own lock, which every
        operation holds while it reaches the page, so none can slip in between.
        """

        # Closing has fenced new renewals. Let an admitted write finish under
        # the lease lock before starting the page and capture budget. The
        # caller's answer deadline still applies while this service task runs.
        if state.checkpoint is not None:
            await asyncio.wait({state.checkpoint})
        try:
            async with asyncio.timeout(LEASE_SEAL_SECONDS), state.lock:
                state.closed = True
                if not state.used:
                    # No operation reached the page: there is nothing to save.
                    return True
                material = await state.runtime.storage_state()
        except TimeoutError:
            state.closed = True
            _LOGGER.warning("browser_lease_seal_timed_out", extra={"phase": "state"})
            return False
        # The write holds the store's own lock in a thread no cancellation stops,
        # so it is left to finish rather than abandoned (ADR-0387).
        await self._watched(self._store.write(state.identity, material), "write")
        return True

    @staticmethod
    async def _watched(operation: Awaitable[object], phase: str) -> None:
        """Await an operation that must not be cancelled; log it if it stalls."""

        task = asyncio.ensure_future(operation)
        done, _ = await asyncio.wait({task}, timeout=LEASE_SEAL_SECONDS)
        if not done:
            _LOGGER.warning("browser_lease_close_stalled", extra={"phase": phase})
        await task

    def _end_seal(self, profile_id: UUID, sealing: object) -> None:
        """Free the profile a close held, once its browser has stopped."""

        if self._pending_acquisitions.get(profile_id) is sealing:
            self._pending_acquisitions.pop(profile_id)

    async def release_acquisition(
        self,
        acquisition_id: str,
        *,
        issued_under: str | None = None,
    ) -> None:
        """Close the lease one named acquisition holds, and answer once it is closed.

        The name is a value only the acquiring caller made, so it is its
        authority, as a lease reference is (ADR-0387). The caller never read
        the answer, so it may hold no reference to a lease the service
        published. Only the lease that name holds is closed, and only once no
        other name that joined it still holds it. A close already running for
        it is waited for, so a retried release never answers early. A request
        of that name in flight publishes no lease. An unknown name sent under
        this instance's token is answered as released: there is nothing it
        could hold. One sent under another, or none, may have held a lease an
        earlier instance saw, so its save is reported as unconfirmed.
        """
        named = self._acquisition_digest(acquisition_id)
        answer_by = self._answer_deadline()
        async with self._locked_by(answer_by):
            # Found and closed under one hold of the lock, so no acquisition can
            # join the lease between the two.
            start = self._names.starts.get(named)
            held = self._lease_held_by(named)
            closing = self._close_answered_to(named)
            self._forget_expired_locked()
            self._names.release(
                named,
                holds_something=held is not None or start is not None or closing is not None,
            )
            if start is not None:
                # A browser this name is still starting has loaded the session:
                # the release ends that start and answers once it has stopped.
                start[1].set()
            if held is not None:
                key, state = held
                if state.kept_after_release(named):
                    held = None
                else:
                    # Saved only if some operation used it: an earlier holder
                    # of a lease this name joined may have (ADR-0387).
                    closing = self._close_locked(key, state)
        if start is not None:
            await self._answer_once_set(start[0], answer_by)
        saved = True
        if closing is not None:
            await self._answer_once_stopped((closing,), answer_by)
            saved = closing.result()
        async with self._locked_by(answer_by):
            self._forget_expired_locked()
            unsaved = (
                not saved
                or self._reported_unsaved_locked(named)
                or (
                    held is None
                    and closing is None
                    and start is None
                    and self._names.unconfirmed(named, issued_under)
                )
            )
        if unsaved:
            raise BrowserProviderError("tool.browser.profile_not_saved", retryable=False)

    def _lease_held_by(self, named: bytes) -> tuple[bytes, _LeaseState] | None:
        return next(
            ((key, state) for key, state in self._leases.items() if named in state.acquisitions),
            None,
        )

    def _close_answered_to(self, named: bytes) -> asyncio.Task[bool] | None:
        """A close running on a lease this name was answered with, which its release awaits.

        Any name the closing lease was answered to waits for its outcome;
        only a holder may begin a close (ADR-0387).
        """
        return next(
            (task for state, task, _sealing in self._closing.values() if named in state.names),
            None,
        )

    def _reported_unsaved_locked(self, named: bytes) -> bool:
        """A lease this name was answered with closed without its save."""
        release = self._names.released_seen.get(named)
        if release is not None and release.unsaved:
            return True
        return any(named in names for _until, names in self._unsaved.values())

    async def _answer_once_set(self, event: asyncio.Event, answer_by: float) -> None:
        waiter = asyncio.ensure_future(event.wait())
        try:
            await self._answer_once_stopped((waiter,), answer_by)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    def _acquisition_digest(self, acquisition_id: str) -> bytes:
        if not 32 <= len(acquisition_id) <= 128:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        return self._lookup_digest("acquisition:" + acquisition_id)

    def _released_by_name_locked(self, named: bytes) -> bool:
        self._forget_expired_locked()
        return self._names.released(named)

    async def invalidate_profile(self, profile_id: UUID) -> None:
        closes: list[asyncio.Future[Any]] = []
        answer_by = self._answer_deadline()
        async with self._locked_by(answer_by):
            closing_markers = {sealing for _state, _task, sealing in self._closing.values()}
            # A browser still starting has loaded the session; with its marker
            # gone it can publish no lease, and this waits until it has stopped.
            starting = tuple(self._starting.get(profile_id, {}))
            for revoked in self._starting.get(profile_id, {}).values():
                revoked.set()
            # A close already running for this profile still holds its signed-in
            # browser: revocation and deletion answer only once it has stopped.
            closes.extend(
                task
                for closing_state, task, _sealing in self._closing.values()
                if closing_state.scope.profile_id == profile_id
            )
            # So is a sign-in browser still stopping, which a retry waits for again.
            closes.extend(
                task
                for stopping_profile, task, _reserving in self._ceremony_stops.values()
                if stopping_profile == profile_id
            )
            closing_markers.update(
                reserving for _profile, _task, reserving in self._ceremony_stops.values()
            )
            # A sign-in's check holds two browsers, one of them signed in.
            for verification in self._verifications.values():
                if verification.profile_id == profile_id:
                    closing_markers.add(verification.marker)
                    verification.ended.set()
                    if verification.task is not None:
                        closes.append(verification.task)
            if self._pending_acquisitions.get(profile_id) not in closing_markers:
                # A running close keeps its reservation until its browser stops.
                self._pending_acquisitions.pop(profile_id, None)
            for key, lease_state in tuple(self._leases.items()):
                if lease_state.scope.profile_id == profile_id:
                    closing = self._close_locked(key, lease_state, seal=False)
                    if closing is not None:
                        closes.append(closing)
            for _ceremony_id, ceremony_state in tuple(self._ceremonies.items()):
                if (
                    ceremony_state.profile_id == profile_id
                    and ceremony_state.status not in _TERMINAL_AUTH_STATUSES
                ):
                    ceremony_state.status = BrowserAuthenticationStatus.CANCELLED
                    stopping = self._stop_ceremony_locked(ceremony_state)
                    if stopping is not None:
                        closes.append(stopping)
                    await self._finish_ceremony_locked(ceremony_state)
        # The waits for starting browsers are this request's own: they end
        # with it, while the service-owned closes run on for a retry.
        waiters = tuple(asyncio.ensure_future(started.wait()) for started in starting)
        try:
            await self._answer_once_stopped((*closes, *waiters), answer_by)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    @staticmethod
    async def _unless_revoked(
        revoked: asyncio.Event, bringing_up: Awaitable[BrowserSiteVerification | None]
    ) -> BrowserSiteVerification | None:
        """Bring a browser up, or stop at once, as unavailable, if revoked meanwhile."""

        task = asyncio.ensure_future(bringing_up)
        signalled = asyncio.ensure_future(revoked.wait())
        try:
            await asyncio.wait({task, signalled}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # The caller ended it: the start unwinds before its browser is stopped.
            task.cancel()
            await asyncio.wait({task})
            raise
        finally:
            signalled.cancel()
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        return task.result()

    @staticmethod
    def _answer_deadline() -> float:
        """When a request waiting for browsers to stop must answer (loop time)."""

        return asyncio.get_running_loop().time() + CLOSE_ANSWER_SECONDS

    @asynccontextmanager
    async def _locked_by(self, deadline: float) -> AsyncIterator[None]:
        """Hold the service lock, waiting for it no later than the answer is due.

        Giving up the wait takes nothing from the holder: a sign-in or a close
        already running carries on, and the request is answered as retryable.
        """

        try:
            async with asyncio.timeout_at(deadline):
                await self._lock.acquire()
        except TimeoutError:
            _LOGGER.warning("browser_close_unfinished", extra={"phase": "lock"})
            raise BrowserProviderError(
                "tool.browser.provider_unavailable", retryable=True
            ) from None
        try:
            yield
        finally:
            self._lock.release()

    def _stop_ceremony_locked(self, state: _CeremonyState) -> asyncio.Task[None] | None:
        """Begin stopping a sign-in's browser as the service's own task; under the lock.

        Like a lease's close, it is never awaited under the lock nor cut short:
        the browser counts against capacity and its profile stays reserved
        until it has stopped, and a revocation waits for it (ADR-0387).
        """

        verification = self._verifications.get(state.id)
        if verification is not None:
            # Its own two browsers stop at once, under their own reservation.
            verification.ended.set()
        runtime = state.runtime
        if runtime is None:
            return None
        state.runtime = None
        return self._stop_sign_in_browser_locked(state.id, state.profile_id, runtime)

    def _stop_sign_in_browser_locked(
        self, ceremony_id: UUID, profile_id: UUID, runtime: BrowserSessionRuntime
    ) -> asyncio.Task[None]:
        """Stop one sign-in browser as the service's own task; under the lock."""

        reserving = object()
        self._pending_acquisitions.setdefault(profile_id, reserving)
        stopping = asyncio.create_task(
            self._stop_ceremony(ceremony_id, profile_id, runtime, reserving)
        )
        self._ceremony_stops[ceremony_id] = (profile_id, stopping, reserving)
        return stopping

    async def _stop_ceremony(
        self,
        ceremony_id: UUID,
        profile_id: UUID,
        runtime: BrowserSessionRuntime,
        reserving: object,
    ) -> None:
        try:
            await self._watched(runtime.close(), "shutdown")
        except Exception as exc:
            _LOGGER.warning(
                "browser_ceremony_close_failed", extra={"error_class": type(exc).__name__}
            )
        finally:
            async with self._lock:
                self._ceremony_stops.pop(ceremony_id, None)
                self._end_seal(profile_id, reserving)
                check = self._verifications.get(ceremony_id)
                if check is not None:
                    self._pending_acquisitions.setdefault(profile_id, check.marker)

    @staticmethod
    async def _stopped_within(
        waits: tuple[asyncio.Future[Any], ...], deadline: float | None = None
    ) -> bool:
        """Wait, never cancelling them, for browsers to stop; whether all did in time."""

        if not waits:
            return True
        timeout = (
            CLOSE_ANSWER_SECONDS
            if deadline is None
            else max(0.0, deadline - asyncio.get_running_loop().time())
        )
        _done, pending = await asyncio.wait(waits, timeout=timeout)
        return not pending

    async def _answer_once_stopped(
        self, waits: tuple[asyncio.Future[Any], ...], deadline: float
    ) -> None:
        """Answer once these browsers have stopped, or as retryable when one has not."""

        if not await self._stopped_within(waits, deadline):
            _LOGGER.warning("browser_close_unfinished")
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    async def begin_authentication(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        login_url: str,
        mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE,
    ) -> BrowserAuthenticationView:
        """Start one scoped login ceremony and preserve safe navigation failures.

        A remote ceremony opens the service's headed browser at ``login_url``. A
        device ceremony starts no browser: its capability authorizes one handoff
        of a session the owner's own client signed in (ADR-0128).
        """
        device = mode is BrowserAuthenticationMode.DEVICE
        if device and not self._device_sign_in_enabled:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=False)
        metadata = await self._owned_metadata(profile_id, principal, provider_ref)
        if metadata.revoked:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        if browser_origin(login_url) not in metadata.allowed_origins:
            raise BrowserProviderError("tool.browser.url_disallowed", retryable=False)
        await self._expire()
        async with self._lock:
            if (
                self._lease_for_profile(profile_id) is not None
                or profile_id in self._pending_acquisitions
            ):
                raise ConflictError("browser profile already has an active or pending lease")
            if self._active_ceremony_for_profile(profile_id) is not None:
                raise ConflictError("browser profile already has an authentication ceremony")
            capability = _ceremony_capability()
            ceremony_id = UUID(bytes=self._mac(b"ceremony-id:" + capability.encode())[:16])
            expires_at = self._now() + timedelta(seconds=AUTHENTICATION_CEREMONY_SECONDS)
            identity = metadata.identity()
            if device:
                self._ceremonies[ceremony_id] = _CeremonyState(
                    id=ceremony_id,
                    profile_id=profile_id,
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    identity=identity,
                    expires_at=expires_at,
                    runtime=None,
                    status=BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED,
                    capability_digest=self._lookup_digest("ceremony:" + capability),
                    mode=BrowserAuthenticationMode.DEVICE,
                )
                return BrowserAuthenticationView(
                    id=ceremony_id,
                    profile_id=profile_id,
                    status=BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED,
                    expires_at=expires_at,
                    launch_url=(
                        f"{self._ceremony_base_url}/authentication/{ceremony_id}/handoff"
                        f"#capability={capability}"
                    ),
                )
            self._admit_browsers_locked(1)
            runtime = self._runtime_factory(principal.tenant_id)
            runtime.set_interactive_authentication()
            try:
                try:
                    await runtime.start(
                        await self._store.load(identity),
                        metadata.allowed_origins,
                        headed=True,
                    )
                    await runtime.open_for_sign_in(login_url)
                except BrowserProviderError:
                    with suppress(Exception):
                        await runtime.close()
                    raise
                except Exception as exc:
                    with suppress(Exception):
                        await runtime.close()
                    raise BrowserProviderError(
                        "tool.browser.provider_unavailable",
                        retryable=True,
                    ) from exc
            except asyncio.CancelledError:
                # The request left while its browser was starting, or while a
                # failed start was being closed. No ceremony holds the browser
                # yet, so the service stops it as it stops a sign-in's.
                self._stop_sign_in_browser_locked(ceremony_id, profile_id, runtime)
                raise
            self._ceremonies[ceremony_id] = _CeremonyState(
                id=ceremony_id,
                profile_id=profile_id,
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                identity=identity,
                expires_at=expires_at,
                runtime=runtime,
                status=BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED,
                capability_digest=self._lookup_digest("ceremony:" + capability),
            )
            return BrowserAuthenticationView(
                id=ceremony_id,
                profile_id=profile_id,
                status=BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED,
                expires_at=expires_at,
                launch_url=(
                    f"{self._ceremony_base_url}/authentication/{ceremony_id}"
                    f"#capability={capability}"
                ),
            )

    async def authentication_status(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView:
        await self._expire()
        async with self._lock:
            terminal = self._owned_terminal_ceremony(ceremony_id, principal)
            if terminal is not None:
                return _terminal_ceremony_view(terminal)
            state = self._owned_ceremony(ceremony_id, principal)
            return _ceremony_view(state)

    async def refresh_authentication(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView:
        await self._expire()
        async with self._lock:
            terminal = self._owned_terminal_ceremony(ceremony_id, principal)
            if terminal is not None:
                return _terminal_ceremony_view(terminal)
            state = self._owned_ceremony(ceremony_id, principal)
            runtime = state.runtime
            if state.status in _TERMINAL_AUTH_STATUSES or runtime is None:
                # A device ceremony's status changes only through its handoff.
                return _ceremony_view(state)
        async with state.runtime_lock:
            # Only a verification already under way outlives the limit, not one waiting its turn.
            await self._expire()
            async with self._lock:
                # The sweep or the limit may have ended it while this call waited its turn.
                if self._ceremonies.get(state.id) is not state:
                    terminal = self._owned_terminal_ceremony(ceremony_id, principal)
                    if terminal is not None:
                        return _terminal_ceremony_view(terminal)
                    raise CeremonyCapabilityRejected
                if state.expires_at <= self._now():
                    # The sweep is still deciding it, and its outcome is the answer.
                    return _ceremony_view(state)
            async with _verifying(state):
                async with asyncio.timeout(self._verification_seconds) as budget:
                    status = await runtime.authentication_status()
                    sealed = None
                    if status is BrowserAuthenticationStatus.READY:
                        try:
                            sealed = await self._verify_remote_material(state, _limit_of(budget))
                        except DeviceSessionRejected as rejected:
                            _log_unconfirmed(rejected)
                            status = BrowserAuthenticationStatus.NEEDS_USER
                        except _VerificationEnded:
                            # The ceremony is over; its outcome is read below.
                            sealed = None
                async with self._lock:
                    if self._ceremonies.get(state.id) is not state:
                        terminal = self._owned_terminal_ceremony(ceremony_id, principal)
                        if terminal is not None:
                            return _terminal_ceremony_view(terminal)
                        raise CeremonyCapabilityRejected
                    if sealed is not None:
                        metadata = await self._store.find_by_profile(state.profile_id)
                        if (
                            metadata is None
                            or metadata.revoked
                            or metadata.identity() != state.identity
                        ):
                            raise BrowserProviderError(
                                "tool.browser.profile_unavailable", retryable=False
                            )
                        try:
                            await self._store.write(state.identity, sealed)
                        except BaseException:
                            state.status = BrowserAuthenticationStatus.CANCELLED
                            await self._finish_ceremony_locked(state)
                            raise
                        finally:
                            with suppress(Exception):
                                await runtime.close()
                        state.status = BrowserAuthenticationStatus.READY
                        return await self._finish_ceremony_locked(state)
                    state.status = status
                    return _ceremony_view(state)

    async def _verify_remote_material(self, state: _CeremonyState, limit: float) -> bytes:
        """A preliminary READY claim is insufficient: confirm against an empty session."""
        runtime = state.runtime
        if runtime is None:
            raise DeviceSessionRejected("session_unconfirmed")
        # Reading the page for an agent fails while it is still moving, and only its address counts.
        page = await runtime.page_url()
        if browser_origin(page) not in state.identity.allowed_origins:
            raise DeviceSessionRejected("session_signed_out")
        material = await runtime.storage_state()
        return await self._verified_material(state, material, page, limit)

    async def _verified_material(
        self, state: _CeremonyState, material: bytes, page: str, limit: float
    ) -> bytes:
        async with self._lock:
            if self._ceremonies.get(state.id) is not state:
                raise _VerificationEnded
            if state.id in self._verifications:
                # An earlier check's caller left, and its browsers are still stopping.
                raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
            self._admit_browsers_locked(2)
            verification = self._begin_verification_locked(
                state,
                lambda check: self._remote_verification_loads(state, material, page, limit, check),
            )
        sealed = await self._verdict_of(verification)
        assert sealed is not None
        return sealed

    async def _remote_verification_loads(
        self,
        state: _CeremonyState,
        material: bytes,
        page: str,
        limit: float,
        verification: _Verification,
    ) -> bytes:
        origins = state.identity.allowed_origins
        definition = self._site_definition(state)
        if definition is not None:
            page = definition.origin + definition.protected_path
        signed_in = self._runtime_factory(state.tenant_id)
        signed_out = self._runtime_factory(state.tenant_id)
        # The service stops them once the verdict is known, whoever still waits.
        verification.runtimes = (signed_in, signed_out)
        loads = verification.loads = (
            asyncio.create_task(
                _page_evidence(
                    signed_in,
                    material,
                    origins,
                    page,
                    _VerificationLoad("with_session"),
                    settle_seconds=_settle_limit(definition),
                )
            ),
            asyncio.create_task(
                _page_evidence(
                    signed_out,
                    _NO_SESSION_MATERIAL,
                    origins,
                    page,
                    _VerificationLoad("without_session"),
                    empty_session=True,
                    challenge_deadline=_control_deadline(definition, limit),
                )
            ),
        )
        async with asyncio.timeout_at(limit):
            with_session, without_session = await asyncio.gather(*loads)
            with_session = await _after_second_look(
                definition, signed_in, with_session, without_session, page, limit
            )
            try:
                await self._verify_page_pair(
                    definition, signed_in, signed_out, with_session, without_session, page
                )
            except DeviceSessionRejected as rejected:
                _log_rejected_evidence(rejected.code, with_session, without_session, page)
                raise
            return await signed_in.storage_state()

    def _site_definition(self, state: _CeremonyState) -> BrowserSiteVerification | None:
        definition = next(
            (site for site in self._verification.sites if site.profile_id == state.profile_id), None
        )
        if definition is not None and definition.origin not in state.identity.allowed_origins:
            raise DeviceSessionRejected("session_unconfirmed")
        return definition

    async def _verify_page_pair(
        self,
        definition: BrowserSiteVerification | None,
        signed_in: BrowserSessionRuntime,
        signed_out: BrowserSessionRuntime,
        with_session: BrowserPageEvidence,
        without_session: BrowserPageEvidence,
        page: str,
    ) -> None:
        if definition is None:
            _decide(with_session, without_session, confirmed_path=urlsplit(page).path)
            return
        _require_comparable_pages(with_session, without_session, urlsplit(page).path)
        if (
            not with_session.on_allowed_origin
            or with_session.challenge_visible
            or not await self._confirms_loaded_site(definition, signed_in, with_session)
        ):
            raise DeviceSessionRejected("session_unconfirmed")
        if (
            without_session.on_allowed_origin
            # The control may have returned from a login redirect since the
            # first reading. An invitation cannot waive the account comparison.
            and (not without_session.challenge_visible or without_session.account_heading_only)
            and await self._confirms_site(definition, signed_out)
        ):
            raise DeviceSessionRejected("session_unconfirmed")

    @staticmethod
    async def _confirms_site(
        definition: BrowserSiteVerification, runtime: BrowserSessionRuntime
    ) -> bool:
        observation = await runtime.observe()
        return definition.confirms(observation, runtime.facts(observation.revision))

    async def _confirms_loaded_site(
        self,
        definition: BrowserSiteVerification,
        runtime: BrowserSessionRuntime,
        evidence: BrowserPageEvidence,
    ) -> bool:
        """Whether a signed-in load shows the account, however its requests ended."""
        if evidence.settled:
            return await self._confirms_site(definition, runtime)
        return await self._confirms_busy_site(definition, runtime)

    async def _confirms_busy_site(
        self, definition: BrowserSiteVerification, runtime: BrowserSessionRuntime
    ) -> bool:
        """Whether a page whose requests never finish shows the account (ADR-0388).

        Its account may not be drawn yet, so a reading without it is no answer and
        the caller's budget bounds the wait. The last word is a fresh look for a
        sign-in, so an account drawn before the page signs out does not pass.
        """
        url = definition.origin + definition.protected_path
        protected_path = definition.protected_path.rstrip("/")
        while True:
            confirmed = await self._confirms_site(definition, runtime)
            now = asyncio.get_running_loop().time()
            evidence = await runtime.look_again_by(url, observed_seconds=0.0, deadline=now)
            if (
                not evidence.on_allowed_origin
                or evidence.path.rstrip("/") != protected_path
                or evidence.challenge_visible
                or evidence.security_challenge_seen
            ):
                return False
            # A profile may allow several origins; only the configured one counts.
            page = await runtime.page_url()
            if (
                browser_origin(page) != definition.origin
                or urlsplit(page).path.rstrip("/") != protected_path
            ):
                return False
            if confirmed:
                return True
            await asyncio.sleep(_ACCOUNT_POLL_SECONDS)

    async def cancel_authentication(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView:
        # Expiry and the cancel itself share one bound for the answer.
        answer_by = self._answer_deadline()
        await self._expire(answer_by)
        async with self._locked_by(answer_by):
            terminal = self._owned_terminal_ceremony(ceremony_id, principal)
            if terminal is None:
                state = self._owned_ceremony(ceremony_id, principal)
                if state.status in _TERMINAL_AUTH_STATUSES:
                    return _ceremony_view(state)
                state.status = BrowserAuthenticationStatus.CANCELLED
                self._stop_ceremony_locked(state)
                view = await self._finish_ceremony_locked(state)
            else:
                view = _terminal_ceremony_view(terminal)
            # A retried cancel waits for the same browsers to stop.
            stopping = self._ceremony_stops.get(ceremony_id)
            waits: tuple[asyncio.Task[None], ...] = () if stopping is None else (stopping[1],)
            verification = self._verifications.get(ceremony_id)
            if verification is not None:
                verification.ended.set()
                if verification.task is not None:
                    waits = (*waits, verification.task)
        await self._answer_once_stopped(waits, answer_by)
        return view

    async def sweep(self) -> None:
        """Close what has expired, and keep a finished remote sign-in (ADR-0128 D16).

        Run on a timer by the service's lifespan. Expired leases and
        ceremonies close without waiting for traffic. An open remote ceremony
        in its last SWEEP_WINDOW_SECONDS is checked once: when two samples,
        taken ``sweep_sample_seconds`` apart, both find the sign-in ready, its
        state is sealed as a status refresh would; otherwise it is left to
        expire. The manual READY rule is unchanged.
        """
        await self._expire()
        async with self._lock:
            now = self._now()
            window = timedelta(seconds=SWEEP_WINDOW_SECONDS)
            due = [
                state
                for state in self._ceremonies.values()
                if state.mode is BrowserAuthenticationMode.REMOTE
                and state.runtime is not None
                and not state.swept
                and state.status not in _TERMINAL_AUTH_STATUSES
                and timedelta(0) < state.expires_at - now <= window
            ]
            for state in due:
                state.swept = True
        for state in due:
            # An unready or failed sample leaves the ceremony to expire.
            try:
                await self._sweep_ceremony(state)
            except Exception as exc:
                _LOGGER.warning(
                    "remote sign-in sweep failed", extra={"failure_type": type(exc).__name__}
                )

    async def _sweep_ceremony(self, state: _CeremonyState) -> None:
        # From the first sample on: the limit closing the page between samples loses the sign-in.
        async with _verifying(state), asyncio.timeout(self._verification_seconds) as budget:
            first_sample = await self._sample(state, starts_budget=budget)
            if first_sample is not BrowserAuthenticationStatus.READY:
                return
            await asyncio.sleep(self._sweep_sample_seconds)
            if await self._sample(state) is not BrowserAuthenticationStatus.READY:
                return
            async with state.runtime_lock:
                earlier = self._verifications.get(state.id)
                if earlier is not None and earlier.task is not None:
                    # Its caller left. This is the sweep's one attempt, so wait
                    # for those browsers to stop rather than be refused.
                    await asyncio.wait({earlier.task})
                async with self._lock:
                    # A status check may have ended it while this call waited its turn.
                    if (
                        self._ceremonies.get(state.id) is not state
                        or state.status in _TERMINAL_AUTH_STATUSES
                    ):
                        return
                try:
                    sealed = await self._verify_remote_material(state, _limit_of(budget))
                except DeviceSessionRejected as rejected:
                    _log_unconfirmed(rejected)
                    return
                except _VerificationEnded:
                    return
                # The budget is for deciding; a save is never cut short.
                budget.reschedule(None)
                async with self._lock:
                    runtime = state.runtime
                    if (
                        runtime is None
                        or self._ceremonies.get(state.id) is not state
                        or state.status in _TERMINAL_AUTH_STATUSES
                    ):
                        return
                    metadata = await self._store.find_by_profile(state.profile_id)
                    if (
                        metadata is None
                        or metadata.revoked
                        or metadata.identity() != state.identity
                    ):
                        return
                    try:
                        try:
                            await self._store.write(state.identity, sealed)
                        finally:
                            with suppress(Exception):
                                await runtime.close()
                    except Exception:
                        # The browser is gone either way; end the ceremony, not a lease.
                        state.status = BrowserAuthenticationStatus.CANCELLED
                        await self._finish_ceremony_locked(state)
                        raise
                    state.status = BrowserAuthenticationStatus.READY
                    await self._finish_ceremony_locked(state)

    async def _sample(
        self, state: _CeremonyState, *, starts_budget: asyncio.Timeout | None = None
    ) -> BrowserAuthenticationStatus | None:
        async with state.runtime_lock:
            runtime = state.runtime
            if runtime is None or self._ceremonies.get(state.id) is not state:
                return None
            if starts_budget is not None:
                # A sweep kept waiting past the limit starts nothing; one in time decides in full.
                if state.expires_at <= self._now():
                    return None
                starts_budget.reschedule(
                    asyncio.get_running_loop().time() + self._verification_seconds
                )
            return await runtime.authentication_status()

    async def accept_device_session(
        self,
        ceremony_id: UUID,
        capability: str,
        handoff: DeviceSessionHandoff,
    ) -> None:
        """Verify one handed-off session and seal the verifying browser's state (ADR-0128).

        The first well-formed handoff spends the capability. The service
        loads the confirmed page twice, with the in-scope session and with
        none, and seals only when the site tells the two apart. Every other
        outcome ends the ceremony cancelled and writes nothing.
        """
        await self._expire()
        async with self._lock:
            state = self._ceremonies.get(ceremony_id)
            if state is None or not self._accepts_handoff_locked(state, capability):
                raise CeremonyCapabilityRejected
            if not confirmed_url_in_scope(handoff, state.identity.allowed_origins):
                raise DeviceHandoffInvalid
            # Counted before this ceremony reserves its own two browsers.
            room = self._live_browsers_locked() + 2 <= MAXIMUM_LIVE_BROWSERS
            state.consumed = True
            verification = self._begin_verification_locked(
                state, lambda check: self._check_device(state, handoff, check, room=room)
            )
        try:
            await self._verdict_of(verification)
        except _VerificationEnded:
            await self._refuse_superseded(state)

    def _begin_verification_locked(
        self,
        state: _CeremonyState,
        check: Callable[[_Verification], Coroutine[Any, Any, bytes | None]],
    ) -> _Verification:
        """Start a sign-in's check as the service's own task; under the lock."""

        verification = _Verification(
            profile_id=state.profile_id,
            marker=object(),
            ended=asyncio.Event(),
            verdict=asyncio.get_running_loop().create_future(),
        )
        self._verifications[state.id] = verification
        verification.task = asyncio.create_task(self._run_verification(state, verification, check))
        return verification

    async def _verdict_of(self, verification: _Verification) -> bytes | None:
        """The check's verdict, once its browsers stopped or the answer is due."""

        task = verification.task
        assert task is not None
        try:
            decided: set[asyncio.Future[Any]] = {verification.verdict, task}
            await asyncio.wait(decided, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # The caller left: nothing of its session is kept. A second
            # cancellation ends only this wait, never the browsers' shutdown.
            verification.ended.set()
            await self._stopped_within((task,))
            raise
        if not await self._stopped_within((task,)):
            _LOGGER.warning("browser_close_unfinished", extra={"phase": "verification"})
        return verification.verdict.result()

    async def _check_device(
        self,
        state: _CeremonyState,
        handoff: DeviceSessionHandoff,
        verification: _Verification,
        *,
        room: bool,
    ) -> None:
        if not room:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
        await self._verify_and_seal(state, handoff, verification)

    async def _run_verification(
        self,
        state: _CeremonyState,
        verification: _Verification,
        check: Callable[[_Verification], Coroutine[Any, Any, bytes | None]],
    ) -> None:
        """Check one sign-in to its verdict, then stop both browsers before freeing them.

        Nothing cancels this task, so no caller can cut the shutdown short;
        ending the check early sets `ended` (ADR-0387).
        """

        verdict = verification.verdict
        try:
            try:
                material = await self._unless_ended(verification, check(verification))
            except BaseException as exc:
                verdict.set_exception(exc)
                # Read here, since a caller that left never reads it.
                verdict.exception()
            else:
                verdict.set_result(material)
            for load in verification.loads:
                load.cancel()
            # A load still starting its browser would otherwise outlive close().
            await asyncio.gather(*verification.loads, return_exceptions=True)
            await asyncio.gather(*(self._stop_verifier(each) for each in verification.runtimes))
        finally:
            async with self._lock:
                # A handoff is spent: any exit short of READY ends its ceremony, so
                # it no longer blocks leases and begins. A remote one stays open.
                if (
                    state.mode is BrowserAuthenticationMode.DEVICE
                    and self._ceremonies.get(state.id) is state
                    and state.status not in _TERMINAL_AUTH_STATUSES
                ):
                    state.status = BrowserAuthenticationStatus.CANCELLED
                    await self._finish_ceremony_locked(state)
                self._verifications.pop(state.id, None)
                self._end_seal(state.profile_id, verification.marker)

    async def _stop_verifier(self, runtime: BrowserSessionRuntime) -> None:
        try:
            await self._watched(runtime.close(), "shutdown")
        except Exception as exc:
            _LOGGER.warning(
                "browser_ceremony_close_failed", extra={"error_class": type(exc).__name__}
            )

    async def _unless_ended(
        self, verification: _Verification, check: Coroutine[Any, Any, bytes | None]
    ) -> bytes | None:
        """Run the check, or stop it at once when it is ended meanwhile."""

        checking = asyncio.create_task(check)
        ended = asyncio.create_task(verification.ended.wait())
        try:
            await asyncio.wait({checking, ended}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ended.cancel()
        if not checking.done():
            checking.cancel()
            await asyncio.wait({checking})
        if checking.cancelled():
            raise _VerificationEnded
        return checking.result()

    async def _refuse_superseded(self, state: _CeremonyState) -> NoReturn:
        """A cancel, a revocation or an expiry won the race."""

        current = await self._store.find_by_profile(state.profile_id)
        if current is None or current.revoked:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        raise CeremonyCapabilityRejected

    async def _verify_and_seal(
        self,
        state: _CeremonyState,
        handoff: DeviceSessionHandoff,
        verification: _Verification,
    ) -> None:
        metadata = await self._store.find_by_profile(state.profile_id)
        if metadata is None or metadata.revoked:
            raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
        try:
            material = device_session_material(handoff, state.identity.allowed_origins, self._now())
        except ValueError as exc:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True) from exc
        if material is None:
            raise DeviceSessionRejected("session_empty")
        page = handoff.confirmed_page()
        definition = self._site_definition(state)
        if definition is not None:
            page = definition.origin + definition.protected_path
        origins = state.identity.allowed_origins
        signed_in = self._runtime_factory(state.tenant_id)
        signed_out = self._runtime_factory(state.tenant_id)
        # The service stops them once the verdict is known, whoever still waits.
        verification.runtimes = (signed_in, signed_out)
        progress = (_VerificationLoad("with_session"), _VerificationLoad("without_session"))
        clock = asyncio.get_running_loop().time
        began = clock()
        limit = began + self._verification_seconds
        loads = verification.loads = (
            asyncio.create_task(
                _page_evidence(
                    signed_in,
                    material,
                    origins,
                    page,
                    progress[0],
                    settle_seconds=_settle_limit(definition),
                )
            ),
            asyncio.create_task(
                _page_evidence(
                    signed_out,
                    _NO_SESSION_MATERIAL,
                    origins,
                    page,
                    progress[1],
                    empty_session=True,
                    challenge_deadline=_control_deadline(definition, limit),
                )
            ),
        )
        try:
            async with asyncio.timeout_at(limit):
                with_session, without_session = await asyncio.gather(*loads)
                with_session = await _after_second_look(
                    definition, signed_in, with_session, without_session, page, limit
                )
                await self._verify_page_pair(
                    definition, signed_in, signed_out, with_session, without_session, page
                )
                progress[0].finished = True
                sealed = await signed_in.storage_state()
        except DeviceSessionRejected:
            raise
        except Exception as exc:
            # A provider error, a timeout, an oversized state or a browser
            # crash: the check could not finish. The cause stays chained
            # and is never rendered.
            _log_unfinished_verification(progress, clock() - began)
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True) from exc
        async with self._lock:
            if self._ceremonies.get(state.id) is not state:
                await self._refuse_superseded(state)
            current = await self._store.find_by_profile(state.profile_id)
            if current is None or current.revoked:
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            if current.identity() != state.identity:
                raise ConflictError("browser profile scope changed during verification")
            if verification.ended.is_set():
                # Its cancellation is on the way, but could not stop a write
                # already begun: nothing runs between this check and the write.
                raise CeremonyCapabilityRejected
            await self._store.write(state.identity, sealed)
            state.status = BrowserAuthenticationStatus.READY
            await self._finish_ceremony_locked(state)

    def _live_browsers_locked(self) -> int:
        """Browsers running or reserved: leases, remote ceremonies, a verification's two."""
        return (
            len(self._leases)
            # A closing lease's browser runs until its shutdown has finished,
            # as does a finished sign-in's.
            + len(self._closing)
            + len(self._ceremony_stops)
            + self._verification_browsers
            # A sign-in's check holds two until both have stopped, whether or
            # not its ceremony has already ended.
            + 2 * len(self._verifications)
            + sum(1 for state in self._ceremonies.values() if state.runtime is not None)
        )

    def _admit_browsers_locked(self, count: int) -> None:
        """Refuse a browser the container has no room for, before it starts (ADR-0145)."""
        if self._live_browsers_locked() + count > MAXIMUM_LIVE_BROWSERS:
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    def _accepts_handoff_locked(self, state: _CeremonyState, capability: str) -> bool:
        return (
            state.mode is BrowserAuthenticationMode.DEVICE
            and not state.consumed
            and self._surface_live_locked(state, capability)
        )

    def _surface_live_locked(self, state: _CeremonyState, capability: str) -> bool:
        """A non-terminal, unexpired ceremony whose capability matches, in constant time."""
        return bool(
            state.status not in _TERMINAL_AUTH_STATUSES
            and state.expires_at > self._now()
            and 32 <= len(capability) <= 128
            and hmac.compare_digest(
                state.capability_digest,
                self._lookup_digest("ceremony:" + capability),
            )
        )

    async def authenticate_surface(
        self,
        ceremony_id: UUID,
        capability: str,
        operation: SurfaceOperation = "frame",
    ) -> bool:
        """Whether ``capability`` authorizes ``operation`` on this ceremony now.

        The headed surface's frame and events belong to remote ceremonies; the
        handoff belongs to an unspent device ceremony. Expiry is checked here
        too, whether or not a sweep has run.
        """
        if not 32 <= len(capability) <= 128:
            return False
        await self._expire()
        async with self._lock:
            state = self._ceremonies.get(ceremony_id)
            if state is None:
                return False
            if operation == "handoff":
                return self._accepts_handoff_locked(state, capability)
            return (
                state.mode is BrowserAuthenticationMode.REMOTE
                and state.runtime is not None
                and self._surface_live_locked(state, capability)
            )

    async def authentication_frame(
        self,
        ceremony_id: UUID,
        capability: str,
    ) -> bytes:
        await self._expire()
        async with self._lock:
            state, runtime = self._surface_runtime_locked(ceremony_id, capability)
        async with state.runtime_lock:
            async with self._lock:
                self._surface_runtime_locked(ceremony_id, capability)
            return await runtime.interactive_frame()

    async def authentication_event(
        self,
        ceremony_id: UUID,
        capability: str,
        event: BrowserInteractiveEvent,
    ) -> None:
        await self._expire()
        async with self._lock:
            state, runtime = self._surface_runtime_locked(ceremony_id, capability)
        async with state.runtime_lock:
            async with self._lock:
                self._surface_runtime_locked(ceremony_id, capability)
            await runtime.interactive_event(event)

    def _mac(self, value: bytes) -> bytes:
        return hmac.digest(self._process_secret, value, hashlib.sha256)

    def _lease_ref(self, scope: _LeaseScope, *, instance: str) -> str:
        encoded = json.dumps(
            {
                "instance": instance,
                "profile_id": str(scope.profile_id),
                "tenant_id": scope.tenant_id,
                "principal_id": scope.principal_id,
                "provider_ref": scope.provider_ref,
                "run_id": str(scope.run_id),
                "attempt_number": scope.attempt_number,
                "expires_at": scope.expires_at.isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return base64.urlsafe_b64encode(self._mac(b"lease:" + encoded)).decode().rstrip("=")

    def _lookup_digest(self, secret_ref: str) -> bytes:
        return self._mac(b"lookup:" + secret_ref.encode())

    def _find_lease(self, lease_ref: str) -> tuple[bytes | None, _LeaseState | None]:
        if not 32 <= len(lease_ref) <= 128:
            return None, None
        candidate = self._lookup_digest(lease_ref)
        for key, state in self._leases.items():
            if hmac.compare_digest(candidate, key):
                return key, state
        return None, None

    async def _require_lease(self, lease_ref: str) -> _LeaseState:
        await self._expire()
        async with self._lock:
            key, state = self._find_lease(lease_ref)
            if state is None or key is None:
                raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)
            metadata = await self._store.find_by_profile(state.scope.profile_id)
            if state.expires_at > self._now() and metadata is not None and not metadata.revoked:
                return state
            closing = self._close_locked(key, state, seal=False)
        if closing is not None:
            # The lease is gone either way; its close runs on if still stopping.
            await self._stopped_within((closing,))
        raise BrowserProviderError("tool.browser.profile_unavailable", retryable=False)

    async def _expire(self, answer_by: float | None = None) -> None:
        """Close what has expired; a request's own answer bound, when given, counts."""

        closes: list[asyncio.Future[Any]] = []
        async with self._lock if answer_by is None else self._locked_by(answer_by):
            now = self._now()
            for key, lease_state in tuple(self._leases.items()):
                if lease_state.expires_at <= now:
                    closing = self._close_locked(key, lease_state, seal=False)
                    if closing is not None:
                        closes.append(closing)
            for _ceremony_id, ceremony_state in tuple(self._ceremonies.items()):
                # A verification is ended by its own budget, never by time.
                if (
                    ceremony_state.expires_at <= now
                    and not ceremony_state.consumed
                    and not ceremony_state.verifying
                ):
                    _LOGGER.info(
                        "sign-in ceremony expired",
                        extra={"failure_type": ceremony_state.status.value},
                    )
                    ceremony_state.status = BrowserAuthenticationStatus.EXPIRED
                    stopping = self._stop_ceremony_locked(ceremony_state)
                    if stopping is not None:
                        closes.append(stopping)
                    await self._finish_ceremony_locked(ceremony_state)
            for ceremony_id, terminal_state in tuple(self._terminal_ceremonies.items()):
                if terminal_state.retained_until <= now:
                    self._terminal_ceremonies.pop(ceremony_id, None)
        # An expired lease's profile stays reserved until its browser stops, so
        # the operation that found it need not wait for longer than the bound.
        await self._stopped_within(tuple(closes), answer_by)

    def _lease_for_profile(self, profile_id: UUID) -> _LeaseState | None:
        return next(
            (state for state in self._leases.values() if state.scope.profile_id == profile_id),
            None,
        )

    def _active_ceremony_for_profile(self, profile_id: UUID) -> _CeremonyState | None:
        return next(
            (
                state
                for state in self._ceremonies.values()
                if state.profile_id == profile_id and state.status not in _TERMINAL_AUTH_STATUSES
            ),
            None,
        )

    def _owned_ceremony(self, ceremony_id: UUID, principal: Principal) -> _CeremonyState:
        state = self._ceremonies.get(ceremony_id)
        if (
            state is None
            or state.tenant_id != principal.tenant_id
            or state.principal_id != principal.principal_id
        ):
            raise ConflictError("browser authentication ceremony scope mismatch")
        return state

    def _owned_terminal_ceremony(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> _TerminalCeremonyState | None:
        state = self._terminal_ceremonies.get(ceremony_id)
        if state is None:
            return None
        if state.tenant_id != principal.tenant_id or state.principal_id != principal.principal_id:
            raise ConflictError("browser authentication ceremony scope mismatch")
        return state

    async def _finish_ceremony_locked(
        self,
        state: _CeremonyState,
    ) -> BrowserAuthenticationView:
        self._ceremonies.pop(state.id, None)
        check = self._verifications.get(state.id)
        if check is not None:
            # The ceremony no longer holds the profile, but its check still does.
            self._pending_acquisitions.setdefault(state.profile_id, check.marker)
        terminal = _TerminalCeremonyState(
            id=state.id,
            profile_id=state.profile_id,
            tenant_id=state.tenant_id,
            principal_id=state.principal_id,
            expires_at=state.expires_at,
            retained_until=self._now() + timedelta(seconds=TERMINAL_CEREMONY_RETENTION_SECONDS),
            status=state.status,
        )
        self._terminal_ceremonies[state.id] = terminal
        while len(self._terminal_ceremonies) > MAXIMUM_TERMINAL_CEREMONIES:
            # Insertion order is finishing order: the oldest outcome goes first.
            self._terminal_ceremonies.pop(next(iter(self._terminal_ceremonies)))
        return _terminal_ceremony_view(terminal)

    def _surface_runtime_locked(
        self,
        ceremony_id: UUID,
        capability: str,
    ) -> tuple[_CeremonyState, BrowserSessionRuntime]:
        """The headed browser of a live remote ceremony whose capability matches."""
        state = self._ceremonies.get(ceremony_id)
        if (
            state is None
            or state.runtime is None
            or state.mode is not BrowserAuthenticationMode.REMOTE
            or not self._surface_live_locked(state, capability)
        ):
            raise ConflictError("browser authentication capability is invalid")
        return state, state.runtime

    async def _owned_metadata(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
    ) -> ProfileMaterialMetadata:
        by_profile = await self._store.find_by_profile(profile_id)
        by_ref = await self._store.find_by_ref(provider_ref)
        if (
            by_profile is None
            or by_ref is None
            or by_profile != by_ref
            or by_profile.tenant_id != principal.tenant_id
            or by_profile.principal_id != principal.principal_id
        ):
            raise ConflictError("browser profile session scope mismatch")
        return by_profile


def _bounded_facts(facts: BrowserObservationFacts | None) -> BrowserObservationFacts | None:
    """Keep facts, in element order, within MAXIMUM_FACTS_BYTES serialized.

    An element whose facts do not fit is dropped with every later one, never
    cut: an element without facts is never covered by a grant.
    """
    if facts is None:
        return None
    used = len(facts.model_copy(update={"elements": {}}).model_dump_json().encode())
    kept: dict[str, BrowserElementFacts] = {}
    for ref, element in facts.elements.items():
        # The key, its quotes and colon, the value, and a separating comma.
        size = len(json.dumps(ref).encode()) + 2 + len(element.model_dump_json().encode())
        if used + size > MAXIMUM_FACTS_BYTES:
            break
        kept[ref] = element
        used += size
    return facts.model_copy(update={"elements": kept})


@asynccontextmanager
async def _verifying(state: _CeremonyState) -> AsyncIterator[None]:
    """Hold off expiry, which would discard the session this call is about to save."""
    state.verifying += 1
    try:
        yield
    finally:
        state.verifying -= 1


def _log_unconfirmed(rejected: DeviceSessionRejected) -> None:
    _LOGGER.info("remote sign-in session not confirmed", extra={"failure_type": rejected.code})


async def _page_evidence(
    runtime: BrowserSessionRuntime,
    material: bytes,
    origins: tuple[str, ...],
    url: str,
    progress: _VerificationLoad,
    *,
    challenge_deadline: float | None = None,
    settle_seconds: float | None = None,
    empty_session: bool = False,
) -> BrowserPageEvidence:
    try:
        # Both loads use the browser a lease will use, so the control is fair (ADR-0145).
        runtime.set_interactive_authentication()
        await runtime.start(material, origins, headed=True)
        evidence = await runtime.load_page_evidence(
            url,
            on_stage=progress.enter,
            challenge_deadline=challenge_deadline,
            settle_seconds=settle_seconds,
            empty_session=empty_session,
        )
    except Exception:
        # The deadline arrives as a cancellation, which is not a failure of this load.
        progress.failed = True
        raise
    # A busy page is still settling until its account shows (ADR-0388).
    progress.finished = evidence.settled
    if not evidence.settled:
        progress.enter(BrowserVerificationStage.SETTLE)
    return evidence


def _log_unfinished_verification(
    progress: tuple[_VerificationLoad, ...], elapsed_seconds: float
) -> None:
    """Say which load stopped a verification, at which stage, after how long.

    That is the whole record (ADR-0128, amendment of 2026-10-06): load names, stage
    names and a number. A load that failed is named alone; otherwise every
    load the deadline left unfinished is named.
    """
    stopped = [load for load in progress if load.failed] or [
        load for load in progress if not load.finished
    ]
    named = " ".join(f"{load.name}={load.stage.value}" for load in stopped)
    _LOGGER.warning(
        "device verification did not finish (%s) after %.1f s",
        # Both pages loaded: what remained was reading the verifying browser's state.
        named or f"with_session={BrowserVerificationStage.CAPTURE.value}",
        elapsed_seconds,
    )


def _control_deadline(definition: BrowserSiteVerification | None, limit: float) -> float | None:
    """How long the signed-out control may wait for a form; a configured site never does.

    A site definition rejects a control showing the same account markers unless it shows
    a challenge, so a form found by waiting would excuse the markers (ADR-0297).
    """
    return None if definition is not None else limit - SIGNED_OUT_CONTROL_RESERVE_SECONDS


def _settle_limit(definition: BrowserSiteVerification | None) -> float | None:
    """How long a signed-in copy waits for its requests; only an account ends it early.

    The signed-out control always waits for every request, so a page read too soon
    can never pass for one that does not show the account (ADR-0388).
    """
    return None if definition is None else ACCOUNT_SETTLE_SECONDS


def _limit_of(budget: asyncio.Timeout) -> float:
    """The event-loop time a running budget ends, for everything inside it to share."""
    limit = budget.when()
    if limit is None:
        raise RuntimeError("a verification budget always has a limit")
    return limit


async def _after_second_look(
    definition: BrowserSiteVerification | None,
    signed_in: BrowserSessionRuntime,
    with_session: BrowserPageEvidence,
    without_session: BrowserPageEvidence,
    page: str,
    limit: float,
) -> BrowserPageEvidence:
    """Look again at a signed-in copy the control's late answer alone would prove (ADR-0297).

    The control may wait for a form or a move that the signed-in load finished too
    early to see, and the two browsers may load at different speeds, so ``_decide``
    requires the signed-in page to have been watched for longer than the control's,
    each from its own load. A site definition reads the page's own content, so it
    needs no second look.
    """
    if definition is not None:
        return with_session
    try:
        _tells_the_session_apart(with_session, without_session, urlsplit(page).path)
    except DeviceSessionRejected:
        return with_session
    return await signed_in.look_again_by(
        page,
        observed_seconds=without_session.observed_seconds + SIGNED_IN_EXTRA_OBSERVATION_SECONDS,
        deadline=limit - SIGNED_IN_SECOND_LOOK_RESERVE_SECONDS,
    )


def _log_rejected_evidence(
    code: str,
    with_session: BrowserPageEvidence,
    without_session: BrowserPageEvidence,
    page: str,
) -> None:
    """Say what a remote sign-in's two loads saw, in yes or no, and never a page's address."""
    confirmed = _normalized_path(urlsplit(page).path)
    _LOGGER.info(
        "session check rejected (%s): with_session challenge=%s stayed=%s; "
        "without_session challenge=%s stayed=%s",
        code,
        with_session.challenge_visible,
        _stays(with_session, confirmed),
        without_session.challenge_visible,
        _stays(without_session, confirmed),
    )


def _normalized_path(path: str) -> str:
    """Strip one trailing slash, except from the root; case-sensitive."""
    path = path or "/"
    return path[:-1] if len(path) > 1 and path.endswith("/") else path


def _stays(evidence: BrowserPageEvidence, confirmed: str) -> bool:
    path = _normalized_path(evidence.path)
    return evidence.on_allowed_origin and (path == confirmed or path.startswith(confirmed + "/"))


def _decide(
    with_session: BrowserPageEvidence,
    without_session: BrowserPageEvidence,
    *,
    confirmed_path: str,
) -> None:
    """Ready only when the site tells the session apart, on comparable evidence (ADR-0297)."""
    _tells_the_session_apart(with_session, without_session, confirmed_path)
    required = without_session.observed_seconds + SIGNED_IN_EXTRA_OBSERVATION_SECONDS
    if with_session.observed_seconds < required:
        # There was no time to watch it for as long, so this proves nothing either way.
        raise DeviceSessionRejected("session_unconfirmed")


def _require_comparable_pages(
    with_session: BrowserPageEvidence,
    without_session: BrowserPageEvidence,
    confirmed_path: str,
) -> None:
    if with_session.security_challenge_seen or without_session.security_challenge_seen:
        raise DeviceSessionRejected("session_unconfirmed")
    if without_session.account_heading_only and _stays(
        without_session, _normalized_path(confirmed_path)
    ):
        raise DeviceSessionRejected("session_unconfirmed")


def _tells_the_session_apart(
    with_session: BrowserPageEvidence,
    without_session: BrowserPageEvidence,
    confirmed_path: str,
) -> None:
    """ADR-0128 section 4.4: what each load showed, however long it was watched."""
    _require_comparable_pages(with_session, without_session, confirmed_path)
    confirmed = _normalized_path(confirmed_path)
    if with_session.challenge_visible or not _stays(with_session, confirmed):
        raise DeviceSessionRejected("session_signed_out")
    if not without_session.challenge_visible and _stays(without_session, confirmed):
        raise DeviceSessionRejected("session_unconfirmed")


def _ceremony_capability() -> str:
    """256 random bits: a restarted service never issues one again (ADR-0128 D3)."""

    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


_TERMINAL_AUTH_STATUSES = frozenset(
    {
        BrowserAuthenticationStatus.READY,
        BrowserAuthenticationStatus.EXPIRED,
        BrowserAuthenticationStatus.CANCELLED,
    }
)


def _ceremony_view(state: _CeremonyState) -> BrowserAuthenticationView:
    return BrowserAuthenticationView(
        id=state.id,
        profile_id=state.profile_id,
        status=state.status,
        expires_at=state.expires_at,
    )


def _terminal_ceremony_view(state: _TerminalCeremonyState) -> BrowserAuthenticationView:
    return BrowserAuthenticationView(
        id=state.id,
        profile_id=state.profile_id,
        status=state.status,
        expires_at=state.expires_at,
    )
