"""ADR-0213: the owner's own request for a call is its authorization."""

import re
from collections.abc import Callable
from datetime import datetime

from agent_core.application.named_call_request import (
    confirmed_recipient_expiry,
    ordinary_call,
    owner_instruction,
    requested_recipient,
)
from agent_core.application.owner_request_authorization import reserve_owner_request_receipt
from agent_core.domain.agents import Principal, owned_by
from agent_core.domain.argument_views import approval_argument_view
from agent_core.domain.calls import (
    EXPLICIT_CALL_CONSENT_WINDOW,
    OWNER_CALL_AUTHORIZATION_KIND,
    owner_call_arguments,
    same_phone_number,
)
from agent_core.domain.errors import NotFoundError
from agent_core.domain.job_request_grants import session_is_owner_chat
from agent_core.domain.policies import (
    ActionKind,
    AuthorizationTurn,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    SideEffectClass,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run, RunKind
from agent_core.domain.sessions import SESSION_SCHEDULE_ID_METADATA_KEY
from agent_core.ports.persistence import UnitOfWorkFactory

START_CALL_TOOL_NAME = "mcp.bland_call.start_call"
CALL_SCOPE = "mcp.bland_call.use"
SCHEDULE_CREATE_TOOL_NAME = "schedule.create"
# The owner's message, and the owner's own memory or People lookup of a number.
# A turn that read email, the web, a document, or a call transcript is not here:
# its call keeps the confirmation card, so content cannot place a call.
_OWNER_ORIGINS = frozenset(
    {
        TrustLevel.PLATFORM,
        TrustLevel.TRUSTED_CONFIGURATION,
        TrustLevel.USER,
        TrustLevel.MEMORY,
    }
)


# A dialable number as people write it: "+1 (650) 555-0123", "650.555.0123".
_PHONE_NUMBER = re.compile(r"\+?\d[\d\s().-]{6,}\d")


class OwnerCallAuthorizer:
    """Composed only with calling enabled; a refusal uses ordinary approval."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        now: Callable[[], datetime],
        explicit_call_owner: Principal | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._now = now
        self._explicit_call_owner = explicit_call_owner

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
        """Authorize a call, or a call schedule, that the owner's own turn asked for."""
        refused = StandingAuthorization(allowed=False, reason_code="call.owner_request.not_covered")
        if not (
            _is_call(action)
            and action.kind is ActionKind.TOOL_CALL
            and CALL_SCOPE in principal.scopes
            and decision.decision is PolicyDecisionType.REQUIRE_APPROVAL
            and run.kind is RunKind.INTERACTIVE
            and run.parent_run_id is None
            and run.tenant_id == principal.tenant_id
            and run.agent_version == agent_version
            and turn is not None
            and turn.newest_user_trust is TrustLevel.USER
            and self._now() < action_deadline
        ):
            return refused
        number_from_owner = (
            not turn.conversation_untrusted
            and not turn.conversation_has_user_attachments
            and not turn.conversation_compacted
            and action.origin_trust in _OWNER_ORIGINS
            and _owner_gave_every_number(action, turn.owner_texts)
        )
        try:
            async with (
                self._uow_factory() as uow,
                uow.sessions.admission(run.session_id, principal) as session,
            ):
                seed = await uow.events.latest_before(
                    session.id, run.seed_event_sequence + 1, "user.message.created", principal
                )
                if not (
                    session.principal_id == principal.principal_id
                    and seed is not None
                    and seed.run_id == run.id
                    and seed.sequence == run.seed_event_sequence
                    and seed.actor_id == principal.principal_id
                    and (
                        seed.actor_type == "principal"
                        or (
                            seed.actor_type == "scheduler"
                            and SESSION_SCHEDULE_ID_METADATA_KEY in session.metadata
                        )
                    )
                ):
                    return refused
                if number_from_owner:
                    return StandingAuthorization(
                        allowed=True,
                        reason_code="call.owner_request.authorized",
                        authorization_kind=OWNER_CALL_AUTHORIZATION_KIND,
                        authorization_ref=f"{run.id}:{seed.sequence}",
                        authorization_view=approval_argument_view(action.arguments),
                    )
                if not (
                    action.name == START_CALL_TOOL_NAME
                    and decision.reason_code == "policy.matrix.external_message"
                    and self._explicit_call_owner is not None
                    and owned_by(self._explicit_call_owner, principal)
                    and "approval.resolve" in principal.scopes
                    and session_is_owner_chat(session.metadata)
                    and seed.created_at + EXPLICIT_CALL_CONSENT_WINDOW > self._now()
                ):
                    return refused
                instruction = owner_instruction(seed, principal)
                recipient = requested_recipient(instruction)
                number = action.arguments.get("phone_number")
                if (
                    recipient is None
                    or not isinstance(number, str)
                    or not ordinary_call(instruction)
                ):
                    return refused
                latest = await uow.events.latest_before(
                    session.id, (1 << 63) - 1, "user.message.created", principal
                )
                if latest != seed:
                    return refused
                expires_at = seed.created_at + EXPLICIT_CALL_CONSENT_WINDOW
                if recipient.number is not None:
                    if not same_phone_number(number, recipient.number):
                        return refused
                elif recipient.name is not None:
                    history_expiry = await confirmed_recipient_expiry(
                        uow, principal, recipient.name, number, seed.created_at
                    )
                    if history_expiry is None:
                        return refused
                    expires_at = min(expires_at, history_expiry)
                else:
                    return refused
                if self._now() >= expires_at:
                    return refused
                receipt = await reserve_owner_request_receipt(
                    uow, principal, action, "call", seed.sequence
                )
                if receipt is None:
                    return refused
                return StandingAuthorization(
                    allowed=True,
                    reason_code="call.owner_request.confirmed_recipient",
                    authorization_kind=OWNER_CALL_AUTHORIZATION_KIND,
                    authorization_ref=str(receipt.id),
                    owner_call_brief=instruction,
                    owner_call_expires_at=expires_at,
                    authorization_view=approval_argument_view(
                        owner_call_arguments(action.arguments, instruction)
                    ),
                )
        except NotFoundError:
            return refused


def _is_call(action: ProposedAction) -> bool:
    if action.name == START_CALL_TOOL_NAME:
        return (
            action.target.kind == "mcp"
            and action.target.server_id == "bland_call"
            and action.side_effect is SideEffectClass.EXTERNAL_MESSAGE
        )
    # A call schedule carries calling authority and nothing else.
    return (
        action.name == SCHEDULE_CREATE_TOOL_NAME
        and action.side_effect is SideEffectClass.EXTERNAL_WRITE
        and action.arguments.get("place_call") is True
        and not action.arguments.get("use_website")
    )


def _owner_gave_every_number(action: ProposedAction, owner_texts: tuple[str, ...]) -> bool:
    """Who is dialed comes from the owner's own words, never from content or the model.

    A scheduled occurrence's seed is the owner-approved instruction, so the
    number it carries counts as the owner's.
    """
    if action.name == START_CALL_TOOL_NAME:
        recipient = action.arguments.get("phone_number")
        numbers = [recipient] if isinstance(recipient, str) else []
    else:
        instruction = action.arguments.get("instruction")
        numbers = _PHONE_NUMBER.findall(instruction) if isinstance(instruction, str) else []
    given = {candidate for text in owner_texts for candidate in _PHONE_NUMBER.findall(text)}
    return bool(numbers) and all(
        any(same_phone_number(number, candidate) for candidate in given) for number in numbers
    )
