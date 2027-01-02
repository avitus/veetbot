"""Recall measures a candidate's rendering only while a slot remains for it.

memory-retrieval-and-ranking.md: the token budget is measured on the complete
rendered block, and the caller's measure is the model's own estimator over the
whole prompt prefix (context/planner.py), so one measurement is expensive. A
candidate that cannot be seated because every slot is taken is dropped for
budget whatever its size, so packing must not render and measure it first.
"""

from agent_core.adapters.persistence.unit_of_work import MemoryUnitOfWorkFactory
from agent_core.domain.memory import RecallMoment, RecallProfile
from tests.contract.memory_fixtures import formation_stack, memory, recall_query
from tests.contract.support import SESSION_ID, principal

_CANDIDATES = 40
_SLOTS = 4


async def _seed(factory: MemoryUnitOfWorkFactory) -> None:
    async with factory() as uow:
        for index in range(_CANDIDATES):
            await uow.memories.upsert_belief(
                memory(
                    belief_id=700 + index, statement=f"User prefers concise answers {index}"
                ).model_copy(update={"subject": f"style-{index}", "store_position": index + 1})
            )


async def test_in_turn_recall_stops_measuring_once_every_slot_is_taken() -> None:
    _clock, factory, _service, retriever = await formation_stack()
    await _seed(factory)
    measured: list[str] = []

    def measure(rendered: str) -> int:
        measured.append(rendered)
        return 1

    result = await retriever.recall(
        recall_query(max_items=_SLOTS, budget_tokens=100_000),
        session_id=SESSION_ID,
        measure_rendered_tokens=measure,
    )

    assert len(result.items) == _SLOTS
    assert result.truncated is True
    async with factory() as uow:
        trace = await uow.traces.get(result.trace_id, principal())
    # Every unseated candidate is still reported as dropped for budget.
    assert len(trace.dropped_for_budget) == _CANDIDATES - _SLOTS
    assert set(trace.dropped_for_budget).isdisjoint(trace.returned)
    # One measurement a seated item, and one for the final block.
    assert len(measured) <= _SLOTS + 1, f"measured {len(measured)} renderings"


async def test_snapshot_recall_stops_measuring_once_every_slot_is_taken() -> None:
    _clock, factory, _service, retriever = await formation_stack()
    await _seed(factory)
    measured: list[str] = []

    def measure(rendered: str) -> int:
        measured.append(rendered)
        return 1

    result = await retriever.recall(
        recall_query(
            text=None, profile=RecallProfile.CORE, max_items=_SLOTS, budget_tokens=100_000
        ),
        session_id=SESSION_ID,
        moment=RecallMoment.SNAPSHOT.value,
        measure_rendered_tokens=measure,
    )

    assert len(result.items) == _SLOTS
    assert len(measured) <= _SLOTS + 1, f"measured {len(measured)} renderings"
