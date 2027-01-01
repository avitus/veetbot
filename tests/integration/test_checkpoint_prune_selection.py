"""The checkpoint prune sweep selects only chains it would shorten.

Retention (event-log-and-persistence.md, "Checkpoints") prunes, before a run is
terminal, the checkpoints older than its most recent full snapshot. A live or
parked run whose chain starts at that snapshot has nothing to prune, so a
maintenance pass must not select it again on every pass, and deciding what to
delete must not load the stored snapshots.
"""

from uuid import UUID

from sqlalchemy import event, func, select
from sqlalchemy.engine import Engine

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.database import create_engine
from agent_core.adapters.persistence.sqlalchemy_models import CheckpointRow
from agent_core.bootstrap import Composition, build
from agent_core.domain.runs import RunCheckpoint, RunStatus
from tests.contract.support import NOW
from tests.integration.m2_support import database_settings


async def _append(app: Composition, run_id: UUID, *, full: bool) -> int:
    async with app.uow_factory() as uow:
        latest = await uow.checkpoints.latest(run_id)
        version = 1 if latest is None else latest.version + 1
        return await uow.checkpoints.write(
            run_id,
            RunCheckpoint(run_id=run_id, version=version, status=RunStatus.RUNNING, created_at=NOW),
            full=full,
        )


async def _selected(app: Composition) -> list[tuple[UUID, bool]]:
    async with app.uow_factory() as uow:
        return await uow.maintenance.checkpoint_runs(100)


async def test_a_chain_starting_at_its_latest_full_snapshot_is_not_selected() -> None:
    clock = FixedClock(NOW)
    async with build(settings=database_settings(), storage="postgres", clock=clock) as app:
        run_id = await app.runs.submit("a run that is still in progress")
        await _append(app, run_id, full=True)
        first_full = await _append(app, run_id, full=False) - 1
        await _append(app, run_id, full=False)

        # Everything stored is the latest full snapshot and the deltas after it.
        async with app.uow_factory() as uow:
            assert await uow.checkpoints.prune(run_id, terminal=False) == first_full - 1
        assert await _selected(app) == [], "a chain with nothing to prune was selected"

        second_full = await _append(app, run_id, full=True)
        await _append(app, run_id, full=False)
        assert await _selected(app) == [(run_id, False)]

        async with app.uow_factory() as uow:
            assert await uow.checkpoints.prune(run_id, terminal=False) == second_full - first_full
            restored = await uow.checkpoints.latest(run_id)
        assert restored is not None and restored.version == second_full + 1
        assert await _selected(app) == []


async def test_prune_decides_from_versions_without_loading_snapshots() -> None:
    clock = FixedClock(NOW)
    settings = database_settings()
    engine = create_engine(settings.database_url)
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    try:
        async with build(settings=settings, storage="postgres", clock=clock) as app:
            run_id = await app.runs.submit("a run with two full snapshots")
            await _append(app, run_id, full=True)
            await _append(app, run_id, full=False)
            kept = await _append(app, run_id, full=True)
            event.listen(Engine, "before_cursor_execute", record)
            try:
                async with app.uow_factory() as uow:
                    assert await uow.checkpoints.prune(run_id, terminal=False) == kept - 1
            finally:
                event.remove(Engine, "before_cursor_execute", record)
        async with engine.connect() as connection:
            remaining = (
                await connection.execute(
                    select(func.min(CheckpointRow.version), func.count()).where(
                        CheckpointRow.run_id == run_id
                    )
                )
            ).one()
        assert tuple(remaining) == (kept, 1)
    finally:
        await engine.dispose()
    reads = [statement for statement in statements if "FROM checkpoints" in statement]
    assert reads, "the prune read no checkpoint rows"
    assert not any("checkpoints.state" in statement for statement in reads), reads


async def test_a_write_after_a_prune_in_one_unit_of_work_still_reads_the_snapshots() -> None:
    """Retention leaves snapshots unloaded; the next write must load them itself."""
    clock = FixedClock(NOW)
    async with build(settings=database_settings(), storage="postgres", clock=clock) as app:
        run_id = await app.runs.submit("a run pruned and written together")
        await _append(app, run_id, full=True)
        kept = await _append(app, run_id, full=True)
        async with app.uow_factory() as uow:
            assert await uow.checkpoints.prune(run_id, terminal=False) == kept - 1
            working = RunCheckpoint(
                run_id=run_id,
                version=kept + 1,
                status=RunStatus.RUNNING,
                working_state={"step": "after prune"},
                created_at=NOW,
            )
            assert await uow.checkpoints.write(run_id, working, full=False) == kept + 1
            restored = await uow.checkpoints.latest(run_id)
        assert restored is not None
        assert (restored.version, restored.working_state) == (kept + 1, {"step": "after prune"})
        async with app.uow_factory() as uow:
            assert await uow.checkpoints.delete_nonterminal(run_id) == 2
            assert await uow.checkpoints.latest(run_id) is None
