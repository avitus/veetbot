"""A publication control on a later observation page is reachable in Chromium.

The scripted paging cases are in ``test_browser_observation_paging.py``.
"""

from __future__ import annotations

import pytest

from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserObservation,
    BrowserProviderError,
)
from agent_core.domain.tool_output import content_bytes
from agent_core.tools.browser_observe import PagedBrowserObserveTool as BrowserObserveTool
from tests.contract.support import tool_context
from tests.unit.test_browser_playwright import _ref, lesson_pages
from tests.unit.test_browser_tools import FakeBrowserProvider


async def test_real_composer_can_use_a_publication_control_from_a_later_page() -> None:
    """Reach a later-page Post control in Chromium while still rejecting stale refs."""
    controls = "".join(f"<button>Control {index}</button>" for index in range(34))
    timeline = "".join(f"<button>Timeline {index}</button>" for index in range(180))
    html = (
        "<!doctype html><title>Compose</title>"
        + controls
        + '<div contenteditable="true" role="textbox" aria-label="Post text">Draft</div>'
        + '<button onclick="window.published++">Post</button>'
        + timeline
        + "<script>window.published=0;</script>"
    )
    async with lesson_pages({"/compose/post": html}) as (runtime, visit, left):
        before = await visit("/compose/post")
        typed = await runtime.act(
            BrowserAction(
                kind=BrowserActionKind.TYPE,
                expected_revision=before.revision,
                ref=_ref(before, "Post text"),
                value="Ready to publish",
            )
        )

        class RuntimeProvider(FakeBrowserProvider):
            """Adapt the local Chromium fixture to the observation tool contract."""

            async def observe(self) -> BrowserObservation:
                """Refresh the real page so each pagination call receives current references."""
                return await runtime.observe()

        provider = RuntimeProvider(allowed_origins=runtime._allowed_origins)
        tool = BrowserObserveTool(provider)
        offset = 0
        for _ in range(256):
            result = await tool.execute({"element_offset": offset}, tool_context())
            assert result.ok and result.structured is not None
            assert len(content_bytes(result.content)) <= 4096
            page = result.structured
            post = next((e for e in page["elements"] if e["name"] == "Post"), None)
            if post is not None:
                break
            assert page["next_element_offset"] > offset
            offset = page["next_element_offset"]
        else:
            pytest.fail("publication control is unreachable")
        assert offset > 0
        assert await runtime._current_page().evaluate("window.published") == 0
        # Old refs remain invalid; only an explicitly dispatched action on the
        # newly returned revision can publish to this controlled local page.
        with pytest.raises(BrowserProviderError) as stale:
            await runtime.act(
                BrowserAction(
                    kind=BrowserActionKind.CLICK,
                    expected_revision=typed.revision,
                    ref=_ref(typed, "Post"),
                )
            )
        assert stale.value.reason_code == "tool.browser.page_changed"
        await runtime.act(
            BrowserAction(
                kind=BrowserActionKind.CLICK,
                expected_revision=page["revision"],
                ref=post["ref"],
            )
        )
        assert await runtime._current_page().evaluate("window.published") == 1
        assert left == []
