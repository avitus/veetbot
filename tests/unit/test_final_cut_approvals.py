"""Approval boundaries for footage already selected on the paired Mac."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agent_core.domain.mcp import (
    MCPDiscovery,
    MCPRemoteTool,
    ScriptedMCPResponse,
    ScriptedMCPServer,
)
from agent_core.domain.messages import ScriptedToolCall, ScriptedTurn
from agent_core.domain.policies import IdempotencyClass, SideEffectClass
from agent_core.mcp.configuration import final_cut_config
from agent_core.mcp.mapping import map_discovered_tools
from final_cut import media, observations
from final_cut.editor import Editor, write_json
from final_cut.plan import Clip, Shot
from final_cut.server import create_server
from tests.gates.test_deferred_tools_adr0123 import _production


async def test_chat_inspects_multiple_excerpts_before_asking_to_deliver(tmp_path: Path) -> None:
    discovery = MCPDiscovery(
        tools=tuple(
            MCPRemoteTool(name=t.name, description=t.description or "", input_schema=t.input_schema)
            for t in await create_server(tmp_path / "editor.sock").list_tools()
        )
    )
    grant, clip = "a" * 32, "b" * 32
    requests: list[tuple[str, dict[str, Any]]] = [
        ("inventory", {}),
        (
            "analyze_range",
            {"grant": grant, "task": "video.camera_stability", "clip": clip, "first": 0, "end": 24},
        ),
        ("excerpt", {"grant": grant, "clip": clip, "first": 0, "end": 24}),
        ("excerpt", {"grant": grant, "clip": clip, "first": 24, "end": 48}),
        ("recommend", {"grant": grant, "evidence": ["c" * 32], "seconds": 2}),
        ("deliver", {"grant": grant, "version": "d" * 32}),
    ]
    turns = [
        ScriptedTurn(
            tool_calls=[
                ScriptedToolCall(
                    name="tool.call",
                    arguments={"name": f"mcp.final_cut.{name}", "arguments": args},
                )
            ]
        )
        for name, args in requests
    ]
    worker = ScriptedMCPServer(
        name="final_cut",
        discovery=discovery,
        responses=tuple(ScriptedMCPResponse(name=name) for name, _ in requests[:-1]),
    )
    factory, context = await _production(
        tmp_path,
        turns,
        extra_environment={"AGENT_FINAL_CUT_SOCKET": str(tmp_path / "editor.sock")},
        extra_scripts={"final_cut": worker},
    )
    async with context as app:
        run_id = await app.runs.submit("Review the selected footage and deliver the approved cut.")
        async with asyncio.timeout(30):
            while not (cards := await app.approvals.list_pending(run_id=run_id)):
                await asyncio.sleep(0.02)
        assert [card.tool_name for card in cards] == ["mcp.final_cut.deliver"]
        assert sum(client.call_count for client in factory.created) == 5
        async with app.uow_factory() as uow:
            history = await uow.invocations.list_for_run(run_id, app.principal)
        (analysis,) = [row for row in history if row.tool_name == "mcp.final_cut.analyze_range"]
        assert analysis.effect_sent_at is not None
        assert analysis.idempotency_class is IdempotencyClass.NON_IDEMPOTENT


def test_only_exact_inspection_methods_on_the_paired_adapter_are_reads() -> None:
    socket = "/private/editor.sock"
    paired = final_cut_config("owner", socket)
    other = paired.model_copy(
        update={"server_id": "other", "required_scopes": frozenset({"mcp.other.use"})}
    )
    for config, configured_socket, name, inspection in [
        (paired, socket, "excerpt", True),
        (paired, socket, "analyze_range", True),
        (paired, socket, "review_excerpts", True),
        (paired, socket, "job_status", True),
        (other, socket, "review_excerpts", False),
        (paired, socket, "select_folder", False),
        (paired, socket, "reconcile", False),
        (paired, socket, "rough_cut", False),
        (paired, socket, "revise", False),
        (paired, socket, "future_tool", False),
        (paired, socket, "EXCERPT", False),
        (paired, None, "excerpt", False),
        (paired, "/different/editor.sock", "excerpt", False),
        (
            paired.model_copy(update={"endpoint": "different-stdio-server"}),
            socket,
            "excerpt",
            False,
        ),
        (other, socket, "excerpt", False),
    ]:
        method = MCPRemoteTool(name=name, input_schema={"type": "object", "properties": {}})
        (item,) = map_discovered_tools(
            config, (method,), final_cut_socket=configured_socket
        ).accepted
        assert item.spec.required_scopes == config.required_scopes
        if name == "analyze_range":
            assert item.spec.side_effect is SideEffectClass.NETWORK_READ
            assert item.spec.idempotency is IdempotencyClass.READ_ONLY
            assert item.spec.recovery_idempotency is IdempotencyClass.NON_IDEMPOTENT
            continue
        assert (item.spec.side_effect, item.spec.idempotency) == (
            (SideEffectClass.NETWORK_READ, IdempotencyClass.READ_ONLY)
            if inspection
            else (SideEffectClass.EXTERNAL_WRITE, IdempotencyClass.CONDITIONALLY_IDEMPOTENT)
        )


@pytest.mark.parametrize("share", [False, True])
def test_excerpt_uses_only_the_current_picker_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, share: bool
) -> None:
    editor = Editor(tmp_path / "state", 1234)
    folder = tmp_path / "source"
    folder.mkdir()
    source = folder / "take.mov"
    source.touch()
    grant = editor.select(folder, share_notes=share)["grant"]
    clip = Clip(
        id="a" * 32,
        name=source.name,
        fingerprint=media.fingerprint(source.stat()),
        fps="24",
        frames=96,
        origin=0,
        width=320,
        height=240,
        channels=1,
    )
    write_json(editor.state / grant / "clips.json", {clip.id: clip.model_dump()})
    monkeypatch.setattr(media, "render", lambda *args, **kwargs: None)
    monkeypatch.setattr(media, "sheet", lambda *args: None)
    monkeypatch.setattr(observations, "observations", lambda *args: {"transcript": "Private."})
    shot = Shot(clip=clip.id, first=0, end=24)
    result = editor.excerpt(grant, shot, analyze=True)
    assert result.get("observations") == ({"transcript": "Private."} if share else None)
    assert editor.excerpt(grant, shot, analyze=True) == result
    editor.revoke()
    with pytest.raises(ValueError, match="revoked"):
        editor.excerpt(grant, shot, analyze=True)
    editor.select(folder)
    with pytest.raises(ValueError, match="permission changed"):
        editor.excerpt(grant, shot, analyze=True)


@pytest.mark.parametrize(
    "instruction,has_grant,automatic,next_tool",
    [
        (
            "Select my footage folder on this Mac and make a 60-second highlight reel. "
            "Open with the best moment, keep the natural sound, skip repeated takes, "
            "and show me the rough cut.",
            False,
            True,
            "deliver",
        ),
        ("Choose footage and make a 60-second highlight reel.", False, True, "deliver"),
        ("Can you create a highlight reel of our Japan trip?", True, True, "highlight_reel"),
        ("Make a 60-second Japan vacation highlight reel. Don't share it.", True, True, "deliver"),
        ("Make a No Preview highlight reel.", True, False, "deliver"),
        ("Make a Japan highlight reel.", True, True, "deliver"),
        ("Make a highlight reel of Japan.", False, False, "deliver"),
        ("Make a highlight reel of Japan.", True, True, "deliver"),
        ("Make a highlight reel, but do not preview it.", True, False, "deliver"),
        ("Make a highlight reel, but don't queue it.", True, False, "deliver"),
        ("Make a highlight reel, but do not start until I approve.", True, False, "deliver"),
        ("Make a highlight reel of Japan. Put rendering on hold.", True, False, "deliver"),
        ("Inspect the footage folder.", True, False, "deliver"),
        ("Explain how to make a highlight reel.", True, False, "deliver"),
        ("Make a highlight reel but ask before rendering.", True, False, "deliver"),
        ("Make a highlight reel of Japan, but no preview yet.", True, False, "deliver"),
        ("Make a 2-second highlight reel.", True, False, "deliver"),
    ],
)
async def test_requested_private_reel_dispatches_once_and_delivery_still_asks(
    tmp_path: Path, instruction: str, has_grant: bool, automatic: bool, next_tool: str
) -> None:
    from agent_core.domain.approvals import ApprovalResolutionType
    from tests.gates.test_deferred_tools_adr0123 import _tool_call

    socket = str(tmp_path / "editor.sock")
    methods = await create_server(Path(socket)).list_tools()
    discovery = MCPDiscovery(
        tools=tuple(
            MCPRemoteTool(name=t.name, description=t.description or "", input_schema=t.input_schema)
            for t in methods
        )
    )
    worker = ScriptedMCPServer(
        name="final_cut",
        discovery=discovery,
        responses=(ScriptedMCPResponse(name="highlight_reel"),),
    )
    arguments: dict[str, Any] = {"seconds": 60}
    if has_grant:
        arguments["grant"] = "a" * 32
    factory, context = await _production(
        tmp_path,
        [
            ScriptedTurn(tool_calls=[_tool_call("mcp.final_cut.highlight_reel", arguments)]),
            ScriptedTurn(
                tool_calls=[
                    _tool_call(
                        f"mcp.final_cut.{next_tool}",
                        {"grant": "a" * 32, "version": "b" * 32}
                        if next_tool == "deliver"
                        else {"seconds": 30},
                    )
                ]
            ),
        ],
        extra_environment={"AGENT_FINAL_CUT_SOCKET": socket},
        extra_scripts={"final_cut": worker},
    )
    async with context as app:
        run = await app.runs.submit(instruction)
        async with asyncio.timeout(30):
            while not (cards := await app.approvals.list_pending(run_id=run)):
                await asyncio.sleep(0.02)
            if not automatic:
                assert [card.tool_name for card in cards] == ["mcp.final_cut.highlight_reel"]
                assert sum(client.call_count for client in factory.created) == 0
                await app.approvals.resolve(cards[0].id, ApprovalResolutionType.APPROVE_ONCE)
                while not (cards := await app.approvals.list_pending(run_id=run)):
                    await asyncio.sleep(0.02)
            assert [card.tool_name for card in cards] == [f"mcp.final_cut.{next_tool}"]
            assert sum(client.call_count for client in factory.created) == 1


@pytest.mark.parametrize("reconnect", ["changed", "unavailable", "unrequested", "unchanged"])
async def test_reel_receipt_checks_the_live_catalog_before_consumption(
    tmp_path: Path, reconnect: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.application import owner_request_authorization
    from agent_core.domain.approvals import ApprovalResolutionType
    from tests.gates.test_deferred_tools_adr0123 import _tool_call

    socket = str(tmp_path / "editor.sock")
    methods = await create_server(Path(socket)).list_tools()
    discovery = MCPDiscovery(
        tools=tuple(
            MCPRemoteTool(name=t.name, description=t.description or "", input_schema=t.input_schema)
            for t in methods
        )
    )
    worker = ScriptedMCPServer(
        name="final_cut",
        discovery=discovery,
        responses=(ScriptedMCPResponse(name="highlight_reel"),),
    )
    call = _tool_call("mcp.final_cut.highlight_reel", {"seconds": 60, "grant": "a" * 32})
    factory, context = await _production(
        tmp_path,
        [ScriptedTurn(tool_calls=[call]), ScriptedTurn(text="Done.")],
        extra_environment={"AGENT_FINAL_CUT_SOCKET": socket},
        extra_scripts={"final_cut": worker},
    )
    async with context as app:
        session = await app.sessions.create()
        await app.mcp.release_session_transports(session)
        if reconnect == "changed":
            extra = MCPRemoteTool(name="extra", input_schema={"type": "object", "properties": {}})
            factory._scripts["final_cut"] = worker.model_copy(
                update={"discovery": MCPDiscovery(tools=(*discovery.tools, extra))}
            )
        elif reconnect in {"unavailable", "unrequested"}:
            factory._scripts["final_cut"] = worker.model_copy(
                update={"connect_outcome": "disconnect"}
            )
        reserved_with_lease: list[bool] = []
        reserve = owner_request_authorization.reserve_owner_request_receipt

        async def observe_reservation(*args: Any, **kwargs: Any) -> Any:
            reserved_with_lease.append(app.mcp._sessions[session]["final_cut"].lock.locked())
            return await reserve(*args, **kwargs)

        monkeypatch.setattr(
            owner_request_authorization, "reserve_owner_request_receipt", observe_reservation
        )
        before = len(factory.created)
        instruction = (
            "Inspect my catalog." if reconnect == "unrequested" else "Make a Japan highlight reel."
        )
        run = await app.runs.submit(instruction, session)
        async with asyncio.timeout(30):
            while not any(
                e.event_type in {"approval.requested", "run.completed", "run.failed"}
                for e in await app.runs.events(run)
            ):
                await asyncio.sleep(0.02)
        events = await app.runs.events(run)
        allowed = reconnect == "unchanged"
        assert (
            any(e.event_type == "owner.request.highlight_reel.consumed" for e in events) == allowed
        )
        assert sum(client.call_count for client in factory.created) == int(allowed)
        cards = await app.approvals.list_pending(run_id=run)
        assert bool(cards) != allowed
        assert reserved_with_lease == ([True] if allowed else [])
        if reconnect == "unrequested":
            assert len(factory.created) == before
        if not allowed:
            factory._scripts["final_cut"] = worker
            await app.approvals.resolve(cards[0].id, ApprovalResolutionType.APPROVE_ONCE)
            async with asyncio.timeout(30):
                while not any(e.event_type == "run.completed" for e in await app.runs.events(run)):
                    await asyncio.sleep(0.02)
            assert sum(client.call_count for client in factory.created) == 1
