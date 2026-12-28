from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_core.adapters.execution.service import _raise_remote
from agent_core.domain.tools import ToolResult
from agent_core.tools.workspace.read_text import WorkspaceReadTextTool
from tests.contract.support import tool_context


async def probe(path: str) -> ToolResult:
    read = AsyncMock(
        side_effect=lambda *_: _raise_remote(
            {"error_type": "ExecutionRejected", "message": "private remote detail"}
        )
    )
    context = replace(tool_context(), workspace=SimpleNamespace(read_bounded=read))
    result = await WorkspaceReadTextTool().execute({"path": path}, context)
    read.assert_awaited_once()
    assert "private remote detail" not in str(result)
    return result


async def test_incident_regression() -> None:
    result = await probe("sample.txt")
    assert result.ok is False
    assert result.failure is not None
    assert result.failure.reason_code == "workspace.read_rejected"
    assert result.failure.retryable is False
