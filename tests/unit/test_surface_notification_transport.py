"""A surface notification reveals only what the pairing may read (inbound-surfaces.md).

The notification payload is content-free, so the surface role reads the detail
as the paired principal with the pairing's scopes intersected with the
principal's current ones. These cases pin the denials around the delivered
path the Milestone 14, inbound surfaces, gate covers: a missing scope leaves
the generic notice, a stale question is not revealed, and a revoked pairing or
a disabled principal receives nothing at all.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from pydantic import SecretStr

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.identity import ConfiguredSchedulePrincipalDirectory
from agent_core.adapters.persistence.unit_of_work import MemoryUnitOfWorkFactory
from agent_core.adapters.whatsapp import WhatsAppDeliveryService
from agent_core.application.surface_worker import (
    SurfaceNotificationTransport,
    SurfaceReplyDispatcher,
)
from agent_core.application.trajectory_service import TrajectoryRedactor
from agent_core.domain.devices import PushProvider, PushTarget
from agent_core.domain.notifications import (
    NOTIFICATION_TITLES,
    DeliveryOutcome,
    NotificationKind,
    NotificationPayload,
    PushMessage,
)
from agent_core.domain.runs import RunCheckpoint, RunStatus
from agent_core.domain.surfaces import (
    Pairing,
    SurfaceTransportOutcome,
    SurfaceTransportResult,
)
from tests.contract.support import memory_uow_factory, principal, run
from tests.contract.test_approval_repository_contract import request as approval_request

NOW = datetime(2026, 9, 11, 15, 0, tzinfo=UTC)
SURFACE_ID = UUID("00000000-0000-4000-8000-000000001480")
NOTIFICATION_ID = UUID("00000000-0000-4000-8000-000000001481")
QUESTION_ID = UUID("00000000-0000-4000-8000-000000001482")
CHAT = "12345"
QUESTION = "Send the report now?"


class _Chat:
    """The paired chat: records what reached it and answers as scripted."""

    def __init__(self, *outcomes: SurfaceTransportResult) -> None:
        self.sent: list[str] = []
        self.templates: list[str] = []
        self._outcomes = list(outcomes)

    def _answer(self) -> SurfaceTransportResult:
        if self._outcomes:
            return self._outcomes.pop(0)
        return SurfaceTransportResult(outcome=SurfaceTransportOutcome.DELIVERED)

    async def __call__(
        self, chat_ref: str, text: str, *, last_inbound_at: datetime | None, now: datetime
    ) -> SurfaceTransportResult:
        assert chat_ref == CHAT
        assert now == NOW
        del last_inbound_at
        self.sent.append(text)
        return self._answer()

    async def send_text(self, chat_ref: str, text: str) -> SurfaceTransportResult:
        return await self(chat_ref, text, last_inbound_at=None, now=NOW)

    async def send_update_template(self, chat_ref: str) -> SurfaceTransportResult:
        self.templates.append(chat_ref)
        return self._answer()


async def _paired(
    *,
    granted: Iterable[str],
    revoked: bool = False,
    last_message_at: datetime | None = NOW,
    outstanding: UUID | None = QUESTION_ID,
) -> MemoryUnitOfWorkFactory:
    """One paired chat, a run waiting on a question, and a pending approval."""
    _, uow_factory = await memory_uow_factory()
    waiting = run(status=RunStatus.WAITING_FOR_USER)
    async with uow_factory() as uow:
        await uow.surfaces.pairings.create_pairing(
            Pairing(
                id=UUID("00000000-0000-4000-8000-000000001483"),
                surface_id=SURFACE_ID,
                tenant_id=principal().tenant_id,
                principal_id=principal().principal_id,
                sender_id=CHAT,
                granted_scopes=frozenset(granted),
                paired_at=NOW - timedelta(days=2),
                last_message_at=last_message_at,
                revoked_at=NOW - timedelta(hours=1) if revoked else None,
                revoked_by=principal().principal_id if revoked else None,
            )
        )
        await uow.runs.create(waiting)
        if outstanding is not None:
            await uow.checkpoints.write(
                waiting.id,
                RunCheckpoint(
                    run_id=waiting.id,
                    version=1,
                    status=RunStatus.WAITING_FOR_USER,
                    working_state={
                        "outstanding_question_id": str(outstanding),
                        "outstanding_question_text": QUESTION,
                    },
                    created_at=NOW,
                ),
                full=True,
            )
        await uow.approvals.create(approval_request())
    return uow_factory


def _transport(
    uow_factory: MemoryUnitOfWorkFactory,
    chat: _Chat,
    *,
    current: Iterable[str],
    enabled: bool = True,
    provider: PushProvider = PushProvider.TELEGRAM,
    policies: dict[PushProvider, Any] | None = None,
    redactor: TrajectoryRedactor | None = None,
    chunk_size: int = 4096,
) -> SurfaceNotificationTransport:
    owner = principal().model_copy(update={"scopes": set(current)})
    return SurfaceNotificationTransport(
        uow_factory=uow_factory,
        principals=ConfiguredSchedulePrincipalDirectory(owner, enabled=enabled),
        deliveries={provider: chat},
        template_policies=policies,
        clock=FixedClock(NOW),
        redactor=redactor or TrajectoryRedactor(),
        chunk_size=chunk_size,
    )


def _target(provider: PushProvider = PushProvider.TELEGRAM) -> PushTarget:
    return PushTarget(device_id=SURFACE_ID, provider=provider, token=SecretStr(CHAT))


def _message(kind: NotificationKind) -> PushMessage:
    waiting = run(status=RunStatus.WAITING_FOR_USER)
    approval = approval_request()
    references: dict[str, Any] = {"session_id": waiting.session_id, "run_id": waiting.id}
    if kind is NotificationKind.QUESTION_ASKED:
        references.update(status=RunStatus.WAITING_FOR_USER, question_id=QUESTION_ID)
    elif kind is NotificationKind.APPROVAL_REQUESTED:
        references.update(status=RunStatus.WAITING_FOR_APPROVAL, approval_id=approval.id)
    else:
        references.update(status=RunStatus.FAILED)
    return PushMessage(
        notification_id=NOTIFICATION_ID,
        dedupe_key=f"unit:{kind.value}",
        payload=NotificationPayload(
            kind=kind,
            title=NOTIFICATION_TITLES[kind],
            notification_id=NOTIFICATION_ID,
            **references,
        ),
        priority=10,
    )


def _short(identifier: UUID) -> str:
    return str(identifier).split("-", 1)[0]


# --- approvals ----------------------------------------------------------------


async def test_an_approval_reaches_the_chat_with_its_summary_and_both_commands() -> None:
    uow_factory = await _paired(granted={"approval.read"})
    chat = _Chat()
    approval = approval_request()

    outcome = await _transport(uow_factory, chat, current={"approval.read"}).deliver(
        _target(), _message(NotificationKind.APPROVAL_REQUESTED)
    )

    short = _short(approval.id)
    assert outcome.outcome is DeliveryOutcome.DELIVERED
    assert chat.sent == [
        f"Approval needed\n{approval.action_summary}\nID: {short}\n"
        f"/approve {short} or /deny {short}"
    ]


@pytest.mark.parametrize(
    ("granted", "current"),
    [
        # The pairing was never given the scope.
        ({"run.read"}, {"run.read", "approval.read"}),
        # The principal has since lost it: the ceiling is recomputed at every send.
        ({"run.read", "approval.read"}, {"run.read"}),
        (set(), set()),
    ],
)
async def test_an_approval_without_the_read_scope_is_a_generic_notice(
    granted: set[str], current: set[str]
) -> None:
    uow_factory = await _paired(granted=granted)
    chat = _Chat()
    approval = approval_request()

    outcome = await _transport(uow_factory, chat, current=current).deliver(
        _target(), _message(NotificationKind.APPROVAL_REQUESTED)
    )

    short = _short(approval.id)
    assert outcome.outcome is DeliveryOutcome.DELIVERED
    [sent] = chat.sent
    title = NOTIFICATION_TITLES[NotificationKind.APPROVAL_REQUESTED]
    assert sent == f"{title}\nID: {short}\n/approve {short} or /deny {short}"
    assert approval.action_summary not in sent


async def test_a_secret_in_an_approval_summary_is_redacted_before_it_leaves() -> None:
    uow_factory = await _paired(granted={"approval.read"})
    chat = _Chat()

    await _transport(
        uow_factory,
        chat,
        current={"approval.read"},
        redactor=TrajectoryRedactor((("tenant", "demo write"),)),
    ).deliver(_target(), _message(NotificationKind.APPROVAL_REQUESTED))

    [sent] = chat.sent
    assert "demo write" not in sent
    assert "Record a [redacted:tenant]." in sent


# --- questions ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("granted", "current", "outstanding"),
    [
        ({"approval.read"}, {"run.read", "approval.read"}, QUESTION_ID),
        ({"run.read"}, {"approval.read"}, QUESTION_ID),
        # The run now waits on a later question; the earlier text is not this one's.
        ({"run.read"}, {"run.read"}, UUID(int=99)),
        # No checkpoint records a question at all.
        ({"run.read"}, {"run.read"}, None),
    ],
)
async def test_a_question_the_pairing_may_not_read_or_that_is_stale_is_a_generic_notice(
    granted: set[str], current: set[str], outstanding: UUID | None
) -> None:
    uow_factory = await _paired(granted=granted, outstanding=outstanding)
    chat = _Chat()

    outcome = await _transport(uow_factory, chat, current=current).deliver(
        _target(), _message(NotificationKind.QUESTION_ASKED)
    )

    assert outcome.outcome is DeliveryOutcome.DELIVERED
    title = NOTIFICATION_TITLES[NotificationKind.QUESTION_ASKED]
    # A question is answered by a plain reply, so it carries no command.
    assert chat.sent == [f"{title}\nID: {_short(QUESTION_ID)}"]


async def test_a_notice_that_asks_nothing_is_only_its_title() -> None:
    uow_factory = await _paired(granted={"run.read", "approval.read"})
    chat = _Chat()

    outcome = await _transport(uow_factory, chat, current={"run.read", "approval.read"}).deliver(
        _target(), _message(NotificationKind.RUN_FAILED)
    )

    assert outcome.outcome is DeliveryOutcome.DELIVERED
    assert chat.sent == [NOTIFICATION_TITLES[NotificationKind.RUN_FAILED]]


# --- who receives nothing -----------------------------------------------------


async def test_a_revoked_pairing_receives_nothing() -> None:
    uow_factory = await _paired(granted={"run.read"}, revoked=True)
    chat = _Chat()

    outcome = await _transport(uow_factory, chat, current={"run.read"}).deliver(
        _target(), _message(NotificationKind.QUESTION_ASKED)
    )

    assert outcome.outcome is DeliveryOutcome.REJECTED
    assert outcome.provider_reason == "surface.pairing_unavailable"
    assert chat.sent == []


async def test_a_chat_that_was_never_paired_receives_nothing() -> None:
    uow_factory = await _paired(granted={"run.read"})
    chat = _Chat()
    stranger = PushTarget(
        device_id=SURFACE_ID, provider=PushProvider.TELEGRAM, token=SecretStr("99999")
    )

    outcome = await _transport(uow_factory, chat, current={"run.read"}).deliver(
        stranger, _message(NotificationKind.QUESTION_ASKED)
    )

    assert outcome.outcome is DeliveryOutcome.REJECTED
    assert outcome.provider_reason == "surface.pairing_unavailable"
    assert chat.sent == []


async def test_a_disabled_principal_receives_nothing() -> None:
    uow_factory = await _paired(granted={"run.read"})
    chat = _Chat()

    outcome = await _transport(uow_factory, chat, current={"run.read"}, enabled=False).deliver(
        _target(), _message(NotificationKind.QUESTION_ASKED)
    )

    assert outcome.outcome is DeliveryOutcome.REJECTED
    assert outcome.provider_reason == "surface.principal_unavailable"
    assert chat.sent == []


async def test_a_provider_this_role_cannot_deliver_is_rejected_before_any_read() -> None:
    uow_factory = await _paired(granted={"run.read"})
    chat = _Chat()

    outcome = await _transport(uow_factory, chat, current={"run.read"}).deliver(
        _target(PushProvider.WHATSAPP), _message(NotificationKind.QUESTION_ASKED)
    )

    assert outcome.outcome is DeliveryOutcome.REJECTED
    assert outcome.provider_reason == "surface.provider_unsupported"
    assert chat.sent == []


# --- delivery -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "delivery"),
    [
        (SurfaceTransportOutcome.RETRY, DeliveryOutcome.RETRY),
        (SurfaceTransportOutcome.REJECTED, DeliveryOutcome.REJECTED),
    ],
)
async def test_a_chunk_that_fails_stops_the_send_and_keeps_its_closed_reason(
    failure: SurfaceTransportOutcome, delivery: DeliveryOutcome
) -> None:
    uow_factory = await _paired(granted={"run.read"})
    chat = _Chat(
        SurfaceTransportResult(outcome=SurfaceTransportOutcome.DELIVERED),
        SurfaceTransportResult(outcome=failure, reason_code="surface.transport_unavailable"),
    )

    outcome = await _transport(uow_factory, chat, current={"run.read"}, chunk_size=12).deliver(
        _target(), _message(NotificationKind.QUESTION_ASKED)
    )

    assert outcome.outcome is delivery
    assert outcome.provider_reason == "surface.transport_unavailable"
    # The question needs more than two chunks; nothing follows the one that failed.
    assert len(chat.sent) == 2


@pytest.mark.parametrize(
    ("last_message_at", "templates", "texts"),
    [
        (NOW - timedelta(hours=23), 0, 1),
        (NOW - timedelta(hours=25), 1, 0),
        (None, 1, 0),
    ],
)
async def test_outside_the_whatsapp_window_only_the_template_leaves(
    last_message_at: datetime | None, templates: int, texts: int
) -> None:
    """The question is read either way; outside the window none of it is sent."""
    uow_factory = await _paired(granted={"run.read"}, last_message_at=last_message_at)
    chat = _Chat()

    outcome = await _transport(
        uow_factory,
        chat,
        current={"run.read"},
        provider=PushProvider.WHATSAPP,
        policies={PushProvider.WHATSAPP: WhatsAppDeliveryService(transport=chat)},
    ).deliver(_target(PushProvider.WHATSAPP), _message(NotificationKind.QUESTION_ASKED))

    assert outcome.outcome is DeliveryOutcome.DELIVERED
    assert (len(chat.templates), len(chat.sent)) == (templates, texts)
    assert chat.templates == [CHAT] * templates
    if texts:
        assert chat.sent == [f"{QUESTION}\nID: {_short(QUESTION_ID)}"]


@pytest.mark.parametrize("options", [{"deliveries": {}}, {"chunk_size": 0}, {"chunk_size": -1}])
async def test_a_notification_transport_needs_a_delivery_and_a_positive_chunk(
    options: dict[str, Any],
) -> None:
    _, uow_factory = await memory_uow_factory()
    values: dict[str, Any] = {
        "uow_factory": uow_factory,
        "principals": ConfiguredSchedulePrincipalDirectory(principal()),
        "deliveries": {PushProvider.TELEGRAM: _Chat()},
        "template_policies": None,
        "clock": FixedClock(NOW),
        "redactor": TrajectoryRedactor(),
    }
    values.update(options)

    with pytest.raises(ValueError, match="requires bounded deliveries"):
        SurfaceNotificationTransport(**values)


# --- replies ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "final_message", "text"),
    [
        (RunStatus.COMPLETED, "The answer.", "The answer."),
        (RunStatus.FAILED, "provider said: quota exceeded", "surface.run_failed"),
        (RunStatus.FAILED, None, "surface.run_failed"),
        (RunStatus.CANCELLED, "half an answer", "surface.run_cancelled"),
        (RunStatus.CANCELLED, None, "surface.run_cancelled"),
    ],
)
def test_a_failed_or_cancelled_run_replies_with_a_reason_code_only(
    status: RunStatus, final_message: str | None, text: str
) -> None:
    """Whatever a run that did not complete left behind never reaches the chat."""
    assert SurfaceReplyDispatcher._reply_text(status, final_message) == text


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"deliveries": {}}, "requires a transport"),
        ({"batch_size": 0}, "limits must be positive"),
        ({"lease_seconds": 0}, "limits must be positive"),
        ({"max_attempts": 0}, "limits must be positive"),
        ({"chunk_size": 0}, "limits must be positive"),
        ({"retry_delays": ()}, "retry delays must be positive"),
        ({"retry_delays": (30, 0)}, "retry delays must be positive"),
        ({"worker_id": "  "}, "worker identifier cannot be blank"),
    ],
)
async def test_a_reply_dispatcher_needs_a_transport_and_positive_limits(
    options: dict[str, Any], reason: str
) -> None:
    _, uow_factory = await memory_uow_factory()
    values: dict[str, Any] = {
        "uow_factory": uow_factory,
        "deliveries": {PushProvider.TELEGRAM: _Chat()},
        "clock": FixedClock(NOW),
        "redactor": TrajectoryRedactor(),
        "worker_id": "surface:unit",
        "batch_size": 10,
        "lease_seconds": 30,
        "retry_delays": (30,),
        "max_attempts": 3,
    }
    values.update(options)

    with pytest.raises(ValueError, match=reason):
        SurfaceReplyDispatcher(**values)
