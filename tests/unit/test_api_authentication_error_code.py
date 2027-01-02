"""A refused credential carries the documented code whatever the request's method.

The code vocabulary of `docs/plan/http-api-and-streaming.md` is closed and names
`authentication_error` for a missing, malformed or non-matching credential. The
request middleware authenticates body-carrying requests before it reads them, so
it answers for itself and must use the same code the route handlers do.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import httpx
from pydantic import SecretStr

from agent_core.api import create_app
from agent_core.api.errors import ERROR_CODE_VOCABULARY
from agent_core.bootstrap import Composition, build
from agent_core.config import AuthMode, DeploymentMode, SandboxMechanism, Settings
from agent_core.policy.scopes import PLATFORM_SCOPES


def _settings(tmp_path: Path, auth_mode: AuthMode) -> Settings:
    token_mode = auth_mode is AuthMode.TOKEN
    return Settings(
        database_url="postgresql+asyncpg://unused/agent",
        deployment_mode=DeploymentMode.DEVELOPMENT,
        auth_mode=auth_mode,
        auth_token=SecretStr("test-bearer-token") if token_mode else None,
        sandbox=SandboxMechanism.MICROVM if token_mode else SandboxMechanism.FAKE,
        config_dir=None,
        credentials=MappingProxyType({}),
        interpolation=MappingProxyType({"OPENAI_MODEL": ""}),
        artifact_root=tmp_path / "artifacts",
        auth_tenant_id="local",
        auth_principal_id="local-user",
        auth_roles=frozenset({"user"}),
        auth_scopes=PLATFORM_SCOPES,
    )


@asynccontextmanager
async def _token_mode_client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async with build(settings=_settings(tmp_path, AuthMode.DEV), sequential_ids=True) as built:
        composition: Composition = replace(built, settings=_settings(tmp_path, AuthMode.TOKEN))
        app = create_app(
            composition.services,
            composition.settings,
            composition.principal,
            composition.new_request_id,
            composition.readiness_probe,
        )
        transport = httpx.ASGITransport(
            app=app, client=("127.0.0.1", 43100), raise_app_exceptions=False
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://agent.test") as client:
            yield client


async def test_body_carrying_request_without_credentials_uses_the_closed_vocabulary(
    tmp_path: Path,
) -> None:
    async with _token_mode_client(tmp_path) as client:
        read = await client.get("/v1/sessions")
        write = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})

    for response in (read, write):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        error = response.json()["error"]
        assert error["code"] in ERROR_CODE_VOCABULARY
        assert error["code"] == "authentication_error"
        assert error["details"] == {}
        assert error["request_id"] == response.headers["x-request-id"]
