"""Notification wakeup connections are reused and recover after failure."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from agent_core.adapters.notification_wakeup import (
    NOTIFICATION_WAKEUP_CHANNEL,
    InMemoryNotificationWakeup,
    PostgresNotificationWakeup,
)


class FakeConnection:
    def __init__(self, *, fail_execute: bool = False, fail_listen: bool = False) -> None:
        self.fail_execute = fail_execute
        self.fail_listen = fail_listen
        self.closed = False
        self.added = 0
        self.removed = 0
        self.published: list[tuple[str, str]] = []
        self.listener: Callable[..., None] | None = None

    def is_closed(self) -> bool:
        return self.closed

    async def add_listener(self, channel: str, listener: Callable[..., None]) -> None:
        if self.fail_listen:
            raise OSError("listen failed")
        assert channel == NOTIFICATION_WAKEUP_CHANNEL
        self.listener = listener
        self.added += 1

    async def remove_listener(self, channel: str, listener: Callable[..., None]) -> None:
        del channel, listener
        self.removed += 1

    async def execute(self, query: str, channel: str, payload: str) -> None:
        del query
        if self.fail_execute:
            raise OSError("publisher failed")
        self.published.append((channel, payload))

    async def close(self) -> None:
        self.closed = True


def _connecting(
    monkeypatch: pytest.MonkeyPatch, *connections: FakeConnection
) -> list[FakeConnection]:
    """Hand out the given connections in order and record each one opened."""
    opened: list[FakeConnection] = []

    async def connect(_dsn: str) -> FakeConnection:
        connection = connections[len(opened)]
        opened.append(connection)
        return connection

    monkeypatch.setattr("agent_core.adapters.notification_wakeup.asyncpg.connect", connect)
    return opened


async def test_postgres_notification_wakeup_reuses_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection()
    opened = _connecting(monkeypatch, connection)
    wakeup = PostgresNotificationWakeup("postgresql://localhost/test")

    await wakeup.wait(0.001)
    await wakeup.wait(0.001)
    await wakeup.close()

    assert opened == [connection]
    assert connection.added == 1
    assert connection.removed == 1
    assert connection.closed


async def test_postgres_notification_wakeup_drops_failed_publisher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publisher that failed is closed, and the next wakeup opens one it then keeps."""
    failed, replacement = FakeConnection(fail_execute=True), FakeConnection()
    opened = _connecting(monkeypatch, failed, replacement)
    wakeup = PostgresNotificationWakeup("postgresql://localhost/test")

    with pytest.raises(OSError, match="publisher failed"):
        await wakeup.notify()
    assert failed.closed

    await wakeup.notify()
    await wakeup.notify()

    assert opened == [failed, replacement]
    assert replacement.published == [(NOTIFICATION_WAKEUP_CHANNEL, "due")] * 2
    await wakeup.close()
    assert replacement.closed


async def test_a_listener_that_cannot_subscribe_is_closed_and_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A half-opened listener is never kept: it would wait on a channel it never joined."""
    refused, replacement = FakeConnection(fail_listen=True), FakeConnection()
    opened = _connecting(monkeypatch, refused, replacement)
    wakeup = PostgresNotificationWakeup("postgresql://localhost/test")

    with pytest.raises(OSError, match="listen failed"):
        await wakeup.wait(0.001)
    assert refused.closed

    await wakeup.wait(0.001)

    assert opened == [refused, replacement]
    assert replacement.added == 1


async def test_a_listener_the_server_closed_is_replaced_before_the_next_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dropped, replacement = FakeConnection(), FakeConnection()
    opened = _connecting(monkeypatch, dropped, replacement)
    wakeup = PostgresNotificationWakeup("postgresql://localhost/test")

    await wakeup.wait(0.001)
    dropped.closed = True
    await wakeup.wait(0.001)
    await wakeup.close()

    assert opened == [dropped, replacement]
    assert replacement.added == 1
    # Only the live listener is unsubscribed; the dropped one is already gone.
    assert (dropped.removed, replacement.removed) == (0, 1)


async def test_a_received_notification_ends_one_wait_and_is_then_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection()
    _connecting(monkeypatch, connection)
    wakeup = PostgresNotificationWakeup("postgresql://localhost/test")
    await wakeup.wait(0.001)
    assert connection.listener is not None

    connection.listener(connection, 1, NOTIFICATION_WAKEUP_CHANNEL, "due")

    # The hint arrived between polls: the next wait returns without its timeout.
    await asyncio.wait_for(wakeup.wait(60), 1)
    # One hint wakes one poll; the following wait sleeps again.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(wakeup.wait(60), 0.05)


async def test_the_in_memory_wakeup_ends_one_wait_per_notification() -> None:
    wakeup = InMemoryNotificationWakeup()
    await wakeup.wait(0.001)

    await wakeup.notify()

    await asyncio.wait_for(wakeup.wait(60), 1)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(wakeup.wait(60), 0.05)


@pytest.mark.parametrize("timeout_seconds", [0, -1])
async def test_a_wait_without_a_positive_timeout_is_refused_before_connecting(
    monkeypatch: pytest.MonkeyPatch, timeout_seconds: float
) -> None:
    """Polling stays authoritative, so a wait can never be unbounded."""
    opened = _connecting(monkeypatch)

    with pytest.raises(ValueError, match="must be positive"):
        await PostgresNotificationWakeup("postgresql://localhost/test").wait(timeout_seconds)
    with pytest.raises(ValueError, match="must be positive"):
        await InMemoryNotificationWakeup().wait(timeout_seconds)

    assert opened == []
