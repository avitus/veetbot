"""The shared event-stream helpers: the resume point and the idle heartbeat.

Both event streams (`/v1/runs/{run_id}/events` and `/v1/cockpit/stream`) validate
`Last-Event-ID` and interleave heartbeats the same way
(`docs/plan/http-api-and-streaming.md`, "The event stream"), so one
implementation serves both.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import pytest

from agent_core.api.boundary import MalformedRequestError
from agent_core.api.sse import MAX_EVENT_SEQUENCE, heartbeat, heartbeat_frames, resume_cursor
from agent_core.domain.views import PersistedStreamFrame, StreamFrame, TransientStreamFrame


def test_resume_cursor_accepts_exactly_the_sequences_the_event_log_can_hold() -> None:
    assert resume_cursor(None) is None
    assert resume_cursor("0") == 0
    assert resume_cursor(str(MAX_EVENT_SEQUENCE)) == MAX_EVENT_SEQUENCE == 2**63 - 1
    for value, message in (
        ("abc", "Last-Event-ID must be an integer"),
        ("", "Last-Event-ID must be an integer"),
        ("-1", "Last-Event-ID must not be negative"),
        (str(MAX_EVENT_SEQUENCE + 1), "Last-Event-ID is out of range"),
    ):
        with pytest.raises(MalformedRequestError) as raised:
            resume_cursor(value)
        assert str(raised.value) == message


def _frame(sequence: int) -> PersistedStreamFrame:
    return PersistedStreamFrame(sequence=sequence, event="tool.call.started", data={"n": sequence})


async def test_heartbeat_frames_fills_idle_time_without_restarting_the_source() -> None:
    release = asyncio.Event()
    opened = 0

    async def source() -> AsyncGenerator[StreamFrame, None]:
        nonlocal opened
        opened += 1
        yield _frame(1)
        await release.wait()
        yield TransientStreamFrame(event="message.delta", data={"text": "hi"})

    stream = heartbeat_frames(source, 0.01)
    assert await anext(stream) == b'id: 1\nevent: tool.call.started\ndata: {"n":1}\n\n'
    assert await anext(stream) == heartbeat()
    assert await anext(stream) == heartbeat()
    release.set()
    assert await anext(stream) == b'event: message.delta\ndata: {"text":"hi"}\n\n'
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert opened == 1


async def test_heartbeat_frames_closes_an_idle_source_when_the_stream_is_closed() -> None:
    closed = asyncio.Event()

    async def source() -> AsyncGenerator[StreamFrame, None]:
        try:
            yield _frame(1)
            await asyncio.Event().wait()
        finally:
            closed.set()

    before = asyncio.all_tasks()
    stream = heartbeat_frames(source, 0.01)
    await anext(stream)
    assert await anext(stream) == heartbeat()
    assert not closed.is_set()

    await stream.aclose()

    assert closed.is_set()
    assert asyncio.all_tasks() == before


async def test_heartbeat_frames_does_not_open_the_source_until_it_is_read() -> None:
    opened = 0

    def source() -> AsyncGenerator[StreamFrame, None]:
        nonlocal opened
        opened += 1

        async def frames() -> AsyncGenerator[StreamFrame, None]:
            yield _frame(1)

        return frames()

    stream = heartbeat_frames(source, 0.01)
    assert opened == 0
    await stream.aclose()
    assert opened == 0
