"""A provider answer the adapter cannot decode is invalid provider output.

``docs/plan/web-access.md`` (Bounds and failures) keeps invalid provider output
a stable, provider-attributed failure. A body whose content encoding is
corrupt, or whose JSON nests too deeply to parse, used to leave the adapter as
the HTTP client's or the interpreter's own exception, which the tool pipeline
reports as an unattributed internal error.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from agent_core.adapters.credentials import MappingCredentialResolver
from agent_core.adapters.web.firecrawl import FirecrawlWebProvider
from agent_core.adapters.web.keenable import KeenableWebProvider
from agent_core.adapters.web.tavily import TavilyWebProvider
from agent_core.domain.tools import ToolFailureKind
from agent_core.domain.web import WebProviderError, WebSearchRequest
from agent_core.ports.web import WebProvider
from agent_core.tools.web_fetch import WebFetchTool
from agent_core.tools.web_search import WebSearchTool
from tests.contract.support import tool_context

ProviderFactory = Callable[[httpx.AsyncClient], WebProvider]

_CREDENTIALS = MappingCredentialResolver(
    {
        "tavily": "synthetic-tavily-credential",
        "firecrawl": "synthetic-firecrawl-credential",
        "keenable": "synthetic-keenable-credential",
    }
)
_PROVIDERS: tuple[tuple[str, ProviderFactory], ...] = (
    ("tavily", lambda client: TavilyWebProvider(credentials=_CREDENTIALS, client=client)),
    ("firecrawl", lambda client: FirecrawlWebProvider(credentials=_CREDENTIALS, client=client)),
    ("keenable", lambda client: KeenableWebProvider(credentials=_CREDENTIALS, client=client)),
)


class _Chunks(httpx.AsyncByteStream):
    """A body that arrives over the wire, so decoding happens while it is read."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


async def _corrupt_gzip(request: httpx.Request) -> httpx.Response:
    del request
    return httpx.Response(
        200,
        headers={"content-encoding": "gzip", "content-type": "application/json"},
        stream=_Chunks(b"this is not a gzip stream"),
    )


async def _bottomless_json(request: httpx.Request) -> httpx.Response:
    del request
    # Far inside the two-MiB response bound, far past what the parser recurses.
    return httpx.Response(200, content=b"[" * 200_000)


@pytest.mark.parametrize(("provider_name", "factory"), _PROVIDERS)
@pytest.mark.parametrize("wire", [_corrupt_gzip, _bottomless_json])
@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_an_undecodable_provider_answer_is_invalid_provider_output(
    provider_name: str,
    factory: ProviderFactory,
    wire: Callable[[httpx.Request], httpx.Response],
    operation: str,
) -> None:
    del provider_name
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        provider = factory(client)
        with pytest.raises(WebProviderError) as raised:
            if operation == "search":
                await provider.search(WebSearchRequest(query="Ada Lovelace"))
            else:
                await provider.fetch("https://example.org/ada")

    assert raised.value.reason_code == "tool.web.output_invalid"
    assert raised.value.retryable is False
    # Neither the upstream bytes nor the decoder's message is carried along.
    assert str(raised.value) == "tool.web.output_invalid"


@pytest.mark.parametrize(
    ("tool_type", "arguments"),
    [
        (WebSearchTool, {"query": "Ada Lovelace"}),
        (WebFetchTool, {"url": "https://example.org/ada"}),
    ],
)
async def test_the_tool_names_the_provider_whose_answer_could_not_be_decoded(
    tool_type: type[WebSearchTool] | type[WebFetchTool], arguments: dict[str, object]
) -> None:
    """The failure stays attributed instead of becoming a generic internal error."""

    async with httpx.AsyncClient(transport=httpx.MockTransport(_corrupt_gzip)) as client:
        tool = tool_type(TavilyWebProvider(credentials=_CREDENTIALS, client=client))
        result = await tool.execute(dict(arguments), tool_context())

    assert result.ok is False
    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.OUTPUT_INVALID
    assert result.failure.reason_code == "tool.web.output_invalid"
    assert result.failure.retryable is False
    assert result.structured == {"provider": "tavily"}
