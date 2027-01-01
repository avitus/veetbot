"""Select whole, answered batches while retaining all steering and the newest exchange."""

from __future__ import annotations

from agent_core.domain.errors import ContextOverflow
from agent_core.domain.messages import (
    AssistantMessage,
    ConversationItem,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.runs import ActiveCompaction, RunCheckpoint

ACTIVE_PRESSURE = "active_exchanges_require_compaction"
SUMMARY_ALLOWANCE = 1200


def completed_prefix(checkpoint: RunCheckpoint, seed: int) -> list[ConversationItem]:
    """Rebuild from originals each time. Never summarize an earlier summary."""
    if checkpoint.pending_tool_calls or checkpoint.pending_approval_ids:
        return []
    items = checkpoint.conversation
    start = next(
        (
            i
            for i, item in enumerate(items)
            if isinstance(item, UserMessage) and item.source_event_sequence == seed
        ),
        None,
    )
    if start is None:
        return []
    ends: list[int] = []
    i = start + 1
    while i < len(items):
        if isinstance(items[i], UserMessage):
            i += 1
            continue
        while i < len(items) and isinstance(items[i], AssistantMessage):
            i += 1
        calls: set[str] = set()
        while i < len(items) and isinstance(call := items[i], ToolCallItem):
            if call.call_id in calls:
                return []
            calls.add(call.call_id)
            i += 1
        if not calls:
            return []
        while i < len(items) and isinstance(result := items[i], ToolResultItem):
            if (
                result.call_id not in calls
                or result.source_event_sequence is None
                or result.source_event_sequence <= seed
            ):
                return []
            calls.remove(result.call_id)
            i += 1
        if calls:
            return []
        ends.append(i)
    if len(ends) < 2:
        return []
    end = ends[-2]
    previous = checkpoint.active_compaction
    if previous and items[end - 1].source_event_sequence == previous.through_result:
        return []
    return [item for item in items[start + 1 : end] if not isinstance(item, UserMessage)]


def active_view(
    items: list[ConversationItem], compacted: ActiveCompaction | None
) -> list[ConversationItem]:
    if compacted is None:
        return items
    for i, item in enumerate(items):
        if (
            isinstance(item, ToolResultItem)
            and item.source_event_sequence == compacted.through_result
        ):
            return [x for x in items[:i] if isinstance(x, UserMessage)] + items[i + 1 :]
    raise ContextOverflow("missing active compaction boundary")
