"""Recovery is a separately audited read; sign-in suspends without replay."""

import asyncio
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

import pytest

from agent_core.bootstrap import build
from agent_core.config import Settings, load_settings
from agent_core.domain.browser import BrowserObservation, BrowserProviderError
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.runs import FailureReason, RunLimits, RunStatus
from agent_core.domain.tools import ToolInvocationStatus
from tests.gates.test_api_m5 import _client
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_config import base_environment


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "recorded_ready",
        "wrong_profile",
        "old_ceremony",
        "newer_ceremony",
        "unchanged_generation",
        "expired_wait",
        "cancelled",
        "revoked",
    ],
)
async def test_verified_browser_authentication_resumes_once(
    change: str,
    *,
    settings: Settings | None = None,
    storage: Literal["memory", "postgres"] = "memory",
    legacy_crash: bool = False,
) -> None:
    from datetime import timedelta

    from agent_core.domain.browser import (
        BrowserAuthenticationRecord,
        BrowserAuthenticationStatus,
        BrowserProfileStatus,
    )
    from tests.unit.test_browser_composition import GRANT_NOW, PROFILE_ID, seed_browser_authority

    class FreshLeaseBrowser(InterruptedBrowser):
        async def navigate(self, url: str) -> BrowserObservation:
            if self.navigations:
                return await FakeBrowserProvider.navigate(self, url)
            return await super().navigate(url)

        async def observe(self) -> BrowserObservation:
            raise BrowserProviderError("tool.browser.page_changed", retryable=False)

    provider = FreshLeaseBrowser()
    provider.reason = "tool.browser.needs_user"
    async with build(
        settings=settings or load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        storage=storage,
        fixed_clock_at=GRANT_NOW if legacy_crash else None,
        script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Read fresh evidence.")]),
        sequential_ids=True,
        enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
        browser_provider_override=provider,
    ) as composition:
        await seed_browser_authority(composition)
        created = await composition.services.sessions.create(
            composition.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await composition.runs.submit("Read the selected account.", created.id)
        worker = None
        if storage == "postgres":
            from agent_core.adapters.determinism import heartbeat_wait_for
            from agent_core.runtime.worker import DurableWorker

            worker = DurableWorker(
                uow_factory=composition.uow_factory,
                executor=composition.executor,
                clock=composition.clock,
                worker_id="browser-continuation-fixture",
                heartbeat_wait=heartbeat_wait_for(composition.clock),
            )
            if legacy_crash:
                from agent_core.adapters.determinism import FixedClock
                from agent_core.runtime import loop

                class WorkerLostError(BaseException):
                    """Simulate process loss outside the executor's Exception handler."""

                save = loop.checkpoint

                async def old_save(context: loop.RunContext, trigger: str, **kwargs: Any) -> None:
                    if trigger == "browser_recovery":
                        context.checkpoint.working_state.pop("browser_auth_call_id")
                        await save(context, trigger, **kwargs)
                        raise WorkerLostError
                    await save(context, trigger, **kwargs)

                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(loop, "checkpoint", old_save)
                    with pytest.raises(WorkerLostError):
                        await worker.run_once()
                assert isinstance(composition.clock, FixedClock)
                # The simulated lease must age only when the fixture advances it.
                assert composition.clock.now() == GRANT_NOW
                composition.clock.advance(timedelta(seconds=31))
                async with composition.uow_factory() as uow:
                    assert uow.queue is not None
                    assert await uow.queue.reclaim_expired(1) == 1
                composition.clock.advance(timedelta(seconds=2))  # retry backoff
            assert await worker.run_once()
        async with composition.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
            assert checkpoint is not None
            wait = checkpoint.working_state.get("browser_auth_wait")
            assert wait is not None, "browser interruptions have no durable verified-resume binding"
            assert wait["profile_id"] == str(PROFILE_ID)
            assert wait["question_id"] == checkpoint.working_state["outstanding_question_id"]
            if legacy_crash:
                events = await composition.runs.events(run_id)
                [waiting] = [e for e in events if e.event_type == "run.waiting_for_user"]
                assert waiting.payload["suspension"]["sign_in"]["browser_profile_id"] == str(
                    PROFILE_ID
                )
            assert "reply" not in checkpoint.working_state["outstanding_question_text"]
            profile = await uow.browser_profiles.get(PROFILE_ID, composition.principal)
            now = checkpoint.created_at
            ceremony = BrowserAuthenticationRecord(
                id=UUID(int=987654),
                tenant_id=profile.tenant_id,
                principal_id=profile.principal_id,
                profile_id=PROFILE_ID,
                status=(
                    BrowserAuthenticationStatus.AUTHENTICATION_REQUIRED
                    if change == "recorded_ready"
                    else BrowserAuthenticationStatus.READY
                ),
                expires_at=now + timedelta(minutes=5),
                created_at=now,
                updated_at=now,
            )
            if change == "wrong_profile":
                ceremony = ceremony.model_copy(update={"profile_id": UUID(int=987655)})
            if change == "old_ceremony":
                ceremony = ceremony.model_copy(update={"created_at": now - timedelta(days=1)})
            await uow.browser_authentications.create(ceremony)
            if change == "newer_ceremony":
                await uow.browser_authentications.create(
                    ceremony.model_copy(
                        update={
                            "id": UUID(int=987656),
                            "created_at": now + timedelta(seconds=1),
                            "status": BrowserAuthenticationStatus.CANCELLED,
                        }
                    )
                )
            if change not in {"unchanged_generation", "recorded_ready"}:
                profile = await uow.browser_profiles.advance_generation(
                    PROFILE_ID,
                    composition.principal,
                    expected_generation=profile.generation,
                    updated_at=now,
                )
            if change == "revoked":
                await uow.browser_profiles.transition(
                    PROFILE_ID,
                    composition.principal,
                    expected_generation=profile.generation,
                    status=BrowserProfileStatus.REVOKED,
                    updated_at=now,
                )
            if change == "expired_wait":
                checkpoint.working_state["browser_auth_wait"]["expires_at"] = now.isoformat()
                checkpoint.version += 1
                await uow.checkpoints.write(run_id, checkpoint, full=True)
        if change == "recorded_ready":
            from datetime import datetime

            from agent_core.adapters.browser.profiles import InMemoryBrowserProfileControlPlane
            from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
            from agent_core.application.browser_management import (
                BrowserProfileManagementService,
                BrowserUnitOfWorkFactory,
            )
            from tests.unit.test_browser_management import FakeAuthenticationControlPlane

            class AdvancingClock(FixedClock):
                def now(self) -> datetime:
                    self.advance(timedelta(microseconds=1))
                    return super().now()

            profiles = BrowserProfileManagementService(
                uow_factory=cast(BrowserUnitOfWorkFactory, composition.uow_factory),
                lifecycle=InMemoryBrowserProfileControlPlane(),
                authentications=FakeAuthenticationControlPlane(
                    status=BrowserAuthenticationStatus.READY,
                    profile_id=PROFILE_ID,
                ),
                clock=AdvancingClock(now),
                ids=SequenceIdFactory([]),
            )
            await profiles.authentication_status(composition.principal, ceremony.id)
        if change == "cancelled":
            await composition.services.runs.cancel(composition.principal, run_id)
        # A new service instance must be able to recover a missed delivery from persisted state.
        from agent_core.application.browser_continuation import (
            BrowserContinuationService,
            VerifiedBrowserRunResumer,
        )

        continuation = BrowserContinuationService(
            uow_factory=composition.uow_factory,
            clock=composition.clock,
            runs=cast(VerifiedBrowserRunResumer, composition.services.runs),
            profiles=composition.services.browser_profiles,
            principal=composition.principal,
        )
        delivered = await asyncio.gather(
            continuation.sweep(), continuation.resume_profile(composition.principal, PROFILE_ID)
        )
        assert sum(delivered) == int(change in {"none", "recorded_ready"})
        assert await continuation.sweep() == 0
        if change not in {"none", "recorded_ready"}:
            assert provider.observation_count == 0 and len(provider.navigations) == 1
            return
        if worker is not None:
            assert await worker.run_once()
        result = await composition.runs.wait_terminal(run_id)
        events = await composition.runs.events(run_id)
    assert result.status is RunStatus.COMPLETED
    assert provider.observation_count == 0 and len(provider.navigations) == 2
    assert len([event for event in events if event.event_type == "user.message.created"]) == 1
    from agent_core.context.history import validate_tool_pairs
    from agent_core.domain.events import conversation_items

    validate_tool_pairs([item for event in events for item in conversation_items(event)])


class InterruptedBrowser(FakeBrowserProvider):
    reason = "tool.browser.page_changed"

    async def navigate(self, url: str) -> BrowserObservation:
        self.navigations.append(url)
        raise BrowserProviderError(self.reason, retryable=False)


@pytest.mark.parametrize(
    "answer", ["Stop browsing.", "Use another source.", "I'm already signed in."]
)
async def test_manual_auth_reply_reaches_model_before_browser_work(
    answer: str,
    *,
    settings: Settings | None = None,
    storage: Literal["memory", "postgres"] = "memory",
) -> None:
    from agent_core.adapters.models.fake import FakeModelProvider
    from agent_core.context.history import validate_tool_pairs
    from agent_core.domain.events import conversation_items
    from agent_core.domain.messages import TextPart, ToolResultItem
    from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority

    provider = InterruptedBrowser()
    provider.reason = "tool.browser.needs_user"
    async with (
        build(
            settings=settings or load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            storage=storage,
            script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Acknowledged.")]),
            sequential_ids=True,
            enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
            browser_provider_override=provider,
        ) as composition,
        _client(composition) as client,
    ):
        await seed_browser_authority(composition)
        session = await composition.services.sessions.create(
            composition.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await composition.runs.submit("Read the selected account.", session.id)
        worker = None
        if storage == "postgres":
            from agent_core.runtime.worker import DurableWorker

            worker = DurableWorker(
                uow_factory=composition.uow_factory,
                executor=composition.executor,
                clock=composition.clock,
                worker_id="browser-manual-reply-fixture",
            )
            assert await worker.run_once()
        async with composition.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        assert "browser_auth_wait" in checkpoint.working_state
        question_call_id = checkpoint.pending_tool_calls[0]["call_id"]
        response = await client.post(
            f"/v1/runs/{run_id}/input",
            json={
                "question_id": checkpoint.working_state["outstanding_question_id"],
                "content": [{"type": "text", "text": answer}],
            },
        )
        assert response.status_code == 202
        if worker is not None:
            assert await worker.run_once()
        result = await composition.runs.wait_terminal(run_id)
        events = await composition.runs.events(run_id)
        model = cast(FakeModelProvider, composition.executor._model_provider)
        answers = [
            part.text
            for item in model.requests[-1].conversation
            if isinstance(item, ToolResultItem) and item.call_id == question_call_id
            for part in item.content
            if isinstance(part, TextPart)
        ]
        assert len(answers) == 1 and f"\n{answer}\n" in answers[0]
        async with composition.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        assert "browser_auth_wait" not in checkpoint.working_state
    assert result.status is RunStatus.COMPLETED
    assert provider.navigations == ["https://example.org/account"]
    assert provider.observation_count == 0
    assert not any(event.payload.get("trigger") == "browser_auth_resume" for event in events)
    validate_tool_pairs([item for event in events for item in conversation_items(event)])


def navigation(call_id: str = "open") -> ScriptedTurn:
    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="browser.navigate",
                arguments={"url": "https://example.org/account"},
                call_id=call_id,
            )
        ],
        stop_reason=StopReason.TOOL_USE,
    )


@pytest.mark.parametrize(
    "reason,reads",
    [
        ("tool.browser.page_changed", 1),
        ("tool.browser.element_not_found", 1),
        ("tool.browser.outcome_unknown", 0),
        ("tool.browser.provider_unavailable", 0),
        ("tool.browser.profile_unavailable", 0),
    ],
)
async def test_only_stale_failures_get_one_audited_read(reason: str, reads: int) -> None:
    provider = InterruptedBrowser()
    provider.reason = reason
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Report evidence.")]),
        sequential_ids=True,
        enabled_tools=["browser.navigate", "browser.observe"],
        browser_provider_override=provider,
    ) as composition:
        run_id = await composition.runs.submit("Read the account.")
        result = await composition.runs.wait_terminal(run_id)
        recorded_events = await composition.runs.events(run_id)
        async with composition.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(run_id, composition.principal)
    assert result.status is RunStatus.COMPLETED
    assert provider.navigations == ["https://example.org/account"]
    assert provider.observation_count == reads
    from agent_core.context.history import validate_tool_pairs
    from agent_core.domain.events import conversation_items

    validate_tool_pairs([item for event in recorded_events for item in conversation_items(event)])
    assert len(invocations) == 1 + reads
    assert invocations[0].status is (
        ToolInvocationStatus.UNCERTAIN if "unknown" in reason else ToolInvocationStatus.FAILED
    )


async def test_authentication_interrupts_and_resumes_without_replaying_the_failed_call(
    tmp_path: Path,
) -> None:
    provider = InterruptedBrowser()
    provider.reason = "tool.browser.needs_user"
    async with (
        build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=FakeModelScript(
                turns=[navigation(), ScriptedTurn(text="Ready to read fresh evidence.")]
            ),
            sequential_ids=True,
            enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
            browser_provider_override=provider,
        ) as composition,
        _client(composition) as client,
    ):
        run_id = await composition.runs.submit("Read my account after I sign in.")
        view = await client.get(f"/v1/runs/{run_id}")
        assert view.json()["status"] == "WAITING_FOR_USER"
        async with composition.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
            invocations = await uow.invocations.list_for_run(run_id, composition.principal)
        assert checkpoint is not None
        assert invocations[0].status is ToolInvocationStatus.FAILED
        assert [c["name"] for c in checkpoint.pending_tool_calls] == ["conversation.ask_user"]
        question_id = UUID(checkpoint.working_state["outstanding_question_id"])
        assert "sign in" in checkpoint.working_state["outstanding_question_text"]
        reply = await client.post(
            f"/v1/runs/{run_id}/input",
            json={
                "question_id": str(question_id),
                "content": [{"type": "text", "text": "Done"}],
            },
        )
        assert reply.status_code == 202
        result = await composition.runs.wait_terminal(run_id)
        recorded_events = await composition.runs.events(run_id)
    from agent_core.context.history import validate_tool_pairs
    from agent_core.domain.events import conversation_items

    validate_tool_pairs([item for event in recorded_events for item in conversation_items(event)])
    assert result.status is RunStatus.COMPLETED
    assert provider.navigations == ["https://example.org/account"]


async def test_recovery_respects_tool_budget() -> None:
    provider = InterruptedBrowser()
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Incomplete.")]),
        sequential_ids=True,
        enabled_tools=["browser.navigate", "browser.observe"],
        browser_provider_override=provider,
        limits=RunLimits(max_tool_calls=1),
    ) as composition:
        run_id = await composition.runs.submit("Read account.")
        result = await composition.runs.wait_terminal(run_id)
    assert result.status is RunStatus.COMPLETED
    assert provider.observation_count == 0


async def test_recovery_read_failures_do_not_recurse_and_total_reads_are_bounded() -> None:
    class StillChanging(InterruptedBrowser):
        async def observe(self) -> BrowserObservation:
            self.observation_count += 1
            raise BrowserProviderError("tool.browser.page_changed", retryable=False)

    provider = StillChanging()
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(
            turns=[
                navigation("one"),
                navigation("two"),
                navigation("three"),
                navigation("four"),
                ScriptedTurn(text="The page keeps changing."),
            ]
        ),
        sequential_ids=True,
        enabled_tools=["browser.navigate", "browser.observe"],
        browser_provider_override=provider,
    ) as composition:
        run_id = await composition.runs.submit("Read account.")
        result = await composition.runs.wait_terminal(run_id)
    assert result.status is RunStatus.COMPLETED
    assert provider.observation_count == 3
    assert len(provider.navigations) == 4


async def test_sign_in_questions_are_bounded_even_when_owner_replies_without_signing_in() -> None:
    provider = InterruptedBrowser()
    provider.reason = "tool.browser.authentication_required"
    async with (
        build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=FakeModelScript(
                turns=[
                    navigation("one"),
                    navigation("two"),
                    navigation("three"),
                    ScriptedTurn(text="Sign-in remains incomplete."),
                ]
            ),
            sequential_ids=True,
            enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
            browser_provider_override=provider,
        ) as composition,
        _client(composition) as client,
    ):
        run_id = await composition.runs.submit("Read account.")
        for _ in range(2):
            async with composition.uow_factory() as uow:
                state = await uow.checkpoints.latest(run_id)
            assert state is not None
            response = await client.post(
                f"/v1/runs/{run_id}/input",
                json={
                    "question_id": state.working_state["outstanding_question_id"],
                    "content": [{"type": "text", "text": "Continue"}],
                },
            )
            assert response.status_code == 202
        result = await composition.runs.wait_terminal(run_id)
        async with composition.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(run_id, composition.principal)
    assert result.status is RunStatus.COMPLETED
    assert len([i for i in invocations if i.tool_name == "conversation.ask_user"]) == 2
    assert len(provider.navigations) == 3


@pytest.mark.parametrize("during_poll", [False, True])
@pytest.mark.parametrize("bound", [False, True])
async def test_sign_in_after_an_approved_action_suspends_and_cancellation_never_replays(
    during_poll: bool,
    bound: bool,
) -> None:
    from agent_core.domain.approvals import ApprovalResolutionType
    from agent_core.domain.browser import BrowserAction, BrowserDispatchConstraint
    from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority

    class AfterClick(FakeBrowserProvider):
        async def act(
            self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
        ) -> BrowserObservation:
            self.actions.append(action)
            if during_poll:
                return self._observation("https://example.org/account")
            return BrowserObservation(
                url="https://example.org/login", revision="signed-out", interruption="needs_user"
            )

        async def observe(self) -> BrowserObservation:
            self.observation_count += 1
            raise BrowserProviderError("tool.browser.needs_user", retryable=False)

    provider = AfterClick()
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="browser.act",
                        arguments={
                            "kind": "click",
                            "ref": "element-1",
                            "expected_revision": "revision-1",
                            "postcondition": {
                                "role": "button",
                                "name": "Saved",
                                "timeout_ms": 1000,
                            },
                        },
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="Must not run while waiting."),
        ]
    )
    async with (
        build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=script,
            sequential_ids=True,
            enabled_tools=["browser.act", "browser.observe", "conversation.ask_user"],
            browser_provider_override=provider,
        ) as composition,
        _client(composition) as client,
    ):
        session_id = None
        if bound:
            await seed_browser_authority(composition)
            session_id = (
                await composition.services.sessions.create(
                    composition.principal, "general", {}, browser_profile_id=PROFILE_ID
                )
            ).id
        run_id = await composition.runs.submit("Continue my task.", session_id)
        approval = (await composition.approvals.list_pending(run_id=run_id))[0]
        await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        view = await client.get(f"/v1/runs/{run_id}")
        assert view.json()["status"] == "WAITING_FOR_USER"
        async with composition.uow_factory() as uow:
            state = await uow.checkpoints.latest(run_id)
        assert state is not None
        assert [c["name"] for c in state.pending_tool_calls] == ["conversation.ask_user"]
        events = await composition.runs.events(run_id)
        waiting = [e for e in events if e.event_type == "run.waiting_for_user"]
        assert len(waiting) == 1
        sign_in = waiting[0].payload["suspension"]["sign_in"]
        if bound:
            assert sign_in == {
                "browser_profile_id": str(PROFILE_ID),
                "origin": "https://example.org",
                "expires_at": state.working_state["browser_auth_wait"]["expires_at"],
            }
        else:
            assert sign_in == {}
        async with composition.uow_factory() as uow:
            invocations = await uow.invocations.list_for_run(run_id, composition.principal)
        assert invocations[0].status is ToolInvocationStatus.UNCERTAIN
        assert invocations[0].outcome is not None
        assert invocations[0].outcome.reason_code == "tool.browser.outcome_unknown"
        await composition.runs.cancel(run_id)
        result = await composition.runs.wait_terminal(run_id)
    assert result.status is RunStatus.CANCELLED
    assert len(provider.actions) == 1
    assert provider.observation_count == int(during_poll)


@pytest.mark.parametrize("bound", [True, False])
async def test_sign_in_pause_marks_its_waiting_event_for_a_sign_in_card(bound: bool) -> None:
    """ADR-0280: the app shows a sign-in card, not a question, from trusted wait fields."""
    from datetime import datetime, timedelta

    from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority

    provider = InterruptedBrowser()
    provider.reason = "tool.browser.needs_user"
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Done.")]),
        sequential_ids=True,
        enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
        browser_provider_override=provider,
    ) as composition:
        session_id = None
        if bound:
            await seed_browser_authority(composition)
            created = await composition.services.sessions.create(
                composition.principal, "general", {}, browser_profile_id=PROFILE_ID
            )
            session_id = created.id
        run_id = await composition.runs.submit("Read my account.", session_id)
        events = await composition.runs.events(run_id)
    waiting = [e for e in events if e.event_type == "run.waiting_for_user"]
    assert len(waiting) == 1
    sign_in = dict(waiting[0].payload["suspension"]["sign_in"])
    if bound:
        expires_at = datetime.fromisoformat(sign_in.pop("expires_at"))
        assert expires_at - waiting[0].created_at <= timedelta(minutes=15)
        assert expires_at > waiting[0].created_at + timedelta(minutes=14)
    expected = (
        {"browser_profile_id": str(PROFILE_ID), "origin": "https://example.org"} if bound else {}
    )
    assert sign_in == expected


@pytest.mark.parametrize("bound", [True, False])
async def test_sign_in_pause_names_a_run_deadline_that_ends_the_wait(bound: bool) -> None:
    """ADR-0280: past its own deadline a run can only fail, so the card must not offer a reply."""
    from datetime import UTC, datetime, timedelta

    from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority

    provider = InterruptedBrowser()
    provider.reason = "tool.browser.needs_user"
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Done.")]),
        sequential_ids=True,
        enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
        browser_provider_override=provider,
        limits=RunLimits(deadline_at=deadline),
    ) as composition:
        session_id = None
        if bound:
            await seed_browser_authority(composition)
            created = await composition.services.sessions.create(
                composition.principal, "general", {}, browser_profile_id=PROFILE_ID
            )
            session_id = created.id
        run_id = await composition.runs.submit("Read my account.", session_id)
        events = await composition.runs.events(run_id)
    waiting = [e for e in events if e.event_type == "run.waiting_for_user"]
    assert len(waiting) == 1
    sign_in = waiting[0].payload["suspension"]["sign_in"]
    assert datetime.fromisoformat(sign_in["run_deadline_at"]) == deadline
    if bound:
        assert datetime.fromisoformat(sign_in["expires_at"]) == deadline
    else:
        assert set(sign_in) == {"run_deadline_at"}


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("past_deadline", [True, False])
async def test_reply_is_refused_once_the_run_deadline_arrives(
    bound: bool, past_deadline: bool
) -> None:
    """ADR-0280: the server holds the deadline the card shows, for any client of the route."""
    from datetime import timedelta

    from agent_core.adapters.determinism import FixedClock
    from tests.contract.support import NOW
    from tests.unit.test_browser_composition import PROFILE_ID, seed_browser_authority

    provider = InterruptedBrowser()
    provider.reason = "tool.browser.needs_user"
    deadline = NOW + timedelta(minutes=5)
    clock = FixedClock(NOW)
    async with (
        build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=FakeModelScript(turns=[navigation(), ScriptedTurn(text="Done.")]),
            sequential_ids=True,
            enabled_tools=["browser.navigate", "browser.observe", "conversation.ask_user"],
            browser_provider_override=provider,
            limits=RunLimits(deadline_at=deadline),
            clock=clock,
        ) as composition,
        _client(composition) as client,
    ):
        session_id = None
        if bound:
            await seed_browser_authority(composition)
            created = await composition.services.sessions.create(
                composition.principal, "general", {}, browser_profile_id=PROFILE_ID
            )
            session_id = created.id
        run_id = await composition.runs.submit("Read my account.", session_id)
        clock.advance(timedelta(minutes=5) if past_deadline else timedelta(minutes=4))
        reply = await client.post(
            f"/v1/runs/{run_id}/input",
            json={"content": [{"type": "text", "text": "Done"}]},
        )
        if not past_deadline:
            assert reply.status_code == 202
            result = await composition.runs.wait_terminal(run_id)
            assert result.status is RunStatus.COMPLETED
            return
        assert reply.status_code == 409
        body = reply.json()
        assert body["error"]["code"] == "invalid_state_transition"
        assert body["error"]["message"] == "run deadline has passed"
        view = await client.get(f"/v1/runs/{run_id}")
        events = await composition.runs.events(run_id)
        assert view.json()["status"] == "WAITING_FOR_USER"
        assert not [e for e in events if e.payload.get("question_id") and "content" in e.payload]
        # A new message is not an answer: it ends the overdue run and frees the chat.
        message = await client.post(
            f"/v1/sessions/{view.json()['session_id']}/messages",
            json={"content": [{"type": "text", "text": "Something else"}]},
        )
        assert message.status_code == 202
        result = await composition.runs.wait_terminal(run_id)
    assert result.status is RunStatus.FAILED
    assert result.failure is not None
    assert result.failure.reason is FailureReason.DEADLINE_EXCEEDED


@pytest.mark.parametrize("call_id", ["ask", "browser-recovery:imitated", "browser-recovery:stale"])
async def test_model_authored_question_carries_no_sign_in_marker(
    call_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the runtime's own sign-in pause is marked; the model cannot claim one."""
    if call_id == "browser-recovery:stale":
        from datetime import timedelta

        from agent_core.domain.browser import BrowserAuthenticationWait
        from agent_core.runtime import loop
        from tests.unit.test_browser_composition import PROFILE_ID

        save = loop.checkpoint

        async def stale_wait(context: loop.RunContext, trigger: str, **kwargs: Any) -> None:
            # Older workers could save a wait before checking the interruption cap.
            if trigger == "tool_pending":
                now = context.clock.now()
                context.checkpoint.working_state.update(
                    browser_auth_episode=f"{PROFILE_ID}:1",
                    browser_auth_wait=BrowserAuthenticationWait(
                        profile_id=PROFILE_ID,
                        generation=1,
                        started_at=now,
                        expires_at=now + timedelta(minutes=15),
                    ).model_dump(mode="json"),
                )
            await save(context, trigger, **kwargs)

        monkeypatch.setattr(loop, "checkpoint", stale_wait)
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(
            turns=[
                ScriptedTurn(
                    tool_calls=[
                        ScriptedToolCall(
                            name="conversation.ask_user",
                            arguments={"question": "Which account?"},
                            call_id=call_id,
                        )
                    ],
                    stop_reason=StopReason.TOOL_USE,
                )
            ]
        ),
        sequential_ids=True,
        enabled_tools=["conversation.ask_user"],
    ) as composition:
        run_id = await composition.runs.submit("Read my account.")
        events = await composition.runs.events(run_id)
        if call_id == "browser-recovery:stale":
            async with composition.uow_factory() as uow:
                saved = await uow.checkpoints.latest(run_id)
                assert saved is not None
                assert saved.working_state["browser_auth_wait"]["question_id"] is None
    waiting = [e for e in events if e.event_type == "run.waiting_for_user"]
    assert len(waiting) == 1
    assert "sign_in" not in waiting[0].payload["suspension"]
