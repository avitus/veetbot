"""A job program is untrusted: a malformed broker call reaches no service.

docs/plan/cockpit.md, "Saved job implementation" (ADR-0268): the broker checks
each call against the grant before invoking its service, a refusal is a
content-free reason, and a program cannot catch a terminal failure and still
report success. Model spend is accounted against the grant's allowance, so an
answer whose cost cannot be accounted ends the execution.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_core.domain.jobs import JobAccess, JobExecutionError
from tests.unit.test_job_broker import Services

ACCESS = JobAccess(
    {}, {"api.github.com": None}, feeds=frozenset({"agent.reviews"}), model_cost="0.04"
)
URL = "https://api.github.com/repos/example"
PUBLISH = {"feed_id": "agent.reviews", "data": {"count": 3}, "expected_interval_seconds": 300}


@pytest.mark.parametrize(
    ("call", "arguments"),
    [
        ("http.request", {"url": URL, "method": "DELETE"}),
        ("http.request", {"url": URL, "method": "get"}),
        ("http.request", {"url": URL, "headers": {"Authorization": "Bearer x"}}),
        ("model.complete", {"prompt": ""}),
        ("model.complete", {"prompt": "   "}),
        ("model.complete", {"prompt": 7}),
        ("model.complete", {"prompt": "x" * (48 * 1024 + 1)}),
        ("model.complete", {"prompt": "Hello", "max_output_tokens": 0}),
        ("model.complete", {"prompt": "Hello", "max_output_tokens": 8193}),
        ("model.complete", {"prompt": "Hello", "max_output_tokens": True}),
        ("model.complete", {"prompt": "Hello", "max_output_tokens": "10"}),
        ("model.complete", {"prompt": "Hello", "model": "largest"}),
        ("feed.publish", {"feed_id": "agent.reviews", "data": {}}),
        ("feed.publish", {**PUBLISH, "expected_interval_seconds": 0}),
        ("feed.publish", {**PUBLISH, "expected_interval_seconds": True}),
        ("feed.publish", {**PUBLISH, "expected_interval_seconds": 1.5}),
        ("feed.publish", {"feed_id": "agent.reviews", "expected_interval_seconds": 300}),
        ("feed.publish", {**PUBLISH, "preview": False}),
        ("log", {"message": 7}),
        ("log", {"message": "Finished", "level": "error"}),
        ("log", {}),
    ],
)
async def test_a_malformed_call_reaches_no_service_and_does_not_end_the_run(
    call: str, arguments: dict[str, Any]
) -> None:
    services = Services()
    broker = services.broker(ACCESS)

    reply = await broker.dispatch(call, arguments, "malformed")

    assert reply == {
        "status": "denied",
        "reason_code": "job.invalid_arguments",
        "retryable": False,
    }
    assert services.calls == []
    # The program may correct itself: a bad argument is not a spent limit.
    broker.check_result()
    assert (await broker.dispatch("log", {"message": "Retrying"}, "log"))["status"] == "succeeded"


@pytest.mark.parametrize(
    ("prompt", "maximum"),
    [("x" * (48 * 1024), 1), ("Hello", 8192)],
    ids=["largest-prompt", "largest-output"],
)
async def test_the_model_call_bounds_are_inclusive(prompt: str, maximum: int) -> None:
    services = Services()

    reply = await services.broker(ACCESS).dispatch(
        "model.complete", {"prompt": prompt, "max_output_tokens": maximum}, "model"
    )

    assert reply == {"status": "succeeded", "result": {"text": "Three reviews"}}
    assert services.calls[0][1]["max_output_tokens"] == maximum


@pytest.mark.parametrize("cost", ["-0.01", "NaN", "Infinity", "-Infinity"])
async def test_a_completion_whose_cost_cannot_be_accounted_ends_the_execution(cost: str) -> None:
    services = Services()
    broker = services.broker(ACCESS)

    async def unaccountable(**kwargs: Any) -> dict[str, Any]:
        services.calls.append(("model", kwargs))
        return {"text": "Three reviews", "cost": cost}

    broker.model = unaccountable
    first = await broker.dispatch("model.complete", {"prompt": "Summarize"}, "first")
    second = await broker.dispatch("model.complete", {"prompt": "Again"}, "second")

    assert first["reason_code"] == second["reason_code"] == "job.model_accounting_invalid"
    assert "result" not in first
    assert len(services.calls) == 1
    with pytest.raises(JobExecutionError, match=r"job\.model_accounting_invalid"):
        broker.check_result()


async def test_a_completion_that_overspends_the_allowance_is_not_delivered() -> None:
    """The allowance is a ceiling on spend, not a count of calls that started under it."""
    services = Services()
    broker = services.broker(ACCESS)

    async def expensive(**kwargs: Any) -> dict[str, Any]:
        services.calls.append(("model", kwargs))
        return {"text": "Three reviews", "cost": "0.05"}

    broker.model = expensive
    reply = await broker.dispatch("model.complete", {"prompt": "Summarize"}, "first")

    assert reply["reason_code"] == "job.model_budget_exceeded"
    assert "result" not in reply
    # Every later call is refused too, whatever it asks for.
    later = await broker.dispatch("http.request", {"url": URL}, "read")
    assert later["reason_code"] == "job.model_budget_exceeded"
    assert [name for name, _ in services.calls] == ["model"]
    with pytest.raises(JobExecutionError, match=r"job\.model_budget_exceeded"):
        broker.check_result()


async def test_spending_the_allowance_exactly_delivers_and_then_stops() -> None:
    services = Services()
    broker = services.broker(JobAccess({}, {}, model_cost="0.02"))

    delivered = await broker.dispatch("model.complete", {"prompt": "Summarize"}, "first")
    refused = await broker.dispatch("model.complete", {"prompt": "Again"}, "second")

    assert delivered == {"status": "succeeded", "result": {"text": "Three reviews"}}
    assert refused["reason_code"] == "job.model_budget_exceeded"
    assert len(services.calls) == 1
