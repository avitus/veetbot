"""A failed project-catalog probe withholds the table tools and records why.

The composition root logs that the tools are unavailable. A probe that timed
out already said so; one the database refused or failed said nothing, leaving
no way to tell an unreachable database from missing grants.
"""

import logging

import pytest
from sqlalchemy.exc import OperationalError

from agent_core.adapters.persistence import project_tables
from agent_core.adapters.persistence.project_tables import serving_project_catalogs_ready

ADDRESS = "db.internal.test:5432"


class _FailingEngine:
    def __init__(self, error: Exception) -> None:
        self._error = error
        self.disposed = False

    def connect(self) -> object:
        raise self._error

    async def dispose(self) -> None:
        self.disposed = True


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(f"connection refused by {ADDRESS}"),
        OperationalError("SELECT 1", {}, Exception(f"server at {ADDRESS} closed the connection")),
    ],
    ids=["refused", "driver-error"],
)
async def test_a_failed_probe_withholds_the_tools_and_names_the_failure(
    error: Exception, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _FailingEngine(error)
    monkeypatch.setattr(project_tables, "create_engine", lambda _url: engine)
    caplog.set_level(logging.WARNING, logger=project_tables.__name__)

    assert not await serving_project_catalogs_ready("postgresql+asyncpg://unused/unused")

    assert engine.disposed
    failures = [
        record for record in caplog.records if record.getMessage() == "project_catalog_probe_failed"
    ]
    assert len(failures) == 1, [record.getMessage() for record in caplog.records]
    assert getattr(failures[0], "error_type", None) == type(error).__name__
    # Only the failure's class is recorded: a driver message can carry the address.
    assert failures[0].exc_info is None
    assert ADDRESS not in repr(vars(failures[0]))
