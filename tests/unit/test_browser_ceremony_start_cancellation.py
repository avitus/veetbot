"""A remote sign-in whose start is cancelled leaves no browser behind.

docs/plan/browser-automation.md, "Sessions, isolation, and provider placement":
the service admits at most three browsers (ADR-0145), and "a sign-in's browser
stops the same way, as the service's own task outside the lock, counted against
capacity with its profile reserved until it has stopped" (ADR-0387). A request
cancelled while its sign-in browser is still starting holds the only reference
to that browser, so the service must stop it: nothing else could.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_core.browser_control_plane.filesystem import FilesystemEncryptedProfileStore
from agent_core.browser_control_plane.ports import StaticProfileKeyring
from agent_core.browser_control_plane.service import HostedProfileLifecycleService
from agent_core.browser_control_plane.sessions import (
    MAXIMUM_LIVE_BROWSERS,
    HostedProfileSessionService,
)
from agent_core.domain.browser import BrowserProviderError
from agent_core.domain.errors import ConflictError
from tests.contract.support import NOW, principal
from tests.contract.test_hosted_profile_session_service_contract import (
    PROFILE_ID,
    PROVIDER_REF,
    FakeSessionRuntime,
    lease_for,
    more_profiles,
)

LOGIN_URL = "https://example.org/login"


@dataclass
class SteppedRuntime(FakeSessionRuntime):
    """A sign-in browser that waits at one step and records what was released."""

    parks_at: str | None = None
    fails_at: str | None = None
    parked: asyncio.Event = field(default_factory=asyncio.Event)
    # Set by the test to let a waiting shutdown finish.
    stop: asyncio.Event | None = None
    stopping: asyncio.Event = field(default_factory=asyncio.Event)
    close_calls: int = 0

    async def _step(self, name: str) -> None:
        if self.fails_at == name:
            raise RuntimeError("private startup diagnostic")
        if self.parks_at == name:
            self.parked.set()
            await asyncio.Event().wait()

    async def start(
        self,
        material: bytes,
        allowed_origins: tuple[str, ...],
        *,
        headed: bool,
    ) -> None:
        await super().start(material, allowed_origins, headed=headed)
        await self._step("start")

    async def open_for_sign_in(self, url: str) -> None:
        await super().open_for_sign_in(url)
        await self._step("open_for_sign_in")

    async def close(self) -> None:
        """Count as closed only when a shutdown ran to its end."""
        self.close_calls += 1
        await self._step("close")
        self.stopping.set()
        if self.stop is not None:
            await self.stop.wait()
        self.closed = True


def sign_in_service(
    tmp_path: Path, make: Callable[[int], FakeSessionRuntime]
) -> tuple[HostedProfileLifecycleService, HostedProfileSessionService, list[FakeSessionRuntime]]:
    """The hosted session service over browsers the test scripts, in start order."""
    keyring = StaticProfileKeyring(
        {"key-v1": hashlib.sha256(b"synthetic-session-key").digest()},
        current_version="key-v1",
    )
    store = FilesystemEncryptedProfileStore(tmp_path / "profiles", keyring)
    runtimes: list[FakeSessionRuntime] = []

    def runtime_factory(tenant_id: str) -> FakeSessionRuntime:
        assert tenant_id == principal().tenant_id
        runtimes.append(make(len(runtimes)))
        return runtimes[-1]

    sessions = HostedProfileSessionService(
        store,
        runtime_factory=runtime_factory,
        now=lambda: NOW,
        process_secret=b"synthetic-process-secret-with-32-bytes",
        ceremony_base_url="https://browser-login.example.test",
        sweep_sample_seconds=0,
    )
    lifecycle = HostedProfileLifecycleService(
        store,
        reference_factory=lambda: PROVIDER_REF,
        invalidate_profile=sessions.invalidate_profile,
    )
    return lifecycle, sessions, runtimes


async def eventually(condition: Callable[[], bool], seconds: float = 2.0) -> bool:
    """Whether the service's own tasks made ``condition`` true in time."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    return condition()


async def cancelled_begin(sessions: HostedProfileSessionService, parked: asyncio.Event) -> None:
    """Begin a sign-in, cancel the request once its browser waits, and see it cancelled."""
    beginning: asyncio.Task[Any] = asyncio.create_task(
        sessions.begin_authentication(PROFILE_ID, principal(), PROVIDER_REF, login_url=LOGIN_URL)
    )
    await asyncio.wait_for(parked.wait(), timeout=2)
    beginning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await beginning


@pytest.mark.parametrize("step", ["start", "open_for_sign_in"])
async def test_a_sign_in_cancelled_while_its_browser_starts_stops_that_browser(
    tmp_path: Path, step: str
) -> None:
    """Cancellation is not an ``Exception``: the failure branches never see it."""
    first = SteppedRuntime(parks_at=step)
    lifecycle, sessions, runtimes = sign_in_service(
        tmp_path, lambda index: first if index == 0 else SteppedRuntime()
    )
    await lifecycle.provision(PROFILE_ID, principal(), ("https://example.org",))

    await cancelled_begin(sessions, first.parked)

    assert await eventually(lambda: first.closed), "the abandoned sign-in browser kept running"
    assert first.close_calls == 1
    # Nothing of it stays reserved: the profile signs in again, in a new browser.
    retried = await asyncio.wait_for(
        sessions.begin_authentication(PROFILE_ID, principal(), PROVIDER_REF, login_url=LOGIN_URL),
        timeout=2,
    )
    assert retried.profile_id == PROFILE_ID
    assert len(runtimes) == 2 and not runtimes[1].closed


async def test_an_abandoned_sign_in_browser_holds_its_slot_and_profile_until_it_stops(
    tmp_path: Path,
) -> None:
    """A browser still shutting down is still running: it counts, and keeps its profile."""
    first = SteppedRuntime(parks_at="start", stop=asyncio.Event())
    lifecycle, sessions, _runtimes = sign_in_service(
        tmp_path, lambda index: first if index == 0 else SteppedRuntime()
    )
    await lifecycle.provision(PROFILE_ID, principal(), ("https://example.org",))
    others = await more_profiles(sessions, MAXIMUM_LIVE_BROWSERS)

    await cancelled_begin(sessions, first.parked)
    assert await eventually(first.stopping.is_set), "the abandoned sign-in browser kept running"

    for other in others[: MAXIMUM_LIVE_BROWSERS - 1]:
        await lease_for(sessions, other)
    with pytest.raises(BrowserProviderError) as refused:
        await lease_for(sessions, others[-1])
    assert refused.value.reason_code == "tool.browser.provider_unavailable"
    assert refused.value.retryable is True
    with pytest.raises(ConflictError):
        await sessions.begin_authentication(
            PROFILE_ID, principal(), PROVIDER_REF, login_url=LOGIN_URL
        )

    assert first.stop is not None
    first.stop.set()
    assert await eventually(lambda: first.closed)
    await asyncio.wait_for(lease_for(sessions, others[-1]), timeout=2)


async def test_revocation_waits_for_an_abandoned_sign_in_browser_to_stop(tmp_path: Path) -> None:
    """The browser loaded the stored session, so revocation answers once it is gone."""
    first = SteppedRuntime(parks_at="open_for_sign_in", stop=asyncio.Event())
    lifecycle, sessions, _runtimes = sign_in_service(tmp_path, lambda _index: first)
    await lifecycle.provision(PROFILE_ID, principal(), ("https://example.org",))

    await cancelled_begin(sessions, first.parked)
    assert await eventually(first.stopping.is_set), "the abandoned sign-in browser kept running"

    revoking = asyncio.create_task(sessions.invalidate_profile(PROFILE_ID))
    await asyncio.sleep(0.1)
    assert not revoking.done()

    assert first.stop is not None
    first.stop.set()
    await asyncio.wait_for(revoking, timeout=2)
    assert first.closed


@pytest.mark.parametrize("step", ["start", "open_for_sign_in"])
async def test_a_failed_sign_in_start_cancelled_during_its_cleanup_is_still_stopped(
    tmp_path: Path, step: str
) -> None:
    """The request's own close was cut short, so the service closes the browser again."""
    first = SteppedRuntime(fails_at=step, parks_at="close")
    lifecycle, sessions, _runtimes = sign_in_service(tmp_path, lambda _index: first)
    await lifecycle.provision(PROFILE_ID, principal(), ("https://example.org",))
    beginning: asyncio.Task[Any] = asyncio.create_task(
        sessions.begin_authentication(PROFILE_ID, principal(), PROVIDER_REF, login_url=LOGIN_URL)
    )
    await asyncio.wait_for(first.parked.wait(), timeout=2)
    # The cleanup the request began is interrupted; a later close runs to its end.
    first.parks_at = None

    beginning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await beginning

    assert await eventually(lambda: first.closed), "the abandoned sign-in browser kept running"
    assert first.close_calls == 2
