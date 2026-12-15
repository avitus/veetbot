"""Only a satisfied preliminary wait can supply the reviewed extraction revision."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
from agent_core.config import load_config_document, load_settings
from agent_core.domain.browser import BrowserObservation, BrowserProviderError
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe, BrowserWorkflowStep
from agent_core.domain.messages import FakeModelScript, ScriptedTurn, ToolCallItem
from agent_core.domain.runs import RunStatus
from agent_core.runtime.browser_workflows import _definition, _supports_recipe
from agent_core.tools.validation import validate_and_normalize
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_workflow_capabilities import NAMES, SPECS
from tests.unit.test_browser_workflow_extraction import EXTRACT
from tests.unit.test_browser_workflow_row_branches import RowProvider, row_branch_catalog
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment

WAIT = {
    "evidence": {"kind": "text", "text": "Report loaded"},
    "failure_evidence": {"kind": "text", "text": "Report unavailable"},
    "timeout_ms": 0,
}


def test_wait_binds_the_definition_and_requires_pinned_support() -> None:
    document = deepcopy(CATALOG["recipes"][0])
    document["steps"][1] = deepcopy(EXTRACT)
    legacy = _definition(BrowserWorkflowRecipe.model_validate(document))
    document["steps"][1]["wait_before_extract"] = None
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) == legacy
    document["steps"][1]["wait_before_extract"] = WAIT
    recipe = BrowserWorkflowRecipe.model_validate(document)
    assert _definition(recipe) != legacy
    assert _supports_recipe(recipe, NAMES, SPECS, validate_arguments=validate_and_normalize)
    schema = deepcopy(SPECS[1].input_schema)
    schema["properties"]["wait_for"] = False
    restricted = SPECS[1].model_copy(update={"input_schema": schema})
    assert not _supports_recipe(
        recipe, NAMES, (SPECS[0], restricted, SPECS[2]), validate_arguments=validate_and_normalize
    )


@pytest.mark.parametrize(
    "step",
    [
        {"kind": "navigate", "url": "https://example.org/account"},
        {"kind": "observe"},
        CATALOG["recipes"][0]["steps"][1],
        {"kind": "collect_feed", "role": "button", "name": "Account"},
    ],
)
def test_wait_is_extraction_only(step: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="workflow step mixes modes"):
        BrowserWorkflowStep.model_validate({**step, "wait_before_extract": WAIT})


@pytest.mark.parametrize(
    "condition",
    [
        {},
        {**WAIT, "timeout_ms": 5001},
        {**WAIT, "selector": "td"},
        {**WAIT, "timeout_ms": True},
        {**WAIT, "timeout_ms": -1},
    ],
)
def test_wait_is_a_closed_bounded_condition(condition: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**EXTRACT, "wait_before_extract": condition})


@pytest.mark.parametrize(
    "mode,status,attempts",
    [
        ("ready", "verified", 1),
        ("pending", "unverified", 0),
        ("conflict", "unverified", 0),
        ("failed", "observed_failure", 0),
        ("foreign", "unverified", 0),
        ("error", "unverified", 0),
        ("recover", "verified", 2),
        ("recover_pending", "unverified", 1),
        ("recover_failed", "observed_failure", 1),
        ("recover_conflict", "unverified", 1),
        ("neither", "insufficient_evidence", 1),
    ],
)
async def test_readiness_precedes_every_extraction_and_cannot_choose_a_branch(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str, attempts: int
) -> None:
    catalog = row_branch_catalog(action=True)
    catalog["recipes"][0]["steps"][1].update(wait_before_extract=WAIT, retry_stale=True)
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )

    class Provider(RowProvider):
        async def observe(self) -> BrowserObservation:
            self.observation_count += 1
            if mode == "error":
                raise BrowserProviderError("tool.browser.provider_unavailable", retryable=False)
            state = mode.removeprefix("recover_") if self.requests else mode
            text = {
                "pending": "Loading",
                "failed": "Report unavailable",
                "conflict": "Report loaded\nReport unavailable",
            }.get(state, "Report loaded")
            url = (
                "https://other.example/account"
                if mode == "foreign"
                else "https://example.org/account"
            )
            return self._observation(url).model_copy(
                update={"revision": f"read-{self.observation_count}", "text": text}
            )

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            if mode.startswith("recover") and not self.requests:
                self.requests.append(request)
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            return await super().extract(request)

    provider = Provider(mode)
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported available evidence.")]),
        enabled_tools=["browser.navigate", "browser.observe", "browser.act"],
        browser_provider_override=provider,
    ) as app:
        await seed_browser_authority(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit("Read my saved report.", session.id)
        assert not await app.approvals.list_pending(run_id=run_id)
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        assert state["status"] == status
        assert state["completed_steps"] == (2 if status == "verified" else 1)
        assert ("last_branch" in state) == (status == "verified")
        assert saved.working_state["browser_workflow_report_only"]
        reads = 2 if mode.startswith("recover") else 1
        assert state["calls"] == 1 + reads + attempts
        calls = [item for item in saved.conversation if isinstance(item, ToolCallItem)]
        assert [call.arguments for call in calls[1::2]] == [{"wait_for": WAIT}] * reads
        if reads == 2:
            assert state["extraction_retry_steps"] == [1]
            assert saved.working_state["browser_recovery_reads"] == 1
    assert [request.expected_revision for request in provider.requests] == [
        f"read-{i + 1}" for i in range(attempts)
    ]
    assert not provider.actions
