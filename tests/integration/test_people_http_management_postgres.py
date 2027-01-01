"""The owner adds, renames, merges and forgets people over HTTP, on PostgreSQL.

Guards docs/plan/people-and-relationships.md "HTTP routes" and the write rules
under it (`Idempotency-Key`, `expected_revision`, explicit ceiling, previews
applied without broadening), and docs/plan/http-api-and-streaming.md
"Milestone 28 People routes". The in-memory People gates prove each route
alone and the chat journeys in `test_people_runtime_postgres_m28.py` cover the
read-only tools. This journey is the owner's side of the People list: every
write goes through the public routes to the PostgreSQL stores, the composition
restarts, and the next chat's People tool sees the repaired list.

- a write without a ceiling or an `Idempotency-Key`, or with an undeclared
  field, is refused; an exact retry returns the same person and a reused key
  with different content is a conflict that adds nobody;
- a rename names the revision it saw: a stale one is a conflict that changes
  nothing;
- a merge is previewed and then applied, the duplicate leaves the list and the
  survivor answers to the name the duplicate was added under;
- forgetting is a preview and an idempotent apply whose receipt outlives the
  person, names nobody, and is readable after a restart;
- a caller with only `people.read` cannot write and another principal's
  people are absent;
- after the restart a chat that looks the forgotten person up finds no one,
  and finds the merged person under the duplicate's confirmed name.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from agent_core.adapters.determinism import FixedClock, SystemClock
from agent_core.bootstrap import Composition, build
from agent_core.config import Settings
from agent_core.domain.agents import Principal
from agent_core.domain.messages import (
    FakeModelScript,
    ScriptedToolCall,
    ScriptedTurn,
    StopReason,
)
from agent_core.domain.runs import RunStatus
from agent_core.policy.scopes import PLATFORM_SCOPES
from agent_core.runtime.worker import DurableWorker
from tests.integration.journey_support import api_client
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 20, 17, 0, tzinfo=UTC)
CEILING = {"ceiling": "sensitive"}
FORGOTTEN = "Samira Okonkwo-Vance"
SURVIVOR = "Alexandra Whitcombe"
DUPLICATE = "Lexie Whitcombe"
# The name the duplicate was first added under: an owner-confirmed identifier.
ADDED_AS = "Lexi Whitcomb"


def _settings() -> Settings:
    return replace(database_settings(), people_enabled=True)


async def _write(
    client: httpx.AsyncClient, method: str, path: str, key: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.request(
        method, path, params=CEILING, json=body, headers={"Idempotency-Key": key}
    )


async def _directory(client: httpx.AsyncClient, *states: str) -> dict[str, dict[str, Any]]:
    """The People list by name; the app lists active and provisional people (ADR-0121)."""
    listed = await client.get(
        "/v1/people", params={**CEILING, "state": list(states or ("active", "provisional"))}
    )
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "private, no-store"
    return {item["display_name"]: item for item in listed.json()["items"]}


async def _names(client: httpx.AsyncClient) -> list[str]:
    return sorted(await _directory(client))


async def _run_on_wall_clock(composition: Composition, worker_id: str) -> None:
    """Tool deadlines heartbeat on the domain clock; a fixed one would expire them."""
    worker = DurableWorker(
        uow_factory=composition.uow_factory,
        executor=composition.executor,
        clock=SystemClock(),
        worker_id=worker_id,
    )
    assert await worker.run_once()


def _search(name: str, call_id: str) -> ScriptedTurn:
    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(name="people.search", arguments={"text": name}, call_id=call_id)
        ],
        stop_reason=StopReason.TOOL_USE,
    )


async def test_the_owner_adds_renames_merges_and_forgets_people_across_a_restart() -> None:
    clock = FixedClock(NOW)
    async with (
        build(settings=_settings(), storage="postgres", clock=clock) as app,
        api_client(app) as client,
    ):
        # The Add person sheet anchors its audit trail in a session of its own.
        anchor = await client.post(
            "/v1/sessions",
            json={"agent_id": "general", "metadata": {"purpose": "people-management"}},
        )
        assert anchor.status_code == 201, anchor.text
        session_id = anchor.json()["id"]

        def named(name: str) -> dict[str, Any]:
            return {"session_id": session_id, "display_name": name}

        # Every malformed write is refused before anyone is added.
        assert (await client.get("/v1/people")).status_code == 400
        assert (
            await client.post("/v1/people", params=CEILING, json=named(SURVIVOR))
        ).status_code == 400
        undeclared = await _write(
            client, "POST", "/v1/people", "undeclared", named(SURVIVOR) | {"authority": "system"}
        )
        assert undeclared.status_code == 400, undeclared.text
        assert await _names(client) == []

        created = await _write(client, "POST", "/v1/people", "add-survivor", named(SURVIVOR))
        assert created.status_code == 200, created.text
        survivor = created.json()
        assert not {"tenant_id", "principal_id", "request_hash"} & survivor.keys()
        retried = await _write(client, "POST", "/v1/people", "add-survivor", named(SURVIVOR))
        assert retried.status_code == 200 and retried.json() == survivor
        reused = await _write(client, "POST", "/v1/people", "add-survivor", named("Someone else"))
        assert reused.status_code == 409, reused.text
        duplicate = (
            await _write(client, "POST", "/v1/people", "add-duplicate", named(ADDED_AS))
        ).json()
        forgotten = (
            await _write(client, "POST", "/v1/people", "add-forgotten", named(FORGOTTEN))
        ).json()
        assert await _names(client) == sorted([SURVIVOR, ADDED_AS, FORGOTTEN])

        # A rename is bound to the revision the owner saw.
        stale = await _write(
            client,
            "PATCH",
            f"/v1/people/{duplicate['id']}",
            "rename-stale",
            {"session_id": session_id, "expected_revision": 7, "display_name": DUPLICATE},
        )
        assert stale.status_code == 409, stale.text
        assert await _names(client) == sorted([SURVIVOR, ADDED_AS, FORGOTTEN])
        renamed = await _write(
            client,
            "PATCH",
            f"/v1/people/{duplicate['id']}",
            "rename",
            {
                "session_id": session_id,
                "expected_revision": duplicate["revision"],
                "display_name": DUPLICATE,
            },
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["display_name"] == DUPLICATE
        assert renamed.json()["revision"] == duplicate["revision"] + 1
        duplicate = renamed.json()

        # Scope and ownership hold on every People route.
        reader = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id=app.principal.principal_id,
            roles={"user"},
            scopes={"people.read", "session.read"},
        )
        async with api_client(app, principal=reader) as read_only:
            assert (await read_only.get("/v1/people", params=CEILING)).status_code == 200
            for denied in (
                await _write(read_only, "POST", "/v1/people", "denied-add", named("Nobody")),
                await _write(
                    read_only,
                    "PATCH",
                    f"/v1/people/{survivor['id']}",
                    "denied-rename",
                    {"session_id": session_id, "expected_revision": 1, "display_name": "Nobody"},
                ),
                await _write(
                    read_only,
                    "POST",
                    f"/v1/people/{forgotten['id']}/forget",
                    "denied-forget",
                    {"session_id": session_id, "phase": "preview", "expected_revision": 1},
                ),
            ):
                assert denied.status_code == 403, denied.text
        stranger = Principal(
            tenant_id="other-tenant",
            principal_id="other-user",
            roles={"user"},
            scopes=set(PLATFORM_SCOPES),
        )
        async with api_client(app, principal=stranger) as foreign:
            assert (await foreign.get("/v1/people", params=CEILING)).json()["items"] == []
            hidden = await foreign.get(f"/v1/people/{survivor['id']}", params=CEILING)
            assert hidden.status_code == 404, hidden.text
        assert await _names(client) == sorted([SURVIVOR, DUPLICATE, FORGOTTEN])

        # Merge: preview the exact revisions, then apply that preview.
        preview = await _write(
            client,
            "POST",
            "/v1/people/identity-operations",
            "merge-preview",
            {
                "session_id": session_id,
                "operation": "merge",
                "source_id": duplicate["id"],
                "target_id": survivor["id"],
                "expected_revisions": {
                    duplicate["id"]: duplicate["revision"],
                    survivor["id"]: survivor["revision"],
                },
            },
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["state"] == "preview"
        assert await _names(client) == sorted([SURVIVOR, DUPLICATE, FORGOTTEN])
        merged = await _write(
            client,
            "POST",
            "/v1/people/identity-operations",
            "merge-apply",
            {
                "session_id": session_id,
                "operation": "apply",
                "operation_id": preview.json()["id"],
                "expected_revision": preview.json()["revision"],
            },
        )
        assert merged.status_code == 200, merged.text
        assert merged.json()["state"] == "completed"
        assert await _names(client) == sorted([SURVIVOR, FORGOTTEN])
        # The duplicate is kept as a pointer to the person it became.
        absorbed = (await _directory(client, "merged"))[DUPLICATE]
        assert absorbed["id"] == duplicate["id"]
        assert absorbed["merged_into"] == survivor["id"]
        profile = await client.get(f"/v1/people/{survivor['id']}", params=CEILING)
        assert profile.status_code == 200, profile.text
        alias_names = {
            alias["value"]
            for alias in profile.json()["aliases"]
            if alias["identifier_kind"] == "name"
        }
        # A rename changes the label only; the name the owner confirmed moves with the merge.
        assert {SURVIVOR, ADDED_AS} <= alias_names

        # Forget: a plan, then an idempotent application with a receipt.
        target = await client.get(f"/v1/people/{forgotten['id']}", params=CEILING)
        revision = target.json()["person"]["revision"]
        plan = await _write(
            client,
            "POST",
            f"/v1/people/{forgotten['id']}/forget",
            "forget-preview",
            {"session_id": session_id, "phase": "preview", "expected_revision": revision},
        )
        assert plan.status_code == 200, plan.text
        assert plan.json()["state"] == "preview"
        assert await _names(client) == sorted([SURVIVOR, FORGOTTEN])
        apply_body = {
            "session_id": session_id,
            "phase": "apply",
            "expected_revision": revision,
            "operation_id": plan.json()["id"],
        }
        erased = await _write(
            client, "POST", f"/v1/people/{forgotten['id']}/forget", "forget-apply", apply_body
        )
        assert erased.status_code == 200, erased.text
        assert erased.json()["state"] == "completed"
        assert (
            await client.get(f"/v1/people/{forgotten['id']}", params=CEILING)
        ).status_code == 404
        assert await _names(client) == [SURVIVOR]

    script = FakeModelScript(
        turns=[
            _search(FORGOTTEN, "search-forgotten"),
            _search(ADDED_AS, "search-duplicate"),
            ScriptedTurn(text="I only know Alexandra."),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres", script=script, clock=clock) as restarted,
        api_client(restarted) as client,
    ):
        assert await _names(client) == [SURVIVOR]
        # Both receipts outlive the people they describe, and name no one.
        merge_receipt = await client.get(
            f"/v1/people/operations/{preview.json()['id']}", params=CEILING
        )
        assert merge_receipt.status_code == 200, merge_receipt.text
        assert merge_receipt.json() == merged.json()
        forget_receipt = await client.get(
            f"/v1/people/operations/{plan.json()['id']}", params=CEILING
        )
        assert forget_receipt.status_code == 200, forget_receipt.text
        assert forget_receipt.json() == erased.json()
        assert FORGOTTEN not in forget_receipt.text
        # A lost response is retried with the same key and gets the same receipt.
        replayed = await _write(
            client, "POST", f"/v1/people/{forgotten['id']}/forget", "forget-apply", apply_body
        )
        assert replayed.status_code == 200, replayed.text
        assert replayed.json() == erased.json()

        chat = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        assert chat.status_code == 201, chat.text
        asked = await client.post(
            f"/v1/sessions/{chat.json()['id']}/messages",
            headers={"Idempotency-Key": "who-do-you-know"},
            json={"content": [{"type": "text", "text": "Who do you know?"}]},
        )
        assert asked.status_code == 202, asked.text
        run_id = UUID(asked.json()["run_id"])
        await _run_on_wall_clock(restarted, "people-management-chat")
        run = await client.get(f"/v1/runs/{run_id}")
        assert run.json()["status"] == RunStatus.COMPLETED.value, run.text
        events = await restarted.runs.events(run_id)

    results = {
        event.payload["call_id"]: json.dumps(event.payload)
        for event in events
        if event.event_type == "tool.call.completed"
    }
    assert set(results) == {"search-forgotten", "search-duplicate"}
    # The forgotten person is not there to find.
    assert forgotten["id"] not in results["search-forgotten"]
    assert FORGOTTEN not in results["search-forgotten"]
    # The duplicate's name now leads to the person it was merged into.
    assert survivor["id"] in results["search-duplicate"]
    assert duplicate["id"] not in results["search-duplicate"]
