"""Reviewed, finite browser recipes with semantic targets and positive completion checks."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from agent_core.domain.browser import (
    BrowserAction,
    BrowserCondition,
    browser_origin,
    normalize_browser_origin,
)
from agent_core.domain.browser_evidence import BrowserRegionEvidence, BrowserRowField
from agent_core.domain.browser_extraction import BrowserExtractionField

type BrowserWorkflowValues = Annotated[
    dict[StrictStr, StrictStr | StrictInt | StrictFloat | StrictBool],
    Field(strict=True, min_length=1, max_length=8),
]


class BrowserWorkflowBranches(BaseModel):
    """Reviewed forward destinations for two positively observed alternatives."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    satisfied: int = Field(ge=0, le=16, strict=True)
    failed: int = Field(ge=0, le=16, strict=True)


class BrowserWorkflowStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["navigate", "observe", "act", "extract", "collect_feed"]
    url: str | None = Field(default=None, max_length=4096)
    role: str | None = Field(default=None, min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=1024)
    action: str | None = None
    value: str | None = Field(default=None, max_length=4096)
    key: str | None = None
    delta_y: int | None = None
    postcondition: BrowserCondition | None = None
    precondition: BrowserCondition | None = None
    recheck_precondition: bool = Field(default=False, strict=True)
    recheck_precondition_on_completion: bool = Field(default=False, strict=True)
    recheck_branch: bool = Field(default=False, strict=True)
    target_region: BrowserRegionEvidence | None = None
    recheck_region: bool = Field(default=False, strict=True)
    recheck_destination: bool = Field(default=False, strict=True)
    recheck_destination_on_completion: bool = Field(default=False, strict=True)
    collection_kind: Literal["table", "list", "form"] | None = None
    index: int = Field(default=0, ge=0, le=15)
    fields: list[BrowserExtractionField] = Field(default_factory=list, max_length=8)
    row_limit: int = Field(default=20, ge=1, le=50)
    minimum_rows: int = Field(default=0, ge=0, le=50, strict=True)
    maximum_rows: int | None = Field(default=None, ge=0, le=50, strict=True)
    distinct_by: list[StrictStr] | None = Field(
        default=None, min_length=1, max_length=8, strict=True
    )
    expected_keys: list[BrowserWorkflowValues] | None = Field(
        default=None, min_length=1, max_length=50, strict=True
    )
    required_rows: list[BrowserWorkflowValues] | None = Field(
        default=None, min_length=1, max_length=50, strict=True
    )
    all_rows_match: list[BrowserRowField] | None = Field(
        default=None, min_length=1, max_length=8, strict=True
    )
    require_complete: bool = Field(default=False, strict=True)
    retry_stale: bool = Field(default=False, strict=True)
    wait_before_extract: BrowserCondition | None = None
    recheck_readiness: bool = Field(default=False, strict=True)
    expected_row: list[BrowserRowField] | None = Field(default=None, min_length=1, max_length=8)
    failure_row: list[BrowserRowField] | None = Field(default=None, min_length=1, max_length=8)
    branches: BrowserWorkflowBranches | None = None

    @model_validator(mode="after")
    def closed_step(self) -> BrowserWorkflowStep:
        permitted = {
            "navigate": {"kind", "url", "postcondition"},
            "observe": {"kind", "postcondition", "branches", "recheck_destination"},
            "act": {
                "kind",
                "role",
                "name",
                "action",
                "value",
                "key",
                "delta_y",
                "postcondition",
                "precondition",
                "recheck_precondition",
                "recheck_precondition_on_completion",
                "recheck_branch",
                "target_region",
                "recheck_region",
                "recheck_destination",
                "recheck_destination_on_completion",
            },
            "extract": {
                "kind",
                "collection_kind",
                "index",
                "fields",
                "row_limit",
                "minimum_rows",
                "maximum_rows",
                "distinct_by",
                "expected_keys",
                "required_rows",
                "all_rows_match",
                "require_complete",
                "retry_stale",
                "wait_before_extract",
                "recheck_readiness",
                "recheck_branch",
                "recheck_destination",
                "expected_row",
                "failure_row",
                "branches",
            },
            "collect_feed": {"kind", "role", "name"},
        }[self.kind]
        if not self.model_fields_set <= permitted:
            raise ValueError("workflow step mixes modes")
        if self.branches is not None:
            if self.kind == "extract":
                if self.expected_row is None or self.failure_row is None:
                    raise ValueError("extraction branches require two positive row predicates")
            elif self.postcondition is None or self.postcondition.failure_evidence is None:
                raise ValueError("read branches require positive success and failure predicates")
        if self.failure_row is not None and (
            self.branches is None or self.failure_row == self.expected_row
        ):
            raise ValueError("failure rows require branches and distinct expected values")
        if self.kind == "navigate":
            browser_origin(self.url or "")
        elif self.kind == "collect_feed":
            if not self.role or not self.name:
                raise ValueError("feed collection requires a semantic scroll anchor")
        elif self.kind == "act":
            if not self.role or not self.name or self.postcondition is None:
                raise ValueError("actions require a unique semantic target and postcondition")
            if self.recheck_region and self.target_region is None:
                raise ValueError("rechecking a region requires a target region")
            if self.recheck_precondition_on_completion and not self.recheck_precondition:
                raise ValueError("completion rechecks require recheck_precondition")
            if self.recheck_destination_on_completion and not (
                self.recheck_destination or self.recheck_branch
            ):
                raise ValueError("completion requires a destination check during target discovery")
            if self.recheck_precondition:
                if self.precondition is None:
                    raise ValueError("rechecking action readiness requires a precondition")
                if (
                    self.precondition.evidence is not None
                    and self.precondition.evidence.kind == "row"
                ):
                    raise ValueError("precondition rechecks require capture-local evidence")
            BrowserAction.model_validate(
                {
                    "kind": self.action,
                    "expected_revision": "current",
                    "ref": "current",
                    **self.action_values(),
                }
            )
        elif self.kind == "extract" and (self.collection_kind is None or not self.fields):
            raise ValueError("extraction requires a collection and fields")
        if self.minimum_rows > self.row_limit:
            raise ValueError("minimum rows exceeds the extraction row limit")
        if self.maximum_rows is not None:
            if not self.minimum_rows <= self.maximum_rows <= self.row_limit:
                raise ValueError("maximum rows must be between minimum rows and the row limit")
            if self.maximum_rows == 0 and self.expected_row is not None:
                raise ValueError("an expected row requires a positive maximum")
        if self.distinct_by is not None:
            names = {field.name for field in self.fields}
            required = {field.name for field in self.fields if field.required}
            key = set(self.distinct_by)
            if (
                len(names) != len(self.fields)
                or len(key) != len(self.distinct_by)
                or not key <= required
            ):
                raise ValueError("distinct_by requires unique names of required extraction fields")
        readiness_row = None
        if self.recheck_readiness:
            if self.wait_before_extract is None:
                raise ValueError("rechecking readiness requires wait_before_extract")
            evidence = self.wait_before_extract.evidence
            if evidence is not None and evidence.kind == "row":
                if (
                    evidence.collection_kind != self.collection_kind
                    or evidence.index != self.index
                    or evidence.row_limit != self.row_limit
                    or self.maximum_rows == 0
                ):
                    raise ValueError("row readiness requires a matching, nonempty extraction")
                readiness_row = evidence.fields
        for row in (self.expected_row, self.failure_row, readiness_row):
            if row is not None and (
                len({field.name for field in row}) != len(row)
                or [field.model_dump(exclude={"value"}) for field in row]
                != [field.model_dump() for field in self.fields]
            ):
                raise ValueError("expected row must match the extraction fields exactly")
        if self.all_rows_match is not None:
            fields = {field.name: field.model_dump() for field in self.fields}
            constraints = self.all_rows_match
            if (
                len(fields) != len(self.fields)
                or len({field.name for field in constraints}) != len(constraints)
                or any(
                    fields.get(field.name) != field.model_dump(exclude={"value"})
                    for field in constraints
                )
            ):
                raise ValueError("all_rows_match requires distinct required extraction fields")
            if self.maximum_rows == 0:
                raise ValueError("all_rows_match requires a nonempty extraction")
            for row in (self.expected_row, self.failure_row, readiness_row):
                if row is not None and any(field not in row for field in constraints):
                    raise ValueError("row evidence conflicts with all_rows_match")
        if self.expected_keys is not None or self.required_rows is not None:
            self._validate_keyed_rows(readiness_row)
        return self

    def _validate_keyed_rows(self, readiness_row: list[BrowserRowField] | None) -> None:
        if self.distinct_by is None:
            raise ValueError("keyed row requirements need distinct_by")
        maximum = self.maximum_rows if self.maximum_rows is not None else self.row_limit
        if (
            self.expected_keys is not None
            and not self.minimum_rows <= len(self.expected_keys) <= maximum
        ):
            raise ValueError("expected_keys conflicts with the extraction row bounds")
        if self.required_rows is not None and len(self.required_rows) > maximum:
            raise ValueError("required_rows exceeds the extraction row bounds")
        fields = {field.name: field for field in self.fields}
        names = self.distinct_by
        key_fields = set(names)
        exact_rows = self.expected_keys or []
        required_rows = self.required_rows or []
        for values in exact_rows:
            if values.keys() != key_fields:
                raise ValueError("each expected key must specify exactly the distinct_by fields")
        for values in exact_rows + required_rows:
            if not key_fields <= values.keys() <= fields.keys():
                raise ValueError(
                    "required rows must include the key and use only extraction fields"
                )
            for name, value in values.items():
                BrowserRowField.model_validate({**fields[name].model_dump(), "value": value})
            for field in self.all_rows_match or ():
                if field.name in values and values[field.name] != field.value:
                    raise ValueError("keyed row conflicts with all_rows_match")

        def key_for(record: BrowserWorkflowValues) -> tuple[object, ...]:
            return tuple(record[name] for name in names)

        keys = {key_for(record) for record in exact_rows}
        required = {key_for(record): record for record in required_rows}
        if len(keys) != len(exact_rows) or len(required) != len(required_rows):
            raise ValueError("each list must specify distinct keys")
        if keys and not required.keys() <= keys:
            raise ValueError("required_rows conflicts with expected_keys")
        # Readiness must coexist with either branch, but the two outcomes are alternatives.
        shared_keys = set(required)
        for row in (readiness_row, self.expected_row, self.failure_row):
            if row is not None:
                values = {field.name: field.value for field in row}
                key = key_for(values)
                if keys and key not in keys:
                    raise ValueError("row evidence conflicts with expected_keys")
                if key in required and not required[key].items() <= values.items():
                    raise ValueError("row evidence conflicts with required_rows")
                if len(shared_keys | {key}) > maximum:
                    raise ValueError("no room for row evidence alongside required_rows")
                if row is readiness_row:
                    shared_keys.add(key)

    def action_values(self) -> dict[str, str | int]:
        return {
            key: value
            for key in ("value", "key", "delta_y")
            if (value := getattr(self, key)) is not None
        }


class BrowserWorkflowRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    version: int = Field(ge=1, le=10000, strict=True)
    origin: str
    intents: list[str] = Field(default_factory=list, max_length=8)
    intent_sha256: list[str] = Field(default_factory=list, max_length=8)
    steps: list[BrowserWorkflowStep] = Field(min_length=1, max_length=16)
    maximum_seconds: int = Field(default=900, ge=1, le=900, strict=True)

    @field_validator("origin")
    @classmethod
    def normalized_origin(cls, value: str) -> str:
        return normalize_browser_origin(value)

    def branch_sources(self, index: int) -> set[int]:
        """Find every reachable predecessor in the forward-only recipe."""
        reachable = {0}
        sources: set[int] = set()
        for source, step in enumerate(self.steps[:index]):
            if source not in reachable:
                continue
            destinations = (
                {step.branches.satisfied, step.branches.failed}
                if step.branches is not None
                else {source + 1}
            )
            reachable.update(destinations)
            if index in destinations:
                sources.add(source)
        return sources

    @model_validator(mode="after")
    def confined_recipe(self) -> BrowserWorkflowRecipe:
        import re

        if not self.intents and not self.intent_sha256:
            raise ValueError("workflow requires exact intent evidence")
        if any(not re.fullmatch(r"[0-9a-f]{64}", digest) for digest in self.intent_sha256):
            raise ValueError("workflow intent digests must be SHA-256")
        if any(not intent.strip() or len(intent) > 512 for intent in self.intents):
            raise ValueError("workflow intent is empty or too long")
        if self.steps[0].kind != "navigate":
            raise ValueError("workflow starts with a scoped navigation")
        if any(
            step.url is not None and browser_origin(step.url) != self.origin for step in self.steps
        ):
            raise ValueError("workflow navigation leaves its origin")
        for index, step in enumerate(self.steps):
            if step.recheck_branch:
                sources = self.branch_sources(index)
                if not sources:
                    raise ValueError("branch rechecks require a reachable step")
                for source in sources:
                    read = self.steps[source]
                    if read.kind != "observe" or read.branches is None:
                        raise ValueError("every path must branch directly from an observation")
                    if step.recheck_destination_on_completion and not read.recheck_destination:
                        raise ValueError("every incoming branch must verify its destination")
                    assert read.postcondition is not None
                    evidence = read.postcondition.evidence
                    if evidence is not None and evidence.kind == "row":
                        raise ValueError("branch rechecks require capture-local evidence")
            if step.recheck_destination:
                previous = self.steps[index - 1] if index else None
                if (
                    previous is None
                    or previous.kind != "navigate"
                    or previous.postcondition is None
                ):
                    raise ValueError(
                        "destination rechecks require a preceding conditioned navigation"
                    )
                if (
                    previous.postcondition.evidence is not None
                    and previous.postcondition.evidence.kind == "row"
                ):
                    raise ValueError("destination rechecks require capture-local evidence")
                if (
                    step.kind in {"observe", "extract"} or step.recheck_destination_on_completion
                ) and self.branch_sources(index) != {index - 1}:
                    raise ValueError("every path to the step must verify the destination")
            if step.branches is not None and any(
                not index < target <= len(self.steps)
                for target in (step.branches.satisfied, step.branches.failed)
            ):
                raise ValueError("workflow branches must move forward within the recipe")
        if any(step.kind == "collect_feed" for step in self.steps) and (
            self.origin != "https://x.com"
            or len(self.steps) != 2
            or self.steps[0].url != "https://x.com/home"
            or self.steps[1].kind != "collect_feed"
        ):
            raise ValueError("the reviewed feed recipe only reads the X home feed")
        return self


class BrowserWorkflowCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    recipes: list[BrowserWorkflowRecipe] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_definitions(self) -> BrowserWorkflowCatalog:
        if len({recipe.id for recipe in self.recipes}) != len(self.recipes):
            raise ValueError("workflow identifiers must be unique")
        return self
