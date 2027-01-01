"""ADR-0411: a script card stored with "Allow for this request" fails closed.

ADR-0342 decision 14 stopped putting that offer on a script card on 2026-12-22,
and a card expires within a day. A card restored from a backup of that window
can still carry the offer: it lists unchanged, the offer cannot be accepted,
and the card can still be approved once, denied, or left to expire.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.application.public_services import PublicApprovalService
from agent_core.domain.approvals import ApprovalRequest, ApprovalResolutionType, ApprovalStatus
from agent_core.domain.browser_request_grants import RequestGrantEcho
from agent_core.domain.errors import ConflictError
from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.policies import ActionKind, PolicyDecision, PolicyDecisionType, RiskLevel
from agent_core.domain.runs import Run
from agent_core.domain.script_request_grants import ScriptRequestGrantOffer
from agent_core.domain.sessions import Session, SessionStatus
from agent_core.domain.views import ApprovalFilters
from tests.contract.support import NOW, memory_uow_factory, principal
from tests.unit.test_job_request_grant import (
    APPROVAL,
    RUN,
    SESSION,
    WHEN,
    Dispatcher,
    _Clock,
    a_run,
    owner,
)

ECHO = RequestGrantEcho(tool_name=SANDBOX_RUN_CODE_TOOL_NAME)
OFFER = ScriptRequestGrantOffer(
    summary="Allow for this request: run the scripts Veetbot writes for this request."
)
EXPIRES = NOW + timedelta(hours=4)


@dataclass
class Stored:
    uow_factory: Any
    dispatcher: Dispatcher

    def service(self) -> PublicApprovalService:
        async def resume_waiting_run(uow: Any, run: Run) -> Run:
            del uow
            return run

        return PublicApprovalService(
            uow_factory=self.uow_factory,
            dispatcher=self.dispatcher,
            resume_waiting_run=resume_waiting_run,
            self_approval_enabled=True,
            magicpath_request_grants=_Clock([WHEN]),
        )

    async def card(self) -> ApprovalRequest:
        async with self.uow_factory() as uow:
            found: ApprovalRequest = await uow.approvals.get(APPROVAL, principal())
            return found

    async def events(self, event_type: str) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            events = await uow.events.list_after(SESSION, 0, principal())
        return [event.payload for event in events if event.event_type == event_type]


async def stored_card(**update: Any) -> Stored:
    """A script card as an earlier release stored it, in the owner's own chat."""

    _fixed, uow_factory = await memory_uow_factory()
    async with uow_factory() as uow:
        await uow.sessions.create(
            Session(
                id=SESSION,
                tenant_id=principal().tenant_id,
                principal_id=principal().principal_id,
                agent_id=UUID(int=0xA6),
                agent_version="agent-v1",
                status=SessionStatus.ACTIVE,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await uow.runs.create(a_run())
        await uow.approvals.create(
            ApprovalRequest(
                id=APPROVAL,
                tenant_id=principal().tenant_id,
                principal_id=principal().principal_id,
                session_id=SESSION,
                run_id=RUN,
                action_kind=ActionKind.TOOL_CALL,
                action_id=UUID(int=0x1C1),
                tool_invocation_id=UUID(int=0x1C1),
                status=ApprovalStatus.PENDING,
                action_summary="Run code with sandbox.run_code",
                tool_name=SANDBOX_RUN_CODE_TOOL_NAME,
                arguments={"code": "print(6 * 7)"},
                normalized_arguments_hash="hash",
                required_scopes=set(),
                agent_version="agent-v1",
                risk=RiskLevel.MEDIUM,
                policy_reason="policy.matrix.code_execution",
                policy_decision=PolicyDecision(
                    decision=PolicyDecisionType.REQUIRE_APPROVAL,
                    reason_code="policy.matrix.code_execution",
                    explanation="The default profile evaluated code_execution.",
                    policy_version="policy-v1",
                    untrusted_escalation=True,
                ),
                policy_version="policy-v1",
                expires_at=EXPIRES,
                created_at=NOW,
                script_request_grant_offer=OFFER,
            ).model_copy(update=update)
        )
    return Stored(uow_factory=uow_factory, dispatcher=Dispatcher([]))


async def test_a_stored_script_offer_is_refused_and_the_card_stays_pending() -> None:
    subject = await stored_card()

    with pytest.raises(ConflictError) as raised:
        await subject.service().resolve(
            owner("approval.resolve"),
            APPROVAL,
            ApprovalResolutionType.APPROVE_FOR_REQUEST,
            None,
            request_grant=ECHO,
        )

    assert raised.value.reason == "request_grant_unavailable"
    card = await subject.card()
    assert card.status is ApprovalStatus.PENDING and card.resolution is None
    assert await subject.events("approval.resolved") == []
    assert await subject.events("script.request_grant.created") == []
    assert subject.dispatcher.resumed == []


async def test_a_stored_script_card_lists_unchanged_and_is_approved_once() -> None:
    subject = await stored_card()
    reader = owner("approval.read", "approval.resolve")

    shown = await subject.service().get(reader, APPROVAL)
    listed = await subject.service().list(reader, ApprovalFilters(), 10, None)

    assert shown.status == "PENDING" and shown.script_request_grant_offer == OFFER
    assert [item.id for item in listed.items] == [APPROVAL]
    assert listed.items[0].script_request_grant_offer == OFFER
    approved = await subject.service().resolve(
        reader, APPROVAL, ApprovalResolutionType.APPROVE_ONCE, None
    )
    assert approved.status == "APPROVED"
    assert approved.decision is ApprovalResolutionType.APPROVE_ONCE
    assert await subject.events("script.request_grant.created") == []


async def test_a_script_card_an_earlier_release_allowed_for_its_request_still_reads() -> None:
    subject = await stored_card(
        status=ApprovalStatus.APPROVED,
        resolution=ApprovalResolutionType.APPROVE_FOR_REQUEST,
        resolved_at=NOW,
        resolved_by=principal().principal_id,
    )

    shown = await subject.service().get(owner("approval.read"), APPROVAL)

    assert shown.status == "APPROVED"
    assert shown.decision is ApprovalResolutionType.APPROVE_FOR_REQUEST
    assert shown.script_request_grant_offer == OFFER
    with pytest.raises(ConflictError) as raised:
        await subject.service().resolve(
            owner("approval.resolve"),
            APPROVAL,
            ApprovalResolutionType.APPROVE_FOR_REQUEST,
            None,
            request_grant=ECHO,
        )
    assert raised.value.reason == "request_grant_unavailable"
    assert await subject.events("approval.resolved") == []


async def test_a_stored_script_card_expires_like_any_other() -> None:
    subject = await stored_card()

    async with subject.uow_factory() as uow:
        expired = await uow.approvals.expire_due(
            EXPIRES + timedelta(seconds=1), 10, tenant_id=principal().tenant_id
        )

    assert [item.id for item in expired] == [APPROVAL]
    assert (await subject.card()).status is ApprovalStatus.EXPIRED
    with pytest.raises(ConflictError):
        await subject.service().resolve(
            owner("approval.resolve"),
            APPROVAL,
            ApprovalResolutionType.APPROVE_FOR_REQUEST,
            None,
            request_grant=ECHO,
        )
