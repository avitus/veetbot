"""Durable worker and maintenance roles over the PostgreSQL queue port."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import datetime, timedelta
from time import perf_counter
from typing import Any
from uuid import UUID

from agent_core.domain.errors import ArtifactSweepError, DatabaseCapacityError
from agent_core.domain.events import NewEvent
from agent_core.domain.failures import failure_fields, log_failure
from agent_core.domain.persistence import ClaimedRun
from agent_core.domain.runs import CancelReason
from agent_core.ports.determinism import Clock
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.runtime.cancellation import RunCancellationToken
from agent_core.runtime.executor import RunExecutor

logger = logging.getLogger(__name__)

type LeaseLiveCheck = Callable[[UUID, int], Awaitable[bool]]
type SandboxSweep = Callable[[frozenset[tuple[UUID, int]], LeaseLiveCheck], Awaitable[int]]
type RecordClaimMetric = Callable[[str, float], None]


class DurableWorker:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        executor: RunExecutor,
        clock: Clock,
        worker_id: str,
        eligible_classes: Sequence[int] = (0, 10),
        interactive_priority: int = 0,
        async_priority: int = 10,
        lease_seconds: float = 30,
        heartbeat_divisor: int = 3,
        poll_interval_seconds: float = 0.25,
        record_claim_metric: RecordClaimMetric | None = None,
        maintain_browser_leases: Callable[[], Awaitable[None]] | None = None,
        browser_lease_upkeep_seconds: float = 60,
        heartbeat_wait: Callable[[float], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        """Bind leased work and validate bounded polling, heartbeat and browser-maintenance
        intervals.

        ``heartbeat_wait`` times the heartbeat and defaults to the clock's sleep;
        a deterministic composition injects one that leaves simulated time alone.
        """
        if heartbeat_divisor < 2:
            raise ValueError("heartbeat_divisor must be at least two")
        if browser_lease_upkeep_seconds <= 0:
            raise ValueError("browser lease upkeep interval must be positive")
        self._uow_factory = uow_factory
        self._executor = executor
        self._clock = clock
        self._worker_id = worker_id
        self._eligible_classes = tuple(eligible_classes)
        self._worker_class = (
            "interactive"
            if self._eligible_classes == (interactive_priority,)
            else "async"
            if self._eligible_classes == (async_priority,)
            else "other"
        )
        self._heartbeat_interval = lease_seconds / heartbeat_divisor
        self._lease_seconds = lease_seconds
        # Renewal at 1/divisor of the lease leaves divisor - 1 attempts inside it.
        self._missed_heartbeats_allowed = heartbeat_divisor - 1
        self._heartbeat_wait = heartbeat_wait or clock.sleep
        self._poll_interval = poll_interval_seconds
        self._record_claim_metric = record_claim_metric
        # Hosted browser leases live in this process, which ran their runs, so
        # this worker (not the maintenance role) releases and renews them.
        self._maintain_browser_leases = maintain_browser_leases
        self._browser_lease_upkeep_seconds = browser_lease_upkeep_seconds
        if not 0 < poll_interval_seconds <= 30:
            raise ValueError("Worker poll interval must be positive and at most thirty seconds.")
        self._stopping = False
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        """Request shutdown and wake an idle or backing-off worker immediately."""
        self._stopping = True
        self._stop_event.set()

    async def _wait_for_poll(self, seconds: float) -> None:
        """Wait for the poll delay or stop signal, then cancel and collect the losing task."""
        sleeper = asyncio.create_task(self._clock.sleep(seconds))
        stopped = asyncio.create_task(self._stop_event.wait())
        try:
            await asyncio.wait({sleeper, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            stopped.cancel()
            await asyncio.gather(sleeper, stopped, return_exceptions=True)

    async def _keep_browser_leases(
        self,
        maintain: Callable[[], Awaitable[None]],
    ) -> None:
        while not self._stopping:
            try:
                await maintain()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("browser lease upkeep failed: %s", self._worker_id)
            await self._clock.sleep(self._browser_lease_upkeep_seconds)

    async def claim(self) -> ClaimedRun | None:
        started = perf_counter()
        async with self._uow_factory() as uow:
            if uow.queue is None:
                raise RuntimeError("durable worker requires a queue repository")
            claimed = await uow.queue.claim(self._worker_id, self._eligible_classes)
            if claimed is not None:
                await uow.events.append(
                    NewEvent(
                        session_id=claimed.run.session_id,
                        run_id=claimed.run.id,
                        event_type="run.claimed",
                        actor_type="worker",
                        actor_id=self._worker_id,
                        payload={
                            "worker_id": self._worker_id,
                            "lease_epoch": claimed.lease.lease_epoch,
                            "attempt": claimed.run.attempts,
                        },
                    ),
                    lease=claimed.lease,
                )
                await uow.events.append(
                    NewEvent(
                        session_id=claimed.run.session_id,
                        run_id=claimed.run.id,
                        event_type="run.started",
                        actor_type="worker",
                        actor_id=self._worker_id,
                        payload={
                            "lease_epoch": claimed.lease.lease_epoch,
                            "attempt": claimed.run.attempts,
                        },
                    ),
                    lease=claimed.lease,
                )
        if self._record_claim_metric is not None:
            try:
                self._record_claim_metric(self._worker_class, perf_counter() - started)
            except Exception:
                logger.warning("worker_claim_metric_failed", exc_info=True)
        return claimed

    async def run_once(self) -> bool:
        # Read before the claim commits, so this view of the lease never outlasts the row's.
        renewed_at = self._clock.now()
        missed_heartbeats = 0
        claimed = await self.claim()
        if claimed is None:
            return False
        token: RunCancellationToken | None = None
        cancellation_pending = False

        def capture(run_id: object, active: RunCancellationToken) -> None:
            nonlocal token
            if run_id != claimed.run.id:
                raise RuntimeError("worker received a cancellation token for another run")
            token = active
            if cancellation_pending:
                token.cancel(CancelReason.REQUESTED)

        execution = asyncio.create_task(
            self._executor.execute_claimed(claimed, on_token=capture),
            name=f"run-{claimed.run.id}",
        )
        cancelled_without_token = False
        try:
            while not execution.done():
                sleeper = asyncio.create_task(self._heartbeat_wait(self._heartbeat_interval))
                done, _pending = await asyncio.wait(
                    {execution, sleeper}, return_when=asyncio.FIRST_COMPLETED
                )
                if execution in done:
                    sleeper.cancel()
                    await asyncio.gather(sleeper, return_exceptions=True)
                    break
                attempted_at = self._clock.now()
                try:
                    async with self._uow_factory() as uow:
                        if uow.queue is None:
                            raise RuntimeError("durable worker requires a queue repository")
                        owned, cancellation_requested = await uow.queue.heartbeat(claimed.lease)
                except DatabaseCapacityError:
                    # Exhausted connections: abandon the attempt and stop renewing.
                    raise
                except Exception as exc:
                    # A renewal that could not reach the database is a missed heartbeat.
                    # The lease still holds, so the run keeps its work until the lease
                    # can have lapsed; from then on the lease reaper owns recovery.
                    missed_heartbeats += 1
                    if (
                        missed_heartbeats > self._missed_heartbeats_allowed
                        or (self._clock.now() - renewed_at).total_seconds() >= self._lease_seconds
                    ):
                        raise
                    logger.warning(
                        "durable_worker_heartbeat_missed",
                        extra={
                            **failure_fields(exc, phase="heartbeat"),
                            "worker_id": self._worker_id,
                            "run_id": str(claimed.run.id),
                            "consecutive_misses": missed_heartbeats,
                        },
                    )
                    continue
                missed_heartbeats = 0
                renewed_at = attempted_at
                if not owned:
                    if token is not None:
                        token.cancel(CancelReason.FENCED)
                    else:
                        execution.cancel()
                        cancelled_without_token = True
                    break
                if cancellation_requested:
                    cancellation_pending = True
                    if token is not None:
                        token.cancel(CancelReason.REQUESTED)
            if cancelled_without_token:
                await asyncio.gather(execution, return_exceptions=True)
            else:
                await execution
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
        return True

    async def run_forever(self) -> None:
        """Poll durable work with capped failure backoff and independent lease maintenance."""
        upkeep = (
            None
            if self._maintain_browser_leases is None
            else asyncio.create_task(
                self._keep_browser_leases(self._maintain_browser_leases),
                name=f"browser-lease-upkeep-{self._worker_id}",
            )
        )
        failure_delay = self._poll_interval
        try:
            while not self._stopping:
                try:
                    worked = await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_failure(
                        logger,
                        "durable_worker_iteration_failed",
                        exc,
                        phase="worker",
                        worker_id=self._worker_id,
                    )
                    await self._wait_for_poll(failure_delay)
                    failure_delay = min(failure_delay * 2, 30.0)
                    continue
                failure_delay = self._poll_interval
                if not worked:
                    await self._wait_for_poll(self._poll_interval)
        finally:
            if upkeep is not None:
                upkeep.cancel()
                await asyncio.gather(upkeep, return_exceptions=True)


# The knowledge vector backfill's deadline per maintenance round (ADR-0290).
KNOWLEDGE_VECTOR_SWEEP_SECONDS = 60.0


class MaintenanceWorker:
    """Run the periodic sweeps that keep durable state bounded and queues moving."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        poll_interval_seconds: float = 5,
        reclaim_limit: int = 100,
        sweep_approvals: Callable[[], Awaitable[int]] | None = None,
        sweep_delegation_joins: Callable[[], Awaitable[int]] | None = None,
        sweep_exports: Callable[[], Awaitable[int]] | None = None,
        sweep_artifacts: Callable[[], Awaitable[int]] | None = None,
        sweep_email_cache: Callable[[], Awaitable[int]] | None = None,
        sweep_email_check: Callable[[], Awaitable[int]] | None = None,
        sweep_sandboxes: SandboxSweep | None = None,
        sweep_artifact_orphans: Callable[[], Awaitable[int]] | None = None,
        sweep_memory: Callable[[], Awaitable[int]] | None = None,
        sweep_traces: Callable[[], Awaitable[int]] | None = None,
        sweep_memory_consolidation: Callable[[], Awaitable[int]] | None = None,
        sweep_memory_decay: Callable[[], Awaitable[int]] | None = None,
        sweep_memory_reconsolidation: Callable[[], Awaitable[int]] | None = None,
        sweep_memory_semantic_index: Callable[[], Awaitable[int]] | None = None,
        sweep_session_deletions: Callable[[], Awaitable[int]] | None = None,
        sweep_people_erasures: Callable[[], Awaitable[int]] | None = None,
        sweep_device_invocations: Callable[[], Awaitable[int]] | None = None,
        sweep_terminal_schedules: Callable[[], Awaitable[int]] | None = None,
        sweep_folder_proposals: Callable[[], Awaitable[int]] | None = None,
        sweep_mcp_sign_ins: Callable[[], Awaitable[int]] | None = None,
        sweep_upload_ingests: Callable[[], Awaitable[int]] | None = None,
        sweep_knowledge_vectors: Callable[[], Awaitable[int]] | None = None,
        sweep_people_duplicates: Callable[[], Awaitable[int]] | None = None,
        sweep_browser_task_grants: Callable[[], Awaitable[int]] | None = None,
        sweep_conversation_titles: Callable[[], Awaitable[int]] | None = None,
        sweep_browser_continuations: Callable[[], Awaitable[int]] | None = None,
        sweep_call_plans: Callable[[], Awaitable[int]] | None = None,
        sweep_call_follow_ups: Callable[[], Awaitable[int]] | None = None,
        sweep_cockpit_outbox: Callable[[], Awaitable[int]] | None = None,
        sweep_cockpit_import: Callable[[], Awaitable[int]] | None = None,
        sweep_cockpit_events: Callable[[], Awaitable[int]] | None = None,
        sweep_cockpit_feeds: Callable[[], Awaitable[int]] | None = None,
        sweep_cockpit_feed_history: Callable[[], Awaitable[int]] | None = None,
        artifact_orphan_interval_seconds: float = 3600,
        email_cache_sweep_interval_seconds: float = 3600,
        email_check_sweep_interval_seconds: float = 60,
        memory_decay_interval_seconds: float = 86_400,
        terminal_schedule_sweep_interval_seconds: float = 3600,
        folder_proposal_interval_seconds: float = 900,
        mcp_sign_in_interval_seconds: float = 3600,
        people_duplicate_interval_seconds: float = 900,
        cockpit_import_interval_seconds: float = 60,
        cockpit_feed_interval_seconds: float = 30,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._poll_interval = poll_interval_seconds
        self._reclaim_limit = reclaim_limit
        self._sweep_approvals = sweep_approvals
        self._sweep_delegation_joins = sweep_delegation_joins
        self._sweep_exports = sweep_exports
        self._sweep_artifacts = sweep_artifacts
        self._sweep_email_cache = sweep_email_cache
        self._sweep_email_check = sweep_email_check
        self._sweep_sandboxes = sweep_sandboxes
        self._sweep_artifact_orphans = sweep_artifact_orphans
        self._sweep_memory = sweep_memory
        self._sweep_traces = sweep_traces
        self._sweep_memory_consolidation = sweep_memory_consolidation
        self._sweep_memory_decay = sweep_memory_decay
        self._sweep_session_deletions = sweep_session_deletions
        self._sweep_people_erasures = sweep_people_erasures
        self._sweep_device_invocations = sweep_device_invocations
        self._sweep_terminal_schedules = sweep_terminal_schedules
        self._sweep_folder_proposals = sweep_folder_proposals
        self._sweep_mcp_sign_ins = sweep_mcp_sign_ins
        self._sweep_upload_ingests = sweep_upload_ingests
        self._sweep_knowledge_vectors = sweep_knowledge_vectors
        self._sweep_people_duplicates = sweep_people_duplicates
        self._sweep_browser_task_grants = sweep_browser_task_grants
        self._sweep_conversation_titles = sweep_conversation_titles
        self._sweep_browser_continuations = sweep_browser_continuations
        self._sweep_call_plans = sweep_call_plans
        self._sweep_call_follow_ups = sweep_call_follow_ups
        self._sweep_cockpit_outbox = sweep_cockpit_outbox
        self._sweep_cockpit_import = sweep_cockpit_import
        self._sweep_cockpit_events = sweep_cockpit_events
        self._sweep_cockpit_feeds = sweep_cockpit_feeds
        self._sweep_cockpit_feed_history = sweep_cockpit_feed_history
        self._last_browser_continuation_sweep: datetime | None = None
        if artifact_orphan_interval_seconds <= 0:
            raise ValueError("artifact orphan interval must be positive")
        if email_cache_sweep_interval_seconds <= 0:
            raise ValueError("email cache sweep interval must be positive")
        if email_check_sweep_interval_seconds <= 0:
            raise ValueError("email check sweep interval must be positive")
        if memory_decay_interval_seconds <= 0:
            raise ValueError("memory decay interval must be positive")
        if terminal_schedule_sweep_interval_seconds <= 0:
            raise ValueError("terminal schedule sweep interval must be positive")
        if folder_proposal_interval_seconds <= 0:
            raise ValueError("folder proposal interval must be positive")
        if people_duplicate_interval_seconds <= 0:
            raise ValueError("people duplicate interval must be positive")
        if cockpit_import_interval_seconds <= 0:
            raise ValueError("Cockpit import interval must be positive")
        # The importer polls the widget branch on its own timer (docs/plan/cockpit.md).
        self._cockpit_import_interval = timedelta(seconds=cockpit_import_interval_seconds)
        self._last_cockpit_import_at: datetime | None = None
        if cockpit_feed_interval_seconds <= 0:
            raise ValueError("Cockpit feed interval must be positive")
        # The platform feeds are projected on their own short timer.
        self._cockpit_feed_interval = timedelta(seconds=cockpit_feed_interval_seconds)
        self._last_cockpit_feeds_at: datetime | None = None
        self._artifact_orphan_interval = timedelta(seconds=artifact_orphan_interval_seconds)
        self._last_artifact_orphan_sweep_at: datetime | None = None
        # Readers withhold expired bodies themselves, so this mailbox-wide sweep
        # only reclaims storage and need not rescan every few seconds.
        self._email_cache_sweep_interval = timedelta(seconds=email_cache_sweep_interval_seconds)
        self._last_email_cache_sweep_at: datetime | None = None
        self._email_check_sweep_interval = timedelta(seconds=email_check_sweep_interval_seconds)
        self._last_email_check_sweep_at: datetime | None = None
        # Decay is a slow sweep on its own timer: the maintenance pass runs
        # every few seconds, and a belief may lose one step per interval.
        self._memory_decay_interval = timedelta(seconds=memory_decay_interval_seconds)
        self._last_memory_decay_sweep_at: datetime | None = None
        self._terminal_schedule_sweep_interval = timedelta(
            seconds=terminal_schedule_sweep_interval_seconds
        )
        self._last_terminal_schedule_sweep_at: datetime | None = None
        # Folder proposals are a slow sweep on their own timer, like decay.
        self._folder_proposal_interval = timedelta(seconds=folder_proposal_interval_seconds)
        self._last_folder_proposal_sweep_at: datetime | None = None
        # Sign-ins end on a scale of days, so their check is hourly (ADR-0384).
        self._mcp_sign_in_interval = timedelta(seconds=mcp_sign_in_interval_seconds)
        self._last_mcp_sign_in_sweep_at: datetime | None = None
        # Duplicate People are merged or suggested on their own slow timer (ADR-0125).
        self._people_duplicate_interval = timedelta(seconds=people_duplicate_interval_seconds)
        self._last_people_duplicate_sweep_at: datetime | None = None
        self._sweep_memory_semantic_index = sweep_memory_semantic_index
        self._semantic_index_task: asyncio.Task[None] | None = None
        self._sweep_memory_reconsolidation = sweep_memory_reconsolidation
        self._reconsolidation_task: asyncio.Task[None] | None = None
        self._stopping = False

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self._reconsolidation_task is not None:
            self._reconsolidation_task.cancel()
        if self._semantic_index_task is not None:
            self._semantic_index_task.cancel()

    async def _run_reconsolidation(self, sweep: Callable[[], Awaitable[int]]) -> None:
        try:
            async with asyncio.timeout(120):
                await sweep()
        except Exception as exc:
            logger.warning("reconsolidation slice ended (%s)", type(exc).__name__)

    async def _run_semantic_index(self, sweep: Callable[[], Awaitable[int]]) -> None:
        try:
            # The slice has a 60-second work deadline and 5-second cleanup limit.
            async with asyncio.timeout(70):
                await sweep()
        except Exception as exc:
            logger.warning("Semantic index slice ended (%s)", type(exc).__name__)

    async def run_once(self) -> int:
        """Run one maintenance pass over every sweep; returns how many queue items it reclaimed."""
        async with self._uow_factory() as uow:
            reclaimed = (
                0 if uow.queue is None else await uow.queue.reclaim_expired(self._reclaim_limit)
            )
            live_run_leases = await uow.maintenance.live_run_leases()
        # A child the reaper has just failed has no worker left to join it, so
        # its waiting parent is woken here, before the slower sweeps.
        if self._sweep_delegation_joins is not None:
            try:
                await self._sweep_delegation_joins()
            except Exception:
                logger.exception("delegation join sweep failed")
        if self._sweep_sandboxes is not None:

            async def lease_is_live(run_id: UUID, lease_epoch: int) -> bool:
                async with self._uow_factory() as uow:
                    return await uow.maintenance.is_live_run_lease(run_id, lease_epoch)

            try:
                await self._sweep_sandboxes(live_run_leases, lease_is_live)
            except Exception:
                logger.exception("sandbox reaper failed")
        async with self._uow_factory() as uow:
            sessions = await uow.maintenance.projection_sessions(self._reclaim_limit)
        for session_id in sessions:
            # One session's projection must not hold every later sweep of the pass.
            try:
                async with self._uow_factory() as uow:
                    await uow.history.catch_up(session_id)
            except Exception as exc:
                logger.error(
                    "session projection catch-up failed for session %s (%s)",
                    session_id,
                    type(exc).__name__,
                )
        async with self._uow_factory() as uow:
            trajectories = await uow.maintenance.trajectory_runs(self._reclaim_limit)
        for run_id in trajectories:
            try:
                async with self._uow_factory() as uow:
                    await uow.trajectory.catch_up(run_id)
            except Exception as exc:
                logger.error(
                    "trajectory projection catch-up failed for run %s (%s)",
                    run_id,
                    type(exc).__name__,
                )
        async with self._uow_factory() as uow:
            checkpoints = await uow.maintenance.checkpoint_runs(self._reclaim_limit)
        for run_id, terminal in checkpoints:
            try:
                async with self._uow_factory() as uow:
                    await uow.checkpoints.prune(run_id, terminal=terminal)
            except Exception as exc:
                logger.error("checkpoint prune failed for run %s (%s)", run_id, type(exc).__name__)
        if self._sweep_approvals is not None:
            try:
                await self._sweep_approvals()
            except Exception:
                logger.exception("approval expiry sweep failed")
        if self._sweep_device_invocations is not None:
            try:
                await self._sweep_device_invocations()
            except Exception:
                logger.exception("device invocation expiry sweep failed")
        if self._sweep_browser_task_grants is not None:
            try:
                await self._sweep_browser_task_grants()
            except Exception:
                logger.exception("browser task grant expiry sweep failed")
        # Every pass: a retry is due minutes after the call it follows (ADR-0221).
        if self._sweep_call_plans is not None:
            try:
                await self._sweep_call_plans()
            except Exception:
                logger.exception("call plan sweep failed")
        # Every pass: the owner is waiting to hear how the call went (ADR-0325).
        if self._sweep_call_follow_ups is not None:
            try:
                await self._sweep_call_follow_ups()
            except Exception:
                logger.exception("call follow-up sweep failed")
        # Every pass: an accepted widget waits for its commit, and entries back off themselves.
        if self._sweep_cockpit_outbox is not None:
            try:
                await self._sweep_cockpit_outbox()
            except Exception:
                logger.exception("Cockpit commit outbox sweep failed")
        cockpit_import_due = (
            self._last_cockpit_import_at is None
            or self._clock.now() - self._last_cockpit_import_at >= self._cockpit_import_interval
        )
        if cockpit_import_due and (
            self._sweep_cockpit_import is not None
            or self._sweep_cockpit_events is not None
            or self._sweep_cockpit_feed_history is not None
        ):
            self._last_cockpit_import_at = self._clock.now()
        if self._sweep_cockpit_import is not None and cockpit_import_due:
            try:
                await self._sweep_cockpit_import()
            except Exception:
                logger.exception("Cockpit branch import sweep failed")
        # Stream events outlive their resume window only until this pass (same timer).
        if self._sweep_cockpit_events is not None and cockpit_import_due:
            try:
                await self._sweep_cockpit_events()
            except Exception:
                logger.exception("Cockpit event retention sweep failed")
        if self._sweep_cockpit_feeds is not None and (
            self._last_cockpit_feeds_at is None
            or self._clock.now() - self._last_cockpit_feeds_at >= self._cockpit_feed_interval
        ):
            self._last_cockpit_feeds_at = self._clock.now()
            try:
                await self._sweep_cockpit_feeds()
            except Exception:
                logger.exception("Cockpit platform feed sweep failed")
        # Feed history outlives its window only until this pass (the import timer).
        if self._sweep_cockpit_feed_history is not None and cockpit_import_due:
            try:
                await self._sweep_cockpit_feed_history()
            except Exception:
                logger.exception("Cockpit feed history sweep failed")
        if self._sweep_browser_continuations is not None and (
            self._last_browser_continuation_sweep is None
            or (self._clock.now() - self._last_browser_continuation_sweep).total_seconds() >= 15
        ):
            self._last_browser_continuation_sweep = self._clock.now()
            try:
                await self._sweep_browser_continuations()
            except Exception:
                logger.exception("browser continuation sweep failed")
        if self._sweep_exports is not None:
            try:
                await self._sweep_exports()
            except ArtifactSweepError:
                logger.exception("trajectory artifact sweep failed")
            except Exception as exc:
                # Anything else, such as an unreachable store, is as recoverable
                # next pass and must not hold the sweeps that follow.
                logger.error("trajectory artifact sweep failed (%s)", type(exc).__name__)
        if self._sweep_artifacts is not None:
            try:
                await self._sweep_artifacts()
            except Exception:
                logger.exception("general artifact expiry sweep failed")
        if self._sweep_upload_ingests is not None:
            try:
                await self._sweep_upload_ingests()
            except Exception:
                logger.exception("owner upload knowledge ingestion sweep failed")
        # Documents the semantic arm never saw gain vectors a batch a round.
        if self._sweep_knowledge_vectors is not None:
            try:
                # One round is at most 64 chunks in provider batches of 32; a
                # slow provider must not hold the sweeps that follow (ADR-0290).
                async with asyncio.timeout(KNOWLEDGE_VECTOR_SWEEP_SECONDS):
                    await self._sweep_knowledge_vectors()
            except Exception as exc:
                logger.warning("knowledge vector backfill sweep ended (%s)", type(exc).__name__)
        # Titles follow a reply within seconds, so this pass runs every round (ADR-0155).
        if self._sweep_conversation_titles is not None:
            try:
                await self._sweep_conversation_titles()
            except Exception:
                logger.exception("conversation title sweep failed")
        email_cache_sweep_due = (
            self._last_email_cache_sweep_at is None
            or self._clock.now() - self._last_email_cache_sweep_at
            >= self._email_cache_sweep_interval
        )
        if self._sweep_email_cache is not None and email_cache_sweep_due:
            self._last_email_cache_sweep_at = self._clock.now()
            try:
                await self._sweep_email_cache()
            except Exception:
                logger.exception("email cache expiry sweep failed")
        # The service decides whether a check is due; this only bounds how often it asks.
        if self._sweep_email_check is not None and (
            self._last_email_check_sweep_at is None
            or self._clock.now() - self._last_email_check_sweep_at
            >= self._email_check_sweep_interval
        ):
            self._last_email_check_sweep_at = self._clock.now()
            try:
                await self._sweep_email_check()
            except Exception:
                logger.exception("email arrival check failed")
        if self._sweep_memory is not None:
            try:
                await self._sweep_memory()
            except Exception:
                logger.exception("memory expiry sweep failed")
        if self._sweep_traces is not None:
            try:
                await self._sweep_traces()
            except Exception:
                logger.exception("recall trace operator-field expiry sweep failed")
        if self._sweep_memory_consolidation is not None:
            try:
                await self._sweep_memory_consolidation()
            except Exception:
                logger.exception("memory consolidation sweep failed")
        decay_sweep_due = (
            self._last_memory_decay_sweep_at is None
            or self._clock.now() - self._last_memory_decay_sweep_at >= self._memory_decay_interval
        )
        if self._sweep_memory_decay is not None and decay_sweep_due:
            self._last_memory_decay_sweep_at = self._clock.now()
            try:
                await self._sweep_memory_decay()
            except Exception:
                logger.exception("memory decay sweep failed")
        folder_sweep_due = (
            self._last_folder_proposal_sweep_at is None
            or self._clock.now() - self._last_folder_proposal_sweep_at
            >= self._folder_proposal_interval
        )
        if self._sweep_folder_proposals is not None and folder_sweep_due:
            self._last_folder_proposal_sweep_at = self._clock.now()
            try:
                await self._sweep_folder_proposals()
            except Exception:
                logger.exception("folder proposal sweep failed")
        sign_in_sweep_due = (
            self._last_mcp_sign_in_sweep_at is None
            or self._clock.now() - self._last_mcp_sign_in_sweep_at >= self._mcp_sign_in_interval
        )
        if self._sweep_mcp_sign_ins is not None and sign_in_sweep_due:
            self._last_mcp_sign_in_sweep_at = self._clock.now()
            try:
                await self._sweep_mcp_sign_ins()
            except Exception:
                logger.exception("MCP sign-in sweep failed")
        if self._sweep_session_deletions is not None:
            try:
                await self._sweep_session_deletions()
            except Exception:
                logger.exception("session artifact deletion retry failed")
        if self._sweep_people_erasures is not None:
            try:
                await self._sweep_people_erasures()
            except Exception:
                logger.exception("People erasure retry failed")
        people_duplicate_sweep_due = (
            self._last_people_duplicate_sweep_at is None
            or self._clock.now() - self._last_people_duplicate_sweep_at
            >= self._people_duplicate_interval
        )
        if self._sweep_people_duplicates is not None and people_duplicate_sweep_due:
            self._last_people_duplicate_sweep_at = self._clock.now()
            try:
                await self._sweep_people_duplicates()
            except Exception:
                logger.exception("People duplicate sweep failed")
        terminal_schedule_sweep_due = (
            self._last_terminal_schedule_sweep_at is None
            or self._clock.now() - self._last_terminal_schedule_sweep_at
            >= self._terminal_schedule_sweep_interval
        )
        if self._sweep_terminal_schedules is not None and terminal_schedule_sweep_due:
            self._last_terminal_schedule_sweep_at = self._clock.now()
            try:
                await self._sweep_terminal_schedules()
            except Exception:
                logger.exception("terminal schedule retention sweep failed")
        orphan_sweep_due = (
            self._last_artifact_orphan_sweep_at is None
            or self._clock.now() - self._last_artifact_orphan_sweep_at
            >= self._artifact_orphan_interval
        )
        if self._sweep_artifact_orphans is not None and orphan_sweep_due:
            self._last_artifact_orphan_sweep_at = self._clock.now()
            try:
                await self._sweep_artifact_orphans()
            except Exception:
                logger.exception("artifact orphan reconciliation failed")
        if (
            not self._stopping
            and not live_run_leases
            and self._sweep_memory_reconsolidation is not None
            and (self._reconsolidation_task is None or self._reconsolidation_task.done())
        ):
            self._reconsolidation_task = asyncio.create_task(
                self._run_reconsolidation(self._sweep_memory_reconsolidation)
            )
        if (
            not self._stopping
            and not live_run_leases
            and self._sweep_memory_semantic_index is not None
            and (self._semantic_index_task is None or self._semantic_index_task.done())
        ):
            self._semantic_index_task = asyncio.create_task(
                self._run_semantic_index(self._sweep_memory_semantic_index)
            )
        return reclaimed

    async def run_forever(self) -> None:
        try:
            while not self._stopping:
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("maintenance worker iteration failed")
                await self._clock.sleep(self._poll_interval)
        finally:
            self.stop()
            if self._reconsolidation_task is not None:
                await asyncio.gather(self._reconsolidation_task, return_exceptions=True)
            if self._semantic_index_task is not None:
                await asyncio.gather(self._semantic_index_task, return_exceptions=True)
