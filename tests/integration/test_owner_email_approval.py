"""A durable owner instruction can admit only one concurrent outbound dispatch."""

import asyncio
from datetime import timedelta
from uuid import UUID

from agent_core.application.owner_request_authorization import OwnerRequestAuthorizer
from agent_core.bootstrap import build
from agent_core.domain.agents import Principal
from agent_core.domain.events import NewEvent
from agent_core.domain.policies import (
    AuthorizationTurn,
    ExecutionTarget,
    SideEffectClass,
    TrustLevel,
)
from agent_core.policy.loader import DEFAULT_RULESET
from tests.contract.support import NOW, principal, run, session
from tests.integration.m2_support import database_settings
from tests.unit.test_owner_call_authorizer import approval_required, start_call


async def test_two_invocations_cannot_spend_one_send_instruction() -> None:
    owner = principal().model_copy(update={"scopes": {"mcp.gmail_send.use", "approval.resolve"}})
    current = run()
    target = ExecutionTarget(
        kind="mcp", isolated=False, network_enabled=False, server_id="gmail_send"
    )
    action = start_call(
        tenant_id=owner.tenant_id,
        session_id=current.session_id,
        run_id=current.id,
        name="mcp.gmail_send.send_message",
        target=target,
        required_scopes={"mcp.gmail_send.use"},
        arguments={"to": "jo@example.test", "subject": "Quick note", "body": "Thanks!"},
    )
    decision = approval_required().model_copy(
        update={"policy_version": DEFAULT_RULESET.policy_version}
    )
    async with build(
        settings=database_settings(), principal=owner, storage="postgres", fixed_clock_at=NOW
    ) as app:
        async with app.uow_factory() as uow:
            await uow.sessions.create(session())
            await uow.runs.create(current)
            await uow.events.append(
                NewEvent(
                    event_type="user.message.created",
                    session_id=current.session_id,
                    run_id=current.id,
                    actor_type="principal",
                    actor_id=owner.principal_id,
                    payload={"content": "Email jo@example.test: Thanks!"},
                )
            )
        authorizer = OwnerRequestAuthorizer(
            app.uow_factory,
            app.clock.now,
            DEFAULT_RULESET.policy_version,
            frozenset({SideEffectClass.EXTERNAL_MESSAGE}),
            ("default",),
            lambda *_: None,
            owner=owner,
        )

        async def propose(i: int, actor: Principal) -> bool:
            result = await authorizer.authorize(
                action=action.model_copy(update={"action_id": UUID(int=i)}),
                decision=decision,
                principal=actor,
                run=current,
                agent_version=current.agent_version,
                action_deadline=NOW + timedelta(minutes=1),
                turn=AuthorizationTurn(newest_user_trust=TrustLevel.USER),
            )
            return result.allowed

        assert not await propose(99, owner.model_copy(update={"scopes": {"mcp.gmail_send.use"}}))
        results = await asyncio.gather(propose(100, owner), propose(101, owner))
        assert sum(results) == 1
        async with app.uow_factory() as uow:
            events = await uow.events.list_after(current.session_id, 0, owner, run_id=current.id)
        [receipt] = [e for e in events if e.event_type == "owner.request.send.consumed"]
        assert receipt.payload["invocation_id"] == str(UUID(int=100 + results.index(True)))
