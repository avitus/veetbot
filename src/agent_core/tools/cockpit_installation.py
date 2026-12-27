"""Prepare a widget privately, then install its exact package with one approval."""

import ast
import json
import logging
from dataclasses import replace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from agent_core.application.authorization import require_scope
from agent_core.application.cockpit import (
    saved_layout_revisions,
    screen_names,
    screen_settings_values,
)
from agent_core.application.cockpit_installation import (
    INSTALL_ARGUMENTS,
    INSTALL_SCOPES,
    WidgetScheduleCreation,
    installation_approval,
    installation_key,
    place_widget,
    prepared_installation,
)
from agent_core.application.job_grants import revision_grant_id
from agent_core.application.jobs import _strings, job_commit_message
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalPresentation, ApprovalRequest
from agent_core.domain.cockpit_installation import WidgetInstallation
from agent_core.domain.errors import (
    AgentCoreError,
    ConflictError,
    DatabaseCapacityError,
    NotFoundError,
    RateLimitedError,
)
from agent_core.domain.events import ProcessEvent
from agent_core.domain.jobs import JobGrant, JobProgram
from agent_core.domain.policies import IdempotencyClass, RiskLevel, SideEffectClass, TrustLevel
from agent_core.domain.runs import RunKind
from agent_core.domain.schedules import JobTask
from agent_core.domain.tool_output import content_bytes
from agent_core.domain.tools import (
    ToolExecutionContext,
    ToolFailureKind,
    ToolInvocationStatus,
    ToolResult,
    ToolSpec,
)
from agent_core.ports.cockpit import BuildScreen, WidgetBuildFailedError
from agent_core.tools.cockpit import (
    CockpitToolset,
    CockpitWidgetWriteTool,
    cockpit_evidence,
    offers_widget_writes,
)
from agent_core.tools.cockpit import _failure as cockpit_failure
from agent_core.tools.job_schedules import JobScheduleCreateTool
from agent_core.tools.jobs import JobToolset, _failure, _ok

logger = logging.getLogger(__name__)
_PENDING = "cockpit.install.pending"
_WAITING = {"pending_commit", "committed"}
_RETRY_CONFLICTS = {"layout_changed", "grant_changed"}
INSTALL_TOOL_NAMES = ("cockpit.prepare", "cockpit.install")


class _HostUnavailableError(ValueError):
    """An operator may restore a previously approved host without changing the plan."""


def _spec(name: str, description: str, schema: dict[str, Any], *, prepare: bool) -> ToolSpec:
    """Declare shared scope requirements and the preparation or publication effect."""
    return ToolSpec(
        name=name,
        version="1.0.0",
        description=description,
        input_schema=schema,
        output_schema={"type": "object"},
        side_effect=SideEffectClass.NONE if prepare else SideEffectClass.PUBLICATION,
        risk=RiskLevel.LOW if prepare else RiskLevel.MEDIUM,
        idempotency=IdempotencyClass.READ_ONLY
        if prepare
        else IdempotencyClass.CONDITIONALLY_IDEMPOTENT,
        required_scopes=set(INSTALL_SCOPES),
        timeout_seconds=660,
        maximum_output_bytes=65536,
        allow_parallel=False,
        output_trust=TrustLevel.INTERNAL_TOOL,
    )


class CockpitPrepareTool:
    spec = _spec(
        "cockpit.prepare",
        "Prepare a complete Cockpit widget installation without publishing or asking approval. "
        "Use this instead of separate widget/job writes when creating a widget. Supply widget "
        "files and optionally a Python collector with private access and refresh interval. "
        "Run job.manage trials first with fixtures or existing approved access; preparation "
        "checks packages, privacy, inputs and revisions without new network/model access. "
        "Repair all diagnostics, then pass the successful preparation IDs to cockpit.install "
        "for ONE summarized approval covering publication, private access and scheduling.",
        WidgetInstallation.model_json_schema(),
        prepare=True,
    )

    def __init__(
        self,
        cockpit: CockpitToolset,
        jobs: JobToolset,
        schedule: JobScheduleCreateTool,
        operator_hosts: frozenset[str] | None = None,
        *,
        inline_output_bytes: int = 4096,
    ) -> None:
        """Bind existing publication and scheduling services with operator host limits."""
        self.cockpit = cockpit
        self.jobs = jobs
        self.schedule = schedule
        self.operator_hosts = operator_hosts
        self._inline_bytes = min(inline_output_bytes, self.spec.maximum_output_bytes)

    async def _owner_chat(self, context: ToolExecutionContext) -> None:
        """Require every installation scope and an eligible interactive owner session."""
        for scope in INSTALL_SCOPES:
            require_scope(context.principal, scope)
        async with self.cockpit.uow_factory() as uow:
            session = await uow.sessions.get(context.session_id, context.principal)
        if context.run_kind != "interactive" or not offers_widget_writes(session.metadata):
            raise ValueError("Prepare and install widgets in the owner's interactive chat.")

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
        """Validate a private proposal and return immutable preparation identifiers."""
        try:
            await self._owner_chat(context)
            plan = WidgetInstallation.model_validate(arguments)
            await self._check(plan, context.principal)
            # Keep the receipt inline. The approval still resolves the exact
            # inputs and access from the immutable invocation.
            summary = plan.summary()
            if plan.job is not None:
                del summary["private_access"]["inputs"]
                summary.update(plan.access_receipt())
            receipt = {
                "ready": True,
                "preparation_run_id": str(context.run_id),
                "preparation_id": str(context.invocation_id),
                "summary": summary,
                "next": "Call cockpit.install with these IDs for one final approval.",
            }
            result = _ok(receipt)
            if plan.job is not None and len(content_bytes(result.content)) > self._inline_bytes:
                del summary["private_access"]
                summary["access_details_omitted"] = True
                result = _ok(receipt)
                if len(content_bytes(result.content)) > self._inline_bytes:
                    # At the 1 KiB floor keep the selection evidence and IDs.
                    del summary["public_code"], summary["refresh"]
                    result = _ok(receipt)
            return result
        except WidgetBuildFailedError:
            return cockpit_failure(
                ToolFailureKind.UPSTREAM_ERROR,
                "cockpit.build_unavailable",
                "The builder did not return a verdict.",
                retryable=True,
            )
        except (ValueError, SyntaxError, AgentCoreError) as exc:
            return _failure("cockpit.install_invalid", str(exc))

    async def _check(
        self,
        plan: WidgetInstallation,
        owner: Principal,
        *,
        resuming: bool = False,
    ) -> None:
        """Recheck constraints on every attempt; component services fence resumed revisions."""
        if not resuming:
            head = await self.cockpit.publication.head_revision(owner, plan.slug)
            if (None if head is None else head.id) != plan.expected_revision:
                raise ValueError("The widget changed. Read its head revision and prepare again.")
        values: tuple[str, ...] = ()
        if plan.job is not None:
            job = plan.job
            access = job.access
            values = tuple(_strings(access.inputs))
            JobProgram(job.source, job.manifest.calls)
            ast.parse(job.source)
            if not access.feeds or not access.feeds <= job.manifest.feeds:
                raise ValueError(
                    "A collector schedule needs granted feeds declared by its manifest."
                )
            if self.operator_hosts is not None and not set(access.hosts) <= self.operator_hosts:
                raise _HostUnavailableError(
                    "The proposed hosts are outside the operator's enabled job hosts."
                )
            schema = self.jobs.publication.schema_check
            if schema.schema_violations(job.manifest.input_schema) or schema.violations(
                job.manifest.input_schema, access.inputs
            ):
                raise ValueError("Private inputs must fit the job's self-contained input schema.")
            manifest = json.loads(plan.files.get("widget.json", "{}"))
            feeds = manifest.get("feeds") if isinstance(manifest, dict) else None
            if not isinstance(feeds, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in feeds
            ):
                raise ValueError(
                    "The widget manifest must declare feeds as objects with string IDs."
                )
            declared = {item["id"] for item in feeds}
            if not access.feeds <= declared:
                raise ValueError("The widget must declare the collector's feeds.")
            async with self.cockpit.uow_factory() as uow:
                try:
                    saved = await uow.jobs.get(owner, job.slug)
                except NotFoundError:
                    saved = None
                if (
                    not resuming
                    and (None if saved is None else saved.live_revision_id) != job.expected_revision
                ):
                    raise ValueError("The job changed. Read its live revision and prepare again.")
                if saved is not None and (
                    saved.archived
                    or (
                        not resuming
                        and any(item.state == "pending_commit" for item in saved.revisions.values())
                    )
                ):
                    raise ValueError("The job is archived or has pending publication.")
                names = await screen_names(uow, owner, self.jobs.publication.owner_names)
                settings = list(await screen_settings_values(uow, owner))
                for prior in await uow.jobs.list(owner):
                    for grant in prior.grants.values():
                        settings.extend(_strings(grant.access.inputs))
            diagnostics = await self.jobs.publication.screen.check(
                owner,
                {"main.py": job.source, "job.json": job.manifest.model_dump_json()},
                screen=BuildScreen(
                    names=names,
                    settings_values=(*settings, *values),
                    commit_message=job_commit_message(job.slug, UUID(int=0)),
                ),
            )
            if diagnostics:
                raise ValueError("; ".join(f"{d.rule}: {d.message}" for d in diagnostics))
        build = await self.cockpit.publication.check(
            owner,
            plan.slug,
            plan.files,
            private_values=values,
        )
        if not build.ok:
            raise ValueError("; ".join(f"{d.rule}: {d.message}" for d in build.diagnostics))


class CockpitInstallTool(CockpitPrepareTool):
    spec = _spec(
        "cockpit.install",
        "Install the exact successful cockpit.prepare proposal after ONE summarized approval. "
        "Approval covers publication, dashboard placement, private access and scheduling. "
        "Pending commits continue automatically. Report pending and stop polling. "
        "Use the same IDs to check or retry. Report completion only when complete is true. "
        "Changed code or access needs a new preparation. Collection begins at the next interval.",
        INSTALL_ARGUMENTS,
        prepare=False,
    )

    async def approval_view_in_session(
        self,
        arguments: dict[str, Any],
        **context: Any,
    ) -> ApprovalPresentation:
        """Describe only the successful proposal owned by the current conversation."""
        plan = await prepared_installation(
            self.cockpit.uow_factory,
            context["principal"],
            context["run"].session_id,
            arguments,
        )
        async with self.cockpit.uow_factory() as uow:
            revisions = await saved_layout_revisions(uow, context["principal"])
        return ApprovalPresentation(
            summary=plan.headline(),
            arguments={
                **plan.summary(),
                **arguments,
                "dashboard_placement": True,
                "layout_revisions": revisions,
            },
        )

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
        """Verify exact approval and record its receipt before resuming installation."""
        try:
            await self._owner_chat(context)
            plan = await prepared_installation(
                self.cockpit.uow_factory,
                context.principal,
                context.session_id,
                arguments,
            )
            approval = await installation_approval(
                self.cockpit.uow_factory,
                context.principal,
                context.session_id,
                arguments,
                context.invocation_id,
            )
            if approval is None:
                return _failure(
                    "cockpit.install_approval_required", "Approve this prepared installation first."
                )
            key = installation_key(context.principal, UUID(arguments["preparation_id"]))
            async with self.cockpit.uow_factory() as uow:
                receipt = await uow.process_events.get_by_derivation(key)
            # A receipt reuses approval, never mutable operator or privacy constraints.
            await self._check(plan, context.principal, resuming=receipt is not None)
            if receipt is None:
                async with self.cockpit.uow_factory() as uow:
                    revisions = approval.arguments.get("layout_revisions")
                    if not isinstance(revisions, dict):
                        revisions = await saved_layout_revisions(uow, context.principal)
                    await uow.process_events.append(
                        ProcessEvent(
                            id=self.jobs.publication.ids.new_id(),
                            event_type="cockpit.install.authorized",
                            actor_type="cockpit",
                            actor_id=context.principal.principal_id,
                            derivation_key=key,
                            payload={
                                "approval_id": str(approval.id),
                                "layout_revisions": revisions,
                            },
                            created_at=self.cockpit.clock.now(),
                        )
                    )
            await context.mark_effect_sent()
            # Persist the retry reference before attempting any component. A saturated
            # database may not be able to accept a handoff in the exception handler.
            await self._enqueue(
                context.principal,
                key + ":attempt:" + str(context.invocation_id),
                approval,
                arguments,
                stage="foreground",
                run_id=str(context.run_id),
                invocation_id=str(context.invocation_id),
            )
            try:
                return await self._install(plan, context.principal, key, approval, arguments)
            except ConflictError as error:
                if error.reason not in _RETRY_CONFLICTS:
                    raise
            except (DatabaseCapacityError, RateLimitedError, WidgetBuildFailedError):
                pass
            return _ok(
                {
                    "state": "retry_pending",
                    "stage": "foreground",
                    "complete": False,
                    "automatic_resume": True,
                }
            )
        except DatabaseCapacityError:
            return cockpit_failure(
                ToolFailureKind.UPSTREAM_ERROR,
                "cockpit.install_unavailable",
                "The installation could not start. Retry the same preparation IDs.",
                retryable=True,
            )
        except WidgetBuildFailedError:
            return cockpit_failure(
                ToolFailureKind.UPSTREAM_ERROR,
                "cockpit.build_unavailable",
                "The builder did not return a verdict.",
                retryable=True,
            )
        except (ValueError, KeyError, AgentCoreError) as exc:
            return _failure("cockpit.install_invalid", str(exc))

    async def _install(
        self,
        plan: WidgetInstallation,
        owner: Principal,
        key: str,
        approval: ApprovalRequest,
        arguments: dict[str, Any],
        *,
        background: bool = False,
    ) -> ToolResult:
        """Publish approved components idempotently, then schedule the live collector."""

        def continuation(stage: str, slug: str, revision_id: UUID) -> ProcessEvent:
            return self._pending_event(
                owner,
                key + ":pending:" + stage,
                approval,
                arguments,
                stage=stage,
                slug=slug,
                revision_id=str(revision_id),
            )

        approval_id = approval.id
        task: dict[str, Any] | None = None
        collector: tuple[str, UUID] | None = None
        if plan.job is not None:
            job = plan.job
            publication = self.jobs.publication
            revision = await publication.write(
                principal=owner,
                slug=job.slug,
                source=job.source,
                manifest=job.manifest,
                expected_revision=job.expected_revision,
                request_key=key + ":job",
                private_inputs=job.access.inputs,
                continuation=lambda revision_id: continuation("job", job.slug, revision_id),
            )
            if revision.state == "pending_commit" and not background:
                await publication.flush(owner)
            async with self.cockpit.uow_factory() as uow:
                saved = await uow.jobs.get(owner, job.slug)
                revision = saved.revisions[str(revision.id)]
                job_ready = (
                    revision.state == "live"
                    and saved.live_revision_id == revision.id
                    and not saved.archived
                )
                grant_id = revision_grant_id(approval_id, revision.id)
                if job_ready and str(grant_id) not in saved.grants:
                    grant = JobGrant(
                        id=grant_id,
                        access=job.access,
                        approval_id=approval_id,
                        created_at=self.cockpit.clock.now(),
                    )
                    try:
                        await uow.jobs.put(
                            saved.model_copy(
                                update={
                                    "version": saved.version + 1,
                                    "grants": {**saved.grants, str(grant_id): grant},
                                }
                            ),
                            expected_version=saved.version,
                        )
                    except ConflictError as error:
                        if error.reason != "job_changed":
                            raise
                        # The same store conflict during publication is terminal.
                        raise ConflictError("Reload this grant.", reason="grant_changed") from error
            if not job_ready:
                return await self._incomplete(
                    owner, key, approval, arguments, "job", job.slug, revision.id, revision.state
                )
            collector = (job.slug, revision.id)
            task = {
                "kind": "job",
                "slug": job.slug,
                "revision_id": str(revision.id),
                "grant_id": str(grant_id),
            }
        publication_key = key + ":widget"
        widgets = self.cockpit.publication
        replay = await widgets.replayed(owner, publication_key)
        if replay is None:
            accepted = await widgets.write(
                owner,
                plan.slug,
                plan.files,
                expected_revision=plan.expected_revision,
                origin_run_id=approval.run_id,
                request_key=publication_key,
                collector=collector,
                continuation=lambda revision_id: continuation("widget", plan.slug, revision_id),
            )
            widget_id = accepted.id
        else:
            widget_id = replay.revision_id
        # Do not spend the interactive deadline polling a separate worker.
        tools = replace(self.cockpit, commit_wait_seconds=0)
        result = await CockpitWidgetWriteTool(tools).publication_outcome(
            owner, widget_id, "create" if plan.expected_revision is None else "update"
        )
        assert result.structured is not None
        state = result.structured["state"]
        if state != "live":
            return await self._incomplete(
                owner,
                key,
                approval,
                arguments,
                "widget",
                plan.slug,
                widget_id,
                state,
                result.structured,
            )
        scheduled: ToolResult | None = None

        async def ensure_refresh(creation: WidgetScheduleCreation) -> tuple[UUID, JobTask] | None:
            nonlocal scheduled
            assert task is not None
            assert plan.job is not None
            scheduled = await self.schedule.create_job(
                {
                    "title": plan.job.manifest.title,
                    "instruction": "Refresh the approved widget feed.",
                    "cadence": {
                        "kind": "INTERVAL",
                        "every_minutes": plan.job.every_minutes,
                        "timezone": "UTC",
                    },
                    "task": task,
                },
                owner,
                key + ":schedule",
                installation=creation,
            )
            if (
                not scheduled.ok
                or not scheduled.structured
                or scheduled.structured.get("state") != "ACTIVE"
            ):
                return None
            return UUID(scheduled.structured["schedule_id"]), JobTask.model_validate(task)

        placement = await place_widget(
            self.cockpit.uow_factory,
            owner,
            plan,
            widget_id,
            key,
            self.cockpit.clock.now(),
            approved=approval.arguments.get("dashboard_placement") is True,
            collector=collector,
            ensure_refresh=ensure_refresh if task is not None else None,
        )
        body: dict[str, Any] = {
            "widget": result.structured,
            "placement": placement,
            "complete": True,
        }
        if set(placement.values()) - {"automatic", "placed"}:
            body.update(
                complete=False,
                stage="placement",
                next="Ask which tile to remove before changing a full layout."
                if "full" in placement.values()
                else "Use cockpit.configure for requested layout changes.",
            )
        if scheduled is not None:
            if not scheduled.ok:
                return scheduled
            body["schedule"] = scheduled.structured
            if not scheduled.structured or scheduled.structured.get("state") != "ACTIVE":
                body.update(complete=False, stage="schedule")
        result = _ok(body)
        result.evidence_key = cockpit_evidence(
            ["live", str(widget_id), placement, (body.get("schedule") or {}).get("state")]
        )
        return result

    async def _incomplete(
        self,
        owner: Principal,
        key: str,
        approval: ApprovalRequest,
        arguments: dict[str, Any],
        stage: str,
        slug: str,
        revision_id: UUID,
        state: str,
        widget: dict[str, Any] | None = None,
    ) -> ToolResult:
        """Hand only pending revisions to maintenance. Never replay historical receipts."""
        waiting = state in _WAITING
        if waiting:
            await self._enqueue(
                owner,
                key + ":pending:" + stage,
                approval,
                arguments,
                stage=stage,
                slug=slug,
                revision_id=str(revision_id),
            )
        result = _ok(
            {
                **(widget or {}),
                "stage": stage,
                "state": state,
                "complete": False,
                "automatic_resume": waiting,
            }
        )
        result.evidence_key = cockpit_evidence([stage, str(revision_id), state])
        return result

    async def _enqueue(
        self,
        owner: Principal,
        marker: str,
        approval: ApprovalRequest,
        arguments: dict[str, Any],
        **references: str,
    ) -> None:
        async with self.cockpit.uow_factory() as uow:
            await uow.process_events.append(
                self._pending_event(owner, marker, approval, arguments, **references)
            )

    def _pending_event(
        self,
        owner: Principal,
        marker: str,
        approval: ApprovalRequest,
        arguments: dict[str, Any],
        **references: str,
    ) -> ProcessEvent:
        """Persist only private references, never component contents or access values."""
        return ProcessEvent(
            id=uuid5(NAMESPACE_URL, marker),
            event_type=_PENDING,
            actor_type="cockpit",
            actor_id=owner.principal_id,
            derivation_key=marker,
            payload={
                "tenant_id": owner.tenant_id,
                "principal_id": owner.principal_id,
                "session_id": str(approval.session_id),
                "approval_id": str(approval.id),
                "arguments": arguments,
                **references,
            },
            created_at=self.cockpit.clock.now(),
        )

    async def resume_pending(self, owner: Principal) -> int:
        """Drain durable handoffs only after their exact outbox revision settles."""
        async with self.cockpit.uow_factory() as uow:
            pending = await uow.process_events.unfinished(owner, _PENDING)
        # Use the same unfinished set for the whole sweep, independent of
        # whether a stage sorts before its foreground attempt.
        open_keys = frozenset(entry.derivation_key for entry in pending)
        count = 0
        for entry in pending:
            try:
                outcome = await self._resume(owner, entry, open_keys)
            except (
                _HostUnavailableError,
                WidgetBuildFailedError,
                RateLimitedError,
                DatabaseCapacityError,
            ):
                continue
            except ConflictError as error:
                # A competing grant can change the record version without replacing
                # the approved revision. The next pass reloads and fences both.
                if error.reason in _RETRY_CONFLICTS:
                    continue
                outcome = "conflict"
            except (ValueError, KeyError, AgentCoreError):
                outcome = "blocked"
            except Exception as error:
                # One unavailable dependency must not block unrelated publications.
                logger.error("cockpit_install_retry", extra={"error_class": type(error).__name__})
                continue
            if outcome is None:
                continue
            marker = entry.derivation_key + ":finished"
            async with self.cockpit.uow_factory() as uow:
                await uow.process_events.append(
                    ProcessEvent(
                        id=uuid5(NAMESPACE_URL, marker),
                        event_type="cockpit.install.attempt_closed"
                        if outcome == "settled"
                        else "cockpit.install.finished",
                        actor_type="cockpit",
                        actor_id=owner.principal_id,
                        derivation_key=marker,
                        payload={"outcome": outcome},
                        created_at=self.cockpit.clock.now(),
                    )
                )
            if outcome != "settled":
                count += 1
        return count

    async def _resume(
        self, owner: Principal, entry: ProcessEvent, open_keys: frozenset[str]
    ) -> str | None:
        """Reauthorize against the original session, proposal and current operator limits."""
        payload = entry.payload
        session_id = UUID(payload["session_id"])
        arguments = payload["arguments"]
        key = installation_key(owner, UUID(arguments["preparation_id"]))
        async with self.cockpit.uow_factory() as uow:
            committed = await uow.process_events.get_by_derivation(key + ":installed")
            # Once a component is accepted, its atomic handoff owns recovery
            # even if the interactive worker never returns a tool result.
            if (
                payload["stage"] == "job"
                and await uow.process_events.get_by_derivation(key + ":pending:widget") is not None
            ):
                return "settled"
            if payload["stage"] == "foreground":
                # A finished stage is historical. A later explicit retry has
                # its own invocation and must survive transient failures.
                if key + ":pending:widget" in open_keys or key + ":pending:job" in open_keys:
                    return "settled"
                # Before acceptance only an explicit retry can start work.
                calls = await uow.invocations.list_for_run(UUID(payload["run_id"]), owner)
                call = next(
                    (item for item in calls if str(item.id) == payload["invocation_id"]), None
                )
                if call and call.status is ToolInvocationStatus.RUNNING:
                    return None
                if (
                    not call
                    or call.session_id != session_id
                    or call.tool_name != "cockpit.install"
                    or call.status is not ToolInvocationStatus.SUCCEEDED
                    or (call.structured_result or {}).get("state") != "retry_pending"
                ):
                    return "settled"
                if committed is not None:
                    return str(committed.payload["outcome"])
            else:
                if committed is not None:
                    return str(committed.payload["outcome"])
                revision_id = UUID(payload["revision_id"])
                if payload["stage"] == "job":
                    job = await uow.jobs.get(owner, payload["slug"])
                    state = job.revisions[str(revision_id)].state
                    if state == "live" and (job.archived or job.live_revision_id != revision_id):
                        return "conflict"
                else:
                    state = (await uow.cockpit_widgets.get_revision(owner, revision_id)).state
                if state in _WAITING:
                    return None
                if state != "live":
                    return state
        for scope in INSTALL_SCOPES:
            require_scope(owner, scope)
        approval = await installation_approval(
            self.cockpit.uow_factory, owner, session_id, arguments
        )
        if approval is None or str(approval.id) != payload["approval_id"]:
            return "blocked"
        async with self.cockpit.uow_factory() as uow:
            session = await uow.sessions.get(session_id, owner)
            run = await uow.runs.get(approval.run_id, owner)
        if (
            run.kind is not RunKind.INTERACTIVE
            or run.session_id != session_id
            or not offers_widget_writes(session.metadata)
        ):
            return "blocked"
        plan = await prepared_installation(self.cockpit.uow_factory, owner, session_id, arguments)
        await self._check(plan, owner, resuming=True)
        result = await self._install(plan, owner, key, approval, arguments, background=True)
        if not result.ok or not result.structured:
            return "blocked"
        if result.structured.get("automatic_resume"):
            return "advanced"
        return "complete" if result.structured.get("complete") else "incomplete"
