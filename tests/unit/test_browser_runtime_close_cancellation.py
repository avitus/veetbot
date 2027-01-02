"""Cancelling a caller never leaves a browser, driver or display running.

docs/plan/browser-automation.md, "Sessions, isolation, and provider placement":
a browser's shutdown is "never cut short", because cutting it "would leave ...
a browser running with no handle to stop it" (ADR-0387). The runtime holds the
only handles to its Chromium, its Playwright driver, its display and its
temporary home, so a cancelled ``close()`` may stop waiting but the release it
began has to finish, and a later ``close()`` has to wait for that same release.

Every case drives ``PythonPlaywrightRuntime`` over scripted Playwright objects:
no browser starts.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any
from unittest.mock import Mock

import pytest

from agent_core.adapters.browser.playwright import PythonPlaywrightRuntime
from agent_core.browser_control_plane.runtime import HostedPlaywrightSessionRuntime
from agent_core.domain.execution import EgressPolicy

ORIGINS = ("https://site.example",)
PROXY_URL = "http://127.0.0.1:9"
NO_SESSION = b'{"format_version":1}'

# What a started headed runtime owns, in the order close() releases it.
RELEASES = ["context.close", "transport.close", "browser.close", "driver.stop", "display.close"]

# The same without the document transport, which these cases leave unscripted.
OWNED_AFTER_A_FAILED_START = [release for release in RELEASES if release != "transport.close"]

# Where a headed start can be waiting once the runtime owns something to release.
START_STEPS = [
    "driver.start",
    "selectors.register",
    "browser.launch",
    "context.open",
    "page.open",
    "page.session",
    "page.session.send",
    "browser.session",
    "browser.session.send",
]


class Script:
    """Each step a start or a close takes, which one waits, and which one fails."""

    def __init__(self, *, parks_at: str | None = None, fails_at: str | None = None) -> None:
        self.parks_at = parks_at
        self.fails_at = fails_at
        self.parked = asyncio.Event()
        self.release = asyncio.Event()
        self.began: list[str] = []
        self.finished: list[str] = []

    async def step(self, name: str) -> None:
        self.began.append(name)
        if name == self.fails_at:
            raise RuntimeError("private browser diagnostic")
        if name == self.parks_at:
            self.parked.set()
            await self.release.wait()
        self.finished.append(name)

    def released(self) -> list[str]:
        """The releases that ran to their end, in order."""
        return [name for name in self.finished if name in RELEASES]


class ScriptedDisplay:
    def __init__(self, script: Script) -> None:
        self._script = script

    async def start(self) -> str:
        await self._script.step("display.start")
        return ":77"

    async def close(self) -> None:
        await self._script.step("display.close")


class ScriptedTransport:
    def __init__(self, script: Script) -> None:
        self._script = script

    async def aclose(self) -> None:
        await self._script.step("transport.close")


class ScriptedChromium:
    """Playwright's objects as the runtime uses them to start and to stop."""

    def __init__(self, script: Script) -> None:
        self.script = script
        self.launches = 0
        step = script.step

        async def send(method: str, params: Any = None) -> dict[str, Any]:
            del params
            await step(f"{self._sending}.send")
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main"}}}
            return {}

        self._sending = "page.session"
        session = Mock()
        session.send = send

        async def page_session(page: Any) -> Mock:
            del page
            await step("page.session")
            return session

        async def browser_session() -> Mock:
            await step("browser.session")
            self._sending = "browser.session"
            return session

        async def new_page() -> Mock:
            await step("page.open")
            return Mock()

        async def close_context() -> None:
            await step("context.close")

        self.context = Mock()
        self.context.new_page = new_page
        self.context.new_cdp_session = page_session
        self.context.close = close_context

        async def new_context(**options: Any) -> Mock:
            del options
            await step("context.open")
            return self.context

        async def close_browser() -> None:
            await step("browser.close")

        self.browser = Mock()
        self.browser.new_context = new_context
        self.browser.new_browser_cdp_session = browser_session
        self.browser.close = close_browser

        async def launch(**options: Any) -> Mock:
            del options
            await step("browser.launch")
            self.launches += 1
            return self.browser

        async def register(*args: Any, **options: Any) -> None:
            del args, options
            await step("selectors.register")

        async def stop() -> None:
            await step("driver.stop")

        self.playwright = Mock()
        self.playwright.chromium.launch = launch
        self.playwright.selectors.register = register
        self.playwright.stop = stop

        async def start() -> Mock:
            await step("driver.start")
            return self.playwright

        self.manager = Mock()
        self.manager.start = start

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "agent_core.adapters.browser.playwright.async_playwright", lambda: self.manager
        )


def headed_runtime(script: Script) -> PythonPlaywrightRuntime:
    return PythonPlaywrightRuntime(virtual_display_factory=lambda: ScriptedDisplay(script))


async def started(
    monkeypatch: pytest.MonkeyPatch, script: Script
) -> tuple[PythonPlaywrightRuntime, str]:
    """A headed runtime that owns every part, and the temporary home it made."""
    ScriptedChromium(script).install(monkeypatch)
    runtime = headed_runtime(script)
    await runtime.start(PROXY_URL, ORIGINS, headed=True)
    assert runtime._temporary_home is not None
    home = runtime._temporary_home.name
    # The document transport opens no connection until used; script its close.
    assert runtime._document_transport is not None
    await runtime._document_transport.aclose()
    runtime._document_transport = ScriptedTransport(script)  # type: ignore[assignment]
    return runtime, home


async def cancel_once_parked(task: asyncio.Task[Any], script: Script) -> None:
    await asyncio.wait_for(script.parked.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("step", RELEASES)
async def test_a_close_cancelled_at_any_step_still_releases_everything_it_owns(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A cancelled close forgot the parts it had not reached, so nothing could stop them."""
    script = Script(parks_at=step)
    runtime, home = await started(monkeypatch, script)

    await cancel_once_parked(asyncio.create_task(runtime.close()), script)
    script.release.set()
    await asyncio.wait_for(runtime.close(), timeout=2)

    assert script.released() == RELEASES
    assert not os.path.exists(home)
    assert runtime._browser is None and runtime._playwright is None


async def test_a_later_close_waits_for_the_release_a_cancelled_close_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its caller frees the browser's slot on return: not before the browser stopped."""
    script = Script(parks_at="browser.close")
    runtime, _home = await started(monkeypatch, script)
    await cancel_once_parked(asyncio.create_task(runtime.close()), script)

    again = asyncio.create_task(runtime.close())
    await asyncio.sleep(0.05)
    still_waiting = not again.done()
    script.release.set()
    await asyncio.wait_for(again, timeout=2)

    assert still_waiting
    assert script.began.count("browser.close") == 1
    assert script.released() == RELEASES


async def test_a_second_cancellation_does_not_stop_the_release_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = Script(parks_at="context.close")
    runtime, home = await started(monkeypatch, script)
    await cancel_once_parked(asyncio.create_task(runtime.close()), script)

    again = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    again.cancel()
    with pytest.raises(asyncio.CancelledError):
        await again
    script.release.set()
    await asyncio.wait_for(runtime.close(), timeout=2)

    assert script.released() == RELEASES
    assert not os.path.exists(home)


async def test_a_start_waits_for_a_release_still_running_on_the_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Starting over it would have the old release clear the new browser's handles."""
    script = Script(parks_at="browser.close")
    runtime, _home = await started(monkeypatch, script)
    chromium = ScriptedChromium(script)
    chromium.install(monkeypatch)
    await cancel_once_parked(asyncio.create_task(runtime.close()), script)

    starting = asyncio.create_task(runtime.start(PROXY_URL, ORIGINS, headed=True))
    await asyncio.sleep(0.05)
    launched_early = chromium.launches
    script.release.set()
    await asyncio.wait_for(starting, timeout=2)

    assert launched_early == 0
    assert chromium.launches == 1
    assert runtime._browser is chromium.browser
    await runtime.close()
    # The second browser's document transport is the real, unscripted one.
    assert script.released() == RELEASES + OWNED_AFTER_A_FAILED_START


@pytest.mark.parametrize("step", START_STEPS)
async def test_a_start_cancelled_at_any_step_is_released_by_its_owners_close(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The hosted service closes a browser whose start it cancelled (ADR-0387).

    Playwright's driver is a process from the moment its start begins, and only
    what that start returns can stop it: a start cancelled there leaves the
    driver to finish starting, and the close stops it then.
    """
    script = Script(parks_at=step)
    ScriptedChromium(script).install(monkeypatch)
    runtime = headed_runtime(script)
    starting = asyncio.create_task(runtime.start(PROXY_URL, ORIGINS, headed=True))
    await asyncio.wait_for(script.parked.wait(), timeout=2)
    assert runtime._temporary_home is not None
    home = runtime._temporary_home.name

    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    closing = asyncio.create_task(runtime.close())
    script.release.set()
    await asyncio.wait_for(closing, timeout=2)

    # The driver stops whatever Chromium it launched; the rest is what was reached.
    assert {"driver.stop", "display.close"} <= set(script.released())
    if "browser.launch" in script.finished:
        assert "browser.close" in script.released()
    if "context.open" in script.finished:
        assert "context.close" in script.released()
    assert not os.path.exists(home)


class Proxies:
    """The egress proxy factory: whether each proxy it handed out was closed."""

    def __init__(self, script: Script) -> None:
        self._script = script
        self.closed: list[bool] = []

    async def __call__(self, policy: EgressPolicy, *, tenant_id: str) -> Any:
        del policy, tenant_id
        await self._script.step("proxy.start")
        index = len(self.closed)
        self.closed.append(False)
        proxy = Mock()
        proxy.url = PROXY_URL

        async def close() -> None:
            self.closed[index] = True

        proxy.close = close
        return proxy


@pytest.mark.parametrize("step", OWNED_AFTER_A_FAILED_START)
async def test_a_failed_hosted_start_cancelled_during_its_cleanup_is_released_by_the_service(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A start limit, a revocation or a caller leaving can cancel a failed start's cleanup.

    The service then closes the runtime as it closes every start it ends; that
    close must still find, and wait for, the browser the cleanup was stopping.
    """
    script = Script(fails_at="page.open", parks_at=step)
    ScriptedChromium(script).install(monkeypatch)
    proxies = Proxies(script)
    hosted = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=headed_runtime(script), proxy_factory=proxies
    )

    starting = asyncio.create_task(hosted.start(NO_SESSION, ORIGINS, headed=True))
    await cancel_once_parked(starting, script)
    closing = asyncio.create_task(hosted.close())
    await asyncio.sleep(0.05)
    returned_early = closing.done()
    script.release.set()
    await asyncio.wait_for(closing, timeout=2)

    assert not returned_early
    assert script.released() == OWNED_AFTER_A_FAILED_START
    assert proxies.closed == [True]


@pytest.mark.parametrize("step", ["proxy.start", "display.start", *START_STEPS])
async def test_a_hosted_start_cancelled_at_any_step_is_released_by_the_services_close(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The service closes every browser whose start it ends (ADR-0387).

    A start limit, a revocation, a released acquisition or a caller leaving
    cancels the start wherever it is; the close that follows has to release
    the proxy, the display, the driver and the browser it had reached.
    """
    script = Script(parks_at=step)
    ScriptedChromium(script).install(monkeypatch)
    proxies = Proxies(script)
    hosted = HostedPlaywrightSessionRuntime(
        tenant_id="tenant-a", runtime=headed_runtime(script), proxy_factory=proxies
    )

    starting = asyncio.create_task(hosted.start(NO_SESSION, ORIGINS, headed=True))
    await cancel_once_parked(starting, script)
    closing = asyncio.create_task(hosted.close())
    script.release.set()
    await asyncio.wait_for(closing, timeout=2)

    assert all(proxies.closed)
    assert len(proxies.closed) == (0 if step == "proxy.start" else 1)
    released = script.released()
    # A display and a driver are processes from the moment their start begins;
    # a browser or a context the start never received is the driver's to stop.
    for release, owned in [
        ("display.close", "display.start" in script.began),
        ("driver.stop", "driver.start" in script.began),
        ("browser.close", "browser.launch" in script.finished),
        ("context.close", "context.open" in script.finished),
    ]:
        assert (release in released) == owned, (release, released)
