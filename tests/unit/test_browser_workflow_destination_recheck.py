"""Later target windows need positive evidence in their own capture."""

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
from tests.unit.test_browser_workflow_navigation import navigation_catalog
from tests.unit.test_browser_workflow_target_discovery import WindowProvider
from tests.unit.test_config import base_environment


def recheck_catalog() -> dict[str, Any]:
    catalog = navigation_catalog()
    catalog["recipes"][0]["steps"][1]["recheck_destination"] = True
    return catalog


def completion_catalog(route: str) -> dict[str, Any]:
    catalog = recheck_catalog()
    if route == "branch":
        steps = catalog["recipes"][0]["steps"]
        steps[1:] = branch_catalog()["recipes"][0]["steps"][1:]
        steps[1]["recheck_destination"] = True
        steps[2]["recheck_branch"] = True
    catalog["recipes"][0]["steps"][-1]["recheck_destination_on_completion"] = True
    return catalog


def shared_action_catalog() -> dict[str, Any]:
    """Two guarded branches lead to one action, each under a different account."""
    catalog = completion_catalog("branch")
    steps = catalog["recipes"][0]["steps"]
    steps[1]["branches"] = {"satisfied": 2, "failed": 4}
    steps[2:] = completion_catalog("branch")["recipes"][0]["steps"]
    steps[2]["postcondition"]["evidence"]["text"] = "Second account"
    steps[3]["branches"] = {"satisfied": 5, "failed": 4}
    return catalog


def target_condition(recipe: dict[str, Any], check: str) -> dict[str, Any]:
    """Exercise the same predicate as a destination or a separate action requirement."""
    navigation, action = recipe["steps"]
    condition: dict[str, Any] = navigation["postcondition"]
    if check == "precondition":
        del action["recheck_destination"]
        action["precondition"] = navigation.pop("postcondition")
        action["recheck_precondition"] = True
    return condition


def test_reviewed_action_accepts_explicit_destination_recheck() -> None:
    recipe = BrowserWorkflowRecipe.model_validate(recheck_catalog()["recipes"][0])
    assert recipe.steps[1].recheck_destination


def test_completion_destination_binds_only_enabled_actions() -> None:
    recipe = recheck_catalog()["recipes"][0]
    navigation, action = recipe["steps"]
    legacy = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    action["recheck_destination_on_completion"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == legacy
    action["recheck_destination_on_completion"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != legacy
    del action["recheck_destination"]
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)
    for step in (navigation, {"kind": "observe"}):
        with pytest.raises(ValidationError):
            BrowserWorkflowStep.model_validate({**step, "recheck_destination_on_completion": False})


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_completion_destination_is_strict(value: object) -> None:
    action = recheck_catalog()["recipes"][0]["steps"][1]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**action, "recheck_destination_on_completion": value})


def test_completion_destination_rejects_a_jump_past_navigation() -> None:
    recipe = branch_catalog()["recipes"][0]
    steps = recipe["steps"]
    steps[1]["branches"] = {"satisfied": 2, "failed": 3}
    steps[2:] = recheck_catalog()["recipes"][0]["steps"]
    BrowserWorkflowRecipe.model_validate(recipe)
    steps[3]["recheck_destination_on_completion"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)


def test_completion_destination_requires_every_incoming_branch_to_check_its_account() -> None:
    recipe = shared_action_catalog()["recipes"][0]
    steps = recipe["steps"]
    BrowserWorkflowRecipe.model_validate(recipe)
    for index, key in (
        (1, "recheck_destination"),
        (3, "recheck_destination"),
        (4, "recheck_branch"),
    ):
        steps[index][key] = False
        with pytest.raises(ValidationError):
            BrowserWorkflowRecipe.model_validate(recipe)
        steps[index][key] = True


@pytest.mark.parametrize(
    "branch,accepted",
    [
        ({"step": 3, "status": "failed", "next_step": 4}, True),
        ({"step": 1, "status": "failed", "next_step": 4}, False),
        ({"step": 3, "status": "satisfied", "next_step": 4}, False),
        ({"step": 3, "status": "failed", "next_step": 5}, False),
        (None, False),
    ],
)
def test_completion_destination_uses_only_the_selected_route(
    branch: object, accepted: bool
) -> None:
    recipe = BrowserWorkflowRecipe.model_validate(shared_action_catalog()["recipes"][0])
    text = "Second account\nReport ready"
    receipt = BrowserObservation(
        revision="current",
        title="Report",
        url="https://example.org/account",
        text=text,
        elements=(),
        text_coverage=BrowserTextCoverage(scanned_nodes=2, scanned_text_characters=len(text)),
    )
    assert _branch_still_matches(recipe, 4, branch, receipt, after_action=True) is accepted
    assert not _branch_still_matches(recipe, 4, branch, receipt)


@pytest.mark.parametrize("value", [1, "true", None])
def test_recheck_is_a_strict_boolean(value: object) -> None:
    step = recheck_catalog()["recipes"][0]["steps"][1]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "recheck_destination": value})


def test_recheck_is_bound_to_a_conditioned_navigation_and_action() -> None:
    catalog = recheck_catalog()["recipes"][0]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**catalog["steps"][0], "recheck_destination": True})
    del catalog["steps"][0]["postcondition"]
    with pytest.raises(ValidationError, match="conditioned navigation"):
        BrowserWorkflowRecipe.model_validate(catalog)


def test_recheck_preserves_legacy_identity_and_binds_opt_in() -> None:
    document = navigation_catalog()["recipes"][0]
    legacy = _definition(BrowserWorkflowRecipe.model_validate(document))
    # Checkpoints created before ADR-0350 carry this digest for the default recipe.
    assert legacy == "3c1b0ccca2c15a50300cf6e135e989df877223a3eb20ca0cc597f11c90e636aa"
    document["steps"][1]["recheck_destination"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) == legacy
    document["steps"][1]["recheck_destination"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) != legacy


@pytest.mark.parametrize("check", ["destination", "precondition"])
@pytest.mark.parametrize(
    ("mode", "expected", "windows"),
    [
        ("ready", "verified", 2),
        ("location", "verified", 2),
        ("truncated_url", "unverified", 2),
        ("truncated_url_fourbytes", "unverified", 2),
        ("region", "verified", 2),
        ("control", "verified", 2),
        ("duplicate_control", "unverified", 2),
        ("disabled_control", "unverified", 2),
        ("truncated_text", "unverified", 2),
        ("missing_coverage", "unverified", 2),
        ("missing_failure_coverage", "unverified", 2),
        ("truncated_region", "unverified", 2),
        ("foreign", "unverified", 2),
        ("missing", "unverified", 2),
        ("failure", "observed_failure", 2),
        ("conflict", "unverified", 2),
        ("forged_condition", "unverified", 2),
        ("fourth", "verified", 4),
        ("exhausted", "target_not_observed", 4),
    ],
)
async def test_each_control_window_reproves_the_destination_before_approval(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: str, windows: int, check: str
) -> None:
    from agent_core.domain.browser import (
        BrowserElement,
        BrowserRegionCoverage,
        BrowserSemanticRegion,
        BrowserTextCoverage,
    )

    catalog = recheck_catalog()
    condition = target_condition(catalog["recipes"][0], check)
    clipped_url = mode.startswith("truncated_url")
    if clipped_url and check == "precondition":
        # The first target window is already projected. A URL at the clipping
        # boundary cannot justify even one continuation after the preliminary wait.
        windows = 1
    prefix_length = 4093 if mode == "truncated_url_fourbytes" else 4095
    url_prefix = "https://example.org/" + "x" * (prefix_length - len("https://example.org/"))
    if clipped_url or mode in {"location", "missing_failure_coverage"}:
        condition["evidence"] = {
            "kind": "location",
            "url": url_prefix if clipped_url else "https://example.org/account",
        }
    elif mode in {"region", "truncated_region"}:
        condition["evidence"] = {"kind": "region", "region_kind": "status", "text": "Account ready"}
    elif mode in {"control", "duplicate_control", "disabled_control"}:
        del condition["evidence"]
        condition.update(role="button", name="Ready", disabled=False)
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
            text = "Report ready" if self.actions else "Account ready"
            if self.window and not self.actions:
                text = {
                    "missing": "Pending",
                    "failure": "Account unavailable",
                    "conflict": "Account ready\nAccount unavailable",
                    "forged_condition": "Pending",
                }.get(mode, text)
            result = (
                super()
                ._observation(url)
                .model_copy(
                    update={
                        "text": text,
                        "text_coverage": BrowserTextCoverage(
                            scanned_nodes=1, scanned_text_characters=len(text)
                        ),
                    }
                )
            )
            if clipped_url:
                suffix = "😀" if mode == "truncated_url_fourbytes" else "é"
                result = result.model_copy(
                    update={"url": url_prefix + (suffix if self.window else "")}
                )
            if self.window and mode in {"missing_coverage", "missing_failure_coverage"}:
                result = result.model_copy(update={"text_coverage": None})
            if mode in {"control", "duplicate_control", "disabled_control"}:
                marker = BrowserElement(
                    ref="ready-marker",
                    role="button",
                    name="Ready",
                    disabled=bool(self.window and mode == "disabled_control"),
                )
                markers = (
                    (marker, marker.model_copy(update={"ref": "duplicate-marker"}))
                    if self.window and mode == "duplicate_control"
                    else (marker,)
                )
                result = result.model_copy(update={"elements": (*result.elements, *markers)})
            if mode in {"region", "truncated_region"}:
                result = result.model_copy(
                    update={
                        "regions": (
                            BrowserSemanticRegion(
                                ref="ready-region",
                                kind="status",
                                text="Account ready",
                                text_truncated=bool(self.window and mode == "truncated_region"),
                            ),
                        ),
                        "region_coverage": BrowserRegionCoverage(scanned_nodes=1),
                    }
                )
            if self.window and mode == "truncated_text":
                result = result.model_copy(
                    update={
                        "text_coverage": BrowserTextCoverage(
                            scanned_nodes=1,
                            scanned_text_characters=len(text),
                            omitted_text_bytes=20,
                        )
                    }
                )
            if self.window and mode == "foreign":
                result = result.model_copy(update={"url": "https://elsewhere.org/account"})
            if mode == "forged_condition" and self.window:
                result = result.model_copy(
                    update={
                        "condition": BrowserConditionResult(
                            status="satisfied",
                            observations=1,
                            elapsed_ms=0,
                        )
                    }
                )
            return result

    provider = Provider(target_window=3 if mode == "fourth" else 5 if mode == "exhausted" else 1)
    accepted = expected == "verified"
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
        assert len(approvals) == int(accepted), "only current-window proof may reach approval"
        assert not provider.actions
        if approvals:
            await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        assert state["status"] == expected
        assert state["completed_steps"] == (2 if accepted else 1)
        assert state["target_search"] == {"step": 1, "windows": windows}
        assert saved.working_state["browser_workflow_report_only"]
    assert len(provider.expansions) == windows - 1
    assert len(provider.actions) == int(accepted)
    if accepted:
        assert provider.actions[0].expected_revision == f"window-{windows - 1}"


def test_recheck_rejects_rows_that_need_a_separate_capture() -> None:
    recipe = recheck_catalog()["recipes"][0]
    recipe["steps"][0]["postcondition"]["evidence"] = {
        "kind": "row",
        "collection_kind": "table",
        "fields": [{"name": "status", "column": 0, "type": "string", "value": "Ready"}],
    }
    with pytest.raises(ValidationError, match="capture-local evidence"):
        BrowserWorkflowRecipe.model_validate(recipe)
