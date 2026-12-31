"""A reviewed action can require its selected branch to still hold."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
from agent_core.config import load_config_document, load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import (
    BrowserConditionResult,
    BrowserObservation,
    BrowserTextCoverage,
)
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe, BrowserWorkflowStep
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from agent_core.runtime.browser_workflows import _branch_still_matches, _definition
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_workflow_branches import branch_catalog
from tests.unit.test_browser_workflow_row_branches import row_branch_catalog
from tests.unit.test_browser_workflow_target_discovery import WindowProvider
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment

ACCOUNT = {
    "evidence": {"kind": "text", "text": "Account A"},
    "failure_evidence": {"kind": "text", "text": "Account B"},
    "timeout_ms": 0,
}


def test_observe_destination_recheck_binds_only_when_enabled() -> None:
    recipe = branch_catalog()["recipes"][0]
    recipe["steps"][0]["postcondition"] = ACCOUNT
    read = recipe["steps"][1]
    legacy = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    read["recheck_destination"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == legacy
    read["recheck_destination"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != legacy


@pytest.mark.parametrize("value", [1, 0, None, "true", []])
def test_observe_destination_recheck_is_strict(value: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({"kind": "observe", "recheck_destination": value})


@pytest.mark.parametrize("mode", ["plain", "typed", "bypass", "unreachable", "intervening"])
def test_observe_destination_needs_verified_navigation_on_every_path(mode: str) -> None:
    recipe = branch_catalog()["recipes"][0]
    steps = recipe["steps"]
    navigation = deepcopy(steps[0])
    navigation["postcondition"] = deepcopy(ACCOUNT)
    steps[1]["branches"] = {"satisfied": 2, "failed": 4}
    steps[2:] = [navigation, {"kind": "observe"}]
    if mode == "plain":
        del navigation["postcondition"]
    elif mode == "typed":
        navigation["postcondition"]["evidence"] = {
            "kind": "row",
            "collection_kind": "table",
            "fields": [{"name": "item", "column": 0, "type": "string", "value": "Ready"}],
        }
    elif mode == "bypass":
        steps[1]["branches"]["failed"] = 3
    elif mode == "unreachable":
        steps[1]["branches"]["satisfied"] = 4
    else:
        steps.insert(3, {"kind": "observe"})
    BrowserWorkflowRecipe.model_validate(recipe)
    steps[-1]["recheck_destination"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)


@pytest.mark.parametrize(
    "marker,status",
    [
        ("Account A", "verified"),
        ("Account B", "observed_failure"),
        ("Missing", "unverified"),
        ("Account A\nAccount B", "unverified"),
        ("Account A\nAccount A", "unverified"),
        ("clipped", "unverified"),
        ("clipped_footer", "verified"),
        ("no_coverage", "unverified"),
    ],
)
@pytest.mark.parametrize("mode", ["branch", "wait", "plain"])
async def test_destination_checked_before_completing_or_branching(
    monkeypatch: pytest.MonkeyPatch, marker: str, status: str, mode: str
) -> None:
    catalog = branch_catalog()
    steps = catalog["recipes"][0]["steps"]
    steps[0]["postcondition"] = ACCOUNT
    steps[1]["recheck_destination"] = True
    if mode != "branch":
        steps.pop()
        del steps[1]["branches"]
    if mode == "plain":
        del steps[1]["postcondition"]
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )

    class Provider(WindowProvider):
        def _observation(self, url: str) -> BrowserObservation:
            deciding = self.observation_count == 2
            account = marker if deciding else "Account A"
            if marker in {"clipped", "clipped_footer", "no_coverage"}:
                account = "Account A"
            # Only the last line may be a partial message at the capture limit.
            text = f"Report ready\n{account}"
            if marker == "clipped_footer":
                text += "\nOther content"
            coverage = BrowserTextCoverage(
                scanned_nodes=2,
                scanned_text_characters=len(text),
                text_limit_reached=deciding and marker in {"clipped", "clipped_footer"},
            )
            return (
                super()
                ._observation(url)
                .model_copy(
                    update={
                        "text": text,
                        "text_coverage": None if deciding and marker == "no_coverage" else coverage,
                    }
                )
            )

    provider = Provider()
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported current evidence.")]),
        enabled_tools=["browser.navigate", "browser.observe", "browser.act"],
        browser_provider_override=provider,
    ) as app:
        await seed_browser_authority(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit("Read my saved report.", session.id)
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        assert state["status"] == status
        assert state["completed_steps"] == 1 + int(status == "verified")
        assert ("last_branch" in state) == (mode == "branch" and status == "verified")
    assert provider.observation_count == 2
    assert not provider.actions


def test_branch_recheck_binds_only_when_enabled() -> None:
    recipe = branch_catalog()["recipes"][0]
    original = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    action = recipe["steps"][2]
    action["recheck_branch"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == original
    action["recheck_branch"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != original


@pytest.mark.parametrize("value", [None, 0, 1, "true", []])
def test_branch_recheck_is_strict(value: Any) -> None:
    steps = branch_catalog()["recipes"][0]["steps"]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**steps[2], "recheck_branch": value})


@pytest.mark.parametrize("index", [0, 1])
def test_branch_recheck_rejects_reads(index: int) -> None:
    step = branch_catalog()["recipes"][0]["steps"][index]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "recheck_branch": False})


@pytest.mark.parametrize("mode", ["plain", "extract", "typed", "fallthrough", "unreachable"])
def test_all_paths_must_branch_on_evidence_in_the_target_window(mode: str) -> None:
    recipe = branch_catalog()["recipes"][0]
    if mode == "plain":
        recipe = deepcopy(CATALOG["recipes"][0])
    elif mode == "extract":
        recipe = row_branch_catalog(action=True)["recipes"][0]
    elif mode == "typed":
        recipe["steps"][1]["postcondition"]["evidence"] = {
            "kind": "row",
            "collection_kind": "table",
            "fields": [{"name": "item", "column": 0, "type": "string", "value": "Ready"}],
        }
    elif mode == "fallthrough":
        recipe["steps"].insert(2, {"kind": "observe"})
    else:
        recipe["steps"][1]["branches"]["failed"] = 3
    BrowserWorkflowRecipe.model_validate(recipe)
    recipe["steps"][-1]["recheck_branch"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)


@pytest.mark.parametrize(
    "branch",
    [
        None,
        {},
        {"step": True, "status": "failed", "next_step": 2},
        {"step": -1, "status": "failed", "next_step": 2},
        {"step": 0, "status": "failed", "next_step": 2},
        {"step": 1, "status": "failed", "next_step": 3},
        {"step": 1, "status": "failed", "next_step": 2.0},
        {"step": 1, "status": "not_observed", "next_step": 2},
        {"step": 1, "status": "satisfied", "next_step": 2},
    ],
)
def test_inconsistent_checkpoint_cannot_confirm_the_action(branch: object) -> None:
    document = branch_catalog()["recipes"][0]
    document["steps"][2]["recheck_branch"] = True
    recipe = BrowserWorkflowRecipe.model_validate(document)
    for text in ("Report ready", "Report closed", "Pending"):
        observed = BrowserObservation(
            revision="current",
            title="Report",
            url="https://example.org/account",
            text=text,
            elements=(),
            text_coverage=BrowserTextCoverage(scanned_nodes=1, scanned_text_characters=len(text)),
        )
        assert not _branch_still_matches(recipe, 2, branch, observed)


@pytest.mark.parametrize(
    "mode,accepted,windows",
    [
        ("legacy", True, 2),
        ("unchanged", True, 2),
        ("changed", False, 2),
        ("changed_first", False, 1),
        ("missing", False, 2),
        ("conflict", False, 2),
        ("duplicate", False, 2),
        ("clipped", False, 2),
        ("no_coverage", False, 2),
        ("forged", False, 2),
        ("shared_changed", False, 2),
        ("precondition", False, 2),
        ("second_source", True, 2),
        ("fourth", True, 4),
        ("destination_held", True, 2),
        ("destination_first", False, 1),
        ("destination_later", False, 2),
    ],
)
async def test_action_requires_the_selected_outcome_in_each_window(
    monkeypatch: pytest.MonkeyPatch, mode: str, accepted: bool, windows: int
) -> None:
    catalog = branch_catalog()
    steps = catalog["recipes"][0]["steps"]
    action = steps[2]
    action["recheck_branch"] = mode != "legacy"
    destination = mode.startswith("destination_")
    if destination:
        steps[0]["postcondition"] = ACCOUNT
        steps[1]["recheck_destination"] = True
    if mode == "shared_changed":
        steps[1]["branches"]["satisfied"] = 2
    if mode == "precondition":
        action["precondition"] = {
            "evidence": {"kind": "location", "url": "https://example.org/account"},
            "timeout_ms": 0,
        }
        action["recheck_precondition"] = True
    if mode == "second_source":
        steps.insert(2, deepcopy(steps[1]))
        steps[2]["branches"] = {"satisfied": 4, "failed": 3}
        steps[2]["postcondition"]["failure_evidence"]["text"] = "Other report closed"
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )

    class Provider(WindowProvider):
        def _observation(self, url: str) -> BrowserObservation:
            marker = "Report closed"
            if mode == "second_source" and self.observation_count >= 2:
                marker = "Other report closed"
            if mode == "changed_first" and self.observation_count >= 2:
                marker = "Report ready"
            if self.window and mode != "second_source":
                marker = {
                    "missing": "Pending",
                    "conflict": "Report ready\nReport closed",
                    "duplicate": "Report closed\nReport closed",
                    "unchanged": "Report closed",
                    "fourth": "Report closed",
                    "clipped": "Report closed",
                    "no_coverage": "Report closed",
                }.get(mode, "Report ready")
            if destination:
                changed = (mode == "destination_first" and self.observation_count == 3) or (
                    mode == "destination_later" and self.window > 0
                )
                marker = ("Account B" if changed else "Account A") + "\nReport closed"
            if self.actions:
                marker = "Report ready"
            updates: dict[str, Any] = {
                "text": marker,
                "text_coverage": None
                if self.window and mode == "no_coverage"
                else BrowserTextCoverage(
                    scanned_nodes=1,
                    scanned_text_characters=len(marker),
                    text_limit_reached=bool(self.window and mode == "clipped"),
                ),
            }
            if self.window and mode == "forged":
                updates["condition"] = BrowserConditionResult(
                    status="failed", observations=1, elapsed_ms=0
                )
            return super()._observation(url).model_copy(update=updates)

    provider = Provider(target_window=3 if mode == "fourth" else 1)
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported current evidence.")]),
        enabled_tools=["browser.navigate", "browser.observe", "browser.act"],
        browser_provider_override=provider,
    ) as app:
        await seed_browser_authority(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit("Read my saved report.", session.id)
        approvals = await app.approvals.list_pending(run_id=run_id)
        assert len(approvals) == int(accepted)
        assert not provider.actions
        if approvals:
            await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        index = len(steps) - 1
        assert state["last_branch"] == {"step": index - 1, "status": "failed", "next_step": index}
        assert state["status"] == ("verified" if accepted else "unverified")
        assert state["target_search"] == {"step": index, "windows": windows}
        assert state["completed_steps"] == state["next_step"] == index + int(accepted)
        assert saved.working_state["browser_workflow_report_only"]
    assert provider.observation_count == index + int(mode == "precondition") + int(destination)
    assert len(provider.expansions) == windows - 1
    assert len(provider.actions) == int(accepted)
