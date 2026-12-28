"""Durable owner-scoped incident claims and atomic repair-review handoff."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_core.application.code_drafts import complete_draft_diff
from agent_core.domain.agents import Principal
from agent_core.domain.code import (
    REPAIR_BRANCH,
    CodeDraft,
    CodeDraftState,
    CodeProposal,
    draft_digest,
    repair_object_upload_key,
    repair_publication_result_key,
)
from agent_core.domain.errors import ConflictError, NotFoundError
from agent_core.domain.events import ProcessEvent
from agent_core.domain.notifications import (
    NOTIFICATION_TITLES,
    NewNotification,
    NotificationKind,
    NotificationPayload,
    NotificationSeverity,
)
from agent_core.observability.incident_repair import (
    RepairInputs,
    RepairResult,
    inspect_repair_inputs,
)
from agent_core.observability.journal import JournalIncident
from agent_core.ports.code import CodeDraftRepository, SourceTree
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.events import ProcessEventRepository
from agent_core.ports.notifications import NotificationOutbox

# Claims commit before model or sandbox I/O. A timed-out/crashed worker cannot
# overwrite a newer claim. Even repeatedly crashing attempts count toward the cap.
_PENDING = text("""
    SELECT d.id, d.payload->'incident' AS incident, tries.n AS attempts
    FROM process_events d
    LEFT JOIN LATERAL (
        SELECT count(*) AS n, max(a.created_at) AS latest FROM process_events a
        WHERE a.event_type='ops.repair.claimed' AND a.payload->>'case_id'=d.id::text
    ) tries ON true
    WHERE d.event_type='ops.repair.detected'
      AND d.payload->>'tenant_id'=:tenant AND d.payload->>'principal_id'=:owner
      AND NOT EXISTS (SELECT 1 FROM process_events r
                      WHERE r.derivation_key='ops.repair.result:' || d.id::text)
      AND (tries.latest IS NULL OR tries.latest < :expired)
    ORDER BY d.created_at, d.id LIMIT 1
""")
_DAILY = text("""
    SELECT count(*) FROM process_events WHERE event_type='ops.repair.claimed'
    AND payload->>'tenant_id'=:tenant AND payload->>'principal_id'=:owner AND created_at>=:since
""")


async def run_repair_tick(
    sessions: async_sessionmaker[AsyncSession],
    *,
    principal: Principal,
    release: str,
    tree: SourceTree,
    prepare: Callable[[ProcessEvent, JournalIncident, RepairInputs], Awaitable[RepairResult]],
    events_factory: Callable[[AsyncSession], ProcessEventRepository],
    drafts_factory: Callable[[AsyncSession], CodeDraftRepository],
    outbox_factory: Callable[[AsyncSession], NotificationOutbox],
    clock: Clock,
    ids: IdFactory,
) -> str:
    tenant, owner = principal.tenant_id, principal.principal_id
    scope = {"tenant_id": tenant, "principal_id": owner}
    now = clock.now()
    lock = {"key": f"incident-repair/{tenant}/{owner}"}
    async with sessions.begin() as session:
        if not await session.scalar(
            text("select pg_try_advisory_xact_lock(hashtextextended(:key,0))"), lock
        ):
            return "busy"
        case = (
            await session.execute(
                _PENDING,
                {
                    "tenant": tenant,
                    "owner": owner,
                    "expired": now - timedelta(minutes=25),
                },
            )
        ).one_or_none()
        if case is None:
            return "idle"
        incident = JournalIncident.model_validate(case.incident)
        attempt = int(case.attempts) + 1
        if incident.release_id != release:
            inspected: RepairInputs | RepairResult = RepairResult("release_changed")
        elif attempt > 3:
            inspected = RepairResult("unavailable")
        else:
            inspected = await inspect_repair_inputs(incident, tree)
        if isinstance(inspected, RepairInputs):
            if (
                await session.scalar(
                    _DAILY, {"tenant": tenant, "owner": owner, "since": now - timedelta(days=1)}
                )
            ) >= 12:
                return "daily_limit"
            claim = ProcessEvent(
                id=ids.new_id(),
                created_at=now,
                actor_type="operator",
                actor_id=owner,
                event_type="ops.repair.claimed",
                derivation_key=f"ops.repair.claim:{case.id}:{attempt}",
                payload={**scope, "case_id": str(case.id), "attempt": attempt},
            )
            await events_factory(session).append(claim)
    if isinstance(inspected, RepairResult):
        result = inspected
    else:
        try:
            result = await prepare(claim, incident, inspected)
        except Exception:
            if attempt < 3:
                raise
            result = RepairResult("unavailable")
    async with sessions.begin() as session:
        await session.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"), lock)
        await session.execute(
            text("select set_config('agent_core.tenant_id', :tenant, true)"), {"tenant": tenant}
        )
        events = events_factory(session)
        final_key = f"ops.repair.result:{case.id}"
        if (
            await events.get_by_derivation(final_key) is not None
            or await events.get_by_derivation(f"ops.repair.claim:{case.id}:{attempt + 1}")
            is not None
        ):
            return "superseded"
        now = clock.now()
        receipt = {
            **scope,
            "case_id": str(case.id),
            "fingerprint": incident.fingerprint,
            "release_id": incident.release_id,
            "error_class": incident.error_class,
            "location": incident.deepest_location or incident.location,
            "controls_passed": result.controls_passed,
            "status": result.status,
            "diagnosis": result.diagnosis or incident.finding,
            "test_sha256": result.test_sha256,
            "controls": result.controls,
        }
        if result.files is not None:
            if isinstance(inspected, RepairInputs) and (inspected.replay or inspected.boundary):
                receipt["repair_path"] = inspected.path
            draft = CodeDraft(
                id=ids.new_id(),
                tenant_id=tenant,
                principal_id=owner,
                slug=f"repair-{case.id.hex}",
                base_release=release,
                base_revision=release.rsplit("-", 1)[-1],
                files=result.files,
                state=CodeDraftState.PROPOSING
                if result.status == "ready_for_review"
                else CodeDraftState.OPEN,
                proposal=CodeProposal(
                    title="Verified incident repair",
                    body="",
                    branch=REPAIR_BRANCH,
                    next_attempt_at=now,
                )
                if result.status == "ready_for_review"
                else None,
                created_at=now,
                updated_at=now,
            )
            try:
                await drafts_factory(session).put(draft, expected_version=None)
            except ConflictError:
                receipt["status"] = "draft_conflict"
            else:
                receipt.update(slug=draft.slug, digest=draft_digest(draft))
        await events.append(
            ProcessEvent(
                id=ids.new_id(),
                created_at=now,
                actor_type="operator",
                actor_id=owner,
                event_type="ops.repair.finished",
                derivation_key=final_key,
                payload=receipt,
            )
        )
        if receipt["status"] == "ready_for_review":
            # Maintenance notifies once the branch actually points at the tested commit.
            return str(receipt["status"])
        notification_id = case.id
        kind = NotificationKind.OPS_ALERT
        await outbox_factory(session).enqueue(
            NewNotification(
                id=notification_id,
                tenant_id=tenant,
                principal_id=owner,
                kind=kind,
                dedupe_key=final_key,
                priority=10,
                payload=NotificationPayload(
                    kind=kind,
                    title=NOTIFICATION_TITLES[kind],
                    signal="incident_repair",
                    severity=NotificationSeverity.WARN,
                    reason_code=f"ops.repair.{receipt['status']}",
                    release_id=incident.release_id,
                    notification_id=notification_id,
                ),
                expires_at=now + timedelta(hours=24),
                next_attempt_at=now,
                created_at=now,
            )
        )
    return str(receipt["status"])


async def review_repair_case(
    sessions: async_sessionmaker[AsyncSession],
    *,
    principal: Principal,
    tree: SourceTree,
    case_id: UUID | None,
    close_at: datetime | None = None,
    withdraw: bool = False,
    events_factory: Callable[[AsyncSession], ProcessEventRepository],
    drafts_factory: Callable[[AsyncSession], CodeDraftRepository],
) -> str:
    """Inspect an owner-scoped case or explicitly close its unconfirmed publication."""
    async with sessions.begin() as session:
        await session.execute(
            text("select set_config('agent_core.tenant_id', :tenant, true)"),
            {"tenant": principal.tenant_id},
        )
        if case_id is None:
            if close_at is not None:
                raise ConflictError("Changing a publication requires its case ID.")
            cases = await events_factory(session).list_filtered(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                session_id=None,
                event_types=frozenset({"ops.repair.finished"}),
                limit=8,
            )
            return (
                "\n".join(
                    f"{event.payload['case_id']}  {event.payload['status']}  "
                    f"{event.payload.get('location') or event.payload['fingerprint']}"
                    for event in reversed(cases)
                )
                or "No completed repair checks."
            )
        event = await events_factory(session).get_by_derivation(f"ops.repair.result:{case_id}")
        if (
            event is None
            or event.event_type != "ops.repair.finished"
            or event.payload.get("tenant_id") != principal.tenant_id
            or event.payload.get("principal_id") != principal.principal_id
        ):
            if close_at is not None:
                raise NotFoundError("Repair case not found.")
            return "Repair case not found."
        receipt = event.payload
        location = receipt.get("location") or "unknown location"
        report = [
            f"{case_id}  {receipt['status']}  {receipt['release_id']}",
            f"{receipt.get('error_class', 'Error')} at {location}",
        ]
        if receipt.get("diagnosis"):
            report.append(receipt["diagnosis"])
        if close_at is not None and "slug" not in receipt:
            raise ConflictError("This case has no pending publication.")
        if "slug" in receipt:
            try:
                draft = await drafts_factory(session).get(principal, receipt["slug"])
            except NotFoundError:
                draft = None
            report.append(f"Draft {receipt['slug']} ({receipt['digest']})")
            result_key = repair_publication_result_key(receipt["slug"], receipt["digest"])
            events = events_factory(session)
            settled = await events.get_by_derivation(result_key)
            if close_at is not None and settled is None:
                if (
                    draft is None
                    or draft.state != CodeDraftState.PROPOSING
                    or draft_digest(draft) != receipt["digest"]
                    or draft.proposal is None
                    or draft.proposal.branch != REPAIR_BRANCH
                ):
                    raise ConflictError("This case has no pending publication.")
                reserved = draft.proposal.reserved_ref
                if withdraw:
                    if (
                        reserved
                        and await events.get_by_derivation(
                            f"ops.repair.ref_rejected:{draft.id}:{reserved[0]}"
                        )
                        is None
                    ):
                        raise ConflictError(
                            "A ref request has already been reserved. Review its outcome."
                        )
                elif reserved is None or not (draft.proposal.last_error or "").startswith(
                    "ref_waiting:"
                ):
                    raise ConflictError("Only a repair waiting for confirmation can be closed.")
                # The version check orders closure against an active publisher.
                # Closing local work cannot cancel a ref request already authorized.
                await drafts_factory(session).put(
                    draft.model_copy(
                        update={
                            "state": CodeDraftState.DISCARDED,
                            "version": draft.version + 1,
                            "updated_at": close_at,
                        }
                    ),
                    expected_version=draft.version,
                )
                uploaded = await events.get_by_derivation(repair_object_upload_key(draft))
                settled = ProcessEvent(
                    id=uuid5(draft.id, result_key),
                    event_type="ops.repair.publication.settled",
                    created_at=close_at,
                    derivation_key=result_key,
                    actor_type="operator",
                    actor_id=principal.principal_id,
                    payload={
                        **{
                            k: receipt[k]
                            for k in ("tenant_id", "principal_id", "release_id", "slug", "digest")
                        },
                        "reason": "owner_withdrew" if withdraw else "owner_closed_unconfirmed",
                        "prepared_sha": reserved[1] if reserved else None,
                        "object_upload_authorized": uploaded is not None,
                        "commit_sha": None,
                    },
                )
                await events.append(settled)
            if (
                settled
                and settled.event_type == "ops.repair.publication.settled"
                and all(
                    settled.payload.get(k) == receipt[k]
                    for k in ("tenant_id", "principal_id", "release_id", "slug", "digest")
                )
            ):
                if settled.payload["reason"] == "owner_withdrew":
                    report.append("Withdrawn by owner. There is no outstanding GitHub ref request.")
                    report.append(
                        "No repair object upload was authorized."
                        if settled.payload.get("object_upload_authorized") is False
                        else "GitHub may hold screened repair objects."
                    )
                    return "\n".join(report)
                if settled.payload["reason"] == "owner_closed_unconfirmed":
                    report.extend(
                        (
                            "Closed by owner. An earlier GitHub request could still land.",
                            f"Prepared GitHub commit {settled.payload['prepared_sha']}",
                        )
                    )
                    return "\n".join(report)
                if close_at is not None:
                    raise ConflictError("This repair already has a publication outcome.")
                if sha := settled.payload.get("commit_sha"):
                    report.append(f"GitHub {REPAIR_BRANCH} commit {sha}")
                if settled.payload["reason"] == "already_present":
                    report.append("Source and regression already matched. No new commit was made.")
                elif settled.payload["reason"] == "branch_changed":
                    report.append("The tested files changed after publication.")
                elif not sha:
                    report.append(f"GitHub publication: {settled.payload['reason']}")
            elif (
                draft
                and draft_digest(draft) == receipt["digest"]
                and draft.proposal
                and draft.proposal.branch == REPAIR_BRANCH
            ):
                if draft.proposal.commit_sha:
                    report.append(f"GitHub {REPAIR_BRANCH} commit {draft.proposal.commit_sha}")
                    if draft.proposal.last_error == "branch_changed":
                        report.append("The tested files changed after publication.")
                elif reserved := draft.proposal.reserved_ref:
                    report.append("GitHub publication is unconfirmed.")
                    report.append(f"Prepared GitHub commit {reserved[1]}")
                elif draft.proposal.last_error:
                    report.append(f"GitHub publication: {draft.proposal.last_error}")
                else:
                    report.append(f"Queued for GitHub branch {REPAIR_BRANCH}")
            report.append(f"Regression SHA-256 {receipt['test_sha256']}")
            if receipt["status"] == "ready_for_review":
                report.append("Regression failed on the base and passed with the fix.")
                report.append(
                    f"Controls passed: {receipt['controls_passed']} ({receipt['controls']})"
                )
            else:
                report.append("The regression reproduced the error. The fix could not be verified.")
            if (
                draft
                and draft_digest(draft) == receipt["digest"]
                and tree.release_id == draft.base_release
            ):
                report.extend(await complete_draft_diff(tree, draft))
            else:
                report.append("The draft or installed release has changed since verification.")
        return "\n".join(report)
