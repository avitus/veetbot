"""Distinguish an observed HTTP operation failure from an additional teardown error."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from types import TracebackType

import httpx2 as http
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED

from agent_core.adapters.mcp.sdk import SDKMCPClient
from agent_core.domain.errors import MCPTransportError
from agent_core.domain.mcp import MCPServerConfig, MCPTransport


@pytest.mark.parametrize("mixed", [False, True], ids=["read-only", "additional-child-error"])
async def test_http_request_raises_before_release(
    monkeypatch: pytest.MonkeyPatch, mixed: bool
) -> None:
    async def exchange(request: http.Request) -> http.Response:
        if request.method != "POST":
            return http.Response(405 if request.method == "GET" else 200)
        message = json.loads(request.content)
        if message["method"] == "notifications/initialized":
            return http.Response(202)
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if message["method"] == "server/discover":
            reply["error"] = {"code": -32601, "message": "Method not found"}
        elif message["method"] == "initialize":
            reply["result"] = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        else:
            assert message["method"] == "tools/call"
            raise http.ReadError("response interrupted", request=request)
        return http.Response(200, headers={"Mcp-Session-Id": "fixture"}, json=reply)

    http_client = partial(http.AsyncClient, transport=http.MockTransport(exchange), trust_env=False)
    monkeypatch.setattr(http, "AsyncClient", http_client)
    client = SDKMCPClient(
        MCPServerConfig(
            tenant_id="local",
            server_id="fixture",
            transport=MCPTransport.HTTP,
            endpoint="https://fixture.invalid/mcp",
            timeout_seconds=2,
        ),
        None,
        {},
    )
    if mixed:
        close = client._close_owned

        async def mixed_close(
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> None:
            try:
                await close(exc_type, exc, tb)
            except ExceptionGroup as group:
                errors = [group, RuntimeError("separate failure")]
                raise ExceptionGroup("teardown", errors) from None

        monkeypatch.setattr(client, "_close_owned", mixed_close)

    await client.__aenter__()
    try:
        with pytest.raises(MCPTransportError) as request_failure:
            await client.call_tool("fixture", {})
        cause = request_failure.value.__cause__
        assert isinstance(cause, MCPError) and cause.code == CONNECTION_CLOSED
    finally:
        if mixed:
            with pytest.raises(MCPTransportError) as close_failure:
                await client.__aexit__(None, None, None)
            assert close_failure.value.http_read_error_on_unwind
            assert isinstance(close_failure.value.__cause__, asyncio.CancelledError)
        else:
            await client.__aexit__(None, None, None)


async def test_http_discovery_allows_the_configured_response_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows: list[float] = []

    async def exchange(request: http.Request) -> http.Response:
        if request.method != "POST":
            return http.Response(405)
        message = json.loads(request.content)
        method = message["method"]
        if method == "notifications/initialized":
            return http.Response(202)
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "server/discover":
            reply["error"] = {"code": -32601, "message": "Method not found"}
        elif method == "initialize":
            reply["result"] = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        else:
            assert method == "tools/list"
            windows.append(request.extensions["timeout"]["read"])
            reply["result"] = {"tools": []}
        return http.Response(200, json=reply)

    monkeypatch.setattr(
        http,
        "AsyncClient",
        partial(http.AsyncClient, transport=http.MockTransport(exchange), trust_env=False),
    )
    config = MCPServerConfig(
        tenant_id="local",
        server_id="fixture",
        transport=MCPTransport.HTTP,
        endpoint="https://fixture.invalid/mcp",
        timeout_seconds=30,
    )
    async with SDKMCPClient(config, None, {}) as client:
        await client.discover()
    assert windows == [30]
