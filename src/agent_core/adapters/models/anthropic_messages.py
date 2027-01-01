"""Anthropic Messages adapter; the only module that imports the Anthropic SDK."""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, cast

import httpx
from anthropic import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
)

from agent_core.adapters.models.common import (
    RawEventSource,
    RenderedAttachments,
    UserSegment,
    as_mapping,
    base64_data,
    classify_provider_failure,
    failed_event,
    has_attachment_parts,
    rendered_attachments,
    should_retry_failure_event,
    text_content,
    tool_definition,
    user_segments,
    with_internal_retries,
)
from agent_core.adapters.models.registry import ANTHROPIC_CAPABILITY_CEILING
from agent_core.domain.messages import (
    AssistantMessage,
    CacheTtl,
    ModelAttempt,
    ModelCompletedEvent,
    ModelEvent,
    ModelRequest,
    ModelUsage,
    ProviderMetadata,
    ProviderReasoningItem,
    ReasoningDeltaEvent,
    ResolvedModel,
    StopReason,
    SystemMessage,
    TextDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallItem,
    ToolResultItem,
    UsageEvent,
    UserMessage,
)
from agent_core.model.attachments import display_name
from agent_core.model.cost import price_usage
from agent_core.model.streaming import ModelStreamAccumulator, ModelStreamError
from agent_core.ports.artifacts import AttachmentResolver

_ANTHROPIC_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _wire_tool_name(name: str) -> str:
    if _ANTHROPIC_TOOL_NAME.fullmatch(name):
        return name
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:95]
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
    return f"{stem}_{digest}"


def _tool_name_maps(request: ModelRequest) -> tuple[dict[str, str], dict[str, str]]:
    canonical_to_wire: dict[str, str] = {}
    wire_to_canonical: dict[str, str] = {}
    for tool in request.tools:
        wire_name = _wire_tool_name(tool.name)
        existing = wire_to_canonical.get(wire_name)
        if existing is not None and existing != tool.name:
            raise ValueError("Anthropic tool-name aliases collided")
        canonical_to_wire[tool.name] = wire_name
        wire_to_canonical[wire_name] = tool.name
    return canonical_to_wire, wire_to_canonical


class AnthropicMessagesProvider:
    """Translate official Messages stream events into the neutral contract."""

    name = "anthropic"
    CAPABILITY_CEILING = ANTHROPIC_CAPABILITY_CEILING

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = "https://api.anthropic.com",
        event_source: RawEventSource | None = None,
        client: object | None = None,
        max_internal_attempts: int = 3,
        attachment_resolver: AttachmentResolver | None = None,
    ) -> None:
        self._event_source = event_source
        self._client = client
        self._owns_client = client is None and event_source is None
        self._max_internal_attempts = max_internal_attempts
        self._attachment_resolver = attachment_resolver
        if self._owns_client:
            if not api_key:
                raise ValueError("Anthropic provider requires its resolved credential")
            self._client = AsyncAnthropic(api_key=api_key, base_url=base_url, max_retries=0)

    async def _sdk_events(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        if self._client is None:
            raise RuntimeError("Anthropic client is unavailable")
        stream = await cast(Any, self._client).messages.create(**payload, stream=True)
        async for event in stream:
            yield as_mapping(event)

    def _source(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        if self._event_source is not None:
            return self._event_source(payload)
        return self._sdk_events(payload)

    async def stream(
        self,
        request: ModelRequest,
        resolved: ResolvedModel,
        attempt: ModelAttempt,
    ) -> AsyncIterator[ModelEvent]:
        attachments = await rendered_attachments(
            self._attachment_resolver, request, resolved, attempt
        )
        try:
            payload, sent, dropped = self._request_payload(request, resolved, attachments)
        except (TypeError, ValueError, ModelStreamError):
            yield failed_event(
                attempt=attempt,
                provider=self.name,
                model=resolved.model,
                sequence=0,
                category="protocol",
                detail="invalid neutral request history",
            )
            return
        attempt_limit = min(
            self._max_internal_attempts,
            request.maximum_provider_attempts or self._max_internal_attempts,
        )
        for internal_attempt in range(1, attempt_limit + 1):
            emitted_count = 0
            retry_stream = False
            try:
                async with aclosing(
                    self._translate(
                        self._source(payload),
                        request,
                        resolved,
                        attempt,
                        sent=sent,
                        dropped=dropped,
                    )
                ) as events:
                    async for event in events:
                        if should_retry_failure_event(
                            event,
                            internal_attempt=internal_attempt,
                            max_internal_attempts=attempt_limit,
                        ):
                            retry_stream = True
                            break
                        emitted_count = event.sequence + 1
                        yield with_internal_retries(event, internal_attempt)
                if retry_stream:
                    continue
                return
            # The SDK wraps transport errors only while sending; a body cut or stalled
            # after the headers arrive surfaces from the stream as a bare HTTPX error.
            except (APIConnectionError, APITimeoutError, httpx.TransportError):
                if emitted_count == 0 and internal_attempt < attempt_limit:
                    continue
                yield failed_event(
                    attempt=attempt,
                    provider=self.name,
                    model=resolved.model,
                    sequence=emitted_count,
                    category="transient",
                    provider_code="transport_error",
                    stream_had_output=emitted_count > 0,
                )
                return
            except APIStatusError as exc:
                failure = classify_provider_failure(
                    exc.body,
                    http_status=exc.status_code,
                    fallback_code=f"http_{exc.status_code}",
                )
                if (
                    failure.category == "transient"
                    and emitted_count == 0
                    and internal_attempt < attempt_limit
                ):
                    continue
                yield failed_event(
                    attempt=attempt,
                    provider=self.name,
                    model=resolved.model,
                    sequence=emitted_count,
                    category=failure.category,
                    provider_code=failure.provider_code,
                    http_status=exc.status_code,
                    provider_parameter=failure.provider_parameter,
                    stream_had_output=emitted_count > 0,
                )
                return
            except APIResponseValidationError:
                yield failed_event(
                    attempt=attempt,
                    provider=self.name,
                    model=resolved.model,
                    sequence=emitted_count,
                    category="protocol",
                    provider_code="sdk_response_invalid",
                    stream_had_output=emitted_count > 0,
                    detail="provider response failed SDK validation",
                )
                return
            except APIError as exc:
                failure = classify_provider_failure(
                    exc.body,
                    fallback_code="sdk_error",
                    default_transient=True,
                )
                if (
                    failure.category == "transient"
                    and emitted_count == 0
                    and internal_attempt < attempt_limit
                ):
                    continue
                yield failed_event(
                    attempt=attempt,
                    provider=self.name,
                    model=resolved.model,
                    sequence=emitted_count,
                    category=failure.category,
                    provider_code=failure.provider_code,
                    provider_parameter=failure.provider_parameter,
                    stream_had_output=emitted_count > 0,
                )
                return

    async def _translate(
        self,
        source: AsyncIterator[dict[str, Any]],
        request: ModelRequest,
        resolved: ResolvedModel,
        attempt: ModelAttempt,
        *,
        sent: int,
        dropped: int,
    ) -> AsyncGenerator[ModelEvent, None]:
        try:
            _, wire_to_canonical = _tool_name_maps(request)
        except ValueError:
            yield failed_event(
                attempt=attempt,
                provider=self.name,
                model=resolved.model,
                sequence=0,
                category="protocol",
                detail="Anthropic tool-name aliases collided",
            )
            return
        sequence = 0
        accumulator = ModelStreamAccumulator()
        block_types: dict[int, str] = {}
        tool_identity: dict[int, tuple[str, str]] = {}
        thinking_text: dict[int, str] = {}
        thinking_signature: dict[int, str] = {}
        reasoning_items: list[ProviderReasoningItem] = []
        input_tokens = 0
        cached_tokens = 0
        cache_write_tokens = 0
        one_hour_write_tokens = 0
        output_tokens = 0
        stop_reason = StopReason.END_TURN
        response_id: str | None = None
        request_id: str | None = None
        response_model: str | None = None
        async for raw in source:
            event_type = raw.get("type")
            if event_type == "message_start":
                message = raw.get("message")
                if not isinstance(message, dict):
                    message = {}
                response_id = _optional_string(message.get("id"))
                request_id = _optional_string(raw.get("request_id"))
                response_model = _optional_string(message.get("model"))
                usage = message.get("usage")
                if not isinstance(usage, dict):
                    usage = {}
                input_tokens = _integer(usage.get("input_tokens"))
                cached_tokens = _integer(usage.get("cache_read_input_tokens"))
                cache_write_tokens = _integer(usage.get("cache_creation_input_tokens"))
                cache_creation = usage.get("cache_creation")
                one_hour_write_tokens = (
                    _integer(cache_creation.get("ephemeral_1h_input_tokens"))
                    if isinstance(cache_creation, dict)
                    else 0
                )
                output_tokens = _integer(usage.get("output_tokens"))
                provisional = self._usage(
                    resolved,
                    input_tokens=input_tokens,
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                    one_hour_write_tokens=one_hour_write_tokens,
                    output_tokens=output_tokens,
                )
                yield UsageEvent(
                    attempt_id=attempt.attempt_id,
                    run_id=attempt.run_id,
                    step_number=attempt.step_number,
                    sequence=sequence,
                    usage=provisional,
                )
                sequence += 1
            elif event_type == "content_block_start":
                index = _integer(raw.get("index"))
                block = raw.get("content_block")
                if not isinstance(block, dict):
                    block = {}
                block_type = str(block.get("type", ""))
                block_types[index] = block_type
                if block_type == "tool_use":
                    call_id = str(block.get("id", ""))
                    provider_name = str(block.get("name", ""))
                    name = wire_to_canonical.get(provider_name, provider_name)
                    tool_identity[index] = (call_id, name)
                    tool_event = ToolCallDeltaEvent(
                        attempt_id=attempt.attempt_id,
                        run_id=attempt.run_id,
                        step_number=attempt.step_number,
                        sequence=sequence,
                        item_index=index,
                        call_id=call_id,
                        name=name,
                        arguments_delta="",
                    )
                    accumulator.add(tool_event)
                    yield tool_event
                    sequence += 1
                elif block_type == "thinking":
                    thinking_text[index] = str(block.get("thinking", ""))
                    thinking_signature[index] = str(block.get("signature", ""))
                elif block_type == "redacted_thinking":
                    reasoning_items.append(
                        ProviderReasoningItem(
                            item_index=index,
                            provider=self.name,
                            provider_payload=block,
                        )
                    )
                elif block_type == "server_tool_use":
                    yield failed_event(
                        attempt=attempt,
                        provider=self.name,
                        model=resolved.model,
                        sequence=sequence,
                        category="protocol",
                        detail="unexpected server_tool_use block",
                    )
                    return
            elif event_type == "content_block_delta":
                index = _integer(raw.get("index"))
                delta = raw.get("delta")
                if not isinstance(delta, dict):
                    delta = {}
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    text_event = TextDeltaEvent(
                        attempt_id=attempt.attempt_id,
                        run_id=attempt.run_id,
                        step_number=attempt.step_number,
                        sequence=sequence,
                        item_index=index,
                        text=str(delta.get("text", "")),
                    )
                    accumulator.add(text_event)
                    yield text_event
                    sequence += 1
                elif delta_type == "input_json_delta":
                    identity = tool_identity.get(index)
                    if identity is None:
                        yield failed_event(
                            attempt=attempt,
                            provider=self.name,
                            model=resolved.model,
                            sequence=sequence,
                            category="protocol",
                            detail="tool input arrived before tool_use",
                        )
                        return
                    tool_event = ToolCallDeltaEvent(
                        attempt_id=attempt.attempt_id,
                        run_id=attempt.run_id,
                        step_number=attempt.step_number,
                        sequence=sequence,
                        item_index=index,
                        call_id=identity[0],
                        name=identity[1],
                        arguments_delta=str(delta.get("partial_json", "")),
                    )
                    accumulator.add(tool_event)
                    yield tool_event
                    sequence += 1
                elif delta_type == "thinking_delta":
                    text = str(delta.get("thinking", ""))
                    thinking_text[index] = thinking_text.get(index, "") + text
                    yield ReasoningDeltaEvent(
                        attempt_id=attempt.attempt_id,
                        run_id=attempt.run_id,
                        step_number=attempt.step_number,
                        sequence=sequence,
                        item_index=index,
                        text=text,
                        is_summary=False,
                    )
                    sequence += 1
                elif delta_type == "signature_delta":
                    thinking_signature[index] = thinking_signature.get(index, "") + str(
                        delta.get("signature", "")
                    )
            elif event_type == "content_block_stop":
                index = _integer(raw.get("index"))
                if block_types.get(index) == "thinking":
                    reasoning_items.append(
                        ProviderReasoningItem(
                            item_index=index,
                            provider=self.name,
                            provider_payload={
                                "type": "thinking",
                                "thinking": thinking_text.get(index, ""),
                                "signature": thinking_signature.get(index, ""),
                            },
                        )
                    )
            elif event_type == "message_delta":
                delta = raw.get("delta")
                if not isinstance(delta, dict):
                    delta = {}
                stop_reason = _stop_reason(delta.get("stop_reason"))
                usage = raw.get("usage")
                if not isinstance(usage, dict):
                    usage = {}
                output_tokens = _integer(usage.get("output_tokens"), default=output_tokens)
                provisional = self._usage(
                    resolved,
                    input_tokens=input_tokens,
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                    one_hour_write_tokens=one_hour_write_tokens,
                    output_tokens=output_tokens,
                )
                yield UsageEvent(
                    attempt_id=attempt.attempt_id,
                    run_id=attempt.run_id,
                    step_number=attempt.step_number,
                    sequence=sequence,
                    usage=provisional,
                )
                sequence += 1
            elif event_type == "message_stop":
                usage = self._usage(
                    resolved,
                    input_tokens=input_tokens,
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                    one_hour_write_tokens=one_hour_write_tokens,
                    output_tokens=output_tokens,
                )
                metadata = ProviderMetadata(
                    provider_api="messages",
                    response_id=response_id,
                    request_id=request_id,
                    resolved_model=response_model,
                    cache_breakpoints_sent=sent,
                    cache_breakpoints_dropped=dropped,
                )
                turn = accumulator.turn(
                    usage=usage,
                    stop_reason=stop_reason,
                    metadata=metadata,
                    reasoning_items=reasoning_items,
                )
                yield ModelCompletedEvent(
                    attempt_id=attempt.attempt_id,
                    run_id=attempt.run_id,
                    step_number=attempt.step_number,
                    sequence=sequence,
                    turn=turn,
                    stop_reason=stop_reason,
                    stop_sequence=None,
                )
                return
            elif event_type == "error":
                failure = classify_provider_failure(
                    raw,
                    fallback_code="provider_error",
                )
                yield failed_event(
                    attempt=attempt,
                    provider=self.name,
                    model=resolved.model,
                    sequence=sequence,
                    category=failure.category,
                    provider_code=failure.provider_code,
                    provider_parameter=failure.provider_parameter,
                    stream_had_output=sequence > 0,
                )
                return
        yield failed_event(
            attempt=attempt,
            provider=self.name,
            model=resolved.model,
            sequence=sequence,
            category="protocol",
            detail="Messages stream ended without message_stop",
        )

    @staticmethod
    def _usage(
        resolved: ResolvedModel,
        *,
        input_tokens: int,
        cached_tokens: int,
        cache_write_tokens: int,
        one_hour_write_tokens: int,
        output_tokens: int,
    ) -> ModelUsage:
        normalized = ModelUsage(
            input_tokens=input_tokens + cached_tokens + cache_write_tokens,
            cached_input_tokens=cached_tokens,
            cache_write_input_tokens=cache_write_tokens,
            cache_write_1h_input_tokens=one_hour_write_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=None,
            provider="anthropic",
            model=resolved.model,
        )
        return price_usage(normalized, resolved.pricing)

    @staticmethod
    def _request_payload(
        request: ModelRequest,
        resolved: ResolvedModel,
        attachments: RenderedAttachments | None = None,
    ) -> tuple[dict[str, Any], int, int]:
        """Encode verified images inside the originating Messages tool result."""
        from agent_core.model.streaming import validate_conversation_pairing

        validate_conversation_pairing(request.conversation)
        canonical_to_wire, _ = _tool_name_maps(request)
        hints = [] if request.cache_hints is None else request.cache_hints.breakpoints
        sent = min(len(hints), resolved.limits.max_cache_breakpoints)
        dropped = len(hints) - sent
        system: list[dict[str, Any]] = []
        messages: list[dict[str, Any]] = []
        tools: list[dict[str, Any]] = []
        # The last message block at or before each conversation item: where a
        # history breakpoint naming that item goes. Thinking blocks take none.
        item_blocks: dict[int, dict[str, Any]] = {}
        for tool in request.tools:
            definition = tool_definition(tool, anthropic=True)
            definition["name"] = canonical_to_wire[tool.name]
            tools.append(definition)
        for item_index, item in enumerate(request.conversation):
            if isinstance(item, SystemMessage):
                system.append({"type": "text", "text": text_content(item.content)})
            elif isinstance(item, UserMessage) and has_attachment_parts(item):
                for segment in user_segments(item_index, item, attachments or {}):
                    _append_message(messages, "user", _user_block(segment))
            elif isinstance(item, UserMessage):
                _append_message(
                    messages,
                    "user",
                    {"type": "text", "text": text_content(item.content)},
                )
            elif isinstance(item, AssistantMessage):
                _append_message(
                    messages,
                    "assistant",
                    {"type": "text", "text": text_content(item.content)},
                )
            elif isinstance(item, ToolCallItem):
                _append_message(
                    messages,
                    "assistant",
                    {
                        "type": "tool_use",
                        "id": item.call_id,
                        "name": canonical_to_wire.get(item.name, _wire_tool_name(item.name)),
                        "input": item.arguments,
                    },
                )
            elif isinstance(item, ToolResultItem):
                segments = (
                    user_segments(item_index, item, attachments or {})
                    if any((item_index, j) in (attachments or {}) for j in range(len(item.content)))
                    else []
                )
                _append_message(
                    messages,
                    "user",
                    {
                        "type": "tool_result",
                        "tool_use_id": item.call_id,
                        "content": [_user_block(s) for s in segments]
                        if segments
                        else text_content(item.content),
                        "is_error": item.is_error,
                    },
                )
            elif isinstance(item, ProviderReasoningItem):
                if item.provider != "anthropic":
                    raise ModelStreamError("reasoning continuation belongs to another provider")
                _append_message(messages, "assistant", item.provider_payload)
            if not isinstance(item, (SystemMessage, ProviderReasoningItem)) and messages:
                item_blocks[item_index] = messages[-1]["content"][-1]

        # The one-hour TTL is sent only when the registry prices its write (ADR-0132).
        one_hour_priced = resolved.pricing.cache_write_1h_per_mtok is not None
        placements: list[tuple[dict[str, Any], CacheTtl]] = []
        for hint in hints[:sent]:
            if hint.boundary == "after_tools":
                block = tools[-1] if tools else None
            elif hint.boundary == "after_system":
                block = system[-1] if system else None
            elif hint.boundary == "after_history_prefix":
                block = _history_block(hint.through_item, item_blocks, messages)
            else:
                block = None
            if block is not None:
                placements.append(
                    (block, "1h" if hint.ttl == "1h" and one_hour_priced else "default")
                )
        # The Messages API renders tools, then system, then messages, and rejects a
        # shorter-lived entry ahead of a longer-lived one. Each breakpoint caches a
        # prefix of every later one, so walking back from the end, a breakpoint
        # takes the longest TTL placed at or after it; none is ever shortened.
        wire_blocks = [
            *tools,
            *system,
            *(block for message in messages for block in message["content"]),
        ]
        position = {id(block): index for index, block in enumerate(wire_blocks)}
        longest: CacheTtl = "default"
        for block, ttl in sorted(
            placements, key=lambda placed: position[id(placed[0])], reverse=True
        ):
            if ttl == "1h":
                longest = "1h"
            block["cache_control"] = (
                {"type": "ephemeral", "ttl": "1h"} if longest == "1h" else {"type": "ephemeral"}
            )

        payload: dict[str, Any] = {
            "model": resolved.model,
            "max_tokens": min(
                request.maximum_output_tokens or resolved.limits.default_output_reserve,
                resolved.limits.max_output_tokens,
            ),
            "system": system,
            "messages": messages,
            "tools": tools,
            "timeout": request.timeout_seconds,
        }
        if request.tool_choice is not None:
            payload["tool_choice"] = {"type": request.tool_choice}
        if resolved.capabilities.reasoning.value == "native":
            payload["thinking"] = {"type": "adaptive"}
            if request.reasoning_effort is not None:
                payload["output_config"] = {"effort": request.reasoning_effort.value}
        return payload, sent, dropped

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await cast(Any, self._client).close()


def _history_block(
    through_item: int | None,
    item_blocks: dict[int, dict[str, Any]],
    messages: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The block a history breakpoint marks: the named item's, else the final one."""

    if through_item is None:
        if not messages or not messages[-1]["content"]:
            return None
        return cast(dict[str, Any], messages[-1]["content"][-1])
    return next(
        (item_blocks[index] for index in range(through_item, -1, -1) if index in item_blocks),
        None,
    )


def _append_message(messages: list[dict[str, Any]], role: str, block: dict[str, Any]) -> None:
    if messages and messages[-1]["role"] == role:
        content = messages[-1]["content"]
        if isinstance(content, list):
            content.append(block)
        return
    messages.append({"role": role, "content": [block]})


def _stop_reason(value: object) -> StopReason:
    return {
        "end_turn": StopReason.END_TURN,
        "tool_use": StopReason.TOOL_USE,
        "max_tokens": StopReason.MAX_TOKENS,
        "model_context_window_exceeded": StopReason.MAX_TOKENS,
        "stop_sequence": StopReason.STOP_SEQUENCE,
        "refusal": StopReason.CONTENT_FILTER,
        "pause_turn": StopReason.INCOMPLETE,
    }.get(str(value), StopReason.END_TURN)


def _optional_string(value: object) -> str | None:
    return None if value is None else str(value)


def _integer(value: object, *, default: int = 0) -> int:
    return value if type(value) is int and value >= 0 else default


def _user_block(segment: UserSegment) -> dict[str, Any]:
    """Render one owner-message segment as a Messages content block."""

    attachment = segment.attachment
    if segment.kind == "text" or attachment is None or attachment.data is None:
        return {"type": "text", "text": segment.text}
    source = {
        "type": "base64",
        "media_type": attachment.part.media_type,
        "data": base64_data(attachment.data),
    }
    if segment.kind == "image":
        return {"type": "image", "source": source}
    return {"type": "document", "source": source, "title": display_name(attachment.part)}
