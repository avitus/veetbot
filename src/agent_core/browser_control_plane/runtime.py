"""Hosted browser session runtime with isolated storage-state ownership."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

from agent_core.domain.browser import (
    BrowserAction,
    BrowserAuthenticationStatus,
    BrowserDispatchConstraint,
    BrowserInteractiveEvent,
    BrowserObservation,
    BrowserObservationExpansion,
    BrowserObservationFacts,
    BrowserPageEvidence,
    BrowserProviderError,
    BrowserVerificationStage,
    ignore_verification_stage,
    normalize_browser_origin,
)
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_upload import BrowserImageFile
from agent_core.domain.execution import EgressDestination, EgressMode, EgressPolicy
from agent_core.ports.browser import (
    browser_action_interruption,
    check_browser_interruption,
    expand_browser_observation,
    extract_browser_observation,
)
from agent_core.ports.browser_upload import upload_browser_image

MAXIMUM_PROFILE_MATERIAL_BYTES = 2 * 1024 * 1024
MAXIMUM_INTERACTIVE_FRAME_BYTES = 4 * 1024 * 1024


class StatefulBrowserRuntime(Protocol):
    async def start(
        self,
        proxy_url: str,
        allowed_origins: tuple[str, ...],
        *,
        storage_state: dict[str, object],
        headed: bool,
    ) -> None: ...

    async def navigate(self, url: str) -> BrowserObservation: ...

    async def open_for_sign_in(self, url: str) -> None: ...

    async def page_url(self) -> str: ...

    async def observe(self) -> BrowserObservation: ...

    async def act(
        self,
        action: BrowserAction,
        *,
        constraint: BrowserDispatchConstraint | None = None,
        now: datetime | None = None,
    ) -> BrowserObservation: ...

    async def load_page_evidence(
        self,
        url: str,
        *,
        on_stage: Callable[[BrowserVerificationStage], None],
        challenge_deadline: float | None = None,
        settle_seconds: float | None = None,
        empty_session: bool = False,
    ) -> BrowserPageEvidence: ...

    def facts(self, revision: str) -> BrowserObservationFacts | None: ...

    async def look_again_by(
        self, url: str, *, observed_seconds: float, deadline: float
    ) -> BrowserPageEvidence: ...

    async def storage_state(self) -> dict[str, object]: ...

    async def authentication_status(self) -> BrowserAuthenticationStatus: ...

    async def interactive_frame(self) -> bytes: ...

    async def interactive_event(self, event: BrowserInteractiveEvent) -> None: ...

    async def close(self) -> None: ...


class HostedProxy(Protocol):
    url: str

    async def close(self) -> None: ...


HostedProxyFactory = Callable[..., Awaitable[HostedProxy]]


class HostedPlaywrightSessionRuntime:
    def __init__(
        self,
        *,
        tenant_id: str,
        runtime: StatefulBrowserRuntime,
        proxy_factory: HostedProxyFactory,
    ) -> None:
        if not tenant_id:
            raise ValueError("hosted browser runtime requires a tenant")
        self._tenant_id = tenant_id
        self._runtime = runtime
        self._proxy_factory = proxy_factory
        self._proxy: HostedProxy | None = None
        self._started = False
        self._interactive = False

    def set_interactive_authentication(self) -> None:
        """Allow login-page reads for a service-owned ceremony or its control loads."""
        self._interactive = True

    async def start(
        self,
        material: bytes,
        allowed_origins: tuple[str, ...],
        *,
        headed: bool,
    ) -> None:
        if self._started:
            return
        storage_state = _decode_material(material)
        normalized = tuple(normalize_browser_origin(origin) for origin in allowed_origins)
        if not normalized or len(set(normalized)) != len(normalized):
            raise ValueError("hosted browser runtime requires unique origins")
        destinations = tuple(
            EgressDestination(
                host=urlsplit(origin).hostname or "",
                ports=frozenset({443}),
            )
            for origin in normalized
        )
        try:
            self._proxy = await self._proxy_factory(
                EgressPolicy(EgressMode.ALLOWLIST, destinations),
                tenant_id=self._tenant_id,
            )
            await self._runtime.start(
                self._proxy.url,
                normalized,
                storage_state=storage_state,
                headed=headed,
            )
        except Exception:
            with suppress(Exception):
                await self._runtime.close()
            if self._proxy is not None:
                with suppress(Exception):
                    await self._proxy.close()
                self._proxy = None
            raise
        self._started = True

    async def navigate(self, url: str) -> BrowserObservation:
        """Navigate within the bound origin policy and preserve stable failure codes."""
        try:
            observation = await self._runtime.navigate(url)
            await self._check_automation()
            return observation
        except BrowserProviderError:
            raise
        except Exception as exc:
            raise BrowserProviderError(
                "tool.browser.provider_unavailable",
                retryable=True,
            ) from exc

    async def open_for_sign_in(self, url: str) -> None:
        """Open a page for the owner, preserving stable failure codes."""
        try:
            await self._runtime.open_for_sign_in(url)
        except BrowserProviderError:
            raise
        except Exception as exc:
            raise BrowserProviderError(
                "tool.browser.provider_unavailable",
                retryable=True,
            ) from exc

    async def page_url(self) -> str:
        return await self._runtime.page_url()

    async def observe(self) -> BrowserObservation:
        observation = await self._runtime.observe()
        await self._check_automation()
        return observation

    async def expand(self, request: BrowserObservationExpansion) -> BrowserObservation:
        observation = await expand_browser_observation(self._runtime, request)
        await self._check_automation()
        return observation

    async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
        observation = await extract_browser_observation(self._runtime, request)
        await self._check_automation()
        return observation

    async def _check_automation(self) -> None:
        if not self._interactive:
            await check_browser_interruption(self._runtime)

    async def act(self, action: BrowserAction) -> BrowserObservation:
        await self._check_automation()
        observation = await self._runtime.act(action)
        return await browser_action_interruption(self._runtime, observation)

    async def upload(self, action: BrowserAction, image: BrowserImageFile) -> BrowserObservation:
        return await upload_browser_image(self._runtime, action, image)

    async def act_within_grant(
        self,
        action: BrowserAction,
        constraint: BrowserDispatchConstraint,
        *,
        now: datetime,
    ) -> BrowserObservation:
        """Act only if the live page is still covered by the grant (ADR-0129)."""
        await self._check_automation()
        observation = await self._runtime.act(action, constraint=constraint, now=now)
        return await browser_action_interruption(self._runtime, observation)

    def facts(self, revision: str) -> BrowserObservationFacts | None:
        """The element facts of ``revision``, while it is the current observation."""
        return self._runtime.facts(revision)

    async def load_page_evidence(
        self,
        url: str,
        *,
        on_stage: Callable[[BrowserVerificationStage], None] = ignore_verification_stage,
        challenge_deadline: float | None = None,
        settle_seconds: float | None = None,
        empty_session: bool = False,
    ) -> BrowserPageEvidence:
        """Load one confirmed page and report what it showed (ADR-0128)."""
        try:
            return await self._runtime.load_page_evidence(
                url,
                on_stage=on_stage,
                challenge_deadline=challenge_deadline,
                settle_seconds=settle_seconds,
                empty_session=empty_session,
            )
        except BrowserProviderError:
            raise
        except Exception as exc:
            raise BrowserProviderError(
                "tool.browser.provider_unavailable",
                retryable=True,
            ) from exc

    async def look_again_by(
        self, url: str, *, observed_seconds: float, deadline: float
    ) -> BrowserPageEvidence:
        """Report what the page already loaded shows once old enough (ADR-0297)."""
        try:
            return await self._runtime.look_again_by(
                url, observed_seconds=observed_seconds, deadline=deadline
            )
        except BrowserProviderError:
            raise
        except Exception as exc:
            raise BrowserProviderError(
                "tool.browser.provider_unavailable",
                retryable=True,
            ) from exc

    async def storage_state(self) -> bytes:
        payload = {
            "format_version": 1,
            "storage_state": await self._runtime.storage_state(),
        }
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        if len(encoded) > MAXIMUM_PROFILE_MATERIAL_BYTES:
            raise ValueError("browser profile material exceeds its bound")
        return encoded

    async def authentication_status(self) -> BrowserAuthenticationStatus:
        return await self._runtime.authentication_status()

    async def interactive_frame(self) -> bytes:
        frame = await self._runtime.interactive_frame()
        if len(frame) > MAXIMUM_INTERACTIVE_FRAME_BYTES:
            raise ValueError("browser authentication frame exceeds its bound")
        return frame

    async def interactive_event(self, event: BrowserInteractiveEvent) -> None:
        await self._runtime.interactive_event(event)

    async def close(self) -> None:
        try:
            await self._runtime.close()
        finally:
            if self._proxy is not None:
                await self._proxy.close()
            self._proxy = None
            self._started = False


def _decode_material(material: bytes) -> dict[str, object]:
    if len(material) > MAXIMUM_PROFILE_MATERIAL_BYTES:
        raise ValueError("browser profile material exceeds its bound")
    try:
        payload: Any = json.loads(material)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("browser profile material is invalid") from exc
    if not isinstance(payload, dict) or set(payload) not in (
        {"format_version"},
        {"format_version", "storage_state"},
    ):
        raise ValueError("browser profile material is invalid")
    if payload.get("format_version") != 1:
        raise ValueError("browser profile material version is unsupported")
    storage_state = payload.get("storage_state", {"cookies": [], "origins": []})
    if not isinstance(storage_state, dict):
        raise ValueError("browser profile storage state is invalid")
    if not {"cookies", "origins"} <= set(storage_state):
        raise ValueError("browser profile storage state is invalid")
    if not isinstance(storage_state["cookies"], list) or not isinstance(
        storage_state["origins"], list
    ):
        raise ValueError("browser profile storage state is invalid")
    return {str(key): value for key, value in storage_state.items()}
