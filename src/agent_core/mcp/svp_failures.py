"""The Scale VP bridge failures the platform tells apart (ADR-0384)."""

from __future__ import annotations

from agent_core.domain.mcp import MCPCallResult
from agent_core.domain.tools import ToolFailure, ToolFailureKind, ToolSpec

# The bridge's refresh was refused: the sign-in is over until the owner renews it.
SIGN_IN_ENDED = "svp.sign_in_ended"
# The same, where this deployment offers no Settings renewal: the operator's
# sign-in ceremony renews it instead.
SIGN_IN_ENDED_CEREMONY = "svp.sign_in_ended_ceremony"


def svp_failure(result: MCPCallResult, spec: ToolSpec) -> ToolFailure | None:
    """Report an ended sign-in, or one refused request, instead of a server error."""
    if not result.is_error or not spec.name.startswith("mcp.svp_read."):
        return None
    code = tuple(result.content)
    if code == (SIGN_IN_ENDED,):
        # The model reads the platform's message for this code; it says where to renew.
        return ToolFailure(
            kind=ToolFailureKind.TRANSPORT,
            reason_code=SIGN_IN_ENDED,
            detail="The Scale VP service refused the bridge's grant; the sign-in has ended.",
            retryable=False,
        )
    if code == ("svp.credential_rejected",):
        # The service refused this request's token; the grant itself was not refused.
        return ToolFailure(
            kind=ToolFailureKind.TRANSPORT,
            reason_code="tool.server_unauthorized",
            detail="The Scale VP service refused the request's credential.",
            retryable=False,
        )
    return None
