"""The operator reviews a flagged belief from the CLI with the same outcomes as the clients."""

from __future__ import annotations

import json
from uuid import UUID

import pytest
from typer.testing import CliRunner

from agent_core.cli import main as cli_main
from agent_core.cli.main import app
from agent_core.domain.errors import ConflictError, NotFoundError
from tests.contract.memory_fixtures import memory


def test_memory_review_takes_one_outcome_and_prints_the_reviewed_belief(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    belief = memory().model_copy(update={"flagged_for_review": True})
    seen: list[tuple[UUID, str, str | None]] = []

    async def fake_review(belief_id: UUID, outcome: str, replacement: str | None) -> object:
        seen.append((belief_id, outcome, replacement))
        return belief.model_copy(update={"flagged_for_review": False})

    monkeypatch.setattr(cli_main, "_memory_review", fake_review)
    runner = CliRunner()
    reviewed = runner.invoke(app, ["memory", "review", str(belief.id), "--outcome", "dismiss"])
    assert reviewed.exit_code == 0, reviewed.output
    assert json.loads(reviewed.stdout)["flagged_for_review"] is False
    assert seen == [(belief.id, "dismiss", None)]
    # ADR-0224: changed supersedes with the operator's wording, and only with it.
    refused = runner.invoke(app, ["memory", "review", str(belief.id), "--outcome", "changed"])
    assert refused.exit_code == 2
    stray = runner.invoke(
        app,
        ["memory", "review", str(belief.id), "--outcome", "dismiss", "--replacement", "New."],
    )
    assert stray.exit_code == 2
    changed = runner.invoke(
        app,
        ["memory", "review", str(belief.id), "--outcome", "changed", "--replacement", "New."],
    )
    assert changed.exit_code == 0, changed.output
    assert seen[-1] == (belief.id, "changed", "New.")
    # ADR-0247: confirm carries no text and reaches the same governed write.
    confirmed = runner.invoke(app, ["memory", "review", str(belief.id), "--outcome", "confirm"])
    assert confirmed.exit_code == 0, confirmed.output
    assert seen[-1][:2] == (belief.id, "confirm") and seen[-1][2] is None
    with_text = runner.invoke(
        app,
        ["memory", "review", str(belief.id), "--outcome", "confirm", "--replacement", "New."],
    )
    assert with_text.exit_code == 2


def test_knowledge_retry_queues_the_upload_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-0284: a failed upload goes back to pending with a fresh attempt count."""
    from uuid import UUID

    seen: list[UUID] = []

    async def fake_retry(artifact_id: UUID) -> dict[str, str]:
        seen.append(artifact_id)
        return {"artifact_id": str(artifact_id), "name": "manual.pdf", "auto_ingest": "pending"}

    monkeypatch.setattr(cli_main, "_knowledge_retry", fake_retry)
    runner = CliRunner()
    result = runner.invoke(app, ["knowledge", "retry", str(UUID(int=7))])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["auto_ingest"] == "pending"
    assert seen == [UUID(int=7)]

    async def refuse_retry(artifact_id: UUID) -> dict[str, str]:
        raise ValueError("the upload is already in knowledge")

    monkeypatch.setattr(cli_main, "_knowledge_retry", refuse_retry)
    refused = runner.invoke(app, ["knowledge", "retry", str(UUID(int=7))])
    assert refused.exit_code == 1
    assert "already in knowledge" in refused.output


def test_memory_merge_possessions_reports_by_default_and_writes_on_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0283: the dry run is the default; --confirm writes the repair."""
    from agent_core.domain.memory import PossessionMerge

    seen: list[bool] = []

    async def fake_merge(confirm: bool) -> PossessionMerge:
        seen.append(confirm)
        return PossessionMerge(
            groups_examined=1,
            beliefs_merged=2,
            promoted=1,
            placeholders_retired=1,
            dry_run=not confirm,
        )

    monkeypatch.setattr(cli_main, "_memory_merge_possessions", fake_merge)
    runner = CliRunner()
    dry = runner.invoke(app, ["memory", "merge-possessions"])
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.stdout) == {
        "groups_examined": 1,
        "beliefs_merged": 2,
        "promoted": 1,
        "placeholders_retired": 1,
        "dry_run": True,
    }
    committed = runner.invoke(app, ["memory", "merge-possessions", "--confirm"])
    assert committed.exit_code == 0, committed.output
    assert json.loads(committed.stdout)["dry_run"] is False
    assert seen == [False, True]


def test_memory_reconcile_conflicts_reports_by_default_and_writes_on_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0248: the dry run is the default; --confirm writes the repair."""
    from agent_core.domain.memory import ConflictReconciliation

    seen: list[bool] = []

    async def fake_reconcile(confirm: bool) -> ConflictReconciliation:
        seen.append(confirm)
        return ConflictReconciliation(
            pairs_examined=7, pairs_cleared=5, flags_cleared=3, dry_run=not confirm
        )

    monkeypatch.setattr(cli_main, "_memory_reconcile_conflicts", fake_reconcile)
    runner = CliRunner()
    dry = runner.invoke(app, ["memory", "reconcile-conflicts"])
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.stdout) == {
        "pairs_examined": 7,
        "pairs_cleared": 5,
        "flags_cleared": 3,
        "dry_run": True,
    }
    committed = runner.invoke(app, ["memory", "reconcile-conflicts", "--confirm"])
    assert committed.exit_code == 0, committed.output
    assert json.loads(committed.stdout)["dry_run"] is False
    assert seen == [False, True]


@pytest.mark.parametrize(
    "refusal",
    [
        NotFoundError("memory not found"),
        ConflictError(
            "a correction already superseded this memory", reason="memory.already_superseded"
        ),
    ],
)
def test_a_refused_review_prints_its_reason_and_exits_unsuccessfully(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    """ADR-0247: a belief confirm refuses is a one-line refusal, not a traceback."""

    async def refuse(belief_id: UUID, outcome: str, replacement: str | None) -> object:
        del belief_id, outcome, replacement
        raise refusal

    monkeypatch.setattr(cli_main, "_memory_review", refuse)
    result = CliRunner().invoke(
        app, ["memory", "review", str(UUID(int=501)), "--outcome", "confirm"]
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert str(refusal) in result.output
