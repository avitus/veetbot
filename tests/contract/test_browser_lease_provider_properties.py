"""Random interleavings of a hosted provider's owed releases, end to end (ADR-0387).

A Hypothesis state machine drives one `HostedBrowserProvider` through the real
hosted-session client and the real profile service app, over a transport that
can drop any answer after the service acted on it. Tool calls time out while
their browser starts, answers are lost, runs end, upkeep and cleanup run, time
passes and the service restarts. The machine checks the guarantees ADR-0387
states for the worker:

- cleaning up an earlier name never ends the lease the attempt adopted;
- no name hears two final answers: once released or reported, it is settled;
- once every run has ended and cleanup has run, the service holds nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from agent_core.adapters.browser.hosted_provider import HostedBrowserProvider
from agent_core.adapters.browser.hosted_sessions import HostedBrowserSessionControlPlane
from agent_core.adapters.credentials import MappingCredentialResolver
from agent_core.browser_control_plane.api import create_profile_service_app
from agent_core.browser_control_plane.service import HostedProfileLifecycleService
from agent_core.browser_control_plane.sessions import HostedProfileSessionService
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS,
    BrowserLease,
    BrowserProfile,
    BrowserProfileStatus,
    BrowserProviderError,
    BrowserRunState,
)
from agent_core.domain.credentials import SecretValue
from agent_core.domain.tools import ToolExecutionContext
from tests.contract.support import NOW, principal, tool_context
from tests.contract.test_browser_lease_service_properties import (
    ORIGIN,
    PROFILE_ID,
    PROVIDER_REF,
    _MemoryStore,
    _Runtime,
)

AUTHORIZATION = "synthetic-property-service-authorization"
BASE_URL = "https://profiles.property.example"
RUNS = (UUID(int=0xA101), UUID(int=0xA102))


class _LossyTransport(httpx.AsyncBaseTransport):
    """The service app in process; an answer can be dropped after it acted."""

    def __init__(self, app: Any) -> None:
        self.inner = httpx.ASGITransport(app=app)
        self.generation = 0
        # How many of each route's next answers, by its verb, are lost.
        self.lose: dict[str, int] = {}
        # The generation of the instance that issued each lease, answered or not.
        self.issued: dict[str, int] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        generation = self.generation
        response = await self.inner.handle_async_request(request)
        await response.aread()
        verb = request.url.path.rsplit(":", 1)[-1]
        if verb == "acquire" and response.status_code == 200:
            self.issued[response.json()["lease_ref"]] = generation
        if self.lose.get(verb) or generation != self.generation:
            # Lost on its way back, or answered by an instance since stopped.
            if self.lose.get(verb):
                self.lose[verb] -= 1
            raise httpx.ReadError("the answer was lost", request=request)
        return response


class _RecordingClient(HostedBrowserSessionControlPlane):
    """The hosted client, recording every final answer each name heard."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.settled: dict[str, str] = {}
        self.sent_after_settled: list[str] = []
        self.sent_names: list[str] = []

    async def acquire(self, *args: Any, acquisition_id: str | None = None, **kwargs: Any) -> Any:
        if acquisition_id is not None:
            self.sent_names.append(acquisition_id)
        return await super().acquire(*args, acquisition_id=acquisition_id, **kwargs)

    async def release_acquisition(self, acquisition_id: str, **kwargs: Any) -> None:
        if acquisition_id in self.settled:
            self.sent_after_settled.append(acquisition_id)
        event(
            "an owed release was sent"
            + (", keeping the adopted lease" if kwargs.get("keep_lease_ref") else "")
        )
        try:
            await super().release_acquisition(acquisition_id, **kwargs)
        except BrowserProviderError as error:
            if not error.retryable:
                self.settled[acquisition_id] = error.reason_code
            raise
        self.settled[acquisition_id] = "released"


@dataclass
class _Call:
    task: asyncio.Task[Any]
    kind: str
    finished: bool = False


class LeaseProviderMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.Runner()
        self.clock = [NOW]
        self.store = _MemoryStore()
        self.runtimes: list[_Runtime] = []
        self.hold_starts = False
        self.runs = dict.fromkeys(RUNS, BrowserRunState.RUNNING)
        self.calls: list[_Call] = []
        # The lease the provider adopted, with the instance that issued it.
        self.adopted: tuple[str, int] | None = None
        self.service = self._new_service()
        self.transport = _LossyTransport(self._app())
        self.http = httpx.AsyncClient(transport=self.transport, base_url=BASE_URL)
        self.client = _RecordingClient(
            base_url=BASE_URL,
            credentials=MappingCredentialResolver({"browser_profile_control_plane": AUTHORIZATION}),
            client=self.http,
        )
        self.provider = HostedBrowserProvider(
            principal=principal(),
            profile_id=PROFILE_ID,
            allowed_origins=(ORIGIN,),
            profiles=self._profile,
            sessions=self.client,
            now=lambda: self.clock[0],
            run_state=self._run_state,
            acquire_session=self._retry_once,
        )

    def _new_service(self) -> HostedProfileSessionService:
        def runtime_factory(tenant_id: str) -> _Runtime:
            del tenant_id
            runtime = _Runtime(len(self.runtimes), None, close_gated=False)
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

    def _app(self) -> Any:
        lifecycle = HostedProfileLifecycleService(
            self.store,  # type: ignore[arg-type]
            reference_factory=lambda: PROVIDER_REF,
            invalidate_profile=self.service.invalidate_profile,
        )
        return create_profile_service_app(
            lifecycle,
            SecretValue(AUTHORIZATION),
            sessions=self.service,
            sweep_interval_seconds=0,
        )

    async def _profile(self, owner: Principal, profile_id: UUID) -> BrowserProfile:
        del owner
        return BrowserProfile(
            id=profile_id,
            tenant_id=principal().tenant_id,
            principal_id=principal().principal_id,
            provider_name="hosted-isolated",
            provider_ref=PROVIDER_REF,
            allowed_origins=(ORIGIN,),
            status=BrowserProfileStatus.READY,
            generation=1,
            encryption_key_version="key-v1",
            created_at=NOW,
            updated_at=NOW,
        )

    async def _run_state(self, run_id: UUID) -> BrowserRunState:
        return self.runs.get(run_id, BrowserRunState.ENDED)

    @staticmethod
    async def _retry_once(
        acquire: Callable[[], Awaitable[BrowserLease]], context: ToolExecutionContext
    ) -> BrowserLease:
        # The ADR-0177 policy repeats a retryable acquisition under the same name.
        del context
        try:
            return await acquire()
        except BrowserProviderError as error:
            if not error.retryable:
                raise
            return await acquire()

    def teardown(self) -> None:
        try:
            self._drain()
        finally:
            for call in self.calls:
                call.task.cancel()
            self._settle()
            self.loop.run(self.http.aclose())
            self.loop.close()

    # The event loop.

    def _launch(self, kind: str, coroutine: Coroutine[Any, Any, Any]) -> _Call:
        async def start() -> asyncio.Task[Any]:
            return asyncio.create_task(coroutine)

        call = _Call(self.loop.run(start()), kind)
        self.calls.append(call)
        self._settle()
        return call

    def _settle(self) -> None:
        async def spin() -> None:
            for _ in range(200):
                await asyncio.sleep(0)
                self._note_adopted()

        self.loop.run(spin())
        for call in self.calls:
            if call.task.done() and not call.finished:
                call.finished = True
                if call.task.cancelled():
                    continue
                error = call.task.exception()
                event(f"{call.kind}: {self._outcome(error)}")
                if error is not None and not isinstance(error, BrowserProviderError):
                    raise AssertionError(f"{call.kind} raised {error!r}") from error

    @staticmethod
    def _outcome(error: BaseException | None) -> str:
        if error is None:
            return "answered"
        if isinstance(error, BrowserProviderError):
            return error.reason_code + (" (retryable)" if error.retryable else "")
        return type(error).__name__

    def _note_adopted(self) -> None:
        lease = self.provider._lease  # noqa: SLF001 - the oracle reads the truth
        if lease is None:
            self.adopted = None
        elif self.adopted is None or self.adopted[0] != lease.lease_ref:
            # A late answer can be adopted after the instance that issued it stopped.
            issued_by = self.transport.issued.get(lease.lease_ref, self.transport.generation)
            self.adopted = (lease.lease_ref, issued_by)

    def _starting(self) -> list[_Runtime]:
        return [runtime for runtime in self.runtimes if runtime.starting]

    def _idle(self) -> bool:
        return all(call.task.done() for call in self.calls)

    # Operations.

    @precondition(lambda self: self._idle())
    @rule(
        run=st.sampled_from(RUNS),
        attempt=st.sampled_from((1, 1, 2)),
        hold_start=st.booleans(),
        cut=st.booleans(),
        use=st.booleans(),
        lost=st.sampled_from((0, 0, 1, 2)),
    )
    def call(
        self, run: UUID, attempt: int, hold_start: bool, cut: bool, use: bool, lost: int
    ) -> None:
        if self.provider._owed.uncertain is not None:  # noqa: SLF001
            event("a call follows an unanswered acquisition")
        """One browser tool call; `cut` ends it, as its timeout does, mid-acquisition.

        `lost` of its acquisition's answers are dropped: two lose the retry too.
        """
        self.hold_starts = hold_start
        if lost:
            self.transport.lose["acquire"] = lost
        context = replace(
            tool_context(),
            run_id=run,
            attempt_number=attempt,
            deadline_at=self.clock[0] + timedelta(seconds=30),
        )

        async def tool_call() -> None:
            await self.provider.bind_execution(context)
            if use:
                await self.provider.navigate(ORIGIN + "/")

        call = self._launch("call", tool_call())
        if cut and not call.task.done():
            call.task.cancel()
            self._settle()

    @precondition(lambda self: bool(self._starting()))
    @rule(data=st.data(), fails=st.booleans())
    def finish_start(self, data: st.DataObject, fails: bool) -> None:
        runtime = data.draw(st.sampled_from(self._starting()))
        if fails:
            runtime.start_failure = BrowserProviderError(
                "tool.browser.provider_unavailable", retryable=True
            )
        runtime.start_gate.set()
        self._settle()

    @rule(
        verb=st.sampled_from(("acquire", "acquire", "release-acquisition", "close")),
        count=st.sampled_from((1, 2)),
    )
    def lose_next_answers(self, verb: str, count: int) -> None:
        self.transport.lose[verb] = count

    @rule(run=st.sampled_from(RUNS))
    def end_run(self, run: UUID) -> None:
        self.runs[run] = BrowserRunState.ENDED

    @precondition(lambda self: self._idle())
    @rule(run=st.sampled_from(RUNS))
    def release_run(self, run: UUID) -> None:
        self._launch("release_run", self.provider.release_run(run))

    @precondition(lambda self: self._idle())
    @rule()
    def maintain(self) -> None:
        provider = self.provider
        if provider._lease is not None and (provider._owed.unreleased or provider._owed.uncertain):  # noqa: SLF001
            event("upkeep owes a release while it holds a lease")
        self._launch("maintain", self.provider.maintain_leases())

    @precondition(lambda self: self._idle())
    @rule()
    def close(self) -> None:
        self._launch("close", self.provider.close())

    @rule(seconds=st.sampled_from((1, 61, 11 * 60, MAXIMUM_BROWSER_LEASE_LIFETIME_SECONDS + 1)))
    def advance(self, seconds: int) -> None:
        self.clock[0] += timedelta(seconds=seconds)

    @rule()
    def restart(self) -> None:
        """The service process stops; a new one, with a new token, answers next."""
        self.transport.generation += 1
        for runtime in self.runtimes:
            runtime.start_failure = BrowserProviderError(
                "tool.browser.provider_unavailable", retryable=True
            )
            runtime.start_gate.set()
        self._settle()
        for runtime in self.runtimes:
            if runtime.started and not runtime.closed:
                runtime.closed = True
                runtime.killed = True
        self.service = self._new_service()
        self.transport.inner = httpx.ASGITransport(app=self._app())

    # What holds after every step.

    @invariant()
    def the_adopted_lease_stays_open(self) -> None:
        lease = self.provider._lease  # noqa: SLF001
        if lease is None or self.adopted is None or self.adopted[1] != self.transport.generation:
            return
        if lease.expires_at <= self.clock[0]:
            return
        live = {state.lease_ref for state in self.service._leases.values()}  # noqa: SLF001
        assert lease.lease_ref in live, "cleanup ended the lease the attempt adopted"

    @invariant()
    def no_name_is_settled_twice(self) -> None:
        assert not self.client.sent_after_settled, (
            f"a release was sent after its final answer: {self.client.sent_after_settled}"
        )

    # Once every run has ended, cleanup leaves the service holding nothing.

    def _drain(self) -> None:
        for runtime in self.runtimes:
            runtime.start_gate.set()
        self.transport.lose.clear()
        self._settle()
        for run in RUNS:
            self.runs[run] = BrowserRunState.ENDED
        for _ in range(3):
            for run in RUNS:
                self._launch("release_run", self.provider.release_run(run))
            self._launch("close", self.provider.close())
            self._launch("maintain", self.provider.maintain_leases())
        # An expired lease is the service's own to discard, at its next sweep.
        live = [
            state
            for state in self.service._leases.values()  # noqa: SLF001
            if state.expires_at > self.clock[0]
        ]
        assert not live, f"the service still holds {len(live)} lease after cleanup"
        provider = self.provider
        assert not provider._unclosed, "a close by reference is still owed"  # noqa: SLF001
        assert provider._pending is None  # noqa: SLF001
        assert provider._owed.uncertain is None  # noqa: SLF001
        assert not provider._owed.unreleased, "a release is still owed"  # noqa: SLF001
        expired = {
            id(state.runtime)
            for state in self.service._leases.values()  # noqa: SLF001
        }
        for runtime in self.runtimes:
            assert not runtime.started or runtime.closed or id(runtime) in expired, (
                f"browser {runtime.index} still runs"
            )
        # The service's own sweep then discards what expired, and its browsers.
        if self.service._leases:  # noqa: SLF001
            event("an expired lease waited for the service's sweep")
        self._launch("sweep", self.service.sweep())
        self._settle()
        remaining = list(self.service._leases.values())  # noqa: SLF001
        assert not remaining, f"the service kept {len(remaining)} expired lease after its sweep"
        for runtime in self.runtimes:
            assert not runtime.started or runtime.closed, (
                f"browser {runtime.index} still runs after the sweep"
            )


LeaseProviderMachine.TestCase.settings = settings(
    max_examples=250,
    stateful_step_count=30,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
test_owed_releases_keep_their_guarantees = LeaseProviderMachine.TestCase
