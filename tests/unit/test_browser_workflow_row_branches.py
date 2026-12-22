"""Extraction branches require exclusive positive rows in their own capture."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
from agent_core.adapters.browser.extraction import extracted_observation
from agent_core.config import load_config_document, load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import (
    BrowserConditionResult,
    BrowserObservation,
    BrowserProviderError,
)
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_browser_workflow_expected_row import EXPECTED
from tests.unit.test_browser_workflow_extraction import EXTRACT
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment


def row_branch_catalog(*, action: bool = False) -> dict[str, Any]:
    catalog = deepcopy(CATALOG)
    catalog["recipes"][0]["steps"].insert(
        1,
        {
            **EXTRACT,
            "expected_row": deepcopy(EXPECTED),
            "failure_row": [{**EXPECTED[0], "value": "Closed"}],
            "branches": {"satisfied": 3, "failed": 2 if action else 3},
        },
    )
    return catalog


def test_reviewed_extraction_admits_positive_row_branches() -> None:
    recipe = BrowserWorkflowRecipe.model_validate(row_branch_catalog()["recipes"][0])
    assert recipe.steps[1].failure_row is not None
    assert recipe.steps[1].branches is not None


@pytest.mark.parametrize(
    "change",
    [
        "no_success",
        "no_failure",
        "no_branches",
        "same",
        "different_field",
        "optional",
        "empty",
        "wrong_type",
        "observe",
        "act",
    ],
)
def test_row_branch_contract_is_closed(change: str) -> None:
    document = row_branch_catalog()["recipes"][0]
    step = document["steps"][1]
    if change.startswith("no_"):
        del step[
            {"no_success": "expected_row", "no_failure": "failure_row", "no_branches": "branches"}[
                change
            ]
        ]
    elif change == "same":
        step["failure_row"] = deepcopy(step["expected_row"])
    elif change == "different_field":
        step["failure_row"][0]["column"] = 1
    elif change == "optional":
        step["failure_row"][0]["required"] = False
    elif change == "empty":
        step["failure_row"] = []
    elif change == "wrong_type":
        step["failure_row"][0]["value"] = True
    else:
        step["kind"] = change
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(document)


@pytest.mark.parametrize("target", [-1, 0, 1, 4, True, 2.0, "2"])
def test_extraction_branch_destinations_remain_strictly_forward(target: Any) -> None:
    document = row_branch_catalog()["recipes"][0]
    document["steps"][1]["branches"]["failed"] = target
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(document)


def test_row_branches_bind_values_and_preserve_legacy_identity() -> None:
    from agent_core.runtime.browser_workflows import _definition

    document = row_branch_catalog()["recipes"][0]
    step = document["steps"][1]
    branch_identity = _definition(BrowserWorkflowRecipe.model_validate(document))
    step["failure_row"][0]["value"] = "Unavailable"
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) != branch_identity
    del step["branches"]
    del step["failure_row"]
    identity = _definition(BrowserWorkflowRecipe.model_validate(document))
    step["failure_row"] = None
    assert _definition(BrowserWorkflowRecipe.model_validate(document)) == identity


class RowProvider(FakeBrowserProvider):
    def __init__(self, mode: str) -> None:
        super().__init__()
        self.mode = mode
        self.requests: list[BrowserExtractionRequest] = []

    def _observation(self, url: str) -> BrowserObservation:
        return (
            super()
            ._observation(url)
            .model_copy(update={"text": "Report ready" if self.actions else "Pending"})
        )

    async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
        self.requests.append(request)
        if self.mode == "error":
            raise BrowserProviderError("tool.browser.provider_unavailable", retryable=False)
        values = {
            "closed": ["Closed"],
            "act": ["Closed"],
            "neither": ["Pending"],
            "both": ["Ready", "Closed"],
            "over_maximum": ["Closed", "Other"],
            "repeated_key": ["Closed", "Other", "Other"],
            "duplicate_success": ["Ready", "Ready"],
            "duplicate_failure": ["Closed", "Closed"],
            "empty": [],
            "forged_success": ["Closed"],
        }.get(self.mode, ["Ready"])
        extracted = extracted_observation(
            {
                "status": "extracted",
                "source_name": "Report",
                "rows": [
                    [{"text": value, "text_truncated": self.mode == "invalid"}] for value in values
                ],
                "source_nodes": 2,
                "source_scan_limit_reached": self.mode == "source_limit",
                "row_nodes": len(values),
                "row_scan_limit_reached": self.mode == "row_limit",
                "omitted_rows": int(self.mode in {"incomplete", "partial"}),
                "byte_limit_reached": self.mode == "byte_limit",
            },
            request,
            "current-extraction",
        )
        result = self._observation("https://example.org/account").model_copy(
            update={"revision": "current-extraction", "extraction": extracted}
        )
        if self.mode == "stale":
            result = result.model_copy(
                update={"extraction": extracted.model_copy(update={"revision": "old"})}
            )
        if self.mode == "foreign":
            result = result.model_copy(update={"url": "https://foreign.example/account"})
        if self.mode.startswith("forged_"):
            result = result.model_copy(
                update={
                    "condition": BrowserConditionResult(
                        status="satisfied" if self.mode == "forged_success" else "failed",
                        observations=1,
                        elapsed_ms=0,
                    )
                }
            )
        return result


@pytest.mark.parametrize(
    "mode,status,choice",
    [
        ("ready", "verified", "satisfied"),
        ("closed", "observed_failure", "failed"),
        ("act", "verified", "failed"),
        ("neither", "insufficient_evidence", None),
        ("empty", "insufficient_evidence", None),
        ("both", "unverified", None),
        ("over_maximum", "insufficient_evidence", None),
        ("duplicate_success", "unverified", None),
        ("duplicate_failure", "unverified", None),
        ("invalid", "unverified", None),
        ("incomplete", "insufficient_evidence", None),
        ("source_limit", "insufficient_evidence", None),
        ("row_limit", "insufficient_evidence", None),
        ("byte_limit", "insufficient_evidence", None),
        ("short", "insufficient_evidence", None),
        ("partial", "verified", "satisfied"),
        ("stale", "unverified", None),
        ("foreign", "unverified", None),
        ("error", "unverified", None),
        ("forged_success", "observed_failure", "failed"),
        ("forged_failure", "verified", "satisfied"),
    ],
)
async def test_only_exclusive_positive_rows_choose_a_branch(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str, choice: str | None
) -> None:
    catalog = row_branch_catalog(action=mode in {"act", "over_maximum"})
    if mode == "over_maximum":
        catalog["recipes"][0]["steps"][1]["maximum_rows"] = 1
    catalog["recipes"][0]["steps"][1]["require_complete"] = mode in {
        "incomplete",
        "source_limit",
        "row_limit",
        "byte_limit",
    }
    catalog["recipes"][0]["steps"][1]["minimum_rows"] = 2 if mode == "short" else 0
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )
    provider = RowProvider(mode)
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
        approvals = await app.approvals.list_pending(run_id=run_id)
        assert len(approvals) == int(mode == "act")
        assert not provider.actions
        if approvals:
            await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        assert state["status"] == status
        assert state["completed_steps"] == (3 if mode == "act" else 2 if choice else 1)
        if choice:
            assert state["last_branch"] == {
                "step": 1,
                "status": choice,
                "next_step": 2 if mode == "act" else 3,
            }
            assert state["next_step"] == 3
        else:
            assert "last_branch" not in state
        assert saved.working_state["browser_workflow_report_only"]
    assert len(provider.requests) == 1
    assert len(provider.actions) == int(mode == "act")
