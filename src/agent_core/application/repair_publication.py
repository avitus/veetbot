"""Owner-authorized GitHub delivery of the exact tested incident draft."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid5

from agent_core.application.cockpit import screen_names, screen_settings_values
from agent_core.application.code_drafts import CodeDrafts
from agent_core.domain.agents import Principal
from agent_core.domain.code import CodeDraft, RepairProof, draft_digest, repair_commit_message
from agent_core.domain.errors import ConflictError
from agent_core.domain.events import ProcessEvent
from agent_core.ports.cockpit import WidgetRepositoryUnavailableError
from agent_core.ports.code import (
    CodeScreen,
    RepairPreflightUnavailableError,
    RepairWriteUnconfirmedError,
)
from agent_core.ports.determinism import Clock
from agent_core.ports.persistence import UnitOfWorkFactory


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
        push: Callable[[CodeDraft, RepairProof, Callable[[], Awaitable[None]]], Awaitable[str]],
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

    async def publish(self, draft: CodeDraft, read_only: bool = False) -> str:
        if (
            draft.tenant_id != self.owner.tenant_id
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
            source_path = str(receipt.get("location", "")).rpartition(":")[0]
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
            intent_key = f"ops.repair.publication.attempt:{case}:{draft_digest(draft)}"
            attempted = await uow.process_events.get_by_derivation(intent_key)
        if attempted is not None:
            try:
                landed = await self.reconcile(draft, proof)
            except ConflictError as error:
                raise RepairWriteUnconfirmedError(
                    "The attempted write could not be confirmed."
                ) from error
            if landed is not None:
                return landed
            if read_only:
                raise RepairWriteUnconfirmedError("The attempted write is not visible yet.")
        if read_only:
            raise RepairPreflightUnavailableError("There was no ref dispatch to reconcile.")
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
        findings = await self.screen.screen(
            tenant_id=draft.tenant_id,
            run_id=case,
            lease_epoch=0,
            added_lines=added,
            commit_message=repair_commit_message(draft, proof, source_path),
            names=names,
            settings_values=values,
        )
        if findings:
            if attempted is not None:
                raise RepairWriteUnconfirmedError("Further writes failed the privacy screen.")
            raise ConflictError("The publication screen refused the repair.")
        dispatched = attempted is not None

        async def record_dispatch() -> None:
            nonlocal dispatched
            if dispatched:
                return
            async with self.uow_factory() as uow:
                await uow.process_events.append(
                    ProcessEvent(
                        id=uuid5(draft.id, intent_key),
                        event_type="ops.repair.publication.attempt",
                        created_at=self.clock.now(),
                        derivation_key=intent_key,
                        actor_type="operator",
                        actor_id=draft.principal_id,
                        payload={
                            "tenant_id": draft.tenant_id,
                            "principal_id": draft.principal_id,
                            "case_id": str(case),
                            "digest": draft_digest(draft),
                        },
                    )
                )
            dispatched = True

        try:
            return await self.push(draft, proof, record_dispatch)
        except WidgetRepositoryUnavailableError as error:
            if not dispatched:
                raise RepairPreflightUnavailableError(
                    "GitHub preparation was unavailable."
                ) from error
            raise
