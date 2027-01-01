"""A read that fails after an action was sent never reports the action as unsent.

``docs/plan/browser-automation.md`` (Bounds and stable failures): "A failure
after actual dispatch remains uncertain." The runtime observes the page once
more after every click, key, text or file it sent. A document that changes
during that read leaves no observation, and the read reports it with the code
a stale reference gets *before* anything is sent, ``tool.browser.page_changed``.
Carried out of the action unchanged, that code tells the worker and the model
the action was refused, and invites sending it again.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import ElementHandle, JSHandle, Page

from agent_core.adapters.browser.playwright import PythonPlaywrightRuntime
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserObservation,
    BrowserProviderError,
)
from agent_core.domain.browser_upload import BrowserImageFile
from agent_core.domain.media import MediaImage

REVISION = "revision-1"
REF = f"{REVISION}:0"


class _SentThenUnreadable(PythonPlaywrightRuntime):
    """Dispatch succeeds and the page settles; the read afterwards fails as scripted."""

    def __init__(self, read_failure: BrowserProviderError | None) -> None:
        super().__init__()
        self.sent = 0
        self._read_failure = read_failure

    async def _dispatch(
        self,
        page: Page,
        handle: ElementHandle,
        action: BrowserAction,
        guards: list[JSHandle],
        *,
        relied_copies: Sequence[str] = (),
    ) -> None:
        del page, handle, action, guards, relied_copies
        self.sent += 1

    async def _settle(
        self, page: Page, *, after_document: bool
    ) -> Literal["dom_quiet", "bound_expired"]:
        del page, after_document
        return "dom_quiet"

    async def _observation(self, page: Page, **options: Any) -> BrowserObservation:
        del options
        if self._read_failure is not None:
            raise self._read_failure
        return BrowserObservation(url=page.url, revision="revision-2")


def _runtime(
    read_failure: BrowserProviderError | None, *, file_input: bool = False
) -> tuple[_SentThenUnreadable, AsyncMock]:
    runtime = _SentThenUnreadable(read_failure)
    page = Mock(spec=Page)
    page.url = "https://site.example/form"
    handle = AsyncMock(spec=ElementHandle)
    handle.is_visible.return_value = True
    handle.is_enabled.return_value = True
    handle.get_attribute.return_value = None
    # ``act`` asks for the tag name, ``upload`` whether this is a native file input.
    handle.evaluate.return_value = True if file_input else "button"
    handle.owner_frame.return_value = page.main_frame
    runtime._allowed_origins = ("https://site.example",)
    runtime._page = page
    runtime._revision = REVISION
    runtime._elements = {REF: handle}
    return runtime, handle


def _click(revision: str = REVISION) -> BrowserAction:
    return BrowserAction(kind=BrowserActionKind.CLICK, ref=REF, expected_revision=revision)


@pytest.mark.parametrize("reason", ["tool.browser.page_changed", "tool.browser.output_invalid"])
async def test_an_unreadable_page_after_a_sent_action_is_an_unknown_outcome(reason: str) -> None:
    read_failure = BrowserProviderError(reason, retryable=False)
    runtime, _handle = _runtime(read_failure)

    with pytest.raises(BrowserProviderError) as failed:
        await runtime.act(_click())

    assert runtime.sent == 1
    assert failed.value.reason_code == "tool.browser.outcome_unknown"
    assert failed.value.retryable is False
    assert failed.value.__cause__ is read_failure


async def test_an_unreadable_page_after_a_selected_file_is_an_unknown_outcome() -> None:
    read_failure = BrowserProviderError("tool.browser.page_changed", retryable=False)
    runtime, handle = _runtime(read_failure, file_input=True)
    image = BrowserImageFile.for_artifact(
        "00000000-0000-0000-0000-000000000001", MediaImage("image/png", b"\x89PNG\r\n\x1a\nimage")
    )

    with pytest.raises(BrowserProviderError) as failed:
        await runtime.upload(_click(), image)

    handle.set_input_files.assert_awaited_once()
    assert failed.value.reason_code == "tool.browser.outcome_unknown"
    assert failed.value.retryable is False
    assert failed.value.__cause__ is read_failure


async def test_a_stale_reference_is_still_refused_before_anything_is_sent() -> None:
    """The refusal code keeps its meaning: nothing reached the page."""

    runtime, handle = _runtime(None)

    with pytest.raises(BrowserProviderError) as refused:
        await runtime.act(_click("revision-0"))

    assert runtime.sent == 0
    assert refused.value.reason_code == "tool.browser.page_changed"
    handle.is_visible.assert_not_awaited()


async def test_a_readable_page_after_a_sent_action_is_returned() -> None:
    runtime, _handle = _runtime(None)

    observation = await runtime.act(_click())

    assert runtime.sent == 1
    assert observation.revision == "revision-2"
    assert observation.readiness == "dom_quiet"
