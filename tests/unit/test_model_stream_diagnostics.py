"""Credential refusals identify their surface without recording its contents."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest

from agent_core.domain.messages import (
    AssistantMessage,
    ModelEvent,
    ModelFailedEvent,
    ModelPermanentError,
    ProviderReasoningItem,
    ReasoningDeltaEvent,
    TextPart,
)
from agent_core.model.streaming import ModelStreamError, validated_stream
from tests.gates.test_model_m3 import ATTEMPT_ID, completed, source, text, tool


async def rejected(event: ModelEvent) -> ModelStreamError:
    """Collect one event and return only its expected normalized-stream rejection."""

    async def source() -> AsyncIterator[ModelEvent]:
        """Yield the supplied synthetic event without contacting a provider."""
        yield event

    with pytest.raises(ModelStreamError, match="credential-shaped") as caught:
        async for _ in validated_stream(source()):
            pytest.fail("A rejected event escaped the validator")
    return caught.value


@pytest.mark.parametrize(
    "status",
    [
        "unchanged from the previous month.",
        "unchanged.",
        "supported by several announcements.",
        "strengthened by repeat deployments.",
        "downgraded from high priority.",
        "retained as a separate category.",
    ],
)
async def test_watchlist_status_survives_text_deltas_and_the_assembled_turn(status: str) -> None:
    """The assembled category and its ordinary status must reach the caller intact."""
    heading = "Agent runtime security and authorization: "
    terminal = completed(2)
    terminal.turn.assistant_messages = [AssistantMessage(content=[TextPart(text=heading + status)])]
    events: list[ModelEvent] = [text(0, 0, heading), text(1, 0, status), terminal]
    assert [event async for event in validated_stream(source(*events))] == events
    assert terminal.turn.assistant_messages[0].content == [TextPart(text=heading + status)]
    whole: list[ModelEvent] = [text(0, 0, heading + status), completed(1)]
    assert [event async for event in validated_stream(source(*whole))] == whole


@pytest.mark.parametrize(
    "suffix",
    [
        "Authorization: unchanged",
        "security and authorization=" + "synthetic123456",
        "security and authorization: " + "synthetic123456",
        "security and authorization: unchanged" + "-synthetic123456",
        "security and authorization: Bearer " + "synthetic123456",
        "security and authorization: Basic " + "c3ludGhldGlj",
        "security and authorization: unchanged from November. Authorization=" + "synthetic123456",
    ],
)
async def test_watchlist_prose_does_not_exempt_credential_values(suffix: str) -> None:
    """True headers, assignments, opaque values and later matches still fail closed."""
    terminal = completed(0)
    terminal.turn.assistant_messages = [AssistantMessage(content=[TextPart(text=suffix)])]
    error = await rejected(terminal)
    assert error.diagnostic_details["protocol_detector"] == "authorization"


async def test_report_status_only_disambiguates_visible_assistant_text() -> None:
    """The same text in a tool argument or provider error retains the strict check."""
    prose = "Security and authorization: unchanged from last month."
    argument = tool(0, 0).model_copy(update={"arguments_delta": prose})
    assert (await rejected(argument)).diagnostic_details["protocol_field_path"] == "arguments_delta"
    partial = completed(0)
    partial.turn.assistant_messages = [AssistantMessage(content=[TextPart(text=prose)])]
    event = ModelFailedEvent(
        **partial.model_dump(include={"attempt_id", "run_id", "step_number", "sequence"}),
        error=ModelPermanentError(
            provider="anthropic", model="test", attempt_id=ATTEMPT_ID, message="safe failure"
        ),
        partial_turn=partial.turn,
    )
    assert [row async for row in validated_stream(source(event))] == [event]
    event.error.message = prose
    assert (await rejected(event)).diagnostic_details["protocol_field_path"] == "error.message"


@pytest.mark.parametrize(
    ("value", "detector"),
    [
        ("sk-" + "synthetic123456", "provider_key"),
        ("Bearer " + "synthetic123456", "bearer"),
        ("Authorization=" + "synthetic123456", "authorization"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private_key"),
    ],
)
async def test_credential_failure_names_only_fixed_diagnostic_labels(
    value: str,
    detector: str,
) -> None:
    """Verify that credential failure names only fixed diagnostic labels."""
    error = await rejected(text(0, 0, value))
    assert getattr(error, "diagnostic_details", {}) == {
        "protocol_event_kind": "text_delta",
        "protocol_field_path": "text",
        "protocol_detector": detector,
    }
    assert value not in str(error)
    assert value not in json.dumps(error.diagnostic_details)


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize(
    ("provider", "payload_type", "field", "expected_field"),
    [
        ("openai", "reasoning", "encrypted_content", "encrypted_content"),
        ("anthropic", "thinking", "signature", "signature"),
        ("anthropic", "redacted_thinking", "data", "data"),
        ("unknown", "reasoning", "encrypted_content", "<value>"),
        ("openai", "unknown", "encrypted_content", "<value>"),
        ("openai", "reasoning", "private-field-name", "<value>"),
    ],
)
async def test_opaque_payload_is_still_rejected_with_a_safe_field_label(
    failed: bool,
    provider: str,
    payload_type: str,
    field: str,
    expected_field: str,
) -> None:
    """Verify that opaque payload is still rejected with a safe field label."""
    terminal = completed(0)
    value = "ciphertext-prefix-sk-" + "synthetic123456"
    terminal.turn.provider_reasoning_items.append(
        ProviderReasoningItem(
            item_index=0,
            provider=provider,
            provider_payload={"type": payload_type, field: value},
        )
    )
    event: ModelEvent = terminal
    prefix = "turn"
    if failed:
        event = ModelFailedEvent(
            **terminal.model_dump(include={"attempt_id", "run_id", "step_number", "sequence"}),
            error=ModelPermanentError(
                provider="openai",
                model="test",
                attempt_id=ATTEMPT_ID,
                message="safe failure",
            ),
            partial_turn=terminal.turn,
        )
        prefix = "partial_turn"
    error = await rejected(event)
    assert getattr(error, "diagnostic_details", {}) == {
        "protocol_event_kind": "failed" if failed else "completed",
        "protocol_field_path": (
            f"{prefix}.provider_reasoning_items.[].provider_payload.{expected_field}"
        ),
        "protocol_detector": "provider_key",
    }
    assert value not in json.dumps(error.diagnostic_details)
    assert "private-field-name" not in json.dumps(error.diagnostic_details)


@pytest.mark.parametrize("in_key", [False, True])
async def test_arbitrary_mapping_keys_and_nested_values_never_enter_diagnostics(
    in_key: bool,
) -> None:
    """Verify that arbitrary mapping keys and nested values never enter diagnostics."""
    event = completed(0)
    value = "sk-" + "synthetic123456"
    event.turn.provider_reasoning_items.append(
        ProviderReasoningItem(
            item_index=0,
            provider="openai",
            provider_payload={value: "safe"}
            if in_key
            else {"private-field-name": {"secret-name": value}},
        )
    )
    error = await rejected(event)
    suffix = "<key>" if in_key else "<value>.<value>"
    assert getattr(error, "diagnostic_details", {}).get("protocol_field_path") == (
        "turn.provider_reasoning_items.[].provider_payload." + suffix
    )
    diagnostic = json.dumps(error.diagnostic_details)
    assert all(part not in diagnostic for part in [value, "private-field-name", "secret-name"])


async def test_tool_argument_diagnostic_does_not_parse_or_publish_argument_keys() -> None:
    """Verify that tool argument diagnostic does not parse or publish argument keys."""
    event = tool(0, 0).model_copy(
        update={"arguments_delta": '{"private-name":"sk-' + 'synthetic123456"}'}
    )
    error = await rejected(event)
    assert getattr(error, "diagnostic_details", {}) == {
        "protocol_event_kind": "tool_call_delta",
        "protocol_field_path": "arguments_delta",
        "protocol_detector": "provider_key",
    }


@pytest.mark.parametrize(
    "field", ["protocol_event_kind", "protocol_field_path", "protocol_detector"]
)
def test_malformed_diagnostic_labels_are_dropped_before_persistence(field: str) -> None:
    """Verify that malformed diagnostic labels are dropped before persistence."""
    details = {
        "protocol_event_kind": "completed",
        "protocol_field_path": (
            "turn.provider_reasoning_items.[].provider_payload.encrypted_content"
        ),
        "protocol_detector": "provider_key",
    }
    details[field] = "sk-" + "synthetic123456"
    error = ModelStreamError("safe refusal", diagnostic_details=details)
    assert error.diagnostic_details == {}


async def test_reasoning_display_remains_scanned_without_retaining_reasoning() -> None:
    """Verify that reasoning display remains scanned without retaining reasoning."""
    event = ReasoningDeltaEvent(
        **text(0, 0, "sk-" + "synthetic123456").model_dump(exclude={"kind"}), is_summary=True
    )
    error = await rejected(event)
    assert error.diagnostic_details == {
        "protocol_event_kind": "reasoning_delta",
        "protocol_field_path": "text",
        "protocol_detector": "provider_key",
    }


async def test_failed_event_error_is_still_scanned() -> None:
    """Verify that failed event error is still scanned."""
    event = ModelFailedEvent(
        **completed(0).model_dump(include={"attempt_id", "run_id", "step_number", "sequence"}),
        error=ModelPermanentError(
            provider="openai",
            model="test",
            attempt_id=ATTEMPT_ID,
            message="sk-" + "synthetic123456",
        ),
    )
    error = await rejected(event)
    assert error.diagnostic_details == {
        "protocol_event_kind": "failed",
        "protocol_field_path": "error.message",
        "protocol_detector": "provider_key",
    }


@pytest.mark.parametrize("split", ["Security and ", "Security and authorization: unchanged"])
async def test_authorization_status_is_independent_of_chunk_boundaries(split: str) -> None:
    """Provider chunking preserves the same visible prose and event sequence."""
    sentence = "Security and authorization: unchanged from last month."
    events: list[ModelEvent] = [text(0, 0, split), text(1, 0, sentence[len(split) :]), completed(2)]
    assert [event async for event in validated_stream(source(*events))] == events


async def test_status_split_at_each_character_keeps_the_original_events() -> None:
    sentence = "Security and authorization: strengthened by independent checks."
    events: list[ModelEvent] = [text(i, 0, char) for i, char in enumerate(sentence)]
    events.append(completed(len(events)))
    assert [event async for event in validated_stream(source(*events))] == events


async def test_unfinished_status_cannot_borrow_words_from_another_item() -> None:
    ambiguous = text(0, 0, "Security and authorization: unchanged")
    events: list[ModelEvent] = [ambiguous, text(1, 1, " from last month."), completed(2)]
    with pytest.raises(ModelStreamError, match="credential-shaped"):
        async for _ in validated_stream(source(*events)):
            pytest.fail("The ambiguous heading was delivered before its item qualified it")
