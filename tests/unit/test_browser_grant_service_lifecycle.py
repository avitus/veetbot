"""The standing-grant service refuses what the profile does not cover and pages safely.

docs/plan/browser-automation.md, "Policy, approvals, and standing grants" and
"Profile API contract": the grant surface needs ``browser.grant.read`` or
``browser.grant.write``, a grant never reaches past its profile's origins,
every mutation is idempotent, and delete is allowed only after revoke. The list
routes answer a cursor they cannot read with ``400 malformed_request``, so the
service must report every unreadable cursor as the one error the routes map.
"""

from __future__ import annotations

import base64
import json
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.application.browser_management import (
    BrowserGrantManagementService,
    BrowserUnitOfWorkFactory,
)
from agent_core.domain.agents import Principal
from agent_core.domain.browser import BrowserActionKind
from agent_core.domain.errors import AuthorizationError, ConflictError, NotFoundError
from tests.contract.support import NOW
from tests.unit.test_browser_management import (
    GRANT_ID,
    PROFILE_ID,
    FakeAuthenticationControlPlane,
    FakeUnitOfWorkFactory,
    owner,
    profile_service,
    ready_profile_generation,
)

GRANT_IDS = [UUID(int=0xD0 + index) for index in range(3)]
ALL_SCOPES = (
    "browser.profile.read",
    "browser.profile.write",
    "browser.grant.read",
    "browser.grant.write",
)


async def granting(
    ids: list[UUID] | None = None,
) -> tuple[BrowserGrantManagementService, FakeUnitOfWorkFactory, Principal]:
    """A grant service over one READY profile that allows only example.org."""

    uow = FakeUnitOfWorkFactory()
    subject = owner(*ALL_SCOPES)
    await profile_service(uow, FakeAuthenticationControlPlane()).create(
        subject, ("https://example.org",)
    )
    await ready_profile_generation(uow, subject)
    grants = BrowserGrantManagementService(
        uow_factory=cast(BrowserUnitOfWorkFactory, uow),
        clock=FixedClock(NOW),
        ids=SequenceIdFactory(ids or [GRANT_ID]),
        agent_version="agent-v1",
        policy_version="policy-v1",
    )
    return grants, uow, subject


async def create(grants: BrowserGrantManagementService, subject: Principal, **update: Any) -> UUID:
    arguments: dict[str, Any] = {
        "profile_id": PROFILE_ID,
        "allowed_origins": ("https://example.org",),
        "action_kinds": (BrowserActionKind.CLICK,),
        "element_roles": ("button",),
        "element_names": ("Continue",),
        "purpose": None,
        "starts_at": NOW,
        "expires_at": NOW + timedelta(days=7),
    }
    created = await grants.create(subject, **(arguments | update))
    return created.id


def cursor(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


async def test_a_grant_cannot_name_an_origin_its_profile_does_not_allow() -> None:
    grants, _uow, subject = await granting()

    with pytest.raises(ConflictError, match="exceeds profile scope"):
        await create(
            grants, subject, allowed_origins=("https://example.org", "https://other.example")
        )

    assert (await grants.list(subject, profile_id=PROFILE_ID)).items == []


async def test_a_repeated_create_returns_the_first_grant_and_never_changes_it() -> None:
    grants, _uow, subject = await granting()

    first = await create(grants, subject, idempotency_key="key-1")
    again = await create(grants, subject, idempotency_key="key-1")
    with pytest.raises(ConflictError, match="reused with a different grant"):
        await create(grants, subject, idempotency_key="key-1", element_names=("Next",))

    [stored] = (await grants.list(subject)).items
    assert first == again == stored.id
    assert stored.element_names == ("Continue",)


async def test_a_grant_is_deleted_only_after_it_is_revoked_and_deleting_repeats() -> None:
    grants, _uow, subject = await granting()
    grant_id = await create(grants, subject)

    with pytest.raises(ConflictError, match="revoked before deletion"):
        await grants.delete(subject, grant_id)
    assert (await grants.get(subject, grant_id)).revoked_at is None

    revoked = await grants.revoke(subject, grant_id)
    repeated = await grants.revoke(subject, grant_id)
    await grants.delete(subject, grant_id)
    await grants.delete(subject, grant_id)

    assert revoked.revoked_at == repeated.revoked_at == NOW
    with pytest.raises(NotFoundError):
        await grants.get(subject, grant_id)
    assert (await grants.list(subject)).items == []


async def test_each_grant_operation_needs_its_own_scope() -> None:
    grants, _uow, subject = await granting()
    grant_id = await create(grants, subject)
    reader = owner("browser.grant.read")
    writer = owner("browser.grant.write")

    with pytest.raises(AuthorizationError):
        await grants.revoke(reader, grant_id)
    with pytest.raises(AuthorizationError):
        await grants.delete(reader, grant_id)
    with pytest.raises(AuthorizationError):
        await grants.get(writer, grant_id)
    with pytest.raises(AuthorizationError):
        await grants.list(writer)

    assert (await grants.get(reader, grant_id)).revoked_at is None


async def test_grant_pages_follow_the_cursor_to_the_end_without_repeats() -> None:
    grants, _uow, subject = await granting(GRANT_IDS)
    created = [await create(grants, subject) for _ in GRANT_IDS]

    seen: list[UUID] = []
    next_cursor: str | None = None
    for _page in range(len(created)):
        page = await grants.list(subject, limit=1, cursor=next_cursor)
        seen.extend(item.id for item in page.items)
        next_cursor = page.next_cursor
        if next_cursor is None:
            break

    assert next_cursor is None
    assert sorted(seen, key=str) == sorted(created, key=str)
    assert len(set(seen)) == len(created)


UNREADABLE_CURSORS = {
    "not_base64_json": "not-a-cursor",
    "not_an_object": cursor([]),
    "missing_id": cursor({"created_at": "2026-08-19T12:00:00+00:00"}),
    "extra_key": cursor(
        {"created_at": "2026-08-19T12:00:00+00:00", "id": str(GRANT_ID), "limit": 500}
    ),
    "naive_time": cursor({"created_at": "2026-08-19T12:00:00", "id": str(GRANT_ID)}),
    "time_is_a_number": cursor({"created_at": 5, "id": str(GRANT_ID)}),
    "id_is_not_a_uuid": cursor({"created_at": "2026-08-19T12:00:00+00:00", "id": "grant"}),
    "id_is_a_number": cursor({"created_at": "2026-08-19T12:00:00+00:00", "id": 123}),
    "id_is_a_list": cursor({"created_at": "2026-08-19T12:00:00+00:00", "id": []}),
    "id_is_null": cursor({"created_at": "2026-08-19T12:00:00+00:00", "id": None}),
}


@pytest.mark.parametrize("case", sorted(UNREADABLE_CURSORS))
async def test_an_unreadable_cursor_is_one_malformed_error_for_grants_and_profiles(
    case: str,
) -> None:
    """The routes turn only ``ValueError`` into ``400 malformed_request``."""

    grants, uow, subject = await granting()
    profiles = profile_service(uow, FakeAuthenticationControlPlane())

    with pytest.raises(ValueError, match="browser cursor is malformed"):
        await grants.list(subject, cursor=UNREADABLE_CURSORS[case])
    with pytest.raises(ValueError, match="browser cursor is malformed"):
        await profiles.list(subject, cursor=UNREADABLE_CURSORS[case])
