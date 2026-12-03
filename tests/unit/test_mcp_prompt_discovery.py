"""Discovery must not render parameterized prompts without their required inputs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, Prompt, PromptArgument

from agent_core.adapters.mcp.sdk import SDKMCPClient
from agent_core.domain.mcp import MCPServerConfig, MCPTransport
from tests.unit.test_mcp_sdk_lifecycle import stdio_client


@pytest.mark.parametrize("required", [True, False, None])
async def test_discovery_only_renders_prompts_that_accept_empty_arguments(
    monkeypatch: pytest.MonkeyPatch, required: bool | None
) -> None:
    """Required company inputs never become empty remote requests, even on rediscovery."""
    prompt = Prompt(
        name="meeting_prep_memo",
        arguments=[PromptArgument(name="company", required=required)],
    )
    remote = SimpleNamespace(
        server_capabilities=SimpleNamespace(prompts=object(), resources=None),
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[])),
        list_prompts=AsyncMock(
            return_value=SimpleNamespace(prompts=[prompt, Prompt(name="general_guidance")])
        ),
        get_prompt=AsyncMock(
            return_value=SimpleNamespace(
                messages=[SimpleNamespace(content=SimpleNamespace(text="Guidance"))]
            )
        ),
    )
    client = stdio_client()
    monkeypatch.setattr(client, "_connected", lambda: remote)
    for _ in range(2):
        remote.get_prompt.reset_mock()
        discovery = await client.discover()
        expected = ["general_guidance"] if required else ["meeting_prep_memo", "general_guidance"]
        assert [call.args[0] for call in remote.get_prompt.await_args_list] == expected
        assert [item.name for item in discovery.prompts] == expected
        assert all(call.args[1] == {} for call in remote.get_prompt.await_args_list)


async def test_live_http_server_can_decline_one_optional_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server's own JSON-RPC error can share the SDK disconnect code on a live connection."""
    client = SDKMCPClient(
        MCPServerConfig(
            tenant_id="local",
            server_id="fixture",
            transport=MCPTransport.HTTP,
            endpoint="https://fixture.invalid/mcp",
        ),
        None,
        {},
    )
    client._shutdown = asyncio.get_running_loop().create_future()
    remote = SimpleNamespace(
        server_capabilities=SimpleNamespace(prompts=object(), resources=None),
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[])),
        list_prompts=AsyncMock(
            return_value=SimpleNamespace(
                prompts=[Prompt(name="unavailable"), Prompt(name="guidance")]
            )
        ),
        get_prompt=AsyncMock(
            side_effect=[
                MCPError(CONNECTION_CLOSED, "server-specific error"),
                SimpleNamespace(
                    messages=[SimpleNamespace(content=SimpleNamespace(text="Guidance"))]
                ),
            ]
        ),
    )
    monkeypatch.setattr(client, "_connected", lambda: remote)
    discovery = await client.discover()
    assert [prompt.name for prompt in discovery.prompts] == ["guidance"]
