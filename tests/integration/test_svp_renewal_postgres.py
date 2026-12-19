"""The Scale VP sign-in is renewed over HTTP and tracked on PostgreSQL (ADR-0384).

Guards docs/adr/0384-renew-scale-vp-sign-in-from-settings.md, decisions 1, 4
and 5, through the Settings routes, the public callback and the durable store,
with only the bridge's child process replaced:

- the renewal's single-use state lives in PostgreSQL, so the callback completes
  in a different API process from the one that started it;
- the row keeps the sign-in's time and its expected end and never a token;
- the sweep alerts the owner once inside the last three days and once at the
  end, through the durable notification outbox;
- a grant the service refused is recorded once by the process whose call was
  refused, and another process shows the row as needing a sign-in until it is
  renewed (decision 7).
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr

from agent_core.adapters.determinism import FixedClock
from agent_core.bootstrap import build
from agent_core.config import Settings
from tests.gates.test_svp_renewal_adr0384 import METADATA, FakeBridge
from tests.integration.journey_support import api_client
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
TENANT = "local"
CALLBACK = "http://127.0.0.1:8000/v1/mcp-oauth/callback"


def _settings(grant: Path) -> Settings:
    grant.write_text("{}", encoding="utf-8")
    grant.chmod(0o600)
    base = database_settings()
    return replace(
        base,
        svp_enabled=True,
        credentials={**base.credentials, "svp_read": SecretStr(str(grant))},
        mcp_servers_enabled=True,
        mcp_authorization_key=SecretStr(base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")),
        mcp_oauth_callback_url=CALLBACK,
    )


async def test_a_renewal_completes_in_another_process_and_its_end_is_announced(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "credential.json")
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    bridge.now = clock.now
    bridges = {"svp_read": bridge}

    async with (
        build(
            settings=settings, storage="postgres", clock=clock, mcp_bridge_sign_ins=bridges
        ) as app,
        api_client(app) as client,
    ):
        started = await client.post(
            "/v1/mcp-servers/svp_read/sign-in", json={"data_use_confirmed": True}
        )
        assert started.status_code == 200, started.text
        state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]

    async with (
        build(
            settings=settings, storage="postgres", clock=clock, mcp_bridge_sign_ins=bridges
        ) as app,
        api_client(app) as client,
    ):
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        assert callback.headers["Location"] == (
            "veetbot://mcp-sign-in?server_id=svp_read&outcome=signed_in"
        )
        listed = await client.get("/v1/mcp-servers")
        (row,) = [item for item in listed.json()["servers"] if item["server_id"] == "svp_read"]
        assert row["authentication"] == "sign_in" and row["status"] == "ready"
        assert row["sign_in_host"] == "scalevp-mcp.com"
        assert datetime.fromisoformat(row["signed_in_at"]) == NOW

        async with app.uow_factory() as uow:
            stored = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
        assert stored is not None
        assert stored.metadata == METADATA
        assert stored.sign_in_expires_at == NOW + timedelta(days=30)
        assert stored.access_token_sealed is None and stored.refresh_token_sealed is None
        assert bridge.completed[0]["code"] == "code-1"

        service = app.services.mcp_servers
        assert service is not None
        assert await service.sweep_sign_ins() == 0
        clock.advance(timedelta(days=28))
        assert await service.sweep_sign_ins() == 1
        assert await service.sweep_sign_ins() == 0
        clock.advance(timedelta(days=3))
        assert await service.sweep_sign_ins() == 1

        async with app.uow_factory() as uow:
            alerts = await uow.notification_outbox.list(app.principal, limit=10)
        assert sorted(alert.payload.reason_code or "" for alert in alerts) == [
            "ops.mcp_sign_in.ended.svp_read",
            "ops.mcp_sign_in.ending.svp_read",
        ]
        listed = await client.get("/v1/mcp-servers")
        (row,) = [item for item in listed.json()["servers"] if item["server_id"] == "svp_read"]
        assert row["status"] == "sign_in_required"


async def test_a_refused_grant_shows_in_another_process_until_it_is_renewed(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path / "credential.json")
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    bridge.now = clock.now
    bridges = {"svp_read": bridge}

    # The worker whose calls the service refused, three of them at once.
    async with build(
        settings=settings, storage="postgres", clock=clock, mcp_bridge_sign_ins=bridges
    ) as worker:
        service = worker.services.mcp_servers
        assert service is not None
        await asyncio.gather(
            *(service.sign_in_refused(TENANT, "svp_read", called_at=NOW) for _ in range(3))
        )
        async with worker.uow_factory() as uow:
            recorded = await uow.process_events.list("settings.mcp_servers.sign_in_refused")
    assert [event.payload for event in recorded] == [{"tenant_id": TENANT, "server_id": "svp_read"}]

    clock.advance(timedelta(minutes=5))
    async with (
        build(
            settings=settings, storage="postgres", clock=clock, mcp_bridge_sign_ins=bridges
        ) as app,
        api_client(app) as client,
    ):
        listed = await client.get("/v1/mcp-servers")
        (refused,) = [item for item in listed.json()["servers"] if item["server_id"] == "svp_read"]
        started = await client.post(
            "/v1/mcp-servers/svp_read/sign-in", json={"data_use_confirmed": True}
        )
        assert started.status_code == 200, started.text
        state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        assert callback.headers["Location"].endswith("outcome=signed_in")
        listed = await client.get("/v1/mcp-servers")
        (renewed,) = [item for item in listed.json()["servers"] if item["server_id"] == "svp_read"]

    assert refused["status"] == "sign_in_required" and refused["signed_in_at"] is None
    assert renewed["status"] == "ready"
    assert datetime.fromisoformat(renewed["signed_in_at"]) == NOW + timedelta(minutes=5)
