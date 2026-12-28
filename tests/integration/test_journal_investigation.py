"""The timer detects recurring service failures and investigates their scoped run outcomes."""

import asyncio
import json
import os
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Never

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


@pytest.mark.parametrize(
    ("verified", "edited", "interrupted"),
    [
        (True, False, None),
        (True, False, "equivalent"),
        (True, False, "withdraw"),
        (True, False, "withdraw-upload"),
        (True, True, None),
        (True, True, "recover"),
        (True, True, "close"),
        (False, False, None),
    ],
)
async def test_first_error_claim_and_review_are_owned_atomic_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
    verified: bool,
    edited: bool,
    interrupted: str | None,
) -> None:
    import hashlib
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from uuid import UUID

    import httpx

    from agent_core import bootstrap
    from agent_core.adapters.cockpit.github import GitHubAppTokens
    from agent_core.adapters.code.github import GitHubCodeProposals
    from agent_core.adapters.code.source_tree import FilesystemSourceTree
    from agent_core.adapters.determinism import FixedClock
    from agent_core.adapters.persistence.code_drafts import ProposalSweepGuard
    from agent_core.application.code_drafts import CodeDrafts
    from agent_core.application.code_proposals import CodeProposalWorker
    from agent_core.application.repair_publication import RepairBranchPublication
    from agent_core.domain.errors import ConflictError
    from agent_core.observability.incident_repair import RepairResult
    from agent_core.observability.journal import JournalFailure, JournalIncident
    from agent_core.observability.reliability import ReliabilityThresholds
    from agent_core.ports.code import CodeScreenUnavailableError
    from tests.contract.fake_github import APP_ID, INSTALLATION_ID, NAME, OWNER
    from tests.contract.test_code_proposal_publisher_contract import KEY, ProposalRemote

    clock = bootstrap.system_clock()
    remote = ProposalRemote(private_key_pem=KEY, now=clock.now)
    source = "src/agent_core/context/estimator.py"
    base = remote._commit(
        remote._tree({source: remote._blob(Path(source).read_text())}), [], "release"
    )
    remote.refs["refs/heads/dev"] = base
    release = "20261203-000000-" + base[:7]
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

    async def prepare(incident: JournalIncident, *, case_id: UUID, **_: object) -> RepairResult:
        assert incident.occurrences == 1 and incident.fingerprint == failure.fingerprint
        started.set()
        await finish.wait()
        test = "def test_incident_regression():\n    assert 1 + 1 == 2\n"
        if not verified:
            return RepairResult(
                "fix_unverified",
                {f"tests/unit/test_incident_{case_id.hex}.py": test},
                hashlib.sha256(test.encode()).hexdigest(),
            )
        return RepairResult(
            "ready_for_review",
            {
                f"tests/unit/test_incident_{case_id.hex}.py": test,
                source: Path(source).read_text() + "\n",
            },
            hashlib.sha256(test.encode()).hexdigest(),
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
    assert status == ("ready_for_review" if verified else "fix_unverified")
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
            if not verified:
                assert await connection.scalar(text("select state from code_drafts")) == "open"
                assert await connection.scalar(text("select proposal from code_drafts")) is None
                assert (
                    await connection.scalar(
                        text(
                            "select count(*) from notification_outbox where "
                            "payload->>'reason_code'='ops.repair.fix_unverified'"
                        )
                    )
                    == 1
                )
                assert remote.requests == []
                return
            assert (
                receipt["controls_passed"] == 2 and receipt["location"] == failure.deepest_location
            )
            assert (
                await connection.execute(text("select state from code_drafts"))
            ).scalar_one() == "proposing"
            assert (
                await connection.execute(
                    text(
                        "select count(*) from notification_outbox where "
                        "payload->>'reason_code'='ops.repair.ready_for_review'"
                    )
                )
            ).scalar_one() == 0
        async with (
            build(settings=settings, storage="postgres") as app,
            httpx.AsyncClient(transport=remote.transport()) as client,
        ):
            github = GitHubCodeProposals(
                client,
                GitHubAppTokens(
                    client,
                    app_id=APP_ID,
                    installation_id=INSTALLATION_ID,
                    private_key_pem=KEY,
                    clock=clock,
                ),
                repository=f"{OWNER}/{NAME}",
            )
            screen = AsyncMock()
            screen.screen.return_value = ()
            push = AsyncMock(wraps=github.push_repair)
            publication = RepairBranchPublication(
                owner=PRINCIPAL,
                uow_factory=app.uow_factory,
                release=release,
                drafts=CodeDrafts(
                    tree=FilesystemSourceTree(Path.cwd(), release_id=release),
                    uow_factory=app.uow_factory,
                    clock=app.clock,
                    ids=app.ids,
                ),
                screen=screen,
                owner_names=(),
                clock=app.clock,
                reconcile=github.reconcile_repair,
                push=push,
            )
            async with app.uow_factory() as uow:
                draft = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
            with pytest.raises(ConflictError):
                await publication.publish(draft.model_copy(update={"files": {}}))
            screen.screen.assert_not_awaited()
            screen.screen.return_value = ("finding",)
            with pytest.raises(ConflictError):
                await publication.publish(draft)
            push.assert_not_awaited()
            assert remote.requests == []
            screen.screen.return_value = ()
            sweep_clock = FixedClock(clock.now())
            publisher = CodeProposalWorker(
                uow_factory=app.uow_factory,
                clock=sweep_clock,
                publisher=github,
                repair=publication,
                publication_guard=ProposalSweepGuard(engine).hold,
            )
            if interrupted == "equivalent":
                ref = "refs/heads/dev-veetbot"
                remote.refs[ref] = base
                existing = remote.commit_as_person(
                    {path: body for path, body in draft.files.items() if body is not None},
                    message="Reviewed independently",
                    branch="dev-veetbot",
                )
                assert await publisher.run_once() == 1
                assert await publisher.run_once() == 0
                assert remote.refs[ref] == existing
                async with engine.begin() as connection:
                    evidence = (
                        await connection.execute(
                            text(
                                "select payload from process_events "
                                "where event_type='ops.repair.publication.settled' "
                            )
                        )
                    ).scalar_one()
                    assert (
                        evidence["reason"] == "already_present"
                        and evidence["commit_sha"] == existing
                    )
                    assert (
                        await connection.scalar(
                            text(
                                "select count(*) from notification_outbox "
                                "where payload->>'reason_code'='ops.repair.already_present' "
                            )
                        )
                    ) == 1
                return
            # GitHub accepted a write, but the outbox settlement was lost. A new
            # private name must block any new write without hiding the landed commit.
            if not edited:
                monkeypatch.setattr("agent_core.application.code_proposals._MAXIMUM_ATTEMPTS", 1)
                with monkeypatch.context() as source_outage:
                    source_outage.setattr(
                        publication.drafts,
                        "added_lines",
                        AsyncMock(side_effect=OSError("release unavailable")),
                    )
                    assert await publisher.run_once() == 0
                async with app.uow_factory() as uow:
                    queued = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                    assert (
                        queued.proposal
                        and queued.proposal.last_error == "github_preflight_unavailable"
                    )
                sweep_clock.advance(timedelta(days=1))
                if interrupted in ("withdraw", "withdraw-upload"):
                    from typer.testing import CliRunner

                    from agent_core.cli.main import app as cli

                    command = ["run", "review-repair", receipt["case_id"], "--withdraw"]
                    if interrupted == "withdraw-upload":
                        # Lose the reply from the content upload before a ref was reserved.
                        remote.fail_next("POST", f"/repos/{OWNER}/{NAME}/git/trees", "lost")
                        assert await publisher.run_once() == 0
                        sweep_clock.advance(timedelta(days=1))
                        async with app.uow_factory() as uow:
                            queued = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                    previous_uploads = sum(
                        r.method == "POST"
                        and r.path.endswith(("/git/trees", "/git/commits", "/git/refs"))
                        for r in remote.requests
                    )
                    wrong_action = await asyncio.to_thread(
                        CliRunner().invoke, cli, [*command[:-1], "--close-unconfirmed"]
                    )
                    assert wrong_action.exit_code == 1
                    for _ in range(2):
                        withdrawn = await asyncio.to_thread(CliRunner().invoke, cli, command)
                        assert withdrawn.exit_code == 0 and "Withdrawn by owner" in withdrawn.output
                        if interrupted == "withdraw-upload":
                            assert "GitHub may hold screened repair objects." in withdrawn.output
                            assert previous_uploads == 1
                        else:
                            assert "No repair object upload was authorized." in withdrawn.output
                            assert previous_uploads == 0
                    assert await publisher.run_once() == 0
                    with pytest.raises(ConflictError):
                        await publication.publish(queued)
                    assert (
                        sum(
                            r.method == "POST"
                            and r.path.endswith(("/git/trees", "/git/commits", "/git/refs"))
                            for r in remote.requests
                        )
                        == previous_uploads
                    )
                    return
                screen.screen.side_effect = CodeScreenUnavailableError("temporarily offline")
                assert await publisher.run_once() == 0
                async with app.uow_factory() as uow:
                    waiting = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                assert waiting.proposal is not None
                assert waiting.proposal.last_error == "github_preflight_unavailable"
                assert not remote.requests
                screen.screen.side_effect = None
                sweep_clock.advance(timedelta(days=1))
                # A stale selector must lose its ref write even if its lock session died.
                with pytest.raises(ConflictError):
                    await publication.publish(draft)
                assert not any(r.path.endswith("/git/refs") for r in remote.requests)
                remote.fail_next("POST", f"/repos/{OWNER}/{NAME}/git/refs", "forbidden")
                # Both local transactions fail after GitHub explicitly denies the ref.
                from agent_core.adapters.persistence.repositories import (
                    PostgresProcessEventRepository,
                )

                append_event = PostgresProcessEventRepository.append

                async def fail_receipt(repo: PostgresProcessEventRepository, event: Any) -> Any:
                    if event.event_type == "ops.repair.ref_rejected":
                        raise OSError("journal unavailable")
                    return await append_event(repo, event)

                with monkeypatch.context() as write_outage:
                    write_outage.setattr(
                        PostgresProcessEventRepository,
                        "append",
                        fail_receipt,
                    )
                    write_outage.setattr(
                        publisher, "_save", AsyncMock(side_effect=OSError("outbox unavailable"))
                    )
                    assert await publisher.run_once() == 0
                async with app.uow_factory() as uow:
                    unknown = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                    assert unknown.proposal and unknown.proposal.reserved_ref
                requests_after_denial = len(remote.requests)
                assert await publisher.run_once() == 0
                async with app.uow_factory() as uow:
                    waiting = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                assert waiting.proposal is not None
                assert waiting.proposal.last_error == "github_preflight_unavailable"
                assert len(remote.requests) == requests_after_denial
                assert "refs/heads/dev-veetbot" not in remote.refs
                sweep_clock.advance(timedelta(days=1))
                remote.fail_next(
                    "GET", f"/repos/{OWNER}/{NAME}/git/ref/heads/dev-veetbot", "unavailable"
                )
                assert await publisher.run_once() == 0
                async with app.uow_factory() as uow:
                    waiting = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                assert (
                    waiting.proposal
                    and waiting.proposal.last_error == "github_preflight_unavailable"
                )
                sweep_clock.advance(timedelta(days=1))
                entered, proceed = asyncio.Event(), asyncio.Event()

                async def pause_first(*args: Any) -> str:
                    if not entered.is_set():
                        entered.set()
                        await proceed.wait()
                    return await github.push_repair(*args)

                push.side_effect = pause_first
                first = asyncio.create_task(publisher.run_once())
                try:
                    async with asyncio.timeout(10):
                        await entered.wait()
                        second = CodeProposalWorker(
                            uow_factory=app.uow_factory,
                            clock=sweep_clock,
                            publisher=github,
                            repair=publication,
                            publication_guard=ProposalSweepGuard(engine).hold,
                        )
                        assert await second.run_once() == 0
                finally:
                    proceed.set()
                assert await first == 1
                head = landed = remote.refs["refs/heads/dev-veetbot"]
            else:
                if interrupted:

                    def stop_sender() -> None:
                        raise RuntimeError("process stopped before delivery")

                    remote.before_create_ref = stop_sender
                    with pytest.raises(RuntimeError, match="process stopped"):
                        await publication.publish(draft)
                    assert "refs/heads/dev-veetbot" not in remote.refs
                    assert await publisher.run_once() == 0
                    sweep_clock.advance(timedelta(days=1))
                    recovery_report = await bootstrap.operator_repair_review(
                        UUID(receipt["case_id"])
                    )
                    line = next(
                        (
                            x
                            for x in recovery_report.splitlines()
                            if x.startswith("Prepared GitHub commit ")
                        ),
                        "",
                    )
                    assert line, "Owner needs the prepared commit after an interrupted dispatch"
                    landed = line.removeprefix("Prepared GitHub commit ")
                    assert remote.files_at(landed) == draft.files
                    if interrupted == "close":
                        from typer.testing import CliRunner

                        from agent_core.cli.main import app as cli

                        command = [
                            "run",
                            "review-repair",
                            receipt["case_id"],
                            "--close-unconfirmed",
                        ]
                        wrong_action = await asyncio.to_thread(
                            CliRunner().invoke, cli, [*command[:-1], "--withdraw"]
                        )
                        assert (
                            wrong_action.exit_code == 1
                            and "already been reserved" in wrong_action.output
                        )
                        with monkeypatch.context() as foreign:
                            foreign.setenv("DEPLOYMENT_MODE", "production")
                            foreign.setenv("AUTH_MODE", "token")
                            foreign.setenv("AUTH_TENANT_ID", "local")
                            foreign.setenv("AUTH_PRINCIPAL_ID", "another-owner")
                            denied = await asyncio.to_thread(CliRunner().invoke, cli, command)
                            assert (
                                denied.exit_code == 1 and "Repair case not found." in denied.output
                            )
                            assert landed not in denied.output
                        missing_id = await asyncio.to_thread(
                            CliRunner().invoke, cli, ["run", "review-repair", "--close-unconfirmed"]
                        )
                        assert missing_id.exit_code == 1
                        reply = await asyncio.to_thread(CliRunner().invoke, cli, command)
                        assert reply.exit_code == 0, reply.output
                        assert "Closed by owner" in reply.output and landed in reply.output
                        assert await publisher.run_once() == 0
                        async with app.uow_factory() as uow:
                            discarded = await uow.code_drafts.get(PRINCIPAL, receipt["slug"])
                            assert discarded.state.value == "discarded"
                        await publication.drafts.open(PRINCIPAL, receipt["slug"])
                        again = await asyncio.to_thread(CliRunner().invoke, cli, command)
                        assert again.exit_code == 0 and "Closed by owner" in again.output
                        assert landed in again.output and "could still land" in again.output
                        assert "refs/heads/dev-veetbot" not in remote.refs
                        return
                    remote.refs["refs/heads/dev-veetbot"] = landed
                else:
                    landed = await publication.publish(draft)
                async with engine.connect() as connection:
                    stored = await connection.scalar(text("select proposal from code_drafts"))
                    # The previous release forbids extra fields when reading a draft.
                    assert set(stored) <= {
                        "title",
                        "body",
                        "branch",
                        "attempts",
                        "next_attempt_at",
                        "last_error",
                        "commit_sha",
                        "pull_number",
                        "pull_url",
                    }
                test_path = f"tests/unit/test_incident_{UUID(receipt['case_id']).hex}.py"
                head = remote.commit_as_person(
                    {test_path: "# owner revision"},
                    message="Adjust regression",
                    branch="dev-veetbot",
                )
            if edited:
                monkeypatch.setattr("agent_core.application.code_proposals._MAXIMUM_ATTEMPTS", 1)
                remote.fail_next(
                    "GET", f"/repos/{OWNER}/{NAME}/git/ref/heads/dev-veetbot", "unavailable"
                )
                assert await publisher.run_once() == 0
                assert await publisher.run_once() == 0
                sweep_clock.advance(timedelta(days=1))
                remote.fail_next(
                    "GET", f"/repos/{OWNER}/{NAME}/git/ref/heads/dev-veetbot", "unavailable"
                )
                assert await publisher.run_once() == 0
                sweep_clock.advance(timedelta(days=1))
                # A lookup that predates the ref update cannot prove a lost write failed.
                with monkeypatch.context() as snapshot:
                    snapshot.setattr(publication, "reconcile", AsyncMock(return_value=None))
                    assert await publisher.run_once() == 0
                sweep_clock.advance(timedelta(days=1))
                screen.screen.return_value = ("new private name",)
                assert await publisher.run_once() == 1 and await publisher.run_once() == 0
            assert remote.refs["refs/heads/dev-veetbot"] == head
            assert push.await_count == (1 if edited else 4)
            assert push.await_args and push.await_args.args[1].case_id == UUID(receipt["case_id"])
        async with engine.connect() as connection:
            alerts = await connection.scalar(
                text(
                    "select count(*) from notification_outbox "
                    "where payload->>'reason_code'='ops.repair.branch_unconfirmed'"
                )
            )
            assert alerts == int(edited)
            waiting_alerts = await connection.scalar(
                text(
                    "select count(*) from notification_outbox "
                    "where payload->>'reason_code'='ops.repair.branch_waiting'"
                )
            )
            assert waiting_alerts == int(not edited)
            assert (
                await connection.scalar(
                    text(
                        "select count(*) from notification_outbox "
                        "where payload->>'reason_code'=:reason"
                    ),
                    {
                        "reason": "ops.repair.branch_changed"
                        if edited
                        else "ops.repair.branch_pushed"
                    },
                )
                == 1
            )
        review = await bootstrap.operator_repair_review(UUID(receipt["case_id"]))
        sha = landed
        if edited:
            assert "changed after publication" in review
        assert "GitHub dev-veetbot commit " + sha in review
        assert "tests/unit/test_control.py: 2 passed" in remote.commits[sha].message
        assert remote.files_at(sha) == draft.files
        assert remote.refs["refs/heads/dev"] == base and not remote.pulls
        assert receipt["digest"] in review and "+++ b/tests/unit/test_incident_" in review
        async with build(settings=settings, storage="postgres") as reopened:
            drafts = CodeDrafts(
                tree=FilesystemSourceTree(Path.cwd(), release_id=release),
                uow_factory=reopened.uow_factory,
                clock=reopened.clock,
                ids=reopened.ids,
            )
            assert (await drafts.open(PRINCIPAL, receipt["slug"])).proposal is None
        historical = await bootstrap.operator_repair_review(UUID(receipt["case_id"]))
        assert "GitHub dev-veetbot commit " + sha in historical
        if edited:
            assert "changed after publication" in historical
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
    record = JournalFailure(
        run,
        release,
        "d" * 64,
        "service_error",
        "ValueError",
        None,
        "agent_core/context/estimator.py:25",
        (),
    )
    for index in range(12):
        unmapped = replace(
            record, fingerprint=f"{index:064x}", deepest_location="agent_core/cli/main.py:12"
        )
        monkeypatch.setattr(bootstrap, "read_journal", AsyncMock(return_value=([unmapped], False)))
        await bootstrap.operator_reliability(1, True, ReliabilityThresholds(), journal_hours=1)
        assert await bootstrap.operator_incident_repair() == "needs_investigation"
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


async def test_service_cleanup_is_visible_without_granting_owner_repair_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core import bootstrap
    from agent_core.observability.journal import JournalFailure
    from agent_core.observability.reliability import ReliabilityThresholds

    settings = database_settings()
    release = "20261224-060618-0eb59ed"
    monkeypatch.setenv("AGENT_INCIDENT_REPAIR_ENABLED", "1")
    monkeypatch.setenv("AGENT_NOTIFICATION_DISPATCH_ENABLED", "1")
    monkeypatch.setenv("DEPLOYMENT_MODE", "development")
    monkeypatch.setenv("VEETBOT_RELEASE_ID", release)
    record = JournalFailure(
        None, release, "b" * 64, "pool_checkout_leak", "ServiceError", None, None, ()
    )

    async def observe(tenant: str, hours: int) -> tuple[list[JournalFailure], bool]:
        return [record, record], False

    monkeypatch.setattr(bootstrap, "read_journal", observe)
    for _ in range(2):
        report = await bootstrap.operator_reliability(
            1, True, ReliabilityThresholds(), journal_hours=24
        )
        assert report.model_dump().get("service_errors") == {"pool_checkout_leak": 2}
        assert report.incidents == []
    engine = create_engine(settings.database_url)
    try:
        async with engine.begin() as connection:
            assert (
                await connection.execute(
                    text("select event_type from process_events where event_type like 'ops.%'")
                )
            ).scalars().all() == ["ops.service.observed"]
            assert (
                await connection.scalar(
                    text(
                        "select count(*) from notification_outbox "
                        "where payload->>'reason_code'='ops.service.pool_checkout_leak'"
                    )
                )
            ) == 1
    finally:
        await engine.dispose()
