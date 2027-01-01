"""The scripted browser tasks' own verdict inside the gate report.

``test_browser_report`` covers a task that never ran. These cases cover a task
that ran and did the wrong thing, which must fail the report just as surely.
"""

from __future__ import annotations

import pytest

from tests import browser_tasks
from tests.browser_tasks import SCENARIOS, TaskOutcome, task_report

SEQUENCE = SCENARIOS[0]


def _all_completed_except(changed: TaskOutcome) -> dict[str, TaskOutcome]:
    outcomes = {
        scenario.id: TaskOutcome(True, 2, scenario.expected_effects, 0.1) for scenario in SCENARIOS
    }
    outcomes[SEQUENCE.id] = changed
    return outcomes


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (TaskOutcome(True, 4, SEQUENCE.expected_effects, 0.2), "completed"),
        (TaskOutcome(True, 4, SEQUENCE.expected_effects - 1, 0.2), "failed"),
        (TaskOutcome(True, 4, SEQUENCE.expected_effects + 1, 0.2), "failed"),
        (TaskOutcome(False, 4, SEQUENCE.expected_effects, 0.2), "failed"),
    ],
    ids=["exact_effects", "an_effect_missing", "an_effect_repeated", "did_not_finish"],
)
def test_a_task_is_completed_only_with_exactly_its_expected_effects(
    monkeypatch: pytest.MonkeyPatch, outcome: TaskOutcome, expected: str
) -> None:
    monkeypatch.setattr(browser_tasks, "OUTCOMES", _all_completed_except(outcome))

    report = task_report()

    assert report["cases"][0] == {
        "id": SEQUENCE.id,
        "outcome": expected,
        "expected_effects": SEQUENCE.expected_effects,
        "observed_effects": outcome.observed_effects,
        "operations": 4,
        "duration_seconds": 0.2,
        "inline_budget_bytes": SEQUENCE.budget,
    }
    assert report["verified"] is (expected == "completed")
    assert [case["outcome"] for case in report["cases"][1:]] == ["completed"] * (len(SCENARIOS) - 1)


def test_the_report_lists_every_scenario_in_manifest_order_without_their_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The evidence is content-free: a target label never leaves the manifest."""
    monkeypatch.setattr(browser_tasks, "OUTCOMES", {})

    report = task_report()

    assert [case["id"] for case in report["cases"]] == [scenario.id for scenario in SCENARIOS]
    assert {case["outcome"] for case in report["cases"]} == {"not_run"}
    assert all(scenario.target not in repr(report) for scenario in SCENARIOS)
