"""Reviewed field constraints apply to every row in one complete extraction."""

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
ACCOUNT = {**FIELDS[0], "value": "A"}


def test_required_rows_bind_the_reviewed_recipe() -> None:
    document = deepcopy(CATALOG["recipes"][0])
    step: dict[str, Any] = {**EXTRACT, "fields": FIELDS, "distinct_by": ["id"]}
    document["steps"].insert(1, step)

    def digest() -> str:
        return _definition(BrowserWorkflowRecipe.model_validate(document))

    legacy = digest()
    step["required_rows"] = None
    assert digest() == legacy
    step["required_rows"] = [{"id": 2, "account": "B"}]
    first = digest()
    step["required_rows"] = [{"id": 2, "account": "C"}]
    assert len({legacy, first, digest()}) == 3


@pytest.mark.parametrize(
    "mode,rows,expected",
    [
        ("subset", [{"id": 2.0, "account": "B"}], "verified"),
        ("reordered", [{"account": "B", "id": 2}, {"id": 1}], "verified"),
        ("missing_id", [{"id": 3}], "insufficient_evidence"),
        (
            "swapped",
            [{"id": 1, "account": "B"}, {"id": 2, "account": "A"}],
            "insufficient_evidence",
        ),
        ("wrong_case", [{"id": 2, "account": "b"}], "insufficient_evidence"),
        ("duplicate", [{"id": 1}], "insufficient_evidence"),
        ("omitted", [{"id": 1}], "insufficient_evidence"),
        ("empty", [{"id": 1}], "insufficient_evidence"),
        ("invalid", [{"id": 1}], "unverified"),
    ],
)
async def test_required_rows_match_on_the_same_record(
    monkeypatch: pytest.MonkeyPatch, mode: str, rows: list[dict[str, Any]], expected: str
) -> None:
    await _check_approval(
        monkeypatch, mode, expected, {"distinct_by": ["id"], "required_rows": rows}
    )


@pytest.mark.parametrize(
    "change",
    [
        {"distinct_by": None},
        {"distinct_by": ["id", "account"], "required_rows": [{"id": 1}]},
        {"required_rows": []},
        {"required_rows": ({"id": 1},)},
        {"required_rows": [{"id": True}]},
        {"required_rows": [{"id": 1, "unknown": "B"}]},
        {"required_rows": [{"id": 1, "account": 1}]},
        {"required_rows": [{"id": 1, "note": "optional"}]},
        {"required_rows": [{"id": 1}, {"id": 1.0, "account": "B"}]},
        {"required_rows": [{"id": 1}, {"id": 2}], "row_limit": 1},
        {"maximum_rows": 0},
        {"all_rows_match": [ACCOUNT]},
        {"expected_keys": [{"id": 2}]},
    ],
)
def test_required_rows_reject_invalid_constraints(change: dict[str, Any]) -> None:
    step = {
        **EXTRACT,
        "fields": FIELDS,
        "distinct_by": ["id"],
        "required_rows": [{"id": 1, "account": "B"}],
    }
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, **change})


@pytest.mark.parametrize("mode", ["expected", "failure", "readiness", "capacity"])
def test_required_rows_must_allow_row_predicates(mode: str) -> None:
    step: dict[str, Any] = {**EXTRACT, "fields": FIELDS[:2], "distinct_by": ["id"]}
    row = [ACCOUNT, {**FIELDS[1], "value": 1}]
    if mode == "readiness":
        step["wait_before_extract"] = {
            "evidence": {"kind": "row", "collection_kind": "table", "fields": row}
        }
        step["recheck_readiness"] = True
    elif mode == "failure":
        step.update(
            expected_row=[{**ACCOUNT, "value": "B"}, row[1]],
            failure_row=row,
            branches={"satisfied": 2, "failed": 3},
        )
    else:
        step["expected_row"] = row
    if mode == "capacity":
        step["maximum_rows"] = 1
    BrowserWorkflowStep.model_validate(step)
    key = 2 if mode == "capacity" else 1
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "required_rows": [{"id": key, "account": "B"}]})


@pytest.mark.parametrize("bound", ["row_limit", "maximum_rows"])
@pytest.mark.parametrize("branch", ["expected_row", "failure_row"])
def test_required_and_readiness_keys_must_fit_each_branch(bound: str, branch: str) -> None:
    def row(key: int) -> list[dict[str, Any]]:
        return [ACCOUNT, {**FIELDS[1], "value": key}]

    evidence: dict[str, Any] = {"kind": "row", "collection_kind": "table", "fields": row(2)}
    if bound == "row_limit":
        evidence["row_limit"] = 2
    step = {
        **EXTRACT,
        "fields": FIELDS[:2],
        "distinct_by": ["id"],
        bound: 2,
        "required_rows": [{"id": 1}],
        "wait_before_extract": {"evidence": evidence},
        "recheck_readiness": True,
        "expected_row": row(2),
        "failure_row": row(1),
        "branches": {"satisfied": 2, "failed": 3},
    }
    BrowserWorkflowStep.model_validate(step)
    with pytest.raises(ValidationError, match="no room for row evidence"):
        BrowserWorkflowStep.model_validate({**step, branch: row(3)})


def test_expected_keys_bind_the_reviewed_recipe() -> None:
    document = deepcopy(CATALOG["recipes"][0])
    step: dict[str, Any] = {**EXTRACT, "fields": FIELDS, "distinct_by": ["id"]}
    document["steps"].insert(1, step)

    def digest() -> str:
        return _definition(BrowserWorkflowRecipe.model_validate(document))

    legacy = digest()
    step["expected_keys"] = None
    assert digest() == legacy
    step["expected_keys"] = [{"id": 1}, {"id": 2}]
    first = digest()
    step["expected_keys"] = [{"id": 1}, {"id": 3}]
    assert len({legacy, first, digest()}) == 3


@pytest.mark.parametrize(
    "keys",
    [
        [],
        [{"id": 1}, {"id": 1.0}],
        [{"other": 1}],
        [{"id": 1, "account": "A"}],
        [{"id": None}],
        [{"id": True}],
        [{"id": "1"}],
        [{"id": float("inf")}],
        {"id": 1},
        ({"id": 1},),
        [1],
    ],
)
def test_expected_keys_are_distinct_and_typed(keys: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**EXTRACT, "fields": FIELDS, "distinct_by": ["id"], "expected_keys": keys}
        )


@pytest.mark.parametrize(
    "change",
    [
        {"distinct_by": None},
        {"row_limit": 1},
        {"minimum_rows": 3},
        {"maximum_rows": 1},
        {"all_rows_match": [ACCOUNT]},
        {"expected_row": [{**ACCOUNT, "value": "C"}, {**FIELDS[1], "value": 1}]},
    ],
)
def test_expected_keys_reject_incompatible_requirements(change: dict[str, Any]) -> None:
    step = {**EXTRACT, "fields": FIELDS[:2], "distinct_by": ["account"], **change}
    BrowserWorkflowStep.model_validate(step)
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**step, "expected_keys": [{"account": "A"}, {"account": "B"}]}
        )


def test_all_rows_match_binds_only_reviewed_values() -> None:
    document = deepcopy(CATALOG["recipes"][0])
    step: dict[str, Any] = {**EXTRACT, "fields": FIELDS}
    document["steps"].insert(1, step)

    def digest() -> str:
        return _definition(BrowserWorkflowRecipe.model_validate(document))

    legacy = digest()
    step["all_rows_match"] = None
    assert digest() == legacy
    step["all_rows_match"] = [ACCOUNT]
    account_a = digest()
    step["all_rows_match"] = [{**ACCOUNT, "value": "B"}]
    assert len({legacy, account_a, digest()}) == 3


@pytest.mark.parametrize(
    "constraint",
    [
        [],
        (ACCOUNT,),
        ACCOUNT,
        [ACCOUNT, ACCOUNT],
        [ACCOUNT] * 9,
        [{**ACCOUNT, "name": "unknown"}],
        [{**ACCOUNT, "column": 0}],
        [{**ACCOUNT, "type": "integer", "value": 1}],
        [{**ACCOUNT, "value": 1}],
        [{**ACCOUNT, "value": ""}],
        [{**ACCOUNT, "value": "x" * 257}],
        [{**ACCOUNT, "selector": "td"}],
        [{**FIELDS[2], "required": True, "value": "note"}],
        [{**FIELDS[1], "value": True}],
    ],
)
def test_all_rows_match_requires_a_typed_subset_of_required_fields(constraint: Any) -> None:
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate(
            {**EXTRACT, "fields": FIELDS, "all_rows_match": constraint}
        )


@pytest.mark.parametrize("mode", ["empty", "duplicate", "expected", "failure", "readiness"])
def test_all_rows_match_rejects_incompatible_requirements(mode: str) -> None:
    fields = FIELDS[:2]
    step: dict[str, Any] = {**EXTRACT, "fields": fields}
    other = [{**ACCOUNT, "value": "B"}, {**FIELDS[1], "value": 1}]
    if mode == "empty":
        step["maximum_rows"] = 0
    elif mode == "duplicate":
        step["fields"] = [*fields, FIELDS[0]]
    elif mode == "readiness":
        step["wait_before_extract"] = {
            "evidence": {"kind": "row", "collection_kind": "table", "fields": other}
        }
        step["recheck_readiness"] = True
    elif mode == "expected":
        step["expected_row"] = other
    else:
        step.update(
            expected_row=[ACCOUNT, other[1]],
            failure_row=other,
            branches={"satisfied": 2, "failed": 3},
        )
    BrowserWorkflowStep.model_validate(step)
    with pytest.raises(ValidationError):
        BrowserWorkflowStep.model_validate({**step, "all_rows_match": [ACCOUNT]})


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
        BrowserWorkflowStep.model_validate({**step, "required_rows": [{"id": 1}]})
    with pytest.raises(ValidationError, match="workflow step mixes modes"):
        BrowserWorkflowStep.model_validate({**step, "expected_keys": [{"id": 1}]})
    with pytest.raises(ValidationError, match="workflow step mixes modes"):
        BrowserWorkflowStep.model_validate({**step, "distinct_by": ["id"]})
    with pytest.raises(ValidationError, match="workflow step mixes modes"):
        BrowserWorkflowStep.model_validate({**step, "all_rows_match": [ACCOUNT]})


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
    await _check_approval(monkeypatch, mode, expected, {"distinct_by": key})


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("same_account", "verified"),
        ("same_pair", "verified"),
        ("mixed", "insufficient_evidence"),
        ("empty", "insufficient_evidence"),
        ("omitted", "insufficient_evidence"),
        ("source_limit", "insufficient_evidence"),
        ("row_limit", "insufficient_evidence"),
        ("byte_limit", "insufficient_evidence"),
        ("missing", "unverified"),
        ("invalid", "unverified"),
        ("numeric", "verified"),
        ("second_field", "insufficient_evidence"),
        ("distinct", "insufficient_evidence"),
    ],
)
async def test_all_rows_match_before_approval(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: str
) -> None:
    constraints = [ACCOUNT]
    if mode in {"numeric", "second_field"}:
        constraints = [{**FIELDS[1], "value": 1}, ACCOUNT]
    requirements: dict[str, Any] = {"all_rows_match": constraints}
    if mode == "distinct":
        requirements["distinct_by"] = ["id"]
    await _check_approval(monkeypatch, mode, expected, requirements)


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("reordered", "verified"),
        ("replaced", "insufficient_evidence"),
        ("swapped", "insufficient_evidence"),
        ("extra", "insufficient_evidence"),
        ("absent", "insufficient_evidence"),
        ("empty", "insufficient_evidence"),
        ("same_pair", "insufficient_evidence"),
        ("omitted", "insufficient_evidence"),
        ("source_limit", "insufficient_evidence"),
        ("row_limit", "insufficient_evidence"),
        ("byte_limit", "insufficient_evidence"),
        ("missing", "unverified"),
        ("invalid", "unverified"),
    ],
)
async def test_expected_keys_require_exact_complete_membership(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: str
) -> None:
    keys = [{"id": 2.0, "account": "B"}, {"account": "A", "id": 1}]
    if mode == "replaced":
        keys[0]["id"] = 3
    elif mode == "swapped":
        keys[0]["account"], keys[1]["account"] = "A", "B"
    elif mode == "extra":
        keys.pop(0)
    elif mode == "absent":
        keys.append({"id": 3, "account": "A"})
    await _check_approval(
        monkeypatch, mode, expected, {"distinct_by": ["id", "account"], "expected_keys": keys}
    )


async def _check_approval(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: str, requirements: dict[str, Any]
) -> None:
    catalog = deepcopy(CATALOG)
    catalog["recipes"][0]["steps"].insert(
        1, {**EXTRACT, "fields": FIELDS, **requirements, "require_complete": False}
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
            if "all_rows_match" in requirements:
                account = "B" if mode == "mixed" else "A"
            identifier = {
                "duplicate": "1.0",
                "same_pair": "1e0",
                "numeric": "1.0",
                "distinct": "1e0",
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
