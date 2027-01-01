"""Deterministic capability-level web-provider routing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.web.routing import WeightedWebProviderRouter
from agent_core.ports.web import WebProvider
from agent_core.tools.web_fetch import WebFetchTool
from agent_core.tools.web_fetch_json import WebFetchJsonTool
from agent_core.tools.web_search import WebSearchTool
from tests.contract.support import tool_context
from tests.unit.test_web_tools import FailingWebProvider, FakeWebProvider, HangingWebProvider

CALLS: list[tuple[type[Any], dict[str, Any]]] = [
    (WebSearchTool, {"query": "Ada"}),
    (WebFetchTool, {"url": "https://example.org/ada"}),
    (WebFetchJsonTool, {"url": "https://example.org/ada.json", "fields": ["name"]}),
]


async def test_web_tools_report_the_actual_routed_provider_on_success_and_failure() -> None:
    incumbent = FakeWebProvider(name="incumbent")
    keenable = FailingWebProvider(
        name="keenable",
        reason_code="tool.web.provider_unavailable",
        retryable=True,
    )
    successful_router = WeightedWebProviderRouter(
        ((incumbent, 50), (keenable, 50)),
        bucket_for_key=lambda key: 25,
    )
    failing_router = WeightedWebProviderRouter(
        ((incumbent, 50), (keenable, 50)),
        bucket_for_key=lambda key: 75,
    )

    search = await WebSearchTool(successful_router).execute({"query": "Ada"}, tool_context())
    fetch = await WebFetchTool(failing_router).execute(
        {"url": "https://example.org/ada"},
        tool_context(),
    )

    assert search.ok
    assert search.structured is not None
    assert search.structured["provider"] == "incumbent"
    assert not fetch.ok
    assert fetch.structured == {"provider": "keenable"}
    # A provider error is the answer: the router never fails over to the other.
    assert incumbent.fetches == []


@dataclass
class RecordingRouter:
    provider: WebProvider
    keys: list[str] = field(default_factory=list)

    def select(self, *, routing_key: str) -> WebProvider:
        self.keys.append(routing_key)
        return self.provider


@pytest.mark.parametrize(("tool_type", "arguments"), CALLS)
async def test_a_web_tool_routes_by_its_capability_and_its_durable_invocation(
    tool_type: type[Any], arguments: dict[str, Any]
) -> None:
    """A retry reuses the invocation identifier, so it stays on the provider it had."""
    router = RecordingRouter(FakeWebProvider(page_content='{"name":"Ada"}'))
    tool = tool_type(router)
    first = tool_context()
    retry = replace(first, attempt_number=2, lease_epoch=3, call_id="call-after-recovery")
    other = replace(first, invocation_id=UUID(int=71))

    for context in (first, retry, other):
        assert (await tool.execute(dict(arguments), context)).ok

    capability = tool.spec.name
    assert router.keys == [
        f"{capability}:{first.invocation_id}",
        f"{capability}:{first.invocation_id}",
        f"{capability}:{other.invocation_id}",
    ]


async def test_the_weighted_split_keeps_a_retried_invocation_on_its_provider() -> None:
    providers = (FakeWebProvider(name="incumbent"), FakeWebProvider(name="keenable"))
    tool = WebSearchTool(WeightedWebProviderRouter(tuple((each, 50) for each in providers)))
    served: dict[int, set[str]] = {}

    for invocation in range(40):
        context = replace(tool_context(), invocation_id=UUID(int=invocation))
        for attempt in (1, 2, 3):
            result = await tool.execute({"query": "Ada"}, replace(context, attempt_number=attempt))
            assert result.structured is not None
            served.setdefault(invocation, set()).add(result.structured["provider"])

    assert all(len(names) == 1 for names in served.values())
    # Both allocations take a share; SHA-256 of forty identifiers cannot leave one idle.
    assert {name for names in served.values() for name in names} == {"incumbent", "keenable"}


@pytest.mark.parametrize(("tool_type", "arguments"), CALLS)
async def test_a_cancelled_web_call_is_cancelled_and_not_a_provider_outage(
    tool_type: type[Any], arguments: dict[str, Any]
) -> None:
    """Only the tool's own deadline becomes provider_unavailable."""
    call = asyncio.create_task(tool_type(HangingWebProvider()).execute(arguments, tool_context()))
    await asyncio.sleep(0)

    call.cancel()

    with pytest.raises(asyncio.CancelledError):
        await call
