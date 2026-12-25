"""Selective source-content erasure; immutable audit identity is retained."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Set
from copy import deepcopy
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_core.adapters.persistence import call_erasure
from agent_core.adapters.persistence.sqlalchemy_models import (
    ApprovalRow,
    ArtifactRow,
    CheckpointRow,
    EventRow,
    IntegratedEpisodeRow,
    KnowledgeDocumentRow,
    MemoryRevisionRow,
    MemoryRow,
    RecallTraceRow,
    RunRow,
    SessionHistoryItemRow,
    SessionRow,
    ToolInvocationRow,
)
from agent_core.domain.agents import Principal
from agent_core.domain.artifacts import EMAIL_SOURCE_METADATA_KEY, outlives_source_erasure
from agent_core.domain.errors import ConflictError
from agent_core.domain.events import EventEnvelope
from agent_core.domain.memory import TRACE_BELIEF_ID_FIELDS
from agent_core.domain.runs import TERMINAL_RUN_STATUSES, Run
from agent_core.domain.sessions import SESSION_EMAIL_ACCOUNT_SERVERS_METADATA_KEY
from agent_core.mcp.configuration import is_email_attachment_tool

_ERASED = "[email source erased]"
_WORKING_STATE_TOOL = "context.update_working_state"
_IDENTITY_FIELDS = frozenset({"id", "message_id", "thread_id", "history_id", "internal_date"})
# What makes a value a copy of a message; a saved file's receipt names it (ADR-0296).
_SOURCE_CONTENT_KEYS = ("body", "from", "snippet", "filename")
_UNFINISHED_INVOCATIONS = ("PROPOSED", "AUTHORIZED", "WAITING_FOR_APPROVAL", "RUNNING")


def email_read_capability(scopes: Any, server: str | None) -> bool:
    """Fail closed while an existing run can still produce a first email result."""
    return server is not None or any(
        scope == "email.read"
        or (
            isinstance(scope, str)
            and re.fullmatch(r"mcp\.gmail(?:_[a-z][a-z0-9_]*)?_read\..+", scope)
        )
        for scope in scopes
    )


def _is_thread_preview(
    value: dict[str, Any], source_thread: object, message_id: object, thread_id: str
) -> bool:
    # Keep finding dependent copies on retries after the source event was redacted.
    return (
        source_thread == thread_id
        and message_id is None
        and ("snippet" in value or value.get("source_erased") is True)
    )


def erase_result(
    value: Any,
    thread_id: str,
    message_ids: frozenset[str],
    inherited_thread: str | None = None,
    *,
    account_id: str | None = None,
) -> Any:
    """Remove only a selected normalized message, including JSON-wrapped tool content."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return value
        if not isinstance(decoded, (dict, list)):
            return value
        erased = erase_result(
            decoded, thread_id, message_ids, inherited_thread, account_id=account_id
        )
        return json.dumps(erased, ensure_ascii=False) if erased != decoded else value
    if isinstance(value, list):
        return [
            erase_result(item, thread_id, message_ids, inherited_thread, account_id=account_id)
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    binding = value.get("source")
    if isinstance(binding, dict) and "account_id" in binding:
        if (
            binding.get("account_id") != account_id
            or binding.get("provider_thread_id") != thread_id
        ):
            return value
        inherited_thread = thread_id
        if set(binding.get("message_ids", [])).intersection(message_ids):
            value = {
                key: item
                for key, item in value.items()
                if key not in {"summary", "reason", "subject"}
            }
            thread = value.get("thread")
            if isinstance(thread, dict):
                value["thread"] = {
                    key: item
                    for key, item in thread.items()
                    if key not in {"summary", "reason", "subject"}
                }
    source_thread = value.get("thread_id", inherited_thread)
    message_id = value.get("id", value.get("message_id"))
    target = (
        (source_thread == thread_id or (source_thread is None and "message_id" in value))
        and isinstance(message_id, str)
        and message_id in message_ids
        and any(key in value for key in _SOURCE_CONTENT_KEYS)
    )
    if target or _is_thread_preview(value, source_thread, message_id, thread_id):
        return {
            **{key: item for key, item in value.items() if key in _IDENTITY_FIELDS},
            "source_erased": True,
            "body_complete": False,
            "headers_complete": False,
        }
    if isinstance(message_id, str) and any(key in value for key in _SOURCE_CONTENT_KEYS):
        return value
    return {
        key: erase_result(item, thread_id, message_ids, source_thread, account_id=account_id)
        for key, item in value.items()
    }


def source_present(
    value: Any,
    thread_id: str,
    message_ids: frozenset[str],
    inherited: str | None = None,
    *,
    account_id: str | None = None,
) -> bool:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return False
    if isinstance(value, list):
        return any(
            source_present(item, thread_id, message_ids, inherited, account_id=account_id)
            for item in value
        )
    if not isinstance(value, dict):
        return False
    binding = value.get("source")
    if isinstance(binding, dict) and "account_id" in binding:
        return (
            binding.get("account_id") == account_id
            and binding.get("provider_thread_id") == thread_id
            and bool(set(binding.get("message_ids", [])).intersection(message_ids))
        )
    current = value.get("thread_id", inherited)
    message_id = value.get("id", value.get("message_id"))
    if _is_thread_preview(value, current, message_id, thread_id):
        return True
    if (
        (current == thread_id or (current is None and "message_id" in value))
        and isinstance(message_id, str)
        and message_id in message_ids
    ):
        return True
    if isinstance(message_id, str) and any(key in value for key in _SOURCE_CONTENT_KEYS):
        return False
    return any(
        source_present(item, thread_id, message_ids, current, account_id=account_id)
        for item in value.values()
    )


def erase_belief(payload: dict[str, Any], session_id: UUID, sequences: set[int]) -> dict[str, Any]:
    belief = payload.get("belief")
    if (
        isinstance(belief, dict)
        and belief.get("authority") == "inferred"
        and belief.get("source_session_id") == str(session_id)
        and set(belief.get("source_event_ids", [])).intersection(sequences)
    ):
        return {**payload, "belief": {**belief, "statement": _ERASED}, "source_erased": True}
    return payload


def source_belief_ids(
    events: list[Any], sequences: dict[UUID, set[int]], protected: set[str]
) -> set[str]:
    identifiers = set()
    for event in events:
        belief = event.payload.get("belief")
        if (
            isinstance(belief, dict)
            and belief.get("authority") == "inferred"
            and belief.get("source_session_id") == str(event.session_id)
            and set(belief.get("source_event_ids", [])).intersection(
                sequences.get(event.session_id, set())
            )
            and isinstance(belief.get("id"), str)
            and belief["id"] not in protected
        ):
            identifiers.add(belief["id"])
    return identifiers


# Identifier lists whose members were scored or cut and never rendered: erasing
# one of them removes the identifier and leaves what was rendered standing.
_NEVER_RENDERED = ("ranked_candidates", "dropped_for_budget")


def _doomed_beliefs(value: dict[str, Any], belief_ids: set[str]) -> tuple[set[str], bool]:
    """The trace's beliefs that go with these, and whether it rendered any of them."""
    beliefs = value.get("beliefs", [])
    doomed = belief_ids | {
        str(item.get("belief_id"))
        for item in beliefs
        if isinstance(item, dict)
        and item.get("record_kind") in {"summary", "hypothesis"}
        and belief_ids.intersection(item.get("support_ids", []))
    }
    rendered = any(
        str(item.get("belief_id")) in doomed for item in beliefs if isinstance(item, dict)
    ) or any(
        str(item) in doomed
        for field in TRACE_BELIEF_ID_FIELDS
        if field not in _NEVER_RENDERED
        for item in value.get(field, [])
    )
    return doomed, rendered


def trace_rendered(value: dict[str, Any], belief_ids: set[str]) -> bool:
    """Whether the model read one of these beliefs, not merely that recall ranked it."""
    return _doomed_beliefs(value, belief_ids)[1]


def erase_trace(value: dict[str, Any], belief_ids: set[str]) -> dict[str, Any] | None:
    beliefs = value.get("beliefs", [])
    doomed, rendered = _doomed_beliefs(value, belief_ids)
    listed = any(str(item) in doomed for field in _NEVER_RENDERED for item in value.get(field, []))
    if not rendered and not listed:
        return None
    result = dict(value)
    if rendered:
        result["beliefs"] = [item for item in beliefs if str(item.get("belief_id")) not in doomed]
        result["rendered"] = ""
        result["rendered_sha256"] = hashlib.sha256(b"").hexdigest()
    for field in TRACE_BELIEF_ID_FIELDS:
        result[field] = [item for item in result.get(field, []) if str(item) not in doomed]
    return result


def contains_belief(value: Any, belief_ids: set[str]) -> bool:
    if isinstance(value, str):
        return any(identifier in value for identifier in belief_ids)
    if isinstance(value, list):
        return any(contains_belief(item, belief_ids) for item in value)
    if isinstance(value, dict):
        return any(contains_belief(item, belief_ids) for item in value.values())
    return False


def read_server(metadata: dict[str, Any], account_id: str) -> str | None:
    bindings = metadata.get(SESSION_EMAIL_ACCOUNT_SERVERS_METADATA_KEY)
    binding = bindings.get(account_id) if isinstance(bindings, dict) else None
    return binding.get("read") if isinstance(binding, dict) else None


def _saves_attachment(name: object) -> bool:
    """A saved file's receipt carries its source's ids, in any session (ADR-0296).

    A chat with no Gmail metadata can save too, so this cannot wait for the
    session's account binding. Gmail ids do not repeat across a principal's
    mailboxes, and a collision would erase more, never less.
    """

    if not isinstance(name, str):
        return False
    prefix, _, remote = name.rpartition(".")
    return prefix.startswith("mcp.") and is_email_attachment_tool(prefix[4:], remote)


def erase_attachment_names(value: Any, message_ids: frozenset[str]) -> Any:
    """Remove a sender's file name wherever a call recorded it, keeping the call."""

    if isinstance(value, str):
        if "filename" not in value:
            return value
        try:
            decoded = json.loads(value)
        except ValueError:
            return value
        if not isinstance(decoded, (dict, list)):
            return value
        erased = erase_attachment_names(decoded, message_ids)
        return json.dumps(erased, ensure_ascii=False) if erased != decoded else value
    if isinstance(value, list):
        return [erase_attachment_names(item, message_ids) for item in value]
    if not isinstance(value, dict):
        return value
    source = value.get("message_id")
    named = "filename" in value and isinstance(source, str) and source in message_ids
    return {
        key: _ERASED if named and key == "filename" else erase_attachment_names(item, message_ids)
        for key, item in value.items()
    }


def source_tool(name: object, server: str | None) -> bool:
    if name == "email.context" or _saves_attachment(name):
        return True
    return (
        server is not None
        and isinstance(name, str)
        and name
        in {
            f"mcp.{server}.{operation}"
            for operation in (
                "get_thread",
                "get_thread_page",
                "get_message_body",
                "search_threads",
                "get_unsubscribe",
            )
        }
    )


def _erased_reply(content: Any, marker: str, kept_files: frozenset[str]) -> list[dict[str, Any]]:
    """The reply's text goes; a file that outlives this erasure keeps its link (ADR-0296)."""

    parts = content if isinstance(content, list) else []
    return [
        {"kind": "text", "text": marker},
        *(
            part
            for part in parts
            if isinstance(part, dict) and str(part.get("artifact_id")) in kept_files
        ),
    ]


def _redact_control_result(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    return {
        **result,
        "content": _erased_reply(None, _ERASED, frozenset()),
        "context_content": None,
    }


def _redact_conversation_item(item: dict[str, Any], kept_files: frozenset[str]) -> dict[str, Any]:
    if item.get("kind") == "assistant":
        return {**item, "content": _erased_reply(item.get("content"), _ERASED, kept_files)}
    if item.get("kind") == "tool_call" and item.get("name") == _WORKING_STATE_TOOL:
        return {**item, "arguments": {}, "raw_arguments": "{}", "parse_error": None}
    return item


def _control_invocation_content(
    result: Any, outcome: Any, *, normalized_field: str
) -> dict[str, Any]:
    return {
        "raw_arguments": "{}",
        normalized_field: None,
        "structured_result": None,
        "result_item": _redact_control_result(result),
        "outcome": {**outcome, "message": _ERASED} if isinstance(outcome, dict) else outcome,
    }


def _erased_arguments(value: str | dict[str, Any] | None) -> str | dict[str, Any] | None:
    """An affected call's arguments may repeat what its run read; their hash stays."""
    if value is None:
        return None
    return "{}" if isinstance(value, str) else {}


def _inherited_runs(
    events: Iterable[EventRow | EventEnvelope],
    runs: Iterable[RunRow | Run],
    starts: set[int],
    recalled_runs: set[UUID],
) -> set[UUID]:
    # A seed reads the session prefix. There is no per-turn record of which
    # parts of that prefix were used to write a paraphrase or uncited state.
    first_exposure: dict[UUID, int] = {}
    for event in events:
        if event.id in starts or event.run_id in recalled_runs:
            first_exposure[event.session_id] = min(
                event.sequence, first_exposure.get(event.session_id, event.sequence)
            )
    return {
        run.id
        for run in runs
        if run.session_id in first_exposure
        and run.seed_event_sequence >= first_exposure[run.session_id]
    }


def _working_state_sources(
    events: Iterable[EventRow | EventEnvelope],
    affected_runs: set[UUID],
    sources: dict[UUID, set[int]],
    starts: set[int],
) -> dict[UUID, set[int]]:
    erased = defaultdict(set, {sid: set(ids) for sid, ids in sources.items()})
    for event in events:
        if event.actor_type == "principal":
            continue
        if (
            event.id in starts
            or event.payload.get("source_erased") is True
            or (
                event.run_id in affected_runs
                and (
                    event.event_type
                    in {
                        "assistant.message.completed",
                        "model.response.completed",
                        "run.completed",
                        "context.working_state.updated",
                    }
                    or event.payload.get("name") == _WORKING_STATE_TOOL
                )
            )
        ):
            erased[event.session_id].add(event.sequence)
    return erased


def _redact_working_state(state: dict[str, Any], erased_sequences: Set[int]) -> dict[str, Any]:
    # A snapshot can contain entries carried from before this run. Keep entries
    # with independent citations; uncited generated text has no such evidence.
    return {
        field: [
            entry
            for entry in state.get(field, [])
            if entry.get("source_event_ids")
            and erased_sequences.isdisjoint(entry["source_event_ids"])
        ]
        for field in ("established_facts", "tasks")
    }


def _erase_model_item(item: Any, marker: str, kept_files: frozenset[str]) -> Any:
    if not isinstance(item, dict):
        return item
    if item.get("kind") == "assistant":
        return {**item, "content": _erased_reply(item.get("content"), marker, kept_files)}
    if item.get("kind") == "tool_call":
        # Arbitrary model arguments may repeat or paraphrase the source. Keep
        # the call addressable so its recorded result still has a matching call.
        erased = {**item, "arguments": {}, "raw_arguments": "{}"}
        if item.get("parse_error") is not None:
            erased["parse_error"] = marker
        return erased
    return item


def derived_payload(
    payload: dict[str, Any],
    event_type: str,
    marker: str = _ERASED,
    kept_files: frozenset[str] = frozenset(),
    erased_sequences: Set[int] = frozenset(),
) -> dict[str, Any]:
    if marker == call_erasure.MARKER:
        return cast(dict[str, Any], call_erasure.erase_derived(payload))
    copied = deepcopy(payload)
    if event_type == "assistant.message.completed":
        message = copied.get("message")
        if isinstance(message, dict):
            message["content"] = _erased_reply(message.get("content"), marker, kept_files)
        if "content" in copied:
            copied["content"] = marker
    elif event_type == "model.response.completed":
        items = copied.get("conversation_items")
        if isinstance(items, list):
            copied["conversation_items"] = [
                _erase_model_item(item, marker, kept_files) for item in items
            ]
    elif event_type == "run.completed" and "final_message" in copied:
        copied["final_message"] = marker
    elif event_type == "context.working_state.updated" and isinstance(
        copied.get("working_state"), dict
    ):
        copied["working_state"] = _redact_working_state(copied["working_state"], erased_sequences)
    elif copied.get("name") == _WORKING_STATE_TOOL and "result_item" in copied:
        copied["result_item"] = _redact_control_result(copied["result_item"])
    if copied != payload:
        copied["source_erased"] = True
    return copied


def _erasure_operations(calling: bool) -> tuple[Any, Any, Any, Any]:
    if calling:
        return (
            call_erasure.read_server,
            call_erasure.source_tool,
            call_erasure.erase_result,
            call_erasure.source_present,
        )
    return read_server, source_tool, erase_result, source_present


async def erase_postgres_source(
    session: AsyncSession,
    principal: Principal,
    account_id: str,
    thread_id: str,
    message_ids: frozenset[str],
    erased_at: datetime,
) -> dict[str, int]:
    # The application appends the separate immutable erasure audit event.
    owned = list(
        (
            await session.scalars(
                select(SessionRow)
                .where(
                    SessionRow.tenant_id == principal.tenant_id,
                    SessionRow.principal_id == principal.principal_id,
                )
                .with_for_update()
            )
        ).all()
    )
    servers = {row.id: read_server(row.metadata_json, account_id) for row in owned}
    event_rows = list(
        (
            await session.scalars(
                select(EventRow)
                .where(
                    EventRow.session_id.in_(servers),
                )
                .order_by(EventRow.id)
            )
        ).all()
    )
    changes: dict[int, dict[str, Any]] = {}
    starts: set[int] = set()
    recalled_runs: set[UUID] = set()
    affected_sessions: set[UUID] = set()
    affected_runs: set[UUID] = set()
    for row in event_rows:
        # A denied save leaves no receipt, only the calls that named the file.
        if row.actor_type != "principal" and (
            erase_attachment_names(row.payload, message_ids) != row.payload
        ):
            starts.add(row.id)
            affected_sessions.add(row.session_id)
            if row.run_id is not None:
                affected_runs.add(row.run_id)
        if row.actor_type != "runtime" or not source_tool(
            row.payload.get("name"), servers[row.session_id]
        ):
            continue
        erased = erase_result(row.payload, thread_id, message_ids, account_id=account_id)
        present = source_present(row.payload, thread_id, message_ids, account_id=account_id)
        if erased != row.payload or (present and row.payload.get("source_erased") is not True):
            changes[row.id] = {**erased, "source_erased": True}
            starts.add(row.id)
        if present or row.id in changes:
            affected_sessions.add(row.session_id)
            if row.run_id is not None:
                affected_runs.add(row.run_id)
    source_sequences = {
        sid: {
            row.sequence
            for row in event_rows
            if row.session_id == sid
            and (
                row.id in changes
                or (
                    source_tool(row.payload.get("name"), servers.get(sid))
                    and source_present(row.payload, thread_id, message_ids, account_id=account_id)
                )
            )
        }
        for sid in affected_sessions
    }
    protected = {
        str(identifier)
        for identifier in (
            await session.scalars(
                select(MemoryRow.id).where(
                    MemoryRow.tenant_id == principal.tenant_id,
                    MemoryRow.principal_id == principal.principal_id,
                    MemoryRow.authority != "inferred",
                )
            )
        ).all()
    }
    belief_ids = source_belief_ids(event_rows, source_sequences, protected)
    owned_runs = list(
        (await session.scalars(select(RunRow).where(RunRow.session_id.in_(servers)))).all()
    )
    trace_changes: list[tuple[RecallTraceRow, dict[str, Any]]] = []
    if belief_ids:
        for trace_row in (
            await session.scalars(
                select(RecallTraceRow).where(
                    RecallTraceRow.tenant_id == principal.tenant_id,
                    RecallTraceRow.principal_id == principal.principal_id,
                )
            )
        ).all():
            erased_trace = erase_trace(trace_row.trace, belief_ids)
            if erased_trace is not None:
                trace_changes.append((trace_row, erased_trace))
                if not trace_rendered(trace_row.trace, belief_ids):
                    continue
                affected_sessions.add(trace_row.session_id)
                if trace_row.trace.get("run_id"):
                    recalled_runs.add(UUID(trace_row.trace["run_id"]))
        run_sessions = {run.id: run.session_id for run in owned_runs}
        for snapshot in (
            await session.scalars(
                select(CheckpointRow).where(
                    CheckpointRow.run_id.in_(run_sessions),
                )
            )
        ).all():
            if contains_belief(snapshot.state, belief_ids):
                recalled_runs.add(snapshot.run_id)
                affected_sessions.add(run_sessions[snapshot.run_id])
    affected_runs.update(recalled_runs)
    affected_runs.update(_inherited_runs(event_rows, owned_runs, starts, recalled_runs))
    erased_sequences = _working_state_sources(event_rows, affected_runs, source_sequences, starts)
    pending_context = set(
        (
            await session.scalars(
                select(ToolInvocationRow.run_id).where(
                    ToolInvocationRow.session_id.in_(servers),
                    ToolInvocationRow.tool_name == "email.context",
                    ToolInvocationRow.status.in_(_UNFINISHED_INVOCATIONS),
                )
            )
        ).all()
    )
    current_runs = (
        await session.scalars(
            select(RunRow)
            .where(
                RunRow.session_id.in_(servers),
                RunRow.status.not_in([item.value for item in TERMINAL_RUN_STATUSES]),
            )
            .order_by(RunRow.id)
        )
    ).all()
    active = next(
        (
            run.id
            for run in current_runs
            if (
                run.session_id in affected_sessions
                or run.id in pending_context
                or email_read_capability(run.principal_scopes, servers.get(run.session_id))
            )
        ),
        None,
    )
    if active is not None:
        raise ConflictError(
            "associated runs must settle before correspondence source erasure",
            reason="active_run_exists",
            details={"run_id": str(active)},
        )
    counts = {
        "events": len(changes),
        "invocations": 0,
        "checkpoints": 0,
        "episodes": 0,
        "pending_artifacts": 0,
    }
    revision_sources = [
        and_(
            MemoryRevisionRow.payload["source_session_id"].astext == str(source_session),
            MemoryRevisionRow.payload["source_event_ids"].contains([source_sequence]),
        )
        for source_session, source_ids in source_sequences.items()
        for source_sequence in source_ids
    ]
    # Bound SQL parameters for large histories while deleting many source matches
    # per round trip. Keep each session paired with its own event sequence.
    for offset in range(0, len(revision_sources), 500):
        await session.execute(
            delete(MemoryRevisionRow).where(
                MemoryRevisionRow.tenant_id == principal.tenant_id,
                MemoryRevisionRow.principal_id == principal.principal_id,
                or_(*revision_sources[offset : offset + 500]),
            )
        )
    for trace_row, erased_trace in trace_changes:
        trace_row.trace = erased_trace
    kept_files = frozenset(
        str(artifact.id)
        for artifact in (
            await session.scalars(
                select(ArtifactRow).where(
                    ArtifactRow.run_id.in_(affected_runs),
                    ArtifactRow.origin != "upload",
                )
            )
        ).all()
        if outlives_source_erasure(artifact.metadata_json, message_ids)
    )
    for row in event_rows:
        payload = changes.get(row.id)
        if payload is None and row.actor_type != "principal":
            payload = erase_belief(
                row.payload, row.session_id, source_sequences.get(row.session_id, set())
            )
        if (
            (payload is None or payload == row.payload)
            and row.run_id in affected_runs
            and row.actor_type != "principal"
        ):
            payload = derived_payload(
                row.payload,
                row.event_type,
                _ERASED,
                kept_files,
                erased_sequences.get(row.session_id, set()),
            )
        if row.actor_type != "principal":
            current = row.payload if payload is None else payload
            payload = erase_attachment_names(current, message_ids)
            if payload != current:
                payload["source_erased"] = True
        if payload is not None and payload != row.payload:
            row.payload = payload
    invocations = list(
        (
            await session.scalars(
                select(ToolInvocationRow).where(
                    ToolInvocationRow.session_id.in_(affected_sessions),
                )
            )
        ).all()
    )
    for invocation in invocations:
        if invocation.run_id in affected_runs and invocation.tool_name == _WORKING_STATE_TOOL:
            fields = _control_invocation_content(
                invocation.result_item, invocation.outcome, normalized_field="arguments"
            )
            if any(getattr(invocation, field) != value for field, value in fields.items()):
                for field, value in fields.items():
                    setattr(invocation, field, value)
                counts["invocations"] += 1
            continue
        changed = False
        reads_source = source_tool(invocation.tool_name, servers.get(invocation.session_id))
        for field in ("raw_arguments", "arguments"):
            value = getattr(invocation, field)
            erased = (
                _erased_arguments(value)
                if invocation.run_id in affected_runs and not reads_source
                else erase_attachment_names(value, message_ids)
            )
            if value != erased:
                setattr(invocation, field, erased)
                changed = True
        if reads_source:
            for field in ("result_item", "structured_result", "outcome"):
                value = getattr(invocation, field)
                erased = erase_result(value, thread_id, message_ids, account_id=account_id)
                if value != erased:
                    setattr(invocation, field, erased)
                    changed = True
        counts["invocations"] += int(changed)
    # The owner's decision stands; only the name its card showed is source content.
    for approval in (
        await session.scalars(
            select(ApprovalRow).where(ApprovalRow.session_id.in_(affected_sessions))
        )
    ).all():
        approval.request = erase_attachment_names(approval.request, message_ids)
    checkpoint_ids = list(
        (
            await session.scalars(
                select(CheckpointRow.id).where(CheckpointRow.run_id.in_(affected_runs))
            )
        ).all()
    )
    counts["checkpoints"] = len(checkpoint_ids)
    await session.execute(delete(CheckpointRow).where(CheckpointRow.id.in_(checkpoint_ids)))
    await session.execute(
        update(RunRow).where(RunRow.id.in_(affected_runs)).values(final_message=None)
    )
    # Rewrite existing projections in the same transaction as their source events.
    for sid in affected_sessions:
        sequences = source_sequences.get(sid, set()) | {
            row.sequence for row in event_rows if row.session_id == sid and row.id in changes
        }
        history_rows = list(
            (
                await session.scalars(
                    select(SessionHistoryItemRow).where(
                        SessionHistoryItemRow.session_id == sid,
                    )
                )
            ).all()
        )
        by_sequence = {event.sequence: event for event in event_rows if event.session_id == sid}
        for history in history_rows:
            source_event = by_sequence.get(history.sequence)
            if source_event is None or source_event.actor_type == "principal":
                continue
            if history.sequence in source_sequences.get(sid, set()):
                history.item = erase_result(
                    history.item, thread_id, message_ids, account_id=account_id
                )
            if source_event.run_id in affected_runs:
                item = _redact_conversation_item(history.item, kept_files)
                if source_event.event_type == "model.response.completed":
                    item = _erase_model_item(item, _ERASED, kept_files)
                if source_event.payload.get("name") == _WORKING_STATE_TOOL:
                    item = _redact_control_result(item)
                history.item = item
                history.item = erase_attachment_names(history.item, message_ids)
        episodes = list(
            (
                await session.scalars(
                    select(IntegratedEpisodeRow).where(
                        IntegratedEpisodeRow.session_id == sid,
                    )
                )
            ).all()
        )
        for episode in episodes:
            if set(episode.source_event_ids).intersection(sequences):
                await session.delete(episode)
                counts["episodes"] += 1
    artifacts = [
        artifact
        for artifact in (
            await session.scalars(
                select(ArtifactRow).where(
                    or_(
                        and_(
                            ArtifactRow.run_id.in_(affected_runs),
                            ArtifactRow.origin != "upload",
                        ),
                        # A crash can lose a save's receipt, but not the file's own record.
                        and_(
                            ArtifactRow.tenant_id == principal.tenant_id,
                            ArtifactRow.principal_id == principal.principal_id,
                            ArtifactRow.metadata_json[EMAIL_SOURCE_METADATA_KEY][
                                "message_id"
                            ].astext.in_(sorted(message_ids)),
                        ),
                    )
                )
            )
        ).all()
        if str(artifact.id) not in kept_files
    ]
    for artifact in artifacts:
        artifact.expires_at = erased_at
    if artifacts:
        await session.execute(
            delete(KnowledgeDocumentRow).where(
                KnowledgeDocumentRow.source_artifact_id.in_([artifact.id for artifact in artifacts])
            )
        )
    counts["pending_artifacts"] = len(artifacts)
    return counts


def erase_memory_source_locked(
    repository: Any,
    principal: Principal,
    account_id: str,
    thread_id: str,
    message_ids: frozenset[str],
    erased_at: datetime,
    *,
    calling: bool = False,
) -> dict[str, int]:
    read_server, source_tool, erase_result, source_present = _erasure_operations(calling)
    servers = {
        sid: read_server(row.metadata, account_id)
        for sid, row in repository._sessions._sessions.items()
        if row.tenant_id == principal.tenant_id and row.principal_id == principal.principal_id
    }
    changes = {}
    starts: set[int] = set()
    recalled_runs: set[UUID] = set()
    affected_sessions: set[UUID] = set()
    affected_runs: set[UUID] = set()
    for sid, server in servers.items():
        for event in repository._events._events.get(sid, []):
            # A denied save leaves no receipt, only the calls that named the file.
            if event.actor_type != "principal" and (
                erase_attachment_names(event.payload, message_ids) != event.payload
            ):
                starts.add(event.id)
                affected_sessions.add(sid)
                if event.run_id is not None:
                    affected_runs.add(event.run_id)
            if event.actor_type != "runtime" or not source_tool(event.payload.get("name"), server):
                continue
            erased = erase_result(event.payload, thread_id, message_ids, account_id=account_id)
            present = source_present(event.payload, thread_id, message_ids, account_id=account_id)
            if calling:
                if erased != event.payload:
                    changes[event.id] = erased
            elif erased != event.payload or (
                present and event.payload.get("source_erased") is not True
            ):
                changes[event.id] = {**erased, "source_erased": True}
                starts.add(event.id)
            if present or (not calling and event.id in changes):
                affected_sessions.add(sid)
                if event.run_id is not None:
                    affected_runs.add(event.run_id)
    sequences = {
        sid: {
            event.sequence
            for event in repository._events._events[sid]
            if (not calling and event.id in changes)
            or (
                source_tool(event.payload.get("name"), servers.get(sid))
                and source_present(event.payload, thread_id, message_ids, account_id=account_id)
            )
        }
        for sid in affected_sessions
    }
    if calling:
        for sid in affected_sessions:
            for event in repository._events._events.get(sid, []):
                if event.sequence >= min(sequences[sid]) and event.actor_type != "principal":
                    sequences[sid].add(event.sequence)
                    if event.run_id is not None:
                        affected_runs.add(event.run_id)
    protected = {
        str(memory.id)
        for memory in repository._memories._records.values()
        if memory.tenant_id == principal.tenant_id
        and memory.principal_id == principal.principal_id
        and memory.authority.value != "inferred"
    }
    source_events = [
        event for sid in affected_sessions for event in repository._events._events.get(sid, [])
    ]
    belief_ids = source_belief_ids(source_events, sequences, protected)
    trace_changes = {}
    for key, trace in repository._traces._traces.items():
        if trace.tenant_id != principal.tenant_id or trace.principal_id != principal.principal_id:
            continue
        dumped_trace = trace.model_dump(mode="json")
        erased_trace = erase_trace(dumped_trace, belief_ids)
        if erased_trace is not None:
            trace_changes[key] = type(trace).model_validate(erased_trace)
            if not calling and not trace_rendered(dumped_trace, belief_ids):
                continue
            affected_sessions.add(trace.session_id)
            if trace.run_id is not None:
                recalled_runs.add(trace.run_id)
    for run_id, snapshots in repository._checkpoints._checkpoints.items():
        run = repository._runs._runs.get(run_id)
        if run is None or run.session_id not in servers:
            continue
        if any(
            contains_belief(snapshot.model_dump(mode="json"), belief_ids)
            for snapshot, _full in snapshots
        ):
            recalled_runs.add(run_id)
            affected_sessions.add(run.session_id)
    affected_runs.update(recalled_runs)
    erased_sequences: dict[UUID, set[int]] = {}
    if not calling:
        events = [
            event for sid in affected_sessions for event in repository._events._events.get(sid, [])
        ]
        affected_runs.update(
            _inherited_runs(events, repository._runs._runs.values(), starts, recalled_runs)
        )
        erased_sequences = _working_state_sources(events, affected_runs, sequences, starts)
    pending_context = {
        invocation.run_id
        for invocation in repository._invocations._invocations.values()
        if invocation.session_id in servers
        and invocation.tool_name == "email.context"
        and invocation.status.value in _UNFINISHED_INVOCATIONS
    }
    active = [
        run
        for run in repository._runs._runs.values()
        if run.session_id in servers
        and run.status not in TERMINAL_RUN_STATUSES
        and (
            run.session_id in affected_sessions
            or run.id in pending_context
            or email_read_capability(run.principal_scopes, servers.get(run.session_id))
        )
    ]
    if active:
        raise ConflictError(
            "associated runs must settle before correspondence source erasure",
            reason="active_run_exists",
            details={"run_id": str(active[0].id)},
        )
    counts = {
        "events": len(changes),
        "invocations": 0,
        "checkpoints": 0,
        "episodes": 0,
        "pending_artifacts": 0,
    }
    for belief_id, revisions in list(repository._memories._history.items()):
        retained = [
            (at, record, version)
            for at, record, version in revisions
            if not (
                record.tenant_id == principal.tenant_id
                and record.principal_id == principal.principal_id
                and set(record.source_event_ids) & sequences.get(record.source_session_id, set())
            )
        ]
        # Do not journal an unchanged history belonging to another owner:
        # their later committed revision must survive this owner's rollback.
        if retained != revisions:
            repository._memories._history[belief_id] = retained
    repository._traces._traces.update(trace_changes)
    # Call erasure removes every file of the run, as it always has.
    kept_files = (
        frozenset()
        if calling
        else frozenset(
            str(artifact.id)
            for artifact in repository._artifacts._rows.values()
            if artifact.run_id in affected_runs
            and artifact.origin != "upload"
            and outlives_source_erasure(artifact.metadata, message_ids)
        )
    )
    erased_model_sequences: dict[UUID, set[int]] = {}
    for sid in affected_sessions:
        updated = []
        for event in repository._events._events.get(sid, []):
            payload = changes.get(event.id)
            if event.id in changes:
                sequences.setdefault(sid, set()).add(event.sequence)
            if payload is None and event.actor_type != "principal":
                payload = erase_belief(event.payload, sid, sequences.get(sid, set()))
            if (
                (payload is None or payload == event.payload)
                and event.run_id in affected_runs
                and event.actor_type != "principal"
            ):
                if not calling and event.event_type == "model.response.completed":
                    erased_model_sequences.setdefault(sid, set()).add(event.sequence)
                payload = derived_payload(
                    event.payload,
                    event.event_type,
                    "[call source erased]" if calling else _ERASED,
                    kept_files,
                    erased_sequences.get(sid, set()),
                )
            if event.actor_type != "principal":
                current = event.payload if payload is None else payload
                payload = erase_attachment_names(current, message_ids)
                if not calling and payload != current:
                    payload["source_erased"] = True
            replacement = (
                event.model_copy(update={"payload": payload}, deep=True)
                if payload is not None
                else event
            )
            updated.append(replacement)
            if event.derivation_key:
                repository._events._derived[event.derivation_key] = replacement
        repository._events._events[sid] = updated
    for key, invocation in list(repository._invocations._invocations.items()):
        if calling and invocation.run_id in affected_runs:
            value = invocation.model_dump(mode="json")
            for field in (
                "raw_arguments",
                "normalized_arguments",
                "result_item",
                "structured_result",
                "outcome",
            ):
                value[field] = call_erasure.erase_derived({field: value[field]})[field]
            repository._invocations._invocations[key] = type(invocation).model_validate(value)
            counts["invocations"] += 1
            continue
        if invocation.session_id not in servers:
            continue
        value = invocation.model_dump(mode="json")
        if (
            not calling
            and invocation.run_id in affected_runs
            and invocation.tool_name == _WORKING_STATE_TOOL
        ):
            erased = {
                **value,
                **_control_invocation_content(
                    value.get("result_item"),
                    value.get("outcome"),
                    normalized_field="normalized_arguments",
                ),
            }
            if erased != value:
                repository._invocations._invocations[key] = type(invocation).model_validate(erased)
                counts["invocations"] += 1
            continue
        erased = dict(value)
        reads_source = source_tool(invocation.tool_name, servers.get(invocation.session_id))
        for field in ("raw_arguments", "normalized_arguments"):
            erased[field] = (
                _erased_arguments(value.get(field))
                if not calling and invocation.run_id in affected_runs and not reads_source
                else erase_attachment_names(value.get(field), message_ids)
            )
        if reads_source:
            for field in ("result_item", "structured_result", "outcome"):
                erased[field] = erase_result(
                    value.get(field), thread_id, message_ids, account_id=account_id
                )
        if erased != value:
            repository._invocations._invocations[key] = type(invocation).model_validate(erased)
            counts["invocations"] += 1
    # The owner's decision stands; only the name its card showed is source content.
    # A call has no saved files, and the call worker's role may not read approvals.
    for key, approval in list(repository._approvals._approvals.items()):
        if not calling and approval.session_id in affected_sessions:
            repository._approvals._approvals[key] = type(approval).model_validate(
                erase_attachment_names(approval.model_dump(mode="json"), message_ids)
            )
    for rid in affected_runs:
        checkpoints = repository._checkpoints._checkpoints.pop(rid, [])
        counts["checkpoints"] += len(checkpoints)
        if rid in repository._runs._runs:
            repository._runs._runs[rid] = repository._runs._runs[rid].model_copy(
                update={"final_message": None}
            )
    # Unlike PostgreSQL's history references, memory snapshots hold copies of
    # the conversation. Invalidate later snapshots that copied an erased turn.
    if erased_model_sequences:
        for rid, snapshots in list(repository._checkpoints._checkpoints.items()):
            run = repository._runs._runs.get(rid)
            source_sequences = erased_model_sequences.get(run.session_id) if run else None
            if source_sequences and any(
                item.source_event_sequence in source_sequences
                and (value := item.model_dump(mode="json"))
                != _erase_model_item(value, _ERASED, kept_files)
                for snapshot, _full in snapshots
                for item in snapshot.conversation
            ):
                counts["checkpoints"] += len(repository._checkpoints._checkpoints.pop(rid))
    for key, episode in list(repository._episodes._records.items()):
        if set(episode.source_event_ids).intersection(sequences.get(episode.session_id, set())):
            del repository._episodes._records[key]
            repository._episodes._by_derivation = {
                k: v for k, v in repository._episodes._by_derivation.items() if v != key
            }
            counts["episodes"] += 1
    expired_artifacts = set()
    for key, artifact in list(repository._artifacts._rows.items()):
        in_affected_run = artifact.run_id in affected_runs and artifact.origin != "upload"
        # A crash can lose a save's receipt, but not the file's own record.
        source = artifact.metadata.get(EMAIL_SOURCE_METADATA_KEY)
        names_source = (
            artifact.tenant_id == principal.tenant_id
            and artifact.principal_id == principal.principal_id
            and isinstance(source, dict)
            and source.get("message_id") in message_ids
        )
        if (in_affected_run or names_source) and str(artifact.id) not in kept_files:
            repository._artifacts._rows[key] = artifact.model_copy(update={"expires_at": erased_at})
            expired_artifacts.add(artifact.id)
    for key, export in list(repository._trajectory_exports._rows.items()):
        if export.run_id in affected_runs:
            repository._trajectory_exports._rows[key] = export.model_copy(
                update={"artifact": export.artifact.model_copy(update={"expires_at": erased_at})}
            )
            expired_artifacts.add(export.artifact.id)
    documents = {
        key
        for key, document in repository._knowledge._documents.items()
        if document.source_ref.id in expired_artifacts
    }
    repository._knowledge._documents = {
        key: value
        for key, value in repository._knowledge._documents.items()
        if key not in documents
    }
    repository._knowledge._chunks = {
        key: value
        for key, value in repository._knowledge._chunks.items()
        if value.document_row_id not in documents
    }
    counts["pending_artifacts"] = len(expired_artifacts)
    return counts
