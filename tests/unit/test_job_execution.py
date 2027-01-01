"""Saved jobs reuse private approved access and require no GitHub read or model plan."""

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.cockpit.runtime import Draft202012SchemaCheck
from agent_core.application.cockpit_feeds import CockpitFeeds
from agent_core.application.job_execution import JobExecution
from agent_core.domain.errors import BudgetExceededError
from agent_core.domain.jobs import JobAccess, JobBrokerError, JobProgram, JobResult
from tests.contract.support import RUN_ID, SESSION_ID, memory_uow_factory, principal, run
from tests.contract.test_job_store_contract import record


class Runner:
    def __init__(self) -> None:
        self.inputs: Any = None
        self.program: JobProgram | None = None

    async def run(self, program: JobProgram, inputs: Any, **kwargs: Any) -> JobResult:
        self.inputs = inputs
        self.program = program
        return JobResult({"count": len(inputs["items"])}, "", 0)


async def test_run_uses_stored_revision_and_grant_without_repository_or_model_access() -> None:
    clock, factory = await memory_uow_factory()
    owner = principal()
    saved = record(owner)
    async with factory() as uow:
        await uow.jobs.put(saved, expected_version=None)
    runner = Runner()

    async def forbidden(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("Code-only work invoked a remote service.")

    service = JobExecution(
        uow_factory=factory,
        clock=clock,
        runner=lambda timeout: runner,
        schema_check=Draft202012SchemaCheck(),
        http=forbidden,
        feeds=CockpitFeeds(
            uow_factory=factory, clock=clock, schema_check=Draft202012SchemaCheck(), history_max=10
        ),
    )
    for _ in range(2):
        result = await service.run(
            principal=owner,
            slug=saved.slug,
            revision_id=UUID(int=1),
            grant_id=UUID(int=2),
            run_id=UUID(int=300),
            lease_epoch=1,
            model=forbidden,
        )
        assert result.value == {"count": 2}
    assert runner.inputs == {"items": [1, 2]}
    assert (
        runner.program is not None
        and runner.program.source == saved.revisions[str(UUID(int=1))].source
    )
    service.enabled = False
    with pytest.raises(ValueError, match=r"job.disabled"):
        await service.run(
            principal=owner,
            slug=saved.slug,
            revision_id=UUID(int=1),
            grant_id=UUID(int=2),
            run_id=UUID(int=300),
            lease_epoch=1,
            model=forbidden,
        )


class BrokerCallingRunner:
    """Stands in for a sandboxed program that calls the broker twice."""

    def __init__(self, clock: Any) -> None:
        self.clock = clock

    async def run(
        self, program: JobProgram, inputs: Any, *, dispatch: Any, **kwargs: Any
    ) -> JobResult:
        url = "https://api.example.com/private-path"
        first = await dispatch("http.request", {"url": url}, "call-1")
        second = await dispatch("http.request", {"url": url}, "call-2")
        return JobResult({"outcomes": [first["status"], second["status"]]}, "", 2)


@pytest.mark.parametrize("expiry", [None, "after_first", "during_request_write"])
async def test_each_broker_call_records_its_outcome_and_duration_without_its_arguments(
    expiry: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    clock, factory = await memory_uow_factory()
    owner = principal()
    saved = record(owner)
    grant = saved.grants[str(UUID(int=2))]
    saved = saved.model_copy(
        update={
            "grants": {
                str(grant.id): grant.model_copy(
                    update={"access": JobAccess({"items": [1]}, {"api.example.com": None})}
                )
            }
        }
    )
    async with factory() as uow:
        await uow.jobs.put(saved, expected_version=None)
        current = run()
        if expiry:
            current.deadline_at = clock.now() + timedelta(seconds=3)
            current.limits.deadline_at = current.deadline_at
        await uow.runs.create(current)
        events_type = type(uow.events)
    if expiry == "during_request_write":
        append = events_type.append

        async def delayed_append(self: Any, event: Any, *args: Any, **kwargs: Any) -> Any:
            if event.event_type == "job.broker.requested":
                clock.advance(timedelta(seconds=3))
            return await append(self, event, *args, **kwargs)

        monkeypatch.setattr(events_type, "append", delayed_append)
    calls = 0

    async def http(**kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        clock.advance(timedelta(seconds=3))
        if calls == 2:
            raise JobBrokerError("job.response_limit")
        return {"status": 200, "json": {}}

    async def unused(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("No model call was expected.")

    service = JobExecution(
        uow_factory=factory,
        clock=clock,
        runner=lambda timeout: BrokerCallingRunner(clock),
        schema_check=Draft202012SchemaCheck(),
        http=http,
        feeds=CockpitFeeds(
            uow_factory=factory, clock=clock, schema_check=Draft202012SchemaCheck(), history_max=10
        ),
    )
    with pytest.raises(
        BudgetExceededError if expiry else ValueError,
        match="deadline" if expiry else r"job\.response_limit",
    ):
        await service.run(
            principal=owner,
            slug=saved.slug,
            revision_id=UUID(int=1),
            grant_id=UUID(int=2),
            run_id=RUN_ID,
            lease_epoch=1,
            model=unused,
        )
    if expiry:
        assert calls == (1 if expiry == "after_first" else 0)
        return
    async with factory() as uow:
        events = await uow.events.list_after(SESSION_ID, 0, owner, limit=50)
    completed = [event.payload for event in events if event.event_type == "job.broker.completed"]
    assert completed == [
        {
            "operation": "http.request",
            "call_id": "call-1",
            "trial": False,
            "outcome": "succeeded",
            "reason_code": None,
            "duration_ms": 3000,
        },
        {
            "operation": "http.request",
            "call_id": "call-2",
            "trial": False,
            "outcome": "failed",
            "reason_code": "job.response_limit",
            "duration_ms": 3000,
        },
    ]
    assert "private-path" not in str([event.payload for event in events])


async def test_a_lost_timing_event_does_not_lose_the_broker_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call already happened, so the program must still receive its result."""

    clock, factory = await memory_uow_factory()
    owner = principal()
    saved = record(owner)
    grant = saved.grants[str(UUID(int=2))]
    saved = saved.model_copy(
        update={
            "grants": {
                str(grant.id): grant.model_copy(
                    update={"access": JobAccess({"items": [1]}, {"api.example.com": None})}
                )
            }
        }
    )
    async with factory() as uow:
        await uow.jobs.put(saved, expected_version=None)
        await uow.runs.create(run())
        events = type(uow.events)
    append = events.append

    async def failing_append(self: Any, event: Any, *args: Any, **kwargs: Any) -> Any:
        if event.event_type == "job.broker.completed":
            raise ConnectionError("database went away")
        return await append(self, event, *args, **kwargs)

    monkeypatch.setattr(events, "append", failing_append)
    calls = 0

    async def http(**kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"status": 200, "json": {}}

    async def unused(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("No model call was expected.")

    service = JobExecution(
        uow_factory=factory,
        clock=clock,
        runner=lambda timeout: BrokerCallingRunner(clock),
        schema_check=Draft202012SchemaCheck(),
        http=http,
        feeds=CockpitFeeds(
            uow_factory=factory, clock=clock, schema_check=Draft202012SchemaCheck(), history_max=10
        ),
    )
    result = await service.run(
        principal=owner,
        slug=saved.slug,
        revision_id=UUID(int=1),
        grant_id=UUID(int=2),
        run_id=RUN_ID,
        lease_epoch=1,
        model=unused,
    )
    assert result.value == {"outcomes": ["succeeded", "succeeded"]}
    assert calls == 2


class StalledRunner:
    """Stands in for a sandboxed program that outlasts its limit."""

    async def run(self, program: JobProgram, inputs: Any, **kwargs: Any) -> JobResult:
        raise TimeoutError


FEED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["tasks"],
    "properties": {"tasks": {"type": "array"}},
}


async def _feed_job(
    feed_ids: frozenset[str], runner: Any
) -> tuple[JobExecution, CockpitFeeds, Any, Any]:
    clock, factory = await memory_uow_factory()
    owner = principal().model_copy(update={"scopes": {"cockpit.read", "cockpit.write"}})
    saved = record(owner)
    revision = saved.revisions[str(UUID(int=1))]
    grant = saved.grants[str(UUID(int=2))]
    saved = saved.model_copy(
        update={
            "revisions": {
                str(revision.id): revision.model_copy(
                    update={"manifest": revision.manifest.model_copy(update={"feeds": feed_ids})}
                )
            },
            "grants": {
                str(grant.id): grant.model_copy(
                    update={"access": JobAccess({"items": [1]}, {}, feeds=feed_ids)}
                )
            },
        }
    )
    async with factory() as uow:
        await uow.jobs.put(saved, expected_version=None)
        await uow.runs.create(run())
    feeds = CockpitFeeds(
        uow_factory=factory, clock=clock, schema_check=Draft202012SchemaCheck(), history_max=10
    )

    async def unused(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("No remote call was expected.")

    service = JobExecution(
        uow_factory=factory,
        clock=clock,
        runner=lambda timeout: runner,
        schema_check=Draft202012SchemaCheck(),
        http=unused,
        feeds=feeds,
    )
    return service, feeds, owner, clock


@pytest.mark.parametrize("failure", [TimeoutError, BudgetExceededError])
async def test_a_failed_run_marks_its_feeds_failed_and_keeps_their_last_values(
    failure: type[Exception],
) -> None:
    """ADR-0320: the tile, not a push, reports a refresh that did not finish."""

    class DeadlineRunner:
        async def run(self, *args: Any, **kwargs: Any) -> JobResult:
            raise BudgetExceededError("deadline_exceeded", "The run deadline elapsed.")

    service, feeds, owner, clock = await _feed_job(
        frozenset({"agent.garden", "agent.never-published"}),
        StalledRunner() if failure is TimeoutError else DeadlineRunner(),
    )
    _, good = await feeds.publish(
        owner,
        "agent.garden",
        data={"tasks": ["water"]},
        expected_interval_seconds=21600,
        schema=FEED_SCHEMA,
    )
    clock.advance(timedelta(hours=1))

    async def unused(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("No model call was expected.")

    with pytest.raises(failure):
        await service.run(
            principal=owner,
            slug="count-items",
            revision_id=UUID(int=1),
            grant_id=UUID(int=2),
            run_id=RUN_ID,
            lease_epoch=1,
            model=unused,
        )
    reading = await feeds.read(owner, "agent.garden", history=0)
    assert reading.current is not None
    assert reading.current.sequence == good.sequence + 1
    assert reading.current.error == "The last refresh did not finish."
    assert reading.current.data == {"tasks": ["water"]}
    assert reading.current.observed_at == good.observed_at
    assert reading.current.expected_interval_seconds == 21600
    # A feed the job has never published stays pending: there is nothing to mark.
    assert [feed.id for feed in await feeds.list_feeds(owner)] == ["agent.garden"]


async def test_a_run_that_completes_leaves_its_feeds_alone() -> None:
    service, feeds, owner, _ = await _feed_job(frozenset({"agent.garden"}), Runner())
    _, good = await feeds.publish(
        owner,
        "agent.garden",
        data={"tasks": []},
        expected_interval_seconds=21600,
        schema=FEED_SCHEMA,
    )

    async def unused(**kwargs: Any) -> dict[str, Any]:
        pytest.fail("No model call was expected.")

    await service.run(
        principal=owner,
        slug="count-items",
        revision_id=UUID(int=1),
        grant_id=UUID(int=2),
        run_id=RUN_ID,
        lease_epoch=1,
        model=unused,
    )
    reading = await feeds.read(owner, "agent.garden", history=0)
    assert reading.current == good


@pytest.mark.parametrize("grant", [False, True])
async def test_trial_previews_only_declared_or_granted_feeds_without_publication(
    grant: bool,
) -> None:
    from agent_core.domain.jobs import JobManifest

    class Preview:
        async def run(self, *args: Any, dispatch: Any, **kwargs: Any) -> JobResult:
            results = []
            for feed_id in ["agent.garden", "agent.second", "agent.other"]:
                results.append(
                    await dispatch(
                        "feed.publish",
                        {
                            "feed_id": feed_id,
                            "data": {"tasks": []},
                            "schema": FEED_SCHEMA,
                            "expected_interval_seconds": 86400,
                        },
                        feed_id,
                    )
                )
            return JobResult(results, "", 3)

    service, feeds, owner, _ = await _feed_job(frozenset({"agent.garden"}), Preview())
    result = await service.trial(
        principal=owner,
        source="def main(inputs, job): pass",
        manifest=JobManifest(
            title="Daily",
            calls=frozenset({"feed.publish"}),
            feeds=frozenset({"agent.garden", "agent.second"}),
        ),
        inputs={},
        run_id=RUN_ID,
        lease_epoch=1,
        model=service.http,
        slug=record(owner).slug,
        grant_id=UUID(int=2) if grant else None,
    )
    first, second, other = result.value
    assert first["status"] == "succeeded" and first["result"]["preview"]
    assert first["result"]["data"] == {"tasks": []}
    if grant:
        assert second["reason_code"] == "job.feed_refused"
    else:
        assert second["result"]["preview"]
    assert other["reason_code"] == "job.feed_refused"
    assert await feeds.list_feeds(owner) == []
