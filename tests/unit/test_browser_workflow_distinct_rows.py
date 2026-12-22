"""A reviewed key must distinguish every row in one complete extraction."""

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
from agent_core.adapters.browser.extraction import extracted_observation
from agent_core.config import load_config_document, load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import BrowserObservation
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe, BrowserWorkflowStep
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from agent_core.runtime.browser_workflows import _definition
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_workflow_extraction import EXTRACT
from tests.unit.test_browser_workflow_row_branches import RowProvider
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment

FIELDS = [
    {"name": "account", "column": 1, "type": "string"},
    {"name": "id", "column": 0, "type": "number"},
    {"name": "note", "column": 2, "type": "string", "required": False},
]


def test_distinct_fields_bind_the_recipe_only_when_configured() -> None:
    document = deepcopy(CATALOG["recipes"][0])
    step: dict[str, Any] = {**EXTRACT, "fields": FIELDS}
    document["steps"].insert(1, step)

    def digest() -> str:
        return _definition(BrowserWorkflowRecipe.model_validate(document))

    legacy = digest()
    step["distinct_by"] = None
    assert digest() == legacy
    step["distinct_by"] = ["id"]
    single = digest()
    step["distinct_by"] = ["id", "account"]
    assert len({legacy, single, digest()}) == 3


@pytest.mark.parametrize(
    "key",
    [
        [],
        ["id"] * 9,
        ["id", "id"],
        ["missing"],
        ["note"],
        ["ID"],
        ["id", 1],
        "id",
        True,
        {"field": "id"},
        ("id",),
    ],
)
def test_keys_must_name_distinct_required_fields(key: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**EXTRACT, "fields": FIELDS, "distinct_by": key})


def test_a_key_cannot_refer_to_an_ambiguous_field_name() -> None:
    fields = [FIELDS[0], {**FIELDS[1], "name": "account"}]
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**EXTRACT, "fields": fields, "distinct_by": ["account"]}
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
def test_distinct_keys_are_extraction_only(step: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="workflow step mixes modes"):
        BrowserWorkflowStep.model_validate({**step, "distinct_by": ["id"]})


@pytest.mark.parametrize(
    "mode,key,expected",
    [
        ("duplicate", None, "verified"),
        ("duplicate", ["id"], "insufficient_evidence"),
        ("duplicate", ["account", "id"], "verified"),
        ("same_pair", ["id", "account"], "insufficient_evidence"),
        ("same_account", ["account"], "insufficient_evidence"),
        ("same_account", ["id", "account"], "verified"),
        ("empty", ["id"], "verified"),
        ("missing", ["id"], "unverified"),
        ("invalid", ["id"], "unverified"),
        ("omitted", ["id"], "insufficient_evidence"),
        ("source_limit", ["id"], "insufficient_evidence"),
        ("row_limit", ["id"], "insufficient_evidence"),
        ("byte_limit", ["id"], "insufficient_evidence"),
    ],
)
async def test_only_complete_distinct_values_allow_later_approval(
    monkeypatch: pytest.MonkeyPatch, mode: str, key: list[str] | None, expected: str
) -> None:
    catalog = deepcopy(CATALOG)
    catalog["recipes"][0]["steps"].insert(
        1, {**EXTRACT, "fields": FIELDS, "distinct_by": key, "require_complete": False}
    )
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
        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            self.requests.append(request)
            account = "A" if mode in {"same_pair", "same_account"} else "B"
            identifier = {
                "duplicate": "1.0",
                "same_pair": "1e0",
                "invalid": "bad",
                "missing": "",
            }.get(mode, "2")
            values = [] if mode == "empty" else [("A", "1", ""), (account, identifier, "note")]
            raw = {
                "status": "extracted",
                "source_name": "Fixture",
                "rows": [
                    [{"text": value, "text_truncated": False} for value in row] for row in values
                ],
                "source_nodes": 2,
                "source_scan_limit_reached": mode == "source_limit",
                "row_nodes": len(values),
                "row_scan_limit_reached": mode == "row_limit",
                "omitted_rows": int(mode == "omitted"),
            }
            result = extracted_observation(raw, request, "current").model_copy(
                update={"byte_limit_reached": mode == "byte_limit"}
            )
            return self._observation("https://example.org/account").model_copy(
                update={"revision": "current", "extraction": result}
            )

    provider = Provider(mode)
    accepted = expected == "verified"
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
        assert state["status"] == expected
        assert state["completed_steps"] == (3 if accepted else 1)
        assert saved.working_state["browser_workflow_report_only"]
    assert len(provider.requests) == 1
    assert len(provider.actions) == int(accepted)
