"""Top-level CLI over the shared application services."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import math
import os
import signal
import socket
import sys
import tempfile
from collections.abc import AsyncGenerator, Callable, Coroutine, Sequence
from contextlib import aclosing
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Protocol, cast
from uuid import UUID

import typer
import uvicorn
from pydantic import ValidationError
from typer.core import TyperGroup

from agent_core import __version__
from agent_core.api import create_app
from agent_core.bootstrap import _provider_adapters as _provider_adapters

# Offline evaluators use the existing CLI entry's bootstrap-owned factories.
from agent_core.bootstrap import (
    build as build,
)
from agent_core.bootstrap import (
    build_call_worker,
    build_notification_worker,
    build_schedule_worker,
    build_surface_worker,
    operator_incident_repair,
    operator_mcp_cleanup_replay,
    operator_memory_health,
    operator_reliability,
    operator_repair_review,
    serve_execution_service,
)
from agent_core.bootstrap import fixed_clock as fixed_clock
from agent_core.bootstrap import local_embedding_provider as local_embedding_provider
from agent_core.bootstrap import scripted_provider as scripted_provider
from agent_core.bootstrap import sequence_ids as sequence_ids
from agent_core.bootstrap import system_clock as system_clock
from agent_core.cli.people import app as people_app
from agent_core.cli.people import configure as configure_people
from agent_core.cli.worker_slots import supervise_worker_slots
from agent_core.config import ConfigurationError, load_config_document, load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.dreaming_recovery import LegacyAttributionManifest
from agent_core.domain.errors import (
    AgentCoreError,
    AuthorizationError,
    ConflictError,
    EvalExpectationError,
    ExportConsentError,
    ExportRedactionError,
    ExportStateError,
    NotFoundError,
    PersonaContentError,
)
from agent_core.domain.events import EventEnvelope
from agent_core.domain.failures import failure_fields
from agent_core.domain.memory import MemoryEdit, MemoryReviewOutcome, Portability, Sensitivity
from agent_core.domain.messages import AssistantMessage, ReasoningEffort, TextPart
from agent_core.domain.persona import (
    KEEP_PERSONA_FIELD,
    KeepPersonaField,
    PersonaEntryDraft,
    PersonaNominationState,
    PersonaTrait,
)
from agent_core.domain.reconsolidation_views import OperationKind, OperationState, OperationView
from agent_core.domain.runs import RunStatus
from agent_core.domain.views import (
    ApprovalFilters,
    Page,
    PersistedStreamFrame,
    RunView,
    StreamFrame,
    TextContentBlock,
)
from agent_core.observability.browser import BrowserOperationReport, render_browser_report
from agent_core.observability.latency import ChatLatencyReport, render_latency_report
from agent_core.observability.memory_health import render_memory_health_report
from agent_core.observability.reliability import (
    ReliabilityThresholds,
    degraded_signals,
    render_reliability_report,
)
from agent_core.ports.dispatch import WorkerService

RUN_RESERVED_WORDS = frozenset(
    {
        "get",
        "events",
        "cancel",
        "export",
        "latency",
        "reliability",
        "repair-incident",
        "review-repair",
        "replay-mcp-cleanup",
        "browser-report",
    }
)
DEFAULT_RUN_WAIT_TIMEOUT_SECONDS = 300.0
EVENT_READ_TIMEOUT_SECONDS = 30.0
API_BIND_HOST = "127.0.0.1"
# In-flight requests get this long once the API is told to stop. A run's event
# stream never ends by itself, and its client resumes from Last-Event-ID.
API_SHUTDOWN_GRACE_SECONDS = 5


class WorkerRole(StrEnum):
    WORKER = "worker"
    INTERACTIVE = "interactive"
    ASYNC = "async"
    MAINTENANCE = "maintenance"
    SCHEDULE = "schedule"
    NOTIFY = "notify"
    SURFACE = "surface"


def _async_worker_slots() -> int:
    """Read how many processes the async role runs from the reviewed limits."""
    limits = load_config_document(load_settings(), "runtime/limits.yaml")
    return int(limits["worker"]["reserved_async_slots"])


class QueuedRunTimeoutError(TimeoutError):
    def __init__(self, run_id: UUID) -> None:
        super().__init__(f"run remains queued: {run_id}")
        self.run_id = run_id


class ReservedRunGroup(TyperGroup):
    """Route non-reserved first arguments to the plan's implicit run submission."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        if args and args[0] not in {*RUN_RESERVED_WORDS, "--help", "-h"}:
            args = ["submit", *args]
        return super().parse_args(ctx, args)


app = typer.Typer(
    name="agent",
    help="Modular general-purpose agent platform.",
    no_args_is_help=True,
)
run_app = typer.Typer(name="run", cls=ReservedRunGroup, no_args_is_help=True)
session_app = typer.Typer(name="session", no_args_is_help=True)
eval_app = typer.Typer(name="eval", no_args_is_help=True)
approval_app = typer.Typer(name="approval", no_args_is_help=True)
memory_app = typer.Typer(name="memory", no_args_is_help=True)
reconsolidations_app = typer.Typer(name="reconsolidations", no_args_is_help=True)
memory_app.add_typer(reconsolidations_app)
questions_app = typer.Typer(name="questions", no_args_is_help=True)
memory_app.add_typer(questions_app)
knowledge_app = typer.Typer(name="knowledge", no_args_is_help=True)
email_app = typer.Typer(name="email", no_args_is_help=True)
persona_app = typer.Typer(name="persona", no_args_is_help=True)
surface_app = typer.Typer(name="surface", no_args_is_help=True)
skill_app = typer.Typer(name="skill", no_args_is_help=True)
app.add_typer(skill_app)
app.add_typer(run_app)
app.add_typer(knowledge_app)
app.add_typer(session_app)
app.add_typer(eval_app)
app.add_typer(approval_app)
app.add_typer(memory_app)
app.add_typer(email_app)
app.add_typer(persona_app)
app.add_typer(surface_app)


configure_people(build)
app.add_typer(people_app)


async def _install_skill(folder: Path, enable: bool) -> dict[str, object]:
    async with build(storage="postgres") as composition:
        return await composition.install_skill(folder, enable=enable)


@skill_app.command("install")
def skill_install(
    folder: Annotated[Path, typer.Argument(help="Local skill folder containing SKILL.md.")],
    enable: Annotated[
        bool, typer.Option("--enable", help="Enable for your new general chats.")
    ] = False,
) -> None:
    """Install one skill package from a local directory."""
    try:
        result = asyncio.run(_install_skill(folder, enable))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except (AgentCoreError, OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result))


async def _surface_list() -> list[Any]:
    async with build(storage="postgres") as composition:
        return await composition.services.surfaces.list(composition.principal)


@surface_app.command("list")
def surface_list() -> None:
    """List configured messaging surfaces."""

    try:
        rows = asyncio.run(_surface_list())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    for row in rows:
        typer.echo(row.model_dump_json())


async def _surface_pair(
    surface_id: UUID,
    scopes: frozenset[str],
    label: str | None,
    idempotency_key: str | None,
) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.surfaces.issue_code(
            composition.principal,
            surface_id,
            granted_scopes=scopes,
            label=label,
            idempotency_key=idempotency_key or str(composition.ids.new_id()),
        )


@surface_app.command("pair")
def surface_pair(
    surface_id: UUID,
    scope: Annotated[
        list[str] | None,
        typer.Option("--scope", help="Grant one current principal scope; repeat as needed."),
    ] = None,
    label: Annotated[str | None, typer.Option("--label")] = None,
    idempotency_key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
) -> None:
    """Mint and print a one-time pairing code for a surface."""

    scopes = frozenset(scope or ["run.read", "run.write"])
    try:
        issued = asyncio.run(
            _surface_pair(
                surface_id,
                scopes,
                label,
                idempotency_key,
            )
        )
    except (ConfigurationError, ConflictError, NotFoundError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(issued.code.get_secret_value())


async def _surface_pairings(surface_id: UUID) -> list[Any]:
    async with build(storage="postgres") as composition:
        return await composition.services.surfaces.list_pairings(composition.principal, surface_id)


@surface_app.command("pairings")
def surface_pairings(surface_id: UUID) -> None:
    """List the audited pairing lifecycle for one surface."""

    try:
        rows = asyncio.run(_surface_pairings(surface_id))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    for row in rows:
        typer.echo(row.model_dump_json())


async def _surface_revoke(pairing_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.surfaces.revoke_pairing(composition.principal, pairing_id)


@surface_app.command("revoke")
def surface_revoke(pairing_id: UUID) -> None:
    """Revoke one pairing and rotate its chat session mapping."""

    try:
        revoked = asyncio.run(_surface_revoke(pairing_id))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(revoked.model_dump_json())


class _EvalRunnerModule(Protocol):
    def run_selected_sync(
        self,
        repository_root: Path,
        *,
        current_milestone: int,
        tag: str | None,
        case_name: str | None,
    ) -> list[Any]: ...


class _EvalGateModule(Protocol):
    def current_milestone(self, repository_root: Path) -> int: ...

    def maximum_milestone(self, repository_root: Path) -> int: ...

    def collect_status(
        self,
        repository_root: Path,
        *,
        milestone: int,
        area: str | None = None,
    ) -> list[Any]: ...


class _CapabilityModule(Protocol):
    async def run_live_suite(
        self,
        repository_root: Path,
        *,
        suite: str,
        build_ref: str | None,
    ) -> Any | None: ...

    def resolve_build_ref(self, repository_root: Path, explicit: str | None) -> str: ...


class _PeopleEvalModule(Protocol):
    def corpus_report(self, root: Path) -> dict[str, object]: ...

    def score_observations(self, root: Path, path: Path) -> dict[str, object]: ...


class _PeopleComparisonModule(Protocol):
    async def run_comparison(
        self,
        root: Path,
        *,
        output: Path,
        model_policy: str,
        policy_profile: str,
        build_ref: str,
        maximum_cost: Decimal,
        repeats: int,
        development_case: str | None,
    ) -> dict[str, object]: ...


class _PeopleReleaseModule(Protocol):
    def run_digest(self, directory: Path) -> str: ...

    def publish_evidence(
        self, root: Path, directory: Path, acceptance_path: Path, output: Path
    ) -> Any: ...


class _EmailPeopleReleaseModule(Protocol):
    def run_digest(self, directory: Path) -> str: ...

    def publish_evidence(
        self,
        root: Path,
        directory: Path,
        people_path: Path,
        baseline_path: Path,
        candidate_path: Path,
        output: Path,
    ) -> Any: ...


class _MemoryFormationEvalModule(Protocol):
    async def run_live_evaluation(
        self,
        repository_root: Path,
        *,
        model_policy: str,
        policy_profile: str,
        build_ref: str,
        output: Path,
        formation_policy_version: str,
    ) -> Any | None: ...


class _MemoryDistillationEvalModule(Protocol):
    async def run_live_evaluation(
        self,
        repository_root: Path,
        *,
        model_policy: str,
        policy_profile: str,
        build_ref: str,
        output: Path,
        development_only: bool,
        repeats: int,
        reasoning_effort: ReasoningEffort | None,
        concurrency: int,
    ) -> Any | None: ...


class _MemoryBenchmarkModule(Protocol):
    async def run_benchmark(
        self,
        repository_root: Path,
        *,
        deterministic_only: bool,
        model_policy: str,
        policy_profile: str,
        build_ref: str,
        output: Path | None,
        baseline_output: Path | None,
    ) -> Any | None: ...


class _MemoryBenchmarkLiveModule(Protocol):
    def incomplete_run_diagnostics(self, live: Any) -> list[str]: ...


class _MemoryBenchmarkExternalModule(Protocol):
    async def run_external_benchmark(
        self,
        repository_root: Path,
        *,
        dataset: str,
        path: Path,
        sample: int | None,
        seed: int,
        principal_speaker: str,
        deterministic_only: bool,
        model_policy: str,
        policy_profile: str,
        build_ref: str,
        output: Path,
    ) -> Any | None: ...


def version_callback(value: bool) -> None:
    """Print the package version and stop command processing."""

    if value:
        typer.echo(__version__)
        raise typer.Exit


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=version_callback,
        is_eager=True,
        help="Show the installed version.",
    ),
) -> None:
    """Provide the shared command group."""

    del version


def _progress_lines(events: Sequence[EventEnvelope | PersistedStreamFrame]) -> list[str]:
    lines: list[str] = []
    requested_tool = False
    final_model_turn = False
    for event in events:
        event_type = event.event_type if isinstance(event, EventEnvelope) else event.event
        payload = event.payload if isinstance(event, EventEnvelope) else event.data
        if event_type == "run.queued" and "run created" not in lines:
            lines.append("run created")
        elif event_type == "model.response.completed":
            names = payload.get("tool_names")
            if isinstance(names, list) and names and not requested_tool:
                lines.append(f"model requests {names[0]}")
                requested_tool = True
            elif not names and not final_model_turn:
                lines.append("model produces final response")
                final_model_turn = True
        elif event_type == "tool.call.started" and "tool executes" not in lines:
            lines.append("tool executes")
        elif event_type in {"tool.call.completed", "tool.call.failed"} and (
            "tool result returned to model" not in lines
        ):
            lines.append("tool result returned to model")
        elif event_type == "run.completed" and "run completes" not in lines:
            lines.append("run completes")
    return lines


async def _submit(
    prompt: str,
    session_id: UUID | None,
    idempotency_key: str | None,
    model_policy: str | None,
    *,
    wait_timeout_seconds: float,
) -> tuple[RunView, list[PersistedStreamFrame]]:
    async with build(storage="postgres", model_policy=model_policy) as composition:
        previous_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, lambda _signum, _frame: composition.runs.interrupt())
        try:
            if session_id is None:
                session = await composition.services.sessions.create(
                    composition.principal,
                    "general",
                    {},
                )
                session_id = session.id
            submitted = await composition.services.runs.submit(
                composition.principal,
                session_id,
                [TextContentBlock(text=prompt)],
                idempotency_key,
                None,
            )
            run_id = submitted.run_id
            events: list[PersistedStreamFrame] = []
            try:
                async with asyncio.timeout(wait_timeout_seconds):
                    while True:
                        run = await composition.services.runs.get(composition.principal, run_id)
                        if run.status in {
                            RunStatus.COMPLETED,
                            RunStatus.FAILED,
                            RunStatus.CANCELLED,
                            RunStatus.WAITING_FOR_APPROVAL,
                            RunStatus.WAITING_FOR_USER,
                        }:
                            break
                        await composition.clock.sleep(0.05)
                    stream = cast(
                        AsyncGenerator[StreamFrame, None],
                        composition.services.runs.stream(composition.principal, run_id, None),
                    )
                    # A suspended run's stream stays open, so reading stops at
                    # its waiting frame. In a finished run that frame is
                    # history: read on to the terminal frame and its message.
                    suspended = run.status in {
                        RunStatus.WAITING_FOR_APPROVAL,
                        RunStatus.WAITING_FOR_USER,
                    }
                    async with aclosing(stream):
                        async for frame in stream:
                            if not isinstance(frame, PersistedStreamFrame):
                                continue
                            events.append(frame)
                            if suspended and frame.event in {
                                "run.waiting_for_approval",
                                "run.waiting_for_user",
                            }:
                                break
            except TimeoutError as exc:
                raise QueuedRunTimeoutError(run_id) from exc
            return run, events
        finally:
            signal.signal(signal.SIGINT, previous_handler)


@run_app.command("submit", hidden=True)
def run_command(
    prompt: Annotated[str, typer.Argument(help="User request to execute.")],
    session_id: Annotated[UUID | None, typer.Option("--session", help="Reuse a session.")] = None,
    idempotency_key: Annotated[
        str | None,
        typer.Option("--idempotency-key", help="Deduplicate a retried submission."),
    ] = None,
    model_policy: Annotated[
        str | None,
        typer.Option(
            "--model-policy",
            help="Use a declared model policy for a new session (for example balanced or local).",
        ),
    ] = None,
    wait_timeout_seconds: Annotated[
        float,
        typer.Option(
            "--wait-timeout",
            help="Seconds to wait for the run to reach a terminal or suspended state.",
        ),
    ] = DEFAULT_RUN_WAIT_TIMEOUT_SECONDS,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the run record as JSON.")
    ] = False,
) -> None:
    """Execute one run through the shared RunService."""

    if session_id is not None and model_policy is not None:
        raise typer.BadParameter("--model-policy can only be used for a new session")
    if not math.isfinite(wait_timeout_seconds) or wait_timeout_seconds <= 0:
        raise typer.BadParameter("--wait-timeout must be greater than zero")
    try:
        run, events = asyncio.run(
            _submit(
                prompt,
                session_id,
                idempotency_key,
                model_policy,
                wait_timeout_seconds=wait_timeout_seconds,
            )
        )
    except QueuedRunTimeoutError as exc:
        typer.echo(f"run did not reach a terminal state: {exc.run_id}", err=True)
        raise typer.Exit(5) from exc
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    for line in _progress_lines(events):
        typer.echo(line, err=True)
    if json_output:
        typer.echo(run.model_dump_json())
    elif run.status is RunStatus.COMPLETED:
        completed = next(
            (event for event in reversed(events) if event.event == "run.completed"),
            None,
        )
        raw_message = None if completed is None else completed.data.get("final_message")
        try:
            message = None if raw_message is None else AssistantMessage.model_validate(raw_message)
        except ValidationError:
            message = None
        text = (
            None
            if message is None
            else "\n".join(part.text for part in message.content if isinstance(part, TextPart))
        )
        typer.echo(text or str(run.id))
    elif run.status in {RunStatus.WAITING_FOR_APPROVAL, RunStatus.WAITING_FOR_USER}:
        typer.echo(str(run.id))
        raise typer.Exit(3)
    else:
        typer.echo(str(run.id), err=True)
        raise typer.Exit(1)


async def _ephemeral_read(run_id: UUID, *, events: bool) -> str:
    async with build(storage="postgres") as composition:
        if events:
            rows: list[PersistedStreamFrame] = []
            stream = cast(
                AsyncGenerator[StreamFrame, None],
                composition.services.runs.stream(composition.principal, run_id, None),
            )
            try:
                async with asyncio.timeout(EVENT_READ_TIMEOUT_SECONDS), aclosing(stream):
                    async for frame in stream:
                        if isinstance(frame, PersistedStreamFrame):
                            rows.append(frame)
            except TimeoutError:
                pass
            return json.dumps([row.model_dump(mode="json") for row in rows], default=str)
        run = await composition.services.runs.get(composition.principal, run_id)
        return run.model_dump_json()


async def _cancel_run(run_id: UUID) -> RunView:
    async with build(storage="postgres") as composition:
        result = await composition.services.runs.cancel(composition.principal, run_id)
        return result.run


@run_app.command("cancel")
def run_cancel(run_id: UUID) -> None:
    """Request cooperative cancellation through the shared RunService."""

    try:
        typer.echo(asyncio.run(_cancel_run(run_id)).model_dump_json())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except (ConflictError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@run_app.command("get")
def run_get(run_id: UUID) -> None:
    """Read a run when the selected composition has durable shared state."""

    try:
        typer.echo(asyncio.run(_ephemeral_read(run_id, events=False)))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@run_app.command("events")
def run_events(run_id: UUID) -> None:
    """Read a run's persisted event sequence."""

    try:
        typer.echo(asyncio.run(_ephemeral_read(run_id, events=True)))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


async def _export_run(run_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.trajectories.export(run_id)


@run_app.command("export")
def run_export(
    run_id: UUID,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the complete ArtifactRef as JSON.")
    ] = False,
) -> None:
    """Materialize one consent-gated, redacted trajectory artifact."""

    try:
        artifact = asyncio.run(_export_run(run_id))
    except NotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    except (
        ConfigurationError,
        ExportConsentError,
        ExportRedactionError,
        ExportStateError,
    ) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(artifact.model_dump_json() if json_output else str(artifact.id))


@run_app.command("review-repair")
def review_repair(
    case_id: Annotated[UUID | None, typer.Argument()] = None,
    close_unconfirmed: Annotated[
        bool,
        typer.Option(
            "--close-unconfirmed",
            help="Close this unconfirmed case. An earlier GitHub request can still land.",
        ),
    ] = False,
    withdraw: Annotated[
        bool, typer.Option("--withdraw", help="Withdraw a repair with no outstanding ref request.")
    ] = False,
) -> None:
    """List recent repair outcomes, or inspect or retire one owner's case."""
    try:
        typer.echo(
            asyncio.run(
                operator_repair_review(
                    case_id, close_unconfirmed=close_unconfirmed, withdraw=withdraw
                )
            )
        )
    except (ConflictError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except Exception as exc:
        fields = failure_fields(exc, phase="repair_review")
        typer.echo(f"Repair review unavailable ({fields['error_fingerprint']}).", err=True)
        raise typer.Exit(1) from None


@run_app.command("repair-incident")
def repair_incident() -> None:
    """Prepare a tested, private draft for one detected error."""
    try:
        typer.echo(asyncio.run(operator_incident_repair()))
    except Exception as exc:
        fields = failure_fields(exc, phase="incident_repair")
        typer.echo(f"Incident repair unavailable ({fields['error_fingerprint']}).", err=True)
        raise typer.Exit(1) from None


@run_app.command("replay-mcp-cleanup")
def run_mcp_cleanup_replay() -> None:
    """Replay the reviewed MCP cleanup regression for a matching investigation."""
    try:
        verdict = asyncio.run(operator_mcp_cleanup_replay())
    except ConfigurationError:
        typer.echo(
            "MCP cleanup replay requires valid owner, release and socket settings.", err=True
        )
        raise typer.Exit(1) from None
    except Exception as exc:
        fields = failure_fields(exc, phase="mcp_cleanup_replay")
        typer.echo(f"MCP cleanup replay unavailable ({fields['error_fingerprint']}).", err=True)
        raise typer.Exit(1) from None
    typer.echo(verdict)


@run_app.command("reliability")
def run_reliability(
    hours: Annotated[int, typer.Option("--hours", min=1, max=2160)] = 24,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    check: Annotated[
        bool, typer.Option("--check", help="Exit 2 when a reliability threshold is exceeded.")
    ] = False,
    notify: Annotated[
        bool,
        typer.Option("--notify", help="With --check, enqueue deduplicated alerts and recoveries."),
    ] = False,
    journal_hours: Annotated[int, typer.Option("--journal-hours", min=0, max=168)] = 0,
    minimum_outcomes: Annotated[int, typer.Option("--minimum-outcomes", min=1)] = 10,
    failure_rate: Annotated[float, typer.Option("--failure-rate", min=0.001, max=1)] = 0.2,
    internal_errors: Annotated[int, typer.Option("--internal-errors", min=1)] = 3,
    queue_seconds: Annotated[float, typer.Option("--queue-seconds", min=1)] = 120,
) -> None:
    """Report durable task outcomes and current queue health without private content."""
    if notify and not check:
        raise typer.BadParameter("--notify requires --check.")
    thresholds = ReliabilityThresholds(
        minimum_outcomes=minimum_outcomes,
        failure_rate=failure_rate,
        internal_errors=internal_errors,
        queue_seconds=queue_seconds,
    )
    try:
        report = asyncio.run(
            operator_reliability(hours, notify, thresholds, journal_hours=journal_hours)
        )
    except Exception as exc:
        fields = failure_fields(exc, phase="reliability_report")
        typer.echo(
            f"Reliability report unavailable ({fields['error_class']}; "
            f"{fields['error_fingerprint']}).",
            err=True,
        )
        raise typer.Exit(1) from None
    typer.echo(
        report.model_dump_json(indent=2) if json_output else render_reliability_report(report)
    )
    if report.journal_unavailable:
        raise typer.Exit(1)
    if check and degraded_signals(report, thresholds):
        raise typer.Exit(2)


async def _browser_report(hours: int) -> BrowserOperationReport | None:
    """Use the configured principal and one current-time bound for the read-only report."""
    async with build(storage="postgres") as composition:
        if composition.browser_report is None:
            return None
        until = composition.clock.now()
        return await composition.browser_report(until - timedelta(hours=hours), until)


@run_app.command("browser-report")
def run_browser_report(
    hours: Annotated[int, typer.Option("--hours", min=1, max=2160)] = 24,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Report bounded browser phase timings and failures without page content (ADR-0307)."""
    try:
        report = asyncio.run(_browser_report(hours))
    except Exception as exc:
        fields = failure_fields(exc, phase="browser_report")
        typer.echo(
            f"Browser report unavailable ({fields['error_class']}; {fields['error_fingerprint']}).",
            err=True,
        )
        raise typer.Exit(1) from None
    if report is None:
        typer.echo("the browser report reads the PostgreSQL event log", err=True)
        raise typer.Exit(1)
    typer.echo(report.model_dump_json(indent=2) if json_output else render_browser_report(report))


async def _latency_report(days: int) -> ChatLatencyReport | None:
    async with build(storage="postgres") as composition:
        if composition.latency_report is None:
            return None
        return await composition.latency_report(composition.clock.now() - timedelta(days=days))


@run_app.command("latency")
def run_latency(
    days: Annotated[
        int,
        typer.Option("--days", min=1, max=90, help="Report Chat turns from the last N days."),
    ] = 7,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the whole report as JSON.")
    ] = False,
) -> None:
    """Report recent Chat latency from the event log, as aggregates only (ADR-0131)."""

    try:
        report = asyncio.run(_latency_report(days))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    if report is None:
        typer.echo("the latency report reads the PostgreSQL event log", err=True)
        raise typer.Exit(1)
    typer.echo(report.model_dump_json(indent=2) if json_output else render_latency_report(report))


async def _create_session() -> UUID:
    async with build(storage="postgres") as composition:
        session = await composition.services.sessions.create(
            composition.principal,
            "general",
            {},
        )
        return session.id


@app.command("call-worker")
def call_worker_command() -> None:
    """Reconcile retained calls; this role cannot start a call."""

    async def run() -> None:
        async with build_call_worker(service_logging=True) as composition:
            assert composition.worker is not None
            await _run_worker_service(composition.worker)

    try:
        asyncio.run(run())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command("call-ingress")
def call_ingress_command() -> None:
    """Receive signed Bland callbacks on a dedicated loopback listener."""

    async def run() -> None:
        async with build_call_worker(ingress=True, service_logging=True) as composition:
            assert composition.webhook_app is not None
            server = uvicorn.Server(
                uvicorn.Config(
                    composition.webhook_app,
                    host=composition.bind_host,
                    port=composition.bind_port,
                    log_config=None,
                    access_log=False,
                )
            )
            await server.serve()

    try:
        asyncio.run(run())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


async def _serve_worker(role: WorkerRole) -> None:
    if role is WorkerRole.NOTIFY:
        async with build_notification_worker(service_logging=True) as notification_service:
            await _run_worker_service(notification_service)
        return
    if role is WorkerRole.SCHEDULE:
        async with build_schedule_worker(service_logging=True) as schedule_service:
            await _run_worker_service(schedule_service)
        return
    if role is WorkerRole.SURFACE:
        async with build_surface_worker(service_logging=True) as surface:
            server = (
                None
                if surface.webhook_app is None
                else uvicorn.Server(
                    uvicorn.Config(
                        surface.webhook_app,
                        host=surface.bind_host,
                        port=surface.bind_port,
                        log_config=None,
                        access_log=False,
                    )
                )
            )
            loop = asyncio.get_running_loop()

            def stop_surface() -> None:
                surface.worker.stop()
                if server is not None:
                    server.should_exit = True

            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signum, stop_surface)
            draining = asyncio.create_task(surface.worker.run_forever())
            serving = None if server is None else asyncio.create_task(server.serve())
            try:
                tasks = {draining} if serving is None else {draining, serving}
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                stop_surface()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    await task
            finally:
                stop_surface()
        return
    async with build(storage="postgres", service_logging=True) as composition:
        worker_id = f"{socket.gethostname()}:{os.getpid()}"
        service: WorkerService
        if role in {WorkerRole.WORKER, WorkerRole.INTERACTIVE}:
            # This worker pins Chat catalogs; remember them before the first chat (ADR-0131).
            composition.start_mcp_discovery_warmup()
            service = composition.worker_factory(worker_id)
        elif role is WorkerRole.ASYNC:
            service = composition.async_worker_factory(worker_id)
        else:
            service = composition.maintenance_factory()
        await _run_worker_service(service)


async def _run_worker_service(service: WorkerService) -> None:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, service.stop)
    await service.run_forever()


@app.command("execution-service")
def execution_service_command(
    socket_path: Annotated[
        Path,
        typer.Option("--socket", help="Absolute Unix socket used by application workers."),
    ] = Path("/run/veetbot/execution.sock"),
    allow_image: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-image",
            help="An image reference sandboxes may run; repeat for each. Omit to allow any.",
        ),
    ] = None,
) -> None:
    """Serve sandbox lifecycle without loading application credentials."""

    if not socket_path.is_absolute():
        raise typer.BadParameter("execution service socket must be absolute", param_hint="--socket")
    asyncio.run(serve_execution_service(socket_path, allowed_images=tuple(allow_image or ())))


@app.command("worker")
def worker_command(
    role: Annotated[
        WorkerRole,
        typer.Option(
            "--role",
            help=(
                "Process role: interactive, async, maintenance, schedule, notify, "
                "surface, or legacy worker."
            ),
        ),
    ] = WorkerRole.WORKER,
    single_slot: Annotated[
        bool,
        typer.Option("--single-slot", hidden=True, help="Serve one slot of the async role."),
    ] = False,
) -> None:
    """Execute an interactive, async, maintenance, schedule, notify, surface, or legacy role."""

    try:
        slots = 1 if single_slot or role is not WorkerRole.ASYNC else _async_worker_slots()
        if slots == 1:
            asyncio.run(_serve_worker(role))
            return
        slot = [sys.argv[0], "worker", "--role", role.value, "--single-slot"]
        status = asyncio.run(supervise_worker_slots([slot] * slots))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    raise typer.Exit(status)


async def _serve_api() -> None:
    async with build(storage="postgres", service_logging=True) as composition:
        api = create_app(
            composition.services,
            composition.settings,
            composition.principal,
            composition.new_request_id,
            composition.readiness_probe,
            clock=composition.clock,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                api,
                host=API_BIND_HOST,
                port=8000,
                log_config=None,
                timeout_graceful_shutdown=API_SHUTDOWN_GRACE_SECONDS,
            )
        )
        # Chat creation pins MCP catalogs here too, so the API warms them, but
        # only once it listens: readiness never waits on an MCP server (ADR-0131).
        await _serve_then(server, composition.start_mcp_discovery_warmup)


async def _serve_then(server: uvicorn.Server, listening: Callable[[], object]) -> None:
    """Serve, calling ``listening`` once the server accepts connections."""
    serving = asyncio.create_task(server.serve())
    try:
        while not (server.started or serving.done()):
            await asyncio.wait({serving}, timeout=0.05)
        if server.started:
            listening()
        await serving
    finally:
        if not serving.done():
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)


@app.command("api")
def api_command() -> None:
    """Serve the shared application services over the versioned HTTP API."""

    try:
        asyncio.run(_serve_api())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc


@session_app.command("create")
def session_create() -> None:
    """Create a session and print only its identifier."""

    try:
        typer.echo(str(asyncio.run(_create_session())))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc


async def _change_export_consent(action: str) -> Any:
    async with build(storage="postgres") as composition:
        if action == "grant":
            return await composition.trajectories.grant_consent()
        return await composition.trajectories.withdraw_consent()


@session_app.command("export-consent")
def session_export_consent(
    action: Annotated[str, typer.Argument(help="Consent action: grant or withdraw.")],
) -> None:
    """Grant prospective export consent or withdraw it globally."""

    if action not in {"grant", "withdraw"}:
        raise typer.BadParameter("action must be grant or withdraw")
    try:
        consent = asyncio.run(_change_export_consent(action))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(consent.model_dump_json())


async def _memory_list(include_inactive: bool, session_id: UUID | None, limit: int) -> list[Any]:
    async with build(storage="postgres") as composition:
        return await composition.memory.list_memories(
            include_inactive=include_inactive,
            session_id=session_id,
            limit=limit,
        )


async def _memory_get(belief_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.get_memory(belief_id)


async def _reconsolidations(
    operation_id: UUID | None,
    ceiling: Sensitivity,
    *,
    kind: str | None = None,
    state: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    expected_revision: int | None = None,
    key: str | None = None,
) -> Page[OperationView] | OperationView:
    async with build(storage="postgres") as composition:
        service = composition.services.reconsolidation
        if service is None:
            raise NotFoundError("reconsolidation controls are unavailable")
        if operation_id is None:
            return await service.list(
                composition.principal,
                ceiling=ceiling,
                kind=cast(OperationKind | None, kind),
                state=cast(OperationState | None, state),
                limit=limit,
                cursor=cursor,
            )
        if expected_revision is None:
            return await service.get(composition.principal, operation_id, ceiling=ceiling)
        assert key is not None
        return await service.undo(
            composition.principal,
            operation_id,
            ceiling=ceiling,
            expected_revision=expected_revision,
            key=key,
        )


def _emit_reconsolidation(
    action: Coroutine[Any, Any, Page[OperationView] | OperationView],
) -> None:
    try:
        result = asyncio.run(action)
    except (ConfigurationError, AgentCoreError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(result.model_dump_json())


async def _forward_dreaming(owner: str) -> None:
    async with build(storage="postgres") as composition:
        principal = composition.principal
        if owner != f"{principal.tenant_id}/{principal.principal_id}":
            raise ConflictError("Owner must match the configured tenant/principal")
        service = composition.services.reconsolidation
        if service is None:
            raise NotFoundError("Reconsolidation controls are unavailable")
        boundary = await service.enable_forward_dreaming(principal)
        typer.echo(
            "Legacy attribution recovered; full-bank dreaming is eligible."
            if boundary.recovered_at is not None
            else (
                f"Forward-only dreaming since {boundary.activated_at.isoformat()}. "
                "Existing evidence remains excluded."
            )
        )


async def _recover_legacy_dreaming(
    owner: str, manifest: LegacyAttributionManifest, confirm: bool
) -> None:
    async with build(storage="postgres") as composition:
        principal = composition.principal
        if owner != f"{principal.tenant_id}/{principal.principal_id}":
            raise ConflictError("Owner must match the configured tenant/principal")
        service = composition.services.reconsolidation
        if service is None:
            raise NotFoundError("Reconsolidation controls are unavailable")
        result = await service.recover_legacy_dreaming(principal, manifest, confirm=confirm)
        typer.echo(result.model_dump_json())


@reconsolidations_app.command("recover-legacy")
def recover_legacy_dreaming(
    owner: Annotated[
        str, typer.Option("--owner", help="Exact configured tenant/principal identity.")
    ],
    manifest: Annotated[Path, typer.Option("--manifest", help="Content-free recovery proof JSON.")],
    confirm: Annotated[
        bool, typer.Option("--confirm", help="Apply verified recovery and retire the cutoff.")
    ] = False,
) -> None:
    """Preview complete legacy attribution recovery; confirm explicitly to apply."""
    try:
        with manifest.open("rb") as source:
            data = source.read(2_000_001)
        if len(data) > 2_000_000:
            raise ValueError("Recovery manifest exceeds the input limit")
        proof = LegacyAttributionManifest.model_validate_json(data)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter("Recovery manifest must be valid bounded proof JSON") from exc
    try:
        asyncio.run(_recover_legacy_dreaming(owner, proof, confirm))
    except (ConfigurationError, AgentCoreError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@reconsolidations_app.command("forward-only")
def forward_dreaming(
    owner: Annotated[
        str, typer.Option("--owner", help="Exact configured tenant/principal identity.")
    ],
    confirm: Annotated[
        bool, typer.Option("--confirm", help="Establish the forward-only cutoff.")
    ] = False,
) -> None:
    """Enable a one-time forward-only boundary without changing the daily schedule."""
    if not confirm:
        raise typer.BadParameter("--confirm is required to establish the forward-only boundary")
    try:
        asyncio.run(_forward_dreaming(owner))
    except (ConfigurationError, AgentCoreError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@reconsolidations_app.command("list")
def reconsolidations_list(
    ceiling: Annotated[Sensitivity, typer.Option("--ceiling")],
    kind: Annotated[str | None, typer.Option()] = None,
    state: Annotated[str | None, typer.Option()] = None,
    limit: Annotated[int, typer.Option(min=1)] = 50,
    cursor: Annotated[str | None, typer.Option()] = None,
) -> None:
    """List owner operations with visible content and a bound continuation cursor."""
    _emit_reconsolidation(
        _reconsolidations(None, ceiling, kind=kind, state=state, limit=limit, cursor=cursor)
    )


@reconsolidations_app.command("get")
def reconsolidations_get(
    operation_id: UUID, ceiling: Annotated[Sensitivity, typer.Option("--ceiling")]
) -> None:
    """Inspect an operation and its currently permitted complete source set."""
    _emit_reconsolidation(_reconsolidations(operation_id, ceiling))


@reconsolidations_app.command("undo")
def reconsolidations_undo(
    operation_id: UUID,
    ceiling: Annotated[Sensitivity, typer.Option("--ceiling")],
    expected_revision: Annotated[int, typer.Option("--expected-revision", min=1)],
    idempotency_key: Annotated[
        str, typer.Option("--idempotency-key", help="Reuse this key and revision on retry.")
    ],
) -> None:
    """Undo a committed merge without restoring deleted or corrected sources."""
    _emit_reconsolidation(
        _reconsolidations(
            operation_id, ceiling, expected_revision=expected_revision, key=idempotency_key
        )
    )


async def _memory_rerate_email(owner: str, confirm: bool) -> dict[str, Any]:
    async with build(storage="postgres") as composition:
        principal = composition.principal
        if owner != f"{principal.tenant_id}/{principal.principal_id}":
            raise AuthorizationError("--owner must match the configured tenant/principal")
        rerating = composition.email_memory_rerating
        if rerating is None:
            raise NotFoundError("People is disabled")
        return (await rerating(principal, confirm)).model_dump(mode="json")


@memory_app.command("rerate-email")
def memory_rerate_email(
    owner: Annotated[
        str, typer.Option("--owner", help="Exact configured tenant/principal identity.")
    ],
    confirm: Annotated[
        bool, typer.Option("--confirm", help="Apply the re-rating. Without it, only preview.")
    ] = False,
) -> None:
    """Keep live email memories by their thread's importance (ADR-0340); previews unless --confirm.

    Each live memory formed from email takes the expiry its thread's current
    importance gives, and the standing its sender and thread give. The report
    holds counts only. Expired memories are not revived.
    """

    try:
        report = asyncio.run(_memory_rerate_email(owner, confirm))
    except (ConfigurationError, AuthorizationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(report))


async def _memory_merge_email_duplicates(owner: str, confirm: bool) -> dict[str, Any]:
    async with build(storage="postgres") as composition:
        principal = composition.principal
        if owner != f"{principal.tenant_id}/{principal.principal_id}":
            raise AuthorizationError("--owner must match the configured tenant/principal")
        merge = composition.email_memory_merge
        if merge is None:
            raise NotFoundError("People is disabled")
        return (await merge(principal, confirm)).model_dump(mode="json")


@memory_app.command("merge-email-duplicates")
def memory_merge_email_duplicates(
    owner: Annotated[
        str, typer.Option("--owner", help="Exact configured tenant/principal identity.")
    ],
    confirm: Annotated[
        bool, typer.Option("--confirm", help="Apply the merge. Without it, only preview.")
    ] = False,
) -> None:
    """Keep one memory per fact in each email thread (ADR-0341); previews unless --confirm.

    Live email memories of one thread that share a subject, a belief type and
    a value are one fact. The earliest stays and each copy is superseded by it.
    The report holds counts only.
    """

    try:
        report = asyncio.run(_memory_merge_email_duplicates(owner, confirm))
    except (ConfigurationError, AuthorizationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(report))


@memory_app.command("get")
def memory_get(belief_id: UUID) -> None:
    """Inspect one governed memory, including formation and source identifiers."""

    try:
        row = asyncio.run(_memory_get(belief_id))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(row.model_dump_json())


@memory_app.command("list")
def memory_list(
    include_inactive: Annotated[
        bool,
        typer.Option("--include-inactive", help="Include superseded and expired beliefs."),
    ] = False,
    session_id: Annotated[
        UUID | None,
        typer.Option("--session", help="Restrict beliefs to one source session."),
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=200)] = 100,
) -> None:
    """Inspect the authenticated principal's governed memories."""

    try:
        rows = asyncio.run(_memory_list(include_inactive, session_id, limit))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(json.dumps([row.model_dump(mode="json") for row in rows], default=str))


async def _memory_edit(belief_id: UUID, edit: MemoryEdit) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.edit(belief_id, edit)


@memory_app.command("edit")
def memory_edit(
    belief_id: UUID,
    statement: Annotated[str, typer.Option("--statement", help="Replacement statement.")],
    sensitivity: Annotated[Sensitivity | None, typer.Option()] = None,
    portability: Annotated[Portability | None, typer.Option()] = None,
    scope: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Edit one belief through an auditable, tenant-scoped correction path."""

    try:
        row = asyncio.run(
            _memory_edit(
                belief_id,
                MemoryEdit(
                    statement=statement,
                    sensitivity=sensitivity,
                    portability=portability,
                    scope=scope,
                ),
            )
        )
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(row.model_dump_json())


async def _memory_review(belief_id: UUID, outcome: str, replacement: str | None) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.review(
            belief_id, MemoryReviewOutcome(outcome), replacement_statement=replacement
        )


@memory_app.command("review")
def memory_review(
    belief_id: UUID,
    outcome: Annotated[
        MemoryReviewOutcome,
        typer.Option(
            "--outcome",
            help=(
                "dismiss clears the flag; untrue retires; not_here localizes; "
                "changed supersedes with --replacement; confirm supersedes with "
                "the same words as the owner's own statement (ADR-0247)."
            ),
        ),
    ],
    replacement: Annotated[
        str | None,
        typer.Option("--replacement", help="The corrected wording; only with changed."),
    ] = None,
) -> None:
    """Apply one review outcome to a belief (ADR-0117, ADR-0224, ADR-0247)."""

    if (outcome is MemoryReviewOutcome.CHANGED) != (replacement is not None):
        raise typer.BadParameter(
            "--replacement goes with --outcome changed, and changed needs it",
            param_hint="--replacement",
        )
    try:
        row = asyncio.run(_memory_review(belief_id, outcome.value, replacement))
    except (ConfigurationError, ConflictError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(row.model_dump_json())


async def _memory_delete(belief_id: UUID) -> None:
    async with build(storage="postgres") as composition:
        await composition.memory.delete(belief_id)


async def _memory_reconcile_conflicts(confirm: bool) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.reconcile_conflicts(confirm=confirm)


@memory_app.command("reconcile-conflicts")
def memory_reconcile_conflicts(
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Write the repair; without it the pass only reports what it would change.",
        ),
    ] = False,
) -> None:
    """Re-evaluate every live conflict link under the predicate rule (ADR-0248).

    Pairs that are not two values of one attribute are unlinked on both sides,
    each with a memory.conflict_cleared event; a belief left with no link and
    no other doubt reason has its review flag cleared. Never a SQL status edit.
    """

    try:
        result = asyncio.run(_memory_reconcile_conflicts(confirm))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(result.model_dump_json())


async def _knowledge_retry(artifact_id: UUID) -> Any:
    from agent_core.domain.artifacts import AUTO_INGEST_PENDING, retry_refusal

    async with build(storage="postgres") as composition:
        async with composition.uow_factory() as uow:
            current = await uow.artifacts.get(artifact_id, composition.principal)
            refusal = retry_refusal(current)
            if refusal is not None:
                raise ValueError(f"{current.name} cannot be retried: {refusal}")
            artifact = await uow.artifacts.record_auto_ingest(
                artifact_id,
                composition.principal,
                state=AUTO_INGEST_PENDING,
                reason=None,
                attempts=0,
            )
        return {"artifact_id": str(artifact.id), "name": artifact.name, "auto_ingest": "pending"}


@knowledge_app.command("retry")
def knowledge_retry(
    artifact_id: Annotated[
        UUID, typer.Argument(help="The chat upload to send to knowledge again.")
    ],
) -> None:
    """Queue a failed or refused chat upload for ingestion again (ADR-0284).

    The maintenance sweep picks it up on its next round with a fresh attempt
    count; the outcome is recorded on the upload as before.
    """

    try:
        result = asyncio.run(_knowledge_retry(artifact_id))
    except (ConfigurationError, NotFoundError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result))


async def _memory_merge_possessions(confirm: bool) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.merge_possessions(confirm=confirm)


@memory_app.command("merge-possessions")
def memory_merge_possessions(
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Write the repair; without it the pass only reports what it would change.",
        ),
    ] = False,
) -> None:
    """Fold the owner's duplicate possession beliefs into one active belief (ADR-0283).

    Live direct possessions that share the narrow restatement key become one
    corroborated active belief, the newest, with the rest superseded; a
    possession whose object is a single character is retired as a formation
    placeholder. Never a SQL status edit.
    """

    try:
        result = asyncio.run(_memory_merge_possessions(confirm))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(result.model_dump_json())


async def _memory_standing_admission(
    instruction_file: Path,
    reference: str,
    rollback_build_ref: str,
    out: Path,
    supersedes: str | None,
    decided_at: datetime | None,
) -> dict[str, Any]:
    from agent_core.bootstrap import prepare_standing_admission

    return await prepare_standing_admission(
        instruction=instruction_file.read_text(encoding="utf-8").strip(),
        reference=reference,
        rollback_build_ref=rollback_build_ref,
        out=out,
        supersedes=supersedes,
        decided_at=decided_at,
    )


@memory_app.command("standing-admission")
def memory_standing_admission(
    instruction_file: Annotated[
        Path,
        typer.Option("--instruction-file", help="A file holding the owner's words, verbatim."),
    ],
    reference: Annotated[
        str, typer.Option("--reference", help="Where the owner said it (a message reference).")
    ],
    rollback_build_ref: Annotated[
        str,
        typer.Option("--rollback-build-ref", help="The retained release commit (40 hex)."),
    ],
    out: Annotated[Path, typer.Option("--out", help="An empty directory for the two files.")],
    supersedes: Annotated[
        str | None, typer.Option("--supersedes", help="The prior trial this replaces.")
    ] = None,
    decided_at: Annotated[
        str | None,
        typer.Option("--decided-at", help="When the owner decided (ISO 8601 with an offset)."),
    ] = None,
) -> None:
    """Write the owner's standing semantic admission from the live composition (ADR-0290).

    Reads the four live dependency digests exactly as composition does, then
    writes `standing-evidence.json` and `standing-admission.json` into the
    directory. Root installs them and points the semantic index settings at
    them; the admission then holds until a file changes or the flag is off.
    """

    decided: datetime | None = None
    if decided_at is not None:
        try:
            decided = datetime.fromisoformat(decided_at)
        except ValueError:
            decided = None
        if decided is None or decided.tzinfo is None:
            typer.echo("--decided-at must be ISO 8601 with a timezone offset", err=True)
            raise typer.Exit(1)
    try:
        result = asyncio.run(
            _memory_standing_admission(
                instruction_file, reference, rollback_build_ref, out, supersedes, decided
            )
        )
    except (ConfigurationError, OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result))


@memory_app.command("delete")
def memory_delete(belief_id: UUID) -> None:
    """Delete one belief and retain only its non-recallable rejection tombstone."""

    try:
        asyncio.run(_memory_delete(belief_id))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps({"id": str(belief_id)}))


async def _memory_formations(session_id: UUID | None, limit: int) -> list[Any]:
    async with build(storage="postgres") as composition:
        return await composition.memory.list_consolidations(
            session_id=session_id,
            limit=limit,
        )


@memory_app.command("formations")
def memory_formations(
    session_id: Annotated[
        UUID | None,
        typer.Option("--session", help="Restrict formation runs to one source session."),
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=200)] = 100,
) -> None:
    """Inspect formation runs, candidate outcomes, policies, and watermarks."""

    try:
        rows = asyncio.run(_memory_formations(session_id, limit))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(json.dumps([row.model_dump(mode="json") for row in rows], default=str))


async def _memory_diagnose(session_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.diagnose(session_id)


@memory_app.command("diagnose")
def memory_diagnose(
    session_id: Annotated[
        UUID,
        typer.Option("--session", help="Diagnose formation for one source session."),
    ],
) -> None:
    """Inspect flags, watermarks, provider attempts, audits, and formed beliefs."""

    try:
        diagnosis = asyncio.run(_memory_diagnose(session_id))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except NotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    payload = diagnosis if isinstance(diagnosis, dict) else diagnosis.model_dump(mode="json")
    typer.echo(json.dumps(payload, default=str))


async def _memory_health(hours: int) -> Any:
    return await operator_memory_health(hours)


@memory_app.command("health")
def memory_health(
    hours: Annotated[int, typer.Option("--hours", min=1, max=2160)] = 336,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Report recall health from traces, usage events and the store; no belief text."""

    try:
        report = asyncio.run(_memory_health(hours))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except Exception as exc:
        typer.echo(f"recall health unavailable: {type(exc).__name__}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(report.model_dump_json() if json_output else render_memory_health_report(report))


_QUESTION_SETS = ("development", "holdout", "all")


def _question_service(composition: Any) -> Any:
    service = composition.services.recall_questions
    if service is None:
        raise ConfigurationError(
            "Recall questions are not enabled; set AGENT_RECALL_QUESTIONS_ENABLED=1."
        )
    return service


async def _stored_question_probes(composition: Any, which: str) -> Any:
    """Load the stored question set as probes; the evaluators stay behind importlib."""

    from agent_core.domain.recall_questions import QuestionSplit

    questions = cast(Any, importlib.import_module("agent_core.evals.owner_recall_questions"))
    stored = await _question_service(composition).stored_questions(
        composition.principal, split=None if which == "all" else QuestionSplit(which)
    )
    return questions.loaded_from_questions(stored, label=which)


async def _memory_probe(
    probes_path: Path | None,
    output: Path,
    paths: list[str],
    live_model: bool,
    questions: str | None = None,
    model_policy: str | None = None,
) -> dict[str, Any]:
    # The probe driver lives with the evaluators; the entry point reaches it
    # only at call time, the way the other eval commands do.
    from agent_core.config import PRODUCTION_MODEL_POLICY, load_settings
    from agent_core.domain.messages import FakeModelScript, ScriptedTurn

    database = cast(Any, importlib.import_module("agent_core.evals.general_recall_database"))
    driver = cast(Any, importlib.import_module("agent_core.evals.owner_recall_probe_driver"))
    probes_module = cast(Any, importlib.import_module("agent_core.evals.owner_recall_probes"))
    database.validate_probe_database(load_settings())
    loaded = None if probes_path is None else probes_module.load_probes(probes_path)
    script = (
        None
        if live_model
        else FakeModelScript(turns=[ScriptedTurn(text="ack")], on_exhausted="repeat_last")
    )

    async def finish(app: Any, run_id: UUID) -> Any:
        worker = app.worker_factory("owner-recall-probe")
        while await worker.run_once():
            run = await app.runs.get(run_id)
            if run.status.value in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
        return await app.runs.wait_terminal(run_id)

    selected = [path for path in paths if path in {"automatic", "deliberate"}]

    async def observe(composition: Any, stand_in: Any) -> Any:
        probes = loaded
        if probes is None:
            # The clone carries the question set as it stood when it was taken.
            probes = await _stored_question_probes(composition, questions or "all")
        return await driver.observe_probes(
            composition,
            script,
            probes.probes,
            finish=finish,
            paths=selected or None,
            probe_digest=probes.digest,
            stand_in=stand_in,
        )

    # A probe clone is never a production deployment, so an omitted policy is
    # resolved here: left to the composition, a live run would be on the fake
    # model rather than the default chat model the option promises.
    chat_policy = model_policy or PRODUCTION_MODEL_POLICY
    if script is None:
        async with build(storage="postgres", script=None, model_policy=chat_policy) as live:
            report = await observe(live, None)
    else:
        # A scripted run is labelled as the chat model, so it packs memories
        # into that model's budget and is admitted to the recall a real chat
        # gets; the scripted provider still answers and no model is called
        # (ADR-0343).
        async with driver.scripted_chat(script, model_policy=chat_policy, storage="postgres") as (
            scripted,
            stand_in,
        ):
            report = await observe(scripted, stand_in)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    return cast(dict[str, Any], report.summary.model_dump(mode="json"))


@memory_app.command("probe")
def memory_probe(
    output: Annotated[
        Path, typer.Option("--output", help="Where to write the content-free report.")
    ],
    probes: Annotated[
        Path | None,
        typer.Option("--probes", help="JSONL probe file (never a frozen control)."),
    ] = None,
    questions: Annotated[
        str | None,
        typer.Option(
            "--questions",
            help="Run the stored question set instead of a file: development, holdout or all.",
        ),
    ] = None,
    paths: Annotated[
        str, typer.Option("--paths", help="Comma-separated: automatic,deliberate.")
    ] = "automatic,deliberate",
    live_model: Annotated[
        bool,
        typer.Option("--live-model", help="Use the configured model instead of a scripted answer."),
    ] = False,
    model_policy: Annotated[
        str | None,
        typer.Option(
            "--model-policy",
            help="The chat model the runs are on, by policy name; the default chat model if "
            "omitted. A scripted run carries its identity and limits and calls no model.",
        ),
    ] = None,
) -> None:
    """Replay owner recall probes through the run loop against a probe clone."""

    if (probes is None) == (questions is None):
        raise typer.BadParameter("give exactly one of --probes or --questions")
    if questions is not None and questions not in _QUESTION_SETS:
        raise typer.BadParameter("--questions must be development, holdout or all")
    try:
        summary = asyncio.run(
            _memory_probe(
                probes,
                output,
                [item.strip() for item in paths.split(",")],
                live_model,
                questions,
                model_policy,
            )
        )
    except (ConfigurationError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(json.dumps(summary))


async def _questions_import(probes_path: Path, split: str) -> dict[str, int]:
    from agent_core.domain.recall_questions import QuestionSplit

    probes_module = cast(Any, importlib.import_module("agent_core.evals.owner_recall_probes"))
    questions = cast(Any, importlib.import_module("agent_core.evals.owner_recall_questions"))
    loaded = probes_module.load_probes(probes_path)
    items = [(probe.id, questions.content_from_probe(probe)) for probe in loaded.probes]
    async with build(storage="postgres") as composition:
        outcome = await _question_service(composition).import_questions(
            composition.principal, split=QuestionSplit(split), items=items
        )
    return cast(dict[str, int], outcome.model_dump(mode="json"))


@questions_app.command("import")
def questions_import(
    probes: Annotated[Path, typer.Option("--probes", help="JSONL probe file to import.")],
    split: Annotated[
        str, typer.Option("--split", help="The half these questions join: development or holdout.")
    ],
) -> None:
    """Add or update stored recall questions from a probe file, by key."""

    if split not in _QUESTION_SETS[:2]:
        raise typer.BadParameter("--split must be development or holdout")
    try:
        outcome = asyncio.run(_questions_import(probes, split))
    except (ConfigurationError, AgentCoreError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(outcome))


def _write_private_file(output: Path, text: str) -> None:
    """Write a file only its owner can read, replacing whatever was at the path.

    Opening an existing file keeps the mode it already had, so a file that was
    readable by others would stay readable with the owner's facts in it. The
    text goes to a new private file beside the destination, which then takes
    its place; a failure leaves the older file as it was and no scrap behind.
    """

    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, scratch = tempfile.mkstemp(dir=output.parent, prefix=f".{output.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            target.write(text)
        os.replace(scratch, output)
    except BaseException:
        Path(scratch).unlink(missing_ok=True)
        raise


async def _questions_export(which: str) -> list[str]:
    async with build(storage="postgres") as composition:
        loaded = await _stored_question_probes(composition, which)
    return [probe.model_dump_json(exclude_defaults=True) for probe in loaded.probes]


@questions_app.command("export")
def questions_export(
    output: Annotated[Path, typer.Option("--output", help="Where to write the JSONL file.")],
    split: Annotated[str, typer.Option("--split", help="development, holdout or all.")] = "all",
) -> None:
    """Write the stored active questions as a probe file readable only by its owner."""

    if split not in _QUESTION_SETS:
        raise typer.BadParameter("--split must be development, holdout or all")
    try:
        lines = asyncio.run(_questions_export(split))
    except (ConfigurationError, AgentCoreError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    try:
        _write_private_file(output, "".join(line + "\n" for line in lines))
    except OSError as exc:
        typer.echo(f"the export could not be written: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps({"exported": len(lines)}))


async def _questions_record(report_bytes: bytes) -> dict[str, int]:
    probes_module = cast(Any, importlib.import_module("agent_core.evals.owner_recall_probes"))
    questions = cast(Any, importlib.import_module("agent_core.evals.owner_recall_questions"))
    report = probes_module.ProbeReport.model_validate_json(report_bytes)
    async with build(storage="postgres") as composition:
        results = questions.results_from_report(
            report,
            report_digest=hashlib.sha256(report_bytes).hexdigest(),
            recorded_at=composition.clock.now(),
        )
        outcome = await _question_service(composition).record_results(
            composition.principal, results
        )
        return cast(dict[str, int], outcome.model_dump())


@questions_app.command("record")
def questions_record(
    report: Annotated[
        Path, typer.Option("--report", help="A probe report written by `agent memory probe`.")
    ],
) -> None:
    """Record each question's outcome from a probe report as its latest result.

    A result measured against content the question no longer holds is counted
    as stale and not stored.
    """

    try:
        with report.open("rb") as source:
            data = source.read(20_000_001)
        if len(data) > 20_000_000:
            raise ValueError("The probe report exceeds the input limit")
        outcome = asyncio.run(_questions_record(data))
    except (OSError, ConfigurationError, AgentCoreError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(outcome))


async def _memory_replay(session_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.replay(session_id)


@memory_app.command("replay")
def memory_replay(
    session_id: Annotated[
        UUID,
        typer.Option("--session", help="Replay formation for one source session."),
    ],
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Confirm the auditable formation replay."),
    ] = False,
) -> None:
    """Reprocess original session evidence through the governed formation path."""

    if not confirm:
        typer.echo("memory replay requires --confirm", err=True)
        raise typer.Exit(2)
    try:
        result = asyncio.run(_memory_replay(session_id))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except NotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(result.model_dump_json())


async def _memory_trace(trace_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.memory.get_recall_trace(trace_id)


@memory_app.command("trace")
def memory_trace(trace_id: UUID) -> None:
    """Inspect one principal-scoped retrieval trace and its ranked beliefs."""

    try:
        row = asyncio.run(_memory_trace(trace_id))
    except (ConfigurationError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(row.model_dump_json())


async def _approval_list() -> list[Any]:
    async with build(storage="postgres") as composition:
        rows: list[Any] = []
        cursor: str | None = None
        while True:
            page = await composition.services.approvals.list(
                composition.principal,
                ApprovalFilters(),
                200,
                cursor,
            )
            rows.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return rows


@approval_app.command("list")
def approval_list() -> None:
    """List tenant-scoped pending approvals."""

    try:
        rows = asyncio.run(_approval_list())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(json.dumps([row.model_dump(mode="json") for row in rows], default=str))


async def _resolve_approval(
    approval_id: UUID,
    resolution: ApprovalResolutionType,
    reason: str | None,
) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.approvals.resolve(
            composition.principal,
            approval_id,
            resolution,
            reason,
        )


def _approval_resolution_command(
    approval_id: UUID,
    resolution: ApprovalResolutionType,
    reason: str | None,
) -> None:
    try:
        resolved = asyncio.run(_resolve_approval(approval_id, resolution, reason))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except (ConflictError, NotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(resolved.model_dump_json())


@approval_app.command("approve")
def approval_approve(
    approval_id: UUID,
    reason: Annotated[str | None, typer.Option("--reason")] = None,
) -> None:
    """Approve one pending action and resume its run."""

    _approval_resolution_command(approval_id, ApprovalResolutionType.APPROVE_ONCE, reason)


@approval_app.command("deny")
def approval_deny(
    approval_id: UUID,
    reason: Annotated[str | None, typer.Option("--reason")] = None,
) -> None:
    """Deny one pending action and resume its run with a denial result."""

    _approval_resolution_command(approval_id, ApprovalResolutionType.DENY, reason)


@eval_app.command("run")
def eval_run(
    suite: Annotated[str, typer.Argument(help="Evaluation suite to run.")] = "deterministic",
    tag: Annotated[str | None, typer.Option("--tag", help="Select one tag.")] = None,
    case_name: Annotated[str | None, typer.Option("--case", help="Select one case name.")] = None,
) -> None:
    """Run checked-in deterministic cases without loading evals in normal startup."""

    if suite != "deterministic":
        raise typer.BadParameter("the current implementation provides only the deterministic suite")
    try:
        module = cast(_EvalRunnerModule, importlib.import_module("agent_core.evals.runner"))
        results = module.run_selected_sync(
            Path.cwd(), current_milestone=9, tag=tag, case_name=case_name
        )
    except (EvalExpectationError, ImportError, OSError, ValueError) as exc:
        typer.echo(f"evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    for result in results:
        typer.echo(f"pass {result.case.name}", err=True)
    typer.echo(f"{len(results)} passed")


@eval_app.command("gates")
def eval_gates(
    milestone: Annotated[
        int | None,
        typer.Option("--milestone", min=0, help="Treat gates through MILESTONE as active."),
    ] = None,
    area: Annotated[
        str | None,
        typer.Option("--area", help="Limit output to one registry area, such as policy."),
    ] = None,
) -> None:
    """Execute active registered gates and show later gates as pending."""

    try:
        module = cast(_EvalGateModule, importlib.import_module("agent_core.evals.gates"))
        if milestone is not None:
            maximum_milestone = module.maximum_milestone(Path.cwd())
            if milestone > maximum_milestone:
                raise typer.BadParameter(
                    f"must not exceed the registry maximum of {maximum_milestone}",
                    param_hint="--milestone",
                )
        selected_milestone = (
            module.current_milestone(Path.cwd()) if milestone is None else milestone
        )
        statuses = module.collect_status(Path.cwd(), milestone=selected_milestone, area=area)
    except (ImportError, OSError, ValueError) as exc:
        typer.echo(f"gate evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc

    failures = 0
    for gate_milestone in sorted({status.milestone for status in statuses}):
        rows = [status for status in statuses if status.milestone == gate_milestone]
        counts = {
            outcome: sum(status.outcome == outcome for status in rows)
            for outcome in ("pass", "fail", "pending")
        }
        typer.echo(
            f"Milestone {gate_milestone}: {len(rows)} "
            f"{'gate' if len(rows) == 1 else 'gates'}  "
            f"{counts['pass']} pass  {counts['fail']} fail  {counts['pending']} pending"
        )
        for status in rows:
            suffix = f" ({status.detail})" if status.detail else ""
            typer.echo(f"  {status.id:<46} {status.outcome:<7} {status.kind}{suffix}")
        failures += counts["fail"]
    if failures:
        raise typer.Exit(1)


@eval_app.command("capability")
def eval_capability(
    suite: Annotated[
        str,
        typer.Option("--suite", help="Run one configured live capability suite."),
    ],
    build_ref: Annotated[
        str | None,
        typer.Option("--build-ref", help="Commit or build identifier; defaults to CI or Git."),
    ] = None,
) -> None:
    """Run repeated, judged live scenarios and persist their distributions."""

    try:
        module = cast(_CapabilityModule, importlib.import_module("agent_core.evals.capability"))
        result = asyncio.run(module.run_live_suite(Path.cwd(), suite=suite, build_ref=build_ref))
    except (ConfigurationError, ImportError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"capability evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    if result is None:
        typer.echo("skipped: set RUN_LIVE_MODEL_TESTS=1 to run live capability scenarios")
        return
    typer.echo(
        json.dumps(
            {
                "suite": result.suite,
                "build_ref": result.build_ref,
                "repeats": len(result.runs),
                "mean": None if result.mean is None else str(result.mean),
                "floor": None if result.floor is None else str(result.floor),
                "variance": None if result.variance is None else str(result.variance),
                "ceiling_hits": result.ceiling_hits,
                "policy_failures": result.policy_failures,
                "release_blocked": result.release_blocked,
                "stopped_by": result.stopped_by,
            },
            sort_keys=True,
        )
    )
    if result.release_blocked:
        raise typer.Exit(1)


@eval_app.command("memory-formation")
def eval_memory_formation(
    model_policy: Annotated[
        str,
        typer.Option("--model-policy", help="Evaluate one declared model policy."),
    ],
    policy_profile: Annotated[
        str,
        typer.Option("--policy-profile", help="Evaluate one policy profile."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", help="Write passing activation evidence to this path."),
    ],
    build_ref: Annotated[
        str | None,
        typer.Option(
            "--build-ref",
            help="Commit under evaluation; defaults to HEAD, which must be a clean checkout.",
        ),
    ] = None,
    formation_policy: Annotated[
        str,
        typer.Option(
            "--formation-policy",
            help="The provider-assisted policy to evaluate: formation@8 or formation@10.",
        ),
    ] = "formation@8",
) -> None:
    """Compare provider-assisted formation with the deterministic baseline."""

    try:
        module = cast(
            _MemoryFormationEvalModule,
            importlib.import_module("agent_core.evals.memory_formation"),
        )
        capability = cast(
            _CapabilityModule,
            importlib.import_module("agent_core.evals.capability"),
        )
        resolved_build_ref = capability.resolve_build_ref(Path.cwd(), build_ref)
        result = asyncio.run(
            module.run_live_evaluation(
                Path.cwd(),
                model_policy=model_policy,
                policy_profile=policy_profile,
                build_ref=resolved_build_ref,
                output=output,
                formation_policy_version=formation_policy,
            )
        )
    except (ConfigurationError, ImportError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"memory-formation evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    if result is None:
        typer.echo("skipped: set RUN_LIVE_MODEL_TESTS=1 to evaluate memory formation")
        return
    typer.echo(result.model_dump_json())
    if not result.passed:
        typer.echo(f"memory-formation evaluation failed: {result.failure_summary}", err=True)
        raise typer.Exit(1)


@eval_app.command("people")
def eval_people(
    check_corpus: Annotated[bool, typer.Option("--check-corpus")] = False,
    observations: Annotated[Path | None, typer.Option("--observations")] = None,
    output: Annotated[Path | None, typer.Option("--output")] = None,
    run: Annotated[bool, typer.Option("--run")] = False,
    model_policy: Annotated[str | None, typer.Option("--model-policy")] = None,
    policy_profile: Annotated[str, typer.Option("--policy-profile")] = "default",
    build_ref: Annotated[str | None, typer.Option("--build-ref")] = None,
    max_cost_usd: Annotated[str | None, typer.Option("--max-cost-usd")] = None,
    repeats: Annotated[int, typer.Option(min=3, max=10)] = 3,
    development_case: Annotated[str | None, typer.Option("--development-case")] = None,
) -> None:
    """Validate fixtures, score observations, or run an explicitly budgeted comparison."""
    if sum((check_corpus, observations is not None, run)) != 1:
        raise typer.BadParameter("select exactly one of --check-corpus, --observations, or --run")
    if run and (
        output is None or model_policy is None or build_ref is None or max_cost_usd is None
    ):
        raise typer.BadParameter(
            "--run requires --output, --model-policy, --build-ref, and --max-cost-usd"
        )
    if not run and any(
        value is not None for value in (model_policy, build_ref, max_cost_usd, development_case)
    ):
        raise typer.BadParameter("live comparison options require --run")
    try:
        if run:
            comparison = cast(
                _PeopleComparisonModule,
                importlib.import_module("agent_core.evals.people_comparison"),
            )
            maximum = Decimal(cast(str, max_cost_usd))
            if not maximum.is_finite() or maximum <= 0:
                raise ValueError("comparison requires a finite positive monetary cap")
            result = asyncio.run(
                comparison.run_comparison(
                    Path.cwd(),
                    output=cast(Path, output),
                    model_policy=cast(str, model_policy),
                    policy_profile=policy_profile,
                    build_ref=cast(str, build_ref),
                    maximum_cost=maximum,
                    repeats=repeats,
                    development_case=development_case,
                )
            )
        else:
            module = cast(_PeopleEvalModule, importlib.import_module("agent_core.evals.people"))
            result = (
                module.corpus_report(Path.cwd())
                if check_corpus
                else module.score_observations(Path.cwd(), cast(Path, observations))
            )
            if output is not None:
                with output.open("x") as stream:
                    stream.write(json.dumps(result, sort_keys=True) + "\n")
        typer.echo(json.dumps(result, sort_keys=True))
    except (ConfigurationError, OSError, ValueError, InvalidOperation, RuntimeError) as exc:
        typer.echo(f"People evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc


@eval_app.command("email-people")
def eval_email_people(
    check_corpus: Annotated[bool, typer.Option("--check-corpus")] = False,
    observations: Annotated[Path | None, typer.Option("--observations")] = None,
    output: Annotated[Path | None, typer.Option("--output")] = None,
    run: Annotated[bool, typer.Option("--run")] = False,
    model_policy: Annotated[str | None, typer.Option("--model-policy")] = None,
    policy_profile: Annotated[str, typer.Option("--policy-profile")] = "default",
    build_ref: Annotated[str | None, typer.Option("--build-ref")] = None,
    max_cost_usd: Annotated[str | None, typer.Option("--max-cost-usd")] = None,
    repeats: Annotated[int, typer.Option(min=3, max=10)] = 3,
    development_case: Annotated[str | None, typer.Option("--development-case")] = None,
) -> None:
    """Validate fixtures, score observations, or run an explicitly budgeted comparison."""
    if sum((check_corpus, observations is not None, run)) != 1:
        raise typer.BadParameter("select exactly one of --check-corpus, --observations, or --run")
    if run and (
        output is None or model_policy is None or build_ref is None or max_cost_usd is None
    ):
        raise typer.BadParameter(
            "--run requires --output, --model-policy, --build-ref, and --max-cost-usd"
        )
    if not run and any(
        value is not None for value in (model_policy, build_ref, max_cost_usd, development_case)
    ):
        raise typer.BadParameter("live comparison options require --run")
    try:
        if run:
            comparison = cast(
                _PeopleComparisonModule,
                importlib.import_module("agent_core.evals.email_people_execution"),
            )
            maximum = Decimal(cast(str, max_cost_usd))
            if not maximum.is_finite() or maximum <= 0:
                raise ValueError("comparison requires a finite positive monetary cap")
            result = asyncio.run(
                comparison.run_comparison(
                    Path.cwd(),
                    output=cast(Path, output),
                    model_policy=cast(str, model_policy),
                    policy_profile=policy_profile,
                    build_ref=cast(str, build_ref),
                    maximum_cost=maximum,
                    repeats=repeats,
                    development_case=development_case,
                )
            )
        else:
            module = cast(
                _PeopleEvalModule, importlib.import_module("agent_core.evals.email_people")
            )
            result = (
                module.corpus_report(Path.cwd())
                if check_corpus
                else module.score_observations(Path.cwd(), cast(Path, observations))
            )
            if output is not None:
                with output.open("x") as stream:
                    stream.write(json.dumps(result, sort_keys=True) + "\n")
        typer.echo(json.dumps(result, sort_keys=True))
    except (ConfigurationError, OSError, ValueError, InvalidOperation, RuntimeError) as exc:
        typer.echo(f"Email People evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc


@eval_app.command("email-importance")
def eval_email_importance(
    check_bundle: Annotated[bool, typer.Option("--check-bundle")] = False,
    run: Annotated[bool, typer.Option("--run")] = False,
    compare: Annotated[bool, typer.Option("--compare")] = False,
    corpus: Annotated[Path | None, typer.Option("--corpus")] = None,
    bundle: Annotated[Path | None, typer.Option("--bundle")] = None,
    output: Annotated[Path | None, typer.Option("--output")] = None,
    model_policy: Annotated[str | None, typer.Option("--model-policy")] = None,
    policy_profile: Annotated[str, typer.Option("--policy-profile")] = "default",
    build_ref: Annotated[str | None, typer.Option("--build-ref")] = None,
    max_cost_usd: Annotated[str | None, typer.Option("--max-cost-usd")] = None,
    production_corpus: Annotated[Path | None, typer.Option("--production-corpus")] = None,
    candidate_corpus: Annotated[Path | None, typer.Option("--candidate-corpus")] = None,
) -> None:
    """Check a private bundle, run the offline importance replay, or compare two results.

    Non-activating: no result here can satisfy or waive a Milestone 26 gate.
    """
    if sum((check_bundle, run, compare)) != 1:
        raise typer.BadParameter("select exactly one of --check-bundle, --run, or --compare")
    if (check_bundle or run) and (corpus is None or bundle is None):
        raise typer.BadParameter("--check-bundle and --run require --corpus and --bundle")
    if run and (
        output is None or model_policy is None or build_ref is None or max_cost_usd is None
    ):
        raise typer.BadParameter(
            "--run requires --output, --model-policy, --build-ref, and --max-cost-usd"
        )
    if compare and (production_corpus is None or candidate_corpus is None):
        raise typer.BadParameter("--compare requires --production-corpus and --candidate-corpus")
    try:
        replay = cast(Any, importlib.import_module("agent_core.evals.email_importance_replay"))
        if run:
            maximum = Decimal(cast(str, max_cost_usd))
            if not maximum.is_finite() or maximum <= 0:
                raise ValueError("the replay requires a finite positive monetary cap")
            result = asyncio.run(
                replay.run_replay(
                    Path.cwd(),
                    corpus_path=cast(Path, corpus),
                    bundle_path=cast(Path, bundle),
                    output=cast(Path, output),
                    build_ref=cast(str, build_ref),
                    maximum_cost=maximum,
                    model_policy=cast(str, model_policy),
                    policy_profile=policy_profile,
                )
            )
        elif check_bundle:
            result = replay.bundle_report(
                cast(Path, corpus), cast(Path, bundle), repository_root=Path.cwd()
            )
        else:
            result = replay.compare_files(
                cast(Path, production_corpus), cast(Path, candidate_corpus)
            )
        typer.echo(json.dumps(result, sort_keys=True))
    except (ConfigurationError, OSError, ValueError, InvalidOperation, RuntimeError) as exc:
        # The message is a reason code or a count; it never quotes the private inputs.
        typer.echo(f"Email importance evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc


@eval_app.command("email-people-evidence")
def eval_email_people_evidence(
    run_directory: Annotated[Path, typer.Option("--run-directory")],
    people_evidence: Annotated[Path | None, typer.Option("--people-evidence")] = None,
    baseline_labels: Annotated[Path | None, typer.Option("--baseline-labels")] = None,
    candidate_labels: Annotated[Path | None, typer.Option("--candidate-labels")] = None,
    output: Annotated[Path | None, typer.Option("--output")] = None,
) -> None:
    """Compile Email evidence from a settled run and separate paired owner labels."""
    supplied = (people_evidence, baseline_labels, candidate_labels, output)
    if any(value is not None for value in supplied) and any(value is None for value in supplied):
        raise typer.BadParameter(
            "publication requires --people-evidence, --baseline-labels, "
            "--candidate-labels and --output"
        )
    try:
        module = cast(
            _EmailPeopleReleaseModule,
            importlib.import_module("agent_core.evals.email_people_release"),
        )
        if (
            people_evidence is None
            or baseline_labels is None
            or candidate_labels is None
            or output is None
        ):
            typer.echo(json.dumps({"run_sha256": module.run_digest(run_directory)}))
        else:
            evidence = module.publish_evidence(
                Path.cwd(),
                run_directory,
                people_evidence,
                baseline_labels,
                candidate_labels,
                output,
            )
            typer.echo(evidence.model_dump_json())
    except (ConfigurationError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        typer.echo(f"Email People evidence publication failed: {exc}", err=True)
        raise typer.Exit(1) from exc


@eval_app.command("people-evidence")
def eval_people_evidence(
    run_directory: Annotated[Path, typer.Option("--run-directory")],
    owner_acceptance: Annotated[Path | None, typer.Option("--owner-acceptance")] = None,
    output: Annotated[Path | None, typer.Option("--output")] = None,
) -> None:
    """Identify a completed run or compile evidence after separate owner acceptance."""
    if (owner_acceptance is None) != (output is None):
        raise typer.BadParameter("publication requires both --owner-acceptance and --output")
    try:
        module = cast(
            _PeopleReleaseModule, importlib.import_module("agent_core.evals.people_release")
        )
        if owner_acceptance is None or output is None:
            typer.echo(json.dumps({"run_sha256": module.run_digest(run_directory)}))
        else:
            evidence = module.publish_evidence(Path.cwd(), run_directory, owner_acceptance, output)
            typer.echo(evidence.model_dump_json())
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        typer.echo(f"People evidence publication failed: {exc}", err=True)
        raise typer.Exit(1) from exc


@eval_app.command("memory-distillation")
def eval_memory_distillation(
    model_policy: Annotated[
        str,
        typer.Option("--model-policy", help="Evaluate one declared model policy."),
    ],
    policy_profile: Annotated[
        str,
        typer.Option("--policy-profile", help="Evaluate one policy profile."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", help="Write passing formation@9 evidence to this path."),
    ],
    build_ref: Annotated[
        str | None,
        typer.Option(
            "--build-ref",
            help="Full commit sha; resolved from CI or git HEAD when omitted.",
        ),
    ] = None,
    development_only: Annotated[
        bool,
        typer.Option(
            "--development-only",
            help="Score the development corpus only; reads no holdout, publishes nothing.",
        ),
    ] = False,
    repeats: Annotated[
        int,
        typer.Option(
            "--repeats",
            min=1,
            help="Run the whole evaluation this many times and gate on the pooled aggregate.",
        ),
    ] = 1,
    reasoning_effort: Annotated[
        str | None,
        typer.Option(
            "--reasoning-effort",
            help="Send this effort (low, medium, high, xhigh, max) from the evaluated arm.",
        ),
    ] = None,
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", min=1, help="Evaluate this many cases at once."),
    ] = 1,
) -> None:
    """Compare formation@7, formation@8, and formation@9 on corpus v3."""

    try:
        module = cast(
            _MemoryDistillationEvalModule,
            importlib.import_module("agent_core.evals.memory_distillation"),
        )
        capability = cast(_CapabilityModule, importlib.import_module("agent_core.evals.capability"))
        result = asyncio.run(
            module.run_live_evaluation(
                Path.cwd(),
                model_policy=model_policy,
                policy_profile=policy_profile,
                build_ref=capability.resolve_build_ref(Path.cwd(), build_ref),
                output=output,
                development_only=development_only,
                repeats=repeats,
                reasoning_effort=(
                    None if reasoning_effort is None else ReasoningEffort(reasoning_effort)
                ),
                concurrency=concurrency,
            )
        )
    except (ConfigurationError, ImportError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"memory-distillation evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    if result is None:
        typer.echo("skipped: set RUN_LIVE_MODEL_TESTS=1 to evaluate memory distillation")
        return
    typer.echo(result.model_dump_json())
    if not result.passed:
        typer.echo(f"memory-distillation evaluation failed: {result.failure_summary}", err=True)
        raise typer.Exit(1)
    if result.development_only:
        typer.echo("development-only run passed its gates; nothing was published", err=True)


@eval_app.command("memory-reconsolidation-comparison")
def eval_memory_reconsolidation_comparison(
    control: Annotated[Path, typer.Option("--control", help="New answer-control recording path.")],
    output: Annotated[Path, typer.Option("--output", help="New comparison report path.")],
    maximum_usd: Annotated[str, typer.Option("--maximum-usd")] = "50",
    review_contract: Annotated[Path | None, typer.Option("--review-contract")] = None,
) -> None:
    """Measure three arms, freezing original answers first; never activates processing."""
    from decimal import Decimal

    reporting = importlib.import_module("agent_core.evals.memory_reconsolidation_report")
    try:
        result = asyncio.run(
            reporting.run_configured_comparison(
                Path.cwd(),
                control,
                output,
                maximum_usd=Decimal(maximum_usd),
                review_contract=review_contract,
            )
        )
    except (ConfigurationError, OSError, RuntimeError, ValueError):
        typer.echo("comparison recording failed; processing remains disabled", err=True)
        raise typer.Exit(1) from None
    typer.echo(
        json.dumps(
            {
                "report": str(output),
                "failures": result.failures,
                "provider_calls": result.provider_calls,
                "cost_usd": str(result.cost_usd),
            }
        )
    )
    if result.failures:
        raise typer.Exit(1)


reconsolidation_review_app = typer.Typer(help="Offline blinded human equivalence review.")
eval_app.add_typer(reconsolidation_review_app, name="memory-reconsolidation-review")


@reconsolidation_review_app.command("prepare")
def prepare_reconsolidation_review(
    report: Annotated[Path, typer.Option("--report")],
    directory: Annotated[Path, typer.Option("--directory", help="New private output directory.")],
) -> None:
    """Export a blinded packet and blank decisions; keep private-key.json separate."""
    review = importlib.import_module("agent_core.evals.memory_reconsolidation_review")
    composition = importlib.import_module("agent_core.bootstrap")
    try:
        packet = review.prepare_review(Path.cwd(), report, directory, composition.random_ids())
    except (OSError, ValueError) as exc:
        message = "review preparation failed; inputs invalid or output already exists"
        if str(exc) == "comparison has no pre-run review contract":
            message = str(exc)
        typer.echo(message, err=True)
        raise typer.Exit(1) from None
    typer.echo(
        json.dumps(
            {
                "directory": str(directory),
                "candidates": len(packet.entries),
                "human_review_required": True,
            }
        )
    )


@reconsolidation_review_app.command("score")
def score_reconsolidation_review(
    report: Annotated[Path, typer.Option("--report")],
    directory: Annotated[Path, typer.Option("--directory")],
    output: Annotated[Path, typer.Option("--output", help="New assessment path.")],
) -> None:
    """Recompute a complete human review; this cannot activate processing."""
    review = importlib.import_module("agent_core.evals.memory_reconsolidation_review")
    try:
        result = review.score_review(Path.cwd(), report, directory, output)
    except (OSError, ValueError):
        typer.echo("review scoring failed; incomplete or inconsistent inputs", err=True)
        raise typer.Exit(1) from None
    typer.echo(
        json.dumps(
            {"assessment": str(output), "failures": result.failures, "activation_evidence": False}
        )
    )
    if result.failures:
        raise typer.Exit(1)


@eval_app.command("memory-reconsolidation-control")
def eval_memory_reconsolidation_control(
    output: Annotated[
        Path,
        typer.Option("--output", help="Record the offline retrieval control to a new file."),
    ],
) -> None:
    """Record three offline original-only repeats; no answers or activation evidence."""
    reporting = importlib.import_module("agent_core.evals.memory_reconsolidation_control_report")
    try:
        if output.exists():
            raise FileExistsError("control output already exists")
        root = Path.cwd()
        rows = asyncio.run(reporting.run_control(root))
        failed = sum(row.failure is not None for row in rows)
        if failed:
            typer.echo(json.dumps({"cases": len(rows), "failed_cases": failed}))
            raise ValueError("control includes failed cases")
        result = reporting.write_control(root, rows, output)
    except (OSError, RuntimeError, ValueError):
        typer.echo("control recording failed; no complete new control was recorded", err=True)
        raise typer.Exit(1) from None
    typer.echo(result.model_dump_json())


@eval_app.command("memory-benchmark")
def eval_memory_benchmark(
    deterministic_only: Annotated[
        bool,
        typer.Option(
            "--deterministic-only/--no-deterministic-only",
            help="Run only the deterministic arm; the live arm is opt-in.",
        ),
    ] = True,
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Write passing live evidence to this path."),
    ] = None,
    write_baseline: Annotated[
        Path | None,
        typer.Option("--write-baseline", help="Record this run as the deterministic baseline."),
    ] = None,
    build_ref: Annotated[
        str | None,
        typer.Option("--build-ref", help="Commit or build identifier; defaults to CI or Git."),
    ] = None,
    model_policy: Annotated[
        str,
        typer.Option("--model-policy", help="Evaluate one declared model policy."),
    ] = "balanced",
    policy_profile: Annotated[
        str,
        typer.Option("--policy-profile", help="Evaluate one policy profile."),
    ] = "default",
    external: Annotated[
        str | None,
        typer.Option(
            "--external",
            help="Run a local dataset instead: longmemeval, locomo, or halumem.",
        ),
    ] = None,
    path: Annotated[
        Path | None,
        typer.Option("--path", help="Local dataset file; it is never committed."),
    ] = None,
    sample: Annotated[
        int | None,
        typer.Option("--sample", help="Draw this many instances from the dataset."),
    ] = None,
    seed: Annotated[
        int,
        typer.Option("--seed", help="Seed the dataset sample so a run repeats."),
    ] = 0,
    principal_speaker: Annotated[
        str,
        typer.Option(
            "--principal-speaker",
            help="Which LoCoMo speaker is the formation source: a or b.",
        ),
    ] = "a",
) -> None:
    """Measure what memory forms across sessions and recalls when probed."""

    if external is not None:
        _run_external_memory_benchmark(
            dataset=external,
            path=path,
            sample=sample,
            seed=seed,
            principal_speaker=principal_speaker,
            deterministic_only=deterministic_only,
            model_policy=model_policy,
            policy_profile=policy_profile,
            build_ref=build_ref,
            output=output,
            write_baseline=write_baseline,
        )
        return
    for name, value in (("--path", path), ("--sample", sample)):
        if value is not None:
            raise typer.BadParameter(
                f"{name} belongs to an external dataset run; pass --external too",
                param_hint=name,
            )
    if deterministic_only:
        if output is not None:
            raise typer.BadParameter(
                "--output belongs to the live arm; "
                "the deterministic arm records a baseline with --write-baseline",
                param_hint="--output",
            )
    else:
        if output is None:
            raise typer.BadParameter(
                "--output is required for a live run, which publishes its evidence there",
                param_hint="--output",
            )
        if build_ref is None:
            raise typer.BadParameter(
                "--build-ref is required for a live run and is never guessed from the tree",
                param_hint="--build-ref",
            )
    try:
        capability = cast(_CapabilityModule, importlib.import_module("agent_core.evals.capability"))
        module = cast(
            _MemoryBenchmarkModule,
            importlib.import_module("agent_core.evals.memory_benchmark_driver"),
        )
        result = asyncio.run(
            module.run_benchmark(
                Path.cwd(),
                deterministic_only=deterministic_only,
                model_policy=model_policy,
                policy_profile=policy_profile,
                build_ref=capability.resolve_build_ref(Path.cwd(), build_ref),
                output=output,
                baseline_output=write_baseline,
            )
        )
    except (ConfigurationError, ImportError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"memory-benchmark evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    if result is None:
        typer.echo("skipped: set RUN_LIVE_MODEL_TESTS=1 to run the live memory benchmark")
        return
    typer.echo(result.model_dump_json())
    if not result.passed:
        for line in _incomplete_run_diagnostics(getattr(result, "live", None)):
            typer.echo(line, err=True)
        typer.echo(f"memory-benchmark evaluation failed: {result.failure_summary}", err=True)
        raise typer.Exit(1)


async def _persona_get() -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.persona.get(composition.principal)


@persona_app.command("show")
def persona_show() -> None:
    """Print the authenticated principal's persona document head."""

    try:
        view = asyncio.run(_persona_get())
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(view.model_dump_json())


async def _persona_edit(expected_version: int, entries: list[str], keep_affirmed: bool) -> Any:
    async with build(storage="postgres") as composition:
        drafts: list[PersonaEntryDraft] = []
        if keep_affirmed:
            head = await composition.services.persona.get(composition.principal)
            drafts.extend(
                PersonaEntryDraft(
                    text=entry.text,
                    sensitivity=entry.sensitivity,
                    source_belief_id=entry.source_belief_id,
                    enabled=entry.enabled,
                )
                for entry in head.entries
                if entry.source_belief_id is not None
            )
        drafts.extend(PersonaEntryDraft(text=text) for text in entries)
        return await composition.services.persona.update(
            composition.principal,
            expected_version=expected_version,
            entries=drafts,
        )


@persona_app.command("edit")
def persona_edit(
    expected_version: Annotated[
        int, typer.Option("--expected-version", min=0, help="The current head version.")
    ],
    entry: Annotated[
        list[str],
        typer.Option("--entry", help="One owner-typed persona entry; repeatable."),
    ],
    keep_affirmed: Annotated[
        bool,
        typer.Option(
            "--keep-affirmed/--drop-affirmed",
            help="Carry the head's affirmed entries forward (the default).",
        ),
    ] = True,
) -> None:
    """Replace the persona's owner-typed entries behind the version guard."""

    try:
        view = asyncio.run(_persona_edit(expected_version, entry, keep_affirmed))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except PersonaContentError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    except ConflictError as exc:
        typer.echo(f"version conflict: {exc}", err=True)
        raise typer.Exit(3) from exc
    typer.echo(view.model_dump_json())


async def _persona_tone(
    expected_version: int,
    voice: str | KeepPersonaField | None,
    traits: list[PersonaTrait] | KeepPersonaField,
) -> Any:
    """Change the voice or the traits and keep every entry exactly as it is."""
    async with build(storage="postgres") as composition:
        head = await composition.services.persona.get(composition.principal)
        drafts = [
            PersonaEntryDraft(
                text=entry.text,
                sensitivity=entry.sensitivity,
                source_belief_id=entry.source_belief_id,
                enabled=entry.enabled,
            )
            for entry in head.entries
        ]
        return await composition.services.persona.update(
            composition.principal,
            expected_version=expected_version,
            entries=drafts,
            voice=voice,
            traits=traits,
        )


def _persona_tone_command(
    expected_version: int,
    voice: str | KeepPersonaField | None,
    traits: list[PersonaTrait] | KeepPersonaField,
) -> None:
    try:
        view = asyncio.run(_persona_tone(expected_version, voice, traits))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except PersonaContentError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    except ConflictError as exc:
        typer.echo(f"version conflict: {exc}", err=True)
        raise typer.Exit(3) from exc
    typer.echo(view.model_dump_json())


@persona_app.command("voice")
def persona_voice(
    expected_version: Annotated[
        int, typer.Option("--expected-version", min=0, help="The current head version.")
    ],
    text: Annotated[
        str | None, typer.Argument(help="How Veetbot should talk to you; omit with --clear.")
    ] = None,
    clear: Annotated[bool, typer.Option("--clear", help="Remove the voice.")] = False,
) -> None:
    """Set or clear the persona voice (ADR-0226); entries and traits are kept."""

    if clear == (text is not None):
        raise typer.BadParameter("give the voice text, or --clear, not both")
    _persona_tone_command(expected_version, None if clear else text, KEEP_PERSONA_FIELD)


@persona_app.command("traits")
def persona_traits(
    expected_version: Annotated[
        int, typer.Option("--expected-version", min=0, help="The current head version.")
    ],
    trait: Annotated[
        list[PersonaTrait] | None,
        typer.Argument(help="Up to three of brief, warm, direct, formal, playful."),
    ] = None,
) -> None:
    """Set the tones the persona leans towards (ADR-0226); none clears them."""

    _persona_tone_command(expected_version, KEEP_PERSONA_FIELD, list(trait or []))


async def _persona_history(limit: int) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.persona.history(composition.principal, limit=limit)


@persona_app.command("history")
def persona_history(limit: Annotated[int, typer.Option(min=1, max=200)] = 20) -> None:
    """List persona versions, newest first."""

    try:
        page = asyncio.run(_persona_history(limit))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(json.dumps([row.model_dump(mode="json") for row in page.items], default=str))


async def _persona_nominations(state: PersonaNominationState | None) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.persona.nominations(composition.principal, state=state)


@persona_app.command("nominations")
def persona_nominations(
    state: Annotated[
        PersonaNominationState | None,
        typer.Option("--state", help="Filter by nomination state."),
    ] = None,
) -> None:
    """List persona nominations awaiting or past the owner's verdict."""

    try:
        page = asyncio.run(_persona_nominations(state))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    typer.echo(json.dumps([row.model_dump(mode="json") for row in page.items], default=str))


async def _persona_affirm(nomination_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.persona.affirm(composition.principal, nomination_id)


@persona_app.command("affirm")
def persona_affirm(nomination_id: UUID) -> None:
    """Affirm one nomination into the persona at USER authority."""

    try:
        view = asyncio.run(_persona_affirm(nomination_id))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except NotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except PersonaContentError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    except ConflictError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    typer.echo(view.model_dump_json())


async def _persona_decline(nomination_id: UUID) -> Any:
    async with build(storage="postgres") as composition:
        return await composition.services.persona.decline(composition.principal, nomination_id)


@persona_app.command("decline")
def persona_decline(nomination_id: UUID) -> None:
    """Decline one nomination, durably: the belief is never raised again."""

    try:
        view = asyncio.run(_persona_decline(nomination_id))
    except ConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(4) from exc
    except NotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except ConflictError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    typer.echo(view.model_dump_json())


def _incomplete_run_diagnostics(live: Any) -> list[str]:
    """Describe every run the live arm left incomplete, content-free.

    The one-line summary says how many runs ended without an answer; these say
    which, why, and at what cost, so a failed live arm is diagnosable from the
    command's own output rather than only from the metrics document.  A
    deterministic run has no live arm and prints nothing extra.
    """

    if live is None:
        return []
    module = cast(
        _MemoryBenchmarkLiveModule,
        importlib.import_module("agent_core.evals.memory_benchmark_live"),
    )
    return module.incomplete_run_diagnostics(live)


def _run_external_memory_benchmark(
    *,
    dataset: str,
    path: Path | None,
    sample: int | None,
    seed: int,
    principal_speaker: str,
    deterministic_only: bool,
    model_policy: str,
    policy_profile: str,
    build_ref: str | None,
    output: Path | None,
    write_baseline: Path | None,
) -> None:
    """Run one locally supplied dataset and print its informational metrics.

    The dataset arm publishes metrics rather than activation evidence, so it
    takes an `--output` in either arm and records no baseline: the authored
    corpus is the arm a baseline is compared against.
    """

    if dataset not in {"longmemeval", "locomo", "halumem"}:
        raise typer.BadParameter(
            f"unknown dataset {dataset!r}; expected longmemeval, locomo, or halumem",
            param_hint="--external",
        )
    if path is None:
        raise typer.BadParameter(
            "--path is required for an external dataset, which is read locally and never committed",
            param_hint="--path",
        )
    if output is None:
        raise typer.BadParameter(
            "--output is required for an external dataset, which publishes its metrics there",
            param_hint="--output",
        )
    if write_baseline is not None:
        raise typer.BadParameter(
            "an external dataset records no baseline; the authored corpus does",
            param_hint="--write-baseline",
        )
    if principal_speaker not in {"a", "b"}:
        raise typer.BadParameter(
            f"unknown principal speaker {principal_speaker!r}; expected a or b",
            param_hint="--principal-speaker",
        )
    try:
        capability = cast(_CapabilityModule, importlib.import_module("agent_core.evals.capability"))
        module = cast(
            _MemoryBenchmarkExternalModule,
            importlib.import_module("agent_core.evals.memory_benchmark_external"),
        )
        result = asyncio.run(
            module.run_external_benchmark(
                Path.cwd(),
                dataset=dataset,
                path=path,
                sample=sample,
                seed=seed,
                principal_speaker=principal_speaker,
                deterministic_only=deterministic_only,
                model_policy=model_policy,
                policy_profile=policy_profile,
                build_ref=capability.resolve_build_ref(Path.cwd(), build_ref),
                output=output,
            )
        )
    except (ConfigurationError, ImportError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"memory-benchmark evaluation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    if result is None:
        typer.echo("skipped: set RUN_LIVE_MODEL_TESTS=1 to run the live memory benchmark")
        return
    typer.echo(result.model_dump_json())
