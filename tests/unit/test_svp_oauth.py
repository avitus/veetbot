"""The grant requests carry exactly what the authorization server needs (ADR-0153)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest

from svp_mcp import oauth
from svp_mcp.constants import (
    AUTHORIZATION_ENDPOINT,
    LOOPBACK_REDIRECT_URI,
    REGISTRATION_ENDPOINT,
    RESOURCE,
    SCOPES,
    TOKEN_ENDPOINT,
)
from svp_mcp.errors import SvpError

SECRET = "-".join(("client", "value"))
CLIENT = oauth.Client("client-1", SECRET)
PUBLIC_CLIENT = oauth.Client("client-1", None)
GRANT = {
    "access_token": "access-2",
    "token_type": "Bearer",
    "expires_in": 3600,
    "refresh_token": "refresh-2",
}


def _http(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_pkce_challenge_is_the_s256_of_its_verifier() -> None:
    verifier, challenge = oauth.pkce()

    assert 43 <= len(verifier) <= 128
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert challenge == base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    assert oauth.pkce()[0] != verifier


def test_authorization_url_binds_state_challenge_and_resource() -> None:
    parts = urlsplit(oauth.authorization_url("client-1", state="state-1", challenge="challenge-1"))

    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTHORIZATION_ENDPOINT
    assert {name: values[0] for name, values in parse_qs(parts.query).items()} == {
        "response_type": "code",
        "client_id": "client-1",
        "redirect_uri": LOOPBACK_REDIRECT_URI,
        "scope": " ".join(SCOPES),
        "state": "state-1",
        "code_challenge": "challenge-1",
        "code_challenge_method": "S256",
        "resource": RESOURCE,
    }


def test_registration_asks_for_one_public_loopback_client() -> None:
    # Since 2026-11-06 the service registers only public (`none`) and
    # `private_key_jwt` clients; a `client_secret_post` request comes back as
    # a public client with no secret.
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201, json={"client_id": "client-1", "token_endpoint_auth_method": "none"}
        )

    assert oauth.register(_http(handle)) == PUBLIC_CLIENT
    assert seen[0].method == "POST"
    assert str(seen[0].url) == REGISTRATION_ENDPOINT
    assert json.loads(seen[0].content) == {
        "client_name": "Veetbot",
        "redirect_uris": [LOOPBACK_REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": " ".join(SCOPES),
    }


def test_a_secret_the_service_still_issues_is_kept() -> None:
    reply = {"client_id": "client-1", "client_secret": SECRET}

    assert oauth.register(_http(lambda _request: httpx.Response(201, json=reply))) == CLIENT


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"client_id": ""},
        {"client_id": "client-1", "client_secret": ""},
        {"client_id": "client-1", "client_secret": 7},
    ],
    ids=["not-an-object", "empty-id", "empty-secret", "non-text-secret"],
)
def test_a_malformed_registration_is_refused(payload: object) -> None:
    with pytest.raises(SvpError, match=r"^svp\.response_invalid$"):
        oauth.register(_http(lambda _request: httpx.Response(201, json=payload)))


def test_a_public_client_sends_no_secret_in_either_grant() -> None:
    forms: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        forms.append(dict(parse_qsl(request.content.decode("ascii"))))
        return httpx.Response(200, json=GRANT)

    http = _http(handle)
    oauth.exchange(http, PUBLIC_CLIENT, code="code-1", verifier="verifier-1")
    oauth.refresh(http, PUBLIC_CLIENT, "refresh-1")

    assert [form["client_id"] for form in forms] == ["client-1", "client-1"]
    assert all("client_secret" not in form for form in forms)


def test_code_exchange_and_refresh_send_the_client_in_the_form() -> None:
    forms: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_ENDPOINT
        forms.append(dict(parse_qsl(request.content.decode("ascii"))))
        return httpx.Response(200, json=GRANT)

    http = _http(handle)
    grant = oauth.exchange(http, CLIENT, code="code-1", verifier="verifier-1")

    assert grant == oauth.Grant("access-2", "refresh-2", 3600)
    assert oauth.refresh(http, CLIENT, "refresh-1") == grant
    assert forms == [
        {
            "grant_type": "authorization_code",
            "code": "code-1",
            "code_verifier": "verifier-1",
            "redirect_uri": LOOPBACK_REDIRECT_URI,
            "client_id": "client-1",
            "client_secret": SECRET,
            "resource": RESOURCE,
        },
        {
            "grant_type": "refresh_token",
            "refresh_token": "refresh-1",
            "client_id": "client-1",
            "client_secret": SECRET,
            "resource": RESOURCE,
        },
    ]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "svp.credential_rejected"),
        (401, "svp.credential_rejected"),
        (403, "svp.credential_rejected"),
        (429, "svp.rate_limited"),
        (503, "svp.provider_unavailable"),
        (302, "svp.provider_rejected"),
    ],
)
def test_token_failures_are_fixed_codes_without_upstream_text(status: int, code: str) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"location": "https://elsewhere.example/token"},
            json={"error": "invalid_grant", "error_description": "private diagnostic"},
        )

    with pytest.raises(SvpError) as caught:
        oauth.refresh(_http(handle), CLIENT, "refresh-1")

    assert caught.value.code == code
    assert str(caught.value) == code


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (400, {"error": "invalid_grant"}, "svp.credential_rejected"),
        (401, {"error": "invalid_client"}, "svp.credential_rejected"),
        (400, {"error": "invalid_request"}, "svp.provider_rejected"),
        (400, {"error": "invalid_scope"}, "svp.provider_rejected"),
        (403, {"error": "access_denied"}, "svp.provider_rejected"),
        (401, None, "svp.provider_rejected"),
        (400, {"error": ["invalid_grant"]}, "svp.provider_rejected"),
    ],
    ids=[
        "grant-revoked",
        "client-gone",
        "malformed-request",
        "scope",
        "forbidden",
        "no-body",
        "not-a-code",
    ],
)
def test_only_a_grant_ending_error_reports_a_refresh_refused(
    status: int, body: object, code: str
) -> None:
    """Any other refusal would mark the sign-in ended and send the owner to renew it."""

    def handle(_request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status, content=b"<html>refused</html>")
        return httpx.Response(status, json=body)

    with pytest.raises(SvpError) as caught:
        oauth.refresh(_http(handle), CLIENT, "refresh-1")

    assert caught.value.code == code


def test_an_oversized_refusal_body_is_not_a_grant_ending_error() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant", "padding": "x" * 8192})

    with pytest.raises(SvpError, match=r"^svp\.provider_rejected$"):
        oauth.refresh(_http(handle), CLIENT, "refresh-1")


def test_an_unreachable_token_endpoint_is_reported_as_unavailable() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private diagnostic", request=request)

    with pytest.raises(SvpError, match=r"^svp\.provider_unavailable$"):
        oauth.refresh(_http(handle), CLIENT, "refresh-1")


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"token_type": "Bearer"},
        {"access_token": "a b", "token_type": "Bearer"},
        {"access_token": "access-2", "token_type": "mac"},
        {"access_token": "access-2", "token_type": "Bearer", "expires_in": 0},
        {"access_token": "access-2", "token_type": "Bearer", "expires_in": True},
        {"access_token": "access-2", "token_type": "Bearer", "refresh_token": 5},
    ],
    ids=[
        "array",
        "no-token",
        "spaced-token",
        "not-bearer",
        "zero-life",
        "bool-life",
        "bad-refresh",
    ],
)
def test_a_malformed_grant_is_refused(payload: object) -> None:
    with pytest.raises(SvpError, match=r"^svp\.response_invalid$"):
        oauth.refresh(
            _http(lambda _request: httpx.Response(200, json=payload)), CLIENT, "refresh-1"
        )


def test_a_grant_without_a_lifetime_or_new_refresh_token_is_short_lived() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "access-2", "token_type": "bearer"})

    assert oauth.refresh(_http(handle), CLIENT, "refresh-1") == oauth.Grant("access-2", None, 300)


def test_an_oversized_token_response_is_refused() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**GRANT, "padding": "x" * 70_000})

    with pytest.raises(SvpError, match=r"^svp\.response_invalid$"):
        oauth.refresh(_http(handle), CLIENT, "refresh-1")


def test_a_compressed_refusal_is_refused_before_it_is_expanded() -> None:
    """Decoding a chunk allocates its whole expansion before any bound applies."""
    asked: list[str | None] = []

    class Unread(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            raise AssertionError("the refusal's body was read")

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers.get("accept-encoding"))
        return httpx.Response(400, headers={"content-encoding": "gzip"}, stream=Unread())

    with pytest.raises(SvpError, match=r"^svp\.provider_rejected$"):
        oauth.refresh(_http(handle), CLIENT, "refresh-1")
    assert asked == ["identity"]
