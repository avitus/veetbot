"""PostgreSQL People writes and attribution reads stay one statement per step.

A People write checks every record it references, and a reconsolidation
attribution read loads every record that names a belief or its sources. Both
used to issue two statements per referenced record, each recomputing the
hidden-dependency closure. These cases pin the statement count to the shape of
the operation rather than to the number of records it touches, and pin that
the batched checks still refuse the same writes in the same order.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.database import create_engine, create_session_factory
from agent_core.adapters.persistence.people import InMemoryPeopleStore, PostgresPeopleStore
from agent_core.domain.errors import ConflictError
from agent_core.domain.memory import Sensitivity
from agent_core.domain.people import (
    InteractionParticipant,
    PeopleInteraction,
    PeopleSource,
    Person,
    PersonMemoryLink,
)
from agent_core.ports.people import PeopleStore
from tests.contract.people_fixtures import PeopleFields
from tests.contract.support import NOW, SESSION_ID, principal
from tests.integration.m2_support import database_settings


def _common() -> PeopleFields:
    owner = principal()
    return {
        "tenant_id": owner.tenant_id,
        "principal_id": owner.principal_id,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _meeting(people: list[Person], sources: list[PeopleSource] | None = None) -> PeopleInteraction:
    return PeopleInteraction(
        id=uuid4(),
        channel="chat",
        interaction_kind="meeting",
        attribution="owner_reported",
        direction="reported",
        summary="Planning meeting",
        participants=[
            InteractionParticipant(person_id=person.id, role="participant") for person in people
        ],
        support_ids=[source.id for source in sources or []],
        occurred_at=NOW,
        **_common(),
    )


def _source(sequence: int) -> PeopleSource:
    return PeopleSource(
        id=uuid4(),
        session_id=SESSION_ID,
        event_sequence=sequence,
        source_kind="owner",
        source_revision=f"event@{sequence}",
        evidence_at=NOW,
        **_common(),
    )


@asynccontextmanager
async def _postgres_store() -> AsyncIterator[tuple[AsyncEngine, AsyncSession, PostgresPeopleStore]]:
    engine = create_engine(database_settings().database_url)
    try:
        async with create_session_factory(engine)() as session:
            await session.execute(
                text("SELECT set_config('agent_core.tenant_id', 'tenant-a', true)")
            )
            yield engine, session, PostgresPeopleStore(session, FixedClock(NOW))
            await session.rollback()
    finally:
        await engine.dispose()


@asynccontextmanager
async def _statements(engine: AsyncEngine) -> AsyncIterator[Callable[[], int]]:
    seen: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield lambda: len(seen)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def _people(store: PeopleStore, count: int) -> list[Person]:
    people = [Person(id=uuid4(), display_name=f"Person {i}", **_common()) for i in range(count)]
    for person in people:
        await store.put(person, expected_revision=0)
    return people


async def test_a_write_checks_its_references_without_a_statement_per_reference() -> None:
    async with _postgres_store() as (engine, _session, store):
        people = await _people(store, 6)
        counts: list[int] = []
        for participants in (people[:1], people):
            async with _statements(engine) as issued:
                await store.put(_meeting(participants), expected_revision=0)
                counts.append(issued())
        assert counts[0] == counts[1], (
            f"a meeting with six participants issued {counts[1]} statements "
            f"and one with a single participant {counts[0]}"
        )


async def test_an_attribution_read_loads_its_records_without_a_statement_per_record() -> None:
    async with _postgres_store() as (engine, _session, store):
        owner = principal()
        people = await _people(store, 6)
        belief_id = uuid4()
        links = [
            PersonMemoryLink(id=uuid4(), person_id=person.id, belief_id=belief_id, **_common())
            for person in people
        ]
        counts: list[int] = []
        for link in links[:2]:
            await store.put(link, expected_revision=0)
        async with _statements(engine) as issued:
            few = await store.memory_attribution_records(owner, belief_id, (uuid4(),))
            counts.append(issued())
        for link in links[2:]:
            await store.put(link, expected_revision=0)
        async with _statements(engine) as issued:
            many = await store.memory_attribution_records(owner, belief_id, (uuid4(),))
            counts.append(issued())
        assert few == tuple(sorted(links[:2], key=lambda item: item.id))
        assert many == tuple(sorted(links, key=lambda item: item.id))
        assert counts[0] == counts[1], (
            f"reading six attribution records issued {counts[1]} statements "
            f"and reading two issued {counts[0]}"
        )


async def _reference_refusals(store: PeopleStore) -> None:
    """The first missing reference decides the refusal: sources, then people."""
    known = (await _people(store, 1))[0]
    source = _source(1)
    await store.put(source, expected_revision=0)
    missing_person = Person(id=uuid4(), display_name="Never stored", **_common())
    missing_source = _source(2)
    with pytest.raises(ConflictError, match="people source is missing or excluded"):
        await store.put(
            _meeting([known, missing_person], [source, missing_source]), expected_revision=0
        )
    with pytest.raises(ConflictError, match="people reference is missing"):
        await store.put(_meeting([known, missing_person], [source]), expected_revision=0)
    # A person is not a source, and a source is not a person.
    wrong_kind = _meeting([known]).model_copy(update={"support_ids": [known.id]})
    with pytest.raises(ConflictError, match="people source is missing or excluded"):
        await store.put(wrong_kind, expected_revision=0)
    accepted = _meeting([known], [source])
    assert await store.put(accepted, expected_revision=0) == accepted
    assert await store.get(principal(), accepted.id, ceiling=Sensitivity.RESTRICTED) == accepted


async def test_memory_store_refuses_missing_references_in_order() -> None:
    await _reference_refusals(InMemoryPeopleStore(FixedClock(NOW)))


async def test_postgres_store_refuses_missing_references_in_order() -> None:
    async with _postgres_store() as (_engine, _session, store):
        await _reference_refusals(store)


async def test_attribution_read_refuses_when_a_named_record_is_hidden() -> None:
    """A hidden record among the named ones withholds the whole answer."""
    async with _postgres_store() as (_engine, _session, store):
        owner = principal()
        people = await _people(store, 2)
        belief_id = UUID(int=9_001)
        for person in people:
            await store.put(
                PersonMemoryLink(id=uuid4(), person_id=person.id, belief_id=belief_id, **_common()),
                expected_revision=0,
            )
        assert len(await store.memory_attribution_records(owner, belief_id, (uuid4(),)) or ()) == 2
        await store.fence_for_erasure(owner, [people[0].id])
        assert await store.memory_attribution_records(owner, belief_id, (uuid4(),)) is None
