"""Calendar failures remain useful without disclosing provider error bodies."""

from __future__ import annotations

import pytest

from agent_core.domain.mcp import MCPCallResult, MCPRemoteTool, MCPServerConfig
from agent_core.domain.tools import ToolSpec
from agent_core.mcp.calendar_failures import calendar_failure
from agent_core.mcp.configuration import calendar_server_configs, email_server_configs
from agent_core.mcp.mapping import map_discovered_tools
from agent_core.mcp.runtime import MCPRuntime


def _spec(row: MCPServerConfig, name: str) -> ToolSpec:
    remote = MCPRemoteTool(
        name=name,
        description="Read one item.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    return map_discovered_tools(row, (remote,)).accepted[0].spec


def _calendar_spec() -> ToolSpec:
    (row,) = calendar_server_configs("local")
    return _spec(row, "get_event")


@pytest.mark.parametrize(
    "code,reason,retryable",
    [
        ("credential_rejected", "tool.server_unauthorized", False),
        ("not_selected", "tool.arguments_invalid", False),
        ("arguments_invalid", "tool.arguments_invalid", False),
        ("access_denied", "tool.permission_denied", False),
        ("not_found", "tool.not_found", False),
        ("provider_output_invalid", "tool.output_invalid", False),
        ("rate_limited", "tool.server_error", True),
        ("provider_unavailable", "tool.server_error", True),
        ("provider_rejected", "tool.server_error", False),
    ],
)
def test_calendar_errors_have_safe_actionable_failures(
    code: str, reason: str, retryable: bool
) -> None:
    """Verify calendar errors have safe actionable failures."""
    result = MCPRuntime._result(
        MCPCallResult(
            is_error=True,
            content=(f"calendar.{code}",),
            structured={"effect_status": "not_applied"},
        ),
        _calendar_spec(),
    )
    assert result.failure is not None
    assert result.failure.reason_code == reason
    assert result.failure.retryable is retryable
    assert result.failure.external_text is None
    assert "Calendar" in result.failure.detail


@pytest.mark.parametrize(
    "content",
    [
        ("calendar.unheard_of",),
        ("calendar.not_found", "calendar.rate_limited"),
        ("calendar.rate_limited", "A provider sentence."),
        (),
    ],
)
def test_only_one_closed_calendar_code_is_given_a_calendar_meaning(
    content: tuple[str, ...],
) -> None:
    """Anything but exactly one known code stays an ordinary, non-retryable tool error."""
    error = MCPCallResult(
        is_error=True, content=content, structured={"effect_status": "not_applied"}
    )
    assert calendar_failure(error, _calendar_spec()) is None
    result = MCPRuntime._result(error, _calendar_spec())
    assert result.failure is not None
    assert result.failure.reason_code == "tool.server_error"
    assert result.failure.retryable is False
    assert "Calendar" not in result.failure.detail


def test_a_calendar_code_from_another_server_is_not_a_calendar_failure() -> None:
    """Only the first-party Calendar server's tools speak for Calendar."""
    error = MCPCallResult(
        is_error=True,
        content=("calendar.credential_rejected",),
        structured={"effect_status": "not_applied"},
    )
    row = next(row for row in email_server_configs("local") if row.server_id == "gmail_read")
    other = _spec(row, "get_thread")
    assert calendar_failure(error, other) is None
    result = MCPRuntime._result(error, other)
    assert result.failure is not None
    assert result.failure.reason_code == "tool.server_error"
    assert "Calendar" not in result.failure.detail


def test_a_successful_calendar_read_is_never_read_as_a_failure() -> None:
    """A result is judged by its error flag, not by text that resembles a code."""
    success = MCPCallResult(content=("calendar.not_found",))
    assert calendar_failure(success, _calendar_spec()) is None
    result = MCPRuntime._result(success, _calendar_spec())
    assert result.ok
    assert result.failure is None
