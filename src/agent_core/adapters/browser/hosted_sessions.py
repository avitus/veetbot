"""Authenticated client for hosted browser sessions and login ceremonies."""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import (
    BaseModel,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)

from agent_core.adapters.browser.progress import read_progress_response
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAction,
    BrowserAuthenticationMode,
    BrowserAuthenticationView,
    BrowserDispatchConstraint,
    BrowserLease,
    BrowserObservation,
    BrowserObservationExpansion,
    BrowserObservationFacts,
    BrowserProviderError,
    BrowserSnapshot,
    require_service_origin,
)
from agent_core.domain.browser_diagnostics import (
    PROGRESS_MEDIA_TYPE,
    admit_browser_diagnostics,
    browser_phase_call,
    has_browser_progress_listener,
)
from agent_core.domain.browser_download import MAX_BROWSER_DOWNLOAD_BYTES
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_upload import BrowserImageFile, BrowserImagePayload
from agent_core.domain.credentials import CredentialRef
from agent_core.ports.browser_sessions import BROWSER_INSTANCE_HEADER
from agent_core.ports.credentials import CredentialResolver

# ADR-0129: 640 KiB of observation plus at most 64 KiB of element facts.
# ADR-0294: a whole observation plus one saved file in its base64 envelope.
MAXIMUM_SESSION_RESPONSE_BYTES = 720 * 1024 + 4 * ((MAX_BROWSER_DOWNLOAD_BYTES + 2) // 3) + 1024
CREDENTIAL_NAME = "browser_profile_control_plane"


class BrowserSessionObservation(BrowserObservation):
    """A navigate, observe or act answer (ADR-0129 D26).

    The observation's fields sit at the top level, as they always have, and a
    newer service adds element facts beside them. It is still an observation,
    so callers that know nothing of facts keep working; ``snapshot()`` splits
    it. Facts that fail validation or describe another revision are dropped:
    an element without facts is never covered by a grant.
    """

    facts: BrowserObservationFacts | None = None

    @field_validator("facts", mode="wrap")
    @classmethod
    def _doubtful_facts_are_none(
        cls, value: Any, handler: ValidatorFunctionWrapHandler
    ) -> BrowserObservationFacts | None:
        try:
            facts: BrowserObservationFacts | None = handler(value)
        except ValidationError:
            return None
        return facts

    @model_validator(mode="after")
    def _facts_describe_this_revision(self) -> BrowserSessionObservation:
        if self.facts is not None and self.facts.revision != self.revision:
            self.facts = None
        return self

    def snapshot(self) -> BrowserSnapshot:
        observation = BrowserObservation.model_validate(self.model_dump(exclude={"facts"}))
        return BrowserSnapshot(observation=observation, facts=self.facts)


class _RequestNotTakenError(BrowserProviderError):
    """The service answered 400 or 404: it did nothing with the request."""

    def __init__(self, status: int) -> None:
        super().__init__("tool.browser.provider_unavailable", retryable=False)
        self.status = status


# An acquisition may take as long as the worker waits for it, a browser start
# of up to sixty seconds and its verification included, so its read timeout
# outlasts the client's ordinary one; the worker's own ceiling ends it first.
ACQUISITION_READ_SECONDS = 65.0
# Names whose first token this client keeps, so a repeat sends that token.
FIRST_SENT_NAMES_LIMIT = 256


class HostedBrowserSessionControlPlane:
    def __init__(
        self,
        *,
        base_url: str,
        credentials: CredentialResolver,
        client: httpx.AsyncClient,
    ) -> None:
        self._base_url = require_service_origin(
            base_url,
            message="hosted browser sessions require one HTTPS service origin",
        )
        self._credentials = credentials
        self._client = client
        self._serving_instance: str | None = None
        # The token last heard before each name was first sent (ADR-0387).
        self._first_sent_under: OrderedDict[str, str | None] = OrderedDict()
        # Leases an image naming no instance issued: its own close of one is
        # taken as it always was, whatever token other work heard (ADR-0387).
        self._issued_unnamed_instance: OrderedDict[str, None] = OrderedDict()

    @property
    def serving_instance(self) -> str | None:
        """The service instance this client last heard from, if any (ADR-0387)."""
        return self._serving_instance

    @staticmethod
    def _principal_payload(principal: Principal) -> dict[str, str]:
        return {
            "tenant_id": principal.tenant_id,
            "principal_id": principal.principal_id,
        }

    async def _post(
        self,
        path: str,
        *,
        payload: Mapping[str, object],
        response_model: type[BaseModel] | None,
        idempotency_key: str | None = None,
        answered_under: list[str | None] | None = None,
        read_seconds: float | None = None,
    ) -> BaseModel | None:
        """Send once, admit bounded diagnostics, and preserve JSON or streamed result semantics."""
        try:
            secret = await self._credentials.resolve(CredentialRef(CREDENTIAL_NAME))
        except PermissionError as exc:
            raise BrowserProviderError(
                "tool.browser.provider_unavailable",
                retryable=False,
            ) from exc
        headers = {
            "Authorization": "Bearer " + secret.reveal(),
            "Content-Type": "application/json",
            "X-Veetbot-Browser-Region-Coverage": "2",
            "X-Veetbot-Browser-Read-Navigation": "1",
            # It reports a failed save once and never retries it (ADR-0387).
            "X-Veetbot-Browser-Close-Outcome": "1",
        }
        if has_browser_progress_listener():
            headers["Accept"] = PROGRESS_MEDIA_TYPE
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        timeout = self._client.timeout
        if read_seconds is not None:
            timeout = httpx.Timeout(
                connect=timeout.connect,
                read=read_seconds,
                write=timeout.write,
                pool=timeout.pool,
            )
        try:
            async with self._client.stream(
                "POST",
                self._base_url + path,
                headers=headers,
                json=dict(payload),
                timeout=timeout,
            ) as response:
                status = response.status_code
                instance = response.headers.get(BROWSER_INSTANCE_HEADER)
                if answered_under is not None:
                    answered_under.append(instance or None)
                if instance:
                    # The instance that answered, sent with each name (ADR-0387).
                    self._serving_instance = instance
                if status in {401, 403}:
                    raise BrowserProviderError("tool.browser.provider_unavailable", retryable=False)
                if response.headers.get("content-type", "").split(";", 1)[0] == PROGRESS_MEDIA_TYPE:
                    status, body = await read_progress_response(
                        response, maximum_body_bytes=MAXIMUM_SESSION_RESPONSE_BYTES
                    )
                else:
                    body = await _bounded_body(response)
                if status == 409:
                    _admit_diagnostics(body)
                    reason = _safe_reason_code(body) or "tool.browser.profile_unavailable"
                    raise BrowserProviderError(reason, retryable=False)
                if status in {408, 425, 429} or status >= 500:
                    _admit_diagnostics(body)
                    raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
                if status in {400, 404}:
                    raise _RequestNotTakenError(status)
                if not 200 <= status < 300:
                    raise BrowserProviderError("tool.browser.provider_unavailable", retryable=False)
                if response_model is None:
                    return None
        except BrowserProviderError:
            raise
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise BrowserProviderError(
                "tool.browser.provider_unavailable",
                retryable=True,
            ) from exc
        try:
            result = response_model.model_validate_json(body)
            _admit_diagnostics(body)
            return result
        except ValidationError as exc:
            raise BrowserProviderError(
                "tool.browser.output_invalid",
                retryable=False,
            ) from exc

    async def acquire(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        run_id: UUID,
        attempt_number: int,
        deadline_at: datetime,
        acquisition_id: str | None = None,
    ) -> BrowserLease:
        payload: dict[str, object] = {
            "profile_id": str(profile_id),
            "provider_ref": provider_ref,
            "run_id": str(run_id),
            "attempt_number": attempt_number,
            "deadline_at": deadline_at.isoformat(),
            **self._principal_payload(principal),
        }
        key = f"browser-session:{profile_id}:{run_id}:{attempt_number}:acquire"
        if acquisition_id is not None:
            named = _private_ref_digest(acquisition_id)
            if named in self._first_sent_under:
                # A repeat names the instance its name was first sent under, so
                # an instance that never saw it binds it to no lease of its own.
                first_sent_under = self._first_sent_under[named]
            else:
                first_sent_under = None
                self._first_sent_under[named] = self._serving_instance
                while len(self._first_sent_under) > FIRST_SENT_NAMES_LIMIT:
                    self._first_sent_under.popitem(last=False)
            try:
                result = await self._post(
                    "/v1/browser-sessions:acquire",
                    payload={
                        **payload,
                        "acquisition_id": acquisition_id,
                        **({} if first_sent_under is None else {"issued_under": first_sent_under}),
                    },
                    response_model=BrowserLease,
                    idempotency_key=key,
                    read_seconds=ACQUISITION_READ_SECONDS,
                )
            except _RequestNotTakenError as refused:
                if refused.status != 400:
                    raise
                # A service from before named acquisitions refuses the field and
                # acquired nothing: ask again unnamed, as it expects. Each request
                # asks named first, so a restored image is named again (ADR-0387).
            else:
                assert isinstance(result, BrowserLease)
                return result.model_copy(update={"acquired_by_name": True})
        answered_under: list[str | None] = []
        result = await self._post(
            "/v1/browser-sessions:acquire",
            payload=payload,
            response_model=BrowserLease,
            idempotency_key=key,
            read_seconds=ACQUISITION_READ_SECONDS,
            answered_under=answered_under,
        )
        assert isinstance(result, BrowserLease)
        if answered_under and answered_under[0] is None:
            self._issued_unnamed_instance[_private_ref_digest(result.lease_ref)] = None
            while len(self._issued_unnamed_instance) > FIRST_SENT_NAMES_LIMIT:
                self._issued_unnamed_instance.popitem(last=False)
        return result

    async def navigate(self, lease_ref: str, url: str) -> BrowserSessionObservation:
        result = await self._post(
            "/v1/browser-sessions:navigate",
            payload={"lease_ref": lease_ref, "url": url},
            response_model=BrowserSessionObservation,
        )
        assert isinstance(result, BrowserSessionObservation)
        return result

    async def observe(self, lease_ref: str) -> BrowserSessionObservation:
        result = await self._post(
            "/v1/browser-sessions:observe",
            payload={"lease_ref": lease_ref},
            response_model=BrowserSessionObservation,
        )
        assert isinstance(result, BrowserSessionObservation)
        return result

    async def expand(
        self, lease_ref: str, request: BrowserObservationExpansion
    ) -> BrowserSessionObservation:
        result = await self._post(
            "/v1/browser-sessions:observe",
            payload={
                "lease_ref": lease_ref,
                "expansion": request.model_dump(mode="json", exclude_unset=True),
            },
            response_model=BrowserSessionObservation,
        )
        assert isinstance(result, BrowserSessionObservation)
        return result

    async def extract(
        self, lease_ref: str, request: BrowserExtractionRequest
    ) -> BrowserSessionObservation:
        result = await self._post(
            "/v1/browser-sessions:observe",
            payload={
                "lease_ref": lease_ref,
                "extraction": request.model_dump(
                    mode="json",
                    exclude_none=True,
                    exclude={"scope"} if request.scope == "main_document" else set(),
                ),
            },
            response_model=BrowserSessionObservation,
        )
        assert isinstance(result, BrowserSessionObservation)
        return result

    async def act(
        self,
        lease_ref: str,
        action: BrowserAction,
        *,
        sequence: int,
        constraint: BrowserDispatchConstraint | None = None,
    ) -> BrowserSessionObservation:
        digest = _private_ref_digest(lease_ref)
        # ADR-0129: only a grant-authorized act names a constraint; the
        # service answers a malformed one with 400 and dispatches nothing.
        granted = {} if constraint is None else {"constraint": constraint.model_dump(mode="json")}
        result = await self._post(
            "/v1/browser-sessions:act",
            payload={
                "lease_ref": lease_ref,
                "action": action.model_dump(mode="json"),
                "sequence": sequence,
                **granted,
            },
            response_model=BrowserSessionObservation,
            idempotency_key=f"browser-session:{digest}:act:{sequence}",
        )
        assert isinstance(result, BrowserSessionObservation)
        return result

    async def upload(
        self, lease_ref: str, action: BrowserAction, image: BrowserImageFile, *, sequence: int
    ) -> BrowserSessionObservation:
        digest = _private_ref_digest(lease_ref)
        result = await self._post(
            "/v1/browser-sessions:upload",
            payload={
                "lease_ref": lease_ref,
                "action": action.model_dump(mode="json"),
                "sequence": sequence,
                "image": BrowserImagePayload.encode(image).model_dump(mode="json"),
            },
            response_model=BrowserSessionObservation,
            idempotency_key=f"browser-session:{digest}:upload:{sequence}",
        )
        assert isinstance(result, BrowserSessionObservation)
        return result

    async def renew(self, lease_ref: str, *, deadline_at: datetime) -> BrowserLease:
        digest = _private_ref_digest(lease_ref)
        result = await self._post(
            "/v1/browser-sessions:renew",
            payload={"lease_ref": lease_ref, "deadline_at": deadline_at.isoformat()},
            response_model=BrowserLease,
            idempotency_key=f"browser-session:{digest}:renew",
        )
        assert isinstance(result, BrowserLease)
        return result

    @browser_phase_call("cleanup", "orchestrator")
    async def close(self, lease_ref: str) -> None:
        digest = _private_ref_digest(lease_ref)
        # A lease an image naming no instance issued is closed by that image
        # as before; only one a named image issued needs its outcome.
        heard = None if digest in self._issued_unnamed_instance else self._serving_instance
        answered_under: list[str | None] = []
        await self._post(
            "/v1/browser-sessions:close",
            payload={"lease_ref": lease_ref},
            response_model=None,
            idempotency_key=f"browser-session:{digest}:close",
            answered_under=answered_under,
        )
        if heard is not None and answered_under and answered_under[0] is None:
            # A service that named its instance answered before, and this close
            # was answered by an image that names none: rolled back past the
            # outcome contract, its 204 confirms no save (ADR-0387).
            raise BrowserProviderError("tool.browser.profile_not_saved", retryable=False)

    @browser_phase_call("cleanup", "orchestrator")
    async def release_acquisition(
        self,
        acquisition_id: str,
        *,
        keep_lease_ref: str | None = None,
        issued_under: str | None = None,
    ) -> None:
        digest = _private_ref_digest(acquisition_id)
        try:
            await self._post(
                "/v1/browser-sessions:release-acquisition",
                payload={
                    "acquisition_id": acquisition_id,
                    **({} if keep_lease_ref is None else {"keep_lease_ref": keep_lease_ref}),
                    **({} if issued_under is None else {"issued_under": issued_under}),
                },
                response_model=None,
                idempotency_key=f"browser-session:{digest}:release",
            )
        except _RequestNotTakenError as refused:
            if refused.status != 404:
                raise
            if issued_under is not None:
                # The name went to a service that named its instance, so it
                # took names: the image answering now was rolled back past it,
                # and whatever that service owed for the name is unconfirmed.
                raise BrowserProviderError(
                    "tool.browser.profile_not_saved", retryable=False
                ) from refused
            # A service without the route holds no lease by name, so there is
            # nothing to release: its leases end by expiry, as before ADR-0387.

    async def begin_authentication(
        self,
        profile_id: UUID,
        principal: Principal,
        provider_ref: str,
        *,
        login_url: str,
        mode: BrowserAuthenticationMode = BrowserAuthenticationMode.REMOTE,
    ) -> BrowserAuthenticationView:
        # ADR-0128: only a device begin names its mode, so a remote begin stays
        # byte-compatible with a service that predates device sign-in.
        device = {"mode": mode.value} if mode is BrowserAuthenticationMode.DEVICE else {}
        result = await self._post(
            "/v1/browser-authentications:begin",
            payload={
                "profile_id": str(profile_id),
                "provider_ref": provider_ref,
                "login_url": login_url,
                **device,
                **self._principal_payload(principal),
            },
            response_model=BrowserAuthenticationView,
            idempotency_key=f"browser-authentication:{profile_id}:begin",
        )
        assert isinstance(result, BrowserAuthenticationView)
        return result

    async def authentication_status(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView:
        result = await self._post(
            "/v1/browser-authentications:status",
            payload={
                "ceremony_id": str(ceremony_id),
                **self._principal_payload(principal),
            },
            response_model=BrowserAuthenticationView,
        )
        assert isinstance(result, BrowserAuthenticationView)
        return result

    async def refresh_authentication(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView:
        return await self.authentication_status(ceremony_id, principal)

    async def cancel_authentication(
        self,
        ceremony_id: UUID,
        principal: Principal,
    ) -> BrowserAuthenticationView:
        result = await self._post(
            "/v1/browser-authentications:cancel",
            payload={
                "ceremony_id": str(ceremony_id),
                **self._principal_payload(principal),
            },
            response_model=BrowserAuthenticationView,
            idempotency_key=f"browser-authentication:{ceremony_id}:cancel",
        )
        assert isinstance(result, BrowserAuthenticationView)
        return result


async def _bounded_body(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body.extend(chunk)
        if len(body) > MAXIMUM_SESSION_RESPONSE_BYTES:
            raise BrowserProviderError("tool.browser.output_invalid", retryable=False)
    return bytes(body)


def _safe_reason_code(body: bytes) -> str | None:
    try:
        decoded: Any = json.loads(body)
        value = decoded["error"]["code"]
    except (KeyError, TypeError, ValueError):
        return None
    if isinstance(value, str) and value.startswith("tool.browser.") and len(value) <= 128:
        return value
    return None


def _private_ref_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def _admit_diagnostics(body: bytes) -> None:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        return
    if isinstance(payload, dict) and "browser_diagnostics" in payload:
        admit_browser_diagnostics(json.dumps(payload["browser_diagnostics"]))
