"""A malformed attachment reply stores nothing and fails closed (ADR-0296)."""

from __future__ import annotations

import base64
from typing import Any, cast

import pytest

from agent_core.application.email_attachments import EmailAttachmentSaver
from agent_core.domain.mcp import MCPCallResult, MCPRemoteTool
from agent_core.domain.tools import ToolFailureKind
from agent_core.mcp.configuration import email_server_configs
from agent_core.mcp.mapping import map_discovered_tools
from agent_core.mcp.runtime import MCPRuntime

SELECTION: dict[str, Any] = {"message_id": "m1", "attachment_index": 0, "filename": "invoice.pdf"}
ENCODED = base64.b64encode(b"%PDF-1.7 file").decode("ascii")


class _UnusedInspector:
    async def inspect(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("a malformed reply is never inspected")


@pytest.mark.parametrize(
    "structured",
    [
        None,
        {},
        {"data_base64": ENCODED},
        {"filename": "invoice.pdf"},
        {"filename": 7, "data_base64": ENCODED},
        {"filename": "invoice.pdf", "data_base64": ["not", "text"]},
        {"filename": "invoice.pdf", "data_base64": "not base64!"},
        {"filename": "invoice.pdf", "data_base64": ENCODED[:-1]},
        {"filename": "invoice.pdf", "data_base64": ""},
    ],
    ids=[
        "no structured content",
        "empty structured content",
        "no file name",
        "no bytes",
        "file name is not text",
        "bytes are not text",
        "bytes are not base64",
        "base64 is truncated",
        "file is empty",
    ],
)
async def test_a_malformed_reply_is_invalid_provider_output_and_stores_nothing(
    structured: dict[str, Any] | None,
) -> None:
    """Nothing is inspected or written, so the context's artifact store is never reached."""

    async def call(values: dict[str, Any]) -> MCPCallResult:
        assert values == SELECTION
        return MCPCallResult(content=("ignored",), structured=structured)

    saver = EmailAttachmentSaver(cast(Any, _UnusedInspector()))
    result = await saver(cast(Any, None), SELECTION, call)

    assert result.is_error
    assert result.content == ("gmail.provider_output_invalid",)
    # The refusal says no mailbox effect happened, so a retry is safe to offer.
    assert result.structured == {"effect_status": "not_applied"}


async def test_the_runtime_reports_the_malformed_reply_as_invalid_output() -> None:
    """The saver's refusal reaches the model as one closed, non-retryable failure."""

    async def call(_values: dict[str, Any]) -> MCPCallResult:
        return MCPCallResult(structured={"filename": "invoice.pdf", "data_base64": "%%%"})

    refused = await EmailAttachmentSaver(cast(Any, _UnusedInspector()))(
        cast(Any, None), SELECTION, call
    )
    row = next(row for row in email_server_configs("local") if row.server_id == "gmail_read")
    remote = MCPRemoteTool(
        name="save_attachment",
        description="Save one attachment.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    spec = map_discovered_tools(row, (remote,)).accepted[0].spec
    result = MCPRuntime._result(refused, spec)

    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.OUTPUT_INVALID
    assert result.failure.reason_code == "tool.output_invalid"
    assert result.failure.retryable is False
    assert result.failure.external_text is None
