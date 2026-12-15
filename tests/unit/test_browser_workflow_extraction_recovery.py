"""Reviewed stale extraction recovery is explicit, fresh, bounded and read-only."""

from datetime import timedelta
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

import agent_core.bootstrap as bootstrap
import agent_core.runtime.browser_workflows as workflows
from agent_core.config import load_config_document, load_settings
from agent_core.domain.browser import BrowserObservation, BrowserProviderError
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_workflows import BrowserWorkflowRecipe
from agent_core.domain.messages import FakeModelScript, ScriptedTurn, ToolCallItem
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority
from tests.unit.test_browser_workflow_row_branches import RowProvider, row_branch_catalog
from tests.unit.test_config import base_environment


def recovery_catalog() -> dict[str, Any]:
    catalog = row_branch_catalog()
    catalog["recipes"][0]["steps"][1]["retry_stale"] = True
    return catalog


def test_retry_stale_is_opt_in_and_binds_the_definition() -> None:
    document = recovery_catalog()["recipes"][0]
    enabled = workflows._definition(BrowserWorkflowRecipe.model_validate(document))
    document["steps"][1]["retry_stale"] = False
    disabled = workflows._definition(BrowserWorkflowRecipe.model_validate(document))
    del document["steps"][1]["retry_stale"]
    assert workflows._definition(BrowserWorkflowRecipe.model_validate(document)) == disabled
    assert enabled != disabled


@pytest.mark.parametrize("value", [None, 0, 1, "true", {}, []])
def test_retry_stale_is_a_strict_boolean(value: Any) -> None:
    document = recovery_catalog()["recipes"][0]
    document["steps"][1]["retry_stale"] = value
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(document)


@pytest.mark.parametrize("index", [0, 2])
def test_retry_stale_is_extraction_only(index: int) -> None:
    document = row_branch_catalog()["recipes"][0]
    document["steps"][index]["retry_stale"] = True
    with pytest.raises(ValidationError):
        BrowserWorkflowRecipe.model_validate(document)


@pytest.mark.parametrize(
    "mode,status,attempts,reads",
    [
        ("once", "verified", 2, 2),
        ("act_after", "verified", 2, 3),
        ("closed", "observed_failure", 2, 2),
        ("over_maximum", "insufficient_evidence", 2, 2),
        ("repeated_key", "insufficient_evidence", 2, 2),
        ("both", "unverified", 2, 2),
        ("neither", "insufficient_evidence", 2, 2),
        ("invalid", "unverified", 2, 2),
        ("always", "unverified", 2, 2),
        ("disabled", "unverified", 1, 2),
        ("provider", "unverified", 1, 1),
        ("missing", "unverified", 1, 1),
        ("stale_result", "unverified", 1, 1),
        ("recovery_error", "unverified", 1, 2),
        ("recovery_stale", "unverified", 1, 2),
        ("recovery_foreign", "unverified", 1, 2),
        ("shared_cap", "unverified", 1, 1),
        ("used", "unverified", 1, 1),
        ("calls", "bounded_stop", 1, 1),
        ("expired", "bounded_stop", 1, 1),
        ("retry_cap", "bounded_stop", 1, 2),
        ("auth", "running", 1, 2),
        ("auth_resume", "running", 2, 3),
        ("auth_wait_resume", "running", 1, 3),
    ],
)
async def test_stale_extraction_recovers_only_once_with_current_evidence(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: str, attempts: int, reads: int
) -> None:
    catalog = recovery_catalog()
    resume = mode in {"auth_resume", "auth_wait_resume"}
    wait_args: dict[str, Any] = {}
    if mode == "auth_wait_resume":
        condition = {"evidence": {"kind": "text", "text": "Loaded"}, "timeout_ms": 0}
        catalog["recipes"][0]["steps"][1]["wait_before_extract"] = condition
        wait_args = {"wait_for": condition}
    if mode == "repeated_key":
        catalog["recipes"][0]["steps"][1]["distinct_by"] = ["item"]
    if mode == "over_maximum":
        catalog["recipes"][0]["steps"][1]["maximum_rows"] = 1
    if mode == "act_after":
        catalog["recipes"][0]["steps"][1]["branches"]["failed"] = 2
    if mode == "disabled":
        del catalog["recipes"][0]["steps"][1]["retry_stale"]
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, path: (
            catalog
            if path == "runtime/browser-workflows.yaml"
            else load_config_document(settings, path)
        ),
    )
    original = workflows.BrowserWorkflowRunner._dispatch_pending

    async def dispatch(self: Any, context: Any, state: dict[str, Any]) -> None:
        if state["phase"] == "before_extract" and state.get("extraction_retry_steps"):
            async with context.uow_factory() as uow:
                persisted = await uow.checkpoints.latest(context.run.id)
            assert persisted is not None
            assert persisted.working_state["browser_workflow"]["extraction_retry_steps"] == [1]
            assert persisted.pending_tool_calls[0]["arguments"] == wait_args
        await original(self, context, state)
        if (
            mode == "retry_cap"
            and state["phase"] == "before_extract"
            and state.get("extraction_retry_steps")
        ):
            state["calls"] = 64
        if state["phase"] == "read" and state["completed_steps"] == 1:
            if mode == "shared_cap":
                context.checkpoint.working_state["browser_recovery_reads"] = 3
            elif mode == "used":
                state["extraction_retry_steps"] = [1]
            elif mode == "calls":
                state["calls"] = 64
            elif mode == "expired":
                state["expires_at"] = context.clock.now().isoformat()

    monkeypatch.setattr(workflows.BrowserWorkflowRunner, "_dispatch_pending", dispatch)

    class Provider(RowProvider):
        def __init__(self) -> None:
            super().__init__("act" if mode == "act_after" else mode)
            self.attempts: list[BrowserExtractionRequest] = []
            self.auth_restored = False

        async def observe(self) -> BrowserObservation:
            self.observation_count += 1
            if self.attempts:
                reason = {
                    "recovery_error": "provider_unavailable",
                    "recovery_stale": "page_changed",
                    "auth": "needs_user",
                }.get(mode)
                if resume and not self.auth_restored:
                    reason = "needs_user"
                if reason:
                    raise BrowserProviderError(f"tool.browser.{reason}", retryable=False)
            observation = self._observation(
                "https://foreign.example/account"
                if self.attempts and mode == "recovery_foreign"
                else "https://example.org/account"
            ).model_copy(update={"revision": f"read-{self.observation_count}"})
            if mode == "auth_wait_resume" and not self.auth_restored:
                return observation.model_copy(update={"text": "Loaded"})
            return observation

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            self.attempts.append(request)
            if mode == "provider":
                raise BrowserProviderError("tool.browser.provider_unavailable", retryable=False)
            if mode == "missing":
                return self._observation("https://example.org/account")
            if mode == "stale_result":
                self.mode = "stale"
            elif len(self.attempts) == 1 or mode in {"always", "auth_resume"}:
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            return await super().extract(request)

    provider = Provider()
    async with bootstrap.build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Reported current evidence.")]),
        enabled_tools=[
            "browser.navigate",
            "browser.observe",
            "browser.act",
            "conversation.ask_user",
        ],
        browser_provider_override=provider,
    ) as app:
        await seed_browser_authority(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit("Read my saved report.", session.id)
        if mode == "act_after":
            from agent_core.domain.approvals import ApprovalResolutionType

            approvals = await app.approvals.list_pending(run_id=run_id)
            assert len(approvals) == 1
            assert not provider.actions
            await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
        assert (await app.runs.get(run_id)).status is (
            RunStatus.WAITING_FOR_USER if mode == "auth" or resume else RunStatus.COMPLETED
        )
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
        assert saved is not None
        state = saved.working_state["browser_workflow"]
        assert state["status"] == status
        assert state["completed_steps"] == (
            3 if mode == "act_after" else 2 if status in {"verified", "observed_failure"} else 1
        )
        if attempts == 2 or mode == "auth" or resume:
            assert state["extraction_retry_steps"] == [1]
            assert saved.working_state["browser_recovery_reads"] == 1
        if attempts == 2 and mode != "auth_resume":
            calls = [item for item in saved.conversation if isinstance(item, ToolCallItem)]
            assert [
                call.arguments.get("extract", {}).get("expected_revision")
                for call in calls
                if "extract" in call.arguments
            ] == ["read-1", "read-2"]
            assert state["calls"] == (7 if mode == "act_after" else 5)
        assert not await app.approvals.list_pending(run_id=run_id)
        if resume:
            from agent_core.application.browser_continuation import VerifiedBrowserRunResumer
            from agent_core.domain.browser import (
                BrowserAuthenticationRecord,
                BrowserAuthenticationStatus,
            )

            now = app.clock.now()
            ceremony_id = UUID(int=88665)
            async with app.uow_factory() as uow:
                profile = await uow.browser_profiles.get(PROFILE_ID, app.principal)
                generation_before = profile.generation
                await uow.browser_authentications.create(
                    BrowserAuthenticationRecord(
                        id=ceremony_id,
                        profile_id=profile.id,
                        tenant_id=profile.tenant_id,
                        principal_id=profile.principal_id,
                        status=BrowserAuthenticationStatus.READY,
                        created_at=now,
                        updated_at=now,
                        expires_at=now + timedelta(minutes=5),
                    )
                )
                await uow.browser_profiles.advance_generation(
                    profile.id,
                    app.principal,
                    expected_generation=profile.generation,
                    updated_at=now,
                )
            provider.auth_restored = True
            assert await cast(
                VerifiedBrowserRunResumer, app.services.runs
            ).resume_verified_browser_authentication(app.principal, run_id, ceremony_id)
            assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
            async with app.uow_factory() as uow:
                resumed = await uow.checkpoints.latest(run_id)
            assert resumed is not None
            restored = resumed.working_state["browser_workflow"]
            assert restored["status"] == "unverified"
            assert restored["extraction_retry_steps"] == [1]
            assert restored["generation"] == generation_before + 1
            assert restored["completed_steps"] == 1
            assert resumed.working_state["browser_recovery_reads"] == 1
        if mode == "auth":
            await app.services.runs.cancel(app.principal, run_id)
            assert (await app.runs.get(run_id)).status is RunStatus.CANCELLED
    assert len(provider.attempts) == attempts
    assert provider.observation_count == reads
    assert len(provider.actions) == int(mode == "act_after")
