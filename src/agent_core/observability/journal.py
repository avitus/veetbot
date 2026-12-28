"""Bounded first-party service diagnostics for the operator's journal investigation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
from collections import Counter, defaultdict
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from agent_core.config import RELEASE_ID_PATTERN
from agent_core.domain.mcp import MCPTransport
from agent_core.domain.runs import RunStatus

MAX_RECORDS = 1024
_MAX_BYTES = 8 * 1024 * 1024
_ROLES = (
    "api",
    "worker",
    "async-worker",
    "maintenance",
    "execution",
    "call",
    "call-ingress",
    "surface",
    "schedule",
    "notify",
)
_FILE = re.compile(
    r"(?:agent_core|gmail_mcp|svp_mcp)/(?:[A-Za-z_][A-Za-z_0-9]*/)*[A-Za-z_][A-Za-z_0-9]*\.py"
)
_REPLAY_EVENTS = {
    "asyncpg_termination_cancelled": "Cancellation interrupted asyncpg connection termination.",
    "mcp_session_unavailable": "An MCP tool lacked its session connection.",
}
_KNOWN_EVENTS = {
    "mcp_connection_close_failed": "Closing an MCP connection raised an exception.",
    "recall_preparation_failed": "Recall preparation failed and sparse recall continued.",
}


class JournalUnavailableError(RuntimeError):
    """The source could not supply a bounded observation."""

    def __init__(self, message: str, *, protected: list[JournalFailure] | None = None) -> None:
        super().__init__(message)
        self.protected = protected or []


class JournalIncident(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    release_id: str
    fingerprint: str
    event: str
    error_class: str
    location: str | None
    deepest_location: str | None
    occurrences: int
    run_outcomes: dict[str, int]
    finding: str
    causes: tuple[str, ...]
    impact: str
    outcome: Literal["failed", "completed", "unresolved"]
    mcp_transports: tuple[MCPTransport, ...] = ()
    http_read_error_observations: int = 0


@dataclass(frozen=True)
class JournalFailure:
    run_id: UUID | None
    release_id: str
    fingerprint: str
    event: str
    error_class: str
    location: str | None
    deepest_location: str | None
    causes: tuple[str, ...]
    mcp_transport: MCPTransport | None = None
    http_read_error_on_unwind: bool = False


def _location(frame: object) -> str | None:
    if not isinstance(frame, dict):
        return None
    path, number = frame.get("file"), frame.get("line")
    if (
        isinstance(path, str)
        and len(path) <= 192
        and _FILE.fullmatch(path)
        and type(number) is int
        and 0 < number <= 1_000_000
    ):
        return f"{path}:{number}"
    return None


SERVICE_EVENTS = {
    "unscoped_error": "A service logged an error without a usable exception identity.",
    "pool_checkout_leak": (
        "SQLAlchemy found a checked-out connection during garbage collection. Check "
        "session release on cancellation."
    ),
    "shutdown_cancellation": "Uvicorn cancelled running tasks during shutdown.",
    "widget_import_failed": "The maintenance worker could not import the Cockpit branch.",
    "worker_iteration_failed": "The durable worker failed outside a run context.",
}
_ADAPTER_EVENTS = {
    "widget_prepare_failed": (
        "The widget builder failed during preparation. Check the exit code and "
        "return a retryable failure without creating a proposal."
    ),
    "checkpoint_load_deadlock": (
        "PostgreSQL aborted history projection during checkpoint load in a "
        "deadlock. Finalizing without the stored version can cause a checkpoint "
        "conflict."
    ),
    "sandbox_rejected": (
        "The execution service rejected a sandbox script. Check the environment "
        "lease and bridge state before retrying."
    ),
    "workspace_rejected": (
        "The execution service rejected a workspace read. Check the workspace generation and lease."
    ),
    "execution_rejected": (
        "The execution service rejected a request. The client frame alone does not establish why."
    ),
    "widget_build_failed": (
        "The widget builder produced no usable verdict. Check its exit status, "
        "limits and report validation."
    ),
    "projection_deadlock": (
        "PostgreSQL aborted a history projection in a deadlock. Reload the durable "
        "checkpoint in a fresh transaction before finalization."
    ),
    "checkpoint_conflict": (
        "A checkpoint write conflicted with stored state. Check the prior load and "
        "lease before attempting another write."
    ),
}


def _service_category(row: dict[str, object]) -> str:
    logger, name = row.get("logger"), row.get("event")
    if isinstance(name, str):
        if logger == "sqlalchemy.pool.impl.AsyncAdaptedQueuePool" and (
            name.startswith("The garbage collector is trying to clean up non-checked-in connection")
            or name == "database_connection_not_returned"
        ):
            return "pool_checkout_leak"
        if logger == "uvicorn.error" and re.match(r"Cancel [0-9]+ running task", name):
            return "shutdown_cancellation"
        if logger == "agent_core.runtime.worker":
            if name == "Cockpit branch import sweep failed":
                return "widget_import_failed"
            if name == "durable_worker_iteration_failed":
                return "worker_iteration_failed"
    return "unscoped_error"


def _adapter_event(row: dict[str, object], frames: list[object]) -> str | None:
    calls = [
        (f.get("file"), f.get("function"))
        for f in frames[:12]
        if isinstance(f, dict) and _location(f)
    ]
    if not calls:
        return None
    kind = row.get("error_class")
    if kind == "ExecutionRejected" and calls[-1] == (
        "agent_core/adapters/execution/service.py",
        "_raise_remote",
    ):
        for path, func in reversed(calls):
            if (path, func) == ("agent_core/tools/sandbox_run_code.py", "execute"):
                return "sandbox_rejected"
            if path == "agent_core/tools/workspace/read_text.py" and func in (
                "execute",
                "_read_text",
            ):
                return "workspace_rejected"
        return "execution_rejected"
    if kind == "WidgetBuildFailedError" and calls[-1] == (
        "agent_core/adapters/cockpit/builder.py",
        "_verdict",
    ):
        if ("agent_core/tools/cockpit_installation.py", "_check") in calls and (
            "agent_core/tools/cockpit_installation.py",
            "execute",
        ) in calls:
            return "widget_prepare_failed"
        return "widget_build_failed"
    if kind == "DBAPIError" and calls[-1] == (
        "agent_core/adapters/persistence/projections.py",
        "apply",
    ):
        causes = row.get("error_causes")
        if isinstance(causes, list) and "DeadlockDetectedError" in causes[:5]:
            if ("agent_core/runtime/executor.py", "_execute_running") in calls and (
                "agent_core/adapters/persistence/repositories.py",
                "latest",
            ) in calls:
                return "checkpoint_load_deadlock"
            return "projection_deadlock"
    if kind == "ConflictError" and calls[-1] == (
        "agent_core/adapters/persistence/repositories.py",
        "write",
    ):
        return "checkpoint_conflict"
    return None


def _event_name(row: dict[str, object]) -> str:
    """Identify reviewed call paths before discarding free text and dependency frames."""
    name = row.get("event")
    if not isinstance(name, str):
        return "service_error"
    if (
        row.get("logger") == "sqlalchemy.pool.impl.AsyncAdaptedQueuePool"
        and row.get("error_class") == "CancelledError"
        and (
            (
                name == "Exception terminating connection"
                and row.get("termination_adapter") == "asyncpg"
            )
            or re.fullmatch(
                r"Exception terminating connection <AdaptedConnection "
                r"<asyncpg\.connection\.Connection object at 0x[0-9a-fA-F]+>>",
                name,
            )
        )
    ):
        return "asyncpg_termination_cancelled"
    frames = row.get("error_frames")
    if (
        (row.get("logger"), name)
        in (
            ("agent_core.tools.executor", "tool_execution_failed"),
            ("agent_core.mcp.runtime", "mcp_session_unavailable"),
        )
        and row.get("error_class") == "MCPUnavailableError"
        and isinstance(frames, list)
    ):
        calls = [
            frame.get("function")
            for frame in frames[:12]
            if isinstance(frame, dict) and frame.get("file") == "agent_core/mcp/runtime.py"
        ]
        if calls and calls[-1] == "_connection" and "call_tool" in calls:
            return "mcp_session_unavailable"
    if isinstance(frames, list) and (adapter := _adapter_event(row, frames)):
        return adapter
    return name if name in _KNOWN_EVENTS else "service_error"


def journal_failure(line: bytes, tenant: str) -> JournalFailure | None:
    """Project a journal record onto identifiers, never retaining exception or message text."""
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get("tenant_id") not in (None, tenant):
        return None
    if row.get("level") not in ("error", "critical", "exception"):
        return None
    fingerprint, release = row.get("error_fingerprint"), row.get("release_id")
    if not isinstance(release, str) or not RELEASE_ID_PATTERN.fullmatch(release):
        return None
    if row.get("run_id") is None:
        # No run means no owner authority. Keep only a fixed service category.
        category = _service_category(row)
        identity = hashlib.sha256(("service/" + category).encode()).hexdigest()
        return JournalFailure(None, release, identity, category, "ServiceError", None, None, ())
    if row.get("tenant_id") != tenant:
        return None
    try:
        run_id = UUID(str(row.get("run_id")))
    except ValueError:
        return None
    if fingerprint is None:
        # An owner-correlated message without a traceback is diagnostic only.
        category = _service_category(row)
        return JournalFailure(
            run_id,
            release,
            hashlib.sha256(("message/" + category).encode()).hexdigest(),
            category,
            "ServiceError",
            None,
            None,
            (),
        )
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        return None
    frames = row.get("error_frames")
    locations = [p for f in frames[:12] if (p := _location(f))] if isinstance(frames, list) else []
    name, kind = row.get("event"), row.get("error_class")
    chain = row.get("error_causes")
    causes = (
        tuple(
            c
            for c in chain[:5]
            if isinstance(c, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", c)
        )
        if isinstance(chain, list)
        else ()
    )
    transport = row.get("mcp_transport")
    return JournalFailure(
        run_id,
        release,
        fingerprint,
        _event_name(row),
        kind
        if isinstance(kind, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", kind)
        else "Exception",
        locations[0] if locations else None,
        locations[-1] if locations else None,
        causes,
        MCPTransport(transport)
        if name == "mcp_connection_close_failed" and transport in ("http", "stdio")
        else None,
        name == "mcp_connection_close_failed"
        and transport == "http"
        and row.get("mcp_http_read_error_on_unwind") is True,
    )


# Partition at the source, before journalctl applies its line limit. The
# second query excludes the first even when the JSON field order varies.
_RUN_TRACE = r'(?=.*"run_id"\s*:\s*"[^"]+")(?=.*"error_fingerprint"\s*:\s*"[0-9a-f]{64}")'
_ERROR = r'.*"level"\s*:\s*"(error|critical|exception)"'


async def read_journal(tenant: str, hours: int) -> tuple[list[JournalFailure], bool]:
    """Prioritize fingerprinted run evidence within one time, byte and record budget."""
    if not 1 <= hours <= 168:
        raise ValueError("journal window outside one hour to one week")
    protected: list[JournalFailure] = []
    try:
        async with asyncio.timeout(20):
            protected, count, size, truncated = await _read_sample(
                tenant, hours, "^" + _RUN_TRACE + _ERROR, MAX_RECORDS, _MAX_BYTES
            )
            if truncated or size == _MAX_BYTES:
                return protected, True
            extra, _, _, truncated = await _read_sample(
                tenant,
                hours,
                "^(?!" + _RUN_TRACE + ")" + _ERROR,
                MAX_RECORDS - count,
                _MAX_BYTES - size,
            )
            return protected + extra, truncated
    except (OSError, TimeoutError, JournalUnavailableError) as exc:
        if not protected:
            raise
        raise JournalUnavailableError(
            "supplemental journal unavailable", protected=protected
        ) from exc


async def _check_overflow(proc: asyncio.subprocess.Process) -> None:
    """Collect an exit report without draining an unbounded producer."""
    stopped = False
    try:
        # A full stdout pipe can prevent exit. Allow an already finishing
        # journalctl to publish its status before stopping a blocked writer.
        async with asyncio.timeout(0.25):
            await proc.wait()
    except TimeoutError:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
                stopped = True
    _, diagnostic = await proc.communicate()
    intentional = stopped and proc.returncode == -signal.SIGKILL
    if diagnostic or (proc.returncode != 0 and not intentional):
        raise JournalUnavailableError("service journal unavailable")


async def _read_sample(
    tenant: str, hours: int, pattern: str, limit: int, byte_budget: int
) -> tuple[list[JournalFailure], int, int, bool]:
    proc = await asyncio.create_subprocess_exec(
        "journalctl",
        "--system",
        "--no-pager",
        "--output=cat",
        "--since",
        f"{hours} hours ago",
        "--reverse",
        "--grep",
        pattern,
        "--lines",
        str(limit + 1),
        *(f"_SYSTEMD_UNIT=veetbot-{role}.service" for role in _ROLES),
        env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=256 * 1024,
    )
    assert proc.stdout is not None and proc.stderr is not None
    records: list[JournalFailure] = []
    size = count = 0
    selector = re.compile(pattern.encode())
    try:
        async for line in proc.stdout:
            size += len(line)
            count += 1
            if count > limit + 1:
                raise JournalUnavailableError("journal returned more than the requested sample")
            if size > byte_budget:
                if byte_budget < _MAX_BYTES:
                    await _check_overflow(proc)
                    return [], count, size, True
                raise JournalUnavailableError("journal read exceeded its evidence budget")
            if count <= limit and selector.search(line):
                record = journal_failure(line, tenant)
                if record is not None:
                    records.append(record)
        # journalctl --grep exits 1 without output on a readable, quiet journal.
        # Access errors and partial reads produce diagnostics on stderr.
        has_diagnostic = bool(await proc.stderr.read(1))
        status = await proc.wait()
        if has_diagnostic or (status != 0 and not (status == 1 and count == 0)):
            raise JournalUnavailableError("service journal unavailable")
    except ValueError as exc:
        raise JournalUnavailableError("journal record exceeded its evidence budget") from exc
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
    return records, count, size, count > limit


def service_counts(records: list[JournalFailure]) -> dict[str, int]:
    return dict(Counter(r.event for r in records if r.run_id is None and r.event in SERVICE_EVENTS))


def investigate(
    records: list[JournalFailure], outcomes: dict[UUID, RunStatus], *, minimum_occurrences: int = 2
) -> list[JournalIncident]:
    """Count only authorized runs. A matching failed run establishes correlation, not cause."""
    groups: dict[tuple[str, str], list[JournalFailure]] = defaultdict(list)
    for record in records:
        if record.run_id is not None and record.run_id in outcomes:
            groups[(record.release_id, record.fingerprint)].append(record)
    incidents = []
    for (release, fingerprint), group in groups.items():
        if len(group) < minimum_occurrences:
            continue
        sample = group[0]
        statuses = Counter(
            outcomes[r].value for r in {item.run_id for item in group if item.run_id is not None}
        )
        outcome: Literal["failed", "completed", "unresolved"]
        if RunStatus.FAILED.value in statuses:
            outcome = "failed"
            impact = "A linked run failed. Its status alone cannot establish causation."
        elif set(statuses) == {RunStatus.COMPLETED.value}:
            outcome = "completed"
            impact = "All linked runs completed. Answer quality and cleanup effects are unmeasured."
        else:
            outcome = "unresolved"
            impact = "Linked runs include incomplete or cancelled work. User impact is unresolved."
        incidents.append(
            JournalIncident(
                release_id=release,
                fingerprint=fingerprint,
                event=sample.event,
                error_class=sample.error_class,
                location=sample.location,
                deepest_location=sample.deepest_location,
                occurrences=len(group),
                run_outcomes=dict(statuses),
                causes=sample.causes,
                http_read_error_observations=sum(r.http_read_error_on_unwind for r in group),
                mcp_transports=tuple(sorted({r.mcp_transport for r in group if r.mcp_transport})),
                impact=impact,
                outcome=outcome,
                finding=(_KNOWN_EVENTS | _REPLAY_EVENTS | _ADAPTER_EVENTS | SERVICE_EVENTS).get(
                    sample.event, "A service exception was observed at this code location."
                ),
            )
        )
    return sorted(incidents, key=lambda i: (-i.occurrences, i.release_id, i.fingerprint))
