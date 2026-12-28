import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from agent_core.bootstrap import build
from agent_core.config import DeploymentMode
from agent_core.domain.runs import RunStatus
from agent_core.domain.tools import ToolFailureKind
from agent_core.observability.journal import investigate, journal_failure
from agent_core.observability.logging import configure_logging
from tests.gates.test_tool_m8 import _server, _settings
from tests.unit.test_logging import restored_logging as restored_logging
from tests.unit.test_mcp_discovery_reuse import START, _context, _Factory


@pytest.mark.usefixtures("restored_logging")
async def test_incident_regression(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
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

        context = _context(app, second)
        configure_logging(DeploymentMode.PRODUCTION, release_id="20261210-160616-2d8462a")
        capsys.readouterr()
        records = []
        for attempt in (context, replace(context, run_id=UUID(int=43), invocation_id=UUID(int=44))):
            result = await tool.execute({"value": "refresh"}, attempt)
            assert not result.ok
            assert result.failure is not None
            assert result.failure.kind == ToolFailureKind.TRANSPORT
            assert result.failure.reason_code == "tool.server_unreachable"
            assert not result.failure.retryable

            (line,) = capsys.readouterr().out.splitlines()
            assert "refresh" not in line
            record = journal_failure(line.encode(), attempt.tenant_id)
            assert record and record.event == "mcp_session_unavailable"
            assert record.run_id == attempt.run_id
            assert record.causes == ("MCPUnavailableError", "KeyError")
            assert json.loads(line)["tool_invocation_id"] == str(attempt.invocation_id)
            records.append(record)

        assert factory.started == before
        dispatch.assert_not_called()
        assert all(item.run_id is not None for item in records)
        outcomes = {item.run_id: RunStatus.COMPLETED for item in records if item.run_id is not None}
        assert not investigate(records[:1], outcomes)
        (incident,) = investigate(records, outcomes)
        assert incident.event == "mcp_session_unavailable"
        assert incident.occurrences == 2
