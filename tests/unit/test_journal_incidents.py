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
