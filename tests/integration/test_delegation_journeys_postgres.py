"""Delegation journeys over the public API on PostgreSQL with durable workers.

The Milestone 13 HTTP gate runs the whole delegation inline on the in-memory
store, and the PostgreSQL worker proof never touches a route. These join the
two: a client submits over HTTP, the interactive and asynchronous workers carry
the parent and its child between them, and the client reads each state back
from the run views and streams (subagents-and-delegation.md, "Public surface,
scopes, and flags" and "Cancellation and recovery").
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx

from agent_core.adapters.determinism import FixedClock
from agent_core.bootstrap import Composition, build
from agent_core.config import Settings
from agent_core.domain.agents import Principal
from agent_core.domain.delegations import DelegationStatus
from agent_core.domain.messages import (
    FakeModelScript,
    ScriptedToolCall,
    ScriptedTurn,
    StopReason,
)
from agent_core.domain.runs import RunStatus
from agent_core.domain.tools import ToolInvocationStatus
from agent_core.policy.scopes import PLATFORM_SCOPES
from agent_core.runtime.worker import DurableWorker, MaintenanceWorker
from tests.contract.support import NOW
from tests.integration.journey_support import api_client
from tests.integration.m2_support import database_settings
from tests.integration.test_golden_journeys import _sse_frames


def _settings() -> Settings:
    return replace(database_settings(), delegation_enabled=True)


def _delegate(objective: str, call_id: str, *siblings: str) -> ScriptedTurn:
    """One ``delegate.run`` call: a child for ``objective`` and one per sibling."""

    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="delegate.run",
                arguments={
                    "briefs": [
                        {
                            "objective": each,
                            "success_condition": "A one-line answer.",
                            "allowed_tools": ["math.calculate"],
                        }
                        for each in (objective, *siblings)
                    ]
                },
                call_id=call_id,
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )


def _workers(composition: Composition) -> tuple[DurableWorker, DurableWorker]:
    interactive = composition.worker_factory("journey-interactive")
    asynchronous = composition.async_worker_factory("journey-async")
    assert isinstance(interactive, DurableWorker)
    assert isinstance(asynchronous, DurableWorker)
    return interactive, asynchronous


def _maintenance(composition: Composition) -> MaintenanceWorker:
    """The composition's own maintenance role, every sweep wired as deployed."""

    maintenance = composition.maintenance_factory()
    assert isinstance(maintenance, MaintenanceWorker)
    return maintenance


async def _delegation_record(api: Composition, run_id: UUID) -> dict[str, Any]:
    """What the ledger, the suspended call and the process log hold for one parent."""

    async with api.uow_factory() as uow:
        [delegation] = await uow.delegations.get_for_parent_run(run_id)
        [invocation] = [
            record
            for record in await uow.invocations.list_for_run(run_id, api.principal)
            if record.tool_name == "delegate.run"
        ]
        joined = [
            event
            for event in await uow.process_events.list("delegation.joined")
            if event.payload["parent_run_id"] == str(run_id)
        ]
        child_ends = [
            event
            for event in await uow.process_events.list("delegation.child_terminal")
            if event.payload["parent_run_id"] == str(run_id)
        ]
    return {
        "delegation": delegation,
        "invocation": invocation,
        "joined": joined,
        "child_ends": child_ends,
    }


async def _submit(client: httpx.AsyncClient, text: str) -> tuple[UUID, UUID]:
    created = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    submitted = await client.post(
        f"/v1/sessions/{session_id}/messages",
        json={"content": [{"type": "text", "text": text}]},
    )
    assert submitted.status_code == 202, submitted.text
    return session_id, UUID(submitted.json()["run_id"])


async def _view(client: httpx.AsyncClient, run_id: UUID) -> dict[str, Any]:
    response = await client.get(f"/v1/runs/{run_id}")
    assert response.status_code == 200, response.text
    view: dict[str, Any] = response.json()
    return view


async def _stream(client: httpx.AsyncClient, run_id: UUID) -> list[dict[str, Any]]:
    response = await client.get(f"/v1/runs/{run_id}/events", timeout=10.0)
    assert response.status_code == 200, response.text
    return _sse_frames(response.text)


async def _child_of(api: Composition, client: httpx.AsyncClient, run_id: UUID) -> UUID:
    """Learn the child the way a streaming client does: from the suspension event."""

    assert (await _view(client, run_id))["status"] == RunStatus.WAITING_FOR_APPROVAL.value
    [waiting] = [
        event
        for event in await api.runs.events(run_id)
        if event.event_type == "run.waiting_for_approval"
    ]
    suspension = waiting.payload["suspension"]
    assert suspension["kind"] == "child_run"
    [child_run_id] = suspension["child_run_ids"]
    return UUID(child_run_id)


async def test_a_delegated_answer_reaches_the_client_through_both_worker_classes() -> None:
    """The parent parks without a card, the child is an ordinary run the client
    can read, the asynchronous worker runs it, and the interactive worker
    finishes the parent with the child's answer in its context."""

    script = FakeModelScript(
        turns=[
            _delegate("Compute the delegated sum.", "journey-delegate"),
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="math.calculate",
                        arguments={"expression": "21+21"},
                        call_id="journey-child-math",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
                context_contains="<delegation_brief",
            ),
            ScriptedTurn(text="The delegated sum is 42.", context_contains="42"),
            ScriptedTurn(
                text="The child computed 42.", context_contains="The delegated sum is 42."
            ),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres") as api,
        build(settings=_settings(), storage="postgres", script=script) as worker,
        api_client(api) as client,
        api_client(
            api,
            principal=api.principal.model_copy(
                update={"tenant_id": "another-tenant", "principal_id": "another-owner"}
            ),
            client_address=("127.0.0.1", 43107),
        ) as stranger,
    ):
        interactive, asynchronous = _workers(worker)
        session_id, run_id = await _submit(client, "Delegate a sum.")
        # The parent is interactive work: the asynchronous class must not take it.
        assert await asynchronous.run_once() is False
        assert await interactive.run_once() is True

        child_run_id = await _child_of(api, client, run_id)
        # A child wait is not a card: nothing is offered for the owner to approve.
        cards = await client.get("/v1/approvals", params={"run_id": str(run_id)})
        assert cards.json()["items"] == []
        queued_child = await _view(client, child_run_id)
        assert queued_child["status"] == RunStatus.QUEUED.value
        assert queued_child["parent_run_id"] == str(run_id)
        assert (await stranger.get(f"/v1/runs/{child_run_id}")).status_code == 404
        # The child is asynchronous work, and the parked parent is not claimable.
        assert await interactive.run_once() is False

        assert await asynchronous.run_once() is True
        assert (await _view(client, child_run_id))["status"] == RunStatus.COMPLETED.value
        assert (await _view(client, run_id))["status"] == RunStatus.QUEUED.value
        assert await interactive.run_once() is True
        assert await interactive.run_once() is False
        assert await asynchronous.run_once() is False

        parent = await _view(client, run_id)
        parent_frames = await _stream(client, run_id)
        child_frames = await _stream(client, child_run_id)
        transcript = await client.get(f"/v1/sessions/{session_id}/messages")

    assert parent["status"] == RunStatus.COMPLETED.value, parent
    assert parent["parent_run_id"] is None
    ordered = [frame["event"] for frame in parent_frames]
    assert (
        ordered.index("run.waiting_for_approval")
        < ordered.index("tool.call.completed")
        < ordered.index("assistant.message.completed")
        < ordered.index("run.completed")
    ), ordered
    terminal = next(frame for frame in parent_frames if frame["event"] == "run.completed")
    assert terminal["data"]["final_message"]["content"] == [
        {"kind": "text", "text": "The child computed 42."}
    ]
    child_terminal = next(frame for frame in child_frames if frame["event"] == "run.completed")
    assert child_terminal["data"]["final_message"]["content"] == [
        {"kind": "text", "text": "The delegated sum is 42."}
    ]
    assert {frame["data"]["run_id"] for frame in child_frames} == {str(child_run_id)}
    assert transcript.json()["items"][-1]["content"] == [
        {"type": "text", "text": "The child computed 42."}
    ]


async def test_stopping_a_parent_that_waits_on_a_queued_child_stops_the_child_too() -> None:
    """Cancellation propagates downward (subagents-and-delegation.md, "Cancellation
    and recovery").

    The child is still queued for the asynchronous worker when the owner stops
    the parent over HTTP. Both runs read as cancelled, the delegation and its
    suspended invocation are closed, and neither worker class finds anything to
    run, so the child's model call is never made.
    """

    script = FakeModelScript(
        turns=[
            _delegate("Never get to run.", "journey-cancelled-delegate"),
            ScriptedTurn(text="This child answer must never be produced."),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres") as api,
        build(settings=_settings(), storage="postgres", script=script) as worker,
        api_client(api) as client,
    ):
        interactive, asynchronous = _workers(worker)
        _session_id, run_id = await _submit(client, "Delegate, then stop.")
        assert await interactive.run_once() is True
        child_run_id = await _child_of(api, client, run_id)
        assert (await _view(client, child_run_id))["status"] == RunStatus.QUEUED.value

        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == RunStatus.CANCELLED.value
        assert (await _view(client, child_run_id))["status"] == RunStatus.CANCELLED.value
        assert await asynchronous.run_once() is False
        assert await interactive.run_once() is False

        parent_frames = await _stream(client, run_id)
        child_frames = await _stream(client, child_run_id)
        async with api.uow_factory() as uow:
            [delegation] = await uow.delegations.get_for_parent_run(run_id)
            [invocation] = [
                record
                for record in await uow.invocations.list_for_run(run_id, api.principal)
                if record.tool_name == "delegate.run"
            ]
            cancelled = await uow.process_events.list("delegation.cancelled")

    assert [frame["event"] for frame in parent_frames][-1] == "run.cancelled"
    child_events = [frame["event"] for frame in child_frames]
    assert child_events[-1] == "run.cancelled", child_events
    assert "model.request.started" not in child_events
    assert delegation.status is DelegationStatus.CANCELLED
    assert invocation.status is ToolInvocationStatus.FAILED
    assert invocation.outcome is not None
    assert invocation.outcome.reason_code == "tool.run_cancelled"
    assert [event.payload["parent_run_id"] for event in cancelled] == [str(run_id)]


async def test_stopping_only_the_child_lets_the_parent_report_it() -> None:
    """Cancellation never propagates upward: a child the owner stops joins as an
    error result and the parent goes on to answer with it."""

    script = FakeModelScript(
        turns=[
            _delegate("Be stopped by the owner.", "journey-child-stopped"),
            ScriptedTurn(text="The helper was stopped before it answered."),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres") as api,
        build(settings=_settings(), storage="postgres", script=script) as worker,
        api_client(api) as client,
    ):
        interactive, asynchronous = _workers(worker)
        _session_id, run_id = await _submit(client, "Delegate, then stop the helper.")
        assert await interactive.run_once() is True
        child_run_id = await _child_of(api, client, run_id)

        stopped = await client.post(f"/v1/runs/{child_run_id}/cancel")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == RunStatus.CANCELLED.value
        assert (await _view(client, run_id))["status"] != RunStatus.CANCELLED.value

        # Whichever class owns the join, the parent must come back to the
        # interactive worker and finish.
        await asynchronous.run_once()
        assert await interactive.run_once() is True
        parent = await _view(client, run_id)
        async with api.uow_factory() as uow:
            [delegation] = await uow.delegations.get_for_parent_run(run_id)
            [invocation] = [
                record
                for record in await uow.invocations.list_for_run(run_id, api.principal)
                if record.tool_name == "delegate.run"
            ]

    assert parent["status"] == RunStatus.COMPLETED.value, parent
    assert delegation.status is DelegationStatus.JOINED
    assert delegation.result is not None
    assert [outcome.status for outcome in delegation.result.children] == [RunStatus.CANCELLED]
    assert invocation.status is ToolInvocationStatus.FAILED
    assert invocation.outcome is not None
    assert invocation.outcome.reason_code == "delegation.child_failed"


async def test_a_child_whose_workers_keep_dying_is_reported_to_the_parent_exactly_once() -> None:
    """A child the lease reaper fails still joins (subagents-and-delegation.md,
    "Suspension and join": a failed child "is a tool error the parent reads").

    Three asynchronous workers claim the child and die. The maintenance pass
    that fails it with ``max_attempts_exceeded`` is the only process left that
    knows it ended, so that pass delivers it: the parent is queued again, reads
    the failure as the delegation's error result and answers. A second
    maintenance role and later passes deliver nothing again and wake nothing.
    """

    clock = FixedClock(NOW)
    script = FakeModelScript(
        turns=[
            _delegate("Never survive a worker.", "journey-child-reaped"),
            ScriptedTurn(
                text="The helper kept crashing, so I have no answer from it.",
                context_contains="max_attempts_exceeded",
            ),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres", clock=clock) as api,
        build(settings=_settings(), storage="postgres", clock=clock, script=script) as worker,
        build(settings=_settings(), storage="postgres", clock=clock) as upkeep,
        api_client(api) as client,
    ):
        interactive, asynchronous = _workers(worker)
        maintenance = _maintenance(upkeep)
        _session_id, run_id = await _submit(client, "Delegate to a helper that keeps crashing.")
        assert await interactive.run_once() is True
        child_run_id = await _child_of(api, client, run_id)

        for death in range(3):
            doomed = DurableWorker(
                uow_factory=worker.uow_factory,
                executor=worker.executor,
                clock=clock,
                worker_id=f"doomed-child-worker-{death}",
                eligible_classes=(10,),
            )
            assert await doomed.claim() is not None, f"claim {death} found no child"
            clock.advance(timedelta(seconds=31))
            assert await maintenance.run_once() == 1
            if death < 2:
                # A child that can still be retried is not an ended child.
                assert (await _view(client, child_run_id))["status"] == RunStatus.QUEUED.value
                assert (await _view(client, run_id))["status"] == (
                    RunStatus.WAITING_FOR_APPROVAL.value
                )
                clock.advance(timedelta(seconds=2**death))

        child = await _view(client, child_run_id)
        assert child["status"] == RunStatus.FAILED.value, child
        assert child["failure"]["reason"] == "max_attempts_exceeded"
        # The pass that failed the child also delivered it to the parent.
        assert (await _view(client, run_id))["status"] == RunStatus.QUEUED.value

        # Another maintenance node and a later pass find the delivery done.
        assert await _maintenance(api).run_once() == 0
        assert await maintenance.run_once() == 0
        assert (await _view(client, run_id))["status"] == RunStatus.QUEUED.value
        assert await asynchronous.run_once() is False
        assert await interactive.run_once() is True

        # Nor does a pass after the answer bring either run back.
        assert await maintenance.run_once() == 0
        assert await interactive.run_once() is False
        assert await asynchronous.run_once() is False
        parent = await _view(client, run_id)
        child_after = await _view(client, child_run_id)
        parent_frames = await _stream(client, run_id)
        record = await _delegation_record(api, run_id)

    assert parent["status"] == RunStatus.COMPLETED.value, parent
    assert child_after["status"] == RunStatus.FAILED.value
    terminal = next(frame for frame in parent_frames if frame["event"] == "run.completed")
    assert terminal["data"]["final_message"]["content"] == [
        {"kind": "text", "text": "The helper kept crashing, so I have no answer from it."}
    ]
    delivered = [
        frame
        for frame in parent_frames
        if frame["event"] == "tool.call.completed" and frame["data"]["name"] == "delegate.run"
    ]
    assert len(delivered) == 1, [frame["event"] for frame in parent_frames]
    assert delivered[0]["data"]["reason_code"] == "delegation.child_failed"
    # Worked twice and no more: up to the delegation, then once with its result.
    assert [frame["event"] for frame in parent_frames].count("run.claimed") == 2
    delegation, invocation = record["delegation"], record["invocation"]
    assert delegation.status is DelegationStatus.JOINED
    assert delegation.result is not None
    [outcome] = delegation.result.children
    assert outcome.status is RunStatus.FAILED
    assert outcome.failure_reason == "max_attempts_exceeded"
    assert invocation.status is ToolInvocationStatus.FAILED
    assert invocation.outcome is not None
    assert invocation.outcome.reason_code == "delegation.child_failed"
    assert len(record["joined"]) == 1
    assert [event.payload["child_run_id"] for event in record["child_ends"]] == [str(child_run_id)]


async def test_a_reaped_child_does_not_cost_the_parent_its_siblings_answer() -> None:
    """One delegation, two children: one answers and its sibling is reaped.

    The first child's end is recorded by its own worker, which finds the
    sibling still live and leaves the delegation open. When the reaper fails
    the sibling, the maintenance pass joins both outcomes into the one result:
    the parent reads the answer and the failure together, once.
    """

    clock = FixedClock(NOW)
    script = FakeModelScript(
        turns=[
            _delegate(
                "Answer for the parent.",
                "journey-mixed-children",
                "Answer for the parent as well.",
            ),
            ScriptedTurn(
                text="The surviving helper found 12.", context_contains="<delegation_brief"
            ),
            ScriptedTurn(
                text="One helper found 12 and the other kept crashing.",
                context_contains="The surviving helper found 12.",
            ),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres", clock=clock) as api,
        build(settings=_settings(), storage="postgres", clock=clock, script=script) as worker,
        build(settings=_settings(), storage="postgres", clock=clock) as upkeep,
        api_client(api) as client,
    ):
        interactive, asynchronous = _workers(worker)
        maintenance = _maintenance(upkeep)
        _session_id, run_id = await _submit(client, "Delegate to two helpers.")
        assert await interactive.run_once() is True
        [waiting] = [
            event
            for event in await api.runs.events(run_id)
            if event.event_type == "run.waiting_for_approval"
        ]
        children = [UUID(child) for child in waiting.payload["suspension"]["child_run_ids"]]
        assert len(children) == 2

        assert await asynchronous.run_once() is True
        statuses = {child: (await _view(client, child))["status"] for child in children}
        assert sorted(statuses.values()) == [RunStatus.COMPLETED.value, RunStatus.QUEUED.value]
        # One answer is not the delegation's result while a sibling can still run.
        await maintenance.run_once()
        assert (await _view(client, run_id))["status"] == RunStatus.WAITING_FOR_APPROVAL.value

        for death in range(3):
            doomed = DurableWorker(
                uow_factory=worker.uow_factory,
                executor=worker.executor,
                clock=clock,
                worker_id=f"doomed-sibling-worker-{death}",
                eligible_classes=(10,),
            )
            assert await doomed.claim() is not None, f"claim {death} found no child"
            clock.advance(timedelta(seconds=31))
            assert await maintenance.run_once() == 1
            clock.advance(timedelta(seconds=2**death))

        assert (await _view(client, run_id))["status"] == RunStatus.QUEUED.value
        assert await maintenance.run_once() == 0
        assert await interactive.run_once() is True
        assert await interactive.run_once() is False
        assert await asynchronous.run_once() is False
        parent = await _view(client, run_id)
        record = await _delegation_record(api, run_id)

    assert parent["status"] == RunStatus.COMPLETED.value, parent
    delegation = record["delegation"]
    assert delegation.status is DelegationStatus.JOINED
    assert delegation.result is not None
    outcomes = {outcome.child_run_id: outcome for outcome in delegation.result.children}
    assert [outcome.child_run_id for outcome in delegation.result.children] == children
    [answered] = [child for child, status in statuses.items() if status == "COMPLETED"]
    [reaped] = [child for child, status in statuses.items() if status == "QUEUED"]
    assert outcomes[answered].status is RunStatus.COMPLETED
    assert outcomes[answered].summary == "The surviving helper found 12."
    assert outcomes[reaped].status is RunStatus.FAILED
    assert outcomes[reaped].failure_reason == "max_attempts_exceeded"
    assert record["invocation"].status is ToolInvocationStatus.FAILED
    assert len(record["joined"]) == 1
    assert sorted(event.payload["child_run_id"] for event in record["child_ends"]) == sorted(
        str(child) for child in children
    )


class _StagedWorkerDeathError(Exception):
    """Stands in for a worker process that dies between two of its own steps."""


async def test_a_child_whose_worker_dies_after_finishing_still_answers_the_parent() -> None:
    """The join does not depend on the worker that finished the child surviving
    (subagents-and-delegation.md, "Cancellation and recovery").

    The child's terminal state is committed and its worker dies before the
    post-run hooks, so the join that worker would have run never happens. The
    maintenance pass finds the ended child and joins it: the parent resumes
    with the child's answer, once.
    """

    script = FakeModelScript(
        turns=[
            _delegate("Answer, then lose the worker.", "journey-child-orphaned"),
            ScriptedTurn(text="The orphaned answer is 7.", context_contains="<delegation_brief"),
            ScriptedTurn(
                text="The helper answered 7.", context_contains="The orphaned answer is 7."
            ),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres") as api,
        build(settings=_settings(), storage="postgres", script=script) as worker,
        build(settings=_settings(), storage="postgres") as upkeep,
        api_client(api) as client,
    ):
        interactive, asynchronous = _workers(worker)
        maintenance = _maintenance(upkeep)
        _session_id, run_id = await _submit(client, "Delegate to a helper whose worker dies.")
        assert await interactive.run_once() is True
        child_run_id = await _child_of(api, client, run_id)

        async def die_before_the_hooks(_run_id: UUID, _lease_epoch: int | None) -> None:
            raise _StagedWorkerDeathError

        hooks = worker.executor._on_run_complete
        worker.executor._on_run_complete = die_before_the_hooks
        try:
            assert await asynchronous.run_once() is True
        finally:
            worker.executor._on_run_complete = hooks
        assert (await _view(client, child_run_id))["status"] == RunStatus.COMPLETED.value
        assert (await _view(client, run_id))["status"] == RunStatus.WAITING_FOR_APPROVAL.value
        assert await interactive.run_once() is False

        await maintenance.run_once()
        assert (await _view(client, run_id))["status"] == RunStatus.QUEUED.value
        await maintenance.run_once()
        assert await interactive.run_once() is True
        assert await interactive.run_once() is False
        assert await asynchronous.run_once() is False
        parent = await _view(client, run_id)
        parent_frames = await _stream(client, run_id)
        record = await _delegation_record(api, run_id)

    assert parent["status"] == RunStatus.COMPLETED.value, parent
    terminal = next(frame for frame in parent_frames if frame["event"] == "run.completed")
    assert terminal["data"]["final_message"]["content"] == [
        {"kind": "text", "text": "The helper answered 7."}
    ]
    delivered = [
        frame
        for frame in parent_frames
        if frame["event"] == "tool.call.completed" and frame["data"]["name"] == "delegate.run"
    ]
    assert len(delivered) == 1, [frame["event"] for frame in parent_frames]
    assert delivered[0]["data"]["reason_code"] == "tool.succeeded"
    assert record["delegation"].status is DelegationStatus.JOINED
    assert record["invocation"].status is ToolInvocationStatus.SUCCEEDED
    assert len(record["joined"]) == 1


async def test_an_owner_without_the_delegation_scope_is_refused_before_anything_exists() -> None:
    """``run.delegate`` guards the tool (subagents-and-delegation.md, "Public
    surface, scopes, and flags"): without it the call is denied by the ordinary
    scope check and never reaches materialization. No child run or session is
    created, the parent never parks, and the model is told why."""

    owner = Principal(
        tenant_id="local",
        principal_id="local-user",
        roles={"user"},
        scopes=set(PLATFORM_SCOPES) - {"run.delegate"},
    )
    script = FakeModelScript(
        turns=[
            _delegate("Never be created.", "journey-unscoped-delegate"),
            ScriptedTurn(
                text="I cannot hand this off.",
                context_contains="Missing required scope(s): run.delegate",
            ),
        ]
    )
    async with (
        build(settings=_settings(), storage="postgres", principal=owner) as api,
        build(settings=_settings(), storage="postgres", principal=owner, script=script) as worker,
        api_client(api) as client,
    ):
        interactive, asynchronous = _workers(worker)
        session_id, run_id = await _submit(client, "Delegate without permission.")
        assert await interactive.run_once() is True
        assert await asynchronous.run_once() is False

        parent = await _view(client, run_id)
        frames = await _stream(client, run_id)
        listed = await client.get("/v1/sessions")
        async with api.uow_factory() as uow:
            delegations = await uow.delegations.get_for_parent_run(run_id)

    assert parent["status"] == RunStatus.COMPLETED.value, parent
    [denied] = [frame for frame in frames if frame["event"] == "tool.call.denied"]
    assert denied["data"]["name"] == "delegate.run"
    assert denied["data"]["reason_code"] == "policy.scope.missing"
    assert "run.waiting_for_approval" not in [frame["event"] for frame in frames]
    assert delegations == []
    assert [item["id"] for item in listed.json()["items"]] == [str(session_id)]
