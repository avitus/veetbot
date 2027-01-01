"""A sign-in outcome is recorded only for the ceremony and profile it belongs to.

docs/plan/browser-automation.md, "Profile control-plane contract" and "User-
controlled authentication ceremony": the application records the isolated
service's verdict for one ceremony of one profile, a revoked profile starts no
ceremony, and a verified sign-in stays recorded whatever happens to the work
that was waiting for it.
"""

from __future__ import annotations

import logging
from typing import cast
from uuid import UUID

import pytest

from agent_core.adapters.browser.profiles import InMemoryBrowserProfileControlPlane
from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.application.browser_management import (
    BrowserProfileManagementService,
    BrowserUnitOfWorkFactory,
)
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAuthenticationStatus,
    BrowserAuthenticationView,
    BrowserProfileStatus,
)
from agent_core.domain.errors import ConflictError
from tests.contract.support import NOW
from tests.unit.test_browser_management import (
    CEREMONY_ID,
    PROFILE_ID,
    FakeAuthenticationControlPlane,
    FakeUnitOfWorkFactory,
    owner,
    profile_service,
)

SUBJECT = ("browser.profile.read", "browser.profile.write")


class AnotherCeremony(FakeAuthenticationControlPlane):
    """A service that answers a status read with some other ceremony's verdict."""

    async def authentication_status(
        self, ceremony_id: UUID, owner: Principal
    ) -> BrowserAuthenticationView:
        return await super().authentication_status(UUID(int=0xBAD), owner)


@pytest.mark.parametrize("reply", ["another_profile", "another_ceremony"])
@pytest.mark.parametrize("operation", ["status", "cancel"])
async def test_a_verdict_about_another_ceremony_or_profile_records_nothing(
    operation: str, reply: str
) -> None:
    uow = FakeUnitOfWorkFactory()
    authentication = (
        AnotherCeremony() if reply == "another_ceremony" else FakeAuthenticationControlPlane()
    )
    service = profile_service(uow, authentication)
    subject = owner(*SUBJECT)
    await service.create(subject, ("https://example.org",))
    await service.begin_authentication(subject, PROFILE_ID, login_url="https://example.org/login")
    authentication.status = BrowserAuthenticationStatus.READY
    if reply == "another_profile":
        authentication.profile_id = UUID(int=0xBAD)

    with pytest.raises(ConflictError, match="response identity changed"):
        if operation == "status":
            await service.authentication_status(subject, CEREMONY_ID)
        else:
            await service.cancel_authentication(subject, CEREMONY_ID)

    ceremony = await uow.uow.browser_authentications.get(CEREMONY_ID, subject)
    profile = await uow.uow.browser_profiles.get(PROFILE_ID, subject)
    assert ceremony.status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    assert profile.status is BrowserProfileStatus.AUTHENTICATION_REQUIRED


async def test_a_revoked_profile_starts_no_sign_in() -> None:
    uow = FakeUnitOfWorkFactory()
    authentication = FakeAuthenticationControlPlane()
    service = profile_service(uow, authentication)
    subject = owner(*SUBJECT)
    await service.create(subject, ("https://example.org",))
    await service.revoke(subject, PROFILE_ID)

    with pytest.raises(ConflictError, match="cannot authenticate"):
        await service.begin_authentication(
            subject, PROFILE_ID, login_url="https://example.org/login"
        )

    assert authentication.begun_modes == []
    assert await uow.uow.browser_authentications.list(subject, profile_id=PROFILE_ID) == []


@pytest.mark.parametrize("fails", [False, True])
async def test_a_verified_sign_in_stays_recorded_when_the_waiting_work_cannot_resume(
    fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    resumed: list[tuple[str, UUID]] = []

    async def resume(principal: Principal, profile_id: UUID) -> None:
        resumed.append((principal.principal_id, profile_id))
        if fails:
            raise RuntimeError("private continuation detail")

    uow = FakeUnitOfWorkFactory()
    authentication = FakeAuthenticationControlPlane()
    service = BrowserProfileManagementService(
        uow_factory=cast(BrowserUnitOfWorkFactory, uow),
        lifecycle=InMemoryBrowserProfileControlPlane(),
        authentications=authentication,
        clock=FixedClock(NOW),
        ids=SequenceIdFactory([PROFILE_ID]),
        on_verified=resume,
    )
    subject = owner(*SUBJECT)
    await service.create(subject, ("https://example.org",))
    await service.begin_authentication(subject, PROFILE_ID, login_url="https://example.org/login")
    authentication.status = BrowserAuthenticationStatus.NEEDS_USER
    await service.authentication_status(subject, CEREMONY_ID)
    assert resumed == []

    authentication.status = BrowserAuthenticationStatus.READY
    with caplog.at_level(logging.WARNING):
        verified = await service.authentication_status(subject, CEREMONY_ID)

    profile = await uow.uow.browser_profiles.get(PROFILE_ID, subject)
    assert verified.status is BrowserAuthenticationStatus.READY
    assert profile.status is BrowserProfileStatus.READY
    assert resumed == [(subject.principal_id, PROFILE_ID)]
    assert ("Browser continuation deferred (RuntimeError)" in caplog.text) is fails
    assert "private continuation detail" not in caplog.text


@pytest.mark.parametrize("seconds", [0.0, -1.0, float("inf"), float("nan")])
@pytest.mark.parametrize(
    "timeout", ["authentication_timeout_seconds", "authentication_lock_timeout_seconds"]
)
def test_a_sign_in_timeout_must_be_positive_and_finite(timeout: str, seconds: float) -> None:
    with pytest.raises(ValueError, match="must be positive and finite"):
        BrowserProfileManagementService(
            uow_factory=cast(BrowserUnitOfWorkFactory, FakeUnitOfWorkFactory()),
            lifecycle=InMemoryBrowserProfileControlPlane(),
            authentications=FakeAuthenticationControlPlane(),
            clock=FixedClock(NOW),
            ids=SequenceIdFactory([PROFILE_ID]),
            **{timeout: seconds},  # type: ignore[arg-type]
        )
