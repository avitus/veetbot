"""Cross-device attention: acknowledgements and obsolete delivered alerts."""

from dataclasses import replace
from uuid import UUID

import pytest

from agent_core.bootstrap import build
from agent_core.domain.schedules import OccurrenceDisposition
from agent_core.policy.scopes import PLATFORM_SCOPES
from tests.contract.support import principal
from tests.gates.test_notification_api_m12 import _client
from tests.integration.m2_support import memory_settings


async def test_report_read_state_is_shared_and_new_runs_remain_unread() -> None:
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import agent, run, session

    owner = principal().model_copy(update={"scopes": set(PLATFORM_SCOPES)})
    settings = replace(
        memory_settings(), notification_api_enabled=True, notification_dispatch_enabled=True
    )
    async with build(settings=settings, storage="memory", principal=owner) as composition:
        completed = run(status=RunStatus.COMPLETED)
        newer = completed.model_copy(update={"id": UUID(int=9002)})
        active = completed.model_copy(update={"id": UUID(int=9003), "status": RunStatus.RUNNING})
        failed = completed.model_copy(update={"id": UUID(int=9004), "status": RunStatus.FAILED})
        async with composition.uow_factory() as uow:
            await uow.agents.put(agent())
            await uow.sessions.create(session())
            for value in (completed, newer, active, failed):
                await uow.runs.create(value)
        query = {"query_run_ids": [str(value.id) for value in (completed, newer, active, failed)]}
        async with _client(composition) as device_a, _client(composition) as device_b:
            response = await device_b.post("/v1/notifications/sync", json=query)
            assert response.status_code == 200
            assert set(response.json()["unread_run_ids"]) == {str(completed.id), str(newer.id)}
            for _ in range(2):
                read = await device_a.post(
                    "/v1/notifications/sync", json={**query, "seen_run_ids": [str(completed.id)]}
                )
                assert read.status_code == 200
                assert read.json()["unread_run_ids"] == [str(newer.id)]
            response = await device_b.post("/v1/notifications/sync", json=query)
            assert response.json()["unread_run_ids"] == [str(newer.id)]
            oversized = await device_b.post(
                "/v1/notifications/sync", json={"query_run_ids": [str(completed.id)] * 101}
            )
            assert oversized.status_code == 400
        stranger = owner.model_copy(update={"principal_id": "stranger"})
        async with _client(composition, principal=stranger) as client:
            response = await client.post(
                "/v1/notifications/sync",
                json={"query_run_ids": [str(completed.id), str(UUID(int=999))]},
            )
            assert response.status_code == 200
            assert response.json()["unread_run_ids"] == []


async def test_sync_validates_scope_body_and_unknown_runs_without_partial_success() -> None:
    owner = principal().model_copy(update={"scopes": set(PLATFORM_SCOPES) | {"notification.write"}})
    settings = replace(
        memory_settings(), notification_api_enabled=True, notification_dispatch_enabled=True
    )
    async with build(settings=settings, storage="memory", principal=owner) as composition:
        async with _client(composition) as client:
            response = await client.post(
                "/v1/notifications/sync",
                json={"delivered_notification_ids": [], "seen_run_ids": []},
            )
            assert response.status_code == 200
            assert response.json() == {"obsolete_notification_ids": [], "unread_run_ids": []}
            invalid = await client.post(
                "/v1/notifications/sync", json={"seen_run_ids": ["not-uuid"]}
            )
            assert invalid.status_code == 400
            extra = await client.post("/v1/notifications/sync", json={"clear_everything": True})
            assert extra.status_code == 400
            missing = await client.post(
                "/v1/notifications/sync", json={"seen_run_ids": [str(UUID(int=999))]}
            )
            assert missing.status_code == 404
            oversized = await client.post(
                "/v1/notifications/sync",
                json={"delivered_notification_ids": [str(UUID(int=1))] * 201},
            )
            assert oversized.status_code == 400
            from agent_core.domain.runs import RunStatus
            from tests.contract.support import agent, run, session

            async with composition.uow_factory() as uow:
                await uow.agents.put(agent())
                await uow.sessions.create(session())
                completed = run(status=RunStatus.COMPLETED)
                await uow.runs.create(completed)
            for _ in range(2):
                seen = await client.post(
                    "/v1/notifications/sync", json={"seen_run_ids": [str(completed.id)]}
                )
                assert seen.status_code == 200
            async with composition.uow_factory() as uow:
                assert await uow.notification_outbox.run_seen(owner, completed.id)
        reader = owner.model_copy(update={"scopes": {"notification.read"}})
        async with _client(composition, principal=reader) as client:
            denied = await client.post("/v1/notifications/sync", json={})
            assert denied.status_code == 403


async def test_read_receipt_precedes_enqueue_and_cleanup_preserves_pending_requests() -> None:
    """A read receipt before enqueue suppresses delivery, and cleanup keeps pending requests."""
    from datetime import timedelta

    from agent_core.adapters.determinism import SequenceIdFactory
    from agent_core.adapters.push import FakePushTransport
    from agent_core.application.device_management import NotificationInboxService
    from agent_core.application.notification_producer import NotificationProducer
    from agent_core.domain.notifications import NotificationStatus, NotificationSyncRequest
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import NOW, memory_uow_factory, run
    from tests.contract.test_approval_repository_contract import request as approval_request
    from tests.contract.test_device_registry_contract import device
    from tests.unit.test_notification_dispatcher_m12 import _dispatcher
    from tests.unit.test_notification_producer_m12 import _occurrence, _revision, _schedule

    clock, factory = await memory_uow_factory()
    ids = SequenceIdFactory()
    owner = principal().model_copy(update={"scopes": {"notification.write"}})
    service = NotificationInboxService(uow_factory=factory, clock=clock)
    completed = run(status=RunStatus.COMPLETED)
    async with factory() as uow:
        await uow.runs.create(completed)
        await uow.devices.upsert(device(), owner)
    receipt = NotificationSyncRequest(seen_run_ids=[completed.id])
    await service.sync(owner, receipt)
    await service.sync(owner, receipt)  # replay is harmless
    producer = NotificationProducer(clock=clock, ids=ids)
    approval = approval_request()
    async with factory() as uow:
        await producer.for_schedule_run_accounted(
            uow,
            schedule=_schedule(),
            occurrence=_occurrence(OccurrenceDisposition.MATERIALIZED, with_run=True),
            revision=_revision(),
            run=completed,
        )
        await uow.approvals.create(approval)
        await producer.for_run_transition(
            uow,
            run=completed,
            principal_id=owner.principal_id,
            status=RunStatus.WAITING_FOR_APPROVAL,
            approval_id=approval.id,
            approval_expires_at=approval.expires_at,
        )
        rows = await uow.notification_outbox.list(owner, limit=10)
    from agent_core.domain.notifications import NotificationKind

    result = next(row for row in rows if row.kind is NotificationKind.SCHEDULE_RUN_FINISHED)
    pending = next(row for row in rows if row.kind is NotificationKind.APPROVAL_REQUESTED)
    assert result.next_attempt_at == NOW + timedelta(seconds=90)
    response = await service.sync(
        owner,
        NotificationSyncRequest(delivered_notification_ids=[result.id, pending.id, UUID(int=999)]),
    )
    assert response.obsolete_notification_ids == [result.id]
    transport = FakePushTransport()
    dispatcher = _dispatcher(factory, clock, ids, transport)
    assert await dispatcher.run_once() == 0
    clock.advance(timedelta(seconds=30))
    assert await dispatcher.run_once() == 0
    clock.advance(timedelta(seconds=59))
    assert await dispatcher.run_once() == 0
    clock.advance(timedelta(seconds=1))
    assert await dispatcher.run_once() == 2
    assert len(transport.calls) == 1
    async with factory() as uow:
        [settled] = await uow.notification_outbox.get_many(owner, (result.id,))
    assert settled.status is NotificationStatus.SUPERSEDED


async def test_sync_rejects_active_and_foreign_runs_before_writing_receipts() -> None:
    import pytest

    from agent_core.application.device_management import NotificationInboxService
    from agent_core.domain.errors import ConflictError, NotFoundError
    from agent_core.domain.notifications import NotificationSyncRequest
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import memory_uow_factory, run

    clock, factory = await memory_uow_factory()
    owner = principal().model_copy(update={"scopes": {"notification.write"}})
    service = NotificationInboxService(uow_factory=factory, clock=clock)
    completed = run(status=RunStatus.COMPLETED)
    active = run(status=RunStatus.RUNNING).model_copy(update={"id": UUID(int=9001)})
    async with factory() as uow:
        await uow.runs.create(completed)
        await uow.runs.create(active)
    with pytest.raises(ConflictError):
        await service.sync(owner, NotificationSyncRequest(seen_run_ids=[completed.id, active.id]))
    async with factory() as uow:
        assert not await uow.notification_outbox.run_seen(owner, completed.id)
    stranger = owner.model_copy(update={"principal_id": "stranger"})
    with pytest.raises(NotFoundError):
        await service.sync(stranger, NotificationSyncRequest(seen_run_ids=[completed.id]))


@pytest.mark.parametrize("reply_send", [False, True])
async def test_operational_email_failure_cleanup_preserves_chat_alerts(reply_send: bool) -> None:
    """Verify that operational email failure cleanup preserves chat alerts."""
    from agent_core.adapters.determinism import SequenceIdFactory
    from agent_core.adapters.push import FakePushTransport
    from agent_core.application.device_management import NotificationInboxService
    from agent_core.application.notification_producer import NotificationProducer
    from agent_core.domain.notifications import NotificationStatus, NotificationSyncRequest
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import memory_uow_factory, run, session
    from tests.contract.test_device_registry_contract import device
    from tests.unit.test_notification_dispatcher_m12 import _dispatcher

    clock, factory = await memory_uow_factory()
    ids = SequenceIdFactory()
    owner = principal().model_copy(update={"scopes": {"notification.write"}})
    operational = session().model_copy(
        update={"id": UUID(int=9401), "metadata": {"email_operational": True}}
    )
    if reply_send:
        operational.metadata["email_thread_id"] = str(UUID(int=9403))
    hidden_run = run(status=RunStatus.FAILED).model_copy(
        update={"id": UUID(int=9402), "session_id": operational.id}
    )
    chat_run = run(status=RunStatus.FAILED)
    producer = NotificationProducer(clock=clock, ids=ids)
    async with factory() as uow:
        await uow.sessions.create(operational)
        await uow.devices.upsert(device(), owner)
        for failed in (hidden_run, chat_run):
            await uow.runs.create(failed)
            assert await producer.for_run_transition(
                uow, run=failed, principal_id=owner.principal_id, status=RunStatus.FAILED
            )
        rows = await uow.notification_outbox.list(owner, limit=10)
    internal = next(row for row in rows if row.run_id == hidden_run.id)
    chat = next(row for row in rows if row.run_id == chat_run.id)
    service = NotificationInboxService(uow_factory=factory, clock=clock)
    response = await service.sync(
        owner, NotificationSyncRequest(delivered_notification_ids=[internal.id, chat.id])
    )
    assert response.obsolete_notification_ids == ([] if reply_send else [internal.id])
    transport = FakePushTransport()
    assert await _dispatcher(factory, clock, ids, transport).run_once() == 2
    assert len(transport.calls) == (2 if reply_send else 1)
    async with factory() as uow:
        [settled] = await uow.notification_outbox.get_many(owner, (internal.id,))
        assert settled.status is (
            NotificationStatus.DISPATCHED if reply_send else NotificationStatus.SUPERSEDED
        )
        assert (await uow.runs.get(hidden_run.id, owner)).status is RunStatus.FAILED
        assert (await uow.sessions.get(operational.id, owner)).metadata["email_operational"] is True


async def test_a_failed_refresh_on_entry_is_never_pushed_but_a_timer_failure_is() -> None:
    """ADR-0320: the tile reports an entry refresh; a failed timer run still alerts."""
    from agent_core.adapters.determinism import SequenceIdFactory
    from agent_core.adapters.push import FakePushTransport
    from agent_core.application.notification_producer import NotificationProducer
    from agent_core.domain.notifications import NotificationStatus
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import memory_uow_factory, run, session
    from tests.contract.test_device_registry_contract import device
    from tests.unit.test_notification_dispatcher_m12 import _dispatcher

    clock, factory = await memory_uow_factory()
    ids = SequenceIdFactory()
    owner = principal()
    on_entry = session().model_copy(
        update={
            "id": UUID(int=9501),
            "metadata": {"cockpit_refresh": True, "cockpit_entry_refresh": True},
        }
    )
    on_timer = session().model_copy(
        update={"id": UUID(int=9503), "metadata": {"cockpit_refresh": True}}
    )
    entry_run = run(status=RunStatus.FAILED).model_copy(
        update={"id": UUID(int=9502), "session_id": on_entry.id}
    )
    timer_run = run(status=RunStatus.FAILED).model_copy(
        update={"id": UUID(int=9504), "session_id": on_timer.id}
    )
    producer = NotificationProducer(clock=clock, ids=ids)
    async with factory() as uow:
        await uow.devices.upsert(device(), owner)
        for hidden, failed in ((on_entry, entry_run), (on_timer, timer_run)):
            await uow.sessions.create(hidden)
            await uow.runs.create(failed)
            assert await producer.for_run_transition(
                uow, run=failed, principal_id=owner.principal_id, status=RunStatus.FAILED
            )
        rows = await uow.notification_outbox.list(owner, limit=10)
    quiet = next(row for row in rows if row.run_id == entry_run.id)
    loud = next(row for row in rows if row.run_id == timer_run.id)
    transport = FakePushTransport()
    assert await _dispatcher(factory, clock, ids, transport).run_once() == 2
    assert len(transport.calls) == 1
    async with factory() as uow:
        [settled] = await uow.notification_outbox.get_many(owner, (quiet.id,))
        [sent] = await uow.notification_outbox.get_many(owner, (loud.id,))
    assert settled.status is NotificationStatus.SUPERSEDED
    assert sent.status is not NotificationStatus.SUPERSEDED


async def test_one_alert_per_device_for_the_same_scheduled_failure() -> None:
    from datetime import timedelta

    from agent_core.adapters.determinism import SequenceIdFactory
    from agent_core.adapters.push import FakePushTransport
    from agent_core.application.notification_producer import NotificationProducer
    from agent_core.domain.notifications import NotificationKind
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import memory_uow_factory, run
    from tests.contract.test_device_registry_contract import device
    from tests.unit.test_notification_dispatcher_m12 import _dispatcher
    from tests.unit.test_notification_producer_m12 import _occurrence, _revision, _schedule

    clock, factory = await memory_uow_factory()
    ids = SequenceIdFactory()
    owner = principal()
    failed = run(status=RunStatus.FAILED)
    producer = NotificationProducer(clock=clock, ids=ids)
    transport = FakePushTransport()
    dispatcher = _dispatcher(factory, clock, ids, transport)
    async with factory() as uow:
        await uow.devices.upsert(device(), owner)
        second = device(
            device_id=UUID(int=942),
            client_device_id="schedule-only",
            token=ids.new_id().hex,
            muted_kinds=frozenset({NotificationKind.RUN_FAILED}),
        )
        await uow.devices.upsert(second, owner)
        await uow.runs.create(failed)
        assert await producer.for_run_transition(
            uow, run=failed, principal_id=owner.principal_id, status=RunStatus.FAILED
        )
    assert await dispatcher.run_once() == 1
    assert len(transport.calls) == 1
    async with factory() as uow:
        assert await producer.for_schedule_run_accounted(
            uow,
            schedule=_schedule(),
            revision=_revision(),
            run=failed,
            occurrence=_occurrence(OccurrenceDisposition.MATERIALIZED, with_run=True),
        )
    clock.advance(timedelta(seconds=91))
    assert await dispatcher.run_once() == 1
    assert [target.device_id for target, _ in transport.calls] == [device().id, second.id]
