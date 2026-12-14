"""Renew the grant from the platform's callback (ADR-0384).

The platform holds the single-use state and the PKCE verifier and receives the
authorization code. The bridge registers the client, exchanges the code at its
own fixed token endpoint and replaces its own state file, so no token leaves
this package.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import httpx

from svp_mcp import oauth
from svp_mcp.bootstrap import probe
from svp_mcp.constants import (
    AUTHORIZATION_ENDPOINT,
    GRANT_LIFETIME_SECONDS,
    REGISTRATION_ENDPOINT,
    RESOURCE,
    TOKEN_ENDPOINT,
)
from svp_mcp.credential import exclusive, read_state, replacement
from svp_mcp.errors import SvpError


def _token(value: object, maximum: int) -> bool:
    return oauth.opaque(value) and isinstance(value, str) and len(value) <= maximum


def start(
    http: httpx.Client,
    path: Path,
    *,
    redirect_uri: object,
    client_id: object,
    state: object,
    challenge: object,
) -> dict[str, object]:
    """Return the sign-in page for one attempt, registering a client when none is kept."""

    if (
        not oauth.redirect_allowed(redirect_uri)
        or not (client_id is None or _token(client_id, 1024))
        or not _token(state, 512)
        or not _token(challenge, 128)
    ):
        raise SvpError("svp.arguments_invalid")
    assert isinstance(redirect_uri, str) and isinstance(state, str)
    assert isinstance(challenge, str)
    # Renewal replaces a grant the ceremony made; it never makes the first one.
    read_state(path)
    if client_id is None:
        registration = oauth.register(http, redirect_uri)
        if registration.client_secret is not None:
            # The platform keeps only a public client's id for the next renewal.
            raise SvpError("svp.response_invalid")
        client_id = registration.client_id
    assert isinstance(client_id, str)
    return {
        "client_id": client_id,
        "authorization_url": oauth.authorization_url(
            client_id, state=state, challenge=challenge, redirect_uri=redirect_uri
        ),
        "authorization_server": {
            "resource": RESOURCE,
            "issuer": RESOURCE,
            "authorization_endpoint": AUTHORIZATION_ENDPOINT,
            "token_endpoint": TOKEN_ENDPOINT,
            "registration_endpoint": REGISTRATION_ENDPOINT,
            # The platform warns its owner ahead of this; see the constant.
            "sign_in_lifetime_seconds": GRANT_LIFETIME_SECONDS,
        },
    }


def complete(
    http: httpx.Client,
    path: Path,
    *,
    redirect_uri: object,
    client_id: object,
    code: object,
    verifier: object,
    clock: Callable[[], float] = time.time,
) -> dict[str, object]:
    """Exchange the code and replace the grant once the API has accepted the new one."""

    if (
        not oauth.redirect_allowed(redirect_uri)
        or not _token(client_id, 1024)
        or not _token(code, 4096)
        or not _token(verifier, 512)
    ):
        raise SvpError("svp.arguments_invalid")
    assert isinstance(redirect_uri, str) and isinstance(client_id, str)
    assert isinstance(code, str) and isinstance(verifier, str)
    # Refused before the lock file is made: there is no grant here to renew.
    read_state(path)
    with exclusive(path):
        read_state(path)
        # The code is single-use, so the file that will hold its grant comes first.
        with replacement(path) as publish:
            grant = oauth.exchange(
                http,
                oauth.Client(client_id, None),
                code=code,
                verifier=verifier,
                redirect_uri=redirect_uri,
            )
            if grant.refresh_token is None:
                raise SvpError("svp.response_invalid")
            expires_at = clock() + grant.expires_in
            probe(http, grant.access_token)
            publish(
                {
                    "version": 1,
                    "client_id": client_id,
                    "refresh_token": grant.refresh_token,
                    "access_token": grant.access_token,
                    "expires_at": expires_at,
                }
            )
    return {"status": "renewed"}
