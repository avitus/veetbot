"""The timer detects recurring service failures and investigates their scoped run outcomes."""

import asyncio
import json
import os
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import Never

import pytest
from sqlalchemy import text

from agent_core.adapters.persistence.database import create_engine
from agent_core.bootstrap import build
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.tools.run_inspect import RunInspectTool
from tests.contract.support import tool_context
from tests.integration.m2_support import PRINCIPAL, database_settings
from tests.integration.test_chat_latency_report import _complete

pytestmark = pytest.mark.integration


async def test_enabled_monitor_investigates_and_deduplicates_without_an_owner_prompt(
    tmp_path: Path,
) -> None:
    settings = database_settings()
    async with build(
        settings=settings,
        storage="postgres",
        script=FakeModelScript(turns=[ScriptedTurn(text="Done")], on_exhausted="repeat_last"),
    ) as app:
        for _ in range(2):
            await _complete(app, "Private prompt")
    engine = create_engine(settings.database_url)
    try:
        async with engine.begin() as connection:
            runs = (
                await connection.execute(
                    text("select id, session_id from runs order by created_at")
                )
            ).all()
            await connection.execute(
                text("update sessions set principal_id='foreign' where id=:id"),
                {"id": runs[1].session_id},
            )
        record = {
            "release_id": "20261201-063647-140c296",
            "event": "mcp_connection_close_failed",
            "level": "error",
            "error_class": "MCPTransportError",
            "error_fingerprint": "a" * 64,
            "error_frames": [
                {
                    "file": "agent_core/mcp/runtime.py",
                    "line": 1525,
                    "function": "_release_connection",
                }
            ],
            "message": "PRIVATE_JOURNAL_VALUE",
            "tenant_id": "local",
            "run_id": str(runs[0].id),
        }
        fixture = tmp_path / "fixture"
        fixture.write_text(
            "\n".join(
                [json.dumps(record)] * 3 + [json.dumps({**record, "run_id": str(runs[1].id)})] * 4
            )
        )
        journal = tmp_path / "journalctl"
        journal.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
        journal.chmod(0o755)
        agent = tmp_path / ".venv/bin/agent"
        agent.parent.mkdir(parents=True)
        agent.write_text(f"#!{sys.executable}\nfrom agent_core.cli.main import app\napp()\n")
        agent.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "DEPLOYMENT_MODE": "development",
            "AUTH_MODE": "dev",
            "AGENT_SVP_ENABLED": "1",
            "SVP_CREDENTIAL_FILE": "/absent/grant",
            "AGENT_RELIABILITY_MONITOR_ENABLED": "1",
            "AGENT_NOTIFICATION_DISPATCH_ENABLED": "1",
        }
        script = Path(__file__).resolve().parents[2] / "deploy/ops/reliability-check.sh"
        # The same investigation is available for operator review before activation.
        cmd = [str(agent), "run", "reliability", "--journal-hours", "24", "--json"]
        preview = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=tmp_path,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        data, error = await preview.communicate()
        assert preview.returncode == 0, error.decode()
        assert json.loads(data)["incidents"][0]["occurrences"] == 3
        async with engine.begin() as connection:
            assert (
                await connection.execute(
                    text(
                        "select count(*) from process_events "
                        "where event_type='ops.incident.investigated'"
                    )
                )
            ).scalar_one() == 0
        for _ in range(2):
            proc = await asyncio.create_subprocess_exec(
                "sh",
                str(script),
                env=env,
                cwd=tmp_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            assert proc.returncode in (0, 2), stderr.decode()
            assert b"PRIVATE_JOURNAL_VALUE" not in stdout + stderr
        async with engine.begin() as connection:
            reports = (
                (
                    await connection.execute(
                        text(
                            "select payload from process_events "
                            "where event_type='ops.incident.investigated'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(reports) == 1
            incident = reports[0]["incident"]
            assert incident["occurrences"] == 3 and incident["run_outcomes"] == {"COMPLETED": 1}
            assert incident["event"] == "mcp_connection_close_failed"
            assert incident["location"] == "agent_core/mcp/runtime.py:1525"
            assert "PRIVATE" not in json.dumps(incident)
            assert (
                await connection.execute(
                    text(
                        "select count(*) from notification_outbox "
                        "where payload->>'signal'='recurring_error'"
                    )
                )
            ).scalar_one() == 1
        async with build(settings=settings, storage="postgres") as reader:
            tool = RunInspectTool(reader.uow_factory)
            owner = PRINCIPAL.model_copy(update={"scopes": {"run.read", "notification.read"}})
            context = replace(tool_context(), principal=owner)
            result = await tool.execute({"operation": "incidents"}, context)
            assert result.structured is not None
            assert result.structured["incidents"][0]["occurrences"] == 3
            foreign = owner.model_copy(update={"principal_id": "foreign"})
            hidden = await tool.execute(
                {"operation": "incidents"}, replace(context, principal=foreign)
            )
            assert hidden.structured == {"incidents": []}
    finally:
        await engine.dispose()


async def test_unavailable_journal_preserves_queue_alarms_and_reports_incomplete_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core import bootstrap
    from agent_core.observability.reliability import ReliabilityThresholds

    settings = database_settings()
    async with build(settings=settings, storage="postgres") as app:
        await app.runs.submit("Private prompt")
    engine = create_engine(settings.database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("update runs set updated_at=now()-interval '10 minutes', scheduled_for=null")
            )

        async def unavailable(tenant: str, hours: int) -> Never:
            raise OSError("PRIVATE_JOURNAL_FAILURE")

        monkeypatch.setenv("AGENT_NOTIFICATION_DISPATCH_ENABLED", "1")
        monkeypatch.setenv("DEPLOYMENT_MODE", "development")
        monkeypatch.setattr(bootstrap, "read_journal", unavailable)
        report = await bootstrap.operator_reliability(
            1, True, ReliabilityThresholds(), journal_hours=24
        )
        assert report.journal_unavailable
        async with engine.begin() as connection:
            assert (
                await connection.execute(
                    text(
                        "select count(*) from notification_outbox "
                        "where payload->>'signal'='queue_lag'"
                    )
                )
            ).scalar_one() == 1
    finally:
        await engine.dispose()


async def test_first_error_claim_and_review_are_owned_atomic_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID

    from agent_core import bootstrap
    from agent_core.observability.incident_repair import RepairResult
    from agent_core.observability.journal import JournalFailure, JournalIncident
    from agent_core.observability.reliability import ReliabilityThresholds

    release = "20261203-000000-abcdef1"
    settings = database_settings()
    for key, value in {
        "AGENT_INCIDENT_REPAIR_ENABLED": "1",
        "AGENT_NOTIFICATION_DISPATCH_ENABLED": "1",
        "DEPLOYMENT_MODE": "development",
        "AUTH_MODE": "dev",
        "VEETBOT_RELEASE_ID": release,
        "AGENT_EXECUTION_SERVICE_SOCKET": "/tmp/unused.sock",
    }.items():
        monkeypatch.setenv(key, value)
    async with build(settings=settings, storage="postgres") as app:
        run_id = await app.runs.submit("synthetic")
    failure = JournalFailure(
        run_id,
        release,
        "b" * 64,
        "service_error",
        "TypeError",
        None,
        "agent_core/context/estimator.py:25",
        (),
    )

    async def observe(tenant: str, hours: int) -> tuple[list[JournalFailure], bool]:
        return [
            failure,
            replace(failure, run_id=UUID(int=37), fingerprint="c" * 64),
            replace(failure, release_id="20261201-000000-aaaaaaa"),
        ], False

    monkeypatch.setattr(bootstrap, "read_journal", observe)
    for _ in range(2):
        report = await bootstrap.operator_reliability(
            1, True, ReliabilityThresholds(), journal_hours=1
        )
        assert not report.incidents

    started, finish = asyncio.Event(), asyncio.Event()

    async def prepare(incident: JournalIncident, **_: object) -> RepairResult:
        assert incident.occurrences == 1 and incident.fingerprint == failure.fingerprint
        started.set()
        await finish.wait()
        return RepairResult(
            "ready_for_review",
            {"tests/unit/test_repaired.py": "assert True\n"},
            "a" * 64,
            "tests/unit/test_control.py",
            2,
        )

    monkeypatch.setattr(bootstrap, "prepare_incident_repair", prepare)
    worker = asyncio.create_task(bootstrap.operator_incident_repair())
    try:
        async with asyncio.timeout(10):
            await started.wait()
        assert await bootstrap.operator_incident_repair() == "idle"
    finally:
        finish.set()
        status = await worker
    assert status == "ready_for_review"
    assert await bootstrap.operator_incident_repair() == "idle"
    engine = create_engine(settings.database_url)
    try:
        async with engine.connect() as connection:
            events = (
                await connection.execute(
                    text(
                        "select event_type, payload from process_events "
                        "where event_type like 'ops.repair.%' order by created_at"
                    )
                )
            ).all()
            assert [row.event_type for row in events] == [
                "ops.repair.detected",
                "ops.repair.claimed",
                "ops.repair.finished",
            ]
            receipt = events[-1].payload
            assert (
                receipt["controls_passed"] == 2 and receipt["location"] == failure.deepest_location
            )
            assert (
                await connection.execute(text("select state from code_drafts"))
            ).scalar_one() == "open"
            assert (
                await connection.execute(
                    text(
                        "select id from notification_outbox where "
                        "payload->>'reason_code'='ops.repair.ready_for_review'"
                    )
                )
            ).scalar_one() == UUID(receipt["case_id"])
        review = await bootstrap.operator_repair_review(UUID(receipt["case_id"]))
        assert receipt["digest"] in review and "+++ b/tests/unit/test_repaired.py" in review
        monkeypatch.setenv("DEPLOYMENT_MODE", "production")
        monkeypatch.setenv("AUTH_MODE", "token")
        monkeypatch.setenv("AUTH_TENANT_ID", "local")
        monkeypatch.setenv("AUTH_PRINCIPAL_ID", "other")
        assert (
            await bootstrap.operator_repair_review(UUID(receipt["case_id"]))
            == "Repair case not found."
        )
    finally:
        await engine.dispose()


async def test_expired_repair_claim_retries_but_persistent_outage_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from agent_core import bootstrap
    from agent_core.observability.journal import JournalFailure
    from agent_core.observability.reliability import ReliabilityThresholds

    release = "20261203-000000-abcdef1"
    for name, value in {
        "AUTH_MODE": "dev",
        "DEPLOYMENT_MODE": "development",
        "VEETBOT_RELEASE_ID": release,
        "AGENT_NOTIFICATION_DISPATCH_ENABLED": "1",
        "AGENT_INCIDENT_REPAIR_ENABLED": "1",
        "AGENT_EXECUTION_SERVICE_SOCKET": "/tmp/test.sock",
    }.items():
        monkeypatch.setenv(name, value)
    settings = database_settings()
    async with build(settings=settings, storage="postgres") as app:
        run = await app.runs.submit("test fixture")
    record = JournalFailure(run, release, "d" * 64, "service_error", "ValueError", None, None, ())
    monkeypatch.setattr(bootstrap, "read_journal", AsyncMock(return_value=([record], False)))
    await bootstrap.operator_reliability(1, True, ReliabilityThresholds(), journal_hours=1)
    prepare = AsyncMock(side_effect=OSError("synthetic outage"))
    monkeypatch.setattr(bootstrap, "prepare_incident_repair", prepare)
    engine = create_engine(settings.database_url)
    try:
        for _ in range(2):
            with pytest.raises(OSError):
                await bootstrap.operator_incident_repair()
            assert await bootstrap.operator_incident_repair() == "idle"
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "update process_events set created_at=now()-interval '26 minutes' "
                        "where event_type='ops.repair.claimed'"
                    )
                )
        assert await bootstrap.operator_incident_repair() == "unavailable"
        assert await bootstrap.operator_incident_repair() == "idle"
        assert prepare.await_count == 3
        async with engine.connect() as conn:
            assert await conn.scalar(text("select count(*) from code_drafts")) == 0
            assert (
                await conn.scalar(
                    text(
                        "select count(*) from notification_outbox where "
                        "payload->>'reason_code'='ops.repair.unavailable'"
                    )
                )
                == 1
            )
    finally:
        await engine.dispose()
