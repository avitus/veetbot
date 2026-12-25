"""Website resources load without granting their origins navigation authority."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_core.adapters.browser.playwright import PythonPlaywrightRuntime
from agent_core.domain.browser import BrowserProviderError


@dataclass
class DocumentSession:
    """Record decisions at Chromium's pre-dispatch redirect boundary."""

    commands: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    async def send(self, method: str, parameters: dict[str, str]) -> None:
        """Capture the continuation or refusal for a paused document request."""
        self.commands.append((method, parameters))


@pytest.mark.parametrize(
    ("url", "frame_id", "allowed"),
    [
        ("https://site.example/login", "main", True),
        ("https://static.other.example/redirect", "main", False),
        ("https://verify.other.example/challenge", "child", True),
        ("https://verify.other.example/challenge", "", False),
        ("http://verify.other.example/challenge", "child", False),
        ("https://metadata.internal/token", "child", False),
    ],
)
async def test_each_document_hop_is_checked_before_dispatch(
    url: str, frame_id: str, allowed: bool
) -> None:
    """Resource permission never grants a redirect permission, including on reuse."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://site.example",)
    runtime._main_frame_id = "main"
    session = DocumentSession()
    runtime._document_session = session  # type: ignore[assignment]
    await runtime._route(
        session,  # type: ignore[arg-type]
        {
            "requestId": "asset",
            "resourceType": "Script",
            "request": {"url": "https://static.other.example/app.js"},
        },
    )
    assert session.commands.pop() == ("Fetch.continueRequest", {"requestId": "asset"})

    await runtime._guard_document_request(
        {"requestId": "redirect-hop", "frameId": frame_id, "request": {"url": url}}
    )

    parameters = {"requestId": "redirect-hop"}
    if not allowed:
        parameters["errorReason"] = "BlockedByClient"
    assert session.commands == [
        ("Fetch.continueRequest" if allowed else "Fetch.failRequest", parameters)
    ]
    assert runtime._disallowed_navigation is (not allowed and frame_id == "main")


@pytest.mark.parametrize("kind", ["Fetch", "XHR"])
@pytest.mark.parametrize(
    ("navigation_only", "method", "url", "allowed"),
    [
        (True, "GET", "https://site.example/chapter/2", True),
        (True, "GET", "https://site.example/inbox", False),
        (True, "GET", "https://outside.example/leak", False),
        (True, "POST", "https://site.example/chapter/2", False),
        (False, "POST", "https://outside.example/inbox", True),
    ],
)
async def test_script_request_hops_stay_inside_a_navigation_only_act(
    kind: str, navigation_only: bool, method: str, url: str, allowed: bool
) -> None:
    """ADR-0386: a refused script request is not a refused page navigation."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://site.example",)
    runtime._main_frame_id = "main"
    session = DocumentSession()
    runtime._document_session = session  # type: ignore[assignment]
    runtime._navigation_only = navigation_only
    if navigation_only:
        runtime._document_fence = (frozenset({"https://site.example"}), "/")

    await runtime._guard_document_request(
        {
            "requestId": "hop",
            "networkId": "request",
            "frameId": "main",
            "resourceType": kind,
            "request": {"url": url, "method": method},
        }
    )

    assert [name for name, _ in session.commands] == [
        "Fetch.continueRequest" if allowed else "Fetch.failRequest"
    ]
    assert not runtime._disallowed_navigation
    assert not runtime._fence_refused_page


@dataclass
class ResourceRoute:
    """Capture a browser request decision without performing network I/O."""

    url: str
    navigation: bool = False
    child_frame: bool = False
    continued: bool = False
    aborted: bool = False

    @property
    def request(self) -> SimpleNamespace:
        """Expose request metadata provided by the browser, not page content."""
        return SimpleNamespace(
            url=self.url,
            is_navigation_request=lambda: self.navigation,
            frame=SimpleNamespace(parent_frame=object() if self.child_frame else None),
        )

    async def continue_(self) -> None:
        """Record permission to send the request."""
        self.continued = True

    async def abort(self, _reason: str) -> None:
        """Record refusal before the request reaches the network."""
        self.aborted = True


@pytest.mark.parametrize(
    ("url", "navigation", "child_frame", "allowed"),
    [
        ("https://static.other.example/app.js", False, False, True),
        ("https://api.other.example/session", False, False, True),
        ("https://verify.other.example/challenge", True, True, True),
        ("https://static.other.example/account", True, False, False),
        ("https://site.example/login", True, False, True),
        ("http://static.other.example/app.js", False, False, False),
        ("https://127.0.0.1/app.js", False, False, False),
        ("https://metadata.internal/app.js", False, False, False),
        ("https://static.other.example:8443/app.js", False, False, False),
        ("https://user@static.other.example/app.js", False, False, False),
    ],
)
async def test_page_resource_permission_does_not_grant_navigation(
    url: str, navigation: bool, child_frame: bool, allowed: bool
) -> None:
    """Public assets and verification frames work with only the website origin."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://site.example",)
    runtime._main_frame_id = "main"
    session = Mock(send=AsyncMock(return_value={"targetInfos": []}))
    await runtime._route(
        session,
        {
            "requestId": "resource",
            "resourceType": "Document" if navigation else "Script",
            "frameId": "child" if child_frame else "main",
            "request": {"url": url},
        },
    )
    assert session.send.call_args.args[0] == (
        "Fetch.continueRequest" if allowed else "Fetch.failRequest"
    )
    assert runtime._allowed_origins == ("https://site.example",)


def test_embedded_verification_is_not_a_refused_top_level_redirect() -> None:
    """A CAPTCHA frame must not poison the main-page navigation result."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://site.example",)
    route = ResourceRoute("https://verify.other.example/challenge", True, True)

    runtime._track_navigation(route.request)  # type: ignore[arg-type]

    assert runtime._disallowed_navigation is False


async def test_script_requests_are_paused_only_once_a_read_navigation_needs_it() -> None:
    """ADR-0386: ordinary browsing never depends on this guard answering, and a
    click whose guard cannot start is refused before it is sent."""
    runtime = PythonPlaywrightRuntime()
    session = DocumentSession()
    runtime._document_session = session  # type: ignore[assignment]

    await runtime._guard_script_requests()
    await runtime._guard_script_requests()

    assert len(session.commands) == 1, "the guard starts once and then stays for late redirects"
    [(method, parameters)] = session.commands
    assert method == "Fetch.enable"
    assert {pattern["resourceType"] for pattern in parameters["patterns"]} == {  # type: ignore[index]
        "Document",
        "Fetch",
        "XHR",
    }

    runtime._script_request_fences["request"] = (frozenset({"https://site.example"}), "/")
    await runtime.close()
    assert not runtime._script_request_fences
    runtime._document_session = session  # type: ignore[assignment]
    await runtime._guard_script_requests()
    assert len(session.commands) == 2, "a restarted browser starts its own guard"


async def test_a_click_is_refused_when_the_script_guard_cannot_start() -> None:
    runtime = PythonPlaywrightRuntime()
    with pytest.raises(BrowserProviderError) as failure:
        await runtime._guard_script_requests()
    assert failure.value.reason_code == "tool.browser.grant_not_applicable"


@pytest.mark.parametrize(
    ("resource", "redirected", "allowed"),
    [
        ("Fetch", True, True),
        ("XHR", True, True),
        ("Fetch", False, False),
        ("Document", True, False),
    ],
)
async def test_a_script_redirect_keeps_the_policy_its_request_started_under(
    resource: str, redirected: bool, allowed: bool
) -> None:
    """A 307 of a POST begun before a read-only act is not that act's request."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://site.example",)
    runtime._main_frame_id = "main"
    runtime._navigation_only = True
    runtime._document_fence = (frozenset({"https://site.example"}), "/")
    session = DocumentSession()
    event = {
        "requestId": "hop",
        "networkId": "earlier",
        "frameId": "main",
        "resourceType": resource,
        "request": {"url": "https://site.example/save", "method": "POST"},
    }
    if redirected:
        event["redirectedRequestId"] = "first"

    await runtime._route(session, event)  # type: ignore[arg-type]

    assert [name for name, _ in session.commands] == [
        "Fetch.continueRequest" if allowed else "Fetch.failRequest"
    ]
