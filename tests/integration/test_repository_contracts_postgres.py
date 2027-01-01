"""PostgreSQL subjects for shared port contracts that had only an in-memory subject.

Each contract function lives beside its port's in-memory run under
``tests/contract``. Running the same function here holds both adapters to one
statement of the behavior. The run queue has no in-memory adapter, so this
module is the only place its contract runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest
from sqlalchemy import text

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.unit_of_work import PostgresUnitOfWork
from agent_core.bootstrap import Composition, build
from agent_core.domain.runs import Run
from tests.contract import test_agent_repository_contract as agent_contract
from tests.contract import test_idempotency_repository_contract as idempotency_contract
from tests.contract import test_model_settings_store_contract as model_settings_contract
from tests.contract import test_policy_profile_repository_contract as policy_profile_contract
from tests.contract import test_run_queue_contract as run_queue_contract
from tests.contract.support import NOW, RUN_ID, TENANT, agent, principal, run, session
from tests.integration.m2_support import database_settings


class _RollbackContractError(Exception):
    """Ends a contract's unit of work without committing what it wrote."""


async def _in_a_rolled_back_unit(
    composition: Composition, contract: Callable[[PostgresUnitOfWork], Awaitable[None]]
) -> None:
    with pytest.raises(_RollbackContractError):
        async with composition.uow_factory() as uow:
            assert isinstance(uow, PostgresUnitOfWork)
            # The contract suites write tenant-a rows; the composition's own
            # principal belongs to another tenant.
            await uow.session.execute(
                text("SELECT set_config('agent_core.tenant_id', :tenant, true)"),
                {"tenant": TENANT},
            )
            await contract(uow)
            raise _RollbackContractError


async def test_postgres_agent_repository_satisfies_the_shared_contract() -> None:
    async with build(settings=database_settings(), storage="postgres") as composition:
        await _in_a_rolled_back_unit(
            composition,
            lambda uow: agent_contract.assert_agent_repository_pins_and_reads_versions(uow.agents),
        )


async def test_postgres_policy_profile_repository_satisfies_the_shared_contract() -> None:
    contract = policy_profile_contract.assert_policy_profile_audit_record_is_content_addressed
    async with build(settings=database_settings(), storage="postgres") as composition:
        await _in_a_rolled_back_unit(composition, lambda uow: contract(uow.policy_profiles))


async def test_postgres_idempotency_repository_satisfies_the_shared_contract() -> None:
    clock = FixedClock(NOW)

    async def contract(uow: PostgresUnitOfWork) -> None:
        # A reservation names a stored run.
        await uow.agents.put(agent())
        await uow.sessions.create(session())
        await uow.runs.create(run())
        await idempotency_contract.assert_idempotency_repository_returns_the_original_run(
            uow.idempotency, clock, RUN_ID
        )

    async with build(settings=database_settings(), storage="postgres", clock=clock) as composition:
        await _in_a_rolled_back_unit(composition, contract)


@pytest.mark.parametrize(
    "contract",
    model_settings_contract.CONTRACTS,
    ids=lambda contract: contract.__name__.removeprefix("assert_"),
)
async def test_postgres_model_settings_store_satisfies_the_shared_contract(
    contract: model_settings_contract.Contract,
) -> None:
    async with build(settings=database_settings(), storage="postgres") as composition:
        await _in_a_rolled_back_unit(
            composition, lambda uow: contract(uow.model_settings, principal())
        )


@pytest.mark.parametrize(
    "contract",
    run_queue_contract.CONTRACTS,
    ids=lambda contract: contract.__name__.removeprefix("assert_"),
)
async def test_postgres_run_queue_satisfies_the_shared_contract(
    contract: run_queue_contract.Contract,
) -> None:
    clock = FixedClock(NOW)

    async def in_unit(uow: PostgresUnitOfWork) -> None:
        assert uow.queue is not None
        await uow.agents.put(agent())

        async def new_run() -> Run:
            # One non-terminal run per session, so each run gets its own.
            owning = session().model_copy(
                update={"id": uuid4(), "created_at": clock.now(), "updated_at": clock.now()}
            )
            await uow.sessions.create(owning)
            return run().model_copy(
                update={
                    "id": uuid4(),
                    "session_id": owning.id,
                    "scheduled_for": None,
                    "created_at": clock.now(),
                    "updated_at": clock.now(),
                }
            )

        await contract(uow.queue, clock, new_run)

    async with build(settings=database_settings(), storage="postgres", clock=clock) as composition:
        await _in_a_rolled_back_unit(composition, in_unit)
