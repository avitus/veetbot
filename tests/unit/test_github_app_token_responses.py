"""An installation token GitHub answers in an unreadable shape is "unavailable", and not kept.

`GitHubAppTokens` serves the widget repository, code proposals and the job
broker's read-only credential. Each of those treats
`WidgetRepositoryUnavailableError` as "retry later" (`agent_core.ports.cockpit`),
so a `201` whose body cannot be read as a token must raise that error rather
than a parser exception, must not echo the body that may hold a token, and must
leave nothing cached that a later call would send or trip over.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from agent_core.adapters.cockpit.github import GitHubAppTokens
from agent_core.adapters.determinism import FixedClock
from agent_core.ports.cockpit import WidgetRepositoryUnavailableError
from tests.contract.fake_github import APP_ID, INSTALLATION_ID, app_private_key

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
KEY = app_private_key()
ISSUED = "issued-installation-token"
GOOD = json.dumps({"token": ISSUED, "expires_at": "2026-10-24T13:00:00Z"}).encode()
EXPIRY = "2026-10-24T13:00:00Z"
UNREADABLE = [
    pytest.param(b"<html>gateway</html>", id="not-json"),
    pytest.param(json.dumps(["leaked-token-text"]).encode(), id="not-an-object"),
    pytest.param(json.dumps({"expires_at": EXPIRY}).encode(), id="no-token"),
    pytest.param(json.dumps({"token": None, "expires_at": EXPIRY}).encode(), id="null-token"),
    pytest.param(json.dumps({"token": "", "expires_at": EXPIRY}).encode(), id="empty-token"),
    pytest.param(json.dumps({"token": "leaked-token-text"}).encode(), id="no-expiry"),
    pytest.param(
        json.dumps({"token": "leaked-token-text", "expires_at": "soon"}).encode(),
        id="unparseable-expiry",
    ),
    pytest.param(
        json.dumps({"token": "leaked-token-text", "expires_at": "2026-10-24T13:00:00"}).encode(),
        id="expiry-without-a-zone",
    ),
]


def _tokens(bodies: list[bytes]) -> tuple[GitHubAppTokens, httpx.AsyncClient]:
    remaining = list(bodies)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, content=remaining.pop(0))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tokens = GitHubAppTokens(
        client,
        app_id=APP_ID,
        installation_id=INSTALLATION_ID,
        private_key_pem=KEY,
        clock=FixedClock(NOW),
    )
    return tokens, client


@pytest.mark.parametrize("unreadable", UNREADABLE)
async def test_an_unreadable_token_response_is_unavailable_and_not_cached(
    unreadable: bytes,
) -> None:
    tokens, client = _tokens([unreadable, GOOD])
    async with client:
        with pytest.raises(WidgetRepositoryUnavailableError) as refused:
            await tokens.token()
        # Neither the message nor a chained parser error repeats the response body.
        assert "leaked-token-text" not in str(refused.value)
        assert refused.value.__cause__ is None
        # Nothing from the unreadable answer is kept: the next call asks again.
        assert await tokens.token() == ISSUED
        # And the readable answer is cached until it nears its expiry.
        assert await tokens.token() == ISSUED
