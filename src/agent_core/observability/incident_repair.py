"""Prepare reviewable fixes from release source and content-free incident evidence."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_core.domain.code import CodeCheck, CodeCheckKind, CodeCheckResult
from agent_core.observability.journal import JournalIncident
from agent_core.ports.code import (
    CodeChecker,
    SourceNotTextError,
    SourcePathRefusedError,
    SourcePatternInvalidError,
    SourceTree,
)

# These ordinary product components have a reviewed, offline control suite. New
# fingerprints within them need no prewritten reproduction or canned patch.
CONTROLS = {
    "agent_core/context/estimator.py": "tests/contract/test_token_estimator_contract.py",
    "agent_core/context/budget.py": "tests/unit/test_context_budget_allocator.py",
    "agent_core/context/history.py": "tests/unit/test_context_working_state_bounds.py",
    "agent_core/folders/clustering.py": "tests/unit/test_folder_clustering.py",
    "agent_core/context/rendering.py": "tests/unit/test_context_rendering.py",
    "agent_core/context/working_state.py": "tests/unit/test_context_working_state_bounds.py",
    "agent_core/domain/recurrence.py": "tests/unit/test_interval_cadence.py",
    "agent_core/observability/reliability.py": "tests/unit/test_reliability_thresholds.py",
    "agent_core/observability/latency.py": "tests/unit/test_run_latency_cli.py",
}
ERRORS = {
    "AttributeError",
    "IndexError",
    "KeyError",
    "TypeError",
    "ValueError",
    "OverflowError",
    "ZeroDivisionError",
    "AssertionError",
}
type Generate = Callable[[str, str], Awaitable[str]]


class Regression(BaseModel):
    model_config = ConfigDict(extra="forbid")
    test: str = Field(min_length=1, max_length=7000)


class Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    old: str = Field(min_length=1, max_length=8000)
    new: str = Field(min_length=1, max_length=8000)


@dataclass(frozen=True)
class RepairResult:
    status: str
    files: dict[str, str | None] | None = None
    test_sha256: str | None = None
    controls: str | None = None
    controls_passed: int = 0


def _regression(source: str, module: str) -> bool:
    """Accept a single ordinary synchronous unit test of the named module."""
    tree = ast.parse(source)
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    if len(functions) != 1 or functions[0].name != "test_incident_regression":
        return False
    test = functions[0]
    imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    safe_imports = {module, "datetime", "decimal", "math", "zoneinfo", "collections"}
    subject_names = {
        alias.asname or alias.name
        for node in imports
        if isinstance(node, ast.ImportFrom) and node.module == module
        for alias in node.names
    }
    if not subject_names:
        return False
    for node in imports:
        names = (
            [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
        )
        if any(n not in safe_imports and not n.startswith("agent_core.domain.") for n in names):
            return False
    result_names: set[str] = set()

    def subject_value(node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in result_names
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            return subject_value(node.value)
        if isinstance(node, ast.Call):
            return (isinstance(node.func, ast.Name) and node.func.id in subject_names) or (
                isinstance(node.func, ast.Attribute) and subject_value(node.func.value)
            )
        return False

    observed = False
    for statement in test.body:
        if isinstance(statement, ast.Assign):
            derived = subject_value(statement.value)
            for target in statement.targets:
                if not isinstance(target, ast.Name) or target.id in subject_names:
                    return False
                if derived:
                    result_names.add(target.id)
                else:
                    result_names.discard(target.id)
        elif isinstance(statement, ast.Assert):
            condition = statement.test
            if (
                isinstance(condition, ast.Compare)
                and len(condition.ops) == 1
                and isinstance(condition.ops[0], (ast.Eq, ast.Is))
                and subject_value(condition.left)
            ):
                try:
                    ast.literal_eval(condition.comparators[0])
                except (ValueError, TypeError):
                    continue
                observed = True
        elif not isinstance(statement, (ast.ImportFrom, ast.Import, ast.Expr)):
            return False
    return (
        observed
        and not test.decorator_list
        and not (
            test.args.args
            or test.args.kwonlyargs
            or test.args.posonlyargs
            or test.args.vararg
            or test.args.kwarg
        )
        and all(isinstance(n, (ast.Import, ast.ImportFrom, ast.FunctionDef)) for n in tree.body)
        and not any(
            isinstance(n, (ast.Raise, ast.Try, ast.TryStar, ast.With, ast.Global, ast.Delete))
            or (isinstance(n, ast.Attribute) and n.attr.startswith("__"))
            or (
                isinstance(n, ast.Name)
                and n.id
                in {
                    "eval",
                    "exec",
                    "open",
                    "compile",
                    "__import__",
                    "globals",
                    "locals",
                    "setattr",
                    "getattr",
                    "delattr",
                    "print",
                }
            )
            for n in ast.walk(tree)
        )
    )


def _passed(result: CodeCheckResult) -> int:
    if not result.passed or result.exit_code != 0 or result.timed_out:
        return 0
    count = re.search(
        r"(?:^|\n)([1-9]\d*) passed(?:, \d+ warnings?)? in [^\n]+\Z", result.output.rstrip()
    )
    return int(count[1]) if count else 0


def _function_context(source: str, line: int) -> tuple[str, int, int] | None:
    """Keep the complete AST except the narrowest enclosing function's body."""
    module = ast.parse(source)
    functions = [
        n
        for n in ast.walk(module)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.end_lineno is not None
        and n.lineno <= line <= n.end_lineno
    ]
    if not functions:
        return None
    function = max(functions, key=lambda n: n.lineno)
    function.body = []
    return ast.dump(module), function.lineno, function.end_lineno or function.lineno


async def _component(tree: SourceTree, path: str) -> tuple[str, str, str] | None:
    """Resolve released source and an independent offline suite before sending evidence."""
    controls = CONTROLS.get(path)
    # Also recognize conventionally named suites for ordinary, dependency-free
    # computation modules. Adapters, boundaries and policy never enter discovery.
    match = re.fullmatch(
        r"agent_core/(cockpit|context|folders|knowledge|scheduling|titles)/([a-z][a-z_0-9]*)\.py",
        path,
    )
    if not controls and not match:
        return None
    try:
        source = await tree.read_text(f"src/{path}")
        if controls:
            return source, controls, await tree.read_text(controls)
        assert match is not None
        imports = [
            n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.Import, ast.ImportFrom))
        ]
        pure_modules = {
            "__future__",
            "collections",
            "dataclasses",
            "datetime",
            "decimal",
            "enum",
            "functools",
            "itertools",
            "math",
            "re",
            "statistics",
            "typing",
        }
        for node in imports:
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            if any(name.split(".")[0] not in pure_modules for name in names):
                return None
        package, stem = match.groups()
        module = path.removesuffix(".py").replace("/", ".")
        preferred = [f"tests/unit/test_{name}.py" for name in (f"{package}_{stem}", stem)]
        matches = await tree.search(
            f"from {module} import", path="tests/unit", fixed=True, maximum_bytes=4096
        )
        discovered = sorted(
            {
                row.split(":", 1)[0]
                for row in matches.lines
                if re.fullmatch(r"tests/unit/test_[a-zA-Z0-9_]+\.py", row.split(":", 1)[0])
            }
        )
        for candidate in list(dict.fromkeys([*preferred, *discovered]))[:8]:
            try:
                tests = await tree.read_text(candidate)
            except SourcePathRefusedError:
                continue
            if any(
                isinstance(n, ast.ImportFrom) and n.module == module
                for n in ast.walk(ast.parse(tests))
            ):
                return source, candidate, tests
    except (SourceNotTextError, SourcePathRefusedError, SourcePatternInvalidError, SyntaxError):
        pass
    return None


@dataclass(frozen=True)
class RepairInputs:
    path: str
    line: int
    source: str
    controls: str
    examples: str


async def inspect_repair_inputs(
    incident: JournalIncident, tree: SourceTree
) -> RepairInputs | RepairResult:
    location = incident.deepest_location or incident.location or ""
    path, _, line = location.rpartition(":")
    if (
        not line.isdecimal()
        or incident.error_class not in ERRORS
        or tree.release_id != incident.release_id
    ):
        return RepairResult("needs_investigation")
    component = await _component(tree, path)
    if component is None:
        return RepairResult("needs_investigation")
    source, controls, examples = component
    if len(source) > 64000 or int(line) not in range(1, len(source.splitlines()) + 1):
        return RepairResult("insufficient_evidence")
    return RepairInputs(path, int(line), source, controls, examples)


async def prepare_incident_repair(
    incident: JournalIncident,
    *,
    tree: SourceTree,
    checker: CodeChecker,
    generate: Generate,
    tenant: str,
    case_id: UUID,
    inputs: RepairInputs | None = None,
) -> RepairResult:
    inspected = inputs or await inspect_repair_inputs(incident, tree)
    if isinstance(inspected, RepairResult):
        return inspected
    path, line = inspected.path, inspected.line
    source, controls, examples = inspected.source, inspected.controls, inspected.examples
    target = f"src/{path}"
    test_path = f"tests/unit/test_incident_{case_id.hex}.py"
    evidence = {
        "path": target,
        "line": int(line),
        "exception": incident.error_class,
        "entry_location": incident.location,
        "cause_classes": incident.causes,
        "source": source,
        "existing_tests": examples[:16000],
    }
    module = path.removesuffix(".py").replace("/", ".")

    async def check(files: dict[str, str | None], selected: str) -> CodeCheckResult:
        return await checker.run(
            tenant_id=tenant,
            run_id=case_id,
            lease_epoch=0,
            files=dict(files),
            check=CodeCheck(kind=CodeCheckKind.PYTEST, targets=(selected,)),
        )

    try:
        response = await generate(
            "Write one deterministic, passing-after-repair behavioral pytest that reaches the "
            "reported exception using valid synthetic inputs. Exercise actual public behavior. "
            "Import the target module with from ... import. Use one zero-argument function "
            "test_incident_regression. Compare the result or its field to an expected literal. "
            "No fixtures, mocks, environmental "
            'access, injected exceptions or deliberate failures. Return JSON {"test":"..."} only. '
            "If the contract or evidence is insufficient return {}.",
            json.dumps(evidence),
        )
        test = Regression.model_validate_json(response).test
        if not _regression(test, module):
            return RepairResult("insufficient_evidence")
    except (ValidationError, SyntaxError):
        return RepairResult("insufficient_evidence")
    files: dict[str, str | None] = {test_path: test}
    red = await check(files, test_path)
    site = rf"(?m)^(?:[^\n]*?/)?{re.escape(target)}:{line}: {re.escape(incident.error_class)}\s*$"
    if not (
        red.exit_code == 1
        and not red.passed
        and not red.timed_out
        and re.search(site, red.output)
        and f"FAILED {test_path}::test_incident_regression" in red.output
        and re.search(r"(?m)^1 failed(?:, \d+ warnings?)? in ", red.output)
    ):
        return RepairResult("not_reproduced")
    digest = hashlib.sha256(test.encode()).hexdigest()
    reproduced = RepairResult("fix_unverified", {test_path: test}, digest)
    response = await generate(
        "The test reproduced the incident at the reported source line. Diagnose the cause and "
        "fix the implementation without changing tests, hiding the exception generally, or "
        'changing unrelated behavior. Return JSON {"old":"exact unique source fragment",'
        '"new":"replacement"} for one small fix to this file. Return {} if uncertain.',
        json.dumps({**evidence, "regression": test}),
    )
    try:
        patch = Replacement.model_validate_json(response)
        if source.count(patch.old) != 1 or patch.old == patch.new:
            return reproduced
        start = source.index(patch.old)
        start_line = source.count("\n", 0, start) + 1
        end_line = start_line + patch.old.removesuffix("\n").count("\n")
        # Confine the edit to the function containing the recorded fault.
        context = _function_context(source, int(line))
        if context is None or not context[1] <= start_line <= end_line <= context[2]:
            return reproduced
        updated = source.replace(patch.old, patch.new)
        change = _function_context(updated, context[1])
        if change is None or change[0] != context[0]:
            return reproduced
    except (ValidationError, SyntaxError):
        return reproduced
    files[target] = updated
    if _passed(await check(files, test_path)) != 1:
        return reproduced
    count = _passed(await check(files, controls))
    if not count:
        return reproduced
    return RepairResult("ready_for_review", files, digest, controls, count)
