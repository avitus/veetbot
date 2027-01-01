"""`job.run` starts a program only under access the owner has already approved.

docs/plan/cockpit.md, "Saved job implementation" (ADR-0268, ADR-0344): fixed
computation may reuse or add offline access, but remote hosts, a model
allowance, feed authority or limits beyond every saved grant need
the owner's approval, and external access is reusable only for the code
revision it was approved for. Without that approval nothing runs and no grant
is stored.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from agent_core.application.job_execution import JobExecution
from agent_core.domain.errors import AuthorizationError
from agent_core.domain.jobs import JobAccess, JobGrant, JobRecord, JobResult
from agent_core.domain.tools import ToolExecutionContext
from agent_core.tools.jobs import JobRunTool, JobToolset
from tests.contract.support import NOW, tool_context
from tests.contract.test_job_store_contract import record
from tests.unit.test_job_publication import setup

REVISION = str(UUID(int=1))
GRANT = str(UUID(int=2))
OFFLINE = {"inputs": {"items": [1, 2]}, "hosts": {}}


async def _tool(
    change: Any = None,
) -> tuple[JobRunTool, AsyncMock, ToolExecutionContext, Any]:
    factory, publication, _, _ = await setup()
    context = tool_context()
    context = replace(
        context, principal=context.principal.model_copy(update={"scopes": {"jobs.run"}})
    )
    saved = record(context.principal)
    if change is not None:
        saved = change(saved)
    async with factory() as uow:
        await uow.jobs.put(saved, expected_version=None)
    execution = AsyncMock(spec=JobExecution)
    execution.run.return_value = JobResult({"count": 2}, "", 0)
    return JobRunTool(JobToolset(publication, execution)), execution, context, factory


async def _stored(factory: Any, context: ToolExecutionContext) -> JobRecord:
    async with factory() as uow:
        saved: JobRecord = await uow.jobs.get(context.principal, "count-items")
    return saved


@pytest.mark.parametrize(
    "access",
    [
        {"inputs": {}, "hosts": {"api.example.com": None}},
        {"inputs": {}, "hosts": {}, "model_cost": "0.10"},
        {"inputs": {}, "hosts": {}, "feeds": ["agent.counter"]},
        # Offline, but longer than any grant the owner has saved for this job.
        {"inputs": {}, "hosts": {}, "timeout_seconds": 600},
    ],
    ids=["remote-host", "model-allowance", "feed-authority", "longer-limit"],
)
async def test_access_the_owner_has_not_approved_runs_nothing_and_stores_no_grant(
    access: dict[str, Any],
) -> None:
    tool, execution, context, factory = await _tool()

    result = await tool.execute(
        {"slug": "count-items", "revision_id": REVISION, "access": access}, context
    )

    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == "job.approval_required"
    execution.run.assert_not_called()
    assert set((await _stored(factory, context)).grants) == {GRANT}


async def test_external_access_saved_for_other_code_is_not_reused_without_approval() -> None:
    """A grant with a remote host is bound to the revision it was approved for."""

    def external(saved: JobRecord) -> JobRecord:
        grant = JobGrant(
            id=UUID(int=2), access=JobAccess({}, {"api.example.com": None}), created_at=NOW
        )
        return saved.model_copy(update={"grants": {GRANT: grant}})

    tool, execution, context, factory = await _tool(external)

    result = await tool.execute(
        {"slug": "count-items", "revision_id": REVISION, "grant_id": GRANT}, context
    )

    assert result.failure is not None
    assert result.failure.reason_code == "job.approval_required"
    execution.run.assert_not_called()
    assert set((await _stored(factory, context)).grants) == {GRANT}


@pytest.mark.parametrize(
    "arguments",
    [
        {"slug": "count-items", "revision_id": REVISION},
        {"slug": "count-items", "revision_id": REVISION, "grant_id": GRANT, "access": OFFLINE},
        {"slug": "count-items", "revision_id": REVISION, "grant_id": str(UUID(int=9))},
        {"slug": "count-items", "revision_id": str(UUID(int=9)), "grant_id": GRANT},
        {"slug": "another-job", "revision_id": REVISION, "grant_id": GRANT},
    ],
    ids=["no-access", "both", "unknown-grant", "unknown-revision", "unknown-job"],
)
async def test_a_request_that_names_no_runnable_revision_and_grant_is_refused(
    arguments: dict[str, Any],
) -> None:
    tool, execution, context, factory = await _tool()

    result = await tool.execute(arguments, context)

    assert result.failure is not None
    assert result.failure.reason_code == "job.invalid_request"
    execution.run.assert_not_called()
    assert set((await _stored(factory, context)).grants) == {GRANT}


async def test_proposing_access_a_saved_grant_already_holds_reuses_that_grant() -> None:
    tool, execution, context, factory = await _tool()

    result = await tool.execute(
        {"slug": "count-items", "revision_id": REVISION, "access": OFFLINE}, context
    )

    assert result.ok and result.structured is not None
    assert result.structured["grant_id"] == GRANT
    assert execution.run.await_args.kwargs["grant_id"] == UUID(int=2)
    assert set((await _stored(factory, context)).grants) == {GRANT}


async def test_a_caller_without_the_run_scope_reaches_nothing() -> None:
    tool, execution, context, _ = await _tool()
    unscoped = replace(context, principal=context.principal.model_copy(update={"scopes": set()}))

    with pytest.raises(AuthorizationError):
        await tool.execute(
            {"slug": "count-items", "revision_id": REVISION, "grant_id": GRANT}, unscoped
        )

    execution.run.assert_not_called()
