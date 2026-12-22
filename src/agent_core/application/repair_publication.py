"""Owner-authorized GitHub delivery of the exact tested incident draft."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid5

from agent_core.application.cockpit import screen_names, screen_settings_values
from agent_core.application.code_drafts import CodeDrafts
from agent_core.domain.agents import Principal
from agent_core.domain.code import (
    CodeDraft,
    RepairProof,
    draft_digest,
    repair_commit_message,
    repair_object_upload_key,
)
from agent_core.domain.errors import ConflictError
from agent_core.domain.events import ProcessEvent
from agent_core.ports.cockpit import WidgetRepositoryUnavailableError
from agent_core.ports.code import (
    CodeScreen,
    CodeScreenUnavailableError,
    RepairPreflightUnavailableError,
    RepairRefRejectedError,
    RepairWriteUnconfirmedError,
)
from agent_core.ports.determinism import Clock
from agent_core.ports.persistence import UnitOfWorkFactory

logger = logging.getLogger(__name__)


class RepairBranchPublication:
    def __init__(
        self,
        *,
        owner: Principal,
        uow_factory: UnitOfWorkFactory,
        release: str | None,
        drafts: CodeDrafts,
        screen: CodeScreen,
        owner_names: tuple[str, ...],
        clock: Clock,
        reconcile: Callable[[CodeDraft, RepairProof], Awaitable[str | None]],
        push: Callable[
            [CodeDraft, RepairProof, Callable[[str | None], Awaitable[None]]], Awaitable[str]
        ],
    ) -> None:
        self.owner = owner
        self.uow_factory = uow_factory
        self.release = release
        self.drafts = drafts
        self.screen = screen
        self.owner_names = owner_names
        self.push = push
        self.reconcile = reconcile
        self.clock = clock
        self._pending_rejections: dict[str, ProcessEvent] = {}

    async def flush_rejections(self) -> None:
        """Retain an observed denial until its idempotent database transaction commits."""
        for key, event in tuple(self._pending_rejections.items()):
            try:
                async with self.uow_factory() as uow:
                    await uow.process_events.append(event)
            except Exception as error:
                logger.warning(
                    "repair_rejection_receipt_deferred",
                    extra={
                        "case_id": event.payload["case_id"],
                        "error_type": type(error).__name__,
                    },
                )
                return
            self._pending_rejections.pop(key, None)

    async def publish(
        self,
        draft: CodeDraft,
        on_version_change: Callable[[CodeDraft], None] | None = None,
    ) -> str:
        proposal = draft.proposal
        if (
            proposal is None
            or draft.tenant_id != self.owner.tenant_id
            or draft.principal_id != self.owner.principal_id
            or not draft.slug.startswith("repair-")
        ):
            raise ConflictError("Invalid repair owner or slug.")
        try:
            case = UUID(hex=draft.slug.removeprefix("repair-"))
        except ValueError as exc:
            raise ConflictError("Invalid repair case.") from exc
        async with self.uow_factory() as uow:
            event = await uow.process_events.get_by_derivation(f"ops.repair.result:{case}")
            receipt = event.payload if event and event.event_type == "ops.repair.finished" else {}
            test_path = f"tests/unit/test_incident_{case.hex}.py"
            test = draft.files.get(test_path)
            source_path = (
                receipt.get("repair_path") or str(receipt.get("location", "")).rpartition(":")[0]
            )
            if (
                not test
                or receipt.get("status") != "ready_for_review"
                or receipt.get("tenant_id") != draft.tenant_id
                or receipt.get("principal_id") != draft.principal_id
                or receipt.get("case_id") != str(case)
                or receipt.get("slug") != draft.slug
                or receipt.get("release_id") != draft.base_release
                or receipt.get("digest") != draft_digest(draft)
                or receipt.get("test_sha256") != hashlib.sha256(test.encode()).hexdigest()
                or not receipt.get("controls")
                or receipt.get("controls_passed", 0) <= 0
                or set(draft.files) != {test_path, f"src/{source_path}"}
            ):
                raise ConflictError("The draft does not match a verified repair receipt.")
            proof = RepairProof(
                case_id=case,
                regression_sha256=receipt["test_sha256"],
                controls=receipt["controls"],
                controls_passed=receipt["controls_passed"],
            )
            dispatch = proposal.reserved_ref
            outstanding = (
                dispatch is not None
                and await uow.process_events.get_by_derivation(
                    f"ops.repair.ref_rejected:{draft.id}:{dispatch[0]}"
                )
                is None
            )
        if dispatch is not None and not outstanding:
            # Clear this conclusively rejected grant before preparing a fresh request.
            raise RepairRefRejectedError("GitHub rejected the earlier ref request.")
        if outstanding:
            try:
                landed = await self.reconcile(draft, proof)
            except (ConflictError, WidgetRepositoryUnavailableError) as error:
                raise RepairWriteUnconfirmedError(
                    "The attempted write could not be confirmed."
                ) from error
            if landed is not None:
                return landed
            raise RepairWriteUnconfirmedError("The attempted write is not visible yet.")
        async with self.uow_factory() as uow:
            names = await screen_names(uow, self.owner, self.owner_names)
            values = await screen_settings_values(uow, self.owner)
        # The receipt still binds the original tested release after a rollout.
        # With no local copy of that base, screen all outgoing file contents.
        added = (
            await self.drafts.added_lines(draft)
            if self.release == draft.base_release
            else {p: content for p, content in draft.files.items() if content is not None}
        )
        try:
            findings = await self.screen.screen(
                tenant_id=draft.tenant_id,
                run_id=case,
                lease_epoch=0,
                added_lines=added,
                commit_message=repair_commit_message(draft, proof, source_path),
                names=names,
                settings_values=values,
            )
        except CodeScreenUnavailableError as error:
            raise RepairPreflightUnavailableError(
                "The publication screen is unavailable."
            ) from error
        if findings:
            raise ConflictError("The publication screen refused the repair.")

        current = draft
        reserved: CodeDraft | None = None

        async def authorize(sha: str | None) -> None:
            """Fence the content transfer first and the specific ref mutation separately."""
            nonlocal current, reserved
            if self._pending_rejections:
                raise RepairPreflightUnavailableError(
                    "A previous rejection is awaiting persistence."
                )
            version = current.version + 1
            now = self.clock.now()
            progress = (
                proposal
                if sha is None
                else proposal.model_copy(update={"last_error": f"ref_dispatched:{version}:{sha}"})
            )
            guarded = current.model_copy(
                update={"version": version, "updated_at": now, "proposal": progress}
            )
            async with self.uow_factory() as uow:
                await uow.code_drafts.put(guarded, expected_version=current.version)
                if sha is None:
                    key = repair_object_upload_key(draft)
                    await uow.process_events.append(
                        ProcessEvent(
                            id=uuid5(draft.id, key),
                            event_type="ops.repair.objects_authorized",
                            created_at=now,
                            derivation_key=key,
                            actor_type="operator",
                            actor_id=draft.principal_id,
                            payload={
                                "case_id": str(case),
                                "tenant_id": draft.tenant_id,
                                "principal_id": draft.principal_id,
                                "digest": draft_digest(draft),
                            },
                        )
                    )
            current = guarded
            if sha is not None:
                reserved = guarded
            if on_version_change is not None:
                on_version_change(guarded)

        try:
            return await self.push(draft, proof, authorize)
        except RepairRefRejectedError:
            if reserved is None:
                raise
            key = f"ops.repair.ref_rejected:{draft.id}:{reserved.version}"
            self._pending_rejections[key] = ProcessEvent(
                id=uuid5(draft.id, key),
                event_type="ops.repair.ref_rejected",
                created_at=self.clock.now(),
                derivation_key=key,
                actor_type="operator",
                actor_id=draft.principal_id,
                payload={"case_id": str(case), "dispatch_version": reserved.version},
            )
            await self.flush_rejections()
            raise
        except WidgetRepositoryUnavailableError as error:
            if reserved is None:
                raise RepairPreflightUnavailableError(
                    "GitHub preparation was unavailable."
                ) from error
            raise RepairWriteUnconfirmedError(
                "The ref request has no confirmed outcome."
            ) from error
