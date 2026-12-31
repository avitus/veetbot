"""Generated files survive the model's context window and the producing run."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from agent_core.adapters.artifacts.filesystem import artifact_storage_key
from agent_core.bootstrap import build
from agent_core.domain.agents import DEFERRED_TOOLS_METADATA_KEY, AgentSpec
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.artifacts import ARTIFACT_INSTRUCTIONS, ARTIFACT_REUSE_TOOLS, ArtifactOrigin
from agent_core.domain.errors import ToolValidationError
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.policies import TrustLevel
from agent_core.domain.runs import RunStatus
from agent_core.domain.tool_output import content_bytes
from agent_core.domain.tools import ToolExecutionContext
from agent_core.tools.artifact_reuse import GeneratedArtifactTool
from agent_core.tools.validation import validate_and_normalize
from tests.contract.support import RUN_ID, TENANT, principal, tool_context
from tests.unit.test_artifact_read_capture import _Stack
from tests.unit.test_reply_attachments import _export, _files, _payload, _settings


def _call(name: str) -> ScriptedTurn:
    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="tool.call", arguments={"name": name, "arguments": {}}, call_id=name
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )


async def test_retrieve_second_same_name_export_and_reattach_original(tmp_path: Path) -> None:
    done = ScriptedTurn(text="Attached.", stop_reason=StopReason.END_TURN)
    read, attach = _call("artifact.read"), _call("artifact.attach")
    script = FakeModelScript(
        turns=[
            _export("v0.1", call_id="old", filename="world.md"),
            done,
            _export("v0.2 🌎" + "x" * 11000, call_id="new", filename="world.md"),
            done,
            _call("artifact.list"),
            read,
            attach,
            done,
        ]
    )
    async with build(settings=_settings(tmp_path), script=script) as app:
        first = await app.runs.wait_terminal(await app.runs.submit("Write v0.1."))
        second = await app.runs.wait_terminal(await app.runs.submit("Expand it.", first.session_id))
        assert first.status is second.status is RunStatus.COMPLETED, (first.failure, second.failure)
        async with app.uow_factory() as uow:
            [old] = await uow.artifacts.list_for_run(first.id, app.principal)
            [new] = await uow.artifacts.list_for_run(second.id, app.principal)
        for turn in (read, attach):
            turn.tool_calls[0].arguments = {
                "name": turn.tool_calls[0].call_id,
                "arguments": {"artifact_id": str(new.id)},
            }
        last = await app.runs.wait_terminal(
            await app.runs.submit("Find and resend v0.2.", first.session_id)
        )
        events = await app.runs.events(last.id)
        assert last.status is RunStatus.COMPLETED, last.failure
        results = {
            e.payload["name"]: json.loads(e.payload["result_item"]["content"][0]["text"])
            for e in events
            if e.event_type == "tool.call.completed"
        }
        assert "artifact.list" in results
        assert [a["artifact_id"] for a in results["artifact.list"]["artifacts"]] == [
            str(new.id),
            str(old.id),
        ]
        assert results["artifact.read"]["text"].startswith("v0.2 🌎")
        assert results["artifact.read"]["next_offset"] > 0
        assert results["artifact.attach"]["artifact_id"] == str(new.id)
        reply = _payload(events, "assistant.message.completed")["message"]
        assert _payload(events, "run.completed")["final_message"] == reply
        assert [f["artifact_id"] for f in _files(reply)] == [str(new.id)]
        async with app.uow_factory() as uow:
            assert not await uow.artifacts.list_for_run(last.id, app.principal)
            [selection] = await uow.invocations.list_for_run(
                last.id, app.principal, tool_name="artifact.attach"
            )
            assert selection.tool_name == "artifact.attach"


async def test_reuse_stages_exact_bytes_in_workspace(tmp_path: Path) -> None:
    done = ScriptedTurn(text="Done.")
    reuse = _call("artifact.reuse")
    export = ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="artifact.export",
                call_id="copy",
                arguments={
                    "path": "saved.md",
                    "filename": "copy.md",
                    "media_type": "text/markdown",
                },
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )
    script = FakeModelScript(
        turns=[_export("original 🌎" * 300, call_id="one"), done, reuse, export, done]
    )
    async with build(settings=_settings(tmp_path), script=script) as app:
        first = await app.runs.wait_terminal(await app.runs.submit("Write a file."))
        assert first.status is RunStatus.COMPLETED, first.failure
        async with app.uow_factory() as uow:
            [source] = await uow.artifacts.list_for_run(first.id, app.principal)
        reuse.tool_calls[0].arguments = {
            "name": "artifact.reuse",
            "arguments": {
                "artifact_id": str(source.id),
                "path": "saved.md",
            },
        }
        second = await app.runs.submit("Make an exact copy as copy.md.", first.session_id)

        for card in await app.approvals.list_pending(run_id=second):
            assert card.tool_name == "artifact.reuse"
            await app.approvals.resolve(card.id, ApprovalResolutionType.APPROVE_ONCE)
        last = await app.runs.wait_terminal(second)
        assert last.status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            [copy] = await uow.artifacts.list_for_run(last.id, app.principal)
        assert copy.sha256 == source.sha256
        assert copy.name == "copy.md"


def _pre_upgrade(deployed: AgentSpec) -> AgentSpec:
    legacy = deployed.model_copy(deep=True)
    legacy.version = "old"
    legacy.enabled_tools = [n for n in legacy.enabled_tools if n not in ARTIFACT_REUSE_TOOLS]
    legacy.metadata[DEFERRED_TOOLS_METADATA_KEY] = [
        n for n in legacy.metadata[DEFERRED_TOOLS_METADATA_KEY] if n not in ARTIFACT_REUSE_TOOLS
    ]
    legacy.instructions = legacy.instructions.replace(ARTIFACT_INSTRUCTIONS, "")
    return legacy


async def test_owner_reply_to_a_pre_upgrade_chat_retains_access_to_its_files(
    tmp_path: Path,
) -> None:
    from agent_core.domain.views import TextContentBlock

    done = ScriptedTurn(text="Done.")
    script = FakeModelScript(
        turns=[_export("saved", call_id="original"), done, _call("artifact.list"), done]
    )
    async with build(settings=_settings(tmp_path), script=script) as app:
        deployed = app.sessions._default_agent
        legacy = _pre_upgrade(deployed)
        async with app.uow_factory() as uow:
            await uow.agents.put(legacy)
        app.sessions._default_agent = legacy
        first = await app.runs.wait_terminal(await app.runs.submit("Write the original."))
        app.sessions._default_agent = deployed
        old_plan = await app.executor._context_planner.current(first.session_id)
        assert old_plan and "artifact.list" not in old_plan.deferred_tool_names
        submitted = await app.services.runs.submit(
            app.principal,
            first.session_id,
            [TextContentBlock(text="Which files are here?")],
            None,
            None,
        )
        last = await app.runs.wait_terminal(submitted.run_id)
        events = await app.runs.events(last.id)
        assert last.status is RunStatus.COMPLETED
        [listing] = [
            e.payload
            for e in events
            if e.event_type == "tool.call.completed" and e.payload["name"] == "artifact.list"
        ]
        assert "Jev-Market-Update.txt" in listing["result_item"]["content"][0]["text"]
        plan = await app.executor._context_planner.current(first.session_id)
        assert plan and plan.epoch == old_plan.epoch + 1
        assert set(plan.deferred_tool_names) - set(old_plan.deferred_tool_names) == set(
            ARTIFACT_REUSE_TOOLS
        )


async def test_read_pages_preserve_unicode_and_reattach_requires_intact_bytes(
    tmp_path: Path,
) -> None:
    stack = await _Stack(tmp_path).start()
    text = "🌎" * 8193 + "\r\n"
    original = await stack.capture(raw=text.encode(), origin=ArtifactOrigin.MODEL_OUTPUT, mark=None)
    async with stack.factory() as uow:
        await uow.artifacts.retain_for_reply([original], principal(), run_id=RUN_ID)
    read = GeneratedArtifactTool("artifact.read", stack.factory, stack.store)
    attach = GeneratedArtifactTool("artifact.attach", stack.factory, stack.store)
    ctx = _context()
    args = {"artifact_id": f"artifact:{original}"}
    first = await read.execute(args, ctx)
    assert (
        first.structured is not None
        and len(content_bytes(first.content)) <= read.spec.maximum_output_bytes
    )
    second = await read.execute({**args, "offset": first.structured["next_offset"]}, ctx)
    assert second.structured is not None
    assert first.structured["text"] + second.structured["text"] == text
    assert second.structured["next_offset"] is None
    assert not (await read.execute({**args, "offset": len(text) + 1}, ctx)).ok
    assert (await attach.execute(args, ctx)).ok
    target = tmp_path / artifact_storage_key(TENANT, original)
    target.write_bytes(b"!" * len(text.encode()))
    for tool in (read, attach):
        assert not (await tool.execute(args, ctx)).ok
    target.write_bytes(text.encode())
    assert (await attach.execute(args, ctx)).ok


def _context() -> ToolExecutionContext:
    return replace(
        tool_context(),
        principal=principal().model_copy(
            update={"scopes": {"artifact.read", "artifact.write", "workspace.write"}}
        ),
    )


async def test_list_pages_and_every_access_path_exclude_private_or_deleted_files(
    tmp_path: Path,
) -> None:
    stack = await _Stack(tmp_path).start()
    valid = [
        await stack.capture(
            filename="x" * 1016 + f"doc{i}.txt",
            origin=ArtifactOrigin.SANDBOX_EXPORT,
            mark=None,
            raw=b"saved",
        )
        for i in range(10)
    ]
    other = await stack.capture(
        filename="other", session_id=uuid4(), origin=ArtifactOrigin.MODEL_OUTPUT, raw=b"foreign"
    )
    async with stack.factory() as uow:
        await uow.artifacts.retain_for_reply([*valid, other], principal(), run_id=RUN_ID)
        await uow.artifacts.expire(valid[-1], principal(), stack.clock.now())
    excluded = [
        valid[-1],
        other,
        uuid4(),
        await stack.capture(raw=b"private"),
        await stack.capture(filename="pending", raw=b"pending", origin=ArtifactOrigin.MODEL_OUTPUT),
    ]
    ctx = _context()
    listing = GeneratedArtifactTool("artifact.list", stack.factory, stack.store)
    first = await listing.execute({}, ctx)
    assert first.structured
    assert first.structured["artifacts"][0]["filename"] == "x" * 1016 + "doc8.txt"
    second = await listing.execute({"offset": first.structured["next_offset"]}, ctx)
    assert second.structured and second.structured["next_offset"] is None
    assert [
        UUID(row["artifact_id"])
        for row in first.structured["artifacts"] + second.structured["artifacts"]
    ] == list(reversed(valid[:-1]))
    for name in ARTIFACT_REUSE_TOOLS:
        tool = GeneratedArtifactTool(name, stack.factory, stack.store)
        assert tool.spec.output_trust is TrustLevel.EXTERNAL_UNTRUSTED
        assert not (await tool.execute({}, tool_context())).ok
        with pytest.raises(ToolValidationError):
            validate_and_normalize(
                {"artifact_id": "wrong", "session_id": str(uuid4())}, tool.spec.input_schema
            )
        if name == "artifact.list":
            continue
        for artifact_id in excluded:
            result = await tool.execute({"artifact_id": str(artifact_id), "path": "draft"}, ctx)
            assert result.failure and result.failure.reason_code == "artifact.unavailable"
        for field in ("tenant_id", "principal_id"):
            foreign = replace(ctx, principal=ctx.principal.model_copy(update={field: "elsewhere"}))
            assert not (await tool.execute({"artifact_id": str(valid[0])}, foreign)).ok


@pytest.mark.parametrize("raw", [b"abc\x00xyz", b"\xff\xfd"])
async def test_binary_files_can_be_attached_but_never_read_as_text(
    tmp_path: Path, raw: bytes
) -> None:
    stack = await _Stack(tmp_path).start()
    original = await stack.capture(raw=raw, origin=ArtifactOrigin.MODEL_OUTPUT, mark=None)
    async with stack.factory() as uow:
        await uow.artifacts.retain_for_reply([original], principal(), run_id=RUN_ID)
    args = {"artifact_id": str(original)}
    read = GeneratedArtifactTool("artifact.read", stack.factory, stack.store)
    attach = GeneratedArtifactTool("artifact.attach", stack.factory, stack.store)
    result = await read.execute(args, _context())
    assert result.failure and result.failure.reason_code == "artifact.not_text"
    assert (await attach.execute(args, _context())).ok


async def test_upgrade_preserves_owner_model_and_skills_and_excludes_other_agents(
    tmp_path: Path,
) -> None:
    from agent_core.domain.agents import (
        chat_model_variant,
        chat_skill_variant,
    )
    from agent_core.domain.sessions import SESSION_SCHEDULE_ID_METADATA_KEY

    async with build(settings=_settings(tmp_path), script=FakeModelScript(turns=[])) as app:
        owner = app.principal
        session = await app.sessions.get(await app.sessions.create())
        model = chat_model_variant(app.sessions._default_agent, "different-model")
        old = _pre_upgrade(chat_skill_variant(model, owner, ["custom-skill"]))
        session = session.model_copy(update={"agent_id": old.id, "agent_version": old.version})
        resolve = app.sessions.agent_for_chat_run
        async with app.uow_factory() as uow:
            await uow.agents.put(old)
            upgraded = await resolve(uow, session, owner)
            assert upgraded.id != old.id
            assert upgraded.instructions == old.instructions + ARTIFACT_INSTRUCTIONS
            assert upgraded.model_policy == old.model_policy
            assert upgraded.enabled_skills == old.enabled_skills
            assert upgraded.enabled_tools == [*old.enabled_tools, *ARTIFACT_REUSE_TOOLS]
            assert await resolve(uow, session, owner) == upgraded
            assert await uow.agents.get_version(old.id, old.version) == old
            scheduled = session.model_copy(
                update={"metadata": {SESSION_SCHEDULE_ID_METADATA_KEY: "id"}}
            )
            assert await resolve(uow, scheduled, owner) == old
            assert await resolve(uow, session, owner.model_copy(update={"scopes": set()})) == old
            foreign = owner.model_copy(update={"principal_id": "not-owner"})
            assert await resolve(uow, session, foreign) == old
            custom = old.model_copy(update={"id": uuid4()})
            await uow.agents.put(custom)
            assert (
                await resolve(uow, session.model_copy(update={"agent_id": custom.id}), owner)
                == custom
            )


async def test_attachment_survives_removal_of_its_call_from_the_model_window(
    tmp_path: Path,
) -> None:
    from agent_core.adapters.models.fake import FakeModelProvider
    from agent_core.domain.messages import ToolCallItem
    from agent_core.domain.runs import RunLimits

    attach = _call("artifact.attach")
    attach.text = "Initial progress. " + "a" * 37000
    later = ScriptedTurn(
        text="More progress. " + "b" * 37000,
        tool_calls=[
            ScriptedToolCall(
                name="math.calculate", call_id="later", arguments={"expression": "2+2"}
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )
    done = ScriptedTurn(text="Done.")
    turns = [_export("preserved", call_id="source"), done, attach, later, done]
    async with build(
        settings=_settings(tmp_path),
        script=FakeModelScript(turns=turns),
        limits=RunLimits(max_model_calls=4, synthesis_reserve_model_calls=1),
    ) as app:
        first = await app.runs.wait_terminal(await app.runs.submit("Save a file."))
        async with app.uow_factory() as uow:
            [original] = await uow.artifacts.list_for_run(first.id, app.principal)
        attach.tool_calls[0].arguments = {
            "name": "artifact.attach",
            "arguments": {"artifact_id": str(original.id)},
        }
        last = await app.runs.wait_terminal(
            await app.runs.submit("Resend it and calculate two plus two.", first.session_id)
        )
        assert last.status is RunStatus.COMPLETED, last.failure
        events = await app.runs.events(last.id)
        assert any(e.event_type == "context.compacted" for e in events)
        provider = app.executor._model_provider
        assert isinstance(provider, FakeModelProvider)
        assert [
            item.call_id
            for item in provider.requests[-1].conversation
            if isinstance(item, ToolCallItem)
        ] == ["source", "later"]
        reply = _payload(events, "assistant.message.completed")["message"]
        assert [f["artifact_id"] for f in _files(reply)] == [str(original.id)]
