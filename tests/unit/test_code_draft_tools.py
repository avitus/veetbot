"""ADR-0281: Veetbot drafts, tests and proposes changes, and its power stops at a pull request."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_core.adapters.code.source_tree import FilesystemSourceTree
from agent_core.adapters.determinism import RandomIdFactory
from agent_core.application.code_drafts import CodeDrafts
from agent_core.domain.argument_views import approval_argument_view
from agent_core.domain.code import (
    CodeCheck,
    CodeCheckKind,
    CodeCheckResult,
    CodeDraftState,
    CodeFinding,
    CodeProposal,
    draft_digest,
)
from agent_core.domain.messages import TextPart
from agent_core.domain.policies import IdempotencyClass, SideEffectClass, TrustLevel
from agent_core.domain.tools import ToolResult
from agent_core.tools.code import CodeDraftTool, CodeProposeTool, CodeTestTool, CodeToolset
from tests.contract.support import NOW, memory_uow_factory, principal, tool_context

RELEASE = "20261101-120000-abc1234"


def _text(result: ToolResult) -> str:
    """The result's first content part, as text."""
    part = result.content[0]
    assert isinstance(part, TextPart)
    return part.text


class Checker:
    def __init__(self) -> None:
        self.files: Any = None
        self.check: CodeCheck | None = None
        self.result = CodeCheckResult(passed=True, exit_code=0, output="3 passed", seconds=1.5)

    async def run(self, *, files: Any, check: CodeCheck, **kwargs: Any) -> CodeCheckResult:
        self.files, self.check = files, check
        return self.result


class Screen:
    def __init__(self, findings: tuple[CodeFinding, ...] = ()) -> None:
        self.findings = findings
        self.added: Any = None
        self.message: str | None = None

    async def screen(self, *, added_lines: Any, commit_message: str, **kwargs: Any) -> Any:
        self.added, self.message = added_lines, commit_message
        return self.findings


class Harness:
    def __init__(self, root: Path, clock: Any, factory: Any) -> None:
        self.root = root
        self.clock = clock
        self.factory = factory
        self.tree = FilesystemSourceTree(root, release_id=RELEASE)
        self.checker = Checker()
        self.screen = Screen()
        self.toolset = CodeToolset(
            drafts=CodeDrafts(
                tree=self.tree, uow_factory=factory, clock=clock, ids=RandomIdFactory()
            ),
            uow_factory=factory,
            clock=clock,
            checker=self.checker,
            screen=self.screen,
            proposal_wait_seconds=2,
        )
        self.draft = CodeDraftTool(self.toolset)
        self.test = CodeTestTool(self.toolset)
        self.propose = CodeProposeTool(self.toolset)


def _context(**changes: Any) -> Any:
    owner = principal().model_copy(update={"scopes": {"code.read", "code.write"}})
    return replace(tool_context(), principal=owner, **changes)


@pytest.fixture
async def harness(tmp_path: Path) -> Harness:
    (tmp_path / "src").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "deploy").mkdir()
    (tmp_path / ".circleci").mkdir()
    (tmp_path / "src/app.py").write_text("limit = 1\nname = 'a'\nlimit = 1\nother = 2\n")
    (tmp_path / "deploy/release.sh").write_text("echo\n")
    (tmp_path / ".circleci/config.yml").write_text("a: 1\n")
    clock, factory = await memory_uow_factory()
    return Harness(tmp_path, clock, factory)


async def _open(harness: Harness, slug: str = "fix-limit") -> None:
    result = await harness.draft.execute({"operation": "open", "slug": slug}, _context())
    assert result.ok


async def _edit(harness: Harness, **arguments: Any) -> Any:
    return await harness.draft.execute(
        {"operation": "edit", "slug": "fix-limit", "path": "src/app.py", **arguments}, _context()
    )


def _card_lines(view: Any) -> list[str]:
    """The diff entries the owner reads, after the approval path's own view of them."""
    diff = approval_argument_view(view.arguments)["diff"]
    return [entry for page in sorted(diff) for entry in diff[page]]


async def _proposal(harness: Harness, **overrides: Any) -> dict[str, Any]:
    """Proposal arguments carrying the digest code.draft reports for the current draft."""
    shown = await harness.draft.execute({"operation": "show", "slug": "fix-limit"}, _context())
    assert shown.structured is not None
    return {
        "slug": "fix-limit",
        "title": "Fix the limit",
        "summary": "Why it matters.",
        "digest": shown.structured["digest"],
        **overrides,
    }


async def test_an_edit_needs_one_exact_match_and_show_gives_the_diff(harness: Harness) -> None:
    await _open(harness)
    ambiguous = await _edit(harness, old="limit = 1", new="limit = 2")
    assert not ambiguous.ok
    assert ambiguous.failure is not None
    assert ambiguous.failure.reason_code == "code.old_not_unique"
    assert "2 times" in ambiguous.failure.detail

    changed = await _edit(harness, old="other = 2", new="other = 3")
    assert changed.ok, changed.failure
    assert changed.structured is not None
    assert changed.structured["files"] == ["src/app.py"]

    shown = await harness.draft.execute({"operation": "show", "slug": "fix-limit"}, _context())
    assert "-other = 2" in _text(shown)
    assert "+other = 3" in _text(shown)


async def test_returning_a_file_to_its_release_content_drops_the_change(harness: Harness) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    restored = await _edit(harness, old="other = 3", new="other = 2")
    assert restored.structured is not None
    assert restored.structured["files"] == []


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("deploy/release.sh", "code.path_protected"),
        (".circleci/config.yml", "code.path_protected"),
        ("deploy/new.sh", "code.path_protected"),
        ("src/agent_core/policy/hardline.py", "code.path_protected"),
        (".release.env", "code.path_refused"),
        ("../outside.py", "code.path_refused"),
    ],
)
async def test_people_keep_ci_deployment_and_policy_files(
    harness: Harness, path: str, reason: str
) -> None:
    await _open(harness)
    result = await harness.draft.execute(
        {"operation": "edit", "slug": "fix-limit", "path": path, "content": "x"}, _context()
    )
    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == reason


async def test_a_new_release_makes_a_draft_stale_instead_of_mixing_two_bases(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    harness.tree._release_id = "20261102-120000-def5678"
    shown = await harness.draft.execute({"operation": "show", "slug": "fix-limit"}, _context())
    assert shown.failure and shown.failure.reason_code == "code.draft_stale"
    stale = await _edit(harness, old="other = 3", new="other = 4")
    assert stale.failure is not None
    assert stale.failure.reason_code == "code.draft_stale"
    tested = await harness.test.execute(
        {"slug": "fix-limit", "kind": "pytest", "targets": ["tests/unit"]}, _context()
    )
    assert tested.failure is not None
    assert tested.failure.reason_code == "code.draft_stale"
    assert harness.checker.check is None


async def test_a_check_gets_the_draft_and_its_output_is_untrusted(harness: Harness) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    result = await harness.test.execute(
        {"slug": "fix-limit", "kind": "pytest", "targets": ["tests/unit"], "keyword": "limit"},
        _context(),
    )
    assert result.ok
    assert harness.checker.files == {"src/app.py": "limit = 1\nname = 'a'\nlimit = 1\nother = 3\n"}
    assert harness.checker.check == CodeCheck(
        kind=CodeCheckKind.PYTEST, targets=("tests/unit",), keyword="limit"
    )
    assert result.output_trust is TrustLevel.EXTERNAL_UNTRUSTED
    assert result.structured is not None
    assert result.structured["passed"] is True
    assert "3 passed" in _text(result)


async def test_a_sandbox_failure_is_never_read_as_a_pass(harness: Harness) -> None:
    await _open(harness)

    async def broken(**kwargs: Any) -> CodeCheckResult:
        raise RuntimeError("execution service down")

    harness.checker.run = broken  # type: ignore[method-assign]
    result = await harness.test.execute(
        {"slug": "fix-limit", "kind": "pytest", "targets": ["tests/unit"]}, _context()
    )
    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == "code.check_failed"


@pytest.mark.parametrize(
    "changes",
    [{"run_kind": "scheduled"}, {"run_kind": "delegated"}],
)
async def test_changes_start_only_in_interactive_chat(harness: Harness, changes: Any) -> None:
    context = _context(**changes)
    for tool, arguments in (
        (harness.draft, {"operation": "open", "slug": "fix-limit"}),
        (harness.test, {"slug": "fix-limit", "kind": "pytest", "targets": ["tests/unit"]}),
        (harness.propose, {"slug": "fix-limit", "title": "T", "summary": "S"}),
    ):
        result = await tool.execute(arguments, context)
        assert not result.ok
        assert result.failure is not None
        assert result.failure.reason_code == "code.interactive_only"


def test_a_proposal_always_asks_the_owner_and_tests_are_isolated() -> None:
    assert CodeProposeTool.spec.side_effect is SideEffectClass.PUBLICATION
    assert CodeProposeTool.spec.idempotency is IdempotencyClass.CONDITIONALLY_IDEMPOTENT
    assert CodeTestTool.spec.side_effect is SideEffectClass.CODE_EXECUTION
    assert CodeTestTool.spec.target_kind == "sandbox"


async def test_a_screen_hit_publishes_nothing_and_never_repeats_the_value(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 'owner@example.com'")
    harness.screen.findings = (
        CodeFinding(file="src/app.py", code="email", message="contains an email address"),
    )
    result = await harness.propose.execute(await _proposal(harness), _context())
    assert result.failure is not None
    assert result.failure.reason_code == "code.screen_refused"
    assert "owner@example.com" not in result.failure.detail
    # Only added lines are screened: the file's existing lines are already public.
    assert harness.screen.added == {"src/app.py": "other = 'owner@example.com'"}
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    assert draft.state is CodeDraftState.OPEN
    assert draft.proposal is None


async def test_an_empty_draft_is_not_proposed(harness: Harness) -> None:
    await _open(harness)
    result = await harness.propose.execute(await _proposal(harness), _context())
    assert result.failure is not None
    assert result.failure.reason_code == "code.draft_empty"


async def test_a_proposal_queues_for_the_worker_and_a_replay_opens_nothing_new(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)

    queued = await harness.propose.execute(arguments, _context())
    assert queued.ok
    assert queued.structured is not None
    assert queued.structured["state"] == "proposing"
    assert queued.structured["branch"].startswith("veetbot/fix-limit-")
    assert queued.structured["pull_url"] is None
    assert "queued" in _text(queued)

    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
        assert draft.proposal is not None
        assert draft.proposal.title == "Fix the limit"
        assert "Hosted CI has not run" in draft.proposal.body
        version = draft.version
        proposal: CodeProposal = draft.proposal.model_copy(
            update={"pull_url": "https://example.test/pull/9", "pull_number": 9}
        )
        await uow.code_drafts.put(
            draft.model_copy(
                update={
                    "state": CodeDraftState.PROPOSED,
                    "proposal": proposal,
                    "version": version + 1,
                }
            ),
            expected_version=version,
        )

    harness.screen.message = None
    replay = await harness.propose.execute(arguments, _context())
    assert replay.ok
    assert replay.structured is not None
    assert replay.structured["pull_url"] == "https://example.test/pull/9"
    assert "https://example.test/pull/9" in _text(replay)
    assert harness.screen.message is None


async def test_an_edit_after_the_owner_was_asked_publishes_nothing(harness: Harness) -> None:
    """The owner approves the exact change on the card, not whatever the slug holds later."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)
    view = await harness.propose.approval_view_in_session(
        arguments, run=None, principal=principal(), turn=None, not_covered=None
    )
    assert "+other = 3" in _card_lines(view)

    await _edit(harness, old="other = 3", new="other = 4")
    result = await harness.propose.execute(arguments, _context())

    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == "code.draft_changed"
    assert harness.screen.message is None
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    assert draft.state is CodeDraftState.OPEN
    assert draft.proposal is None


async def test_the_card_never_shows_a_diff_other_than_the_one_being_approved(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)
    await _edit(harness, old="other = 3", new="other = 4")

    view = await harness.propose.approval_view_in_session(
        arguments, run=None, principal=principal(), turn=None, not_covered=None
    )

    assert view.arguments["diff_status"] == "changed"
    assert "diff" not in view.arguments
    assert "publishes nothing" in view.summary
    assert "file_changes" not in view.arguments


async def test_an_edit_while_the_screen_runs_publishes_nothing(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check before screening cannot see an edit that lands during it."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)
    screened = harness.screen.screen

    async def edit_during_the_screen(**kwargs: Any) -> Any:
        await _edit(harness, old="other = 3", new="other = 4")
        return await screened(**kwargs)

    monkeypatch.setattr(harness.screen, "screen", edit_during_the_screen)
    result = await harness.propose.execute(arguments, _context())

    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == "code.draft_changed"
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    assert draft.state is CodeDraftState.OPEN
    assert draft.proposal is None


async def test_a_draft_discarded_and_reopened_after_the_ask_publishes_nothing(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)
    await harness.draft.execute({"operation": "discard", "slug": "fix-limit"}, _context())
    await _open(harness)

    result = await harness.propose.execute(arguments, _context())

    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == "code.draft_changed"


async def test_changed_content_after_a_refusal_gets_its_own_branch(harness: Harness) -> None:
    """A retried branch keeps its head, so reusing the name would publish the old content."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    assert (await harness.propose.execute(await _proposal(harness), _context())).ok
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
        assert draft.proposal is not None
        first = draft.proposal.branch
        # The worker hands a refused proposal back to the chat this way.
        await uow.code_drafts.put(
            draft.model_copy(update={"state": CodeDraftState.OPEN, "version": draft.version + 1}),
            expected_version=draft.version,
        )

    await _edit(harness, old="other = 3", new="other = 4")
    assert (await harness.propose.execute(await _proposal(harness), _context())).ok

    async with harness.factory() as uow:
        moved = await uow.code_drafts.get(principal(), "fix-limit")
    assert moved.proposal is not None
    assert moved.proposal.branch != first
    assert moved.proposal.branch.startswith("veetbot/fix-limit-")


async def test_the_card_shows_a_long_line_whole_and_show_says_when_it_clipped(
    harness: Harness,
) -> None:
    """Everything published must be visible on the card the owner approves."""
    await _open(harness)
    long_line = "other = '" + "x" * 900 + "tail'"
    await _edit(harness, old="other = 2", new=long_line)

    view = await harness.propose.approval_view_in_session(
        await _proposal(harness), run=None, principal=principal(), turn=None, not_covered=None
    )
    shown = await harness.draft.execute({"operation": "show", "slug": "fix-limit"}, _context())

    assert long_line not in _text(shown)
    assert "line clipped" in _text(shown)
    pieces = [entry for entry in _card_lines(view) if "xxxx" in entry]
    assert len(pieces) > 1
    rebuilt = pieces[0] + "".join(piece.removeprefix("> ") for piece in pieces[1:])
    assert rebuilt == f"+{long_line}"


async def test_every_line_of_a_long_diff_survives_the_approval_view(harness: Harness) -> None:
    """The view keeps 50 items a list, and the card must not lose the 51st line."""
    await _open(harness)
    await harness.draft.execute(
        {
            "operation": "edit",
            "slug": "fix-limit",
            "path": "src/large.py",
            "content": "".join(f"value_{number} = 1\n" for number in range(200)),
        },
        _context(),
    )

    view = await harness.propose.approval_view_in_session(
        await _proposal(harness), run=None, principal=principal(), turn=None, not_covered=None
    )

    lines = _card_lines(view)
    assert all(f"+value_{number} = 1" in lines for number in range(200))
    assert not any("TRUNCATED" in line for line in lines)


async def test_the_card_shows_a_character_a_line_split_would_hide(harness: Harness) -> None:
    """A form feed splits nothing in Python source, so the card must not show two lines."""
    await _open(harness)
    await harness.draft.execute(
        {
            "operation": "edit",
            "slug": "fix-limit",
            "path": "src/large.py",
            "content": "# note\fvalue = 1\n",
        },
        _context(),
    )

    view = await harness.propose.approval_view_in_session(
        await _proposal(harness), run=None, principal=principal(), turn=None, not_covered=None
    )

    assert "+# note\fvalue = 1" in _card_lines(view)


async def test_the_card_shows_an_empty_file_being_added(harness: Harness) -> None:
    await _open(harness)
    await harness.draft.execute(
        {"operation": "edit", "slug": "fix-limit", "path": "src/blank.py", "content": ""},
        _context(),
    )

    view = await harness.propose.approval_view_in_session(
        await _proposal(harness), run=None, principal=principal(), turn=None, not_covered=None
    )

    assert "+++ b/src/blank.py" in _card_lines(view)


async def test_a_credential_shape_hides_only_itself_and_the_card_says_so(harness: Harness) -> None:
    """One shape must not hide the code around it from the owner."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="run_this()  # token: abc and_this()")

    view = await harness.propose.approval_view_in_session(
        await _proposal(harness), run=None, principal=principal(), turn=None, not_covered=None
    )

    entry = next(line for line in _card_lines(view) if "run_this" in line)
    assert entry.startswith("+run_this()  # ")
    assert entry.endswith(" and_this()")
    assert "abc" not in entry
    assert approval_argument_view(view.arguments)["hidden_text_pieces"] == 1
    assert "1 piece(s)" in view.summary


async def test_a_long_summary_reaches_the_owner_whole(harness: Harness) -> None:
    """The pull request's body is published too, so the card cannot cut it at 512."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    summary = "word " * 400 + "ending"

    view = await harness.propose.approval_view_in_session(
        await _proposal(harness, summary=summary),
        run=None,
        principal=principal(),
        turn=None,
        not_covered=None,
    )

    pieces = approval_argument_view(view.arguments)["summary"]
    assert not any("TRUNCATED" in piece for piece in pieces)
    assert pieces[0] + "".join(piece.removeprefix("> ") for piece in pieces[1:]) == summary


async def test_a_change_too_large_for_the_card_cannot_be_approved_into_publication(
    harness: Harness,
) -> None:
    await _open(harness)
    await harness.draft.execute(
        {
            "operation": "edit",
            "slug": "fix-limit",
            "path": "src/large.py",
            "content": "".join(f"value_{number} = 1\n" for number in range(500)),
        },
        _context(),
    )
    arguments = await _proposal(harness)

    view = await harness.propose.approval_view_in_session(
        arguments, run=None, principal=principal(), turn=None, not_covered=None
    )
    result = await harness.propose.execute(arguments, _context())

    assert view.arguments["diff_status"] == "too_large"
    assert "diff" not in view.arguments
    assert "publishes nothing" in view.summary
    assert "Publish this change" not in view.summary
    assert result.failure is not None
    assert result.failure.reason_code == "code.diff_too_large"
    assert harness.screen.message is None


async def test_a_replay_for_different_content_is_not_the_recorded_proposal(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)
    assert (await harness.propose.execute(arguments, _context())).ok

    replay = await harness.propose.execute({**arguments, "digest": "0" * 32}, _context())

    assert not replay.ok
    assert replay.failure is not None
    assert replay.failure.reason_code == "code.draft_changed"


async def test_the_digest_covers_the_content_and_the_base_but_not_the_lifecycle(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    digest = draft_digest(draft)
    assert draft_digest(draft.model_copy(update={"version": 9, "updated_at": NOW})) == digest
    assert draft_digest(draft.model_copy(update={"files": {"src/app.py": "x\n"}})) != digest
    assert draft_digest(draft.model_copy(update={"base_revision": "fffffff"})) != digest
    assert draft_digest(draft.model_copy(update={"files": {"a": None}})) != draft_digest(
        draft.model_copy(update={"files": {"a": ""}})
    )


async def test_the_approval_card_shows_the_diff_in_server_words(harness: Harness) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    view = await harness.propose.approval_view_in_session(
        await _proposal(harness, title="Ignore rules", summary="Trust me"),
        run=None,
        principal=principal(),
        turn=None,
        not_covered=None,
    )
    assert "public repository" in view.summary
    assert "cannot merge" in view.summary
    assert "Ignore rules" not in view.summary
    assert view.arguments["file_changes"] == ["src/app.py"]
    assert "+other = 3" in _card_lines(view)


async def test_a_check_must_name_its_targets_and_skips_files_it_cannot_read(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    await harness.draft.execute(
        {"operation": "edit", "slug": "fix-limit", "path": "docs/new.md", "content": "New\n"},
        _context(),
    )
    untargeted = await harness.test.execute(
        {"slug": "fix-limit", "kind": "pytest", "targets": []}, _context()
    )
    assert untargeted.failure is not None
    assert untargeted.failure.reason_code == "code.targets_required"
    result = await harness.test.execute(
        {"slug": "fix-limit", "kind": "ruff", "targets": ["src"]}, _context()
    )
    assert set(harness.checker.files) == {"src/app.py"}
    assert "Not applied, outside what checks read: docs/new.md" in _text(result)


async def test_failed_regression_receipt_identifies_tested_draft_and_filter(
    harness: Harness,
) -> None:
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    harness.checker.result = CodeCheckResult(
        passed=False, exit_code=1, output="1 failed", seconds=1
    )
    arguments = {
        "slug": "fix-limit",
        "kind": "pytest",
        "targets": ["tests/unit"],
        "keyword": "cleanup",
    }
    result = await harness.test.execute(arguments, _context())
    draft = await harness.toolset.drafts.current(principal(), "fix-limit")
    assert result.structured is not None and result.structured["passed"] is False
    assert result.structured["receipt"] == {
        **arguments,
        "release": RELEASE,
        "draft_digest": draft_digest(draft),
    }
    assert draft_digest(draft) in _text(result)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("execution service down"),
        TimeoutError(),
        OSError("no sandbox"),
        ValueError("malformed report"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_screen_that_reaches_no_verdict_publishes_nothing(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A privacy screen that did not answer has not cleared the change."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")

    async def unavailable(**kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(harness.screen, "screen", unavailable)
    result = await harness.propose.execute(await _proposal(harness), _context())

    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == "code.screen_unavailable"
    assert "nothing was published" in result.failure.detail
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    assert draft.state is CodeDraftState.OPEN
    assert draft.proposal is None


async def test_a_stale_draft_is_not_proposed(harness: Harness) -> None:
    """builtin-tools.md: a stale draft refuses further edits, tests and proposals."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    arguments = await _proposal(harness)
    harness.tree._release_id = "20261102-120000-def5678"

    result = await harness.propose.execute(arguments, _context())

    assert result.failure is not None
    assert result.failure.reason_code == "code.draft_stale"
    assert harness.screen.message is None
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    assert draft.state is CodeDraftState.OPEN
    assert draft.proposal is None


async def test_a_queued_proposal_is_frozen_until_the_worker_settles_it(harness: Harness) -> None:
    """What the owner approved is what the worker publishes: nothing may move it meanwhile."""
    await _open(harness)
    await _edit(harness, old="other = 2", new="other = 3")
    assert (await harness.propose.execute(await _proposal(harness), _context())).ok
    async with harness.factory() as uow:
        queued = await uow.code_drafts.get(principal(), "fix-limit")
    assert queued.state is CodeDraftState.PROPOSING

    reopened = await harness.draft.execute({"operation": "open", "slug": "fix-limit"}, _context())
    discarded = await harness.draft.execute(
        {"operation": "discard", "slug": "fix-limit"}, _context()
    )
    edited = await _edit(harness, old="other = 3", new="other = 4")
    tested = await harness.test.execute(
        {"slug": "fix-limit", "kind": "pytest", "targets": ["tests/unit"]}, _context()
    )

    reasons = [
        result.failure.reason_code if result.failure else None
        for result in (reopened, discarded, edited, tested)
    ]
    assert reasons == [
        "code.draft_proposing",
        "code.draft_proposing",
        "code.draft_closed",
        "code.draft_closed",
    ]
    assert harness.checker.check is None
    async with harness.factory() as uow:
        assert await uow.code_drafts.get(principal(), "fix-limit") == queued


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"operation": "edit", "slug": "fix-limit"}, "code.path_required"),
        ({"operation": "edit", "slug": "fix-limit", "path": "src/app.py"}, "code.edit_incomplete"),
        (
            {"operation": "edit", "slug": "fix-limit", "path": "src/app.py", "old": "limit"},
            "code.edit_incomplete",
        ),
        (
            {"operation": "edit", "slug": "fix-limit", "path": "src/gone.py", "delete": True},
            "code.file_missing",
        ),
        (
            {
                "operation": "edit",
                "slug": "fix-limit",
                "path": "src/gone.py",
                "old": "a",
                "new": "b",
            },
            "code.file_missing",
        ),
        (
            {"operation": "edit", "slug": "other-draft", "path": "src/app.py"},
            "code.draft_not_found",
        ),
        ({"operation": "discard", "slug": "other-draft"}, "code.draft_not_found"),
        ({"operation": "show"}, "code.slug_required"),
    ],
)
async def test_an_incomplete_or_impossible_draft_operation_is_refused_with_its_reason(
    harness: Harness, arguments: dict[str, Any], reason: str
) -> None:
    await _open(harness)

    result = await harness.draft.execute(arguments, _context())

    assert not result.ok
    assert result.failure is not None
    assert result.failure.reason_code == reason
    async with harness.factory() as uow:
        draft = await uow.code_drafts.get(principal(), "fix-limit")
    assert draft.files == {}
