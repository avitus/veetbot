"""Playwright browser provider isolation and origin behavior.

These cases drive the runtime through fakes and run in the fast suite. Cases
that need a real Chromium live in ``test_browser_playwright_real_chromium``,
which imports the shared page helpers below (``lesson_pages`` and friends).
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import playwright
import pytest
import zstandard
from playwright.async_api import ElementHandle, Locator, Page
from playwright.async_api import Error as PlaywrightError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route

from agent_core.adapters.browser import playwright as playwright_adapter
from agent_core.adapters.browser.page_structure import REGION_SCRIPT
from agent_core.adapters.browser.page_text import READABLE_TEXT_SCRIPT
from agent_core.adapters.browser.playwright import (
    USE_INSPECTION_ELEMENT_BOUND,
    PlaywrightBrowserProvider,
    PythonPlaywrightRuntime,
    _copies_still_inert,
    _element_facts,
    _inspected_use_references,
)
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserAuthenticationStatus,
    BrowserDispatchConstraint,
    BrowserInteractiveEvent,
    BrowserObservation,
    BrowserPageEvidence,
    BrowserProviderError,
    BrowserTargetFacts,
    BrowserVerificationStage,
)
from agent_core.domain.execution import EgressMode, EgressPolicy
from tests.real_browser_support import RealBrowserRuntime, local_https_site, require_real_browser


@pytest.mark.parametrize(
    "elements", [USE_INSPECTION_ELEMENT_BOUND, USE_INSPECTION_ELEMENT_BOUND + 1]
)
async def test_use_inspection_reads_the_document_only_within_the_element_bound(
    elements: int,
) -> None:
    """ADR-0263: the pierced document read grows with the page, so a page past the
    bound is never read and every external reference on it stays opaque."""
    session = Mock()
    session.detach = AsyncMock()
    session.send = AsyncMock(
        return_value={
            "root": {
                "nodeType": 9,
                "documentURL": "https://portal.example/",
                "baseURL": "https://portal.example/",
                "children": [
                    {
                        "nodeType": 1,
                        "localName": "use",
                        "attributes": ["href", "/sprite.svg#menu"],
                        "children": [],
                        "shadowRoots": [
                            {
                                "nodeType": 11,
                                "shadowRootType": "user-agent",
                                "children": [
                                    {
                                        "nodeType": 1,
                                        "localName": "symbol",
                                        "attributes": [],
                                        "children": [],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        }
    )
    page = Mock()
    page.evaluate = AsyncMock(return_value=elements)
    page.context.new_cdp_session = AsyncMock(return_value=session)

    references = await _inspected_use_references(page)

    if elements > USE_INSPECTION_ELEMENT_BOUND:
        assert references == []
        page.context.new_cdp_session.assert_not_awaited()
    else:
        page.context.new_cdp_session.assert_awaited_once_with(page)
        session.send.assert_awaited_once_with("DOM.getDocument", {"depth": -1, "pierce": True})
        assert references == ["https://portal.example/sprite.svg#menu"]


@pytest.mark.parametrize("change", [None, "copy_changed", "retargeted", "walk_overflowed"])
async def test_a_grant_constrained_click_reads_its_inspected_copies_again_before_the_click(
    monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    """ADR-0263: the click guard cannot see inside a user-agent shadow root, so
    immediately before the click the selected element's own external references
    must still lie within the ones its live read relied on, and every relied-on
    copy must still be inert; a retargeted ``<use>``, a changed copy, or an
    element the walk cannot bound refuses the act instead of clicking."""
    sprite = "https://portal.example/sprite.svg#menu"
    still_inert = change is None
    reads: list[str] = []

    async def inspected(page: Any) -> list[str]:
        reads.append("inspect")
        return [] if change == "copy_changed" else [sprite]

    monkeypatch.setattr(playwright_adapter, "_inspected_use_references", inspected)
    handle = Mock()
    handle.click = AsyncMock()
    handle.evaluate = AsyncMock(
        return_value={
            None: [sprite],
            "copy_changed": [sprite],
            "retargeted": ["https://portal.example/other.svg#menu"],
            "walk_overflowed": None,
        }[change]
    )
    assert await _copies_still_inert(Mock(), handle, [sprite]) is still_inert
    guard = Mock()
    guard.evaluate = AsyncMock(return_value=False)
    guard.dispose = AsyncMock()
    runtime = PythonPlaywrightRuntime()
    runtime._forget_observation = AsyncMock()  # type: ignore[method-assign]
    action = BrowserAction(kind=BrowserActionKind.CLICK, ref="e1", expected_revision="r1")

    if still_inert:
        await runtime._dispatch(Mock(), handle, action, [guard], relied_copies=[sprite])
        assert [call.kwargs.get("trial") for call in handle.click.await_args_list] == [True, None]
    else:
        with pytest.raises(BrowserProviderError) as refused:
            await runtime._dispatch(Mock(), handle, action, [guard], relied_copies=[sprite])
        assert refused.value.reason_code == "tool.browser.grant_not_applicable"
        assert [call.kwargs.get("trial") for call in handle.click.await_args_list] == [True]
        runtime._forget_observation.assert_awaited_once()
    assert len(reads) == (2 if change in (None, "copy_changed") else 0)
    guard.dispose.assert_awaited()


@pytest.mark.parametrize("overflow", [True, None])
async def test_live_coverage_refuses_a_read_whose_external_references_overflowed(
    overflow: bool | None,
) -> None:
    """ADR-0263: the element read lists at most 64 external references; one past
    them was neither inspected nor rechecked, so the live check refuses the act
    rather than trusting the truncated list (a missing flag is the same refusal)."""
    runtime = PythonPlaywrightRuntime()
    handle = Mock()
    handle.evaluate = AsyncMock(side_effect=AssertionError("the overflow refuses before any read"))
    metadata = {"overlong": False, "externalUsesOverflow": overflow}

    covered = await runtime._live_coverage(
        Mock(),
        handle,
        BrowserAction(kind=BrowserActionKind.CLICK, ref="e1", expected_revision="r1"),
        Mock(),
        metadata,
        now=datetime(2026, 10, 28, tzinfo=UTC),
    )

    assert covered is False


@pytest.mark.parametrize("overflow", [False, True])
def test_an_element_with_more_external_references_than_the_read_lists_is_opaque(
    overflow: bool,
) -> None:
    """ADR-0263: an element that met more than 64 external references may reach a
    target no one listed, so its facts carry a target outside every origin and a
    task grant refuses it before spending a use."""
    metadata = {"labels": {}, "overlong": False, "opaque": False, "externalUsesOverflow": overflow}

    element = _element_facts(metadata, name="Continue", page_url="https://portal.example/")

    if overflow:
        assert element.link_target == BrowserTargetFacts(same_origin=False, first_segment=None)
    else:
        assert element.link_target is None


@pytest.mark.parametrize("stage", ["attach", "identify", "destroy", "confirm"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_popup_close_failure_ends_the_browser_session(stage: str, cancelled: bool) -> None:
    """An interrupted popup close cannot leave a usable browser context behind."""
    error = asyncio.CancelledError() if cancelled else PlaywrightError("target unavailable")
    session = Mock()
    session.detach = AsyncMock()
    session.send = AsyncMock(
        side_effect=[
            error if stage == "identify" else {"targetInfo": {"targetId": "popup"}},
            error if stage == "destroy" else {},
        ]
    )
    context = Mock()
    context.new_cdp_session = AsyncMock(return_value=session)
    if stage == "attach":
        context.new_cdp_session.side_effect = error
    context.close = AsyncMock()
    browser = Mock()
    browser.close = AsyncMock()
    popup = Mock()
    popup.context = context
    popup.is_closed.return_value = False
    popup.wait_for_event = AsyncMock(side_effect=error if stage == "confirm" else None)
    runtime = PythonPlaywrightRuntime()
    runtime._context = context
    runtime._browser = browser
    runtime._page = Mock()

    with pytest.raises(type(error)):
        await runtime._close_popup(popup)

    context.close.assert_awaited_once()
    browser.close.assert_awaited_once()
    with pytest.raises(BrowserProviderError) as unavailable:
        await runtime.observe()
    assert unavailable.value.reason_code == "tool.browser.profile_unavailable"


@pytest.mark.parametrize("cookie", [None, "synthetic_session=existing"])
async def test_popup_response_policy_preserves_cookies_and_existing_csp(cookie: str | None) -> None:
    """Popup denial must add to the site's policy without replacing response headers."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={
                "content-type": "text/html",
                "set-cookie": "synthetic_session=ready; Secure; HttpOnly",
                "content-security-policy": "default-src 'self'",
            },
            stream=httpx.ByteStream(b"<title>Ready</title>"),
        )

    route = _headed_document_route({"accept": "text/html"} | ({"cookie": cookie} if cookie else {}))
    runtime = PythonPlaywrightRuntime()
    runtime._document_transport = httpx.MockTransport(respond)

    session = Mock(send=AsyncMock())
    await runtime._route_headed_document(session, route)

    assert len(requests) == 1
    assert requests[0].headers.get("cookie") == cookie
    session.send.assert_awaited_once()
    command, parameters = session.send.call_args.args
    assert command == "Fetch.fulfillRequest"
    assert parameters["responseCode"] == 200
    assert base64.b64decode(parameters["body"]) == b"<title>Ready</title>"
    fields = [(header["name"], header["value"]) for header in parameters["responseHeaders"]]
    assert ("set-cookie", "synthetic_session=ready; Secure; HttpOnly") in fields
    assert ("content-type", "text/html") in fields
    assert ("content-security-policy", "default-src 'self'") in fields
    policy = dict(fields)["content-security-policy"]
    assert policy.startswith("sandbox ")
    directives = policy.split()
    assert "allow-scripts" in directives
    assert "allow-same-origin" in directives
    assert "allow-forms" in directives
    assert "allow-popups" not in directives
    assert "allow-popups-to-escape-sandbox" not in directives


def _headed_document_route(headers: dict[str, str]) -> dict[str, Any]:
    return {
        "requestId": "doc",
        "request": {"url": "https://site.example/", "method": "GET", "headers": headers},
    }


async def test_headed_document_stops_reading_at_transfer_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A streamed response with no declared length is closed at the byte limit."""

    class Document(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"<!doctype html>"
            yield b"<title>Example</title>"
            pytest.fail("The transport read past the limit")

        async def aclose(self) -> None:
            self.closed = True

    stream = Document()
    route = _headed_document_route({})
    runtime = PythonPlaywrightRuntime()
    runtime._document_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=stream)
    )
    monkeypatch.setattr(playwright_adapter, "_MAX_DOCUMENT_BYTES", 20)

    session = Mock(send=AsyncMock())
    await runtime._route_headed_document(session, route)

    session.send.assert_awaited_once_with(
        "Fetch.failRequest", {"requestId": "doc", "errorReason": "Failed"}
    )
    assert stream.closed


def test_headed_document_enforces_decoded_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ordinary gzip document is checked against the decoded byte budget."""
    html = b"<!doctype html><title>Example site</title><p>Example page content</p>"
    encoded = bytearray(gzip.compress(html))
    monkeypatch.setattr(playwright_adapter, "_MAX_DOCUMENT_BYTES", len(html))
    assert playwright_adapter._decode_document(encoded, "gzip") == html

    monkeypatch.setattr(playwright_adapter, "_MAX_DOCUMENT_BYTES", len(html) - 1)
    with pytest.raises(ValueError, match="Decoded document exceeds byte limit"):
        playwright_adapter._decode_document(encoded, "gzip")


@pytest.mark.parametrize("frames", [1, 2])
def test_a_zstd_document_must_carry_every_whole_frame(
    monkeypatch: pytest.MonkeyPatch, frames: int
) -> None:
    """A stream cut inside its checksum decodes in full, yet its end never arrived."""
    html = b"<!doctype html><title>Example site</title>" + b"<p>Page content</p>" * 200
    encoded = zstandard.ZstdCompressor(write_checksum=True).compress(html) * frames
    assert playwright_adapter._decode_document(bytearray(encoded), "zstd") == html * frames

    with pytest.raises(ValueError, match="Incomplete zstd document"):
        playwright_adapter._decode_document(bytearray(encoded[:-1]), "zstd")

    monkeypatch.setattr(playwright_adapter, "_MAX_DOCUMENT_BYTES", len(html) * frames - 1)
    with pytest.raises(ValueError, match="Decoded document exceeds byte limit"):
        playwright_adapter._decode_document(bytearray(encoded), "zstd")


async def test_incomplete_document_upload_is_not_sent() -> None:
    runtime = PythonPlaywrightRuntime()
    transport = AsyncMock()
    runtime._document_transport = transport
    event = _headed_document_route({})
    event["request"].update(method="POST", hasPostData=True, postDataEntries=[{}])
    session = Mock(send=AsyncMock())
    await runtime._route_headed_document(session, event)
    transport.handle_async_request.assert_not_awaited()
    session.send.assert_awaited_once_with(
        "Fetch.failRequest", {"requestId": "doc", "errorReason": "Failed"}
    )


async def test_headed_document_failure_aborts_without_retrying() -> None:
    """A failed document exchange must not replay a potentially mutating form."""
    requests: list[httpx.Request] = []

    def fail(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadError("connection reset")

    route = _headed_document_route({})
    route["request"].update(
        method="POST", postDataEntries=[{"bytes": base64.b64encode(b"answer=salve").decode()}]
    )
    runtime = PythonPlaywrightRuntime()
    runtime._document_transport = httpx.MockTransport(fail)

    session = Mock(send=AsyncMock())
    await runtime._route_headed_document(session, route)

    assert [(request.method, request.content) for request in requests] == [
        ("POST", b"answer=salve")
    ]
    session.send.assert_awaited_once_with(
        "Fetch.failRequest", {"requestId": "doc", "errorReason": "Failed"}
    )


async def test_observation_pipelines_slow_controls_with_bounded_concurrency() -> None:
    """Independent browser replies must not serialize a large login page's startup."""
    active = 0
    peak = 0
    overlapping = asyncio.Event()

    async def visible() -> bool:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active >= 2:
            overlapping.set()
        await overlapping.wait()
        return True

    async def disabled() -> bool:
        nonlocal active
        await asyncio.sleep(0)
        active -= 1
        return False

    handles = []
    for index in range(32):
        handle = AsyncMock(spec=ElementHandle)
        handle.is_visible.side_effect = visible
        handle.is_disabled.side_effect = disabled
        handle.evaluate.return_value = {
            "tag": "button",
            "role": None,
            "inputType": None,
            "name": f"Control {index}",
        }
        handles.append(handle)
    controls = Mock(spec=Locator)
    controls.element_handles = AsyncMock(return_value=handles)
    body = Mock(spec=Locator)
    body.inner_text = AsyncMock(return_value="Login page")
    page = Mock(spec=Page)
    page.evaluate_handle = AsyncMock(side_effect=partial(region_capture_for, page))
    page.url = "https://site.example/login"
    page.title = AsyncMock(return_value="Sign in")
    page.locator.side_effect = lambda selector: body if selector == "body" else controls
    page.evaluate = AsyncMock(
        side_effect=lambda script, *args: (
            readable_text("Login page")
            if script == READABLE_TEXT_SCRIPT
            else empty_structure()
            if script == REGION_SCRIPT
            else [True] * len(handles)
        )
    )

    observation = await asyncio.wait_for(PythonPlaywrightRuntime()._observation(page), 1)

    assert 2 <= peak <= 8
    assert active == 0
    assert [element.name for element in observation.elements] == [
        f"Control {index}" for index in range(32)
    ]


async def test_observation_keeps_the_element_snapshot_when_the_page_replaces_controls() -> None:
    """A changing login form must not wait for a vanished indexed selector."""
    handle = AsyncMock(spec=ElementHandle)
    handle.is_visible.return_value = True
    handle.get_attribute.return_value = None
    handle.evaluate.side_effect = lambda expression: (
        {"tag": "button", "role": None, "inputType": None, "name": "Log in"}
        if "getAttribute" in expression
        else "button"
    )
    handle.inner_text.return_value = "Log in"
    handle.is_disabled.return_value = False

    changing_control = Mock(spec=Locator)
    changing_control.is_visible = AsyncMock(return_value=True)
    changing_control.element_handle = AsyncMock(return_value=handle)
    changing_control.get_attribute = AsyncMock(return_value=None)
    changing_control.evaluate = AsyncMock(
        side_effect=PlaywrightError("control disappeared while resolving its indexed selector")
    )
    controls = Mock(spec=Locator)
    controls.count = AsyncMock(return_value=1)
    controls.nth.return_value = changing_control
    controls.element_handles = AsyncMock(return_value=[handle])
    body = Mock(spec=Locator)
    body.inner_text = AsyncMock(return_value="Welcome")
    page = Mock(spec=Page)
    page.evaluate_handle = AsyncMock(side_effect=partial(region_capture_for, page))
    page.url = "https://site.example/login"
    page.title = AsyncMock(return_value="Sign in")
    page.locator.side_effect = lambda selector: body if selector == "body" else controls
    page.evaluate = AsyncMock(
        side_effect=lambda script, *args: (
            readable_text("Welcome")
            if script == READABLE_TEXT_SCRIPT
            else empty_structure()
            if script == REGION_SCRIPT
            else [True]
        )
    )
    runtime = PythonPlaywrightRuntime()

    observation = await runtime._observation(page)

    assert observation.text == "Welcome"
    assert len(observation.elements) == 1
    assert observation.elements[0].name == "Log in"
    assert observation.elements[0].role == "button"
    assert runtime._elements[observation.elements[0].ref] is handle


def readable_text(text: str) -> dict[str, Any]:
    return {"text": text, "coverage": {"scanned_nodes": 1, "scanned_text_characters": len(text)}}


async def region_capture_for(page: Any, *args: object) -> AsyncMock:
    capture = AsyncMock()
    capture.evaluate.return_value = await page.evaluate(REGION_SCRIPT)
    nodes = AsyncMock()
    nodes.get_properties.return_value = {}
    capture.get_property.return_value = nodes
    return capture


def empty_structure() -> dict[str, Any]:
    return {"regions": [], "coverage": {"scanned_nodes": 0, "omitted_regions": 0}}


def observed_page(handles: list[AsyncMock], flags: list[bool]) -> Mock:
    """A page whose controls are ``handles`` and whose visibility pass returns ``flags``."""

    controls = Mock(spec=Locator)
    controls.element_handles = AsyncMock(return_value=handles)
    body = Mock(spec=Locator)
    body.inner_text = AsyncMock(return_value="Lesson")
    page = Mock(spec=Page)
    page.evaluate_handle = AsyncMock(side_effect=partial(region_capture_for, page))
    page.url = "https://site.example/lesson"
    page.title = AsyncMock(return_value="Lesson")
    page.locator.side_effect = lambda selector: body if selector == "body" else controls
    page.evaluate = AsyncMock(
        side_effect=lambda script, *args: (
            readable_text("Lesson")
            if script == READABLE_TEXT_SCRIPT
            else empty_structure()
            if script == REGION_SCRIPT
            else flags
        )
    )
    return page


def control(name: str, *, visible: bool = True) -> AsyncMock:
    handle = AsyncMock(spec=ElementHandle)
    handle.is_visible.return_value = visible
    handle.is_disabled.return_value = False
    handle.evaluate.return_value = {"tag": "button", "role": None, "inputType": None, "name": name}
    return handle


async def test_hidden_controls_never_take_an_element_slot() -> None:
    """ADR-0130 decision 8: visibility is decided before the 256-element cap."""

    hidden = [control(f"Hidden {index}", visible=False) for index in range(300)]
    visible = [control(f"Answer {index}") for index in range(5)]
    page = observed_page(hidden + visible, [False] * 300 + [True] * 5)

    observation = await PythonPlaywrightRuntime()._observation(page)

    assert [element.name for element in observation.elements] == [
        f"Answer {index}" for index in range(5)
    ]
    for handle in hidden:
        handle.is_visible.assert_not_awaited()


async def test_observation_disposes_unkept_and_replaced_handles() -> None:
    """Handles the runtime no longer references are released in the page (decision 8)."""

    first_hidden = control("Hidden", visible=False)
    first_kept = control("Check")
    runtime = PythonPlaywrightRuntime()
    await runtime._observation(observed_page([first_hidden, first_kept], [False, True]))
    first_hidden.dispose.assert_awaited_once()
    first_kept.dispose.assert_not_awaited()

    second_kept = control("Continue")
    await runtime._observation(observed_page([second_kept], [True]))

    first_kept.dispose.assert_awaited_once()
    second_kept.dispose.assert_not_awaited()
    assert list(runtime._elements.values()) == [second_kept]


async def test_disposal_failures_never_fail_an_observation() -> None:
    stale = control("Hidden", visible=False)
    stale.dispose.side_effect = PlaywrightError("Target page, context or browser has been closed")

    observation = await PythonPlaywrightRuntime()._observation(
        observed_page([stale, control("Check")], [False, True])
    )

    assert [element.name for element in observation.elements] == ["Check"]


def removed_during_read(name: str, *, connected: bool) -> AsyncMock:
    """A control whose state read fails; ``connected`` is whether it is still on the page."""

    handle = control(name)
    handle.is_disabled.side_effect = PlaywrightError(
        "ElementHandle.is_disabled: Element is not attached to the DOM"
    )
    metadata = handle.evaluate.return_value
    handle.evaluate.side_effect = lambda expression: (
        connected if "isConnected" in expression else metadata
    )
    return handle


async def test_a_control_the_page_removes_during_observation_takes_no_slot() -> None:
    """A re-rendering page, such as a live timeline, can remove a control after
    its visibility check; like a hidden control, it takes no element slot
    instead of failing the whole observation."""

    removed = removed_during_read("Reply", connected=False)

    observation = await PythonPlaywrightRuntime()._observation(
        observed_page([control("Post"), removed, control("Like")], [True, True, True])
    )

    assert [element.name for element in observation.elements] == ["Post", "Like"]


async def test_a_state_read_failure_on_a_control_still_on_the_page_fails_the_observation() -> None:
    still_there = removed_during_read("Reply", connected=True)

    with pytest.raises(PlaywrightError):
        await PythonPlaywrightRuntime()._observation(
            observed_page([control("Post"), still_there], [True, True])
        )


async def test_observation_scans_at_most_4096_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    # The cap is read at call time, so a small cap exercises the same cut
    # without building thousands of mock handles.
    assert playwright_adapter.MAXIMUM_SCANNED_ELEMENTS == 4_096
    monkeypatch.setattr(playwright_adapter, "MAXIMUM_SCANNED_ELEMENTS", 8)
    handles = [control(f"Hidden {index}", visible=False) for index in range(12)]
    page = observed_page(handles, [False] * 8)

    await PythonPlaywrightRuntime()._observation(page)

    visibility_calls = [
        c
        for c in page.evaluate.await_args_list
        if c.args[0] not in {REGION_SCRIPT, READABLE_TEXT_SCRIPT}
    ]
    assert len(visibility_calls) == 1
    scanned = visibility_calls[0].args[1]
    assert len(scanned) == 8


@pytest.mark.parametrize("stage", ["visibility", "capture", "structure", "title", "validation"])
async def test_failed_observation_releases_all_handles_and_invalidates_revision(stage: str) -> None:
    runtime = PythonPlaywrightRuntime()
    previous = control("Old")
    await runtime._observation(observed_page([previous], [True]))
    current = [control("First"), control("Second")]
    page = observed_page(current, [True, True])
    error = PlaywrightError("capture failed")
    if stage == "visibility":
        page.evaluate.side_effect = [readable_text("Lesson"), error]
    elif stage == "capture":
        current[0].evaluate.side_effect = error
    elif stage == "structure":
        page.evaluate.side_effect = [readable_text("Lesson"), [True, True], error]
    elif stage == "title":
        page.title.side_effect = error
    else:
        page.title.return_value = "x" * 1025
    with pytest.raises((PlaywrightError, ValueError)):
        await runtime._observation(page)
    for handle in [previous, *current]:
        handle.dispose.assert_awaited_once()
    assert runtime._revision is None and runtime._facts is None and runtime._elements == {}
    assert runtime._element_offsets == {} and runtime._continuation is None


async def test_cancelled_observation_joins_captures_before_disposal() -> None:
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow_capture() -> bool:
        started.set()
        try:
            await asyncio.Future()
        finally:
            finished.set()
        return True

    handle = control("Pending")
    handle.is_visible.side_effect = slow_capture
    runtime = PythonPlaywrightRuntime()
    task = asyncio.create_task(runtime._observation(observed_page([handle], [True])))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    handle.dispose.assert_awaited_once()
    assert runtime._revision is None and runtime._elements == {}


@pytest.mark.parametrize("cancelled", [False, True])
async def test_readable_capture_failure_invalidates_previous_observation(cancelled: bool) -> None:
    runtime = PythonPlaywrightRuntime()
    previous = control("Old")
    await runtime._observation(observed_page([previous], [True]))
    page = observed_page([control("New")], [True])
    failure = asyncio.CancelledError() if cancelled else PlaywrightError("text capture failed")
    page.evaluate.side_effect = failure
    with pytest.raises(type(failure)):
        await runtime._observation(page)
    page.locator.assert_not_called()
    previous.dispose.assert_awaited_once()
    assert runtime._revision is None and runtime._facts is None and runtime._elements == {}
    assert runtime._element_offsets == {} and runtime._continuation is None


@dataclass
class FakeRuntime:
    starts: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    navigations: list[str] = field(default_factory=list)
    closed: bool = False
    fail: bool = False
    actions: list[BrowserAction] = field(default_factory=list)
    constraints: list[tuple[BrowserDispatchConstraint | None, datetime | None]] = field(
        default_factory=list
    )

    async def start(self, proxy_url: str, allowed_origins: tuple[str, ...]) -> None:
        self.starts.append((proxy_url, allowed_origins))

    async def navigate(self, url: str) -> BrowserObservation:
        if self.fail:
            raise RuntimeError("provider-private-diagnostic")
        self.navigations.append(url)
        return BrowserObservation(
            url=url,
            title="Example",
            revision="revision-1",
            text="Rendered page",
        )

    async def observe(self) -> BrowserObservation:
        return await self.navigate("https://example.org/current")

    async def act(
        self,
        action: BrowserAction,
        *,
        constraint: BrowserDispatchConstraint | None = None,
        now: datetime | None = None,
    ) -> BrowserObservation:
        self.actions.append(action)
        self.constraints.append((constraint, now))
        return BrowserObservation(
            url="https://example.org/current",
            title="Example",
            revision="revision-2",
            text="Updated page",
        )

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeProxy:
    url: str = "http://127.0.0.1:43123"
    closed: bool = False

    async def close(self) -> None:
        self.closed = True


async def test_playwright_provider_starts_with_scrubbed_egress_policy() -> None:
    runtime = FakeRuntime()
    proxy = FakeProxy()
    observed: list[tuple[EgressPolicy, str]] = []

    async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        observed.append((policy, tenant_id))
        return proxy

    provider = PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org", "https://static.example.org"),
        runtime=runtime,
        proxy_factory=start_proxy,
    )

    page = await provider.navigate("https://example.org/account")

    assert page.url == "https://example.org/account"
    assert runtime.starts == [
        (
            proxy.url,
            ("https://example.org", "https://static.example.org"),
        )
    ]
    assert observed[0][1] == "tenant-a"
    assert observed[0][0].mode is EgressMode.ALLOWLIST
    assert {(item.host, item.ports) for item in observed[0][0].destinations} == {
        ("example.org", frozenset({443})),
        ("static.example.org", frozenset({443})),
    }


async def test_playwright_provider_rejects_out_of_policy_origin_before_start() -> None:
    runtime = FakeRuntime()
    proxy_called = False

    async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        del policy, tenant_id
        nonlocal proxy_called
        proxy_called = True
        return FakeProxy()

    provider = PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,
        proxy_factory=start_proxy,
    )

    with pytest.raises(BrowserProviderError) as raised:
        await provider.navigate("https://other.example/account")

    assert raised.value.reason_code == "tool.browser.url_disallowed"
    assert raised.value.retryable is False
    assert runtime.starts == []
    assert not proxy_called


async def test_playwright_provider_normalizes_runtime_failure_and_closes_resources() -> None:
    runtime = FakeRuntime(fail=True)
    proxy = FakeProxy()

    async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        del policy, tenant_id
        return proxy

    provider = PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,
        proxy_factory=start_proxy,
    )

    with pytest.raises(BrowserProviderError) as raised:
        await provider.navigate("https://example.org/account")
    await provider.close()

    assert "provider-private-diagnostic" not in str(raised.value)
    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert raised.value.retryable is True
    assert runtime.closed
    assert proxy.closed


async def test_playwright_provider_cleans_up_when_runtime_start_fails() -> None:
    runtime = FakeRuntime()
    proxy = FakeProxy()

    async def fail_start(proxy_url: str, allowed_origins: tuple[str, ...]) -> None:
        del proxy_url, allowed_origins
        raise RuntimeError("private startup diagnostic")

    runtime.start = fail_start  # type: ignore[method-assign]

    async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        del policy, tenant_id
        return proxy

    provider = PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,
        proxy_factory=start_proxy,
    )

    with pytest.raises(BrowserProviderError) as raised:
        await provider.navigate("https://example.org/account")

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert runtime.closed
    assert proxy.closed


async def test_playwright_provider_dispatches_revision_bound_action() -> None:
    runtime = FakeRuntime()
    proxy = FakeProxy()

    async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        del policy, tenant_id
        return proxy

    provider = PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,
        proxy_factory=start_proxy,
    )
    action = BrowserAction(
        kind=BrowserActionKind.CLICK,
        expected_revision="revision-1",
        ref="revision-1:0",
    )

    observation = await provider.act(action)

    assert runtime.actions == [action]
    assert observation.revision == "revision-2"


async def test_playwright_runtime_close_resets_state_when_home_cleanup_fails() -> None:
    class FailingTemporaryHome:
        def cleanup(self) -> None:
            raise OSError("synthetic cleanup failure")

    runtime = PythonPlaywrightRuntime()
    runtime._temporary_home = FailingTemporaryHome()  # type: ignore[assignment]
    runtime._revision = "stale-revision"
    runtime._elements = {"stale": object()}  # type: ignore[dict-item]
    runtime._sign_in_entered = True

    await runtime.close()

    assert runtime._temporary_home is None
    assert runtime._browser is None
    assert runtime._context is None
    assert runtime._page is None
    assert runtime._revision is None
    assert runtime._elements == {}
    assert runtime._sign_in_entered is False


@dataclass(eq=False)
class FakeNavigationRequest:
    url: str
    resource_type: str = "document"

    @property
    def frame(self) -> SimpleNamespace:
        """Expose the main-frame identity supplied with a navigation request."""
        return SimpleNamespace(parent_frame=None)

    def is_navigation_request(self) -> bool:
        """Identify the fake request as a top-level navigation hop."""
        return True


class FakeRedirectingPage:
    """Report the navigation requests Chromium emits, then fail like a refused tunnel."""

    def __init__(self, hops: list[str]) -> None:
        """Initialize the fake navigation event state for this regression."""
        self.hops = hops
        self.url = "about:blank"
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        """Capture browser event callbacks for deterministic navigation simulation."""
        self.handlers.setdefault(event, []).append(handler)

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        """Simulate redirect events and the configured navigation outcome."""
        del wait_until, timeout
        for hop in (url, *self.hops):
            for handler in self.handlers.get("request", ()):
                handler(FakeNavigationRequest(hop))
        raise PlaywrightError(f"Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at {url}")


@pytest.mark.parametrize(
    ("hops", "expected_reason", "expected_retryable"),
    [
        (["https://www.duolingo.com/"], "tool.browser.url_disallowed", False),
        ([], "tool.browser.provider_unavailable", True),
    ],
)
async def test_playwright_runtime_classifies_failed_navigation_by_origin_policy(
    hops: list[str],
    expected_reason: str,
    expected_retryable: bool,
) -> None:
    """A redirect the egress policy refuses is a policy outcome, not a crash."""

    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://duolingo.com",)
    page = FakeRedirectingPage(hops)
    runtime._attach_page(page)  # type: ignore[arg-type]

    with pytest.raises(BrowserProviderError) as raised:
        await runtime.navigate("https://duolingo.com/")

    assert raised.value.reason_code == expected_reason
    assert raised.value.retryable is expected_retryable
    assert "ERR_TUNNEL" not in str(raised.value)
    assert "duolingo" not in str(raised.value)


class FakeVirtualDisplay:
    """Record the lifecycle of the private display an interactive ceremony owns."""

    def __init__(self, *, failure: BaseException | None = None) -> None:
        """Initialize the display with an optional synthetic start failure."""
        self.failure = failure
        self.started = False
        self.closed = False

    async def start(self) -> str:
        """Report a display name the way a started virtual display does."""
        if self.failure is not None:
            raise self.failure
        self.started = True
        return ":77"

    async def close(self) -> None:
        """Record that the owning runtime destroyed the display."""
        self.closed = True


@dataclass
class FakeChromiumLaunches:
    """Capture how the runtime launches Chromium without starting a browser."""

    launches: list[dict[str, Any]] = field(default_factory=list)
    contexts: list[dict[str, Any]] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace the Playwright entry point with this recording fake."""
        session = Mock()
        session.send = AsyncMock(return_value={"frameTree": {"frame": {"id": "main"}}})
        context = Mock()

        context.new_page = AsyncMock(return_value=Mock())
        context.new_cdp_session = AsyncMock(return_value=session)
        context.close = AsyncMock()
        browser = Mock()
        browser.close = AsyncMock()
        browser.new_browser_cdp_session = AsyncMock(return_value=session)

        async def new_context(**kwargs: Any) -> Mock:
            self.contexts.append(kwargs)
            return context

        async def launch(**kwargs: Any) -> Mock:
            self.launches.append(kwargs)
            return browser

        browser.new_context = new_context
        playwright = Mock()
        playwright.chromium.launch = launch
        playwright.stop = AsyncMock()
        playwright.selectors.register = AsyncMock()
        manager = Mock()
        manager.start = AsyncMock(return_value=playwright)
        monkeypatch.setattr(
            "agent_core.adapters.browser.playwright.async_playwright", lambda: manager
        )


async def test_interactive_ceremony_launches_headed_chromium_on_its_own_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A headless login browser is refused by sites that score the login request."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    display = FakeVirtualDisplay()
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: display)

    await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=True)

    assert chromium.launches[0]["headless"] is False
    assert chromium.launches[0]["env"]["DISPLAY"] == ":77"
    assert display.started

    await runtime.close()

    assert display.closed


async def test_a_headless_launch_denies_new_windows_and_starts_no_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ephemeral adapter's headless shell denies web-created windows itself."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    display = FakeVirtualDisplay()
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: display)

    await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=False)

    assert chromium.launches[0]["headless"] is True
    assert "--block-new-web-contents" in chromium.launches[0]["args"]
    assert "DISPLAY" not in chromium.launches[0]["env"]
    assert not display.started


async def test_interactive_ceremony_never_falls_back_to_headless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    display = FakeVirtualDisplay(failure=OSError("synthetic display failure"))
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: display)

    with pytest.raises(BrowserProviderError) as raised:
        await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=True)

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert chromium.launches == []


async def test_cancelled_ceremony_start_destroys_its_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation is not an Exception, and the runtime does not own the display yet."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    display = FakeVirtualDisplay(failure=asyncio.CancelledError())
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: display)

    with pytest.raises(asyncio.CancelledError):
        await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=True)

    assert display.closed
    assert chromium.launches == []


async def test_interactive_ceremony_reports_its_real_browser_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusing website is unsupported; the runtime must not disguise automation."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: None)

    await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=True)

    assert "user_agent" not in chromium.contexts[0]
    assert "ignore_default_args" not in chromium.launches[0]
    assert not any("AutomationControlled" in argument for argument in chromium.launches[0]["args"])


def disabled_features(arguments: list[str]) -> list[list[str]]:
    """The feature list of each ``--disable-features`` switch, in launch order."""
    prefix = "--disable-features="
    return [
        argument.removeprefix(prefix).split(",")
        for argument in arguments
        if argument.startswith(prefix)
    ]


def playwright_disabled_features() -> set[str]:
    """The features Playwright's own Chromium launch disables, read from its driver."""
    library = Path(playwright.__file__).parent / "driver" / "package" / "lib"
    features: set[str] = set()
    for source in library.rglob("*.js"):
        for listing in re.findall(
            r"\bdisabledFeatures = \[(.*?)\]\.filter\(Boolean\)",
            source.read_text(encoding="utf-8"),
            re.DOTALL,
        ):
            code = [line for line in listing.splitlines() if not line.strip().startswith("//")]
            features.update(re.findall(r'"(\w+)"', "\n".join(code)))
    return features


async def test_a_headed_launch_turns_off_chromiums_own_vendor_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full Chromium asks its vendor for things no page requested (ADR-0146)."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: None)

    await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=True)

    arguments = chromium.launches[0]["args"]
    switches = disabled_features(arguments)
    assert len(switches) == 1
    assert {
        "AimEnabled",
        "AutofillServerCommunication",
        "NetworkTimeServiceQuerying",
        "PreconnectToSearch",
    } <= set(switches[0])
    assert "--gcm-checkin-url=about:blank" in arguments


async def test_a_headed_launch_keeps_every_feature_playwright_disables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chromium honours only its last ``--disable-features``; Playwright's comes first."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: None)
    defaults = playwright_disabled_features()

    await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=True)

    assert {"HttpsUpgrades", "ThirdPartyStoragePartitioning"} <= defaults
    switches = disabled_features(chromium.launches[0]["args"])
    assert len(switches) == 1
    assert defaults - set(switches[0]) == set()
    assert len(switches[0]) == len(set(switches[0]))


async def test_a_headless_launch_leaves_playwrights_feature_list_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The headless shell makes no vendor requests, so its launch adds no switch."""
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    runtime = PythonPlaywrightRuntime(virtual_display_factory=lambda: None)

    await runtime.start("http://127.0.0.1:9", ("https://site.example",), headed=False)

    arguments = chromium.launches[0]["args"]
    assert disabled_features(arguments) == []
    assert not any(argument.startswith("--gcm-checkin-url") for argument in arguments)


async def test_production_runtime_uses_the_platform_display_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    display = FakeVirtualDisplay()
    monkeypatch.setattr(
        "agent_core.adapters.browser.playwright.platform_virtual_display", lambda: display
    )

    await PythonPlaywrightRuntime().start(
        "http://127.0.0.1:9", ("https://site.example",), headed=True
    )

    assert chromium.launches[0]["env"]["DISPLAY"] == ":77"


class FakeCeremonyPage:
    """A login-ceremony page whose visible sign-in challenge the test controls."""

    def __init__(self, url: str) -> None:
        """Start signed out with no challenge showing, like a marketing landing page."""
        self.url = url
        self.password_visible = False
        self.challenge_text_visible = False
        self.challenge_text_hidden = False
        self.keyboard = SimpleNamespace(
            insert_text=AsyncMock(), type=AsyncMock(), press=AsyncMock()
        )
        self.mouse = SimpleNamespace(click=AsyncMock())
        self.main_frame = SimpleNamespace(parent_frame=None, locator=self._credential_fields)
        self.frames: list[object] = [self.main_frame]

    def _credential_fields(self, selector: str) -> Mock:
        """Return the main frame's credential fields; the scan covers it like any frame."""
        assert "input[type=password]" in selector
        field = Mock(spec=Locator)
        field.evaluate = AsyncMock(return_value=self.password_visible)
        fields = Mock(spec=Locator)
        fields.count = AsyncMock(return_value=1)
        fields.nth.return_value = field
        return fields

    def locator(self, selector: str) -> Mock:
        """Return the challenge fields; a hidden password input stays in the DOM."""
        if selector in {"h1,h2,h3,h4,h5,h6,[role=heading]", "a,button,[role=link],[role=button]"}:
            prompts = Mock(spec=Locator)
            prompts.evaluate_all = AsyncMock(return_value=False)
            return prompts
        assert "input[type=password]" in selector
        field = Mock(spec=Locator)
        field.is_visible = AsyncMock(return_value=self.password_visible)
        fields = Mock(spec=Locator)
        fields.count = AsyncMock(return_value=1)
        fields.nth.return_value = field
        return fields

    def get_by_text(self, pattern: object) -> Mock:
        """Return the MFA, passkey, and consent text matches; hidden ones stay in the DOM."""
        del pattern
        match = Mock(spec=Locator)
        match.is_visible = AsyncMock(return_value=self.challenge_text_visible)
        matches = Mock(spec=Locator)
        matches.count = AsyncMock(
            return_value=int(self.challenge_text_visible or self.challenge_text_hidden)
        )
        matches.nth.return_value = match
        return matches


def fake_frame(*, count: AsyncMock, frame_visible: bool = True) -> Mock:
    """A subframe holding one candidate field, whose count the test controls."""
    field = Mock(spec=Locator)
    field.is_visible = AsyncMock(return_value=True)
    fields = Mock(spec=Locator)
    fields.count = count
    fields.nth.return_value = field
    owner = SimpleNamespace(is_visible=AsyncMock(return_value=frame_visible), dispose=AsyncMock())
    return Mock(
        frame_element=AsyncMock(return_value=owner),
        locator=Mock(return_value=fields),
        parent_frame=SimpleNamespace(parent_frame=None),
    )


async def test_a_frame_that_goes_away_during_the_scan_shows_no_field_and_loses_no_key() -> None:
    """Typing must survive an embed that detaches, which pages do constantly."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    page.frames.append(
        fake_frame(count=AsyncMock(side_effect=PlaywrightError("Frame was detached")))
    )
    page.frames.append(fake_frame(count=AsyncMock(return_value=1)))
    runtime = ceremony_runtime(page)

    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))

    page.keyboard.type.assert_awaited_once_with("synthetic-entry")
    # The scan went past the detached frame to the one showing a field.
    assert await runtime.authentication_status() is BrowserAuthenticationStatus.NEEDS_USER


async def test_a_frame_that_stalls_cannot_hold_up_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key press and a verification load both wait on this scan."""
    monkeypatch.setattr(playwright_adapter, "_FRAME_SCAN_SECONDS", 0.01)

    async def never_answers() -> int:
        await asyncio.Event().wait()
        return 0

    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    page.frames.append(fake_frame(count=AsyncMock(side_effect=never_answers)))
    runtime = ceremony_runtime(page)

    status = await asyncio.wait_for(runtime.authentication_status(), timeout=5)

    assert status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED


async def test_a_stalled_frame_does_not_hide_a_field_in_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signed-out page with one slow embed must still read as signed out."""
    monkeypatch.setattr(playwright_adapter, "_FRAME_SCAN_SECONDS", 0.05)

    async def never_answers() -> int:
        await asyncio.Event().wait()
        return 0

    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    page.frames.append(fake_frame(count=AsyncMock(side_effect=never_answers)))
    page.frames.append(fake_frame(count=AsyncMock(return_value=1)))
    runtime = ceremony_runtime(page)

    status = await asyncio.wait_for(runtime.authentication_status(), timeout=5)

    assert status is BrowserAuthenticationStatus.NEEDS_USER


async def test_a_field_in_a_frame_with_no_visible_owner_is_no_challenge() -> None:
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    page.frames.append(fake_frame(count=AsyncMock(return_value=1), frame_visible=False))
    runtime = ceremony_runtime(page)

    assert (
        await runtime.authentication_status() is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    )


def ceremony_runtime(page: FakeCeremonyPage) -> PythonPlaywrightRuntime:
    """Bind a runtime to a page whose context already holds analytics storage state."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://www.duolingo.com",)
    runtime._page = page  # type: ignore[assignment]
    runtime._context = SimpleNamespace(  # type: ignore[assignment]
        storage_state=AsyncMock(
            return_value={
                "cookies": [{"name": "consent", "value": "synthetic"}],
                "origins": [{"origin": "https://www.duolingo.com", "localStorage": []}],
            }
        )
    )
    return runtime


@pytest.mark.parametrize(
    "events",
    [
        pytest.param((), id="no-interaction"),
        pytest.param(
            (BrowserInteractiveEvent(kind="click", x=40, y=600),),
            id="consent-banner-click",
        ),
    ],
)
async def test_signed_out_page_with_analytics_cookies_is_not_ready(
    events: tuple[BrowserInteractiveEvent, ...],
) -> None:
    """Cookies a landing page sets on its own are not evidence that anyone signed in."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    for event in events:
        await runtime.interactive_event(event)

    status = await runtime.authentication_status()

    assert status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED


async def test_sign_in_entered_at_a_visible_challenge_that_then_clears_is_ready() -> None:
    """The runtime mediated the sign-in, so it can vouch for the session it seals."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    page.password_visible = True
    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))
    page.password_visible = False
    page.url = "https://www.duolingo.com/learn"

    status = await runtime.authentication_status()

    assert status is BrowserAuthenticationStatus.READY


async def test_text_sent_while_no_challenge_is_visible_is_not_sign_in_evidence() -> None:
    """A search box or a first e-mail step must not end the ceremony before the password."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))

    status = await runtime.authentication_status()

    assert status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    page.keyboard.type.assert_awaited_once_with("synthetic-entry")


async def test_navigation_during_sign_in_inspection_waits_for_a_fresh_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = FakeCeremonyPage("https://www.duolingo.com/")
    runtime = ceremony_runtime(page)
    runtime._sign_in_entered = True
    inspect = AsyncMock(side_effect=PlaywrightError("Execution context was destroyed"))
    monkeypatch.setattr(runtime, "_sign_in_challenge_visible", inspect)

    assert (
        await runtime.authentication_status() is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
    )


async def test_once_sign_in_entry_is_recorded_later_keys_skip_the_page_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan only sets a mark that stays set, so repeating it per key only slows typing."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    scans = 0

    async def challenge_visible(_: object) -> bool:
        nonlocal scans
        scans += 1
        return True

    monkeypatch.setattr(runtime, "_sign_in_challenge_visible", challenge_visible)

    for character in "abc":
        await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text=character))

    assert scans == 1
    assert runtime._sign_in_entered is True
    assert [call.args for call in page.keyboard.type.await_args_list] == [("a",), ("b",), ("c",)]


async def test_the_remote_view_frame_is_a_compressed_picture_of_the_page() -> None:
    """A lossless frame of a whole page was slow to make and to send once a second."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    page.screenshot = AsyncMock(return_value=b"\xff\xd8synthetic")  # type: ignore[attr-defined]
    runtime = ceremony_runtime(page)

    frame = await runtime.interactive_frame()

    assert frame == b"\xff\xd8synthetic"
    options = page.screenshot.await_args.kwargs  # type: ignore[attr-defined]
    assert options["type"] == "jpeg"
    assert 70 <= options["quality"] <= 90
    assert options["scale"] == "css"


async def test_sent_text_reaches_the_page_as_key_presses_not_a_paste() -> None:
    """Websites score a login whose fields fill with no keyboard events as automated.

    The user typed every character on the direct surface, so the runtime replays
    each one as a key press rather than inserting the whole string at once.
    """
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    page.password_visible = True

    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))

    page.keyboard.type.assert_awaited_once_with("synthetic-entry")
    page.keyboard.insert_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("password_visible", "challenge_text_visible"),
    [
        pytest.param(True, False, id="rejected-password-form-still-showing"),
        pytest.param(False, True, id="verification-code-step"),
    ],
)
async def test_a_visible_challenge_still_needs_the_user_after_sign_in_was_entered(
    password_visible: bool,
    challenge_text_visible: bool,
) -> None:
    """Entering text never outranks a challenge the user has not completed."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    page.password_visible = True
    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))
    page.password_visible = password_visible
    page.challenge_text_visible = challenge_text_visible

    status = await runtime.authentication_status()

    assert status is BrowserAuthenticationStatus.NEEDS_USER


async def test_hidden_challenge_text_does_not_hold_a_finished_sign_in() -> None:
    """A collapsed verification-code template in the DOM is not a challenge anyone sees."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    page.password_visible = True
    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))
    page.password_visible = False
    page.challenge_text_hidden = True

    status = await runtime.authentication_status()

    assert status is BrowserAuthenticationStatus.READY


async def test_text_sent_beside_hidden_challenge_text_is_not_sign_in_evidence() -> None:
    """Hidden challenge text must not turn a search box into a mediated sign-in."""
    page = FakeCeremonyPage("https://www.duolingo.com/?isLoggingIn=true")
    runtime = ceremony_runtime(page)
    page.challenge_text_hidden = True
    await runtime.interactive_event(BrowserInteractiveEvent(kind="text", text="synthetic-entry"))
    page.challenge_text_hidden = False

    status = await runtime.authentication_status()

    assert status is BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED


class FakeEvidencePage(FakeCeremonyPage):
    """A page that loads one URL, optionally redirected, and reports its challenge."""

    def __init__(self, *, lands_on: str | None = None, refused_hop: str | None = None) -> None:
        super().__init__("about:blank")
        self.lands_on = lands_on
        self.refused_hop = refused_hop
        self.failure: PlaywrightError | None = None
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        self.loads: list[tuple[str, str, int]] = []
        self.idle_waits: list[tuple[str, int]] = []

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Callable[[Any], None]) -> None:
        self.handlers[event].remove(handler)

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.loads.append((url, wait_until, timeout))
        if self.refused_hop is not None:
            for handler in self.handlers.get("request", ()):
                handler(FakeNavigationRequest(self.refused_hop))
            raise PlaywrightError(f"net::ERR_BLOCKED_BY_CLIENT at {self.refused_hop}")
        if self.failure is not None:
            raise self.failure
        self.url = self.lands_on or url

    async def wait_for_load_state(self, state: str, *, timeout: int) -> None:
        self.idle_waits.append((state, timeout))
        raise PlaywrightError("Timeout 5000ms exceeded.")


def evidence_runtime(page: FakeEvidencePage) -> PythonPlaywrightRuntime:
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://www.duolingo.com",)
    runtime._attach_page(page)  # type: ignore[arg-type]
    return runtime


async def test_a_second_look_needs_a_final_reading_it_could_really_make(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0297: a page that cannot be read has not shown that it asks nobody to sign in."""
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)
    await page.goto("https://www.duolingo.com/learn", wait_until="commit", timeout=1)

    async def unreadable(_page: object) -> bool:
        raise PlaywrightError("the page is redrawing")

    monkeypatch.setattr(runtime, "_sign_in_challenge_visible", unreadable)

    with pytest.raises(PlaywrightError):
        await runtime.look_again_by(
            "https://www.duolingo.com/learn",
            observed_seconds=0,
            deadline=asyncio.get_running_loop().time() + 0.3,
        )


async def test_a_second_look_rides_out_a_page_that_is_briefly_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)
    await page.goto("https://www.duolingo.com/learn", wait_until="commit", timeout=1)
    readings = iter([PlaywrightError("the page is redrawing")])

    async def settling(_page: object) -> bool:
        for failure in readings:
            raise failure
        return False

    monkeypatch.setattr(runtime, "_sign_in_challenge_visible", settling)

    evidence = await runtime.look_again_by(
        "https://www.duolingo.com/learn",
        observed_seconds=0,
        deadline=asyncio.get_running_loop().time() + 0.3,
    )

    assert not evidence.challenge_visible


async def test_a_second_look_keeps_a_move_away_when_the_page_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0297: a page already gone is the answer, whatever a read of it would do."""
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)
    await page.goto("https://www.duolingo.com/learn", wait_until="commit", timeout=1)

    async def leaves_while_redrawing(_page: object) -> bool:
        page.url = "https://www.duolingo.com/log-in"
        raise PlaywrightError("the page is navigating")

    monkeypatch.setattr(runtime, "_sign_in_challenge_visible", leaves_while_redrawing)

    evidence = await runtime.look_again_by(
        "https://www.duolingo.com/learn",
        observed_seconds=0,
        deadline=asyncio.get_running_loop().time() + 0.3,
    )

    assert evidence.path == "/log-in"


async def test_a_second_look_keeps_a_move_away_made_during_its_final_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0297: the last read can be the one a redirect interrupts."""
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)
    await page.goto("https://www.duolingo.com/learn", wait_until="commit", timeout=1)
    readings = iter([False])

    async def leaves_on_the_last_read(_page: object) -> bool:
        for reading in readings:
            return reading
        page.url = "https://www.duolingo.com/log-in"
        raise PlaywrightError("the page is navigating")

    monkeypatch.setattr(runtime, "_sign_in_challenge_visible", leaves_on_the_last_read)

    evidence = await runtime.look_again_by(
        "https://www.duolingo.com/learn",
        observed_seconds=0,
        deadline=asyncio.get_running_loop().time(),
    )

    assert evidence.path == "/log-in"


async def test_a_second_look_watches_a_new_document_for_the_full_time() -> None:
    """ADR-0297: a form the page's next document draws late still ends the check."""
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)
    loaded = await runtime.load_page_evidence("https://www.duolingo.com/learn")

    async def next_document_asks_late() -> None:
        await asyncio.sleep(0.2)
        page.url = "https://www.duolingo.com/learn/home"
        for handler in page.handlers["domcontentloaded"]:
            handler(page)
        await asyncio.sleep(0.45)
        page.password_visible = True

    moving = asyncio.create_task(next_document_asks_late())
    evidence = await runtime.look_again_by(
        "https://www.duolingo.com/learn",
        # The first document turns this old about half a second from now.
        observed_seconds=loaded.observed_seconds + 0.5,
        deadline=asyncio.get_running_loop().time() + 5,
    )
    await moving

    assert evidence.challenge_visible


@pytest.mark.parametrize("signal", ["request", "domcontentloaded"])
async def test_a_second_look_reports_the_age_of_the_newest_document(signal: str) -> None:
    """ADR-0297: time spent on the document before does not count toward the one now open.

    The clock restarts when the request for the next document leaves, so the old page
    is not credited while its replacement is on the way, and again when it has loaded.
    """
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)
    await runtime.load_page_evidence("https://www.duolingo.com/learn")
    await asyncio.sleep(0.3)
    argument = (
        FakeNavigationRequest("https://www.duolingo.com/learn/home")
        if signal == "request"
        else page
    )
    for handler in page.handlers[signal]:
        handler(argument)

    evidence = await runtime.look_again_by(
        "https://www.duolingo.com/learn",
        observed_seconds=5,
        deadline=asyncio.get_running_loop().time(),
    )

    assert evidence.observed_seconds < 0.3


async def test_a_control_counts_every_document_it_was_watched_on() -> None:
    """ADR-0297: restarting the control's clock would shorten what the signed-in copy must pass."""
    page = FakeEvidencePage()
    runtime = evidence_runtime(page)

    async def moves_while_the_control_waits() -> None:
        await asyncio.sleep(0.3)
        for handler in page.handlers["domcontentloaded"]:
            handler(page)

    moving = asyncio.create_task(moves_while_the_control_waits())
    evidence = await runtime.load_page_evidence(
        "https://www.duolingo.com/learn",
        challenge_deadline=asyncio.get_running_loop().time() + 0.6,
    )
    await moving

    assert evidence.observed_seconds >= 0.5


async def test_page_evidence_reports_origin_path_and_challenge() -> None:
    """ADR-0128: a verification load reports where it landed and whether it asks to sign in."""

    members = FakeEvidencePage()
    signed_out = FakeEvidencePage(lands_on="https://www.duolingo.com/log-in?next=/learn")
    signed_out.password_visible = True
    refused = FakeEvidencePage(refused_hop="https://accounts.example.net/login")

    pages = (members, signed_out, refused)
    runtimes = tuple(evidence_runtime(page) for page in pages)
    permanent = [
        {event: list(handlers) for event, handlers in page.handlers.items()} for page in pages
    ]
    kept = await runtimes[0].load_page_evidence("https://www.duolingo.com/learn")
    challenged = await runtimes[1].load_page_evidence("https://www.duolingo.com/learn")
    left = await runtimes[2].load_page_evidence("https://www.duolingo.com/learn")

    # How long each page was watched depends on the clock, and is checked on its own.
    assert kept.observed_seconds >= 0 and challenged.observed_seconds >= 0
    assert kept.model_copy(update={"observed_seconds": 0.0}) == BrowserPageEvidence(
        on_allowed_origin=True, path="/learn", challenge_visible=False
    )
    assert challenged.model_copy(update={"observed_seconds": 0.0}) == BrowserPageEvidence(
        on_allowed_origin=True, path="/log-in", challenge_visible=True
    )
    assert left.on_allowed_origin is False
    assert members.loads == [("https://www.duolingo.com/learn", "domcontentloaded", 30_000)]
    assert members.idle_waits == [("networkidle", 5_000)]
    assert "learn" not in repr(kept)
    for page, baseline in zip(pages, permanent, strict=True):
        # Verification must remove exactly its own listeners, preserving the
        # origin guard and the runtime's bounded readiness tracking unchanged.
        assert page.handlers == baseline


async def test_verification_cancellation_removes_its_request_listeners() -> None:
    """Cancelling a pending session check must not leave request tracking behind."""
    started = asyncio.Event()

    class PendingEvidencePage(FakeEvidencePage):
        async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
            await super().goto(url, wait_until=wait_until, timeout=timeout)
            request = FakeNavigationRequest(url, resource_type="fetch")
            for handler in self.handlers["request"]:
                handler(request)
            started.set()

    page = PendingEvidencePage()
    runtime = evidence_runtime(page)
    permanent = {event: list(handlers) for event, handlers in page.handlers.items()}
    checking = asyncio.create_task(runtime.load_page_evidence("https://www.duolingo.com/learn"))
    try:
        async with asyncio.timeout(1):
            await started.wait()
        for event in ("request", "response", "requestfinished", "requestfailed"):
            assert len(page.handlers[event]) == len(permanent[event]) + 1
    finally:
        checking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await checking
    assert page.handlers == permanent


async def test_page_evidence_reports_each_stage_as_it_begins() -> None:
    """ADR-0128 amendment: a load says which stage it is in, and nothing about the page."""

    learn = "https://www.duolingo.com/learn"
    members = FakeEvidencePage()
    signed_out = FakeEvidencePage(lands_on="https://www.duolingo.com/log-in?next=/learn")
    signed_out.password_visible = True
    refused = FakeEvidencePage(refused_hop="https://accounts.example.net/login")
    stayed: list[BrowserVerificationStage] = []
    challenged: list[BrowserVerificationStage] = []
    left: list[BrowserVerificationStage] = []

    await evidence_runtime(members).load_page_evidence(learn, on_stage=stayed.append)
    await evidence_runtime(signed_out).load_page_evidence(learn, on_stage=challenged.append)
    await evidence_runtime(refused).load_page_evidence(learn, on_stage=left.append)

    # Only a page that may be signed in waits for its application to settle.
    assert stayed == [
        BrowserVerificationStage.NAVIGATE,
        BrowserVerificationStage.IDLE,
        BrowserVerificationStage.INSPECT,
        BrowserVerificationStage.SETTLE,
        BrowserVerificationStage.REINSPECT,
    ]
    assert challenged == [
        BrowserVerificationStage.NAVIGATE,
        BrowserVerificationStage.IDLE,
        BrowserVerificationStage.INSPECT,
    ]
    assert left == [BrowserVerificationStage.NAVIGATE]


async def test_a_load_cancelled_while_its_application_settles_last_reported_settle() -> None:
    """The service's deadline cancels a load; its last stage is where the time went."""

    class PendingEvidencePage(FakeEvidencePage):
        async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
            await super().goto(url, wait_until=wait_until, timeout=timeout)
            request = FakeNavigationRequest(url, resource_type="fetch")
            for handler in self.handlers["request"]:
                handler(request)

    stages: list[BrowserVerificationStage] = []
    checking = asyncio.create_task(
        evidence_runtime(PendingEvidencePage()).load_page_evidence(
            "https://www.duolingo.com/learn", on_stage=stages.append
        )
    )
    for _ in range(200):
        if BrowserVerificationStage.SETTLE in stages or checking.done():
            break
        await asyncio.sleep(0.005)
    # Longer than the 500 ms of quiet a settled page needs: the request holds it.
    await asyncio.sleep(0.6)
    still_checking = not checking.done()
    checking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await checking

    assert still_checking
    assert stages == [
        BrowserVerificationStage.NAVIGATE,
        BrowserVerificationStage.IDLE,
        BrowserVerificationStage.INSPECT,
        BrowserVerificationStage.SETTLE,
    ]


async def test_a_bounded_settle_reports_a_page_whose_requests_never_finish() -> None:
    """ADR-0388: a lease check stops waiting for the network and says it did."""

    class PendingEvidencePage(FakeEvidencePage):
        async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
            await super().goto(url, wait_until=wait_until, timeout=timeout)
            request = FakeNavigationRequest(url, resource_type="fetch")
            for handler in self.handlers["request"]:
                handler(request)

    learn = "https://www.duolingo.com/learn"
    async with asyncio.timeout(5):
        busy = await evidence_runtime(PendingEvidencePage()).load_page_evidence(
            learn, settle_seconds=0.6
        )
        quiet = await evidence_runtime(FakeEvidencePage()).load_page_evidence(
            learn, settle_seconds=5
        )

    assert not busy.settled
    assert quiet.settled


async def test_a_bounded_settle_includes_the_wait_for_an_idle_network() -> None:
    """ADR-0388: both waits share one limit, and none is passed as Playwright's no-limit zero."""

    class SlowIdlePage(FakeEvidencePage):
        async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
            await super().goto(url, wait_until=wait_until, timeout=timeout)
            request = FakeNavigationRequest(url, resource_type="fetch")
            for handler in self.handlers["request"]:
                handler(request)

        async def wait_for_load_state(self, state: str, *, timeout: int) -> None:
            await asyncio.sleep(timeout / 1000)
            await super().wait_for_load_state(state, timeout=timeout)

    page = SlowIdlePage()
    began = asyncio.get_running_loop().time()
    evidence = await evidence_runtime(page).load_page_evidence(
        "https://www.duolingo.com/learn", settle_seconds=0.4
    )

    assert not evidence.settled
    assert asyncio.get_running_loop().time() - began < 0.75
    assert [state for state, _ in page.idle_waits] == ["networkidle"]
    assert 0 < page.idle_waits[0][1] <= 400

    spent = FakeEvidencePage()
    evidence = await evidence_runtime(spent).load_page_evidence(
        "https://www.duolingo.com/learn", settle_seconds=0
    )
    assert not evidence.settled
    assert spent.idle_waits == []


async def test_page_evidence_normalizes_other_load_failures() -> None:
    page = FakeEvidencePage()
    page.failure = PlaywrightError("net::ERR_CONNECTION_RESET at https://www.duolingo.com/learn")

    with pytest.raises(BrowserProviderError) as raised:
        await evidence_runtime(page).load_page_evidence("https://www.duolingo.com/learn")

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert "duolingo" not in str(raised.value)


async def test_the_context_seam_carries_todays_arguments_and_only_a_subclass_extends_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production never ignores certificate errors; a test runtime may (ADR-0128 R-4)."""

    class TestOnlyRuntime(PythonPlaywrightRuntime):
        def _context_options(self, storage_state: dict[str, object] | None) -> dict[str, Any]:
            return super()._context_options(storage_state) | {"ignore_https_errors": True}

    chromium = FakeChromiumLaunches()
    chromium.install(monkeypatch)
    await PythonPlaywrightRuntime().start("http://127.0.0.1:9", ("https://site.example",))
    await TestOnlyRuntime().start("http://127.0.0.1:9", ("https://site.example",))

    assert chromium.contexts[0] == {
        # ADR-0294: an act's download window admits or cancels each file.
        "accept_downloads": True,
        "service_workers": "block",
        "storage_state": None,
    }
    assert chromium.contexts[1] == {**chromium.contexts[0], "ignore_https_errors": True}


class FakeSettlingPage:
    """A lesson page whose in-page quiet wait is where late content lands (ADR-0130)."""

    def __init__(
        self,
        text: str,
        *,
        settles_to: str | None = None,
        never_settles: bool = False,
        navigation_destroys_first_wait: bool = False,
    ) -> None:
        self.url = "about:blank"
        self.text = text
        self.settles_to = settles_to
        self.never_settles = never_settles
        self.navigation_destroys_first_wait = navigation_destroys_first_wait
        self.quiet_waits: list[Any] = []
        self.load_waits: list[str] = []
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        self.buttons: list[AsyncMock] = []

    def button(self, name: str, *, on_click: Callable[[], None] | None = None) -> AsyncMock:
        """Create a visible fake control whose trial click produces no effect."""
        handle = control(name)
        handle.get_attribute.return_value = None
        handle.is_enabled.return_value = True

        async def evaluate(expression: str) -> object:
            if "tagName.toLowerCase()" in expression and "getAttribute" not in expression:
                return "button"
            return {"tag": "button", "role": None, "inputType": None, "name": name}

        async def click(*, timeout: int, trial: bool = False) -> None:
            """Invoke the synthetic page effect only for an actual click."""
            del timeout
            if not trial and on_click is not None:
                on_click()

        handle.evaluate.side_effect = evaluate
        handle.click.side_effect = click
        self.buttons.append(handle)
        return handle

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        self.handlers.setdefault(event, []).append(handler)

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        del wait_until, timeout
        self.url = url

    def locator(self, selector: str) -> Mock:
        located = Mock(spec=Locator)
        if selector == "body":
            located.inner_text = AsyncMock(side_effect=lambda **_: self.text)
        else:
            located.element_handles = AsyncMock(side_effect=lambda: list(self.buttons))
        return located

    async def evaluate_handle(self, *args: object) -> AsyncMock:
        return await region_capture_for(self, *args)

    async def title(self) -> str:
        return "Lesson"

    async def evaluate(self, script: str, argument: Any = None) -> Any:
        if script == "() => undefined":
            return None
        if script == READABLE_TEXT_SCRIPT:
            return readable_text(self.text)
        if script == REGION_SCRIPT:
            return empty_structure()
        if "getBoundingClientRect" in script:
            return [True] * len(argument)
        assert "MutationObserver" in script
        self.quiet_waits.append(argument)
        if self.navigation_destroys_first_wait and len(self.quiet_waits) == 1:
            raise PlaywrightError("Execution context was destroyed, most likely a navigation")
        if self.never_settles:
            await asyncio.sleep(3600)
        if self.settles_to is not None:
            self.text = self.settles_to
        return True

    async def wait_for_load_state(self, state: str, *, timeout: float) -> None:
        del timeout
        self.load_waits.append(state)


def settling_runtime(page: FakeSettlingPage) -> PythonPlaywrightRuntime:
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://site.example",)
    runtime._attach_page(page)  # type: ignore[arg-type]
    return runtime


@pytest.mark.parametrize(
    ("dialog_type", "error", "changed_url", "closed", "disallowed"),
    [
        ("confirm", "net::ERR_ABORTED", False, False, False),
        ("beforeunload", "net::ERR_CONNECTION_RESET", False, False, False),
        ("beforeunload", "net::ERR_ABORTED", True, False, False),
        ("beforeunload", "net::ERR_ABORTED", False, True, False),
        ("beforeunload", "net::ERR_ABORTED", False, False, True),
    ],
)
async def test_other_navigation_failures_are_not_mistaken_for_a_cancelled_dialog(
    dialog_type: str, error: str, changed_url: bool, closed: bool, disallowed: bool
) -> None:
    """Keep transport, origin, and unrelated dialog failures out of cancellation recovery."""
    runtime = PythonPlaywrightRuntime()
    runtime._allowed_origins = ("https://example.org",)
    page = Mock(spec=Page)
    page.url = "https://example.org/compose"
    page.is_closed.return_value = closed
    runtime._page = page

    async def failing_goto(*args: object, **kwargs: object) -> None:
        """Inject the selected dialog and page state before failing navigation."""
        dialog = Mock(type=dialog_type, dismiss=AsyncMock())
        await runtime._dismiss_dialog(dialog)
        if changed_url:
            page.url = "https://example.org/elsewhere"
        runtime._disallowed_navigation = disallowed
        raise PlaywrightError(error)

    page.goto.side_effect = failing_goto
    with pytest.raises(BrowserProviderError) as failed:
        await runtime.navigate("https://example.org/intent/post")
    assert failed.value.reason_code == (
        "tool.browser.url_disallowed" if disallowed else "tool.browser.provider_unavailable"
    )


@pytest.fixture
def quick_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(playwright_adapter, "SETTLE_SECONDS", 0.05, raising=False)


@pytest.mark.usefixtures("quick_settle")
async def test_navigation_observes_the_page_after_it_settles() -> None:
    """ADR-0130 decision 5: navigation waits for the network and the DOM to go quiet."""

    page = FakeSettlingPage("Loading", settles_to="Exercise 1")
    page.button("Check")

    observation = await settling_runtime(page).navigate("https://site.example/lesson")

    assert observation.text == "Exercise 1"
    assert page.load_waits[:1] == ["domcontentloaded"]


@pytest.mark.usefixtures("quick_settle")
async def test_action_observes_the_page_after_it_settles() -> None:
    """ADR-0130 decision 6: act returns the page after the action's effect settles."""

    page = FakeSettlingPage("Exercise 1")

    def check() -> None:
        page.text = "Checking"
        page.settles_to = "Correct!"

    page.button("Check", on_click=check)
    runtime = settling_runtime(page)
    before = await runtime.navigate("https://site.example/lesson")

    after = await runtime.act(
        BrowserAction(
            kind=BrowserActionKind.CLICK,
            expected_revision=before.revision,
            ref=before.elements[0].ref,
        )
    )

    assert after.text == "Correct!"


@pytest.mark.usefixtures("quick_settle")
async def test_a_page_that_never_settles_is_observed_at_the_bound() -> None:
    page = FakeSettlingPage("Clock 1", never_settles=True)
    page.button("Stay")

    observation = await asyncio.wait_for(
        settling_runtime(page).navigate("https://site.example/lesson"), 1
    )

    assert observation.text == "Clock 1"


@pytest.mark.usefixtures("quick_settle")
async def test_settling_survives_a_navigation_that_destroys_the_context() -> None:
    page = FakeSettlingPage("Old", settles_to="New", navigation_destroys_first_wait=True)
    page.button("Next")

    observation = await settling_runtime(page).navigate("https://site.example/lesson")

    assert observation.text == "New"
    assert "domcontentloaded" in page.load_waits
    assert len(page.quiet_waits) == 2


@pytest.mark.usefixtures("quick_settle")
async def test_act_can_follow_act_without_observe() -> None:
    page = FakeSettlingPage("Exercise 1")
    page.button("Check", on_click=lambda: setattr(page, "text", "Correct!"))
    runtime = settling_runtime(page)
    first = await runtime.navigate("https://site.example/lesson")
    action = BrowserAction(
        kind=BrowserActionKind.CLICK,
        expected_revision=first.revision,
        ref=first.elements[0].ref,
    )

    second = await runtime.act(action)
    third = await runtime.act(
        action.model_copy(
            update={
                "expected_revision": second.revision,
                "ref": second.elements[0].ref,
            }
        )
    )

    assert third.revision not in {first.revision, second.revision}


GRANT_NOW = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)


def lesson_constraint(**overrides: Any) -> BrowserDispatchConstraint:
    fields: dict[str, Any] = {
        "grant_kind": "task",
        "origins": ("https://site.test",),
        "path_prefix": "/lesson",
        "not_after": GRANT_NOW + timedelta(minutes=30),
        "consequence_ceiling": "unknown",
        "max_text_characters": 256,
    }
    fields.update(overrides)
    return BrowserDispatchConstraint.model_validate(fields)


async def test_local_provider_passes_the_constraint_to_the_runtime() -> None:
    runtime = FakeRuntime()

    async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
        del policy, tenant_id
        return FakeProxy()

    provider = PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,
        proxy_factory=start_proxy,
        now=lambda: GRANT_NOW,
    )
    action = BrowserAction(
        kind=BrowserActionKind.CLICK, expected_revision="revision-1", ref="revision-1:0"
    )
    constraint = lesson_constraint(origins=("https://example.org",))

    await provider.act(action, constraint=constraint)
    await provider.act(action)

    assert runtime.constraints == [(constraint, GRANT_NOW), (None, None)]


async def _refused(
    runtime: RealBrowserRuntime, action: BrowserAction, **constraint: Any
) -> BrowserProviderError:
    with pytest.raises(BrowserProviderError) as raised:
        await runtime.act(action, constraint=lesson_constraint(**constraint), now=GRANT_NOW)
    return raised.value


async def test_expired_or_foreign_constraints_are_refused_before_the_page_is_read() -> None:
    """A grant past its time, or naming another origin, refuses before any page access.

    Without the refusal the stale revision would raise ``page_changed`` instead.
    """
    runtime = PythonPlaywrightRuntime()
    page = Mock()
    runtime._page = page
    runtime._allowed_origins = ("https://site.test",)
    action = BrowserAction(
        kind=BrowserActionKind.CLICK, expected_revision="revision-1", ref="revision-1:0"
    )
    for constraint in (
        lesson_constraint(not_after=GRANT_NOW - timedelta(seconds=1)),
        lesson_constraint(origins=("https://elsewhere.test",)),
    ):
        with pytest.raises(BrowserProviderError) as refused:
            await runtime.act(action, constraint=constraint, now=GRANT_NOW)
        assert refused.value.reason_code == "tool.browser.grant_not_applicable"
    assert page.mock_calls == []


@asynccontextmanager
async def lesson_pages(
    pages: dict[str, str],
    *,
    headed: bool = False,
) -> AsyncIterator[
    tuple[RealBrowserRuntime, Callable[[str], Awaitable[BrowserObservation]], list[str]]
]:
    """Serve ``pages`` and record every request for any other path.

    Yields the runtime, a function that opens one of the pages, and the
    requests that left them.
    """

    require_real_browser()
    left: list[str] = []

    async def page(request: Request) -> Response:
        path = request.url.path
        if path.endswith(".svg"):
            # A sprite a page draws its icons from (ADR-0263).
            return Response(pages[path], media_type="image/svg+xml")
        return HTMLResponse(pages[path])

    async def elsewhere(request: Request) -> Response:
        if request.url.path != "/favicon.ico":
            left.append(f"{request.method} {request.url.path}")
        return HTMLResponse("<!doctype html><title>Elsewhere</title><p>Elsewhere</p>")

    routes = [Route(path, page) for path in pages]
    routes.append(Route("/{rest:path}", elsewhere, methods=["GET", "POST"]))
    async with local_https_site(Starlette(routes=routes)) as site:
        runtime = RealBrowserRuntime()
        await runtime.start(site.proxy_url, (site.origin,), headed=headed)
        try:
            yield runtime, lambda path: runtime.navigate(site.url(path)), left
        finally:
            await runtime.close()


def _ref(observation: BrowserObservation, name: str, *, role: str | None = None) -> str:
    return next(
        element.ref
        for element in observation.elements
        if element.name == name and (role is None or element.role == role)
    )


def _press(
    observation: BrowserObservation, name: str, key: str, *, role: str | None = None
) -> BrowserAction:
    return BrowserAction.model_validate(
        {
            "kind": "press",
            "expected_revision": observation.revision,
            "ref": _ref(observation, name, role=role),
            "key": key,
        }
    )


def _click_named(
    observation: BrowserObservation, name: str, *, role: str | None = None
) -> BrowserAction:
    return BrowserAction(
        kind=BrowserActionKind.CLICK,
        expected_revision=observation.revision,
        ref=_ref(observation, name, role=role),
    )


def test_a_fragment_link_has_no_target_only_on_its_own_page() -> None:
    page = "https://site.test/lesson/1"

    def link(raw: str, resolved: str) -> BrowserTargetFacts | None:
        metadata = {"linkHref": raw, "link": resolved}
        return playwright_adapter._link_target(metadata, page_url=page)

    assert link("#top", f"{page}#top") is None
    assert link("", page) is None
    assert link("#next", "https://site.test/courses/remove-course#next") == BrowserTargetFacts(
        same_origin=True, first_segment="courses", sensitive_path=True
    )
    assert link("", "https://elsewhere.test/lesson/1") == BrowserTargetFacts(
        same_origin=False, first_segment="lesson", sensitive_path=False
    )


def test_a_link_to_any_other_scheme_is_a_target_outside_every_origin() -> None:
    """Section 4.5: ``javascript:`` is not "no target"; nor is any non-HTTPS scheme."""

    page = "https://site.test/lesson/1"
    outside = BrowserTargetFacts(same_origin=False, first_segment=None, sensitive_path=True)

    def link(raw: str) -> BrowserTargetFacts | None:
        return playwright_adapter._link_target({"linkHref": raw, "link": raw}, page_url=page)

    assert link("javascript:location='/settings'") == outside
    assert link("JAVASCRIPT:void(0)") == outside
    assert link("data:text/html,hi") == outside
    assert link("http://site.test/lesson/2") == outside


@pytest.mark.parametrize("resource_type", ["fetch", "xhr"])
@pytest.mark.parametrize("content_type", ["text/event-stream", "Text/Event-Stream; charset=utf-8"])
async def test_established_event_stream_finishes_the_verification_wait(
    resource_type: str, content_type: str
) -> None:
    """A successful fetch or XHR stream need not close before verification."""
    page = FakeEvidencePage()
    request = FakeNavigationRequest("https://resource.test/updates", resource_type=resource_type)
    response = SimpleNamespace(request=request, status=200, headers={"content-type": content_type})
    with playwright_adapter._verification_requests(page) as wait:  # type: ignore[arg-type]
        for handler in page.handlers["request"]:
            handler(request)
        for handler in page.handlers.get("response", ()):
            handler(response)
        # No requestfinished: the site's live stream stays open indefinitely.
        async with asyncio.timeout(1.5):
            await wait()
    assert all(not handlers for handlers in page.handlers.values())


@pytest.mark.parametrize(
    ("resource_type", "status", "content_type", "send_headers"),
    [
        ("fetch", 200, "application/json", True),
        ("xhr", 200, "text/event-stream-extra", True),
        ("fetch", 401, "text/event-stream", True),
        ("fetch", 204, "text/event-stream", True),
        ("fetch", 200, "text/event-stream", False),
        ("document", 200, "text/event-stream", True),
        ("script", 200, "text/event-stream", True),
        ("stylesheet", 200, "text/event-stream", True),
    ],
)
async def test_only_an_established_event_stream_is_exempt_from_verification(
    resource_type: str, status: int, content_type: str, send_headers: bool
) -> None:
    """Other requests still block until completion, even with stream-like headers."""
    page = FakeEvidencePage()
    request = FakeNavigationRequest("https://resource.test/updates", resource_type=resource_type)
    response = SimpleNamespace(
        request=request, status=status, headers={"content-type": content_type}
    )
    with playwright_adapter._verification_requests(page) as wait:  # type: ignore[arg-type]
        for handler in page.handlers["request"]:
            handler(request)
        if send_headers:
            for handler in page.handlers.get("response", ()):
                handler(response)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.6):
                await wait()
        for handler in page.handlers["requestfinished"]:
            handler(request)
        async with asyncio.timeout(1.5):
            await wait()
    assert all(not handlers for handlers in page.handlers.values())


async def test_document_change_during_title_capture_cannot_publish_a_revision() -> None:
    runtime = PythonPlaywrightRuntime()
    handle = control("Before navigation")
    page = observed_page([handle], [True])

    async def changed_title() -> str:
        runtime._main_frame_navigations += 1
        return "After navigation"

    page.title.side_effect = changed_title
    with pytest.raises(BrowserProviderError, match="page_changed"):
        await runtime._observation(page)
    assert runtime._revision is None and runtime._continuation is None
    handle.dispose.assert_awaited_once()


def test_activity_hash_links_cannot_hide_a_payment_view_or_a_second_unsafe_target() -> None:
    dashboard = "https://secure.chase.com/web/auth/dashboard"
    page = dashboard + "#/dashboard/summary"

    def target(fragment: str) -> BrowserTargetFacts:
        value = playwright_adapter._link_target(
            {"linkHref": fragment, "link": dashboard + fragment}, page_url=page
        )
        assert value is not None
        return value

    ordinary = target("#/dashboard/transactions/123/CARD/BAC")
    payment = target("#/dashboard/payments")
    assert ordinary.same_document_activity_link and not payment.same_document_activity_link
    assert payment.sensitive_path
    assert playwright_adapter._meet([ordinary]) == ordinary
    mixed = playwright_adapter._meet([ordinary, payment])
    assert mixed is not None and not mixed.same_document_activity_link


def test_a_zstd_document_of_endless_empty_frames_is_refused() -> None:
    """They pass every byte limit, and decoding runs on the event loop."""
    empty = zstandard.ZstdCompressor().compress(b"")
    allowed = playwright_adapter._MAX_ZSTD_FRAMES
    assert playwright_adapter._decode_document(bytearray(empty * allowed), "zstd") == b""
    with pytest.raises(ValueError, match="too many frames"):
        playwright_adapter._decode_document(bytearray(empty * (allowed + 1)), "zstd")
