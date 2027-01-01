"""Shared submission-idempotency repository contract.

The in-memory adapter runs here; the PostgreSQL adapter runs the same
function in ``tests/integration/test_repository_contracts_postgres.py``.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.memory import InMemoryIdempotencyRepository
from agent_core.domain.errors import ConflictError
from agent_core.domain.persistence import IdempotencyRecord
from agent_core.ports.repositories import IdempotencyRepository
from tests.contract.support import NOW, PRINCIPAL_ID, RUN_ID, TENANT


async def assert_idempotency_repository_returns_the_original_run(
    repository: IdempotencyRepository, clock: FixedClock, run_id: UUID
) -> None:
    """A live key replays its run, refuses another request, and lapses on expiry.

    ``clock`` is the clock the repository reads; ``run_id`` names a run the
    subject already stores.
    """

    key = f"request-{uuid4().hex}"
    record = IdempotencyRecord(
        key=key,
        tenant_id=TENANT,
        principal_id=PRINCIPAL_ID,
        request_hash="sha256:one",
        run_id=run_id,
        created_at=clock.now(),
        expires_at=clock.now() + timedelta(days=1),
    )
    assert await repository.get(key, TENANT, PRINCIPAL_ID) is None

    assert await repository.create(record) == record
    assert await repository.create(record) == record
    assert await repository.get(key, TENANT, PRINCIPAL_ID) == record

    # The same key with a different request is a conflict, not a replay, and
    # leaves the first reservation in place.
    with pytest.raises(ConflictError, match="different request"):
        await repository.create(record.model_copy(update={"request_hash": "sha256:two"}))
    assert await repository.get(key, TENANT, PRINCIPAL_ID) == record

    # A key is scoped to its principal and tenant.
    assert await repository.get(key, TENANT, "another-principal") is None
    assert await repository.get(key, "another-tenant", PRINCIPAL_ID) is None
    neighbour = record.model_copy(
        update={"principal_id": "another-principal", "request_hash": "sha256:two"}
    )
    assert await repository.create(neighbour) == neighbour
    assert await repository.get(key, TENANT, PRINCIPAL_ID) == record

    clock.advance(timedelta(days=1))
    assert await repository.get(key, TENANT, PRINCIPAL_ID) is None
    replacement = record.model_copy(
        update={
            "request_hash": "sha256:two",
            "created_at": clock.now(),
            "expires_at": clock.now() + timedelta(days=1),
        },
        deep=True,
    )
    assert await repository.create(replacement) == replacement
    assert await repository.get(key, TENANT, PRINCIPAL_ID) == replacement


async def test_idempotency_repository_returns_the_original_run() -> None:
    clock = FixedClock(NOW)
    await assert_idempotency_repository_returns_the_original_run(
        InMemoryIdempotencyRepository(clock), clock, RUN_ID
    )
