"""Durable skill-authoring journey: approval parking, restart, and provenance.

The Milestone 10A gates prove authoring behavior in memory; this file walks
the same governed create through PostgreSQL and real workers: the proposal
parks the run for approval, a restarted composition resolves it, and the
persisted revision carries complete authoring provenance from the
tool-driven write rather than from a direct repository call.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
import yaml

from agent_core.bootstrap import build
from agent_core.context.history import validate_tool_pairs
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.events import conversation_items
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.policies import ActionKind
from agent_core.domain.runs import RunStatus
from agent_core.domain.skills import SkillRef, SkillSource
from agent_core.domain.views import TextContentBlock
from agent_core.runtime.worker import DurableWorker
from tests.integration.m2_support import database_settings
from tests.integration.test_golden_journeys import _seed_memory


def _skill_markdown(name: str) -> str:
    metadata = yaml.safe_dump(
        {
            "name": name,
            "version": "1.0.0",
            "description": f"Procedure for {name}.",
            "required_tools": [],
        },
        sort_keys=False,
    )
    return f"---\n{metadata}---\nApply the durable authoring procedure."


@pytest.mark.parametrize("managed", [False, True])
async def test_postgres_authoring_approval_parks_resumes_and_records_provenance(
    tmp_path: Path,
    managed: bool,
) -> None:
    settings = replace(
        database_settings(),
        skill_authoring_enabled=True,
        artifact_root=tmp_path / "artifacts",
        managed_skills_root=tmp_path / "skills" if managed else None,
    )
    proposed = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="skill.manage",
                        arguments={
                            "operation": "create",
                            "name": "durable-authoring",
                            "skill_markdown": _skill_markdown("durable-authoring"),
                        },
                        call_id="durable-authoring-create",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            )
        ]
    )

    async with build(
        settings=settings,
        storage="postgres",
        script=proposed,
        enabled_tools=["skill.manage"],
    ) as composition:
        run_id = await composition.runs.submit("Capture this procedure as a durable skill.")
        first_worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="authoring-worker-before-approval",
        )
        assert await first_worker.run_once()
        parked = await composition.runs.get(run_id)
        assert parked.status is RunStatus.WAITING_FOR_APPROVAL
        assert parked.lease_owner is None

    resumed = FakeModelScript(turns=[ScriptedTurn(text="The skill proposal was approved.")])
    async with build(
        settings=settings,
        storage="postgres",
        script=resumed,
        enabled_tools=["skill.manage"],
    ) as composition:
        approval = (await composition.approvals.list_pending(run_id=run_id))[0]
        assert approval.action_kind is ActionKind.SKILL_AUTHORING
        assert "canonical_diff" in approval.arguments
        assert "skill_markdown" not in approval.arguments
        assert approval.arguments["current_revision"] == 0
        assert approval.arguments["proposed_revision"] == 1
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)

        second_worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="authoring-worker-after-approval",
        )
        assert await second_worker.run_once()
        completed = await composition.runs.get(run_id)
        async with composition.uow_factory() as uow:
            revision = await uow.skills.resolve(
                composition.principal.tenant_id, SkillRef.parse("durable-authoring")
            )

    assert completed.status is RunStatus.COMPLETED
    assert completed.final_message == "The skill proposal was approved."
    assert revision.source is (SkillSource.MANAGED if managed else SkillSource.AGENT)
    if managed:
        source = tmp_path / "skills" / "durable-authoring" / "SKILL.md"
        assert source.read_text() == _skill_markdown("durable-authoring")
    assert revision.revision == 1
    assert revision.authored_by_run_id == run_id
    assert revision.authored_by_principal_id == composition.principal.principal_id
    assert revision.authored_by_invocation_id is not None
    assert revision.authoring_idempotency_key is not None


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("approve", [True, False])
async def test_owner_submits_reviewed_draft_in_general_chat(
    tmp_path: Path, approve: bool, update: bool
) -> None:
    settings = replace(
        database_settings(),
        skill_authoring_enabled=True,
        skill_background_review_enabled=False,
        artifact_root=tmp_path / "archives",
        managed_skills_root=tmp_path / "skills",
    )
    name = "final-cut-highlight-reel"
    original = _skill_markdown(name)
    markdown = original + "\n\nKeep the original takes.\n"
    skill_file = tmp_path / "skills" / name / "SKILL.md"
    turns = []
    if update:
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text(original)
        submission = f"/skill update {name} 1\n{markdown}"
        turns.append(
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="skill.load", arguments={"name": name, "path": "SKILL.md"}
                    )
                ]
            )
        )
    else:
        submission = f"/skill create {name}\n{markdown}"
    turns.append(ScriptedTurn(text="Review this draft.\n\n" + submission))
    script = FakeModelScript(turns=turns)
    async with build(settings=settings, storage="postgres", script=script) as composition:
        owner = composition.principal
        memory_source = await composition.services.sessions.create(owner, "general", {})
        await _seed_memory(
            composition,
            memory_source.id,
            statement="My editing Mac runs Final Cut Pro.",
            subject="editing Mac",
        )
        session = await composition.services.sessions.create(owner, "general", {})
        worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="skill-draft-worker",
        )
        request = "Update the highlight reel skill." if update else "Draft a highlight reel skill."
        draft = await composition.runs.submit(request, session.id)
        assert await worker.run_once()
        assert submission in ((await composition.runs.get(draft)).final_message or "")
        assert not await composition.approvals.list_pending(run_id=draft)
        if update:
            assert any(
                event.event_type == "tool.call.completed"
                and event.payload.get("name") == "skill.load"
                for event in await composition.runs.events(draft)
            )

        async def submit() -> UUID:
            result = await composition.services.runs.submit(
                owner, session.id, [TextContentBlock(text=submission)], "reviewed-draft", None
            )
            return result.run_id

        run = await submit()
        assert await submit() == run
        assert await worker.run_once()
        parked = await composition.runs.get(run)
        assert parked.status is RunStatus.WAITING_FOR_APPROVAL
        assert parked.model_call_count == 0
        (approval,) = await composition.approvals.list_pending(run_id=run)
        assert approval.action_kind is ActionKind.SKILL_AUTHORING
        assert "+Keep the original takes." in approval.arguments["canonical_diff"]
        assert approval.arguments["current_revision"] == (1 if update else 0)
        if update:
            assert skill_file.read_text() == original
        else:
            assert not skill_file.exists()
        await composition.approvals.resolve(
            approval.id,
            ApprovalResolutionType.APPROVE_ONCE if approve else ApprovalResolutionType.DENY,
        )
        assert await worker.run_once()
        finished = await composition.runs.get(run)
        assert finished.status is RunStatus.COMPLETED
        assert finished.model_call_count == 0
        events = await composition.runs.events(run)
        validate_tool_pairs([item for event in events for item in conversation_items(event)])
        async with composition.uow_factory() as uow:
            plan = await uow.events.latest_before(
                session.id, finished.seed_event_sequence, "context.plan.created", owner
            )
            assert plan is not None and plan.payload["plan"]["memory_snapshot"]
        if approve:
            assert f"{name}@{2 if update else 1}" in (finished.final_message or "")
            assert skill_file.read_bytes() == markdown.encode()
            fresh = await composition.services.sessions.create(owner, "general", {})
            loaded, _ = await composition.skill_catalogs.load(
                fresh.id, owner, name, None, (), frozenset()
            )
            assert "Keep the original takes." in loaded.content
        else:
            assert "denied" in (finished.final_message or "").lower()
            if update:
                assert skill_file.read_text() == original
            else:
                assert not skill_file.exists()
