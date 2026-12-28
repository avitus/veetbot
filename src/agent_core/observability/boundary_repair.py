"""Release-specific fault probes for adapters. Never edit the rejecting guard."""

from __future__ import annotations

import ast
import re
import textwrap
from dataclasses import dataclass
from importlib.resources import files

from agent_core.observability.journal import JournalIncident


@dataclass(frozen=True)
class Boundary:
    target: str
    suite: str
    origin: str
    site: str
    causes: tuple[str, ...]
    anchor: str
    probe: str
    reason: str
    retryable: bool = False

    def harness(self) -> str:
        return (
            files("agent_core.observability")
            .joinpath("fixtures", self.probe + ".probe.fixture")
            .read_text()
        )

    def locate(self, incident: JournalIncident, origin: str, source: str) -> int | None:
        """Match released statements on both sides. Never bypass an existing handler."""
        path, _, number = (incident.deepest_location or "").rpartition(":")
        lines = origin.splitlines()
        if (
            path != self.origin
            or not number.isdecimal()
            or not 0 < int(number) <= len(lines)
            or self.site
            not in (
                lines[int(number)]
                if self.probe == "checkpoint"
                and int(number) < len(lines)
                and lines[int(number) - 1].strip() == "await self._session.execute("
                else lines[int(number) - 1]
            )
            or incident.causes != self.causes
            or incident.error_class != self.causes[0]
        ):
            return None
        if self.probe == "checkpoint":
            if source.count(self.anchor) != 1 or "checkpoint_load_deadlock" in source:
                return None
            return source.count("\n", 0, source.index(self.anchor)) + 1
        guard = self.causes[0]

        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ClassDef) and node.name == self.probe:
                for method in node.body:
                    if isinstance(method, ast.AsyncFunctionDef) and method.name in (
                        "execute",
                        "_read_text",
                    ):
                        for block in ast.walk(method):
                            if isinstance(block, ast.Try) and block.handlers:
                                if any(
                                    guard in ast.unparse(h.type) for h in block.handlers if h.type
                                ):
                                    continue
                                line = block.handlers[0].lineno
                                if source.splitlines()[line - 1].strip() == self.anchor:
                                    return line
        return None

    def test(self, candidate: str) -> str | None:
        """A generated test can supply only literal arguments and behavioral assertions."""
        tree = ast.parse(candidate)
        if len(tree.body) != 1 or not isinstance(tree.body[0], ast.AsyncFunctionDef):
            return None
        fn = tree.body[0]
        if (
            fn.name != "test_incident_regression"
            or fn.decorator_list
            or fn.type_params
            or ast.unparse(fn.args)
            or (fn.returns and ast.unparse(fn.returns) != "None")
        ):
            return None
        first, *rest = fn.body
        if (
            not isinstance(first, ast.Assign)
            or len(first.targets) != 1
            or ast.unparse(first.targets[0]) != "result"
            or not isinstance(first.value, ast.Await)
        ):
            return None
        call = first.value.value
        if (
            not isinstance(call, ast.Call)
            or ast.unparse(call.func) != "probe"
            or call.keywords
            or len(call.args) != 1
            or not isinstance(call.args[0], ast.Constant)
        ):
            return None
        arg = call.args[0].value
        if self.probe == "CockpitPrepareTool":
            if type(arg) is not int or arg not in range(2, 256):
                return None
        elif not isinstance(arg, str) or not re.fullmatch(r"[a-zA-Z0-9_ .()]{1,48}", arg):
            return None
        expected = ast.parse(f"""
assert result.ok is False
assert result.failure is not None
assert result.failure.reason_code == {self.reason!r}
assert result.failure.retryable is {self.retryable}
""")
        if ast.dump(ast.Module(body=rest, type_ignores=[])) != ast.dump(expected):
            return None
        return self.harness() + "\n\n" + ast.unparse(fn).replace("'", '"') + "\n"

    def handler(self, candidate: str) -> str | None:
        """Only a typed failure return is editable. Never approve a retry of a rejected script."""
        tree = ast.parse(candidate)
        if len(tree.body) != 1 or not isinstance(tree.body[0], ast.Return):
            return None
        result = tree.body[0].value
        if (
            not isinstance(result, ast.Call)
            or ast.unparse(result.func) != "ToolResult"
            or result.args
        ):
            return None
        # Reconstruct from a checked literal so a model cannot introduce code or imports.
        details = [
            k.value for k in ast.walk(result) if isinstance(k, ast.keyword) and k.arg == "detail"
        ]
        if len(details) != 1 or not isinstance(details[0], ast.Constant):
            return None
        detail = details[0].value
        if not isinstance(detail, str) or not re.fullmatch(r"[A-Za-z ,.'-]{10,144}", detail):
            return None
        message = f'"{detail}"'
        if len(detail) > 68:
            parts = textwrap.wrap(detail, width=64, break_long_words=False)
            message = (
                '(\n                        "'
                + ' "\n                        "'.join(parts)
                + '"\n                    )'
            )
        expression = f"""return ToolResult(
                ok=False,
                content=[],
                failure=ToolFailure(
                    kind=ToolFailureKind.UPSTREAM_ERROR,
                    reason_code="{self.reason}",
                    detail={message},
                    retryable={self.retryable},
                ),
            )"""
        if ast.dump(tree) != ast.dump(ast.parse(expression)):
            return None
        return expression


_REMOTE = "agent_core/adapters/execution/service.py"
_REJECTED = ("ExecutionRejected",)
BOUNDARIES = {
    "sandbox_rejected": Boundary(
        "agent_core/tools/sandbox_run_code.py",
        "tests/unit/test_code_mode.py",
        _REMOTE,
        "raise exception_type(message)",
        _REJECTED,
        "except ExecutionUnavailable:",
        "SandboxRunCodeTool",
        "sandbox.execution_rejected",
    ),
    "workspace_rejected": Boundary(
        "agent_core/tools/workspace/read_text.py",
        "tests/unit/test_execution_service.py",
        _REMOTE,
        "raise exception_type(message)",
        _REJECTED,
        "except WorkspaceEscape:",
        "WorkspaceReadTextTool",
        "workspace.read_rejected",
    ),
    "widget_prepare_failed": Boundary(
        "agent_core/tools/cockpit_installation.py",
        "tests/unit/test_cockpit_installation.py",
        "agent_core/adapters/cockpit/builder.py",
        'raise WidgetBuildFailedError(f"the builder exited',
        ("WidgetBuildFailedError",),
        "except (ValueError, SyntaxError, AgentCoreError) as exc:",
        "CockpitPrepareTool",
        "cockpit.build_unavailable",
        True,
    ),
    "checkpoint_load_deadlock": Boundary(
        "agent_core/runtime/executor.py",
        "tests/unit/test_runtime_recall_preparation.py",
        "agent_core/adapters/persistence/projections.py",
        "pg_insert(SessionHistoryItemRow)",
        ("DBAPIError", "Error", "DeadlockDetectedError"),
        "persisted_checkpoint = await uow.checkpoints.latest(run.id)",
        "checkpoint",
        "checkpoint_load_deadlock",
    ),
}


def checkpoint_patch(source: str) -> str | None:
    """Only retry the initial read, in a new transaction, before any run effect."""
    load = """            async with self._uow_factory() as uow:
                persisted_checkpoint = await uow.checkpoints.latest(run.id)
"""
    guard = "            if lease is not None and isinstance(exc, DatabaseCapacityError):"
    setup = "        context: RunContext | None = None\n        try:\n"
    if source.count(setup + load) != 1 or source.count(guard) != 1:
        return None
    return (
        source.replace(
            load,
            """            for attempt in range(2):
                try:
                    async with self._uow_factory() as uow:
                        persisted_checkpoint = await uow.checkpoints.latest(run.id)
                    break
                except Exception as error:
                    state = getattr(getattr(error, "orig", None), "sqlstate", None)
                    if lease is None or state != "40P01":
                        raise
                    log_failure(
                        logger, "checkpoint_load_deadlock", error, phase="run", run_id=str(run.id)
                    )
                    if attempt:
                        # No authoritative version. Let the lease expire without a stale write.
                        checkpoint_load_failed = True
                        raise
""",
        )
        .replace(
            setup + "            for attempt in range(2):",
            """        context: RunContext | None = None
        checkpoint_load_failed = False
        try:
            for attempt in range(2):""",
        )
        .replace(guard, "            if checkpoint_load_failed:\n                raise\n" + guard)
    )


def insert_handler(source: str, line: int, boundary: Boundary, expression: str) -> str:
    """Limit the edit to a typed handler at the observed call site and required imports."""
    lines = source.splitlines(keepends=True)
    exception = boundary.causes[0]
    handler = line - 1
    opener = next(
        n.lineno - 1
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Try) and n.handlers and n.handlers[0].lineno == line
    )
    module = "ports.cockpit" if exception == "WidgetBuildFailedError" else "domain.errors"
    imports = ["import logging", "", "from agent_core.domain.failures import log_failure"]
    if boundary.probe == "WorkspaceReadTextTool":
        imports.append("from agent_core.domain.tools import ToolFailure")
    elif boundary.probe == "CockpitPrepareTool":
        imports.append("from agent_core.domain.tools import ToolFailure, ToolFailureKind")
    local = "\n".join("            " + i if i else "" for i in imports)
    lines.insert(
        handler,
        f"""        except {exception} as exc:
{local}

            log_failure(logging.getLogger(__name__), "tool_execution_failed", exc, phase="tool")
            {expression}
""",
    )
    lines.insert(opener, f"        from agent_core.{module} import {exception}\n\n")
    return "".join(lines)
