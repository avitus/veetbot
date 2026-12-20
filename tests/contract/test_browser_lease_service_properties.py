"""Random interleavings against the hosted session service's named leases (ADR-0387).

A Hypothesis state machine drives one `HostedProfileSessionService` through
acquisitions with and without names, answers the caller never reads, browser
starts that finish, fail or are cancelled, closes, releases by name, expiry and
restarts. A small reference model of who holds which lease checks the guarantees
ADR-0387 states:

- a name answers to one lease only, and a released name binds none again;
- a release never ends a lease another holder still keeps (a close by
  reference may);
- the last holder's release does end it, and an in-flight start of that name;
- an answer of success never confirms a save that did not happen;
- the service's tables stay within their bounds, which are shrunk here so
  the full-table paths run.
"""

from __future__ import annotations

import asyncio
import contextvars
import secrets
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from agent_core.browser_control_plane import sessions as sessions_module
from agent_core.browser_control_plane.models import (
    ProfileMaterialIdentity,
    ProfileMaterialMetadata,
)
from agent_core.browser_control_plane.sessions import (
    MAXIMUM_LIVE_BROWSERS,
    HostedProfileSessionService,
)
from agent_core.domain.browser import (
    MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS,
    BrowserAction,
    BrowserAuthenticationStatus,
    BrowserDispatchConstraint,
    BrowserInteractiveEvent,
    BrowserObservation,
    BrowserObservationFacts,
    BrowserPageEvidence,
    BrowserProviderError,
)
from agent_core.domain.errors import ConflictError
from tests.contract.support import NOW, principal

PROFILE_ID = UUID("00000000-0000-0000-0000-0000000000a7")
PROVIDER_REF = "opaque-property-reference-00000000000001"
RUN_ID = UUID("00000000-0000-0000-0000-0000000000a8")
ORIGIN = "https://example.org"
# Small enough that a short run fills every table the service bounds.
SEEN_NAMES_LIMIT = 4
REMEMBERED_RELEASES = 3
NAMES_PER_LEASE = 2
NAMES = tuple(f"property-acquisition-name-{index:02d}-" + "x" * 16 for index in range(6))
OUTCOME_KEPT = timedelta(seconds=2 * MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS)
RELEASE_KEPT = timedelta(seconds=MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS)

# The machine's operation that a browser start, made in a child task, belongs to.
_OPERATION: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "lease_property_operation", default=None
)


class _MemoryStore:
    """The store calls the service makes, answered at once so interleavings replay."""

    def __init__(self) -> None:
        self.metadata = ProfileMaterialMetadata(
            profile_id=PROFILE_ID,
            tenant_id=principal().tenant_id,
            principal_id=principal().principal_id,
            provider_ref=PROVIDER_REF,
            allowed_origins=(ORIGIN,),
            encryption_key_version="key-v1",
        )
        self.material = b'{"format_version":1}'
        # The runtime index of every state written, in order.
        self.written: list[int] = []
        self.fail_writes = False

    # Each call yields once, as a store in a thread does, so requests interleave
    # inside the service's own lock-held sections.

    async def find_by_profile(self, profile_id: UUID) -> ProfileMaterialMetadata | None:
        await asyncio.sleep(0)
        return self.metadata if profile_id == PROFILE_ID else None

    async def find_by_ref(self, provider_ref: str) -> ProfileMaterialMetadata | None:
        await asyncio.sleep(0)
        return self.metadata if provider_ref == PROVIDER_REF else None

    async def load(self, identity: ProfileMaterialIdentity) -> bytes:
        del identity
        await asyncio.sleep(0)
        return self.material

    async def write(self, identity: ProfileMaterialIdentity, material: bytes) -> None:
        del identity
        await asyncio.sleep(0)
        if self.fail_writes:
            raise OSError("the profile store refused the write")
        self.material = material
        self.written.append(int(material.decode().split(":", 1)[1]))


@dataclass
class _Runtime:
    """A browser whose start and shutdown the machine finishes when it chooses."""

    index: int
    operation: int | None
    close_gated: bool
    start_gate: asyncio.Event = field(default_factory=asyncio.Event)
    close_gate: asyncio.Event = field(default_factory=asyncio.Event)
    start_failure: BaseException | None = None
    starting: bool = False
    started: bool = False
    navigated: bool = False
    stopping: bool = False
    closed: bool = False
    # Stopped by a restart rather than by the service: nothing was saved.
    killed: bool = False

    def set_interactive_authentication(self) -> None:
        """Leases never sign in."""

    async def start(
        self, material: bytes, allowed_origins: tuple[str, ...], *, headed: bool
    ) -> None:
        del material, allowed_origins, headed
        self.starting = True
        try:
            await self.start_gate.wait()
        finally:
            self.starting = False
        if self.start_failure is not None:
            raise self.start_failure
        self.started = True

    async def navigate(self, url: str) -> BrowserObservation:
        self.navigated = True
        return BrowserObservation(url=url, revision="revision-1")

    async def open_for_sign_in(self, url: str) -> None:
        raise AssertionError("leases never sign in")

    async def page_url(self) -> str:
        return ORIGIN + "/"

    async def observe(self) -> BrowserObservation:
        return BrowserObservation(url=ORIGIN + "/", revision="revision-1")

    async def act(self, action: BrowserAction) -> BrowserObservation:
        raise AssertionError("the machine never acts")

    async def act_within_grant(
        self, action: BrowserAction, constraint: BrowserDispatchConstraint, *, now: datetime
    ) -> BrowserObservation:
        raise AssertionError("the machine never acts")

    async def load_page_evidence(self, url: str, **_: Any) -> BrowserPageEvidence:
        raise AssertionError("no site is verified")

    def facts(self, revision: str) -> BrowserObservationFacts | None:
        del revision
        return None

    async def look_again_by(self, url: str, **_: Any) -> BrowserPageEvidence:
        raise AssertionError("no site is verified")

    async def storage_state(self) -> bytes:
        return f"runtime:{self.index}".encode()

    async def authentication_status(self) -> BrowserAuthenticationStatus:
        return BrowserAuthenticationStatus.READY

    async def interactive_frame(self) -> bytes:
        raise AssertionError("leases have no surface")

    async def interactive_event(self, event: BrowserInteractiveEvent) -> None:
        raise AssertionError("leases have no surface")

    async def close(self) -> None:
        self.stopping = True
        if self.close_gated:
            await self.close_gate.wait()
        self.closed = True


@dataclass
class _Operation:
    """One request the machine sent, and what came of it."""

    id: int
    kind: str
    task: asyncio.Task[Any]
    instance: int
    name: str | None = None
    attempt: int = 1
    lease_ref: str | None = None
    keep_lease_ref: str | None = None
    # The caller never reads this answer, as when the connection dropped.
    lost: bool = False
    # Acquisitions of this request's name that had not answered when it was sent.
    fenced: frozenset[int] = frozenset()
    # Whether the name was admitted when a release of it was sent.
    admitted: bool = False
    finished: bool = False


@dataclass
class _LeaseModel:
    """Who holds one lease, as the guarantees state it."""

    lease_ref: str
    instance: int
    runtime: _Runtime
    expires_at: datetime
    # Names answered with this lease and not released since.
    holders: set[str] = field(default_factory=set)
    # An unnamed request was answered with it: only its reference ends it.
    unnamed: bool = False
    ended: bool = False


class LeaseServiceMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.Runner()
        self.clock = [NOW]
        self.store = _MemoryStore()
        self.instance = 0
        self.runtimes: list[_Runtime] = []
        self.close_gating = False
        self.hold_starts = False
        self.operations: list[_Operation] = []
        self.leases: dict[str, _LeaseModel] = {}
        # What the caller has heard, as the hosted client keeps it.
        self.heard: str | None = None
        self.first_sent_under: dict[str, str | None] = {}
        self.known_refs: list[str] = []
        # Every lease each name was answered with, across instances.
        self.answered_with: dict[str, set[str]] = {}
        # When a release of each name took effect, by instance.
        self.released_at: dict[tuple[int, str], tuple[datetime, bool]] = {}
        # Acquisitions in flight when a release of their name took effect.
        self.fenced_operations: set[int] = set()
        # Names whose release answered `profile_not_saved`, by instance.
        self.unsaved_reported: dict[tuple[int, str], datetime] = {}
        self.service = self._new_service()

    def _new_service(self) -> HostedProfileSessionService:
        def runtime_factory(tenant_id: str) -> _Runtime:
            assert tenant_id == principal().tenant_id
            runtime = _Runtime(len(self.runtimes), _OPERATION.get(), self.close_gating)
            if not self.hold_starts:
                runtime.start_gate.set()
            self.runtimes.append(runtime)
            return runtime

        return HostedProfileSessionService(
            self.store,  # type: ignore[arg-type]
            runtime_factory=runtime_factory,
            now=lambda: self.clock[0],
            process_secret=b"synthetic-property-process-secret-32b",
            ceremony_base_url="https://browser-login.example.test",
        )

    @initialize()
    def hear_the_service(self) -> None:
        # The worker has heard the service before it names anything.
        self.heard = self.service.serving_instance

    def teardown(self) -> None:
        try:
            for runtime in self.runtimes:
                runtime.start_gate.set()
                runtime.close_gate.set()
            self._settle()
            for operation in self.operations:
                operation.task.cancel()
            self._settle()
        finally:
            self.loop.close()

    # The event loop, run between steps until nothing more can move.

    def _launch(self, kind: str, coroutine: Coroutine[Any, Any, Any], **fields: Any) -> _Operation:
        operation_id = len(self.operations)

        async def tagged() -> Any:
            _OPERATION.set(operation_id)
            return await coroutine

        async def start() -> asyncio.Task[Any]:
            return asyncio.create_task(tagged())

        task = self.loop.run(start())
        operation = _Operation(operation_id, kind, task, self.instance, **fields)
        self.operations.append(operation)
        self._settle()
        return operation

    def _settle(self) -> None:
        async def spin() -> None:
            for _ in range(40):
                await asyncio.sleep(0)
                self._note_published()

        self.loop.run(spin())
        for operation in self.operations:
            if operation.task.done() and not operation.finished:
                operation.finished = True
                self._finish(operation)

    def _note_published(self) -> None:
        """Record each lease as the service publishes it, with its browser."""
        for state in self._lease_states():
            if state.lease_ref not in self.leases:
                runtime = state.runtime
                assert isinstance(runtime, _Runtime)
                self.leases[state.lease_ref] = _LeaseModel(
                    state.lease_ref, self.instance, runtime, state.expires_at
                )

    def _lease_states(self) -> list[Any]:
        service = self.service
        return [
            *service._leases.values(),  # noqa: SLF001 - the oracle reads the truth
            *(state for state, _task, _marker in service._closing.values()),  # noqa: SLF001
        ]

    def _live_refs(self) -> set[str]:
        return {state.lease_ref for state in self.service._leases.values()}  # noqa: SLF001

    # What each answer must be.

    def _finish(self, operation: _Operation) -> None:
        task = operation.task
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and not isinstance(error, BrowserProviderError | ConflictError):
            raise AssertionError(f"{operation.kind} raised {error!r}") from error
        if operation.instance != self.instance:
            # Answered by an instance since restarted: the caller heard nothing.
            return
        if not operation.lost:
            self.heard = self.service.serving_instance
        event(f"{operation.kind}: {self._outcome(error)}")
        if operation.kind == "acquire":
            self._finish_acquire(operation, error)
        elif operation.kind == "release":
            self._finish_release(operation, error)
        elif operation.kind == "close":
            self._finish_close(operation, error)

    @staticmethod
    def _outcome(error: BaseException | None) -> str:
        if error is None:
            return "answered"
        if isinstance(error, BrowserProviderError):
            return error.reason_code + (" (retryable)" if error.retryable else "")
        return type(error).__name__

    def _finish_acquire(self, operation: _Operation, error: BaseException | None) -> None:
        if error is not None:
            return
        lease = operation.task.result()
        name = operation.name
        model = self.leases[lease.lease_ref]
        if name is None:
            model.unnamed = True
        else:
            assert lease.acquired_by_name
            first = self.answered_with.setdefault(name, set())
            first.add(lease.lease_ref)
            # A name answers to the one lease it was first answered with.
            assert len(first) == 1, f"{name} answered with two leases"
            # A released name binds no lease again: one the service admitted
            # never, one it never saw for the hour its release is kept.
            released = self.released_at.get((self.instance, name))
            assert released is None or (
                not released[1] and self.clock[0] - released[0] >= RELEASE_KEPT
            ), f"{name} bound a lease after its release"
            assert operation.id not in self.fenced_operations, (
                f"an acquisition of {name} in flight published after its release"
            )
            if model.holders or model.unnamed:
                event("a name joined a held lease")
            model.holders.add(name)
        if not operation.lost:
            self.known_refs.append(lease.lease_ref)

    def _finish_release(self, operation: _Operation, error: BaseException | None) -> None:
        name = operation.name
        assert name is not None
        if isinstance(error, BrowserProviderError) and error.retryable:
            return
        assert error is None or (
            isinstance(error, BrowserProviderError)
            and error.reason_code == "tool.browser.profile_not_saved"
        ), error
        key = (operation.instance, name)
        # Every start of the name it fenced has stopped before it answered, saved or not.
        if operation.fenced:
            event("a release ended a start of its name")
        for fenced_id in operation.fenced:
            for runtime in self.runtimes:
                if runtime.operation == fenced_id:
                    assert runtime.closed, f"release of {name} answered over a running start"
        if error is not None:
            for lease_ref in self.answered_with.get(name, ()):
                runtime = self.leases[lease_ref].runtime
                if runtime.closed and runtime.navigated and not self._sealed(runtime):
                    event("a release asked after its lease ended unsaved")
            self.unsaved_reported.setdefault(key, self.clock[0])
            return
        # A save once reported lost is never confirmed afterwards.
        reported = self.unsaved_reported.get(key)
        assert reported is None or self.clock[0] - reported >= OUTCOME_KEPT, (
            f"{name} confirmed after it was reported not saved"
        )
        # Success confirms the save of every lease the name was answered with.
        for lease_ref in self.answered_with.get(name, ()):
            runtime = self.leases[lease_ref].runtime
            if runtime.closed and runtime.navigated and not self._sealed(runtime):
                event("a release asked after its lease ended unsaved")
            assert not (runtime.closed and runtime.navigated and not self._sealed(runtime)), (
                f"release of {name} confirmed a lost save"
            )

    def _finish_close(self, operation: _Operation, error: BaseException | None) -> None:
        if isinstance(error, BrowserProviderError) and error.retryable:
            return
        if error is not None:
            return
        model = self.leases.get(operation.lease_ref or "")
        assert model is not None, "a close of an unknown lease confirmed a save"
        runtime = model.runtime
        assert runtime.closed, "a close answered before its browser stopped"
        assert not runtime.navigated or self._sealed(runtime), "a close confirmed a lost save"

    def _sealed(self, runtime: _Runtime) -> bool:
        return runtime.index in self.store.written

    # Operations.

    @rule(
        name=st.one_of(st.none(), st.sampled_from(NAMES), st.sampled_from(NAMES[:2])),
        attempt=st.sampled_from((1, 1, 1, 2)),
        lost=st.booleans(),
        hold_start=st.booleans(),
        use=st.booleans(),
    )
    def acquire(
        self, name: str | None, attempt: int, lost: bool, hold_start: bool, use: bool
    ) -> None:
        self.hold_starts = hold_start
        issued_under = None
        if name is not None:
            if name in self.first_sent_under:
                issued_under = self.first_sent_under[name]
            else:
                self.first_sent_under[name] = self.heard
        operation = self._launch(
            "acquire",
            self.service.acquire(
                PROFILE_ID,
                principal(),
                PROVIDER_REF,
                run_id=RUN_ID,
                attempt_number=attempt,
                deadline_at=self.clock[0] + timedelta(minutes=10),
                acquisition_id=name,
                issued_under=issued_under,
            ),
            name=name,
            attempt=attempt,
            lost=lost,
        )
        task = operation.task
        if use and not lost and task.done() and not task.cancelled() and task.exception() is None:
            before = self._live_refs()
            self._launch("navigate", self.service.navigate(task.result().lease_ref, ORIGIN + "/"))
            self._check_ends(before)

    def _starting(self) -> list[_Runtime]:
        return [runtime for runtime in self.runtimes if runtime.starting]

    @precondition(lambda self: bool(self._starting()))
    @rule(data=st.data(), fails=st.booleans())
    def finish_start(self, data: st.DataObject, fails: bool) -> None:
        runtime = data.draw(st.sampled_from(self._starting()))
        if fails:
            runtime.start_failure = BrowserProviderError(
                "tool.browser.provider_unavailable", retryable=True
            )
        before = self._live_refs()
        runtime.start_gate.set()
        self._settle()
        self._check_ends(before)

    @rule(failing=st.booleans())
    def fail_profile_writes(self, failing: bool) -> None:
        self.store.fail_writes = failing

    @rule(gated=st.booleans())
    def gate_later_closes(self, gated: bool) -> None:
        self.close_gating = gated

    def _stopping(self) -> list[_Runtime]:
        return [
            runtime
            for runtime in self.runtimes
            if runtime.close_gated and not runtime.close_gate.is_set()
        ]

    @precondition(lambda self: bool(self._stopping()))
    @rule(data=st.data())
    def finish_close(self, data: st.DataObject) -> None:
        data.draw(st.sampled_from(self._stopping())).close_gate.set()
        self._settle()

    @precondition(lambda self: bool(self.known_refs))
    @rule(data=st.data())
    def navigate(self, data: st.DataObject) -> None:
        before = self._live_refs()
        self._launch(
            "navigate",
            self.service.navigate(data.draw(st.sampled_from(self.known_refs)), ORIGIN + "/"),
        )
        self._check_ends(before)

    @rule(data=st.data(), unknown=st.sampled_from((False, False, True)), lost=st.booleans())
    def close(self, data: st.DataObject, unknown: bool, lost: bool) -> None:
        if unknown or not self.known_refs:
            lease_ref = secrets.token_urlsafe(32)
        else:
            lease_ref = data.draw(st.sampled_from(self.known_refs))
        before = self._live_refs()
        self._launch("close", self.service.close(lease_ref), lease_ref=lease_ref, lost=lost)
        self._check_ends(before, closed_by=lease_ref)

    @rule(name=st.sampled_from(NAMES))
    def acquisition_never_arrives(self, name: str) -> None:
        # Sent, as far as the caller knows, but lost before the service read it.
        self.first_sent_under.setdefault(name, self.heard)

    @precondition(lambda self: bool(self.first_sent_under))
    @rule(data=st.data(), lost=st.booleans(), racing_start=st.booleans(), retry=st.booleans())
    def release(self, data: st.DataObject, lost: bool, racing_start: bool, retry: bool) -> None:
        # The caller releases only names it sent, under the token it sent them under.
        name = data.draw(st.sampled_from(sorted(self.first_sent_under)))
        keep = (
            data.draw(st.one_of(st.none(), st.sampled_from(self.known_refs)))
            if self.known_refs
            else None
        )
        self._release_once(name, keep, lost=lost, racing_start=racing_start)
        if retry:
            # The retry a lost or retryable answer is followed by.
            self._release_once(name, keep, lost=False, racing_start=False)

    def _release_once(self, name: str, keep: str | None, *, lost: bool, racing_start: bool) -> None:
        fenced = frozenset(
            operation.id
            for operation in self.operations
            if operation.kind == "acquire"
            and operation.name == name
            and operation.instance == self.instance
            and not operation.task.done()
        )
        service = self.service
        admitted = (
            name in self.answered_with
            or bool(fenced)
            or service._acquisition_digest(name) in service._names.seen  # noqa: SLF001
        )
        before = self._live_refs()
        if racing_start:
            # A start that finishes in the very turn the release arrives.
            for runtime in self._starting():
                runtime.start_gate.set()
        operation = self._launch(
            "release",
            service.release_acquisition(
                name, keep_lease_ref=keep, issued_under=self.first_sent_under[name]
            ),
            name=name,
            keep_lease_ref=keep,
            lost=lost,
            fenced=fenced,
            admitted=admitted,
        )
        refused_for_room = (
            operation.task.done()
            and not operation.task.cancelled()
            and isinstance(operation.task.exception(), BrowserProviderError)
            and operation.task.exception().retryable  # type: ignore[union-attr]
            and not admitted
        )
        if not refused_for_room:
            self.released_at.setdefault((self.instance, name), (self.clock[0], admitted))
            self.fenced_operations |= fenced
        self._check_ends(before, released=name, keep=keep, effective=not refused_for_room)
        if not refused_for_room:
            for model in self.leases.values():
                model.holders.discard(name)

    def _check_ends(
        self,
        before: set[str],
        *,
        closed_by: str | None = None,
        released: str | None = None,
        keep: str | None = None,
        effective: bool = True,
    ) -> None:
        """A lease ends only by its expiry, its reference, or its last holder's release."""
        after = self._live_refs()
        now = self.clock[0]
        for lease_ref in before - after:
            model = self.leases[lease_ref]
            if model.expires_at <= now or lease_ref == closed_by:
                continue
            assert released is not None and effective, f"{lease_ref} ended with no cause"
            assert model.holders <= {released}, f"release of {released} ended a held lease"
            assert not model.unnamed, f"release of {released} ended an unnamed caller's lease"
            assert keep != lease_ref, f"release of {released} ended the lease it was told to keep"
            event("a release ended the lease its last holder held")
        for lease_ref in before - after:
            self.leases[lease_ref].ended = True
            self.leases[lease_ref].holders.clear()
        if released is None or not effective:
            return
        for lease_ref in before & after:
            model = self.leases[lease_ref]
            # The last holder's release ends the lease it holds.
            assert not (
                model.holders == {released}
                and not model.unnamed
                and keep != lease_ref
                and model.expires_at > now
            ), f"release of {released} left the lease it alone held"

    @precondition(lambda self: any(not op.task.done() for op in self.operations))
    @rule(data=st.data())
    def cancel(self, data: st.DataObject) -> None:
        pending = [operation for operation in self.operations if not operation.task.done()]
        before = self._live_refs()
        data.draw(st.sampled_from(pending)).task.cancel()
        self._settle()
        self._check_ends(before)

    @rule(
        seconds=st.sampled_from(
            (1, 5 * 60, 11 * 60, MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS + 1, 2 * 3600 + 1)
        ),
        sweep=st.booleans(),
    )
    def advance(self, seconds: int, sweep: bool) -> None:
        self.clock[0] += timedelta(seconds=seconds)
        if sweep:
            before = self._live_refs()
            self._launch("sweep", self.service.sweep())
            self._check_ends(before)

    @rule()
    def restart(self) -> None:
        # The process stops: its requests end unanswered and its browsers die unsaved.
        for operation in self.operations:
            if not operation.task.done():
                operation.lost = True
                operation.task.cancel()
        for runtime in self.runtimes:
            runtime.start_gate.set()
            runtime.close_gate.set()
        self._settle()
        for runtime in self.runtimes:
            if runtime.started and not runtime.closed:
                runtime.closed = True
                runtime.killed = True
        for model in self.leases.values():
            model.ended = True
            model.holders.clear()
        self.known_refs.clear()
        self.instance += 1
        self.service = self._new_service()

    # What holds after every step.

    @invariant()
    def tables_stay_within_their_bounds(self) -> None:
        service = self.service
        assert len(service._names.seen) <= SEEN_NAMES_LIMIT  # noqa: SLF001
        assert len(service._names.remembered) <= REMEMBERED_RELEASES  # noqa: SLF001
        for state in service._leases.values():  # noqa: SLF001
            assert len(state.names) <= NAMES_PER_LEASE
            assert state.acquisitions <= state.names

    @invariant()
    def one_lease_per_profile_within_capacity(self) -> None:
        service = self.service
        assert len(service._leases) <= 1  # noqa: SLF001
        assert service._live_browsers_locked() <= MAXIMUM_LIVE_BROWSERS  # noqa: SLF001

    @invariant()
    def every_running_browser_is_accounted_for(self) -> None:
        live = {id(state.runtime) for state in self._lease_states()}
        for runtime in self.runtimes:
            if runtime.started and not runtime.stopping and not runtime.closed:
                operation = (
                    None if runtime.operation is None else self.operations[runtime.operation]
                )
                assert id(runtime) in live or (operation is not None and not operation.finished), (
                    f"browser {runtime.index} runs with no lease"
                )

    @invariant()
    def a_live_lease_runs_its_browser(self) -> None:
        for state in self.service._leases.values():  # noqa: SLF001
            runtime = state.runtime
            assert isinstance(runtime, _Runtime)
            assert not runtime.closed


@pytest.fixture(autouse=True)
def _small_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions_module, "SEEN_NAMES_LIMIT", SEEN_NAMES_LIMIT)
    monkeypatch.setattr(sessions_module, "MAXIMUM_REMEMBERED_RELEASES", REMEMBERED_RELEASES)
    monkeypatch.setattr(sessions_module, "MAXIMUM_NAMES_PER_LEASE", NAMES_PER_LEASE)


LeaseServiceMachine.TestCase.settings = settings(
    max_examples=300,
    stateful_step_count=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
test_named_leases_keep_their_guarantees = LeaseServiceMachine.TestCase
