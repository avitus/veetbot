"""Operational checks distinguish missing evidence from failure and recovery."""

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_core.observability.reliability import (
    ReliabilityReport,
    ReliabilityThresholds,
    degraded_signals,
)


def test_only_observed_outcomes_contribute_to_error_rate() -> None:
    """Verify that only observed outcomes contribute to error rate."""
    now = datetime(2026, 10, 14, tzinfo=UTC)
    report = ReliabilityReport(since=now - timedelta(hours=1), until=now, cancelled=100, waiting=20)
    assert degraded_signals(report, ReliabilityThresholds()) == frozenset()
    assert report.completion_rate is None
    report = report.model_copy(update={"completed": 8, "failed": 2})
    assert degraded_signals(report, ReliabilityThresholds()) == {"run_failure_rate"}


def test_queue_and_internal_error_alarms_do_not_require_high_traffic() -> None:
    """Verify that queue and internal error alarms do not require high traffic."""
    now = datetime(2026, 10, 14, tzinfo=UTC)
    report = ReliabilityReport(
        since=now - timedelta(hours=1),
        until=now,
        internal_errors=3,
        oldest_ready_queue_seconds=121,
        stale_leases=1,
    )
    assert degraded_signals(report, ReliabilityThresholds()) == {
        "internal_errors",
        "queue_lag",
        "stale_leases",
    }


@pytest.mark.parametrize(
    ("fields", "signals"),
    [
        # Nine outcomes are below the ten needed before a rate means anything.
        ({"failed": 9}, set()),
        ({"failed": 10}, {"run_failure_rate"}),
        ({"completed": 9, "failed": 1}, set()),
        ({"completed": 81, "failed": 19}, set()),
        ({"completed": 80, "failed": 20}, {"run_failure_rate"}),
        ({"internal_errors": 2}, set()),
        ({"oldest_ready_queue_seconds": 119.9}, set()),
        ({"oldest_ready_queue_seconds": 120}, {"queue_lag"}),
        # Recovered tool and model failures are reported but are not an alarm by themselves.
        ({"completed": 50, "nonfatal_tool_failures": 40, "nonfatal_model_failures": 40}, set()),
        ({"service_errors": {"api": 1}}, {"service_error"}),
    ],
)
def test_each_alarm_fires_at_its_threshold_and_not_below(
    fields: dict[str, object], signals: set[str]
) -> None:
    now = datetime(2026, 10, 14, tzinfo=UTC)
    report = ReliabilityReport(since=now - timedelta(hours=1), until=now).model_copy(update=fields)
    assert degraded_signals(report, ReliabilityThresholds()) == signals


def test_an_operator_threshold_replaces_the_default() -> None:
    now = datetime(2026, 10, 14, tzinfo=UTC)
    report = ReliabilityReport(
        since=now - timedelta(hours=1), until=now, completed=3, failed=1, internal_errors=1
    )
    assert degraded_signals(report, ReliabilityThresholds()) == frozenset()
    strict = ReliabilityThresholds(minimum_outcomes=4, failure_rate=0.25, internal_errors=1)
    assert degraded_signals(report, strict) == {"run_failure_rate", "internal_errors"}


def test_monitor_script_is_inert_without_explicit_enablement(tmp_path: Path) -> None:
    """Verify that monitor script is inert without explicit enablement."""
    script = Path(__file__).resolve().parents[2] / "deploy/ops/reliability-check.sh"
    result = subprocess.run(
        ["sh", str(script)],
        cwd=tmp_path,
        env={**os.environ, "AGENT_RELIABILITY_MONITOR_ENABLED": "0"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0 and not result.stdout and not result.stderr
