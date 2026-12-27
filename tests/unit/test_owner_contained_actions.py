"""ADR-0389: contained work follows who wrote the request, not who started the chat.

Guards docs/plan/policy-and-approvals.md "Contained actions (ADR-0389)" for
ADR-0363's working-file writes. An owner's reply in a chat a schedule started
is the owner's request. A run the schedule itself opened is not.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.application.owner_request_authorization import (
    OwnerRequestAuthorizer,
    _requested_import,
)
from agent_core.domain.agents import Principal
from agent_core.domain.events import NewEvent
from agent_core.domain.policies import (
    AuthorizationTurn,
    SideEffectClass,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import RunKind, RunStatus
from tests.contract.support import principal
from tests.unit.test_job_request_grant import OTHER_RUN, OWNER_TURN, RUN, SESSION, WHEN, a_run
from tests.unit.test_script_request_grant import decision, proposed, world

SCHEDULED = {"schedule_id": str(UUID(int=7))}


def owner(*scopes: str) -> Principal:
    return principal().model_copy(update={"scopes": set(scopes)})


@pytest.mark.parametrize("trust", [TrustLevel.USER, TrustLevel.EXTERNAL_UNTRUSTED])
async def test_kindle_follow_up_requires_an_owner_trusted_import(trust: TrustLevel) -> None:
    subject = await world()
    async with subject.uow_factory() as uow:
        message = NewEvent(
            session_id=SESSION,
            run_id=RUN,
            event_type="user.message.created",
            actor_type="principal",
            actor_id=principal().principal_id,
            payload={"content": "Save my Kindle highlights.", "trust": trust.value},
        )
        await uow.events.append(message)
        follow_up = "Can you save them now?"
        newest = await uow.events.append(
            message.model_copy(update={"payload": {"content": follow_up, "trust": "user"}})
        )
        allowed = await _requested_import(
            uow,
            principal(),
            newest,
            follow_up,
            {
                "table": "kindle_highlights",
                "rows": [{"fields": {"book": "Voyages", "quote": "A passage"}}],
            },
        )
        assert allowed is (trust is TrustLevel.USER)


async def authorize(
    tool: str = "workspace.write_text",
    *,
    metadata: dict[str, Any] | None = None,
    actor_type: str = "principal",
    actor_id: str | None = None,
    later_message: bool = False,
    untrusted: bool = True,
    who: Principal | None = None,
    run_update: dict[str, Any] | None = None,
    turn: AuthorizationTurn | None = OWNER_TURN,
    side_effect: SideEffectClass = SideEffectClass.WORKSPACE_WRITE,
) -> StandingAuthorization:
    subject = await world(metadata=metadata)
    async with subject.uow_factory() as uow:
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type=actor_type,
                actor_id=actor_id or principal().principal_id,
                payload={"content": "Read my feed and note what is new."},
            )
        )
        if later_message:
            await uow.events.append(
                NewEvent(
                    session_id=SESSION,
                    run_id=OTHER_RUN,
                    event_type="user.message.created",
                    actor_type="principal",
                    actor_id=principal().principal_id,
                    payload={"content": "Then look at the other one."},
                )
            )
    return await OwnerRequestAuthorizer(
        subject.uow_factory,
        lambda: WHEN,
        "policy-v1",
        frozenset(SideEffectClass),
        (),
        lambda _session, _name: None,
        owner=principal(),
    ).authorize(
        action=proposed(tool).model_copy(
            update={"side_effect": side_effect, "required_scopes": {"workspace.write"}}
        ),
        decision=decision(untrusted=untrusted).model_copy(
            update={"reason_code": f"policy.matrix.{side_effect.value}"}
        ),
        principal=who or owner("approval.resolve", "workspace.write"),
        run=a_run(
            status=RunStatus.RUNNING,
            seed_event_sequence=seed.sequence,
            **(run_update or {}),
        ),
        agent_version="agent-v1",
        action_deadline=WHEN + timedelta(seconds=30),
        turn=turn,
    )


@pytest.mark.parametrize(
    "case",
    [{}, {"metadata": SCHEDULED}, {"later_message": True}],
    ids=["own_chat", "reply_in_a_scheduled_chat", "another_message_waiting"],
)
async def test_a_working_file_for_the_owners_request_needs_no_card(case: dict[str, Any]) -> None:
    allowed = await authorize(**case)

    assert allowed.allowed, allowed.reason_code
    assert allowed.reason_code == "owner.request.workspace"


@pytest.mark.parametrize(
    "case",
    [
        {"metadata": SCHEDULED, "actor_type": "scheduler"},
        {"actor_type": "surface"},
        {"actor_id": "someone-else"},
        {"metadata": {**SCHEDULED, "cockpit_refresh": True}},
        {"untrusted": False},
        {"run_update": {"kind": RunKind.JOB}},
        {"run_update": {"parent_run_id": OTHER_RUN}},
        {"turn": None},
        {"turn": AuthorizationTurn(newest_user_trust=TrustLevel.EXTERNAL_UNTRUSTED)},
        {"who": owner("workspace.write")},
        {"who": owner("approval.resolve")},
        # A change outside the run keeps its own rule in every chat.
        {"tool": "records.write_table", "side_effect": SideEffectClass.EXTERNAL_WRITE}
        | {"metadata": SCHEDULED},
    ],
    ids=[
        "the_schedules_own_run",
        "surface",
        "another_person",
        "refresh",
        "policy_itself_asks",
        "job",
        "child",
        "no_turn",
        "foreign_turn",
        "cannot_resolve",
        "missing_scope",
        "record_table",
    ],
)
async def test_everything_else_keeps_its_card(case: dict[str, Any]) -> None:
    refused = await authorize(**case)

    assert not refused.allowed
    assert refused.reason_code == "owner.request.not_covered"
