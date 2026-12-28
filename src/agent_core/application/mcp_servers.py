"""Owner-added MCP servers from Settings, and their sign-in (ADR-0255).

Settings, never the model, adds, reclassifies, removes and signs in to a
server. Every secret is sealed before it reaches a repository, and no
upstream text reaches a response, an event or a log.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import urlencode, urlsplit

from agent_core.application.authorization import require_scope
from agent_core.domain.agents import Principal
from agent_core.domain.credentials import SecretValue
from agent_core.domain.errors import (
    ConflictError,
    MCPGrantRejectedError,
    MCPServerSettingsError,
    MCPServerUnavailableError,
    NotFoundError,
)
from agent_core.domain.events import ProcessEvent
from agent_core.domain.mcp import (
    MAXIMUM_OWNER_MCP_SERVERS,
    OWNER_ACCESS_CLASSIFICATIONS,
    OWNER_MCP_SERVER_ID,
    RESERVED_MCP_SERVER_PREFIXES,
    MCPAuthScheme,
    MCPClientRegistration,
    MCPServerAccess,
    MCPServerAuthorization,
    MCPServerConfig,
    MCPServerList,
    MCPServerStatus,
    MCPServerView,
    MCPSignInStart,
    MCPTokenGrant,
    MCPTransport,
    server_access,
    validate_owner_server_url,
)
from agent_core.domain.notifications import (
    NOTIFICATION_TITLES,
    NewNotification,
    NotificationKind,
    NotificationPayload,
    NotificationSeverity,
)
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.mcp import MCPBridgeSignIn, MCPOAuthGateway, SecretSealer
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory

logger = logging.getLogger(__name__)

SIGN_IN_WINDOW = timedelta(minutes=10)
# How far ahead the owner is told that a sign-in will end (ADR-0384).
SIGN_IN_WARNING = timedelta(days=3)
type SignInPhase = Literal["ending", "ended"]
# The event recording that the service refused a bridge's grant (ADR-0384).
SIGN_IN_REFUSED = "settings.mcp_servers.sign_in_refused"
# The sealing context of a bridge's PKCE verifier (ADR-0384).
BRIDGE_VERIFIER = "bridge_verifier"
# A bridge's completion is stopped well inside this, so an attempt still
# unacknowledged after it will never be acknowledged by its own callback.
RENEWAL_RECONCILE_AFTER = timedelta(minutes=5)
# A token this close to expiry is refreshed before it is used (ADR-0255).
REFRESH_SKEW = timedelta(seconds=60)
CALLBACK_SCHEME: Literal["veetbot"] = "veetbot"
# `superseded`: a bridge's attempt installed a grant that a later renewal had
# already replaced by the time its answer arrived (ADR-0384).
type SignInOutcome = Literal["signed_in", "failed", "expired", "superseded"]


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("ascii")).hexdigest()


def _renewal_key(tenant_id: str, server_id: str, attempt: str) -> str:
    """Name the record of who authorized one bridge renewal attempt (ADR-0384)."""
    return f"settings.mcp_servers.renewal_started:{tenant_id}:{server_id}:{attempt}"


def _refusal_key(tenant_id: str, server_id: str, signed_in_at: datetime | None) -> str:
    """Name the record that the service refused one sign-in of a bridge (ADR-0384).

    A sign-in is known by when it was recorded, so a renewal recorded later
    starts with no refusal against it. A grant the platform never recorded, the
    ceremony's, has one name until its first renewal from Settings.
    """
    sign_in = "unrecorded" if signed_in_at is None else signed_in_at.isoformat()
    return f"{SIGN_IN_REFUSED}:{tenant_id}:{server_id}:{sign_in}"


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class MCPServerSettingsService:
    """The Settings routes' service, and the runtime's source of access tokens."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        ids: IdFactory,
        gateway: MCPOAuthGateway,
        sealer: SecretSealer,
        callback_url: str,
        tenant_id: str,
        bridges: Mapping[str, MCPBridgeSignIn] | None = None,
        owner_principal_id: str | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        self._gateway = gateway
        self._sealer = sealer
        self._callback_url = callback_url
        # The callback carries no principal; the runtime's tenant scopes its lookup.
        self._tenant_id = tenant_id
        # First-party bridges that renew their own grant (ADR-0384), by server id.
        self._bridges = dict(bridges or {})
        # Who is alerted about a bridge's sign-in when its row names no one.
        self._owner_principal_id = owner_principal_id

    # Reading

    async def list(self, principal: Principal) -> MCPServerList:
        require_scope(principal, "settings.read")
        async with self._uow_factory() as uow:
            configs = await uow.mcp_servers.list_enabled(principal.tenant_id)
            views = []
            for config in configs:
                authorization = await uow.mcp_servers.get_authorization(
                    config.tenant_id, config.server_id
                )
                refused = (
                    not config.owner_managed
                    and config.server_id in self._bridges
                    and await uow.process_events.get_by_derivation(
                        _refusal_key(
                            config.tenant_id,
                            config.server_id,
                            None if authorization is None else authorization.signed_in_at,
                        )
                    )
                    is not None
                )
                views.append(self._view(config, authorization, refused=refused))
        return MCPServerList(servers=views)

    def _view(
        self,
        config: MCPServerConfig,
        authorization: MCPServerAuthorization | None,
        *,
        refused: bool = False,
    ) -> MCPServerView:
        if not config.owner_managed:
            if config.server_id in self._bridges:
                # The bridge keeps its grant; this row knows when it was renewed,
                # and whether the service has refused it since.
                return MCPServerView(
                    server_id=config.server_id,
                    url=None,
                    managed_by="operator",
                    access=server_access(config),
                    authentication="sign_in",
                    status=(
                        MCPServerStatus.SIGN_IN_REQUIRED
                        if refused
                        or (
                            authorization is not None
                            and authorization.sign_in_expires_at is not None
                            and authorization.sign_in_expires_at <= self._clock.now()
                        )
                        else MCPServerStatus.READY
                    ),
                    sign_in_host=(
                        None
                        if authorization is None
                        else urlsplit(authorization.metadata.authorization_endpoint).hostname
                    ),
                    signed_in_at=None if authorization is None else authorization.signed_in_at,
                )
            return MCPServerView(
                server_id=config.server_id,
                url=None,
                managed_by="operator",
                access=server_access(config),
                authentication="operator",
                status=MCPServerStatus.READY,
            )
        if config.auth_scheme is MCPAuthScheme.NONE:
            return MCPServerView(
                server_id=config.server_id,
                url=config.endpoint,
                managed_by="owner",
                access=server_access(config),
                authentication="none",
                status=MCPServerStatus.READY,
            )
        signed_in = authorization is not None and authorization.signed_in
        return MCPServerView(
            server_id=config.server_id,
            url=config.endpoint,
            managed_by="owner",
            access=server_access(config),
            authentication="sign_in",
            status=MCPServerStatus.READY if signed_in else MCPServerStatus.SIGN_IN_REQUIRED,
            sign_in_host=(
                None
                if authorization is None
                else urlsplit(authorization.metadata.authorization_endpoint).hostname
            ),
            signed_in_at=None if authorization is None else authorization.signed_in_at,
        )

    # Adding, reclassifying and removing

    async def add(
        self, principal: Principal, server_id: str, url: str, access: MCPServerAccess
    ) -> tuple[MCPServerView, bool]:
        """Probe and store a server; an identical replay returns it unchanged."""
        require_scope(principal, "settings.write")
        if OWNER_MCP_SERVER_ID.fullmatch(server_id) is None:
            raise MCPServerSettingsError("MCP server name is invalid")
        try:
            validate_owner_server_url(url)
        except ValueError as exc:
            raise MCPServerSettingsError(str(exc)) from exc
        if server_id == "final_cut" or server_id.startswith(RESERVED_MCP_SERVER_PREFIXES):
            raise ConflictError("MCP server name is reserved", reason="mcp_server_reserved")
        async with self._uow_factory() as uow:
            existing = await uow.mcp_servers.get(principal.tenant_id, server_id)
            owned = await self._owned_count(uow, principal.tenant_id)
        if existing is not None:
            return await self._current_view(self._replayed(existing, url, access)), False
        if owned >= MAXIMUM_OWNER_MCP_SERVERS:
            raise ConflictError("MCP server limit reached", reason="mcp_server_limit")
        # The probe runs outside any transaction: it is network work.
        probe = await self._gateway.probe(url)
        side_effect, risk, idempotency = OWNER_ACCESS_CLASSIFICATIONS[access]
        config = MCPServerConfig(
            tenant_id=principal.tenant_id,
            server_id=server_id,
            transport=MCPTransport.HTTP,
            endpoint=url,
            owner_managed=True,
            auth_scheme=(
                MCPAuthScheme.NONE
                if probe.authorization is None
                else MCPAuthScheme.OAUTH2_AUTHORIZATION
            ),
            side_effect=side_effect,
            risk=risk,
            idempotency=idempotency,
        )
        now = self._clock.now()
        async with self._uow_factory() as uow:
            raced = await uow.mcp_servers.get(principal.tenant_id, server_id)
            if raced is not None:
                replayed = self._replayed(raced, url, access)
                return self._view(
                    replayed,
                    await uow.mcp_servers.get_authorization(principal.tenant_id, server_id),
                ), False
            if await self._owned_count(uow, principal.tenant_id) >= MAXIMUM_OWNER_MCP_SERVERS:
                raise ConflictError("MCP server limit reached", reason="mcp_server_limit")
            await uow.mcp_servers.put(config)
            authorization = None
            if probe.authorization is not None:
                authorization = MCPServerAuthorization(
                    tenant_id=principal.tenant_id,
                    server_id=server_id,
                    metadata=probe.authorization,
                    updated_at=now,
                )
                await uow.mcp_servers.put_authorization(authorization)
            await self._audit(uow, principal, "settings.mcp_servers.added", config)
        return self._view(config, authorization), True

    @staticmethod
    def _replayed(existing: MCPServerConfig, url: str, access: MCPServerAccess) -> MCPServerConfig:
        """An identical add returns the stored server; any other is a conflict."""
        if not existing.owner_managed:
            raise ConflictError(
                "MCP server is managed by the operator", reason="mcp_server_operator"
            )
        if existing.endpoint != url or server_access(existing) is not access:
            raise ConflictError("MCP server name is taken", reason="mcp_server_exists")
        return existing

    async def _current_view(self, config: MCPServerConfig) -> MCPServerView:
        async with self._uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(
                config.tenant_id, config.server_id
            )
        return self._view(config, authorization)

    @staticmethod
    async def _owned_count(uow: RepositoryUnitOfWork, tenant_id: str) -> int:
        configs = await uow.mcp_servers.list_enabled(tenant_id)
        return sum(1 for config in configs if config.owner_managed)

    async def _owner_server(
        self, uow: RepositoryUnitOfWork, principal: Principal, server_id: str
    ) -> MCPServerConfig:
        config = await uow.mcp_servers.get(principal.tenant_id, server_id)
        if config is None:
            raise NotFoundError("MCP server not found")
        if not config.owner_managed:
            raise ConflictError(
                "MCP server is managed by the operator", reason="mcp_server_operator"
            )
        return config

    async def update_access(
        self, principal: Principal, server_id: str, access: MCPServerAccess
    ) -> MCPServerView:
        require_scope(principal, "settings.write")
        async with self._uow_factory() as uow:
            config = await self._owner_server(uow, principal, server_id)
            if server_access(config) is not access:
                side_effect, risk, idempotency = OWNER_ACCESS_CLASSIFICATIONS[access]
                config = config.model_copy(
                    update={"side_effect": side_effect, "risk": risk, "idempotency": idempotency}
                )
                await uow.mcp_servers.put(config)
                await self._audit(uow, principal, "settings.mcp_servers.updated", config)
            authorization = await uow.mcp_servers.get_authorization(principal.tenant_id, server_id)
        return self._view(config, authorization)

    async def remove(self, principal: Principal, server_id: str) -> None:
        """Remove a server; a server already gone is removed, so a retry is safe."""
        require_scope(principal, "settings.write")
        async with self._uow_factory() as uow:
            config = await uow.mcp_servers.get(principal.tenant_id, server_id)
            if config is None:
                return
            if not config.owner_managed:
                raise ConflictError(
                    "MCP server is managed by the operator", reason="mcp_server_operator"
                )
            await uow.mcp_servers.delete(principal.tenant_id, server_id)
            await self._audit(uow, principal, "settings.mcp_servers.removed", config)

    # Signing in

    async def begin_sign_in(
        self, principal: Principal, server_id: str, *, data_use_confirmed: bool = False
    ) -> MCPSignInStart:
        require_scope(principal, "settings.write")
        async with self._uow_factory() as uow:
            config = await uow.mcp_servers.get(principal.tenant_id, server_id)
            bridge = (
                None if config is None or config.owner_managed else self._bridges.get(server_id)
            )
            if bridge is None:
                config = await self._owner_server(uow, principal, server_id)
            authorization = await uow.mcp_servers.get_authorization(principal.tenant_id, server_id)
        if bridge is not None:
            if not data_use_confirmed:
                # The browser decides which account the new grant is for, and every
                # authorized run then reads as that account. The ceremony asked
                # before any request; so does a renewal (ADR-0384).
                raise ConflictError(
                    "MCP sign-in needs the data-use confirmation",
                    reason="mcp_data_use_unconfirmed",
                )
            return await self._begin_bridge_sign_in(principal, server_id, authorization, bridge)
        assert config is not None
        if config.auth_scheme is not MCPAuthScheme.OAUTH2_AUTHORIZATION or authorization is None:
            raise ConflictError("MCP server needs no sign-in", reason="mcp_sign_in_not_needed")
        # An issuer can reject a retired client in the browser without ever
        # returning to our callback. A signed-out owner's next attempt can
        # recover even when the previous state has already expired.
        updates: dict[str, object] = {}
        retry = not authorization.signed_in and authorization.pending_state_hash is not None
        if (
            authorization.client_id is None
            or authorization.redirect_uri != self._callback_url
            or retry
        ):
            registration = await self._gateway.register(authorization.metadata, self._callback_url)
            updates = {
                "redirect_uri": self._callback_url,
                "client_id": registration.client_id,
                "client_secret_sealed": (
                    None
                    if registration.client_secret is None
                    else self._sealer.seal(
                        registration.client_secret, self._context(authorization, "client_secret")
                    )
                ),
                "client_auth_method": registration.auth_method,
                # An earlier exchange belongs to the previous registration.
                "exchanging_state_hash": None,
            }
        state = secrets.token_urlsafe(32)
        verifier, challenge = _pkce()
        now = self._clock.now()
        expires_at = now + SIGN_IN_WINDOW
        updates.update(
            {
                "pending_state_hash": _state_hash(state),
                "pending_verifier_sealed": self._sealer.seal(
                    verifier, self._context(authorization, "verifier")
                ),
                "pending_expires_at": expires_at,
                "pending_principal_id": principal.principal_id,
                "updated_at": now,
            }
        )
        async with self._uow_factory() as uow:
            # The server may have been removed while the client registered.
            await self._owner_server(uow, principal, server_id)
            current = await uow.mcp_servers.get_authorization(
                principal.tenant_id, server_id, for_update=True
            )
            if current is None:
                raise NotFoundError("MCP server not found")
            # Do not install a registration over another attempt, a completed
            # sign-in or a withdrawal that won the race while we were away.
            if not authorization.signed_in and current != authorization:
                raise MCPServerUnavailableError("MCP sign-in changed during registration")
            # Overlay only what this sign-in owns: a refresh may have rotated the
            # tokens while the client registered.
            pending = current.model_copy(update=updates)
            await uow.mcp_servers.put_authorization(pending)
        query = {
            "response_type": "code",
            "client_id": pending.client_id,
            "redirect_uri": self._callback_url,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": pending.metadata.resource,
        }
        if pending.metadata.scopes:
            query["scope"] = " ".join(pending.metadata.scopes)
        separator = "&" if urlsplit(pending.metadata.authorization_endpoint).query else "?"
        return MCPSignInStart(
            authorization_url=(
                f"{pending.metadata.authorization_endpoint}{separator}{urlencode(query)}"
            ),
            callback_scheme=CALLBACK_SCHEME,
            expires_at=expires_at,
        )

    async def _begin_bridge_sign_in(
        self,
        principal: Principal,
        server_id: str,
        authorization: MCPServerAuthorization | None,
        bridge: MCPBridgeSignIn,
    ) -> MCPSignInStart:
        """Start a renewal whose code the bridge, not the platform, will exchange (ADR-0384)."""
        state = secrets.token_urlsafe(32)
        verifier, challenge = _pkce()
        kept = authorization is not None and authorization.redirect_uri == self._callback_url
        try:
            # Network work, outside any transaction: the bridge may register a client.
            started = await bridge.start(
                redirect_uri=self._callback_url,
                client_id=authorization.client_id if authorization is not None and kept else None,
                state=state,
                challenge=challenge,
            )
        except MCPGrantRejectedError:
            raise MCPServerUnavailableError("MCP sign-in could not be started") from None
        now = self._clock.now()
        expires_at = now + SIGN_IN_WINDOW
        async with self._uow_factory() as uow:
            if await uow.mcp_servers.get(principal.tenant_id, server_id) is None:
                raise NotFoundError("MCP server not found")
            current = await uow.mcp_servers.get_authorization(
                principal.tenant_id, server_id, for_update=True
            )
            if current is None:
                current = MCPServerAuthorization(
                    tenant_id=principal.tenant_id,
                    server_id=server_id,
                    metadata=started.metadata,
                    updated_at=now,
                )
            await uow.mcp_servers.put_authorization(
                current.model_copy(
                    update={
                        "metadata": started.metadata,
                        "redirect_uri": self._callback_url,
                        "client_id": started.client_id,
                        "client_secret_sealed": None,
                        "client_auth_method": "none",
                        "pending_state_hash": _state_hash(state),
                        # Sealed under its own context: the ordinary callback path,
                        # in this release or an earlier one, cannot open it and so
                        # cannot exchange a bridge's code itself.
                        "pending_verifier_sealed": self._sealer.seal(
                            verifier, self._context(current, BRIDGE_VERIFIER)
                        ),
                        "pending_expires_at": expires_at,
                        "pending_principal_id": principal.principal_id,
                        "updated_at": now,
                    }
                )
            )
        return MCPSignInStart(
            authorization_url=started.authorization_url,
            callback_scheme=CALLBACK_SCHEME,
            expires_at=expires_at,
        )

    async def complete_sign_in(
        self, state: str | None, code: str | None, error: str | None
    ) -> tuple[str | None, SignInOutcome]:
        """Consume a callback's state once; failures carry no upstream text."""
        if state is None or not 1 <= len(state) <= 512 or not state.isascii():
            return None, "expired"
        attempt = _state_hash(state)
        now = self._clock.now()
        refused: SignInOutcome | None = None
        async with self._uow_factory() as uow:
            pending = await uow.mcp_servers.find_authorization_by_state(self._tenant_id, attempt)
            if pending is None:
                return None, "expired"
            config = await uow.mcp_servers.get(pending.tenant_id, pending.server_id)
            # An operator row's sign-in belongs to its bridge: the platform never
            # exchanges that code itself, whichever process serves the callback.
            bridge_owned = config is not None and not config.owner_managed
            bridge = self._bridges.get(pending.server_id) if bridge_owned else None
            if (
                pending.pending_expires_at is None
                or pending.pending_expires_at <= now
                or pending.pending_verifier_sealed is None
                or pending.client_id is None
                or pending.redirect_uri is None
            ):
                refused = "expired"
            elif (
                error is not None
                or code is None
                or not 1 <= len(code) <= 4096
                # Only its bridge may complete an operator row's sign-in.
                or (bridge_owned and bridge is None)
                # One renewal is exchanged at a time: while another attempt's
                # exchange is in flight this one is refused before the bridge is
                # asked for anything, so two grants are never installed over
                # each other and the row's one exchange mark is never contested.
                or (bridge_owned and await self._exchange_in_flight(uow, pending, attempt, now))
            ):
                refused = "failed"
            # Single use: the state is spent before anything else can fail, and
            # an exchange that goes ahead is recorded so a sign-out can withdraw it.
            await uow.mcp_servers.put_authorization(
                pending.model_copy(
                    update={
                        "pending_state_hash": None,
                        "pending_verifier_sealed": None,
                        "pending_expires_at": None,
                        # A bridge's row keeps the owner who last began a renewal, and
                        # any earlier attempt still unacknowledged, even when this
                        # attempt is refused: the sweep may yet record that earlier
                        # renewal from the bridge's receipt and must know whom to alert.
                        "pending_principal_id": (
                            pending.pending_principal_id if bridge_owned else None
                        ),
                        "exchanging_state_hash": (
                            attempt
                            if refused is None
                            else pending.exchanging_state_hash
                            if bridge_owned
                            else None
                        ),
                        "updated_at": now,
                    }
                )
            )
            if bridge is not None and refused is None:
                # Who authorized this attempt, kept apart from the row: a later
                # begin replaces the row's pending owner, and the sweep may still
                # have to record this attempt from the bridge's receipt.
                await uow.process_events.append(
                    ProcessEvent(
                        id=self._ids.new_id(),
                        event_type="settings.mcp_servers.renewal_started",
                        actor_type="principal",
                        actor_id=pending.pending_principal_id,
                        payload={"tenant_id": pending.tenant_id, "server_id": pending.server_id},
                        derivation_key=_renewal_key(pending.tenant_id, pending.server_id, attempt),
                        created_at=now,
                    )
                )
        server_id = pending.server_id
        if refused is not None:
            return server_id, refused
        assert pending.pending_verifier_sealed is not None and pending.redirect_uri is not None
        assert code is not None
        if bridge is not None:
            assert pending.client_id is not None
            verifier = self._sealer.open(
                pending.pending_verifier_sealed, self._context(pending, BRIDGE_VERIFIER)
            )
            try:
                # The bridge exchanges the code and keeps the grant (ADR-0384).
                renewal = await bridge.complete(
                    redirect_uri=pending.redirect_uri,
                    client_id=pending.client_id,
                    code=code,
                    verifier=verifier.reveal(),
                    attempt=attempt,
                    # The sign-in on the row when this attempt's state was spent:
                    # the bridge dates the renewal after it.
                    not_before=pending.signed_in_at,
                )
            except (MCPGrantRejectedError, MCPServerUnavailableError):
                # The grant may be in place all the same; the sweep asks the bridge.
                return server_id, "failed"
            # The answer says this attempt installed a grant. Whether that grant is
            # still the one in place is a second question, asked of the bridge
            # now: a later renewal may have replaced it before it is recorded.
            try:
                held = (await bridge.status()).renewal
            except (MCPGrantRejectedError, MCPServerUnavailableError):
                held = None
            if held is None:
                # Installed is not the same as in place. An answer the bridge does
                # not confirm is treated like one never read: nothing is recorded
                # or claimed, and the sweep records it once the bridge names it.
                return server_id, "failed"
            in_place = held.attempt == attempt
            recorded = await self._record_renewal(
                pending.tenant_id,
                server_id,
                attempt,
                # The bridge's own time, so its receipt and this row agree exactly.
                renewal.renewed_at,
                pending.pending_principal_id,
                in_place=in_place,
            )
            if recorded is None:
                return server_id, "failed"
            # An attempt whose grant is no longer the one in place is not reported
            # as a sign-in: authorized runs are using the other grant.
            return server_id, "signed_in" if recorded else "superseded"
        verifier = self._sealer.open(
            pending.pending_verifier_sealed, self._context(pending, "verifier")
        )
        try:
            grant = await self._gateway.exchange(
                pending.metadata,
                self._registration(pending),
                code=code,
                verifier=verifier.reveal(),
                redirect_uri=pending.redirect_uri,
            )
        except (MCPGrantRejectedError, MCPServerUnavailableError):
            return server_id, "failed"
        completed = self._clock.now()
        async with self._uow_factory() as uow:
            current = await uow.mcp_servers.get_authorization(
                pending.tenant_id, server_id, for_update=True
            )
            # A removal or sign-out during the exchange withdrew this attempt.
            if current is None or current.exchanging_state_hash != attempt:
                return server_id, "failed"
            signed_in = current.model_copy(
                update={
                    **self._sealed_grant(current, grant, completed),
                    "signed_in_at": completed,
                    "signed_in_by": pending.pending_principal_id,
                    "exchanging_state_hash": None,
                    "updated_at": completed,
                }
            )
            await uow.mcp_servers.put_authorization(signed_in)
            await self._signed_in_event(
                uow, pending.tenant_id, server_id, pending.pending_principal_id, completed
            )
        return server_id, "signed_in"

    async def _exchange_in_flight(
        self,
        uow: RepositoryUnitOfWork,
        pending: MCPServerAuthorization,
        attempt: str,
        now: datetime,
    ) -> bool:
        """Whether another bridge attempt's exchange began recently enough to be running.

        The row holds one exchange mark. The time it was set is the time of that
        attempt's `renewal_started` event, since the row's own `updated_at` also
        moves when a sign-in merely begins. A mark older than the bridge could
        still be working on is abandoned, and no longer holds renewals back.
        """
        other = pending.exchanging_state_hash
        if other is None or other == attempt:
            return False
        return await self._exchange_is_recent(uow, pending, now)

    async def _exchange_is_recent(
        self, uow: RepositoryUnitOfWork, authorization: MCPServerAuthorization, now: datetime
    ) -> bool:
        """Whether the exchange the row marks began too recently to have been abandoned."""
        attempt = authorization.exchanging_state_hash
        if attempt is None:
            return False
        started = await uow.process_events.get_by_derivation(
            _renewal_key(authorization.tenant_id, authorization.server_id, attempt)
        )
        return started is not None and now - started.created_at < RENEWAL_RECONCILE_AFTER

    async def _signed_in_event(
        self,
        uow: RepositoryUnitOfWork,
        tenant_id: str,
        server_id: str,
        principal_id: str | None,
        at: datetime,
    ) -> None:
        event_id = self._ids.new_id()
        await uow.process_events.append(
            ProcessEvent(
                id=event_id,
                event_type="settings.mcp_servers.signed_in",
                actor_type="principal",
                actor_id=principal_id,
                payload={"tenant_id": tenant_id, "server_id": server_id},
                derivation_key=f"settings.mcp_servers.signed_in:{tenant_id}:{server_id}:{event_id}",
                created_at=at,
            )
        )

    async def _record_renewal(
        self,
        tenant_id: str,
        server_id: str,
        attempt: str,
        renewed_at: datetime,
        principal_id: str | None,
        *,
        in_place: bool = True,
    ) -> bool | None:
        """Acknowledge a grant the bridge installed; the recorded sign-in only moves forward.

        True when this renewal is the recorded sign-in, whether this call made it
        so or the sweep already had from the bridge's receipt; False when a later
        one is, or when the bridge says another grant is in place already
        (``in_place`` false), in which case nothing is recorded for this one;
        None when nothing can be claimed: the row is gone, or another attempt's
        code is being exchanged, so the bridge's confirmation may already be out
        of date and the sweep is left to record whichever grant ends up in place.

        The bridge's lock orders the grants, not the answers: an older
        attempt's answer can arrive after a newer renewal was recorded. That
        attempt did install a grant, but it is no longer the one in place, so
        it changes neither the time nor the signer and appends no event. A
        later attempt that has begun or is exchanging keeps its own state.
        """
        now = self._clock.now()
        async with self._uow_factory() as uow:
            current = await uow.mcp_servers.get_authorization(tenant_id, server_id, for_update=True)
            if current is None:
                return None
            if in_place and current.exchanging_state_hash not in (None, attempt):
                # The bridge named this attempt a moment ago, and another attempt's
                # exchange has begun since it was asked or before. That one may
                # have installed already, so this answer confirms nothing: under
                # the row's lock, either no other exchange is in flight or no
                # sign-in is claimed.
                return None
            newer = in_place and (current.signed_in_at is None or renewed_at > current.signed_in_at)
            # Renewals are dated in strictly increasing order, so an equal time is
            # this same renewal, already recorded: a repeat, not a replacement.
            recorded = in_place and (newer or current.signed_in_at == renewed_at)
            signed_in_by = principal_id or self._renewal_owner(current)
            update: dict[str, object] = {}
            # The row's pending owner may belong to another attempt: one that has
            # begun, or one whose state is spent and whose code is being exchanged.
            another_attempt = current.pending_state_hash is not None or (
                current.exchanging_state_hash not in (None, attempt)
            )
            if newer:
                update["signed_in_at"] = renewed_at
                update["signed_in_by"] = signed_in_by
                if not another_attempt:
                    # The owner is recorded now; no attempt is waiting on this.
                    update["pending_principal_id"] = None
            if current.exchanging_state_hash == attempt:
                update["exchanging_state_hash"] = None
            if update:
                update["updated_at"] = now
                await uow.mcp_servers.put_authorization(current.model_copy(update=update))
            if newer:
                await self._signed_in_event(uow, tenant_id, server_id, signed_in_by, now)
        return recorded

    def _renewal_owner(self, authorization: MCPServerAuthorization) -> str | None:
        """Whom a bridge's sign-in belongs to: the owner who last began a renewal."""
        return (
            authorization.pending_principal_id
            or authorization.signed_in_by
            or self._owner_principal_id
        )

    async def _reconcile_renewals(self, now: datetime) -> None:
        """Bring each bridge's row back in line with the grant its bridge holds.

        A callback can lose the bridge's answer to a timeout or a restart after
        the grant was replaced, and a release from before ADR-0384 can rewrite
        the row without the lifetime. The bridge's receipt names the renewal
        behind the grant in place, so the row follows the bridge: a renewal
        newer than the recorded one is recorded, whichever attempt made it.
        """
        for server_id, bridge in self._bridges.items():
            async with self._uow_factory() as uow:
                seen = await uow.mcp_servers.get_authorization(self._tenant_id, server_id)
                # A completion may still be running; the bridge is asked once it cannot
                # be. The wait runs from the start of that exchange, not from the row's
                # last change, which a sign-in begun since would keep moving.
                running = seen is not None and await self._exchange_is_recent(uow, seen, now)
            if seen is None or running:
                continue
            try:
                status = await bridge.status()
            except (MCPGrantRejectedError, MCPServerUnavailableError):
                continue
            async with self._uow_factory() as uow:
                current = await uow.mcp_servers.get_authorization(
                    self._tenant_id, server_id, for_update=True
                )
                # The bridge was asked about the row as it was read. If anything
                # about the row has changed since, a renewal begun, recorded or
                # refused, that answer may describe a grant already replaced, so
                # nothing is written and the next sweep asks again.
                if current != seen:
                    continue
                update: dict[str, object] = {}
                if current.metadata.sign_in_lifetime_seconds != status.sign_in_lifetime_seconds:
                    update["metadata"] = current.metadata.model_copy(
                        update={"sign_in_lifetime_seconds": status.sign_in_lifetime_seconds}
                    )
                renewal = status.renewal
                # The bridge names the grant authorized runs are using, so the row
                # takes its time whenever the two differ, earlier or later.
                unrecorded = renewal is not None and renewal.renewed_at != current.signed_in_at
                signed_in_by = self._renewal_owner(current)
                if unrecorded:
                    assert renewal is not None
                    # The owner who authorized the attempt the receipt names, where
                    # that was recorded; the row's own owner may be a later one.
                    started = await uow.process_events.get_by_derivation(
                        _renewal_key(self._tenant_id, server_id, renewal.attempt)
                    )
                    if started is not None and started.actor_id is not None:
                        signed_in_by = started.actor_id
                    update["signed_in_at"] = renewal.renewed_at
                    update["signed_in_by"] = signed_in_by
                    if current.pending_state_hash is None:
                        update["pending_principal_id"] = None
                if current.exchanging_state_hash is not None:
                    # Installed or not, that attempt's own callback will never report.
                    # Its owner stays on the row until a renewal is recorded for them.
                    update["exchanging_state_hash"] = None
                if not update:
                    continue
                update["updated_at"] = now
                await uow.mcp_servers.put_authorization(current.model_copy(update=update))
                if unrecorded:
                    await self._signed_in_event(uow, self._tenant_id, server_id, signed_in_by, now)

    async def sign_out(self, principal: Principal, server_id: str) -> None:
        require_scope(principal, "settings.write")
        async with self._uow_factory() as uow:
            config = await self._owner_server(uow, principal, server_id)
            authorization = await uow.mcp_servers.get_authorization(
                principal.tenant_id, server_id, for_update=True
            )
            if authorization is None or not (
                authorization.signed_in
                or authorization.pending_state_hash is not None
                or authorization.exchanging_state_hash is not None
            ):
                return
            # Signing out also withdraws a sign-in in progress, so a callback still
            # exchanging its code stores nothing.
            await uow.mcp_servers.put_authorization(
                self._signed_out(authorization).model_copy(
                    update={
                        "pending_state_hash": None,
                        "pending_verifier_sealed": None,
                        "pending_expires_at": None,
                        "pending_principal_id": None,
                        "exchanging_state_hash": None,
                        "updated_at": self._clock.now(),
                    }
                )
            )
            await self._audit(uow, principal, "settings.mcp_servers.signed_out", config)

    # The runtime's token source

    async def access_token(
        self, tenant_id: str, server_id: str, *, force_refresh: bool = False
    ) -> SecretValue:
        """A current token; PermissionError when there is no sign-in to use."""
        token, _ = await self.access_token_with_sign_in(
            tenant_id, server_id, force_refresh=force_refresh
        )
        return token

    async def access_token_with_sign_in(
        self,
        tenant_id: str,
        server_id: str,
        *,
        force_refresh: bool = False,
        expected_sign_in: datetime | None = None,
    ) -> tuple[SecretValue, datetime | None]:
        """Bind the credential to the same locked row that supplied it."""
        signed_out: str | None = None
        ended: MCPServerAuthorization | None = None
        async with self._uow_factory() as uow:
            authorization = await uow.mcp_servers.get_authorization(
                tenant_id, server_id, for_update=True
            )
            if authorization is None or not authorization.signed_in:
                raise PermissionError("MCP server is not signed in")
            if expected_sign_in is not None and authorization.signed_in_at != expected_sign_in:
                raise PermissionError("MCP sign-in changed")
            now = self._clock.now()
            fresh = authorization.access_token_sealed is not None and (
                authorization.access_expires_at is None
                or authorization.access_expires_at - REFRESH_SKEW > now
            )
            if fresh and not force_refresh:
                assert authorization.access_token_sealed is not None
                token = self._sealer.open(
                    authorization.access_token_sealed,
                    self._context(authorization, "access_token"),
                )
                return token, authorization.signed_in_at
            if authorization.refresh_token_sealed is None:
                # An expired or rejected token with nothing to refresh it is a sign-out.
                await uow.mcp_servers.put_authorization(self._signed_out(authorization))
                signed_out = "MCP sign-in expired"
            else:
                refresh_token = self._sealer.open(
                    authorization.refresh_token_sealed,
                    self._context(authorization, "refresh_token"),
                )
                try:
                    # The row stays locked, so no other process spends this token.
                    grant = await self._gateway.refresh(
                        authorization.metadata,
                        self._registration(authorization),
                        refresh_token=refresh_token.reveal(),
                    )
                except MCPGrantRejectedError:
                    await uow.mcp_servers.put_authorization(self._signed_out(authorization))
                    ended = authorization
                    signed_out = "MCP sign-in was rejected"
                except MCPServerUnavailableError:
                    raise PermissionError("MCP authorization server is unavailable") from None
                else:
                    refreshed = authorization.model_copy(
                        update={
                            **self._sealed_grant(authorization, grant, self._clock.now()),
                            "updated_at": self._clock.now(),
                        }
                    )
                    await uow.mcp_servers.put_authorization(refreshed)
                    return SecretValue(grant.access_token), authorization.signed_in_at
        # Raised only once the sign-out has committed; raising inside the unit of
        # work would roll it back and leave a rejected token to be spent again.
        assert signed_out is not None
        if ended is not None:
            await self._alert_sign_in_ended(ended)
        raise PermissionError(signed_out)

    def renews_in_settings(self, server_id: str) -> bool:
        """Only a composed bridge's grant is renewed here; otherwise the ceremony renews it."""
        return server_id in self._bridges

    async def sign_in_refused(
        self,
        tenant_id: str,
        server_id: str,
        *,
        called_at: datetime,
        grant_signed_in_at: datetime | None = None,
    ) -> None:
        """Record that the service refused a bridge's grant, once for each sign-in (ADR-0384).

        The platform holds no token of a bridge, so it learns that a sign-in has
        ended only from the bridge's own failure. A bridge that names the refused
        grant's sign-in, `grant_signed_in_at`, has the refusal held against that
        sign-in alone, whichever sign-in Settings has recorded so far: a renewal
        installed but not yet acknowledged is refused under its own name. A
        failure that names none, a grant no renewal made, is held against the
        recorded sign-in, unless a renewal recorded since `called_at`, when the
        refused call began, replaced it.
        """
        if server_id not in self._bridges:
            return
        async with self._uow_factory() as uow:
            config = await uow.mcp_servers.get(tenant_id, server_id)
            if config is None or config.owner_managed:
                return
            authorization = await uow.mcp_servers.get_authorization(tenant_id, server_id)
            if grant_signed_in_at is not None:
                key = _refusal_key(tenant_id, server_id, grant_signed_in_at)
            else:
                if (
                    authorization is not None
                    and authorization.signed_in_at is not None
                    and authorization.signed_in_at >= called_at
                ):
                    return
                key = _refusal_key(
                    tenant_id,
                    server_id,
                    None if authorization is None else authorization.signed_in_at,
                )
            if await uow.process_events.get_by_derivation(key) is not None:
                return
            try:
                await uow.process_events.append(
                    ProcessEvent(
                        id=self._ids.new_id(),
                        event_type=SIGN_IN_REFUSED,
                        actor_type="runtime",
                        payload={"tenant_id": tenant_id, "server_id": server_id},
                        derivation_key=key,
                        created_at=self._clock.now(),
                    )
                )
            except ConflictError:
                # Another call recorded the same refusal a moment ago.
                return

    async def _alert_sign_in_ended(self, ended: MCPServerAuthorization) -> None:
        """Tell the owner of a sign-out already committed; best-effort by design.

        The alert is dropped once the refusal has been dealt with: the server
        was removed, or a later sign-in completed, whether or not that one still
        stands. A sign-in merely begun, pending or abandoned, has recovered
        nothing, and the alert still goes.

        The alert has its own unit of work: an outbox that cannot take it must
        not undo the sign-out, and a refused token must never be offered again.
        So the alert can be lost, to an outbox failure, which is logged, or to
        a process that stops between the two steps. Settings shows the server
        as needing a sign-in either way, and the next call fails with
        `tool.auth_failed`.
        """
        try:
            async with self._uow_factory() as uow:
                # Under the row's lock: a sign-in committing beside this either
                # waits for the alert or has already changed the row it reads.
                current = await uow.mcp_servers.get_authorization(
                    ended.tenant_id, ended.server_id, for_update=True
                )
                if current is None or current.signed_in or ended.signed_in_at is None:
                    return
                # A sign-in that completed since and was signed out again leaves the
                # row signed out as well, and so does a server removed and added
                # again under the same name. Their own events tell these apart
                # from a server that is simply still signed out.
                later = [
                    event
                    for event_type in (
                        "settings.mcp_servers.signed_in",
                        "settings.mcp_servers.removed",
                    )
                    for event in await uow.process_events.list(event_type)
                ]
                dealt_with = any(
                    event.created_at > ended.signed_in_at
                    and event.payload.get("tenant_id") == ended.tenant_id
                    and event.payload.get("server_id") == ended.server_id
                    for event in later
                )
                if dealt_with:
                    return
                await self._notify_sign_in(uow, ended, "ended", self._clock.now())
        except Exception:
            logger.exception(
                "MCP sign-in alert could not be queued", extra={"server_id": ended.server_id}
            )

    # Helpers

    @staticmethod
    def _context(authorization: MCPServerAuthorization, field: str) -> str:
        return f"{authorization.tenant_id}|{authorization.server_id}|{field}"

    def _registration(self, authorization: MCPServerAuthorization) -> MCPClientRegistration:
        if authorization.client_id is None:
            raise PermissionError("MCP server has no client registration")
        return MCPClientRegistration(
            client_id=authorization.client_id,
            client_secret=(
                None
                if authorization.client_secret_sealed is None
                else self._sealer.open(
                    authorization.client_secret_sealed,
                    self._context(authorization, "client_secret"),
                ).reveal()
            ),
            auth_method=authorization.client_auth_method or "none",
        )

    def _sealed_grant(
        self,
        authorization: MCPServerAuthorization,
        grant: MCPTokenGrant,
        now: datetime,
    ) -> dict[str, object]:
        values: dict[str, object] = {
            "access_token_sealed": self._sealer.seal(
                grant.access_token, self._context(authorization, "access_token")
            ),
            "access_expires_at": (
                None if grant.expires_in is None else now + timedelta(seconds=grant.expires_in)
            ),
        }
        if grant.refresh_token is not None:
            # A rotated refresh token replaces the old one in the same write.
            values["refresh_token_sealed"] = self._sealer.seal(
                grant.refresh_token, self._context(authorization, "refresh_token")
            )
        return values

    @staticmethod
    def _signed_out(authorization: MCPServerAuthorization) -> MCPServerAuthorization:
        return authorization.model_copy(
            update={
                "access_token_sealed": None,
                "access_expires_at": None,
                "refresh_token_sealed": None,
                "signed_in_at": None,
                "signed_in_by": None,
            }
        )

    # Telling the owner (ADR-0384)

    async def sweep_sign_ins(self) -> int:
        """Warn of each sign-in about to end, and say when one has; returns how many were new."""
        now = self._clock.now()
        await self._reconcile_renewals(now)
        sent = 0
        async with self._uow_factory() as uow:
            for config in await uow.mcp_servers.list_enabled(self._tenant_id):
                # Read under the row's lock and held until the alert is queued: a
                # renewal recorded beside this scan is either seen here or waits.
                authorization = await uow.mcp_servers.get_authorization(
                    config.tenant_id, config.server_id, for_update=True
                )
                if authorization is None or authorization.sign_in_expires_at is None:
                    continue
                remaining = authorization.sign_in_expires_at - now
                if remaining > SIGN_IN_WARNING:
                    continue
                phase: SignInPhase = "ended" if remaining <= timedelta(0) else "ending"
                sent += await self._notify_sign_in(uow, authorization, phase, now)
        return sent

    async def _notify_sign_in(
        self,
        uow: RepositoryUnitOfWork,
        authorization: MCPServerAuthorization,
        phase: SignInPhase,
        now: datetime,
    ) -> int:
        """Queue one alert per sign-in and phase, for whoever signed in."""
        if authorization.signed_in_at is None or authorization.signed_in_by is None:
            return 0
        notification_id = self._ids.new_id()
        queued = await uow.notification_outbox.enqueue(
            NewNotification(
                id=notification_id,
                tenant_id=authorization.tenant_id,
                principal_id=authorization.signed_in_by,
                kind=NotificationKind.OPS_ALERT,
                # The sign-in's own time keys it, so a renewal is warned about afresh.
                dedupe_key=(
                    f"mcp.sign_in.{phase}:{authorization.tenant_id}:{authorization.server_id}:"
                    f"{authorization.signed_in_at.isoformat()}"
                ),
                priority=10,
                payload=NotificationPayload(
                    kind=NotificationKind.OPS_ALERT,
                    title=NOTIFICATION_TITLES[NotificationKind.OPS_ALERT],
                    signal="mcp_sign_in",
                    severity=NotificationSeverity.WARN,
                    reason_code=f"ops.mcp_sign_in.{phase}.{authorization.server_id}",
                    notification_id=notification_id,
                ),
                expires_at=now + SIGN_IN_WARNING,
                next_attempt_at=now,
                created_at=now,
            )
        )
        return 0 if queued is None else 1

    async def _audit(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        event_type: str,
        config: MCPServerConfig,
    ) -> None:
        now = self._clock.now()
        event_id = self._ids.new_id()
        await uow.process_events.append(
            ProcessEvent(
                id=event_id,
                event_type=event_type,
                actor_type="principal",
                actor_id=principal.principal_id,
                payload={
                    "tenant_id": principal.tenant_id,
                    "server_id": config.server_id,
                    "access": server_access(config).value,
                },
                # Keyed by the event's own id: two changes in one clock tick are two events.
                derivation_key=f"{event_type}:{principal.tenant_id}:{config.server_id}:{event_id}",
                created_at=now,
            )
        )
