"""The offer an earlier release put on a script's card (ADR-0342 decision 11).

Since decision 14 a script in the owner's own turn raises no card, so no new
offer is made. A card stored with one can still be resolved with
``approve_for_request`` while it is pending.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME

SCRIPT_REQUEST_GRANT_DURATION: Final = timedelta(hours=2)
SCRIPT_REQUEST_GRANT_CREATED_EVENT: Final = "script.request_grant.created"
# The server-authored offer text.
SCRIPT_REQUEST_GRANT_SUMMARY: Final = (
    "Allow for this request: run the scripts Veetbot writes for this request without "
    "asking again. Each tool a script uses is still checked on its own, so Veetbot "
    "still asks before a script sends, deletes or changes anything."
)


class ScriptRequestGrantOffer(BaseModel):
    """The server-authored offer stored on a script approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: Literal["sandbox.run_code"] = SANDBOX_RUN_CODE_TOOL_NAME
    duration_seconds: Literal[7200] = 7200
    summary: str = Field(min_length=1, max_length=1024)
