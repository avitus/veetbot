"""A phone's registration and the alerts it receives, over HTTP on PostgreSQL.

Guards docs/plan/notifications-and-devices.md "Public API" and "Attention and
delivered-notification reconciliation" (ADR-0143), and the route table in
docs/plan/http-api-and-streaming.md "The Milestone 12 device and notification
extension". The in-memory gates prove each route alone and the golden
away-from-keyboard journey proves one delivery. These journeys chain what only
the whole system shows: the public routes, the PostgreSQL device registry and
outbox, and the separate production notification process whose transport is
the only thing replaced.

- a registration is refused with a stable reason and stores nothing; an
  accepted one replays by key, refreshes its token in place and never returns
  the token;
- the setup test reaches exactly the named device, once per key, and the
  inbox records the outcome;
- a revoked device has no push target: its test is a conflict and it is sent
  nothing, which survives a restart; deleting an installation is final, and
  registering it again makes a new device;
- a caller without the exact scope is refused, and another principal's device
  is absent;
- a finished scheduled report the owner has already read on another device is
  never pushed, a delivered alert becomes obsolete once its report is read,
  and an acknowledgement naming an unfinished or unknown run stores nothing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.push import FakePushTransport
from agent_core.bootstrap import Composition, build, build_notification_worker
from agent_core.config import (
    AuthMode,
    DeploymentMode,
    PushProviderKind,
    SandboxMechanism,
    Settings,
)
from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunLimits, RunStatus
from agent_core.policy.scopes import PLATFORM_SCOPES
from agent_core.scheduling.worker import ScheduleWorker
from tests.integration.journey_support import api_client, run_worker_once
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 20, 15, tzinfo=UTC)
AGENT_ID = UUID("00000000-0000-0000-0000-000000001221")
# Synthetic APNs device tokens, split so the secret scanner reads them as fixtures.
PHONE_TOKEN = "01234567" + "89abcdef"
REFRESHED_PHONE_TOKEN = "fedcba98" + "76543210"
TABLET_TOKEN = "aabbccdd" + "eeff0011"
SPARE_TOKEN = "5a5a5a5a" + "5a5a5a5a"
INSTRUCTION = "Summarize yesterday's project changes."
FIRST_REPORT = "Two changes landed; one review is open."
SECOND_REPORT = "Nothing changed overnight."
# ADR-0143 as amended on 2026-10-31: a finished report waits this long for the
# owner to read it elsewhere before any device is alerted.
ATTENTION_GRACE = timedelta(seconds=90)


def _settings() -> Settings:
    return replace(
        database_settings(),
        notification_api_enabled=True,
        notification_dispatch_enabled=True,
        schedule_api_enabled=True,
        schedule_worker_enabled=True,
    )


def _notification_role_settings(tmp_path: Path) -> Settings:
    """The lean production notification process: its own role, no app credentials."""
    apns_key = tmp_path / "AuthKey_JOURNEY.p8"
    apns_key.write_text("journey APNs private key material", encoding="ascii")
    apns_key.chmod(0o600)
    return replace(
        database_settings(),
        deployment_mode=DeploymentMode.PRODUCTION,
        auth_mode=AuthMode.TOKEN,
        sandbox=SandboxMechanism.GVISOR,
        auth_tenant_id="local",
        auth_principal_id="local-user",
        auth_roles=frozenset({"notify"}),
        auth_scopes=PLATFORM_SCOPES,
        notification_api_enabled=True,
        notification_dispatch_enabled=True,
        push_provider=PushProviderKind.APNS,
        apns_key_file=apns_key,
        apns_key_id="KEYID",
        apns_team_id="TEAMID",
        apns_topic="com.veetbot.app",
    )


def _registration(client_device_id: str, push_token: str) -> dict[str, Any]:
    return {
        "client_device_id": client_device_id,
        "name": "Journey device",
        "kind": "mobile",
        "platform": "ios",
        "app_bundle_id": "com.veetbot.app",
        "push_provider": "apns",
        "push_token": push_token,
        "push_environment": "sandbox",
        "muted_kinds": [],
    }


def _reason(response: httpx.Response) -> str:
    return str(response.json()["error"]["details"]["reason"])


def _sent_tokens(transport: FakePushTransport) -> list[str]:
    return [target.token.get_secret_value() for target, _message in transport.calls]


async def _inbox(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    """The offline inbox, keyed by notification identifier."""
    listed = await client.get("/v1/notifications")
    assert listed.status_code == 200, listed.text
    return {item["notification"]["id"]: item for item in listed.json()["items"]}


async def _test_push(client: httpx.AsyncClient, device_id: str, key: str) -> httpx.Response:
    return await client.post(
        f"/v1/devices/{device_id}/test-notification", headers={"Idempotency-Key": key}
    )


async def test_a_phone_is_registered_tested_refreshed_revoked_and_deleted(tmp_path: Path) -> None:
    """One installation's whole life, with every push sent by the production role."""
    transport = FakePushTransport()
    clock = FixedClock(NOW)
    async with (
        build(settings=_settings(), storage="postgres", clock=clock) as app,
        build_notification_worker(
            settings=_notification_role_settings(tmp_path), transport=transport, clock=clock
        ) as notifier,
        api_client(app) as client,
    ):
        # A refused registration names its reason and leaves no device behind.
        unknown_provider = {**_registration("phone", PHONE_TOKEN), "push_provider": "surprise"}
        refused = await client.post("/v1/devices", json=unknown_provider)
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "device_validation_error"
        assert _reason(refused) == "device.push_provider_unknown"
        orphan_token = {**_registration("phone", PHONE_TOKEN), "push_environment": None}
        assert (await client.post("/v1/devices", json=orphan_token)).status_code == 422
        assert (await client.get("/v1/devices")).json()["items"] == []

        registered = await client.post(
            "/v1/devices",
            json=_registration("phone", PHONE_TOKEN),
            headers={"Idempotency-Key": "register-phone"},
        )
        assert registered.status_code == 201, registered.text
        phone = registered.json()
        assert phone["status"] == "active"
        assert "push_token" not in phone and PHONE_TOKEN not in registered.text
        replayed = await client.post(
            "/v1/devices",
            json=_registration("phone", PHONE_TOKEN),
            headers={"Idempotency-Key": "register-phone"},
        )
        assert replayed.status_code == 200 and replayed.json() == phone
        reused_key = await client.post(
            "/v1/devices",
            json=_registration("phone", "another-token-0001"),
            headers={"Idempotency-Key": "register-phone"},
        )
        assert reused_key.status_code == 409, reused_key.text
        assert _reason(reused_key) == "device.idempotency_mismatch"
        tablet = await client.post("/v1/devices", json=_registration("tablet", TABLET_TOKEN))
        assert tablet.status_code == 201, tablet.text
        spare = await client.post("/v1/devices", json=_registration("spare", SPARE_TOKEN))
        assert spare.status_code == 201, spare.text

        # The setup test goes to the named device alone, once per key.
        asked = await _test_push(client, phone["id"], "setup-check")
        assert asked.status_code == 202, asked.text
        notification_id = asked.json()["notification_id"]
        again = await _test_push(client, phone["id"], "setup-check")
        assert again.status_code == 200, again.text
        assert (await _inbox(client))[notification_id]["deliveries"] == []
        assert await notifier.run_once() == 1
        assert await notifier.run_once() == 0
        assert _sent_tokens(transport) == [PHONE_TOKEN]
        [(_target, message)] = transport.calls
        assert message.payload.kind.value == "test"
        delivered = (await _inbox(client))[notification_id]
        assert delivered["notification"]["kind"] == "test"
        assert delivered["notification"]["status"] == "dispatched"
        assert [
            (delivery["device_id"], delivery["outcome"]) for delivery in delivered["deliveries"]
        ] == [(phone["id"], "delivered")]

        # The operating system rotates the token: same installation, same row.
        refreshed = await client.post(
            "/v1/devices", json=_registration("phone", REFRESHED_PHONE_TOKEN)
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["id"] == phone["id"]
        assert refreshed.json()["push_token_fingerprint"] != phone["push_token_fingerprint"]
        assert (await _test_push(client, phone["id"], "after-refresh")).status_code == 202
        assert await notifier.run_once() == 1
        assert _sent_tokens(transport) == [PHONE_TOKEN, REFRESHED_PHONE_TOKEN]

        # Scope and ownership hold on every write.
        reader = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id=app.principal.principal_id,
            roles={"user"},
            scopes={"device.read", "notification.read"},
        )
        async with api_client(app, principal=reader) as read_only:
            assert (await read_only.get(f"/v1/devices/{phone['id']}")).status_code == 200
            for denied in (
                await read_only.post("/v1/devices", json=_registration("spare", "cafe0001")),
                await read_only.post(f"/v1/devices/{phone['id']}/revoke"),
                await read_only.delete(f"/v1/devices/{phone['id']}"),
                await _test_push(read_only, phone["id"], "denied"),
                await read_only.post("/v1/notifications/sync", json={}),
            ):
                assert denied.status_code == 403, denied.text
        stranger = Principal(
            tenant_id="other-tenant",
            principal_id="other-user",
            roles={"user"},
            scopes=set(PLATFORM_SCOPES),
        )
        async with api_client(app, principal=stranger) as foreign:
            for hidden in (
                await foreign.get(f"/v1/devices/{phone['id']}"),
                await foreign.post(f"/v1/devices/{phone['id']}/revoke"),
                await foreign.delete(f"/v1/devices/{phone['id']}"),
                await _test_push(foreign, phone["id"], "foreign"),
            ):
                assert hidden.status_code == 404, hidden.text
            assert (await foreign.get("/v1/devices")).json()["items"] == []
            assert (await foreign.get("/v1/notifications")).json()["items"] == []
        assert (await client.get(f"/v1/devices/{phone['id']}")).json()["status"] == "active"

        # A test admitted before the revocation is settled without a send.
        assert (await _test_push(client, phone["id"], "raced-by-revoke")).status_code == 202
        revoked = await client.post(f"/v1/devices/{phone['id']}/revoke")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["status"] == "revoked"
        assert revoked.json()["push_token_fingerprint"] is None
        repeated = await client.post(f"/v1/devices/{phone['id']}/revoke")
        assert repeated.status_code == 200 and repeated.json()["status"] == "revoked"
        assert await notifier.run_once() == 1
        assert _sent_tokens(transport) == [PHONE_TOKEN, REFRESHED_PHONE_TOKEN]
        inactive = await _test_push(client, phone["id"], "after-revoke")
        assert inactive.status_code == 409, inactive.text
        assert _reason(inactive) == "device.push_target_inactive"

    async with (
        build(settings=_settings(), storage="postgres", clock=clock) as restarted,
        build_notification_worker(
            settings=_notification_role_settings(tmp_path), transport=transport, clock=clock
        ) as notifier,
        api_client(restarted) as client,
    ):
        kept = await client.get(f"/v1/devices/{phone['id']}")
        assert kept.status_code == 200 and kept.json()["status"] == "revoked"
        assert (await _test_push(client, phone["id"], "after-restart")).status_code == 409
        # The other installation is untouched by its sibling's revocation.
        assert (await _test_push(client, tablet.json()["id"], "tablet-check")).status_code == 202
        assert await notifier.run_once() == 1
        assert _sent_tokens(transport)[2:] == [TABLET_TOKEN]

        # Delete is separate from revoke and final: the installation is gone.
        spare_id = spare.json()["id"]
        deleted = await client.delete(f"/v1/devices/{spare_id}")
        assert deleted.status_code == 204, deleted.text
        assert (await client.get(f"/v1/devices/{spare_id}")).status_code == 404
        assert (await client.delete(f"/v1/devices/{spare_id}")).status_code == 404
        assert (await _test_push(client, spare_id, "after-delete")).status_code == 404
        remaining = await client.get("/v1/devices")
        assert {item["id"]: item["status"] for item in remaining.json()["items"]} == {
            phone["id"]: "revoked",
            tablet.json()["id"]: "active",
        }
        # A deleted installation that registers again is a new device.
        returned = await client.post("/v1/devices", json=_registration("spare", SPARE_TOKEN))
        assert returned.status_code == 201, returned.text
        assert returned.json()["id"] != spare_id

    async with restarted.uow_factory() as uow:
        lifecycle = [
            event
            for event in await uow.process_events.list()
            if event.event_type.startswith("device.")
        ]
    # One audit event per lifecycle change (the fixed clock gives them one instant,
    # so their stored order is not the order they happened in).
    assert sorted(event.event_type for event in lifecycle) == [
        "device.deleted",
        "device.push_token_updated",
        "device.registered",
        "device.registered",
        "device.registered",
        "device.registered",
        "device.revoked",
    ]
    # The audit trail names a fingerprint and never a routing token.
    audit = " ".join(str(event.payload) for event in lifecycle)
    for token in (PHONE_TOKEN, REFRESHED_PHONE_TOKEN, TABLET_TOKEN, SPARE_TOKEN):
        assert token not in audit


def _schedule_definition() -> dict[str, Any]:
    return {
        "title": "Daily project briefing",
        "instruction": INSTRUCTION,
        "agent_id": str(AGENT_ID),
        "agent_version": "1.0.0",
        "policy_profile": "default",
        "requested_scopes": ["workspace.read"],
        "limits": {
            "max_steps": 4,
            "max_model_calls": 4,
            "max_tool_calls": 4,
            "max_cost": str(Decimal("1")),
        },
        "run_timeout_seconds": 3600,
        "cadence": {"kind": "DAILY", "local_time": time(9).isoformat(), "timezone": "UTC"},
        "misfire_grace_seconds": 60,
        "max_consecutive_failures": 3,
    }


async def _seed_agent(composition: Composition) -> None:
    async with composition.uow_factory() as uow:
        await uow.agents.put(
            AgentSpec(
                id=AGENT_ID,
                version="1.0.0",
                name="Briefing agent",
                instructions="Follow the scheduled instruction.",
                model_policy="fake-balanced",
                enabled_tools=[],
                policy_profile="default",
                limits=RunLimits(),
            )
        )


async def _fire(app: Composition, client: httpx.AsyncClient, schedule_id: str, at: datetime) -> str:
    """Advance to the fire instant and return the queued occurrence's run."""
    clock = app.clock
    assert isinstance(clock, FixedClock)
    clock.advance(at - clock.now())
    schedule_worker = app.schedule_worker_factory()
    assert isinstance(schedule_worker, ScheduleWorker)
    assert await schedule_worker.run_once() == 1
    occurrences = await client.get(f"/v1/schedules/{schedule_id}/occurrences")
    assert occurrences.status_code == 200, occurrences.text
    [run_id] = {
        row["run_id"]
        for row in occurrences.json()["items"]
        if datetime.fromisoformat(row["nominal_fire_at"]) == at
    }
    return str(run_id)


async def _sync(client: httpx.AsyncClient, **body: list[str]) -> httpx.Response:
    return await client.post("/v1/notifications/sync", json=body)


async def test_a_report_already_read_elsewhere_is_never_pushed_to_the_phone(
    tmp_path: Path,
) -> None:
    """Two scheduled reports: one alerts the phone, one is read first and stays silent."""
    transport = FakePushTransport()
    clock = FixedClock(NOW)
    script = FakeModelScript(
        turns=[ScriptedTurn(text=FIRST_REPORT), ScriptedTurn(text=SECOND_REPORT)]
    )
    async with (
        build(settings=_settings(), storage="postgres", script=script, clock=clock) as app,
        build_notification_worker(
            settings=_notification_role_settings(tmp_path), transport=transport, clock=clock
        ) as notifier,
        api_client(app) as client,
    ):
        await _seed_agent(app)
        registered = await client.post("/v1/devices", json=_registration("phone", PHONE_TOKEN))
        assert registered.status_code == 201, registered.text
        created = await client.post(
            "/v1/schedules", json=_schedule_definition(), headers={"Idempotency-Key": "briefing"}
        )
        assert created.status_code == 201, created.text
        schedule_id = created.json()["schedule"]["id"]

        first_run = await _fire(app, client, schedule_id, datetime(2026, 10, 21, 9, tzinfo=UTC))
        # Only a finished result can be acknowledged, and a refused batch stores
        # nothing: not for the unfinished run, an unknown one, or a malformed body.
        unfinished = await _sync(client, seen_run_ids=[first_run])
        assert unfinished.status_code == 409, unfinished.text
        assert (await _sync(client, seen_run_ids=[str(uuid4())])).status_code == 404
        assert (await _sync(client, seen_run_ids=["not-a-run"])).status_code == 400
        assert (
            await client.post("/v1/notifications/sync", json={"clear": True})
        ).status_code == 400

        assert await run_worker_once(app, "briefing-1")
        finished = await client.get(f"/v1/runs/{first_run}")
        assert finished.json()["status"] == RunStatus.COMPLETED.value, finished.text
        unread = await _sync(client, query_run_ids=[first_run])
        assert unread.status_code == 200, unread.text
        assert unread.json() == {"obsolete_notification_ids": [], "unread_run_ids": [first_run]}

        # Nobody reads the first report, so after the grace period the phone is alerted.
        assert await notifier.run_once() == 0
        clock.advance(ATTENTION_GRACE - timedelta(seconds=1))
        assert await notifier.run_once() == 0
        clock.advance(timedelta(seconds=1))
        assert await notifier.run_once() == 1
        assert _sent_tokens(transport) == [PHONE_TOKEN]
        [first_alert] = [
            item
            for item in (await _inbox(client)).values()
            if item["notification"]["run_id"] == first_run
        ]
        assert first_alert["notification"]["kind"] == "schedule_run_finished"
        assert [delivery["outcome"] for delivery in first_alert["deliveries"]] == ["delivered"]
        first_alert_id = first_alert["notification"]["id"]

        # Delivered and still unread: the alert stays on the lock screen.
        kept = await _sync(
            client, delivered_notification_ids=[first_alert_id], query_run_ids=[first_run]
        )
        assert kept.json() == {"obsolete_notification_ids": [], "unread_run_ids": [first_run]}
        # Read on the Mac: the phone's next sync is told to remove it. Repeats are safe.
        for _ in range(2):
            read = await _sync(
                client,
                seen_run_ids=[first_run],
                delivered_notification_ids=[first_alert_id, str(uuid4())],
                query_run_ids=[first_run],
            )
            assert read.status_code == 200, read.text
            assert read.json() == {
                "obsolete_notification_ids": [first_alert_id],
                "unread_run_ids": [],
            }

        # The second report is read inside the grace period, so no push is ever sent.
        second_run = await _fire(app, client, schedule_id, datetime(2026, 10, 22, 9, tzinfo=UTC))
        assert await run_worker_once(app, "briefing-2")
        assert (await client.get(f"/v1/runs/{second_run}")).json()["status"] == "COMPLETED"
        assert (await _sync(client, seen_run_ids=[second_run])).status_code == 200
        clock.advance(ATTENTION_GRACE)
        assert await notifier.run_once() == 1
        assert await notifier.run_once() == 0
        assert _sent_tokens(transport) == [PHONE_TOKEN]

    async with (
        build(settings=_settings(), storage="postgres", clock=clock) as restarted,
        api_client(restarted) as client,
    ):
        inbox = await _inbox(client)
        [second_alert] = [
            item for item in inbox.values() if item["notification"]["run_id"] == second_run
        ]
        # Settled without a single delivery attempt.
        assert second_alert["notification"]["status"] == "superseded"
        assert second_alert["deliveries"] == []
        # The receipts are durable: both reports stay read after a restart.
        after = await _sync(client, query_run_ids=[first_run, second_run])
        assert after.json() == {"obsolete_notification_ids": [], "unread_run_ids": []}

    # Alerts are content-free: neither the instruction nor a report reaches Apple.
    sent = " ".join(message.payload.model_dump_json() for _target, message in transport.calls)
    for private in (INSTRUCTION, FIRST_REPORT, SECOND_REPORT):
        assert private not in sent
