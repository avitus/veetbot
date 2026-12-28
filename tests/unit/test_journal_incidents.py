"""Incident evidence is bounded to code identity and observed run outcomes."""

import json
from pathlib import Path
from uuid import UUID

import pytest

from agent_core.domain.runs import RunStatus
from agent_core.observability.journal import investigate, journal_failure


def test_investigation_carries_safe_cause_chain_and_distinguishes_user_impact() -> None:
    run_id = UUID(int=42)
    row = {
        "release_id": "20261201-063647-140c296",
        "tenant_id": "local",
        "run_id": str(run_id),
        "error_class": "MCPTransportError",
        "mcp_transport": "http",
        "mcp_http_read_error_on_unwind": True,
        "error_fingerprint": "a" * 64,
        "event": "mcp_connection_close_failed",
        "level": "error",
        "error_causes": ["MCPTransportError", "CancelledError", "private value"],
        "error_frames": [{"file": "/home/private.py", "line": 123}],
        "message": "private value",
    }
    record = journal_failure(json.dumps(row).encode(), "local")
    assert record is not None and record.location is None
    assert journal_failure(json.dumps(row).encode(), "other") is None
    assert not investigate([record, record], {})
    assert not investigate([record], {run_id: RunStatus.FAILED})
    (result,) = investigate([record, record], {run_id: RunStatus.COMPLETED})
    assert result.causes == ("MCPTransportError", "CancelledError")
    assert result.http_read_error_observations == 2
    assert result.mcp_transports == ("http",)
    for value in (None, "private endpoint"):
        sample = journal_failure(json.dumps({**row, "mcp_transport": value}).encode(), "local")
        assert sample is not None
        (unknown,) = investigate([sample, sample], {run_id: RunStatus.COMPLETED})
        assert unknown.mcp_transports == ()
    stdio = journal_failure(json.dumps({**row, "mcp_transport": "stdio"}).encode(), "local")
    assert stdio is not None
    (mixed,) = investigate([stdio, record], {run_id: RunStatus.COMPLETED})
    assert mixed.mcp_transports == ("http", "stdio")
    assert "completed" in result.impact
    assert "private value" not in result.model_dump_json()
    (failed,) = investigate([record, record], {run_id: RunStatus.FAILED})
    assert "failed" in failed.impact and "caus" in failed.impact


async def test_no_matching_journal_entries_is_a_successful_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.observability.journal import read_journal

    binary = tmp_path / "journalctl"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert await read_journal("local", 24) == ([], False)


@pytest.mark.parametrize("burst", ["count", "bytes", "failure", "bytes_status", "bytes_stderr"])
async def test_service_burst_cannot_displace_fingerprinted_incidents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, burst: str
) -> None:
    import os
    import sys

    from agent_core.observability import journal

    run_id = UUID(int=42)
    common = {"release_id": "20261201-063647-140c296", "tenant_id": "local", "level": "error"}
    incident = {**common, "run_id": str(run_id), "error_fingerprint": "b" * 64}
    diagnostic = {**common, "run_id": str(run_id)}
    service = {
        **common,
        "event": "service error",
        "message": "x" * (1000 if burst.startswith("bytes") else 4),
    }
    rows = [
        service,
        {**service, "error_fingerprint": "c" * 64},
        service,
        diagnostic,
        incident,
        incident,
    ]
    binary = tmp_path / "journalctl"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, re, sys\n"
        "pattern = sys.argv[sys.argv.index('--grep') + 1]\n"
        "limit = int(sys.argv[sys.argv.index('--lines') + 1])\n"
        f"lines = [json.dumps(row) for row in {rows!r}]\n"
        "selected = [line for line in lines if re.search(pattern, line)][:limit]\n"
        f"if {burst!r} == 'failure' and 'service error' in selected[0]: sys.exit(2)\n"
        "for line in selected: print(line)\n"
        "if 'service error' in selected[0]:\n"
        f"    if {burst!r} == 'bytes_status': sys.exit(2)\n"
        f"    if {burst!r} == 'bytes_stderr': print('unavailable', file=sys.stderr)\n"
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(journal, "MAX_RECORDS", 4)
    if burst.startswith("bytes"):
        monkeypatch.setattr(journal, "_MAX_BYTES", 900)
    if burst in {"failure", "bytes_status", "bytes_stderr"}:
        with pytest.raises(journal.JournalUnavailableError) as error:
            await journal.read_journal("local", 24)
        records = error.value.protected
    else:
        records, truncated = await journal.read_journal("local", 24)
        assert truncated and len(records) <= 4
        if burst == "count":
            assert journal.service_counts(records) == {"unscoped_error": 2}
    (finding,) = investigate(records, {run_id: RunStatus.FAILED})
    assert finding.occurrences == 2 and finding.fingerprint == "b" * 64


def test_first_observation_can_request_repair_without_a_recurring_alarm() -> None:
    from agent_core.observability.journal import JournalFailure

    run_id = UUID(int=12)
    record = JournalFailure(
        run_id,
        "20261203-000000-abcdef1",
        "a" * 64,
        "service_error",
        "ZeroDivisionError",
        None,
        "agent_core/context/estimator.py:21",
        (),
    )
    assert investigate([record], {run_id: RunStatus.FAILED}) == []
    (incident,) = investigate([record], {run_id: RunStatus.FAILED}, minimum_occurrences=1)
    assert incident.occurrences == 1 and incident.fingerprint == record.fingerprint
    assert not investigate([record], {}, minimum_occurrences=1)


@pytest.mark.parametrize(
    ("kind", "logger", "name", "frames", "expected"),
    [
        (
            "CancelledError",
            "sqlalchemy.pool.impl.AsyncAdaptedQueuePool",
            "Exception terminating connection <AdaptedConnection "
            "<asyncpg.connection.Connection object at 0x123>>",
            [],
            "asyncpg_termination_cancelled",
        ),
        (
            "MCPUnavailableError",
            "agent_core.tools.executor",
            "tool_execution_failed",
            [
                {"file": "agent_core/mcp/runtime.py", "function": "call_tool", "line": 934},
                {"file": "agent_core/mcp/runtime.py", "function": "_connection", "line": 921},
            ],
            "mcp_session_unavailable",
        ),
    ],
)
def test_replay_identifies_only_the_reviewed_failure_path(
    kind: str, logger: str, name: str, frames: list[dict[str, object]], expected: str
) -> None:
    row = {
        "tenant_id": "local",
        "release_id": "20261210-160616-2d8462a",
        "run_id": str(UUID(int=42)),
        "event": name,
        "logger": logger,
        "error_class": kind,
        "error_fingerprint": "b" * 64,
        "error_frames": frames,
        "level": "error",
    }
    record = journal_failure(json.dumps(row).encode(), "local")
    assert record and record.event == expected
    assert "0x123" not in repr(record)
    for change in ({"logger": "other"}, {"event": "other"}, {"error_class": "OtherError"}):
        other = journal_failure(json.dumps({**row, **change}).encode(), "local")
        assert other and other.event == "service_error"


@pytest.mark.parametrize(
    ("logger", "event", "category"),
    [
        (
            "sqlalchemy.pool.impl.AsyncAdaptedQueuePool",
            "The garbage collector is trying to clean up non-checked-in connection PRIVATE",
            "pool_checkout_leak",
        ),
        ("uvicorn.error", "Cancel 1 running task(s), timeout exceeded", "shutdown_cancellation"),
        ("agent_core.runtime.worker", "Cockpit branch import sweep failed", "widget_import_failed"),
        ("agent_core.runtime.worker", "durable_worker_iteration_failed", "worker_iteration_failed"),
    ],
)
def test_unscoped_service_diagnostics_are_separate_and_content_free(
    logger: str, event: str, category: str
) -> None:
    row = {
        "logger": logger,
        "event": event,
        "level": "error",
        "release_id": "20261224-060618-0eb59ed",
    }
    item = journal_failure(json.dumps(row).encode(), "local")
    assert item and item.run_id is None and item.event == category
    assert "PRIVATE" not in repr(item)
    assert not investigate([item, item], {}, minimum_occurrences=1)
    for change in ({"tenant_id": "foreign"}, {"run_id": "invalid"}, {"level": "warning"}):
        assert journal_failure(json.dumps({**row, **change}).encode(), "local") is None


@pytest.mark.parametrize(
    ("path", "function", "kind", "causes", "expected"),
    [
        ("adapters/execution/service", "_raise_remote", "ExecutionRejected", [], "rejected"),
        ("adapters/cockpit/builder", "_verdict", "WidgetBuildFailedError", [], "builder"),
        (
            "adapters/persistence/projections",
            "apply",
            "DBAPIError",
            ["DBAPIError", "Error", "DeadlockDetectedError"],
            "deadlock",
        ),
        ("adapters/persistence/repositories", "write", "ConflictError", [], "checkpoint"),
    ],
)
def test_first_observation_diagnoses_adapter_failures(
    path: str, function: str, kind: str, causes: list[str], expected: str
) -> None:
    run = UUID(int=43)
    row = {
        "tenant_id": "local",
        "run_id": str(run),
        "error_class": kind,
        "error_causes": causes,
        "release_id": "20261224-060618-0eb59ed",
        "level": "error",
        "error_fingerprint": "a" * 64,
        "event": "tool_execution_failed",
        "error_frames": [{"file": f"agent_core/{path}.py", "function": function, "line": 120}],
    }
    item = journal_failure(json.dumps(row).encode(), "local")
    assert item
    (result,) = investigate([item], {run: RunStatus.COMPLETED}, minimum_occurrences=1)
    assert expected in result.finding.lower()


async def test_truncation_does_not_hide_failed_journal_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.observability import journal

    binary = tmp_path / "journalctl"
    binary.write_text("#!/bin/sh\nprintf 'one\\ntwo\\n'\nexit 2\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(journal, "MAX_RECORDS", 1)
    with pytest.raises(journal.JournalUnavailableError):
        await journal.read_journal("local", 24)
