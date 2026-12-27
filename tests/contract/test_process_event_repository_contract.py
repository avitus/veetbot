from datetime import timedelta
from uuid import UUID

import pytest

from agent_core.adapters.persistence.memory import InMemoryProcessEventRepository
from agent_core.domain.agents import Principal
from agent_core.domain.errors import ConflictError
from agent_core.domain.events import ProcessEvent
from agent_core.ports.events import ProcessEventRepository
from tests.contract.support import NOW


async def assert_process_event_repository_is_append_only_and_derivation_idempotent(
    repository: ProcessEventRepository,
) -> None:
    event = ProcessEvent(
        id=UUID(int=701),
        event_type="policy.profile.loaded",
        actor_type="contract",
        payload={"policy_version": "default@profile+hline"},
        derivation_key="policy.profile.loaded:default@profile+hline",
        created_at=NOW,
    )
    assert await repository.append(event) == event
    assert await repository.append(event) == event
    loaded = await repository.get_by_derivation(event.derivation_key)
    assert loaded == event
    assert loaded is not None
    loaded.payload["policy_version"] = "mutated"
    stored = await repository.get_by_derivation(event.derivation_key)
    assert stored is not None
    assert stored.payload["policy_version"] == "default@profile+hline"
    assert await repository.get_by_derivation("missing") is None
    matching_events = [
        stored_event
        for stored_event in await repository.list("policy.profile.loaded")
        if stored_event.derivation_key == event.derivation_key
    ]
    assert matching_events == [event]

    session_id = UUID(int=702)
    scoped = [
        ProcessEvent(
            id=UUID(int=identifier),
            event_type=event_type,
            actor_type="contract",
            payload={
                "tenant_id": "tenant-a",
                "principal_id": "principal-a",
                "session_id": str(session_id),
            },
            derivation_key=f"memory.provider:{identifier}",
            created_at=NOW + timedelta(seconds=identifier - 702),
        )
        for identifier, event_type in (
            (703, "memory.provider_extraction.completed"),
            (704, "memory.provider_extraction.failed"),
        )
    ]
    for scoped_event in scoped:
        await repository.append(scoped_event)
    await repository.append(
        scoped[-1].model_copy(
            update={
                "id": UUID(int=705),
                "payload": {
                    "tenant_id": "tenant-b",
                    "principal_id": "principal-a",
                    "session_id": str(session_id),
                },
                "derivation_key": "memory.provider:foreign",
                "created_at": NOW + timedelta(seconds=3),
            }
        )
    )
    filtered = await repository.list_filtered(
        tenant_id="tenant-a",
        principal_id="principal-a",
        session_id=session_id,
        event_types=frozenset(
            {
                "memory.provider_extraction.completed",
                "memory.provider_extraction.failed",
            }
        ),
        limit=1,
    )
    assert filtered == [scoped[-1]]
    owner = Principal(tenant_id="tenant-a", principal_id="principal-a")
    item = scoped[-1]
    assert await repository.unfinished(owner, item.event_type) == [item]
    await repository.append(
        item.model_copy(
            update={
                "id": UUID(int=706),
                "event_type": "contract.finished",
                "derivation_key": item.derivation_key + ":finished",
            }
        )
    )
    assert await repository.unfinished(owner, item.event_type) == []
    with pytest.raises(ConflictError):
        await repository.append(event.model_copy(update={"payload": {"changed": True}}))


async def test_process_event_repository_is_append_only_and_derivation_idempotent() -> None:
    await assert_process_event_repository_is_append_only_and_derivation_idempotent(
        InMemoryProcessEventRepository()
    )


@pytest.mark.parametrize("rollback", [True, False])
async def test_duplicate_append_waits_for_outer_transaction(rollback: bool) -> None:
    import asyncio

    from agent_core.adapters.memory.transactions import MemoryTransaction

    transaction = MemoryTransaction()
    repository = InMemoryProcessEventRepository(transaction)
    owner = Principal(tenant_id="tenant-a", principal_id="principal-a")
    pending = ProcessEvent(
        id=UUID(int=900),
        event_type="contract.pending",
        actor_type="contract",
        payload={"tenant_id": owner.tenant_id, "principal_id": owner.principal_id},
        derivation_key="test:pending",
        created_at=NOW,
    )
    await repository.append(pending)
    finished = pending.model_copy(
        update={
            "id": UUID(int=901),
            "event_type": "contract.finished",
            "derivation_key": pending.derivation_key + ":finished",
        }
    )
    started = asyncio.Event()

    async def duplicate() -> ProcessEvent:
        started.set()
        return await repository.append(
            finished.model_copy(update={"created_at": NOW + timedelta(seconds=1)})
        )

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        try:
            async with transaction.transaction():
                with pytest.raises(RuntimeError, match="savepoint"):
                    async with transaction.transaction():
                        await repository.append(finished)
                        raise RuntimeError("savepoint")
                assert await repository.unfinished(owner, pending.event_type) == [pending]
                async with transaction.transaction():
                    await repository.append(finished)
                assert not await repository.unfinished(owner, pending.event_type)
                writer = group.create_task(duplicate())
                await started.wait()
                assert not writer.done()
                reader = group.create_task(repository.unfinished(owner, pending.event_type))
                assert await reader == [pending]
                if rollback:
                    raise ValueError("abort")
        except ValueError as exc:
            assert str(exc) == "abort"
    stored = await repository.get_by_derivation(finished.derivation_key)
    assert stored == writer.result()
    assert stored is not None and stored.created_at == NOW + timedelta(seconds=int(rollback))
    assert not await repository.unfinished(owner, pending.event_type)
