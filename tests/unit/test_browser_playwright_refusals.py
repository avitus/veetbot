"""What the ephemeral browser refuses before it touches the page, without a browser.

docs/plan/browser-automation.md: "The ephemeral provider also refuses typing
into password fields or controls whose autocomplete semantics identify a
current password, new password, or one-time code" (Tool contract); a failed
write is never replayed and provider diagnostics never reach a result
("Reliability and retries", "Bounds and stable failures"); and "a stale or
foreign cursor" is ``tool.browser.page_changed``. The real-Chromium partition
covers the happy paths; these cases pin the refusals on mocked handles.
"""

from __future__ import annotations

import base64
import zlib
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, Mock

import brotli  # type: ignore[import-untyped]
import pytest

from agent_core.adapters.browser import playwright as playwright_adapter
from agent_core.adapters.browser.playwright import (
    PlaywrightBrowserProvider,
    PythonPlaywrightRuntime,
)
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserObservation,
    BrowserObservationExpansion,
    BrowserProviderError,
)
from agent_core.domain.execution import EgressPolicy
from tests.unit.test_browser_playwright import (
    GRANT_NOW,
    FakeProxy,
    FakeRuntime,
    _headed_document_route,
    lesson_constraint,
)

ORIGIN = "https://site.example"
CLICK = BrowserAction(kind=BrowserActionKind.CLICK, expected_revision="r1", ref="r1:0")
TYPE = BrowserAction(kind=BrowserActionKind.TYPE, expected_revision="r1", ref="r1:0", value="x")
SELECT = BrowserAction(kind=BrowserActionKind.SELECT, expected_revision="r1", ref="r1:0", value="x")
CHECK = BrowserAction(kind=BrowserActionKind.CHECK, expected_revision="r1", ref="r1:0")
READS = {"is_visible", "is_enabled", "evaluate", "get_attribute"}


def control(
    *,
    tag: str = "input",
    input_type: str | None = None,
    autocomplete: str | None = None,
    visible: bool = True,
    enabled: bool = True,
) -> Mock:
    """An element handle that answers the runtime's questions and records the rest."""

    attributes = {"type": input_type, "autocomplete": autocomplete}
    handle = Mock()
    handle.is_visible = AsyncMock(return_value=visible)
    handle.is_enabled = AsyncMock(return_value=enabled)
    # The tag name; never ``True``, so the element is not an editable region.
    handle.evaluate = AsyncMock(return_value=tag)
    handle.get_attribute = AsyncMock(side_effect=attributes.get)
    handle.dispose = AsyncMock()
    return handle


def showing(handle: Mock, *, url: str = f"{ORIGIN}/login") -> tuple[PythonPlaywrightRuntime, Mock]:
    runtime = PythonPlaywrightRuntime()
    page = Mock(url=url)
    runtime._page = page
    runtime._allowed_origins = (ORIGIN,)
    runtime._revision = "r1"
    runtime._elements = {"r1:0": handle}
    return runtime, page


async def refused(runtime: PythonPlaywrightRuntime, action: BrowserAction) -> str:
    with pytest.raises(BrowserProviderError) as raised:
        await runtime.act(action)
    assert not raised.value.retryable
    return raised.value.reason_code


@pytest.mark.parametrize(
    "field",
    [
        {"input_type": "password"},
        {"input_type": "PASSWORD"},
        {"input_type": "text", "autocomplete": "current-password"},
        {"input_type": "text", "autocomplete": "new-password"},
        {"input_type": "text", "autocomplete": "One-Time-Code"},
        {"tag": "textarea", "autocomplete": "one-time-code"},
    ],
    ids=["password", "password_any_case", "current", "new", "one_time_code", "code_textarea"],
)
async def test_typing_into_a_credential_field_is_refused_and_nothing_is_typed(
    field: dict[str, Any],
) -> None:
    handle = control(**field)
    runtime, page = showing(handle)

    assert await refused(runtime, TYPE) == "tool.browser.action_not_allowed"
    assert {call[0] for call in handle.mock_calls} <= READS
    assert page.mock_calls == []


@pytest.mark.parametrize(
    ("action", "element"),
    [
        (TYPE, {"tag": "div"}),
        (SELECT, {"tag": "input", "input_type": "text"}),
        (CHECK, {"tag": "input", "input_type": "text"}),
        (CHECK, {"tag": "div"}),
    ],
    ids=["type_into_a_div", "select_in_an_input", "check_a_text_input", "check_a_div"],
)
async def test_an_action_is_refused_on_an_element_it_does_not_act_on(
    action: BrowserAction, element: dict[str, Any]
) -> None:
    handle = control(**element)
    runtime, page = showing(handle)

    assert await refused(runtime, action) == "tool.browser.action_not_allowed"
    assert {call[0] for call in handle.mock_calls} <= READS
    assert page.mock_calls == []


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("stale_revision", "tool.browser.page_changed"),
        ("unknown_reference", "tool.browser.element_not_found"),
        ("page_left_the_origins", "tool.browser.action_not_allowed"),
        ("hidden", "tool.browser.element_not_found"),
        ("disabled", "tool.browser.element_not_found"),
    ],
)
async def test_an_action_on_a_page_or_element_that_changed_is_refused_before_dispatch(
    problem: str, reason: str
) -> None:
    handle = control(visible=problem != "hidden", enabled=problem != "disabled")
    runtime, page = showing(
        handle,
        url="https://elsewhere.example/" if problem == "page_left_the_origins" else ORIGIN,
    )
    action = CLICK
    if problem == "stale_revision":
        action = CLICK.model_copy(update={"expected_revision": "r0"})
    if problem == "unknown_reference":
        action = CLICK.model_copy(update={"ref": "r1:9"})

    assert await refused(runtime, action) == reason
    assert {call[0] for call in handle.mock_calls} <= {"is_visible", "is_enabled"}
    assert page.mock_calls == []


async def test_a_grant_without_a_clock_is_refused_before_the_page_is_read() -> None:
    """The runtime cannot check an expiry it has no time for."""
    handle = control()
    runtime, page = showing(handle)

    with pytest.raises(BrowserProviderError) as raised:
        await runtime.act(CLICK, constraint=lesson_constraint(origins=(ORIGIN,)), now=None)

    assert raised.value.reason_code == "tool.browser.grant_not_applicable"
    assert ({call[0] for call in handle.mock_calls}, page.mock_calls) == ({"dispose"}, [])
    # The observation is forgotten, so the stale reference cannot act later.
    assert (runtime._revision, runtime._elements) == (None, {})


async def start_proxy(policy: EgressPolicy, *, tenant_id: str) -> FakeProxy:
    del policy, tenant_id
    return FakeProxy()


def provider(runtime: FakeRuntime, **options: Any) -> PlaywrightBrowserProvider:
    return PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,
        proxy_factory=start_proxy,
        **options,
    )


@dataclass
class FailingRuntime(FakeRuntime):
    error: Exception | None = None
    landed: str = "https://example.org/current"

    async def act(self, action: BrowserAction, **options: Any) -> BrowserObservation:
        observation = await super().act(action, **options)
        if self.error is not None:
            raise self.error
        return observation.model_copy(update={"url": self.landed})

    async def observe(self) -> BrowserObservation:
        return (await super().observe()).model_copy(update={"url": self.landed})


async def test_a_failed_write_is_an_unknown_outcome_and_is_never_replayed() -> None:
    runtime = FailingRuntime(error=RuntimeError("provider-private-diagnostic"))

    with pytest.raises(BrowserProviderError) as raised:
        await provider(runtime).act(CLICK)

    assert (raised.value.reason_code, raised.value.retryable) == (
        "tool.browser.outcome_unknown",
        False,
    )
    assert "provider-private-diagnostic" not in str(raised.value)
    assert runtime.actions == [CLICK]


async def test_a_runtime_refusal_keeps_its_own_reason() -> None:
    refusal = BrowserProviderError("tool.browser.page_changed", retryable=False)

    with pytest.raises(BrowserProviderError) as raised:
        await provider(FailingRuntime(error=refusal)).act(CLICK)

    assert raised.value is refusal


@pytest.mark.parametrize("operation", ["act", "observe"])
async def test_a_page_that_left_the_allowed_origins_is_never_returned(operation: str) -> None:
    subject = provider(FailingRuntime(landed="https://other.example/current"))

    with pytest.raises(BrowserProviderError) as raised:
        await (subject.act(CLICK) if operation == "act" else subject.observe())

    assert (raised.value.reason_code, raised.value.retryable) == (
        "tool.browser.output_invalid",
        False,
    )


async def test_a_provider_without_a_clock_gives_the_runtime_no_time_for_a_grant() -> None:
    runtime = FakeRuntime()
    constraint = lesson_constraint(origins=("https://example.org",))

    await provider(runtime).act(CLICK, constraint=constraint)
    await provider(runtime, now=lambda: GRANT_NOW).act(CLICK, constraint=constraint)

    assert runtime.constraints == [(constraint, None), (constraint, GRANT_NOW)]


@pytest.mark.parametrize(
    "options",
    [
        {"tenant_id": ""},
        {"allowed_origins": ()},
        {"allowed_origins": ("https://example.org", "https://example.org/")},
        {"allowed_origins": ("https://example.org/account",)},
        {"allowed_origins": ("http://example.org",)},
    ],
    ids=["no_tenant", "no_origins", "repeated_origin", "origin_with_a_path", "plain_http"],
)
def test_a_provider_needs_a_tenant_and_distinct_exact_origins(options: dict[str, Any]) -> None:
    arguments: dict[str, Any] = {
        "tenant_id": "tenant-a",
        "allowed_origins": ("https://example.org",),
        "runtime": FakeRuntime(),
        "proxy_factory": start_proxy,
    }

    with pytest.raises(ValueError):
        PlaywrightBrowserProvider(**(arguments | options))


def reading(cursor: str | None = "a" * 32) -> tuple[PythonPlaywrightRuntime, AsyncMock]:
    """A runtime whose focused read left ``cursor`` for the rest of the text."""

    runtime = PythonPlaywrightRuntime()
    runtime._page = Mock(url="https://example.org/article")
    runtime._allowed_origins = ("https://example.org",)
    runtime._text_cursor = cursor
    runtime._focus_root = Mock()
    observe = AsyncMock()
    runtime._observation = observe  # type: ignore[method-assign]
    return runtime, observe


@pytest.mark.parametrize("offset", [1, 262_144])
async def test_a_current_text_cursor_reads_on_from_its_offset(offset: int) -> None:
    runtime, observe = reading()

    result = await runtime.expand(BrowserObservationExpansion(cursor=f"{'a' * 32}.{offset}"))

    assert result is observe.return_value
    assert observe.await_args is not None
    assert observe.await_args.kwargs["text_offset"] == offset
    assert observe.await_args.kwargs["root"] is runtime._focus_root


@pytest.mark.parametrize(
    "cursor",
    [
        f"{'a' * 32}.0",
        f"{'a' * 32}.262145",
        f"{'a' * 32}.-1",
        f"{'a' * 32}.1x",
        f"{'a' * 32}.",
        f"{'a' * 32}.\u0663",
        "a" * 32,
        f"{'b' * 32}.5",
    ],
    ids=[
        "zero",
        "past_the_text_bound",
        "negative",
        "not_a_number",
        "no_offset",
        "other_digits",
        "no_separator",
        "another_reads_token",
    ],
)
async def test_a_malformed_or_foreign_text_cursor_is_a_changed_page(cursor: str) -> None:
    runtime, observe = reading()

    with pytest.raises(BrowserProviderError) as raised:
        await runtime.expand(BrowserObservationExpansion(cursor=cursor))

    assert (raised.value.reason_code, raised.value.retryable) == (
        "tool.browser.page_changed",
        False,
    )
    observe.assert_not_awaited()


async def test_a_text_cursor_is_refused_once_the_focused_read_is_gone() -> None:
    runtime, observe = reading()
    runtime._focus_root = None

    with pytest.raises(BrowserProviderError) as raised:
        await runtime.expand(BrowserObservationExpansion(cursor=f"{'a' * 32}.5"))

    assert raised.value.reason_code == "tool.browser.page_changed"
    observe.assert_not_awaited()


HTML = b"<!doctype html><title>Example site</title><p>Example page content</p>"


def test_an_unencoded_or_deflated_document_is_decoded_whole() -> None:
    decode = playwright_adapter._decode_document

    assert decode(bytearray(HTML), "") == HTML
    assert decode(bytearray(HTML), "identity") == HTML
    assert decode(bytearray(), "gzip") == b""
    assert decode(bytearray(zlib.compress(HTML)), "deflate") == HTML
    assert decode(bytearray(brotli.compress(HTML)), "br") == HTML


def test_a_cut_padded_or_unknown_document_encoding_is_refused() -> None:
    decode = playwright_adapter._decode_document
    deflated = zlib.compress(HTML)

    for broken in (deflated[:-1], deflated + b"trailing"):
        with pytest.raises(ValueError, match="Invalid deflate document"):
            decode(bytearray(broken), "deflate")
    with pytest.raises((ValueError, brotli.error)):
        decode(bytearray(brotli.compress(HTML)[:-1]), "br")
    for unknown in ("compress", "gzip, br", "bzip2"):
        with pytest.raises(ValueError, match="Unsupported document content encoding"):
            decode(bytearray(HTML), unknown)


@pytest.mark.parametrize(
    "request_update",
    [
        {"hasPostData": True},
        {"postData": "answer=salve"},
        {
            "postDataEntries": [{"bytes": base64.b64encode(b"answer").decode()}],
            "headers": {"content-length": "12"},
        },
        {"postDataEntries": [{"bytes": "not base64!"}]},
    ],
    ids=["body_not_provided", "only_the_text_copy", "shorter_than_declared", "not_base64"],
)
async def test_a_form_body_that_is_missing_or_cut_short_is_never_sent(
    request_update: dict[str, Any],
) -> None:
    """A prefix of an upload or a form must not reach the website as the whole."""
    runtime = PythonPlaywrightRuntime()
    transport = AsyncMock()
    runtime._document_transport = transport
    event = _headed_document_route({})
    event["request"].update(method="POST", **request_update)
    session = Mock(send=AsyncMock())

    await runtime._route_headed_document(session, event)

    transport.handle_async_request.assert_not_awaited()
    session.send.assert_awaited_once_with(
        "Fetch.failRequest", {"requestId": "doc", "errorReason": "Failed"}
    )
