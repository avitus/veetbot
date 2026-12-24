"""Code mode end to end: a chat's script runs for real over HTTP and PostgreSQL.

Guards ADR-0342 and docs/plan/tool-system.md "Code mode (ADR-0342)" where the
unit and gate suites stop at an in-memory composition:

- "The script's view", "What a script can reach" and decision 12: a script
  written for the owner's request starts without a card, reaches a pinned tool
  by its own name and by the spelling a provider shows the model, and every
  record of the call carries the tool's own name.
- "Identity, output and trust" and "Budget": only what the script prints
  returns to the model, bridged calls count against the run's tool-call
  count, and the orchestration-only step is given back.
- "Approval" and decision 14: later scripts of the owner's request start
  without a card although earlier output is outside content, and each start
  is recorded with the authority it ran under.
- docs/plan/event-log-and-persistence.md "Projections": a call a script made
  is recorded but adds nothing to the session's history, so a run that
  reloads its conversation after an approval can go on. Production runs
  failed there on 2026-11-24.

The scripts run through the same entry point the sandbox image runs, as a
subprocess whose bridge is a local socket, so each tool call crosses the real
bridge session and the real pipeline.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from uuid import UUID

import httpx
import pytest

from agent_core.bootstrap import build
from agent_core.config import Settings
from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.messages import (
    FakeModelScript,
    ScriptedToolCall,
    ScriptedTurn,
    StopReason,
)
from agent_core.domain.runs import RunStatus
from agent_core.evals.code_mode import ScriptExecutionEnvironment
from tests.integration.journey_support import api_client, run_worker_once
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration

TIME_TOOL = "system.current_time"
WRITE_TOOL = "demo.external_write"
TOOLS = [SANDBOX_RUN_CODE_TOOL_NAME, TIME_TOOL, WRITE_TOOL]
OWNER_CHAT_KIND = "owner_chat_script"

# The model is shown `system_current_time`, never the dotted name (decision 12).
SHOWN_SPELLING_SCRIPT = """\
shown = tools.system_current_time(timezone="UTC")
own = tools.call("system.current_time", {"timezone": "UTC"})
try:
    tools.system_current(timezone="UTC")
except ToolCallError as refused:
    print(refused.status, refused.reason_code)
print("(UTC" in shown, "(UTC" in own)
"""


def _settings() -> Settings:
    return replace(database_settings(), code_mode_enabled=True)


def _script_turn(call_id: str, code: str) -> ScriptedTurn:
    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name=SANDBOX_RUN_CODE_TOOL_NAME, arguments={"code": code}, call_id=call_id
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )


def _final(text: str) -> ScriptedTurn:
    return ScriptedTurn(text=text, stop_reason=StopReason.END_TURN)


async def _ask(client: httpx.AsyncClient, text: str, key: str) -> UUID:
    created = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
    assert created.status_code == 201, created.text
    submitted = await client.post(
        f"/v1/sessions/{created.json()['id']}/messages",
        headers={"Idempotency-Key": key},
        json={"content": [{"type": "text", "text": text}]},
    )
    assert submitted.status_code == 202, submitted.text
    return UUID(submitted.json()["run_id"])


async def _frames(client: httpx.AsyncClient, run_id: UUID) -> list[tuple[str, dict[str, Any]]]:
    """The run's persisted events, as the public stream replays them."""
    stream = await client.get(f"/v1/runs/{run_id}/events", timeout=10.0)
    assert stream.status_code == 200, stream.text
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in stream.text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields and "data" in fields:
            frames.append((fields["event"], json.loads(fields["data"])))
    return frames


async def _pending(client: httpx.AsyncClient, run_id: UUID) -> list[dict[str, Any]]:
    listed = await client.get("/v1/approvals", params={"run_id": str(run_id)})
    assert listed.status_code == 200, listed.text
    items: list[dict[str, Any]] = listed.json()["items"]
    return items


def _build(script: FakeModelScript) -> Any:
    return build(
        settings=_settings(),
        storage="postgres",
        script=script,
        enabled_tools=TOOLS,
        fake_environment_factory=ScriptExecutionEnvironment,
    )


async def test_a_clean_script_reaches_tools_by_shown_name_and_returns_only_what_it_prints() -> None:
    """One script, three bridge requests, no card, one step and one printed answer."""
    model = FakeModelScript(
        turns=[_script_turn("call_script", SHOWN_SPELLING_SCRIPT), _final("It is the same time.")]
    )
    async with _build(model) as composition, api_client(composition) as client:
        run_id = await _ask(client, "Check the time two ways in one script.", "code-mode-clean")
        assert await run_worker_once(composition, "code-mode-clean")

        run = (await client.get(f"/v1/runs/{run_id}")).json()
        assert run["status"] == RunStatus.COMPLETED.value, run["failure"]
        assert await _pending(client, run_id) == []
        frames = await _frames(client, run_id)

    assert not [data for event, data in frames if event == "approval.requested"]
    started = [data["name"] for event, data in frames if event == "tool.call.started"]
    # Both spellings were recorded under the tool's own name. The name that
    # fits no pinned tool reached nothing.
    assert started == [SANDBOX_RUN_CODE_TOOL_NAME, TIME_TOOL, TIME_TOOL]
    completed = {
        data["call_id"]: data["result_item"]["content"][0]["text"]
        for event, data in frames
        if event == "tool.call.completed"
    }
    # The model receives what the script printed and nothing a call returned.
    assert completed.pop("call_script") == "denied policy.matrix.unknown_tool\nTrue True\n"
    assert len(completed) == 2 and all(call.startswith("bridge:") for call in completed)
    # The script and each call that got past the bridge's own refusal are
    # counted, the unknown name included: it was recorded before the pipeline
    # refused it. The run made two model requests, one for the script and one
    # for the answer below, and the orchestration-only step was given back.
    assert run["tool_call_count"] == 4
    assert (run["step_count"], run["model_call_count"]) == (1, 1)
    terminal = next(data for event, data in frames if event == "run.completed")
    assert terminal["final_message"]["content"] == [
        {"kind": "text", "text": "It is the same time."}
    ]


async def test_later_scripts_of_the_owners_request_show_no_card() -> None:
    """Three scripts, each after the last one's output, and no approval."""
    model = FakeModelScript(
        turns=[
            _script_turn("first", "print('first')"),
            _script_turn("second", "print('second')"),
            _script_turn("third", "print('third')"),
            _final("All three scripts ran."),
        ]
    )
    async with _build(model) as composition, api_client(composition) as client:
        run_id = await _ask(client, "Work it out with scripts.", "code-mode-no-card")
        assert await run_worker_once(composition, "code-mode-no-card")
        run = (await client.get(f"/v1/runs/{run_id}")).json()
        assert run["status"] == RunStatus.COMPLETED.value, run["failure"]
        assert await _pending(client, run_id) == []
        events = await composition.runs.events(run_id)

    assert not [event for event in events if event.event_type == "approval.requested"]
    # The first script's source is Veetbot's own; output makes the later two outside content.
    uses = [
        (event.payload["call_id"], event.payload["authorization_ref"])
        for event in events
        if event.event_type == "tool.call.authorized"
        and event.payload.get("authorization_kind") == OWNER_CHAT_KIND
    ]
    assert uses == [("second", str(run_id)), ("third", str(run_id))]


async def test_a_run_goes_on_after_an_approval_that_follows_a_scripts_tool_calls() -> None:
    """Scripts call tools, a direct change asks, and the run still answers."""
    model = FakeModelScript(
        turns=[
            _script_turn("first", 'tools.system_current_time(timezone="UTC")\nprint("first")'),
            _script_turn("second", 'tools.system_current_time(timezone="UTC")\nprint("second")'),
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name=WRITE_TOOL,
                        arguments={"destination": "demo", "content": "total"},
                        call_id="write",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            _script_turn("third", "print('third')"),
            _final("All three scripts ran."),
        ]
    )
    async with _build(model) as composition, api_client(composition) as client:
        run_id = await _ask(client, "Work it out with scripts.", "code-mode-reload")
        assert await run_worker_once(composition, "code-mode-reload-parker")
        parked = await client.get(f"/v1/runs/{run_id}")
        assert parked.json()["status"] == RunStatus.WAITING_FOR_APPROVAL.value, parked.text
        [card] = await _pending(client, run_id)
        assert card["tool_name"] == WRITE_TOOL
        allowed = await client.post(
            f"/v1/approvals/{card['id']}/resolve", json={"decision": "approve_once"}
        )
        assert allowed.status_code == 200, allowed.text
        # The resumed worker reloads the conversation from the session's history.
        assert await run_worker_once(composition, "code-mode-reload-resumer")
        run = (await client.get(f"/v1/runs/{run_id}")).json()
        frames = await _frames(client, run_id)

    assert run["status"] == RunStatus.COMPLETED.value, run["failure"]
    printed = [
        data["result_item"]["content"][0]["text"]
        for event, data in frames
        if event == "tool.call.completed" and data["name"] == SANDBOX_RUN_CODE_TOOL_NAME
    ]
    assert printed == ["first\n", "second\n", "third\n"]
    # Both bridged calls are on the record and in the count; neither is history.
    assert [data["name"] for event, data in frames if event == "tool.call.completed"].count(
        TIME_TOOL
    ) == 2
    assert run["tool_call_count"] == 6


async def test_approval_inside_a_script_survives_the_command_deadline() -> None:
    """The next worker resumes a held change without repeating the earlier read."""
    saving = _script_turn(
        "saving",
        'tools.system_current_time(timezone="UTC")\n'
        'tools.demo.external_write(destination="demo", content="total")\n'
        'print("saved")',
    )
    assert isinstance(saving.tool_calls[0].arguments, dict)
    saving.tool_calls[0].arguments["timeout_seconds"] = 2
    model = FakeModelScript(
        turns=[_script_turn("reading", 'print("read")'), saving, _final("Saved.")]
    )
    async with _build(model) as composition, api_client(composition) as client:
        run_id = await _ask(client, "Read the pages and save the total.", "held-change")
        assert await run_worker_once(composition, "held-change-start")
        parked = (await client.get(f"/v1/runs/{run_id}")).json()
        assert parked["status"] == RunStatus.WAITING_FOR_APPROVAL.value, parked["failure"]
        [card] = await _pending(client, run_id)
        assert card["tool_name"] == WRITE_TOOL
        allowed = await client.post(
            f"/v1/approvals/{card['id']}/resolve", json={"decision": "approve_once"}
        )
        assert allowed.status_code == 200, allowed.text
        assert await run_worker_once(composition, "held-change-resume")
        run = (await client.get(f"/v1/runs/{run_id}")).json()
        assert run["status"] == RunStatus.COMPLETED.value, run["failure"]
        assert await _pending(client, run_id) == []
        frames = await _frames(client, run_id)

    completed = [data for event, data in frames if event == "tool.call.completed"]
    assert [data["name"] for data in completed] == [
        SANDBOX_RUN_CODE_TOOL_NAME,
        TIME_TOOL,
        WRITE_TOOL,
        SANDBOX_RUN_CODE_TOOL_NAME,
    ]
    assert completed[-1]["result_item"]["content"][0]["text"] == "saved\n"
    assert run["tool_call_count"] == 4


async def test_decision_before_script_park_queues_exactly_one_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.runtime import executor

    saving = _script_turn(
        "saving", 'tools.demo.external_write(destination="demo", content="total")'
    )
    assert isinstance(saving.tool_calls[0].arguments, dict)
    saving.tool_calls[0].arguments["timeout_seconds"] = 2
    model = FakeModelScript(turns=[saving, _final("Saved.")])
    async with _build(model) as composition, api_client(composition) as client:
        run_id = await _ask(client, "Save the total.", "decide-before-park")
        finalize = executor.finalize

        async def decide_before_park(context: Any, outcome: Any) -> Any:
            if outcome.suspension:
                [card] = await _pending(client, run_id)
                decision = await client.post(
                    f"/v1/approvals/{card['id']}/resolve", json={"decision": "approve_once"}
                )
                assert decision.status_code == 200, decision.text
            return await finalize(context, outcome)

        monkeypatch.setattr(executor, "finalize", decide_before_park)
        assert await run_worker_once(composition, "first-worker")
        assert await _pending(client, run_id) == []
        run = (await client.get(f"/v1/runs/{run_id}")).json()
        assert run["status"] == RunStatus.QUEUED.value, run["failure"]
        assert await run_worker_once(composition, "resume-worker")
        run = (await client.get(f"/v1/runs/{run_id}")).json()
        assert run["status"] == RunStatus.COMPLETED.value, run["failure"]
        assert not await run_worker_once(composition, "extra-worker")
        frames = await _frames(client, run_id)
        assert [data["name"] for event, data in frames if event == "tool.call.completed"].count(
            WRITE_TOOL
        ) == 1
