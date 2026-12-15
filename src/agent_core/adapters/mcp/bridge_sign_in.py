"""Run a first-party bridge's renewal commands as a child process (ADR-0384).

The child receives one JSON object on standard input and answers with one JSON
line or a content-free failure code. The code and the PKCE verifier never
enter `argv`, and no token ever returns to this process.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from agent_core.domain.errors import MCPGrantRejectedError, MCPServerUnavailableError
from agent_core.domain.mcp import MCPBridgeRenewal, MCPBridgeSignInStart, MCPBridgeStatus

_MAXIMUM_OUTPUT_BYTES = 65_536
# Later than any time a renewal could carry: the year 2286.
_MAXIMUM_TIMESTAMP = 9_999_999_999
# A bridge's own verdict on this attempt; every other failure is an outage.
_REFUSALS = frozenset(
    {"arguments_invalid", "credential_rejected", "provider_rejected", "response_invalid"}
)


class SubprocessBridgeSignIn:
    """One bridge package's `renew start` and `renew complete` commands."""

    def __init__(
        self,
        *,
        command: Sequence[str],
        environment: Mapping[str, str],
        timeout_seconds: float = 90.0,
    ) -> None:
        self._command = tuple(command)
        self._environment = dict(environment)
        self._timeout_seconds = timeout_seconds

    async def start(
        self, *, redirect_uri: str, client_id: str | None, state: str, challenge: str
    ) -> MCPBridgeSignInStart:
        answer = await self._run(
            "start",
            {
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "state": state,
                "challenge": challenge,
            },
        )
        try:
            started = MCPBridgeSignInStart.model_validate(
                {
                    "client_id": answer.get("client_id"),
                    "authorization_url": answer.get("authorization_url"),
                    "metadata": answer.get("authorization_server"),
                }
            )
            page = urlsplit(started.authorization_url)
            endpoint = urlsplit(started.metadata.authorization_endpoint)
        except (ValidationError, ValueError):
            raise MCPServerUnavailableError("bridge sign-in is unavailable") from None
        # The owner's browser is sent only to the bridge's own authorization server.
        if page.scheme != "https" or (page.scheme, page.netloc, page.path) != (
            endpoint.scheme,
            endpoint.netloc,
            endpoint.path,
        ):
            raise MCPServerUnavailableError("bridge sign-in is unavailable")
        return started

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
        answer = await self._run(
            "complete",
            {
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code": code,
                "verifier": verifier,
                "attempt": attempt,
                "not_before": None if not_before is None else not_before.timestamp(),
            },
        )
        renewal = self._renewal(answer)
        if renewal is None or renewal.attempt != attempt:
            raise MCPServerUnavailableError("bridge sign-in is unavailable")
        return renewal

    async def status(self) -> MCPBridgeStatus:
        answer = await self._run("status", {})
        try:
            return MCPBridgeStatus.model_validate(
                {
                    "renewal": self._renewal(answer),
                    "sign_in_lifetime_seconds": answer.get("sign_in_lifetime_seconds"),
                },
                strict=True,
            )
        except ValidationError:
            raise MCPServerUnavailableError("bridge sign-in is unavailable") from None

    @staticmethod
    def _renewal(answer: Mapping[str, Any]) -> MCPBridgeRenewal | None:
        """Read a receipt: both members, or neither."""
        attempt, renewed_at = answer.get("attempt"), answer.get("renewed_at")
        if attempt is None and renewed_at is None:
            return None
        if (
            not isinstance(attempt, str)
            or isinstance(renewed_at, bool)
            or not isinstance(renewed_at, int | float)
            or not math.isfinite(renewed_at)
            or not 0 <= renewed_at <= _MAXIMUM_TIMESTAMP
        ):
            raise MCPServerUnavailableError("bridge sign-in is unavailable")
        try:
            return MCPBridgeRenewal(
                attempt=attempt, renewed_at=datetime.fromtimestamp(renewed_at, UTC)
            )
        except ValidationError:
            raise MCPServerUnavailableError("bridge sign-in is unavailable") from None

    async def _run(self, step: str, arguments: Mapping[str, object]) -> dict[str, Any]:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command,
                "renew",
                step,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._environment,
            )
        except OSError:
            raise MCPServerUnavailableError("bridge sign-in is unavailable") from None
        try:
            output, diagnostics = await asyncio.wait_for(
                process.communicate(json.dumps(dict(arguments)).encode("utf-8")),
                self._timeout_seconds,
            )
        except TimeoutError:
            raise MCPServerUnavailableError("bridge sign-in is unavailable") from None
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if process.returncode != 0:
            # Only the last line's stable code is read; nothing else is kept.
            lines = diagnostics[-_MAXIMUM_OUTPUT_BYTES:].decode("utf-8", "replace").split()
            code = lines[-1] if lines else ""
            if code.rpartition(".")[2] in _REFUSALS:
                raise MCPGrantRejectedError("bridge refused the sign-in")
            raise MCPServerUnavailableError("bridge sign-in is unavailable")
        if len(output) > _MAXIMUM_OUTPUT_BYTES:
            raise MCPServerUnavailableError("bridge sign-in is unavailable")
        try:
            answer = json.loads(output)
        except (ValueError, UnicodeError):
            raise MCPServerUnavailableError("bridge sign-in is unavailable") from None
        if not isinstance(answer, dict):
            raise MCPServerUnavailableError("bridge sign-in is unavailable")
        return answer
