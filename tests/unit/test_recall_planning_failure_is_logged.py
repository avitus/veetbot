"""A recall plan that fails costs the step its optional searches, never the run, and says so.

`docs/plan/runtime-loop.md` ("Reliability recovery"): an unexpected exception in
recall preparation emits `recall_preparation_failed` with the run, the step and
a content-free fingerprint, and timeouts keep their separate warning. Planning
is the first half of preparation; a planner that fails on every step would
otherwise remove recall from every answer without a trace.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.bootstrap import build
from agent_core.domain.memory import RecallQuery
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import Run, RunCheckpoint, RunStatus
from tests.contract.support import NOW
from tests.integration.m2_support import memory_settings

PRIVATE_TEXT = "owner asked about the Lisbon itinerary"


class _FailingPlanner:
    def __init__(self, error: Exception) -> None:
        self._error = error
        self.planned = 0
        self.prepared = 0

    async def plan(self, run: Run, checkpoint: RunCheckpoint) -> list[RecallQuery]:
        self.planned += 1
        raise self._error

    async def prepare(self, run: Run, queries: Sequence[RecallQuery]) -> None:
        self.prepared += 1


async def test_failed_recall_plan_is_logged_without_its_text_and_the_run_completes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    planner = _FailingPlanner(ValueError(PRIVATE_TEXT))
    caplog.set_level(logging.WARNING, logger="agent_core.runtime.loop")
    async with build(
        settings=memory_settings(),
        script=FakeModelScript(turns=[ScriptedTurn(text="Done")]),
        clock=FixedClock(NOW),
    ) as app:
        app.executor._prepare_recall = planner
        run_id = await app.runs.submit("Plan my trip")
        run = await app.runs.wait_terminal(run_id)

    assert run.status is RunStatus.COMPLETED, run.failure
    assert planner.planned >= 1
    assert planner.prepared == 0
    records = [entry for entry in caplog.records if entry.message == "recall_preparation_failed"]
    assert len(records) == planner.planned
    record = records[0]
    assert record.levelno == logging.ERROR
    assert record.__dict__["error_class"] == "ValueError"
    assert record.__dict__["error_phase"] == "recall_planning"
    assert record.__dict__["run_id"] == str(run_id)
    assert isinstance(record.__dict__["step_number"], int)
    assert len(record.__dict__["error_fingerprint"]) == 64
    assert PRIVATE_TEXT not in caplog.text


async def test_timed_out_recall_plan_is_logged_as_a_timeout_and_the_run_completes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    planner = _FailingPlanner(TimeoutError())
    caplog.set_level(logging.WARNING, logger="agent_core.runtime.loop")
    async with build(
        settings=memory_settings(),
        script=FakeModelScript(turns=[ScriptedTurn(text="Done")]),
        clock=FixedClock(NOW),
    ) as app:
        app.executor._prepare_recall = planner
        run_id = await app.runs.submit("Plan my trip")
        run = await app.runs.wait_terminal(run_id)

    assert run.status is RunStatus.COMPLETED, run.failure
    records = [entry for entry in caplog.records if entry.message == "recall_preparation_timed_out"]
    assert len(records) == planner.planned >= 1
    assert records[0].levelno == logging.WARNING
    assert records[0].__dict__["run_id"] == str(run_id)
    assert records[0].__dict__["recall_phase"] == "planning"
    assert not [entry for entry in caplog.records if entry.message == "recall_preparation_failed"]
