"""Bind a complete widget installation to one immutable preparation (ADR-0270)."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from agent_core.application.cockpit import _commit_key, current_collector
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalRequest, ApprovalStatus
from agent_core.domain.canonical import canonical_json
from agent_core.domain.cockpit import (
    CockpitEventKind,
    DeviceClass,
    Layout,
    Placement,
    TileSize,
    WidgetState,
    placement_state,
)
from agent_core.domain.cockpit_installation import WidgetInstallation
from agent_core.domain.errors import NotFoundError
from agent_core.domain.events import ProcessEvent
from agent_core.domain.policies import (
    AuthorizationTurn,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run, RunKind
from agent_core.domain.schedules import JobTask, ScheduleState
from agent_core.domain.tools import ToolInvocation, ToolInvocationStatus
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory

INSTALL_SCOPES = frozenset({"cockpit.write", "jobs.write", "jobs.run", "schedule.write"})
INSTALL_ARGUMENTS = {
    "type": "object",
    "properties": {
        "preparation_run_id": {"type": "string", "format": "uuid"},
        "preparation_id": {"type": "string", "format": "uuid"},
    },
    "required": ["preparation_run_id", "preparation_id"],
    "additionalProperties": False,
}


def installation_key(principal: Principal, preparation_id: UUID) -> str:
    """Namespace a preparation receipt and its effects by the owning principal."""
    return f"cockpit.install:{principal.tenant_id}:{principal.principal_id}:{preparation_id}"


def ready_proposal(item: ToolInvocation, session_id: UUID) -> WidgetInstallation | None:
    """Inspection and installation recognize the same private receipts."""
    if (
        item.session_id != session_id
        or item.tool_name != "cockpit.prepare"
        or item.status is not ToolInvocationStatus.SUCCEEDED
        or item.structured_result is None
        or item.structured_result.get("ready") is not True
        or item.normalized_arguments is None
    ):
        return None
    return WidgetInstallation.model_validate(item.normalized_arguments)


async def prepared_installation(
    factory: UnitOfWorkFactory, principal: Principal, session_id: UUID, arguments: dict[str, Any]
) -> WidgetInstallation:
    """Resolve only a successful preparation from this owner's current conversation."""
    preparation_id = UUID(arguments["preparation_id"])
    async with factory() as uow:
        run = await uow.runs.get(UUID(arguments["preparation_run_id"]), principal)
        if run.session_id != session_id:
            raise ValueError("Prepare the installation in this conversation.")
        invocations = await uow.invocations.list_for_run(run.id, principal)
    for item in invocations:
        if item.id == preparation_id:
            plan = ready_proposal(item, session_id)
            if plan is not None:
                return plan
    raise ValueError("Select a successful cockpit.prepare result before installing.")


async def installation_approval(
    factory: UnitOfWorkFactory,
    principal: Principal,
    session_id: UUID,
    arguments: dict[str, Any],
    invocation_id: UUID | None = None,
) -> ApprovalRequest | None:
    """Match either the current approval or the durable receipt for this exact proposal."""
    digest = sha256(canonical_json(arguments).encode("utf-8")).hexdigest()
    async with factory() as uow:
        approval = (
            None if invocation_id is None else await uow.approvals.get_by_action(invocation_id)
        )
        if approval is None:
            receipt = await uow.process_events.get_by_derivation(
                installation_key(principal, UUID(arguments["preparation_id"]))
            )
            if receipt is not None:
                approval = await uow.approvals.get(UUID(receipt.payload["approval_id"]), principal)
    if (
        approval is not None
        and approval.status is ApprovalStatus.APPROVED
        and approval.tenant_id == principal.tenant_id
        and approval.principal_id == principal.principal_id
        and approval.session_id == session_id
        and approval.tool_name == "cockpit.install"
        and approval.normalized_arguments_hash == digest
    ):
        return approval
    return None


def _automatic_layout_key(layout: Layout) -> str:
    identity = [
        layout.tenant_id,
        layout.principal_id,
        layout.device_class.value,
        layout.revision,
        layout.updated_at.astimezone(UTC).isoformat(),
    ]
    return "cockpit.layout.automatic:" + str(uuid5(NAMESPACE_URL, canonical_json(identity)))


async def require_active_widget(
    uow: RepositoryUnitOfWork, owner: Principal, slug: str, revision_id: UUID
) -> None:
    """Keep the approved widget current until placement or schedule creation commits."""
    widget = await uow.cockpit_widgets.get_widget(owner, slug, lock=True)
    if (
        widget.state is not WidgetState.ACTIVE
        or widget.live_revision_id != revision_id
        or await uow.cockpit_outbox.removal_queued(owner, slug)
    ):
        raise ValueError("The approved widget is no longer the active revision.")


@dataclass(slots=True)
class WidgetScheduleCreation:
    """Share the placement transaction. Notify the worker only after it commits."""

    uow: RepositoryUnitOfWork
    slug: str
    revision_id: UUID
    wake: Callable[[], Awaitable[None]] | None = None


async def place_widget(
    factory: UnitOfWorkFactory,
    owner: Principal,
    plan: WidgetInstallation,
    revision_id: UUID,
    key: str,
    now: datetime,
    *,
    approved: bool,
    collector: tuple[str, UUID] | None = None,
    ensure_refresh: Callable[[WidgetScheduleCreation], Awaitable[tuple[UUID, JobTask] | None]]
    | None = None,
) -> dict[str, str]:
    """Commit the first refresh and the placement decision in one transaction."""
    creation = None
    marker = key + ":placed"
    status: dict[str, str] = {}
    async with factory() as uow:
        widgets = uow.cockpit_widgets
        await require_active_widget(uow, owner, plan.slug, revision_id)
        if collector is not None and not await current_collector(uow, owner, collector):
            raise ValueError("The approved collector is no longer current.")
        refresh = None
        if collector is not None:
            if ensure_refresh is None:
                raise ValueError("The approved collector requires a refresh schedule.")
            creation = WidgetScheduleCreation(uow, plan.slug, revision_id)
            refresh = await ensure_refresh(creation)
            if refresh is None:
                approved = False
        if refresh is not None:
            schedule_id, expected = refresh
            schedule = await uow.schedules.lock(schedule_id, owner)
            pinned = await uow.schedules.get_revision(schedule_id, schedule.current_revision, owner)
            if schedule.state is not ScheduleState.ACTIVE or pinned.task != expected:
                raise ValueError("The owner changed the approved refresh before placement.")
        first = approved and await uow.process_events.get_by_derivation(marker) is None
        sizes = json.loads(plan.files["widget.json"]).get("sizes", [])
        activation = await uow.process_events.get_by_derivation(_commit_key(owner, revision_id))
        baseline = activation.payload.get("layout_revisions") if activation else None
        if not isinstance(baseline, dict):
            baseline = {}
        known = all(type(baseline.get(device.value)) is int for device in DeviceClass)
        if first:
            # Activation can already include an owner save made during publication.
            # Prefer the approval snapshot even when activation knows every device.
            receipt = await uow.process_events.get_by_derivation(key)
            earlier = receipt.payload.get("layout_revisions") if receipt else None
            if isinstance(earlier, dict):
                baseline = {**baseline, **earlier}
        changes: list[Layout] = []
        manual_revision: dict[DeviceClass, int] = {}
        for device in DeviceClass:
            layout = await widgets.get_layout(owner, device)
            current = placement_state(layout, plan.slug, sizes)
            status[device.value] = current
            if not first or layout is None or current in {"placed", "full"}:
                continue
            if current == "hidden" and plan.expected_revision is not None:
                continue
            # Carry the last non-installation revision through consecutive automatic
            # placements. Another install is not an owner decision to hide this tile.
            prior = await uow.process_events.get_by_derivation(_automatic_layout_key(layout))
            manual_revision[device] = prior.payload["base_revision"] if prior else layout.revision
            bound = baseline.get(device.value)
            if type(bound) is not int or manual_revision[device] > bound:
                continue
            if not sizes:
                raise ValueError("The widget has no supported dashboard size.")
            tile = Placement(slug=plan.slug, size=TileSize(sizes[0]))
            tiles = [tile if old.slug == plan.slug else old for old in layout.placements]
            if current == "hidden":
                tiles.append(tile)
            changes.append(
                Layout(
                    tenant_id=owner.tenant_id,
                    principal_id=owner.principal_id,
                    device_class=device,
                    placements=tuple(tiles),
                    revision=layout.revision + 1,
                    updated_at=now,
                )
            )
            status[device.value] = "placed"
        for change in changes:
            stored = await widgets.put_layout(change, expected_revision=change.revision - 1)
            layout_key = _automatic_layout_key(stored)
            await uow.process_events.append(
                ProcessEvent(
                    id=uuid5(NAMESPACE_URL, layout_key),
                    event_type="cockpit.layout.automatic",
                    actor_type="cockpit",
                    actor_id=owner.principal_id,
                    derivation_key=layout_key,
                    payload={"base_revision": manual_revision[change.device_class]},
                    created_at=now,
                )
            )
            await uow.cockpit_events.append(
                owner,
                kind=CockpitEventKind.LAYOUT_UPDATED,
                subject=change.device_class.value,
                occurred_at=now,
            )
        if first and known:
            await uow.process_events.append(
                ProcessEvent(
                    id=uuid5(NAMESPACE_URL, marker),
                    event_type="cockpit.install.placed",
                    actor_type="cockpit",
                    actor_id=owner.principal_id,
                    derivation_key=marker,
                    payload={"revision_id": str(revision_id)},
                    created_at=now,
                )
            )
        final = key + ":installed"
        if (
            collector is None or refresh is not None
        ) and not await uow.process_events.get_by_derivation(final):
            # A crash before the maintenance acknowledgement must not reclassify
            # a committed installation after an unrelated later owner edit.
            await uow.process_events.append(
                ProcessEvent(
                    id=uuid5(NAMESPACE_URL, final),
                    event_type="cockpit.install.committed",
                    actor_type="cockpit",
                    actor_id=owner.principal_id,
                    derivation_key=final,
                    payload={
                        "revision_id": str(revision_id),
                        "schedule_id": str(refresh[0]) if refresh is not None else None,
                        "outcome": "incomplete"
                        if set(status.values()) - {"automatic", "placed"}
                        else "complete",
                    },
                    created_at=now,
                )
            )
    if creation is not None and creation.wake is not None:
        await creation.wake()
    return status


class WidgetInstallationAuthorizer:
    def __init__(self, factory: UnitOfWorkFactory) -> None:
        """Use the same persistence boundary as preparation and approval records."""
        self.factory = factory

    async def authorize(
        self,
        *,
        action: ProposedAction,
        decision: PolicyDecision,
        principal: Principal,
        run: Run,
        agent_version: str,
        action_deadline: datetime,
        turn: AuthorizationTurn | None = None,
    ) -> StandingAuthorization:
        """Resume only the exact already-approved installation; never override a denial."""
        refused = StandingAuthorization(allowed=False, reason_code="cockpit.install.not_covered")
        if (
            action.name != "cockpit.install"
            or decision.decision is not PolicyDecisionType.REQUIRE_APPROVAL
            or run.kind is not RunKind.INTERACTIVE
            or turn is None
            or turn.newest_user_trust is not TrustLevel.USER
        ):
            return refused
        try:
            await prepared_installation(self.factory, principal, run.session_id, action.arguments)
            approval = await installation_approval(
                self.factory, principal, run.session_id, action.arguments
            )
        except (ValueError, KeyError, NotFoundError):
            return refused
        if approval is None:
            return refused
        return StandingAuthorization(
            allowed=True,
            reason_code="cockpit.install.authorized",
            authorization_kind="widget_installation",
            authorization_ref=str(approval.id),
        )
