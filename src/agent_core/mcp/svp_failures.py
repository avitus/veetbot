"""The one Scale VP bridge failure the owner can act on (ADR-0384)."""

from __future__ import annotations

from agent_core.domain.mcp import MCPCallResult
from agent_core.domain.tools import ToolFailure, ToolFailureKind, ToolSpec


def svp_failure(result: MCPCallResult, spec: ToolSpec) -> ToolFailure | None:
    """Report a refused grant as an ended sign-in instead of a server error."""
    if (
        not result.is_error
        or not spec.name.startswith("mcp.svp_read.")
        or tuple(result.content) != ("svp.credential_rejected",)
    ):
        return None
    return ToolFailure(
        kind=ToolFailureKind.TRANSPORT,
        reason_code="tool.server_unauthorized",
        detail=(
            "The Scale VP sign-in has ended. The owner renews it in Settings, under MCP servers."
        ),
        retryable=False,
    )
