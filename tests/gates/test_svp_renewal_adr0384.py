"""ADR-0384: the Scale VP bridge's sign-in is renewed from Settings, and no token is stored."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.adapters.mcp.memory import InMemoryMCPServerRepository
from agent_core.adapters.persistence.notifications import InMemoryNotificationOutbox
from agent_core.adapters.sealing import AESGCMSecretSealer
from agent_core.application.mcp_servers import MCPServerSettingsService
from agent_core.bootstrap import Composition
from agent_core.domain.agents import Principal
from agent_core.domain.errors import MCPGrantRejectedError, MCPServerUnavailableError
from agent_core.domain.mcp import (
    MCPAuthorizationMetadata,
    MCPBridgeRenewal,
    MCPBridgeSignInStart,
    MCPBridgeStatus,
    MCPCallResult,
    MCPDiscovery,
    MCPRemoteTool,
    ScriptedMCPResponse,
    ScriptedMCPServer,
)
from agent_core.mcp.mapping import map_discovered_tools
from agent_core.tools.messages import message_for
from tests.contract.support import tool_context
from tests.gates.test_owner_mcp_servers_adr0255 import (
    CALLBACK,
    ENABLED,
    KEY,
    NOW,
    TENANT,
    FakeGateway,
    _client,
    _composition,
    _signed_in,
    _stored,
)

ORIGIN = "https://scalevp-mcp.com"
METADATA = MCPAuthorizationMetadata(
    resource=ORIGIN + "/",
    issuer=ORIGIN + "/",
    authorization_endpoint=ORIGIN + "/authorize",
    token_endpoint=ORIGIN + "/token",
    registration_endpoint=ORIGIN + "/register",
    sign_in_lifetime_seconds=30 * 86_400,
)
SVP_VIEW = {
    "server_id": "svp_read",
    "url": None,
    "managed_by": "operator",
    "access": "read_only",
    "authentication": "sign_in",
    "status": "ready",
    "sign_in_host": None,
    "signed_in_at": None,
}


class FakeBridge:
    """The bridge's renewal commands, without the child process."""

    def __init__(
        self,
        *,
        start_error: Exception | None = None,
        complete_error: Exception | None = None,
        lost_answer: bool = False,
        status_error: Exception | None = None,
        metadata: MCPAuthorizationMetadata = METADATA,
        lifetime: int | None = 30 * 86_400,
    ) -> None:
        self.start_error = start_error
        self.complete_error = complete_error
        # The grant is installed and the platform never reads the answer.
        self.lost_answer = lost_answer
        self.status_error = status_error
        self.metadata = metadata
        self.lifetime = lifetime
        self.started: list[dict[str, Any]] = []
        self.completed: list[dict[str, Any]] = []
        self.renewal: MCPBridgeRenewal | None = None
        # The bridge's own clock; a test that moves time points this at its clock.
        self.now: Callable[[], datetime] = lambda: NOW
        # Runs once, after a completion has installed its grant and before it answers.
        self.before_answer: Callable[[], Awaitable[None]] | None = None
        # Runs once, after `status` has read the grant in place and before it answers.
        self.after_status_read: Callable[[], Awaitable[None]] | None = None

    async def start(
        self, *, redirect_uri: str, client_id: str | None, state: str, challenge: str
    ) -> MCPBridgeSignInStart:
        self.started.append(
            {
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "state": state,
                "challenge": challenge,
            }
        )
        if self.start_error is not None:
            raise self.start_error
        return MCPBridgeSignInStart(
            client_id=client_id or "client-1",
            authorization_url=f"{ORIGIN}/authorize?state={state}&code_challenge={challenge}",
            metadata=self.metadata,
        )

    async def complete(
        self,
        *,
        redirect_uri: str,
        client_id: str,
        code: str,
        verifier: str,
        attempt: str,
        not_before: datetime | None,
    ) -> MCPBridgeRenewal:
        self.completed.append(
            {
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code": code,
                "verifier": verifier,
                "attempt": attempt,
                "not_before": not_before,
            }
        )
        if self.complete_error is not None:
            raise self.complete_error
        # As the bridge does: a renewal is dated after the sign-in it follows.
        renewed_at = self.now()
        if not_before is not None and renewed_at <= not_before:
            renewed_at = not_before + timedelta(milliseconds=1)
        installed = MCPBridgeRenewal(attempt=attempt, renewed_at=renewed_at)
        self.renewal = installed
        if self.before_answer is not None:
            delay, self.before_answer = self.before_answer, None
            await delay()
        if self.lost_answer:
            raise MCPServerUnavailableError("the answer was lost")
        return installed

    async def status(self) -> MCPBridgeStatus:
        if self.status_error is not None:
            raise self.status_error
        read = MCPBridgeStatus(renewal=self.renewal, sign_in_lifetime_seconds=self.lifetime)
        if self.after_status_read is not None:
            delay, self.after_status_read = self.after_status_read, None
            await delay()
        return read


class GatedBridge(FakeBridge):
    """Two overlapping renewals, each held before it installs and before it answers."""

    def __init__(self, *, lost: set[int] | None = None) -> None:
        super().__init__()
        self.lost = lost or set()
        self.entered = [asyncio.Event(), asyncio.Event()]
        self.installed = [asyncio.Event(), asyncio.Event()]
        # Set to let attempt N install, and then to let its answer through.
        self.release = [asyncio.Event(), asyncio.Event()]
        self.answer = [asyncio.Event(), asyncio.Event()]
        for gate in self.answer:
            gate.set()

    async def complete(
        self,
        *,
        redirect_uri: str,
        client_id: str,
        code: str,
        verifier: str,
        attempt: str,
        not_before: datetime | None,
    ) -> MCPBridgeRenewal:
        index = len(self.completed)
        self.completed.append({"attempt": attempt, "code": code})
        self.entered[index].set()
        await self.release[index].wait()
        installed = MCPBridgeRenewal(attempt=attempt, renewed_at=self.now())
        self.renewal = installed
        self.installed[index].set()
        await self.answer[index].wait()
        if index in self.lost:
            raise MCPServerUnavailableError("the answer was lost")
        return installed


@asynccontextmanager
async def _svp(
    tmp_path: Path,
    bridge: FakeBridge | None,
    *,
    owner_settings: bool = True,
    clock: FixedClock | None = None,
    script: ScriptedMCPServer | None = None,
) -> AsyncIterator[tuple[Composition, httpx.AsyncClient]]:
    grant = tmp_path / "credential.json"
    grant.write_text("{}", encoding="utf-8")
    grant.chmod(0o600)
    options: dict[str, Any] = {}
    if bridge is not None:
        options["mcp_bridge_sign_ins"] = {"svp_read": bridge}
    if clock is not None:
        options["clock"] = clock
        if bridge is not None:
            bridge.now = clock.now
    async with (
        _composition(
            environment={
                **(ENABLED if owner_settings else {}),
                "AGENT_SVP_ENABLED": "1",
                "SVP_CREDENTIAL_FILE": str(grant),
            },
            mcp_scripts={
                "svp_read": script or ScriptedMCPServer(name="svp_read", discovery=MCPDiscovery())
            },
            **options,
        ) as composition,
        _client(composition) as client,
    ):
        yield composition, client


async def _row(client: httpx.AsyncClient) -> dict[str, Any]:
    listed = await client.get("/v1/mcp-servers")
    assert listed.status_code == 200, listed.text
    (row,) = [server for server in listed.json()["servers"] if server["server_id"] == "svp_read"]
    return dict(row)


CONFIRMED = {"data_use_confirmed": True}


async def _begin(client: httpx.AsyncClient) -> str:
    started = await client.post("/v1/mcp-servers/svp_read/sign-in", json=CONFIRMED)
    assert started.status_code == 200, started.text
    return str(parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0])


async def test_the_bridge_row_offers_a_sign_in_and_stays_operator_managed(tmp_path: Path) -> None:
    async with _svp(tmp_path, FakeBridge()) as (_, client):
        row = await _row(client)
        patched = await client.patch("/v1/mcp-servers/svp_read", json={"access": "changes"})
        removed = await client.delete("/v1/mcp-servers/svp_read")
        signed_out = await client.delete("/v1/mcp-servers/svp_read/sign-in")

    assert row == SVP_VIEW
    for response in (patched, removed, signed_out):
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "conflict"


@pytest.mark.parametrize(
    "body",
    [None, {}, {"data_use_confirmed": False}],
    ids=["no-body", "empty", "declined"],
)
async def test_a_renewal_needs_the_data_use_confirmation(
    tmp_path: Path, body: dict[str, Any] | None
) -> None:
    """The browser may sign in as another account; the owner confirms before it opens."""
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge) as (composition, client):
        started = await client.post("/v1/mcp-servers/svp_read/sign-in", json=body)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert started.status_code == 409, started.text
    assert started.json()["error"]["code"] == "conflict"
    # Nothing was registered, stored or sent to the service.
    assert bridge.started == []
    assert authorization is None


async def test_a_malformed_confirmation_is_refused(tmp_path: Path) -> None:
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge) as (_, client):
        extra = await client.post(
            "/v1/mcp-servers/svp_read/sign-in", json={**CONFIRMED, "account": "other"}
        )
        wrong_type = await client.post(
            "/v1/mcp-servers/svp_read/sign-in", json={"data_use_confirmed": "yes"}
        )

    assert extra.status_code == 400 and wrong_type.status_code == 400
    assert bridge.started == []


async def test_an_owner_added_server_needs_no_confirmation(tmp_path: Path) -> None:
    """Adding the server was the owner's decision; its sign-in route is unchanged."""
    async with _svp(tmp_path, FakeBridge()) as (_, client):
        created = await client.post(
            "/v1/mcp-servers",
            json={"server_id": "docs", "url": "https://mcp.example.com/mcp", "access": "changes"},
        )
        bare = await client.post("/v1/mcp-servers/docs/sign-in")
        confirmed = await client.post("/v1/mcp-servers/docs/sign-in", json=CONFIRMED)

    assert created.status_code == 201, created.text
    assert bare.status_code == 200 and confirmed.status_code == 200


async def test_starting_asks_the_bridge_for_the_sign_in_page(tmp_path: Path) -> None:
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge) as (composition, client):
        started = await client.post("/v1/mcp-servers/svp_read/sign-in", json=CONFIRMED)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert started.status_code == 200, started.text
    body = started.json()
    (request,) = bridge.started
    assert request["redirect_uri"] == CALLBACK and request["client_id"] is None
    assert body["authorization_url"] == (
        f"{ORIGIN}/authorize?state={request['state']}&code_challenge={request['challenge']}"
    )
    assert body["callback_scheme"] == "veetbot"
    assert body["expires_at"] == (NOW + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    assert started.headers["Cache-Control"] == "private, no-store"
    assert authorization is not None
    assert authorization.metadata == METADATA
    assert authorization.client_id == "client-1" and authorization.redirect_uri == CALLBACK
    assert authorization.pending_state_hash == hashlib.sha256(request["state"].encode()).hexdigest()
    # The platform keeps the state's hash and a sealed verifier, never the state itself.
    assert request["state"] not in authorization.model_dump_json()


async def test_the_callback_hands_the_code_to_the_bridge_and_records_only_the_time(
    tmp_path: Path,
) -> None:
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge) as (composition, client):
        state = await _begin(client)
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        replayed = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        row = await _row(client)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert callback.status_code == 303
    assert callback.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=signed_in"
    )
    assert replayed.headers["Location"] == "veetbot://mcp-sign-in?outcome=expired"
    (request,) = bridge.completed
    assert request["redirect_uri"] == CALLBACK
    assert request["client_id"] == "client-1" and request["code"] == "code-1"
    # The platform names the attempt by its state's hash, never by the state.
    assert request["attempt"] == hashlib.sha256(state.encode("ascii")).hexdigest()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(request["verifier"].encode("ascii")).digest()
    )
    assert challenge.decode("ascii").rstrip("=") == bridge.started[0]["challenge"]
    assert row == {
        **SVP_VIEW,
        "sign_in_host": "scalevp-mcp.com",
        "signed_in_at": NOW.isoformat().replace("+00:00", "Z"),
    }
    assert authorization is not None
    assert authorization.signed_in_at == NOW and authorization.signed_in_by == "local-user"
    # The grant is the bridge's: the platform's row holds no token at all.
    assert authorization.access_token_sealed is None
    assert authorization.refresh_token_sealed is None
    assert authorization.pending_state_hash is None
    assert authorization.exchanging_state_hash is None
    assert [event.payload for event in events] == [{"tenant_id": TENANT, "server_id": "svp_read"}]


async def test_the_client_registered_for_the_callback_is_reused(tmp_path: Path) -> None:
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge) as (_, client):
        await _begin(client)
        await _begin(client)

    assert [request["client_id"] for request in bridge.started] == [None, "client-1"]
    assert bridge.started[0]["state"] != bridge.started[1]["state"]


async def test_a_bridge_that_cannot_start_reports_the_server_unavailable(tmp_path: Path) -> None:
    bridge = FakeBridge(start_error=MCPServerUnavailableError("bridge sign-in is unavailable"))
    async with _svp(tmp_path, bridge) as (composition, client):
        started = await client.post("/v1/mcp-servers/svp_read/sign-in", json=CONFIRMED)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert started.status_code == 502, started.text
    assert started.json()["error"]["code"] == "mcp_server_unavailable"
    assert authorization is None


@pytest.mark.parametrize(
    "error",
    [MCPGrantRejectedError("refused"), MCPServerUnavailableError("unavailable")],
    ids=["refused", "unavailable"],
)
async def test_a_renewal_the_bridge_could_not_complete_changes_nothing(
    tmp_path: Path, error: Exception
) -> None:
    bridge = FakeBridge(complete_error=error)
    async with _svp(tmp_path, bridge) as (composition, client):
        state = await _begin(client)
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        row = await _row(client)
        async with composition.uow_factory() as uow:
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert callback.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=failed"
    )
    assert row["signed_in_at"] is None and row["status"] == "ready"
    assert events == []


async def test_a_refused_authorization_never_reaches_the_bridge(tmp_path: Path) -> None:
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge) as (_, client):
        state = await _begin(client)
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "error": "access_denied"}
        )

    assert callback.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=failed"
    )
    assert bridge.completed == []


async def test_without_owner_server_settings_the_bridge_has_no_sign_in_route(
    tmp_path: Path,
) -> None:
    async with _svp(tmp_path, None, owner_settings=False) as (composition, client):
        started = await client.post("/v1/mcp-servers/svp_read/sign-in", json=CONFIRMED)

    assert started.status_code == 404
    assert composition.services.mcp_servers is None


# The owner is told before the sign-in ends, and when it has


async def _alerts(composition: Composition) -> list[tuple[str, str | None, str | None]]:
    async with composition.uow_factory() as uow:
        listed = await uow.notification_outbox.list(composition.principal, limit=50)
    return sorted(
        (notification.kind.value, notification.payload.signal, notification.payload.reason_code)
        for notification in listed
    )


async def _renewed(client: httpx.AsyncClient) -> None:
    state = await _begin(client)
    callback = await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "c"})
    assert callback.headers["Location"].endswith("outcome=signed_in")


async def test_a_renewal_records_when_the_service_will_end_it(tmp_path: Path) -> None:
    async with _svp(tmp_path, FakeBridge()) as (composition, client):
        await _renewed(client)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert authorization is not None
    assert authorization.sign_in_expires_at == NOW + timedelta(days=30)


async def test_the_owner_is_warned_three_days_ahead_and_told_when_it_ends(
    tmp_path: Path,
) -> None:
    clock = FixedClock(NOW)
    ending = ("ops_alert", "mcp_sign_in", "ops.mcp_sign_in.ending.svp_read")
    ended = ("ops_alert", "mcp_sign_in", "ops.mcp_sign_in.ended.svp_read")
    async with _svp(tmp_path, FakeBridge(), clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)

        clock.advance(timedelta(days=26, hours=23))
        assert await service.sweep_sign_ins() == 0
        assert await _alerts(composition) == []

        clock.advance(timedelta(hours=2))
        assert await service.sweep_sign_ins() == 1
        assert await service.sweep_sign_ins() == 0
        assert await _alerts(composition) == [ending]
        assert (await _row(client))["status"] == "ready"

        clock.advance(timedelta(days=3))
        assert await service.sweep_sign_ins() == 1
        assert await service.sweep_sign_ins() == 0
        assert await _alerts(composition) == [ended, ending]
        assert (await _row(client))["status"] == "sign_in_required"

        # A renewal starts the next thirty days, with its own warning.
        await _renewed(client)
        assert (await _row(client))["status"] == "ready"
        clock.advance(timedelta(days=28))
        assert await service.sweep_sign_ins() == 1
        assert await _alerts(composition) == [ended, ending, ending]


async def test_a_bridge_that_reports_no_lifetime_is_never_predicted(tmp_path: Path) -> None:
    unbounded = FakeBridge(
        metadata=METADATA.model_copy(update={"sign_in_lifetime_seconds": None}), lifetime=None
    )
    clock = FixedClock(NOW)
    async with _svp(tmp_path, unbounded, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)
        clock.advance(timedelta(days=400))

        assert await service.sweep_sign_ins() == 0
        assert (await _row(client))["status"] == "ready"


async def test_a_refused_refresh_tells_the_owner_the_sign_in_ended() -> None:
    gateway = FakeGateway()
    clock = FixedClock(NOW)
    async with (
        _composition(gateway=gateway, clock=clock) as composition,
        _client(composition) as client,
    ):
        service = composition.services.mcp_servers
        assert isinstance(service, MCPServerSettingsService)
        created = await client.post(
            "/v1/mcp-servers",
            json={"server_id": "docs", "url": "https://mcp.example.com/mcp", "access": "changes"},
        )
        assert created.status_code == 201, created.text
        await _signed_in(client)
        gateway.refresh_error = MCPGrantRejectedError()
        clock.advance(timedelta(days=30))

        with pytest.raises(PermissionError):
            await service.access_token(TENANT, "docs")
        with pytest.raises(PermissionError):
            await service.access_token(TENANT, "docs")
        alerts = await _alerts(composition)
        # An owner-added server's lifetime is not known, so nothing is predicted.
        assert await service.sweep_sign_ins() == 0

    assert alerts == [("ops_alert", "mcp_sign_in", "ops.mcp_sign_in.ended.docs")]


# Only the bridge completes its own sign-in


def _settings_without_the_bridge(composition: Composition, gateway: FakeGateway) -> Any:
    """Another API process over the same store, composed with no bridge at all."""
    return MCPServerSettingsService(
        uow_factory=composition.uow_factory,
        clock=FixedClock(NOW),
        ids=SequenceIdFactory(),
        gateway=gateway,
        sealer=AESGCMSecretSealer.from_text(KEY),
        callback_url=CALLBACK,
        tenant_id=TENANT,
    )


async def test_a_process_without_the_bridge_never_exchanges_its_code(tmp_path: Path) -> None:
    gateway = FakeGateway()
    async with _svp(tmp_path, FakeBridge()) as (composition, client):
        state = await _begin(client)
        outcome = await _settings_without_the_bridge(composition, gateway).complete_sign_in(
            state, "code-1", None
        )
        replayed = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert outcome == ("svp_read", "failed")
    assert [call for call in gateway.calls if call[0] == "exchange"] == []
    # The attempt is spent, and no token reached the platform's store.
    assert replayed.headers["Location"] == "veetbot://mcp-sign-in?outcome=expired"
    assert authorization is not None
    assert authorization.access_token_sealed is None
    assert authorization.refresh_token_sealed is None
    assert authorization.signed_in_at is None


async def test_a_release_before_this_one_cannot_open_the_bridge_verifier(tmp_path: Path) -> None:
    """ADR-0255's callback opens a verifier under the ordinary context before it exchanges."""
    async with _svp(tmp_path, FakeBridge()) as (composition, client):
        await _begin(client)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert authorization is not None and authorization.pending_verifier_sealed is not None
    sealer = AESGCMSecretSealer.from_text(KEY)
    with pytest.raises(PermissionError):
        sealer.open(authorization.pending_verifier_sealed, f"{TENANT}|svp_read|verifier")


# A renewal whose answer was lost is learned from the bridge


async def test_a_renewal_the_platform_never_heard_of_is_recorded_by_the_sweep(
    tmp_path: Path,
) -> None:
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        unheard = await _row(client)

        # A completion may still be in flight: nothing is asked for five minutes.
        clock.advance(timedelta(minutes=4))
        await service.sweep_sign_ins()
        early = await _row(client)

        clock.advance(timedelta(minutes=2))
        await service.sweep_sign_ins()
        await service.sweep_sign_ins()
        row = await _row(client)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert callback.headers["Location"].endswith("outcome=failed")
    assert unheard["signed_in_at"] is None and early["signed_in_at"] is None
    # The bridge says when the grant now in place was installed.
    assert row["signed_in_at"] == NOW.isoformat().replace("+00:00", "Z")
    assert authorization is not None
    assert authorization.signed_in_by == "local-user"
    assert authorization.sign_in_expires_at == NOW + timedelta(days=30)
    assert authorization.exchanging_state_hash is None
    assert authorization.pending_principal_id is None
    assert len(events) == 1


async def test_an_attempt_the_bridge_did_not_install_is_forgotten(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    bridge = FakeBridge(complete_error=MCPServerUnavailableError("unavailable"))
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"})
        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert authorization is not None
    assert authorization.signed_in_at is None
    assert authorization.exchanging_state_hash is None
    # The owner who began it stays on the row until a renewal is recorded for them.
    assert authorization.pending_principal_id == "local-user"
    assert events == []


async def test_an_installed_renewal_survives_a_later_attempt_that_fails(tmp_path: Path) -> None:
    """The first answer is lost; a second attempt then fails before installing anything."""
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        first = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})

        clock.advance(timedelta(minutes=1))
        bridge.lost_answer = False
        bridge.complete_error = MCPGrantRejectedError("refused")
        second = await _begin(client)
        failed = await client.get(
            "/v1/mcp-oauth/callback", params={"state": second, "code": "code-2"}
        )

        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert failed.headers["Location"].endswith("outcome=failed")
    assert authorization is not None
    # The grant in place is the first attempt's, and its time is the one recorded.
    assert authorization.signed_in_at == NOW
    assert authorization.signed_in_by == "local-user"
    assert authorization.exchanging_state_hash is None
    assert len(events) == 1


async def test_a_recovered_renewal_still_knows_who_to_alert(tmp_path: Path) -> None:
    """The first renewal's answer is lost, then a second attempt is refused before exchange."""
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        first = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})
        clock.advance(timedelta(minutes=1))
        second = await _begin(client)
        refused = await client.get(
            "/v1/mcp-oauth/callback", params={"state": second, "error": "access_denied"}
        )

        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
        clock.advance(timedelta(days=28))
        warned = await service.sweep_sign_ins()
        alerts = await _alerts(composition)

    assert refused.headers["Location"].endswith("outcome=failed")
    assert len(bridge.completed) == 1
    assert authorization is not None
    assert authorization.signed_in_at == NOW
    assert authorization.signed_in_by == "local-user"
    assert warned == 1
    assert alerts == [("ops_alert", "mcp_sign_in", "ops.mcp_sign_in.ending.svp_read")]


async def test_a_renewal_with_no_recorded_owner_alerts_the_composed_owner(tmp_path: Path) -> None:
    """A release from before ADR-0384 clears the owner when it spends a pending state."""
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"})
        async with composition.uow_factory() as uow:
            stored = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            assert stored is not None
            await uow.mcp_servers.put_authorization(
                stored.model_copy(update={"pending_principal_id": None})
            )
        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert authorization is not None
    assert authorization.signed_in_at == NOW
    assert authorization.signed_in_by == composition.principal.principal_id


async def test_a_delayed_answer_never_moves_the_sign_in_back(tmp_path: Path) -> None:
    """Both renewals install and both answers arrive, the older one last."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        first = await _begin(client)

        async def a_newer_renewal_finishes_first() -> None:
            # Long enough that the first exchange no longer counts as in flight.
            clock.advance(timedelta(minutes=6))
            await _renewed(client)

        bridge.before_answer = a_newer_renewal_finishes_first
        late = await client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    # The older attempt did install a grant, but it is not the one in place, and
    # its owner is told so instead of being told they are signed in.
    assert late.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=superseded"
    )
    assert len(bridge.completed) == 2
    assert authorization is not None
    assert authorization.signed_in_at == NOW + timedelta(minutes=6)
    assert authorization.exchanging_state_hash is None
    assert len(events) == 1


async def test_an_older_answer_leaves_the_owner_of_an_attempt_still_exchanging(
    tmp_path: Path,
) -> None:
    """A answers while B is exchanging; B then installs and loses its answer.

    A's answer cannot be confirmed while B's exchange is in flight, so nothing is
    recorded for A and B's owner stays on the row for the sweep.
    """

    clock = FixedClock(NOW)
    bridge = GatedBridge(lost={1})
    second_owner = Principal(
        tenant_id=TENANT,
        principal_id="second-user",
        roles={"user"},
        scopes={"settings.read", "settings.write"},
    )
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        first = await _begin(client)
        older = asyncio.create_task(
            client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})
        )
        await asyncio.wait_for(bridge.entered[0].wait(), 10)

        # The first exchange has hung long enough that a second may proceed.
        clock.advance(timedelta(minutes=6))
        started = await service.begin_sign_in(second_owner, "svp_read", data_use_confirmed=True)
        second = parse_qs(urlsplit(started.authorization_url).query)["state"][0]
        newer = asyncio.create_task(
            client.get("/v1/mcp-oauth/callback", params={"state": second, "code": "code-2"})
        )
        await asyncio.wait_for(bridge.entered[1].wait(), 10)

        # The older answer arrives while the newer attempt is still exchanging.
        bridge.release[0].set()
        unconfirmed = await older
        async with composition.uow_factory() as uow:
            between = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
        clock.advance(timedelta(minutes=1))
        bridge.release[1].set()
        lost = await newer

        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert lost.headers["Location"].endswith("outcome=failed")
    assert unconfirmed.headers["Location"].endswith("outcome=failed")
    assert between is not None
    assert between.signed_in_at is None
    # The attempt still exchanging keeps the owner who began it.
    assert between.pending_principal_id == "second-user"
    assert authorization is not None
    assert authorization.signed_in_at == NOW + timedelta(minutes=7)
    assert authorization.signed_in_by == "second-user"
    assert authorization.pending_principal_id is None


async def test_an_alert_that_cannot_be_queued_does_not_undo_the_sign_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The provider refused the grant: it stays refused whatever the outbox does."""
    gateway = FakeGateway()
    async with (
        _composition(gateway=gateway) as composition,
        _client(composition) as client,
    ):
        service = composition.services.mcp_servers
        assert isinstance(service, MCPServerSettingsService)
        await client.post(
            "/v1/mcp-servers",
            json={"server_id": "docs", "url": "https://mcp.example.com/mcp", "access": "changes"},
        )
        await _signed_in(client)
        gateway.refresh_error = MCPGrantRejectedError()

        async def unavailable(self: object, notification: object) -> None:
            raise RuntimeError("the outbox is unavailable")

        monkeypatch.setattr(InMemoryNotificationOutbox, "enqueue", unavailable)
        with pytest.raises(PermissionError, match="rejected"):
            await service.access_token(TENANT, "docs", force_refresh=True)
        refreshes = [call for call in gateway.calls if call[0] == "refresh"]
        with pytest.raises(PermissionError, match="not signed in"):
            await service.access_token(TENANT, "docs")
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "docs")

    assert authorization is not None and not authorization.signed_in
    assert authorization.signed_in_at is None
    # The refused token was spent once and never offered again.
    assert [call for call in gateway.calls if call[0] == "refresh"] == refreshes
    assert len(refreshes) == 1
    assert "MCP sign-in alert could not be queued" in caplog.text
    assert "the outbox is unavailable" not in caplog.text.split("MCP sign-in alert")[0]


async def _refused(
    composition: Composition, client: httpx.AsyncClient
) -> tuple[MCPServerSettingsService, Any]:
    """Sign `docs` in, then leave its row as a refused refresh commits it: signed out."""
    service = composition.services.mcp_servers
    assert isinstance(service, MCPServerSettingsService)
    await client.post(
        "/v1/mcp-servers",
        json={"server_id": "docs", "url": "https://mcp.example.com/mcp", "access": "changes"},
    )
    await _signed_in(client)
    async with composition.uow_factory() as uow:
        ended = await uow.mcp_servers.get_authorization(TENANT, "docs")
        assert ended is not None and ended.signed_in
        await uow.mcp_servers.put_authorization(service._signed_out(ended))
    return service, ended


async def test_an_ended_alert_is_dropped_once_a_replacement_sign_in_completed() -> None:
    """The alert follows the sign-out in its own step; the owner can recover in between."""
    clock = FixedClock(NOW)
    async with (
        _composition(gateway=FakeGateway(), clock=clock) as composition,
        _client(composition) as client,
    ):
        service, ended = await _refused(composition, client)

        # The owner signs in again before the alert's turn comes.
        clock.advance(timedelta(minutes=1))
        await _signed_in(client)
        await service._alert_sign_in_ended(ended)
        replaced = await _alerts(composition)

        # And signs out of that replacement. The server is signed out again, but
        # the refusal the alert was for has been dealt with once already.
        clock.advance(timedelta(minutes=1))
        await client.delete("/v1/mcp-servers/docs/sign-in")
        await service._alert_sign_in_ended(ended)
        replaced_and_signed_out = await _alerts(composition)

    assert replaced == []
    assert replaced_and_signed_out == []


@pytest.mark.parametrize("abandoned", ["still-pending", "cancelled"])
async def test_a_sign_in_merely_begun_does_not_cancel_the_ended_alert(abandoned: str) -> None:
    """Opening the sign-in page is not recovering: the server is still signed out."""
    clock = FixedClock(NOW)
    async with (
        _composition(gateway=FakeGateway(), clock=clock) as composition,
        _client(composition) as client,
    ):
        service, ended = await _refused(composition, client)
        clock.advance(timedelta(minutes=1))
        started = await client.post("/v1/mcp-servers/docs/sign-in")
        assert started.status_code == 200, started.text
        if abandoned == "cancelled":
            await client.delete("/v1/mcp-servers/docs/sign-in")

        await service._alert_sign_in_ended(ended)
        alerts = await _alerts(composition)

    assert alerts == [("ops_alert", "mcp_sign_in", "ops.mcp_sign_in.ended.docs")]


async def test_a_recovered_renewal_belongs_to_whoever_authorized_that_attempt(
    tmp_path: Path,
) -> None:
    """One owner's renewal is installed and unheard; another then begins and never finishes."""
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    second_owner = Principal(
        tenant_id=TENANT,
        principal_id="second-user",
        roles={"user"},
        scopes={"settings.read", "settings.write"},
    )
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        first = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})
        clock.advance(timedelta(minutes=1))
        await service.begin_sign_in(second_owner, "svp_read", data_use_confirmed=True)

        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")
            started = await uow.process_events.list("settings.mcp_servers.renewal_started")

    assert len(bridge.completed) == 1
    assert authorization is not None
    assert authorization.signed_in_at == NOW
    # The grant in place was authorized by the first owner, not by the last to begin.
    assert authorization.signed_in_by == "local-user"
    assert [event.actor_id for event in events] == ["local-user"]
    # The second owner's attempt is still open and still theirs.
    assert authorization.pending_state_hash is not None
    assert authorization.pending_principal_id == "second-user"
    # What ties an attempt to its owner names the attempt by its hash, never its state.
    assert [(event.actor_id, event.payload) for event in started] == [
        ("local-user", {"tenant_id": TENANT, "server_id": "svp_read"})
    ]
    assert first not in started[0].derivation_key
    assert hashlib.sha256(first.encode("ascii")).hexdigest() in started[0].derivation_key


async def test_the_ended_alert_reads_the_row_under_its_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in committing beside the alert must wait for it, or be seen by it."""
    locked: list[tuple[str, bool]] = []
    read = InMemoryMCPServerRepository.get_authorization

    async def recorded(
        self: InMemoryMCPServerRepository,
        tenant_id: str,
        server_id: str,
        *,
        for_update: bool = False,
    ) -> Any:
        locked.append((server_id, for_update))
        return await read(self, tenant_id, server_id, for_update=for_update)

    async with (
        _composition(gateway=FakeGateway()) as composition,
        _client(composition) as client,
    ):
        service, ended = await _refused(composition, client)
        monkeypatch.setattr(InMemoryMCPServerRepository, "get_authorization", recorded)

        await service._alert_sign_in_ended(ended)

    assert locked == [("docs", True)]


async def test_a_renewal_after_the_clock_went_back_still_restarts_the_tracking(
    tmp_path: Path,
) -> None:
    """The ceremony restored the grant, so the bridge has no receipt to order by."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        await _renewed(client)
        bridge.renewal = None
        clock.advance(timedelta(hours=-1))

        await _renewed(client)
        row = await _row(client)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    # The platform tells the bridge what it last recorded, and the bridge dates after it.
    assert [request["not_before"] for request in bridge.completed] == [None, NOW]
    assert authorization is not None
    assert authorization.signed_in_at == NOW + timedelta(milliseconds=1)
    assert row["status"] == "ready"
    assert len(events) == 2


async def test_an_answer_that_arrives_after_the_sweep_recorded_it_is_still_a_sign_in(
    tmp_path: Path,
) -> None:
    """The same attempt acknowledged twice is not a superseded one."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)

        async def the_sweep_gets_there_first() -> None:
            clock.advance(timedelta(minutes=6))
            await service.sweep_sign_ins()

        bridge.before_answer = the_sweep_gets_there_first
        late = await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"})
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert late.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=signed_in"
    )
    assert authorization is not None
    assert authorization.signed_in_at == NOW
    assert authorization.exchanging_state_hash is None
    assert len(events) == 1


async def test_an_answer_is_a_sign_in_only_while_its_grant_is_the_one_in_place(
    tmp_path: Path,
) -> None:
    """A installs and its answer waits; B installs over it before either is recorded."""
    clock = FixedClock(NOW)
    bridge = GatedBridge()
    bridge.answer[0].clear()
    bridge.answer[1].clear()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        first = await _begin(client)
        older = asyncio.create_task(
            client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})
        )
        bridge.release[0].set()
        await asyncio.wait_for(bridge.installed[0].wait(), 10)

        # The first answer has been held long enough that a second may proceed.
        clock.advance(timedelta(minutes=6))
        second = await _begin(client)
        newer = asyncio.create_task(
            client.get("/v1/mcp-oauth/callback", params={"state": second, "code": "code-2"})
        )
        bridge.release[1].set()
        await asyncio.wait_for(bridge.installed[1].wait(), 10)

        # The first answer arrives now: its grant was installed, and is already gone.
        bridge.answer[0].set()
        superseded = await older
        async with composition.uow_factory() as uow:
            between = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
        bridge.answer[1].set()
        current = await newer
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert superseded.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=superseded"
    )
    # Nothing is recorded for a grant that authorized runs are not using.
    assert between is not None and between.signed_in_at is None
    assert current.headers["Location"] == (
        "veetbot://mcp-sign-in?server_id=svp_read&outcome=signed_in"
    )
    assert authorization is not None
    assert authorization.signed_in_at == NOW + timedelta(minutes=6)
    assert authorization.exchanging_state_hash is None
    assert len(events) == 1


@pytest.mark.parametrize("unreadable", [True, False], ids=["status-unreadable", "names-none"])
async def test_an_answer_the_bridge_does_not_confirm_is_left_to_the_sweep(
    tmp_path: Path, unreadable: bool
) -> None:
    """Installed is not the same as in place; without the second, nothing is claimed."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)
        installed: list[MCPBridgeRenewal | None] = []

        async def the_bridge_cannot_confirm() -> None:
            if unreadable:
                bridge.status_error = MCPServerUnavailableError("unavailable")
            else:
                installed.append(bridge.renewal)
                bridge.renewal = None

        bridge.before_answer = the_bridge_cannot_confirm
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"}
        )
        unconfirmed = await _row(client)

        # Later the bridge can say that this attempt's grant is the one in place.
        bridge.status_error = None
        if installed:
            bridge.renewal = installed[0]
        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        row = await _row(client)

    assert callback.headers["Location"].endswith("outcome=failed")
    assert unconfirmed["signed_in_at"] is None
    assert row["signed_in_at"] == NOW.isoformat().replace("+00:00", "Z")


async def test_the_row_follows_the_renewal_the_bridge_says_is_in_place(tmp_path: Path) -> None:
    """Even one dated no later than the recorded sign-in: the bridge names the grant in use."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)
        bridge.renewal = MCPBridgeRenewal(attempt="b" * 64, renewed_at=NOW - timedelta(hours=1))
        clock.advance(timedelta(hours=2))
        await service.sweep_sign_ins()
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert authorization is not None
    assert authorization.signed_in_at == NOW - timedelta(hours=1)
    # Once for the renewal, once for the correction, and not again.
    assert len(events) == 2


async def test_a_sweep_never_writes_an_answer_older_than_the_row_it_read(tmp_path: Path) -> None:
    """A renewal begins, installs and is recorded while the sweep waits on the bridge."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)
        clock.advance(timedelta(hours=2))

        async def a_renewal_completes_meanwhile() -> None:
            await _renewed(client)

        bridge.after_status_read = a_renewal_completes_meanwhile
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")
        alerts = await _alerts(composition)

    assert len(bridge.completed) == 2
    assert authorization is not None
    # The sweep's answer described the first renewal; the row had moved on.
    assert authorization.signed_in_at == NOW + timedelta(hours=2)
    assert len(events) == 2
    assert alerts == []


async def test_a_renewal_replaced_between_its_confirmation_and_its_record_claims_nothing(
    tmp_path: Path,
) -> None:
    """The bridge names A; B then installs before A reaches the row."""
    clock = FixedClock(NOW)
    bridge = GatedBridge()
    bridge.answer[1].clear()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        first = await _begin(client)
        tasks: list[asyncio.Task[httpx.Response]] = []

        async def another_renewal_installs() -> None:
            # The first callback has stalled long enough that a second may proceed.
            clock.advance(timedelta(minutes=6))
            second = await _begin(client)
            tasks.append(
                asyncio.create_task(
                    client.get("/v1/mcp-oauth/callback", params={"state": second, "code": "code-2"})
                )
            )
            bridge.release[1].set()
            await asyncio.wait_for(bridge.installed[1].wait(), 10)

        # Runs after the bridge has told A's callback that A is in place.
        bridge.after_status_read = another_renewal_installs
        bridge.release[0].set()
        earlier = await client.get(
            "/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"}
        )
        async with composition.uow_factory() as uow:
            between = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
        bridge.answer[1].set()
        later = await tasks[0]
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    # With another exchange in flight the earlier answer cannot be confirmed.
    assert earlier.headers["Location"].endswith("outcome=failed")
    assert between is not None and between.signed_in_at is None
    assert later.headers["Location"].endswith("outcome=signed_in")
    assert authorization is not None
    assert authorization.signed_in_at == NOW + timedelta(minutes=6)
    assert len(events) == 1


async def test_only_one_renewal_is_exchanged_at_a_time(tmp_path: Path) -> None:
    """A second callback while the first is exchanging never reaches the bridge."""
    clock = FixedClock(NOW)
    bridge = GatedBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        first = await _begin(client)
        exchanging = asyncio.create_task(
            client.get("/v1/mcp-oauth/callback", params={"state": first, "code": "code-1"})
        )
        await asyncio.wait_for(bridge.entered[0].wait(), 10)

        clock.advance(timedelta(minutes=1))
        second = await _begin(client)
        # Bounded: a second callback that reached the bridge would wait on it forever.
        refused = await asyncio.wait_for(
            client.get("/v1/mcp-oauth/callback", params={"state": second, "code": "code-2"}), 10
        )
        replayed = await client.get(
            "/v1/mcp-oauth/callback", params={"state": second, "code": "code-2"}
        )
        async with composition.uow_factory() as uow:
            waiting = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

        bridge.release[0].set()
        finished = await exchanging
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert refused.headers["Location"].endswith("outcome=failed")
    assert replayed.headers["Location"] == "veetbot://mcp-sign-in?outcome=expired"
    # The bridge was asked to complete one renewal, and its exchange mark stood.
    assert [request["code"] for request in bridge.completed] == ["code-1"]
    assert waiting is not None
    assert waiting.exchanging_state_hash == hashlib.sha256(first.encode("ascii")).hexdigest()
    assert finished.headers["Location"].endswith("outcome=signed_in")
    assert authorization is not None
    assert authorization.signed_in_at == NOW + timedelta(minutes=1)
    assert authorization.exchanging_state_hash is None


async def test_an_ended_alert_is_dropped_once_the_server_was_removed() -> None:
    """Even when a server of the same name has been added again since."""
    clock = FixedClock(NOW)
    async with (
        _composition(gateway=FakeGateway(), clock=clock) as composition,
        _client(composition) as client,
    ):
        service, ended = await _refused(composition, client)
        clock.advance(timedelta(minutes=1))
        removed = await client.delete("/v1/mcp-servers/docs")
        added = await client.post(
            "/v1/mcp-servers",
            json={"server_id": "docs", "url": "https://mcp.example.com/mcp", "access": "changes"},
        )
        assert removed.status_code == 204 and added.status_code == 201, added.text

        await service._alert_sign_in_ended(ended)
        alerts = await _alerts(composition)

    assert alerts == []


async def test_starting_another_sign_in_does_not_postpone_a_lost_renewal(tmp_path: Path) -> None:
    """The wait is for the exchange that lost its answer, not for the row's last change."""
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"})

        clock.advance(timedelta(minutes=5, seconds=59))
        await _begin(client)
        clock.advance(timedelta(seconds=1))
        await service.sweep_sign_ins()
        row = await _row(client)

    assert row["signed_in_at"] == NOW.isoformat().replace("+00:00", "Z")


async def test_the_warning_scan_reads_each_row_under_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A renewal recorded beside the scan must be seen by it, or made to wait for it."""
    clock = FixedClock(NOW)
    reads: list[tuple[str, bool]] = []
    read = InMemoryMCPServerRepository.get_authorization

    async def recorded(
        self: InMemoryMCPServerRepository,
        tenant_id: str,
        server_id: str,
        *,
        for_update: bool = False,
    ) -> Any:
        reads.append((server_id, for_update))
        return await read(self, tenant_id, server_id, for_update=for_update)

    async with _svp(tmp_path, FakeBridge(), clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)
        clock.advance(timedelta(days=28))
        monkeypatch.setattr(InMemoryMCPServerRepository, "get_authorization", recorded)
        assert await service.sweep_sign_ins() == 1

    # The last read of the row is the one the alert was decided from.
    assert reads[-1] == ("svp_read", True)


async def test_a_renewal_the_platform_heard_of_is_not_recorded_twice(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    async with _svp(tmp_path, FakeBridge(), clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)
        clock.advance(timedelta(hours=1))
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            events = await uow.process_events.list("settings.mcp_servers.signed_in")

    assert len(events) == 1


async def test_the_sweep_restores_a_lifetime_an_earlier_release_dropped(tmp_path: Path) -> None:
    """A release from before ADR-0384 rewrites the row's metadata without the member."""
    clock = FixedClock(NOW)
    bridge = FakeBridge()
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        await _renewed(client)
        async with composition.uow_factory() as uow:
            stored = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
            assert stored is not None
            await uow.mcp_servers.put_authorization(
                stored.model_copy(
                    update={
                        "metadata": stored.metadata.model_copy(
                            update={"sign_in_lifetime_seconds": None}
                        )
                    }
                )
            )
        clock.advance(timedelta(days=28))
        sent = await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            restored = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

        # The bridge later learns the service allows longer; the next sweep follows it.
        bridge.lifetime = 60 * 86_400
        await service.sweep_sign_ins()
        async with composition.uow_factory() as uow:
            extended = await uow.mcp_servers.get_authorization(TENANT, "svp_read")

    assert restored is not None and extended is not None
    assert restored.sign_in_expires_at == NOW + timedelta(days=30)
    assert sent == 1
    assert extended.sign_in_expires_at == NOW + timedelta(days=60)
    assert extended.signed_in_at == NOW


async def test_a_bridge_that_cannot_answer_is_asked_again(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True, status_error=MCPServerUnavailableError("unavailable"))
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert service is not None
        state = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "code-1"})
        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        waiting = await _row(client)
        bridge.status_error = None
        await service.sweep_sign_ins()
        row = await _row(client)

    assert waiting["signed_in_at"] is None
    assert row["signed_in_at"] == NOW.isoformat().replace("+00:00", "Z")


# A refused grant is said, and shown, for what it is

CALL = MCPRemoteTool(
    name="call_operation",
    description="Call one operation.",
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
)
REFUSED_EVENT = "settings.mcp_servers.sign_in_refused"


def _answering(*codes: str | None) -> ScriptedMCPServer:
    """A bridge whose calls fail with these codes in turn; `None` is an answer."""
    return ScriptedMCPServer(
        name="svp_read",
        discovery=MCPDiscovery(tools=(CALL,)),
        responses=tuple(
            ScriptedMCPResponse(
                name="call_operation",
                result=(
                    MCPCallResult(content=("{}",))
                    if code is None
                    else MCPCallResult(
                        is_error=True, content=(code,), structured={"effect_status": "not_applied"}
                    )
                ),
            )
            for code in codes
        ),
    )


async def _caller(composition: Composition) -> Callable[[], Awaitable[Any]]:
    """One prepared session's way to call the bridge through the runtime."""
    session_id = await composition.sessions.create()
    await composition.mcp.prepare(session_id, composition.principal)
    stored = await _stored(composition, "svp_read")
    assert stored is not None
    spec = map_discovered_tools(stored, (CALL,)).accepted[0].spec
    context = replace(tool_context(), session_id=session_id, tenant_id=TENANT)

    async def call() -> Any:
        return await composition.mcp.call_tool(context, spec, "call_operation", {})

    return call


async def _refusals(composition: Composition) -> int:
    async with composition.uow_factory() as uow:
        return len(await uow.process_events.list(REFUSED_EVENT))


async def test_a_refused_grant_is_reported_as_an_ended_sign_in_and_shown_as_one(
    tmp_path: Path,
) -> None:
    """Production, 2026-12-17: the grant had ended, the row said Ready, and the
    model was told only that a credential was rejected."""
    script = _answering("svp.sign_in_ended")
    async with _svp(tmp_path, FakeBridge(), script=script) as (composition, client):
        before = await _row(client)
        result = await (await _caller(composition))()
        after = await _row(client)

    assert before == SVP_VIEW
    assert result.failure is not None
    assert result.failure.reason_code == "svp.sign_in_ended"
    assert result.failure.retryable is False
    told = message_for(result.failure.reason_code)
    assert "Scale VP sign-in has ended" in told and "Settings" in told
    assert after == {**SVP_VIEW, "status": "sign_in_required"}


@pytest.mark.parametrize("code", ["svp.credential_rejected", "svp.provider_unavailable", None])
async def test_only_an_ended_sign_in_marks_the_row(tmp_path: Path, code: str | None) -> None:
    async with _svp(tmp_path, FakeBridge(), script=_answering(code)) as (composition, client):
        await (await _caller(composition))()
        row = await _row(client)
        recorded = await _refusals(composition)

    assert row == SVP_VIEW
    assert recorded == 0


async def test_a_renewal_clears_a_refusal_until_the_new_grant_is_refused(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    script = _answering("svp.sign_in_ended", "svp.sign_in_ended")
    async with _svp(tmp_path, FakeBridge(), script=script, clock=clock) as (composition, client):
        call = await _caller(composition)
        await call()
        clock.advance(timedelta(minutes=5))
        await _renewed(client)
        renewed = await _row(client)
        clock.advance(timedelta(days=1))
        await call()
        refused_again = await _row(client)

    assert renewed["status"] == "ready"
    assert renewed["signed_in_at"] is not None
    assert refused_again["status"] == "sign_in_required"


async def test_a_refusal_is_recorded_once_for_a_sign_in(tmp_path: Path) -> None:
    script = _answering("svp.sign_in_ended", "svp.sign_in_ended")
    async with _svp(tmp_path, FakeBridge(), script=script) as (composition, client):
        call = await _caller(composition)
        await call()
        await call()
        recorded = await _refusals(composition)
        row = await _row(client)

    assert recorded == 1
    assert row["status"] == "sign_in_required"


async def test_a_call_that_began_before_a_renewal_is_not_held_against_it(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    async with _svp(tmp_path, FakeBridge(), clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert isinstance(service, MCPServerSettingsService)
        began = clock.now()
        clock.advance(timedelta(seconds=30))
        await _renewed(client)
        # The old grant's refusal arrives after the renewal that replaced it.
        await service.sign_in_refused(TENANT, "svp_read", called_at=began)
        row = await _row(client)
        recorded = await _refusals(composition)

    assert row["status"] == "ready"
    assert recorded == 0


async def _signed_in_at(composition: Composition) -> datetime:
    async with composition.uow_factory() as uow:
        authorization = await uow.mcp_servers.get_authorization(TENANT, "svp_read")
    assert authorization is not None and authorization.signed_in_at is not None
    return authorization.signed_in_at


async def test_a_refusal_naming_the_replaced_grant_is_not_held_against_its_renewal(
    tmp_path: Path,
) -> None:
    """The refused call began after the renewal, but spent the grant it replaced."""
    clock = FixedClock(NOW)
    async with _svp(tmp_path, FakeBridge(), clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert isinstance(service, MCPServerSettingsService)
        await _renewed(client)
        replaced = await _signed_in_at(composition) - timedelta(days=1)
        clock.advance(timedelta(seconds=30))
        await service.sign_in_refused(
            TENANT, "svp_read", called_at=clock.now(), grant_signed_in_at=replaced
        )
        row = await _row(client)

    assert row["status"] == "ready"


async def test_a_refusal_of_a_renewal_not_yet_recorded_shows_once_it_is(
    tmp_path: Path,
) -> None:
    """The bridge installed a renewal whose answer the platform has not yet read."""
    clock = FixedClock(NOW)
    bridge = FakeBridge(lost_answer=True)
    async with _svp(tmp_path, bridge, clock=clock) as (composition, client):
        service = composition.services.mcp_servers
        assert isinstance(service, MCPServerSettingsService)
        state = await _begin(client)
        await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "c"})
        assert bridge.renewal is not None
        installed = bridge.renewal.renewed_at
        await service.sign_in_refused(
            TENANT, "svp_read", called_at=clock.now(), grant_signed_in_at=installed
        )
        before = await _row(client)
        # The sweep asks the bridge once no completion can still be in flight.
        clock.advance(timedelta(minutes=6))
        await service.sweep_sign_ins()
        after = await _row(client)
        recorded = await _signed_in_at(composition)

    assert before["status"] != "sign_in_required"
    assert recorded == installed
    assert after["status"] == "sign_in_required"


async def test_the_runtime_holds_a_refusal_against_the_sign_in_the_bridge_names(
    tmp_path: Path,
) -> None:
    replaced = NOW - timedelta(days=1)
    script = ScriptedMCPServer(
        name="svp_read",
        discovery=MCPDiscovery(tools=(CALL,)),
        responses=(
            ScriptedMCPResponse(
                name="call_operation",
                result=MCPCallResult(
                    is_error=True,
                    content=("svp.sign_in_ended",),
                    structured={
                        "effect_status": "not_applied",
                        "signed_in_at": replaced.timestamp(),
                    },
                ),
            ),
        ),
    )
    clock = FixedClock(NOW)
    async with _svp(tmp_path, FakeBridge(), script=script, clock=clock) as (composition, client):
        await _renewed(client)
        # The call begins after the renewal, so only the name it carries spares it.
        clock.advance(timedelta(seconds=30))
        result = await (await _caller(composition))()
        row = await _row(client)

    assert result.failure is not None
    assert result.failure.reason_code == "svp.sign_in_ended"
    assert row["status"] == "ready"


async def test_a_refusal_is_recorded_only_for_a_bridge(tmp_path: Path) -> None:
    async with _svp(tmp_path, FakeBridge()) as (composition, client):
        service = composition.services.mcp_servers
        assert isinstance(service, MCPServerSettingsService)
        created = await client.post(
            "/v1/mcp-servers",
            json={"server_id": "docs", "url": "https://mcp.example.com/mcp", "access": "changes"},
        )
        assert created.status_code == 201, created.text
        await service.sign_in_refused(TENANT, "docs", called_at=NOW)
        await service.sign_in_refused(TENANT, "unknown", called_at=NOW)
        recorded = await _refusals(composition)

    assert recorded == 0


async def test_a_refusal_that_cannot_be_recorded_still_reaches_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the event log is down")

    script = _answering("svp.sign_in_ended")
    async with _svp(tmp_path, FakeBridge(), script=script) as (composition, _):
        monkeypatch.setattr(composition.services.mcp_servers, "sign_in_refused", broken)
        result = await (await _caller(composition))()

    assert result.failure is not None
    assert result.failure.reason_code == "svp.sign_in_ended"


async def test_without_settings_renewal_an_ended_sign_in_names_the_ceremony(
    tmp_path: Path,
) -> None:
    """Scale VP can be enabled without owner-added servers; Settings cannot renew it then."""
    script = _answering("svp.sign_in_ended")
    async with _svp(tmp_path, None, owner_settings=False, script=script) as (composition, _):
        assert composition.services.mcp_servers is None
        result = await (await _caller(composition))()

    assert result.failure is not None
    assert result.failure.reason_code == "svp.sign_in_ended_ceremony"
    assert result.failure.retryable is False
    told = message_for(result.failure.reason_code)
    assert "Scale VP sign-in has ended" in told
    assert "sign-in ceremony" in told and "Settings" not in told
