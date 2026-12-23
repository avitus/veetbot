"""Regression for cancellation during SQLAlchemy asyncpg pool termination."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy.util.concurrency import greenlet_spawn

from agent_core.adapters.persistence.database import create_engine
from agent_core.config import DeploymentMode
from agent_core.observability.journal import journal_failure
from agent_core.observability.logging import configure_logging
from tests.unit.test_logging import restored_logging as restored_logging


class RawConnection:
    """Offline asyncpg driver with a controllable graceful and forced close."""

    def __init__(
        self,
        *,
        confirm_close: bool = True,
        failure: RuntimeError | None = None,
    ) -> None:
        self.confirm_close = confirm_close
        self.failure = failure
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.terminated = 0
        self.closed = False
        self.close_task: asyncio.Task[Any] | None = None

    async def close(self, *, timeout: float) -> None:
        self.close_task = asyncio.current_task()
        self.started.set()
        try:
            if self.failure is not None:
                raise self.failure
            await self.release.wait()
        finally:
            self.finished.set()

    def terminate(self) -> None:
        self.terminated += 1
        self.closed = self.confirm_close
        self.release.set()

    def is_closed(self) -> bool:
        return self.closed


def _pool_events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    events: list[dict[str, object]] = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()
    ]
    return [
        event for event in events if str(event.get("logger", "")).startswith("sqlalchemy.pool.")
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("restored_logging")
@pytest.mark.parametrize(
    ("cancel", "confirm_close"),
    [
        pytest.param(True, True, id="cancelled-forced-close-confirmed"),
        pytest.param(True, False, id="cancelled-forced-close-unconfirmed"),
        pytest.param(False, False, id="genuine-runtime-error"),
    ],
)
async def test_asyncpg_pool_termination_logging(
    capsys: pytest.CaptureFixture[str],
    cancel: bool,
    confirm_close: bool,
) -> None:
    configure_logging(DeploymentMode.PRODUCTION)
    engine = create_engine("postgresql+asyncpg://")
    pool: Any = engine.sync_engine.pool
    dialect: Any = engine.sync_engine.dialect
    raw = RawConnection(
        confirm_close=confirm_close,
        failure=None if cancel else RuntimeError("genuine close failure"),
    )

    async def creator(*args: Any, **kwargs: Any) -> RawConnection:
        return raw

    try:
        async with asyncio.timeout(5):
            connection: Any = await greenlet_spawn(dialect.connect, async_creator_fn=creator)
            task = asyncio.create_task(
                greenlet_spawn(pool._close_connection, connection, terminate=True)
            )
            try:
                await raw.started.wait()
                if cancel:
                    assert not raw.finished.is_set()
                    assert not raw.is_closed()
                    assert not task.done()
                    assert task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    assert task.cancelled()
                    assert raw.terminated == 1
                    assert raw.is_closed() is confirm_close
                    await raw.finished.wait()
                else:
                    await task
                    assert raw.terminated == 0
                    assert not raw.is_closed()
                assert raw.finished.is_set()
            finally:
                raw.release.set()
                if not task.done():
                    task.cancel()
                async with asyncio.timeout(5):
                    await asyncio.gather(task, return_exceptions=True)
                    if raw.close_task is not None:
                        await asyncio.gather(raw.close_task, return_exceptions=True)
    finally:
        async with asyncio.timeout(5):
            await engine.dispose()

    events = _pool_events(capsys)
    assert len(events) == 1, events
    event = events[0]
    assert event["logger"] == "sqlalchemy.pool.impl.AsyncAdaptedQueuePool"
    assert event["error_class"] == ("CancelledError" if cancel else "RuntimeError")
    assert isinstance(event["error_fingerprint"], str)
    assert event["error_fingerprint"]

    if cancel and confirm_close:
        assert (
            event["level"] == "warning"
            and event["event"] == "database_connection_termination_cancelled"
        ), "expected closed asyncpg cancellation"
    else:
        assert event["level"] == "error"
        assert event["event"] == "Exception terminating connection"

    row = {
        **event,
        "tenant_id": "local",
        "run_id": "00000000-0000-4000-8000-000000000042",
        "release_id": "20261210-160616-2d8462a",
    }
    failure = journal_failure(json.dumps(row).encode(), "local")
    if cancel and confirm_close:
        assert failure is None
    elif cancel:
        assert failure and failure.event == "asyncpg_termination_cancelled"
        for change in (
            {"termination_adapter": None},
            {"termination_adapter": "other"},
            {"logger": "other"},
            {"error_class": "RuntimeError"},
            {"event": "other"},
        ):
            other = journal_failure(json.dumps({**row, **change}).encode(), "local")
            assert other and other.event == "service_error"
    else:
        assert failure and failure.event == "service_error"
