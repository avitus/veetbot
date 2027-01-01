"""Closing a wakeup whose database connections are already broken never raises.

`docs/plan/scheduling.md` keeps queue correctness in PostgreSQL and treats
`LISTEN`/`NOTIFY` as a latency hint. The hint is closed in the workers'
`finally` blocks ahead of the engine's own disposal, so a connection that fails
while closing must not stop the shutdown that follows it. Both wakeups are held
to the same rule for their listener and their publisher.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from agent_core.adapters.notification_wakeup import PostgresNotificationWakeup
from agent_core.adapters.schedule_wakeup import PostgresScheduleWakeup


class _BrokenConnection:
    """Works until shutdown, then fails every call the way a reset socket does."""

    def __init__(self) -> None:
        self.close_attempts = 0

    def is_closed(self) -> bool:
        return False

    async def add_listener(self, channel: str, listener: Callable[..., None]) -> None:
        del channel, listener

    async def remove_listener(self, channel: str, listener: Callable[..., None]) -> None:
        del channel, listener
        raise OSError("connection reset")

    async def execute(self, query: str, channel: str, payload: str) -> None:
        del query, channel, payload

    async def close(self) -> None:
        self.close_attempts += 1
        raise OSError("connection reset")


@pytest.mark.parametrize(
    ("module", "wakeup_type"),
    [
        pytest.param("notification_wakeup", PostgresNotificationWakeup, id="notification"),
        pytest.param("schedule_wakeup", PostgresScheduleWakeup, id="schedule"),
    ],
)
async def test_close_survives_broken_listener_and_publisher_connections(
    monkeypatch: pytest.MonkeyPatch, module: str, wakeup_type: Callable[[str], Any]
) -> None:
    connections: list[_BrokenConnection] = []

    async def connect(_dsn: str) -> _BrokenConnection:
        connections.append(_BrokenConnection())
        return connections[-1]

    monkeypatch.setattr(f"agent_core.adapters.{module}.asyncpg.connect", connect)
    wakeup = wakeup_type("postgresql://localhost/test")
    await wakeup.notify()
    await wakeup.wait(0.001)
    assert len(connections) == 2

    await wakeup.close()

    # Both connections were asked to close, and neither is kept for reuse.
    assert [connection.close_attempts for connection in connections] == [1, 1]
    assert wakeup._publisher is None
    assert wakeup._listener is None
