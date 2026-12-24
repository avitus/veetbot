"""Shared workspace tool helpers with no host filesystem access."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import Any, cast

from agent_core.domain.messages import TextPart
from agent_core.domain.tools import ToolExecutionContext, ToolFailure, ToolFailureKind, ToolResult
from agent_core.ports.execution import WorkspaceHandle


@asynccontextmanager
async def workspace_operation(context: ToolExecutionContext) -> AsyncIterator[WorkspaceHandle]:
    """Keep data and metadata on one generation of a lease-backed workspace."""
    if context.workspace is None:
        raise RuntimeError("workspace collaborator is unavailable")
    workspace = cast(WorkspaceHandle, context.workspace)
    pin = getattr(workspace, "pin_generation", None)
    async with pin() if pin is not None else nullcontext(workspace) as target:
        yield target


def checksum(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def success(structured: dict[str, Any]) -> ToolResult:
    return ToolResult(
        ok=True,
        content=[TextPart(text=json.dumps(structured, sort_keys=True, separators=(",", ":")))],
        structured=structured,
    )


def failure(kind: ToolFailureKind, reason_code: str, detail: str) -> ToolResult:
    return ToolResult(
        ok=False,
        content=[],
        failure=ToolFailure(
            kind=kind,
            reason_code=reason_code,
            detail=detail,
            retryable=False,
        ),
    )
