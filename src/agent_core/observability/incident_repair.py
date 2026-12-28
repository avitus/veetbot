"""Prepare reviewable fixes from release source and content-free incident evidence."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.resources import files as resources
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_core.domain.code import CodeCheck, CodeCheckKind, CodeCheckResult
from agent_core.observability.boundary_repair import (
    BOUNDARIES,
    Boundary,
    checkpoint_patch,
    insert_handler,
)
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
    diagnosis: str = ""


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
class ReviewedReplay:
    """An offline regression and bounded edit reviewed together for a known failure."""

    target: str
    controls: str
    fixture: str
    digest: str
    causes: tuple[str, ...]
    green_count: int

    def load(self) -> tuple[str, Replacement]:
        folder = resources("agent_core.observability").joinpath("fixtures")
        test = folder.joinpath(self.fixture + ".py.fixture").read_text(encoding="utf-8")
        patch = folder.joinpath(self.fixture + ".patch.fixture").read_text(encoding="utf-8")
        if hashlib.sha256((test + patch).encode()).hexdigest() != self.digest:
            raise ValueError("Reviewed replay changed")
        old, new = patch.removesuffix("\n").split("\n# --- replacement ---\n")
        return test, Replacement(old=old, new=new)


_REPLAYS = {
    "mcp_session_unavailable": ReviewedReplay(
        "agent_core/mcp/runtime.py",
        "tests/unit/test_mcp_discovery_reuse.py",
        "mcp_session",
        "80fa1a0a1ea5153fdbd2c6946d695b1b23eb279693e24824e27ab4491a918a04",
        ("MCPUnavailableError", "KeyError"),
        1,
    ),
    "asyncpg_termination_cancelled": ReviewedReplay(
        "agent_core/observability/logging.py",
        "tests/unit/test_logging.py",
        "asyncpg_termination",
        "dc289072f14aa0afacb1861f6fdd07a8f255972b1f0ef0ea053bdef8f4b22db4",
        ("CancelledError",),
        3,
    ),
}


def _replay_failed(red: CodeCheckResult, event: str, test_path: str, source: str) -> bool:
    if red.exit_code != 1 or red.passed or red.timed_out:
        return False
    if event == "mcp_session_unavailable":
        # The recorded deepest frame is the dictionary lookup. Pytest reports
        # the public exception raised two lines later in the same method.
        marker = 'raise MCPUnavailableError("tool.server_unreachable") from exc'
        if source.count(marker) != 1:
            return False
        line = source.count("\n", 0, source.index(marker)) + 1
        if f"src/agent_core/mcp/runtime.py:{line}: MCPUnavailableError" not in red.output:
            return False
        failure = "test_incident_regression"
        summary = "1 failed"
    elif event == "asyncpg_termination_cancelled":
        if not re.search(
            r"(?m)^E +AssertionError: expected closed asyncpg cancellation$", red.output
        ):
            return False
        failure = "test_asyncpg_pool_termination_logging[cancelled-forced-close-confirmed]"
        summary = "1 failed, 2 passed"
    else:
        return False
    return bool(
        re.search(rf"(?m)^FAILED {re.escape(test_path + '::' + failure)}(?: - .*|)$", red.output)
        and re.search(rf"(?m)^{summary}(?:, \d+ warnings?)? in [^\n]+\Z", red.output.rstrip())
    )


@dataclass(frozen=True)
class RepairInputs:
    path: str
    line: int
    source: str
    controls: str
    examples: str
    replay: ReviewedReplay | None = None
    boundary: Boundary | None = None


async def _diagnose(incident: JournalIncident, tree: SourceTree) -> RepairResult:
    """Locate the failing operation without sending unsupported code to a model."""
    path, _, number = (incident.deepest_location or incident.location or "").rpartition(":")
    diagnosis = incident.finding
    if re.fullmatch(
        r"agent_core/(?:[a-zA-Z_][a-zA-Z0-9_]*/)*[a-zA-Z_][a-zA-Z0-9_]*\.py", path
    ) and re.fullmatch(r"[1-9][0-9]{0,6}", number):
        try:
            source = await tree.read_text("src/" + path)
            if len(source) <= 256000:
                statements = [
                    node
                    for node in ast.walk(ast.parse(source))
                    if isinstance(node, ast.stmt)
                    and node.lineno <= int(number) <= (node.end_lineno or node.lineno)
                ]
                functions = [
                    n for n in statements if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                if functions:
                    function = max(functions, key=lambda node: node.lineno)
                    statement = max(statements, key=lambda node: node.lineno)
                    operation = (
                        "raised explicitly" if isinstance(statement, ast.Raise) else "observed"
                    )
                    diagnosis += f" {incident.error_class} was {operation} in {function.name}."
        except (ValueError, OSError, SyntaxError, RecursionError):
            pass
    if len(incident.causes) > 1:
        diagnosis += " Cause chain " + " → ".join(incident.causes) + "."
    diagnosis += " No matching offline repair was established for this release."
    return RepairResult("needs_investigation", diagnosis=diagnosis.strip())


async def inspect_repair_inputs(
    incident: JournalIncident, tree: SourceTree
) -> RepairInputs | RepairResult:
    location = incident.deepest_location or incident.location or ""
    path, _, line = location.rpartition(":")
    if tree.release_id != incident.release_id:
        return RepairResult("needs_investigation")
    if boundary := BOUNDARIES.get(incident.event):
        if path != boundary.origin:
            return RepairResult("needs_investigation")
        try:
            origin = await tree.read_text("src/" + path)
            source = await tree.read_text("src/" + boundary.target)
            await tree.read_text(boundary.suite)
            anchor = boundary.locate(incident, origin, source)
        except (OSError, ValueError, SyntaxError):
            return RepairResult("insufficient_evidence")
        if anchor is None:
            return await _diagnose(incident, tree)
        return RepairInputs(boundary.target, anchor, source, boundary.suite, "", boundary=boundary)
    replay = _REPLAYS.get(incident.event)
    if replay:
        if incident.causes != replay.causes or incident.error_class != replay.causes[0]:
            return RepairResult("needs_investigation")
        try:
            source = await tree.read_text(f"src/{replay.target}")
            await tree.read_text(replay.controls)
            _, patch = replay.load()
        except (ValueError, OSError):
            return RepairResult("insufficient_evidence")
        if incident.event == "mcp_session_unavailable":
            lines = source.splitlines()
            if (
                path != replay.target
                or not line.isdecimal()
                or not 1 <= int(line) <= len(lines)
                or lines[int(line) - 1].strip() != "return self._sessions[session_id][server_id]"
            ):
                return RepairResult("needs_investigation")
        elif location:
            return RepairResult("needs_investigation")
        if source.count(patch.old) != 1:
            return RepairResult("insufficient_evidence")
        anchor = source.count("\n", 0, source.index(patch.old)) + 1
        return RepairInputs(replay.target, anchor, source, replay.controls, "", replay)
    if not line.isdecimal() or incident.error_class not in ERRORS:
        return await _diagnose(incident, tree)
    component = await _component(tree, path)
    if component is None:
        return await _diagnose(incident, tree)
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

    if inspected.boundary:
        return await _repair_boundary(incident, inspected, generate, check, test_path)
    if inspected.replay:
        test, patch = inspected.replay.load()
        files: dict[str, str | None] = {test_path: test}
        red = await check(files, test_path)
        if not _replay_failed(red, incident.event, test_path, source):
            return RepairResult("not_reproduced")
    else:
        try:
            response = await generate(
                "Write one deterministic, passing-after-repair behavioral pytest that reaches the "
                "reported exception using valid synthetic inputs. Exercise actual public behavior. "
                "Import the target module with from ... import. Use one zero-argument function "
                "test_incident_regression. Compare the result or its field to an expected literal. "
                "No fixtures, mocks, environmental "
                "access, injected exceptions or deliberate failures. "
                'Return JSON {"test":"..."} only. '
                "If the contract or evidence is insufficient return {}.",
                json.dumps(evidence),
            )
            test = Regression.model_validate_json(response).test
            if not _regression(test, module):
                return RepairResult("insufficient_evidence")
        except (ValidationError, SyntaxError):
            return RepairResult("insufficient_evidence")
        files = {test_path: test}
        red = await check(files, test_path)
        site = (
            rf"(?m)^(?:[^\n]*?/)?{re.escape(target)}:{line}: {re.escape(incident.error_class)}\s*$"
        )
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
    if not inspected.replay:
        response = await generate(
            "The test reproduced the incident at the reported source line. Diagnose the cause and "
            "fix the implementation without changing tests, hiding the exception generally, or "
            'changing unrelated behavior. Return JSON {"old":"exact unique source fragment",'
            '"new":"replacement"} for one small fix to this file. Return {} if uncertain.',
            json.dumps({**evidence, "regression": test}),
        )
        try:
            patch = Replacement.model_validate_json(response)
        except ValidationError:
            return reproduced
    try:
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
    expected = inspected.replay.green_count if inspected.replay else 1
    if _passed(await check(files, test_path)) != expected:
        return reproduced
    count = _passed(await check(files, controls))
    if not count:
        return reproduced
    return RepairResult("ready_for_review", files, digest, controls, count)


async def _repair_boundary(
    incident: JournalIncident,
    inputs: RepairInputs,
    generate: Generate,
    check: Callable[[dict[str, str | None], str], Awaitable[CodeCheckResult]],
    test_path: str,
) -> RepairResult:
    boundary = inputs.boundary
    assert boundary
    checkpoint = boundary.probe == "checkpoint"
    context = _function_context(inputs.source, inputs.line)
    if not context:
        return RepairResult("insufficient_evidence")
    excerpt = "\n".join(inputs.source.splitlines()[context[1] - 1 : context[2]])
    evidence = {
        "failure": incident.error_class,
        "origin": incident.deepest_location,
        "handler": excerpt[:16000],
        "diagnosis": incident.finding,
        "reason_code": boundary.reason,
        "retryable": boundary.retryable,
        "probe": boundary.harness(),
    }
    test: str | None
    if checkpoint:
        test = boundary.harness()
    else:
        response = await generate(
            'Diagnose the failure and write only the new async pytest as JSON {"test":"..."}. '
            "Use async def test_incident_regression() -> None: with result = await probe(literal). "
            "Choose a valid short synthetic argument to exercise the incident. For a "
            "builder use an integer exit code above 1. "
            "Use exactly four assertions in order: result.ok is False, result.failure is not None, "
            "result.failure.reason_code == the specified string, "
            "result.failure.retryable is the specified boolean. "
            "No imports, decorators or extra code. If unsupported return {}.",
            json.dumps(evidence),
        )
        try:
            test = boundary.test(Regression.model_validate_json(response).test)
        except (ValueError, SyntaxError):
            return RepairResult("insufficient_evidence")
        if not test:
            return RepairResult("insufficient_evidence")
    files: dict[str, str | None] = {test_path: test}
    red = await check(files, test_path)
    location = re.escape("src/" + str(incident.deepest_location))
    expected = (
        r"^E +Failed: attempted finalization without loading the durable checkpoint$"
        if checkpoint
        else rf"^{location}: {incident.error_class}$"
    )
    if (
        red.passed
        or red.timed_out
        or red.exit_code != 1
        or not re.search(expected, red.output, re.M)
        or not re.search(
            rf"^FAILED {re.escape(test_path)}::test_incident_regression(?: - .*|)$",
            red.output,
            re.M,
        )
        or not re.search(r"(?m)^1 failed(?:, \d+ warnings?)? in [^\n]+\Z", red.output.rstrip())
    ):
        return RepairResult("not_reproduced")
    digest = hashlib.sha256(test.encode()).hexdigest()
    reproduced = RepairResult("fix_unverified", dict(files), digest)
    if checkpoint:
        updated = checkpoint_patch(inputs.source)
    else:
        response = await generate(
            "The regression reproduced the reported exception. Write the typed failure return "
            'for a new except clause, as JSON {"statement":"return ToolResult(...)"}. '
            "Use exactly ToolResult(ok=False, content=[], "
            "failure=ToolFailure(kind=ToolFailureKind.UPSTREAM_ERROR, "
            "reason_code=the specified literal, detail=a short actionable plain English "
            "string using only letters, spaces and punctuation comma period or hyphen, "
            "retryable=the specified boolean)). Do not suggest redispatching a rejected operation. "
            "No exception text, credentials, or other code.",
            json.dumps({**evidence, "regression": test}),
        )
        try:
            statement = boundary.handler(json.loads(response)["statement"])
            if not statement:
                return reproduced
            updated = insert_handler(inputs.source, inputs.line, boundary, statement)
        except (KeyError, TypeError, ValueError, SyntaxError):
            return reproduced
    if not updated or updated == inputs.source:
        return reproduced
    files["src/" + inputs.path] = updated
    if _passed(await check(files, test_path)) != 1:
        return reproduced
    count = _passed(await check(files, inputs.controls))
    if not count:
        return reproduced
    return RepairResult("ready_for_review", files, digest, inputs.controls, count)
