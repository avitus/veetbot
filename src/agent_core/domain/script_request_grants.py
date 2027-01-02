"""The offer an earlier release put on a script's card (ADR-0342 decision 11).

Since decision 14 a script in the owner's own turn raises no card, so no new
offer is made. A card stored with one still reads and lists with it; accepting
it is refused (ADR-0411).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME

SCRIPT_REQUEST_GRANT_DURATION: Final = timedelta(hours=2)


class ScriptRequestGrantOffer(BaseModel):
    """The server-authored offer stored on a script approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: Literal["sandbox.run_code"] = SANDBOX_RUN_CODE_TOOL_NAME
    duration_seconds: Literal[7200] = 7200
    summary: str = Field(min_length=1, max_length=1024)
