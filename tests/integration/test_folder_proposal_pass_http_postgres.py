"""The maintenance pass proposes folders for real chats and the owner resolves them, on PostgreSQL.

Guards docs/plan/thread-folders.md "Proposals", "The routes" and the rule that
a declined grouping is never offered again, end to end. The Milestone 29 gate
runs the composed pass over hand-seeded sessions in memory, and the PostgreSQL
folder journey in `test_owner_settings_http_postgres.py` resolves a proposal
it inserts itself. Nothing ran the pass against PostgreSQL, over conversations
that real runs left behind. Here the owner holds eight chats over HTTP, a
durable worker answers each, the composed `FolderProposalPass` reads them from
PostgreSQL, and the review routes resolve what it stored, across a restart.

- the pass proposes one folder per group of related, unfiled conversations
  and nothing for a chat that stands alone;
- a caller without `session.write` cannot resolve a proposal, and another
  principal sees none;
- accepting files every member under the proposed name, and a repeat returns
  the same folder;
- declining is durable: the same pass, before and after a restart, proposes
  that grouping to nobody again;
- the pass and the review leave content-free process events.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest

from agent_core.bootstrap import Composition, build
from agent_core.config import Settings
from agent_core.domain.agents import Principal
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from tests.integration.journey_support import api_client, run_worker_once
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 9, 16, 12, tzinfo=UTC)
LISBON = [
    "Lisbon trip flights",
    "Lisbon trip hotel booking",
    "Lisbon trip itinerary museums",
    "Lisbon trip restaurant list",
]
KITCHEN = [
    "Kitchen renovation budget",
    "Kitchen renovation contractor quotes",
    "Kitchen renovation tile choices",
    "Kitchen renovation lighting plan",
]
UNRELATED = "Sourdough starter feeding schedule"
REPLY = "Noted."


def _settings() -> Settings:
    return replace(database_settings(), thread_folders_api_enabled=True)


def _script(chats: int) -> FakeModelScript:
    """One reply per chat, then the model grouper's answer: it adds no group of its own."""
    return FakeModelScript(
        turns=[
            *(ScriptedTurn(text=REPLY) for _ in range(chats)),
            ScriptedTurn(text=json.dumps({"groups": []})),
        ],
        on_exhausted="repeat_last",
    )


async def _chat(app: Composition, client: httpx.AsyncClient, text: str) -> str:
    """Hold one conversation the way a client does: create, ask, let a worker answer."""
    created = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
    assert created.status_code == 201, created.text
    session_id = str(created.json()["id"])
    posted = await client.post(
        f"/v1/sessions/{session_id}/messages",
        headers={"Idempotency-Key": f"chat-{uuid4()}"},
        json={"content": [{"type": "text", "text": text}]},
    )
    assert posted.status_code == 202, posted.text
    assert await run_worker_once(app, f"folder-pass-{uuid4()}")
    run = await client.get(f"/v1/runs/{posted.json()['run_id']}")
    assert run.json()["status"] == RunStatus.COMPLETED.value, run.text
    return session_id


async def _proposals(client: httpx.AsyncClient, state: str = "proposed") -> list[dict[str, Any]]:
    listed = await client.get("/v1/folders/proposals", params={"state": state})
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "private, no-store"
    rows: list[dict[str, Any]] = listed.json()["items"]
    return rows


async def _folder_of(client: httpx.AsyncClient) -> dict[str, str | None]:
    index = await client.get("/v1/sessions", params={"limit": 50})
    assert index.status_code == 200, index.text
    return {row["id"]: row["folder_id"] for row in index.json()["items"]}


async def test_the_pass_proposes_folders_for_real_chats_and_a_decline_is_durable() -> None:
    async with (
        build(
            settings=_settings(),
            storage="postgres",
            script=_script(len(LISBON) + len(KITCHEN) + 1),
            fixed_clock_at=NOW,
        ) as app,
        api_client(app) as client,
    ):
        assert app.folder_proposals is not None
        assert await app.folder_proposals.run_once() == 0
        lisbon = [await _chat(app, client, title) for title in LISBON]
        kitchen = [await _chat(app, client, title) for title in KITCHEN]
        alone = await _chat(app, client, UNRELATED)

        assert await app.folder_proposals.run_once() == 2
        # A second pass finds its own open proposals and adds nothing.
        assert await app.folder_proposals.run_once() == 0
        by_members = {frozenset(row["member_session_ids"]): row for row in await _proposals(client)}
        assert set(by_members) == {frozenset(lisbon), frozenset(kitchen)}
        trip, renovation = by_members[frozenset(lisbon)], by_members[frozenset(kitchen)]
        assert trip["kind"] == "new_folder" and trip["state"] == "proposed"
        assert trip["proposed_name"] == "Lisbon Trip"
        # Proposing files nothing.
        assert set((await _folder_of(client)).values()) == {None}
        assert (await client.get("/v1/folders")).json()["items"] == []

        reader = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id=app.principal.principal_id,
            roles={"user"},
            scopes={"session.read"},
        )
        async with api_client(app, principal=reader) as read_only:
            assert len(await _proposals(read_only)) == 2
            for verdict in ("accept", "decline"):
                denied = await read_only.post(f"/v1/folders/proposals/{trip['id']}/{verdict}")
                assert denied.status_code == 403, denied.text
        stranger = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id="someone-else",
            roles={"user"},
            scopes={"session.read", "session.write"},
        )
        async with api_client(app, principal=stranger) as other:
            assert await _proposals(other) == []
            hidden = await other.post(f"/v1/folders/proposals/{trip['id']}/accept")
            assert hidden.status_code == 404, hidden.text
        assert len(await _proposals(client)) == 2

        accepted = await client.post(f"/v1/folders/proposals/{trip['id']}/accept")
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["state"] == "accepted"
        folder_id = accepted.json()["resulting_folder_id"]
        replayed = await client.post(f"/v1/folders/proposals/{trip['id']}/accept")
        assert replayed.status_code == 200, replayed.text
        assert replayed.json()["resulting_folder_id"] == folder_id
        declined = await client.post(f"/v1/folders/proposals/{renovation['id']}/decline")
        assert declined.status_code == 200, declined.text
        assert declined.json()["state"] == "declined"
        reversed_verdict = await client.post(f"/v1/folders/proposals/{renovation['id']}/accept")
        assert reversed_verdict.status_code == 409, reversed_verdict.text
        assert reversed_verdict.json()["error"]["details"]["reason"] == "proposal_resolved"

        folders = await client.get("/v1/folders")
        assert [(row["name"], row["thread_count"]) for row in folders.json()["items"]] == [
            ("Lisbon Trip", len(LISBON))
        ]
        filed = await _folder_of(client)
        assert {filed[session_id] for session_id in lisbon} == {folder_id}
        assert {filed[session_id] for session_id in [*kitchen, alone]} == {None}
        # The declined grouping is not offered again.
        assert await app.folder_proposals.run_once() == 0
        assert await _proposals(client) == []

    async with (
        build(
            settings=_settings(), storage="postgres", script=_script(0), fixed_clock_at=NOW
        ) as app,
        api_client(app) as client,
    ):
        assert app.folder_proposals is not None
        assert await app.folder_proposals.run_once() == 0
        assert await _proposals(client) == []
        assert [row["id"] for row in await _proposals(client, "declined")] == [renovation["id"]]
        filed = await _folder_of(client)
        assert {filed[session_id] for session_id in lisbon} == {folder_id}
        assert {filed[session_id] for session_id in [*kitchen, alone]} == {None}
        folder = await client.get(f"/v1/folders/{folder_id}")
        assert folder.status_code == 200, folder.text
        assert (folder.json()["name"], folder.json()["thread_count"]) == (
            "Lisbon Trip",
            len(LISBON),
        )

        async with app.uow_factory() as uow:
            recorded = await uow.process_events.list()
    kinds = [event.event_type for event in recorded]
    assert kinds.count("folder.proposal.created") == 2
    assert kinds.count("folder.proposal.accepted") == 1
    assert "folder.proposal.pass" in kinds
    folder_events = [
        event for event in recorded if event.event_type.startswith(("folder.", "session.folder."))
    ]
    for event in folder_events:
        for private in ("Lisbon", "Kitchen", "Sourdough"):
            assert private not in str(event.payload), event.event_type
