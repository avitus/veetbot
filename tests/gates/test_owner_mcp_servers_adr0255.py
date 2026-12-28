"""ADR-0255 owner-added MCP servers: the Settings routes, sign-in, and the runtime."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from agent_core.adapters.credentials import MappingCredentialResolver
from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.mcp.scripted import ScriptedMCPClientFactory
from agent_core.adapters.sealing import AESGCMSecretSealer
from agent_core.api import create_app
from agent_core.application.mcp_servers import MCPServerSettingsService
from agent_core.bootstrap import Composition, build
from agent_core.config import load_settings
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.errors import (
    MCPGrantRejectedError,
    MCPServerUnavailableError,
    MCPSignInUnsupportedError,
)
from agent_core.domain.mcp import (
    MCPAuthorizationMetadata,
    MCPAuthScheme,
    MCPCallResult,
    MCPClientRegistration,
    MCPDiscovery,
    MCPProbeResult,
    MCPRemoteTool,
    MCPServerAccess,
    MCPServerConfig,
    MCPTokenGrant,
    MCPTransport,
    ScriptedMCPResponse,
    ScriptedMCPServer,
)
from agent_core.domain.messages import ScriptedToolCall, ScriptedTurn, StopReason, TextPart
from agent_core.domain.policies import IdempotencyClass, RiskLevel, SideEffectClass
from agent_core.domain.runs import RunStatus
from agent_core.mcp.mapping import map_discovered_tools
from agent_core.mcp.runtime import MCPRuntime
from agent_core.tools.registry import StaticToolRegistry
from tests.contract.support import tool_context
from tests.gates.test_deferred_tools_adr0123 import _production
from tests.unit.test_config import base_environment

TENANT = "local"
PRINCIPAL_ID = "local-user"
NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
CALLBACK = "http://127.0.0.1:8000/v1/mcp-oauth/callback"
ENABLED = {
    "AGENT_MCP_SERVERS_ENABLED": "1",
    "MCP_AUTHORIZATION_KEY": KEY,
    "MCP_OAUTH_CALLBACK_URL": CALLBACK,
}
URL = "https://mcp.example.com/mcp"
AUTHORIZATION_SERVER = "https://auth.example.com"
METADATA = MCPAuthorizationMetadata(
    resource=URL,
    issuer="https://auth.example.com/",
    authorization_endpoint=AUTHORIZATION_SERVER + "/authorize",
    token_endpoint=AUTHORIZATION_SERVER + "/token",
    registration_endpoint=AUTHORIZATION_SERVER + "/register",
    scopes=("design:read", "design:write"),
    token_endpoint_auth_methods=("client_secret_post", "none"),
)
SECRET_VALUES = ("client-secret-1", "access-1", "refresh-1")


class FakeGateway:
    """Authored sign-in traffic: what the probe finds and how grants answer."""

    def __init__(
        self,
        *,
        authorization: MCPAuthorizationMetadata | None = METADATA,
        probe_error: Exception | None = None,
        exchange_error: Exception | None = None,
        refresh_error: Exception | None = None,
        expires_in: int | None = 3600,
    ) -> None:
        self.authorization = authorization
        self.probe_error = probe_error
        self.exchange_error = exchange_error
        self.refresh_error = refresh_error
        self.expires_in = expires_in
        self.calls: list[tuple[str, Any]] = []
        self.refreshes = 0

    async def probe(self, url: str) -> MCPProbeResult:
        self.calls.append(("probe", url))
        if self.probe_error is not None:
            raise self.probe_error
        return MCPProbeResult(authorization=self.authorization)

    async def register(
        self, metadata: MCPAuthorizationMetadata, redirect_uri: str
    ) -> MCPClientRegistration:
        self.calls.append(("register", redirect_uri))
        return MCPClientRegistration(
            client_id="client-1", client_secret=SECRET_VALUES[0], auth_method="client_secret_post"
        )

    async def exchange(
        self,
        metadata: MCPAuthorizationMetadata,
        registration: MCPClientRegistration,
        *,
        code: str,
        verifier: str,
        redirect_uri: str,
    ) -> MCPTokenGrant:
        self.calls.append(("exchange", (code, verifier, redirect_uri, registration)))
        if self.exchange_error is not None:
            raise self.exchange_error
        return MCPTokenGrant(
            access_token="access-1", refresh_token="refresh-1", expires_in=self.expires_in
        )

    async def refresh(
        self,
        metadata: MCPAuthorizationMetadata,
        registration: MCPClientRegistration,
        *,
        refresh_token: str,
    ) -> MCPTokenGrant:
        self.calls.append(("refresh", refresh_token))
        if self.refresh_error is not None:
            raise self.refresh_error
        self.refreshes += 1
        number = self.refreshes + 1
        return MCPTokenGrant(
            access_token=f"access-{number}",
            refresh_token=f"refresh-{number}",
            expires_in=self.expires_in,
        )


def _principal(*scopes: str) -> Principal:
    return Principal(
        tenant_id=TENANT,
        principal_id=PRINCIPAL_ID,
        roles={"user"},
        scopes=set(scopes or ("settings.read", "settings.write")),
    )


@asynccontextmanager
async def _composition(
    *scopes: str,
    environment: dict[str, str] | None = None,
    gateway: FakeGateway | None = None,
    **build_kwargs: Any,
) -> AsyncIterator[Composition]:
    settings = load_settings(
        {
            **base_environment(),
            "SANDBOX_MECHANISM": "fake",
            **(ENABLED if environment is None else environment),
        }
    )
    async with build(
        settings=settings,
        storage="memory",
        sequential_ids=True,
        principal=_principal(*scopes),
        clock=build_kwargs.pop("clock", FixedClock(NOW)),
        mcp_oauth_gateway=gateway or FakeGateway(),
        **build_kwargs,
    ) as composition:
        yield composition


@asynccontextmanager
async def _client(composition: Composition) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        composition.services,
        composition.settings,
        composition.principal,
        composition.new_request_id,
        composition.readiness_probe,
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client


def _add(server_id: str = "docs", url: str = URL, access: str = "changes") -> dict[str, str]:
    return {"server_id": server_id, "url": url, "access": access}


async def _stored(composition: Composition, server_id: str = "docs") -> MCPServerConfig | None:
    async with composition.uow_factory() as uow:
        stored: MCPServerConfig | None = await uow.mcp_servers.get(TENANT, server_id)
        return stored


async def _signed_in(client: httpx.AsyncClient, server_id: str = "docs") -> None:
    started = await client.post(f"/v1/mcp-servers/{server_id}/sign-in")
    assert started.status_code == 200, started.text
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    callback = await client.get("/v1/mcp-oauth/callback", params={"state": state, "code": "c"})
    assert callback.headers["Location"].endswith("outcome=signed_in")


# The Settings routes


async def test_enabled_settings_list_mcp_servers() -> None:
    async with _composition() as composition, _client(composition) as client:
        response = await client.get("/v1/mcp-servers")
    assert response.status_code == 200
    assert response.json() == {"servers": []}
    assert response.headers["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/mcp-servers"),
        ("POST", "/v1/mcp-servers"),
        ("PATCH", "/v1/mcp-servers/docs"),
        ("DELETE", "/v1/mcp-servers/docs"),
        ("POST", "/v1/mcp-servers/docs/sign-in"),
        ("DELETE", "/v1/mcp-servers/docs/sign-in"),
        ("GET", "/v1/mcp-oauth/callback"),
    ],
)
async def test_the_disabled_feature_mounts_no_route(method: str, path: str) -> None:
    async with _composition(environment={}) as composition, _client(composition) as client:
        response = await client.request(method, path, json=_add())
    assert response.status_code == 404
    assert composition.services.mcp_servers is None


async def test_an_open_server_is_ready_and_an_identical_add_is_a_replay() -> None:
    gateway = FakeGateway(authorization=None)
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        created = await client.post("/v1/mcp-servers", json=_add())
        replayed = await client.post("/v1/mcp-servers", json=_add())
        listed = await client.get("/v1/mcp-servers")
        stored = await _stored(composition)
    assert created.status_code == 201
    assert created.json() == {
        "server_id": "docs",
        "url": URL,
        "managed_by": "owner",
        "access": "changes",
        "authentication": "none",
        "status": "ready",
        "sign_in_host": None,
        "signed_in_at": None,
    }
    assert replayed.status_code == 200
    assert replayed.json() == created.json()
    assert listed.json() == {"servers": [created.json()]}
    assert gateway.calls == [("probe", URL)]
    assert stored is not None
    assert stored.owner_managed and not stored.operator_configured
    assert stored.transport is MCPTransport.HTTP
    assert stored.auth_scheme is MCPAuthScheme.NONE
    assert stored.required_scopes == frozenset()
    # Unclassified by the owner means the strictest classification.
    assert (stored.side_effect, stored.risk, stored.idempotency) == (
        SideEffectClass.EXTERNAL_WRITE,
        RiskLevel.HIGH,
        IdempotencyClass.NON_IDEMPOTENT,
    )


async def test_a_server_that_wants_sign_in_records_its_authorization_server() -> None:
    async with _composition() as composition, _client(composition) as client:
        created = await client.post("/v1/mcp-servers", json=_add(access="read_only"))
        stored = await _stored(composition)
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "docs")
    assert created.status_code == 201
    body = created.json()
    assert (body["authentication"], body["status"], body["sign_in_host"]) == (
        "sign_in",
        "sign_in_required",
        "auth.example.com",
    )
    assert body["access"] == "read_only"
    assert stored is not None and stored.auth_scheme is MCPAuthScheme.OAUTH2_AUTHORIZATION
    assert stored.credential_ref is None
    assert (stored.side_effect, stored.risk, stored.idempotency) == (
        SideEffectClass.NETWORK_READ,
        RiskLevel.LOW,
        IdempotencyClass.READ_ONLY,
    )
    assert authorization is not None and authorization.metadata == METADATA
    assert not authorization.signed_in


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"server_id": "docs"},
        {"url": URL},
        _add(server_id="Docs"),
        _add(server_id="1docs"),
        _add(server_id="d" * 33),
        _add(server_id="docs-two"),
        _add(url="http://mcp.example.com/mcp"),
        _add(url="https://localhost/mcp"),
        _add(url="https://10.0.0.8/mcp"),
        _add(url="https://[::1]/mcp"),
        _add(url="https://tools.internal/mcp"),
        _add(url="https://mcp.example.com:8443/mcp"),
        # Credentials in the URL, assembled so no literal carries them.
        _add(url="https://" + ":".join(("user", "word")) + "@mcp.example.com/mcp"),
        _add(url="https://mcp.example.com/mcp#fragment"),
        _add(url="mcp.example.com/mcp"),
        _add(access="everything"),
        {**_add(), "tenant_id": "other"},
    ],
)
async def test_an_invalid_add_is_malformed_and_stores_nothing(body: dict[str, Any]) -> None:
    gateway = FakeGateway()
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        response = await client.post("/v1/mcp-servers", json=body)
        listed = await client.get("/v1/mcp-servers")
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "malformed_request"
    assert listed.json() == {"servers": []}
    assert gateway.calls == []


async def test_reserved_taken_and_operator_names_conflict() -> None:
    operator = MCPServerConfig(
        tenant_id=TENANT,
        server_id="docs",
        transport=MCPTransport.STDIO,
        endpoint="/fixture/docs",
        operator_configured=True,
        side_effect=SideEffectClass.NETWORK_READ,
        risk=RiskLevel.LOW,
        idempotency=IdempotencyClass.READ_ONLY,
    )
    script = ScriptedMCPServer(name="docs", discovery=MCPDiscovery())
    async with (
        _composition(mcp_servers=(operator,), mcp_scripts={"docs": script}) as composition,
        _client(composition) as client,
    ):
        reserved = await client.post("/v1/mcp-servers", json=_add(server_id="gmail_extra"))
        operator_name = await client.post("/v1/mcp-servers", json=_add())
        patched = await client.patch("/v1/mcp-servers/docs", json={"access": "read_only"})
        removed = await client.delete("/v1/mcp-servers/docs")
        sign_in = await client.post("/v1/mcp-servers/docs/sign-in")
        await client.post("/v1/mcp-servers", json=_add(server_id="tools"))
        taken = await client.post(
            "/v1/mcp-servers", json=_add(server_id="tools", url="https://other.example.com/mcp")
        )
        listed = await client.get("/v1/mcp-servers")
    for response in (reserved, operator_name, patched, removed, sign_in, taken):
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "conflict"
    assert listed.json()["servers"][0] == {
        "server_id": "docs",
        "url": None,
        "managed_by": "operator",
        "access": "read_only",
        "authentication": "operator",
        "status": "ready",
        "sign_in_host": None,
        "signed_in_at": None,
    }


async def test_a_seventeenth_server_is_refused() -> None:
    async with (
        _composition(gateway=FakeGateway(authorization=None)) as composition,
        _client(composition) as client,
    ):
        for index in range(16):
            created = await client.post(
                "/v1/mcp-servers",
                json=_add(server_id=f"s{index}", url=f"https://s{index}.example.com/mcp"),
            )
            assert created.status_code == 201
        refused = await client.post(
            "/v1/mcp-servers", json=_add(server_id="s16", url="https://s16.example.com/mcp")
        )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "conflict"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (MCPServerUnavailableError(), 502, "mcp_server_unavailable"),
        (MCPSignInUnsupportedError(), 422, "mcp_sign_in_unsupported"),
    ],
)
async def test_a_server_veetbot_cannot_use_is_refused_with_its_own_code(
    error: Exception, status: int, code: str
) -> None:
    gateway = FakeGateway(probe_error=error)
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        response = await client.post("/v1/mcp-servers", json=_add())
        listed = await client.get("/v1/mcp-servers")
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert listed.json() == {"servers": []}


async def test_reads_and_writes_need_their_own_settings_scope() -> None:
    async with _composition("settings.read") as composition, _client(composition) as client:
        assert (await client.get("/v1/mcp-servers")).status_code == 200
        for method, path in (
            ("POST", "/v1/mcp-servers"),
            ("PATCH", "/v1/mcp-servers/docs"),
            ("DELETE", "/v1/mcp-servers/docs"),
            ("POST", "/v1/mcp-servers/docs/sign-in"),
            ("DELETE", "/v1/mcp-servers/docs/sign-in"),
        ):
            response = await client.request(method, path, json=_add())
            assert response.status_code == 403, (method, path)
    async with _composition("settings.write") as composition, _client(composition) as client:
        assert (await client.get("/v1/mcp-servers")).status_code == 403


async def test_access_changes_reclassify_and_removal_is_idempotent() -> None:
    async with (
        _composition(gateway=FakeGateway(authorization=None)) as composition,
        _client(composition) as client,
    ):
        await client.post("/v1/mcp-servers", json=_add())
        patched = await client.patch("/v1/mcp-servers/docs", json={"access": "read_only"})
        stored = await _stored(composition)
        unknown = await client.patch("/v1/mcp-servers/missing", json={"access": "read_only"})
        invalid = await client.patch("/v1/mcp-servers/docs", json={"access": "all"})
        first = await client.delete("/v1/mcp-servers/docs")
        second = await client.delete("/v1/mcp-servers/docs")
        listed = await client.get("/v1/mcp-servers")
        async with composition.uow_factory() as uow:
            events = await uow.process_events.list("settings.mcp_servers.removed")
    assert patched.status_code == 200 and patched.json()["access"] == "read_only"
    assert stored is not None and stored.side_effect is SideEffectClass.NETWORK_READ
    assert unknown.status_code == 404
    assert invalid.status_code == 400
    assert (first.status_code, second.status_code) == (204, 204)
    assert listed.json() == {"servers": []}
    assert len(events) == 1 and events[0].payload == {
        "tenant_id": TENANT,
        "server_id": "docs",
        "access": "read_only",
    }


# Signing in


class _RotatingRegistration(FakeGateway):
    async def register(
        self, metadata: MCPAuthorizationMetadata, redirect_uri: str
    ) -> MCPClientRegistration:
        registration = await super().register(metadata, redirect_uri)
        if self.calls.count(("register", redirect_uri)) == 1:
            return registration
        return MCPClientRegistration(client_id="replacement", auth_method="none")


@pytest.mark.parametrize("minutes", [0, 11])
async def test_retry_after_no_callback_replaces_a_stale_client(minutes: int) -> None:
    """MagicPath refused the saved client in the browser, before any callback."""
    clock = FixedClock(NOW)
    gateway = _RotatingRegistration(refresh_error=MCPGrantRejectedError())
    async with (
        _composition(gateway=gateway, clock=clock) as composition,
        _client(composition) as client,
    ):
        service = composition.services.mcp_servers
        assert service is not None
        await client.post("/v1/mcp-servers", json=_add("magicpath"))
        await _signed_in(client, "magicpath")
        with pytest.raises(PermissionError):
            await service.access_token(TENANT, "magicpath", force_refresh=True)
        first = await service.begin_sign_in(composition.principal, "magicpath")
        stale = parse_qs(urlsplit(first.authorization_url).query)
        assert stale["client_id"] == ["client-1"]
        clock.advance(timedelta(minutes=minutes))
        retry = await service.begin_sign_in(composition.principal, "magicpath")
        fresh = parse_qs(urlsplit(retry.authorization_url).query)
        assert fresh["client_id"] == ["replacement"]
        assert fresh["code_challenge"] != stale["code_challenge"]
        assert await service.complete_sign_in(stale["state"][0], "old", None) == (None, "expired")
        assert await service.complete_sign_in(fresh["state"][0], "new", None) == (
            "magicpath",
            "signed_in",
        )
        assert gateway.calls[-1][1][3] == MCPClientRegistration(
            client_id="replacement", auth_method="none"
        )
        assert (await service.access_token(TENANT, "magicpath")).reveal() == "access-1"


async def test_retry_keeps_the_registration_while_signed_in() -> None:
    gateway = _RotatingRegistration()
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        await client.post("/v1/mcp-servers", json=_add())
        await _signed_in(client)
        for _ in range(2):
            started = await client.post("/v1/mcp-servers/docs/sign-in")
            assert parse_qs(urlsplit(started.json()["authorization_url"]).query)["client_id"] == [
                "client-1"
            ]
        assert gateway.calls.count(("register", CALLBACK)) == 1


async def test_sign_in_registers_once_and_the_callback_stores_sealed_tokens() -> None:
    gateway = FakeGateway()
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        await client.post("/v1/mcp-servers", json=_add())
        started = await client.post("/v1/mcp-servers/docs/sign-in")
        query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
        callback = await client.get(
            "/v1/mcp-oauth/callback", params={"state": query["state"][0], "code": "the-code"}
        )
        replay = await client.get(
            "/v1/mcp-oauth/callback", params={"state": query["state"][0], "code": "the-code"}
        )
        listed = await client.get("/v1/mcp-servers")
        again = await client.post("/v1/mcp-servers/docs/sign-in")
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "docs")
            events = await uow.process_events.list("settings.mcp_servers.signed_in")
    assert started.status_code == 200
    assert started.json()["callback_scheme"] == "veetbot"
    assert started.json()["expires_at"] == (NOW + timedelta(minutes=10)).isoformat().replace(
        "+00:00", "Z"
    )
    assert urlsplit(started.json()["authorization_url"]).netloc == "auth.example.com"
    assert {name: values[0] for name, values in query.items() if name != "state"} == {
        "response_type": "code",
        "client_id": "client-1",
        "redirect_uri": CALLBACK,
        "code_challenge": query["code_challenge"][0],
        "code_challenge_method": "S256",
        "resource": URL,
        "scope": "design:read design:write",
    }
    assert callback.status_code == 303
    assert callback.headers["Location"] == "veetbot://mcp-sign-in?server_id=docs&outcome=signed_in"
    assert callback.headers["Cache-Control"] == "private, no-store"
    assert "the-code" not in callback.text
    assert replay.headers["Location"] == "veetbot://mcp-sign-in?outcome=expired"
    server = listed.json()["servers"][0]
    assert server["status"] == "ready"
    assert server["signed_in_at"] is not None
    assert again.status_code == 200
    # The registration is kept for the same callback, so a second sign-in reuses it.
    assert [call[0] for call in gateway.calls] == ["probe", "register", "exchange"]
    exchanged = gateway.calls[2][1]
    assert exchanged[0] == "the-code" and exchanged[2] == CALLBACK
    assert exchanged[3].client_secret == "client-secret-1"
    assert authorization is not None and authorization.signed_in
    sealed = authorization.model_dump_json()
    assert all(value not in sealed for value in SECRET_VALUES)
    assert len(events) == 1 and events[0].payload == {"tenant_id": TENANT, "server_id": "docs"}


@pytest.mark.parametrize("case", ["denied", "rejected", "expired", "unknown"])
async def test_a_failed_callback_signs_nothing_in(case: str) -> None:
    clock = FixedClock(NOW)
    gateway = FakeGateway(exchange_error=MCPGrantRejectedError() if case == "rejected" else None)
    async with (
        _composition(gateway=gateway, clock=clock) as composition,
        _client(composition) as client,
    ):
        await client.post("/v1/mcp-servers", json=_add())
        started = await client.post("/v1/mcp-servers/docs/sign-in")
        state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
        params: dict[str, str] = {"state": state, "code": "c"}
        if case == "denied":
            params = {"state": state, "error": "access_denied"}
        elif case == "expired":
            clock.advance(timedelta(minutes=11))
        elif case == "unknown":
            params = {"state": "not-a-state", "code": "c"}
        callback = await client.get("/v1/mcp-oauth/callback", params=params)
        listed = await client.get("/v1/mcp-servers")
    expected = {
        "denied": "veetbot://mcp-sign-in?server_id=docs&outcome=failed",
        "rejected": "veetbot://mcp-sign-in?server_id=docs&outcome=failed",
        "expired": "veetbot://mcp-sign-in?server_id=docs&outcome=expired",
        "unknown": "veetbot://mcp-sign-in?outcome=expired",
    }[case]
    assert callback.status_code == 303
    assert callback.headers["Location"] == expected
    assert "access_denied" not in callback.text
    assert listed.json()["servers"][0]["status"] == "sign_in_required"


async def test_signing_out_forgets_the_tokens_and_an_open_server_needs_no_sign_in() -> None:
    async with _composition() as composition, _client(composition) as client:
        await client.post("/v1/mcp-servers", json=_add())
        await _signed_in(client)
        signed_out = await client.delete("/v1/mcp-servers/docs/sign-in")
        listed = await client.get("/v1/mcp-servers")
        async with composition.uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(TENANT, "docs")
    assert signed_out.status_code == 204
    assert listed.json()["servers"][0]["status"] == "sign_in_required"
    assert authorization is not None and not authorization.signed_in
    assert authorization.client_id == "client-1"
    async with (
        _composition(gateway=FakeGateway(authorization=None)) as composition,
        _client(composition) as client,
    ):
        await client.post("/v1/mcp-servers", json=_add())
        refused = await client.post("/v1/mcp-servers/docs/sign-in")
    assert refused.status_code == 409


# The runtime's tokens


async def test_tokens_refresh_near_expiry_and_a_rejected_refresh_signs_out() -> None:
    clock = FixedClock(NOW)
    gateway = FakeGateway(expires_in=600)
    async with (
        _composition(gateway=gateway, clock=clock) as composition,
        _client(composition) as client,
    ):
        service = composition.services.mcp_servers
        assert service is not None
        await client.post("/v1/mcp-servers", json=_add())
        await _signed_in(client)
        fresh = await service.access_token(TENANT, "docs")
        clock.advance(timedelta(seconds=541))
        refreshed = await service.access_token(TENANT, "docs")
        forced = await service.access_token(TENANT, "docs", force_refresh=True)
        gateway.refresh_error = MCPGrantRejectedError()
        with pytest.raises(PermissionError):
            await service.access_token(TENANT, "docs", force_refresh=True)
        listed = await client.get("/v1/mcp-servers")
        with pytest.raises(PermissionError):
            await service.access_token(TENANT, "docs")
    assert fresh.reveal() == "access-1"
    assert refreshed.reveal() == "access-2"
    assert forced.reveal() == "access-3"
    # Each refresh spends the rotated token the previous one stored.
    assert [call[1] for call in gateway.calls if call[0] == "refresh"] == [
        "refresh-1",
        "refresh-2",
        "refresh-3",
    ]
    assert listed.json()["servers"][0]["status"] == "sign_in_required"


def _remote(name: str, description: str = "Read a design.") -> MCPRemoteTool:
    return MCPRemoteTool(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    )


@pytest.mark.parametrize("withdraw", [None, "access", "login", "message", "expiry"])
async def test_a_refused_call_forces_one_refresh_and_rechecks_access(
    withdraw: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.events import NewEvent
    from agent_core.domain.policies import MCPRequestConstraint

    script = ScriptedMCPServer(
        name="docs",
        discovery=MCPDiscovery(tools=(_remote("get_design"),)),
        responses=(
            ScriptedMCPResponse(name="get_design", outcome="unauthorized"),
            ScriptedMCPResponse(name="get_design", result=MCPCallResult(content=("design",))),
        ),
    )
    factory = ScriptedMCPClientFactory({"docs": script})
    gateway = FakeGateway()
    clock = FixedClock(NOW)
    async with (
        _composition(gateway=gateway, mcp_client_factory=factory, clock=clock) as composition,
        _client(composition) as client,
    ):
        await client.post("/v1/mcp-servers", json=_add(access="read_only"))
        await _signed_in(client)
        session_id = await composition.sessions.create()
        await composition.mcp.prepare(session_id, composition.principal)
        stored = await _stored(composition)
        assert stored is not None
        spec = map_discovered_tools(stored, script.discovery.tools).accepted[0].spec
        context = replace(tool_context(), session_id=session_id, tenant_id=TENANT)
        if withdraw in {"message", "expiry"}:
            message = NewEvent(
                session_id=session_id,
                run_id=None,
                actor_type="principal",
                actor_id=composition.principal.principal_id,
                event_type="user.message.created",
                payload={"content": "Inspect the design."},
            )
            async with composition.uow_factory() as uow:
                seed = await uow.events.append(message)
            context = replace(
                context,
                principal=composition.principal,
                required_mcp_request=MCPRequestConstraint(
                    event_id=seed.id, expires_at=clock.now() + timedelta(hours=2)
                ),
            )
        transport = factory.created[0]
        reauthenticate = transport.reauthenticate

        async def refresh(credential: Any, environment: dict[str, str]) -> bool:
            changed = await reauthenticate(credential, environment)
            if withdraw == "access":
                response = await client.patch("/v1/mcp-servers/docs", json={"access": "changes"})
                assert response.is_success
            elif withdraw == "login":
                clock.advance(timedelta(seconds=1))
                await _signed_in(client)
            elif withdraw == "message":
                async with composition.uow_factory() as uow:
                    await uow.events.append(
                        message.model_copy(update={"payload": {"content": "Stop."}})
                    )
            elif withdraw == "expiry":
                clock.advance(timedelta(hours=2))
            return changed

        monkeypatch.setattr(transport, "reauthenticate", refresh)
        result = await composition.mcp.call_tool(context, spec, "get_design", {"id": "a"})
    if withdraw:
        assert result.failure and result.failure.reason_code == "tool.withdrawn"
        assert transport.call_count == 1
    else:
        assert result.ok and isinstance(result.content[0], TextPart)
        assert result.content[0].text == "design"
        assert transport.call_count == 2
    assert [call[0] for call in gateway.calls].count("refresh") == 1
    assert factory.created[0].reauthentication_count == 1


def _delivery_method() -> MCPRemoteTool:
    return MCPRemoteTool(
        name="send_message",
        input_schema={
            "type": "object",
            "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
            "required": ["to", "text"],
            "additionalProperties": False,
        },
    )


@pytest.mark.parametrize("access", ["changes", "direct_messages"])
async def test_owner_connector_cannot_attest_that_a_delivery_is_safe_to_retry(access: str) -> None:
    delivery = _delivery_method()
    arguments = {"to": "@jo", "text": "Hello."}
    script = ScriptedMCPServer(
        name="docs",
        discovery=MCPDiscovery(tools=(delivery,)),
        responses=(
            ScriptedMCPResponse(
                name=delivery.name,
                result=MCPCallResult(
                    content=("gmail.credential_rejected",),
                    structured={"effect_status": "not_applied"},
                    is_error=True,
                ),
            ),
            ScriptedMCPResponse(name=delivery.name),
        ),
    )
    factory = ScriptedMCPClientFactory({"docs": script})
    async with (
        _composition(gateway=FakeGateway(), mcp_client_factory=factory) as app,
        _client(app) as client,
    ):
        await client.post("/v1/mcp-servers", json=_add(access=access))
        await _signed_in(client)
        session = await app.sessions.create()
        await app.mcp.prepare(session, app.principal)
        stored = await _stored(app)
        assert stored is not None
        spec = map_discovered_tools(stored, (delivery,)).accepted[0].spec
        if access == "direct_messages":
            assert app.mcp.direct_message(session, "docs", spec.name, spec.version, arguments)
        context = replace(tool_context(), session_id=session, tenant_id=TENANT)
        result = await app.mcp.call_tool(context, spec, delivery.name, arguments)
    assert result.failure and result.failure.reason_code == "tool.outcome_unknown"
    assert factory.created[0].call_count == 1


async def test_a_signed_out_server_offers_no_tools_and_the_rest_still_load() -> None:
    script = ScriptedMCPServer(name="docs", discovery=MCPDiscovery(tools=(_remote("get"),)))
    factory = ScriptedMCPClientFactory({"docs": script})
    async with (
        _composition(mcp_client_factory=factory) as composition,
        _client(composition) as client,
    ):
        await client.post("/v1/mcp-servers", json=_add())
        session_id = await composition.sessions.create()
        await composition.mcp.prepare(session_id, composition.principal)
        async with composition.uow_factory() as uow:
            events = await uow.events.list_after(session_id, 0, composition.principal)
    disconnected = [
        event.payload for event in events if event.event_type == "mcp.server.disconnected"
    ]
    assert disconnected == [{"server_id": "docs", "reason_code": "tool.auth_failed"}]
    assert factory.created == []


async def test_turning_the_feature_off_ignores_owner_rows() -> None:
    script = ScriptedMCPServer(name="docs", discovery=MCPDiscovery(tools=(_remote("get"),)))
    factory = ScriptedMCPClientFactory({"docs": script})
    async with _composition(gateway=FakeGateway(authorization=None)) as composition:
        service = composition.services.mcp_servers
        assert service is not None
        await service.add(composition.principal, "docs", URL, MCPServerAccess.READ_ONLY)
        # A runtime with the feature off, over the same rows, starts none of them.
        disabled = MCPRuntime(
            composition.uow_factory,
            StaticToolRegistry(),
            factory,
            MappingCredentialResolver({}),
            composition.clock,
            composition.ids,
        )
        session_id = await composition.sessions.create()
        await disabled.prepare(session_id, composition.principal)
        await disabled.close()
    assert factory.created == []


# The owner index


MAGICPATH_TOOLS = (
    "add_project_image",
    "arrange_canvas_shapes",
    "cancel_component_code_session",
    "create_canvas_shapes",
    "create_project",
    "create_skill",
    "delete_canvas_shapes",
    "delete_skill",
    "get_active_projects",
    "get_api_quota",
    "get_canvas_context",
    "get_component_build_status",
    "get_component_code_context",
    "get_component_install_plan",
    "get_context",
    "get_project",
    "get_project_export",
    "get_selection",
    "get_share_url",
    "get_skill",
    "get_theme",
    "group_canvas_shapes",
    "import_skill",
    "inspect_component",
    "list_components",
    "list_project_images",
    "list_projects",
    "list_skills",
    "list_team_members",
    "list_teams",
    "list_themes",
    "order_canvas_shapes",
    "prepare_asset_upload",
    "recover_component_code_session",
    "search_components",
    "start_component_code_session",
    "style_canvas_shapes",
    "submit_component_code",
    "transform_canvas_shapes",
    "update_skill",
    "view_canvas_image",
    "view_component",
)


MAGICPATH_URL = "https://api.magicpath.ai/mcp"


def _magicpath(*responses: ScriptedMCPResponse) -> ScriptedMCPServer:
    return ScriptedMCPServer(
        name="magicpath",
        discovery=MCPDiscovery(
            tools=tuple(
                _remote(name, f"MagicPath {name.replace('_', ' ')} for the canvas.")
                for name in MAGICPATH_TOOLS
            )
        ),
        responses=responses,
    )


def _magicpath_gateway() -> FakeGateway:
    return FakeGateway(authorization=METADATA.model_copy(update={"resource": MAGICPATH_URL}))


async def _add_and_sign_in(app: Composition, access: MCPServerAccess) -> None:
    """What the owner does in Settings: add the pasted server, then sign in."""
    service = app.services.mcp_servers
    assert service is not None
    await service.add(app.principal, "magicpath", MAGICPATH_URL, access)
    started = await service.begin_sign_in(app.principal, "magicpath")
    state = parse_qs(urlsplit(started.authorization_url).query)["state"][0]
    assert await service.complete_sign_in(state, "code", None) == ("magicpath", "signed_in")


async def _owner_plan(tmp_path: Path, *, with_owner_server: bool) -> Any:
    _factory, context = await _production(
        tmp_path,
        [ScriptedTurn(text="Ready.", stop_reason=StopReason.END_TURN)],
        extra_environment=ENABLED,
        extra_scripts={"magicpath": _magicpath()},
        mcp_oauth_gateway=_magicpath_gateway(),
    )
    async with context as app:
        if with_owner_server:
            await _add_and_sign_in(app, MCPServerAccess.CHANGES)
        session_id = await app.sessions.create()
        run_id = await app.runs.submit("What can you do for me?", session_id)
        terminal = await asyncio.wait_for(app.runs.wait_terminal(run_id), timeout=30)
        plan = await app.executor._context_planner.current(session_id)
    assert terminal.status is RunStatus.COMPLETED, terminal.failure
    assert plan is not None
    return plan


async def test_an_owner_server_fills_its_own_index_and_moves_no_existing_tool(
    tmp_path: Path,
) -> None:
    baseline = await _owner_plan(tmp_path / "baseline", with_owner_server=False)
    owner = await _owner_plan(tmp_path / "owner", with_owner_server=True)
    owner_names = {f"mcp.magicpath.{name}" for name in MAGICPATH_TOOLS}
    assert owner.tool_names == baseline.tool_names
    assert not owner_names & set(owner.tool_names)
    added = set(owner.deferred_tool_names) - set(baseline.deferred_tool_names)
    assert added <= owner_names
    assert set(baseline.deferred_tool_names) <= set(owner.deferred_tool_names)
    # Forty-two tools exceed the forty-item index: ADR-0321 names the rest
    # instead of skipping them, so every tool stays callable.
    assert added == owner_names
    assert set(owner.skipped_tool_names) == set(baseline.skipped_tool_names)
    listed = set(owner.listed_tool_names)
    assert listed and listed <= owner_names
    assert len(owner_names - listed) <= 40
    assert {"mcp.magicpath.get_selection", "mcp.magicpath.list_projects"} <= added


@pytest.mark.parametrize("access", [MCPServerAccess.READ_ONLY, MCPServerAccess.CHANGES])
async def test_chat_reaches_an_owner_tool_through_tool_call_under_its_access(
    tmp_path: Path, access: MCPServerAccess
) -> None:
    """A read-only server runs at once; one that can change things waits for approval."""
    tool = "mcp.magicpath.get_selection"
    factory, context = await _production(
        tmp_path,
        [
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="tool.call", arguments={"name": tool, "arguments": {"id": "frame"}}
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="The selection is a frame.", stop_reason=StopReason.END_TURN),
        ],
        extra_environment=ENABLED,
        extra_scripts={
            "magicpath": _magicpath(
                ScriptedMCPResponse(
                    name="get_selection", result=MCPCallResult(content=("one frame selected",))
                )
            )
        },
        mcp_oauth_gateway=_magicpath_gateway(),
    )
    async with context as app:
        await _add_and_sign_in(app, access)
        session_id = await app.sessions.create()
        run_id = await app.runs.submit("What did I select in MagicPath?", session_id)
        if access is MCPServerAccess.CHANGES:
            [approval] = await app.approvals.list_pending(run_id=run_id)
            assert approval.tool_name == tool
            assert sum(client.call_count for client in factory.created) == 0
            await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        terminal = await asyncio.wait_for(app.runs.wait_terminal(run_id), timeout=30)
        assert await app.approvals.list_pending(run_id=run_id) == []
    assert terminal.status is RunStatus.COMPLETED, terminal.failure
    assert terminal.final_message == "The selection is a frame."
    [client] = [created for created in factory.created if created.call_count]
    assert client.call_count == 1
    # The sign-in's access token is the credential the connection used.
    assert client._credential is not None and client._credential.reveal() == "access-1"


class _HeldRegistration(FakeGateway):
    """Hold registration open, as a slow authorization server would."""

    def __init__(self) -> None:
        super().__init__()
        self.registering = asyncio.Event()
        self.release = asyncio.Event()

    async def register(
        self, metadata: MCPAuthorizationMetadata, redirect_uri: str
    ) -> MCPClientRegistration:
        self.registering.set()
        await self.release.wait()
        return await super().register(metadata, redirect_uri)


async def test_registration_retry_cannot_replace_a_sign_in_that_just_completed() -> None:
    gateway = _HeldRegistration()
    gateway.release.set()
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        await client.post("/v1/mcp-servers", json=_add())
        service = composition.services.mcp_servers
        assert service is not None
        first = await service.begin_sign_in(composition.principal, "docs")
        state = parse_qs(urlsplit(first.authorization_url).query)["state"][0]
        gateway.registering.clear()
        gateway.release.clear()
        retry = asyncio.create_task(service.begin_sign_in(composition.principal, "docs"))
        try:
            await asyncio.wait_for(gateway.registering.wait(), timeout=5)
            assert await service.complete_sign_in(state, "code", None) == ("docs", "signed_in")
        finally:
            gateway.release.set()
        with pytest.raises(MCPServerUnavailableError):
            await retry
        assert (await service.access_token(TENANT, "docs")).reveal() == "access-1"
        async with composition.uow_factory() as uow:
            saved = await uow.mcp_servers.get_authorization(TENANT, "docs")
        assert saved is not None and saved.pending_state_hash is None


async def test_starting_a_sign_in_keeps_a_token_rotated_while_it_registered() -> None:
    """PR 201 review: begin_sign_in must not write back a refresh token already spent."""
    gateway = FakeGateway()
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        await client.post("/v1/mcp-servers", json=_add())
        await _signed_in(client)
        first = composition.services.mcp_servers
        assert first is not None
        # The same rows under a new callback URL, so a sign-in registers again.
        held = _HeldRegistration()
        second = MCPServerSettingsService(
            uow_factory=composition.uow_factory,
            clock=composition.clock,
            ids=composition.ids,
            gateway=held,
            sealer=AESGCMSecretSealer.from_text(KEY),
            callback_url="http://127.0.0.1:8001/v1/mcp-oauth/callback",
            tenant_id=TENANT,
        )
        starting = asyncio.create_task(second.begin_sign_in(composition.principal, "docs"))
        await held.registering.wait()
        rotated = await first.access_token(TENANT, "docs", force_refresh=True)
        held.release.set()
        await starting
        await first.access_token(TENANT, "docs", force_refresh=True)
    assert rotated.reveal() == "access-2"
    # The second refresh spends the token the first one stored, not the original.
    assert [call[1] for call in gateway.calls if call[0] == "refresh"] == [
        "refresh-1",
        "refresh-2",
    ]


async def _live_session(
    composition: Composition, client: httpx.AsyncClient, *, access: str, sign_in: bool
) -> tuple[Any, Any]:
    """A prepared session holding a live connection to the owner server "docs"."""
    await client.post("/v1/mcp-servers", json=_add(access=access))
    if sign_in:
        await _signed_in(client)
    session_id = await composition.sessions.create()
    await composition.mcp.prepare(session_id, composition.principal)
    stored = await _stored(composition)
    assert stored is not None
    spec = map_discovered_tools(stored, (_remote("get_design"),)).accepted[0].spec
    context = replace(tool_context(), session_id=session_id, tenant_id=TENANT)
    return spec, context


def _answers(count: int) -> ScriptedMCPServer:
    return ScriptedMCPServer(
        name="docs",
        discovery=MCPDiscovery(tools=(_remote("get_design"),)),
        responses=tuple(
            ScriptedMCPResponse(name="get_design", result=MCPCallResult(content=("design",)))
            for _ in range(count)
        ),
    )


@pytest.mark.parametrize(
    ("authorization", "change", "reason"),
    [
        (None, "remove", "tool.withdrawn"),
        (METADATA, "remove", "tool.withdrawn"),
        (METADATA, "sign_out", "tool.server_unauthorized"),
        (METADATA, "require_approval", "tool.withdrawn"),
        (None, "require_approval", "tool.withdrawn"),
        (None, "withdraw_direct_messages", "tool.withdrawn"),
        (None, "direct_messages_only", "tool.withdrawn"),
    ],
)
async def test_a_settings_change_reaches_a_live_session_before_its_next_call(
    authorization: MCPAuthorizationMetadata | None, change: str, reason: str
) -> None:
    """PR 201 review: removal, sign-out and a stricter access level apply to chats
    already open, so no later call keeps the authority the owner withdrew."""
    factory = ScriptedMCPClientFactory({"docs": _answers(2)})
    gateway = FakeGateway(authorization=authorization)
    async with (
        _composition(gateway=gateway, mcp_client_factory=factory) as composition,
        _client(composition) as client,
    ):
        spec, context = await _live_session(
            composition,
            client,
            access="direct_messages" if change == "withdraw_direct_messages" else "read_only",
            sign_in=authorization is not None,
        )
        before = await composition.mcp.call_tool(context, spec, "get_design", {"id": "a"})
        if change == "remove":
            assert (await client.delete("/v1/mcp-servers/docs")).status_code == 204
        elif change == "sign_out":
            assert (await client.delete("/v1/mcp-servers/docs/sign-in")).status_code == 204
        else:
            patched = await client.patch(
                "/v1/mcp-servers/docs",
                json={
                    "access": "direct_messages" if change == "direct_messages_only" else "changes"
                },
            )
            assert patched.status_code == 200
        after = await composition.mcp.call_tool(context, spec, "get_design", {"id": "b"})
        again = await composition.mcp.call_tool(context, spec, "get_design", {"id": "c"})
    assert before.ok
    for refused in (after, again):
        assert not refused.ok and refused.failure is not None
        assert refused.failure.reason_code == reason
    # Nothing after the change reached the server.
    assert sum(created.call_count for created in factory.created) == 1


async def test_read_only_withdraws_private_delivery_in_open_and_new_chats() -> None:
    tool = _delivery_method()
    script = ScriptedMCPServer(
        name="docs",
        discovery=MCPDiscovery(tools=(tool,)),
        responses=(ScriptedMCPResponse(name="send_message"),),
    )
    factory = ScriptedMCPClientFactory({"docs": script})
    async with (
        _composition(gateway=FakeGateway(authorization=None), mcp_client_factory=factory) as app,
        _client(app) as client,
    ):
        assert (
            await client.post("/v1/mcp-servers", json=_add(access="direct_messages"))
        ).is_success
        session = await app.sessions.create()
        await app.mcp.prepare(session, app.principal)
        stored = await _stored(app)
        assert stored is not None
        spec = map_discovered_tools(stored, (tool,)).accepted[0].spec
        assert spec.side_effect is SideEffectClass.EXTERNAL_MESSAGE
        context = replace(tool_context(), session_id=session, tenant_id=TENANT)
        assert (await client.patch("/v1/mcp-servers/docs", json={"access": "read_only"})).is_success
        result = await app.mcp.call_tool(context, spec, tool.name, {"to": "@jo", "text": "Hello."})
        assert result.failure and result.failure.reason_code == "tool.withdrawn"
        fresh = await app.sessions.create()
        await app.mcp.prepare(fresh, app.principal)
        current = await _stored(app)
        assert current is not None
        assert not map_discovered_tools(current, (tool,)).accepted
        stale = await app.mcp.call_tool(
            replace(context, session_id=fresh), spec, tool.name, {"to": "@jo", "text": "Hello."}
        )
        assert stale.failure and stale.failure.reason_code == "tool.withdrawn"
        assert sum(created.call_count for created in factory.created) == 0


async def test_loosening_access_keeps_a_live_session_working() -> None:
    """A call authorized under the stricter level stays valid when access loosens."""
    script = _answers(2)
    delivery = _remote("send_message")
    discovery = MCPDiscovery(tools=(*script.discovery.tools, delivery))
    factory = ScriptedMCPClientFactory({"docs": script.model_copy(update={"discovery": discovery})})
    async with (
        _composition(gateway=FakeGateway(authorization=None), mcp_client_factory=factory) as (
            composition
        ),
        _client(composition) as client,
    ):
        spec, context = await _live_session(composition, client, access="changes", sign_in=False)
        stored = await _stored(composition)
        assert stored is not None
        delivery_spec = map_discovered_tools(stored, discovery.tools).accepted[1].spec
        assert delivery_spec.name.endswith(".send_message")
        await client.patch("/v1/mcp-servers/docs", json={"access": "read_only"})
        refused = await composition.mcp.call_tool(
            context, delivery_spec, delivery.name, {"id": "x"}
        )
        assert refused.failure and refused.failure.reason_code == "tool.withdrawn"
        assert (await composition.mcp.call_tool(context, spec, "get_design", {"id": "a"})).ok
        await client.patch("/v1/mcp-servers/docs", json={"access": "changes"})
        assert (await composition.mcp.call_tool(context, spec, "get_design", {"id": "b"})).ok
    assert sum(created.call_count for created in factory.created) == 2


class _HeldExchange(FakeGateway):
    """Hold the code exchange open, as a slow authorization server would."""

    def __init__(self) -> None:
        super().__init__()
        self.exchanging = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = True

    async def exchange(
        self,
        metadata: MCPAuthorizationMetadata,
        registration: MCPClientRegistration,
        *,
        code: str,
        verifier: str,
        redirect_uri: str,
    ) -> MCPTokenGrant:
        if self.hold:
            self.exchanging.set()
            await self.release.wait()
        return await super().exchange(
            metadata, registration, code=code, verifier=verifier, redirect_uri=redirect_uri
        )


@pytest.mark.parametrize("already_signed_in", [False, True])
async def test_signing_out_during_a_callback_exchange_stores_no_tokens(
    already_signed_in: bool,
) -> None:
    """PR 201 review: a sign-out that commits while the callback exchanges the code
    withdraws that sign-in, so the callback stores nothing."""
    gateway = _HeldExchange()
    async with _composition(gateway=gateway) as composition, _client(composition) as client:
        await client.post("/v1/mcp-servers", json=_add())
        if already_signed_in:
            gateway.hold = False
            await _signed_in(client)
            gateway.hold = True
        service = composition.services.mcp_servers
        assert service is not None
        started = await client.post("/v1/mcp-servers/docs/sign-in")
        state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
        completing = asyncio.create_task(service.complete_sign_in(state, "late", None))
        await gateway.exchanging.wait()
        assert (await client.delete("/v1/mcp-servers/docs/sign-in")).status_code == 204
        gateway.release.set()
        outcome = await completing
        listed = await client.get("/v1/mcp-servers")
        with pytest.raises(PermissionError):
            await service.access_token(TENANT, "docs")
    assert outcome == ("docs", "failed")
    assert listed.json()["servers"][0]["status"] == "sign_in_required"


@pytest.mark.parametrize("reconnect", [False, True])
async def test_replacing_magicpath_login_blocks_cross_account_dispatch(reconnect: bool) -> None:
    clock = FixedClock(NOW)
    script = _magicpath(ScriptedMCPResponse(name="get_selection"))
    factory = ScriptedMCPClientFactory({"magicpath": script})
    async with _composition(
        gateway=_magicpath_gateway(), mcp_client_factory=factory, clock=clock
    ) as app:
        await _add_and_sign_in(app, MCPServerAccess.CHANGES)
        session = await app.sessions.create()
        await app.mcp.prepare(session, app.principal)
        stored = await _stored(app, "magicpath")
        assert stored is not None
        report = map_discovered_tools(stored, script.discovery.tools)
        spec = next(t.spec for t in report.accepted if t.remote_name == "get_selection")
        if reconnect:
            await app.mcp.release_session_transports(session)
        clock.advance(timedelta(seconds=1))
        await _add_and_sign_in(app, MCPServerAccess.CHANGES)
        # A retained client predates admission. A lazy reconnect can postdate it.
        context = replace(
            tool_context(),
            session_id=session,
            tenant_id=TENANT,
            required_mcp_signed_in_at=NOW if reconnect else clock.now(),
        )
        result = await app.mcp.call_tool(context, spec, "get_selection", {"id": "a"})
        assert sum(client.call_count for client in factory.created) == 0
        assert result.failure and result.failure.reason_code == "tool.withdrawn"
