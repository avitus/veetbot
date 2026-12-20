"""Content-free failures that may cross the MCP boundary."""

from __future__ import annotations

from svp_mcp.constants import STABLE_FAILURE_CODES


class SvpError(RuntimeError):
    """A normalized failure whose string form is only its stable code."""

    def __init__(self, code: str) -> None:
        if code not in STABLE_FAILURE_CODES:
            raise ValueError("unknown Scale VP failure code")
        self.code = code
        super().__init__(code)


class SvpRejectionError(SvpError):
    """The service's own client-error answer; its message stays out of the string form."""

    def __init__(self, status: int, problem: str) -> None:
        super().__init__("svp.provider_rejected")
        self.status = status
        self.problem = problem


class SvpSignInEndedError(SvpError):
    """The service refused the grant itself; names that grant's renewal, never the grant.

    ``renewed_at`` is the time Settings' renewal of this grant recorded, which the
    platform keeps as the sign-in's time, or nothing for a grant no renewal
    made, such as the ceremony's (ADR-0384).
    """

    def __init__(self, renewed_at: float | None) -> None:
        super().__init__("svp.sign_in_ended")
        self.renewed_at = renewed_at
