"""A discovery document naming an unusable URL is a content-free domain error (ADR-0255).

`docs/plan/tool-system.md` ("Owner-added servers") has the gateway follow the
URLs an unknown server publishes. The adapter promises that every failure is a
content-free domain error, so an address with an unparseable authority, a port
that is not a number, or a character the HTTP client refuses must end as
`MCPServerUnavailableError`, never as the parser's own exception.
"""

from __future__ import annotations

import httpx
import pytest

from agent_core.adapters.mcp.oauth import HTTPMCPOAuthGateway
from agent_core.domain.errors import MCPServerUnavailableError
from agent_core.domain.mcp import MCPAuthorizationMetadata, MCPClientRegistration

MCP_URL = "https://mcp.example.test/mcp"
ORIGIN = "https://mcp.example.test"
RESOURCE_URL = f"{ORIGIN}/.well-known/oauth-protected-resource/mcp"
SERVER_URL = f"{ORIGIN}/.well-known/oauth-authorization-server"
CALLBACK = "https://api.veetbot.example/v1/mcp-oauth/callback"
SCHEME = "Bearer"
PROTECTED_RESOURCE = {"resource": MCP_URL, "authorization_servers": [f"{ORIGIN}/"]}
AUTHORIZATION_SERVER = {
    "issuer": f"{ORIGIN}/",
    "authorization_endpoint": f"{ORIGIN}/authorize",
    "token_endpoint": f"{ORIGIN}/token",
    "registration_endpoint": f"{ORIGIN}/register",
    "response_types_supported": ["code"],
    "grant_types_supported": ["authorization_code", "refresh_token"],
    "code_challenge_methods_supported": ["S256"],
    "token_endpoint_auth_methods_supported": ["none"],
}
# Each is accepted by a lenient split and refused later: by the port lookup, by
# the split itself, or by the HTTP client when it builds the request.
MALFORMED = [
    pytest.param(f"{ORIGIN}:port/token", id="port-is-not-a-number"),
    pytest.param(f"{ORIGIN}:99999/token", id="port-out-of-range"),
    pytest.param("https://[mcp.example.test/token", id="unterminated-ipv6-authority"),
    pytest.param(f"{ORIGIN}/to\u0001ken", id="control-character"),
]


def _gateway(
    *,
    challenge: str | None = None,
    resource: dict[str, object] | None = None,
    server: dict[str, object] | None = None,
) -> tuple[HTTPMCPOAuthGateway, list[httpx.Request]]:
    requests: list[httpx.Request] = []
    routes = {
        ("POST", MCP_URL): httpx.Response(
            401,
            headers={
                "WWW-Authenticate": challenge or f'{SCHEME} resource_metadata="{RESOURCE_URL}"'
            },
        ),
        ("GET", RESOURCE_URL): httpx.Response(200, json=resource or PROTECTED_RESOURCE),
        ("GET", SERVER_URL): httpx.Response(200, json=server or AUTHORIZATION_SERVER),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return routes.get((request.method, str(request.url)), httpx.Response(404))

    return HTTPMCPOAuthGateway(proxy_url=None, transport=httpx.MockTransport(handler)), requests


async def test_the_authored_documents_describe_a_sign_in() -> None:
    """The baseline the malformed cases each change by one field."""

    gateway, _requests = _gateway()
    result = await gateway.probe(MCP_URL)
    assert result.authorization is not None
    assert result.authorization.token_endpoint == f"{ORIGIN}/token"


@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint"])
@pytest.mark.parametrize("malformed", MALFORMED)
async def test_a_malformed_endpoint_in_server_metadata_is_unavailable(
    field: str, malformed: str
) -> None:
    gateway, _requests = _gateway(server={**AUTHORIZATION_SERVER, field: malformed})
    with pytest.raises(MCPServerUnavailableError):
        await gateway.probe(MCP_URL)


@pytest.mark.parametrize("malformed", MALFORMED)
async def test_a_malformed_authorization_server_is_unavailable_and_never_dialled(
    malformed: str,
) -> None:
    gateway, requests = _gateway(
        resource={**PROTECTED_RESOURCE, "authorization_servers": [malformed]}
    )
    with pytest.raises(MCPServerUnavailableError):
        await gateway.probe(MCP_URL)
    # The probe and the protected-resource document; nothing derived from the bad issuer.
    assert [str(request.url) for request in requests] == [MCP_URL, RESOURCE_URL]


@pytest.mark.parametrize(
    "malformed",
    [f"{ORIGIN}:port/meta", f"{ORIGIN}:99999/meta", "https://[mcp.example.test/meta"],
)
async def test_a_malformed_resource_metadata_challenge_is_unavailable(malformed: str) -> None:
    gateway, requests = _gateway(challenge=f'{SCHEME} resource_metadata="{malformed}"')
    with pytest.raises(MCPServerUnavailableError):
        await gateway.probe(MCP_URL)
    assert [str(request.url) for request in requests] == [MCP_URL]


async def test_stored_metadata_the_client_refuses_to_dial_is_unavailable() -> None:
    """Metadata stored before this check may still hold an address the client refuses."""

    metadata = MCPAuthorizationMetadata(
        resource=MCP_URL,
        issuer=f"{ORIGIN}/",
        authorization_endpoint=f"{ORIGIN}/authorize",
        token_endpoint=f"{ORIGIN}/to\u0001ken",
        registration_endpoint=f"{ORIGIN}/reg\u0001ister",
        token_endpoint_auth_methods=("none",),
    )
    gateway, requests = _gateway()
    with pytest.raises(MCPServerUnavailableError):
        await gateway.register(metadata, CALLBACK)
    with pytest.raises(MCPServerUnavailableError):
        await gateway.refresh(
            metadata, MCPClientRegistration(client_id="client"), refresh_token="refresh-1"
        )
    assert requests == []
