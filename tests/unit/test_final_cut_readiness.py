"""The reel skill must still work with a crowded tool index and independently updated Macs."""

import json
import socketserver
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult

from agent_core.context.rendering import is_unindexed_deferred
from agent_core.domain.mcp import MCPRemoteTool
from agent_core.mcp.configuration import FINAL_CUT_SKILL_TOOLS, final_cut_config
from agent_core.mcp.mapping import map_discovered_tools
from final_cut.server import create_server

GRANT = "a" * 32
LEGACY_REFUSAL = {"error": "The Mac declined or could not complete this operation."}


@contextmanager
def peer(
    path: Path, respond: Callable[[dict[str, Any]], dict[str, Any] | None]
) -> Iterator[list[str]]:
    calls: list[str] = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            request = json.loads(self.rfile.readline())
            calls.append(request["operation"])
            result = respond(request)
            if result is not None:
                self.wfile.write(json.dumps(result).encode() + b"\n")

    with socketserver.UnixStreamServer(str(path), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield calls
        finally:
            server.shutdown()
            thread.join()


async def test_loaded_editing_skill_can_always_reach_its_picker(tmp_path: Path) -> None:
    config = final_cut_config("owner", str(tmp_path / "editor.sock"))
    server = create_server(tmp_path / "editor.sock")
    advertised = [
        MCPRemoteTool(name=t.name, input_schema=t.input_schema, description=t.description or "")
        for t in await server.list_tools()
    ]
    report = map_discovered_tools(
        config, tuple(advertised), final_cut_socket=str(tmp_path / "editor.sock")
    )
    assert {t.spec.name for t in report.accepted} == set(FINAL_CUT_SKILL_TOOLS)
    assert all(is_unindexed_deferred(t.spec) for t in report.accepted)


@pytest.mark.parametrize("tool", ["inventory", "review_excerpts", "rough_cut"])
async def test_legacy_mac_reports_update_before_agent_prepares_or_submits_work(
    tmp_path: Path, tool: str
) -> None:
    path = tmp_path / "edit.sock"

    def legacy(request: dict[str, Any]) -> dict[str, Any]:
        if request["operation"] == "inventory":
            return {"grant": GRANT, "clips": [], "coverage": {"status": "complete"}}
        return LEGACY_REFUSAL

    args = (
        {}
        if tool == "inventory"
        else {"grant": GRANT, "shots": [{"clip": "b" * 32, "first": 0, "end": 24}]}
    )
    with peer(path, legacy) as calls:
        result = await create_server(path).call_tool(tool, args)
    assert isinstance(result, CallToolResult)
    assert result.structured_content is not None
    assert result.structured_content.get("status") == "worker_update_required"
    assert "review_excerpts" not in calls and "cut" not in calls
    if tool == "inventory":
        assert result.structured_content["grant"] == GRANT


async def test_inventory_recovers_a_lost_read_reply_without_reselecting(tmp_path: Path) -> None:
    path = tmp_path / "edit.sock"
    attempts = 0

    def reply(request: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal attempts
        if request["operation"] == "inventory":
            attempts += 1
            if attempts == 1:
                return None
            return {"grant": GRANT, "clips": [], "editing_protocol": 1}
        return {"editing_protocol": 1}

    with peer(path, reply) as calls:
        result = await create_server(path).call_tool("inventory", {})
    assert isinstance(result, CallToolResult) and not result.is_error
    assert calls.count("inventory") == 2 and "select" not in calls


@pytest.mark.parametrize("disconnect", [False, True])
async def test_unrecovered_inventory_reports_uncertain_folder_choice(
    tmp_path: Path, disconnect: bool
) -> None:
    from agent_core.domain.mcp import MCPCallResult
    from agent_core.mcp.runtime import MCPRuntime
    from agent_core.tools.messages import message_for

    path = tmp_path / "edit.sock"

    def dropped(request: dict[str, Any]) -> None:
        assert request["operation"] == "inventory"
        if disconnect:
            path.unlink()  # First read was dispatched but the retry cannot connect.

    with peer(path, dropped) as calls:
        result = await create_server(path).call_tool("inventory", {})
    assert isinstance(result, CallToolResult) and result.is_error
    assert result.structured_content == {"status": "reply_incomplete", "effect_status": "unknown"}
    assert calls == ["inventory"] * (1 if disconnect else 2)
    config = final_cut_config("owner", str(path))
    remote = MCPRemoteTool(name="inventory", input_schema={"type": "object"})
    spec = map_discovered_tools(config, (remote,), final_cut_socket=str(path)).accepted[0].spec
    failure = MCPRuntime._result(
        MCPCallResult(is_error=True, structured=result.structured_content), spec
    ).failure
    assert failure and failure.reason_code == "final_cut.inventory_unconfirmed"
    assert "existing selection" in message_for(failure.reason_code)


async def test_pre_handshake_queue_keeps_working_without_resubmitting(tmp_path: Path) -> None:
    path = tmp_path / "mac.sock"

    def earlier_queue(request: dict[str, Any]) -> dict[str, Any]:
        if request["operation"] == "capabilities":
            return LEGACY_REFUSAL
        if request["operation"] == "job_status":
            assert request["grant"] == GRANT
            return {"error": "Unknown editing job for this folder."}
        return {"status": "queued", "job": "d" * 32}

    args = {"grant": GRANT, "shots": [{"clip": "b" * 32, "first": 0, "end": 24}]}
    with peer(path, earlier_queue) as calls:
        result = await create_server(path).call_tool("rough_cut", args)
    assert isinstance(result, CallToolResult) and not result.is_error
    assert calls == ["capabilities", "job_status", "cut"]


async def test_job_receipt_remains_readable_after_protocol_change(tmp_path: Path) -> None:
    path = tmp_path / "mac.sock"
    job = "d" * 32
    receipt = {"status": "complete", "job": job}
    with peer(
        path, lambda r: receipt if r["operation"] == "job_status" else {"editing_protocol": 99}
    ) as calls:
        result = await create_server(path).call_tool("job_status", {"grant": GRANT, "job": job})
    assert isinstance(result, CallToolResult) and result.structured_content == receipt
    assert calls == ["job_status"]


def test_slow_reply_cannot_extend_absolute_deadline(tmp_path: Path) -> None:
    from final_cut.connection import EditorConnectionError, exchange
    from final_cut.protocol import Capabilities

    class SlowReply(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.rfile.readline()
            try:
                for value in b'{"editing_protocol":1}\n':
                    self.wfile.write(bytes([value]))
                    time.sleep(0.02)
            except OSError:
                pass  # The client closed the socket at its deadline.

    path = tmp_path / "mac.sock"
    with socketserver.UnixStreamServer(str(path), SlowReply) as server:
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            with pytest.raises(EditorConnectionError) as failure:
                exchange(path, Capabilities(operation="capabilities"), time.monotonic() + 0.15)
            assert failure.value.status == "reply_incomplete"
        finally:
            thread.join()


async def test_lost_render_receipt_is_never_replayed(tmp_path: Path) -> None:
    path = tmp_path / "mac.sock"
    with peer(
        path, lambda r: {"editing_protocol": 1} if r["operation"] == "capabilities" else None
    ) as calls:
        args = {"grant": GRANT, "shots": [{"clip": "b" * 32, "first": 0, "end": 24}]}
        result = await create_server(path).call_tool("rough_cut", args)
    assert isinstance(result, CallToolResult) and result.is_error
    assert result.structured_content == {"effect_status": "unknown", "status": "reply_incomplete"}
    assert calls == ["capabilities", "cut"]


@pytest.mark.parametrize("size", [150000, 1100000])
async def test_large_inventory_and_explicit_response_limit(tmp_path: Path, size: int) -> None:
    from uuid import UUID

    from agent_core.adapters.artifacts.filesystem import artifact_storage_key
    from agent_core.domain.captures import capture_text
    from agent_core.domain.mcp import MCPCallResult
    from agent_core.mcp.runtime import MCPRuntime
    from tests.contract.support import principal, run
    from tests.contract.test_context_planner_contract import _OwnerTool
    from tests.unit.test_capture_admission_adr0261 import _pipeline

    path = tmp_path / "mac.sock"
    payload = {"editing_protocol": 1, "grant": GRANT, "clips": ["c" * size]}
    with peer(path, lambda _: payload) as calls:
        result = await create_server(path).call_tool("inventory", {})
    assert isinstance(result, CallToolResult)
    config = final_cut_config(principal().tenant_id, str(path))
    remote = MCPRemoteTool(name="inventory", input_schema={"type": "object"})
    spec = map_discovered_tools(config, (remote,), final_cut_socket=str(path)).accepted[0].spec
    if size > 1024 * 1024:
        assert result.is_error and result.structured_content == {
            "status": "reply_too_large",
            "effect_status": "unknown",
        }
        failure = MCPRuntime._result(
            MCPCallResult(is_error=True, structured=result.structured_content), spec
        ).failure
        assert failure and failure.reason_code == "final_cut.inventory_reply_too_large"
    else:
        assert result.structured_content == payload
        text = tuple(part.text for part in result.content if part.type == "text")
        output = MCPRuntime._result(MCPCallResult(content=text, structured=payload), spec)
        root = tmp_path / "captures"
        pipeline, _, _ = await _pipeline(root)
        admitted = await pipeline._artifactize_large_output(
            result=output,
            tool=_OwnerTool(spec),
            run=run(),
            principal=principal(),
            capture_reader=True,
        )
        (artifact,) = admitted.artifacts
        assert artifact["media_type"] == "application/json"
        key = artifact_storage_key(principal().tenant_id, UUID(artifact["artifact_id"]))
        captured = (root / key).read_bytes()
        assert json.loads(capture_text(captured)) == payload
    assert calls == ["inventory"]


async def test_picker_receives_a_pin_even_when_the_shared_index_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from copy import deepcopy

    from agent_core.context import planner as planner_module
    from agent_core.context.estimator import ConservativeTokenEstimator
    from agent_core.context.planner import EventContextPlanner
    from agent_core.tools.calculator import CalculatorTool
    from agent_core.tools.registry import StaticToolRegistry
    from agent_core.tools.tool_call import ToolCallTool
    from tests.contract.support import principal, session
    from tests.contract.test_context_planner_contract import _OwnerTool
    from tests.unit.test_capture_reader_roster import _agent
    from tests.unit.test_history_cache_window import CONFIG, _claude, _factory

    path = tmp_path / "editor.sock"
    config = final_cut_config("tenant-a", str(path))
    methods = tuple(
        MCPRemoteTool(name=t.name, input_schema=t.input_schema, description=t.description or "")
        for t in await create_server(path).list_tools()
    )
    specs = map_discovered_tools(config, methods, final_cut_socket=str(path)).accepted
    registry = StaticToolRegistry()
    registry.register(ToolCallTool())
    registry.register(CalculatorTool())
    owner = principal().model_copy(update={"scopes": {"mcp.final_cut.use"}})
    for method in specs:
        registry.register_dynamic(_OwnerTool(method.spec), tenant_id=owner.tenant_id)
    clock, factory = await _factory()
    limits = deepcopy(CONFIG)
    limits["classes"]["tool_definitions"]["max_items"] = 1
    limits["classes"]["deferred_tool_index"]["max_items"] = 1

    def planner() -> EventContextPlanner:
        return EventContextPlanner(
            factory,
            registry,
            ConservativeTokenEstimator(),
            clock,
            owner,
            limits,
            policy_version="contract-policy@1",
        )

    args = (
        session(),
        _agent(["tool.call", "math.calculate"], ["math.calculate"]),
        owner,
        _claude(),
    )
    names = {method.spec.name for method in specs}
    assert names == set(FINAL_CUT_SKILL_TOOLS)
    with monkeypatch.context() as previous:
        previous.setattr(planner_module, "BUILDER_VERSION", "context-builder@16")
        previous.setattr(planner_module, "is_unindexed_deferred", lambda spec: False)
        stored = await planner().plan(*args)
    assert names.issubset(stored.skipped_tool_names)
    assert "math.calculate" in stored.deferred_tool_names
    plan = await planner().plan(*args)
    assert plan.epoch == stored.epoch + 1
    assert names.issubset(plan.deferred_tool_names)
    assert names.isdisjoint(plan.skipped_tool_names)


def test_agent_distinguishes_version_mismatch_from_approval_or_unknown_effect() -> None:
    from agent_core.domain.mcp import MCPCallResult
    from agent_core.mcp.runtime import MCPRuntime
    from agent_core.tools.messages import message_for

    config = final_cut_config("owner", "/private/edit.sock")
    tool = MCPRemoteTool(name="rough_cut", input_schema={"type": "object", "properties": {}})
    spec = (
        map_discovered_tools(config, (tool,), final_cut_socket="/private/edit.sock")
        .accepted[0]
        .spec
    )
    refused = MCPCallResult(
        is_error=True,
        content=("untrusted details",),
        structured={"effect_status": "not_applied", "status": "worker_update_required"},
    )
    failure = MCPRuntime._result(refused, spec).failure
    assert failure and failure.reason_code == "final_cut.worker_update_required"
    assert "Update and restart the Mac editing worker" in message_for(failure.reason_code)
    uncertain = refused.model_copy(
        update={"structured": {"effect_status": "unknown", "status": "worker_update_required"}}
    )
    failure = MCPRuntime._result(uncertain, spec).failure
    assert failure and failure.reason_code == "tool.outcome_unknown"


async def test_loading_skill_names_missing_tools_in_partial_connector(tmp_path: Path) -> None:
    import asyncio

    from agent_core.domain.mcp import MCPDiscovery, MCPRemotePrompt, ScriptedMCPServer
    from agent_core.domain.messages import ScriptedToolCall, ScriptedTurn
    from tests.gates.test_deferred_tools_adr0123 import _production

    server = ScriptedMCPServer(
        name="final_cut",
        discovery=MCPDiscovery(
            prompts=(MCPRemotePrompt(name="editing", body="Edit local footage."),),
            tools=(
                MCPRemoteTool(name="inventory", input_schema={"type": "object", "properties": {}}),
            ),
        ),
    )
    _, ctx = await _production(
        tmp_path,
        [
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(name="skill.load", arguments={"name": "mcp-final-cut-editing"})
                ]
            ),
            ScriptedTurn(text="Checked the editing skill."),
        ],
        extra_environment={"AGENT_FINAL_CUT_SOCKET": str(tmp_path / "mac.sock")},
        extra_scripts={"final_cut": server},
    )
    async with ctx as app:
        sid = await app.sessions.create()
        run = await app.runs.submit("Inspect the editing skill.", sid)
        await asyncio.wait_for(app.runs.wait_terminal(run), 30)
        async with app.uow_factory() as uow:
            events = await uow.events.list_after(sid, 0, app.principal)
    header = next(
        e.payload["result_item"]["content"][0]["text"]
        for e in events
        if e.event_type == "tool.call.completed" and e.payload["name"] == "skill.load"
    )
    assert "mcp.final_cut.select_folder" in header and "mcp.final_cut.inventory" not in header


def test_operator_protocol_check_requires_no_folder_or_media(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "mac.sock"
    with peer(
        path,
        lambda r: {
            "editing_protocol": 1,
            "highlight_reel": True,
            "stability_screening": True,
            "subject_sharpness": True,
        },
    ) as calls:
        check = subprocess.run(
            [sys.executable, "-m", "final_cut.server", "--check-worker", str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    assert calls == ["capabilities"] and "protocol 1 ready" in check.stdout
    with peer(tmp_path / "old.sock", lambda r: {"editing_protocol": 1}) as calls:
        check = subprocess.run(
            [
                sys.executable,
                "-m",
                "final_cut.server",
                "--check-worker",
                str(tmp_path / "old.sock"),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    assert calls == ["capabilities"] and check.returncode != 0 and "worker" in check.stderr


@pytest.mark.parametrize("reply", [None, {"error": "The folder grant was revoked."}])
async def test_unsuccessful_range_reply_after_dispatch_is_unconfirmed(
    tmp_path: Path, reply: dict[str, str] | None
) -> None:
    path = tmp_path / "edit.sock"

    def respond(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["operation"] == "capabilities":
            return {"editing_protocol": 1, "subject_sharpness": True}
        return reply

    with peer(path, respond) as calls:
        result = await create_server(path).call_tool(
            "analyze_range",
            {
                "task": "video.camera_stability",
                "grant": GRANT,
                "clip": "b" * 32,
                "first": 0,
                "end": 12,
            },
        )
    assert calls == ["capabilities", "analyze_range"]
    assert isinstance(result, CallToolResult) and result.is_error and result.structured_content
    assert result.structured_content["effect_status"] == "unknown"
