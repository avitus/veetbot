"""Bounded structured compaction with provenance and untrusted-span elision."""

from __future__ import annotations

from typing import assert_never

from agent_core.context.active_history import (
    ACTIVE_PRESSURE,
    SUMMARY_ALLOWANCE,
    active_view,
    completed_prefix,
)
from agent_core.context.history import select_history
from agent_core.domain.context import CompactionResult, ContextBudget
from agent_core.domain.errors import ContextOverflow
from agent_core.domain.messages import (
    AssistantMessage,
    ConversationItem,
    FileReferencePart,
    ImageReferencePart,
    ProviderReasoningItem,
    SystemMessage,
    TextPart,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.policies import TrustLevel
from agent_core.domain.provenance import ElidedSpan
from agent_core.domain.runs import ActiveCompaction, RunCheckpoint
from agent_core.ports.context import Summarize, TokenEstimator

COMPACTOR_VERSION = "structured-extractive@2"
SUMMARY_VERSION = "model-summary@1"


def _trust(item: ConversationItem) -> TrustLevel:
    if isinstance(item, (SystemMessage, UserMessage, AssistantMessage, ToolResultItem)):
        return item.trust
    if isinstance(item, ProviderReasoningItem):
        return item.trust_level
    if isinstance(item, ToolCallItem):
        return TrustLevel.EXTERNAL_UNTRUSTED
    assert_never(item)


def _sequence(item: ConversationItem) -> int | None:
    return getattr(item, "source_event_sequence", None)


def _text(item: ConversationItem) -> str:
    if not isinstance(item, (UserMessage, AssistantMessage, ToolResultItem)):
        return ""
    return "\n".join(part.text for part in item.content if isinstance(part, TextPart))


def _artifact(item: ConversationItem) -> str | None:
    if not isinstance(item, (UserMessage, AssistantMessage, ToolResultItem)):
        return None
    for part in item.content:
        if isinstance(part, (FileReferencePart, ImageReferencePart)):
            return f"artifact:{part.artifact_id}"
    return None


def _evidence(items: list[ConversationItem], checkpoint: RunCheckpoint) -> list[str]:
    """Only trusted text and structural receipts. Never copy arguments or provider IDs."""
    names = {
        item.call_id: item.name
        for item in items
        if isinstance(item, ToolCallItem) and item.name in checkpoint.pinned_tool_names
    }
    rows = []
    for item in items:
        sequence = _sequence(item)
        if sequence is None:
            continue
        if isinstance(item, UserMessage) and item.trust is TrustLevel.USER:
            rows.append(f"Owner event {sequence}: {_text(item)[:2400]}")
        if isinstance(item, ToolResultItem):
            status = "error" if item.is_error else "returned"
            text = f"[elided: {item.trust.value}, {_artifact(item) or f'event:{sequence}'}]"
            if item.trust is TrustLevel.INTERNAL_TOOL and not item.memory_recall:
                parts = item.context_content if item.context_content is not None else item.content
                text = " ".join(p.text for p in parts if isinstance(p, TextPart))[:1200]
            rows.append(f"Event {sequence} {names.get(item.call_id, 'tool')} {status}: {text}")
    return rows


async def _summary(
    items: list[ConversationItem], checkpoint: RunCheckpoint, summarize: Summarize | None
) -> tuple[str, str]:
    rows = _evidence(items, checkpoint)
    # Include the first goal and recent progress within a bounded input.
    selected: list[str] = []
    remaining = 16_000
    for row in [*rows[:1], *reversed(rows[1:])]:
        size = len(row.encode()) + 1
        if size > remaining:
            break
        selected.append(row)
        remaining -= size
    evidence = "\n".join([*selected[:1], *reversed(selected[1:])])
    if evidence and summarize:
        generated = await summarize(evidence)
        if generated:
            return generated, SUMMARY_VERSION
    if len(evidence) > 1000:
        evidence = evidence[:500] + " … " + evidence[-500:]
    return evidence or "No trusted text. See the original events.", COMPACTOR_VERSION


class StructuredCompactor:
    def __init__(self, estimator: TokenEstimator, *, maximum_depth: int = 2) -> None:
        self._estimator = estimator
        self._maximum_depth = maximum_depth

    async def compact(
        self,
        checkpoint: RunCheckpoint,
        budget: ContextBudget,
        reason: str,
        *,
        summarize: Summarize | None = None,
    ) -> tuple[RunCheckpoint, CompactionResult]:
        if reason == ACTIVE_PRESSURE:
            return await self._active(checkpoint, summarize)
        depth = checkpoint.summary_depth + 1
        if depth > self._maximum_depth:
            raise ContextOverflow("context summary depth cap reached")
        items = checkpoint.conversation
        if not items:
            raise ContextOverflow("context pressure has no history to compact")
        raw_model_id = checkpoint.budget_state.get("context_model_id")
        if not isinstance(raw_model_id, str) or not raw_model_id:
            raise ContextOverflow("checkpoint has no context model identifier")
        model_id = raw_model_id
        tokens_before = self._estimator.estimate(items, model_id)
        raw_seed = checkpoint.budget_state.get("context_seed_event_sequence")
        if not isinstance(raw_seed, int) or isinstance(raw_seed, bool) or raw_seed <= 0:
            raise ContextOverflow("checkpoint has no context seed event sequence")
        seed_sequence = raw_seed

        def is_boundary(item: ConversationItem) -> bool:
            sequence = _sequence(item)
            if sequence is None:
                return True
            return seed_sequence is not None and sequence >= seed_sequence

        compactable_end = next(
            (index for index, item in enumerate(items) if is_boundary(item)),
            len(items),
        )
        compactable_items = items[:compactable_end]
        if not compactable_items:
            raise ContextOverflow("context pressure has no inactive history to compact")
        # Allow for the handoff and its envelope before choosing the suffix.
        # The final depth must cover all remaining raw history. A later tool
        # batch can then grow without forcing a forbidden third history merge.
        history_limit = budget.history_tokens
        if summarize:
            history_limit = (
                max(0, history_limit - SUMMARY_ALLOWANCE) if depth < self._maximum_depth else 0
            )
        cut = select_history(
            compactable_items,
            checkpoint.replaced_through_sequence,
            history_limit,
            self._estimator,
            model_id,
        )
        if cut <= 0:
            raise ContextOverflow("history pressure could not identify a compactable prefix")
        compacted = list(items[:cut])
        assert all(_sequence(item) is not None for item in compacted)

        source_ids = set(checkpoint.summary_source_event_ids)
        elided = [item.model_copy(deep=True) for item in checkpoint.summary_elided]
        for item in compacted:
            sequence = _sequence(item)
            assert sequence is not None
            source_ids.add(sequence)
            trust = _trust(item)
            raw_text = _text(item)
            if trust not in {TrustLevel.INTERNAL_TOOL, TrustLevel.USER}:
                span = ElidedSpan(
                    item_id=(
                        item.call_id
                        if isinstance(item, ToolResultItem)
                        else f"{item.kind}:event:{sequence}"
                    ),
                    trust_level=trust,
                    byte_length=len(raw_text.encode("utf-8")),
                    artifact_ref=_artifact(item),
                    event_id=sequence,
                )
                elided.append(span)
        text, version = await _summary(compacted, checkpoint, summarize)
        previous = checkpoint.compacted_summary or ""
        header = f"Earlier history ({len(source_ids)} events, {len(elided)} elided)"
        summary = f"{previous}\n{header}: {text}".strip()
        summary_item = UserMessage(
            content=[TextPart(text=summary)],
            trust=TrustLevel.EXTERNAL_UNTRUSTED,
            principal_id=None,
        )
        replaced = max(source_ids, default=checkpoint.replaced_through_sequence)
        result = CompactionResult(
            summary=summary,
            source_event_ids=tuple(sorted(source_ids)),
            elided=tuple(elided),
            replaced_through_sequence=replaced,
            depth=depth,
            tokens_before=tokens_before,
            tokens_after=self._estimator.estimate(items[cut:], model_id)
            + self._estimator.estimate([summary_item], model_id),
            compactor_version=version,
        )
        updated = checkpoint.model_copy(
            update={
                "conversation": [item.model_copy(deep=True) for item in items[cut:]],
                "compacted_summary": summary,
                "summary_source_event_ids": list(result.source_event_ids),
                "summary_elided": [item.model_copy(deep=True) for item in result.elided],
                "replaced_through_sequence": result.replaced_through_sequence,
                "summary_depth": result.depth,
                "compactor_version": result.compactor_version,
            },
            deep=True,
        )
        return updated, result

    async def _active(
        self, checkpoint: RunCheckpoint, summarize: Summarize | None
    ) -> tuple[RunCheckpoint, CompactionResult]:
        seed = checkpoint.budget_state["context_seed_event_sequence"]
        model_id = checkpoint.budget_state["context_model_id"]
        prefix = completed_prefix(checkpoint, seed)
        if not prefix:
            raise ContextOverflow("no completed exchanges to compact")
        ids = tuple(
            item.source_event_sequence
            for item in prefix
            if isinstance(item, ToolResultItem) and item.source_event_sequence is not None
        )
        text, version = await _summary(prefix, checkpoint, summarize)
        summary = (
            f"Earlier work ({len(ids)} tool results through event {ids[-1]}). "
            f"Do not repeat completed actions. {text}"
        )
        progress = ActiveCompaction(
            through_result=ids[-1], summary=summary, source_event_ids=ids, version=version
        )
        active = [
            item
            for item in checkpoint.conversation
            if item.source_event_sequence is None or item.source_event_sequence >= seed
        ]

        def tokens(state: ActiveCompaction | None) -> int:
            visible = active_view(active, state)
            if state:
                visible = [UserMessage(content=[TextPart(text=state.summary)]), *visible]
            return self._estimator.estimate(visible, model_id)

        result = CompactionResult(
            summary=summary,
            source_event_ids=ids,
            elided=(),
            replaced_through_sequence=checkpoint.replaced_through_sequence,
            depth=1,
            tokens_before=tokens(checkpoint.active_compaction),
            tokens_after=tokens(progress),
            compactor_version=version,
        )
        return checkpoint.model_copy(update={"active_compaction": progress}, deep=True), result
