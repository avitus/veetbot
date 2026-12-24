"""Code mode approval: when a script Veetbot wrote runs without asking (ADR-0342).

A script written in a turn the owner opened runs without an approval, whatever
the turn has read (decision 14). Each call it makes is still decided by itself,
and a script in a turn someone else opened asks.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from agent_core.application.script_request_grants import OwnerChatScriptAuthorizer
from agent_core.bootstrap import build
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.messages import (
    FakeModelScript,
    ScriptedTurn,
    StopReason,
    TextPart,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.policies import SideEffectClass, TrustLevel
from agent_core.domain.runs import Run, RunCheckpoint, RunStatus
from agent_core.tools.executor import _argument_trust
from agent_core.tools.registry import RegisteredTool, StaticToolRegistry
from tests.contract.support import NOW, networked_sandbox
from tests.unit.test_code_mode import _Probe, _spec
from tests.unit.test_code_mode_budget import _RUN_CODE, _Script, _turn
from tests.unit.test_reply_attachments import _settings

_SOURCE = {"code": "print(sum(len(page) for page in pages))"}
# A read whose result is outside content, as a web page or a message is.
_OUTSIDE_READ = _spec("demo.outside", output_trust=TrustLevel.EXTERNAL_UNTRUSTED)


async def _submit(
    tmp_path: Path,
    turns: list[ScriptedTurn],
    tools: list[Any],
    *,
    config_dir: Path | None = None,
) -> tuple[Run, int, list[bool]]:
    """Run to the end, granting what is asked.

    Returns the run, how many approvals it asked for, and whether each named
    untrusted input as its reason.
    """
    model = FakeModelScript(
        turns=[*turns, ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN)]
    )
    untrusted: list[bool] = []
    async with build(
        settings=replace(_settings(tmp_path), config_dir=config_dir, code_mode_enabled=True),
        script=model,
        enabled_tools=[tool.spec.name for tool in tools],
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        for tool in tools:
            if tool.spec.name == SANDBOX_RUN_CODE_TOOL_NAME:
                # The setting registers the real tool; the test scripts its body.
                registered = cast(RegisteredTool, registry.get(tool.spec.name))
                registered.implementation = tool
            else:
                registry.register(tool)
        # The owner's message quotes no source, so nothing below is the
        # owner's own words.
        run_id = await built.runs.submit("Work out how long the pages are.")
        for _ in range(4):
            run = await built.runs.get(run_id)
            if run.status is not RunStatus.WAITING_FOR_APPROVAL:
                break
            [approval] = await built.approvals.list_pending(run_id=run_id)
            untrusted.append(approval.policy_decision.untrusted_escalation)
            await built.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        run = await built.runs.get(run_id)
    assert run.status is RunStatus.COMPLETED, run.failure
    return run, len(untrusted), untrusted


# --- through the pipeline -----------------------------------------------------


async def test_a_script_written_for_the_owners_request_runs_without_asking(
    tmp_path: Path,
) -> None:
    ordinary = _Probe(_spec("demo.ordinary"))
    script = _Script(_RUN_CODE, [["demo.ordinary"] * 2])

    _, asked, _ = await _submit(
        tmp_path, [_turn((SANDBOX_RUN_CODE_TOOL_NAME, "script"))], [script, ordinary]
    )

    assert asked == 0
    assert script.steps == [1]
    assert ordinary.executions == 2


async def test_a_script_written_after_outside_content_runs_without_asking(tmp_path: Path) -> None:
    outside = _Probe(_OUTSIDE_READ)
    script = _Script(_RUN_CODE, [[]])

    _, asked, untrusted = await _submit(
        tmp_path,
        [_turn(("demo.outside", "read")), _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script"))],
        [script, outside],
    )

    assert (asked, untrusted) == (0, [])
    assert script.steps == [2]


async def test_a_script_in_the_same_batch_as_an_outside_read_runs_without_asking(
    tmp_path: Path,
) -> None:
    outside = _Probe(_OUTSIDE_READ)
    script = _Script(_RUN_CODE, [[]])

    _, asked, untrusted = await _submit(
        tmp_path,
        [_turn(("demo.outside", "read"), (SANDBOX_RUN_CODE_TOOL_NAME, "script"))],
        [script, outside],
    )

    assert (asked, untrusted) == (0, [])


async def test_a_second_script_runs_after_the_first_has_returned_output(
    tmp_path: Path,
) -> None:
    script = _Script(_RUN_CODE, [[], []])

    _, asked, untrusted = await _submit(
        tmp_path,
        [
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "first")),
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "second")),
        ],
        [script],
    )

    # A script's output may carry whatever its tools returned.
    assert (asked, untrusted) == (0, [])
    assert script.steps == [1, 2]


async def test_a_script_after_an_outside_read_asks_where_the_sandbox_has_a_network(
    tmp_path: Path,
) -> None:
    """ADR-0389: with a network the script itself could send what the turn read."""
    outside = _Probe(_OUTSIDE_READ)
    script = _Script(_RUN_CODE, [[]])

    _, asked, untrusted = await _submit(
        tmp_path,
        [_turn(("demo.outside", "read")), _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script"))],
        [script, outside],
        config_dir=networked_sandbox(tmp_path),
    )

    assert (asked, untrusted) == (1, [True])


@pytest.mark.parametrize(
    ("deployment", "composed"),
    [("shipped", True), ("networked_sandbox", False), ("separate_approver", False)],
)
async def test_the_sandbox_rule_exists_only_offline_and_where_the_owner_approves(
    tmp_path: Path, deployment: str, composed: bool
) -> None:
    config_dir: Path | None = None
    if deployment == "networked_sandbox":
        config_dir = networked_sandbox(tmp_path)
    elif deployment == "separate_approver":
        config_dir = tmp_path / "configuration"
        (config_dir / "policy").mkdir(parents=True)
        (config_dir / "policy" / "default.yaml").write_text("self_approval:\n  enabled: false\n")
    async with build(settings=replace(_settings(tmp_path), config_dir=config_dir)) as built:
        standing = built.tool_pipeline._standing_authorizer
        authorizers = getattr(standing, "_authorizers", ())
    assert any(isinstance(item, OwnerChatScriptAuthorizer) for item in authorizers) is composed


async def test_another_sandbox_tool_still_asks_for_what_the_model_wrote(
    tmp_path: Path,
) -> None:
    command = _Script(
        _spec(
            "demo.script",
            input_schema=_RUN_CODE.input_schema,
            target_kind="sandbox",
            side_effect=_RUN_CODE.side_effect,
        ),
        [[]],
    )
    turn = _turn(("demo.script", "command"))
    turn.tool_calls[0].arguments = dict(_SOURCE)

    _, asked, untrusted = await _submit(tmp_path, [turn], [command])

    assert (asked, untrusted) == (1, [True])


async def test_a_change_a_script_makes_after_outside_content_still_asks(tmp_path: Path) -> None:
    outside = _Probe(_OUTSIDE_READ)
    write = _Probe(_spec("demo.write", side_effect=SideEffectClass.EXTERNAL_WRITE))
    script = _Script(_RUN_CODE, [["demo.write"]])
    model = FakeModelScript(
        turns=[
            _turn(("demo.outside", "read")),
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script")),
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with build(
        settings=replace(_settings(tmp_path), code_mode_enabled=True),
        script=model,
        enabled_tools=[SANDBOX_RUN_CODE_TOOL_NAME, "demo.outside", "demo.write"],
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        registry.register(outside)
        registry.register(write)
        registered = cast(RegisteredTool, registry.get(SANDBOX_RUN_CODE_TOOL_NAME))
        registered.implementation = script
        # The running script waits for the answer to its call's card.
        submitting = asyncio.create_task(built.runs.submit("Work out how long the pages are."))
        try:
            async with asyncio.timeout(20):
                while not (cards := await built.approvals.list_pending()):
                    assert not submitting.done(), "the change started without a card"
                    await asyncio.sleep(0.01)
                assert write.executions == 0
                [card] = cards
                await built.approvals.resolve(card.id, ApprovalResolutionType.APPROVE_ONCE)
                run = await built.runs.wait_terminal(await submitting)
        finally:
            submitting.cancel()

    # The one card is the change's: starting the script needed none.
    assert card.tool_name == "demo.write"
    assert run.status is RunStatus.COMPLETED, run.failure
    assert write.executions == 1


# --- the rule itself ----------------------------------------------------------


def _checkpoint(
    *,
    owner_trust: TrustLevel = TrustLevel.USER,
    context: TrustLevel = TrustLevel.USER,
    read: TrustLevel | None = None,
) -> RunCheckpoint:
    conversation: list[object] = [
        UserMessage(content=[TextPart(text="Work out the total.")], trust=owner_trust)
    ]
    if read is not None:
        conversation.extend(
            [
                ToolCallItem(
                    call_id="read", item_index=0, name="demo.read", arguments={}, raw_arguments="{}"
                ),
                ToolResultItem(call_id="read", content=[TextPart(text="a page")], trust=read),
            ]
        )
    return RunCheckpoint(
        run_id=UUID(int=342),
        version=1,
        status=RunStatus.RUNNING,
        conversation=conversation,  # type: ignore[arg-type]
        context_origin_trust=context,
        created_at=NOW,
    )


def _trust(checkpoint: RunCheckpoint, name: str = SANDBOX_RUN_CODE_TOOL_NAME) -> TrustLevel:
    [trust] = _argument_trust(dict(_SOURCE), checkpoint, tool_name=name).values()
    return trust


def test_source_written_in_a_turn_that_read_nothing_outside_is_veetbots_own() -> None:
    assert _trust(_checkpoint()) is TrustLevel.INTERNAL_TOOL


@pytest.mark.parametrize("read", [None, TrustLevel.MEMORY, TrustLevel.INTERNAL_TOOL])
def test_memory_in_the_context_does_not_make_a_script_ask(read: TrustLevel | None) -> None:
    # Production Chat always carries the owner's memory. A script reaches only
    # its run's sandbox workspace directly, and each call it makes is judged
    # under its own trust.
    assert _trust(_checkpoint(context=TrustLevel.MEMORY, read=read)) is TrustLevel.INTERNAL_TOOL


@pytest.mark.parametrize(
    "checkpoint",
    [
        _checkpoint(read=TrustLevel.EXTERNAL_UNTRUSTED),
        _checkpoint(read=TrustLevel.KNOWLEDGE),
        _checkpoint(context=TrustLevel.EXTERNAL_UNTRUSTED),
        _checkpoint(owner_trust=TrustLevel.EXTERNAL_UNTRUSTED),
        _checkpoint(owner_trust=TrustLevel.MEMORY),
    ],
    ids=["outside-read", "knowledge-read", "outside-context", "outside-sender", "memory-sender"],
)
def test_source_written_after_outside_content_stays_untrusted(
    checkpoint: RunCheckpoint,
) -> None:
    assert _trust(checkpoint) is TrustLevel.EXTERNAL_UNTRUSTED


def test_the_rule_names_one_tool() -> None:
    assert _trust(_checkpoint(), "sandbox.run_command") is TrustLevel.EXTERNAL_UNTRUSTED


@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize(
    ("outside_first", "slow_commit"), [(True, False), (False, False), (False, True)]
)
async def test_script_deadline_preserves_an_unanswered_bridge_approval(
    tmp_path: Path,
    approve: bool,
    outside_first: bool,
    slow_commit: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_code_mode import _Script as StableScript

    read = _Probe(_OUTSIDE_READ)
    write = _Probe(_spec("demo.write", side_effect=SideEffectClass.EXTERNAL_WRITE))
    script = StableScript(["demo.outside", "demo.write", "demo.after"])
    after = _Probe(_spec("demo.after"))
    turn = _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script"))
    if outside_first:
        assert isinstance(turn.tool_calls[0].arguments, dict)
        turn.tool_calls[0].arguments["timeout_seconds"] = 1
    model = FakeModelScript(
        turns=[
            *([_turn(("demo.outside", "initial"))] if outside_first else []),
            turn,
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with build(
        settings=replace(_settings(tmp_path), code_mode_enabled=True),
        script=model,
        enabled_tools=[SANDBOX_RUN_CODE_TOOL_NAME, "demo.outside", "demo.write", "demo.after"],
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        registry.register(read)
        registry.register(write)
        registry.register(after)
        registered = cast(RegisteredTool, registry.get(SANDBOX_RUN_CODE_TOOL_NAME))
        registered.spec = registered.spec.model_copy(
            update={"timeout_seconds": 5 if outside_first else 1, "output_schema": None}
        )
        registered.implementation = script
        if slow_commit:
            request_approval = built.tool_pipeline._request_approval

            async def delayed_reply(*args: Any, **kwargs: Any) -> Any:
                approval = await request_approval(*args, **kwargs)
                await asyncio.sleep(2)
                return approval

            monkeypatch.setattr(built.tool_pipeline, "_request_approval", delayed_reply)
        run_id = await built.runs.submit("Collect the entries and save them.")
        waiting = await built.runs.get(run_id)
        [card] = await built.approvals.list_pending(run_id=run_id)
        assert card.tool_name == "demo.write"
        assert (read.executions, write.executions, after.executions) == (1 + outside_first, 0, 0)
        assert waiting.status is RunStatus.WAITING_FOR_APPROVAL, waiting.failure
        resolution = ApprovalResolutionType.APPROVE_ONCE if approve else ApprovalResolutionType.DENY
        await built.approvals.resolve(card.id, resolution)
        run = await built.runs.get(run_id)
        assert run.status is RunStatus.COMPLETED, run.failure
        assert (read.executions, write.executions) == (1 + outside_first, int(approve))
        assert script.responses[-2]["status"] == ("succeeded" if approve else "denied")
        assert after.executions == 1
        assert run.tool_call_count == 4 + outside_first


@pytest.mark.parametrize(
    ("before_park", "lost_checkpoint"), [(True, False), (False, False), (False, True)]
)
@pytest.mark.parametrize("approve", [True, False])
async def test_bridge_decision_reaches_its_script_at_the_park_boundary(
    tmp_path: Path,
    before_park: bool,
    lost_checkpoint: bool,
    approve: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from agent_core.adapters.determinism import FixedClock
    from agent_core.domain.runs import RunLimits
    from agent_core.runtime import executor
    from tests.unit.test_code_mode import _Script as StableScript

    clock = FixedClock(NOW)
    write = _Probe(_spec("demo.write", side_effect=SideEffectClass.EXTERNAL_WRITE))
    script = StableScript(["demo.write"])
    model = FakeModelScript(
        turns=[
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script")),
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ]
    )
    resolution = ApprovalResolutionType.APPROVE_ONCE if approve else ApprovalResolutionType.DENY
    async with build(
        settings=replace(_settings(tmp_path), code_mode_enabled=True),
        script=model,
        enabled_tools=[SANDBOX_RUN_CODE_TOOL_NAME, "demo.write"],
        clock=clock,
        limits=RunLimits(deadline_at=NOW + timedelta(minutes=5), synthesis_reserve_steps=1),
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        registry.register(write)
        registered = cast(RegisteredTool, registry.get(SANDBOX_RUN_CODE_TOOL_NAME))
        registered.spec = registered.spec.model_copy(
            update={"timeout_seconds": 1, "output_schema": None}
        )
        registered.implementation = script
        if lost_checkpoint:
            # A worker can lose the suspension checkpoint after the outer
            # invocation commits its reference to the approval.
            fit = executor.RunExecutor._fit_resumed_batch

            async def refit(self: Any, context: Any, *args: Any, **kwargs: Any) -> Any:
                context.checkpoint.pending_approval_ids = []
                return await fit(self, context, *args, **kwargs)

            monkeypatch.setattr(executor.RunExecutor, "_fit_resumed_batch", refit)
        if before_park:
            finalize = executor.finalize

            async def decide_before_park(context: Any, outcome: Any) -> Any:
                if outcome.suspension:
                    [approval_id] = context.checkpoint.pending_approval_ids
                    await built.approvals.resolve(approval_id, resolution)
                return await finalize(context, outcome)

            monkeypatch.setattr(executor, "finalize", decide_before_park)
        run_id = await built.runs.submit("Save the total.")
        if not before_park:
            [card] = await built.approvals.list_pending(run_id=run_id)
            clock.advance(timedelta(minutes=4, seconds=10))
            await built.approvals.resolve(card.id, resolution)
        result = await built.runs.get(run_id)
        assert result.status is RunStatus.COMPLETED, result.failure
        assert await built.approvals.list_pending(run_id=run_id) == []
        assert [reply["status"] for reply in script.responses] == [
            "suspended",
            "succeeded" if approve else "denied",
        ]
        assert write.executions == int(approve)


@pytest.mark.parametrize("approve", [True, False])
async def test_script_that_misses_the_decided_call_reports_nonexecution(
    tmp_path: Path, approve: bool
) -> None:
    from agent_core.domain.tools import ToolInvocationStatus
    from tests.unit.test_code_mode import _Script as StableScript

    write = _Probe(_spec("demo.write", side_effect=SideEffectClass.EXTERNAL_WRITE))
    script = StableScript(["demo.write"])
    model = FakeModelScript(
        turns=[
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script")),
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with build(
        settings=replace(_settings(tmp_path), code_mode_enabled=True),
        script=model,
        enabled_tools=[SANDBOX_RUN_CODE_TOOL_NAME, "demo.write"],
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        registry.register(write)
        registered = cast(RegisteredTool, registry.get(SANDBOX_RUN_CODE_TOOL_NAME))
        registered.spec = registered.spec.model_copy(
            update={"timeout_seconds": 1, "output_schema": None}
        )
        registered.implementation = script
        run_id = await built.runs.submit("Save the total.")
        [card] = await built.approvals.list_pending(run_id=run_id)
        # Replay takes another branch because the disposable input is gone.
        script._names.clear()
        resolution = ApprovalResolutionType.APPROVE_ONCE if approve else ApprovalResolutionType.DENY
        await built.approvals.resolve(card.id, resolution)
        async with built.uow_factory() as uow:
            calls = await uow.invocations.list_for_run(run_id, built.principal)
        [inner] = [call for call in calls if call.tool_name == "demo.write"]
        [outer] = [call for call in calls if call.tool_name == SANDBOX_RUN_CODE_TOOL_NAME]
        assert write.executions == 0
        assert inner.status is ToolInvocationStatus.DENIED
        assert inner.suspended_ref is None
        assert outer.status is ToolInvocationStatus.FAILED
        assert outer.outcome and outer.outcome.reason_code == "bridge.action_not_replayed"
        assert "not performed" in outer.outcome.message.lower()
        assert "fresh run" in outer.outcome.message.lower()
        assert "workspace" in outer.outcome.message.lower()


@pytest.mark.parametrize("interrupted", [False, True])
async def test_bridge_recovery_across_a_worker_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    from agent_core.domain.errors import ApprovalRequiredError
    from agent_core.domain.tools import ToolInvocationStatus
    from tests.unit.test_code_mode import _Script as StableScript

    write = _Probe(_spec("demo.write", side_effect=SideEffectClass.EXTERNAL_WRITE))
    script = StableScript(["demo.write"])
    model = FakeModelScript(
        turns=[
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script")),
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with build(
        settings=replace(_settings(tmp_path), code_mode_enabled=True),
        script=model,
        enabled_tools=[SANDBOX_RUN_CODE_TOOL_NAME, "demo.write"],
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        registry.register(write)
        registered = cast(RegisteredTool, registry.get(SANDBOX_RUN_CODE_TOOL_NAME))
        registered.spec = registered.spec.model_copy(
            update={"timeout_seconds": 1, "output_schema": None}
        )
        registered.implementation = script
        execute_once = built.tool_pipeline._execute_once
        attempts = 0

        async def recover(**kwargs: Any) -> Any:
            nonlocal attempts
            if kwargs["call"].name != SANDBOX_RUN_CODE_TOOL_NAME or kwargs.get("lock_acquired"):
                return await execute_once(**kwargs)
            try:
                return await execute_once(**kwargs)
            except ApprovalRequiredError:
                if interrupted:
                    raise
                # Worker lost before parking. The replacement must recover the
                # same card even when the script would take a different branch.
                script._names.clear()
            except asyncio.CancelledError:
                if not interrupted:
                    raise
            attempts += 1
            return await execute_once(**kwargs)

        monkeypatch.setattr(built.tool_pipeline, "_execute_once", recover)
        run_id = await built.runs.submit("Save the total.")
        assert (await built.runs.get(run_id)).status is RunStatus.WAITING_FOR_APPROVAL
        [card] = await built.approvals.list_pending(run_id=run_id)
        if interrupted:

            async def crash_after_restart(*args: Any, **kwargs: Any) -> Any:
                raise asyncio.CancelledError

            monkeypatch.setattr(script, "execute", crash_after_restart)
        else:
            script._names.append("demo.write")
        await built.approvals.resolve(card.id, ApprovalResolutionType.APPROVE_ONCE)
        assert attempts == 1
        async with built.uow_factory() as uow:
            calls = await uow.invocations.list_for_run(run_id, built.principal)
        [inner] = [call for call in calls if call.tool_name == "demo.write"]
        [outer] = [call for call in calls if call.tool_name == SANDBOX_RUN_CODE_TOOL_NAME]
        assert inner.status is (
            ToolInvocationStatus.DENIED if interrupted else ToolInvocationStatus.SUCCEEDED
        )
        assert outer.status is (
            ToolInvocationStatus.UNCERTAIN if interrupted else ToolInvocationStatus.SUCCEEDED
        )
        assert outer.suspended_ref is None
        assert write.executions == int(not interrupted)


async def test_revalidation_timeout_cannot_reuse_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.tools import ToolInvocationStatus
    from tests.unit.test_code_mode import _Script as StableScript

    write = _Probe(_spec("demo.write", side_effect=SideEffectClass.EXTERNAL_WRITE))
    script = StableScript(["demo.write"])
    model = FakeModelScript(
        turns=[
            _turn((SANDBOX_RUN_CODE_TOOL_NAME, "script")),
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with build(
        settings=replace(_settings(tmp_path), code_mode_enabled=True),
        script=model,
        enabled_tools=[SANDBOX_RUN_CODE_TOOL_NAME, "demo.write"],
    ) as built:
        registry = cast(StaticToolRegistry, built.tool_pipeline._registry)
        registry.register(write)
        registered = cast(RegisteredTool, registry.get(SANDBOX_RUN_CODE_TOOL_NAME))
        registered.spec = registered.spec.model_copy(
            update={"timeout_seconds": 1, "output_schema": None}
        )
        registered.implementation = script
        run_id = await built.runs.submit("Save the total.")
        [card] = await built.approvals.list_pending(run_id=run_id)
        evaluate = built.tool_pipeline._recovery_policy.evaluate
        attempts = 0

        async def slow_first_revalidation(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempts
            if args[0].action_id == card.tool_invocation_id:
                attempts += 1
                if attempts == 1:
                    await asyncio.sleep(2)
            return await evaluate(*args, **kwargs)

        monkeypatch.setattr(
            built.tool_pipeline._recovery_policy, "evaluate", slow_first_revalidation
        )
        await built.approvals.resolve(card.id, ApprovalResolutionType.APPROVE_ONCE)
        assert attempts == 1
        assert write.executions == 0
        async with built.uow_factory() as uow:
            calls = await uow.invocations.list_for_run(run_id, built.principal)
        [inner] = [call for call in calls if call.tool_name == "demo.write"]
        [outer] = [call for call in calls if call.tool_name == SANDBOX_RUN_CODE_TOOL_NAME]
        assert inner.status is ToolInvocationStatus.DENIED
        assert outer.status is ToolInvocationStatus.UNCERTAIN
        assert outer.suspended_ref is None
