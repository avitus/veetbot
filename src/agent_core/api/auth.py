"""Development and static-token authentication."""

from __future__ import annotations

import hmac
import ipaddress
import re
from collections.abc import Callable

from fastapi import Request
from starlette.datastructures import Headers
from starlette.types import Scope

from agent_core.api import dreaming_session
from agent_core.application.authorization import require_scope
from agent_core.config import AuthMode, Settings
from agent_core.domain.agents import Principal
from agent_core.domain.errors import AuthenticationError
from agent_core.ports.determinism import Clock

_LOCAL_AUTHORITY = re.compile(
    r"(?:localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?", re.ASCII | re.IGNORECASE
)


def _has_local_authority(headers: Headers) -> bool:
    authorities = headers.getlist("host")
    if len(authorities) != 1:
        return False
    match = _LOCAL_AUTHORITY.fullmatch(authorities[0])
    if match is None:
        return False
    port = match[1]
    return port is None or 0 < int(port) <= 65535


class Authenticator:
    def __init__(
        self, settings: Settings, principal: Principal, clock: Clock | None = None
    ) -> None:
        self._clock = clock
        self._settings = settings
        self._principal = principal

    def authenticate(self, request: Request) -> Principal:
        cached = request.scope.get("state", {}).get("authenticated_principal")
        if isinstance(cached, Principal):
            return cached.model_copy(deep=True)
        return self.authenticate_scope(request.scope)

    def authenticate_scope(self, scope: Scope) -> Principal:
        headers = Headers(scope=scope)
        if self._settings.auth_mode is AuthMode.DEV:
            forwarded = "forwarded" in headers or any(
                name.lower().startswith("x-forwarded-") for name in headers
            )
            if forwarded or not _has_local_authority(headers):
                raise AuthenticationError("authentication failed")
            client = scope.get("client")
            host = "" if client is None else client[0]
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = host == "localhost"
            if not loopback:
                raise AuthenticationError("authentication failed")
            return self._principal.model_copy(deep=True)

        authorization = headers.get("authorization", "")
        if not authorization:
            if self._clock is None:
                raise AuthenticationError("authentication failed")
            return dreaming_session.authenticate(
                scope, self._settings, self._principal, self._clock
            )
        scheme, separator, supplied = authorization.partition(" ")
        expected = self._settings.auth_token
        matches = (
            separator == " "
            and scheme.lower() == "bearer"
            and bool(supplied)
            and expected is not None
            and hmac.compare_digest(
                supplied.encode("utf-8", errors="surrogateescape"),
                expected.get_secret_value().encode("utf-8"),
            )
        )
        if not matches:
            raise AuthenticationError("authentication failed")
        return self._principal.model_copy(deep=True)

    def require(self, scope: str) -> Callable[[Request], Principal]:
        def dependency(request: Request) -> Principal:
            principal = self.authenticate(request)
            require_scope(principal, scope)
            return principal

        return dependency
