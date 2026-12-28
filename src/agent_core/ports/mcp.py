"""Adapter-neutral MCP client and configuration repository ports."""

from __future__ import annotations

from collections.abc import Coroutine
from datetime import datetime
from types import TracebackType
from typing import Any, Protocol, Self

from agent_core.domain.credentials import SecretValue
from agent_core.domain.mcp import (
    MCPAuthorizationMetadata,
    MCPBridgeRenewal,
    MCPBridgeSignInStart,
    MCPBridgeStatus,
    MCPCallResult,
    MCPClientRegistration,
    MCPDiscovery,
    MCPProbeResult,
    MCPServerAuthorization,
    MCPServerConfig,
    MCPTokenGrant,
    MCPToolCatalogRecord,
)


class MCPClient(Protocol):
    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None: ...

    async def force_close(self) -> None:
        """Stop owned transports after graceful cleanup expires; repeated calls are harmless."""
        ...

    async def discover(self) -> MCPDiscovery: ...

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Coroutine[Any, Any, MCPCallResult]:
        """Synchronously accept the call for this connection. Start I/O only when awaited."""
        ...

    async def read_resource(self, uri: str | None) -> MCPCallResult: ...

    async def reauthenticate(
        self,
        credential: SecretValue | None,
        environment: dict[str, str],
    ) -> bool:
        """Reconnect and return whether credential bytes changed."""
        ...


class MCPClientFactory(Protocol):
    def __call__(
        self,
        config: MCPServerConfig,
        credential: SecretValue | None,
        environment: dict[str, str],
    ) -> MCPClient: ...


class MCPServerRepository(Protocol):
    async def put(self, config: MCPServerConfig) -> None: ...

    async def list_enabled(self, tenant_id: str) -> list[MCPServerConfig]: ...

    async def get(self, tenant_id: str, server_id: str) -> MCPServerConfig | None: ...

    async def delete(self, tenant_id: str, server_id: str) -> bool:
        """Remove a server with its catalog history and sign-in (ADR-0255)."""
        ...

    async def get_authorization(
        self, tenant_id: str, server_id: str, *, for_update: bool = False
    ) -> MCPServerAuthorization | None:
        """Read one server's sealed sign-in; ``for_update`` serializes token refresh."""
        ...

    async def find_authorization_by_state(
        self, tenant_id: str, state_hash: str
    ) -> MCPServerAuthorization | None:
        """Lock the sign-in a callback's state names, if any (ADR-0255)."""
        ...

    async def put_authorization(self, authorization: MCPServerAuthorization) -> None: ...

    async def record_catalog(
        self,
        tenant_id: str,
        server_id: str,
        catalog_hash: str,
        records: tuple[MCPToolCatalogRecord, ...],
    ) -> None: ...


class SecretSealer(Protocol):
    """Seal secrets at rest, bound to the row and field they belong to (ADR-0255)."""

    def seal(self, plaintext: str, context: str) -> str: ...

    def open(self, sealed: str, context: str) -> SecretValue: ...


class MCPOAuthGateway(Protocol):
    """Outbound sign-in traffic for owner-added servers; failures carry no upstream text."""

    async def probe(self, url: str) -> MCPProbeResult: ...

    async def register(
        self, metadata: MCPAuthorizationMetadata, redirect_uri: str
    ) -> MCPClientRegistration: ...

    async def exchange(
        self,
        metadata: MCPAuthorizationMetadata,
        registration: MCPClientRegistration,
        *,
        code: str,
        verifier: str,
        redirect_uri: str,
    ) -> MCPTokenGrant: ...

    async def refresh(
        self,
        metadata: MCPAuthorizationMetadata,
        registration: MCPClientRegistration,
        *,
        refresh_token: str,
    ) -> MCPTokenGrant: ...


class MCPBridgeSignIn(Protocol):
    """A first-party bridge that renews its own grant (ADR-0384).

    The platform holds the single-use state and the PKCE verifier and receives
    the authorization code; the bridge exchanges it and keeps every token.
    Failures are `MCPGrantRejectedError` or `MCPServerUnavailableError`.
    """

    async def start(
        self, *, redirect_uri: str, client_id: str | None, state: str, challenge: str
    ) -> MCPBridgeSignInStart: ...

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
        """Renew under the caller's name for this attempt; only its receipt comes back.

        The renewal is dated after ``not_before``, the sign-in the caller last
        recorded, so that record only moves forward whatever the host clock says.
        """
        ...

    async def status(self) -> MCPBridgeStatus:
        """The renewal behind the grant in place, for a caller that missed an answer."""
        ...


class MCPSignInRefusals(Protocol):
    """Where the runtime reports a first-party bridge whose grant was refused (ADR-0384)."""

    async def sign_in_refused(
        self,
        tenant_id: str,
        server_id: str,
        *,
        called_at: datetime,
        grant_signed_in_at: datetime | None = None,
    ) -> None:
        """Record an ended sign-in; `called_at` is when the refused call began.

        `grant_signed_in_at` is the sign-in of the refused grant, when the bridge
        names it: the refusal is held against that sign-in alone.
        """
        ...

    def renews_in_settings(self, server_id: str) -> bool:
        """Whether the owner can renew this server's ended sign-in from Settings."""
        ...


class MCPAccessTokens(Protocol):
    """The runtime's source of a current access token for a signed-in server."""

    async def access_token(
        self, tenant_id: str, server_id: str, *, force_refresh: bool = False
    ) -> SecretValue:
        """Return a token, refreshing near expiry; PermissionError when signed out."""
        ...

    async def access_token_with_sign_in(
        self,
        tenant_id: str,
        server_id: str,
        *,
        force_refresh: bool = False,
        expected_sign_in: datetime | None = None,
    ) -> tuple[SecretValue, datetime | None]:
        """Read the token and its sign-in together. Never refresh a replacement grant."""
        ...
