"""MCPSignInRefusals contract (ADR-0384): a refused grant shows until it is renewed."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.adapters.sealing import AESGCMSecretSealer
from agent_core.application.mcp_servers import MCPServerSettingsService
from agent_core.domain.mcp import MCPServerStatus
from agent_core.mcp.configuration import svp_server_configs
from agent_core.ports.mcp import MCPSignInRefusals
from tests.contract.support import TENANT, memory_uow_factory, principal
from tests.gates.test_owner_mcp_servers_adr0255 import FakeGateway
from tests.gates.test_svp_renewal_adr0384 import FakeBridge

CALLBACK = "https://api.veetbot.example/v1/mcp-oauth/callback"


async def assert_sign_in_refusals_contract(
    refusals: MCPSignInRefusals,
    *,
    needs_sign_in: Callable[[], Awaitable[bool]],
    renew: Callable[[], Awaitable[None]],
    clock: FixedClock,
) -> None:
    """``needs_sign_in`` reads the "svp_read" row; ``renew`` records a new sign-in now."""
    # Only a server whose renewal Settings offers is renewed there.
    assert refusals.renews_in_settings("svp_read")
    assert not refusals.renews_in_settings("missing")

    await refusals.sign_in_refused(TENANT, "missing", called_at=clock.now())
    assert not await needs_sign_in()

    await refusals.sign_in_refused(TENANT, "svp_read", called_at=clock.now())
    await refusals.sign_in_refused(TENANT, "svp_read", called_at=clock.now())
    assert await needs_sign_in()

    began = clock.now()
    clock.advance(timedelta(minutes=1))
    await renew()
    assert not await needs_sign_in()
    # The grant that call used was replaced by the renewal.
    await refusals.sign_in_refused(TENANT, "svp_read", called_at=began)
    assert not await needs_sign_in()

    clock.advance(timedelta(days=1))
    await refusals.sign_in_refused(TENANT, "svp_read", called_at=clock.now())
    assert await needs_sign_in()


async def test_the_settings_service_records_a_bridge_refusal() -> None:
    clock, uow_factory = await memory_uow_factory()
    owner = principal().model_copy(update={"scopes": {"settings.read", "settings.write"}})
    bridge = FakeBridge()
    bridge.now = clock.now
    service = MCPServerSettingsService(
        uow_factory=uow_factory,
        clock=clock,
        ids=SequenceIdFactory(),
        gateway=FakeGateway(),
        sealer=AESGCMSecretSealer.from_text(
            base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
        ),
        callback_url=CALLBACK,
        tenant_id=TENANT,
        bridges={"svp_read": bridge},
    )
    async with uow_factory() as uow:
        for config in svp_server_configs(TENANT):
            await uow.mcp_servers.put(config)

    async def needs_sign_in() -> bool:
        (row,) = [
            server
            for server in (await service.list(owner)).servers
            if server.server_id == "svp_read"
        ]
        return row.status is MCPServerStatus.SIGN_IN_REQUIRED

    async def renew() -> None:
        started = await service.begin_sign_in(owner, "svp_read", data_use_confirmed=True)
        state = parse_qs(urlsplit(started.authorization_url).query)["state"][0]
        assert await service.complete_sign_in(state, "code", None) == ("svp_read", "signed_in")

    await assert_sign_in_refusals_contract(
        service, needs_sign_in=needs_sign_in, renew=renew, clock=clock
    )
