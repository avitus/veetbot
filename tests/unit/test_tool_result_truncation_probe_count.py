"""Tool-result truncation finds its cut without re-measuring every candidate.

context-engine.md ("Yield order under pressure", item 3, ADR-0242): the builder
truncates the oldest results until the aggregate fits its budget, then continues
to the next quarter-budget boundary. ``TokenEstimator`` promises that removing
an item cannot raise an estimate (``ports/context.py``), which history selection
already uses to search for its cut. Every context assembly of a long tool loop
runs this truncation over the whole session, so it must not serialize the
remaining results once per truncated result.

The reference below is the linear scan the rule describes. The builder must
return exactly its answer while measuring the aggregate only a logarithmic
number of times.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import pytest

from agent_core.context.builder import TOOL_RESULT_TRUNCATION_BLOCKS
from agent_core.context.estimator import ConservativeTokenEstimator
from agent_core.domain.messages import (
    ConversationItem,
    TextPart,
    ToolCallItem,
    ToolResultItem,
    UserMessage,
)
from agent_core.domain.tools import ToolSpec
from tests.gates.test_context_m7 import _builder

MODEL = "fake:scripted"
TOOL_RESULT_BUDGET = 4_000


class _CountingEstimator:
    """The shipped estimator, counting each measurement of more than one item."""

    def __init__(self) -> None:
        self._inner = ConservativeTokenEstimator()
        self.aggregate_measurements = 0

    def estimate(self, items: Sequence[ConversationItem], model_id: str) -> int:
        if len(items) > 1:
            self.aggregate_measurements += 1
        return self._inner.estimate(items, model_id)

    def estimate_tools(self, tools: Sequence[ToolSpec], model_id: str) -> int:
        return self._inner.estimate_tools(tools, model_id)

    def estimate_text(self, text: str, model_id: str) -> int:
        return self._inner.estimate_text(text, model_id)

    def reconcile(self, model_id: str, estimated: int, actual: int) -> None:
        self._inner.reconcile(model_id, estimated, actual)


def _result_bytes(index: int, spread: int) -> int:
    # Deterministic, uneven sizes: a block boundary rarely lands on a result.
    return 120 + ((index * 37) % spread) * 90


def _conversation(result_count: int, spread: int) -> list[ConversationItem]:
    items: list[ConversationItem] = [
        UserMessage(content=[TextPart(text="Compile the list")], source_event_sequence=1)
    ]
    sequence = 2
    for index in range(result_count):
        call_id = f"call-{index:03d}"
        items.append(
            ToolCallItem(
                call_id=call_id,
                item_index=index,
                name="browser.observe",
                arguments={},
                raw_arguments="{}",
                source_event_sequence=sequence,
            )
        )
        items.append(
            ToolResultItem(
                call_id=call_id,
                content=[TextPart(text=f"page {index:03d} " + "x" * _result_bytes(index, spread))],
                source_event_sequence=sequence + 1,
            )
        )
        sequence += 2
    return items


def _linear_scan(results: list[ToolResultItem], budget: int) -> int:
    """How many of the oldest results ADR-0242 truncates, one candidate at a time."""

    estimator = ConservativeTokenEstimator()
    block = max(1, budget // TOOL_RESULT_TRUNCATION_BLOCKS)
    count = 0
    truncated_tokens = 0
    while count < len(results) and estimator.estimate(results[count:], MODEL) > budget:
        truncated_tokens += estimator.estimate([results[count]], MODEL)
        count += 1
    if count in (0, len(results)):
        return count
    target = -(-truncated_tokens // block) * block
    while count < len(results) and truncated_tokens < target:
        truncated_tokens += estimator.estimate([results[count]], MODEL)
        count += 1
    return count


def _truncate(
    items: list[ConversationItem], budget: int
) -> tuple[list[str], list[ConversationItem], _CountingEstimator]:
    builder = _builder(tool_results=budget)
    estimator = _CountingEstimator()
    builder._estimator = estimator
    plan = builder._planner.value  # type: ignore[attr-defined]
    rendered, truncated = builder._truncate_tool_results(items, plan)
    call_ids = [
        item.call_id
        for index, item in enumerate(rendered)
        if index in truncated and isinstance(item, ToolResultItem)
    ]
    return call_ids, rendered, estimator


@pytest.mark.parametrize("spread", [1, 7, 23])
@pytest.mark.parametrize("result_count", [0, 1, 2, 9, 10, 11, 12, 13, 16, 31, 64, 120])
def test_truncation_matches_the_linear_scan(result_count: int, spread: int) -> None:
    items = _conversation(result_count, spread)
    results = [item for item in items if isinstance(item, ToolResultItem)]
    expected = _linear_scan(results, TOOL_RESULT_BUDGET)

    call_ids, rendered, _ = _truncate(items, TOOL_RESULT_BUDGET)

    assert call_ids == [item.call_id for item in results[:expected]]
    # Everything after the truncated prefix is returned whole and unchanged.
    assert [item for item in rendered if isinstance(item, ToolResultItem)][expected:] == (
        results[expected:]
    )


@pytest.mark.parametrize("budget", [1, 20, 60])
def test_a_budget_that_nothing_fits_truncates_every_result(budget: int) -> None:
    items = _conversation(24, 7)
    results = [item for item in items if isinstance(item, ToolResultItem)]
    assert _linear_scan(results, budget) == len(results)

    call_ids, _, _ = _truncate(items, budget)

    assert call_ids == [item.call_id for item in results]


@pytest.mark.parametrize("result_count", [64, 120, 400])
def test_the_aggregate_is_measured_a_logarithmic_number_of_times(result_count: int) -> None:
    items = _conversation(result_count, 7)
    results = [item for item in items if isinstance(item, ToolResultItem)]
    # The case that matters: most results of a long session are truncated.
    assert _linear_scan(results, TOOL_RESULT_BUDGET) > result_count // 2

    _, _, estimator = _truncate(items, TOOL_RESULT_BUDGET)

    assert estimator.aggregate_measurements <= math.ceil(math.log2(result_count)) + 2
