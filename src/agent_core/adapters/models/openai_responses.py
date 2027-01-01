"""OpenAI Responses adapter; the only module that imports the OpenAI SDK."""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, cast

import httpx
from openai import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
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
    nested,
    rendered_attachments,
    should_retry_failure_event,
    text_content,
    tool_definition,
    user_segments,
    with_internal_retries,
)
from agent_core.adapters.models.registry import OPENAI_CAPABILITY_CEILING
from agent_core.domain.messages import (
    AssistantMessage,
    ModelAttempt,
    ModelCompletedEvent,
    ModelEvent,
    ModelRequest,
    ModelUsage,
    ProviderMetadata,
    ProviderReasoningItem,
    ReasoningDeltaEvent,
    ReasoningSupport,
    ResolvedModel,
    StopReason,
    SystemMessage,
    TextDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.model.attachments import display_name
from agent_core.model.cost import price_usage
from agent_core.model.streaming import ModelStreamAccumulator, ModelStreamError
from agent_core.ports.artifacts import AttachmentResolver

_OPENAI_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
logger = logging.getLogger(__name__)


def _cache_positions(request: ModelRequest, resolved: ResolvedModel) -> list[int]:
    """Translate only supplied boundaries supported by this priced profile."""
    if (
        request.cache_hints is None
        or not resolved.capabilities.explicit_cache_control
        or resolved.pricing.cache_write_per_mtok is None
    ):
        return []
    positions: list[int] = []
    for hint in request.cache_hints.breakpoints:
        if len(positions) >= min(3, resolved.limits.max_cache_breakpoints):
            break  # implicit caching reserves the fourth write slot
        index = None
        if hint.boundary == "after_system":
            index = next(
                (
                    i
                    for i in range(len(request.conversation) - 1, -1, -1)
                    if isinstance(request.conversation[i], SystemMessage)
                ),
                None,
            )
        elif hint.boundary == "after_history_prefix":
            index = hint.through_input_item
            if index is None:
                index = hint.through_item
            if index is None:
                index = len(request.conversation) - 1
        if index is None or not 0 <= index < len(request.conversation):
            continue
        # Responses declares prompt_cache_breakpoint on input content blocks only. A
        # boundary at an assistant reply, reasoning or tool call moves back to the
        # nearest input item, so the cached prefix stops just before that output.
        while index >= 0 and not isinstance(
            request.conversation[index], (SystemMessage, UserMessage, ToolResultItem)
        ):
            index -= 1
        if index >= 0 and index not in positions:
            positions.append(index)
    return positions


def _wire_tool_name(name: str) -> str:
    if _OPENAI_TOOL_NAME.fullmatch(name):
        return name
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:31]
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
    return f"{stem}_{digest}"


def _tool_name_maps(request: ModelRequest) -> tuple[dict[str, str], dict[str, str]]:
    canonical_to_wire: dict[str, str] = {}
    wire_to_canonical: dict[str, str] = {}
    for tool in request.tools:
        wire_name = _wire_tool_name(tool.name)
        existing = wire_to_canonical.get(wire_name)
        if existing is not None and existing != tool.name:
            raise ValueError("OpenAI tool-name aliases collided")
        canonical_to_wire[tool.name] = wire_name
        wire_to_canonical[wire_name] = tool.name
    return canonical_to_wire, wire_to_canonical


class OpenAIResponsesProvider:
    """Translate official Responses stream events into the neutral contract."""

    name = "openai"
    CAPABILITY_CEILING = OPENAI_CAPABILITY_CEILING

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = "https://api.openai.com/v1",
        event_source: RawEventSource | None = None,
        client: object | None = None,
        max_internal_attempts: int = 3,
        attachment_resolver: AttachmentResolver | None = None,
    ) -> None:
        self._event_source = event_source
        self._client = client
        self._owns_client = client is None and event_source is None
        self._base_url = base_url
        self._api_key = api_key
        self._max_internal_attempts = max_internal_attempts
        self._attachment_resolver = attachment_resolver
        # Models this account may not summarize for (ADR-0144).
        self._summaries_refused: set[str] = set()
        if self._owns_client:
            if not api_key:
                raise ValueError("OpenAI provider requires its resolved credential")
            self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)

    async def _sdk_events(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        if self._client is None:
            raise RuntimeError("OpenAI client is unavailable")
        responses = cast(Any, self._client).responses
        options = dict(payload)
        cache_options = options.pop("prompt_cache_options", None)
        if cache_options is not None:
            # In the body, so every SDK release the project allows can send it.
            options["extra_body"] = {"prompt_cache_options": cache_options}
        stream = await responses.create(**options, stream=True)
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
            payload = self._request_payload(request, resolved, attachments)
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
        if resolved.model in self._summaries_refused:
            payload = _without_summary(payload)

        attempt_limit = min(
            self._max_internal_attempts,
            request.maximum_provider_attempts or self._max_internal_attempts,
        )
        internal_attempt = 0
        while internal_attempt < attempt_limit:
            internal_attempt += 1
            emitted_count = 0
            retry_stream = False
            try:
                async with aclosing(
                    self._translate(self._source(payload), request, resolved, attempt)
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
                if (
                    failure.provider_parameter == "reasoning.summary"
                    and "summary" in payload.get("reasoning", {})
                    and (
                        request.maximum_provider_attempts is None
                        or internal_attempt < request.maximum_provider_attempts
                    )
                    and emitted_count == 0
                ):
                    # OpenAI summarizes only for verified organizations. The
                    # summary is a display nicety, so ask again without it. The
                    # refusal is not a failure of the answer: it gets its own
                    # attempt, once, since the next payload has no summary.
                    attempt_limit = min(
                        attempt_limit + 1, request.maximum_provider_attempts or attempt_limit + 1
                    )
                    self._summaries_refused.add(resolved.model)
                    logger.warning(
                        "openai_reasoning_summary_refused model=%s code=%s",
                        resolved.model,
                        failure.provider_code,
                    )
                    payload = _without_summary(payload)
                    continue
                logger.warning(
                    "openai_request_rejected status=%s code=%s parameter=%s",
                    exc.status_code,
                    failure.provider_code,
                    failure.provider_parameter or "none",
                )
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
                detail="OpenAI tool-name aliases collided",
            )
            return
        sequence = 0
        accumulator = ModelStreamAccumulator()
        tool_identity: dict[int, tuple[str, str]] = {}
        reasoning_items: list[ProviderReasoningItem] = []
        response_id: str | None = None
        terminal = False

        async for raw in source:
            event_type = raw.get("type")
            response_id = _optional_string(raw.get("response_id")) or response_id
            if event_type in {"response.created", "response.in_progress"}:
                response = raw.get("response")
                if isinstance(response, dict):
                    response_id = _optional_string(response.get("id")) or response_id
            if event_type == "response.output_item.added":
                item = raw.get("item")
                if isinstance(item, dict) and item.get("type") == "function_call":
                    item_index = int(raw.get("output_index", 0))
                    call_id = str(item.get("call_id", ""))
                    provider_name = str(item.get("name", ""))
                    name = wire_to_canonical.get(provider_name, provider_name)
                    tool_identity[item_index] = (call_id, name)
                    tool_event = ToolCallDeltaEvent(
                        attempt_id=attempt.attempt_id,
                        run_id=attempt.run_id,
                        step_number=attempt.step_number,
                        sequence=sequence,
                        item_index=item_index,
                        call_id=call_id,
                        name=name,
                        arguments_delta="",
                    )
                    accumulator.add(tool_event)
                    yield tool_event
                    sequence += 1
            elif event_type == "response.output_text.delta":
                text_event = TextDeltaEvent(
                    attempt_id=attempt.attempt_id,
                    run_id=attempt.run_id,
                    step_number=attempt.step_number,
                    sequence=sequence,
                    item_index=int(raw.get("output_index", 0)),
                    text=str(raw.get("delta", "")),
                )
                accumulator.add(text_event)
                yield text_event
                sequence += 1
            elif event_type in {
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
            }:
                yield ReasoningDeltaEvent(
                    attempt_id=attempt.attempt_id,
                    run_id=attempt.run_id,
                    step_number=attempt.step_number,
                    sequence=sequence,
                    item_index=int(raw.get("output_index", 0)),
                    text=str(raw.get("delta", "")),
                    is_summary=event_type == "response.reasoning_summary_text.delta",
                )
                sequence += 1
            elif event_type == "response.function_call_arguments.delta":
                item_index = int(raw.get("output_index", 0))
                identity = tool_identity.get(item_index)
                if identity is None:
                    yield failed_event(
                        attempt=attempt,
                        provider=self.name,
                        model=resolved.model,
                        sequence=sequence,
                        category="protocol",
                        detail="function arguments arrived before the function item",
                    )
                    return
                tool_event = ToolCallDeltaEvent(
                    attempt_id=attempt.attempt_id,
                    run_id=attempt.run_id,
                    step_number=attempt.step_number,
                    sequence=sequence,
                    item_index=item_index,
                    call_id=identity[0],
                    name=identity[1],
                    arguments_delta=str(raw.get("delta", "")),
                )
                accumulator.add(tool_event)
                yield tool_event
                sequence += 1
            elif event_type == "response.output_item.done":
                item = raw.get("item")
                if isinstance(item, dict) and item.get("type") == "reasoning":
                    opaque = {
                        key: item[key]
                        for key in ("id", "type", "encrypted_content", "status")
                        if key in item
                    }
                    # Responses requires this array when the reasoning item is
                    # replayed as input. A summary streams for display only and
                    # is never persisted (ADR-0144), so the field stays empty.
                    opaque["summary"] = []
                    if response_id is not None:
                        opaque["response_id"] = response_id
                    if opaque:
                        reasoning_items.append(
                            ProviderReasoningItem(
                                item_index=int(raw.get("output_index", 0)),
                                provider=self.name,
                                provider_payload=opaque,
                            )
                        )
            elif event_type in {"response.completed", "response.incomplete"}:
                response = raw.get("response")
                if not isinstance(response, dict):
                    response = {}
                response_id = _optional_string(response.get("id")) or response_id
                if response_id is not None:
                    for reasoning_item in reasoning_items:
                        reasoning_item.provider_payload.setdefault("response_id", response_id)
                usage = self._usage(response, resolved)
                stop_reason = self._stop_reason(response, accumulator)
                metadata = ProviderMetadata(
                    provider_api="responses",
                    response_id=response_id,
                    request_id=_optional_string(
                        raw.get("request_id") or response.get("request_id")
                    ),
                    resolved_model=_optional_string(response.get("model")),
                    previous_response_id=_optional_string(payload_previous_id(request)),
                    cache_breakpoints_sent=len(_cache_positions(request, resolved)),
                    cache_breakpoints_dropped=len(
                        [] if request.cache_hints is None else request.cache_hints.breakpoints
                    )
                    - len(_cache_positions(request, resolved)),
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
                )
                return
            elif event_type in {"response.failed", "error"}:
                body = raw.get("response")
                if not isinstance(body, dict):
                    body = raw
                failure = classify_provider_failure(
                    body,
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
                terminal = True
                return
        if not terminal:
            yield failed_event(
                attempt=attempt,
                provider=self.name,
                model=resolved.model,
                sequence=sequence,
                category="protocol",
                provider_code="missing_terminal_event",
                detail="Responses stream ended without a terminal event",
            )

    @staticmethod
    def _usage(response: dict[str, Any], resolved: ResolvedModel) -> ModelUsage:
        usage = response.get("usage")
        if not isinstance(usage, dict):
            usage = {}

        def count(*path: str) -> int:
            # The SDK dumps a count it did not receive as None, not as a missing key.
            return max(0, int(nested(usage, *path, default=0) or 0))

        input_tokens = count("input_tokens")
        cached_input_tokens = min(input_tokens, count("input_tokens_details", "cached_tokens"))
        cache_write_input_tokens = min(
            input_tokens - cached_input_tokens,
            count("input_tokens_details", "cache_write_tokens"),
        )
        output_tokens = count("output_tokens")
        reasoning_tokens = min(output_tokens, count("output_tokens_details", "reasoning_tokens"))
        normalized = ModelUsage(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_input_tokens=cache_write_input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            provider="openai",
            model=resolved.model,
        )
        return price_usage(normalized, resolved.pricing)

    @staticmethod
    def _stop_reason(response: dict[str, Any], accumulator: ModelStreamAccumulator) -> StopReason:
        status = response.get("status")
        if status == "incomplete":
            reason = nested(response, "incomplete_details", "reason")
            return StopReason.MAX_TOKENS if reason == "max_output_tokens" else StopReason.INCOMPLETE
        if status in {"failed", "cancelled"}:
            return StopReason.CANCELLED if status == "cancelled" else StopReason.INCOMPLETE
        if accumulator.tools:
            return StopReason.TOOL_USE
        return StopReason.END_TURN

    @staticmethod
    def _request_payload(
        request: ModelRequest,
        resolved: ResolvedModel,
        attachments: RenderedAttachments | None = None,
    ) -> dict[str, Any]:
        """Encode verified tool images as Responses function-call output."""
        from agent_core.model.streaming import validate_conversation_pairing

        validate_conversation_pairing(request.conversation)
        canonical_to_wire, _ = _tool_name_maps(request)
        inputs: list[dict[str, Any]] = []
        for item_index, item in enumerate(request.conversation):
            if isinstance(item, UserMessage) and has_attachment_parts(item):
                inputs.append(
                    {
                        "role": "user",
                        "content": _user_content(
                            user_segments(item_index, item, attachments or {})
                        ),
                    }
                )
            elif isinstance(item, (SystemMessage, UserMessage, AssistantMessage)):
                inputs.append(
                    {
                        "role": item.kind,
                        "content": text_content(item.content),
                    }
                )
            elif isinstance(item, ToolCallItem):
                inputs.append(
                    {
                        "type": "function_call",
                        "call_id": item.call_id,
                        "name": canonical_to_wire.get(item.name, _wire_tool_name(item.name)),
                        "arguments": item.raw_arguments,
                    }
                )
            elif isinstance(item, ToolResultItem):
                segments = (
                    user_segments(item_index, item, attachments or {})
                    if any((item_index, j) in (attachments or {}) for j in range(len(item.content)))
                    else []
                )
                inputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": item.call_id,
                        "output": _user_content(segments)
                        if segments
                        else text_content(item.content),
                    }
                )
            elif isinstance(item, ProviderReasoningItem):
                if item.provider != "openai":
                    raise ModelStreamError("reasoning continuation belongs to another provider")
                provider_payload: dict[str, Any] = {
                    key: item.provider_payload[key]
                    for key in ("id", "type", "encrypted_content", "summary")
                    if key in item.provider_payload
                }
                inputs.append(provider_payload)
        tool_definitions: list[dict[str, Any]] = []
        for tool in request.tools:
            definition = tool_definition(tool)
            definition["name"] = canonical_to_wire[tool.name]
            definition["strict"] = False
            tool_definitions.append(definition)
        payload: dict[str, Any] = {
            "model": resolved.model,
            "input": inputs,
            "tools": tool_definitions,
            "store": False,
            "timeout": request.timeout_seconds,
        }
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
        if request.cache_hints is not None and request.cache_hints.session_key is not None:
            payload["prompt_cache_key"] = request.cache_hints.session_key
        positions = _cache_positions(request, resolved)
        for index in positions:
            wire_item = inputs[index]
            field = "output" if wire_item.get("type") == "function_call_output" else "content"
            content = wire_item[field]
            if isinstance(content, str):
                content = [
                    {
                        "type": "output_text"
                        if wire_item.get("role") == "assistant"
                        else "input_text",
                        "text": content,
                    }
                ]
                wire_item[field] = content
            content[-1]["prompt_cache_breakpoint"] = {"mode": "explicit"}
        if positions:
            payload["prompt_cache_options"] = {"mode": "implicit"}
        if request.maximum_output_tokens is not None:
            payload["max_output_tokens"] = min(
                request.maximum_output_tokens, resolved.limits.max_output_tokens
            )
        if request.response_schema is not None:
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "agent_response",
                    "strict": True,
                    "schema": request.response_schema,
                }
            }
        if resolved.capabilities.reasoning is ReasoningSupport.NATIVE:
            reasoning: dict[str, str] = {}
            if request.reasoning_effort is not None:
                reasoning["effort"] = request.reasoning_effort.value
            if request.reasoning_summary:
                reasoning["summary"] = "auto"
            if reasoning:
                payload["reasoning"] = reasoning
        return payload

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await cast(Any, self._client).close()


def _without_summary(payload: dict[str, Any]) -> dict[str, Any]:
    reasoning = {
        key: value for key, value in payload.get("reasoning", {}).items() if key != "summary"
    }
    stripped = {key: value for key, value in payload.items() if key != "reasoning"}
    if reasoning:
        stripped["reasoning"] = reasoning
    return stripped


def _optional_string(value: object) -> str | None:
    return None if value is None else str(value)


def payload_previous_id(request: ModelRequest) -> str | None:
    for item in reversed(request.conversation):
        if isinstance(item, ProviderReasoningItem) and item.provider == "openai":
            value = item.provider_payload.get("response_id")
            if value is not None:
                return str(value)
    return None


def _user_content(segments: list[UserSegment]) -> list[dict[str, Any]]:
    """Render an owner message with attachments as Responses input content."""

    content: list[dict[str, Any]] = []
    for segment in segments:
        attachment = segment.attachment
        if segment.kind == "text" or attachment is None or attachment.data is None:
            content.append({"type": "input_text", "text": segment.text})
        elif segment.kind == "image":
            detail = getattr(attachment.part, "detail", "auto")
            content.append(
                {
                    "type": "input_image",
                    "image_url": (
                        f"data:{attachment.part.media_type};base64,{base64_data(attachment.data)}"
                    ),
                    "detail": detail if detail in {"low", "high"} else "auto",
                }
            )
        else:
            content.append(
                {
                    "type": "input_file",
                    "filename": display_name(attachment.part),
                    "file_data": f"data:application/pdf;base64,{base64_data(attachment.data)}",
                }
            )
    return content
