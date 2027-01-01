"""One-time and scheduled execution of locally pinned job revisions."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from agent_core.application.cockpit_feeds import CockpitFeedRefusedError, CockpitFeeds
from agent_core.application.job_broker import JobBroker
from agent_core.domain.agents import Principal
from agent_core.domain.errors import BudgetExceededError
from agent_core.domain.events import NewEvent
from agent_core.domain.jobs import JobAccess, JobBrokerError, JobManifest, JobProgram, JobResult
from agent_core.ports.cockpit import JsonSchemaCheck
from agent_core.ports.determinism import Clock
from agent_core.ports.jobs import JobRunner
from agent_core.ports.persistence import UnitOfWorkFactory

logger = logging.getLogger(__name__)
# Worded by the platform: the reason may name a host, so it is never stored in a feed.
REFRESH_FAILED = "The last refresh did not finish."


class MCPReadsPort(Protocol):
    async def read(
        self,
        *,
        principal: Principal,
        run_id: UUID,
        tool: str,
        arguments: dict[str, Any],
        maximum_response_bytes: int,
        call_id: str,
    ) -> dict[str, Any]: ...


class JobExecution:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        runner: Callable[[int], JobRunner],
        schema_check: JsonSchemaCheck,
        http: Callable[..., Awaitable[dict[str, Any]]],
        feeds: CockpitFeeds,
        enabled: bool = True,
        http_for_access: Callable[[Principal, JobAccess], Callable[..., Awaitable[dict[str, Any]]]]
        | None = None,
    ) -> None:
        self.uow_factory = uow_factory
        self.clock = clock
        self.runner = runner
        self.schema_check = schema_check
        self.http = http
        self.http_for_access = http_for_access
        self.feeds = feeds
        self.enabled = enabled
        # ADR-0291: composed once the MCP runtime exists; without it reads are unavailable.
        self.mcp: MCPReadsPort | None = None

    async def run(
        self,
        *,
        principal: Principal,
        slug: str,
        revision_id: UUID,
        grant_id: UUID,
        run_id: UUID,
        lease_epoch: int,
        model: Callable[..., Awaitable[dict[str, Any]]],
        trial: bool = False,
    ) -> JobResult:
        """Execute a locally stored committed revision using its owned immutable grant."""
        if not self.enabled:
            raise JobBrokerError("job.disabled")
        async with self.uow_factory() as uow:
            saved = await uow.jobs.get(principal, slug)
        revision = saved.revisions.get(str(revision_id))
        grant = saved.grants.get(str(grant_id))
        if saved.archived:
            raise JobBrokerError("job.archived")
        if revision is None or revision.commit_sha is None:
            raise JobBrokerError("job.revision_unpublished")
        if grant is None:
            raise JobBrokerError("job.grant_missing")
        return await self._execute(
            principal=principal,
            program=JobProgram(revision.source, revision.manifest.calls),
            manifest=revision.manifest,
            access=grant.access,
            run_id=run_id,
            lease_epoch=lease_epoch,
            model=model,
            trial=trial,
        )

    async def trial(
        self,
        *,
        principal: Principal,
        source: str,
        manifest: JobManifest,
        inputs: dict[str, Any],
        run_id: UUID,
        lease_epoch: int,
        model: Callable[..., Awaitable[dict[str, Any]]],
        slug: str | None = None,
        grant_id: UUID | None = None,
    ) -> JobResult:
        """Preview supplied source offline or under an existing grant without live feed writes."""
        if grant_id is None:
            # The broker validates these declared feeds in preview mode only.
            access = JobAccess(inputs, {}, feeds=manifest.feeds)
        else:
            if slug is None:
                raise JobBrokerError("job.grant_missing")
            async with self.uow_factory() as uow:
                saved = await uow.jobs.get(principal, slug)
            grant = saved.grants.get(str(grant_id))
            if grant is None or saved.archived:
                raise JobBrokerError("job.grant_missing")
            access = grant.access
            if inputs and inputs != access.inputs:
                raise JobBrokerError("job.grant_inputs_changed")
        return await self._execute(
            principal=principal,
            program=JobProgram(source, manifest.calls),
            manifest=manifest,
            access=access,
            run_id=run_id,
            lease_epoch=lease_epoch,
            model=model,
            trial=True,
        )

    async def _mark_feeds_failed(
        self, principal: Principal, access: JobAccess, run_id: UUID
    ) -> None:
        """Show a failed run on each granted feed; never let that hide the failure itself."""
        for feed_id in sorted(access.feeds):
            try:
                await self.feeds.mark_failed(principal, feed_id, error=REFRESH_FAILED)
            except Exception as error:
                logger.warning(
                    "job_feed_failure_not_recorded",
                    extra={"run_id": str(run_id), "error_class": type(error).__name__},
                )

    async def _execute(
        self,
        *,
        principal: Principal,
        program: JobProgram,
        manifest: JobManifest,
        access: JobAccess,
        run_id: UUID,
        lease_epoch: int,
        model: Callable[..., Awaitable[dict[str, Any]]],
        trial: bool,
    ) -> JobResult:
        """Validate inputs, construct the granted broker, and run within the approved deadline."""
        if not self.enabled:
            raise JobBrokerError("job.disabled")
        if self.schema_check.schema_violations(
            manifest.input_schema
        ) or self.schema_check.violations(
            manifest.input_schema,
            access.inputs,
        ):
            raise JobBrokerError("job.inputs_invalid")
        if not access.feeds <= manifest.feeds:
            raise JobBrokerError("job.feed_undeclared")
        logs: list[str] = []

        async def event(kind: str, payload: dict[str, Any]) -> datetime | None:
            """Record the event and return the run deadline for dispatch."""
            async with self.uow_factory() as uow:
                run = await uow.runs.get(run_id, principal)
                await uow.events.append(
                    NewEvent(
                        session_id=run.session_id,
                        run_id=run_id,
                        event_type=kind,
                        actor_type="jobs",
                        actor_id=principal.principal_id,
                        payload=payload,
                    )
                )
                return run.deadline_at

        async def log(*, message: str, call_id: str) -> None:
            logs.append(message)
            await event("job.log", {"message": message, "call_id": call_id})

        async def feed(*, preview: bool, call_id: str, **arguments: Any) -> dict[str, Any]:
            """Validate feed data and return either a live receipt or a non-mutating preview."""
            del call_id
            try:
                published, snapshot = await self.feeds.publish(
                    principal, preview=preview, **arguments
                )
            except CockpitFeedRefusedError as exc:
                raise JobBrokerError(f"job.{exc.reason}") from None
            result: dict[str, Any] = {
                "feed_id": published.id,
                "sequence": snapshot.sequence,
                "preview": preview,
            }
            if preview:
                result["data"] = snapshot.data
            return result

        http = self.http_for_access(principal, access) if self.http_for_access else self.http
        reader = self.mcp

        async def mcp(**arguments: Any) -> dict[str, Any]:
            assert reader is not None
            return await reader.read(principal=principal, run_id=run_id, **arguments)

        broker = JobBroker(
            access,
            http=http,
            model=model,
            feed=feed,
            log=log,
            trial=trial,
            mcp=None if reader is None else mcp,
        )

        async def dispatch(call: str, arguments: dict[str, Any], call_id: str) -> dict[str, Any]:
            """Run one broker call, recording its outcome and time but never its arguments."""
            logs.append(f"Broker request: {call}")
            # Deliberately omit arguments: URLs, bodies and prompts stay out of the log.
            deadline = await event(
                "job.broker.requested", {"operation": call, "call_id": call_id, "trial": trial}
            )
            # Writing the request can consume the remaining budget.
            started = self.clock.now()
            if deadline is not None and started >= deadline:
                raise BudgetExceededError("deadline_exceeded", "The run deadline elapsed.")
            result = await broker.dispatch(call, arguments, call_id)
            # Outcome and time only, so a slow or failed run shows where it stopped. The call has
            # already happened, so losing this record must not lose the program's result; the
            # requested event stays as the trace, with no completion beside it.
            try:
                await event(
                    "job.broker.completed",
                    {
                        "operation": call,
                        "call_id": call_id,
                        "trial": trial,
                        "outcome": result["status"],
                        "reason_code": result.get("reason_code"),
                        "duration_ms": int((self.clock.now() - started).total_seconds() * 1000),
                    },
                )
            except Exception as error:
                logger.warning(
                    "job_broker_completion_not_recorded",
                    extra={
                        "run_id": str(run_id),
                        "call_id": call_id,
                        "error_class": type(error).__name__,
                    },
                )
            return result

        try:
            async with asyncio.timeout(access.timeout_seconds):
                result = await self.runner(access.timeout_seconds).run(
                    program,
                    access.inputs,
                    tenant_id=principal.tenant_id,
                    run_id=run_id,
                    lease_epoch=lease_epoch,
                    dispatch=dispatch,
                )
            broker.check_result()
        except (BudgetExceededError, ValueError, TimeoutError):
            # ADR-0320: these end the run as failed, so its tiles say so.
            if not trial:
                await self._mark_feeds_failed(principal, access, run_id)
            raise
        return JobResult(
            result.value, "\n".join([*logs, result.diagnostics]).strip(), result.broker_calls
        )
