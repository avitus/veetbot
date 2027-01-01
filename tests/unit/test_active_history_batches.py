"""Which finished work of the current run a progress summary may replace.

context-engine.md ("Long-running tool loops", ADR-0407): the latest tool
exchange and every user message, steering included, stay in context; only
whole earlier batches with recorded results are eligible; a refresh reads the
original receipts again and never the previous summary. Anything the selector
cannot prove whole is left alone, so these pin each refusal on its own.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from agent_core.context.active_history import active_view, completed_prefix
from agent_core.domain.errors import ContextOverflow
from agent_core.domain.messages import (
    AssistantMessage,
    ConversationItem,
    TextPart,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.runs import ActiveCompaction, RunCheckpoint, RunStatus
from tests.contract.support import NOW, RUN_ID

SEED = 3


def _user(sequence: int, text: str = "Compute the sequence.") -> UserMessage:
    return UserMessage(content=[TextPart(text=text)], source_event_sequence=sequence)


def _assistant(sequence: int) -> AssistantMessage:
    return AssistantMessage(content=[TextPart(text="Working.")], source_event_sequence=sequence)


def _call(call_id: str, sequence: int) -> ToolCallItem:
    return ToolCallItem(
        call_id=call_id,
        item_index=0,
        name="math.calculate",
        arguments={},
        raw_arguments="{}",
        source_event_sequence=sequence,
    )


def _result(call_id: str, sequence: int | None) -> ToolResultItem:
    return ToolResultItem(
        call_id=call_id, content=[TextPart(text="done")], source_event_sequence=sequence
    )


def _batch(call_id: str, first: int) -> list[ConversationItem]:
    """One assistant turn, its single tool call and that call's recorded result."""
    return [_assistant(first), _call(call_id, first + 1), _result(call_id, first + 2)]


def _history() -> list[ConversationItem]:
    """An earlier run's exchange, ahead of the current run's seed message."""
    return [_user(1, "Earlier question."), _assistant(2)]


def _checkpoint(conversation: list[ConversationItem], **changes: Any) -> RunCheckpoint:
    return RunCheckpoint(
        run_id=RUN_ID,
        version=1,
        status=RunStatus.RUNNING,
        conversation=conversation,
        created_at=NOW,
        **changes,
    )


def _compaction(through_result: int) -> ActiveCompaction:
    return ActiveCompaction(
        through_result=through_result,
        summary="Recorded arithmetic progress.",
        source_event_ids=(through_result,),
        version="compactor@test",
    )


def test_every_whole_batch_but_the_newest_is_eligible() -> None:
    first, second, newest = _batch("a", 4), _batch("b", 7), _batch("c", 10)
    conversation = [*_history(), _user(SEED), *first, *second, *newest]

    assert completed_prefix(_checkpoint(conversation), SEED) == [*first, *second]


def test_steering_between_batches_stays_out_of_the_summarized_span() -> None:
    first, second, newest = _batch("a", 4), _batch("b", 8), _batch("c", 11)
    steering = _user(7, "Keep the results private.")
    conversation = [_user(SEED), *first, steering, *second, *newest]

    eligible = completed_prefix(_checkpoint(conversation), SEED)

    assert eligible == [*first, *second]
    assert steering not in eligible


def test_a_batch_of_parallel_calls_is_whole_once_every_call_has_its_result() -> None:
    parallel: list[ConversationItem] = [
        _assistant(4),
        _call("a", 5),
        _call("b", 6),
        _result("b", 7),
        _result("a", 8),
    ]
    conversation = [_user(SEED), *parallel, *_batch("c", 9)]

    assert completed_prefix(_checkpoint(conversation), SEED) == parallel


@pytest.mark.parametrize(
    "case",
    [
        "one-batch",
        "pending-tool-call",
        "pending-approval",
        "seed-absent",
        "duplicate-call",
        "unanswered-call",
        "foreign-result",
        "unrecorded-result",
        "result-before-seed",
        "prose-without-a-call",
    ],
)
def test_work_that_is_not_provably_whole_is_left_alone(case: str) -> None:
    conversation: list[ConversationItem] = [_user(SEED), *_batch("a", 4), *_batch("b", 7)]
    assert completed_prefix(_checkpoint(conversation), SEED) == _batch("a", 4)
    changes: dict[str, Any] = {}
    seed = SEED
    if case == "one-batch":
        # The newest exchange always stays, so one finished batch offers nothing.
        conversation = conversation[:4]
    elif case == "pending-tool-call":
        changes["pending_tool_calls"] = [{"call_id": "c"}]
    elif case == "pending-approval":
        changes["pending_approval_ids"] = [UUID(int=1)]
    elif case == "seed-absent":
        seed = 99
    elif case == "duplicate-call":
        conversation[5:5] = [_call("b", 8)]
    elif case == "unanswered-call":
        conversation[5:5] = [_call("z", 6)]
    elif case == "foreign-result":
        conversation[3] = _result("z", 6)
    elif case == "unrecorded-result":
        conversation[3] = _result("a", None)
    elif case == "result-before-seed":
        conversation[3] = _result("a", SEED)
    else:
        conversation[4:4] = [_assistant(7), _user(7, "Steer.")]

    assert completed_prefix(_checkpoint(conversation, **changes), seed) == []


def test_a_refresh_waits_for_a_new_batch_and_then_rereads_the_originals() -> None:
    first, second, newest = _batch("a", 4), _batch("b", 7), _batch("c", 10)
    conversation = [_user(SEED), *first, *second]
    compacted = _compaction(through_result=6)

    # Nothing finished since the recorded boundary: the only eligible span is
    # the one the previous summary already covers.
    assert completed_prefix(_checkpoint(conversation, active_compaction=compacted), SEED) == []

    # A further batch moves the boundary, and the refresh is built from the
    # original receipts of both batches, not from the earlier summary.
    grown = _checkpoint([*conversation, *newest], active_compaction=compacted)
    assert completed_prefix(grown, SEED) == [*first, *second]


def test_the_model_view_keeps_user_messages_and_everything_after_the_boundary() -> None:
    first, second = _batch("a", 4), _batch("b", 8)
    steering = _user(7, "Keep the results private.")
    conversation = [*_history(), _user(SEED), *first[:2], steering, first[2], *second]

    assert active_view(conversation, None) is conversation
    view = active_view(conversation, _compaction(through_result=6))

    assert view == [_user(1, "Earlier question."), _user(SEED), steering, *second]
    # The canonical conversation keeps the full exchanges for policy and recovery.
    assert len(conversation) == 10


def test_a_summary_whose_boundary_result_is_gone_cannot_be_applied() -> None:
    conversation = [_user(SEED), *_batch("a", 4), *_batch("b", 7)]

    with pytest.raises(ContextOverflow, match="missing active compaction boundary"):
        active_view(conversation, _compaction(through_result=99))
