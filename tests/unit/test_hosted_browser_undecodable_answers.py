"""An answer from the browser service that cannot be decoded is a stable failure.

``docs/plan/browser-automation.md`` (Reliability and retries): provider loss
has a stable failure code and raw provider error text is never a diagnostic.
Both hosted clients bound and validate the service's answer, but a body whose
content encoding is corrupt used to leave them as the HTTP client's own
decoding error, outside the closed reason vocabulary.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

import httpx
import pytest

from agent_core.adapters.browser.hosted_profiles import HostedBrowserProfileControlPlane
from agent_core.adapters.browser.hosted_sessions import HostedBrowserSessionControlPlane
from agent_core.adapters.credentials import MappingCredentialResolver
from agent_core.domain.browser import BrowserProfileControlPlaneError, BrowserProviderError
from agent_core.domain.browser_diagnostics import PROGRESS_MEDIA_TYPE
from tests.contract.support import principal

PROFILE_ID = UUID("00000000-0000-0000-0000-0000000000e0")
BASE_URL = "https://profiles.internal.example"
_CREDENTIALS = MappingCredentialResolver(
    {"browser_profile_control_plane": "synthetic-control-plane-auth-value"}
)


class _Chunks(httpx.AsyncByteStream):
    """A body that arrives over the wire, so decoding happens while it is read."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _corrupt_gzip(status: int, media_type: str) -> httpx.MockTransport:
    async def wire(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            status,
            headers={"content-encoding": "gzip", "content-type": media_type},
            stream=_Chunks(b"this is not a gzip stream"),
        )

    return httpx.MockTransport(wire)


@pytest.mark.parametrize("media_type", ["application/json", PROGRESS_MEDIA_TYPE])
@pytest.mark.parametrize("status", [200, 409, 503])
@pytest.mark.parametrize("operation", ["navigate", "close"])
async def test_an_undecodable_session_answer_is_invalid_output(
    media_type: str, status: int, operation: str
) -> None:
    async with httpx.AsyncClient(transport=_corrupt_gzip(status, media_type)) as client:
        sessions = HostedBrowserSessionControlPlane(
            base_url=BASE_URL, credentials=_CREDENTIALS, client=client
        )
        with pytest.raises(BrowserProviderError) as failed:
            if operation == "navigate":
                await sessions.navigate("synthetic-lease", "https://example.org/")
            else:
                await sessions.close("synthetic-lease")

    # Unreadable, so neither a refusal nor a retryable outage can be read from it.
    assert failed.value.reason_code == "tool.browser.output_invalid"
    assert failed.value.retryable is False
    assert str(failed.value) == "tool.browser.output_invalid"


async def test_an_undecodable_profile_answer_is_invalid_output() -> None:
    async with httpx.AsyncClient(transport=_corrupt_gzip(200, "application/json")) as client:
        profiles = HostedBrowserProfileControlPlane(
            base_url=BASE_URL, credentials=_CREDENTIALS, client=client
        )
        with pytest.raises(BrowserProfileControlPlaneError) as failed:
            await profiles.provision(PROFILE_ID, principal(), ("https://example.org",))

    assert failed.value.reason == "browser_profile.control_plane_output_invalid"
    assert failed.value.retryable is False
