"""Resolve an interrupted export using durable events in the owner's run."""

import hashlib
from dataclasses import replace
from pathlib import Path

from agent_core.bootstrap import build
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from agent_core.runtime.worker import DurableWorker
from tests.integration.m2_support import database_settings
from tests.unit.test_export_continuation import _cutoff, _finish


async def test_postgres_export_continuation(tmp_path: Path) -> None:
    prefix = "Row one,☀\n" * 4000
    script = FakeModelScript(
        turns=[_cutoff(prefix), _finish("Last row"), ScriptedTurn(text="Done.")]
    )
    async with build(
        settings=replace(database_settings(), artifact_root=tmp_path),
        storage="postgres",
        script=script,
    ) as app:
        run_id = await app.runs.submit("Write a report.")
        worker = DurableWorker(
            uow_factory=app.uow_factory,
            executor=app.executor,
            clock=app.clock,
            worker_id="export-continuation",
        )
        assert await worker.run_once()
        run = await app.runs.get(run_id)
        assert run.status is RunStatus.COMPLETED, run.failure
        async with app.uow_factory() as uow:
            [artifact] = await uow.artifacts.list_for_run(run_id, app.principal)
        assert artifact.sha256 == hashlib.sha256((prefix + "Last row").encode()).hexdigest()
        assert artifact.expires_at is None
