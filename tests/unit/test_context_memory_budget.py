"""Automatic and deliberate evidence share the same rendered context allowance."""

import hashlib
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import pytest

from agent_core.context.recall_budget import OMITTED, select_search_results
from agent_core.domain.messages import (
    ConversationItem,
    MemoryRecallUsage,
    TextPart,
    ToolCallItem,
    ToolResultItem,
)
from agent_core.domain.policies import TrustLevel
from agent_core.domain.runs import RunStatus
from tests.contract.support import agent, principal, run
from tests.unit.test_context_recall_delta import (
    _builder,
    _checkpoint,
    _correction_line,
    _Retriever,
)


class CurrentRetriever(_Retriever):
    async def validate_retained(self, usage: MemoryRecallUsage, **_: Any) -> bool:
        return True


def tool_result(items: Sequence[ConversationItem], index: int) -> ToolResultItem:
    item = items[index]
    assert isinstance(item, ToolResultItem)
    return item


def call_ids(items: Sequence[ConversationItem]) -> list[str]:
    result = []
    for item in items:
        assert isinstance(item, (ToolCallItem, ToolResultItem))
        result.append(item.call_id)
    return result


async def test_an_admitted_search_timeout_is_recorded_as_timed_out_not_exhausted() -> None:
    """A slow search is a timeout in the health report, not a spent slot (ADR-0282)."""
    from agent_core.context.builder import RECALL_TIMED_OUT
    from agent_core.domain.recall_execution import RecallSearchTimeoutError

    class Slow(CurrentRetriever):
        async def recall(self, *args: Any, **kwargs: Any) -> Any:
            raise RecallSearchTimeoutError()

    request = await _builder(Slow()).build(
        run(status=RunStatus.RUNNING), _checkpoint(), agent(), principal()
    )
    assert request.metadata.get("recall_limitation") == "timed_out"
    assert RECALL_TIMED_OUT in request.model_dump_json()


async def test_actual_search_exhaustion_keeps_mandatory_corrections_and_explains_limit() -> None:
    from agent_core.domain.recall_execution import EXHAUSTED, RecallBudgetExceededError

    class Exhausted(CurrentRetriever):
        async def recall(self, *args: Any, **kwargs: Any) -> Any:
            raise RecallBudgetExceededError(EXHAUSTED)

    retriever = Exhausted()
    request = await _builder(retriever).build(
        run(status=RunStatus.RUNNING), _checkpoint(), agent(), principal()
    )
    assert EXHAUSTED in request.model_dump_json()
    assert request.metadata.get("recall_limitation") == "exhausted"
    assert _correction_line() in request.model_dump_json()
    assert len(retriever.correction_calls) == 1


def test_runtime_ranking_records_actual_block_priority_and_one_deduplicated_prefix() -> None:
    from agent_core.context.recall_budget import context_ranking
    from agent_core.domain.messages import RecallRankingBlock

    old_call, old_result = search_result("older", text="Older evidence", tokens=50, items=2)
    new_call, new_result = search_result("newer", text="Newer evidence", tokens=50, items=2)
    assert old_result.memory_recall is not None and new_result.memory_recall is not None
    old_result.memory_recall = old_result.memory_recall.model_copy(
        update={"trace_id": UUID(int=101), "ranked_ids": (UUID(int=1), UUID(int=2))}
    )
    new_result.memory_recall = new_result.memory_recall.model_copy(
        update={"trace_id": UUID(int=102), "ranked_ids": (UUID(int=2), UUID(int=3))}
    )
    automatic = RecallRankingBlock(
        trace_id=UUID(int=103), content_sha256="a" * 64, ranked_ids=(UUID(int=4), UUID(int=1))
    )
    ranked = context_ranking([old_call, old_result, new_call, new_result], [automatic])
    assert ranked is not None
    assert [block.trace_id.int for block in ranked.blocks] == [102, 101, 103]
    assert [key.int for key in ranked.ranked_ids] == [2, 3, 1, 4]
    # A truncation or an unknown automatic read cannot reuse the old receipt.
    old_result.content = [TextPart(text="Excerpt")]
    assert context_ranking([old_call, old_result], []) is None
    assert context_ranking([], [None]) is None


def test_assembly_rank_has_one_twenty_item_ceiling_across_multiple_blocks() -> None:
    from agent_core.context.recall_budget import context_ranking
    from agent_core.domain.messages import RecallRankingBlock

    blocks = [
        RecallRankingBlock(
            trace_id=UUID(int=1000 + index),
            content_sha256="a" * 64,
            ranked_ids=tuple(UUID(int=value) for value in range(index * 20 + 1, index * 20 + 21)),
        )
        for index in range(4)
    ]
    ranked = context_ranking([], blocks)
    assert ranked is not None
    assert ranked.ranked_ids == blocks[0].ranked_ids
    # ADR-0195: at most four whole search blocks, each its own trace. A fifth
    # block or a repeated trace leaves the assembly without a ranking record.
    fifth = blocks[0].model_copy(update={"trace_id": UUID(int=1004)})
    assert context_ranking([], [*blocks, fifth]) is None
    assert context_ranking([], [blocks[0], blocks[0]]) is None


def search_result(
    call_id: str, *, text: str, tokens: int, items: int
) -> tuple[ToolCallItem, ToolResultItem]:
    return (
        ToolCallItem(
            call_id=call_id,
            item_index=0,
            name="memory.search",
            arguments={"text": "Needed evidence", "scope": "general"},
            raw_arguments="{}",
        ),
        ToolResultItem(
            call_id=call_id,
            content=[TextPart(text=text)],
            trust=TrustLevel.MEMORY,
            memory_recall=MemoryRecallUsage(
                trace_id=UUID(int=123),
                tokens=tokens,
                items=items,
                content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            ),
        ),
    )


@pytest.mark.parametrize("tokens,items", [(2000, 2), (100, 20)])
async def test_search_exhaustion_skips_automatic_evidence_but_keeps_corrections(
    tokens: int, items: int
) -> None:
    retriever = CurrentRetriever()
    checkpoint = _checkpoint()
    checkpoint.conversation.extend(
        search_result("one", text="Deliberate evidence", tokens=tokens, items=items)
    )
    original = checkpoint.model_dump_json()
    request = await _builder(retriever).build(
        run(status=RunStatus.RUNNING), checkpoint, agent(), principal()
    )
    assert retriever.calls == 0, "A search result must consume the shared automatic allowance"
    assert len(retriever.correction_calls) == 1
    assert _correction_line() in request.model_dump_json()
    assert checkpoint.model_dump_json() == original


async def test_search_counts_reduce_both_automatic_token_and_item_allowances() -> None:
    retriever = CurrentRetriever()
    checkpoint = _checkpoint()
    checkpoint.conversation.extend(
        search_result("one", text="Deliberate evidence", tokens=1900, items=19)
    )
    await _builder(retriever).build(run(status=RunStatus.RUNNING), checkpoint, agent(), principal())
    assert retriever.queries[0].budget_tokens == 100
    assert retriever.queries[0].max_items == 1
    assert retriever.calls == 1, "The base used the last item, leaving no delta allowance"


@pytest.mark.parametrize("deferred", [False, True])
def test_newest_whole_search_blocks_share_caps_and_keep_call_pairs(deferred: bool) -> None:
    pairs = [search_result(str(i), text=f"Evidence {i}", tokens=900, items=9) for i in range(3)]
    if deferred:
        pairs = [
            (
                call.model_copy(
                    update={"name": "tool.call", "arguments": {"name": "memory.search"}}
                ),
                result,
            )
            for call, result in pairs
        ]
    original = [item for pair in pairs for item in pair]
    selected, remaining, omitted = select_search_results(original)
    assert omitted
    assert remaining.tokens == 200 and remaining.items == 2
    assert tool_result(selected, 1).content == [TextPart(text=OMITTED)]
    assert tool_result(selected, 3).content == tool_result(original, 3).content
    assert tool_result(selected, 5).content == tool_result(original, 5).content
    assert tool_result(original, 1).content == [TextPart(text="Evidence 0")]
    assert call_ids(selected) == call_ids(original)
    assert all(tool_result(selected, i).trust is TrustLevel.MEMORY for i in (1, 3, 5))


def test_repeated_blocks_use_one_allowance_after_checkpoint_replay() -> None:
    checkpoint = _checkpoint()
    for key in ("one", "two"):
        checkpoint.conversation.extend(
            search_result(key, text="Repeated evidence", tokens=300, items=2)
        )
    from agent_core.domain.runs import RunCheckpoint

    restored = RunCheckpoint.model_validate_json(checkpoint.model_dump_json())
    first = select_search_results(checkpoint.conversation)
    assert first == select_search_results(restored.conversation)
    assert first[1].tokens == 1700 and first[1].items == 18


@pytest.mark.parametrize(
    "change", ["digest", "excerpt", "underreported", "legacy", "oversized_legacy"]
)
def test_changed_bytes_and_unreceipted_results_cannot_borrow_a_small_allowance(change: str) -> None:
    call, result = search_result("one", text="Evidence", tokens=10, items=1)
    if change == "digest":
        result.content = [TextPart(text="Different evidence")]
    elif change == "excerpt":
        result.context_content = [TextPart(text="[Excerpt]")]
    elif change == "underreported":
        text = "x" * 4000
        result.content = [TextPart(text=text)]
        result.memory_recall = MemoryRecallUsage(
            tokens=1, items=1, content_sha256=hashlib.sha256(text.encode()).hexdigest()
        )
    else:
        result.memory_recall = None
        if change == "oversized_legacy":
            result.content = [TextPart(text="x" * 8001)]
    selected, remaining, omitted = select_search_results([call, result])
    if change in {"digest", "excerpt", "oversized_legacy"}:
        assert omitted and tool_result(selected, 1).content == [TextPart(text=OMITTED)]
        assert remaining.tokens == 2000 and remaining.items == 20
    elif change == "legacy":
        assert not omitted and remaining.tokens == remaining.items == 0
    else:
        assert not omitted and remaining.tokens == 1000


def test_another_tool_cannot_supply_a_memory_budget_receipt() -> None:
    call, result = search_result("other", text="Other tool result", tokens=2000, items=20)
    call.name = "math.calculate"
    _, remaining, omitted = select_search_results([call, result])
    assert not omitted and remaining.tokens == 2000 and remaining.items == 20


@pytest.mark.parametrize("mode", ["missing", "failure", "invalid", "old_trace"])
async def test_unknown_search_evidence_cannot_consume_current_allowance(mode: str) -> None:
    from agent_core.context.recall_budget import select_current_search_results
    from tests.contract.support import RUN_ID, SESSION_ID

    call, result = search_result("one", text="Old evidence", tokens=2000, items=20)
    if mode == "missing":
        result.memory_recall = None
    elif mode == "old_trace":
        assert result.memory_recall is not None
        result.memory_recall = result.memory_recall.model_copy(update={"trace_id": None})

    class Validator:
        async def validate_retained(self, *_: Any, **kwargs: Any) -> bool:
            if mode == "failure":
                raise RuntimeError("Unavailable local validation")
            return False

    selected, remaining, omitted = await select_current_search_results(
        [call, result], Validator(), session_id=SESSION_ID, run_id=RUN_ID
    )
    assert omitted and tool_result(selected, 1).content == [TextPart(text=OMITTED)]
    assert remaining.tokens == 2000 and remaining.items == 20


async def test_only_four_builtin_blocks_can_start_dependency_validation() -> None:
    from agent_core.context.recall_budget import select_current_search_results
    from tests.contract.support import RUN_ID, SESSION_ID

    conversation: list[ConversationItem] = []
    for i in range(7):
        conversation.extend(search_result(str(i), text=f"Evidence {i}", tokens=10, items=1))
    other, other_result = search_result("foreign", text="Foreign tool", tokens=1, items=1)
    other.name = "other.tool"
    conversation.extend([other, other_result])
    calls = []

    class Validator:
        async def validate_retained(self, usage: MemoryRecallUsage, **_: Any) -> bool:
            calls.append(usage)
            return True

    selected, remaining, _ = await select_current_search_results(
        conversation, Validator(), session_id=SESSION_ID, run_id=RUN_ID
    )
    assert len(calls) == 4
    assert remaining.tokens == 1960 and remaining.items == 16
    assert tool_result(selected, -1).content == other_result.content


async def test_invalid_receipt_cannot_borrow_another_receipts_trace_permission() -> None:
    from agent_core.context.recall_budget import select_current_search_results
    from tests.contract.support import RUN_ID, SESSION_ID

    valid = search_result("valid", text="Current evidence", tokens=10, items=1)
    forged = search_result("forged", text="Different payload", tokens=10, items=1)

    class Validator:
        async def validate_retained(self, usage: MemoryRecallUsage, **_: Any) -> bool:
            return usage == valid[1].memory_recall

    selected, remaining, _ = await select_current_search_results(
        [*valid, *forged], Validator(), session_id=SESSION_ID, run_id=RUN_ID
    )
    assert tool_result(selected, 1).content == valid[1].content
    assert tool_result(selected, 3).content == [TextPart(text=OMITTED)]
    assert remaining.items == 19


async def test_exhausted_recall_with_unavailable_corrections_degrades_context() -> None:
    from agent_core.domain.recall_execution import EXHAUSTED, RecallBudgetExceededError

    class Unavailable(CurrentRetriever):
        async def recall(self, *args: Any, **kwargs: Any) -> Any:
            raise RecallBudgetExceededError(EXHAUSTED)

        async def corrections(self, **kwargs: Any) -> Any:
            raise RuntimeError("Synthetic correction-store outage")

    request = await _builder(Unavailable()).build(
        run(status=RunStatus.RUNNING), _checkpoint(), agent(), principal()
    )
    assert EXHAUSTED in request.model_dump_json()
    assert _correction_line() not in request.model_dump_json()


async def test_current_search_cannot_displace_all_automatic_context() -> None:
    retriever = CurrentRetriever()
    checkpoint = _checkpoint()
    checkpoint.pinned_tool_names.append("memory.search")
    checkpoint.pinned_tool_versions["memory.search"] = "2.3.0"
    builder = _builder(retriever)
    first = await builder.build(run(status=RunStatus.RUNNING), checkpoint, agent(), principal())
    assert "<memory>base</memory>" in first.model_dump_json()
    checkpoint.conversation.extend(
        search_result("people", text="Other people evidence", tokens=1000, items=20)
    )
    second = await builder.build(run(status=RunStatus.RUNNING), checkpoint, agent(), principal())
    assert "<memory>base</memory>" in second.model_dump_json()
    assert OMITTED in second.model_dump_json()
    assert _correction_line() in second.model_dump_json()


async def test_current_search_and_fresh_automatic_evidence_share_original_caps() -> None:
    retriever = CurrentRetriever()
    checkpoint = _checkpoint()
    checkpoint.pinned_tool_names.append("memory.search")
    checkpoint.pinned_tool_versions["memory.search"] = "2.3.0"
    checkpoint.conversation.extend(
        search_result("people", text="Other people evidence", tokens=1500, items=15)
    )
    original = checkpoint.model_dump_json()
    request = await _builder(retriever).build(
        run(status=RunStatus.RUNNING), checkpoint, agent(), principal()
    )
    assert "Other people evidence" in request.model_dump_json()
    assert "<memory>base</memory>" in request.model_dump_json()
    assert retriever.queries[0].max_items == 5
    assert retriever.queries[0].budget_tokens == 500
    assert checkpoint.model_dump_json() == original


async def test_two_current_searches_retain_both_facts_and_fresh_automatic_context() -> None:
    """Verify two current searches retain both facts and fresh automatic context."""
    from agent_core.bootstrap import build
    from agent_core.tools.memory_search import MemorySearchTool
    from agent_core.tools.registry import RegisteredTool
    from tests.gates.test_runtime_tool_budget import _settings

    async with build(settings=_settings(), principal=principal()) as app:
        current = app.tool_pipeline._registry.get("memory.search")
        assert isinstance(current, RegisteredTool)
        implementation = current.implementation
        assert isinstance(implementation, MemorySearchTool)
        query = implementation.query(
            {"text": "A missing supporting fact"},
            tenant_id=principal().tenant_id,
            principal_id=principal().principal_id,
            current_scope="general",
        )
        retriever = CurrentRetriever()
        checkpoint = _checkpoint()
        checkpoint.pinned_tool_names.append("memory.search")
        checkpoint.pinned_tool_versions["memory.search"] = current.spec.version
        for call_id, fact in (
            ("first", "Earlier required fact"),
            ("second", "Later required fact"),
        ):
            checkpoint.conversation.extend(
                search_result(call_id, text=fact, tokens=query.budget_tokens, items=query.max_items)
            )
        original = checkpoint.model_dump_json()
        request = await _builder(retriever).build(
            run(status=RunStatus.RUNNING), checkpoint, agent(), principal()
        )
        body = request.model_dump_json()
        assert "Earlier required fact" in body
        assert "Later required fact" in body
        assert "<memory>base</memory>" in body
        assert _correction_line() in body
        assert OMITTED not in body
        assert retriever.queries[0].budget_tokens + 2 * query.budget_tokens <= 2000
        assert retriever.queries[0].max_items + 2 * query.max_items <= 20
        assert checkpoint.model_dump_json() == original


async def test_retention_spends_automatic_slots_on_evidence_missing_from_search() -> None:
    """Verify retention spends automatic slots on evidence missing from search."""
    from agent_core.domain.memory import RecallQuery, RecallResult
    from tests.unit.test_context_recall_delta import _belief, _QueryFormer

    class Former(_QueryFormer):
        def form(self, *args: Any, **kwargs: Any) -> list[RecallQuery]:
            """Persist the synthetic memory used to measure context allocation."""
            return [q.model_copy(update={"max_items": 20}) for q in super().form(*args, **kwargs)]

    class Ranked(CurrentRetriever):
        async def recall(self, query: RecallQuery, **kwargs: Any) -> RecallResult:
            """Read the synthetic evidence under the supplied bounded query."""
            self.queries.append(query)
            items = [
                _belief(UUID(int=i), "Current rent baseline" if i == 7 else f"Fact {i}")
                for i in range(1, 21)
                if UUID(int=i) not in query.exclude_ids
            ][: query.max_items]
            return RecallResult(
                items=list(items),
                rendered="\n".join(item.statement for item in items),
                tokens=100,
                truncated=False,
                trace_id=UUID(int=975),
                watermark=12,
            )

    retriever = Ranked()
    checkpoint = _checkpoint()
    checkpoint.pinned_tool_names.append("memory.search")
    checkpoint.pinned_tool_versions["memory.search"] = "2.3.0"
    builder = _builder(retriever, snapshot_id=None, query_former=Former(budget_tokens=2000))
    first = await builder.build(run(status=RunStatus.RUNNING), checkpoint, agent(), principal())
    assert "Current rent baseline" in first.model_dump_json()
    call, result = search_result("people", text="Facts 1, 2, 3 and people", tokens=1000, items=15)
    assert result.memory_recall is not None
    result.memory_recall = result.memory_recall.model_copy(
        update={
            "returned_ids": tuple(UUID(int=i) for i in (1, 2, 3)),
            # Ranked evidence is not necessarily rendered: it must not be excluded.
            "ranked_ids": tuple(UUID(int=i) for i in (1, 2, 3, 7)),
        }
    )
    checkpoint.conversation.extend([call, result])
    second = await builder.build(run(status=RunStatus.RUNNING), checkpoint, agent(), principal())
    assert "Current rent baseline" in second.model_dump_json()
    assert retriever.queries[-1].exclude_ids == tuple(UUID(int=i) for i in (1, 2, 3))
    assert retriever.queries[-1].max_items == 5


def test_extra_fact_slots_require_an_unspent_current_automatic_allocation() -> None:
    from agent_core.context.recall_budget import AUTOMATIC_RESERVE, NO_RESERVE
    from tests.contract.memory_fixtures import recall_query

    query = recall_query(max_items=20, budget_tokens=2000).model_copy(
        update={"candidate_selection": "relevance"}
    )
    _, fresh, _ = select_search_results([], reserve=AUTOMATIC_RESERVE)
    _, legacy, _ = select_search_results([], reserve=NO_RESERVE)
    _, shared, _ = select_search_results(
        search_result("lookup", text="A prior result", tokens=30, items=1),
        reserve=AUTOMATIC_RESERVE,
    )
    for allowance, request, expected in [
        (fresh, query, 20),
        (legacy, query, 0),
        (shared, query, 0),
        (fresh, query.model_copy(update={"max_items": 4}), 0),
        (fresh, query.model_copy(update={"budget_tokens": 500}), 0),
        (fresh, query.model_copy(update={"candidate_selection": "recent"}), 0),
    ]:
        bounded = allowance.bound(request)
        assert bounded is not None
        assert bounded.extra_fact_slots == expected
