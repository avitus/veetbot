"""Cockpit publication on PostgreSQL against the in-memory GitHub remote (Milestone 35).

The gate cases run in memory; this one walks the same path through the
PostgreSQL stores and event log: commit after a lost response, a human edit
that wins and is imported, the importer's cursor, delete and restore.
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import literal, select
from sqlalchemy.dialects.postgresql import JSONB

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.database import create_engine
from agent_core.bootstrap import Composition, build
from agent_core.domain.cockpit import RevisionSource, RevisionState, WidgetState
from agent_core.domain.cockpit_installation import WidgetInstallation
from agent_core.domain.errors import ConflictError
from tests.contract.support import NOW
from tests.gates.cockpit_publication_support import package, publication_stack
from tests.integration.m2_support import PRINCIPAL, database_settings

BRANCH_REF = "/repos/avitus/veetbot/git/refs/heads/cockpit/widgets"


async def test_preparation_access_receipt_survives_jsonb_number_round_trip() -> None:
    from tests.unit.test_cockpit_installation import proposal

    arguments = proposal()
    inputs = {"items": [1e20, {"decimal": 1.2345678901234567e23}, 1.25, True, "1e20"]}
    arguments["job"]["access"]["inputs"] = inputs
    plan = WidgetInstallation.model_validate(arguments)
    receipt = plan.access_receipt()
    engine = create_engine(database_settings().database_url)
    try:
        async with engine.connect() as connection:
            stored = await connection.scalar(select(literal(arguments, type_=JSONB)))
    finally:
        await engine.dispose()
    recovered = WidgetInstallation.model_validate(stored)
    assert recovered.access_receipt() == receipt
    assert plan.job and isinstance(plan.job.access.inputs["items"][0], float)


async def test_a_delete_and_a_write_wait_for_the_widget_lock_before_checking_the_head(
    tmp_path: Path,
) -> None:
    """The worker's activation holds the row, so a revision check cannot act on a stale head."""
    settings = replace(database_settings(), artifact_root=tmp_path / "artifacts")
    async with (
        build(settings=settings, storage="postgres") as composition,
        publication_stack(
            uow_factory=composition.uow_factory, clock=FixedClock(NOW), principal=PRINCIPAL
        ) as stack,
    ):
        first = await stack.publication.write(
            PRINCIPAL, "locked", package(), expected_revision=None
        )
        assert await stack.outbox.run_once() == 1
        async with stack.uow_factory() as uow:
            await uow.cockpit_widgets.activate(PRINCIPAL, "locked", first.id, updated_at=NOW)
            await uow.cockpit_widgets.add_revision(
                first.model_copy(update={"id": uuid4(), "state": RevisionState.PENDING_COMMIT})
            )
            write = asyncio.create_task(
                stack.publication.write(
                    PRINCIPAL, "locked", package("v2"), expected_revision=first.id
                )
            )
            delete = asyncio.create_task(
                stack.publication.delete(PRINCIPAL, "locked", expected_head=first.id)
            )
            done, _pending = await asyncio.wait({write, delete}, timeout=1)
            assert not done
        results = await asyncio.gather(write, delete, return_exceptions=True)
        assert all(
            isinstance(result, ConflictError) and result.reason == "revision_changed"
            for result in results
        ), results


async def test_a_queued_removal_refuses_a_write_and_entries_keep_their_order_on_postgres(
    tmp_path: Path,
) -> None:
    settings = replace(database_settings(), artifact_root=tmp_path / "artifacts")
    async with (
        build(settings=settings, storage="postgres") as composition,
        publication_stack(
            uow_factory=composition.uow_factory, clock=FixedClock(NOW), principal=PRINCIPAL
        ) as stack,
    ):
        first = await stack.publication.write(
            PRINCIPAL, "ordered", package("v1"), expected_revision=None
        )
        assert await stack.outbox.run_once() == 1

        second = await stack.publication.write(
            PRINCIPAL, "ordered", package("v2"), expected_revision=first.id
        )
        stack.remote.fail_next("PATCH", BRANCH_REF, "unavailable")
        assert await stack.outbox.run_once() == 0
        stack.clock.advance(timedelta(seconds=1))
        third = await stack.publication.write(
            PRINCIPAL, "ordered", package("v3"), expected_revision=second.id
        )
        assert await stack.outbox.run_once() == 0
        stack.later()
        assert await stack.outbox.run_once() == 2
        async with stack.uow_factory() as uow:
            widget = await uow.cockpit_widgets.get_widget(PRINCIPAL, "ordered")
        assert widget.live_revision_id == third.id

        await stack.publication.delete(PRINCIPAL, "ordered", expected_head=third.id)
        stack.remote.fail_next("PATCH", BRANCH_REF, "unavailable")
        assert await stack.outbox.run_once() == 0
        with pytest.raises(ConflictError) as refused:
            await stack.publication.write(
                PRINCIPAL, "ordered", package("v4"), expected_revision=third.id
            )
        assert refused.value.reason == "removal_queued"
        stack.later()
        assert await stack.outbox.run_once() == 1
        async with stack.uow_factory() as uow:
            widget = await uow.cockpit_widgets.get_widget(PRINCIPAL, "ordered")
        assert (widget.state, widget.live_revision_id) == (WidgetState.DELETED, third.id)


async def test_publication_commits_imports_and_round_trips_on_postgres(tmp_path: Path) -> None:
    settings = replace(database_settings(), artifact_root=tmp_path / "artifacts")
    async with (
        build(settings=settings, storage="postgres") as composition,
        publication_stack(
            uow_factory=composition.uow_factory, clock=FixedClock(NOW), principal=PRINCIPAL
        ) as stack,
    ):
        first = await stack.publication.write(
            PRINCIPAL, "weather", package(), expected_revision=None
        )
        stack.remote.fail_next("PATCH", BRANCH_REF, "lost")
        assert await stack.outbox.run_once() == 0
        stack.later()
        assert await stack.outbox.run_once() == 1
        assert stack.trailer_count(first.id) == 1
        assert await stack.importer.run_once() == 2
        assert await stack.importer.run_once() == 0

        human = stack.remote.commit_as_person(
            {"cockpit/widgets/weather/widget.tsx": "export default () => null; // person\n"},
            message="tune the tile\n",
        )
        mine = await stack.publication.write(
            PRINCIPAL, "weather", package("v2"), expected_revision=first.id
        )
        assert await stack.outbox.run_once() == 1
        assert await stack.importer.run_once() == 1
        async with stack.uow_factory() as uow:
            assert (await uow.cockpit_widgets.get_revision(PRINCIPAL, mine.id)).state is (
                RevisionState.CONFLICTED
            )
            widget = await uow.cockpit_widgets.get_widget(PRINCIPAL, "weather")
            assert widget.live_revision_id is not None
            imported = await uow.cockpit_widgets.get_revision(PRINCIPAL, widget.live_revision_id)
        assert (imported.source, imported.commit_sha) == (RevisionSource.OWNER_GIT, human)

        await stack.publication.delete(PRINCIPAL, "weather")
        assert await stack.outbox.run_once() == 1
        restored = await stack.publication.restore(PRINCIPAL, "weather")
        assert await stack.outbox.run_once() == 1
        async with stack.uow_factory() as uow:
            widget = await uow.cockpit_widgets.get_widget(PRINCIPAL, "weather")
            events = await uow.cockpit_events.after(PRINCIPAL, sequence=0, limit=50)
        assert (widget.state, widget.live_revision_id) == (WidgetState.ACTIVE, restored.id)
        assert [event.kind.value for event in events] == [
            "widget.revised",
            "widget.revised",
            "widget.deleted",
            "widget.revised",
        ]


@pytest.mark.parametrize("interrupt", [None, "cockpit.install.placed", "cockpit.install.finished"])
async def test_approved_install_survives_worker_restart_and_places_the_live_widget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: str | None,
) -> None:
    """Only persisted work can bridge the interactive and maintenance compositions."""
    from agent_core.domain.approvals import ApprovalResolutionType
    from agent_core.domain.cockpit import DeviceClass, Layout
    from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn
    from tests.gates.cockpit_publication_support import ScriptedBuilder
    from tests.integration.journey_support import run_worker_once
    from tests.unit.test_cockpit_installation import add_install, proposal, reference, sized_widget
    from tests.unit.test_job_execution import Runner
    from tests.unit.test_job_publication import Screen

    settings = replace(
        database_settings(),
        artifact_root=tmp_path / "artifacts",
        jobs_enabled=True,
        cockpit_enabled=True,
        schedule_api_enabled=True,
        schedule_worker_enabled=True,
    )
    arguments = proposal()
    sized_widget(arguments)
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[ScriptedToolCall(name="cockpit.prepare", arguments=arguments)]
            ),
            ScriptedTurn(text="Prepared."),
        ]
    )

    def compose() -> AbstractAsyncContextManager[Composition]:
        return build(
            settings=settings,
            storage="postgres",
            script=script,
            enabled_tools=["cockpit.prepare", "cockpit.install"],
            job_runner_override=Runner(),
            cockpit_builder_override=ScriptedBuilder(),
            cockpit_local_branch=True,
            job_screen_override=Screen(),
        )

    async with compose() as chat:
        owner = chat.principal
        assert chat.cockpit_maintenance and chat.cockpit_maintenance.jobs
        chat.cockpit_maintenance.jobs.repository = None
        run_id = await chat.runs.submit("Prepare.")
        assert await run_worker_once(chat, "prepare")
        async with chat.uow_factory() as uow:
            [invocation] = await uow.invocations.list_for_run(run_id, owner)
            await uow.cockpit_widgets.put_layout(
                Layout(
                    tenant_id=owner.tenant_id,
                    principal_id=owner.principal_id,
                    device_class=DeviceClass.REGULAR,
                    revision=1,
                    placements=(),
                    updated_at=chat.clock.now(),
                ),
                expected_revision=None,
            )
        add_install(script, reference(invocation))
        run_id = await chat.runs.submit("Install.", session_id=invocation.session_id)
        assert await run_worker_once(chat, "install")
        [approval] = await chat.approvals.list_pending(run_id=run_id)
        await chat.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        assert await run_worker_once(chat, "approved")
        assert not (await chat.schedules.list(owner, 10, None)).items
    async with compose() as app:
        maintenance = app.cockpit_maintenance
        assert maintenance and app.cockpit_local_outbox
        if interrupt:
            from agent_core.adapters.persistence.repositories import PostgresProcessEventRepository
            from agent_core.domain.errors import DatabaseCapacityError
            from agent_core.domain.events import ProcessEvent

            append = PostgresProcessEventRepository.append

            async def interrupted(
                store: PostgresProcessEventRepository, event: ProcessEvent
            ) -> ProcessEvent:
                if event.event_type == interrupt and (
                    interrupt != "cockpit.install.finished"
                    or event.payload["outcome"] == "complete"
                ):
                    raise DatabaseCapacityError("Interrupted at installation boundary.")
                return await append(store, event)

            with monkeypatch.context() as patch:
                patch.setattr(PostgresProcessEventRepository, "append", interrupted)
                await maintenance.flush_publications(app.cockpit_local_outbox)
            committed = interrupt == "cockpit.install.finished"
            assert len((await app.schedules.list(owner, 10, None)).items) == int(committed)
            async with app.uow_factory() as uow:
                board = await uow.cockpit_widgets.get_layout(owner, DeviceClass.REGULAR)
                assert board and board.revision == 1 + int(committed)
                assert await uow.process_events.unfinished(owner, "cockpit.install.pending")
                if committed:
                    # A later owner change cannot turn the successful install into a rejection.
                    await uow.cockpit_widgets.mark_deleted(
                        owner, "weather", updated_at=app.clock.now()
                    )
            if committed:
                await maintenance.flush_publications(app.cockpit_local_outbox)
                async with app.uow_factory() as uow:
                    assert not await uow.process_events.unfinished(owner, "cockpit.install.pending")
                    outcomes = await uow.process_events.list("cockpit.install.finished")
                    assert any(event.payload["outcome"] == "complete" for event in outcomes)
                return
        await maintenance.flush_publications(app.cockpit_local_outbox)
        assert await maintenance.flush_publications(app.cockpit_local_outbox) == 0
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        async with app.uow_factory() as uow:
            layout = await uow.cockpit_widgets.get_layout(owner, DeviceClass.REGULAR)
            assert layout and layout.revision == 2
            assert [tile.slug for tile in layout.placements] == ["weather"]
            assert not await uow.process_events.unfinished(owner, "cockpit.install.pending")


async def test_cockpit_sweep_guard_excludes_other_workers_but_not_code_proposals() -> None:
    from agent_core.adapters.persistence.code_drafts import ProposalSweepGuard

    engine = create_engine(database_settings().database_url)
    try:
        proposals = ProposalSweepGuard(engine)
        packages = proposals.package_guard()
        competing = ProposalSweepGuard(engine).package_guard()
        async with packages.hold() as publishing:
            assert publishing
            async with competing.hold() as importing:
                assert not importing
            async with proposals.hold() as independent:
                assert independent
        async with competing.hold() as recovered:
            assert recovered
    finally:
        await engine.dispose()
