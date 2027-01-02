"""The HTTP boundary answers every failure with the documented envelope.

`docs/plan/http-api-and-streaming.md` fixes two things these tests pin: a failure
outside the code table is `internal_error` whose only handle is the request id
(so it must be logged and must not carry exception text), and `/health/ready`
answers `ready` or `not_ready` and nothing else.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import MappingProxyType
from uuid import UUID

import httpx
import pytest

from agent_core.api import create_app
from agent_core.bootstrap import Composition, build
from agent_core.config import AuthMode, DeploymentMode, SandboxMechanism, Settings
from agent_core.domain.errors import DatabaseCapacityError, ExportStateError
from agent_core.policy.scopes import PLATFORM_SCOPES

CLIENT = ("127.0.0.1", 43100)
INTERNAL_MESSAGE = "An internal error prevented the request from completing."
PRIVATE_TEXT = "PostgreSQL connection capacity exhausted on db-7.internal:5432"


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


def _client(
    composition: Composition, readiness_probe: Callable[[], Awaitable[bool]] | None = None
) -> httpx.AsyncClient:
    app = create_app(
        composition.services,
        composition.settings,
        composition.principal,
        composition.new_request_id,
        readiness_probe or composition.readiness_probe,
    )
    transport = httpx.ASGITransport(app=app, client=CLIENT, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://localhost")


@pytest.mark.parametrize(
    "failure",
    [DatabaseCapacityError(PRIVATE_TEXT), ExportStateError(PRIVATE_TEXT)],
    ids=["database-capacity", "export-state"],
)
async def test_domain_failure_outside_the_code_table_is_logged_and_content_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    async with build(settings=_settings(tmp_path), sequential_ids=True) as composition:

        async def unavailable(*args: object, **kwargs: object) -> object:
            del args, kwargs
            raise failure

        monkeypatch.setattr(composition.services.sessions, "get", unavailable)
        with caplog.at_level(logging.ERROR, logger="agent_core.api.app"):
            async with _client(composition) as client:
                response = await client.get(
                    f"/v1/sessions/{UUID(int=7)}", headers={"X-Request-Id": "support-handle-1"}
                )

    assert response.status_code == 500
    assert response.json() == {
        "error": {
            "code": "internal_error",
            "message": INTERNAL_MESSAGE,
            "details": {},
            "request_id": "support-handle-1",
        }
    }
    assert PRIVATE_TEXT not in response.text
    # The request id is the only handle support has, so the server log must carry it.
    records = [record for record in caplog.records if record.msg == "api_request_failed"]
    assert len(records) == 1
    assert getattr(records[0], "request_id", None) == "support-handle-1"
    assert getattr(records[0], "error_class", None) == type(failure).__name__


async def test_readiness_answers_not_ready_when_the_probe_itself_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken_probe() -> bool:
        raise ConnectionRefusedError(PRIVATE_TEXT)

    async with build(settings=_settings(tmp_path), sequential_ids=True) as composition:
        with caplog.at_level(logging.WARNING, logger="agent_core.api.app"):
            async with _client(composition, readiness_probe=broken_probe) as client:
                response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}
    assert PRIVATE_TEXT not in response.text
    assert [record.msg for record in caplog.records] == ["readiness_probe_failed"]
    assert PRIVATE_TEXT not in caplog.text
