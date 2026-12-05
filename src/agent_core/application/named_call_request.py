"""Bind an immediate owner instruction to a recipient the owner previously confirmed."""

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from agent_core.application.calling import RETENTION
from agent_core.application.owner_request_authorization import owner_message_instruction
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalStatus
from agent_core.domain.calls import owner_dial_number, same_phone_number
from agent_core.domain.errors import NotFoundError
from agent_core.domain.events import EventEnvelope
from agent_core.domain.ordinary_message import message_needs_review
from agent_core.ports.persistence import RepositoryUnitOfWork

# A named addressee followed by a call objective. A pronoun or a description
# relative to retrieved content cannot identify the same person across chats.
_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you (?:please )?|please )?(?:call|phone|ring) "
    r"(?P<name>.+?)(?:(?: (?:and |to )(?=(?:ask|tell|let|remind|say|check|find out)\b)| about )"
    r"(?P<purpose>.+)|[.!?]?)$",
    re.IGNORECASE | re.DOTALL,
)
_FAMILY = re.compile(
    r"(?:my )?(?:mom|mum|mother|dad|father|sister|brother|wife|husband|partner|grandma|grandpa)",
    re.IGNORECASE,
)
_NAME = re.compile(r"[A-Z][^\W\d_]*(?:[-'\u2019][^\W\d_]+)*(?: [A-Z][^\W\d_]*){0,3}")
_DEICTIC = {"him", "her", "them", "me", "us", "it", "there", "someone", "the", "my", "that", "this"}


@dataclass(frozen=True)
class CallRecipient:
    name: str | None
    number: str | None


def requested_recipient(instruction: str) -> CallRecipient | None:
    if not 0 < len(instruction) <= 4000:
        return None
    match = _REQUEST.fullmatch(instruction.strip())
    if match is None:
        return None
    name = match["name"]
    if literal := owner_dial_number(name):
        return CallRecipient(None, literal)
    name, separator, number = name.partition(" at ")
    normalized = owner_dial_number(number) if separator else None
    if separator and normalized is None:
        return None
    if _FAMILY.fullmatch(name):
        label = name.casefold().removeprefix("my ")
        label = {"mother": "mom", "mum": "mom", "father": "dad"}.get(label, label)
    elif _NAME.fullmatch(name) and not _DEICTIC.intersection(name.lower().split()):
        label = name.casefold()
    else:
        return None
    return CallRecipient(label, normalized)


def owner_instruction(event: EventEnvelope, principal: Principal) -> str:
    if (
        event.actor_type != "principal"
        or event.actor_id != principal.principal_id
        or event.payload.get("trust", "user") != "user"
    ):
        return ""
    return owner_message_instruction(event.payload.get("content"))


def ordinary_call(instruction: str) -> bool:
    # A voicemail or a call needing other material requires its own complete brief.
    match = _REQUEST.fullmatch(instruction.strip())
    if match is None:
        return False
    return (
        0 < len(instruction) <= 4000
        and not re.search(r"\b(?:voicemail|voice mail)\b", instruction, re.I)
        and not re.search(
            r"\b(?:then|also) (?:call|phone|ring|email|send|text)\b", instruction, re.I
        )
        and all(
            re.match(
                r"(?:ask|tell|let|remind|say|check|find out|thank|listen|confirm)\b", extra, re.I
            )
            for extra in re.split(r"(?<=[.!?;])\s+|[\r\n]+", instruction.strip())[1:]
        )
        and not message_needs_review(match["purpose"] or "")
    )


async def confirmed_recipient_expiry(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    name: str,
    number: str,
    before: datetime,
) -> datetime | None:
    """Return the last expiry supported by unambiguous, owner-approved call evidence."""
    dispatches = await uow.calls.list(
        principal, "dispatch", created_since=before - RETENTION, limit=65
    )
    if len(dispatches) == 65:
        return None
    expected = hashlib.sha256(number.encode()).hexdigest()
    latest_expiry: datetime | None = None
    for row in dispatches:
        if row.created_at > before or not row.payload.get("provider_call_id"):
            continue
        card = await uow.approvals.get_by_action(UUID(row.key))
        if (
            card is None
            or card.status is not ApprovalStatus.APPROVED
            or card.resolved_at is None
            or card.resolved_at > before
            or card.tool_name != "mcp.bland_call.start_call"
            or (card.tenant_id, card.principal_id, card.resolved_by)
            != (principal.tenant_id, principal.principal_id, principal.principal_id)
        ):
            continue
        expires_at = min(card.resolved_at, row.created_at) + RETENTION
        if expires_at <= before:
            continue
        try:
            seed = await uow.events.latest_before(
                card.session_id,
                (1 << 63) - 1,
                "user.message.created",
                principal,
                run_id=card.run_id,
            )
            if seed is None:
                continue
            instruction = owner_instruction(seed, principal)
            recipient = requested_recipient(instruction)
            if recipient is None or recipient.name != name or not ordinary_call(instruction):
                continue
            previous = await uow.runs.get(card.run_id, principal)
        except NotFoundError:
            continue
        if recipient.number is not None and not same_phone_number(number, recipient.number):
            return None
        if seed.sequence != previous.seed_event_sequence or previous.parent_run_id is not None:
            continue
        calls = [
            inv
            for inv in await uow.invocations.list_for_run(card.run_id, principal)
            if inv.tool_name == card.tool_name
        ]
        if len(calls) != 1 or calls[0].id != card.action_id:
            continue
        if (
            card.arguments.get("phone_number") != number
            or row.payload.get("recipient_hash") != expected
        ):
            return None
        retained = await uow.calls.get(principal, "call", str(row.payload["provider_call_id"]))
        if retained is not None and not retained.payload.get("erased"):
            latest_expiry = expires_at if latest_expiry is None else max(latest_expiry, expires_at)
    return latest_expiry
