"""Shared agent-version repository contract.

The in-memory adapter runs here; the PostgreSQL adapter runs the same
function in ``tests/integration/test_repository_contracts_postgres.py``.
"""

from uuid import uuid4

import pytest

from agent_core.adapters.persistence.memory import InMemoryAgentRepository
from agent_core.domain.errors import ConflictError, NotFoundError
from agent_core.ports.repositories import AgentRepository
from tests.contract.support import agent


async def assert_agent_repository_pins_and_reads_versions(repository: AgentRepository) -> None:
    """A version is immutable once stored, and the newest one is the latest."""

    # A fresh identity per run: the PostgreSQL table is shared with the
    # composition's own default agent.
    configured = agent().model_copy(update={"id": uuid4()}, deep=True)
    with pytest.raises(NotFoundError):
        await repository.latest_version(configured.id)

    await repository.put(configured)
    assert await repository.get_version(configured.id, "1.0.0") == configured
    assert await repository.latest_version(configured.id) == configured
    with pytest.raises(NotFoundError):
        await repository.get_version(configured.id, "missing")

    await repository.put(configured.model_copy(deep=True))
    conflicting = configured.model_copy(update={"instructions": "Changed in place."}, deep=True)
    with pytest.raises(ConflictError, match="different content"):
        await repository.put(conflicting)
    assert await repository.get_version(configured.id, "1.0.0") == configured

    newer = configured.model_copy(
        update={"version": "1.1.0", "instructions": "Be deterministic and brief."}, deep=True
    )
    await repository.put(newer)
    assert await repository.latest_version(configured.id) == newer
    assert await repository.get_version(configured.id, "1.0.0") == configured
    await repository.put(newer.model_copy(deep=True))
    assert await repository.latest_version(configured.id) == newer


async def test_agent_repository_pins_and_reads_versions() -> None:
    await assert_agent_repository_pins_and_reads_versions(InMemoryAgentRepository())
