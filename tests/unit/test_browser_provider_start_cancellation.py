"""The ephemeral browser provider abandons a cancelled start as it does a failed one.

docs/plan/browser-automation.md, "Sessions, isolation, and provider placement"
(the ephemeral adapter owns a Chromium child process and the audited egress
proxy) and "Reliability and retries" (browser work shares the tool and run
deadlines and their cancellation). A deadline reaches a first operation as a
cancellation while the provider is still starting its proxy and its browser.
The next operation starts the provider again, so whatever a cancelled start
acquired has to be released then: nothing else holds it.

Every case drives ``PlaywrightBrowserProvider`` over a scripted runtime and
proxy: no browser and no listener starts.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agent_core.adapters.browser.playwright import PlaywrightBrowserProvider
from agent_core.domain.browser import BrowserObservation, BrowserProviderError
from agent_core.domain.execution import EgressPolicy

PAGE = "https://example.org/account"


class Gate:
    """One step that can wait until the test lets it go."""

    def __init__(self) -> None:
        self.waits = False
        self.reached = asyncio.Event()
        self.open = asyncio.Event()

    async def pass_through(self) -> None:
        if self.waits:
            self.reached.set()
            await self.open.wait()


class ScriptedProxy:
    def __init__(self, port: int, closing: Gate) -> None:
        self.url = f"http://127.0.0.1:{port}"
        self.closed = False
        self._closing = closing

    async def close(self) -> None:
        await self._closing.pass_through()
        self.closed = True


class ScriptedProxies:
    """The proxy factory: every proxy it handed out, and whether each was closed."""

    def __init__(self) -> None:
        self.starting = Gate()
        self.closing = Gate()
        self.handed_out: list[ScriptedProxy] = []

    async def __call__(self, policy: EgressPolicy, *, tenant_id: str) -> ScriptedProxy:
        del policy, tenant_id
        await self.starting.pass_through()
        self.handed_out.append(ScriptedProxy(43000 + len(self.handed_out), self.closing))
        return self.handed_out[-1]

    def open(self) -> list[str]:
        return [proxy.url for proxy in self.handed_out if not proxy.closed]


class ScriptedRuntime:
    """A browser runtime whose start and close can wait, and whose start can fail."""

    def __init__(self) -> None:
        self.starting = Gate()
        self.closing = Gate()
        self.start_error: Exception | None = None
        self.started_with: list[str] = []
        self.running = False
        self.closes = 0

    async def start(self, proxy_url: str, allowed_origins: tuple[str, ...]) -> None:
        del allowed_origins
        self.started_with.append(proxy_url)
        # It owns a driver from here on, whether or not the launch finishes.
        self.running = True
        if self.start_error is not None:
            raise self.start_error
        await self.starting.pass_through()

    async def navigate(self, url: str) -> BrowserObservation:
        return BrowserObservation(url=url, title="Example", revision="revision-1", text="Page")

    async def close(self) -> None:
        await self.closing.pass_through()
        self.closes += 1
        self.running = False


def provider_over(runtime: ScriptedRuntime, proxies: ScriptedProxies) -> PlaywrightBrowserProvider:
    return PlaywrightBrowserProvider(
        tenant_id="tenant-a",
        allowed_origins=("https://example.org",),
        runtime=runtime,  # type: ignore[arg-type]
        proxy_factory=proxies,
    )


async def cancel_at(task: asyncio.Task[Any], gate: Gate) -> None:
    await asyncio.wait_for(gate.reached.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def eventually(condition: Any, seconds: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    return bool(condition())


async def test_a_start_cancelled_while_the_browser_launches_releases_its_proxy_and_browser() -> (
    None
):
    """Cancellation is not an ``Exception``: the failure branch never saw it."""
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    runtime.starting.waits = True
    provider = provider_over(runtime, proxies)

    await cancel_at(asyncio.create_task(provider.navigate(PAGE)), runtime.starting)

    assert len(proxies.handed_out) == 1
    assert proxies.open() == []
    assert runtime.closes == 1 and not runtime.running


async def test_the_operation_after_a_cancelled_start_runs_on_one_new_proxy_and_browser() -> None:
    """A proxy left behind would be replaced, unclosed, by the next start."""
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    runtime.starting.waits = True
    provider = provider_over(runtime, proxies)
    await cancel_at(asyncio.create_task(provider.navigate(PAGE)), runtime.starting)
    runtime.starting.waits = False

    page = await asyncio.wait_for(provider.navigate(PAGE), timeout=2)

    assert page.url == PAGE
    assert len(proxies.handed_out) == 2
    assert proxies.open() == [proxies.handed_out[1].url]
    assert runtime.started_with == [proxy.url for proxy in proxies.handed_out]
    assert runtime.running
    await provider.close()
    assert proxies.open() == [] and not runtime.running


async def test_a_start_cancelled_before_its_proxy_exists_leaves_nothing_and_starts_again() -> None:
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    proxies.starting.waits = True
    provider = provider_over(runtime, proxies)
    await cancel_at(asyncio.create_task(provider.navigate(PAGE)), proxies.starting)
    proxies.starting.waits = False

    assert proxies.handed_out == [] and runtime.started_with == []
    page = await asyncio.wait_for(provider.navigate(PAGE), timeout=2)

    assert page.url == PAGE
    assert proxies.open() == [proxies.handed_out[0].url]


@pytest.mark.parametrize("stalled", ["browser", "proxy"])
async def test_a_second_cancellation_cannot_cut_the_release_short(stalled: str) -> None:
    """The caller stops waiting; the release it began still runs to its end."""
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    runtime.starting.waits = True
    closing = runtime.closing if stalled == "browser" else proxies.closing
    closing.waits = True
    provider = provider_over(runtime, proxies)
    navigating = asyncio.create_task(provider.navigate(PAGE))
    await asyncio.wait_for(runtime.starting.reached.wait(), timeout=2)
    navigating.cancel()

    await cancel_at(navigating, closing)
    closing.open.set()

    assert await eventually(lambda: proxies.open() == [] and not runtime.running)
    assert runtime.closes == 1


async def test_the_next_start_waits_for_a_release_its_caller_was_cancelled_out_of() -> None:
    """Started over it, the new browser would be the one the old release closes."""
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    runtime.starting.waits = True
    runtime.closing.waits = True
    provider = provider_over(runtime, proxies)
    navigating = asyncio.create_task(provider.navigate(PAGE))
    await asyncio.wait_for(runtime.starting.reached.wait(), timeout=2)
    navigating.cancel()
    await cancel_at(navigating, runtime.closing)
    runtime.starting.waits = False

    again = asyncio.create_task(provider.navigate(PAGE))
    await asyncio.sleep(0.05)
    starts_before_the_release_ended = len(runtime.started_with)
    runtime.closing.open.set()
    page = await asyncio.wait_for(again, timeout=2)

    assert starts_before_the_release_ended == 1
    assert page.url == PAGE
    assert runtime.closes == 1 and runtime.running
    assert proxies.open() == [proxies.handed_out[-1].url]


async def test_a_failed_start_cancelled_during_its_cleanup_is_still_released() -> None:
    """The deadline can arrive while a failed start is being cleaned up."""
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    runtime.start_error = RuntimeError("private startup diagnostic")
    runtime.closing.waits = True
    provider = provider_over(runtime, proxies)

    await cancel_at(asyncio.create_task(provider.navigate(PAGE)), runtime.closing)
    runtime.closing.open.set()

    assert await eventually(lambda: proxies.open() == [] and not runtime.running)
    assert len(proxies.handed_out) == 1


async def test_a_failed_start_still_reports_the_stable_provider_failure() -> None:
    runtime, proxies = ScriptedRuntime(), ScriptedProxies()
    runtime.start_error = RuntimeError("private startup diagnostic")
    provider = provider_over(runtime, proxies)

    with pytest.raises(BrowserProviderError) as raised:
        await provider.navigate(PAGE)

    assert raised.value.reason_code == "tool.browser.provider_unavailable"
    assert raised.value.retryable is True
    assert "private" not in str(raised.value)
    assert proxies.open() == [] and not runtime.running
