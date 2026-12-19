"""Strict internal HTTP boundary for browser-profile lifecycle operations."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any, cast
from uuid import UUID

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent_core.browser_control_plane.handoff import (
    MAX_DEVICE_HANDOFF_BYTES,
    DeviceSessionHandoff,
)
from agent_core.browser_control_plane.progress import diagnosed_operation, progress_response
from agent_core.browser_control_plane.sessions import (
    CeremonyCapabilityRejected,
    DeviceHandoffInvalid,
    DeviceSessionRejected,
    HostedProfileSessionService,
    SurfaceOperation,
)
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAction,
    BrowserAuthenticationMode,
    BrowserDispatchConstraint,
    BrowserInteractiveEvent,
    BrowserObservationExpansion,
    BrowserProviderError,
    BrowserSnapshot,
)
from agent_core.domain.browser_diagnostics import (
    PROGRESS_MEDIA_TYPE,
    BrowserDiagnostics,
)
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_upload import MAX_BROWSER_UPLOAD_BODY_BYTES, BrowserImagePayload
from agent_core.domain.credentials import SecretValue
from agent_core.domain.errors import ConflictError
from agent_core.domain.media import MediaInputError
from agent_core.ports.browser_profiles import BrowserProfileControlPlane
from agent_core.ports.browser_sessions import BROWSER_INSTANCE_HEADER

MAX_PROFILE_SERVICE_BODY_BYTES = 64 * 1024
MAX_AUTHENTICATION_EVENT_BYTES = 8 * 1024
_LOGGER = logging.getLogger(__name__)
# A surface path exactly as the service issues it: the ceremony id in its
# canonical lowercase, hyphenated form. \Z, unlike $, admits no final newline.
_AUTHENTICATION_PATH = re.compile(
    r"/authentication/(?P<ceremony>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"(?:/(?P<operation>frame|events|handoff))?\Z"
)
_AUTHENTICATION_SCRIPT_PATH = "/authentication-surface.js"
# The largest body each authenticated surface operation accepts.
_OPERATION_BODY_BYTES = {
    "events": MAX_AUTHENTICATION_EVENT_BYTES,
    "handoff": MAX_DEVICE_HANDOFF_BYTES,
}
# Fixed messages for the handoff's verification outcomes (ADR-0128 section 2.3).
_HANDOFF_REJECTIONS = {
    "session_empty": "no session for this website was found",
    "session_signed_out": "the website showed this page signed out",
    "session_unconfirmed": "the website shows this page without signing in",
}


class _ProvisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    principal_id: str = Field(min_length=1, max_length=255)
    allowed_origins: tuple[str, ...] = Field(min_length=1, max_length=64)


class _LifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    principal_id: str = Field(min_length=1, max_length=255)
    provider_ref: str = Field(min_length=32, max_length=512)


class _AcquireRequest(_LifecycleRequest):
    run_id: UUID
    attempt_number: int = Field(ge=1)
    deadline_at: AwareDatetime
    acquisition_id: str | None = Field(default=None, min_length=32, max_length=128)
    # Sent only on a repeat of a named request: the instance token last heard
    # before the name was first sent (ADR-0387).
    issued_under: str | None = Field(default=None, min_length=1, max_length=64)


class _ReleaseAcquisitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acquisition_id: str = Field(min_length=32, max_length=128)
    # The lease the caller still uses, which the release must not close even
    # if this name has since joined it (ADR-0387).
    keep_lease_ref: str | None = Field(default=None, min_length=32, max_length=128)
    # When the caller first sent this name, so a restarted service can tell a
    # name an earlier instance may have held from one it never could have.
    issued_under: str | None = Field(default=None, min_length=1, max_length=64)


class _LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lease_ref: str = Field(min_length=32, max_length=128)


class _ObserveRequest(_LeaseRequest):
    expansion: BrowserObservationExpansion | None = None
    extraction: BrowserExtractionRequest | None = None

    @model_validator(mode="after")
    def one_read_mode(self) -> _ObserveRequest:
        if self.expansion is not None and self.extraction is not None:
            raise ValueError("observation modes are exclusive")
        return self


class _RenewRequest(_LeaseRequest):
    deadline_at: AwareDatetime


class _NavigateRequest(_LeaseRequest):
    url: str = Field(min_length=1, max_length=4096)


class _ActRequest(_LeaseRequest):
    action: BrowserAction
    sequence: int = Field(ge=1)
    # ADR-0129: a grant-authorized act carries what the grant allows; the
    # service and the runtime use it only to refuse.
    constraint: BrowserDispatchConstraint | None = None


class _UploadRequest(_LeaseRequest):
    action: BrowserAction
    sequence: int = Field(ge=1)
    image: BrowserImagePayload


class _BeginAuthenticationRequest(_LifecycleRequest):
    login_url: str = Field(min_length=1, max_length=4096)
    mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE


class _CeremonyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ceremony_id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    principal_id: str = Field(min_length=1, max_length=255)


def _error(
    status: int, code: str, message: str, *, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message}},
        headers=headers,
    )


class _ProfileServiceBoundary:
    """Authenticate and bound requests before FastAPI parses their bodies."""

    def __init__(
        self,
        app: ASGIApp,
        authorization: SecretValue,
        instance: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._app = app
        self._authorization = authorization.reveal()
        self._instance = instance

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Authenticate and bound service bodies while preserving disconnect delivery."""
        if scope["type"] != "http" or not (
            scope["method"] == "POST" and str(scope["path"]).startswith("/v1/")
        ):
            await self._app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope["headers"]}
        presented = headers.get(b"authorization", b"").decode("latin-1")
        expected = "Bearer " + self._authorization
        if not hmac.compare_digest(presented, expected):
            await _send_response(
                _error(
                    401,
                    "unauthorized",
                    "authentication required",
                    headers={"WWW-Authenticate": "Bearer"},
                ),
                scope,
                receive,
                send,
            )
            return
        media_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        if media_type != b"application/json":
            await _send_response(
                _error(415, "unsupported_media_type", "application/json required"),
                scope,
                receive,
                send,
            )
            return
        maximum = (
            MAX_BROWSER_UPLOAD_BODY_BYTES
            if scope["path"] == "/v1/browser-sessions:upload"
            else MAX_PROFILE_SERVICE_BODY_BYTES
        )
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                if int(raw_length) > maximum:
                    raise ValueError
            except ValueError:
                await _send_response(
                    _error(413, "payload_too_large", "request body too large"), scope, receive, send
                )
                return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > maximum:
                await _send_response(
                    _error(413, "payload_too_large", "request body too large"), scope, receive, send
                )
                return
            if not message.get("more_body", False):
                break
        delivered = False

        async def bounded_receive() -> Message:
            """Replay the bounded request body once, then expose actual disconnect messages."""
            nonlocal delivered
            if delivered:
                # Streaming responses must observe disconnects after consuming the body.
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        async def instance_send(message: Message) -> None:
            """Name the serving instance on every authenticated answer (ADR-0387)."""
            instance = self._instance()
            if message["type"] == "http.response.start" and instance is not None:
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (
                            BROWSER_INSTANCE_HEADER.lower().encode("latin-1"),
                            instance.encode("latin-1"),
                        ),
                    ],
                }
            await send(message)

        await self._app(scope, bounded_receive, instance_send)


class _AuthenticationSurfaceBoundary:
    """Bind direct surface requests to a live capability before body parsing."""

    def __init__(self, app: ASGIApp, sessions: HostedProfileSessionService) -> None:
        self._app = app
        self._sessions = sessions

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope["path"]).startswith("/authentication"):
            await self._app(scope, receive, send)
            return

        async def secured_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (
                            b"content-security-policy",
                            b"default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                            b"img-src blob:; connect-src 'self'; base-uri 'none'; "
                            b"form-action 'none'; frame-ancestors 'none'",
                        ),
                    ]
                )
                message = {**message, "headers": headers}
            await send(message)

        path = str(scope["path"])
        match = _AUTHENTICATION_PATH.fullmatch(path)
        if match is None and path != _AUTHENTICATION_SCRIPT_PATH:
            # Any other spelling, such as a decoded %0A after the operation or
            # an undashed id, would still reach FastAPI's looser routes and
            # have its body parsed before any capability check (ADR-0128 D5).
            await _send_response(
                _error(404, "not_found", "resource not found"),
                scope,
                receive,
                secured_send,
            )
            return
        if match is None or match.group("operation") is None:
            await self._app(scope, receive, secured_send)
            return
        ceremony_id = UUID(match.group("ceremony"))
        operation = cast(SurfaceOperation, match.group("operation"))
        headers = {key.lower(): value for key, value in scope["headers"]}
        capability = headers.get(b"x-browser-ceremony-capability", b"").decode("latin-1")
        try:
            authenticated = await self._sessions.authenticate_surface(
                ceremony_id, capability, operation
            )
        except Exception as exc:
            # Nothing may leave the handoff path as an exception (ADR-0128 D18).
            _LOGGER.error(
                "authentication surface check failed",
                extra={"failure_type": type(exc).__name__},
            )
            await _send_response(
                _error(500, "internal_error", "service unavailable"),
                scope,
                receive,
                secured_send,
            )
            return
        if not authenticated:
            await _send_response(
                _error(401, "unauthorized", "authentication required"),
                scope,
                receive,
                secured_send,
            )
            return
        maximum_body = _OPERATION_BODY_BYTES.get(operation)
        if maximum_body is None:
            await self._app(scope, receive, secured_send)
            return
        media_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        if media_type != b"application/json":
            await _send_response(
                _error(415, "unsupported_media_type", "application/json required"),
                scope,
                receive,
                secured_send,
            )
            return
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                if int(raw_length) > maximum_body:
                    raise ValueError
            except ValueError:
                await _send_response(
                    _error(413, "payload_too_large", "request body too large"),
                    scope,
                    receive,
                    secured_send,
                )
                return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > maximum_body:
                await _send_response(
                    _error(413, "payload_too_large", "request body too large"),
                    scope,
                    receive,
                    secured_send,
                )
                return
            if not message.get("more_body", False):
                break
        delivered = False

        async def bounded_receive() -> Message:
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self._app(scope, bounded_receive, secured_send)


async def _send_response(
    response: Response,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    await response(scope, receive, send)


def create_profile_service_app(
    lifecycle: BrowserProfileControlPlane,
    authorization: SecretValue,
    *,
    readiness: Callable[[], bool] = lambda: True,
    sessions: HostedProfileSessionService | None = None,
    sweep_interval_seconds: float = 15.0,
) -> FastAPI:
    """Compose the authenticated profile and session API with bounded lifecycle cleanup."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # ADR-0128 D16: sweep on a timer, not only when traffic arrives.
        sweeping = (
            asyncio.create_task(_sweep_forever(sessions, sweep_interval_seconds))
            if sessions is not None and sweep_interval_seconds > 0
            else None
        )
        try:
            yield
        finally:
            if sweeping is not None:
                sweeping.cancel()
                with suppress(asyncio.CancelledError):
                    await sweeping

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(
        _ProfileServiceBoundary,
        authorization=authorization,
        instance=lambda: None if sessions is None else sessions.serving_instance,
    )
    if sessions is not None:
        app.add_middleware(_AuthenticationSurfaceBoundary, sessions=sessions)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        del request, exc
        return _error(400, "invalid_request", "request is invalid")

    @app.exception_handler(ConflictError)
    async def conflict_error(request: Request, exc: ConflictError) -> JSONResponse:
        del request, exc
        return _error(409, "conflict", "profile lifecycle conflict")

    @app.exception_handler(BrowserProviderError)
    async def browser_error(request: Request, exc: BrowserProviderError) -> JSONResponse:
        # The closed reason vocabulary is the only record of why; the caller sees a
        # 409, or a 503 for a failure worth retrying, such as a browser that never
        # started (ADR-0387).
        _LOGGER.info("browser operation rejected", extra={"failure_type": exc.reason_code})
        status = 503 if exc.retryable else 409
        response = _error(status, exc.reason_code, "browser operation rejected")
        return _diagnostic_error_response(request, response)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        del request
        if exc.status_code == 404:
            return _error(404, "not_found", "resource not found")
        return _error(exc.status_code, "request_rejected", "request rejected")

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        _LOGGER.error(
            "profile service request failed",
            extra={"failure_type": type(exc).__name__},
        )
        return _diagnostic_error_response(
            request, _error(500, "internal_error", "service unavailable")
        )

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> JSONResponse:
        if readiness():
            return JSONResponse({"status": "ok"})
        return JSONResponse({"status": "not_ready"}, status_code=503)

    @app.post("/v1/browser-profiles:provision", status_code=201, response_model=None)
    async def provision(
        payload: _ProvisionRequest, request: Request
    ) -> dict[str, Any] | JSONResponse:
        rejected = _validate_idempotency(request, payload.profile_id, "provision")
        if rejected is not None:
            return rejected
        result = await lifecycle.provision(
            payload.profile_id,
            _principal(payload.tenant_id, payload.principal_id),
            payload.allowed_origins,
        )
        return result.model_dump(mode="json")

    @app.post(
        "/v1/browser-profiles/{profile_id}:revoke",
        status_code=204,
        response_model=None,
    )
    async def revoke(
        profile_id: UUID, payload: _LifecycleRequest, request: Request
    ) -> Response | JSONResponse:
        rejected = _validate_lifecycle_request(request, profile_id, payload.profile_id, "revoke")
        if rejected is not None:
            return rejected
        await lifecycle.revoke(
            profile_id,
            _principal(payload.tenant_id, payload.principal_id),
            payload.provider_ref,
        )
        return Response(status_code=204)

    @app.post(
        "/v1/browser-profiles/{profile_id}:delete",
        status_code=204,
        response_model=None,
    )
    async def delete(
        profile_id: UUID, payload: _LifecycleRequest, request: Request
    ) -> Response | JSONResponse:
        rejected = _validate_lifecycle_request(request, profile_id, payload.profile_id, "delete")
        if rejected is not None:
            return rejected
        await lifecycle.delete(
            profile_id,
            _principal(payload.tenant_id, payload.principal_id),
            payload.provider_ref,
        )
        return Response(status_code=204)

    if sessions is not None:

        @app.post("/v1/browser-sessions:acquire", response_model=None)
        async def acquire(
            payload: _AcquireRequest, request: Request
        ) -> dict[str, Any] | JSONResponse | StreamingResponse:
            """Fence acquisition retries and negotiate optional progress for this operation."""
            expected = (
                f"browser-session:{payload.profile_id}:{payload.run_id}:"
                f"{payload.attempt_number}:acquire"
            )
            rejected = _require_idempotency(request, expected)
            if rejected is not None:
                return rejected
            return await _diagnosed_response(
                request,
                sessions.acquire(
                    payload.profile_id,
                    _principal(payload.tenant_id, payload.principal_id),
                    payload.provider_ref,
                    run_id=payload.run_id,
                    attempt_number=payload.attempt_number,
                    deadline_at=payload.deadline_at,
                    acquisition_id=payload.acquisition_id,
                    issued_under=payload.issued_under,
                ),
                lambda lease: lease.model_dump(mode="json"),
            )

        @app.post("/v1/browser-sessions:navigate", response_model=None)
        async def navigate(
            payload: _NavigateRequest, request: Request
        ) -> dict[str, Any] | StreamingResponse:
            """Navigate with the negotiated progress or legacy JSON response."""
            return await _diagnosed_response(
                request,
                sessions.navigate_snapshot(payload.lease_ref, payload.url),
                lambda snapshot: _snapshot_response(snapshot, request=request),
            )

        @app.post("/v1/browser-sessions:observe", response_model=None)
        async def observe(
            payload: _ObserveRequest, request: Request
        ) -> dict[str, Any] | StreamingResponse:
            """Read the requested page projection with optional live phase updates."""
            return await _diagnosed_response(
                request,
                sessions.observe_snapshot(payload.lease_ref, payload.expansion, payload.extraction),
                lambda snapshot: _snapshot_response(snapshot, request=request),
            )

        @app.post("/v1/browser-sessions:act", response_model=None)
        async def act(
            payload: _ActRequest, request: Request
        ) -> dict[str, Any] | JSONResponse | StreamingResponse:
            """Validate the dispatch key before running an optionally streamed action."""
            expected = (
                f"browser-session:{_private_ref_digest(payload.lease_ref)}:act:{payload.sequence}"
            )
            rejected = _require_idempotency(request, expected)
            if rejected is not None:
                return rejected
            return await _diagnosed_response(
                request,
                sessions.act_snapshot(
                    payload.lease_ref,
                    payload.action,
                    sequence=payload.sequence,
                    constraint=payload.constraint,
                ),
                lambda snapshot: _snapshot_response(snapshot, request=request),
            )

        @app.post("/v1/browser-sessions:upload", response_model=None)
        async def upload(
            payload: _UploadRequest, request: Request
        ) -> dict[str, Any] | JSONResponse | StreamingResponse:
            """Validate the image and dispatch key before an optionally streamed upload."""
            digest = _private_ref_digest(payload.lease_ref)
            expected = f"browser-session:{digest}:upload:{payload.sequence}"
            rejected = _require_idempotency(request, expected)
            if rejected is not None:
                return rejected
            try:
                image = payload.image.decode()
            except MediaInputError:
                return _error(400, "invalid_request", "invalid image upload")
            return await _diagnosed_response(
                request,
                sessions.act_snapshot(
                    payload.lease_ref, payload.action, sequence=payload.sequence, image=image
                ),
                lambda snapshot: _snapshot_response(snapshot, request=request),
            )

        @app.post("/v1/browser-sessions:renew", response_model=None)
        async def renew(payload: _RenewRequest, request: Request) -> dict[str, Any] | JSONResponse:
            expected = f"browser-session:{_private_ref_digest(payload.lease_ref)}:renew"
            rejected = _require_idempotency(request, expected)
            if rejected is not None:
                return rejected
            lease = await sessions.renew(payload.lease_ref, deadline_at=payload.deadline_at)
            return lease.model_dump(mode="json")

        @app.post("/v1/browser-sessions:close", status_code=204, response_model=None)
        async def close(payload: _LeaseRequest, request: Request) -> Response | JSONResponse:
            expected = f"browser-session:{_private_ref_digest(payload.lease_ref)}:close"
            rejected = _require_idempotency(request, expected)
            if rejected is not None:
                return rejected
            # Only a worker that reports a failed save once is told it again
            # on a retry (ADR-0387); an older one clears its queue on a retry.
            await sessions.close(
                payload.lease_ref,
                repeat_unsaved=request.headers.get("X-Veetbot-Browser-Close-Outcome") == "1",
            )
            return Response(status_code=204)

        @app.post("/v1/browser-sessions:release-acquisition", status_code=204, response_model=None)
        async def release_acquisition(
            payload: _ReleaseAcquisitionRequest, request: Request
        ) -> Response | JSONResponse:
            expected = f"browser-session:{_private_ref_digest(payload.acquisition_id)}:release"
            rejected = _require_idempotency(request, expected)
            if rejected is not None:
                return rejected
            await sessions.release_acquisition(
                payload.acquisition_id,
                keep_lease_ref=payload.keep_lease_ref,
                issued_under=payload.issued_under,
            )
            return Response(status_code=204)

        @app.post("/v1/browser-authentications:begin", status_code=201, response_model=None)
        async def begin_authentication(
            payload: _BeginAuthenticationRequest,
            request: Request,
        ) -> dict[str, Any] | JSONResponse:
            rejected = _require_idempotency(
                request,
                f"browser-authentication:{payload.profile_id}:begin",
            )
            if rejected is not None:
                return rejected
            result = await sessions.begin_authentication(
                payload.profile_id,
                _principal(payload.tenant_id, payload.principal_id),
                payload.provider_ref,
                login_url=payload.login_url,
                mode=payload.mode,
            )
            return result.model_dump(mode="json")

        @app.post("/v1/browser-authentications:status", response_model=None)
        async def authentication_status(payload: _CeremonyRequest) -> dict[str, Any]:
            result = await sessions.refresh_authentication(
                payload.ceremony_id,
                _principal(payload.tenant_id, payload.principal_id),
            )
            return result.model_dump(mode="json")

        @app.post("/v1/browser-authentications:cancel", response_model=None)
        async def cancel_authentication(
            payload: _CeremonyRequest,
            request: Request,
        ) -> dict[str, Any] | JSONResponse:
            rejected = _require_idempotency(
                request,
                f"browser-authentication:{payload.ceremony_id}:cancel",
            )
            if rejected is not None:
                return rejected
            result = await sessions.cancel_authentication(
                payload.ceremony_id,
                _principal(payload.tenant_id, payload.principal_id),
            )
            return result.model_dump(mode="json")

        @app.post("/authentication/{ceremony_id}/handoff", response_model=None)
        async def device_handoff(
            ceremony_id: UUID,
            payload: DeviceSessionHandoff,
            request: Request,
        ) -> JSONResponse:
            """Seal a session the owner's device signed in; every outcome is an answer.

            No exception leaves this route (ADR-0128 D18): Starlette re-raises
            anything that reaches the generic handler, and uvicorn would log it
            with its message and traceback.
            """
            try:
                await sessions.accept_device_session(
                    ceremony_id,
                    request.headers.get("x-browser-ceremony-capability", ""),
                    payload,
                )
            except DeviceSessionRejected as rejected:
                message = _HANDOFF_REJECTIONS.get(rejected.code, "session rejected")
                return _error(422, rejected.code, message)
            except DeviceHandoffInvalid:
                return _error(400, "invalid_request", "request is invalid")
            except CeremonyCapabilityRejected:
                return _error(401, "unauthorized", "authentication required")
            except BrowserProviderError as exc:
                return _error(409, exc.reason_code, "browser operation rejected")
            except ConflictError:
                return _error(409, "conflict", "profile lifecycle conflict")
            except Exception as exc:
                _LOGGER.error(
                    "device handoff failed",
                    extra={"failure_type": type(exc).__name__},
                )
                return _error(500, "internal_error", "service unavailable")
            return JSONResponse({"status": "ready"})

        @app.get("/authentication-surface.js", response_model=None)
        async def authentication_script() -> PlainTextResponse:
            return PlainTextResponse(_AUTHENTICATION_SCRIPT, media_type="text/javascript")

        @app.get("/authentication/{ceremony_id}", response_model=None)
        async def authentication_surface(ceremony_id: UUID) -> HTMLResponse:
            del ceremony_id
            return HTMLResponse(_AUTHENTICATION_HTML)

        @app.get("/authentication/{ceremony_id}/frame", response_model=None)
        async def authentication_frame(
            ceremony_id: UUID,
            request: Request,
        ) -> Response:
            frame = await sessions.authentication_frame(
                ceremony_id,
                request.headers.get("x-browser-ceremony-capability", ""),
            )
            return Response(frame, media_type="image/jpeg")

        @app.post(
            "/authentication/{ceremony_id}/events",
            status_code=204,
            response_model=None,
        )
        async def authentication_event(
            ceremony_id: UUID,
            payload: BrowserInteractiveEvent,
            request: Request,
        ) -> Response:
            await sessions.authentication_event(
                ceremony_id,
                request.headers.get("x-browser-ceremony-capability", ""),
                payload,
            )
            return Response(status_code=204)

    return app


async def _sweep_forever(sessions: HostedProfileSessionService, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await sessions.sweep()
        except Exception as exc:
            _LOGGER.error(
                "profile session sweep failed",
                extra={"failure_type": type(exc).__name__},
            )


def _snapshot_response(
    snapshot: BrowserSnapshot, *, request: Request | None = None
) -> dict[str, Any]:
    """The observation's fields at the top level, and facts as an optional sibling.

    An older worker parses the response as a plain observation and ignores
    ``facts`` (ADR-0129 D26).
    """
    response = snapshot.observation.model_dump(mode="json")
    coverage = snapshot.observation.region_coverage
    if (
        coverage is not None
        and coverage.version == 2
        and (request is None or request.headers.get("X-Veetbot-Browser-Region-Coverage") != "2")
    ):
        # Older workers reject version 2. Omit optional semantic evidence rather
        # than mislabeling a shadow scan as main-document-only coverage. This is
        # a wire projection; the canonical snapshot and action facts stay intact.
        response["regions"] = []
        response["region_coverage"] = None
    if snapshot.facts is not None:
        response["facts"] = snapshot.facts.model_dump(mode="json")
        if request is None or request.headers.get("X-Veetbot-Browser-Read-Navigation") != "1":
            # An older worker drops every fact on the page over one field it does
            # not know, and with them the grants it could still honor (ADR-0386).
            response["facts"].pop("read_navigation", None)
            for element in response["facts"]["elements"].values():
                element.pop("inert_link", None)
    return response


def _principal(tenant_id: str, principal_id: str) -> Principal:
    return Principal(tenant_id=tenant_id, principal_id=principal_id)


def _validate_idempotency(
    request: Request, profile_id: UUID, operation: str
) -> JSONResponse | None:
    """Validate caller intent; the key is not a cached-response mechanism."""
    expected = f"browser-profile:{profile_id}:{operation}"
    if request.headers.get("idempotency-key") != expected:
        return _error(400, "invalid_request", "idempotency key is invalid")
    return None


def _require_idempotency(request: Request, expected: str) -> JSONResponse | None:
    """Assert exact retry intent; successful action replays remain sequence-bound."""
    if request.headers.get("idempotency-key") != expected:
        return _error(400, "invalid_request", "idempotency key is invalid")
    return None


def _private_ref_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


_AUTHENTICATION_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Secure website login · Veetbot</title>
<style>
:root {
  color-scheme:dark;--ink:#f5f7fa;--muted:#aeb8c6;--panel:#172131;--line:#334155;
  --turquoise:#32d6c4;--orange:#ff9f43;--navy:#0b1220;--danger:#ff7b86
}
* {box-sizing:border-box}
body {
  font:16px/1.45 system-ui,-apple-system,sans-serif;margin:0;color:var(--ink);
  background:radial-gradient(circle at top left,#12354a 0,var(--navy) 44%)
}
main {max-width:1380px;margin:auto;padding:clamp(14px,3vw,44px)}
.eyebrow {
  color:var(--turquoise);font-size:.78rem;font-weight:750;letter-spacing:.11em;
  text-transform:uppercase
}
h1 {font-size:clamp(1.5rem,3vw,2.2rem);line-height:1.1;margin:.3rem 0 .45rem}
h2 {font-size:1.05rem;margin:0 0 .75rem}
.lede {color:var(--muted);max-width:820px;margin:0 0 1rem}
.stack {display:grid;gap:16px}
.card {
  background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px;
  box-shadow:0 20px 45px rgba(0,0,0,.18)
}
ol {
  padding-left:1.25rem;margin:.25rem 0 1rem;display:grid;gap:4px 28px;
  grid-template-columns:repeat(auto-fit,minmax(220px,1fr))
}
li {margin:.35rem 0;color:var(--muted)}
li strong {color:var(--ink)}
.privacy {
  border-left:3px solid var(--turquoise);padding:.15rem 0 .15rem .8rem;
  color:var(--muted);font-size:.88rem
}
.status {
  display:flex;align-items:flex-start;gap:.65rem;margin:0;padding:.6rem 16px;
  background:#0d1726;color:var(--muted);border-bottom:1px solid var(--line)
}
.status::before {
  content:'';width:.65rem;height:.65rem;margin-top:.32rem;border-radius:50%;
  background:var(--orange);flex:none
}
.status[data-state=connected]::before {background:var(--turquoise)}
.status[data-state=error]::before {background:var(--danger)}
.viewport {padding:0;overflow:hidden}
.viewport-head {
  display:flex;justify-content:space-between;gap:12px;align-items:center;padding:13px 16px;
  border-bottom:1px solid var(--line)
}
.viewport-head h2 {margin:0}
.viewport-head span {font-size:.82rem;color:var(--muted)}
.frame-wrap {
  position:relative;min-height:330px;background:#eef2f7;overflow:auto;
  outline:3px solid transparent;outline-offset:-3px
}
.frame-wrap[data-typing] {outline-color:var(--turquoise)}
.capture {
  position:absolute;left:0;top:0;width:1px;height:1px;padding:0;border:0;opacity:0;
  resize:none;font-size:16px
}
img {
  display:block;width:auto;max-width:100%;height:auto;margin:0 auto;
  cursor:crosshair;color:#263244
}
.controls {padding:16px;border-top:1px solid var(--line)}
label {display:block;font-size:.88rem;font-weight:700;margin-bottom:.45rem}
.send-row {display:flex;gap:8px}
button {
  border:1px solid #52647b;border-radius:9px;background:#26364b;color:var(--ink);
  font:inherit;font-weight:700;padding:10px 13px;cursor:pointer
}
button.primary {background:var(--turquoise);border-color:var(--turquoise);color:#07151b}
button:disabled {cursor:not-allowed;opacity:.45}
.keys {display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.hint {color:var(--muted);font-size:.8rem;margin:.7rem 0 0}
@media(max-width:820px) {
  .frame-wrap {min-height:240px}img {max-width:none;margin:0}
}
</style></head>
<body><main><div class="eyebrow">Veetbot · isolated browser</div>
<h1>Secure website login</h1>
<p class="lede">You control this temporary browser. The Veetbot agent and public API
receive only the finished browser profile—not the username, password, passkey, or MFA
value you send directly to this isolated browser.</p>
<div class="stack"><section class="card viewport" aria-label="Interactive remote browser">
<div class="viewport-head"><h2>Remote browser</h2>
<span>Click a field, then type</span></div>
<p id="status" class="status" data-state="connecting" role="status" aria-live="polite">
Connecting to the isolated browser…</p>
<div class="frame-wrap" id="frame-wrap"><img id="frame"
alt="Remote browser view. Click a website field to focus it, then type.">
<textarea id="capture" class="capture" aria-label="Typing goes to the focused website field"
autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
disabled></textarea></div>
<div class="controls"><div class="keys"><button type="button" data-key="Tab" disabled>Tab</button>
<button type="button" data-key="Enter" disabled>Enter</button>
<button type="button" data-key="Backspace" disabled>Backspace</button></div>
<p class="hint">Nothing you type is kept on this page. Each key goes straight to the
isolated browser.</p>
</div></section>
<aside class="card"><h2>How to sign in</h2><ol>
<li><strong>Click the website field in the remote browser</strong> above.</li>
<li><strong>Type</strong> your username, password, or MFA code. Each key goes straight to
that field as you press it, and pasting from a password manager works too.</li>
<li>Press Enter or click the website's sign-in button. Repeat until the website confirms
you are signed in.</li>
<li><strong>Return to Veetbot</strong> and choose <strong>Check login status</strong>.</li></ol>
<p class="privacy">Keep this tab open. This link works once and expires after five
minutes. If it was closed, copied, or reloaded, return to Veetbot and choose
<strong>Start over</strong>.</p></aside></div></main>
<script src="/authentication-surface.js"></script></body></html>"""

_AUTHENTICATION_SCRIPT = """(()=>{'use strict';const p=new URLSearchParams(location.hash.slice(1));
const capability=p.get('capability');const root=location.pathname;
const frame=document.getElementById('frame');const status=document.getElementById('status');
const capture=document.getElementById('capture');const wrap=document.getElementById('frame-wrap');
const controls=[capture,...document.querySelectorAll('[data-key]')];
const namedKeys=new Set(['Enter','Escape','Tab','Backspace','ArrowUp','ArrowDown',
'ArrowLeft','ArrowRight']);
let timer=null;let stopped=false;let fetching=false;let again=false;
let activeAt=Date.now();let connected=false;let queue=Promise.resolve();let pending=0;
let lost=false;
function setStatus(message,state){status.textContent=message;status.dataset.state=state;}
function disable(message){connected=false;controls.forEach(control=>control.disabled=true);
setStatus(message,'error');stopped=true;clearTimeout(timer);}
function active(){activeAt=Date.now();}
function schedule(){if(stopped)return;clearTimeout(timer);
const quick=!document.hidden&&Date.now()-activeAt<10000;timer=setTimeout(refresh,quick?250:1000);}
if(!capability){disable('This secure login link is incomplete or has expired. '
+'Return to Veetbot and choose Start over.');return;}
history.replaceState(null,'',location.pathname);
const headers={'X-Browser-Ceremony-Capability':capability};
async function event(value){const r=await fetch(root+'/events',
{method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify(value)});
if(r.status===401){disable('This secure login has expired. Return to Veetbot and '
+'choose Start over.');throw new Error('expired');}
if(!r.ok)throw new Error('interaction rejected');}
function relay(value){if(!connected)return;active();pending++;
queue=queue.then(()=>lost?undefined:event(value)).catch(()=>{lost=true;
if(connected)setStatus('A key could not be sent. Clear the website field and type it '
+'again.','error');}).finally(()=>{pending--;if(pending===0)refresh();});}
async function refresh(){if(stopped)return;if(fetching){again=true;return;}
fetching=true;clearTimeout(timer);try{const r=await fetch(root+'/frame',{headers});
if(r.status===401){disable('This secure login has expired. Return to Veetbot and '
+'choose Start over.');return;}
if(!r.ok)throw new Error('session unavailable');const blob=await r.blob();const old=frame.src;
frame.src=URL.createObjectURL(blob);if(old)URL.revokeObjectURL(old);
if(!connected||status.dataset.state==='connecting'){connected=true;
controls.forEach(control=>control.disabled=false);
setStatus('Connected — click a website field in the remote browser, then type.',
'connected');}}
catch(e){if(!stopped){setStatus(
'The isolated browser is temporarily unavailable. Retrying…','connecting');}}
finally{fetching=false;if(again){again=false;refresh();}else schedule();}}
frame.addEventListener('click',e=>{
if(!connected||!frame.naturalWidth)return;const box=frame.getBoundingClientRect();
capture.focus({preventScroll:true});lost=false;
setStatus('Typing goes to the remote browser, one key at a time.','connected');
relay({kind:'click',x:Math.round((e.clientX-box.left)*frame.naturalWidth/box.width),
y:Math.round((e.clientY-box.top)*frame.naturalHeight/box.height)});});
function flush(){const text=capture.value;capture.value='';
for(let i=0;i<text.length;i+=1024)relay({kind:'text',text:text.slice(i,i+1024)});}
capture.addEventListener('input',e=>{if(!e.isComposing)flush();});
capture.addEventListener('compositionend',flush);
capture.addEventListener('keydown',e=>{
if(e.isComposing||e.ctrlKey||e.metaKey||e.altKey||!namedKeys.has(e.key))return;e.preventDefault();
relay({kind:'key',key:e.key});});
capture.addEventListener('focus',()=>{wrap.dataset.typing='';if(connected)setStatus(
'Typing goes to the remote browser, one key at a time.','connected');});
capture.addEventListener('blur',()=>{delete wrap.dataset.typing;});
document.querySelectorAll('[data-key]').forEach(button=>button.addEventListener('click',()=>{
relay({kind:'key',key:button.dataset.key});capture.focus({preventScroll:true});}));
document.addEventListener('visibilitychange',()=>{if(!document.hidden){active();refresh();}});
refresh();})();"""


def _validate_lifecycle_request(
    request: Request,
    path_profile_id: UUID,
    body_profile_id: UUID,
    operation: str,
) -> JSONResponse | None:
    if path_profile_id != body_profile_id:
        return _error(400, "invalid_request", "request identity is invalid")
    return _validate_idempotency(request, path_profile_id, operation)


async def _diagnosed_response[ResponseT](
    request: Request,
    operation: Awaitable[ResponseT],
    render: Callable[[ResponseT], dict[str, Any]],
) -> dict[str, Any] | StreamingResponse:
    """Negotiate live phases only for clients that explicitly request the media type."""
    if request.headers.get("accept") == PROGRESS_MEDIA_TYPE:
        return progress_response(request, operation, render)
    return await diagnosed_operation(request, operation, render)


def _diagnostic_error_response(request: Request, response: JSONResponse) -> JSONResponse:
    import json

    report = getattr(request.state, "browser_diagnostics", None)
    if not isinstance(report, BrowserDiagnostics):
        return response
    payload = json.loads(bytes(response.body))
    payload["browser_diagnostics"] = report.model_dump(mode="json")
    return JSONResponse(payload, status_code=response.status_code)
