"""Owner feedback through general chat reaches versioned skill authoring."""

from dataclasses import replace
from pathlib import Path

import pytest

from agent_core.bootstrap import build
from agent_core.config import load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn
from agent_core.domain.policies import ActionKind, TrustLevel
from agent_core.domain.runs import RunStatus
from agent_core.domain.skills import SkillRef
from tests.integration.m2_support import memory_settings
from tests.unit.test_config import base_environment


async def test_owner_feedback_uses_governed_skill_authoring_from_default_chat(
    tmp_path: Path,
) -> None:
    name = "weekly-review"
    manifest = "---\nname: weekly-review\nversion: 1.0.0\ndescription: Weekly review.\n---\n"
    turns = []
    for operation, body in [("create", "List open questions."), ("patch", "Put decisions first.")]:
        arguments = {
            "operation": operation,
            "name": name,
            "skill_markdown": manifest + body,
            **({"expected_revision": 1} if operation == "patch" else {}),
        }
        turns.extend(
            [
                ScriptedTurn(
                    tool_calls=[
                        ScriptedToolCall(
                            name="tool.call",
                            arguments={"name": "skill.manage", "arguments": arguments},
                        )
                    ]
                ),
                ScriptedTurn(text="Saved."),
            ]
        )
    settings = replace(memory_settings(), skill_authoring_enabled=True)
    configured = load_settings({**base_environment(), "AGENT_MANAGED_SKILLS_ROOT": str(tmp_path)})
    assert getattr(configured, "managed_skills_root", None) == tmp_path
    settings = replace(settings, managed_skills_root=tmp_path)
    async with build(
        settings=settings, storage="memory", script=FakeModelScript(turns=turns)
    ) as app:
        sessions = []
        for request in [
            "Save my weekly review procedure.",
            "Revise weekly-review. Put decisions first.",
        ]:
            run_id = await app.runs.submit(request)
            run = await app.runs.get(run_id)
            assert run.status is RunStatus.WAITING_FOR_APPROVAL
            [approval] = await app.approvals.list_pending(run_id=run_id)
            assert approval.action_kind is ActionKind.SKILL_AUTHORING
            assert approval.arguments["name"] == name
            await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
            assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED

            sessions.append(await app.services.sessions.create(app.principal, "general", {}))
        assert (tmp_path / name / "SKILL.md").read_text() == manifest + "Put decisions first."
        assert [app.skill_catalogs.current(chat.id).entries[0].revision for chat in sessions] == [
            1,
            2,
        ]
        assert (
            app.skill_catalogs.current(sessions[0].id).entries[0].trust
            is TrustLevel.EXTERNAL_UNTRUSTED
        )
        other = app.principal.model_copy(update={"principal_id": "another-owner"})
        foreign = await app.services.sessions.create(other, "general", {})
        assert not app.skill_catalogs.current(foreign.id).entries
        async with app.uow_factory() as uow:
            current = await uow.skills.resolve(app.principal.tenant_id, SkillRef(name=name))
            old = await uow.skills.resolve(app.principal.tenant_id, SkillRef(name=name, revision=1))
            assert (current.revision, current.body) == (2, "Put decisions first.")
            assert old.body == "List open questions."


async def test_owner_can_use_a_folder_copied_to_the_server(tmp_path: Path) -> None:
    folder = tmp_path / "weekly-review"
    folder.mkdir()
    markdown = "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\nPrepare notes."
    (folder / "SKILL.md").write_text(markdown)
    (tmp_path / "linked-skill").symlink_to(folder, target_is_directory=True)
    broken = tmp_path / "unfinished"
    broken.mkdir()
    async with build(
        settings=replace(memory_settings(), managed_skills_root=tmp_path), storage="memory"
    ) as app:
        session = await app.services.sessions.create(app.principal, "general", {})
        assert [
            entry.manifest.name for entry in app.skill_catalogs.current(session.id).entries
        ] == ["weekly-review"]
        (folder / "SKILL.md").write_text(markdown.replace("Prepare notes.", "Group decisions."))
        next_session = await app.services.sessions.create(app.principal, "general", {})
        assert [pin.revision for pin in app.skill_catalogs.current(next_session.id).pins] == [2]


@pytest.mark.parametrize("late_edit", ["none", "before-swap", "restored-during-recovery"])
async def test_import_feedback_conflict_archive_and_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_edit: str
) -> None:
    from uuid import uuid4

    from agent_core.domain.errors import SkillRevisionConflict
    from agent_core.domain.skills import AuthoringContext, SkillPackage, SkillPackageMember
    from agent_core.skills.package import package_from_directory

    root, checkout = tmp_path / "library", tmp_path / "git" / "weekly-review"
    checkout.mkdir(parents=True)
    text = "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\nOriginal."
    (checkout / "SKILL.md").write_text(text)
    (checkout / "notes.txt").write_text("Reference.")
    async with build(
        settings=replace(memory_settings(), managed_skills_root=root), storage="memory"
    ) as app:
        owner = app.principal
        library = app.managed_skills
        assert library
        assert not (await app.install_skill(checkout, enable=False))["enabled"]
        assert not await library.chat_refs(owner)
        assert (await app.install_skill(checkout, enable=True))["revision"] == 1
        folder = root / checkout.name
        (folder / "notes.txt").write_text("Human edit.")
        who = AuthoringContext(
            run_id=uuid4(),
            invocation_id=uuid4(),
            principal_id=owner.principal_id,
            idempotency_key="patch",
        )
        with pytest.raises(SkillRevisionConflict):
            await library.change(
                checkout.name,
                package_from_directory(checkout),
                expected=1,
                author=who,
                enable=False,
            )
        assert (folder / "notes.txt").read_text() == "Human edit."

        new = SkillPackage(
            directory_name=folder.name,
            members=(
                SkillPackageMember(
                    path="SKILL.md", data=text.replace("Original.", "Revised.").encode()
                ),
                SkillPackageMember(path="notes.txt", data=b"Human edit."),
            ),
        )
        rename = Path.rename

        def interrupted(path: Path, target: Path) -> Path:
            if late_edit == "before-swap" and path == folder:
                (folder / "notes.txt").write_text("Late edit.")
            if path == root / ".pending-change" / "new":
                raise OSError("Simulated process interruption")
            return rename(path, target)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", interrupted)
            with pytest.raises(OSError, match="interruption"):
                await library.change(folder.name, new, expected=2, author=who, enable=False)
        if late_edit == "restored-during-recovery":
            folder.mkdir()
            (folder / "notes.txt").write_text("Late edit.")
        assert await library.chat_refs(owner) == ["weekly-review@3"]
        if late_edit != "none":
            [recovered] = root.glob(".recovered-*/weekly-review/notes.txt")
            assert recovered.read_text() == "Late edit."
        else:
            assert not list(root.glob(".recovered-*"))
        assert (folder / "SKILL.md").read_text().endswith("Revised.")
        assert (checkout / "SKILL.md").read_text().endswith("Original.")
        replay = await library.change(folder.name, new, expected=2, author=who, enable=False)
        assert replay.revision == 3
        archive = who.model_copy(update={"invocation_id": uuid4(), "idempotency_key": "archive"})
        await library.change(folder.name, None, expected=3, author=archive, enable=False)
        assert not folder.exists()
        assert not await library.chat_refs(owner)
        async with app.uow_factory() as uow:
            historical = await uow.skills.resolve(
                owner.tenant_id, SkillRef(name=folder.name, revision=3)
            )
        assert historical.body == "Revised."


async def test_library_refuses_foreign_authoring_and_linked_destinations(tmp_path: Path) -> None:
    from agent_core.adapters.skills.stores import InMemorySkillPackageStore
    from agent_core.domain.errors import SkillValidationError
    from agent_core.tools.skill_manage import SkillManageTool
    from tests.contract.support import run, tool_context

    root = tmp_path / "skills"
    outside = tmp_path / "private"
    outside.mkdir()
    root.mkdir()
    (root / "weekly-review").symlink_to(outside, target_is_directory=True)
    async with build(
        settings=replace(memory_settings(), managed_skills_root=root), storage="memory"
    ) as app:
        tool = SkillManageTool(
            app.uow_factory, InMemorySkillPackageStore(), library=app.managed_skills
        )
        other = app.principal.model_copy(
            update={"principal_id": "other-owner", "scopes": {"skill.write"}}
        )
        arguments = {"operation": "archive", "name": "weekly-review", "expected_revision": 1}
        view = await tool.approval_view_in_session(arguments, principal=other, run=run())
        assert view.arguments == {}
        result = await tool.execute(
            arguments, replace(tool_context(), principal=other, tenant_id=other.tenant_id)
        )
        assert result.failure and result.failure.reason_code == "skill.owner_required"
        assert app.managed_skills
        with pytest.raises(SkillValidationError, match="symlink"):
            await app.managed_skills.change(
                "weekly-review", None, expected=1, author=None, enable=False
            )
        assert (root / "weekly-review").is_symlink()
        assert list(outside.iterdir()) == []


async def test_background_approval_identifies_private_authoring_destination(tmp_path: Path) -> None:
    from agent_core.adapters.skills.stores import InMemorySkillPackageStore
    from agent_core.domain.runs import RunKind
    from agent_core.tools.skill_manage import SkillManageTool
    from tests.contract.support import run

    async with build(
        settings=replace(memory_settings(), managed_skills_root=tmp_path), storage="memory"
    ) as app:
        tool = SkillManageTool(
            app.uow_factory, InMemorySkillPackageStore(), library=app.managed_skills
        )
        card = await tool.approval_view_in_session(
            {"operation": "create", "name": "weekly-review"},
            principal=app.principal,
            run=run().model_copy(update={"kind": RunKind.SKILL_REVIEW}),
        )
        assert "agent-authored skill" in card.summary


@pytest.mark.parametrize(
    ("enabled", "body", "reason"),
    [
        (False, "An example.", "unavailable"),
        (True, "An example.", "manifest.front_matter"),
        (True, "Cafe\u0301", "NFC"),
    ],
)
async def test_draft_rejected_before_requesting_approval(
    tmp_path: Path, enabled: bool, body: str, reason: str
) -> None:
    settings = replace(
        memory_settings(), skill_authoring_enabled=enabled, managed_skills_root=tmp_path
    )
    async with build(settings=settings, storage="memory") as app:
        run = await app.runs.submit(f"/skill create sample\n{body}")
        finished = await app.runs.wait_terminal(run)
        assert reason in (finished.final_message or "")
        assert finished.model_call_count == 0
        assert not await app.approvals.list_pending(run_id=run)
        assert not (tmp_path / "sample").exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"content": "/skill update sample 2\nBody", "trust": "external_untrusted"},
        {"content": "/skill update sample 2\nBody", "origin": {"kind": "telegram"}},
        {"content": "Here is a draft.\n/skill create sample\nBody"},
        {"content": "/skill create sample\nBody", "trust": "external_untrusted"},
        {"content": "/skill create sample\nBody", "origin": {"kind": "telegram"}},
        {"content": [{"kind": "text", "text": "/skill create sample"}, {"kind": "file"}]},
    ],
)
def test_only_direct_owner_text_is_a_skill_submission(payload: dict[str, object]) -> None:
    from agent_core.runtime.skill_drafts import submitted_draft

    assert submitted_draft(payload) is None


@pytest.mark.parametrize(
    "header", ["/skill update sample", "/skill update sample 0", "/skill update sample latest"]
)
async def test_update_requires_explicit_base_revision(header: str) -> None:
    async with build(settings=memory_settings(), storage="memory") as app:
        run_id = await app.runs.submit(header + "\nA draft.")
        finished = await app.runs.wait_terminal(run_id)
        assert "current revision number" in (finished.final_message or "")
        assert finished.model_call_count == 0
        assert not await app.approvals.list_pending(run_id=run_id)


async def test_submission_waits_for_owner_even_with_permissive_write_policy(tmp_path: Path) -> None:
    config = tmp_path / "config"
    overlay = config / "policy" / "default.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(
        "rules:\n  external_write:\n    decision: allow\n"
        "trust_overlay:\n  external_untrusted_requires_approval: false\n"
    )
    settings = replace(
        memory_settings(),
        skill_authoring_enabled=True,
        managed_skills_root=tmp_path / "skills",
        config_dir=config,
    )
    async with build(settings=settings, storage="memory") as app:
        run = await app.runs.submit(
            "/skill create sample\n---\nname: sample\nversion: 1.0.0\n"
            "description: Review a sample.\n---\nReview it."
        )
        assert (await app.runs.get(run)).status is RunStatus.WAITING_FOR_APPROVAL
        assert not (tmp_path / "skills" / "sample").exists()


async def test_generated_draft_fits_before_live_review_and_exact_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.messages import ModelEvent, TextDeltaEvent
    from agent_core.domain.runs import Run

    name = "final-cut-highlight-reel"
    description = (
        "Edit footage into a Final Cut Pro highlight reel. Preview and revise the sequence "
        "on the editing Mac, then deliver the approved movie and editable timeline."
    )
    body = "# Edit the highlights\n\nKeep this example:\n```text\nTimeline\n```\n"
    command = f"/skill create {name}\n"
    markdown = f"---\nname: {name}\nversion: 1.0.0\ndescription: {description}\n---\n{body}"
    reply = f"Review the draft below.\n\n````text\n{command}{markdown}````\n"
    live: list[str] = []

    async def capture(_run: Run, event: ModelEvent) -> None:
        if isinstance(event, TextDeltaEvent):
            live.append(event.text)

    settings = replace(
        memory_settings(), skill_authoring_enabled=True, managed_skills_root=tmp_path
    )
    async with build(
        settings=settings,
        storage="memory",
        script=FakeModelScript(turns=[ScriptedTurn(text=reply)]),
    ) as app:
        monkeypatch.setattr(app.executor, "_on_model_event", capture)
        run_id = await app.runs.submit("Draft a Final Cut Pro highlight reel skill.")
        run = await app.runs.wait_terminal(run_id)
        reviewed = run.final_message or ""
        assert description not in reviewed
        assert "".join(live) == reviewed
        assert "Edit footage into a Final Cut Pro highlight reel." in reviewed
        submission = reviewed.split("````text\n", 1)[1].removesuffix("````\n")
        assert submission.startswith(command) and submission.endswith("---\n" + body)
        assert not await app.approvals.list_pending(run_id=run_id)
        assert not (tmp_path / name).exists()
        submitted = await app.runs.submit(submission)
        [approval] = await app.approvals.list_pending(run_id=submitted)
        await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        assert (await app.runs.wait_terminal(submitted)).status is RunStatus.COMPLETED
        assert (tmp_path / name / "SKILL.md").read_bytes() == submission.removeprefix(
            command
        ).encode()


@pytest.mark.parametrize("outcome", ["approved", "stale"])
async def test_reviewed_update_requests_exact_diff_and_preserves_package(
    tmp_path: Path, outcome: str
) -> None:
    name = "final-cut-highlight-reel"
    folder = tmp_path / name
    folder.mkdir()
    original = (
        f"---\nname: {name}\nversion: 1.0.0\ndescription: Edit a reel.\n---\n"
        "Keep the natural sound.\n"
    )
    (folder / "SKILL.md").write_text(original)
    reference = folder / "references" / "editing.md"
    reference.parent.mkdir()
    reference.write_text("Use the original takes.")
    revised = original + "Reject unstable footage before ranking shots.\n"
    command = f"/skill update {name} 1\n{revised}"
    settings = replace(
        memory_settings(), skill_authoring_enabled=True, managed_skills_root=tmp_path
    )
    async with build(settings=settings, storage="memory") as app:
        session = await app.services.sessions.create(app.principal, "general", {})
        run_id = await app.runs.submit(command, session.id)
        approvals = await app.approvals.list_pending(run_id=run_id)
        assert len(approvals) == 1
        approval = approvals[0]
        assert approval.arguments["current_revision"] == 1
        assert approval.arguments["proposed_revision"] == 2
        assert approval.arguments["file_changes"] == ["SKILL.md"]
        assert (
            "+Reject unstable footage before ranking shots." in approval.arguments["canonical_diff"]
        )
        assert (folder / "SKILL.md").read_text() == original
        concurrent = original + "Someone else edited this skill.\n"
        if outcome == "stale":
            (folder / "SKILL.md").write_text(concurrent)
        await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        finished = await app.runs.wait_terminal(run_id)
        assert finished.model_call_count == 0
        if outcome == "stale":
            assert "skill_revision_conflict" in (finished.final_message or "")
            assert "new general chat" in (finished.final_message or "")
            assert (folder / "SKILL.md").read_text() == concurrent
        else:
            assert f"{name}@2" in (finished.final_message or "")
            assert (folder / "SKILL.md").read_text() == revised
        assert reference.read_text() == "Use the original takes."


@pytest.mark.parametrize("path", ["draft", "submission"])
async def test_old_chat_cannot_offer_or_queue_a_stale_update(tmp_path: Path, path: str) -> None:
    name = "weekly-review"
    folder = tmp_path / name
    folder.mkdir()
    original = "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\nOriginal.\n"
    (folder / "SKILL.md").write_text(original)
    change = "Owner's requested change.\n"
    current = original + "An intervening edit.\n"
    command = f"/skill update {name} 1\n{original}{change}"
    fresh_command = f"/skill update {name} 2\n{current}{change}"
    settings = replace(
        memory_settings(), skill_authoring_enabled=True, managed_skills_root=tmp_path
    )
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="skill.load", arguments={"name": name, "path": "SKILL.md"}
                    )
                ]
            ),
            ScriptedTurn(text=f"```text\n{command}```\n"),
            ScriptedTurn(text=fresh_command),
        ]
    )
    async with build(settings=settings, storage="memory", script=script) as app:
        old = await app.services.sessions.create(app.principal, "general", {})
        (folder / "SKILL.md").write_text(current)
        fresh = await app.services.sessions.create(app.principal, "general", {})
        assert app.skill_catalogs.current(fresh.id).pins[0].revision == 2
        request = command if path == "submission" else "Draft an update to weekly-review."
        run_id = await app.runs.submit(request, old.id)
        run = await app.runs.get(run_id)
        assert run.status is RunStatus.COMPLETED
        reply = run.final_message or ""
        if path == "draft":
            [loaded] = [
                event.payload["result_item"]["content"]
                for event in await app.runs.events(run_id)
                if event.event_type == "tool.call.completed"
                and event.payload["name"] == "skill.load"
            ]
            assert "revision 2" in loaded[0]["text"]
            assert "An intervening edit." not in loaded[1]["text"]
        assert command not in reply
        assert "revision 1" in reply and "revision 2" in reply
        assert "new general chat" in reply
        assert not await app.approvals.list_pending(run_id=run_id)
        assert (folder / "SKILL.md").read_text() == current
        if path == "draft":
            retry = await app.runs.submit(request, fresh.id)
            fresh_draft = (await app.runs.get(retry)).final_message
            assert fresh_draft == fresh_command
            submitted = await app.runs.submit(fresh_draft, fresh.id)
            [approval] = await app.approvals.list_pending(run_id=submitted)
            assert approval.arguments["current_revision"] == 2
            await app.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
            saved = await app.runs.wait_terminal(submitted)
            assert f"{name}@3" in (saved.final_message or "")
            assert (folder / "SKILL.md").read_text() == current + change


@pytest.mark.parametrize("outcome", ["fits", "oversized", "budget", "wrong-skill", "tool-call"])
async def test_oversized_update_gets_one_validated_rewrite(tmp_path: Path, outcome: str) -> None:
    from agent_core.adapters.models.fake import FakeModelProvider
    from agent_core.domain.messages import TextPart, UserMessage
    from agent_core.domain.runs import RunLimits

    name = "weekly-review"
    folder = tmp_path / name
    folder.mkdir()
    manifest = "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\n"
    original = manifest + "Keep the original notes.\n"
    (folder / "SKILL.md").write_text(original)
    command = f"/skill update {name} 1\n"
    long_body = "x" * 10374  # 3,462 tokens under the package estimator.
    rejected = f"```text\n{command}{manifest}{long_body}\n```\n"
    revised = original + "List decisions first.\n"
    good = f"```text\n{command}{revised}```\n"
    replies = {
        "fits": ScriptedTurn(text=good),
        "budget": ScriptedTurn(text=good),
        "oversized": ScriptedTurn(text=rejected),
        "wrong-skill": ScriptedTurn(text=good.replace(command, "/skill create weekly-review\n")),
        "tool-call": ScriptedTurn(tool_calls=[ScriptedToolCall(name="skill.manage", arguments={})]),
    }
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="skill.load", arguments={"name": name, "path": "SKILL.md"}
                    )
                ]
            ),
            ScriptedTurn(text=rejected),
            replies[outcome],
        ]
    )
    settings = replace(
        memory_settings(), skill_authoring_enabled=True, managed_skills_root=tmp_path
    )
    limits = RunLimits(max_model_calls=2) if outcome == "budget" else None
    async with build(settings=settings, storage="memory", script=script, limits=limits) as app:
        session = await app.services.sessions.create(app.principal, "general", {})
        run_id = await app.runs.submit("Update weekly-review to list decisions first.", session.id)
        run = await app.runs.wait_terminal(run_id)
        assert not await app.approvals.list_pending(run_id=run_id)
        assert (folder / "SKILL.md").read_text() == original
        if outcome == "budget":
            assert run.status is RunStatus.COMPLETED
            assert run.model_call_count == 2
            assert "3462" in (run.final_message or "")
            return
        if outcome == "tool-call":
            assert run.status is RunStatus.FAILED
            assert run.failure and run.failure.error_class == "UnexpectedToolCall"
            assert run.tool_call_count == 1  # Only the original skill.load ran.
            return
        assert run.status is RunStatus.COMPLETED, run.failure
        assert run.model_call_count == 3
        provider = app.executor._model_provider
        assert isinstance(provider, FakeModelProvider)
        repair = provider.requests[-1]
        assert repair.tool_choice == "none"
        assert any(
            "3462" in part.text and "3000" in part.text and command.strip() in part.text
            for item in repair.conversation
            if isinstance(item, UserMessage) and item.trust is TrustLevel.PLATFORM
            for part in item.content
            if isinstance(part, TextPart)
        )
        if outcome == "fits":
            assert run.final_message == good
            submitted = await app.runs.submit(command + revised, session.id)
            [approval] = await app.approvals.list_pending(run_id=submitted)
            assert "+List decisions first." in approval.arguments["canonical_diff"]
        elif outcome == "wrong-skill":
            assert "/skill create" not in (run.final_message or "")
            assert "changed the skill command" in (run.final_message or "")
        else:
            assert command not in (run.final_message or "")
            assert "3462" in (run.final_message or "")
