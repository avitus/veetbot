"""A saved job runs only published source under a stored grant that still fits it.

docs/plan/cockpit.md, "Saved job implementation" (ADR-0268): archive hides the
job from new runs, a run executes a locally stored committed revision under its
own immutable grant, and a trial under a grant reuses that grant's private
inputs. Every refusal here happens before the program starts, so nothing is
executed and no broker exists to call.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.cockpit.runtime import Draft202012SchemaCheck
from agent_core.application.cockpit_feeds import CockpitFeeds
from agent_core.application.job_execution import JobExecution
from agent_core.domain.agents import Principal
from agent_core.domain.jobs import (
    JobAccess,
    JobBrokerError,
    JobManifest,
    JobProgram,
    JobRecord,
    JobResult,
    JobRevision,
)
from tests.contract.support import NOW, RUN_ID, memory_uow_factory, principal
from tests.contract.test_job_store_contract import record

REVISION = UUID(int=1)
GRANT = UUID(int=2)
PENDING = UUID(int=3)
SOURCE = "def main(inputs, job): return len(inputs['items'])"
ITEMS_SCHEMA = {
    "type": "object",
    "required": ["items"],
    "properties": {"items": {"type": "array"}},
}


class Runner:
    def __init__(self) -> None:
        self.started: list[Any] = []

    async def run(self, program: JobProgram, inputs: Any, **kwargs: Any) -> JobResult:
        self.started.append(inputs)
        return JobResult({"count": len(inputs["items"])}, "", 0)


def _with_revision(saved: JobRecord, **manifest: Any) -> JobRecord:
    revision = saved.revisions[str(REVISION)]
    changed = revision.model_copy(update={"manifest": JobManifest(title="Count items", **manifest)})
    return saved.model_copy(update={"revisions": {str(REVISION): changed}})


def _with_access(saved: JobRecord, access: JobAccess) -> JobRecord:
    grant = saved.grants[str(GRANT)]
    return saved.model_copy(
        update={"grants": {str(GRANT): grant.model_copy(update={"access": access})}}
    )


def _with_pending_revision(saved: JobRecord) -> JobRecord:
    pending = JobRevision(
        id=PENDING,
        manifest=JobManifest(title="Count items"),
        source=SOURCE,
        state="pending_commit",
        created_at=NOW,
    )
    return saved.model_copy(update={"revisions": {**saved.revisions, str(PENDING): pending}})


async def _service(saved: JobRecord) -> tuple[JobExecution, Runner]:
    clock, factory = await memory_uow_factory()
    async with factory() as uow:
        await uow.jobs.put(saved, expected_version=None)
    runner = Runner()

    async def forbidden(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("A refused job reached a remote service.")

    check = Draft202012SchemaCheck()
    service = JobExecution(
        uow_factory=factory,
        clock=clock,
        runner=lambda timeout: runner,
        schema_check=check,
        http=forbidden,
        feeds=CockpitFeeds(uow_factory=factory, clock=clock, schema_check=check, history_max=10),
    )
    return service, runner


async def _run(
    service: JobExecution, owner: Principal, *, revision: UUID = REVISION, grant: UUID = GRANT
) -> JobResult:
    return await service.run(
        principal=owner,
        slug="count-items",
        revision_id=revision,
        grant_id=grant,
        run_id=RUN_ID,
        lease_epoch=1,
        model=service.http,
    )


async def test_an_archived_job_starts_no_new_run() -> None:
    owner = principal()
    service, runner = await _service(record(owner).model_copy(update={"archived": True}))

    with pytest.raises(JobBrokerError) as refused:
        await _run(service, owner)

    assert refused.value.reason == "job.archived"
    assert runner.started == []


@pytest.mark.parametrize(
    ("revision", "grant", "reason"),
    [
        (UUID(int=9), GRANT, "job.revision_unpublished"),
        # Source that never reached the branch is not runnable, even with a grant.
        (PENDING, GRANT, "job.revision_unpublished"),
        (REVISION, UUID(int=9), "job.grant_missing"),
    ],
)
async def test_a_run_needs_a_committed_revision_and_a_stored_grant(
    revision: UUID, grant: UUID, reason: str
) -> None:
    owner = principal()
    service, runner = await _service(_with_pending_revision(record(owner)))

    with pytest.raises(JobBrokerError) as refused:
        await _run(service, owner, revision=revision, grant=grant)

    assert refused.value.reason == reason
    assert not refused.value.retryable
    assert runner.started == []


@pytest.mark.parametrize(
    ("manifest", "access", "reason"),
    [
        # The grant's private inputs no longer satisfy the revision's declared schema.
        (
            {"input_schema": ITEMS_SCHEMA},
            JobAccess({"items": "not a list"}, {}),
            "job.inputs_invalid",
        ),
        ({"input_schema": ITEMS_SCHEMA}, JobAccess({}, {}), "job.inputs_invalid"),
        # A schema that is not a schema can validate nothing.
        (
            {"input_schema": {"type": "no-such-type"}},
            JobAccess({"items": [1]}, {}),
            "job.inputs_invalid",
        ),
        # The grant may publish a feed this revision no longer declares.
        (
            {},
            JobAccess({"items": [1]}, {}, feeds=frozenset({"agent.garden"})),
            "job.feed_undeclared",
        ),
        (
            {"calls": frozenset({"feed.publish"}), "feeds": frozenset({"agent.second"})},
            JobAccess({"items": [1]}, {}, feeds=frozenset({"agent.garden", "agent.second"})),
            "job.feed_undeclared",
        ),
    ],
)
async def test_a_grant_that_no_longer_fits_its_revision_is_refused_before_the_program_starts(
    manifest: dict[str, Any], access: JobAccess, reason: str
) -> None:
    owner = principal()
    saved = _with_access(_with_revision(record(owner), **manifest), access)
    service, runner = await _service(saved)

    with pytest.raises(JobBrokerError) as refused:
        await _run(service, owner)

    assert refused.value.reason == reason
    assert runner.started == []


async def test_inputs_that_satisfy_the_declared_schema_run() -> None:
    owner = principal()
    service, runner = await _service(_with_revision(record(owner), input_schema=ITEMS_SCHEMA))

    assert (await _run(service, owner)).value == {"count": 2}
    assert runner.started == [{"items": [1, 2]}]


async def _trial(
    service: JobExecution,
    owner: Principal,
    *,
    inputs: dict[str, Any],
    slug: str | None = "count-items",
    grant: UUID | None = GRANT,
) -> JobResult:
    return await service.trial(
        principal=owner,
        source=SOURCE,
        manifest=JobManifest(title="Count items"),
        inputs=inputs,
        run_id=RUN_ID,
        lease_epoch=1,
        model=service.http,
        slug=slug,
        grant_id=grant,
    )


@pytest.mark.parametrize(
    ("archived", "slug", "grant", "inputs", "reason"),
    [
        (False, None, GRANT, {}, "job.grant_missing"),
        (False, "count-items", UUID(int=9), {}, "job.grant_missing"),
        (True, "count-items", GRANT, {}, "job.grant_missing"),
        # A trial may not swap in inputs the owner never approved for this grant.
        (False, "count-items", GRANT, {"items": [1, 2, 3]}, "job.grant_inputs_changed"),
        (False, "count-items", GRANT, {"other": True}, "job.grant_inputs_changed"),
    ],
)
async def test_a_trial_under_a_grant_is_bound_to_that_grant(
    archived: bool, slug: str | None, grant: UUID, inputs: dict[str, Any], reason: str
) -> None:
    owner = principal()
    service, runner = await _service(record(owner).model_copy(update={"archived": archived}))

    with pytest.raises(JobBrokerError) as refused:
        await _trial(service, owner, inputs=inputs, slug=slug, grant=grant)

    assert refused.value.reason == reason
    assert runner.started == []


@pytest.mark.parametrize("inputs", [{}, {"items": [1, 2]}])
async def test_a_trial_under_a_grant_runs_on_the_grants_own_inputs(inputs: dict[str, Any]) -> None:
    owner = principal()
    service, runner = await _service(record(owner))

    assert (await _trial(service, owner, inputs=inputs)).value == {"count": 2}
    assert runner.started == [{"items": [1, 2]}]


async def test_a_trial_without_a_grant_previews_the_supplied_inputs_offline() -> None:
    owner = principal()
    service, runner = await _service(record(owner))

    result = await _trial(service, owner, inputs={"items": [7]}, slug=None, grant=None)

    assert result.value == {"count": 1}
    assert runner.started == [{"items": [7]}]
