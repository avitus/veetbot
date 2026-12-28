"""Only a matching red, unchanged green regression and passing controls earn a draft."""

import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from agent_core.adapters.code.source_tree import FilesystemSourceTree
from agent_core.domain.code import CodeCheckResult
from agent_core.observability.incident_repair import prepare_incident_repair
from agent_core.observability.journal import JournalIncident

CASE = UUID(int=17)
SOURCE = "src/agent_core/context/estimator.py"
CONTROL = "tests/contract/test_token_estimator_contract.py"
TEST = f"tests/unit/test_incident_{CASE.hex}.py"
REGRESSION = (
    "from agent_core.context.estimator import estimate\n"
    "def test_incident_regression():\n    assert estimate(6) == 2\n"
)
RED = f"{SOURCE}:2: ZeroDivisionError\nFAILED {TEST}::test_incident_regression\n1 failed in 0.01s"
INCIDENT = JournalIncident(
    release_id="release",
    fingerprint="a" * 64,
    event="service_error",
    error_class="ZeroDivisionError",
    location=None,
    deepest_location=SOURCE[4:] + ":2",
    occurrences=1,
    run_outcomes={},
    finding="",
    causes=(),
    impact="",
    outcome="unresolved",
)


@pytest.mark.parametrize(
    ("red", "regression", "patch", "control", "status"),
    [
        (RED, REGRESSION, "n / 3", "6 passed", "ready_for_review"),
        (
            RED,
            REGRESSION.replace("== 2", "== 2 or True"),
            "n / 3",
            "6 passed",
            "insufficient_evidence",
        ),
        (RED.replace(":2:", ":9:"), REGRESSION, "n / 3", "6 passed", "not_reproduced"),
        (
            RED.replace("ZeroDivisionError", "KeyError"),
            REGRESSION,
            "n / 3",
            "6 passed",
            "not_reproduced",
        ),
        (
            RED.replace("::test_incident_", "::different_"),
            REGRESSION,
            "n / 3",
            "6 passed",
            "not_reproduced",
        ),
        (
            RED,
            REGRESSION.replace("assert estimate(6) == 2", "raise ValueError()"),
            "n / 3",
            "6 passed",
            "insufficient_evidence",
        ),
        (
            RED,
            REGRESSION.replace("assert estimate(6) == 2", "estimate(6)\n    assert True"),
            "n / 3",
            "6 passed",
            "insufficient_evidence",
        ),
        (RED, REGRESSION, "n / 3\n\nimport sys", "6 passed", "fix_unverified"),
        (RED, REGRESSION, "invalid syntax", "6 passed", "fix_unverified"),
        (RED, REGRESSION, "n / 3", "1 passed, 1 skipped", "fix_unverified"),
    ],
)
async def test_review_verdict(
    tmp_path: Path, red: str, regression: str, patch: str, control: str, status: str
) -> None:
    for path, contents in (
        (SOURCE, "def estimate(n):\n    return n / 0\n"),
        (CONTROL, "# released control\n"),
    ):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents)
    generate = AsyncMock(
        side_effect=[json.dumps({"test": regression}), json.dumps({"old": "n / 0", "new": patch})]
    )
    checker = AsyncMock()
    checker.run.side_effect = [
        CodeCheckResult(passed=False, exit_code=1, output=red),
        CodeCheckResult(passed=True, exit_code=0, output="1 passed in 0.01s"),
        CodeCheckResult(passed=True, exit_code=0, output=f"{control} in 0.01s"),
    ]
    result = await prepare_incident_repair(
        INCIDENT,
        tree=FilesystemSourceTree(tmp_path, release_id="release"),
        checker=checker,
        generate=generate,
        tenant="local",
        case_id=CASE,
    )
    assert result.status == status
    if status == "ready_for_review":
        assert result.files == {SOURCE: "def estimate(n):\n    return n / 3\n", TEST: REGRESSION}
        assert result.controls_passed == 6
        assert [call.kwargs["check"].targets for call in checker.run.await_args_list] == [
            (TEST,),
            (TEST,),
            (CONTROL,),
        ]
    elif status == "fix_unverified":
        assert result.files == {TEST: REGRESSION}
    else:
        assert result.files is None
    if status in ("insufficient_evidence", "not_reproduced"):
        assert generate.await_count == 1


async def test_worker_does_not_generate_for_unscoped_source(tmp_path: Path) -> None:
    generate = AsyncMock()
    result = await prepare_incident_repair(
        INCIDENT.model_copy(update={"deepest_location": "agent_core/policy/engine.py:32"}),
        tree=FilesystemSourceTree(tmp_path, release_id="release"),
        checker=AsyncMock(),
        generate=generate,
        tenant="local",
        case_id=CASE,
    )
    assert result.status == "needs_investigation"
    generate.assert_not_awaited()


@pytest.mark.parametrize(
    ("package", "suite"), [("folders", "folders_similarity"), ("scheduling", "cadence_distance")]
)
async def test_new_computation_module_discovers_its_existing_unit_control(
    tmp_path: Path, package: str, suite: str
) -> None:
    source = f"agent_core/{package}/similarity.py"
    control = f"tests/unit/test_{suite}.py"
    for name, contents in (
        ("src/" + source, "def score(n):\n    return n / 0\n"),
        (control, f"from agent_core.{package}.similarity import score\n"),
    ):
        file = tmp_path / name
        file.parent.mkdir(parents=True)
        file.write_text(contents)
    test = REGRESSION.replace("context.estimator", f"{package}.similarity").replace(
        "estimate", "score"
    )
    generate = AsyncMock(
        side_effect=[json.dumps({"test": test}), json.dumps({"old": "/ 0", "new": "/ 3"})]
    )
    checker = AsyncMock()
    checker.run.side_effect = [
        CodeCheckResult(passed=False, exit_code=1, output=RED.replace(SOURCE, "src/" + source)),
        CodeCheckResult(passed=True, exit_code=0, output="1 passed in 0.01s"),
        CodeCheckResult(passed=True, exit_code=0, output="3 passed in 0.01s"),
    ]
    result = await prepare_incident_repair(
        INCIDENT.model_copy(update={"deepest_location": source + ":2"}),
        tree=FilesystemSourceTree(tmp_path, release_id="release"),
        checker=checker,
        generate=generate,
        tenant="local",
        case_id=CASE,
    )
    assert result.status == "ready_for_review" and result.controls == control
    assert checker.run.await_args_list[0].kwargs["files"] == {TEST: test}


def test_disabled_repair_worker_is_inert_even_without_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from agent_core.cli.main import app

    monkeypatch.delenv("AGENT_INCIDENT_REPAIR_ENABLED", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    response = CliRunner().invoke(app, ["run", "repair-incident"])
    assert response.exit_code == 0 and response.output.strip() == "disabled"


@pytest.mark.parametrize(
    ("event", "kind", "path", "line", "causes", "control"),
    [
        (
            "mcp_session_unavailable",
            "MCPUnavailableError",
            "mcp/runtime.py",
            4,
            ("MCPUnavailableError", "KeyError"),
            "test_mcp_discovery_reuse.py",
        ),
        (
            "asyncpg_termination_cancelled",
            "CancelledError",
            "observability/logging.py",
            None,
            ("CancelledError",),
            "test_logging.py",
        ),
    ],
)
async def test_reviewed_replay_requires_exact_failure_and_controls(
    tmp_path: Path,
    event: str,
    kind: str,
    path: str,
    line: int | None,
    causes: tuple[str, ...],
    control: str,
) -> None:
    from agent_core.observability.incident_repair import RepairInputs, inspect_repair_inputs

    # Keep a pre-fix specimen even once the owner promotes the review branch.
    runtime = """class MCPRuntime:
    def _connection(self, session_id, server_id):
        try:
            return self._sessions[session_id][server_id]
        except KeyError as exc:
            raise MCPUnavailableError("tool.server_unreachable") from exc

    async def call_tool(
        self, context, spec,
        remote_name: str,
        arguments: dict[str, Any],
    ) -> ToolResult:
        if spec.server_id is None:
            raise ConflictError("MCP tool has no server id")
        connection = self._connection(context.session_id, spec.server_id)
"""
    logging_source = """def configure_logging():
    handler = _ServiceLogHandler(sys.stdout)
    handler.setFormatter(
        formatter
    )
"""
    source_file = tmp_path / "src/agent_core" / path
    source_file.parent.mkdir(parents=True)
    source_file.write_text(runtime if line else logging_source)
    suite = tmp_path / "tests/unit" / control
    suite.parent.mkdir(parents=True)
    suite.write_text("# independent controls")
    tree = FilesystemSourceTree(tmp_path, release_id="release")
    incident = INCIDENT.model_copy(
        update={
            "error_class": kind,
            "event": event,
            "causes": causes,
            "deepest_location": f"agent_core/{path}:{line}" if line else None,
        }
    )
    inputs = await inspect_repair_inputs(incident, tree)
    assert isinstance(inputs, RepairInputs)
    assert inputs.path == f"agent_core/{path}"
    assert inputs.controls == f"tests/unit/{control}"
    for change in ({"event": "service_error"}, {"causes": ("OtherError",)}, {"release_id": "old"}):
        assert not isinstance(
            await inspect_repair_inputs(incident.model_copy(update=change), tree), RepairInputs
        )

    async def attempt(output: str, green: str, controls: str) -> str:
        checker = AsyncMock()
        checker.run.side_effect = [
            CodeCheckResult(passed=False, exit_code=1, output=output),
            CodeCheckResult(passed=True, exit_code=0, output=green),
            CodeCheckResult(passed=True, exit_code=0, output=controls),
        ]
        result = await prepare_incident_repair(
            incident,
            tree=tree,
            checker=checker,
            generate=AsyncMock(side_effect=AssertionError),
            tenant="local",
            case_id=CASE,
        )
        if result.status == "ready_for_review":
            assert result.files and set(result.files) == {TEST, "src/agent_core/" + path}
            assert checker.run.await_args_list[0].kwargs["files"][TEST] == result.files[TEST]
        return result.status

    if line:
        red = (
            "src/agent_core/mcp/runtime.py:6: MCPUnavailableError\n"
            f"FAILED {TEST}::test_incident_regression\n1 failed in 1s"
        )
        green = "1 passed in 1s"
    else:
        red = (
            "E   AssertionError: expected closed asyncpg cancellation\n"
            f"FAILED {TEST}::test_asyncpg_pool_termination_logging"
            "[cancelled-forced-close-confirmed]\n1 failed, 2 passed in 1s"
        )
        green = "3 passed in 1s"
    assert await attempt("unrelated failure", green, "5 passed in 1s") == "not_reproduced"
    assert await attempt(red, green, "4 passed, 1 skipped in 1s") == "fix_unverified"
    assert await attempt(red, green, "5 passed in 1s") == "ready_for_review"
    source_file.write_text("# intervening source change")
    assert not isinstance(await inspect_repair_inputs(incident, tree), RepairInputs)


def _untreated(probe: str, anchor: str) -> str:
    """Pre-repair source, independent of which fixes have been promoted."""
    if probe == "checkpoint":
        return "async def _execute_running():\n    " + anchor + "\n"
    return f"""class {probe}:
    async def execute(self):
        try:
            return await self.call()
        {anchor}
            raise
"""


@pytest.mark.parametrize(
    ("event", "target", "kind", "origin", "anchor"),
    [
        (
            "sandbox_rejected",
            "tools/sandbox_run_code",
            "ExecutionRejected",
            "adapters/execution/service",
            "except ExecutionUnavailable:",
        ),
        (
            "workspace_rejected",
            "tools/workspace/read_text",
            "ExecutionRejected",
            "adapters/execution/service",
            "except WorkspaceEscape:",
        ),
        (
            "widget_prepare_failed",
            "tools/cockpit_installation",
            "WidgetBuildFailedError",
            "adapters/cockpit/builder",
            "except (ValueError, SyntaxError, AgentCoreError) as exc:",
        ),
        (
            "checkpoint_load_deadlock",
            "runtime/executor",
            "DBAPIError",
            "adapters/persistence/projections",
            "persisted_checkpoint = await uow.checkpoints.latest(run.id)",
        ),
    ],
)
async def test_repair_routes_are_bound_to_the_observed_boundary(
    tmp_path: Path, event: str, target: str, kind: str, origin: str, anchor: str
) -> None:
    from agent_core.observability.incident_repair import RepairInputs, inspect_repair_inputs

    path = f"agent_core/{target}.py"
    from agent_core.observability.boundary_repair import BOUNDARIES

    subject = BOUNDARIES[event]
    source = _untreated(subject.probe, anchor)
    file = tmp_path / "src" / path
    file.parent.mkdir(parents=True)
    file.write_text(source)
    origin_path = f"agent_core/{origin}.py"
    fault = Path("src", origin_path).read_text()
    marker = {
        "ExecutionRejected": "raise exception_type(message)",
        "WidgetBuildFailedError": 'raise WidgetBuildFailedError(f"the builder exited',
        "DBAPIError": "pg_insert(SessionHistoryItemRow)",
    }[kind]
    line = fault.count("\n", 0, fault.index(marker)) + (0 if kind == "DBAPIError" else 1)
    original = tmp_path / "src" / origin_path
    original.parent.mkdir(parents=True)
    original.write_text(fault)
    tree = FilesystemSourceTree(Path.cwd(), release_id="release")

    async def read(p: str) -> str:
        if p.startswith("src/"):
            return (tmp_path / p).read_text()
        return await tree.read_text(p)

    proxy = AsyncMock(release_id="release")
    proxy.read_text.side_effect = read
    incident = INCIDENT.model_copy(
        update={
            "event": event,
            "error_class": kind,
            "causes": (kind, "Error", "DeadlockDetectedError") if kind == "DBAPIError" else (kind,),
            "deepest_location": f"{origin_path}:{line}",
        }
    )
    inspected = await inspect_repair_inputs(incident, proxy)
    assert isinstance(inspected, RepairInputs)
    assert inspected.path == path and anchor in inspected.source
    for change in (
        {"deepest_location": f"{origin_path}:1"},
        {"causes": ("Other",)},
        {"release_id": "wrong"},
    ):
        assert not isinstance(
            await inspect_repair_inputs(incident.model_copy(update=change), proxy), RepairInputs
        )


async def test_unmapped_failure_reports_the_released_function_without_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "src/agent_core/adapters/sample.py"
    path.parent.mkdir(parents=True)
    path.write_text("def collect():\n    raise LookupError('PRIVATE')\n")
    result = await prepare_incident_repair(
        INCIDENT.model_copy(
            update={
                "error_class": "LookupError",
                "deepest_location": "agent_core/adapters/sample.py:2",
            }
        ),
        tree=FilesystemSourceTree(tmp_path, release_id="release"),
        checker=AsyncMock(),
        generate=AsyncMock(),
        tenant="local",
        case_id=CASE,
    )
    assert "collect" in getattr(result, "diagnosis", "")
    assert "PRIVATE" not in repr(result)
    assert result.files is None


async def test_execution_repair_verifies_behavior_and_rejects_model_side_effects() -> None:
    from agent_core.observability.boundary_repair import BOUNDARIES
    from agent_core.observability.incident_repair import RepairInputs, inspect_repair_inputs

    boundary = BOUNDARIES["sandbox_rejected"]
    origin = Path("src", boundary.origin).read_text()
    line = origin.count("\n", 0, origin.index(boundary.site)) + 1
    incident = INCIDENT.model_copy(
        update={
            "event": "sandbox_rejected",
            "error_class": "ExecutionRejected",
            "causes": ("ExecutionRejected",),
            "deepest_location": f"{boundary.origin}:{line}",
        }
    )
    tree = AsyncMock(release_id="release")
    tree.read_text.side_effect = lambda path: {
        "src/" + boundary.target: _untreated(boundary.probe, boundary.anchor),
        "src/" + boundary.origin: origin,
        boundary.suite: "control",
    }[path]
    inputs = await inspect_repair_inputs(incident, tree)
    assert isinstance(inputs, RepairInputs)
    test = """async def test_incident_regression() -> None:
    result = await probe("pass")
    assert result.ok is False
    assert result.failure is not None
    assert result.failure.reason_code == "sandbox.execution_rejected"
    assert result.failure.retryable is False
"""
    handler = """return ToolResult(ok=False,content=[],failure=ToolFailure(
        kind=ToolFailureKind.UPSTREAM_ERROR,reason_code="sandbox.execution_rejected",
        detail="Check the sandbox lease.",retryable=False))"""
    assert boundary.handler(handler.replace("retryable=False", "retryable=True")) is None
    assert boundary.handler(handler + "\nprint('injected')") is None
    assert boundary.test(test.replace('probe("pass")', "probe(open('file'))")) is None
    assert boundary.test(test.replace("is False", "is True")) is None
    red = (
        f"src/{boundary.origin}:{line}: ExecutionRejected\n"
        f"FAILED {TEST}::test_incident_regression\n1 failed in 1s"
    )
    for output, status in [
        (red, "ready_for_review"),
        (red.replace("ExecutionRejected", "ValueError"), "not_reproduced"),
    ]:
        checker = AsyncMock()
        checker.run.side_effect = [
            CodeCheckResult(passed=False, exit_code=1, output=output),
            CodeCheckResult(passed=True, exit_code=0, output="1 passed in 1s"),
            CodeCheckResult(passed=True, exit_code=0, output="2 passed in 1s"),
        ]
        generate = AsyncMock(
            side_effect=[json.dumps({"test": test}), json.dumps({"statement": handler})]
        )
        result = await prepare_incident_repair(
            incident, tree=tree, checker=checker, generate=generate, tenant="local", case_id=CASE
        )
        assert result.status == status
        if status == "ready_for_review":
            assert result.files and set(result.files) == {TEST, "src/" + boundary.target}
            assert checker.run.await_args_list[0].kwargs["files"][TEST] == result.files[TEST]
        else:
            assert generate.await_count == 1


@pytest.mark.parametrize("retry_state", ["40P01", "08006", None])
async def test_generated_retry_never_finalizes_after_an_unreadable_checkpoint(
    tmp_path: Path, retry_state: str | None
) -> None:
    import runpy
    from unittest.mock import MagicMock

    from sqlalchemy.exc import DBAPIError

    from agent_core.observability.boundary_repair import checkpoint_patch

    # Keep the pre-repair control flow even once a repair has been promoted.
    source = """class Executor:
    async def execute(self, run, lease):
        context: RunContext | None = None
        try:
            async with self._uow_factory() as uow:
                persisted_checkpoint = await uow.checkpoints.latest(run.id)
        except Exception as exc:
            if lease is not None and isinstance(exc, DatabaseCapacityError):
                raise
        await self.finalize()
"""
    patched = checkpoint_patch(source)
    assert patched
    specimen = tmp_path / "executor.py"
    specimen.write_text(patched)
    namespace = runpy.run_path(
        str(specimen),
        init_globals={"log_failure": MagicMock(), "logger": None, "DatabaseCapacityError": OSError},
    )
    owner = MagicMock(finalize=AsyncMock())
    transactions = [MagicMock(), MagicMock()]
    owner._uow_factory.side_effect = transactions
    for transaction, state in zip(transactions, ("40P01", retry_state), strict=True):
        error = DBAPIError(None, None, MagicMock(sqlstate=state), False)
        transaction.__aenter__.return_value.checkpoints.latest = AsyncMock(side_effect=error)
    with pytest.raises(DBAPIError) as caught:
        await namespace["Executor"].execute(owner, MagicMock(), object())
    assert caught.value is error
    owner.finalize.assert_not_awaited()
    assert owner._uow_factory.call_count == 2
