"""Hosted Playwright runtime keeps storage state inside the isolated service."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar
from urllib.parse import urlsplit

import pytest

from agent_core.browser_control_plane.runtime import (
    MAXIMUM_INTERACTIVE_FRAME_BYTES,
    MAXIMUM_PROFILE_MATERIAL_BYTES,
    HostedPlaywrightSessionRuntime,
)
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserAuthenticationStatus,
    BrowserDispatchConstraint,
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserInteractiveEvent,
    BrowserObservation,
    BrowserObservationFacts,
    BrowserPageEvidence,
    BrowserProviderError,
    BrowserVerificationStage,
    ignore_verification_stage,
)
from agent_core.domain.execution import EgressMode, EgressPolicy


@dataclass
class FakeProxy:
    url: str = "http://127.0.0.1:8123"
    closed: bool = False

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeStatefulRuntime:
    storage: dict[str, object] = field(default_factory=dict)
    started: tuple[str, tuple[str, ...], dict[str, object], bool] | None = None
    closed: bool = False
    constrained: list[tuple[BrowserDispatchConstraint | None, datetime | None]] = field(
        default_factory=list
    )

    async def start(
        self,
        proxy_url: str,
        allowed_origins: tuple[str, ...],
        *,
        storage_state: dict[str, object],
        headed: bool,
    ) -> None:
        self.started = (proxy_url, allowed_origins, storage_state, headed)

    async def navigate(self, url: str) -> BrowserObservation:
        return BrowserObservation(url=url, revision="r1")

    async def open_for_sign_in(self, url: str) -> None:
        del url

    async def page_url(self) -> str:
        return "https://example.org"

    async def observe(self) -> BrowserObservation:
        return BrowserObservation(url="https://example.org", revision="r1")

    async def act(
        self,
        action: BrowserAction,
        *,
        constraint: BrowserDispatchConstraint | None = None,
        now: datetime | None = None,
    ) -> BrowserObservation:
        del action
        self.constrained.append((constraint, now))
        return BrowserObservation(url="https://example.org", revision="r2")

    def facts(self, revision: str) -> BrowserObservationFacts | None:
        del revision
        return None

    async def load_page_evidence(
        self,
        url: str,
        *,
        on_stage: Callable[[BrowserVerificationStage], None] = ignore_verification_stage,
        challenge_deadline: float | None = None,
        settle_seconds: float | None = None,
        empty_session: bool = False,
    ) -> BrowserPageEvidence:
        on_stage(BrowserVerificationStage.NAVIGATE)
        return BrowserPageEvidence(
            on_allowed_origin=True, path=urlsplit(url).path or "/", challenge_visible=False
        )

    async def look_again_by(
        self, url: str, *, observed_seconds: float, deadline: float
    ) -> BrowserPageEvidence:
        del deadline
        return BrowserPageEvidence(
            on_allowed_origin=True,
            path=urlsplit(url).path or "/",
            challenge_visible=False,
            observed_seconds=observed_seconds,
        )

    async def storage_state(self) -> dict[str, object]:
        return self.storage

    async def authentication_status(self) -> BrowserAuthenticationStatus:
        return BrowserAuthenticationStatus.NEEDS_USER

    async def interactive_frame(self) -> bytes:
        return b"png"

    async def interactive_event(self, event: BrowserInteractiveEvent) -> None:
        del event

    async def close(self) -> None:
        self.closed = True


async def test_hosted_runtime_loads_and_seals_versioned_storage_state() -> None:
    low_level = FakeStatefulRuntime(storage={"cookies": [], "origins": []})
    proxy = FakeProxy()
    policies: list[EgressPolicy] = []

    async def proxy_factory(policy: EgressPolicy, *, tenant_id: str):  # type: ignore[no-untyped-def]
        assert tenant_id == "tenant-a"
        policies.append(policy)
        return proxy

    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=proxy_factory,
    )
    material = json.dumps(
        {
            "format_version": 1,
            "storage_state": {"cookies": [{"name": "session"}], "origins": []},
        }
    ).encode()

    await runtime.start(material, ("https://example.org",), headed=True)
    sealed = json.loads(await runtime.storage_state())
    status = await runtime.authentication_status()
    await runtime.close()

    assert low_level.started is not None
    assert low_level.started[2] == {"cookies": [{"name": "session"}], "origins": []}
    assert low_level.started[3] is True
    assert sealed == {
        "format_version": 1,
        "storage_state": {"cookies": [], "origins": []},
    }
    assert status is BrowserAuthenticationStatus.NEEDS_USER
    assert policies[0].mode is EgressMode.ALLOWLIST
    assert {(item.host, item.ports) for item in policies[0].destinations} == {
        ("example.org", frozenset({443}))
    }
    assert proxy.closed is True
    assert low_level.closed is True


@pytest.mark.parametrize(
    "material",
    [
        b"not-json",
        b"\xff\xfe",
        b"[]",
        b'{"format_version":2,"storage_state":{}}',
        b'{"format_version":1,"storage_state":[],"extra":true}',
        b'{"format_version":1,"storage_state":[]}',
        b'{"format_version":1,"storage_state":{"cookies":[]}}',
        b'{"format_version":1,"storage_state":{"cookies":{},"origins":[]}}',
        b'{"format_version":1,"storage_state":{"cookies":[],"origins":null}}',
        b'{"storage_state":{"cookies":[],"origins":[]}}',
        b" " * (MAXIMUM_PROFILE_MATERIAL_BYTES + 1),
    ],
    ids=[
        "not_json",
        "not_text",
        "not_an_object",
        "unknown_version",
        "unknown_field",
        "state_not_an_object",
        "state_without_origins",
        "cookies_not_a_list",
        "origins_not_a_list",
        "no_version",
        "oversized",
    ],
)
async def test_hosted_runtime_rejects_invalid_material_before_browser_start(
    material: bytes,
) -> None:
    low_level = FakeStatefulRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )

    with pytest.raises(ValueError):
        await runtime.start(material, ("https://example.org",), headed=False)

    assert low_level.started is None


async def test_hosted_runtime_rejects_oversized_interactive_frames() -> None:
    class OversizedFrameRuntime(FakeStatefulRuntime):
        async def interactive_frame(self) -> bytes:
            return b"x" * (MAXIMUM_INTERACTIVE_FRAME_BYTES + 1)

    low_level = OversizedFrameRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )

    with pytest.raises(ValueError, match="frame exceeds"):
        await runtime.interactive_frame()


async def test_hosted_runtime_accepts_additional_playwright_storage_state_keys() -> None:
    low_level = FakeStatefulRuntime()

    async def proxy_factory(*args: object, **kwargs: object) -> FakeProxy:
        del args, kwargs
        return FakeProxy()

    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=proxy_factory,
    )
    material = json.dumps(
        {
            "format_version": 1,
            "storage_state": {
                "cookies": [],
                "origins": [],
                "future_playwright_field": {"version": 2},
            },
        }
    ).encode()

    await runtime.start(material, ("https://example.org",), headed=False)

    assert low_level.started is not None
    assert low_level.started[2]["future_playwright_field"] == {"version": 2}


async def test_hosted_runtime_normalizes_low_level_navigation_failures() -> None:
    """Raw Playwright failures become stable codes; policy outcomes pass through."""

    class FailingNavigationRuntime(FakeStatefulRuntime):
        error: Exception = RuntimeError("provider-private-diagnostic")

        async def navigate(self, url: str) -> BrowserObservation:
            """Simulate the browser navigation result needed by this failure-path regression."""
            del url
            raise self.error

    low_level = FailingNavigationRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )

    with pytest.raises(BrowserProviderError) as unavailable:
        await runtime.navigate("https://example.org/login")
    low_level.error = BrowserProviderError("tool.browser.url_disallowed", retryable=False)
    with pytest.raises(BrowserProviderError) as disallowed:
        await runtime.navigate("https://example.org/login")

    assert unavailable.value.reason_code == "tool.browser.provider_unavailable"
    assert unavailable.value.retryable is True
    assert "provider-private-diagnostic" not in str(unavailable.value)
    assert disallowed.value is low_level.error


async def test_hosted_runtime_normalizes_low_level_sign_in_open_failures() -> None:
    """Opening a page for the owner keeps navigate's stable failure codes."""

    class FailingOpenRuntime(FakeStatefulRuntime):
        error: Exception = RuntimeError("provider-private-diagnostic")

        async def open_for_sign_in(self, url: str) -> None:
            del url
            raise self.error

    low_level = FailingOpenRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )

    with pytest.raises(BrowserProviderError) as unavailable:
        await runtime.open_for_sign_in("https://example.org/login")
    low_level.error = BrowserProviderError("tool.browser.url_disallowed", retryable=False)
    with pytest.raises(BrowserProviderError) as disallowed:
        await runtime.open_for_sign_in("https://example.org/login")

    assert unavailable.value.reason_code == "tool.browser.provider_unavailable"
    assert unavailable.value.retryable is True
    assert "provider-private-diagnostic" not in str(unavailable.value)
    assert disallowed.value is low_level.error


async def test_hosted_runtime_forwards_page_evidence_and_normalizes_failures() -> None:
    """ADR-0128: verification evidence passes through; raw failures become stable codes."""

    class FailingEvidenceRuntime(FakeStatefulRuntime):
        error: Exception | None = None
        settle_limits: ClassVar[list[float | None]] = []

        async def load_page_evidence(
            self,
            url: str,
            *,
            on_stage: Callable[[BrowserVerificationStage], None] = ignore_verification_stage,
            challenge_deadline: float | None = None,
            settle_seconds: float | None = None,
            empty_session: bool = False,
        ) -> BrowserPageEvidence:
            self.settle_limits.append(settle_seconds)
            if self.error is not None:
                raise self.error
            return await super().load_page_evidence(
                url,
                on_stage=on_stage,
                challenge_deadline=challenge_deadline,
                settle_seconds=settle_seconds,
                empty_session=empty_session,
            )

    low_level = FailingEvidenceRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )

    evidence = await runtime.load_page_evidence("https://example.org/learn", settle_seconds=3)
    assert low_level.settle_limits == [3]
    low_level.error = RuntimeError("provider-private-diagnostic")
    with pytest.raises(BrowserProviderError) as raised:
        await runtime.load_page_evidence("https://example.org/learn")

    assert evidence.path == "/learn"
    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert "provider-private-diagnostic" not in str(raised.value)


async def test_hosted_runtime_passes_the_stage_observer_to_its_browser() -> None:
    """ADR-0128 amendment: the service hears each stage the browser enters."""

    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=FakeStatefulRuntime(),
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )
    stages: list[BrowserVerificationStage] = []

    await runtime.load_page_evidence("https://example.org/learn", on_stage=stages.append)

    assert stages == [BrowserVerificationStage.NAVIGATE]


async def test_observation_carries_facts_beside_it() -> None:
    """ADR-0129: the hosted runtime hands on the facts of the revision it observed."""

    facts = BrowserObservationFacts(
        revision="r1",
        elements={"r1:0": BrowserElementFacts(field_kind=BrowserFieldKind.NONE)},
    )

    class FactualRuntime(FakeStatefulRuntime):
        def facts(self, revision: str) -> BrowserObservationFacts | None:
            return facts if revision == "r1" else None

    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=FactualRuntime(),
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )

    assert runtime.facts("r1") == facts
    assert runtime.facts("r2") is None


async def test_a_constrained_act_reaches_the_playwright_runtime() -> None:
    """ADR-0129: the live recheck runs where the page is, with the service's clock."""

    low_level = FakeStatefulRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )
    constraint = BrowserDispatchConstraint(
        grant_kind="task",
        origins=("https://example.org",),
        path_prefix="/lesson",
        not_after=datetime(2026, 9, 25, 12, 30, tzinfo=UTC),
        consequence_ceiling="unknown",
        max_text_characters=256,
    )
    now = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
    action = BrowserAction(kind=BrowserActionKind.CLICK, expected_revision="r1", ref="r1:0")

    await runtime.act_within_grant(action, constraint, now=now)
    await runtime.act(action)

    assert low_level.constrained == [(constraint, now), (None, None)]


async def test_hosted_runtime_forwards_typed_extraction_and_checks_automation_guard() -> None:
    from agent_core.domain.browser_extraction import BrowserExtractionRequest
    from tests.unit.test_browser_extraction import extracted_page, extraction_arguments

    class ExtractingRuntime(FakeStatefulRuntime):
        checked = False

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            return extracted_page(request)

        async def check_automation_ready(self) -> None:
            self.checked = True

    low_level = ExtractingRuntime()
    hosted = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )
    request = BrowserExtractionRequest.model_validate(extraction_arguments()["extract"])
    result = await hosted.extract(request)
    assert result.extraction is not None and low_level.checked


async def test_evidence_failure_after_dispatch_stays_uncertain() -> None:
    class UnavailableAfterAction(FakeStatefulRuntime):
        checks = 0

        async def check_automation_ready(self) -> None:
            self.checks += 1
            if self.checks > 1:
                raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)

    low_level = UnavailableAfterAction()
    hosted = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=lambda *args, **kwargs: None,  # type: ignore[arg-type]
    )
    with pytest.raises(BrowserProviderError, match="outcome_unknown"):
        await hosted.act(
            BrowserAction(kind=BrowserActionKind.CLICK, expected_revision="r", ref="x")
        )
    assert low_level.checks == 2


async def test_headed_agent_checks_authentication_but_ceremony_can_load_login() -> None:
    """Headed is a launch mode, independent of an interactive sign-in ceremony."""

    class LoginRuntime(FakeStatefulRuntime):
        async def check_automation_ready(self) -> None:
            raise BrowserProviderError("tool.browser.authentication_required", retryable=False)

    async def proxy_factory(*args: object, **kwargs: object) -> FakeProxy:
        return FakeProxy()

    for interactive in (False, True):
        low_level = LoginRuntime()
        hosted = HostedPlaywrightSessionRuntime(
            tenant_id="tenant-a", runtime=low_level, proxy_factory=proxy_factory
        )
        await hosted.start(b'{"format_version":1}', ("https://example.org",), headed=True)
        if interactive:
            # The service opts into this mode only for its trusted ceremony/verification.
            enable_ceremony = getattr(hosted, "set_interactive_authentication", None)
            if enable_ceremony is not None:
                enable_ceremony()
            assert (await hosted.navigate("https://example.org/login")).url.endswith("/login")
        else:
            with pytest.raises(BrowserProviderError, match="authentication_required"):
                await hosted.navigate("https://example.org/login")
        assert low_level.started is not None and low_level.started[3] is True
        await hosted.close()


class RecordingProxies:
    """A proxy factory that remembers each proxy it handed out."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.proxies: list[FakeProxy] = []

    async def __call__(self, policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        del policy, tenant_id
        if self.error is not None:
            raise self.error
        self.proxies.append(FakeProxy())
        return self.proxies[-1]


def test_hosted_runtime_requires_a_tenant() -> None:
    with pytest.raises(ValueError, match="requires a tenant"):
        HostedPlaywrightSessionRuntime(
            tenant_id="", runtime=FakeStatefulRuntime(), proxy_factory=RecordingProxies()
        )


async def test_a_browser_that_fails_to_start_closes_its_proxy_and_can_start_again() -> None:
    """A failed start leaves no proxy listening and does not count as started."""

    class FailsOnce(FakeStatefulRuntime):
        failures = 1

        async def start(
            self,
            proxy_url: str,
            allowed_origins: tuple[str, ...],
            *,
            storage_state: dict[str, object],
            headed: bool,
        ) -> None:
            if self.failures:
                self.failures -= 1
                raise RuntimeError("chromium did not launch")
            await super().start(
                proxy_url, allowed_origins, storage_state=storage_state, headed=headed
            )

    low_level = FailsOnce()
    proxies = RecordingProxies()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=proxies
    )

    with pytest.raises(RuntimeError, match="chromium did not launch"):
        await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)

    assert [proxy.closed for proxy in proxies.proxies] == [True]
    assert low_level.closed is True
    assert low_level.started is None

    await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)

    assert [proxy.closed for proxy in proxies.proxies] == [True, False]
    # A profile that was never sealed starts from an empty Playwright state.
    assert low_level.started is not None
    assert low_level.started[2] == {"cookies": [], "origins": []}


async def test_a_proxy_that_cannot_start_closes_the_browser_and_keeps_its_error() -> None:
    low_level = FakeStatefulRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a",
        runtime=low_level,
        proxy_factory=RecordingProxies(OSError("no free port")),
    )

    with pytest.raises(OSError, match="no free port"):
        await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)

    assert low_level.started is None
    assert low_level.closed is True


async def test_a_failed_cleanup_never_hides_why_the_browser_did_not_start() -> None:
    class Broken(FakeStatefulRuntime):
        async def start(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            raise RuntimeError("chromium did not launch")

        async def close(self) -> None:
            raise RuntimeError("nothing to close")

    proxies = RecordingProxies()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=Broken(), proxy_factory=proxies
    )

    with pytest.raises(RuntimeError, match="chromium did not launch"):
        await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)

    assert [proxy.closed for proxy in proxies.proxies] == [True]


@pytest.mark.parametrize(
    "origins",
    [
        (),
        ("https://example.org", "https://example.org"),
        # Two spellings of one origin are one origin.
        ("https://example.org", "https://EXAMPLE.org/"),
    ],
)
async def test_hosted_runtime_requires_unique_origins_before_any_proxy(
    origins: tuple[str, ...],
) -> None:
    low_level = FakeStatefulRuntime()
    proxies = RecordingProxies()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=proxies
    )

    with pytest.raises(ValueError, match="unique origins"):
        await runtime.start(b'{"format_version":1}', origins, headed=False)

    assert proxies.proxies == []
    assert low_level.started is None


async def test_a_started_runtime_ignores_a_second_start() -> None:
    low_level = FakeStatefulRuntime()
    proxies = RecordingProxies()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=proxies
    )
    await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)
    first = low_level.started

    await runtime.start(b"not-json", ("https://elsewhere.example",), headed=True)

    assert low_level.started is first
    assert len(proxies.proxies) == 1


async def test_close_releases_the_proxy_even_when_the_browser_fails_to_close() -> None:
    class StuckRuntime(FakeStatefulRuntime):
        async def close(self) -> None:
            raise RuntimeError("browser would not exit")

    proxies = RecordingProxies()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=StuckRuntime(), proxy_factory=proxies
    )
    await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)

    with pytest.raises(RuntimeError, match="browser would not exit"):
        await runtime.close()

    assert [proxy.closed for proxy in proxies.proxies] == [True]
    # The runtime is no longer started, so a later start takes a proxy of its own.
    await runtime.start(b'{"format_version":1}', ("https://example.org",), headed=False)
    assert [proxy.closed for proxy in proxies.proxies] == [True, False]


async def test_hosted_runtime_refuses_to_seal_oversized_storage_state() -> None:
    low_level = FakeStatefulRuntime(
        storage={
            "cookies": [{"name": "session", "value": "x" * MAXIMUM_PROFILE_MATERIAL_BYTES}],
            "origins": [],
        }
    )
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=RecordingProxies()
    )

    with pytest.raises(ValueError, match="material exceeds its bound"):
        await runtime.storage_state()


async def test_hosted_runtime_normalizes_a_failed_second_look() -> None:
    """ADR-0297: the later look keeps the first load's stable failure codes."""

    class FailingLookRuntime(FakeStatefulRuntime):
        error: Exception | None = None

        async def look_again_by(
            self, url: str, *, observed_seconds: float, deadline: float
        ) -> BrowserPageEvidence:
            if self.error is not None:
                raise self.error
            return await super().look_again_by(
                url, observed_seconds=observed_seconds, deadline=deadline
            )

    low_level = FailingLookRuntime()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=RecordingProxies()
    )

    evidence = await runtime.look_again_by(
        "https://example.org/learn", observed_seconds=4.0, deadline=9.0
    )
    low_level.error = RuntimeError("provider-private-diagnostic")
    with pytest.raises(BrowserProviderError) as unavailable:
        await runtime.look_again_by("https://example.org/learn", observed_seconds=4.0, deadline=9.0)
    low_level.error = BrowserProviderError("tool.browser.url_disallowed", retryable=False)
    with pytest.raises(BrowserProviderError) as disallowed:
        await runtime.look_again_by("https://example.org/learn", observed_seconds=4.0, deadline=9.0)

    assert (evidence.path, evidence.observed_seconds) == ("/learn", 4.0)
    assert unavailable.value.reason_code == "tool.browser.provider_unavailable"
    assert unavailable.value.retryable is True
    assert "provider-private-diagnostic" not in str(unavailable.value)
    assert disallowed.value is low_level.error


async def test_an_act_refused_before_dispatch_never_reaches_the_page() -> None:
    class SignedOut(FakeStatefulRuntime):
        async def check_automation_ready(self) -> None:
            raise BrowserProviderError("tool.browser.authentication_required", retryable=False)

    low_level = SignedOut()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=RecordingProxies()
    )
    action = BrowserAction(kind=BrowserActionKind.CLICK, expected_revision="r1", ref="r1:0")

    with pytest.raises(BrowserProviderError, match="authentication_required"):
        await runtime.act(action)

    assert low_level.constrained == []


async def test_a_sign_in_screen_after_an_act_is_an_interruption_not_a_failure() -> None:
    """The act was dispatched, so a sign-in page afterwards reports needs_user."""

    class SignedOutAfterwards(FakeStatefulRuntime):
        checks = 0

        async def check_automation_ready(self) -> None:
            self.checks += 1
            if self.checks > 1:
                raise BrowserProviderError("tool.browser.authentication_required", retryable=False)

    low_level = SignedOutAfterwards()
    runtime = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=low_level, proxy_factory=RecordingProxies()
    )
    action = BrowserAction(kind=BrowserActionKind.CLICK, expected_revision="r1", ref="r1:0")

    observation = await runtime.act(action)

    assert low_level.constrained == [(None, None)]
    assert observation.interruption == "needs_user"
    assert (observation.url, observation.revision) == ("https://example.org", "r2")
