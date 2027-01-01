"""Resolve an explicit suffix against a refused, token-limited inline export."""

from __future__ import annotations

import json
import re
from typing import Any

from agent_core.domain.agents import Principal
from agent_core.domain.errors import ToolValidationError
from agent_core.domain.events import EventEnvelope
from agent_core.domain.messages import StopReason
from agent_core.domain.runs import Run
from agent_core.model.streaming import SECRET_VALUE
from agent_core.ports.events import EventRepository
from agent_core.tools.artifact_export import CONTENT_MEDIA_TYPES, MAX_CONTENT_BYTES, _bare_filename

_MAX_FRAGMENTS = 8


def _unique_strings(pairs: list[tuple[str, Any]]) -> dict[str, str]:
    fields = dict(pairs)
    if len(fields) != len(pairs) or not all(isinstance(v, str) for v in fields.values()):
        raise ValueError("Invalid export fields")
    return fields


def _fragment(response: EventEnvelope | None, call_id: str) -> dict[str, str] | None:
    """Only an unfinished final content string can supply text, never an action."""
    if (
        response is None
        or response.payload.get("source_erased")
        or response.payload.get("stop_reason") != StopReason.MAX_TOKENS.value
    ):
        return None
    items = response.payload.get("conversation_items")
    if not isinstance(items, list):
        return None
    calls = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("kind") == "tool_call"
        and item.get("call_id") == call_id
    ]
    if (
        len(calls) != 1
        or calls[0].get("name") != "artifact.export"
        or not calls[0].get("parse_error")
    ):
        return None
    raw = calls[0].get("raw_arguments")
    if not isinstance(raw, str) or len(raw) > MAX_CONTENT_BYTES:
        return None
    try:
        fields: dict[str, str] = json.loads(raw + '"}', object_pairs_hook=_unique_strings)
        if (
            not isinstance(fields, dict)
            or not fields.get("content")
            or next(reversed(fields)) != "content"
            or fields.keys() - {"filename", "media_type", "content", "continue_from", "path"}
            or fields.get("path")
            or fields.get("media_type") not in CONTENT_MEDIA_TYPES
            or not fields.get("filename")
            or not _bare_filename(fields["filename"])
            or len(fields["filename"]) > 1024
            or len(fields["content"].encode()) > MAX_CONTENT_BYTES
            or ("continue_from" in fields and not _valid_id(fields["continue_from"]))
        ):
            return None
        fields["filename"].encode()
        return fields
    except (ValueError, RecursionError):
        return None


def _valid_id(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


async def continuation_hint(
    events: EventRepository, run: Run, principal: Principal, before: int, call_id: str
) -> str | None:
    if not _valid_id(call_id):
        return None
    response = await events.latest_before(
        run.session_id, before, "model.response.completed", principal, run_id=run.id
    )
    if _fragment(response, call_id) is None:
        return None
    return (
        "No file was attached. The output limit cut off the content. Call artifact.export "
        f'again with the same filename and media_type, "continue_from":"{call_id}", '
        "then content containing only the missing suffix. Do not repeat the prefix."
    )


async def complete_export(
    events: EventRepository, run: Run, principal: Principal, before: int, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Rebuild from durable receipts before hashing, policy and execution."""
    result = arguments.copy()
    source = result.pop("continue_from")
    if result.get("path") or "content" not in result:
        raise ToolValidationError("A continuation requires inline content")
    pieces = [str(result["content"])]
    size = len(pieces[0].encode())
    for _ in range(_MAX_FRAGMENTS):
        if not _valid_id(source):
            break
        refusal = await events.get_by_derivation(f"tool-refusal:{run.id}:{source}", principal)
        if (
            refusal is None
            or refusal.run_id != run.id
            or refusal.session_id != run.session_id
            or refusal.payload.get("source_erased")
            or refusal.sequence >= before
            or refusal.event_type != "tool.call.failed"
            or refusal.payload.get("reason_code") != "tool.arguments_invalid"
            or refusal.payload.get("name") != "artifact.export"
            or refusal.payload.get("call_id") != source
        ):
            break
        response = await events.latest_before(
            run.session_id, refusal.sequence, "model.response.completed", principal, run_id=run.id
        )
        fragment = _fragment(response, source)
        if (
            response is None
            or fragment is None
            or fragment["filename"] != result["filename"]
            or fragment["media_type"] != result["media_type"]
        ):
            break
        size += len(fragment["content"].encode())
        if size > MAX_CONTENT_BYTES:
            break
        pieces.append(fragment["content"])
        if "continue_from" not in fragment:
            result["content"] = "".join(reversed(pieces))
            # The join can form a credential even when each stream passed inspection.
            if SECRET_VALUE.search(result["content"]):
                break
            return result
        source = fragment["continue_from"]
        before = response.sequence
    raise ToolValidationError("Invalid or unavailable export continuation")
