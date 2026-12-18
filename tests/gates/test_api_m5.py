"""Milestone 5 HTTP, streaming, authorization, and cancellation gates."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import itertools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi.routing import APIRoute
from pydantic import SecretStr

from agent_core.adapters.artifacts.local import LocalTrajectoryArtifactStore
from agent_core.adapters.live_events import InMemoryLiveEventBroadcaster
from agent_core.api import create_app
from agent_core.api.errors import (
    API_ERROR_STATUS,
    ERROR_CODE_STATUSES,
    ERROR_CODE_VOCABULARY,
    ERROR_STATUS_MAP,
    INTERNAL_ONLY_ERROR_TYPES,
    mapping_for,
)
from agent_core.api.sse import encode_sse, heartbeat
from agent_core.bootstrap import Composition, build
from agent_core.config import AuthMode, DeploymentMode, SandboxMechanism, Settings
from agent_core.domain import errors as domain_errors
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import (
    ApprovalRequest,
    ApprovalResolutionType,
    ApprovalStatus,
)
from agent_core.domain.events import EventEnvelope, NewEvent
from agent_core.domain.messages import (
    FakeModelScript,
    ScriptedToolCall,
    ScriptedTurn,
    StopReason,
)
from agent_core.domain.policies import (
    ActionKind,
    PolicyDecision,
    PolicyDecisionType,
    RiskLevel,
    TrustLevel,
)
from agent_core.domain.runs import Run, RunStatus
from agent_core.domain.tools import (
    ALLOWED_TOOL_TRANSITIONS,
    ToolExecutionContext,
    ToolInvocationStatus,
    ToolResult,
)
from agent_core.domain.trajectory import ArtifactRef, TrajectoryExport
from agent_core.domain.views import PersistedStreamFrame, TextContentBlock, TransientStreamFrame
from agent_core.policy.scopes import PLATFORM_SCOPES
from agent_core.tools.demo_external_write import DemoExternalWriteTool

ROOT = Path(__file__).resolve().parents[2]
CLIENT = ("127.0.0.1", 43100)


def _settings(tmp_path: Path, *, auth_mode: AuthMode = AuthMode.DEV) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://unused/agent",
        deployment_mode=DeploymentMode.DEVELOPMENT,
        auth_mode=auth_mode,
        auth_token=SecretStr("test-bearer-token") if auth_mode is AuthMode.TOKEN else None,
        sandbox=(
            SandboxMechanism.MICROVM if auth_mode is AuthMode.TOKEN else SandboxMechanism.FAKE
        ),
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
async def _composition(
    tmp_path: Path,
    *,
    auth_mode: AuthMode = AuthMode.DEV,
    script: FakeModelScript | None = None,
) -> Any:
    composition_settings = _settings(tmp_path, auth_mode=AuthMode.DEV)
    async with build(
        settings=composition_settings,
        sequential_ids=True,
        script=script,
    ) as composition:
        yield replace(composition, settings=_settings(tmp_path, auth_mode=auth_mode))


@asynccontextmanager
async def _client(
    composition: Composition,
    *,
    principal: Principal | None = None,
    client_address: tuple[str, int] = CLIENT,
) -> Any:
    app = create_app(
        composition.services,
        composition.settings,
        principal or composition.principal,
        composition.new_request_id,
        composition.readiness_probe,
    )
    transport = httpx.ASGITransport(
        app=app,
        client=client_address,
        raise_app_exceptions=False,
    )
    base_url = (
        "http://localhost"
        if composition.settings.auth_mode is AuthMode.DEV
        else "http://agent.test"
    )
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        yield client


async def _create_session(client: httpx.AsyncClient) -> UUID:
    response = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


async def _create_resources(
    composition: Composition, client: httpx.AsyncClient
) -> tuple[UUID, UUID, UUID, UUID]:
    session_id = await _create_session(client)
    submitted = await client.post(
        f"/v1/sessions/{session_id}/messages",
        json={"content": [{"type": "text", "text": "make resources"}]},
    )
    assert submitted.status_code == 202
    run_id = UUID(submitted.json()["run_id"])
    now = composition.clock.now()
    approval_id = UUID(int=9001)
    artifact_id = UUID(int=9002)
    approval = ApprovalRequest(
        id=approval_id,
        tenant_id=composition.principal.tenant_id,
        principal_id=composition.principal.principal_id,
        session_id=session_id,
        run_id=run_id,
        action_kind=ActionKind.TOOL_CALL,
        action_id=UUID(int=9003),
        status=ApprovalStatus.PENDING,
        action_summary="Review a fixture action.",
        tool_name="demo.external_write",
        arguments={"destination": "fixture"},
        normalized_arguments_hash="fixture-hash",
        required_scopes={"demo.write"},
        agent_version="1.0.0",
        risk=RiskLevel.HIGH,
        policy_reason="External writes require approval.",
        policy_decision=PolicyDecision(
            decision=PolicyDecisionType.REQUIRE_APPROVAL,
            reason_code="fixture.approval",
            explanation="External writes require approval.",
            policy_version=composition.ruleset.policy_version,
        ),
        policy_version=composition.ruleset.policy_version,
        expires_at=now + timedelta(hours=1),
        created_at=now,
    )
    content = b"<html>fixture</html>"
    artifact = ArtifactRef(
        id=artifact_id,
        tenant_id=composition.principal.tenant_id,
        principal_id=composition.principal.principal_id,
        session_id=session_id,
        run_id=run_id,
        name="fixture.html",
        media_type="text/html",
        storage_uri="pending",
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        trust=TrustLevel.EXTERNAL_UNTRUSTED,
        expires_at=now + timedelta(hours=1),
        created_at=now,
    )
    store = LocalTrajectoryArtifactStore(composition.settings.artifact_root)
    artifact = await store.write(artifact, content)
    export = TrajectoryExport(
        export_id=UUID(int=9004),
        tenant_id=artifact.tenant_id,
        principal_id=artifact.principal_id,
        run_id=run_id,
        artifact=artifact,
        builder_version="test",
        ruleset_version="test",
        created_at=now,
    )
    async with composition.uow_factory() as uow:
        await uow.approvals.create(approval)
        await uow.trajectory_exports.create(export)
    return session_id, run_id, approval_id, artifact_id


@pytest.mark.parametrize(
    "metadata",
    [{"schedule_id": str(UUID(int=411))}, {"run_kind": "delegated"}],
    ids=["scheduler_owned", "delegation_owned"],
)
async def test_public_session_creation_rejects_scheduler_and_delegation_owned_metadata(
    tmp_path: Path, metadata: dict[str, str]
) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        response = await client.post(
            "/v1/sessions",
            json={"agent_id": "general", "metadata": metadata},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


async def test_error_code_vocabulary_is_closed(tmp_path: Path) -> None:
    """Every emitted API error belongs to the documented public vocabulary."""
    expected = {
        "authentication_error",
        "authorization_error",
        "not_found",
        "conflict",
        "invalid_state_transition",
        "tool_not_found",
        "tool_validation_error",
        "tool_policy_denied",
        "approval_required",
        "approval_denied",
        "approval_expired",
        "budget_exceeded",
        "deadline_exceeded",
        "run_deadline_exceeded",
        "run_cancelled",
        "context_overflow",
        "tool_loop_detected",
        "model_transient_error",
        "model_permanent_error",
        "model_protocol_error",
        "tool_timeout",
        "tool_execution_error",
        "tool_result_invalid",
        "sandbox_provision_error",
        "sandbox_execution_error",
        "artifact_storage_error",
        "concurrency_conflict",
        "schedule_validation_error",
        "device_validation_error",
        "device_ingest_error",
        "device_channel_unavailable",
        "malformed_request",
        "validation_error",  # M32 operation routes; ADR-0169's additive vocabulary.
        "mcp_server_unavailable",  # ADR-0255 owner-added MCP servers.
        "mcp_sign_in_unsupported",
        "integration_key_unavailable",  # ADR-0275 wrong-key/tamper refusal.
        "email_image_unavailable",  # ADR-0304 owner-requested image rendering.
        "unsupported_media_type",
        "payload_too_large",
        "rate_limited",
        "internal_error",
    }
    assert expected == ERROR_CODE_VOCABULARY
    assert set(API_ERROR_STATUS) <= expected

    missing = UUID(int=987654)
    error_requests: list[tuple[str, str, dict[str, object] | None]] = [
        ("POST", "/v1/sessions", {}),
        ("GET", "/v1/sessions?cursor=malformed", None),
        ("GET", f"/v1/sessions/{missing}", None),
        ("GET", f"/v1/sessions/{missing}/messages", None),
        ("DELETE", f"/v1/sessions/{missing}", None),
        (
            "POST",
            f"/v1/sessions/{missing}/messages",
            {"content": [{"type": "text", "text": "missing"}]},
        ),
        ("GET", f"/v1/runs/{missing}", None),
        ("GET", f"/v1/runs/{missing}/events", None),
        ("POST", f"/v1/runs/{missing}/cancel", {}),
        (
            "POST",
            f"/v1/runs/{missing}/input",
            {"content": [{"type": "text", "text": "missing"}]},
        ),
        ("GET", "/v1/approvals?limit=0", None),
        ("GET", f"/v1/approvals/{missing}", None),
        (
            "POST",
            f"/v1/approvals/{missing}/resolve",
            {"decision": "approve_once"},
        ),
        ("GET", f"/v1/artifacts/{missing}", None),
        ("GET", f"/v1/artifacts/{missing}/content", None),
    ]
    async with (
        _composition(tmp_path, auth_mode=AuthMode.TOKEN) as composition,
        _client(composition) as client,
    ):
        for method, path, body in error_requests:
            response = await client.request(
                method,
                path,
                json=body,
                headers={"Authorization": "Bearer test-bearer-token"},
            )
            assert response.status_code >= 400, (method, path, response.text)
            code = response.json()["error"]["code"]
            assert code in ERROR_CODE_VOCABULARY
            assert response.status_code in ERROR_CODE_STATUSES[code]


def test_error_status_map_is_total_over_the_public_taxonomy() -> None:
    public_types = {
        domain_errors.AuthenticationError,
        domain_errors.AuthorizationError,
        domain_errors.NotFoundError,
        domain_errors.ConflictError,
        domain_errors.InvalidStateTransition,
        domain_errors.ToolNotFoundError,
        domain_errors.ToolValidationError,
        domain_errors.ToolPolicyDenied,
        domain_errors.ApprovalRequired,
        domain_errors.ApprovalDenied,
        domain_errors.ApprovalExpired,
        domain_errors.BudgetExceeded,
        domain_errors.DeadlineExceeded,
        domain_errors.RunDeadlineExceeded,
        domain_errors.RunCancelled,
        domain_errors.ContextOverflow,
        domain_errors.ToolLoopDetected,
        domain_errors.ModelTransientError,
        domain_errors.ModelPermanentError,
        domain_errors.ModelProtocolError,
        domain_errors.ToolTimeoutError,
        domain_errors.ToolExecutionError,
        domain_errors.ToolResultValidationError,
        domain_errors.SandboxProvisionError,
        domain_errors.SandboxExecutionError,
        domain_errors.ArtifactStorageError,
        domain_errors.ConcurrencyConflict,
        domain_errors.ScheduleValidationError,
        domain_errors.DeviceValidationError,
        domain_errors.DeviceIngestError,
        domain_errors.DeviceChannelUnavailable,
    }
    assert public_types <= set(ERROR_STATUS_MAP)
    assert INTERNAL_ONLY_ERROR_TYPES.isdisjoint(ERROR_STATUS_MAP)
    assert mapping_for(RuntimeError("unknown")).code == "internal_error"
    assert mapping_for(RuntimeError("unknown")).status == 500
    assert ERROR_CODE_STATUSES["device_ingest_error"] == frozenset({409, 422, 429})


def test_api_handlers_never_bind_a_request_tenant() -> None:
    tree = ast.parse((ROOT / "src/agent_core/api/app.py").read_text(encoding="utf-8"))
    handlers = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr in {"delete", "get", "post"}
            for decorator in node.decorator_list
        )
    ]
    assert handlers
    request_models = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and any(isinstance(base, ast.Name) and base.id == "BaseModel" for base in node.bases)
    ]
    assert request_models
    for boundary in [*handlers, *request_models]:
        tenant_references: list[str] = []
        for node in ast.walk(boundary):
            if isinstance(node, ast.arg) and "tenant" in node.arg.lower():
                tenant_references.append(node.arg)
            elif isinstance(node, ast.Name) and "tenant" in node.id.lower():
                tenant_references.append(node.id)
            elif isinstance(node, ast.Attribute) and "tenant" in node.attr.lower():
                tenant_references.append(node.attr)
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "tenant" in node.value.lower()
            ):
                tenant_references.append(node.value)
        assert tenant_references == [], (boundary.name, tenant_references)


async def test_every_route_declares_exactly_one_scope_except_health(tmp_path: Path) -> None:
    async with _composition(tmp_path) as composition:
        app = create_app(
            composition.services,
            composition.settings,
            composition.principal,
            composition.new_request_id,
            composition.readiness_probe,
        )
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    assert len(routes) == 33  # ADR-0251: the open website offer.
    for route in routes:
        declared = (route.openapi_extra or {}).get("required_scope")
        if route.path in {"/health/live", "/health/ready"}:
            assert declared is None
        else:
            assert isinstance(declared, str)
            assert declared in PLATFORM_SCOPES


def _every_router_settings() -> Settings:
    """Mount every flag-gated router the in-memory composition can build."""
    import json

    from agent_core.config import BrowserProviderKind
    from tests.gates.test_call_m27 import call_configuration
    from tests.gates.test_email_m18 import _email_settings

    email = _email_settings()
    bland = SecretStr(
        json.dumps(
            {"api_key": "fixture-key-12345", "configuration": call_configuration().model_dump()}
        )
    )
    return replace(
        email,
        email_mode_enabled=True,
        email_unsubscribe_enabled=True,
        people_enabled=True,
        schedule_api_enabled=True,
        schedule_worker_enabled=True,
        notification_api_enabled=True,
        notification_dispatch_enabled=True,
        memory_api_enabled=True,
        persona_api_enabled=True,
        thread_folders_api_enabled=True,
        delegation_enabled=True,
        device_channel_enabled=True,
        device_sms_enabled=True,
        surface_api_enabled=True,
        surface_worker_enabled=True,
        call_enabled=True,
        call_configuration=call_configuration(),
        attachment_uploads_enabled=True,
        trajectory_export_enabled=True,
        browser_provider=BrowserProviderKind.HOSTED,
        browser_profile_service_url="https://profiles.example.test",
        browser_task_grants_enabled=True,
        cockpit_enabled=True,
        credentials={
            **email.credentials,
            "bland_read": bland,
            "bland_call": bland,
            "browser_profile_control_plane": SecretStr("fixture-control-plane"),
        },
    )


async def test_every_route_enforces_the_scope_it_declares() -> None:
    """A principal holding every scope but a route's declared one is refused with 403.

    The declaration test above reads `required_scope` metadata; this one sends
    the request, so a route that declares one scope and checks another, or
    forgets to check at all, fails here. Authorization precedes validation, so
    an empty body never masks the refusal.
    """

    owner = Principal(
        tenant_id="local", principal_id="local-user", roles={"user"}, scopes=set(PLATFORM_SCOPES)
    )
    async with build(
        settings=_every_router_settings(), storage="memory", principal=owner
    ) as composition:
        app = create_app(
            composition.services,
            composition.settings,
            owner,
            composition.new_request_id,
            composition.readiness_probe,
        )
        routes = [
            nested
            for route in app.routes
            for nested in (
                route.original_router.routes if hasattr(route, "original_router") else (route,)
            )
            if isinstance(nested, APIRoute)
        ]
        by_scope: dict[str, list[tuple[str, str]]] = {}
        for route in routes:
            if route.path in {"/health/live", "/health/ready"}:
                continue
            scope = (route.openapi_extra or {}).get("required_scope")
            assert scope in PLATFORM_SCOPES, (route.path, scope)
            path = route.path
            for name in route.param_convertors:
                path = path.replace("{" + name + "}", str(UUID(int=1)))
            for method in sorted((route.methods or set()) - {"HEAD"}):
                by_scope.setdefault(scope, []).append((method, path))
        assert {path.split("/")[2] for pairs in by_scope.values() for _, path in pairs} >= {
            "approvals",
            "artifacts",
            "browser-profiles",
            "browser-task-grants",
            "calls",
            "cockpit",
            "devices",
            "email",
            "folders",
            "memories",
            "notifications",
            "people",
            "persona",
            "runs",
            "schedules",
            "sessions",
            "settings",
            "surfaces",
        }, "a router this gate should cover is no longer mounted"

        mismatched: list[tuple[str, str, str, int]] = []
        for scope, requests in by_scope.items():
            lacking = create_app(
                composition.services,
                composition.settings,
                owner.model_copy(update={"scopes": set(PLATFORM_SCOPES) - {scope}}),
                composition.new_request_id,
                composition.readiness_probe,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=lacking, client=CLIENT, raise_app_exceptions=False
                ),
                base_url="http://localhost",
            ) as client:
                for method, path in requests:
                    body: dict[str, object] | None = (
                        {} if method in {"POST", "PUT", "PATCH"} else None
                    )
                    response = await client.request(method, path, json=body)
                    if response.status_code != 403:
                        mismatched.append((method, path, scope, response.status_code))
    assert mismatched == []


async def test_health_probes_report_the_active_release_without_changing_bodies(
    tmp_path: Path,
) -> None:
    async with _composition(tmp_path) as composition:
        released = replace(
            composition,
            settings=replace(composition.settings, release_id="20260810-152233-abcdef0"),
        )
        async with _client(released) as client:
            live = await client.get("/health/live")
            ready = await client.get("/health/ready")

    assert live.json() == {"status": "ok"}
    assert ready.json() == {"status": "ready"}
    assert live.headers["X-Veetbot-Release"] == "20260810-152233-abcdef0"
    assert ready.headers["X-Veetbot-Release"] == "20260810-152233-abcdef0"


async def test_cross_tenant_resource_routes_return_404(tmp_path: Path) -> None:
    async with _composition(tmp_path) as composition:
        async with _client(composition) as owner:
            session_id, run_id, approval_id, artifact_id = await _create_resources(
                composition, owner
            )
        foreign = Principal(
            tenant_id="other-tenant",
            principal_id="other-principal",
            roles={"user"},
            scopes=set(PLATFORM_SCOPES),
        )
        async with _client(composition, principal=foreign) as client:
            requests = [
                ("GET", f"/v1/sessions/{session_id}", None),
                ("GET", f"/v1/sessions/{session_id}/messages", None),
                ("DELETE", f"/v1/sessions/{session_id}", None),
                (
                    "POST",
                    f"/v1/sessions/{session_id}/messages",
                    {"content": [{"type": "text", "text": "hidden"}]},
                ),
                ("GET", f"/v1/runs/{run_id}", None),
                ("GET", f"/v1/runs/{run_id}/events", None),
                ("POST", f"/v1/runs/{run_id}/cancel", None),
                (
                    "POST",
                    f"/v1/runs/{run_id}/input",
                    {"content": [{"type": "text", "text": "hidden"}]},
                ),
                ("GET", f"/v1/approvals?run_id={run_id}", None),
                ("GET", f"/v1/approvals/{approval_id}", None),
                (
                    "POST",
                    f"/v1/approvals/{approval_id}/resolve",
                    {"decision": "deny"},
                ),
                ("GET", f"/v1/artifacts/{artifact_id}", None),
                ("GET", f"/v1/artifacts/{artifact_id}/content", None),
            ]
            for method, path, body in requests:
                response = await client.request(method, path, json=body)
                assert response.status_code == 404, (method, path, response.text)
                assert response.json()["error"]["code"] == "not_found"


async def test_session_index_and_delete_are_authoritative_and_idempotent(
    tmp_path: Path,
) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        first = await _create_session(client)
        second, run_id, approval_id, artifact_id = await _create_resources(composition, client)

        first_page = await client.get("/v1/sessions?limit=1")
        assert first_page.status_code == 200
        assert len(first_page.json()["items"]) == 1
        cursor = first_page.json()["next_cursor"]
        assert cursor is not None
        invalid_cursor = await client.get(
            "/v1/sessions", params={"limit": 1, "cursor": f"{cursor}!"}
        )
        assert invalid_cursor.status_code == 400
        second_page = await client.get("/v1/sessions", params={"limit": 1, "cursor": cursor})
        assert second_page.status_code == 200
        listed = {
            UUID(first_page.json()["items"][0]["id"]),
            UUID(second_page.json()["items"][0]["id"]),
        }
        assert listed == {first, second}
        full_index = await client.get("/v1/sessions")
        indexed = {UUID(row["id"]): row for row in full_index.json()["items"]}
        assert indexed[second]["last_run_id"] == str(run_id)
        assert indexed[second]["title"] == "make resources"

        deleted = await client.delete(f"/v1/sessions/{second}")
        assert deleted.status_code == 204
        assert (await client.delete(f"/v1/sessions/{second}")).status_code == 204

        remaining = await client.get("/v1/sessions")
        assert [UUID(row["id"]) for row in remaining.json()["items"]] == [first]
        for path in (
            f"/v1/sessions/{second}",
            f"/v1/runs/{run_id}",
            f"/v1/approvals/{approval_id}",
            f"/v1/artifacts/{artifact_id}",
        ):
            response = await client.get(path)
            assert response.status_code == 404, (path, response.text)
        assert not list(composition.settings.artifact_root.rglob(f"*{artifact_id}*"))


async def test_session_message_history_is_complete_paginated_and_validated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        session_id = await _create_session(client)
        events: list[tuple[str, dict[str, object]]] = [
            ("user.message.created", {"content": [{"kind": "text", "text": "First"}]}),
            ("run.queued", {"run_id": str(UUID(int=100))}),
            (
                "assistant.message.completed",
                {"message": {"kind": "assistant", "content": [{"kind": "text", "text": "One"}]}},
            ),
            ("user.message.created", {"content": [{"kind": "text", "text": "Second"}]}),
            ("run.queued", {"run_id": str(UUID(int=101))}),
            (
                "assistant.message.completed",
                {"message": {"kind": "assistant", "content": [{"kind": "text", "text": "Two"}]}},
            ),
        ]
        async with composition.uow_factory() as uow:
            for event_type, payload in events:
                await uow.events.append(
                    NewEvent(
                        session_id=session_id,
                        run_id=None,
                        event_type=event_type,
                        actor_type="test",
                        actor_id=composition.principal.principal_id,
                        payload=payload,
                    )
                )
            event_repository = uow.events

        async def reject_unfiltered_scan(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise AssertionError("transcript loading must use the filtered event query")

        monkeypatch.setattr(event_repository, "list_after", reject_unfiltered_scan)

        cursor: str | None = None
        messages: list[dict[str, object]] = []
        while True:
            response = await client.get(
                f"/v1/sessions/{session_id}/messages",
                params={"limit": 2, **({"cursor": cursor} if cursor is not None else {})},
            )
            assert response.status_code == 200, response.text
            page = response.json()
            messages.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break

        assert [(row["sequence"], row["role"], row["content"]) for row in messages] == [
            (2, "user", [{"type": "text", "text": "First"}]),
            (4, "assistant", [{"type": "text", "text": "One"}]),
            (5, "user", [{"type": "text", "text": "Second"}]),
            (7, "assistant", [{"type": "text", "text": "Two"}]),
        ]

        malformed = await client.get(
            f"/v1/sessions/{session_id}/messages",
            params={"cursor": "not-a-cursor"},
        )
        assert malformed.status_code == 400
        assert malformed.json()["error"]["code"] == "malformed_request"

        without_session_read = Principal(
            tenant_id=composition.principal.tenant_id,
            principal_id=composition.principal.principal_id,
            roles=set(composition.principal.roles),
            scopes=set(composition.principal.scopes) - {"session.read"},
        )
        async with _client(
            composition,
            principal=without_session_read,
            client_address=("127.0.0.1", 43107),
        ) as unauthorized:
            forbidden = await unauthorized.get(f"/v1/sessions/{session_id}/messages")
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "authorization_error"


async def test_only_the_first_top_level_message_can_supply_a_session_title(
    tmp_path: Path,
) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        session_id = await _create_session(client)
        first = await client.post(
            f"/v1/sessions/{session_id}/messages",
            json={"content": [{"type": "text", "text": "   "}]},
        )
        assert first.status_code == 202, first.text

        later = await client.post(
            f"/v1/sessions/{session_id}/messages",
            json={"content": [{"type": "text", "text": "Do not use this later text"}]},
        )
        assert later.status_code == 202, later.text

        session = await client.get(f"/v1/sessions/{session_id}")
        assert session.json()["title"] is None


def test_transient_sse_frames_and_heartbeats_have_no_id() -> None:
    for frame in (
        TransientStreamFrame(event="message.delta", data={"text": "part"}),
        TransientStreamFrame(event="reasoning.delta", data={"text": "summary"}),
        TransientStreamFrame(event="stream.overflow", data={"last_sequence": 812}),
    ):
        rendered = encode_sse(frame)
        assert b"\nid:" not in b"\n" + rendered
        assert not rendered.startswith(b"id:")
    assert b"id:" not in heartbeat()


async def test_persisted_replay_is_gapless_duplicate_free_with_session_gaps(
    tmp_path: Path,
) -> None:
    """Reconnect replays each durable run event once across unrelated session sequences."""
    async with _composition(tmp_path) as composition:
        principal = composition.principal
        session = await composition.services.sessions.create(principal, "general", {})
        result = await composition.services.runs.submit(
            principal,
            session.id,
            [TextContentBlock(text="replay")],
            None,
            None,
        )
        async with composition.uow_factory() as uow:
            await asyncio.gather(
                uow.events.append(
                    NewEvent(
                        session_id=session.id,
                        run_id=None,
                        event_type="session.noise.one",
                        actor_type="test",
                    )
                ),
                uow.events.append(
                    NewEvent(
                        session_id=session.id,
                        run_id=result.run_id,
                        event_type="run.replay.one",
                        actor_type="test",
                    )
                ),
            )
            await uow.events.append(
                NewEvent(
                    session_id=session.id,
                    run_id=None,
                    event_type="session.noise.two",
                    actor_type="test",
                )
            )
            await uow.events.append(
                NewEvent(
                    session_id=session.id,
                    run_id=result.run_id,
                    event_type="run.replay.two",
                    actor_type="test",
                )
            )
            expected = [
                event.sequence
                for event in await uow.events.list_after(session.id, 0, principal)
                if event.run_id == result.run_id
            ]
        first_stream = composition.services.runs.stream(principal, result.run_id, None)
        first = await anext(first_stream)
        second = await anext(first_stream)
        await first_stream.aclose()
        received = [first.sequence, second.sequence]
        async for frame in composition.services.runs.stream(
            principal, result.run_id, second.sequence
        ):
            assert isinstance(frame, PersistedStreamFrame)
            received.append(frame.sequence)
        assert received == expected
        assert len(received) == len(set(received))
        assert any(right - left > 1 for left, right in itertools.pairwise(received))


@pytest.mark.parametrize("event_name", ["message.delta", "reasoning.delta", "usage.provisional"])
@pytest.mark.parametrize("answer_already_saved", [False, True])
async def test_saved_answer_supersedes_buffered_model_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event_name: str,
    answer_already_saved: bool,
) -> None:
    """Saving the final answer suppresses old fragments without dropping durable events."""
    async with _composition(tmp_path) as composition:
        principal = composition.principal
        session = await composition.services.sessions.create(principal, "general", {})
        service = composition.services.runs
        result = await service.submit(
            principal, session.id, [TextContentBlock(text="answer once")], None, None
        )
        async with composition.uow_factory() as uow:
            completed = await uow.runs.get(result.run_id, principal)
            events = [
                event
                for event in await uow.events.list_after(session.id, 0, principal)
                if event.run_id == result.run_id
            ]
        answer_index = next(
            index
            for index, event in enumerate(events)
            if event.event_type == "assistant.message.completed"
        )
        split = answer_index + int(answer_already_saved)
        # Reproduce the read between saving the answer and finalizing the run.
        # A previously published model fragment is still in the live queue.
        read_events = AsyncMock(
            side_effect=[
                (completed.model_copy(update={"status": RunStatus.RUNNING}), events[:split]),
                (completed, events[split:]),
            ]
        )
        broadcaster = InMemoryLiveEventBroadcaster()
        monkeypatch.setattr(service, "_events_after", read_events)
        monkeypatch.setattr(service, "_live_events", broadcaster)
        stream = service.stream(principal, result.run_id, None)
        first = await anext(stream)
        await broadcaster.publish(session.id, result.run_id, event_name, {"text": "old"})
        frames = [first, *[frame async for frame in stream]]

        assert [frame.event for frame in frames if isinstance(frame, TransientStreamFrame)] == (
            [] if answer_already_saved else [event_name]
        )
        assert [frame.sequence for frame in frames if isinstance(frame, PersistedStreamFrame)] == [
            event.sequence for event in events
        ]
        assert sum(frame.event == "run.completed" for frame in frames) == 1


@pytest.mark.parametrize("event_name", ["message.delta", "reasoning.delta", "usage.provisional"])
@pytest.mark.parametrize("cursor_offset", [0, 1], ids=("at-answer", "after-answer"))
@pytest.mark.parametrize(
    "answer_order",
    ["requested", "earlier", "later"],
    ids=("completed-answer", "prior-run-answer", "later-run-answer"),
)
async def test_reconnect_restores_only_the_requested_runs_completed_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event_name: str,
    cursor_offset: int,
    answer_order: str,
) -> None:
    """The replay cursor retains answer supersession without hiding another run's output."""
    script = FakeModelScript(
        turns=[ScriptedTurn(text="First answer"), ScriptedTurn(text="Next answer")]
    )
    async with _composition(tmp_path, script=script) as composition:
        principal = composition.principal
        session = await composition.services.sessions.create(principal, "general", {})
        service = composition.services.runs
        original = await service.submit(
            principal, session.id, [TextContentBlock(text="first answer")], None, None
        )
        next_run = (
            None
            if answer_order == "requested"
            else await service.submit(
                principal, session.id, [TextContentBlock(text="next answer")], None, None
            )
        )
        requested = next_run if answer_order == "earlier" else original
        cursor_run = next_run if answer_order == "later" else original
        assert requested is not None and cursor_run is not None
        async with composition.uow_factory() as uow:
            completed = await uow.runs.get(requested.run_id, principal)
            events = await uow.events.list_after(session.id, 0, principal)
        assert completed.status is RunStatus.COMPLETED
        answer = next(
            event
            for event in events
            if event.run_id == cursor_run.run_id
            and event.event_type == "assistant.message.completed"
        )
        cursor = answer.sequence + cursor_offset
        replay = [
            event
            for event in events
            if event.run_id == requested.run_id and event.sequence > cursor
        ]
        broadcaster = InMemoryLiveEventBroadcaster()
        calls = 0

        async def read_events(
            reader: Principal, run_id: UUID, sequence: int
        ) -> tuple[Run, list[EventEnvelope]]:
            """Deliver a delayed fragment while durable finalization is still pending."""
            nonlocal calls
            assert reader == principal and run_id == requested.run_id
            assert sequence == cursor
            calls += 1
            if calls == 1:
                await broadcaster.publish(session.id, run_id, event_name, {"text": "old"})
                return completed.model_copy(update={"status": RunStatus.RUNNING}), []
            return completed, replay

        monkeypatch.setattr(service, "_events_after", read_events)
        monkeypatch.setattr(service, "_live_events", broadcaster)
        async with asyncio.timeout(1):
            frames = [frame async for frame in service.stream(principal, requested.run_id, cursor)]
        assert [frame.event for frame in frames if isinstance(frame, TransientStreamFrame)] == (
            [event_name] if answer_order == "earlier" else []
        )
        assert [frame.sequence for frame in frames if isinstance(frame, PersistedStreamFrame)] == [
            event.sequence for event in replay
        ]
        assert calls == 2


async def test_submission_is_idempotent_and_reuse_conflicts(tmp_path: Path) -> None:
    """Repeated submissions reuse one run while changed payloads or sessions reject the key."""
    async with _composition(tmp_path) as composition, _client(composition) as client:
        session_id = await _create_session(client)
        path = f"/v1/sessions/{session_id}/messages"
        body = {"content": [{"type": "text", "text": "submit once"}]}
        headers = {"Idempotency-Key": "same-key"}
        first, second = await asyncio.gather(
            client.post(path, json=body, headers=headers),
            client.post(path, json=body, headers=headers),
        )
        assert {first.status_code, second.status_code} == {200, 202}
        assert first.json()["run_id"] == second.json()["run_id"]
        reused = await client.post(
            path,
            json={"content": [{"type": "text", "text": "different"}]},
            headers=headers,
        )
        assert reused.status_code == 409
        assert reused.json()["error"]["details"] == {"reason": "idempotency_key_reused"}

        other_session = await _create_session(client)
        reused_on_other_session = await client.post(
            f"/v1/sessions/{other_session}/messages",
            json=body,
            headers=headers,
        )
        assert reused_on_other_session.status_code == 409
        assert reused_on_other_session.json()["error"]["details"] == {
            "reason": "idempotency_key_reused"
        }


async def test_ask_user_suspends_and_input_resumes_the_same_run(tmp_path: Path) -> None:
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="conversation.ask_user",
                        arguments={"question": "Which region should I use?"},
                        call_id="ask-region",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="Using the EU region.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with (
        _composition(tmp_path, script=script) as composition,
        _client(composition) as client,
    ):
        session_id = await _create_session(client)
        submitted = await client.post(
            f"/v1/sessions/{session_id}/messages",
            json={"content": [{"type": "text", "text": "Choose a region."}]},
        )
        run_id = UUID(submitted.json()["run_id"])
        waiting = await client.get(f"/v1/runs/{run_id}")
        assert waiting.json()["status"] == "WAITING_FOR_USER"
        blocked_delete = await client.delete(f"/v1/sessions/{session_id}")
        assert blocked_delete.status_code == 409
        assert blocked_delete.json()["error"]["details"] == {
            "reason": "active_run_exists",
            "run_id": str(run_id),
        }
        events = await composition.runs.events(run_id)
        waiting_event = next(
            event for event in events if event.event_type == "run.waiting_for_user"
        )
        question_id = waiting_event.payload["question_id"]
        answered = await client.post(
            f"/v1/runs/{run_id}/input",
            json={
                "content": [{"type": "text", "text": "Use the EU region."}],
                "question_id": question_id,
            },
        )
        assert answered.status_code == 202
        assert answered.json()["run_id"] == str(run_id)
        completed = await client.get(f"/v1/runs/{run_id}")
        assert completed.json()["status"] == "COMPLETED"
        retried = await client.post(
            f"/v1/runs/{run_id}/input",
            json={
                "content": [{"type": "text", "text": "Use the EU region."}],
                "question_id": question_id,
            },
        )
        assert retried.status_code == 202
        assert retried.json()["run_id"] == str(run_id)


async def test_artifact_content_is_always_an_attachment(tmp_path: Path) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        _session, _run, _approval, first_artifact = await _create_resources(composition, client)
        first = await client.get(f"/v1/artifacts/{first_artifact}/content")
        assert first.status_code == 200
        assert first.headers["content-disposition"].startswith("attachment;")

        svg_session = await _create_session(client)
        svg_run_response = await client.post(
            f"/v1/sessions/{svg_session}/messages",
            json={"content": [{"type": "text", "text": "svg fixture"}]},
        )
        assert svg_run_response.status_code == 202
        svg_run_id = UUID(svg_run_response.json()["run_id"])
        now = composition.clock.now()
        svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
        artifact = ArtifactRef(
            id=UUID(int=9010),
            tenant_id=composition.principal.tenant_id,
            principal_id=composition.principal.principal_id,
            session_id=svg_session,
            run_id=svg_run_id,
            name="../résumé\uff02.svg",
            media_type="image/svg+xml",
            storage_uri="pending",
            sha256=hashlib.sha256(svg).hexdigest(),
            size_bytes=len(svg),
            trust=TrustLevel.EXTERNAL_UNTRUSTED,
            expires_at=now + timedelta(hours=1),
            created_at=now,
        )
        artifact = await LocalTrajectoryArtifactStore(composition.settings.artifact_root).write(
            artifact, svg
        )
        async with composition.uow_factory() as uow:
            await uow.trajectory_exports.create(
                TrajectoryExport(
                    export_id=UUID(int=9011),
                    tenant_id=artifact.tenant_id,
                    principal_id=artifact.principal_id,
                    run_id=svg_run_id,
                    artifact=artifact,
                    builder_version="test",
                    ruleset_version="test",
                    created_at=now,
                )
            )
        second = await client.get(f"/v1/artifacts/{artifact.id}/content")
        assert second.status_code == 200
        assert second.headers["content-disposition"].startswith("attachment;")
        assert 'filename=".._resume_.svg"' in second.headers["content-disposition"]
        assert (
            "filename*=UTF-8''.._r%C3%A9sum%C3%A9%EF%BC%82.svg"
            in second.headers["content-disposition"]
        )
        assert "../" not in second.headers["content-disposition"]
        cached = await client.get(
            f"/v1/artifacts/{artifact.id}/content",
            headers={"If-None-Match": f'W/"other", "{artifact.sha256}"'},
        )
        assert cached.status_code == 304


async def test_auth_request_ids_content_type_and_body_limits(tmp_path: Path) -> None:
    async with (
        _composition(tmp_path, auth_mode=AuthMode.TOKEN) as composition,
        _client(composition) as client,
    ):
        missing = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"
        wrong = await client.post(
            "/v1/sessions",
            json={"agent_id": "general", "metadata": {}},
            headers={"Authorization": "Bearer wrong"},
        )
        assert wrong.status_code == 401
        valid_request_id = "client-request_1"
        authenticated = await client.post(
            "/v1/sessions",
            json={"agent_id": "general", "metadata": {}},
            headers={
                "Authorization": "Bearer test-bearer-token",
                "X-Request-Id": valid_request_id,
            },
        )
        assert authenticated.status_code == 201
        assert authenticated.headers["x-request-id"] == valid_request_id
        invalid_id = await client.get("/health/live", headers={"X-Request-Id": "bad request id"})
        generated = UUID(invalid_id.headers["x-request-id"])
        assert generated.version == 7
        unsupported = await client.post(
            "/v1/sessions",
            content=b"{}",
            headers={
                "Authorization": "Bearer test-bearer-token",
                "Content-Type": "text/plain",
            },
        )
        assert unsupported.status_code == 415
        too_large = await client.post(
            "/v1/sessions",
            content=b"{}",
            headers={
                "Authorization": "Bearer test-bearer-token",
                "Content-Type": "application/json",
                "Content-Length": str(1024 * 1024 + 1),
            },
        )
        assert too_large.status_code == 413
        assert UUID(too_large.headers["x-request-id"]).version == 7

        async def oversized_chunks() -> AsyncIterator[bytes]:
            for _ in range(3):
                yield b" " * (512 * 1024)

        chunked = await client.post(
            "/v1/sessions",
            content=oversized_chunks(),
            headers={
                "Authorization": "Bearer test-bearer-token",
                "Content-Type": "application/json",
            },
        )
        assert chunked.status_code == 413, chunked.text
        assert chunked.json()["error"]["code"] == "payload_too_large"

        session_id = authenticated.json()["id"]
        oversized_key = await client.post(
            f"/v1/sessions/{session_id}/messages",
            json={"content": [{"type": "text", "text": "bounded"}]},
            headers={
                "Authorization": "Bearer test-bearer-token",
                "Idempotency-Key": "k" * 256,
            },
        )
        assert oversized_key.status_code == 400

        oversized_reason = await client.post(
            f"/v1/approvals/{UUID(int=1)}/resolve",
            json={"decision": "deny", "reason": "r" * 4097},
            headers={"Authorization": "Bearer test-bearer-token"},
        )
        assert oversized_reason.status_code == 400

        clamped_page = await client.get(
            "/v1/approvals?limit=100000",
            headers={"Authorization": "Bearer test-bearer-token"},
        )
        assert clamped_page.status_code == 200
        assert clamped_page.json() == {"items": [], "next_cursor": None}


async def test_dev_authentication_is_loopback_only(tmp_path: Path) -> None:
    async with (
        _composition(tmp_path) as composition,
        _client(composition, client_address=("203.0.113.4", 43100)) as client,
    ):
        response = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        assert response.status_code == 401

    async with _composition(tmp_path) as composition, _client(composition) as client:
        proxied = await client.post(
            "/v1/sessions",
            json={"agent_id": "general", "metadata": {}},
            headers={"X-Forwarded-For": "203.0.113.4"},
        )
        assert proxied.status_code == 401


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    "host_headers",
    [
        [],
        [("host", "example.test")],
        [("host", "localhost:invalid")],
        [("host", "localhost"), ("host", "localhost")],
    ],
)
async def test_dev_authentication_requires_one_local_authority(
    tmp_path: Path, method: str, host_headers: list[tuple[str, str]]
) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        request = client.build_request(
            method, "/v1/sessions", json={"agent_id": "general", "metadata": {}}
        )
        del request.headers["host"]
        request.headers = httpx.Headers([*request.headers.multi_items(), *host_headers])
        response = await client.send(request)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("authority", ["LOCALHOST:8000", "127.0.0.1", "[::1]:8000"])
async def test_dev_authentication_accepts_local_authorities(tmp_path: Path, authority: str) -> None:
    async with _composition(tmp_path) as composition, _client(composition) as client:
        response = await client.get("/v1/sessions", headers={"host": authority})
        assert response.status_code == 200


async def test_cancellation_cannot_mark_an_effect_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "CANCELLED" not in ToolInvocationStatus.__members__
    assert all(
        ToolInvocationStatus.__members__.get(status.value) is not None
        for status in ALLOWED_TOOL_TRANSITIONS[ToolInvocationStatus.RUNNING]
    )
    assert RunStatus.CANCELLED.value == "CANCELLED"

    effect_sent = asyncio.Event()
    release_effect = asyncio.Event()
    original_execute = DemoExternalWriteTool.execute

    async def slow_effect(
        tool: DemoExternalWriteTool,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        await context.mark_effect_sent()
        effect_sent.set()
        await release_effect.wait()
        return await original_execute(tool, arguments, context)

    monkeypatch.setattr(DemoExternalWriteTool, "execute", slow_effect)
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="demo.external_write",
                        arguments={"destination": "fixture", "content": "sent"},
                        call_id="cancel-after-effect",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )
    async with _composition(tmp_path, script=script) as composition:
        session = await composition.services.sessions.create(composition.principal, "general", {})
        submitted = await composition.services.runs.submit(
            composition.principal,
            session.id,
            [TextContentBlock(text="perform the approved effect")],
            None,
            None,
        )
        approval = (await composition.approvals.list_pending(run_id=submitted.run_id))[0]
        resume = asyncio.create_task(
            composition.services.approvals.resolve(
                composition.principal,
                approval.id,
                ApprovalResolutionType.APPROVE_ONCE,
                None,
            )
        )
        await asyncio.wait_for(effect_sent.wait(), timeout=2)
        try:
            cancellation = await composition.services.runs.cancel(
                composition.principal, submitted.run_id
            )
        finally:
            release_effect.set()
        await resume
        final = await composition.services.runs.get(composition.principal, submitted.run_id)
        async with composition.uow_factory() as uow:
            invocation = (
                await uow.invocations.list_for_run(submitted.run_id, composition.principal)
            )[0]

    assert cancellation.accepted
    assert final.status is RunStatus.CANCELLED
    assert invocation.effect_sent_at is not None
    assert invocation.status in {
        ToolInvocationStatus.SUCCEEDED,
        ToolInvocationStatus.UNCERTAIN,
    }


async def test_parked_input_keeps_valid_tool_pins_across_builder_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly available tool must not invalidate an unfinished run's exact roster."""
    import agent_core.context.planner as planner_module
    from agent_core.context.planner import EventContextPlanner

    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="conversation.ask_user",
                        arguments={"question": "Which region?"},
                        call_id="ask",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="Using EU.", stop_reason=StopReason.END_TURN),
        ]
    )
    async with _composition(tmp_path, script=script) as app, _client(app) as client:
        planner = app.executor._context_planner
        assert isinstance(planner, EventContextPlanner)
        registry = planner._registry
        live_specs = registry.specs_for_session
        with monkeypatch.context() as prior:
            prior.setattr(planner_module, "BUILDER_VERSION", "context-builder@14")
            prior.setattr(
                registry,
                "specs_for_session",
                lambda *args, **kwargs: [
                    spec
                    for spec in live_specs(*args, **kwargs)
                    if spec.name != "demo.external_write"
                ],
            )
            session_id = await _create_session(client)
            response = await client.post(
                f"/v1/sessions/{session_id}/messages",
                json={
                    "content": [{"type": "text", "text": "Choose a region."}],
                },
            )
        run_id = UUID(response.json()["run_id"])
        assert (await app.runs.get(run_id)).status is RunStatus.WAITING_FOR_USER
        before = await planner.current(session_id)
        assert before is not None and "demo.external_write" not in before.tool_names
        events = await app.runs.events(run_id)
        question = next(
            e.payload["question_id"] for e in events if e.event_type == "run.waiting_for_user"
        )
        answered = await client.post(
            f"/v1/runs/{run_id}/input",
            json={
                "content": [{"type": "text", "text": "EU"}],
                "question_id": question,
            },
        )
        assert answered.status_code == 202
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        assert await planner.current(session_id) == before
        async with app.uow_factory() as uow:
            stored_session = await uow.sessions.get(session_id, app.principal)
            configured_agent = await uow.agents.get_version(
                stored_session.agent_id, stored_session.agent_version
            )
        next_plan = await planner.plan(
            stored_session,
            configured_agent,
            app.principal,
            app.executor._resolved_model,
            refresh_authorization=True,
        )
        assert next_plan.epoch == before.epoch + 1
        assert "demo.external_write" in next_plan.tool_names
