"""Journey: a fact learned in a chat leaves with that chat.

The golden journeys prove that a fact formed in one chat informs the first
answer of the next. This is the other half of that promise. Deleting the chat
removes its session-bound memory in the same transaction
(http-api-and-streaming.md, "Authoritative history index and deletion"), so the
next chat's first model request must not carry the fact and the memory browser
must not list it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.models.fake import FakeModelProvider
from agent_core.bootstrap import build
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from agent_core.runtime.worker import MaintenanceWorker
from tests.integration.journey_support import api_client, run_worker_once
from tests.integration.m2_support import database_settings

FACT = "BMW X3"


async def test_a_fact_formed_in_a_chat_the_owner_deletes_does_not_reach_the_next_chat() -> None:
    clock = FixedClock(datetime(2026, 8, 25, 16, tzinfo=UTC))
    settings = replace(database_settings(), memory_api_enabled=True)
    script = FakeModelScript(
        turns=[
            ScriptedTurn(text="Noted, thanks."),
            ScriptedTurn(text="You have not told me what you drive."),
        ]
    )
    async with (
        build(settings=settings, storage="postgres", script=script, clock=clock) as composition,
        api_client(composition) as client,
    ):

        async def chat(text: str) -> tuple[UUID, UUID]:
            created = await client.post(
                "/v1/sessions", json={"agent_id": "general", "metadata": {}}
            )
            assert created.status_code == 201, created.text
            session_id = UUID(created.json()["id"])
            submitted = await client.post(
                f"/v1/sessions/{session_id}/messages",
                json={"content": [{"type": "text", "text": text}]},
            )
            assert submitted.status_code == 202, submitted.text
            run_id = UUID(submitted.json()["run_id"])
            assert await run_worker_once(composition, f"erasure-{session_id}")
            view = await client.get(f"/v1/runs/{run_id}")
            assert view.json()["status"] == RunStatus.COMPLETED.value, view.json()
            return session_id, run_id

        first_session, first_run = await chat(f"I drive a {FACT} to work every day.")
        formation = next(
            event
            for event in await composition.runs.events(first_run)
            if event.event_type == "memory.formation.requested"
        )
        clock.advance(datetime.fromisoformat(str(formation.payload["not_before"])) - clock.now())
        await cast(MaintenanceWorker, composition.maintenance_factory()).run_once()

        # The fact must exist before the deletion, or the rest proves nothing.
        browsed = await client.get("/v1/memories", params={"ceiling": "restricted"})
        assert browsed.status_code == 200, browsed.text
        formed = [item for item in browsed.json()["items"] if FACT in item["statement"]]
        assert formed, "idle consolidation formed no belief about the car"
        assert {item["source_session_id"] for item in formed} == {str(first_session)}

        deleted = await client.delete(f"/v1/sessions/{first_session}")
        assert deleted.status_code == 204, deleted.text
        after = await client.get("/v1/memories", params={"ceiling": "restricted"})
        assert [item for item in after.json()["items"] if FACT in item["statement"]] == []
        gone = await client.get(f"/v1/memories/{formed[0]['id']}", params={"ceiling": "restricted"})
        assert gone.status_code == 404, gone.text

        _second_session, second_run = await chat("What car do I drive?")
        model = composition.executor._model_provider
        assert isinstance(model, FakeModelProvider)
        second_request = model.requests[-1].model_dump_json()
        events = await composition.runs.events(second_run)

    assert "What car do I drive?" in second_request
    assert FACT not in second_request
    recalled = [event.payload for event in events if event.event_type == "memory.recalled"]
    assert FACT not in str(recalled)
