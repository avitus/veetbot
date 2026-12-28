from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import DBAPIError

from agent_core.adapters.determinism import FixedClock
from agent_core.domain.runs import RunStatus
from agent_core.runtime.executor import RunExecutor
from tests.contract.support import NOW, run


class DeadlockDetectedError(Exception):
    sqlstate = "40P01"


async def test_incident_regression() -> None:
    owner = MagicMock()
    owner._clock = FixedClock(NOW)
    transactions = [MagicMock(), MagicMock()]
    owner._uow_factory.side_effect = transactions.copy()
    deadlock = DBAPIError(None, None, DeadlockDetectedError(), False)
    for transaction in transactions:
        transaction.__aenter__.return_value.checkpoints.latest = AsyncMock(side_effect=deadlock)
    with patch("agent_core.runtime.executor.finalize", new_callable=AsyncMock) as finalize:
        try:
            await RunExecutor._execute_running(
                owner, run(status=RunStatus.RUNNING), lease=MagicMock()
            )
        except DBAPIError as error:
            assert error is deadlock
        else:
            pytest.fail("attempted finalization without loading the durable checkpoint")
        finalize.assert_not_awaited()
    assert owner._uow_factory.call_count == 2
    for transaction in transactions:
        transaction.__aexit__.assert_awaited_once()
