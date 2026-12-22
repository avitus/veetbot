"""When a script starts without a card (ADR-0342 decisions 11 and 14).

In a turn the owner opened, a script Veetbot writes starts without asking,
whatever the turn has read. It runs in the sandbox, which has no network and no
credentials, and each call it makes over the bridge is still decided by policy
under its own trust. A card an earlier release offered "Allow for this request"
on can still be resolved that way while it is pending.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from agent_core.application.job_request_grants import run_allows_job_request_grant
from agent_core.domain.agents import Principal
from agent_core.domain.errors import NotFoundError
from agent_core.domain.execution import SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.job_request_grants import session_is_owner_chat
from agent_core.domain.policies import (
    AuthorizationTurn,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run, RunKind
from agent_core.domain.sessions import Session
from agent_core.ports.determinism import Clock
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory

OWNER_CHAT_SCRIPT_AUTHORIZATION_KIND = "owner_chat_script"
OWNER_CHAT_SCRIPT_AUTHORIZED_REASON = "script.owner_chat.authorized"
NO_OWNER_CHAT_SCRIPT = "script.owner_chat.not_covered"
# ADR-0389: every tool that runs code in the sandbox is contained the same way.
_SANDBOX_CODE_TOOLS = frozenset(
    {SANDBOX_RUN_CODE_TOOL_NAME, "sandbox.run_command", "artifact.build"}
)


@dataclass(frozen=True, slots=True)
class ScriptRequestGrantResolution:
    """What the public approval service needs to allow a request's scripts: the
    clock that stamps the grant's window."""

    clock: Clock


def script_card_is_covered(tool_name: str, decision: PolicyDecision) -> bool:
    """The one card a script authority stands in for: the script tool, asked about only
    because the turn has read outside content. A profile that asks before any
    code execution keeps asking."""

    return tool_name == SANDBOX_RUN_CODE_TOOL_NAME and _asked_for_outside_content(decision)


def _asked_for_outside_content(decision: PolicyDecision) -> bool:
    return (
        decision.decision is PolicyDecisionType.REQUIRE_APPROVAL and decision.untrusted_escalation
    )


async def owner_request(
    uow: RepositoryUnitOfWork, run: Run, principal: Principal, turn: AuthorizationTurn | None
) -> bool:
    """A top-level interactive run of the owner's own chat, in a turn whose
    newest message is the owner's: the eligibility ADR-0344 set for jobs."""

    if turn is None or turn.newest_user_trust is not TrustLevel.USER:
        return False
    try:
        session: Session = await uow.sessions.get(run.session_id, principal)
    except NotFoundError:
        return False
    return run_allows_job_request_grant(run, session, principal)


class OwnerChatScriptAuthorizer:
    """Start sandbox code in a turn the owner opened, whatever the turn has read.

    Composed only while the sandbox has no network and the owner may resolve
    their own approvals (ADR-0389).
    """

    def __init__(self, *, uow_factory: UnitOfWorkFactory) -> None:
        """Keep the store that says whose chat and whose run this is."""

        self._uow_factory = uow_factory

    async def authorize(
        self,
        *,
        action: ProposedAction,
        decision: PolicyDecision,
        principal: Principal,
        run: Run,
        agent_version: str,
        action_deadline: datetime,
        turn: AuthorizationTurn | None = None,
    ) -> StandingAuthorization:
        """Allow the script in the owner's own chat, a chat a schedule opened included.

        A schedule's own run is the schedule's, not the owner's turn: its scripts
        are approved at setup (decision 13). The stored link tells the two apart.
        """

        del agent_version, action_deadline
        denied = StandingAuthorization(allowed=False, reason_code=NO_OWNER_CHAT_SCRIPT)
        if (
            action.name not in _SANDBOX_CODE_TOOLS
            or not _asked_for_outside_content(decision)
            or run.kind is not RunKind.INTERACTIVE
            or run.parent_run_id is not None
            or run.tenant_id != principal.tenant_id
            or turn is None
            or turn.newest_user_trust is not TrustLevel.USER
        ):
            return denied
        async with self._uow_factory() as uow:
            try:
                session: Session = await uow.sessions.get(run.session_id, principal)
            except NotFoundError:
                return denied
            if (session.tenant_id, session.principal_id) != (
                principal.tenant_id,
                principal.principal_id,
            ):
                return denied
            if (
                not session_is_owner_chat(session.metadata, owner_opened_run=True)
                or await uow.schedule_occurrences.get_by_run(run.id) is not None
            ):
                return denied
        return StandingAuthorization(
            allowed=True,
            reason_code=OWNER_CHAT_SCRIPT_AUTHORIZED_REASON,
            authorization_kind=OWNER_CHAT_SCRIPT_AUTHORIZATION_KIND,
            authorization_ref=str(run.id),
        )
