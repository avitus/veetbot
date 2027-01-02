"""A standing browser grant's whole life over the public HTTP API.

docs/plan/browser-automation.md, "Policy, approvals, and standing grants" and
"Profile API contract", with the route table in
docs/plan/http-api-and-streaming.md: creation is the explicit approval surface
and never reaches past the profile's origins; every mutation is idempotent;
lists page by an opaque cursor and answer one they cannot read with
``400 malformed_request``; delete is allowed only after revoke; and
cross-principal access is ``404``. The real services run behind the real
routes, on the in-memory composition.
"""

from __future__ import annotations

import base64
import json
from datetime import timedelta
from typing import Any
from uuid import UUID

from agent_core.bootstrap import build
from agent_core.domain.agents import Principal
from agent_core.domain.browser import BrowserProfileStatus
from agent_core.policy.scopes import PLATFORM_SCOPES
from tests.contract.support import NOW
from tests.contract.test_browser_profile_repository_contract import profile
from tests.integration.journey_support import api_client
from tests.integration.m2_support import memory_settings

PROFILE_ID = UUID(int=0xB0C)
ORIGIN = "https://example.org"


def grant(**update: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "profile_id": str(PROFILE_ID),
        "allowed_origins": [ORIGIN],
        "action_kinds": ["click"],
        "element_roles": ["button"],
        "element_names": ["Continue"],
        "purpose": "daily lesson",
        "starts_at": NOW.isoformat(),
        "expires_at": (NOW + timedelta(days=1)).isoformat(),
    }
    return body | update


def cursor(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


async def test_a_standing_grant_is_created_paged_revoked_and_deleted_over_http() -> None:
    stranger = Principal(
        tenant_id="local", principal_id="someone-else", roles={"user"}, scopes=set(PLATFORM_SCOPES)
    )
    async with build(settings=memory_settings(), storage="memory") as app:
        async with app.uow_factory() as uow:
            await uow.browser_profiles.create(
                profile(profile_id=PROFILE_ID, owner=app.principal).model_copy(
                    update={"status": BrowserProfileStatus.READY}
                )
            )
        async with api_client(app) as owner:
            # Creation: inside the profile's origins only, and idempotent.
            outside = await owner.post(
                "/v1/browser-grants",
                json=grant(allowed_origins=[ORIGIN, "https://other.example"]),
                headers={"Idempotency-Key": "outside"},
            )
            assert outside.status_code == 409, outside.text
            created = []
            for index in range(3):
                response = await owner.post(
                    "/v1/browser-grants",
                    json=grant(),
                    headers={"Idempotency-Key": f"grant-{index}"},
                )
                assert response.status_code == 201, response.text
                created.append(response.json()["id"])
            replayed = await owner.post(
                "/v1/browser-grants", json=grant(), headers={"Idempotency-Key": "grant-0"}
            )
            assert (replayed.status_code, replayed.json()["id"]) == (201, created[0])
            assert len(set(created)) == 3

            # Paging: one grant a page, each exactly once, then no cursor.
            seen: list[str] = []
            params: dict[str, str | int] = {"limit": 1, "profile_id": str(PROFILE_ID)}
            for _page in created:
                page = (await owner.get("/v1/browser-grants", params=params)).json()
                seen.extend(item["id"] for item in page["items"])
                if page["next_cursor"] is None:
                    break
                params["cursor"] = page["next_cursor"]
            assert page["next_cursor"] is None
            assert sorted(seen) == sorted(created)

            # A cursor the service cannot read is the client's error on both lists.
            for unreadable in (
                "not-a-cursor",
                cursor({"created_at": NOW.isoformat(), "id": 123}),
                cursor({"created_at": "yesterday", "id": created[0]}),
            ):
                for path in ("/v1/browser-grants", "/v1/browser-profiles"):
                    refused = await owner.get(path, params={"cursor": unreadable})
                    assert refused.status_code == 400, (path, unreadable, refused.text)
                    assert refused.json()["error"]["code"] == "malformed_request"

            # Delete only after revoke; both repeat safely.
            target = f"/v1/browser-grants/{created[0]}"
            early = await owner.delete(target)
            assert (early.status_code, early.json()["error"]["code"]) == (409, "conflict")
            assert (await owner.get(target)).json()["revoked_at"] is None
            revoked = await owner.post(f"{target}/revoke")
            again = await owner.post(f"{target}/revoke")
            assert revoked.status_code == again.status_code == 200
            assert revoked.json()["revoked_at"] == again.json()["revoked_at"] is not None
            assert (await owner.delete(target)).status_code == 204
            assert (await owner.delete(target)).status_code == 204
            assert (await owner.get(target)).status_code == 404
            remaining = (await owner.get("/v1/browser-grants")).json()["items"]
            assert sorted(item["id"] for item in remaining) == sorted(created[1:])

        # Another principal sees none of it and cannot end it.
        async with api_client(app, principal=stranger) as other:
            kept = f"/v1/browser-grants/{created[1]}"
            assert (await other.get(kept)).status_code == 404
            assert (await other.post(f"{kept}/revoke")).status_code == 404
            assert (await other.get("/v1/browser-grants")).json()["items"] == []
            refused = await other.post(
                "/v1/browser-grants", json=grant(), headers={"Idempotency-Key": "theirs"}
            )
            assert refused.status_code == 404
        async with api_client(app) as owner:
            assert (await owner.get(kept)).json()["revoked_at"] is None


async def test_a_new_chat_binds_only_the_callers_own_ready_login_over_http() -> None:
    """``POST /v1/sessions`` with ``browser_profile_id`` "requires
    ``browser.profile.read``; the service re-reads the profile under the request
    principal and accepts only ``READY``" (Profile API contract)."""

    waiting = UUID(int=0xB0D)
    stranger = Principal(
        tenant_id="local", principal_id="someone-else", roles={"user"}, scopes=set(PLATFORM_SCOPES)
    )
    async with build(settings=memory_settings(), storage="memory") as app:
        unread = app.principal.model_copy(
            update={"scopes": set(app.principal.scopes) - {"browser.profile.read"}}
        )
        async with app.uow_factory() as uow:
            await uow.browser_profiles.create(
                profile(profile_id=PROFILE_ID, owner=app.principal).model_copy(
                    update={"status": BrowserProfileStatus.READY}
                )
            )
            await uow.browser_profiles.create(profile(profile_id=waiting, owner=app.principal))

        def chat(profile_id: UUID, **metadata: str) -> dict[str, Any]:
            return {
                "agent_id": "general",
                "metadata": metadata,
                "browser_profile_id": str(profile_id),
            }

        async with api_client(app, principal=stranger) as other:
            foreign = await other.post("/v1/sessions", json=chat(PROFILE_ID))
            assert (foreign.status_code, foreign.json()["error"]["code"]) == (404, "not_found")
            assert (await other.get("/v1/sessions")).json()["items"] == []
        async with api_client(app, principal=unread) as limited:
            unscoped = await limited.post("/v1/sessions", json=chat(PROFILE_ID))
            assert unscoped.status_code == 403, unscoped.text
            assert unscoped.json()["error"]["code"] == "authorization_error"
        async with api_client(app) as owner:
            not_ready = await owner.post("/v1/sessions", json=chat(waiting))
            assert not_ready.status_code == 409, not_ready.text
            assert not_ready.json()["error"]["code"] == "invalid_state_transition"
            unknown = await owner.post("/v1/sessions", json=chat(UUID(int=0xBAD)))
            assert unknown.status_code == 404
            forged = await owner.post(
                "/v1/sessions",
                json={"agent_id": "general", "metadata": {"browser_profile_id": str(PROFILE_ID)}},
            )
            assert (forged.status_code, forged.json()["error"]["code"]) == (
                400,
                "malformed_request",
            )
            # Every refusal above left no chat behind.
            assert (await owner.get("/v1/sessions")).json()["items"] == []

            bound = await owner.post("/v1/sessions", json=chat(PROFILE_ID, topic="statements"))
            assert bound.status_code == 201, bound.text
            assert bound.json()["metadata"] == {
                "topic": "statements",
                "browser_profile_id": str(PROFILE_ID),
            }
            listed = (await owner.get("/v1/sessions")).json()["items"]
            assert [item["id"] for item in listed] == [bound.json()["id"]]
