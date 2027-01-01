"""A Telegram chat is paired, used, revoked and paired again, over HTTP on PostgreSQL.

Guards docs/plan/inbound-surfaces.md "Pairing", "The ingress transaction" and
"Public API, CLI, scopes, and flags", and hard gates 1, 2 and 9 there, end to
end. The in-memory surface gates prove each rule against seeded rows and the
golden surface chat proves one approved request. This journey follows one
sender through the pairing's whole life across the public routes, the
composition's `SurfaceIngressService`, the durable worker, the reply outbox
and the PostgreSQL stores, with a restart in the middle. Updates enter through
the ingress service in place of the Telegram poller, and the reply is sent to
a recording chat in place of the Bot API.

- an unpaired sender creates no session and no run;
- a code is issued once: a repeated key is a conflict that names the issued
  code's identifier and never the code, scopes above the minter's are refused,
  and a caller without `surface.write` or another principal gets nothing;
- a wrong code pairs no one, the right one pairs the sender, and a consumed
  code pairs nobody else;
- a paired message is an ordinary run whose reply returns to the same chat;
- a live pairing cannot be deleted; revocation takes effect before the
  sender's next message and survives a restart; the revoked row stays
  readable until it is deleted;
- pairing again with a new code starts a new conversation, and an expired
  code pairs no one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.application.surface_worker import SurfaceReplyDispatcher
from agent_core.application.surfaces import SurfaceIngressResult
from agent_core.application.trajectory_service import TrajectoryRedactor
from agent_core.bootstrap import Composition, build
from agent_core.config import Settings
from agent_core.domain.agents import Principal
from agent_core.domain.devices import Device, DeviceKind, DeviceStatus, PushProvider
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from agent_core.domain.surfaces import (
    InboundDisposition,
    SurfaceChatKind,
    SurfaceInboundMessage,
    SurfaceMessageKind,
    SurfaceTransportOutcome,
    SurfaceTransportResult,
)
from agent_core.policy.scopes import PLATFORM_SCOPES
from tests.integration.journey_support import api_client, run_worker_once
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 9, 11, 15, 0, tzinfo=UTC)
OWNER_CHAT = "424242"
OTHER_CHAT = "515151"
LATE_CHAT = "616161"
FIRST_REPLY = "The review is at three."
SECOND_REPLY = "Nothing is scheduled tomorrow."
GRANTED = ["run.read", "run.write"]


class _TelegramChats:
    """Records what the bot sends, by chat."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def deliver(
        self,
        chat_ref: str,
        text: str,
        *,
        last_inbound_at: datetime | None,
        now: datetime,
    ) -> SurfaceTransportResult:
        del last_inbound_at, now
        self.sent.append((chat_ref, text))
        return SurfaceTransportResult(outcome=SurfaceTransportOutcome.DELIVERED)


def _settings() -> Settings:
    return replace(
        database_settings(),
        auth_tenant_id="local",
        auth_principal_id="local-user",
        auth_roles=frozenset({"user"}),
        auth_scopes=PLATFORM_SCOPES,
        surface_api_enabled=True,
        surface_worker_enabled=True,
    )


async def _register_telegram_surface(composition: Composition) -> UUID:
    """Register the configured bot the way the surface role does at start."""
    principal = composition.principal
    now = composition.clock.now()
    surface = Device(
        id=uuid5(NAMESPACE_URL, f"veetbot:surface:{principal.tenant_id}:telegram:configured"),
        tenant_id=principal.tenant_id,
        principal_id=principal.principal_id,
        client_device_id="telegram:configured",
        name="Veetbot Telegram",
        kind=DeviceKind.SURFACE,
        platform=PushProvider.TELEGRAM.value,
        muted_kinds=frozenset(),
        capabilities=frozenset(),
        status=DeviceStatus.ACTIVE,
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    async with composition.uow_factory() as uow:
        stored = await uow.devices.upsert(surface, principal)
    return stored.id


class _Telegram:
    """One bot's inbound updates, numbered as the Bot API numbers them."""

    def __init__(self, composition: Composition, surface_id: UUID, first_update: int) -> None:
        self._composition = composition
        self._surface_id = surface_id
        self._next_update = first_update

    async def send(self, chat: str, text: str) -> SurfaceIngressResult:
        update_id = self._next_update
        self._next_update += 1
        return await self._composition.surface_ingress.ingest(
            SurfaceInboundMessage(
                surface_id=self._surface_id,
                provider=PushProvider.TELEGRAM,
                external_update_id=str(update_id),
                sender_id=chat,
                chat_ref=chat,
                chat_kind=SurfaceChatKind.DIRECT,
                message_kind=SurfaceMessageKind.TEXT,
                text=text,
                received_at=self._composition.clock.now(),
            )
        )


def _reply_dispatcher(composition: Composition, chats: _TelegramChats) -> SurfaceReplyDispatcher:
    return SurfaceReplyDispatcher(
        uow_factory=composition.uow_factory,
        deliveries={PushProvider.TELEGRAM: chats.deliver},
        clock=composition.clock,
        redactor=TrajectoryRedactor(),
        worker_id="pairing-journey-replies",
        batch_size=10,
        lease_seconds=30,
        retry_delays=(30,),
        max_attempts=3,
    )


async def _issue(
    client: httpx.AsyncClient, surface_id: UUID, key: str, scopes: list[str] | None = None
) -> httpx.Response:
    return await client.post(
        f"/v1/surfaces/{surface_id}/pairing-codes",
        headers={"Idempotency-Key": key},
        json={"granted_scopes": scopes or GRANTED, "label": "Owner phone"},
    )


async def _pairings(client: httpx.AsyncClient, surface_id: UUID) -> list[dict[str, Any]]:
    listed = await client.get(f"/v1/surfaces/{surface_id}/pairings")
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "private, no-store"
    rows: list[dict[str, Any]] = listed.json()
    return rows


async def _session_ids(client: httpx.AsyncClient) -> set[str]:
    listed = await client.get("/v1/sessions")
    assert listed.status_code == 200, listed.text
    return {item["id"] for item in listed.json()["items"]}


def _refused_unpaired(result: SurfaceIngressResult) -> bool:
    return (
        result.disposition is InboundDisposition.REJECTED_UNPAIRED
        and result.reason_code == "surface.unpaired"
        and result.session_id is None
        and result.run_id is None
    )


async def test_a_telegram_chat_is_paired_used_revoked_and_paired_again() -> None:
    chats = _TelegramChats()
    clock = FixedClock(NOW)
    first_script = FakeModelScript(turns=[ScriptedTurn(text=FIRST_REPLY)])
    second_script = FakeModelScript(turns=[ScriptedTurn(text=SECOND_REPLY)])
    async with (
        build(settings=_settings(), storage="postgres", script=first_script, clock=clock) as app,
        api_client(app, client_address=("127.0.0.1", 43107)) as client,
    ):
        surface_id = await _register_telegram_surface(app)
        telegram = _Telegram(app, surface_id, first_update=1)
        listed = await client.get("/v1/surfaces")
        assert listed.status_code == 200, listed.text
        assert [row["id"] for row in listed.json()] == [str(surface_id)]

        # Default deny: an unknown sender's message is not a conversation.
        assert _refused_unpaired(await telegram.send(OWNER_CHAT, "When is the review?"))
        assert await _session_ids(client) == set()

        # Minting is scoped, bounded by the minter's own authority, and single-presentation.
        reader = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id=app.principal.principal_id,
            roles={"user"},
            scopes={"surface.read", "run.read", "run.write"},
        )
        async with api_client(app, principal=reader) as read_only:
            assert (await _issue(read_only, surface_id, "reader")).status_code == 403
        stranger = Principal(
            tenant_id="other-tenant",
            principal_id="other-user",
            roles={"user"},
            scopes=set(PLATFORM_SCOPES),
        )
        async with api_client(app, principal=stranger) as foreign:
            assert (await _issue(foreign, surface_id, "foreign")).status_code == 404
            assert (await foreign.get(f"/v1/surfaces/{surface_id}")).status_code == 404
        limited = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id=app.principal.principal_id,
            roles={"user"},
            scopes={"surface.read", "surface.write", "run.read"},
        )
        async with api_client(app, principal=limited) as narrow:
            above = await _issue(narrow, surface_id, "above-ceiling")
            assert above.status_code == 409, above.text
            assert above.json()["error"]["details"]["reason"] == "surface.scope_ceiling"
        assert (
            await client.post(
                f"/v1/surfaces/{surface_id}/pairing-codes", json={"granted_scopes": GRANTED}
            )
        ).status_code == 400

        issued = await _issue(client, surface_id, "owner-phone")
        assert issued.status_code == 201, issued.text
        assert issued.headers["cache-control"] == "private, no-store"
        code = issued.json()["code"]
        lost_response = await _issue(client, surface_id, "owner-phone")
        assert lost_response.status_code == 409, lost_response.text
        assert lost_response.json()["error"]["details"] == {
            "reason": "surface.pairing_code_already_issued",
            "pairing_code_id": issued.json()["id"],
            "expires_at": issued.json()["expires_at"],
        }
        assert code not in lost_response.text

        # A wrong code pairs no one; the right one binds this sender alone.
        wrong = await telegram.send(OWNER_CHAT, "/pair not-the-code")
        assert wrong.reason_code == "surface.pairing_invalid", wrong
        assert await _pairings(client, surface_id) == []
        paired = await telegram.send(OWNER_CHAT, f"/pair {code}")
        assert paired.reason_code == "surface.paired", paired
        reused = await telegram.send(OTHER_CHAT, f"/pair {code}")
        assert reused.reason_code == "surface.pairing_invalid", reused
        [pairing] = await _pairings(client, surface_id)
        assert pairing["sender_id"] == OWNER_CHAT
        assert pairing["granted_scopes"] == GRANTED
        assert pairing["revoked_at"] is None
        assert not {"tenant_id", "principal_id", "revoked_by"} & set(pairing)
        assert code not in str(pairing)

        # A paired message is an ordinary run, answered in the chat it came from.
        asked = await telegram.send(OWNER_CHAT, "When is the review?")
        assert asked.disposition is InboundDisposition.SUBMITTED, asked
        assert asked.run_id is not None and asked.session_id is not None
        assert await run_worker_once(app, "pairing-journey-1")
        first_run = await client.get(f"/v1/runs/{asked.run_id}")
        assert first_run.json()["status"] == RunStatus.COMPLETED.value, first_run.text
        replies = _reply_dispatcher(app, chats)
        assert await replies.run_once() == 1
        assert await replies.run_once() == 0
        assert (OWNER_CHAT, FIRST_REPLY) in chats.sent
        assert await _session_ids(client) == {str(asked.session_id)}

        # Revoking is the owner's, and it must come before deletion.
        async with api_client(app, principal=reader) as read_only:
            denied = await read_only.post(f"/v1/surfaces/pairings/{pairing['id']}/revoke")
            assert denied.status_code == 403, denied.text
        async with api_client(app, principal=stranger) as foreign:
            hidden = await foreign.post(f"/v1/surfaces/pairings/{pairing['id']}/revoke")
            assert hidden.status_code == 404, hidden.text
        early_delete = await client.delete(f"/v1/surfaces/pairings/{pairing['id']}")
        assert early_delete.status_code == 409, early_delete.text
        assert early_delete.json()["error"]["details"]["reason"] == "surface.pairing_active"
        revoked = await client.post(f"/v1/surfaces/pairings/{pairing['id']}/revoke")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["revoked_at"] is not None
        again = await client.post(f"/v1/surfaces/pairings/{pairing['id']}/revoke")
        assert again.status_code == 200, again.text
        assert again.json()["revoked_at"] == revoked.json()["revoked_at"]

        # The very next message is denied before any write.
        assert _refused_unpaired(await telegram.send(OWNER_CHAT, "And tomorrow?"))
        assert await _session_ids(client) == {str(asked.session_id)}

    async with (
        build(
            settings=_settings(), storage="postgres", script=second_script, clock=clock
        ) as restarted,
        api_client(restarted, client_address=("127.0.0.1", 43107)) as client,
    ):
        telegram = _Telegram(restarted, surface_id, first_update=100)
        assert _refused_unpaired(await telegram.send(OWNER_CHAT, "And tomorrow?"))
        # The revoked row stays as audit until the owner deletes it.
        [audit] = await _pairings(client, surface_id)
        assert audit["id"] == pairing["id"] and audit["revoked_at"] is not None

        # A code nobody used in time pairs no one.
        stale = await _issue(client, surface_id, "late-phone")
        assert stale.status_code == 201, stale.text
        clock.advance(timedelta(minutes=10, seconds=1))
        expired = await telegram.send(LATE_CHAT, f"/pair {stale.json()['code']}")
        assert expired.reason_code == "surface.pairing_invalid", expired

        # Pairing again needs a new code and opens a new conversation.
        renewed = await _issue(client, surface_id, "owner-phone-again")
        assert renewed.status_code == 201, renewed.text
        repaired = await telegram.send(OWNER_CHAT, f"/pair {renewed.json()['code']}")
        assert repaired.reason_code == "surface.paired", repaired
        second = await telegram.send(OWNER_CHAT, "And tomorrow?")
        assert second.disposition is InboundDisposition.SUBMITTED, second
        assert second.session_id is not None and second.session_id != asked.session_id
        assert await run_worker_once(restarted, "pairing-journey-2")
        assert await _reply_dispatcher(restarted, chats).run_once() == 1
        assert (OWNER_CHAT, SECOND_REPLY) in chats.sent
        assert await _session_ids(client) == {str(asked.session_id), str(second.session_id)}

        deleted = await client.delete(f"/v1/surfaces/pairings/{pairing['id']}")
        assert deleted.status_code == 204, deleted.text
        assert (
            await client.post(f"/v1/surfaces/pairings/{pairing['id']}/revoke")
        ).status_code == 404
        [live] = await _pairings(client, surface_id)
        assert live["id"] != pairing["id"] and live["revoked_at"] is None

    # Nothing the bot sent to a chat that never paired carried an answer.
    assert all(
        chat == OWNER_CHAT for chat, text in chats.sent if text in {FIRST_REPLY, SECOND_REPLY}
    )
