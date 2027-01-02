"""A Messages stream cut after its headers arrive ends in one typed transient failure.

The Anthropic SDK wraps transport errors only while it sends the request. Once
the response headers are in, a dropped or stalled body surfaces from the stream
iterator as a bare HTTPX error. `docs/plan/model-gateway.md` ("Retries, and who
owns them") applies one rule to an HTTP response, a bare SDK stream exception
and an in-band error event: retry inside the adapter before any output, and end
with a single `ModelFailedEvent` once output was emitted.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from anthropic import AsyncAnthropic

from agent_core.adapters.models.anthropic_messages import AnthropicMessagesProvider
from agent_core.domain.messages import (
    ModelAttempt,
    ModelCapabilities,
    ModelFailedEvent,
    ModelRequest,
    ReasoningSupport,
    ResolvedModel,
    TextDeltaEvent,
    TextPart,
    UserMessage,
)
from agent_core.model.streaming import collect_turn, validated_stream
from tests.contract.model_fixtures import anthropic_text_events

NOW = datetime(2026, 8, 3, tzinfo=UTC)
ATTEMPT = ModelAttempt(
    attempt_id=UUID("00000000-0000-0000-0000-000000000a02"),
    run_id=UUID("00000000-0000-0000-0000-000000000a01"),
    step_number=1,
    attempt_number=1,
    started_at=NOW,
)
RESOLVED = ResolvedModel(
    provider="anthropic",
    model="contract-model",
    capabilities=ModelCapabilities(
        native_tool_calling=True,
        parallel_tool_calls=True,
        reasoning=ReasoningSupport.NATIVE,
    ),
    resolved_at=NOW,
)


def _request(attempt_cap: int | None = None) -> ModelRequest:
    return ModelRequest(
        model_policy="contract",
        conversation=[UserMessage(content=[TextPart(text="hello")])],
        tools=[],
        maximum_output_tokens=64,
        maximum_provider_attempts=attempt_cap,
    )


@pytest.mark.parametrize("error_type", [httpx.ReadTimeout, httpx.ReadError])
@pytest.mark.parametrize("after_output", [False, True])
@pytest.mark.parametrize("attempt_cap", [None, 1])
async def test_a_raw_stream_transport_failure_is_typed_and_bounded(
    error_type: type[httpx.TransportError], after_output: bool, attempt_cap: int | None
) -> None:
    calls = 0

    async def broken_stream(_payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if after_output:
            # message_start, the text block's start and its first delta.
            for event in anthropic_text_events("partial")[:3]:
                yield event
        raise error_type("private transport diagnostics must not escape")

    provider = AnthropicMessagesProvider(event_source=broken_stream)
    try:
        events = [
            event
            async for event in validated_stream(
                provider.stream(_request(attempt_cap), RESOLVED, ATTEMPT)
            )
        ]
    finally:
        await provider.close()

    # Before output the adapter owns the retry, up to its cap; after output it never retries.
    assert calls == (1 if after_output or attempt_cap == 1 else 3)
    assert [event.sequence for event in events] == ([0, 1, 2] if after_output else [0])
    terminal = events[-1]
    assert isinstance(terminal, ModelFailedEvent)
    assert terminal.error.kind == "transient"
    assert terminal.error.provider_code == "transport_error"
    assert terminal.error.stream_had_output is after_output
    assert "private transport" not in terminal.model_dump_json()


class _CutBody(httpx.AsyncByteStream):
    """A response body that delivers some server-sent events and then loses the connection."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for event in self._events:
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        raise httpx.ReadError("peer closed connection without sending complete message body")


async def test_the_sdk_client_reports_a_body_cut_mid_stream_as_one_transient_failure() -> None:
    """Through the real SDK client: the body error is not wrapped by the SDK itself."""

    requests = 0

    def handler(_request_value: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_CutBody(anthropic_text_events("partial")[:3]),
        )

    async with AsyncAnthropic(
        api_key="test-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        max_retries=0,
    ) as client:
        provider = AnthropicMessagesProvider(client=client)
        events = [
            event
            async for event in validated_stream(provider.stream(_request(), RESOLVED, ATTEMPT))
        ]

    assert requests == 1
    assert [type(event) for event in events[:-1]].count(TextDeltaEvent) == 1
    terminal = events[-1]
    assert isinstance(terminal, ModelFailedEvent)
    assert terminal.error.kind == "transient"
    assert terminal.error.stream_had_output is True
    assert terminal.error.provider_code == "transport_error"
    assert "peer closed" not in terminal.model_dump_json()


async def test_a_connection_lost_before_any_output_is_retried_and_recovers() -> None:
    calls = 0

    async def lost_then_text(_payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.RemoteProtocolError("connection reset before the first event")
        for event in anthropic_text_events("recovered"):
            yield event

    provider = AnthropicMessagesProvider(event_source=lost_then_text)
    try:
        turn = await collect_turn(provider.stream(_request(), RESOLVED, ATTEMPT))
    finally:
        await provider.close()

    assert calls == 2
    assert turn.assistant_messages[0].content == [TextPart(text="recovered")]
