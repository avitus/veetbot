from unittest.mock import AsyncMock

from agent_core.adapters.execution.service import _raise_remote
from agent_core.domain.tools import ToolResult
from agent_core.tools.sandbox_run_code import SandboxRunCodeTool
from tests.contract.support import tool_context


async def probe(code: str) -> ToolResult:
    manager = AsyncMock()
    manager.execute_for.side_effect = lambda *args, **kwargs: _raise_remote(
        {"error_type": "ExecutionRejected", "message": "private remote detail"}
    )
    result = await SandboxRunCodeTool(manager).execute({"code": code}, tool_context())
    manager.execute_for.assert_awaited_once()
    assert "private remote detail" not in str(result)
    return result


async def test_incident_regression() -> None:
    result = await probe("print(1)")
    assert result.ok is False
    assert result.failure is not None
    assert result.failure.reason_code == "sandbox.execution_rejected"
    assert result.failure.retryable is False
