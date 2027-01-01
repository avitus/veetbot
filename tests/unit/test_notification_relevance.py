"""Which owner notifications still call for attention (notifications-and-devices.md).

Dispatch and delivered-alert cleanup share one rule. These cases pin its
decision table directly: a run's result receipt clears only result alerts, an
expiry is a separate reason from staleness, and a notification about nothing
the owner can resolve is never stale.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.adapters.persistence.unit_of_work import MemoryUnitOfWorkFactory
from agent_core.application.notification_producer import NotificationProducer
from agent_core.application.notification_relevance import notification_obsolete
from agent_core.domain.notifications import Notification, NotificationKind
from agent_core.domain.runs import Run, RunCheckpoint, RunStatus
from agent_core.domain.schedules import OccurrenceDisposition
from tests.contract.support import NOW, memory_uow_factory, principal, run
from tests.contract.test_approval_repository_contract import request as approval_request
from tests.unit.test_notification_dispatcher_m12 import _broadcast_notification
from tests.unit.test_notification_producer_m12 import _occurrence, _revision, _schedule

QUESTION_ID = UUID(int=920)


async def _stack() -> tuple[FixedClock, MemoryUnitOfWorkFactory, NotificationProducer]:
    clock, factory = await memory_uow_factory()
    return clock, factory, NotificationProducer(clock=clock, ids=SequenceIdFactory())


async def _only_row(factory: MemoryUnitOfWorkFactory, kind: NotificationKind) -> Notification:
    async with factory() as uow:
        [row] = [
            row
            for row in await uow.notification_outbox.list(principal(), limit=10)
            if row.kind is kind
        ]
    return row


async def _obsolete(
    factory: MemoryUnitOfWorkFactory,
    clock: FixedClock,
    row: Notification,
    *,
    include_expiry: bool = True,
) -> bool:
    async with factory() as uow:
        return await notification_obsolete(uow, row, clock.now(), include_expiry=include_expiry)


async def _failure_alert(
    factory: MemoryUnitOfWorkFactory, producer: NotificationProducer, stored: Run
) -> Notification:
    async with factory() as uow:
        await uow.runs.create(stored)
        assert await producer.for_run_transition(
            uow,
            run=stored.model_copy(update={"status": RunStatus.FAILED}),
            principal_id=principal().principal_id,
            status=RunStatus.FAILED,
        )
    return await _only_row(factory, NotificationKind.RUN_FAILED)


@pytest.mark.parametrize(
    ("stored", "obsolete"),
    [
        (RunStatus.FAILED, False),
        # A resumed run is no longer the failure the alert announced.
        (RunStatus.RUNNING, True),
        (RunStatus.COMPLETED, True),
    ],
)
async def test_a_failure_alert_lasts_while_the_run_is_still_failed(
    stored: RunStatus, obsolete: bool
) -> None:
    clock, factory, producer = await _stack()
    row = await _failure_alert(factory, producer, run(status=stored))

    assert await _obsolete(factory, clock, row) is obsolete


async def test_a_seen_result_clears_its_failure_alert() -> None:
    clock, factory, producer = await _stack()
    failed = run(status=RunStatus.FAILED)
    row = await _failure_alert(factory, producer, failed)
    assert not await _obsolete(factory, clock, row)

    async with factory() as uow:
        await uow.notification_outbox.mark_runs_seen(principal(), (failed.id,), clock.now())

    assert await _obsolete(factory, clock, row)


@pytest.mark.parametrize(
    ("stored", "seen", "obsolete"),
    [
        (RunStatus.COMPLETED, False, False),
        (RunStatus.FAILED, False, False),
        (RunStatus.CANCELLED, False, False),
        (RunStatus.COMPLETED, True, True),
        # The report describes a result; a run that is active again has none yet.
        (RunStatus.RUNNING, False, True),
    ],
)
async def test_a_schedule_report_lasts_until_its_result_is_seen(
    stored: RunStatus, seen: bool, obsolete: bool
) -> None:
    clock, factory, producer = await _stack()
    finished = run(status=RunStatus.COMPLETED)
    async with factory() as uow:
        await uow.runs.create(finished.model_copy(update={"status": stored}))
        assert await producer.for_schedule_run_accounted(
            uow,
            schedule=_schedule(),
            occurrence=_occurrence(OccurrenceDisposition.MATERIALIZED, with_run=True),
            revision=_revision(),
            run=finished,
        )
        if seen:
            await uow.notification_outbox.mark_runs_seen(principal(), (finished.id,), clock.now())
    row = await _only_row(factory, NotificationKind.SCHEDULE_RUN_FINISHED)

    assert await _obsolete(factory, clock, row) is obsolete


@pytest.mark.parametrize(
    ("outstanding", "obsolete"),
    [
        (QUESTION_ID, False),
        (UUID(int=921), True),
        # No checkpoint names a question, so nothing is waiting for this answer.
        (None, True),
    ],
)
async def test_a_question_lasts_while_the_run_still_waits_for_that_answer(
    outstanding: UUID | None, obsolete: bool
) -> None:
    clock, factory, producer = await _stack()
    waiting = run(status=RunStatus.WAITING_FOR_USER)
    async with factory() as uow:
        await uow.runs.create(waiting)
        if outstanding is not None:
            await uow.checkpoints.write(
                waiting.id,
                RunCheckpoint(
                    run_id=waiting.id,
                    version=1,
                    status=waiting.status,
                    working_state={"outstanding_question_id": str(outstanding)},
                    created_at=NOW,
                ),
                full=True,
            )
        assert await producer.for_run_transition(
            uow,
            run=waiting,
            principal_id=principal().principal_id,
            status=RunStatus.WAITING_FOR_USER,
            question_id=QUESTION_ID,
        )
    row = await _only_row(factory, NotificationKind.QUESTION_ASKED)

    assert await _obsolete(factory, clock, row) is obsolete


async def test_a_result_receipt_never_clears_a_pending_question_or_approval() -> None:
    """Receipts suppress result alerts only; the owner still has to answer these."""
    clock, factory, producer = await _stack()
    waiting = run(status=RunStatus.WAITING_FOR_USER)
    approval = approval_request()
    async with factory() as uow:
        await uow.runs.create(waiting)
        await uow.checkpoints.write(
            waiting.id,
            RunCheckpoint(
                run_id=waiting.id,
                version=1,
                status=waiting.status,
                working_state={"outstanding_question_id": str(QUESTION_ID)},
                created_at=NOW,
            ),
            full=True,
        )
        await uow.approvals.create(approval)
        assert await producer.for_run_transition(
            uow,
            run=waiting,
            principal_id=principal().principal_id,
            status=RunStatus.WAITING_FOR_USER,
            question_id=QUESTION_ID,
        )
        assert await producer.for_run_transition(
            uow,
            run=waiting,
            principal_id=principal().principal_id,
            status=RunStatus.WAITING_FOR_APPROVAL,
            approval_id=approval.id,
            approval_expires_at=approval.expires_at,
        )
        await uow.notification_outbox.mark_runs_seen(principal(), (waiting.id,), clock.now())

    for kind in (NotificationKind.QUESTION_ASKED, NotificationKind.APPROVAL_REQUESTED):
        row = await _only_row(factory, kind)
        assert not await _obsolete(factory, clock, row), kind


async def test_an_alert_about_no_run_is_never_stale_and_expiry_is_judged_apart() -> None:
    """The dispatcher settles an expired row `expired`, and only a stale one `superseded`."""
    clock, factory, _producer = await _stack()
    alert = _broadcast_notification().model_copy(update={"expires_at": NOW + timedelta(hours=1)})
    async with factory() as uow:
        assert await uow.notification_outbox.enqueue(alert) is not None
    row = await _only_row(factory, NotificationKind.OPS_ALERT)

    assert not await _obsolete(factory, clock, row)
    clock.advance(timedelta(hours=1))
    assert await _obsolete(factory, clock, row)
    assert not await _obsolete(factory, clock, row, include_expiry=False)
