"""A candidate the local planner cannot represent is rejected on its own.

memory-reconsolidation.md: "A candidate-local failure after valid structure
rejects only that candidate." The deterministic planners build bounded domain
values from original memories, and an original can be longer than a derived
clause may carry (a memory statement admits 8,192 characters, a summary clause
4,000). That is a failure of one candidate: its siblings in the group and the
other groups of the batch still apply, and the refusal is recorded.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.domain.reconsolidation_summary import SummaryClause
from agent_core.memory.reconsolidation_apply import apply_review
from agent_core.ports.persistence import UnitOfWorkFactory
from tests.contract.reconsolidation_apply_cases import prepared_batch
from tests.contract.reconsolidation_cases import Factory, Stores
from tests.contract.support import NOW, memory_uow_factory, principal

_UNPLANNABLE = (UUID(int=501), UUID(int=502))


class _BoundedPlanner:
    """The store, except that one candidate's sources exceed a planner bound."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    async def plan_summary(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("source_ids") == _UNPLANNABLE:
            # What `prepare_connection` raises for a 4,001-character original.
            SummaryClause(text="x" * 4001, source_ids=(_UNPLANNABLE[0],))
        return await self._store.plan_summary(*args, **kwargs)


async def test_an_unplannable_candidate_does_not_discard_its_sibling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, uow_factory = await memory_uow_factory()

    @asynccontextmanager
    async def factory() -> AsyncIterator[Stores]:
        async with uow_factory() as uow:
            yield Stores(uow.memories, uow.reconsolidation, uow.events, uow.people)

    prepared, review = await prepared_batch(factory, kind="summarize_related")
    assert {
        tuple(ref.belief_id for ref in operation.inputs)
        for operation in prepared.proposal.operations
    } == {_UNPLANNABLE, (UUID(int=503), UUID(int=504))}

    @asynccontextmanager
    async def bounded() -> AsyncIterator[Stores]:
        async with factory() as stores:
            yield Stores(
                stores.memories,
                cast(Any, _BoundedPlanner(stores.reconsolidation)),
                stores.events,
                stores.people,
            )

    with caplog.at_level(logging.WARNING, logger="agent_core.memory.reconsolidation_apply"):
        applied = await apply_review(
            cast(UnitOfWorkFactory, cast(Factory, bounded)),
            FixedClock(NOW),
            principal(),
            prepared,
            review,
            admitted=lambda: True,
        )

    assert [group.outcome for group in applied] == ["committed"]
    assert len(applied[0].operation_ids) == 1, "the plannable sibling still commits"
    async with factory() as uow:
        operations = await uow.reconsolidation.operation_page(
            principal(), kind=None, state=None, before=None, limit=100
        )
    assert [operation.plan.member_ids for operation in operations] == [
        (UUID(int=503), UUID(int=504))
    ]
    (record,) = [
        record
        for record in caplog.records
        if record.message == "reconsolidation_candidate_unplannable"
    ]
    assert getattr(record, "kind", None) == "summarize_related"
    assert "xxxx" not in caplog.text, "the refusal is recorded without memory content"
