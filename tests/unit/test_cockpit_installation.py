"""One immutable proposal and one approval install a complete widget (ADR-0270)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from agent_core.adapters.cockpit.git import FakeWidgetRepository
from agent_core.application.cockpit import CommitOutboxWorker
from agent_core.bootstrap import build
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.cockpit import DeviceClass, Layout, Placement, TileSize
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, TextPart
from agent_core.domain.policies import SideEffectClass
from agent_core.domain.runs import RunStatus
from agent_core.domain.tool_output import content_bytes
from agent_core.tools.cockpit import CockpitReadTool
from agent_core.tools.cockpit_installation import CockpitInstallTool
from agent_core.tools.registry import RegisteredTool
from tests.contract.support import tool_context
from tests.gates.cockpit_publication_support import ScriptedBuilder, package
from tests.integration.m2_support import memory_settings
from tests.unit.test_job_execution import Runner
from tests.unit.test_job_publication import Screen


async def test_widget_workflow_offers_separate_preparation_and_final_installation() -> None:
    """Keep private preparation distinct from the publication effect."""
    async with build(
        settings=replace(
            memory_settings(),
            jobs_enabled=True,
            cockpit_enabled=True,
            schedule_api_enabled=True,
            schedule_worker_enabled=True,
        )
    ) as composition:
        registry = composition.tool_pipeline._registry
        prepare = registry.get("cockpit.prepare")
        install = registry.get("cockpit.install")
        assert prepare.spec.side_effect is SideEffectClass.NONE
        assert install.spec.side_effect is SideEffectClass.PUBLICATION


def proposal(*, job: bool = True) -> dict[str, Any]:
    """Build a widget proposal with an optional privately configured collector."""
    files = package()
    files["widget.json"] = '{"schema":1,"slug":"weather","feeds":[{"id":"agent.counts"}]}'
    body: dict[str, Any] = {"slug": "weather", "files": files}
    if job:
        body["job"] = {
            "slug": "count-items",
            "source": "def main(inputs, job): return len(inputs['items'])",
            "manifest": {
                "title": "Count items",
                "calls": ["feed.publish"],
                "feeds": ["agent.counts"],
            },
            "access": {
                "inputs": {"items": ["private-repo"]},
                "hosts": {"api.github.com": "github-reader"},
                "feeds": ["agent.counts"],
            },
            "every_minutes": 5,
        }
    return body


@asynccontextmanager
async def prepared(
    *, job: bool = True, change: Any = None, config_dir: Path | None = None
) -> AsyncIterator[Any]:
    """Run job reads, an offline trial and preparation through the composed runtime."""
    arguments = proposal(job=job)
    if change:
        change(arguments)
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="job.manage",
                        arguments={"operation": "read"},
                        call_id="read-jobs",
                    )
                ]
            ),
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="job.manage",
                        call_id="trial-job",
                        arguments={
                            "operation": "trial",
                            "source": "def main(inputs, job): return len(inputs['items'])",
                            "manifest": {"title": "Test counting"},
                            "inputs": {"items": [1, 2]},
                        },
                    )
                ]
            ),
            ScriptedTurn(
                tool_calls=[ScriptedToolCall(name="cockpit.prepare", arguments=arguments)]
            ),
            ScriptedTurn(text="Preparation finished."),
        ]
    )
    builder = ScriptedBuilder()
    screen = Screen()
    async with build(
        settings=replace(
            memory_settings(),
            config_dir=config_dir,
            jobs_enabled=True,
            cockpit_enabled=True,
            schedule_api_enabled=True,
            schedule_worker_enabled=True,
        ),
        script=script,
        enabled_tools=["job.manage", "cockpit.prepare", "cockpit.install", "cockpit.read"],
        job_runner_override=Runner(),
        cockpit_builder_override=builder,
        cockpit_local_branch=True,
        job_screen_override=screen,
    ) as composition:
        installer = cast(
            CockpitInstallTool,
            cast(
                RegisteredTool, composition.tool_pipeline._registry.get("cockpit.install")
            ).implementation,
        )
        installer.cockpit = replace(installer.cockpit, commit_wait_seconds=0)
        run_id = await composition.runs.submit("Prepare a widget with one approval at the end.")
        assert (await composition.runs.get(run_id)).status is RunStatus.COMPLETED
        async with composition.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(run_id, composition.principal)
            [invocation] = [item for item in invocations if item.tool_name == "cockpit.prepare"]
        yield composition, script, invocation, builder, screen


def add_install(script: FakeModelScript, arguments: dict[str, Any]) -> None:
    """Append an installation request and its final response to the model script."""
    script.turns.extend(
        [
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="cockpit.install",
                        arguments=arguments,
                        call_id=f"install-{len(script.turns)}",
                    )
                ]
            ),
            ScriptedTurn(text="Installation status reported."),
        ]
    )


def reference(invocation: Any) -> dict[str, str]:
    """Select the immutable preparation by its run and invocation identifiers."""
    return {"preparation_run_id": str(invocation.run_id), "preparation_id": str(invocation.id)}


async def test_preparation_is_private_and_screens_new_private_inputs() -> None:
    """Screen proposed private values without publishing, granting or scheduling."""
    async with prepared() as (composition, _, invocation, builder, screen):
        assert invocation.structured_result["ready"] is True
        summary = invocation.structured_result["summary"]
        assert summary["private_access"]["hosts"] == {"api.github.com": "github-reader"}
        assert summary["private_access"]["feeds"] == ["agent.counts"]
        assert "inputs" not in summary["private_access"]
        assert "private-repo" not in str(summary)
        assert "private-repo" in screen.seen[-1].settings_values
        assert "private-repo" in builder.screens[-1].settings_values
        assert await composition.approvals.list_pending() == []
        async with composition.uow_factory() as uow:
            assert await uow.jobs.list(composition.principal) == []
            assert (
                await uow.cockpit_widgets.list_widgets(composition.principal, include_deleted=True)
                == []
            )
        assert (await composition.schedules.list(composition.principal, 10, None)).items == []


@pytest.mark.parametrize("with_job", [True, False])
async def test_one_approval_installs_and_resumes_without_duplicate_components(
    with_job: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reuse one exact approval across outbox completion and repeated installation."""
    async with prepared(job=with_job) as (composition, script, invocation, _, _):
        arguments = reference(invocation)
        add_install(script, arguments)
        run_id = await composition.runs.submit(
            "Install the prepared widget.", session_id=invocation.session_id
        )
        assert (await composition.runs.get(run_id)).status is RunStatus.WAITING_FOR_APPROVAL
        [approval] = await composition.approvals.list_pending(run_id=run_id)
        assert approval.tool_name == "cockpit.install"
        assert "Install widget weather" in approval.action_summary
        assert approval.arguments["widget"] == "weather"
        if with_job:
            assert approval.arguments["private_access"]["hosts"] == {
                "api.github.com": "github-reader"
            }
            assert "5 minutes" in approval.arguments["refresh"]
            assert "private-repo" in approval.action_summary
            assert "model budget USD 0" in approval.action_summary
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        finished = await composition.runs.get(run_id)
        assert finished.status is RunStatus.COMPLETED, (
            finished.failure,
            [r.__dict__.get("error_frames") for r in caplog.records],
        )
        # Production's normal outbox worker records the widget commit between calls.
        await CommitOutboxWorker(
            uow_factory=composition.uow_factory,
            clock=composition.clock,
            ids=composition.ids,
            principal=composition.principal,
            repository=FakeWidgetRepository(),
        ).run_once()
        for _ in range(2):
            add_install(script, arguments)
            replay_run = await composition.runs.submit(
                "Resume this same approved installation.", session_id=invocation.session_id
            )
            assert (await composition.runs.get(replay_run)).status is RunStatus.COMPLETED
            assert await composition.approvals.list_pending(run_id=replay_run) == []
            async with composition.uow_factory() as uow:
                [replay] = await uow.invocations.list_for_run(replay_run, composition.principal)
            assert replay.structured_result["complete"] is True, replay.result_item
        async with composition.uow_factory() as uow:
            widgets = await uow.cockpit_widgets.list_widgets(
                composition.principal, include_deleted=True
            )
            assert len(widgets) == 1
            assert (
                len(
                    await uow.cockpit_widgets.list_revisions(
                        composition.principal, "weather", limit=10
                    )
                )
                == 1
            )
            if with_job:
                [job] = await uow.jobs.list(composition.principal)
                assert len(job.revisions) == len(job.grants) == 1
                assert next(iter(job.grants.values())).approval_id == approval.id
        schedules = (await composition.schedules.list(composition.principal, 10, None)).items
        assert len(schedules) == int(with_job)
        if with_job:
            assert schedules[0].revision.limits.max_model_calls == 0


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["files"].update({"widget.tsx": "REJECT"}),
        lambda p: p["job"].update({"source": "def main(:"}),
        lambda p: p["job"]["access"].update({"maximum_response_bytes": 2097152}),
        lambda p: p["job"]["access"].update({"feeds": ["agent.undeclared"]}),
        lambda p: p.update({"expected_revision": str(UUID(int=991))}),
        lambda p: p["files"].update({"widget.json": '{"feeds": [null]}'}),
    ],
)
async def test_invalid_preparation_returns_repair_feedback_without_approval(change: Any) -> None:
    """Return untrusted repair details for invalid proposals without creating jobs."""
    async with prepared(change=change) as (composition, _, invocation, _, _):
        assert invocation.outcome.status.value == "failed"
        assert invocation.result_item.trust.value == "external_untrusted"
        assert len(invocation.result_item.content) == 2
        assert await composition.approvals.list_pending() == []
        async with composition.uow_factory() as uow:
            assert await uow.jobs.list(composition.principal) == []


async def test_unapproved_and_cross_session_installation_have_no_effect() -> None:
    """Refuse installation without approval or outside its preparation session."""
    async with prepared() as (composition, _, invocation, _, _):
        install = composition.tool_pipeline._registry.get("cockpit.install")
        context = replace(
            tool_context(),
            principal=composition.principal,
            tenant_id=composition.principal.tenant_id,
            session_id=invocation.session_id,
            run_id=invocation.run_id,
        )
        refused = await install.execute(reference(invocation), context)
        assert not refused.ok
        assert refused.failure.reason_code == "cockpit.install_approval_required"
        refused = await install.execute(
            reference(invocation), replace(context, session_id=UUID(int=999))
        )
        assert not refused.ok
        async with composition.uow_factory() as uow:
            assert await uow.jobs.list(composition.principal) == []


async def test_declining_installation_leaves_every_component_unpublished() -> None:
    """Preserve the absence of jobs, widgets and schedules after owner refusal."""
    async with prepared() as (composition, script, invocation, _, _):
        add_install(script, reference(invocation))
        run_id = await composition.runs.submit("Install it.", session_id=invocation.session_id)
        [approval] = await composition.approvals.list_pending(run_id=run_id)
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.DENY)
        async with composition.uow_factory() as uow:
            assert await uow.jobs.list(composition.principal) == []
            assert (
                await uow.cockpit_widgets.list_widgets(composition.principal, include_deleted=True)
                == []
            )
        assert (await composition.schedules.list(composition.principal, 10, None)).items == []


async def test_approval_cannot_be_reused_for_another_preparation_or_owner() -> None:
    """Bind approval reuse to the exact preparation and original owner."""
    from agent_core.application.cockpit_installation import (
        installation_approval,
        prepared_installation,
    )
    from agent_core.domain.errors import NotFoundError

    async with prepared() as (composition, script, invocation, _, _):
        arguments = reference(invocation)
        add_install(script, arguments)
        run_id = await composition.runs.submit("Install it.", session_id=invocation.session_id)
        [approval] = await composition.approvals.list_pending(run_id=run_id)
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        assert (
            await installation_approval(
                composition.uow_factory, composition.principal, invocation.session_id, arguments
            )
            is not None
        )
        changed = {**arguments, "preparation_id": str(UUID(int=998))}
        assert (
            await installation_approval(
                composition.uow_factory,
                composition.principal,
                invocation.session_id,
                changed,
                approval.action_id,
            )
            is None
        )
        other = composition.principal.model_copy(update={"principal_id": "other-owner"})
        with pytest.raises(NotFoundError):
            await prepared_installation(
                composition.uow_factory, other, invocation.session_id, arguments
            )


@pytest.mark.parametrize("constraint", ["operator_hosts", "privacy"])
async def test_installation_retry_rechecks_constraints_before_creating_components(
    constraint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved approval receipt cannot bypass constraints changed after interruption."""
    async with prepared() as (composition, script, invocation, _, screen):
        installer = cast(
            CockpitInstallTool,
            cast(
                RegisteredTool, composition.tool_pipeline._registry.get("cockpit.install")
            ).implementation,
        )
        arguments = reference(invocation)
        add_install(script, arguments)
        run_id = await composition.runs.submit("Install it.", session_id=invocation.session_id)
        [approval] = await composition.approvals.list_pending(run_id=run_id)

        async def interrupted(*args: Any) -> Any:
            """Interrupt after the durable approval receipt but before component effects."""
            raise ValueError("Installation interrupted before publication.")

        with monkeypatch.context() as patch:
            patch.setattr(installer, "_install", interrupted)
            await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        if constraint == "operator_hosts":
            installer.operator_hosts = frozenset()
        else:
            screen.reject = True

        add_install(script, arguments)
        replay_run = await composition.runs.submit(
            "Resume the approved installation.", session_id=invocation.session_id
        )
        assert await composition.approvals.list_pending(run_id=replay_run) == []
        async with composition.uow_factory() as uow:
            [replay] = await uow.invocations.list_for_run(replay_run, composition.principal)
            assert replay.outcome.status.value == "failed"
            assert replay.outcome.reason_code == "cockpit.install_invalid"
            expected_detail = (
                "The proposed hosts are outside the operator's enabled job hosts."
                if constraint == "operator_hosts"
                else "screen.name: Contains a known name."
            )
            assert expected_detail in [
                part.text for part in replay.result_item.content if isinstance(part, TextPart)
            ]
            assert await uow.jobs.list(composition.principal) == []
            assert (
                await uow.cockpit_widgets.list_widgets(composition.principal, include_deleted=True)
                == []
            )
        assert (await composition.schedules.list(composition.principal, 10, None)).items == []


async def test_preparation_receipt_stays_small_and_recoverable_in_its_chat() -> None:
    from agent_core.tools.run_inspect import RunInspectTool

    async with prepared() as (composition, _, invocation, _, _):
        context = replace(
            tool_context(),
            principal=composition.principal,
            session_id=invocation.session_id,
            run_id=invocation.run_id,
        )
        inspect = RunInspectTool(composition.uow_factory)
        args = {"operation": "run", "run_id": str(invocation.run_id)}
        result = await inspect.execute(args, context)
        digest = invocation.structured_result["summary"]["access_sha256"]
        assert len(digest) == 64
        assert result.structured and result.structured.get("widget_preparations") == [
            {
                **reference(invocation),
                "widget": "weather",
                "collector": "count-items",
                "input_bytes": 27,
                "access_sha256": digest,
                "host_count": 1,
                "feed_count": 1,
                "mcp_server_count": 0,
            }
        ]
        assert "private-repo" not in str(result.content)
        other = await inspect.execute(args, replace(context, session_id=UUID(int=991)))
        assert other.structured and "widget_preparations" not in other.structured


async def test_large_collector_inputs_do_not_overflow_the_preparation_receipt() -> None:
    async with prepared() as (composition, _, invocation, builder, screen):
        context = replace(
            tool_context(),
            principal=composition.principal,
            tenant_id=composition.principal.tenant_id,
            session_id=invocation.session_id,
            run_id=invocation.run_id,
        )
        plan = proposal()
        private = "private-repo" * 5000
        plan["job"]["access"]["inputs"]["items"] = [private]
        prepare = composition.tool_pipeline._registry.get("cockpit.prepare")
        result = await prepare.execute(plan, context)
        assert result.ok and result.structured["ready"]
        assert (
            private in screen.seen[-1].settings_values
            and private in builder.screens[-1].settings_values
        )
        assert len(str(result.content)) < 4096
        assert "private-repo" not in str(result.structured)


async def test_many_destinations_keep_a_bounded_receipt_with_access_evidence() -> None:
    async with prepared() as (composition, _, invocation, _, _):
        context = replace(
            tool_context(),
            principal=composition.principal,
            tenant_id=composition.principal.tenant_id,
            session_id=invocation.session_id,
            run_id=invocation.run_id,
        )
        plan = proposal()
        hosts = {f"provider-{i}.example.org": None for i in range(160)}
        plan["job"]["access"]["hosts"] = hosts
        prepare = composition.tool_pipeline._registry.get("cockpit.prepare")
        result = await prepare.execute(plan, context)
        assert result.ok and result.structured and len(content_bytes(result.content)) <= 4096
        summary = result.structured["summary"]
        assert summary["host_count"] == 160
        assert summary["access_details_omitted"] is True
        assert "private_access" not in summary
        assert "private-repo" not in str(summary)
        plan["job"]["access"]["hosts"] = dict(reversed(hosts.items()))
        reordered = await prepare.execute(plan, context)
        assert reordered.ok and reordered.structured
        assert reordered.structured["summary"]["access_sha256"] == summary["access_sha256"]
        plan["job"]["access"]["hosts"].pop("provider-0.example.org")
        changed = await prepare.execute(plan, context)
        assert changed.ok and changed.structured
        assert changed.structured["summary"]["access_sha256"] != summary["access_sha256"]


async def test_builder_outage_during_preparation_reports_retryable_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.ports.cockpit import WidgetBuildFailedError

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise WidgetBuildFailedError("private build detail")

    monkeypatch.setattr(ScriptedBuilder, "build", broken)
    async with prepared() as (_, _, invocation, _, _):
        assert invocation.outcome.reason_code == "cockpit.build_unavailable"
        assert invocation.outcome.retryable
        assert "private build detail" not in str(invocation.result_item)


async def test_widget_script_guidance_limits_repeated_reads_and_partial_claims() -> None:
    async with build(
        settings=replace(
            memory_settings(),
            jobs_enabled=True,
            cockpit_enabled=True,
            code_mode_enabled=True,
            schedule_api_enabled=True,
            schedule_worker_enabled=True,
        ),
        enabled_tools=["sandbox.run_code", "cockpit.prepare", "cockpit.install", "run.inspect"],
        script=FakeModelScript(turns=[ScriptedTurn(text="Ready.")]),
    ) as app:
        run = await app.runs.get(await app.runs.submit("Hello."))
        async with app.uow_factory() as uow:
            agent = await uow.agents.get_version(run.agent_id, run.agent_version)
        assert "widget_preparations" in agent.instructions
        assert "page once" in agent.instructions
        assert "sample" in agent.instructions


async def test_small_inline_limit_keeps_the_receipt_and_recovery_cursor(tmp_path: Path) -> None:
    overlay = tmp_path / "tools"
    overlay.mkdir()
    (overlay / "limits.yaml").write_text("output:\n  inline_maximum_bytes: 1024\n")
    async with prepared(config_dir=tmp_path) as (app, script, invocation, _, _):
        context = replace(
            tool_context(),
            principal=app.principal,
            tenant_id=app.principal.tenant_id,
            session_id=invocation.session_id,
            run_id=invocation.run_id,
        )
        plan = proposal()
        plan["job"]["access"]["hosts"] = {f"host-{i}.example.org": None for i in range(20)}
        prepare = app.tool_pipeline._registry.get("cockpit.prepare")
        receipt = await prepare.execute(plan, context)
        assert receipt.ok and receipt.structured
        assert len(content_bytes(receipt.content)) <= 1024
        assert receipt.structured["summary"]["access_details_omitted"]
        script.turns.extend(
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="cockpit.prepare", arguments=proposal(), call_id=f"prepare-{i}"
                    )
                ]
            )
            for i in range(3)
        )
        script.turns.append(ScriptedTurn(text="Done."))
        run_id = await app.runs.submit("Prepare again.", session_id=invocation.session_id)
        inspect = app.tool_pipeline._registry.get("run.inspect")
        args: dict[str, Any] = {"operation": "run", "run_id": str(run_id)}
        while True:
            page = await inspect.execute(args, context)
            assert page.ok and page.structured
            assert len(content_bytes(page.content)) <= 1024
            if "after_sequence" not in args:
                assert page.structured["widget_preparations"][0]["access_sha256"]
                assert page.structured["more_widget_preparations"]
            following = page.structured["next_after_sequence"]
            if following is None:
                break
            assert following > args.get("after_sequence", 0)
            args["after_sequence"] = following


async def test_recovery_distinguishes_different_collections_for_the_same_widget() -> None:
    from agent_core.tools.run_inspect import RunInspectTool

    async with prepared() as (composition, script, invocation, _, _):
        plan = proposal()
        plan["job"]["access"]["inputs"]["items"] = ["small"]
        larger = proposal()
        larger["job"]["access"]["inputs"]["items"] = ["larger collection"]
        other_input = proposal()
        other_input["job"]["access"]["inputs"]["items"] = ["equal"]
        offline = proposal()
        offline["job"]["access"]["inputs"]["items"] = ["equal"]
        offline["job"]["access"]["hosts"] = {}
        script.turns.extend(
            [
                ScriptedTurn(
                    tool_calls=[
                        ScriptedToolCall(
                            name="cockpit.prepare", arguments=body, call_id=f"retry-{i}"
                        )
                    ]
                )
                for i, body in enumerate((offline, other_input, plan, larger))
            ]
        )
        script.turns.append(ScriptedTurn(text="Prepared."))
        run_id = await composition.runs.submit("Prepare again.", session_id=invocation.session_id)
        context = replace(
            tool_context(), principal=composition.principal, session_id=invocation.session_id
        )
        inspect = RunInspectTool(composition.uow_factory)
        args = {"operation": "run", "run_id": str(run_id)}
        result = await inspect.execute(args, context)
        assert result.structured
        recent = result.structured["widget_preparations"]
        assert [item["input_bytes"] for item in recent] == [32, 20, 20]
        assert recent[1]["access_sha256"] != recent[2]["access_sha256"]
        assert result.structured["more_widget_preparations"] is True
        assert "equal" not in str(result.content)
        assert "larger collection" not in str(result.content)
        limited = replace(
            context, principal=context.principal.model_copy(update={"scopes": {"run.read"}})
        )
        other = await inspect.execute(args, limited)
        assert other.structured and "widget_preparations" not in other.structured


def sized_widget(body: dict[str, Any]) -> None:
    body["files"]["widget.json"] = (
        '{"schema":1,"slug":"weather","sizes":["md","sm"],"feeds":[{"id":"agent.counts"}]}'
    )


def installer_for(composition: Any) -> CockpitInstallTool:
    return cast(
        CockpitInstallTool,
        composition.tool_pipeline._registry.get("cockpit.install").implementation,
    )


async def approve_install(composition: Any, script: FakeModelScript, invocation: Any) -> Any:
    add_install(script, reference(invocation))
    run_id = await composition.runs.submit("Install.", session_id=invocation.session_id)
    [approval] = await composition.approvals.list_pending(run_id=run_id)
    await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
    async with composition.uow_factory() as uow:
        [call] = await uow.invocations.list_for_run(run_id, composition.principal)
    return call


def widget_worker(composition: Any) -> CommitOutboxWorker:
    return CommitOutboxWorker(
        uow_factory=composition.uow_factory,
        clock=composition.clock,
        ids=composition.ids,
        principal=composition.principal,
        repository=FakeWidgetRepository(),
    )


async def test_maintenance_finishes_both_publications_without_another_turn() -> None:
    async with prepared(change=sized_widget) as (composition, script, invocation, _, _):
        installer = installer_for(composition)
        owner = composition.principal
        jobs = installer.jobs.publication
        remote, jobs.repository = jobs.repository, None
        call = await approve_install(composition, script, invocation)
        assert call.structured_result["stage"] == "job"
        assert call.structured_result["automatic_resume"] is True
        assert await installer.resume_pending(owner) == 0
        jobs.repository = remote
        assert await jobs.flush(owner) == 1
        assert await installer.resume_pending(owner) == 1
        assert not (await composition.schedules.list(owner, 10, None)).items
        assert await widget_worker(composition).run_once() == 1
        assert await installer.resume_pending(owner) == 1
        assert await installer.resume_pending(owner) == 0
        assert len((await composition.schedules.list(owner, 10, None)).items) == 1
        async with composition.uow_factory() as uow:
            [job] = await uow.jobs.list(owner)
            assert len(job.grants) == 1
            assert await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT) is None


async def test_new_widget_appends_once_and_replay_respects_later_removal() -> None:
    async with prepared(job=False, change=sized_widget) as (composition, script, invocation, _, _):
        owner = composition.principal
        previous = Placement(slug="other", size=TileSize.SM)
        async with composition.uow_factory() as uow:
            for device in DeviceClass:
                await uow.cockpit_widgets.put_layout(
                    Layout(
                        tenant_id=owner.tenant_id,
                        principal_id=owner.principal_id,
                        device_class=device,
                        revision=1,
                        placements=(previous,),
                        updated_at=composition.clock.now(),
                    ),
                    expected_revision=None,
                )
        call = await approve_install(composition, script, invocation)
        assert call.structured_result["state"] == "pending_commit"
        assert await widget_worker(composition).run_once() == 1
        add_install(script, reference(invocation))
        await composition.runs.submit("Resume.", session_id=invocation.session_id)
        async with composition.uow_factory() as uow:
            for device in DeviceClass:
                layout = await uow.cockpit_widgets.get_layout(owner, device)
                assert layout.placements == (previous, Placement(slug="weather", size=TileSize.MD))
                assert layout.revision == 2
                await uow.cockpit_widgets.put_layout(
                    layout.model_copy(update={"placements": (previous,), "revision": 3}),
                    expected_revision=2,
                )
        await installer_for(composition).resume_pending(owner)
        add_install(script, reference(invocation))
        replay = await composition.runs.submit("Resume.", session_id=invocation.session_id)
        async with composition.uow_factory() as uow:
            [last] = await uow.invocations.list_for_run(replay, owner)
            assert last.structured_result["complete"] is False
            for device in DeviceClass:
                layout = await uow.cockpit_widgets.get_layout(owner, device)
                assert layout.revision == 3 and layout.placements == (previous,)


async def test_layout_evidence_changes_on_activation_even_without_a_saved_layout() -> None:
    async with prepared(job=False, change=sized_widget) as (composition, script, invocation, _, _):
        reader = CockpitReadTool(installer_for(composition).cockpit)
        context = replace(tool_context(), principal=composition.principal)
        args = {"operation": "get_layouts"}
        await approve_install(composition, script, invocation)
        before = await reader.execute(args, context)
        assert before.ok
        assert await widget_worker(composition).run_once() == 1
        after = await reader.execute(args, context)
        repeat = await reader.execute(args, context)
        assert before.evidence_key != after.evidence_key
        assert after.evidence_key == repeat.evidence_key


@pytest.mark.parametrize("activate", [True, False])
async def test_layout_loop_still_stops_unchanged_polls(
    activate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.gates.test_runtime_tool_budget import _control_texts, _requests

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        await approve_install(app, script, invocation)
        reader = app.tool_pipeline._registry.get("cockpit.read").implementation
        execute = reader.execute

        async def observe(arguments: Any, context: Any) -> Any:
            if activate and context.call_id == "layout-2":
                assert await widget_worker(app).run_once() == 1
            return await execute(arguments, context)

        monkeypatch.setattr(reader, "execute", observe)
        script.turns.extend(
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="cockpit.read",
                        arguments={"operation": "get_layouts"},
                        call_id=f"layout-{i}",
                    )
                ]
            )
            for i in range(4)
        )
        script.turns.append(ScriptedTurn(text="Layout observed."))
        run_id = await app.runs.submit("Check my dashboard.", session_id=invocation.session_id)
        run = await app.runs.get(run_id)
        assert run.status is RunStatus.COMPLETED and run.tool_call_count == 4
        controls = _control_texts(_requests(app)[-1])
        assert any("repeated-tool synthesis" in text for text in controls) is (not activate)


async def test_maintenance_rechecks_operator_limits_before_granting_access() -> None:
    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)
        jobs = installer.jobs.publication
        remote, jobs.repository = jobs.repository, None
        await approve_install(app, script, invocation)
        installer.operator_hosts = frozenset()
        jobs.repository = remote
        assert await jobs.flush(app.principal) == 1
        assert await installer.resume_pending(app.principal) == 0
        async with app.uow_factory() as uow:
            [job] = await uow.jobs.list(app.principal)
            assert not job.grants
            assert not await uow.cockpit_widgets.list_widgets(app.principal)
            assert not await uow.process_events.list("cockpit.install.finished")
            [event] = await uow.process_events.unfinished(app.principal, "cockpit.install.pending")
            assert event.payload["stage"] == "job"


async def test_full_dashboard_is_reported_without_displacing_tiles_or_losing_refresh() -> None:
    from agent_core.domain.cockpit import LAYOUT_MAX_PLACEMENTS

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        full = Layout(
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            device_class=DeviceClass.COMPACT,
            revision=1,
            placements=tuple(
                Placement(slug=f"tile-{i}", size=TileSize.SM) for i in range(LAYOUT_MAX_PLACEMENTS)
            ),
            updated_at=app.clock.now(),
        )
        async with app.uow_factory() as uow:
            await uow.cockpit_widgets.put_layout(full, expected_revision=None)
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1
        installer = installer_for(app)
        await installer.resume_pending(owner)
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        add_install(script, reference(invocation))
        replay = await app.runs.submit("Status.", session_id=invocation.session_id)
        async with app.uow_factory() as uow:
            assert await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT) == full
            [last] = await uow.invocations.list_for_run(replay, owner)
            assert last.structured_result["complete"] is False
            assert last.structured_result["placement"]["compact"] == "full"
        result = await CockpitReadTool(installer.cockpit).execute(
            {"operation": "diagnostics", "slug": "weather"},
            replace(tool_context(), principal=owner),
        )
        assert (
            result.structured
            and result.structured["placement"] == last.structured_result["placement"]
        )


@pytest.mark.parametrize("step", ["jobs", "resume"])
async def test_widget_outbox_survives_an_earlier_sweep_failure(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        await approve_install(app, script, invocation)
        maintenance = app.cockpit_maintenance

        async def unavailable(owner: Any) -> int:
            raise RuntimeError("unavailable")

        if step == "jobs":
            monkeypatch.setattr(maintenance.jobs, "flush", unavailable)
        else:
            monkeypatch.setattr(maintenance.installer, "resume_pending", unavailable)
        await maintenance.flush_publications(widget_worker(app))
        async with app.uow_factory() as uow:
            widget = await uow.cockpit_widgets.get_widget(app.principal, "weather")
            assert widget.live_revision_id


@pytest.mark.parametrize("step", ["grant", "schedule"])
async def test_maintenance_retries_transient_installation_failures(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.errors import DatabaseCapacityError

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)
        owner = app.principal
        jobs = installer.jobs.publication
        remote, jobs.repository = jobs.repository, None
        await approve_install(app, script, invocation)
        jobs.repository = remote
        assert await jobs.flush(owner) == 1
        worker = widget_worker(app)
        if step == "grant":
            async with app.uow_factory() as uow:
                store = uow.jobs
            put = store.put

            async def race(record: Any, *, expected_version: int) -> Any:
                saved = await store.get(owner, record.slug)
                await put(
                    saved.model_copy(update={"version": saved.version + 1}),
                    expected_version=expected_version,
                )
                return await put(record, expected_version=expected_version)

            with monkeypatch.context() as patch:
                patch.setattr(store, "put", race)
                assert await installer.resume_pending(owner) == 0
        else:
            assert await installer.resume_pending(owner) == 1
            assert await worker.run_once() == 1
            create = installer.schedule._service.create

            async def unavailable(*args: Any, **kwargs: Any) -> Any:
                await create(*args, **kwargs)
                raise DatabaseCapacityError("lost response")

            with monkeypatch.context() as patch:
                patch.setattr(installer.schedule._service, "create", unavailable)
                assert await installer.resume_pending(owner) == 0
        await app.cockpit_maintenance.flush_publications(worker)
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        assert await installer.resume_pending(owner) == 0


@pytest.mark.parametrize("error", ["capacity", "grant", "layout"])
async def test_first_live_component_failure_hands_off_without_chat_retry(
    error: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.errors import ConflictError, DatabaseCapacityError

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        worker = widget_worker(app)
        async with app.uow_factory() as uow:
            store = uow.jobs
        put = store.put

        async def fail_grant(record: Any, *, expected_version: int | None) -> Any:
            if record.grants:
                if error == "capacity":
                    raise DatabaseCapacityError("grant unavailable")
                raise ConflictError("competing update", reason="job_changed")
            return await put(record, expected_version=expected_version)

        async def fail_layout(*args: Any, **kwargs: Any) -> None:
            raise ConflictError("layout changed", reason="layout_changed")

        with monkeypatch.context() as patch:
            if error == "layout":
                publish = installer.cockpit.publication.write

                async def immediate(*args: Any, **kwargs: Any) -> Any:
                    revision = await publish(*args, **kwargs)
                    assert await worker.run_once() == 1
                    return revision

                patch.setattr(installer.cockpit.publication, "write", immediate)
                patch.setattr("agent_core.tools.cockpit_installation.place_widget", fail_layout)
            else:
                patch.setattr(store, "put", fail_grant)
            call = await approve_install(app, script, invocation)
        assert call.structured_result and call.structured_result["automatic_resume"] is True
        assert call.structured_result["complete"] is False
        async with app.uow_factory() as uow:
            assert await uow.process_events.unfinished(owner, "cockpit.install.pending")
        await app.cockpit_maintenance.flush_publications(worker)
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        assert await installer.resume_pending(owner) == 0


async def test_operator_host_restoration_resumes_the_same_approved_installation() -> None:
    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        jobs = installer.jobs.publication
        remote, jobs.repository = jobs.repository, None
        await approve_install(app, script, invocation)
        jobs.repository = remote
        installer.operator_hosts = frozenset()
        worker = widget_worker(app)
        await app.cockpit_maintenance.flush_publications(worker)
        async with app.uow_factory() as uow:
            [job] = await uow.jobs.list(owner)
            assert not job.grants
            assert not await uow.cockpit_widgets.list_widgets(owner)
        installer.operator_hosts = frozenset({"api.github.com"})
        await app.cockpit_maintenance.flush_publications(worker)
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        assert await installer.resume_pending(owner) == 0


async def test_stale_publication_is_terminal_before_a_grant_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.errors import ConflictError

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)

        async def stale(**kwargs: Any) -> None:
            raise ConflictError("Head replaced.", reason="job_changed")

        with monkeypatch.context() as patch:
            patch.setattr(installer.jobs.publication, "write", stale)
            call = await approve_install(app, script, invocation)
        assert call.outcome.reason_code == "cockpit.install_invalid"
        assert await installer.resume_pending(app.principal) == 0
        async with app.uow_factory() as uow:
            assert not await uow.jobs.list(app.principal)
            assert not await uow.process_events.unfinished(app.principal, "cockpit.install.pending")


@pytest.mark.parametrize("initially_saved", [True, False])
async def test_owner_can_hide_between_activation_and_automatic_placement(
    initially_saved: bool,
) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        board = installer.cockpit.board
        device = DeviceClass.COMPACT
        if initially_saved:
            await board.put_layout(
                owner, device, CockpitLayoutWrite(placements=(), expected_revision=None)
            )
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1
        # Save an empty board after activation, before maintenance resumes.
        hidden = await board.put_layout(
            owner,
            device,
            CockpitLayoutWrite(
                placements=(),
                expected_revision=1 if initially_saved else None,
            ),
        )
        await installer.resume_pending(owner)
        async with app.uow_factory() as uow:
            layout = await uow.cockpit_widgets.get_layout(owner, device)
            assert layout.placements == () and layout.revision == hidden.revision


async def test_automatic_appends_after_shared_activation_preserve_both_tiles() -> None:
    from agent_core.application.cockpit_installation import place_widget
    from agent_core.domain.cockpit_installation import WidgetInstallation
    from agent_core.domain.cockpit_views import CockpitLayoutWrite

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        device = DeviceClass.REGULAR
        await installer.cockpit.board.put_layout(
            owner, device, CockpitLayoutWrite(placements=(), expected_revision=None)
        )
        await approve_install(app, script, invocation)
        other = proposal(job=False)
        sized_widget(other)
        other["slug"] = "second"
        other["files"]["widget.json"] = other["files"]["widget.json"].replace("weather", "second")
        revision = await installer.cockpit.publication.write(
            owner,
            "second",
            other["files"],
            expected_revision=None,
        )
        assert await widget_worker(app).run_once() == 2
        await installer.resume_pending(owner)
        await place_widget(
            app.uow_factory,
            owner,
            WidgetInstallation.model_validate(other),
            revision.id,
            "synthetic-second",
            app.clock.now(),
            approved=True,
        )
        async with app.uow_factory() as uow:
            layout = await uow.cockpit_widgets.get_layout(owner, device)
            assert [tile.slug for tile in layout.placements] == ["weather", "second"]


@pytest.mark.parametrize("age", [-1, 0, 1])
async def test_old_activation_without_layout_revisions_respects_owner_saves(
    age: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        # A layout committed before authorization is safe even with a frozen clock.
        async with app.uow_factory() as uow:
            early = Layout(
                tenant_id=owner.tenant_id,
                principal_id=owner.principal_id,
                device_class=next(d for d in DeviceClass if d != DeviceClass.COMPACT),
                revision=1,
                placements=(),
                updated_at=app.clock.now(),
            )
            await uow.cockpit_widgets.put_layout(early, expected_revision=None)
        await approve_install(app, script, invocation)
        async with app.uow_factory() as uow:
            events = uow.process_events
        append = events.append

        async def legacy_event(event: Any) -> Any:
            if event.event_type == "cockpit.commit":
                event = event.model_copy(deep=True)
                event.payload.pop("layout_revisions", None)
            return await append(event)

        with monkeypatch.context() as patch:
            patch.setattr(events, "append", legacy_event)
            assert await widget_worker(app).run_once() == 1
        async with app.uow_factory() as uow:
            live = await uow.cockpit_widgets.get_widget(owner, "weather")
            layout = Layout(
                tenant_id=owner.tenant_id,
                principal_id=owner.principal_id,
                device_class=DeviceClass.COMPACT,
                revision=1,
                placements=(),
                updated_at=live.updated_at + timedelta(seconds=age),
            )
            await uow.cockpit_widgets.put_layout(layout, expected_revision=None)
        await installer_for(app).resume_pending(owner)
        async with app.uow_factory() as uow:
            saved = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            # A save can start before activation but commit after it.
            assert saved == layout
            eligible = await uow.cockpit_widgets.get_layout(owner, early.device_class)
            assert [tile.slug for tile in eligible.placements] == ["weather"]
            assert not await uow.process_events.list("cockpit.install.placed")


@pytest.mark.parametrize("component", ["collector", "widget"])
async def test_first_install_schedule_rechecks_components_in_creation_transaction(
    component: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)
        owner = app.principal
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1
        create = installer.schedule._service.create

        async def supersede(*args: Any, **kwargs: Any) -> Any:
            async with app.uow_factory() as uow:
                if component == "collector":
                    [job] = await uow.jobs.list(owner)
                    old = job.revisions[str(job.live_revision_id)]
                    newer = old.model_copy(update={"id": UUID(int=787), "commit_sha": "e" * 40})
                    await uow.jobs.put(
                        job.model_copy(
                            update={
                                "version": job.version + 1,
                                "live_revision_id": newer.id,
                                "revisions": {**job.revisions, str(newer.id): newer},
                            }
                        ),
                        expected_version=job.version,
                    )
                else:
                    await uow.cockpit_widgets.mark_deleted(
                        owner, "weather", updated_at=app.clock.now()
                    )
            return await create(*args, **kwargs)

        monkeypatch.setattr(installer.schedule._service, "create", supersede)
        assert await installer.resume_pending(owner) == 1
        assert not (await app.schedules.list(owner, 10, None)).items
        async with app.uow_factory() as uow:
            [finished] = await uow.process_events.list("cockpit.install.finished")
            assert finished.payload["outcome"] == "blocked"


async def test_install_collector_lock_blocks_replacement_until_commit() -> None:
    import asyncio

    from tests.contract.test_job_store_contract import record

    async with build(settings=memory_settings()) as app:
        owner = app.principal
        saved = record(owner)
        async with app.uow_factory() as uow:
            await uow.jobs.put(saved, expected_version=None)
        entered = asyncio.Event()

        async def replace_job() -> None:
            async with app.uow_factory() as writer:
                entered.set()
                await writer.jobs.put(
                    saved.model_copy(update={"archived": True, "version": 2}), expected_version=1
                )

        async with asyncio.TaskGroup() as group, app.uow_factory() as reader:
            assert await reader.jobs.get(owner, saved.slug, lock=True) == saved
            attempt = group.create_task(replace_job())
            await entered.wait()
            assert not attempt.done()
        async with app.uow_factory() as check:
            assert (await check.jobs.get(owner, saved.slug)).archived


@pytest.mark.parametrize("stage", ["build", "queued", "landed", "placement"])
async def test_superseded_collector_stops_widget_at_each_boundary(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.application.cockpit_installation import place_widget

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        worker = widget_worker(app)
        repository = worker._repository
        board = Layout(
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            device_class=DeviceClass.COMPACT,
            revision=1,
            placements=(),
            updated_at=app.clock.now(),
        )
        async with app.uow_factory() as uow:
            await uow.cockpit_widgets.put_layout(board, expected_revision=None)

        async def archive() -> None:
            async with app.uow_factory() as uow:
                [job] = await uow.jobs.list(owner)
                await uow.jobs.put(
                    job.model_copy(update={"archived": True, "version": job.version + 1}),
                    expected_version=job.version,
                )

        if stage == "build":
            write = installer.cockpit.publication.write

            async def build_after_edit(*args: Any, **kwargs: Any) -> Any:
                await archive()
                return await write(*args, **kwargs)

            monkeypatch.setattr(installer.cockpit.publication, "write", build_after_edit)
        call = await approve_install(app, script, invocation)
        if stage == "build":
            assert call.outcome.reason_code == "cockpit.install_invalid"
            async with app.uow_factory() as uow:
                assert not await uow.cockpit_outbox.first_for_widget(owner, "weather")
            return
        async with app.uow_factory() as uow:
            entry = await uow.cockpit_outbox.first_for_widget(owner, "weather")
        if stage == "queued":
            await archive()
        elif stage == "landed":
            publish = repository.write_widget

            async def landed(*args: Any, **kwargs: Any) -> Any:
                result = await publish(*args, **kwargs)
                await archive()
                return result

            monkeypatch.setattr(repository, "write_widget", landed)
        else:

            async def late_edit(*args: Any, **kwargs: Any) -> Any:
                await archive()
                return await place_widget(*args, **kwargs)

            monkeypatch.setattr("agent_core.tools.cockpit_installation.place_widget", late_edit)

        assert await worker.run_once() == 1
        await installer.resume_pending(owner)
        assert not (await app.schedules.list(owner, 10, None)).items
        async with app.uow_factory() as uow:
            assert not await uow.cockpit_outbox.first_for_widget(owner, "weather")
            assert await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT) == board
            assert not await uow.process_events.list("cockpit.install.placed")
            if stage != "placement":
                widget = await uow.cockpit_widgets.get_widget(owner, "weather")
                assert widget.live_revision_id is None
                revision = await uow.cockpit_widgets.get_revision(owner, entry.revision_id)
                assert revision.state.value == "conflicted"
        if stage == "queued":
            assert await repository.find_revision(entry.revision_id, limit=20) is None


async def test_package_sweeps_cannot_overlap_widget_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        await approve_install(app, script, invocation)
        worker = widget_worker(app)
        maintenance = app.cockpit_maintenance
        other = widget_worker(app)
        attempts = []

        async def concurrent() -> int:
            attempts.append(1)
            return 0

        monkeypatch.setattr(other, "run_once", concurrent)
        write = worker._repository.write_widget

        async def overlap(*args: Any, **kwargs: Any) -> Any:
            await maintenance.flush_publications(other)
            return await write(*args, **kwargs)

        monkeypatch.setattr(worker._repository, "write_widget", overlap)
        await maintenance.flush_publications(worker)
        assert attempts == []
        assert len((await app.schedules.list(app.principal, 10, None)).items) == 1
        await maintenance.flush_publications(other)
        assert attempts == [1]


async def test_first_schedule_failure_does_not_commit_a_saved_tile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.errors import DatabaseCapacityError

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)
        owner = app.principal
        layout = Layout(
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            device_class=DeviceClass.COMPACT,
            revision=1,
            placements=(),
            updated_at=app.clock.now(),
        )
        async with app.uow_factory() as uow:
            await uow.cockpit_widgets.put_layout(layout, expected_revision=None)
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1

        async def saturated(*args: Any, **kwargs: Any) -> None:
            raise DatabaseCapacityError("Schedule not written.")

        with monkeypatch.context() as patch:
            patch.setattr(installer.schedule._service, "create", saturated)
            assert await installer.resume_pending(owner) == 0
        async with app.uow_factory() as uow:
            assert await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT) == layout
            assert not await uow.process_events.list("cockpit.install.placed")
        assert not (await app.schedules.list(owner, 10, None)).items
        assert await installer.resume_pending(owner) == 1
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        async with app.uow_factory() as uow:
            placed = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            assert [tile.slug for tile in placed.placements] == ["weather"]


async def test_save_between_activation_and_receipt_preserves_empty_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        await approve_install(app, script, invocation)
        async with app.uow_factory() as uow:
            widgets = uow.cockpit_widgets
        activate = widgets.activate

        async def concurrent_save(*args: Any, **kwargs: Any) -> Any:
            widget = await activate(*args, **kwargs)
            await installer.cockpit.board.put_layout(
                owner,
                DeviceClass.COMPACT,
                CockpitLayoutWrite(placements=(), expected_revision=None),
            )
            return widget

        monkeypatch.setattr(widgets, "activate", concurrent_save)
        assert await widget_worker(app).run_once() == 1
        await installer.resume_pending(owner)
        async with app.uow_factory() as uow:
            saved = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            assert saved.revision == 1 and not saved.placements


async def test_schedule_paused_before_placement_keeps_owner_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)
        owner = app.principal
        await installer.cockpit.board.put_layout(
            owner, DeviceClass.COMPACT, CockpitLayoutWrite(placements=(), expected_revision=None)
        )
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1
        create = installer.schedule._service.create

        async def pause_after_create(*args: Any, **kwargs: Any) -> Any:
            result = await create(*args, **kwargs)
            await app.schedules.pause(owner, result.schedule.id, result.schedule.current_revision)
            return result

        monkeypatch.setattr(installer.schedule._service, "create", pause_after_create)
        await installer.resume_pending(owner)
        async with app.uow_factory() as uow:
            saved = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            assert saved.revision == 1 and not saved.placements
            assert not await uow.process_events.list("cockpit.install.placed")


async def test_rate_limited_widget_write_keeps_foreground_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.errors import RateLimitedError

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)

        async def limited(*args: Any, **kwargs: Any) -> None:
            raise RateLimitedError("cockpit_principal_rate", "Hourly limit reached.")

        with monkeypatch.context() as patch:
            patch.setattr(installer.cockpit.publication, "write", limited)
            call = await approve_install(app, script, invocation)
            assert (call.structured_result or {}).get("state") == "retry_pending"
            assert await installer.resume_pending(owner) == 0
            async with app.uow_factory() as uow:
                [job] = await uow.jobs.list(owner)
                assert job.live_revision_id and len(job.grants) == 1
                assert await uow.process_events.unfinished(owner, "cockpit.install.pending")
        await app.cockpit_maintenance.flush_publications(widget_worker(app))
        assert len((await app.schedules.list(owner, 10, None)).items) == 1


async def test_placement_interruption_rolls_back_new_schedule_and_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite
    from agent_core.domain.errors import DatabaseCapacityError

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        installer = installer_for(app)
        owner = app.principal
        await installer.cockpit.board.put_layout(
            owner, DeviceClass.COMPACT, CockpitLayoutWrite(placements=(), expected_revision=None)
        )
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1
        async with app.uow_factory() as uow:
            events = uow.process_events
            sequence = await uow.cockpit_events.latest_sequence(owner)
        append = events.append

        async def interrupt(event: Any) -> Any:
            if event.event_type == "cockpit.install.placed":
                raise DatabaseCapacityError("Placement interrupted.")
            return await append(event)

        with monkeypatch.context() as patch:
            patch.setattr(events, "append", interrupt)
            assert await installer.resume_pending(owner) == 0
        assert not (await app.schedules.list(owner, 10, None)).items
        async with app.uow_factory() as uow:
            assert not await uow.process_events.list("schedule.created")
            assert not await uow.process_events.list("cockpit.layout.automatic")
            assert await uow.cockpit_events.latest_sequence(owner) == sequence
            saved = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            assert saved.revision == 1 and not saved.placements
            [job] = await uow.jobs.list(owner)
            await uow.jobs.put(
                job.model_copy(update={"version": job.version + 1, "archived": True}),
                expected_version=job.version,
            )
        assert await installer.resume_pending(owner) == 1
        assert not (await app.schedules.list(owner, 10, None)).items


async def test_installation_guidance_tracks_available_tools() -> None:
    from agent_core.bootstrap import DEFAULT_AGENT_INSTRUCTIONS

    assert "Pending installs" not in DEFAULT_AGENT_INSTRUCTIONS
    assert "check get_layouts" not in DEFAULT_AGENT_INSTRUCTIONS
    async with prepared(job=False, change=sized_widget) as (app, _, invocation, _, _):
        run = await app.runs.get(invocation.run_id)
        async with app.uow_factory() as uow:
            agent = await uow.agents.get_version(run.agent_id, run.agent_version)
        assert "Pending installs continue automatically" in agent.instructions
        assert "check get_layouts" not in agent.instructions


@pytest.mark.parametrize("already_approved", [True, False])
async def test_empty_save_during_install_before_activation_survives(already_approved: bool) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        add_install(script, reference(invocation))
        run_id = await app.runs.submit("Install.", session_id=invocation.session_id)
        [approval] = await app.approvals.list_pending(run_id=run_id)
        if already_approved:
            await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        await installer.cockpit.board.put_layout(
            owner,
            DeviceClass.COMPACT,
            CockpitLayoutWrite(placements=(), expected_revision=None),
        )
        if not already_approved:
            await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        assert await widget_worker(app).run_once() == 1
        await installer.resume_pending(owner)
        async with app.uow_factory() as uow:
            saved = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            assert saved.revision == 1 and not saved.placements


@pytest.mark.parametrize("stage", ["job", "widget"])
@pytest.mark.parametrize("running", [True, False])
async def test_interrupted_acceptance_has_durable_continuation(
    stage: str, running: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite
    from agent_core.domain.tools import ToolInvocationStatus

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        await installer.cockpit.board.put_layout(
            owner, DeviceClass.COMPACT, CockpitLayoutWrite(placements=(), expected_revision=None)
        )
        publication = (
            installer.jobs.publication if stage == "job" else installer.cockpit.publication
        )
        write = publication.write

        async def interrupt(*args: Any, **kwargs: Any) -> None:
            await write(*args, **kwargs)
            raise ValueError("Stopped immediately after acceptance.")

        with monkeypatch.context() as patch:
            patch.setattr(publication, "write", interrupt)
            call = await approve_install(app, script, invocation)
        assert call.outcome.reason_code == "cockpit.install_invalid"
        async with app.uow_factory() as uow:
            invocations = uow.invocations
            pending = await uow.process_events.unfinished(owner, "cockpit.install.pending")
            assert any(entry.payload["stage"] == stage for entry in pending)
        if running:
            list_for_run = invocations.list_for_run

            async def stale_call(*args: Any, **kwargs: Any) -> list[Any]:
                return [
                    item.model_copy(update={"status": ToolInvocationStatus.RUNNING})
                    if item.id == call.id
                    else item
                    for item in await list_for_run(*args, **kwargs)
                ]

            monkeypatch.setattr(invocations, "list_for_run", stale_call)
        worker = widget_worker(app)
        await app.cockpit_maintenance.flush_publications(worker)
        assert await app.cockpit_maintenance.flush_publications(worker) == 0
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        async with app.uow_factory() as uow:
            saved = await uow.cockpit_widgets.get_layout(owner, DeviceClass.COMPACT)
            assert saved.revision == 2 and [tile.slug for tile in saved.placements] == ["weather"]
            assert not await uow.process_events.unfinished(owner, "cockpit.install.pending")


@pytest.mark.parametrize("stage", ["job", "widget"])
async def test_closed_stage_does_not_suppress_later_foreground_retry(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.errors import DatabaseCapacityError
    from agent_core.domain.events import ProcessEvent

    async with prepared(change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        jobs = installer.jobs.publication
        worker = widget_worker(app)
        remote = jobs.repository
        if stage == "job":
            jobs.repository = None
        await approve_install(app, script, invocation)
        jobs.repository = remote
        installer.operator_hosts = frozenset()
        await app.cockpit_maintenance.flush_publications(worker)
        async with app.uow_factory() as uow:
            [paused] = await uow.process_events.unfinished(owner, "cockpit.install.pending")
            assert paused.payload["stage"] == stage
            await uow.process_events.append(
                ProcessEvent(
                    id=app.ids.new_id(),
                    event_type="cockpit.install.finished",
                    actor_type="operator",
                    derivation_key=paused.derivation_key + ":finished",
                    payload={"outcome": "blocked", "reason": "host_disabled_rollback"},
                    created_at=app.clock.now(),
                )
            )
        installer.operator_hosts = frozenset({"api.github.com"})

        async def unavailable(*args: Any, **kwargs: Any) -> None:
            raise DatabaseCapacityError("Temporarily unavailable.")

        with monkeypatch.context() as patch:
            patch.setattr(installer, "_install", unavailable)
            add_install(script, reference(invocation))
            run_id = await app.runs.submit("Retry.", session_id=invocation.session_id)
            async with app.uow_factory() as uow:
                [retry] = await uow.invocations.list_for_run(run_id, owner)
                assert retry.structured_result["state"] == "retry_pending"
                assert retry.structured_result["automatic_resume"]
        await app.cockpit_maintenance.flush_publications(worker)
        assert len((await app.schedules.list(owner, 10, None)).items) == 1
        assert await installer.resume_pending(owner) == 0


@pytest.mark.parametrize("delete", [False, True])
async def test_standalone_install_remembers_placement_after_lost_acknowledgement(
    delete: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.cockpit_views import CockpitLayoutWrite
    from agent_core.domain.errors import DatabaseCapacityError

    async with prepared(job=False, change=sized_widget) as (app, script, invocation, _, _):
        owner = app.principal
        installer = installer_for(app)
        board = installer.cockpit.board
        device = DeviceClass.COMPACT
        await board.put_layout(
            owner, device, CockpitLayoutWrite(placements=(), expected_revision=None)
        )
        await approve_install(app, script, invocation)
        assert await widget_worker(app).run_once() == 1
        async with app.uow_factory() as uow:
            events = uow.process_events
        append = events.append

        async def lose_ack(event: Any) -> Any:
            if event.event_type == "cockpit.install.finished":
                raise DatabaseCapacityError("Lost acknowledgement.")
            return await append(event)

        with monkeypatch.context() as patch:
            patch.setattr(events, "append", lose_ack)
            with pytest.raises(DatabaseCapacityError, match="Lost acknowledgement"):
                await installer.resume_pending(owner)
        async with app.uow_factory() as uow:
            layout = await uow.cockpit_widgets.get_layout(owner, device)
            assert [tile.slug for tile in layout.placements] == ["weather"]
            if delete:
                await uow.cockpit_widgets.mark_deleted(owner, "weather", updated_at=app.clock.now())
        if not delete:
            await board.put_layout(
                owner, device, CockpitLayoutWrite(placements=(), expected_revision=layout.revision)
            )
        assert await installer.resume_pending(owner) == 1
        [finished] = await events.list("cockpit.install.finished")
        assert finished.payload["outcome"] == "complete"
        assert not (await app.schedules.list(owner, 10, None)).items
        if not delete:
            async with app.uow_factory() as uow:
                saved = await uow.cockpit_widgets.get_layout(owner, device)
                assert not saved.placements
