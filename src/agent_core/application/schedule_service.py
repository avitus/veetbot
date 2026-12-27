"""Principal-explicit lifecycle service for scheduled tasks."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime, timedelta
from uuid import UUID

from agent_core.application.authorization import require_scope
from agent_core.application.cockpit_installation import (
    WidgetScheduleCreation,
    require_active_widget,
)
from agent_core.application.job_grants import grant_covers_revision
from agent_core.domain.agents import Principal
from agent_core.domain.browser import BrowserProfileStatus
from agent_core.domain.errors import ConflictError, NotFoundError, ScheduleValidationError
from agent_core.domain.events import ProcessEvent
from agent_core.domain.execution import SANDBOX_EXECUTE_SCOPE, SANDBOX_RUN_CODE_TOOL_NAME
from agent_core.domain.mcp import schedule_may_name
from agent_core.domain.recurrence import RecurrenceCalculator
from agent_core.domain.schedules import (
    JobTask,
    OccurrenceCursor,
    Schedule,
    ScheduleCursor,
    ScheduleDefinition,
    ScheduleDefinitionLimits,
    ScheduleDefinitionPatch,
    ScheduleIdempotencyRecord,
    ScheduleNotify,
    ScheduleOccurrence,
    SchedulePauseReason,
    ScheduleRecord,
    ScheduleRevision,
    ScheduleState,
    check_call_plan,
    check_interval_cadence,
)
from agent_core.domain.security import contains_credential
from agent_core.domain.views import Page
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory

type WakeScheduleWorker = Callable[[], Awaitable[None]]
logger = logging.getLogger(__name__)


class ScheduleService:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        ids: IdFactory,
        limits: ScheduleDefinitionLimits,
        wake_worker: WakeScheduleWorker | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        self._limits = limits
        self._wake_worker = wake_worker

    async def create(
        self,
        principal: Principal,
        definition: ScheduleDefinition,
        idempotency_key: str,
        *,
        installation: WidgetScheduleCreation | None = None,
    ) -> ScheduleRecord:
        require_scope(principal, "schedule.write")
        key = _idempotency_key(idempotency_key)
        request_hash = _definition_hash(definition)
        try:
            return await self._create_once(principal, definition, key, request_hash, installation)
        except ConflictError:
            if installation is not None:
                # Only the placement owner can roll back its shared transaction.
                raise
            async with self._uow_factory() as uow:
                existing = await uow.schedule_idempotency.get(
                    principal.tenant_id, principal.principal_id, key
                )
                if existing is None or existing.request_hash != request_hash:
                    raise
                return await self._record(uow, principal, existing.schedule_id, replayed=True)

    async def _create_once(
        self,
        principal: Principal,
        definition: ScheduleDefinition,
        key: str,
        request_hash: str,
        installation: WidgetScheduleCreation | None,
    ) -> ScheduleRecord:
        transaction = self._uow_factory() if installation is None else nullcontext(installation.uow)
        async with transaction as uow:
            existing = await uow.schedule_idempotency.get(
                principal.tenant_id, principal.principal_id, key
            )
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise ConflictError(
                        "schedule idempotency key was reused with different content",
                        reason="schedule.idempotency_mismatch",
                    )
                return await self._record(uow, principal, existing.schedule_id, replayed=True)
            # Replays above and ordinary pinned schedules do not follow the live head.
            if installation is not None:
                await require_active_widget(
                    uow, principal, installation.slug, installation.revision_id
                )
            await _validate_definition(
                uow,
                principal,
                definition,
                self._limits,
                require_live_job=installation is not None,
            )
            now = self._clock.now()
            next_fire_at = RecurrenceCalculator.next_after(
                definition.cadence, now - timedelta(microseconds=1)
            )
            if next_fire_at is None:
                raise ScheduleValidationError(
                    "schedule.no_future_occurrence",
                    "schedule cadence has no occurrence at or after creation",
                )
            schedule_id = self._ids.new_id()
            schedule = Schedule(
                id=schedule_id,
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                state=ScheduleState.ACTIVE,
                current_revision=1,
                next_fire_at=next_fire_at,
                created_at=now,
                updated_at=now,
            )
            revision = _revision(schedule, definition, principal, now)
            await uow.schedules.create(schedule, revision)
            await uow.schedule_idempotency.create(
                ScheduleIdempotencyRecord(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    key=key,
                    request_hash=request_hash,
                    schedule_id=schedule.id,
                    created_at=now,
                )
            )
            await self._event(uow, "schedule.created", principal, schedule, None)
        if installation is None:
            await self._wake()
        else:
            installation.wake = self._wake
        return ScheduleRecord(schedule=schedule, revision=revision)

    async def get(self, principal: Principal, schedule_id: UUID) -> ScheduleRecord:
        require_scope(principal, "schedule.read")
        async with self._uow_factory() as uow:
            return await self._record(uow, principal, schedule_id)

    async def list(
        self,
        principal: Principal,
        limit: int,
        cursor: str | None,
        *,
        states: frozenset[ScheduleState] | None = None,
    ) -> Page[ScheduleRecord]:
        require_scope(principal, "schedule.read")
        if limit <= 0:
            raise ValueError("schedule list limit must be positive")
        parsed = _decode_schedule_cursor(cursor)
        async with self._uow_factory() as uow:
            schedules = await uow.schedules.list(
                principal,
                limit=limit + 1,
                cursor=parsed,
                states=states,
            )
            visible = schedules[:limit]
            revisions = await uow.schedules.get_revisions(
                tuple((schedule.id, schedule.current_revision) for schedule in visible),
                principal,
            )
            records = [
                ScheduleRecord(
                    schedule=schedule,
                    revision=revisions[(schedule.id, schedule.current_revision)],
                )
                for schedule in visible
            ]
        next_cursor = None
        if len(schedules) > limit and records:
            tail = records[-1].schedule
            next_cursor = _encode_cursor(
                {"updated_at": tail.updated_at.isoformat(), "id": str(tail.id)}
            )
        return Page(items=records, next_cursor=next_cursor)

    async def update(
        self,
        principal: Principal,
        schedule_id: UUID,
        expected_revision: int,
        definition: ScheduleDefinition,
    ) -> ScheduleRecord:
        """Replace future schedule settings while preserving only unchanged legacy job pins."""
        require_scope(principal, "schedule.write")
        async with self._uow_factory() as uow:
            current = await uow.schedules.get(schedule_id, principal)
            _expected(current, expected_revision)
            if current.state in {ScheduleState.COMPLETED, ScheduleState.CANCELLED}:
                raise ConflictError(
                    "terminal schedule cannot be updated", reason="schedule.terminal"
                )
            prior_revision = await uow.schedules.get_revision(
                schedule_id, current.current_revision, principal
            )
            await _reject_started_call_plan(uow, prior_revision)
            await _validate_definition(
                uow,
                principal,
                definition,
                self._limits,
                existing_task=prior_revision.task
                if isinstance(prior_revision.task, JobTask)
                else None,
            )
            now = self._clock.now()
            next_fire_at = (
                RecurrenceCalculator.next_after(definition.cadence, now)
                if current.state is ScheduleState.ACTIVE
                else None
            )
            if current.state is ScheduleState.ACTIVE and next_fire_at is None:
                raise ScheduleValidationError(
                    "schedule.no_future_occurrence",
                    "schedule cadence has no occurrence at or after update",
                )
            updated = current.model_copy(
                update={
                    "current_revision": current.current_revision + 1,
                    "next_fire_at": next_fire_at,
                    "updated_at": now,
                }
            )
            revision = _revision(updated, definition, principal, now)
            updated = await uow.schedules.replace(current, updated, revision)
            await self._event(uow, "schedule.updated", principal, updated, current)
        await self._wake()
        return ScheduleRecord(schedule=updated, revision=revision)

    async def patch(
        self,
        principal: Principal,
        schedule_id: UUID,
        expected_revision: int,
        patch: ScheduleDefinitionPatch,
        idempotency_key: str,
    ) -> ScheduleRecord:
        """Apply one model-visible patch without exposing hidden definition fields."""

        require_scope(principal, "schedule.write")
        key = _idempotency_key(idempotency_key)
        request_hash = _patch_hash(schedule_id, expected_revision, patch)
        try:
            record, changed = await self._patch_once(
                principal,
                schedule_id,
                expected_revision,
                patch,
                key,
                request_hash,
            )
        except ConflictError as exc:
            async with self._uow_factory() as uow:
                existing = await uow.schedule_idempotency.get(
                    principal.tenant_id, principal.principal_id, key
                )
                if existing is None:
                    raise
                if existing.request_hash != request_hash or existing.schedule_id != schedule_id:
                    raise _idempotency_mismatch() from exc
                return await self._record(uow, principal, schedule_id, replayed=True)
        if changed:
            await self._wake()
        return record

    async def _patch_once(
        self,
        principal: Principal,
        schedule_id: UUID,
        expected_revision: int,
        patch: ScheduleDefinitionPatch,
        key: str,
        request_hash: str,
    ) -> tuple[ScheduleRecord, bool]:
        """Store the patched revision in one transaction, or replay this key's earlier one."""
        async with self._uow_factory() as uow:
            existing = await uow.schedule_idempotency.get(
                principal.tenant_id, principal.principal_id, key
            )
            if existing is not None:
                if existing.request_hash != request_hash or existing.schedule_id != schedule_id:
                    raise _idempotency_mismatch()
                return (
                    await self._record(uow, principal, schedule_id, replayed=True),
                    False,
                )

            current = await uow.schedules.get(schedule_id, principal)
            _expected(current, expected_revision)
            if current.state in {ScheduleState.COMPLETED, ScheduleState.CANCELLED}:
                raise ConflictError(
                    "terminal schedule cannot be updated", reason="schedule.terminal"
                )
            current_revision = await uow.schedules.get_revision(
                schedule_id, current.current_revision, principal
            )
            await _reject_started_call_plan(uow, current_revision)
            current_definition = _definition_from_revision(current_revision)
            definition = current_definition.model_copy(
                update={
                    **({"title": patch.title} if patch.title is not None else {}),
                    **({"instruction": patch.instruction} if patch.instruction is not None else {}),
                    **({"cadence": patch.cadence} if patch.cadence is not None else {}),
                    **(
                        await _server_updates(uow, principal, current_definition, patch.mcp_servers)
                        if patch.mcp_servers is not None
                        else {}
                    ),
                }
            )
            await _validate_definition(
                uow,
                principal,
                definition,
                self._limits,
                existing_task=current_revision.task
                if isinstance(current_revision.task, JobTask)
                else None,
            )
            now = self._clock.now()
            if definition == current_definition:
                await uow.schedule_idempotency.create(
                    ScheduleIdempotencyRecord(
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        key=key,
                        request_hash=request_hash,
                        schedule_id=schedule_id,
                        created_at=now,
                    )
                )
                return ScheduleRecord(schedule=current, revision=current_revision), False

            next_fire_at = (
                RecurrenceCalculator.next_after(definition.cadence, now)
                if current.state is ScheduleState.ACTIVE
                else None
            )
            if current.state is ScheduleState.ACTIVE and next_fire_at is None:
                raise ScheduleValidationError(
                    "schedule.no_future_occurrence",
                    "schedule cadence has no occurrence after update",
                )
            updated = current.model_copy(
                update={
                    "current_revision": current.current_revision + 1,
                    "next_fire_at": next_fire_at,
                    "updated_at": now,
                }
            )
            revision = _revision(updated, definition, principal, now)
            updated = await uow.schedules.replace(current, updated, revision)
            await uow.schedule_idempotency.create(
                ScheduleIdempotencyRecord(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    key=key,
                    request_hash=request_hash,
                    schedule_id=schedule_id,
                    created_at=now,
                )
            )
            await self._event(uow, "schedule.updated", principal, updated, current)
        return ScheduleRecord(schedule=updated, revision=revision), True

    async def pause(
        self, principal: Principal, schedule_id: UUID, expected_revision: int
    ) -> ScheduleRecord:
        require_scope(principal, "schedule.write")
        async with self._uow_factory() as uow:
            current = await uow.schedules.get(schedule_id, principal)
            _expected(current, expected_revision)
            if current.state is ScheduleState.PAUSED:
                return await self._record(uow, principal, schedule_id)
            if current.state is not ScheduleState.ACTIVE:
                raise ConflictError("schedule cannot be paused", reason="schedule.terminal")
            updated = current.model_copy(
                update={
                    "state": ScheduleState.PAUSED,
                    "pause_reason": SchedulePauseReason.USER,
                    "next_fire_at": None,
                    "updated_at": self._clock.now(),
                }
            )
            updated = await uow.schedules.replace(current, updated)
            revision = await uow.schedules.get_revision(
                schedule_id, updated.current_revision, principal
            )
            await self._event(uow, "schedule.paused", principal, updated, current)
        return ScheduleRecord(schedule=updated, revision=revision)

    async def resume(
        self, principal: Principal, schedule_id: UUID, expected_revision: int
    ) -> ScheduleRecord:
        require_scope(principal, "schedule.write")
        async with self._uow_factory() as uow:
            current = await uow.schedules.get(schedule_id, principal)
            _expected(current, expected_revision)
            if current.state is ScheduleState.ACTIVE:
                return await self._record(uow, principal, schedule_id)
            if current.state is not ScheduleState.PAUSED:
                raise ConflictError("schedule cannot be resumed", reason="schedule.terminal")
            revision = await uow.schedules.get_revision(
                schedule_id, current.current_revision, principal
            )
            now = self._clock.now()
            next_fire_at = RecurrenceCalculator.next_after(revision.cadence, now)
            if next_fire_at is None:
                raise ScheduleValidationError(
                    "schedule.no_future_occurrence",
                    "schedule has no future occurrence",
                )
            updated = current.model_copy(
                update={
                    "state": ScheduleState.ACTIVE,
                    "pause_reason": None,
                    "next_fire_at": next_fire_at,
                    "updated_at": now,
                }
            )
            updated = await uow.schedules.replace(current, updated)
            await self._event(uow, "schedule.resumed", principal, updated, current)
        await self._wake()
        return ScheduleRecord(schedule=updated, revision=revision)

    async def cancel(
        self, principal: Principal, schedule_id: UUID, expected_revision: int
    ) -> ScheduleRecord:
        require_scope(principal, "schedule.cancel")
        async with self._uow_factory() as uow:
            current = await uow.schedules.get(schedule_id, principal)
            _expected(current, expected_revision)
            if current.state is ScheduleState.CANCELLED:
                return await self._record(uow, principal, schedule_id)
            if current.state is ScheduleState.COMPLETED:
                raise ConflictError(
                    "completed schedule cannot be cancelled", reason="schedule.terminal"
                )
            updated = current.model_copy(
                update={
                    "state": ScheduleState.CANCELLED,
                    "pause_reason": None,
                    "next_fire_at": None,
                    "updated_at": self._clock.now(),
                }
            )
            updated = await uow.schedules.replace(current, updated)
            revision = await uow.schedules.get_revision(
                schedule_id, updated.current_revision, principal
            )
            await self._event(uow, "schedule.cancelled", principal, updated, current)
        return ScheduleRecord(schedule=updated, revision=revision)

    async def list_occurrences(
        self,
        principal: Principal,
        schedule_id: UUID,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[ScheduleOccurrence]:
        require_scope(principal, "schedule.read")
        if limit <= 0:
            raise ValueError("schedule occurrence limit must be positive")
        parsed = _decode_occurrence_cursor(cursor)
        async with self._uow_factory() as uow:
            values = await uow.schedule_occurrences.list(
                schedule_id, principal, limit=limit + 1, cursor=parsed
            )
        page = values[:limit]
        next_cursor = None
        if len(values) > limit and page:
            tail = page[-1]
            next_cursor = _encode_cursor(
                {"nominal_fire_at": tail.nominal_fire_at.isoformat(), "id": str(tail.id)}
            )
        return Page(items=page, next_cursor=next_cursor)

    async def _record(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        schedule_id: UUID,
        *,
        replayed: bool = False,
    ) -> ScheduleRecord:
        schedule = await uow.schedules.get(schedule_id, principal)
        revision = await uow.schedules.get_revision(
            schedule.id, schedule.current_revision, principal
        )
        return ScheduleRecord(schedule=schedule, revision=revision, replayed=replayed)

    async def _event(
        self,
        uow: RepositoryUnitOfWork,
        event_type: str,
        principal: Principal,
        schedule: Schedule,
        previous: Schedule | None,
    ) -> None:
        event_id = self._ids.new_id()
        await uow.process_events.append(
            ProcessEvent(
                id=event_id,
                event_type=event_type,
                actor_type="principal",
                actor_id=principal.principal_id,
                payload={
                    "schedule_id": str(schedule.id),
                    "revision": schedule.current_revision,
                    "tenant_id": schedule.tenant_id,
                    "principal_id": schedule.principal_id,
                    "previous_state": None if previous is None else previous.state.value,
                    "next_state": schedule.state.value,
                    "previous_next_fire_at": (
                        None
                        if previous is None or previous.next_fire_at is None
                        else previous.next_fire_at.isoformat()
                    ),
                    "next_fire_at": (
                        None if schedule.next_fire_at is None else schedule.next_fire_at.isoformat()
                    ),
                },
                derivation_key=f"{event_type}:{schedule.id}:{event_id}",
                created_at=self._clock.now(),
            )
        )

    async def _wake(self) -> None:
        if self._wake_worker is None:
            return
        try:
            await self._wake_worker()
        except Exception:
            logger.warning("schedule_worker_wakeup_failed", exc_info=True)


def _revision(
    schedule: Schedule,
    definition: ScheduleDefinition,
    principal: Principal,
    now: datetime,
) -> ScheduleRevision:
    return ScheduleRevision(
        schedule_id=schedule.id,
        revision=schedule.current_revision,
        title=definition.title,
        instruction=definition.instruction,
        task=definition.task,
        agent_id=definition.agent_id,
        agent_version=definition.agent_version,
        policy_profile=definition.policy_profile,
        requested_scopes=definition.requested_scopes,
        browser_profile_id=definition.browser_profile_id,
        limits=definition.limits,
        run_timeout_seconds=definition.run_timeout_seconds,
        cadence=definition.cadence,
        timezone=definition.timezone,
        misfire_grace_seconds=definition.misfire_grace_seconds,
        max_consecutive_failures=definition.max_consecutive_failures,
        notify=definition.notify,
        created_by_principal_id=principal.principal_id,
        created_at=now,
        call_plan=definition.call_plan,
        mcp_servers=definition.mcp_servers,
        scripts_approved=definition.scripts_approved,
    )


async def _reject_started_call_plan(uow: RepositoryUnitOfWork, revision: ScheduleRevision) -> None:
    """ADR-0221: the owner approved a whole plan, so it cannot change once it starts."""

    if (
        revision.call_plan is not None
        and await uow.schedule_occurrences.latest_materialized(revision.schedule_id) is not None
    ):
        raise ConflictError(
            "a call plan cannot change after its first call",
            reason="schedule.call_plan_started",
        )


async def mcp_server_scopes(
    uow: RepositoryUnitOfWork, tenant_id: str, servers: frozenset[str]
) -> frozenset[str]:
    """ADR-0291: what these servers require, refusing one a schedule or job cannot name.

    Calling keeps its own flag (ADR-0213), and the schedule role can vouch only for
    Gmail, Calendar and Scale VP. An owner-added server requires no scope.
    """
    scopes: set[str] = set()
    for server_id in sorted(servers):
        row = await uow.mcp_servers.get(tenant_id, server_id)
        if row is None or not row.enabled or not schedule_may_name(row):
            raise ScheduleValidationError(
                "schedule.mcp_server_unavailable",
                f"MCP server {server_id!r} cannot be used by a schedule",
            )
        scopes.update(row.required_scopes)
    return frozenset(scopes)


async def _server_updates(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    definition: ScheduleDefinition,
    servers: frozenset[str],
) -> dict[str, frozenset[str]]:
    """Replace a schedule's servers, dropping the scopes only the old ones needed."""
    dropped = {f"mcp.{server_id}.use" for server_id in definition.mcp_servers}
    return {
        "mcp_servers": servers,
        "requested_scopes": (definition.requested_scopes - dropped)
        | await mcp_server_scopes(uow, principal.tenant_id, servers),
    }


def _definition_from_revision(revision: ScheduleRevision) -> ScheduleDefinition:
    return ScheduleDefinition(
        title=revision.title,
        instruction=revision.instruction,
        task=revision.task,
        agent_id=revision.agent_id,
        agent_version=revision.agent_version,
        policy_profile=revision.policy_profile,
        requested_scopes=revision.requested_scopes,
        browser_profile_id=revision.browser_profile_id,
        limits=revision.limits,
        run_timeout_seconds=revision.run_timeout_seconds,
        cadence=revision.cadence,
        misfire_grace_seconds=revision.misfire_grace_seconds,
        max_consecutive_failures=revision.max_consecutive_failures,
        call_plan=revision.call_plan,
        notify=revision.notify,
        mcp_servers=revision.mcp_servers,
        scripts_approved=revision.scripts_approved,
    )


async def _validate_definition(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    definition: ScheduleDefinition,
    limits: ScheduleDefinitionLimits,
    *,
    existing_task: JobTask | None = None,
    require_live_job: bool = False,
) -> None:
    """Validate schedule authority, pinned resources, cadence, and deployment limits."""
    if isinstance(definition.task, JobTask):
        require_scope(principal, "jobs.run")
        task = definition.task
        job = await uow.jobs.get(principal, task.slug, lock=require_live_job)
        revision = job.revisions.get(str(task.revision_id))
        grant = job.grants.get(str(task.grant_id))
        if job.archived or revision is None or revision.commit_sha is None or grant is None:
            raise ScheduleValidationError(
                "schedule.job_unavailable",
                "Select a published job revision and its approved grant.",
            )
        if require_live_job and (
            job.live_revision_id != task.revision_id or revision.state != "live"
        ):
            raise ScheduleValidationError(
                "schedule.job_unavailable", "The approved collector is no longer current."
            )
        expected_scopes = (
            {"jobs.run"}
            | ({"cockpit.read", "cockpit.write"} if grant.access.feeds else set())
            | await mcp_server_scopes(uow, principal.tenant_id, grant.access.mcp_servers)
        )
        if definition.requested_scopes != expected_scopes:
            raise ScheduleValidationError(
                "schedule.job_scopes", "Job schedule scopes must match its grant."
            )
        if not grant.access.feeds <= revision.manifest.feeds:
            raise ScheduleValidationError(
                "schedule.job_feeds", "The job revision must declare the grant's feeds."
            )
        if task != existing_task and not grant_covers_revision(grant, revision):
            raise ScheduleValidationError(
                "schedule.job_grant_revision",
                "The grant must be approved for the selected job revision.",
            )
    if isinstance(definition.task, JobTask) and definition.mcp_servers:
        raise ScheduleValidationError(
            "schedule.job_mcp_servers", "A job reads the MCP servers its grant names."
        )
    if (
        not await mcp_server_scopes(uow, principal.tenant_id, definition.mcp_servers)
        <= definition.requested_scopes
    ):
        raise ScheduleValidationError(
            "schedule.mcp_scope_required", "A schedule must request its MCP servers' scopes."
        )
    # ADR-0291: unlike call and Gmail schedules, nothing older holds this scope unnamed.
    if (
        not isinstance(definition.task, JobTask)
        and "mcp.svp_read.use" in definition.requested_scopes
        and "svp_read" not in definition.mcp_servers
    ):
        raise ScheduleValidationError(
            "schedule.mcp_scope_unnamed", "A schedule must name Scale VP to hold its scope."
        )
    if (
        not isinstance(definition.task, JobTask)
        and "mcp.calendar_read.use" in definition.requested_scopes
        and "calendar_read" not in definition.mcp_servers
    ):
        raise ScheduleValidationError(
            "schedule.mcp_scope_unnamed", "A schedule must name Calendar to hold its scope."
        )
    if definition.browser_profile_id is not None:
        require_scope(principal, "browser.profile.read")
        if "browser.profile.read" not in definition.requested_scopes:
            raise ScheduleValidationError(
                "schedule.browser_scope_required",
                "a browser schedule must request browser.profile.read",
            )
        try:
            profile = await uow.browser_profiles.get(definition.browser_profile_id, principal)
        except NotFoundError as exc:
            raise ScheduleValidationError(
                "schedule.browser_profile_unavailable", "browser profile is unavailable"
            ) from exc
        if profile.status is not BrowserProfileStatus.READY:
            raise ScheduleValidationError(
                "schedule.browser_profile_unavailable", "browser profile is not ready"
            )
    try:
        check_call_plan(definition.call_plan, definition.cadence)
    except ValueError as exc:
        raise ScheduleValidationError("schedule.call_plan_invalid", str(exc)) from exc
    try:
        check_interval_cadence(definition.cadence, definition.requested_scopes)
    except ValueError as exc:
        raise ScheduleValidationError("schedule.interval_needs_feed", str(exc)) from exc
    if not definition.requested_scopes <= principal.scopes:
        raise ScheduleValidationError(
            "schedule.scope_not_granted",
            "requested schedule scopes exceed the caller's authority",
        )
    if contains_credential(definition.instruction):
        raise ScheduleValidationError(
            "schedule.instruction_contains_credential",
            "schedule instruction failed credential validation",
        )
    if contains_credential(definition.title):
        raise ScheduleValidationError(
            "schedule.title_contains_credential",
            "schedule title failed credential validation",
        )
    ceiling_checks = (
        (
            definition.run_timeout_seconds,
            limits.max_run_timeout_seconds,
            "schedule.run_timeout_limit",
        ),
        (
            definition.misfire_grace_seconds,
            limits.max_misfire_grace_seconds,
            "schedule.misfire_grace_limit",
        ),
        (definition.limits.max_steps, limits.max_steps_per_run, "schedule.max_steps_limit"),
        (
            definition.limits.max_model_calls,
            limits.max_model_calls_per_run,
            "schedule.max_model_calls_limit",
        ),
        (
            definition.limits.max_tool_calls,
            limits.max_tool_calls_per_run,
            "schedule.max_tool_calls_limit",
        ),
    )
    for actual, maximum, reason in ceiling_checks:
        if actual > maximum:
            raise ScheduleValidationError(reason, "schedule definition exceeds tenant limits")
    if definition.limits.max_cost is None:
        raise ScheduleValidationError(
            "schedule.max_cost_limit",
            "schedule definition must set a finite cost bound",
        )
    if definition.limits.max_cost > limits.max_cost_per_run:
        raise ScheduleValidationError(
            "schedule.max_cost_limit", "schedule definition exceeds tenant limits"
        )
    agent = await uow.agents.get_version(definition.agent_id, definition.agent_version)
    if agent.policy_profile != definition.policy_profile:
        raise ScheduleValidationError(
            "schedule.policy_profile_mismatch",
            "schedule policy profile does not match the pinned agent version",
        )
    if definition.scripts_approved:
        # ADR-0342 decision 13: the approval is for a tool the run is offered.
        if SANDBOX_RUN_CODE_TOOL_NAME not in agent.enabled_tools:
            raise ScheduleValidationError(
                "schedule.scripts_unavailable",
                "The pinned agent version has no script tool.",
            )
        if SANDBOX_EXECUTE_SCOPE not in definition.requested_scopes:
            raise ScheduleValidationError(
                "schedule.scripts_scope_required",
                "A schedule approved for scripts must request the sandbox scope.",
            )


def _expected(schedule: Schedule, expected_revision: int) -> None:
    if expected_revision != schedule.current_revision:
        raise ConflictError(
            "schedule revision changed",
            reason="schedule.revision_conflict",
            details={"current_revision": schedule.current_revision},
        )


def _idempotency_key(value: str) -> str:
    if not value or not value.strip() or len(value) > 255:
        raise ScheduleValidationError(
            "schedule.idempotency_key_invalid",
            "Idempotency-Key must contain 1 to 255 characters",
        )
    return value


def _definition_hash(definition: ScheduleDefinition) -> str:
    payload = definition.model_dump(mode="json")
    if definition.browser_profile_id is None:
        payload.pop("browser_profile_id")
    if definition.call_plan is None:
        payload.pop("call_plan")
    # Requests made before the notify preference keep their hash (ADR-0225 D).
    if definition.notify is ScheduleNotify.EVERY_REPORT:
        payload.pop("notify")
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _patch_hash(
    schedule_id: UUID,
    expected_revision: int,
    patch: ScheduleDefinitionPatch,
) -> str:
    encoded = json.dumps(
        {
            "schedule_id": str(schedule_id),
            "expected_revision": expected_revision,
            "patch": patch.model_dump(mode="json", exclude_none=True),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _idempotency_mismatch() -> ConflictError:
    return ConflictError(
        "schedule idempotency key was reused with different content",
        reason="schedule.idempotency_mismatch",
    )


def _encode_cursor(value: dict[str, str]) -> str:
    encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(encoded).decode().rstrip("=")


def _decode_occurrence_cursor(value: str | None) -> OccurrenceCursor | None:
    if value is None:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded).decode())
        return OccurrenceCursor.model_validate(decoded)
    except Exception as exc:
        raise ValueError("schedule occurrence cursor is malformed") from exc


def _decode_schedule_cursor(value: str | None) -> ScheduleCursor | None:
    if value is None:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded).decode())
        return ScheduleCursor.model_validate(decoded)
    except Exception as exc:
        raise ValueError("schedule cursor is malformed") from exc
