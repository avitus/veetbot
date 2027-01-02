"""A tool-call position the endpoint sends in the wrong shape is a typed protocol failure.

The chat-completions adapter talks to any OpenAI-compatible server with no SDK
in between, so it is the only validator of the wire shape.
`docs/plan/model-gateway.md` ("Errors") makes a response that breaks the
adapter's expected wire contract a `ModelProtocolError`; a `null` or textual
`index` on a streamed tool call must end the attempt that way instead of
escaping the adapter as a conversion error.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.models.chat_completions import ChatCompletionsProvider
from agent_core.domain.messages import (
    ModelAttempt,
    ModelCapabilities,
    ModelFailedEvent,
    ModelRequest,
    ReasoningSupport,
    ResolvedModel,
    TextPart,
    UserMessage,
)
from agent_core.model.streaming import collect_turn, validated_stream

NOW = datetime(2026, 8, 3, tzinfo=UTC)
ATTEMPT = ModelAttempt(
    attempt_id=UUID("00000000-0000-0000-0000-000000000c02"),
    run_id=UUID("00000000-0000-0000-0000-000000000c01"),
    step_number=1,
    attempt_number=1,
    started_at=NOW,
)
RESOLVED = ResolvedModel(
    provider="chat_completions",
    model="contract-model",
    capabilities=ModelCapabilities(
        native_tool_calling=True,
        parallel_tool_calls=True,
        reasoning=ReasoningSupport.IN_BAND,
    ),
    resolved_at=NOW,
)
REQUEST = ModelRequest(
    model_policy="contract",
    conversation=[UserMessage(content=[TextPart(text="calculate")])],
    tools=[],
    maximum_output_tokens=64,
)


def _tool_chunk(tool_call: dict[str, Any]) -> dict[str, Any]:
    return {"choices": [{"delta": {"tool_calls": [tool_call]}, "finish_reason": None}]}


def _call(**fields: Any) -> dict[str, Any]:
    return {"id": "call-1", "function": {"name": "math.calculate", "arguments": "{}"}, **fields}


@pytest.mark.parametrize("index", [None, "first", [0], {"position": 0}])
async def test_a_tool_call_index_that_is_not_a_number_is_one_protocol_failure(index: Any) -> None:
    requests = 0

    async def source(_payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        nonlocal requests
        requests += 1
        yield {"choices": [{"delta": {"content": "Working."}, "finish_reason": None}]}
        yield _tool_chunk(_call(index=index))
        yield {"type": "done"}

    provider = ChatCompletionsProvider(base_url="http://127.0.0.1:11434/v1", event_source=source)
    try:
        events = [
            event async for event in validated_stream(provider.stream(REQUEST, RESOLVED, ATTEMPT))
        ]
    finally:
        await provider.close()

    # The text that arrived, then exactly one terminal failure; a broken protocol is not replayed.
    assert [event.sequence for event in events] == [0, 1]
    terminal = events[-1]
    assert isinstance(terminal, ModelFailedEvent)
    assert terminal.error.kind == "protocol"
    assert requests == 1


async def test_a_missing_or_numeric_index_still_names_the_tool_call() -> None:
    """What worked before still works: no index means the first call."""

    async def source(_payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield _tool_chunk(_call())
        yield _tool_chunk(
            {"index": 1, "id": "call-2", "function": {"name": "b", "arguments": "{}"}}
        )
        yield {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
        yield {"type": "done"}

    provider = ChatCompletionsProvider(base_url="http://127.0.0.1:11434/v1", event_source=source)
    try:
        turn = await collect_turn(provider.stream(REQUEST, RESOLVED, ATTEMPT))
    finally:
        await provider.close()

    assert [(call.call_id, call.name) for call in turn.tool_calls] == [
        ("call-1", "math.calculate"),
        ("call-2", "b"),
    ]
