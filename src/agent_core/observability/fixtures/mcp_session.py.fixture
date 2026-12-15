from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from agent_core.bootstrap import build
from agent_core.domain.tools import ToolFailureKind
from tests.gates.test_tool_m8 import _server, _settings
from tests.unit.test_mcp_discovery_reuse import START, _context, _Factory


async def test_incident_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _Factory()
    async with build(
        settings=_settings(),
        fixed_clock_at=START,
        mcp_servers=(_server("alpha"), _server("beta")),
        mcp_client_factory=factory,
    ) as app:
        first = await app.sessions.create()
        assert set(app.mcp._sessions[first]) == {"alpha", "beta"}
        tool = app.mcp._registry.get("mcp.beta.echo", tenant_id=app.principal.tenant_id)

        factory.failing.add("beta")
        second = UUID("00000000-0000-4000-8000-000000000042")
        await app.mcp.prepare(second, app.principal, server_ids=frozenset({"alpha", "beta"}))
        assert set(app.mcp._sessions[second]) == {"alpha"}
        assert app.mcp._sessions[second]["alpha"].client is not None
        assert factory.started["beta"] >= 2

        before = factory.started.copy()
        dispatch = AsyncMock()
        for client in factory.clients:
            monkeypatch.setattr(client, "call_tool", dispatch)

        result = await tool.execute({"value": "refresh"}, _context(app, second))

        assert not result.ok
        assert result.failure is not None
        assert result.failure.kind == ToolFailureKind.TRANSPORT
        assert result.failure.reason_code == "tool.server_unreachable"
        assert factory.started == before
        dispatch.assert_not_called()
