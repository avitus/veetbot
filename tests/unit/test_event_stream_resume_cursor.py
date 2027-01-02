"""A run stream's resume point is validated before its first byte.

`docs/plan/http-api-and-streaming.md` requires every check that can fail to
happen before the first byte of an event stream: once framing begins the status
is already 200. Event sequences are PostgreSQL BIGINT values, so a
`Last-Event-ID` beyond that range can only fail inside the stream's first query.
"""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from uuid import UUID

import httpx
import pytest

from agent_core.api import create_app
from agent_core.bootstrap import build
from agent_core.config import AuthMode, DeploymentMode, SandboxMechanism, Settings
from agent_core.policy.scopes import PLATFORM_SCOPES


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://unused/agent",
        deployment_mode=DeploymentMode.DEVELOPMENT,
        auth_mode=AuthMode.DEV,
        auth_token=None,
        sandbox=SandboxMechanism.FAKE,
        config_dir=None,
        credentials=MappingProxyType({}),
        interpolation=MappingProxyType({"OPENAI_MODEL": ""}),
        artifact_root=tmp_path / "artifacts",
        auth_tenant_id="local",
        auth_principal_id="local-user",
        auth_roles=frozenset({"user"}),
        auth_scopes=PLATFORM_SCOPES,
    )


@pytest.mark.parametrize(
    "last_event_id",
    [str(2**63), "9" * 40],
    ids=["one-past-bigint", "forty-digits"],
)
async def test_run_stream_refuses_a_resume_point_no_event_sequence_can_hold(
    tmp_path: Path, last_event_id: str
) -> None:
    async with build(settings=_settings(tmp_path), sequential_ids=True) as composition:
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
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await client.get(
                f"/v1/runs/{UUID(int=99)}/events", headers={"Last-Event-ID": last_event_id}
            )

    assert response.status_code == 400
    assert response.headers["content-type"] == "application/json"
    error = response.json()["error"]
    assert error["code"] == "malformed_request"
    assert error["message"] == "Last-Event-ID is out of range"
    assert error["details"] == {}
