"""Read why the owner's own runs failed and where their time went (ADR-0281)."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from copy import deepcopy
from typing import Any
from uuid import UUID

from agent_core.application.cockpit_installation import INSTALL_SCOPES, ready_proposal
from agent_core.domain.code import RUN_INSPECT_TOOL_NAME
from agent_core.domain.errors import NotFoundError
from agent_core.domain.events import EventEnvelope
from agent_core.domain.messages import TextPart
from agent_core.domain.policies import IdempotencyClass, RiskLevel, SideEffectClass, TrustLevel
from agent_core.domain.runs import FailureReason, Run
from agent_core.domain.schedules import OccurrenceDisposition
from agent_core.domain.tool_output import content_bytes
from agent_core.domain.tools import (
    ToolExecutionContext,
    ToolFailure,
    ToolFailureKind,
    ToolResult,
    ToolSpec,
)
from agent_core.observability.journal import JournalIncident
from agent_core.ports.persistence import UnitOfWorkFactory

_DEFAULT_SCAN = 50
_MAXIMUM_SCAN = 200
_MAXIMUM_FAILURES = 8
_PAGE_EVENTS = 100
# Also respect the deployment's inline limit, which can be as low as 1 KiB.
_PAGE_BYTES = 3400
_LOG_CHARACTERS = 300
_FAILURE_CODE = re.compile(r"^job\.[a-z_]+$")
# Platform-authored wording; a run's other failure messages can quote what it read.
_PLATFORM_ERROR_CLASSES = frozenset({"RunDeadlineExceeded"})

_HINTS = {
    "job.response_limit": (
        "One HTTP response passed the job's byte ceiling (48 KiB at most). A caught refusal "
        "still fails the run. Ask for fewer fields, such as a GraphQL query, or smaller pages."
    ),
    "job.request_limit": (
        "The job used all its approved HTTP requests. Make fewer calls or batch them."
    ),
    "job.host_refused": "The URL's host is not in the job's approved grant.",
    "job.feed_refused": "The job published a feed its grant does not name.",
    "job.grant_missing": "The schedule's pinned grant no longer exists; approve a new one.",
    "job.revision_unpublished": "The pinned job revision has no commit; publish it first.",
    "job.disabled": "Jobs are switched off on this server.",
    "job.model_budget_exceeded": "The job spent its approved model budget.",
    FailureReason.DEADLINE_EXCEEDED.value: (
        "The run passed its timeout, which also covers queueing, sandbox start and cleanup. "
        "Compare the timeline's gaps with the schedule's run_timeout_seconds."
    ),
}


def _failure(kind: ToolFailureKind, reason: str, detail: str) -> ToolResult:
    return ToolResult(
        ok=False,
        content=[],
        failure=ToolFailure(kind=kind, reason_code=reason, detail=detail, retryable=False),
    )


def _not_found() -> ToolResult:
    return _failure(
        ToolFailureKind.NOT_FOUND,
        "run.inspect_not_found",
        "No such run or schedule. A deleted chat erases its runs' links.",
    )


def _code(run: Run) -> str | None:
    """The failure's machine code, never free text a program or provider wrote."""
    message = run.failure.message if run.failure else ""
    return message if _FAILURE_CODE.fullmatch(message) else None


def _hint(run: Run) -> str | None:
    """The repair hint for a known job failure code."""
    if run.failure is None:
        return None
    return _HINTS.get(_code(run) or run.failure.reason.value)


def _seconds(run: Run) -> float:
    return round((run.updated_at - run.created_at).total_seconds(), 1)


def _timeline_line(event: EventEnvelope, base: Run) -> tuple[str, bool]:
    """One event as a line, plus whether it carries text a program wrote."""
    offset = (event.created_at - base.created_at).total_seconds()
    payload = event.payload
    kind = event.event_type
    parts = [f"+{offset:.1f}s", kind]
    untrusted = False
    if kind == "job.log":
        parts.append(str(payload.get("message", ""))[:_LOG_CHARACTERS])
        untrusted = True
    elif kind.startswith("job.broker."):
        parts.extend(
            str(payload[key])
            for key in ("operation", "outcome", "reason_code")
            if payload.get(key) is not None
        )
        if isinstance(payload.get("duration_ms"), int):
            parts.append(f"{payload['duration_ms']}ms")
    elif kind.startswith("tool.call."):
        # Only the name: a tool's arguments and result can be long or private.
        parts.extend(
            str(payload[key]) for key in ("name", "reason_code") if payload.get(key) is not None
        )
    elif kind == "run.claimed":
        parts.append(f"attempt {payload.get('attempt')} on {payload.get('worker_id')}")
    return " ".join(parts), untrusted


def _page_text(body: dict[str, Any], lines: list[str]) -> str:
    return json.dumps(body, separators=(",", ":")) + "\n" + "\n".join(lines)


class RunInspectTool:
    spec = ToolSpec(
        name=RUN_INSPECT_TOOL_NAME,
        version="1.0.0",
        description=(
            "Read why scheduled runs failed and where their time went, before calling a cause "
            "unknown. "
            "schedule_history: pause state, limits and recent failures with repair hints, "
            "for schedule_id from schedule.list. run: one run's status, failure and timed "
            "event timeline, for run_id. A widget's device failures are in cockpit.read."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["schedule_history", "run"]},
                "schedule_id": {"type": "string", "format": "uuid"},
                "run_id": {"type": "string", "format": "uuid"},
                "scan": {"type": "integer", "minimum": 1, "maximum": _MAXIMUM_SCAN},
                "after_sequence": {"type": "integer", "minimum": 0},
            },
            "required": ["operation"],
            "additionalProperties": False,
        },
        output_schema={"type": "object"},
        side_effect=SideEffectClass.NONE,
        risk=RiskLevel.LOW,
        idempotency=IdempotencyClass.READ_ONLY,
        required_scopes={"run.read"},
        timeout_seconds=30,
        maximum_output_bytes=16 * 1024,
        allow_parallel=True,
        output_trust=TrustLevel.INTERNAL_TOOL,
    )

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        legacy: bool = False,
        code_release: str | None = None,
        inline_output_bytes: int = 4096,
    ) -> None:
        self._uow_factory = uow_factory
        self._code_release = code_release
        self._page_bytes = min(_PAGE_BYTES, self.spec.maximum_output_bytes, inline_output_bytes)
        if not legacy:
            schema = deepcopy(self.spec.input_schema)
            schema["properties"]["operation"]["enum"].append("incidents")
            self.spec = self.spec.model_copy(
                update={
                    "version": "1.1.0",
                    "input_schema": schema,
                    "description": self.spec.description
                    + " incidents: automatic investigations and available repair drafts.",
                }
            )

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
        """Answer one inspection, reading only what the owner's scopes allow."""
        operation = arguments["operation"]
        if operation == "incidents" and self.spec.version == "1.1.0":
            if not {"run.read", "notification.read"} <= context.principal.scopes:
                return _failure(
                    ToolFailureKind.PERMISSION,
                    "run.inspect_incident_scope",
                    "Reading incident investigations needs run.read and notification.read.",
                )
            async with self._uow_factory() as uow:
                events = await uow.process_events.list_filtered(
                    tenant_id=context.principal.tenant_id,
                    principal_id=context.principal.principal_id,
                    session_id=None,
                    event_types=frozenset({"ops.incident.investigated"}),
                    limit=3,
                )
                incidents = []
                for event in reversed(events):
                    incident = JournalIncident.model_validate(event.payload["incident"]).model_dump(
                        mode="json"
                    )
                    incident["observed_at"] = event.created_at.isoformat()
                    replay = await uow.process_events.get_by_derivation(
                        f"ops.incident.replay:{event.id}"
                    )
                    if replay is not None and (
                        replay.event_type == "ops.incident.replayed"
                        and replay.payload.get("tenant_id") == context.principal.tenant_id
                        and replay.payload.get("principal_id") == context.principal.principal_id
                        and replay.payload.get("fingerprint") == incident["fingerprint"]
                        and replay.payload.get("release_id") == incident["release_id"]
                        and replay.payload.get("verdict")
                        in ("reproduced", "not_reproduced", "inconclusive")
                        and re.fullmatch(r"[0-9a-f]{64}", str(replay.payload.get("test_sha256")))
                    ):
                        receipt = {key: replay.payload[key] for key in ("verdict", "test_sha256")}
                        if receipt["verdict"] == "reproduced":
                            receipt["sandbox_trigger"] = (
                                "An HTTP response read failed during a second tool discovery. "
                                "The SDK child failure caused its AnyIO task group to cancel "
                                "the connection owner before release."
                            )
                        incident["sandbox_replay"] = receipt
                    incidents.append(incident)
                repairs = await uow.process_events.list_filtered(
                    tenant_id=context.principal.tenant_id,
                    principal_id=context.principal.principal_id,
                    session_id=None,
                    event_types=frozenset({"ops.repair.finished"}),
                    limit=8,
                )
            body: dict[str, Any] = {"incidents": incidents}
            if repairs:
                body["repairs"] = [
                    {
                        key: event.payload[key]
                        for key in (
                            "release_id",
                            "fingerprint",
                            "status",
                            "slug",
                            "digest",
                            "test_sha256",
                            "controls",
                            "controls_passed",
                            "diagnosis",
                            "error_class",
                            "location",
                            "case_id",
                        )
                        if key in event.payload
                    }
                    for event in reversed(repairs)
                ]

            if {"code.read", "code.write"} <= context.principal.scopes:
                for incident in incidents:
                    if (
                        self._code_release is not None
                        and incident["release_id"] == self._code_release
                        and (not incident["mcp_transports"] or "http" in incident["mcp_transports"])
                        and incident["event"] == "mcp_connection_close_failed"
                        and incident["causes"] == ["MCPTransportError", "CancelledError"]
                    ):
                        identity = f"{self._code_release}/{incident['fingerprint']}"
                        suffix = hashlib.sha256(identity.encode()).hexdigest()[:24]
                        body["sandbox_case"] = {
                            "release": self._code_release,
                            "fingerprint": incident["fingerprint"],
                            "draft_slug": f"mcp-cleanup-{suffix}",
                            "observed_transports": incident["mcp_transports"],
                            "instructions": (
                                "For an owner-requested diagnosis, use code.read and this draft "
                                "to design an offline lifecycle experiment. Write a pytest with "
                                "code.draft. Run a control and a one-change regression with "
                                "code.test. Record who initiated cancellation and the first-party "
                                "cause chain. Report the failing draft and check receipt. "
                                "Distinguish the sandbox trigger from production attribution. "
                                "For an owner-requested fix, run "
                                "tests/unit/test_mcp_http_cleanup_diagnosis.py on the unchanged "
                                "base. Fix the product code, then rerun the same regression, "
                                "both controls and the affected lifecycle tests. Report the "
                                "tested draft and results."
                            ),
                        }
                        break
            return ToolResult(
                ok=True,
                structured=body,
                content=[TextPart(text=json.dumps(body))],
                output_trust=TrustLevel.INTERNAL_TOOL,
            )
        identifier = arguments.get("schedule_id" if operation == "schedule_history" else "run_id")
        if not identifier:
            return _failure(
                ToolFailureKind.INVALID_ARGUMENTS,
                "run.inspect_id_required",
                f"{operation} needs its identifier.",
            )
        if operation == "schedule_history" and "schedule.read" not in context.principal.scopes:
            return _failure(
                ToolFailureKind.PERMISSION,
                "run.inspect_schedule_scope",
                "Reading a schedule's history needs schedule.read.",
            )
        try:
            if operation == "schedule_history":
                return await self._schedule_history(
                    UUID(identifier), arguments.get("scan", _DEFAULT_SCAN), context
                )
            return await self._run(UUID(identifier), arguments.get("after_sequence", 0), context)
        except NotFoundError:
            return _not_found()

    async def _schedule_history(
        self, schedule_id: UUID, scan: int, context: ToolExecutionContext
    ) -> ToolResult:
        """A schedule's state and recent failures, with free text withheld."""
        principal = context.principal
        counts: Counter[str] = Counter()
        failures: list[dict[str, Any]] = []
        async with self._uow_factory() as uow:
            schedule = await uow.schedules.get(schedule_id, principal)
            revision = await uow.schedules.get_revision(
                schedule_id, schedule.current_revision, principal
            )
            occurrences = await uow.schedule_occurrences.list(schedule_id, principal, limit=scan)
            for occurrence in occurrences:
                entry: dict[str, Any] = {
                    "fired_at": occurrence.nominal_fire_at.isoformat(),
                    "trigger": occurrence.trigger.value,
                }
                if occurrence.run_id is None:
                    if occurrence.disposition is OccurrenceDisposition.MATERIALIZED:
                        counts["LINK_ERASED"] += 1
                        continue
                    counts[occurrence.disposition.value] += 1
                    entry.update(
                        disposition=occurrence.disposition.value, code=occurrence.reason_code
                    )
                else:
                    try:
                        run = await uow.runs.get(occurrence.run_id, principal)
                    except NotFoundError:
                        counts["LINK_ERASED"] += 1
                        continue
                    counts[run.status.value] += 1
                    if run.failure is None:
                        continue
                    entry.update(
                        run_id=str(run.id),
                        reason=run.failure.reason.value,
                        error_class=run.failure.error_class,
                        code=_code(run),
                        hint=_hint(run),
                        seconds=_seconds(run),
                    )
                if len(failures) < _MAXIMUM_FAILURES:
                    failures.append(entry)
        body = {
            "title": revision.title,
            "state": schedule.state.value,
            "pause_reason": schedule.pause_reason.value if schedule.pause_reason else None,
            "consecutive_failures": schedule.consecutive_failures,
            "max_consecutive_failures": revision.max_consecutive_failures,
            "run_timeout_seconds": revision.run_timeout_seconds,
            "scanned": len(occurrences),
            "counts": dict(counts),
            "failures": failures,
        }
        return ToolResult(
            ok=True,
            content=[TextPart(text=json.dumps(body, separators=(",", ":")))],
            structured=body,
            output_trust=TrustLevel.INTERNAL_TOOL,
        )

    async def _run(
        self, run_id: UUID, after_sequence: int, context: ToolExecutionContext
    ) -> ToolResult:
        """One run's status, failure and paged timed event timeline."""
        principal = context.principal
        preparations: list[dict[str, Any]] = []
        more_preparations = False
        async with self._uow_factory() as uow:
            run = await uow.runs.get(run_id, principal)
            events = await uow.events.list_after(
                run.session_id, after_sequence, principal, run_id=run_id, limit=_PAGE_EVENTS + 1
            )
            if (
                not after_sequence
                and run.session_id == context.session_id
                and context.run_kind == "interactive"
                and principal.scopes >= INSTALL_SCOPES
            ):
                for item in reversed(await uow.invocations.list_for_run(run_id, principal)):
                    plan = ready_proposal(item, context.session_id)
                    if plan is None:
                        continue
                    if len(preparations) == 3:
                        more_preparations = True
                        break
                    preparations.append(
                        {
                            "preparation_run_id": str(run_id),
                            "preparation_id": str(item.id),
                            "widget": plan.slug,
                            "collector": plan.job.slug if plan.job else None,
                            **plan.access_receipt(),
                        }
                    )
        failure: dict[str, Any] | None = None
        untrusted = False
        if run.failure is not None:
            failure = {
                "reason": run.failure.reason.value,
                "error_class": run.failure.error_class,
                "message": run.failure.message[:_LOG_CHARACTERS],
                "hint": _hint(run),
            }
            untrusted = (
                _code(run) is None and run.failure.error_class not in _PLATFORM_ERROR_CLASSES
            )
        header: dict[str, Any] = {
            "status": run.status.value,
            "seconds": _seconds(run),
            "steps": run.step_count,
            "failure": failure,
        }
        if preparations:
            header["widget_preparations"] = preparations
            header["more_widget_preparations"] = more_preparations
        # Reserve the full cursor and the serialized text envelope before
        # adding timeline lines. Keep at least the newest complete receipt.
        header["next_after_sequence"] = (1 << 63) - 1

        def fits(lines: list[str]) -> bool:
            return (
                len(content_bytes([TextPart(text=_page_text(header, lines))])) <= self._page_bytes
            )

        while len(preparations) > 1 and not fits(["…"]):
            preparations.pop()
            header["more_widget_preparations"] = True
        if failure and not fits(["…"]):
            failure["message"] = "…"
            if not fits(["…"]):
                failure["hint"] = None
            if not fits(["…"]):
                failure["error_class"] = "…"

        lines: list[str] = []
        for event in events[:_PAGE_EVENTS]:
            line, wrote = _timeline_line(event, run)
            if not fits([*lines, line]):
                if lines:
                    break
                # Advance even when one event alone would fill the page.
                while line and not fits([line + "…"]):
                    line = line[: len(line) // 2]
                line += "…"
            lines.append(line)
            untrusted = untrusted or wrote
        header["next_after_sequence"] = (
            events[len(lines) - 1].sequence if len(lines) < len(events) else None
        )
        return ToolResult(
            ok=True,
            content=[TextPart(text=_page_text(header, lines))],
            structured=header,
            output_trust=TrustLevel.EXTERNAL_UNTRUSTED if untrusted else TrustLevel.INTERNAL_TOOL,
        )
