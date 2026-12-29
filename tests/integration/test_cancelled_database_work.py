"""Client disconnects must not strand a checked-out PostgreSQL connection."""

import asyncio
from typing import Any

import anyio
import pytest

from agent_core.adapters.persistence.unit_of_work import PostgresUnitOfWork
from agent_core.bootstrap import build
from tests.integration.m2_support import database_settings


@pytest.mark.parametrize("phase", ["enter", "body"])
async def test_cancelled_request_returns_connection(
    phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.pool import QueuePool

    async with build(settings=database_settings(), storage="postgres") as app:
        work = app.uow_factory()
        assert isinstance(work, PostgresUnitOfWork)
        execute = AsyncSession.execute
        pools: list[QueuePool] = []

        async def intercept(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
            result = await execute(session, *args, **kwargs)
            pool = session.get_bind().engine.pool
            assert isinstance(pool, QueuePool)
            pools.append(pool)
            if phase == "enter":
                scope.cancel()
                await asyncio.sleep(0)
            return result

        monkeypatch.setattr(AsyncSession, "execute", intercept)
        with anyio.CancelScope() as scope:
            async with work:
                scope.cancel()
                await asyncio.sleep(0)
        assert scope.cancelled_caught
        assert pools and pools[0].checkedout() == 0
