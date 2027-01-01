"""SSE framing where only durable sequences receive ids."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import suppress
from typing import cast

import anyio
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from agent_core.api.boundary import MalformedRequestError
from agent_core.domain.views import PersistedStreamFrame, StreamFrame

# Event sequences are PostgreSQL BIGINT values; no stream can resume past one.
MAX_EVENT_SEQUENCE = 2**63 - 1


def encode_sse(frame: StreamFrame) -> bytes:
    lines: list[str] = []
    if isinstance(frame, PersistedStreamFrame):
        lines.append(f"id: {frame.sequence}")
    lines.append(f"event: {frame.event}")
    lines.append(
        "data: "
        + json.dumps(
            frame.data,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def heartbeat() -> bytes:
    return b": heartbeat\n\n"


def resume_cursor(last_event_id: str | None) -> int | None:
    """Validate `Last-Event-ID` so a bad resume point fails before any stream byte."""
    if last_event_id is None:
        return None
    try:
        after = int(last_event_id)
    except ValueError as exc:
        raise MalformedRequestError("Last-Event-ID must be an integer") from exc
    if after < 0:
        raise MalformedRequestError("Last-Event-ID must not be negative")
    if after > MAX_EVENT_SEQUENCE:
        raise MalformedRequestError("Last-Event-ID is out of range")
    return after


async def heartbeat_frames(
    open_source: Callable[[], AsyncIterator[StreamFrame]], interval: float
) -> AsyncGenerator[bytes, None]:
    """Encode a source's frames, writing a heartbeat whenever it is idle for `interval`.

    The source is opened on first read and closed with this stream, so a source
    that owns a subscription gives it back when the client leaves.
    """
    iterator = cast(AsyncGenerator[StreamFrame, None], open_source().__aiter__())
    pending: asyncio.Task[StreamFrame] | None = None

    async def next_frame() -> StreamFrame:
        """Await one source frame without restarting its iterator during a heartbeat."""
        return await iterator.__anext__()

    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(next_frame())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield heartbeat()
                continue
            try:
                frame = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield encode_sse(frame)
    finally:
        if pending is not None:
            pending.cancel()
            with suppress(asyncio.CancelledError, StopAsyncIteration):
                await pending
        await iterator.aclose()


class EventStreamResponse(StreamingResponse):
    """An SSE response whose stream is closed when the request ends, however it ends.

    Starlette abandons the body iterator when a client drops, and only garbage
    collection would reach it after that. A stream can own a database connection,
    so its cleanup runs here, shielded from the request's cancelled scope.
    """

    def __init__(
        self,
        frames: AsyncGenerator[bytes, None],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            frames,
            media_type="text/event-stream",
            headers={**(headers or {}), "X-Accel-Buffering": "no"},
        )
        self._frames = frames

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the stream, then close it even if the request was cancelled."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._frames.aclose()
