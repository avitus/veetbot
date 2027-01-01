"""A stored cutover that carries a recovery receipt is history, not an active cutoff.

ADR-0411 retired the command that wrote the receipt (ADR-0241); production's
boundary row still carries one, so both repositories keep reading it this way.
"""

from typing import cast
from uuid import UUID

from sqlalchemy import null, update

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.people import InMemoryPeopleStore, PostgresPeopleStore
from agent_core.adapters.persistence.sqlalchemy_models import (
    PeopleHeadRow,
    ReconsolidationOwnerRow,
)
from agent_core.application.reconsolidation import PublicReconsolidationService
from agent_core.domain.agents import Principal
from agent_core.domain.dreaming import ForwardDreamingBoundary
from agent_core.domain.people import Person
from agent_core.ports.persistence import UnitOfWorkFactory
from tests.contract.reconsolidation_cases import Stores
from tests.contract.reconsolidation_source_cases import seed_sources
from tests.contract.support import NOW, principal

RECEIPT_DIGEST = "c" * 64


def _owner() -> Principal:
    return principal().model_copy(update={"scopes": {"memory.read", "memory.write"}})


async def store_recovered_boundary(
    factory: UnitOfWorkFactory, owner: Principal
) -> ForwardDreamingBoundary:
    """Establish a cutover, then store the receipt a completed recovery left on it."""

    service = PublicReconsolidationService(factory, FixedClock(NOW))
    boundary = await service.enable_forward_dreaming(owner)
    recovered = ForwardDreamingBoundary.model_validate(
        {**boundary.model_dump(), "recovered_at": NOW, "recovery_digest": RECEIPT_DIGEST}
    )
    key = (owner.tenant_id, owner.principal_id)
    async with factory() as uow:
        if isinstance(uow.people, InMemoryPeopleStore):
            assert uow.people._memory_index is not None
            uow.people._memory_index.forward_dreaming[key] = recovered
        else:
            assert isinstance(uow.people, PostgresPeopleStore)
            await uow.people._session.execute(
                update(ReconsolidationOwnerRow)
                .where(
                    ReconsolidationOwnerRow.tenant_id == owner.tenant_id,
                    ReconsolidationOwnerRow.principal_id == owner.principal_id,
                )
                .values(forward_dreaming=recovered.model_dump(mode="json"))
            )
    return recovered


async def recovered_boundary_admits_the_whole_bank(factory: UnitOfWorkFactory) -> None:
    owner = _owner()
    async with factory() as uow:
        await seed_sources(cast(Stores, uow))
    recovered = await store_recovered_boundary(factory, owner)
    service = PublicReconsolidationService(factory, FixedClock(NOW))

    status = await service.dreaming_status(owner)
    assert status.forward_only_since is None and status.blockers == ()
    # A repeated cutover returns the stored history; it cannot start a new cutoff.
    assert await service.enable_forward_dreaming(owner) == recovered
    async with factory() as uow:
        assert await uow.people.forward_dreaming_boundary(owner) is None
        assert await uow.people.forward_dreaming_boundary(owner, include_recovered=True) == (
            recovered
        )
        assert await uow.people.dreaming_attribution_ready(owner)
        # Originals older than the stored cutover are inventoried again.
        job = await uow.reconsolidation.claim_due(owner, NOW, "recovered-boundary")
        assert job is not None
        page = await uow.reconsolidation.inventory(owner, job.lease_token, NOW)
        assert {s.belief_id for s in page.sources} == {UUID(int=501), UUID(int=502)}
        selected = await uow.reconsolidation.selectable_sources(owner, page.sources, NOW)
        assert {s.belief_id for s in selected} == {UUID(int=501), UUID(int=502)}
        await uow.reconsolidation.checkpoint(owner, job.lease_token, page, (), NOW)
        await uow.reconsolidation.release(owner, job.lease_token, NOW)


async def unknown_attribution_blocks_a_recovered_owner(factory: UnitOfWorkFactory) -> None:
    owner = _owner()
    await store_recovered_boundary(factory, owner)
    person = Person(
        id=UUID(int=9992),
        tenant_id=owner.tenant_id,
        principal_id=owner.principal_id,
        display_name="Fabricated fixture",
        created_at=NOW,
        updated_at=NOW,
    )
    async with factory() as uow:
        await uow.people.put(person, expected_revision=0)
        # No current write leaves a head without attribution; forge the old state.
        if isinstance(uow.people, InMemoryPeopleStore):
            del uow.people._attributions[(owner.tenant_id, owner.principal_id, person.id)]
        else:
            assert isinstance(uow.people, PostgresPeopleStore)
            await uow.people._session.execute(
                update(PeopleHeadRow)
                .where(
                    PeopleHeadRow.tenant_id == owner.tenant_id,
                    PeopleHeadRow.principal_id == owner.principal_id,
                    PeopleHeadRow.id == person.id,
                )
                .values(memory_attribution=null())
            )
    service = PublicReconsolidationService(factory, FixedClock(NOW))
    status = await service.dreaming_status(owner)
    assert status.forward_only_since is None
    assert status.blockers == ("legacy_attribution_unavailable",)


SCENARIOS = (
    recovered_boundary_admits_the_whole_bank,
    unknown_attribution_blocks_a_recovered_owner,
)
