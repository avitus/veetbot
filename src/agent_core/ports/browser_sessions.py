"""Trusted orchestration ports for hosted browser sessions and login."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol, cast, runtime_checkable
from uuid import UUID

from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAction,
    BrowserAuthenticationMode,
    BrowserAuthenticationView,
    BrowserDispatchConstraint,
    BrowserLease,
    BrowserObservation,
    BrowserObservationExpansion,
    BrowserProviderError,
    BrowserSnapshot,
)
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.tools import ToolExecutionContext

# ADR-0129: a page from the isolated service. A newer service returns the
# observation with element facts beside it; an older one, the observation.
type BrowserSessionPage = BrowserObservation | BrowserSnapshot


async def expand_browser_session(
    sessions: object, lease_ref: str, request: BrowserObservationExpansion
) -> BrowserSessionPage:
    candidate = getattr(sessions, "expand", None)
    if candidate is None:
        raise BrowserProviderError("tool.browser.action_not_allowed", retryable=False)
    expand = cast(
        Callable[[str, BrowserObservationExpansion], Awaitable[BrowserSessionPage]], candidate
    )
    return await expand(lease_ref, request)


async def extract_browser_session(
    sessions: object, lease_ref: str, request: BrowserExtractionRequest
) -> BrowserSessionPage:
    candidate = getattr(sessions, "extract", None)
    if candidate is None:
        raise BrowserProviderError("tool.browser.action_not_allowed", retryable=False)
    extract = cast(
        Callable[[str, BrowserExtractionRequest], Awaitable[BrowserSessionPage]], candidate
    )
    return await extract(lease_ref, request)


class BrowserSessionControlPlane(Protocol):
    async def acquire(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
    ) -> BrowserLease: ...

    async def navigate(self, lease_ref: str, url: str) -> BrowserSessionPage: ...

    async def observe(self, lease_ref: str) -> BrowserSessionPage: ...

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserSessionPage: ...

    async def renew(self, lease_ref: str, *, deadline_at: datetime) -> BrowserLease: ...

    async def close(self, lease_ref: str) -> None: ...


# Application-owned acquisition policy, injected by trusted composition only.
type BrowserSessionAcquirer = Callable[
    [Callable[[], Awaitable[BrowserLease]], ToolExecutionContext],
    Awaitable[BrowserLease],
]


class BrowserAuthenticationControlPlane(Protocol):
    async def begin_authentication(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        login_url: str,
        mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE,
    ) -> BrowserAuthenticationView: ...

    async def authentication_status(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView: ...

    async def cancel_authentication(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView: ...


# The response header naming the service instance that answered (ADR-0387).
BROWSER_INSTANCE_HEADER = "X-Veetbot-Browser-Instance"


@runtime_checkable
class BrowserAcquisitionReleaser(Protocol):
    """Optional: name each acquisition, and release one by that name (ADR-0387).

    The caller makes `acquisition_id`, a random value only it holds, for each
    acquisition. Releasing it closes the lease that acquisition was answered
    with, if any, and keeps an acquisition of that name still in flight from
    publishing one. `issued_under` is the instance token the caller last heard
    from when it sent the name: an unknown name sent under the instance now
    answering held nothing and is answered as released; one sent under any
    other, or under none known, may have held a lease another instance saw,
    so its save is reported as unconfirmed.
    """

    async def acquire(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        acquisition_id: str | None = None,
    ) -> BrowserLease: ...

    async def release_acquisition(
        self,
        acquisition_id: str,
        *,
        keep_lease_ref: str | None = None,
        issued_under: str | None = None,
    ) -> None: ...
