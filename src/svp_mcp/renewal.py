"""Renew the grant from the platform's callback (ADR-0384).

The platform holds the single-use state and the PKCE verifier and receives the
authorization code. The bridge registers the client, exchanges the code at its
own fixed token endpoint and replaces its own state file, so no token leaves
this package.
"""

from __future__ import annotations

import math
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
from svp_mcp.credential import (
    exclusive,
    grant_mark,
    read_receipt,
    read_state,
    renewal_of,
    replacement,
    write_receipt,
)
from svp_mcp.errors import SvpError

# How far after its predecessor a renewal is dated when the clock went backwards.
_SUCCESSOR_STEP_SECONDS = 0.001


def _token(value: object, maximum: int) -> bool:
    return oauth.opaque(value) and isinstance(value, str) and len(value) <= maximum


def status(path: Path) -> dict[str, object]:
    """Report the renewal behind the grant now in place, and how long a sign-in lasts.

    A caller that never read ``complete``'s answer asks here. The receipt is
    written before its grant and names it, so a renewal is reported only when
    its own grant, or a rotation of it, is the one in place.
    """

    read_state(path)
    renewal: dict[str, object] = {"attempt": None, "renewed_at": None}
    # Waiting for the lock means a completion in flight has finished either way.
    with exclusive(path):
        recorded = renewal_of(path, read_state(path))
        if recorded is not None:
            renewal = {"attempt": recorded["attempt"], "renewed_at": recorded["renewed_at"]}
    return {**renewal, "sign_in_lifetime_seconds": GRANT_LIFETIME_SECONDS}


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
    attempt: object,
    not_before: object,
    clock: Callable[[], float] = time.time,
) -> dict[str, object]:
    """Exchange the code and replace the grant once the API has accepted the new one.

    ``attempt`` is the caller's own name for this renewal. It is written beside
    the grant with the time, so a caller that never read this answer can ask
    ``status`` whether its attempt is the grant now in place. ``not_before`` is
    the time of the sign-in the caller last recorded, or nothing: the renewal is
    dated after it, so the caller's record moves forward whatever the clock says.
    """

    if (
        not oauth.redirect_allowed(redirect_uri)
        or not _token(client_id, 1024)
        or not _token(code, 4096)
        or not _token(verifier, 512)
        or not _token(attempt, 128)
        or not (
            not_before is None
            or (
                not isinstance(not_before, bool)
                and isinstance(not_before, int | float)
                and math.isfinite(not_before)
                and not_before >= 0
            )
        )
    ):
        raise SvpError("svp.arguments_invalid")
    assert isinstance(redirect_uri, str) and isinstance(client_id, str)
    assert isinstance(code, str) and isinstance(verifier, str)
    # Refused before the lock file is made: there is no grant here to renew.
    read_state(path)
    with exclusive(path):
        in_place = read_state(path)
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
            outcome = probe(http, grant.access_token)
            if outcome.document_status != 200:
                # Rate-limited, or no document where it should be: neither shows
                # that the new grant can read, so the grant in place is kept.
                raise SvpError(
                    "svp.rate_limited"
                    if outcome.document_status == 429
                    else "svp.provider_rejected"
                )
            state = {
                "version": 1,
                "client_id": client_id,
                "refresh_token": grant.refresh_token,
                "access_token": grant.access_token,
                "expires_at": expires_at,
            }
            mark = grant_mark(state)
            if mark == grant_mark(in_place):
                # The service returned the grant already in place. Nothing was
                # renewed, so no later sign-in time may be recorded for it.
                raise SvpError("svp.response_invalid")
            kept = renewal_of(path, in_place)
            renewed_at = float(clock())
            # The lock orders the renewals even when the host clock was set back
            # between them. A renewal is dated after every renewal the receipt
            # remembers, whether or not one of them still names the grant in
            # place, and after the sign-in its caller last recorded, so "later"
            # means "installed later".
            floors = [
                float(floor)
                for floor in (*(entry["renewed_at"] for entry in read_receipt(path)), not_before)
                if isinstance(floor, int | float)
            ]
            if floors and renewed_at <= max(floors):
                renewed_at = max(floors) + _SUCCESSOR_STEP_SECONDS
            renewed: dict[str, object] = {"attempt": attempt, "renewed_at": renewed_at}
            # The receipt goes first and names the grant it is for. It keeps the
            # entry of the grant still in place beside the new one: stopped here,
            # that grant is reported as before and the new entry names nothing.
            if not write_receipt(
                path, [*([] if kept is None else [kept]), {**renewed, "grants": [mark]}]
            ):
                # Nothing could later say which renewal the grant in place is, so
                # a renewal without its receipt is not installed. A rotation is
                # different: the grant matters more there than its description.
                raise SvpError("svp.credential_invalid")
            publish(state)
    return renewed
