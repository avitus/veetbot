"""One erasure that cannot advance must not stop maintenance finishing the others.

docs/plan/people-and-relationships.md: erasure removes dependencies in bounded
resumable batches and reports `cleanup_pending` until all live copies are
removed; ordinary maintenance retries cleanup. The pending receipts are read in
the same order on every pass, so a receipt whose advance fails would otherwise
hold back every receipt behind it.
"""

import logging
from datetime import timedelta
from uuid import UUID

import pytest

from agent_core.application.people_erasure import PeopleErasureService
from agent_core.domain.errors import ConflictError
from agent_core.domain.memory import Sensitivity
from agent_core.domain.people import PeopleErasure
from tests.contract.support import NOW, memory_uow_factory, principal

BROKEN = UUID(int=0xE1)
PENDING = UUID(int=0xE2)


def _receipt(receipt_id: UUID, **changes: object) -> PeopleErasure:
    owner = principal()
    return PeopleErasure(
        id=receipt_id,
        tenant_id=owner.tenant_id,
        principal_id=owner.principal_id,
        created_at=NOW,
        updated_at=NOW,
        state="cleanup_pending",
        target_id=UUID(int=0xF0),
        expected_revisions={},
        expires_at=NOW + timedelta(days=1),
        request_hash="0" * 64,
        **changes,  # type: ignore[arg-type]
    )


async def test_a_receipt_with_a_broken_manifest_does_not_hold_back_the_next(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock, factory = await memory_uow_factory()
    owner = principal()
    async with factory() as uow:
        # Its manifest names one page, and that page is gone.
        await uow.people.put(
            _receipt(BROKEN, batch_count=1, cleanup_remaining=1), expected_revision=0
        )
        await uow.people.put(_receipt(PENDING), expected_revision=0)
    erasure = PeopleErasureService(factory, clock)
    with pytest.raises(ConflictError, match="manifest is incomplete"):
        await erasure.get(
            owner.model_copy(update={"scopes": {"people.read"}}),
            BROKEN,
            ceiling=Sensitivity.RESTRICTED,
        )
    caplog.set_level(logging.WARNING, logger="agent_core.application.people_erasure")

    assert await erasure.resume_pending(owner) == 1

    async with factory() as uow:
        finished = await uow.people.get(owner, PENDING, ceiling=Sensitivity.RESTRICTED)
        stuck = await uow.people.get(owner, BROKEN, ceiling=Sensitivity.RESTRICTED)
    assert isinstance(finished, PeopleErasure) and finished.state == "completed"
    assert isinstance(stuck, PeopleErasure) and stuck.state == "cleanup_pending"
    failures = [
        record for record in caplog.records if record.getMessage() == "people_erasure_resume_failed"
    ]
    assert [getattr(record, "receipt_id", None) for record in failures] == [str(BROKEN)]
    assert [getattr(record, "error_class", None) for record in failures] == ["ConflictError"]
