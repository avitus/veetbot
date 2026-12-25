"""Authorization-code grant with PKCE against fixed endpoints; failures carry no upstream text."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from svp_mcp.constants import (
    AUTHORIZATION_ENDPOINT,
    CLIENT_NAME,
    DEFAULT_EXPIRY_SECONDS,
    LOOPBACK_REDIRECT_URI,
    MAXIMUM_TOKEN_BYTES,
    REGISTRATION_ENDPOINT,
    RESOURCE,
    SCOPES,
    TOKEN_ENDPOINT,
)
from svp_mcp.errors import SvpError

_SCOPE = " ".join(SCOPES)


@dataclass(frozen=True)
class Client:
    """A registered client; a public client, the only kind since 2026-11-06, has no secret."""

    client_id: str
    client_secret: str | None


@dataclass(frozen=True)
class Grant:
    access_token: str
    refresh_token: str | None
    expires_in: int


def _opaque(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 8192
        and value.isascii()
        and value.isprintable()
        and " " not in value
    )


def opaque(value: object) -> bool:
    """Whether a value is one printable token the service or the platform could have issued."""

    return _opaque(value)


def redirect_allowed(value: object) -> bool:
    """A callback is absolute HTTPS, or plain HTTP on a loopback host for development."""

    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or not _opaque(value):
        return False
    try:
        target = urlsplit(value)
        host = target.hostname
        _ = target.port
    except ValueError:
        return False
    return (
        host is not None
        and target.username is None
        and target.password is None
        and not target.fragment
        and "#" not in value
        and (
            target.scheme == "https"
            or (target.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"})
        )
    )


def pkce() -> tuple[str, str]:
    """Return a fresh verifier and its S256 challenge."""

    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def authorization_url(
    client_id: str, *, state: str, challenge: str, redirect_uri: str = LOOPBACK_REDIRECT_URI
) -> str:
    return f"{AUTHORIZATION_ENDPOINT}?{
        urlencode(
            {
                'response_type': 'code',
                'client_id': client_id,
                'redirect_uri': redirect_uri,
                'scope': _SCOPE,
                'state': state,
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
                'resource': RESOURCE,
            }
        )
    }"


# The token endpoint's error codes that end a grant itself (RFC 6749 section
# 5.2): the refresh token is expired or revoked, or the client registration
# behind it is gone. Every other refusal is about this one request.
GRANT_ENDING_ERRORS = frozenset({"invalid_grant", "invalid_client"})
_MAXIMUM_ERROR_BYTES = 4096


def _token_error(response: httpx.Response) -> str | None:
    """The OAuth error code of a refusal, read within a small bound; never its text."""

    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        # Decoding would expand a chunk before the bound could refuse it.
        return None
    raw = bytearray()
    for chunk in response.iter_bytes():
        if len(raw) + len(chunk) > _MAXIMUM_ERROR_BYTES:
            return None
        raw.extend(chunk)
    try:
        payload: object = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    return error if isinstance(error, str) else None


def _post(
    http: httpx.Client,
    url: str,
    *,
    grant: bool,
    ended_by: frozenset[str] | None = None,
    **body: Any,
) -> dict[str, Any]:
    """POST to the authorization server.

    With `ended_by`, a refused grant request is `svp.credential_rejected` only
    when the server names one of those error codes; otherwise any 400, 401 or
    403 to a grant request is.
    """
    try:
        headers = {"accept-encoding": "identity"}
        with http.stream("POST", url, follow_redirects=False, headers=headers, **body) as response:
            status = response.status_code
            if not 200 <= status < 300:
                refused = grant and status in {400, 401, 403}
                if refused and ended_by is not None:
                    refused = _token_error(response) in ended_by
                raise SvpError(
                    "svp.rate_limited"
                    if status == 429
                    else "svp.provider_unavailable"
                    if status >= 500
                    else "svp.credential_rejected"
                    if refused
                    else "svp.provider_rejected"
                )
            raw = bytearray()
            for chunk in response.iter_bytes():
                if len(raw) + len(chunk) > MAXIMUM_TOKEN_BYTES:
                    raise SvpError("svp.response_invalid")
                raw.extend(chunk)
    except httpx.HTTPError:
        raise SvpError("svp.provider_unavailable") from None
    try:
        payload: object = json.loads(raw)
    except (ValueError, UnicodeError):
        raise SvpError("svp.response_invalid") from None
    if not isinstance(payload, dict):
        raise SvpError("svp.response_invalid")
    return payload


def register(http: httpx.Client, redirect_uri: str = LOOPBACK_REDIRECT_URI) -> Client:
    """Register one public client bound to one redirect; PKCE proves the sign-in.

    The ceremony uses the fixed loopback redirect, a renewal the platform's callback.
    """

    payload = _post(
        http,
        REGISTRATION_ENDPOINT,
        grant=False,
        json={
            "client_name": CLIENT_NAME,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": _SCOPE,
        },
    )
    client_id, client_secret = payload.get("client_id"), payload.get("client_secret")
    if not _opaque(client_id) or (client_secret is not None and not _opaque(client_secret)):
        raise SvpError("svp.response_invalid")
    return Client(str(client_id), None if client_secret is None else str(client_secret))


def _grant(
    http: httpx.Client,
    client: Client,
    form: dict[str, str],
    *,
    ended_by: frozenset[str] | None = None,
) -> Grant:
    payload = _post(
        http,
        TOKEN_ENDPOINT,
        grant=True,
        ended_by=ended_by,
        data={
            **form,
            "client_id": client.client_id,
            **({} if client.client_secret is None else {"client_secret": client.client_secret}),
            "resource": RESOURCE,
        },
    )
    access_token, token_type = payload.get("access_token"), payload.get("token_type")
    expires_in = payload.get("expires_in", DEFAULT_EXPIRY_SECONDS)
    refresh_token = payload.get("refresh_token")
    if (
        not _opaque(access_token)
        or not isinstance(token_type, str)
        or token_type.lower() != "bearer"
        or isinstance(expires_in, bool)
        or not isinstance(expires_in, int | float)
        or not 0 < expires_in <= 10 * 365 * 86400
        or (refresh_token is not None and not _opaque(refresh_token))
    ):
        raise SvpError("svp.response_invalid")
    return Grant(
        str(access_token),
        None if refresh_token is None else str(refresh_token),
        int(expires_in),
    )


def exchange(
    http: httpx.Client,
    client: Client,
    *,
    code: str,
    verifier: str,
    redirect_uri: str = LOOPBACK_REDIRECT_URI,
) -> Grant:
    return _grant(
        http,
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
    )


def refresh(http: httpx.Client, client: Client, refresh_token: str) -> Grant:
    """Refresh a grant; only a grant-ending error code reports it refused (ADR-0384)."""

    return _grant(
        http,
        client,
        {"grant_type": "refresh_token", "refresh_token": refresh_token},
        ended_by=GRANT_ENDING_ERRORS,
    )
