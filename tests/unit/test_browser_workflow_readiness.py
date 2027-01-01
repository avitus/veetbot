"""Reviewed action readiness is a bounded read, never action authorization."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
from agent_core.config import load_config_document, load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import BrowserObservation, BrowserTextCoverage
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe, BrowserWorkflowStep
from agent_core.domain.messages import FakeModelScript, ScriptedTurn, ToolCallItem
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment


def readiness_catalog() -> dict[str, Any]:
    catalog = deepcopy(CATALOG)
    catalog["recipes"][0]["steps"][1]["precondition"] = {
        "evidence": {"kind": "text", "text": "Account ready"},
        "failure_evidence": {"kind": "text", "text": "Account unavailable"},
        "timeout_ms": 0,
    }
    return catalog


def test_reviewed_action_accepts_a_bounded_readiness_condition() -> None:
    recipe = BrowserWorkflowRecipe.model_validate(readiness_catalog()["recipes"][0])
    assert recipe.steps[1].precondition is not None
    assert recipe.steps[1].precondition.timeout_ms == 0


def test_completion_recheck_requires_target_rechecks_and_binds_the_recipe() -> None:
    from agent_core.runtime.browser_workflows import _definition

    recipe = readiness_catalog()["recipes"][0]
    navigation, action = recipe["steps"]
    legacy = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    action["recheck_precondition_on_completion"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == legacy
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**navigation, "recheck_precondition_on_completion": False}
        )
    action["recheck_precondition_on_completion"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)
    action["recheck_precondition"] = True
    guarded = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    del action["recheck_precondition_on_completion"]
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != guarded


@pytest.mark.parametrize("value", [None, 0, 1, "true", []])
def test_completion_recheck_is_strict(value: object) -> None:
    action = readiness_catalog()["recipes"][0]["steps"][1]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**action, "recheck_precondition": True, "recheck_precondition_on_completion": value}
        )


def test_precondition_recheck_binds_only_enabled_actions() -> None:
    from agent_core.runtime.browser_workflows import _definition

    recipe = readiness_catalog()["recipes"][0]
    action = recipe["steps"][1]
    original = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    action["recheck_precondition"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == original
    action["recheck_precondition"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != original
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**recipe["steps"][0], "recheck_precondition": False})
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**action, "precondition": None})
    action["precondition"]["evidence"] = {
        "kind": "row",
        "collection_kind": "table",
        "fields": [{"name": "item", "type": "string", "column": 0, "value": "Ready"}],
    }
    BrowserWorkflowStep.model_validate({**action, "recheck_precondition": False})
    with pytest.raises(ValidationError, match="capture-local evidence"):
        BrowserWorkflowStep.model_validate(action)


@pytest.mark.parametrize("value", [None, "true", 0, 1, []])
def test_precondition_recheck_is_strict(value: object) -> None:
    step = readiness_catalog()["recipes"][0]["steps"][1]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "recheck_precondition": value})


@pytest.mark.parametrize(
    "step",
    [
        {"kind": "navigate", "url": "https://example.org/account"},
        {"kind": "observe"},
        {
            "kind": "extract",
            "collection_kind": "table",
            "fields": [{"name": "total", "column": 0, "type": "number"}],
        },
        {"kind": "collect_feed", "role": "button", "name": "Account"},
    ],
)
def test_readiness_is_only_valid_on_action_steps(step: dict[str, Any]) -> None:
    BrowserWorkflowStep.model_validate(step)
    with pytest.raises(ValidationError, match="workflow step mixes modes"):
        BrowserWorkflowStep.model_validate(
            {**step, "precondition": {"role": "button", "name": "Ready"}}
        )


@pytest.mark.parametrize(
    "condition", [{}, {"timeout_ms": 5001}, {"selector": "#ready"}, {"timeout_ms": -1}]
)
def test_readiness_keeps_the_existing_closed_condition_bounds(condition: dict[str, Any]) -> None:
    step = deepcopy(CATALOG["recipes"][0]["steps"][1])
    if condition:
        condition = {"role": "button", "name": "Ready", **condition}
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "precondition": condition})


def test_readiness_changes_definition_identity() -> None:
    from agent_core.runtime.browser_workflows import _definition

    recipe = BrowserWorkflowRecipe.model_validate(readiness_catalog()["recipes"][0])
    legacy = BrowserWorkflowRecipe.model_validate(CATALOG["recipes"][0])
    assert _definition(recipe) != _definition(legacy)
    assert _definition(legacy) == "1ae53abe422e679ed43eeeade368c1381c805c8b3d4f1eff727a74f9d1cc0ff0"


def test_capability_preflight_checks_readiness_literals() -> None:
    from agent_core.runtime.browser_workflows import _supports_recipe
    from agent_core.tools.validation import validate_and_normalize
    from tests.unit.test_browser_workflow_capabilities import NAMES, SPECS

    recipe = BrowserWorkflowRecipe.model_validate(readiness_catalog()["recipes"][0])
    # Postcondition text is supported; this pin cannot express the new ready marker.
    schema = deepcopy(SPECS[1].input_schema)
    schema["allOf"] = [
        {
            "not": {
                "properties": {
                    "wait_for": {
                        "properties": {
                            "evidence": {
                                "properties": {"text": {"const": "Account ready"}},
                                "required": ["text"],
                            }
                        },
                        "required": ["evidence"],
                    }
                },
                "required": ["wait_for"],
            }
        }
    ]
    assert _supports_recipe(recipe, NAMES, SPECS, validate_arguments=validate_and_normalize)
    assert not _supports_recipe(
        recipe,
        NAMES,
        (SPECS[0], SPECS[1].model_copy(update={"input_schema": schema}), SPECS[2]),
        validate_arguments=validate_and_normalize,
    )


@pytest.mark.parametrize(
    ("text", "status", "target_text", "recheck", "destination"),
    [
        ("Account ready", "verified", None, False, False),
        ("Pending", "unverified", None, False, False),
        ("Account unavailable", "observed_failure", None, False, False),
        ("Account ready\nAccount unavailable", "unverified", None, False, False),
        ("Account ready", "verified", "Pending", False, False),
        ("Account ready", "verified", "Account ready", True, False),
        ("Account ready", "unverified", "Pending", True, False),
        ("Account ready", "observed_failure", "Account unavailable", True, False),
        ("Account ready", "unverified", "Account ready\nAccount unavailable", True, False),
        ("Account ready", "verified", "Account ready", True, True),
        ("Account ready", "unverified", "Pending", True, True),
    ],
)
async def test_only_satisfied_readiness_reaches_fresh_target_and_approval(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    status: str,
    target_text: str | None,
    recheck: bool,
    destination: bool,
) -> None:
    catalog = readiness_catalog()
    navigation, action = catalog["recipes"][0]["steps"]
    if recheck:
        action["recheck_precondition"] = True
    if destination:
        navigation["postcondition"] = {
            "evidence": {"kind": "location", "url": "https://example.org/account"},
            "timeout_ms": 0,
        }
        action["recheck_destination"] = True
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )

    class Provider(FakeBrowserProvider):
        def _observation(self, url: str) -> BrowserObservation:
            marker = text
            if target_text is not None and self.observation_count == 2 + int(destination):
                marker = target_text
            if self.actions:
                marker = "Report ready"
            return (
                super()
                ._observation(url)
                .model_copy(
                    update={
                        "text": marker,
                        "text_coverage": BrowserTextCoverage(
                            scanned_nodes=1, scanned_text_characters=len(marker)
                        ),
                    }
                )
            )

    provider = Provider()
    ready = status == "verified"
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported observed progress.")]),
        enabled_tools=["browser.navigate", "browser.observe", "browser.act"],
        browser_provider_override=provider,
    ) as app:
        await seed_browser_authority(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit("Read my saved report.", session.id)
        approvals = await app.approvals.list_pending(run_id=run_id)
        assert len(approvals) == int(ready)
        assert not provider.actions
        if approvals:
            await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        assert state["status"] == status
        assert state["completed_steps"] == (2 if ready else 1)
        calls = [item for item in saved.conversation if isinstance(item, ToolCallItem)]
        waited = 1 + int(destination)
        assert calls[waited].arguments == {"wait_for": action["precondition"]}
        searched = target_text is not None or ready
        assert [call.name for call in calls] == (
            ["browser.navigate"]
            + ["browser.observe"] * (waited + int(searched))
            + ["browser.act"] * int(ready)
        )
        if searched:
            assert calls[waited + 1].arguments == (
                {"wait_for": navigation["postcondition"]} if destination else {}
            )
            assert state["target_search"]["windows"] == 1
        assert saved.working_state["browser_workflow_report_only"]
    assert len(provider.actions) == int(ready)
