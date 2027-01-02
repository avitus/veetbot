"""``web.fetch`` keeps the longest page prefix its output limit admits.

``docs/plan/web-access.md`` (Bounds and failures): "`web.fetch` truncates page
content to its declared tool output limit". Nearly every page fits whole, so
the search for a prefix must not re-render the page a score of times first.
"""

from __future__ import annotations

import pytest

from agent_core.domain.messages import TextPart
from agent_core.tools import web_fetch
from agent_core.tools.web_fetch import _bounded_content
from agent_core.tools.web_search import _rendered_parts_bytes

PREFIX = "Provider: fake-web\n\n"


def _longest_prefix(content: str, maximum_bytes: int) -> str:
    """The contract, spelled out one character at a time."""

    selected = ""
    for end in range(len(content) + 1):
        if len(_rendered_parts_bytes([TextPart(text=PREFIX + content[:end])])) > maximum_bytes:
            break
        selected = content[:end]
    return selected


@pytest.mark.parametrize(
    "content",
    [
        "",
        "plain ascii " * 40,
        'quotes " and \\ escapes\nand newlines\t' * 20,
        "caf\u00e9 \u2014 \U0001f600 multi-byte " * 20,
    ],
)
@pytest.mark.parametrize("slack", [-200, -17, -1, 0, 1, 64])
def test_the_selected_content_is_the_longest_prefix_within_the_limit(
    content: str, slack: int
) -> None:
    whole = len(_rendered_parts_bytes([TextPart(text=PREFIX + content)]))
    floor = len(_rendered_parts_bytes([TextPart(text=PREFIX)]))
    maximum_bytes = max(floor, whole + slack)

    selected, part = _bounded_content(PREFIX, content, maximum_bytes)

    assert selected == _longest_prefix(content, maximum_bytes)
    assert part == TextPart(text=PREFIX + selected)
    assert len(_rendered_parts_bytes([part])) <= maximum_bytes


def test_a_page_that_fits_whole_is_rendered_once(monkeypatch: pytest.MonkeyPatch) -> None:
    renders = 0

    def counted(parts: list[TextPart]) -> bytes:
        nonlocal renders
        renders += 1
        return _rendered_parts_bytes(parts)

    monkeypatch.setattr(web_fetch, "_rendered_parts_bytes", counted)
    content = "A public biographical record. " * 2_000

    selected, part = _bounded_content(PREFIX, content, 1_048_576)

    assert selected == content
    assert part == TextPart(text=PREFIX + content)
    assert renders == 1
