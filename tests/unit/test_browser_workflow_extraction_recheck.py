"""A reviewed extraction can require readiness in the returned capture."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
from agent_core.config import load_config_document, load_settings
from agent_core.domain.browser import (
    BrowserConditionResult,
    BrowserObservation,
    BrowserProviderError,
    BrowserTextCoverage,
)
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe, BrowserWorkflowStep
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from agent_core.runtime.browser_workflows import _definition
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_workflow_branches import branch_catalog
from tests.unit.test_browser_workflow_expected_row import EXPECTED
from tests.unit.test_browser_workflow_extraction import EXTRACT
from tests.unit.test_browser_workflow_extraction_readiness import WAIT
from tests.unit.test_browser_workflow_navigation import navigation_catalog
from tests.unit.test_browser_workflow_row_branches import RowProvider, row_branch_catalog
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment


def test_extraction_destination_recheck_binds_only_when_enabled() -> None:
    recipe = navigation_catalog()["recipes"][0]
    step: dict[str, Any] = deepcopy(EXTRACT)
    recipe["steps"][1] = step
    legacy = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    step["recheck_destination"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == legacy
    step["recheck_destination"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != legacy


@pytest.mark.parametrize("value", [None, 1, "true", 0])
def test_extraction_destination_recheck_requires_a_boolean(value: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**EXTRACT, "recheck_destination": value})


@pytest.mark.parametrize(
    "mode", ["plain", "typed", "intervening", "bypass", "skipped", "unreachable"]
)
def test_extraction_destination_recheck_requires_verified_navigation(mode: str) -> None:
    recipe = navigation_catalog()["recipes"][0]
    steps = recipe["steps"]
    steps[1] = deepcopy(EXTRACT)
    if mode == "plain":
        del steps[0]["postcondition"]
    elif mode == "typed":
        steps[0]["postcondition"]["evidence"] = {
            "kind": "row",
            "collection_kind": "table",
            "fields": EXPECTED,
        }
    elif mode == "intervening":
        steps.insert(1, {"kind": "observe"})
    else:
        start, branch, _ = branch_catalog()["recipes"][0]["steps"]
        branch["branches"] = {
            "satisfied": 4 if mode == "unreachable" else 3,
            "failed": 2 if mode == "bypass" else 4,
        }
        steps[:0] = [start, branch]
    BrowserWorkflowRecipe.model_validate(recipe)
    steps[-1]["recheck_destination"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)


def test_extraction_destination_allows_a_branch_into_the_navigation() -> None:
    recipe = branch_catalog()["recipes"][0]
    navigation = navigation_catalog()["recipes"][0]["steps"][0]
    recipe["steps"][1]["branches"] = {"satisfied": 2, "failed": 4}
    recipe["steps"][2:] = [navigation, {**EXTRACT, "recheck_destination": True}]
    BrowserWorkflowRecipe.model_validate(recipe)


def test_extraction_branch_recheck_binds_only_when_enabled() -> None:
    recipe = branch_catalog()["recipes"][0]
    step: dict[str, Any] = deepcopy(EXTRACT)
    recipe["steps"][2] = step
    legacy = _definition(BrowserWorkflowRecipe.model_validate(recipe))
    step["recheck_branch"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) == legacy
    step["recheck_branch"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(recipe)) != legacy


@pytest.mark.parametrize("value", [None, 1, "true", 0])
def test_extraction_branch_recheck_requires_a_boolean(value: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**EXTRACT, "recheck_branch": value})


@pytest.mark.parametrize("mode", ["sequential", "typed", "unreachable", "mixed", "row_branch"])
def test_extraction_branch_recheck_requires_direct_observe_branches(mode: str) -> None:
    recipe = branch_catalog()["recipes"][0]
    if mode == "sequential":
        recipe = deepcopy(CATALOG["recipes"][0])
    elif mode == "typed":
        recipe["steps"][1]["postcondition"]["evidence"] = {
            "kind": "row",
            "collection_kind": "table",
            "fields": EXPECTED,
        }
    elif mode == "unreachable":
        recipe["steps"][1]["branches"]["failed"] = 3
    elif mode == "mixed":
        recipe["steps"].insert(2, {"kind": "observe"})
    else:
        recipe = row_branch_catalog(action=True)["recipes"][0]
    step: dict[str, Any] = deepcopy(EXTRACT)
    recipe["steps"][-1] = step
    BrowserWorkflowRecipe.model_validate(recipe)
    step["recheck_branch"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(recipe)


@pytest.mark.parametrize(
    "mode,status,requests",
    [
        ("held", "verified", 1),
        ("held_failed", "verified", 1),
        ("legacy", "verified", 1),
        ("changed_before", "unverified", 0),
        ("changed_result", "unverified", 1),
        ("changed_failed", "unverified", 1),
        ("missing", "unverified", 1),
        ("conflict", "unverified", 1),
        ("duplicate", "unverified", 1),
        ("clipped", "unverified", 1),
        ("no_coverage", "unverified", 1),
        ("forged", "unverified", 1),
        ("readiness_failure", "observed_failure", 1),
        ("recover_held", "verified", 2),
        ("recover_before", "unverified", 1),
        ("recover_result", "unverified", 2),
    ],
)
async def test_extraction_branch_must_hold_on_each_read(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str, requests: int
) -> None:
    await _check_extraction_reads(monkeypatch, mode, status, requests, destination=False)


@pytest.mark.parametrize(
    "mode,status,requests",
    [
        ("held", "verified", 1),
        ("legacy", "verified", 1),
        ("changed_before", "observed_failure", 0),
        ("changed_result", "observed_failure", 1),
        ("missing_before", "unverified", 0),
        ("missing", "unverified", 1),
        ("conflict", "unverified", 1),
        ("duplicate", "unverified", 1),
        ("clipped", "unverified", 1),
        ("no_coverage", "unverified", 1),
        ("forged", "observed_failure", 1),
        ("readiness_failure", "observed_failure", 1),
        ("recover_held", "verified", 2),
        ("recover_before", "observed_failure", 1),
        ("recover_result", "observed_failure", 2),
    ],
)
async def test_extraction_destination_must_hold_on_each_read(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str, requests: int
) -> None:
    await _check_extraction_reads(monkeypatch, mode, status, requests, destination=True)


async def _check_extraction_reads(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str, requests: int, *, destination: bool
) -> None:
    catalog = branch_catalog()
    steps = catalog["recipes"][0]["steps"]
    if destination:
        steps[0]["postcondition"] = steps.pop(1)["postcondition"]
    else:
        # Both alternatives can lead to the same extraction. The outcome still matters.
        steps[1]["branches"] = {"satisfied": 2, "failed": 2}
    steps[-1] = {
        **EXTRACT,
        ("recheck_destination" if destination else "recheck_branch"): mode != "legacy",
        "wait_before_extract": WAIT,
        "recheck_readiness": True,
        "retry_stale": True,
    }
    if destination and mode == "no_coverage":
        # Only the destination check can reject this otherwise valid extraction.
        steps[-1]["recheck_readiness"] = False
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )
    retry = mode.startswith("recover_")
    failed = mode.endswith("_failed")
    selected = "Report closed" if failed else "Report ready"

    def marked(observation: BrowserObservation, marker: str, *, result: bool) -> BrowserObservation:
        readiness = (
            "Report unavailable" if result and mode == "readiness_failure" else "Report loaded"
        )
        text = f"{readiness}\n{marker}"
        coverage = BrowserTextCoverage(
            scanned_nodes=2,
            scanned_text_characters=len(text),
            text_limit_reached=result and mode == "clipped",
        )
        return observation.model_copy(
            update={
                "text": text,
                "text_coverage": None if result and mode == "no_coverage" else coverage,
            }
        )

    class Provider(RowProvider):
        async def observe(self) -> BrowserObservation:
            self.observation_count += 1
            changed = (mode == "changed_before" and self.observation_count == 2) or (
                mode == "recover_before" and self.observation_count == 3
            )
            observed = self._observation("https://example.org/account").model_copy(
                update={"revision": f"read-{self.observation_count}"}
            )
            marker = "Report closed" if changed else selected
            if mode == "missing_before" and self.observation_count == 2:
                marker = "Pending"
            return marked(observed, marker, result=False)

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            if retry and not self.requests:
                self.requests.append(request)
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            marker = {
                "legacy": "Report closed",
                "changed_result": "Report closed",
                "recover_result": "Report closed",
                "changed_failed": "Report ready",
                "missing": "Pending",
                "conflict": "Report ready\nReport closed",
                "duplicate": "Report ready\nReport ready",
                "forged": "Report closed",
            }.get(mode, selected)
            result = marked(await super().extract(request), marker, result=True)
            if mode == "forged":
                return result.model_copy(
                    update={
                        "condition": BrowserConditionResult(
                            status="satisfied", observations=1, elapsed_ms=0
                        )
                    }
                )
            return result

    provider = Provider("ready")
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported the observed result.")]),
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
        assert state["completed_steps"] == len(steps) - int(status != "verified")
        if destination:
            assert "last_branch" not in state
        else:
            assert state["last_branch"] == {
                "step": 1,
                "status": "failed" if failed else "satisfied",
                "next_step": 2,
            }
        assert saved.working_state["browser_workflow_report_only"]
        assert state["calls"] == 3 + int(retry) + requests
        assert not await app.approvals.list_pending(run_id=run_id)
    assert provider.observation_count == 2 + int(retry)
    assert [r.expected_revision for r in provider.requests] == ["read-2", "read-3"][:requests]
    assert not provider.actions


def test_recheck_binds_only_when_enabled() -> None:
    document = row_branch_catalog()["recipes"][0]
    step = document["steps"][1]
    step["wait_before_extract"] = WAIT
    legacy = _definition(BrowserWorkflowRecipe.model_validate(document))
    step["recheck_readiness"] = False
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) == legacy
    step["recheck_readiness"] = True
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) != legacy


@pytest.mark.parametrize("value", [None, 0, 1, "true", []])
def test_recheck_is_a_strict_boolean(value: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**EXTRACT, "wait_before_extract": WAIT, "recheck_readiness": value}
        )


@pytest.mark.parametrize(
    "step",
    [
        EXTRACT,
        {"kind": "observe"},
        {"kind": "navigate", "url": "https://example.org/"},
        CATALOG["recipes"][0]["steps"][1],
        {"kind": "collect_feed", "role": "button", "name": "Account"},
    ],
)
def test_recheck_requires_a_conditioned_extraction(step: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "recheck_readiness": True})


@pytest.mark.parametrize(
    "change",
    [
        {"index": 1},
        {"collection_kind": "list"},
        {"row_limit": 1},
        {"fields": [{"name": "item", "column": 1, "type": "string"}]},
        {"fields": [{"name": "item", "column": 0, "type": "integer"}]},
        {"fields": [{"name": "item", "column": 0, "type": "string", "required": False}]},
        {"maximum_rows": 0},
    ],
)
def test_row_recheck_requires_compatible_extraction(change: dict[str, Any]) -> None:
    row = {"kind": "row", "collection_kind": "table", "fields": EXPECTED}
    step = {**EXTRACT, "wait_before_extract": {"evidence": row}, "recheck_readiness": True}
    BrowserWorkflowStep.model_validate(step)
    BrowserWorkflowStep.model_validate({**step, **change, "recheck_readiness": False})
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, **change})


@pytest.mark.parametrize(
    "mode,status",
    [
        ("ready", "verified"),
        ("legacy", "verified"),
        ("missing", "unverified"),
        ("failed", "observed_failure"),
        ("conflict", "unverified"),
        ("clipped", "unverified"),
        ("no_coverage", "unverified"),
        ("forged_success", "unverified"),
        ("forged_failure", "verified"),
        ("recover_missing", "unverified"),
        ("recover_failed", "observed_failure"),
        ("recover_ready", "verified"),
        ("location", "verified"),
        ("moved", "unverified"),
        ("disabled", "unverified"),
        ("control", "verified"),
        ("duplicate", "unverified"),
        ("neither", "insufficient_evidence"),
        ("invalid", "unverified"),
    ],
)
async def test_only_current_evidence_permits_advancement(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str
) -> None:
    catalog = row_branch_catalog()
    if mode.startswith("forged_"):
        steps = catalog["recipes"][0]["steps"]
        steps[1:] = [deepcopy(EXTRACT)]
    step = catalog["recipes"][0]["steps"][1]
    wait: dict[str, Any] = deepcopy(WAIT)
    if mode in {"location", "moved"}:
        wait["evidence"] = {"kind": "location", "url": "https://example.org/account"}
    if mode in {"disabled", "control", "duplicate"}:
        wait = {"role": "link", "name": "Open activity", "disabled": False, "timeout_ms": 0}
    step.update(wait_before_extract=wait, recheck_readiness=mode != "legacy", retry_stale=True)
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )
    retry = mode.startswith("recover_")

    class Provider(RowProvider):
        async def observe(self) -> BrowserObservation:
            self.observation_count += 1
            return self._observation("https://example.org/account").model_copy(
                update={"text": "Report loaded", "revision": f"read-{self.observation_count}"}
            )

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            if retry and not self.requests:
                self.requests.append(request)
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            result = await super().extract(request)
            text = {
                "legacy": "Loading",
                "missing": "Loading",
                "failed": "Report unavailable",
                "conflict": "Report loaded\nReport unavailable",
                "forged_success": "Loading",
            }.get(mode.removeprefix("recover_"), "Report loaded")
            updates: dict[str, Any] = {
                "text": text,
                "text_coverage": None
                if mode == "no_coverage"
                else BrowserTextCoverage(
                    scanned_nodes=1,
                    scanned_text_characters=len(text),
                    text_limit_reached=mode == "clipped",
                ),
            }
            if mode == "moved":
                updates["url"] = "https://example.org/other"
            if mode == "disabled":
                updates["elements"] = (result.elements[0].model_copy(update={"disabled": True}),)
            if mode == "duplicate":
                element = result.elements[0]
                updates["elements"] = (element, element.model_copy(update={"ref": "second"}))
            if mode.startswith("forged_"):
                updates["condition"] = BrowserConditionResult(
                    status="satisfied" if mode == "forged_success" else "failed",
                    observations=1,
                    elapsed_ms=0,
                )
            return result.model_copy(update=updates)

    provider = Provider(mode if mode in {"neither", "invalid"} else "ready")
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported the observed result.")]),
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
        assert state["completed_steps"] == (2 if status == "verified" else 1)
        assert ("last_branch" in state) == (status == "verified" and "branches" in step)
        assert saved.working_state["browser_workflow_report_only"]
        assert state["calls"] == (5 if retry else 3)
        assert not await app.approvals.list_pending(run_id=run_id)
    assert provider.observation_count == len(provider.requests) == (2 if retry else 1)
    assert not provider.actions
