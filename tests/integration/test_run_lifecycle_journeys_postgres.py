"""Run-lifecycle journeys over the public API on PostgreSQL: the legs that go wrong.

The golden journeys follow a chat that succeeds. These follow the same chat
when the owner stops it, when its worker dies, when the answer arrives for the
wrong question, and when a follow-up is sent while a card is open. Each one
talks to the HTTP routes the way a client does, runs the durable worker in a
separate composition, as a separate process would, and reads the outcome back
over HTTP.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.bootstrap import Composition, build
from agent_core.domain.agents import Principal
from agent_core.domain.messages import (
    FakeModelScript,
    ModelPermanentError,
    ModelTransientError,
    ScriptedToolCall,
    ScriptedTurn,
    StopReason,
)
from agent_core.domain.runs import Run, RunStatus, Step
from agent_core.domain.tools import ToolInvocationStatus
from agent_core.runtime.budgets import UnitOfWorkBudgetLedger
from agent_core.runtime.worker import DurableWorker, MaintenanceWorker
from tests.contract.support import NOW
from tests.integration.journey_support import api_client, run_worker_once
from tests.integration.m2_support import database_settings
from tests.integration.test_golden_journeys import _sse_frames

ASK_TOOLS = ["math.calculate", "conversation.ask_user"]


def _text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _external_write(call_id: str) -> ScriptedTurn:
    """A model step whose only tool call needs the owner's approval."""

    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="demo.external_write",
                arguments={"destination": "demo", "content": "journey"},
                call_id=call_id,
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )


def _ask(question: str, call_id: str) -> ScriptedTurn:
    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="conversation.ask_user",
                arguments={"question": question},
                call_id=call_id,
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )


async def _open_chat(
    client: httpx.AsyncClient, text: str, *, key: str | None = None
) -> tuple[UUID, UUID]:
    """Create a chat and send its first message; return the session and run."""

    created = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    return session_id, await _send(client, session_id, text, key=key)


async def _send(
    client: httpx.AsyncClient, session_id: UUID, text: str, *, key: str | None = None
) -> UUID:
    submitted = await client.post(
        f"/v1/sessions/{session_id}/messages",
        headers={} if key is None else {"Idempotency-Key": key},
        json=_text(text),
    )
    assert submitted.status_code == 202, submitted.text
    return UUID(submitted.json()["run_id"])


async def _status(client: httpx.AsyncClient, run_id: UUID) -> str:
    view = await client.get(f"/v1/runs/{run_id}")
    assert view.status_code == 200, view.text
    return str(view.json()["status"])


async def _stream(
    client: httpx.AsyncClient, run_id: UUID, *, after: int | None = None
) -> list[dict[str, Any]]:
    """Read a terminal run's whole stream; an open run's stream would not end."""

    response = await client.get(
        f"/v1/runs/{run_id}/events",
        headers={} if after is None else {"Last-Event-ID": str(after)},
        timeout=10.0,
    )
    assert response.status_code == 200, response.text
    return _sse_frames(response.text)


async def _transcript(client: httpx.AsyncClient, session_id: UUID) -> list[tuple[str, str]]:
    response = await client.get(f"/v1/sessions/{session_id}/messages")
    assert response.status_code == 200, response.text
    return [(row["role"], row["content"][0]["text"]) for row in response.json()["items"]]


def _another_tenant(composition: Composition) -> Principal:
    return composition.principal.model_copy(
        update={"tenant_id": "another-tenant", "principal_id": "another-owner"}
    )


async def _question_id(composition: Composition, run_id: UUID) -> str:
    events = await composition.runs.events(run_id)
    waiting = [event for event in events if event.event_type == "run.waiting_for_user"]
    return str(waiting[-1].payload["question_id"])


async def test_stopping_a_run_parked_on_an_approval_retires_the_card_and_frees_the_chat() -> None:
    """Cancel while a card is open (http-api-and-streaming.md, "Cancellation across a
    process boundary" and "Resolving an approval").

    Nobody holds the lease, so the cancel is a direct transition answered 200.
    The card is retired with the run: a late tap is a 409 that names the
    cancelled status and the effect is never made. Another tenant learns
    nothing about the run or its card on the way. The chat then takes the
    owner's next message.
    """

    script = FakeModelScript(
        turns=[_external_write("stopped-before-approval"), ScriptedTurn(text="Starting over.")]
    )
    async with (
        build(settings=database_settings(), storage="postgres") as api,
        build(settings=database_settings(), storage="postgres", script=script) as worker,
        api_client(api) as client,
        api_client(
            api, principal=_another_tenant(api), client_address=("127.0.0.1", 43107)
        ) as stranger,
    ):
        session_id, run_id = await _open_chat(client, "Record an external write.")
        assert await run_worker_once(worker, "stop-parker")
        assert await _status(client, run_id) == RunStatus.WAITING_FOR_APPROVAL.value
        [card] = (await client.get("/v1/approvals", params={"run_id": str(run_id)})).json()["items"]
        approval = f"/v1/approvals/{card['id']}"

        for response in (
            await stranger.get(f"/v1/runs/{run_id}"),
            await stranger.get(f"/v1/runs/{run_id}/events"),
            await stranger.post(f"/v1/runs/{run_id}/cancel"),
            await stranger.get(approval),
            await stranger.post(f"{approval}/resolve", json={"decision": "approve_once"}),
            await stranger.get(f"/v1/sessions/{session_id}/messages"),
        ):
            assert response.status_code == 404, (response.request.url, response.text)
            assert response.json()["error"]["code"] == "not_found"
        assert (await stranger.get("/v1/approvals")).json()["items"] == []
        assert await _status(client, run_id) == RunStatus.WAITING_FOR_APPROVAL.value

        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == RunStatus.CANCELLED.value
        again = await client.post(f"/v1/runs/{run_id}/cancel")
        assert again.status_code == 200, again.text
        assert again.json()["status"] == RunStatus.CANCELLED.value

        pending = await client.get("/v1/approvals", params={"run_id": str(run_id)})
        assert pending.json()["items"] == []
        retired = await client.get(approval)
        assert retired.status_code == 200, retired.text
        assert retired.json()["status"] == "CANCELLED"
        late = await client.post(f"{approval}/resolve", json={"decision": "approve_once"})
        assert late.status_code == 409, late.text
        assert late.json()["error"]["code"] == "conflict"
        assert late.json()["error"]["details"]["status"].upper() == "CANCELLED"

        assert not await run_worker_once(worker, "nothing-to-resume")
        frames = await _stream(client, run_id)
        async with api.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(run_id, api.principal)

        next_run_id = await _send(client, session_id, "Start over without writing.")
        assert next_run_id != run_id
        assert await run_worker_once(worker, "next-message")
        assert await _status(client, next_run_id) == RunStatus.COMPLETED.value
        transcript = await _transcript(client, session_id)

    ordered = [frame["event"] for frame in frames]
    assert ordered[-1] == "run.cancelled", ordered
    assert ordered.count("run.cancelled") == 1
    assert "approval.requested" in ordered
    assert not {"approval.resolved", "tool.call.completed", "run.completed"} & set(ordered)
    assert [record.tool_name for record in invocations] == ["demo.external_write"]
    assert invocations[0].status is not ToolInvocationStatus.SUCCEEDED
    assert invocations[0].effect_sent_at is None
    assert transcript == [
        ("user", "Record an external write."),
        ("user", "Start over without writing."),
        ("assistant", "Starting over."),
    ]


class _WorkerLost(BaseException):
    """Not an Exception, so nothing in the worker handles it: the process is gone."""


async def test_a_worker_lost_after_its_tool_ran_is_replaced_without_running_the_tool_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash and resume from the checkpoint, seen from the client
    (runtime-loop.md, lease expiry and resume; event-log-and-persistence.md, replay).

    The first worker dies after the tool's result and usage are committed. The
    client still sees a working run and its retried submission finds that run.
    Maintenance reclaims the expired lease; no worker may claim before the
    backoff. A fresh process then answers from the recorded result: its first
    model request already holds the product, the tool ran once, and a client
    that reconnects with the last event it saw receives exactly the rest.
    """

    clock = FixedClock(NOW)
    recorded = UnitOfWorkBudgetLedger.record_tool_usage
    lost = False

    async def die_after_recording(
        ledger: UnitOfWorkBudgetLedger, run: Run, count: int, *, step: Step
    ) -> None:
        nonlocal lost
        await recorded(ledger, run, count, step=step)
        if not lost:
            lost = True
            raise _WorkerLost

    calculate = ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="math.calculate",
                arguments={"expression": "17 * 23"},
                call_id="calculated-once",
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )
    answer = ScriptedTurn(text="17 times 23 is 391.", context_contains="391")
    settings = database_settings()
    async with (
        build(settings=settings, storage="postgres", clock=clock) as api,
        api_client(api) as client,
    ):
        session_id, run_id = await _open_chat(client, "What is 17 times 23?", key="lost-worker")
        async with build(
            settings=settings,
            storage="postgres",
            clock=clock,
            script=FakeModelScript(turns=[calculate]),
        ) as doomed:
            monkeypatch.setattr(UnitOfWorkBudgetLedger, "record_tool_usage", die_after_recording)
            with pytest.raises(_WorkerLost):
                await run_worker_once(doomed, "doomed-worker")
            monkeypatch.setattr(UnitOfWorkBudgetLedger, "record_tool_usage", recorded)

        stalled = await client.get(f"/v1/runs/{run_id}")
        assert stalled.json()["status"] == RunStatus.RUNNING.value, stalled.json()
        assert stalled.json()["tool_call_count"] == 1
        seen = max(event.sequence for event in await api.runs.events(run_id))
        retried = await client.post(
            f"/v1/sessions/{session_id}/messages",
            headers={"Idempotency-Key": "lost-worker"},
            json=_text("What is 17 times 23?"),
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["run_id"] == str(run_id)

        maintenance = MaintenanceWorker(uow_factory=api.uow_factory, clock=clock)
        assert await maintenance.run_once() == 0, "the lease was reclaimed while still live"
        clock.advance(timedelta(seconds=31))
        assert await maintenance.run_once() == 1
        assert await _status(client, run_id) == RunStatus.QUEUED.value
        async with build(
            settings=settings,
            storage="postgres",
            clock=clock,
            script=FakeModelScript(turns=[answer]),
        ) as replacement:
            assert not await run_worker_once(replacement, "before-the-backoff")
            clock.advance(timedelta(seconds=2))
            assert await run_worker_once(replacement, "replacement-worker")
            assert not await run_worker_once(replacement, "nothing-left")

        completed = await client.get(f"/v1/runs/{run_id}")
        frames = await _stream(client, run_id)
        tail = await _stream(client, run_id, after=seen)
        transcript = await _transcript(client, session_id)

    assert completed.json()["status"] == RunStatus.COMPLETED.value, completed.json()
    assert completed.json()["tool_call_count"] == 1
    ordered = [frame["event"] for frame in frames]
    identifiers = [frame["id"] for frame in frames]
    assert identifiers == sorted(set(identifiers))
    assert ordered.count("run.claimed") == 2
    assert ordered.count("run.requeued") == 1
    assert ordered.count("tool.call.started") == 1
    assert ordered.count("tool.call.completed") == 1
    assert ordered.count("run.completed") == 1
    assert (
        ordered.index("tool.call.completed")
        < ordered.index("run.requeued")
        < ordered.index("assistant.message.completed")
        < ordered.index("run.completed")
    ), ordered
    assert tail == [frame for frame in frames if frame["id"] > seen]
    assert tail, "the reconnecting client received nothing after the crash"
    assert transcript == [("user", "What is 17 times 23?"), ("assistant", "17 times 23 is 391.")]


async def test_a_run_whose_workers_keep_dying_fails_in_the_open_and_frees_the_chat() -> None:
    """The crash allowance, seen from the client (runtime-loop.md, lease expiry).

    Three workers claim the run and die. The first two losses re-queue it behind
    a growing backoff; the third fails it with ``max_attempts_exceeded``. The
    client reads that reason on the run and as the stream's last event, no
    worker can claim it again, stopping it is a no-op, and the chat takes the
    next message.
    """

    clock = FixedClock(NOW)
    settings = database_settings()
    script = FakeModelScript(turns=[ScriptedTurn(text="Here now.")])
    async with (
        build(settings=settings, storage="postgres", clock=clock) as api,
        build(settings=settings, storage="postgres", clock=clock, script=script) as worker,
        api_client(api) as client,
    ):
        session_id, run_id = await _open_chat(client, "Are you there?")
        maintenance = MaintenanceWorker(uow_factory=api.uow_factory, clock=clock)
        for death in range(3):
            doomed = DurableWorker(
                uow_factory=worker.uow_factory,
                executor=worker.executor,
                clock=clock,
                worker_id=f"doomed-{death}",
            )
            assert await doomed.claim() is not None, f"claim {death} found no run"
            assert await _status(client, run_id) == RunStatus.RUNNING.value
            clock.advance(timedelta(seconds=31))
            assert await maintenance.run_once() == 1
            if death < 2:
                assert await _status(client, run_id) == RunStatus.QUEUED.value
                assert not await run_worker_once(worker, "before-the-backoff")
                clock.advance(timedelta(seconds=2**death))

        failed = await client.get(f"/v1/runs/{run_id}")
        assert not await run_worker_once(worker, "nothing-to-claim")
        assert await maintenance.run_once() == 0
        frames = await _stream(client, run_id)
        stopped = await client.post(f"/v1/runs/{run_id}/cancel")

        next_run_id = await _send(client, session_id, "Try once more.")
        assert await run_worker_once(worker, "next-message")
        assert await _status(client, next_run_id) == RunStatus.COMPLETED.value
        transcript = await _transcript(client, session_id)

    assert failed.json()["status"] == RunStatus.FAILED.value, failed.json()
    assert failed.json()["failure"]["reason"] == "max_attempts_exceeded"
    assert failed.json()["failure"]["attempt_number"] == 3
    ordered = [frame["event"] for frame in frames]
    assert ordered.count("run.claimed") == 3
    assert ordered.count("run.requeued") == 2
    assert ordered.count("run.failed") == 1
    assert ordered[-1] == "run.failed", ordered
    assert frames[-1]["data"]["failure"]["reason"] == "max_attempts_exceeded"
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == RunStatus.FAILED.value
    assert transcript == [
        ("user", "Are you there?"),
        ("user", "Try once more."),
        ("assistant", "Here now."),
    ]


async def test_an_answer_resumes_the_run_once_and_only_for_the_question_it_asked() -> None:
    """Delivering an answer (http-api-and-streaming.md, "Delivering an answer to a
    waiting run").

    An answer to a run that is not waiting is ``invalid_state_transition``; an
    answer naming another question is a conflict and leaves the run waiting; a
    repeat of the accepted answer is a replay that queues nothing; another
    tenant gets 404. The run resumes once, with the answer in the model's
    context, and a late answer to the finished run is turned away.
    """

    script = FakeModelScript(
        turns=[
            _ask("Which region should I use?", "ask-region"),
            ScriptedTurn(text="Using the EU region.", context_contains="Use the EU region."),
        ]
    )
    settings = database_settings()
    async with (
        build(settings=settings, storage="postgres", enabled_tools=ASK_TOOLS) as api,
        build(
            settings=settings, storage="postgres", enabled_tools=ASK_TOOLS, script=script
        ) as worker,
        api_client(api) as client,
        api_client(
            api, principal=_another_tenant(api), client_address=("127.0.0.1", 43107)
        ) as stranger,
    ):
        session_id, run_id = await _open_chat(client, "Choose a region.")
        answer_route = f"/v1/runs/{run_id}/input"
        early = await client.post(answer_route, json=_text("Use the EU region."))
        assert early.status_code == 409, early.text
        assert early.json()["error"]["code"] == "invalid_state_transition"

        assert await run_worker_once(worker, "asker")
        assert await _status(client, run_id) == RunStatus.WAITING_FOR_USER.value
        question_id = await _question_id(api, run_id)

        other_question = await client.post(
            answer_route, json={**_text("Use the US region."), "question_id": str(uuid4())}
        )
        assert other_question.status_code == 409, other_question.text
        assert other_question.json()["error"]["code"] == "conflict"
        foreign = await stranger.post(
            answer_route, json={**_text("Use the US region."), "question_id": question_id}
        )
        assert foreign.status_code == 404, foreign.text
        assert await _status(client, run_id) == RunStatus.WAITING_FOR_USER.value

        answered = await client.post(
            answer_route, json={**_text("Use the EU region."), "question_id": question_id}
        )
        assert answered.status_code == 202, answered.text
        assert answered.json()["run_id"] == str(run_id)
        repeated = await client.post(
            answer_route, json={**_text("Use the EU region."), "question_id": question_id}
        )
        assert repeated.status_code == 202, repeated.text
        assert repeated.json()["run_id"] == str(run_id)

        assert await run_worker_once(worker, "resumer")
        assert not await run_worker_once(worker, "no-second-resume")
        assert await _status(client, run_id) == RunStatus.COMPLETED.value
        late = await client.post(answer_route, json=_text("Actually, use the US region."))
        assert late.status_code == 409, late.text
        assert late.json()["error"]["code"] == "invalid_state_transition"
        frames = await _stream(client, run_id)
        transcript = await _transcript(client, session_id)

    ordered = [frame["event"] for frame in frames]
    assert ordered.count("run.waiting_for_user") == 1
    assert ordered.count("user.message.created") == 2, ordered
    assert ordered.index("run.waiting_for_user") < ordered.index("run.completed")
    assert frames[ordered.index("run.waiting_for_user")]["data"]["question_id"] == question_id
    assert ("user", "Use the EU region.") in transcript
    assert ("user", "Use the US region.") not in transcript
    assert transcript[-1] == ("assistant", "Using the EU region.")


async def test_stopping_a_run_that_waits_for_an_answer_turns_the_late_answer_away() -> None:
    """``WAITING_FOR_USER`` cancels directly with 200; the answer that arrives
    afterwards is an ``invalid_state_transition`` rather than a resume, and the
    chat takes the next message (http-api-and-streaming.md, cancellation table)."""

    script = FakeModelScript(
        turns=[
            _ask("Which region should I use?", "ask-then-stop"),
            ScriptedTurn(text="Nothing was chosen."),
        ]
    )
    settings = database_settings()
    async with (
        build(settings=settings, storage="postgres", enabled_tools=ASK_TOOLS) as api,
        build(
            settings=settings, storage="postgres", enabled_tools=ASK_TOOLS, script=script
        ) as worker,
        api_client(api) as client,
    ):
        session_id, run_id = await _open_chat(client, "Choose a region.")
        assert await run_worker_once(worker, "asker")
        question_id = await _question_id(api, run_id)

        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == RunStatus.CANCELLED.value
        late = await client.post(
            f"/v1/runs/{run_id}/input",
            json={**_text("Use the EU region."), "question_id": question_id},
        )
        assert late.status_code == 409, late.text
        assert late.json()["error"]["code"] == "invalid_state_transition"
        assert not await run_worker_once(worker, "nothing-to-resume")
        frames = await _stream(client, run_id)

        next_run_id = await _send(client, session_id, "Never mind the region.")
        assert await run_worker_once(worker, "next-message")
        assert await _status(client, next_run_id) == RunStatus.COMPLETED.value
        transcript = await _transcript(client, session_id)

    ordered = [frame["event"] for frame in frames]
    assert ordered[-1] == "run.cancelled", ordered
    assert "run.waiting_for_user" in ordered
    assert ("user", "Use the EU region.") not in transcript
    assert transcript[-1] == ("assistant", "Nothing was chosen.")


async def test_a_follow_up_sent_while_a_card_is_open_steers_the_run_after_the_decision() -> None:
    """ADR-0324 across two processes: a follow-up never answers a card.

    The message sent while the run waits on an approval is held for that run
    and shown on it, and a retry under the same key finds it. The card stays
    pending. After the owner approves, a fresh worker makes the effect, reads
    the follow-up once its tool call has a result, and answers with it.
    """

    settings = replace(database_settings(), run_steering_enabled=True)
    follow_up = "Also add today's date."
    async with (
        build(settings=settings, storage="postgres") as api,
        api_client(api) as client,
    ):
        session_id, run_id = await _open_chat(client, "Write the note.")
        async with build(
            settings=settings,
            storage="postgres",
            script=FakeModelScript(turns=[_external_write("steered-write")]),
        ) as parker:
            assert await run_worker_once(parker, "steer-parker")
        assert await _status(client, run_id) == RunStatus.WAITING_FOR_APPROVAL.value

        held = await client.post(
            f"/v1/sessions/{session_id}/messages",
            headers={"Idempotency-Key": "steer-follow-up"},
            json=_text(follow_up),
        )
        assert held.status_code == 202, held.text
        assert held.json()["run_id"] == str(run_id)
        pending_input_id = held.json()["pending_input_id"]
        replayed = await client.post(
            f"/v1/sessions/{session_id}/messages",
            headers={"Idempotency-Key": "steer-follow-up"},
            json=_text(follow_up),
        )
        assert replayed.status_code == 200, replayed.text
        assert replayed.json() == held.json()
        waiting = (await client.get(f"/v1/runs/{run_id}")).json()
        assert waiting["status"] == RunStatus.WAITING_FOR_APPROVAL.value
        assert [(item["id"], item["content"]) for item in waiting["pending_inputs"]] == [
            (pending_input_id, _text(follow_up)["content"])
        ]
        [card] = (await client.get("/v1/approvals", params={"run_id": str(run_id)})).json()["items"]
        assert card["status"] == "PENDING"

        resolved = await client.post(
            f"/v1/approvals/{card['id']}/resolve", json={"decision": "approve_once"}
        )
        assert resolved.status_code == 200, resolved.text
        async with build(
            settings=settings,
            storage="postgres",
            script=FakeModelScript(
                turns=[ScriptedTurn(text="Written, with the date.", context_contains=follow_up)]
            ),
        ) as resumer:
            assert await run_worker_once(resumer, "steer-resumer")
            assert not await run_worker_once(resumer, "no-second-run")

        completed = (await client.get(f"/v1/runs/{run_id}")).json()
        frames = await _stream(client, run_id)
        transcript = await _transcript(client, session_id)

    assert completed["status"] == RunStatus.COMPLETED.value, completed
    assert completed["pending_inputs"] == []
    ordered = [frame["event"] for frame in frames]
    read = [
        index
        for index, frame in enumerate(frames)
        if frame["event"] == "user.message.created"
        and frame["data"].get("pending_input_id") == pending_input_id
    ]
    assert len(read) == 1, ordered
    assert (
        ordered.index("approval.resolved")
        < ordered.index("tool.call.completed")
        < read[0]
        < ordered.index("assistant.message.completed")
    ), ordered
    assert "run.input.dropped" not in ordered
    assert transcript == [
        ("user", "Write the note."),
        ("user", follow_up),
        ("assistant", "Written, with the date."),
    ]


async def test_stopping_a_parked_run_drops_the_follow_up_it_held_and_says_so() -> None:
    """ADR-0324 decision 5: a run stopped while parked drops what it held.

    The drop is a content-free ``run.input.dropped`` on the run's stream, so a
    client can return the text to the composer; the follow-up is never read as
    a message, a retry under its key is still answered, and it does not start a
    run of its own.
    """

    settings = replace(database_settings(), run_steering_enabled=True)
    follow_up = "Also add today's date."
    script = FakeModelScript(turns=[_external_write("dropped-write")])
    async with (
        build(settings=settings, storage="postgres") as api,
        build(settings=settings, storage="postgres", script=script) as worker,
        api_client(api) as client,
    ):
        session_id, run_id = await _open_chat(client, "Write the note.")
        assert await run_worker_once(worker, "drop-parker")
        held = await client.post(
            f"/v1/sessions/{session_id}/messages",
            headers={"Idempotency-Key": "dropped-follow-up"},
            json=_text(follow_up),
        )
        assert held.status_code == 202, held.text
        pending_input_id = held.json()["pending_input_id"]

        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == RunStatus.CANCELLED.value
        assert stopped.json()["pending_inputs"] == []
        frames = await _stream(client, run_id)
        replayed = await client.post(
            f"/v1/sessions/{session_id}/messages",
            headers={"Idempotency-Key": "dropped-follow-up"},
            json=_text(follow_up),
        )
        assert not await run_worker_once(worker, "nothing-was-queued")
        listed = await client.get("/v1/sessions")
        transcript = await _transcript(client, session_id)

    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["run_id"] == str(run_id)
    [dropped] = [frame for frame in frames if frame["event"] == "run.input.dropped"]
    assert dropped["data"]["pending_input_id"] == pending_input_id
    assert dropped["data"]["reason"] == "run_cancelled"
    assert follow_up not in str(dropped["data"])
    ordered = [frame["event"] for frame in frames]
    assert ordered.index("run.cancelled") < ordered.index("run.input.dropped")
    [chat] = listed.json()["items"]
    assert chat["active_run_id"] is None
    assert transcript == [("user", "Write the note.")]


async def test_a_card_nobody_answers_expires_and_the_late_tap_is_told_why() -> None:
    """Approval expiry across processes (policy-and-approvals.md, "Expiry and
    cancellation"; http-api-and-streaming.md, "Resolving an approval", rule 3).

    The reaper runs in the maintenance pass, not in a worker. Before the
    deadline it leaves the card alone; after it the card reads ``EXPIRED``, a
    late tap is a 409 that says so, and the run is queued again. A fresh worker
    tells the model the approval expired and the effect is never made.
    """

    clock = FixedClock(NOW)
    settings = database_settings()
    async with (
        build(settings=settings, storage="postgres", clock=clock) as api,
        api_client(api) as client,
    ):
        session_id, run_id = await _open_chat(client, "Record an external write.")
        async with build(
            settings=settings,
            storage="postgres",
            clock=clock,
            script=FakeModelScript(turns=[_external_write("expired-write")]),
        ) as parker:
            assert await run_worker_once(parker, "expiry-parker")
        [card] = (await client.get("/v1/approvals", params={"run_id": str(run_id)})).json()["items"]
        approval = f"/v1/approvals/{card['id']}"
        expires_at = datetime.fromisoformat(card["expires_at"])
        assert expires_at > clock.now()

        maintenance = cast(MaintenanceWorker, api.maintenance_factory())
        await maintenance.run_once()
        assert (await client.get(approval)).json()["status"] == "PENDING"
        assert await _status(client, run_id) == RunStatus.WAITING_FOR_APPROVAL.value

        clock.advance(expires_at - clock.now() + timedelta(seconds=1))
        await maintenance.run_once()
        assert (await client.get(approval)).json()["status"] == "EXPIRED"
        assert (await client.get("/v1/approvals", params={"run_id": str(run_id)})).json()[
            "items"
        ] == []
        late = await client.post(f"{approval}/resolve", json={"decision": "approve_once"})
        assert late.status_code == 409, late.text
        assert late.json()["error"]["code"] == "conflict"
        assert late.json()["error"]["details"]["status"].upper() == "EXPIRED"

        async with build(
            settings=settings,
            storage="postgres",
            clock=clock,
            script=FakeModelScript(
                turns=[
                    ScriptedTurn(
                        text="The request expired, so nothing was written.",
                        context_contains="The approval expired.",
                    )
                ]
            ),
        ) as resumer:
            assert await run_worker_once(resumer, "expiry-resumer")
            assert not await run_worker_once(resumer, "nothing-left")
        completed = await client.get(f"/v1/runs/{run_id}")
        frames = await _stream(client, run_id)
        transcript = await _transcript(client, session_id)
        async with api.uow_factory() as uow:
            [invocation] = await uow.invocations.list_for_run(run_id, api.principal)

    assert completed.json()["status"] == RunStatus.COMPLETED.value, completed.json()
    ordered = [frame["event"] for frame in frames]
    [expiry] = [frame for frame in frames if frame["event"] == "approval.resolved"]
    assert expiry["data"]["resolution"] == "expired"
    assert "tool.call.completed" not in ordered
    assert ordered.index("approval.requested") < ordered.index("approval.resolved")
    assert ordered.index("approval.resolved") < ordered.index("run.completed")
    assert invocation.status is ToolInvocationStatus.DENIED
    assert invocation.outcome is not None
    assert invocation.outcome.reason_code == "approval.expired"
    assert invocation.effect_sent_at is None
    assert transcript == [
        ("user", "Record an external write."),
        ("assistant", "The request expired, so nothing was written."),
    ]


def _provider_error(kind: type[ModelTransientError] | type[ModelPermanentError]) -> Any:
    return kind(
        provider="fake",
        model="scripted",
        attempt_id=UUID(int=4242),
        message="synthetic provider outage",
    )


async def test_a_provider_outage_is_retried_and_a_refusal_fails_the_run_in_the_open() -> None:
    """Model failures, seen from the client (model-gateway.md, error classes;
    runtime-loop.md, model retries).

    A transient provider error is retried inside the run and the owner gets one
    answer. A permanent one fails the run: the client reads
    ``model_permanent_error`` on the run and as the stream's terminal event, no
    answer is recorded, and the chat answers the next message.
    """

    settings = database_settings()
    script = FakeModelScript(
        turns=[
            ScriptedTurn(fail_with=_provider_error(ModelTransientError)),
            ScriptedTurn(text="Here after a retry."),
            ScriptedTurn(fail_with=_provider_error(ModelPermanentError)),
            ScriptedTurn(text="Back again."),
        ]
    )
    async with (
        build(settings=settings, storage="postgres") as api,
        build(settings=settings, storage="postgres", script=script) as worker,
        api_client(api) as client,
    ):
        session_id, retried_run = await _open_chat(client, "First question.")
        assert await run_worker_once(worker, "retrying-worker")
        retried = await client.get(f"/v1/runs/{retried_run}")
        retried_frames = await _stream(client, retried_run)

        refused_run = await _send(client, session_id, "Second question.")
        assert await run_worker_once(worker, "refused-worker")
        refused = await client.get(f"/v1/runs/{refused_run}")
        refused_frames = await _stream(client, refused_run)
        assert not await run_worker_once(worker, "nothing-to-retry")

        next_run = await _send(client, session_id, "Third question.")
        assert await run_worker_once(worker, "next-message")
        assert await _status(client, next_run) == RunStatus.COMPLETED.value
        transcript = await _transcript(client, session_id)

    assert retried.json()["status"] == RunStatus.COMPLETED.value, retried.json()
    assert retried.json()["model_call_count"] == 2
    retried_events = [frame["event"] for frame in retried_frames]
    assert retried_events.count("assistant.message.completed") == 1
    assert retried_events.count("run.completed") == 1

    assert refused.json()["status"] == RunStatus.FAILED.value, refused.json()
    assert refused.json()["failure"]["reason"] == "model_permanent_error"
    refused_events = [frame["event"] for frame in refused_frames]
    assert refused_events.count("run.failed") == 1
    assert "assistant.message.completed" not in refused_events
    assert "run.completed" not in refused_events
    terminal = next(frame for frame in refused_frames if frame["event"] == "run.failed")
    assert terminal["data"]["failure"]["reason"] == "model_permanent_error"
    assert transcript == [
        ("user", "First question."),
        ("assistant", "Here after a retry."),
        ("user", "Second question."),
        ("user", "Third question."),
        ("assistant", "Back again."),
    ]


async def test_one_open_stream_carries_a_run_through_its_approval_pause_to_the_end() -> None:
    """A client that connects before the run starts keeps one connection
    (http-api-and-streaming.md, "When the stream ends, and when it does not").

    The stream stays open while the run waits on the card, because a
    suspension is not an end of stream, and closes by itself after the
    terminal event. Every persisted frame arrives once, in sequence order, and
    a replay of the finished run returns the same persisted frames.
    """

    script = FakeModelScript(
        turns=[_external_write("streamed-write"), ScriptedTurn(text="Written while you watched.")]
    )
    async with (
        build(settings=database_settings(), storage="postgres") as api,
        build(settings=database_settings(), storage="postgres", script=script) as worker,
        api_client(api) as client,
    ):
        _session_id, run_id = await _open_chat(client, "Record an external write.")
        watching = asyncio.create_task(client.get(f"/v1/runs/{run_id}/events", timeout=30.0))
        try:
            assert await run_worker_once(worker, "stream-parker")
            assert await _status(client, run_id) == RunStatus.WAITING_FOR_APPROVAL.value
            await asyncio.sleep(0.5)
            assert not watching.done(), "the stream closed when the run parked on its card"

            [card] = (await client.get("/v1/approvals", params={"run_id": str(run_id)})).json()[
                "items"
            ]
            resolved = await client.post(
                f"/v1/approvals/{card['id']}/resolve", json={"decision": "approve_once"}
            )
            assert resolved.status_code == 200, resolved.text
            assert await run_worker_once(worker, "stream-resumer")
            live = await asyncio.wait_for(watching, timeout=20.0)
        finally:
            watching.cancel()
            await asyncio.gather(watching, return_exceptions=True)
        replay = await _stream(client, run_id)

    assert live.status_code == 200, live.text
    assert live.headers["content-type"].startswith("text/event-stream")
    frames = _sse_frames(live.text)
    persisted = [frame for frame in frames if "id" in frame]
    identifiers = [frame["id"] for frame in persisted]
    assert identifiers == sorted(set(identifiers))
    ordered = [frame["event"] for frame in persisted]
    assert (
        max(ordered.index("approval.requested"), ordered.index("run.waiting_for_approval"))
        < ordered.index("approval.resolved")
        < ordered.index("tool.call.completed")
        < ordered.index("assistant.message.completed")
        < ordered.index("run.completed")
    ), ordered
    # Events recorded after the terminal one follow the close, so the replay may be longer.
    assert [frame for frame in replay if "id" in frame][: len(persisted)] == persisted
