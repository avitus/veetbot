"""ADR-0325: Chat reports a call's outcome in the conversation that placed it.

The 2026-11-13 regression: the owner asked Chat to call, Chat answered "the
call was placed", and nothing ever said whether anyone answered or what they
said. The provider's result arrived and was stored; only a push pointed at it.
"""

import asyncio
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.models.fake import FakeModelProvider
from agent_core.application.call_authorization import _PHONE_NUMBER
from agent_core.bootstrap import Composition, build
from agent_core.domain.browser import BrowserObservation, BrowserProviderError
from agent_core.domain.calls import call_reference
from agent_core.domain.errors import ConflictError
from agent_core.domain.mcp import MCPCallResult
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.runs import Run, RunStatus
from agent_core.domain.views import TextContentBlock
from agent_core.execution.manager import SandboxManager
from agent_core.ports.dispatch import RunDispatcher
from tests.contract.test_bland_client_contract import CALL_ID, RECIPIENT
from tests.gates.test_browser_task_budget_adr0130 import _bound_session
from tests.gates.test_call_lifecycle import SIGNING_FIXTURE, arguments, normalized_call, signed_body
from tests.gates.test_owner_requested_calls import (
    FIRE_AT,
    NOW,
    call_factory,
    call_settings,
    fire,
    placed,
    settle,
)
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_code_mode import _Manager as ScriptedSandbox

REPORT = "She answered and said she was awake."


def turns(*, report: bool = True) -> list[ScriptedTurn]:
    placed_call = [
        ScriptedTurn(
            # Explicit identifiers: one conversation holds every run's tool pairs.
            tool_calls=[
                ScriptedToolCall(
                    name="mcp.bland_call.start_call", arguments=arguments(), call_id="place"
                )
            ],
            stop_reason=StopReason.TOOL_USE,
        ),
        ScriptedTurn(text="I placed the call.", stop_reason=StopReason.END_TURN),
    ]
    if not report:
        return placed_call
    return [
        *placed_call,
        ScriptedTurn(
            tool_calls=[
                ScriptedToolCall(
                    name="mcp.bland_read.get_call",
                    arguments={"call_id": call_reference(CALL_ID)},
                    call_id="read",
                )
            ],
            stop_reason=StopReason.TOOL_USE,
        ),
        ScriptedTurn(text=REPORT, stop_reason=StopReason.END_TURN),
    ]


async def place(app: Composition) -> Run:
    run_id = await app.runs.submit(f"Call Cheryl at {RECIPIENT} and check she is awake.")
    run = await asyncio.wait_for(app.runs.wait_terminal(run_id), timeout=5)
    assert run.status is RunStatus.COMPLETED, run.failure
    return run


async def session_runs(app: Composition, session_id: UUID) -> list[Run]:
    async with app.uow_factory() as uow:
        events = await uow.events.list_after(session_id, 0, app.principal)
        ids = list(dict.fromkeys(event.run_id for event in events if event.run_id is not None))
        return [await uow.runs.get(run_id, app.principal) for run_id in ids]


async def test_chat_reports_the_outcome_in_the_conversation_that_placed_the_call() -> None:
    factory = await call_factory(read_tools=True)
    async with build(
        settings=call_settings(),
        script=FakeModelScript(turns=turns()),
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        call_run = await place(app)

        assert await app.call_follow_ups.run_once() == 0, "no result yet, so nothing to report"
        await settle(app, call_run, "completed")
        assert await app.call_follow_ups.run_once() == 1

        [first, follow_up] = await session_runs(app, call_run.session_id)
        assert first.id == call_run.id
        follow_up = await asyncio.wait_for(app.runs.wait_terminal(follow_up.id), timeout=5)
        assert await app.call_follow_ups.run_once() == 0, "one report per call"
        async with app.uow_factory() as uow:
            seed = await uow.events.latest_before(
                follow_up.session_id,
                follow_up.seed_event_sequence + 1,
                "user.message.created",
                app.principal,
            )
            shown = await uow.events.list_conversation_after(
                follow_up.session_id, 0, app.principal, limit=100
            )
            logged = await uow.events.list_after(follow_up.session_id, 0, app.principal)
        pending = await app.approvals.list_pending(run_id=follow_up.id)

    assert follow_up.status is RunStatus.COMPLETED, follow_up.failure
    assert follow_up.final_message == REPORT
    # The unattended run can read the call and nothing else; it cannot place one.
    assert follow_up.principal_scopes == {"mcp.bland_read.use"}
    assert pending == []
    assert placed(factory) == 1
    # The platform's note is context only: not the owner's words, and not shown as theirs.
    assert seed is not None and seed.run_id == follow_up.id
    assert seed.actor_type == "calling"
    note = seed.payload["content"]
    assert isinstance(note, str)
    assert "answered" in note
    # Two calls placed in one minute with one outcome must not share a note: the
    # reference names this call alone, and the reader resolves it.
    assert call_reference(CALL_ID) in note and CALL_ID not in note
    assert not any(character.isdigit() for character in call_reference(CALL_ID))
    read = [event.event_type for event in logged if event.run_id == follow_up.id]
    assert "tool.call.completed" in read and "tool.call.failed" not in read
    assert "She said she was awake." not in note, "the note carries no call content"
    assert _PHONE_NUMBER.findall(note) == [], "nothing the number check could read as dialable"
    assert seed.sequence not in {event.sequence for event in shown}
    assert REPORT in str([event.payload for event in shown])


@pytest.mark.parametrize("deferred", [False, True], ids=["direct", "tool.call"])
async def test_browser_bound_chat_reports_once_with_only_call_read_authority(
    deferred: bool,
) -> None:
    factory = await call_factory(read_tools=True)
    conversation = turns()
    if deferred:
        [start] = conversation[0].tool_calls
        conversation[0].tool_calls = [
            ScriptedToolCall(
                name="tool.call",
                arguments={"name": start.name, "arguments": start.arguments},
                call_id=start.call_id,
            )
        ]
    script = FakeModelScript(
        turns=[*conversation, ScriptedTurn(text="Ready.", stop_reason=StopReason.END_TURN)]
    )
    async with build(
        settings=call_settings(),
        script=script,
        fixed_clock_at=NOW,
        sequential_ids=True,
        browser_provider_override=FakeBrowserProvider(),
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        chat = await _bound_session(app)
        placing = await app.runs.submit(f"Call Cheryl at {RECIPIENT}.", chat)
        run = await app.runs.wait_terminal(placing)
        assert run.status is RunStatus.COMPLETED, run.failure
        owner_plan = await app.executor._context_planner.current(chat)
        assert owner_plan and "browser.navigate" in owner_plan.tool_names
        model = cast(FakeModelProvider, app.executor._model_provider)
        assert model.requests[-1].tool_choice == "none"
        assert await app.call_follow_ups.run_once() == 0

        service = app.services.calls
        assert service is not None
        async with app.uow_factory() as uow:
            [dispatch] = await uow.calls.list(app.principal, "dispatch")

        async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
            if name == "provider_list_calls":
                return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
            assert name == "provider_get_call" and args["provider_call_id"] == CALL_ID
            return MCPCallResult(
                structured={
                    **normalized_call(),
                    "summary": REPORT,
                    "transcript": "I'm awake.",
                    "direction": "outbound",
                    "created_at": NOW.isoformat(),
                    "request_id": dispatch.key,
                }
            )

        service.provider = provider
        assert await service.receive(*signed_body(), SIGNING_FIXTURE)
        assert await service.reconcile() == 1
        assert await app.call_follow_ups.run_once() == 1
        _, queued = await session_runs(app, chat)
        report = await app.runs.wait_terminal(queued.id)
        assert report.final_message == REPORT, report.failure
        assert report.principal_scopes == {"mcp.bland_read.use"}
        plan = await app.executor._context_planner.current(chat)
        assert plan and "mcp.bland_read.get_call" in plan.tool_names
        assert not any(
            name.startswith(("browser.", "mcp.bland_call."))
            for name in (*plan.tool_names, *plan.deferred_tool_names)
        )
        assert not plan.browser_origins and plan.browser_profile_id is None
        async with app.uow_factory() as uow:
            [read] = await uow.invocations.list_for_run(report.id, app.principal)
            visible = await uow.events.list_conversation_after(chat, 0, app.principal, limit=100)
        assert read.tool_name == "mcp.bland_read.get_call"
        assert read.structured_result and read.structured_result["summary"] == REPORT
        assert REPORT in str([event.payload for event in visible if event.run_id == report.id])
        assert await service.receive(*signed_body(), SIGNING_FIXTURE)
        assert await service.reconcile() == 0
        assert await app.call_follow_ups.run_once() == 0

        next_run = await app.runs.submit("Thanks.", chat)
        assert (await app.runs.wait_terminal(next_run)).status is RunStatus.COMPLETED
        restored = await app.executor._context_planner.current(chat)
        assert restored and restored.browser_profile_id == owner_plan.browser_profile_id
        assert "browser.navigate" in restored.tool_names


async def test_a_report_waits_while_the_owner_is_mid_turn_and_never_answers_a_question() -> None:
    factory = await call_factory(read_tools=True)
    script = FakeModelScript(
        turns=[
            *turns(report=False),
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="conversation.ask_user",
                        arguments={"question": "Which day?"},
                        call_id="ask",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
        ]
    )
    async with build(
        settings=call_settings(),
        script=script,
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        call_run = await place(app)
        await settle(app, call_run, "completed")
        asking = await app.runs.submit("Also book the salon.", call_run.session_id)
        for _ in range(200):
            if (await app.runs.get(asking)).status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        assert (await app.runs.get(asking)).status is RunStatus.WAITING_FOR_USER

        assert await app.call_follow_ups.run_once() == 0
        runs = await session_runs(app, call_run.session_id)

    assert [run.id for run in runs] == [call_run.id, asking]


async def test_a_call_dispatched_before_this_decision_is_never_reported() -> None:
    """Deploying must not post a report into every old conversation that placed a call."""
    factory = await call_factory(read_tools=True)
    async with build(
        settings=call_settings(),
        script=FakeModelScript(turns=turns(report=False)),
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        call_run = await place(app)
        async with app.uow_factory() as uow:
            [dispatch] = await uow.calls.list(app.principal, "dispatch")
            legacy = {k: v for k, v in dispatch.payload.items() if k != "follow_up"}
            await uow.calls.put(
                dispatch.model_copy(update={"revision": dispatch.revision + 1, "payload": legacy}),
                expected_revision=dispatch.revision,
            )
        await settle(app, call_run, "completed")

        assert await app.call_follow_ups.run_once() == 0
        runs = await session_runs(app, call_run.session_id)

    assert [run.id for run in runs] == [call_run.id]


async def test_a_result_that_arrives_too_late_is_left_to_the_push() -> None:
    factory = await call_factory(read_tools=True)
    async with build(
        settings=call_settings(),
        script=FakeModelScript(turns=turns(report=False)),
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None and isinstance(app.clock, FixedClock)
        call_run = await place(app)
        await settle(app, call_run, "completed")
        app.clock.advance(timedelta(minutes=31))

        assert await app.call_follow_ups.run_once() == 0
        async with app.uow_factory() as uow:
            [dispatch] = await uow.calls.list(app.principal, "dispatch")
        runs = await session_runs(app, call_run.session_id)

    assert dispatch.payload["follow_up"] == "expired"
    assert [run.id for run in runs] == [call_run.id]


async def test_a_scheduled_call_is_not_reported_a_second_time() -> None:
    """A scheduled occurrence reads its own outcome and has its own alert."""
    factory = await call_factory(read_tools=True)
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="schedule.create",
                        arguments={
                            "title": "Call Riv",
                            "instruction": f"Place one call to Riv at {RECIPIENT}.",
                            "at": FIRE_AT.isoformat(),
                            "place_call": True,
                        },
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="Scheduled.", stop_reason=StopReason.END_TURN),
            *turns(report=False),
        ]
    )
    async with build(
        settings=call_settings(schedule_api_enabled=True, schedule_worker_enabled=True),
        script=script,
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        chat = await app.runs.submit(f"Call Riv at {RECIPIENT} at 6:15 tonight.")
        created = await asyncio.wait_for(app.runs.wait_terminal(chat), timeout=5)
        assert created.status is RunStatus.COMPLETED, created.failure
        [record] = (await app.schedules.list(app.principal, 10, None)).items
        occurrence = await fire(app, record.schedule.id)
        assert occurrence.status is RunStatus.COMPLETED, occurrence.failure
        await settle(app, occurrence, "completed")

        assert await app.call_follow_ups.run_once() == 0
        async with app.uow_factory() as uow:
            [dispatch] = await uow.calls.list(app.principal, "dispatch")
        runs = await session_runs(app, occurrence.session_id)

    assert dispatch.payload["follow_up"] == "skipped"
    assert [run.id for run in runs] == [occurrence.id]


async def test_the_kill_switch_leaves_results_to_the_push_alone() -> None:
    factory = await call_factory()
    async with build(
        settings=call_settings(call_result_follow_up_enabled=False),
        script=FakeModelScript(turns=turns(report=False)),
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is None


class _HeldDispatcher:
    """Leave the report run queued so a message can arrive while it is active."""

    async def dispatch(self, run_id: UUID) -> None:
        return None

    async def resume(self, run_id: UUID) -> None:
        return None


async def test_a_follow_up_is_never_steered_into_the_read_only_report_run() -> None:
    """ADR-0324 steering would hand the owner's next request to a run that cannot act."""
    factory = await call_factory(read_tools=True)
    async with build(
        settings=call_settings(run_steering_enabled=True),
        script=FakeModelScript(turns=turns()),
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        call_run = await place(app)
        await settle(app, call_run, "completed")
        dispatcher = app.call_follow_ups._dispatcher
        app.call_follow_ups._dispatcher = _HeldDispatcher()
        assert await app.call_follow_ups.run_once() == 1
        [_, report] = await session_runs(app, call_run.session_id)
        assert report.status is RunStatus.QUEUED

        with pytest.raises(ConflictError) as refused:
            await app.services.runs.submit(
                app.principal,
                call_run.session_id,
                [TextContentBlock(text="Also book the salon.")],
                None,
                None,
            )
        async with app.uow_factory() as uow:
            held = await uow.pending_inputs.list_for_run(report.id, app.principal)
        await dispatcher.dispatch(report.id)
        finished = await asyncio.wait_for(app.runs.wait_terminal(report.id), timeout=5)

    assert refused.value.reason == "active_run_exists"
    assert held == []
    assert finished.final_message == REPORT


class _FailsFirstDispatcher(_HeldDispatcher):
    """Refuse the first report and start the rest."""

    def __init__(self, inner: RunDispatcher) -> None:
        self.inner = inner
        self.attempted: list[UUID] = []

    async def dispatch(self, run_id: UUID) -> None:
        self.attempted.append(run_id)
        if len(self.attempted) == 1:
            raise RuntimeError("dispatch unavailable")
        await self.inner.dispatch(run_id)


async def test_a_dispatch_failure_does_not_end_the_pass() -> None:
    """One report that cannot start must not hold back the other calls in the pass."""
    factory = await call_factory(read_tools=True)
    script = FakeModelScript(
        turns=[*turns(report=False), *turns(report=False), *turns()[2:], *turns()[2:]]
    )
    async with build(
        settings=call_settings(),
        script=script,
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        assert app.call_follow_ups is not None
        # One call is active at a time, so the first ends before the second is placed.
        first_call = await place(app)
        await settle(app, first_call, "completed")
        second_call = await place(app)
        await settle(app, second_call, "completed")
        assert first_call.session_id != second_call.session_id
        real = app.call_follow_ups._dispatcher
        failing = _FailsFirstDispatcher(real)
        app.call_follow_ups._dispatcher = failing

        assert await app.call_follow_ups.run_once() == 1
        refused, started = failing.attempted
        reported = await asyncio.wait_for(app.runs.wait_terminal(started), timeout=5)
        await real.dispatch(refused)
        late = await asyncio.wait_for(app.runs.wait_terminal(refused), timeout=5)

    assert reported.final_message == REPORT
    assert late.final_message == REPORT
    assert {reported.session_id, late.session_id} == {
        first_call.session_id,
        second_call.session_id,
    }


async def test_placement_through_the_script_bridge_requests_only_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = await call_factory(read_tools=True)
    manager = ScriptedSandbox([("mcp.bland_call.start_call", arguments())])
    monkeypatch.setattr(SandboxManager, "execute_for", manager.execute_for)
    conversation = turns(report=False)
    conversation[0].tool_calls = [
        ScriptedToolCall(
            name="sandbox.run_code", arguments={"code": "print('placing call')"}, call_id="script"
        )
    ]
    async with build(
        settings=call_settings(code_mode_enabled=True),
        script=FakeModelScript(turns=conversation),
        fixed_clock_at=NOW,
        sequential_ids=True,
        mcp_client_factory=factory,
    ) as app:
        await place(app)
        model = cast(FakeModelProvider, app.executor._model_provider)
        assert placed(factory) == 1
        assert model.requests[-1].tool_choice == "none"


async def test_placement_followed_by_a_browser_recovery_requests_only_acknowledgement() -> None:
    class ChangedPage(FakeBrowserProvider):
        async def observe(self) -> BrowserObservation:
            if self.observation_count == 0:
                self.observation_count += 1
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            return await super().observe()

    factory = await call_factory(read_tools=True)
    browser = ChangedPage()
    conversation = turns(report=False)
    conversation[0].tool_calls.append(
        ScriptedToolCall(name="browser.observe", arguments={}, call_id="read-page")
    )
    async with build(
        settings=call_settings(),
        script=FakeModelScript(turns=conversation),
        fixed_clock_at=NOW,
        sequential_ids=True,
        browser_provider_override=browser,
        mcp_client_factory=factory,
    ) as app:
        chat = await _bound_session(app)
        placing = await app.runs.submit(f"Call Cheryl at {RECIPIENT}.", chat)
        run = await asyncio.wait_for(app.runs.wait_terminal(placing), timeout=5)
        assert run.status is RunStatus.COMPLETED, run.failure
        assert browser.observation_count == 2
        assert placed(factory) == 1
        model = cast(FakeModelProvider, app.executor._model_provider)
        assert model.requests[-1].tool_choice == "none"
