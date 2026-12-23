"""A reviewed personal-feed briefing needs linked posts, not an empty home shell."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from agent_core.bootstrap import Composition, build
from agent_core.config import load_config_document, load_settings
from agent_core.domain.browser import (
    BrowserAction,
    BrowserDispatchConstraint,
    BrowserElement,
    BrowserLease,
    BrowserObservation,
    BrowserProfile,
    BrowserProfileStatus,
    BrowserProviderError,
)
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.browser_workflows import BrowserWorkflowCatalog
from agent_core.domain.messages import (
    FakeModelScript,
    ModelRequest,
    ScriptedTurn,
    TextPart,
    ToolResultItem,
)
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import GRANT_NOW, PROFILE_ID
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_config import base_environment


def test_shipped_morning_briefing_has_a_bounded_feed_collection_step() -> None:
    catalog = BrowserWorkflowCatalog.model_validate(
        load_config_document(load_settings(base_environment()), "runtime/browser-workflows.yaml")
    )
    recipes = [recipe for recipe in catalog.recipes if recipe.id == "x-home-briefing"]
    assert len(recipes) == 1, "the reviewed morning X briefing recipe is missing"
    assert recipes[0].origin == "https://x.com"
    assert [step.kind for step in recipes[0].steps] == ["navigate", "collect_feed"]


INTENT = "Give me my morning X feed briefing."


async def test_feed_workflow_stays_off_until_operator_activation() -> None:
    provider = FeedProvider()
    async with build(
        settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
        script=FakeModelScript(turns=[ScriptedTurn(text="Ordinary agent path.")]),
        browser_provider_override=provider,
    ) as app:
        await seed_feed_profile(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        await app.runs.submit(INTENT, session.id)
    assert not provider.navigations, "the site workflow activated without its rollout switch"


class FeedProvider(FakeBrowserProvider):
    def __init__(self, *, empty_reads: int = 0, repeated: bool = False) -> None:
        super().__init__(allowed_origins=("https://x.com",))
        self.empty_reads = empty_reads
        self.repeated = repeated
        self.reads = 0
        self.serial = 0

    def _observation(self, url: str) -> BrowserObservation:
        self.serial += 1
        return BrowserObservation(
            url=url,
            revision=f"feed-{self.serial}",
            text="Your Home Timeline",
            elements=(
                BrowserElement(ref=f"feed-{self.serial}:0", role="button", name="Account menu"),
            ),
        )

    async def observe(self) -> BrowserObservation:
        return self._observation("https://x.com/home")

    async def act(
        self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
    ) -> BrowserObservation:
        self.actions.append(action)
        return await self.observe()

    async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
        from agent_core.adapters.browser.extraction import extracted_observation

        self.reads += 1
        observed = await self.observe()
        rows = []
        if self.reads > self.empty_reads:
            offset = 0 if self.repeated else 3 * len(self.actions)
            for index in range(offset, offset + 3):
                rows.append(
                    [
                        {
                            "text": f"Observed post {index}: agent tooling and model serving.",
                            "text_truncated": False,
                        },
                        {
                            "text": f"https://x.com/author/status/{100 + index}",
                            "text_truncated": False,
                        },
                    ]
                )
        raw = {
            "status": "extracted",
            "source_name": "Home",
            "rows": rows,
            "source_nodes": 2,
            "source_scan_limit_reached": False,
            "row_nodes": len(rows),
            "row_scan_limit_reached": False,
            "omitted_rows": 0,
        }
        result = extracted_observation(raw, request, observed.revision)
        return observed.model_copy(update={"extraction": result})


async def seed_feed_profile(app: Any) -> None:
    async with app.uow_factory() as uow:
        await uow.browser_profiles.create(
            BrowserProfile(
                id=PROFILE_ID,
                tenant_id=app.principal.tenant_id,
                principal_id=app.principal.principal_id,
                provider_name="hosted-isolated",
                provider_ref="synthetic-feed",
                allowed_origins=("https://x.com",),
                status=BrowserProfileStatus.READY,
                generation=3,
                encryption_key_version="key-v1",
                created_at=GRANT_NOW,
                updated_at=GRANT_NOW,
            )
        )


@asynccontextmanager
async def feed_app(
    provider: FakeBrowserProvider, *, real_clock: bool = False
) -> AsyncIterator[Composition]:
    async with build(
        settings=load_settings(
            {
                **base_environment(),
                "SANDBOX_MECHANISM": "fake",
                "BROWSER_FEED_WORKFLOW_ENABLED": "1",
            }
        ),
        fixed_clock_at=None if real_clock else GRANT_NOW,
        script=FakeModelScript(turns=[ScriptedTurn(text="An observed-feed summary.")]),
        enabled_tools=[
            "browser.navigate",
            "browser.observe",
            "browser.act",
            "conversation.ask_user",
        ],
        browser_provider_override=provider,
    ) as app:
        await seed_feed_profile(app)
        yield app


@pytest.mark.parametrize("empty_reads", [0, 2])
async def test_briefing_waits_for_posts_collects_links_and_reports_without_prompting(
    empty_reads: int,
) -> None:
    provider = FeedProvider(empty_reads=empty_reads)
    async with build(
        settings=load_settings(
            {
                **base_environment(),
                "SANDBOX_MECHANISM": "fake",
                "BROWSER_FEED_WORKFLOW_ENABLED": "1",
            }
        ),
        fixed_clock_at=GRANT_NOW,
        script=FakeModelScript(turns=[ScriptedTurn(text="An observed-feed summary.")]),
        enabled_tools=[
            "browser.navigate",
            "browser.observe",
            "browser.act",
            "conversation.ask_user",
        ],
        browser_provider_override=provider,
    ) as app:
        await seed_feed_profile(app)
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        run = await app.runs.get(run_id)
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert run.status is RunStatus.COMPLETED
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == "verified", "the feed never collected linked post evidence"
        assert len(state["feed"]["post_ids"]) == 6
        assert provider.reads >= 2 + empty_reads
        assert len(provider.actions) == 1
        assert all(action.kind.value == "scroll" for action in provider.actions)
        assert checkpoint.working_state["browser_workflow_report_only"]
        assert not await app.approvals.list_pending(run_id=run_id)
        assert not any(
            event.event_type == "run.waiting_for_user" for event in await app.runs.events(run_id)
        )


@pytest.mark.parametrize("problem", ["empty", "repeated", "ambiguous", "redirect", "lost_scroll"])
async def test_feed_failures_stop_bounded_without_mutation_replay(problem: str) -> None:
    from agent_core.runtime.browser_feed import feed_report_control

    class Provider(FeedProvider):
        def _observation(self, url: str) -> BrowserObservation:
            observed = super()._observation(url)
            if problem == "redirect":
                return observed.model_copy(update={"url": "https://x.com/explore"})
            if problem == "ambiguous":
                return observed.model_copy(
                    update={
                        "elements": (
                            *observed.elements,
                            observed.elements[0].model_copy(update={"ref": "duplicate"}),
                        )
                    }
                )
            return observed

        async def act(
            self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
        ) -> BrowserObservation:
            observed = await super().act(action, constraint=constraint)
            if problem == "lost_scroll":
                raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)
            return observed

    provider = Provider(
        empty_reads=100 if problem == "empty" else 0, repeated=problem == "repeated"
    )
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == (
            "uncertain_scroll"
            if problem == "lost_scroll"
            else "ambiguous_target"
            if problem == "ambiguous"
            else "insufficient_evidence"
        )
        assert provider.reads <= 7
        assert ("feed repeated" in feed_report_control(state)) == (problem == "repeated")
        assert len(provider.actions) == int(problem in {"repeated", "lost_scroll"})
        assert not await app.approvals.list_pending(run_id=run_id)


@pytest.mark.parametrize(
    "stage,failure",
    [
        ("scroll", "page_changed"),
        ("read", "page_changed"),
        ("read", "provider_unavailable"),
        ("read", "redirect"),
        ("extract", "page_changed"),
        ("extract", "provider_unavailable"),
        ("extract", "redirect"),
    ],
)
async def test_lost_scroll_allows_only_one_final_evidence_pass(stage: str, failure: str) -> None:
    from agent_core.domain.messages import ToolCallItem
    from agent_core.runtime.browser_feed import feed_report_control

    class Provider(FeedProvider):
        async def act(
            self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
        ) -> BrowserObservation:
            self.actions.append(action)
            if stage == "scroll":
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)

        def fail(self, observed: BrowserObservation) -> BrowserObservation:
            if failure == "redirect":
                return observed.model_copy(update={"url": "https://x.com/explore"})
            raise BrowserProviderError(f"tool.browser.{failure}", retryable=False)

        async def observe(self) -> BrowserObservation:
            observed = await super().observe()
            return self.fail(observed) if self.actions and stage == "read" else observed

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            observed = await super().extract(request)
            return self.fail(observed) if self.actions and stage == "extract" else observed

    provider = Provider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        run = await app.runs.get(run_id)
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert run.status is RunStatus.COMPLETED
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        calls = [item for item in checkpoint.conversation if isinstance(item, ToolCallItem)]
        names = [call.name for call in calls]
        assert names[names.index("browser.act") + 1 :] == ["browser.observe"] * (
            1 if stage == "read" else 2
        )
        assert state["status"] == "uncertain_scroll"
        assert "scroll's outcome was unknown" in feed_report_control(state)
        assert state["feed"]["retries"] == 0
        windows = 2 if stage == "scroll" else 1
        assert state["feed"]["post_ids"] == [str(100 + i) for i in range(3 * windows)]
        extractions = [call.call_id for call in calls if "extract" in call.arguments]
        assert state["feed"]["evidence_call_ids"] == extractions[:windows]
        assert state["calls"] == run.tool_call_count
        assert len(provider.actions) == 1
        assert checkpoint.working_state["browser_workflow_report_only"]


class UnlinkedTopProvider(FeedProvider):
    """The first window holds one tall post or ad whose link walk supplies no link."""

    def __init__(self, *, stuck: bool = False) -> None:
        super().__init__()
        self.stuck = stuck

    async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
        from agent_core.adapters.browser.extraction import extracted_observation

        if self.actions and not self.stuck:
            return await super().extract(request)
        self.reads += 1
        observed = await self.observe()
        raw = {
            "status": "extracted",
            "source_name": "",
            "rows": [
                [
                    {
                        "text": "A tall video quote post without a usable link.",
                        "text_truncated": True,
                    },
                    None,
                ]
            ],
            "source_nodes": 2,
            "source_scan_limit_reached": False,
            "row_nodes": 1,
            "row_scan_limit_reached": False,
            "omitted_rows": 0,
        }
        result = extracted_observation(raw, request, observed.revision)
        return observed.model_copy(update={"extraction": result})


async def test_unlinked_top_post_is_scrolled_past_instead_of_reread() -> None:
    # Production 2026-10-13: one unlinkable post filled the first window, the
    # workflow re-read it six times without scrolling and reported no posts.
    provider = UnlinkedTopProvider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == "verified", "an unlinked first window blocked collection"
        assert len(state["feed"]["post_ids"]) == 6
        assert len(provider.actions) == 2
        assert provider.reads == 3


async def test_unlinked_window_that_never_moves_stops_bounded() -> None:
    from agent_core.runtime.browser_feed import feed_report_control

    provider = UnlinkedTopProvider(stuck=True)
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == "insufficient_evidence"
        assert state["feed"]["post_ids"] == []
        assert len(provider.actions) == 1
        assert provider.reads == 2
        assert state["feed"]["retries"] == 0
        assert state["feed"]["windows"] == 2
        assert "feed repeated" in feed_report_control(state)


@pytest.mark.parametrize(
    "mode,reads,scrolls,retries,ids",
    [
        ("changed_time", 2, 1, 0, ["100"]),
        ("lost_link", 2, 1, 0, ["100"]),
        ("empty_then_repeat", 3, 1, 1, ["100"]),
        ("mixed_repeat", 2, 1, 0, ["100"]),
        ("mixed_new", 3, 2, 0, ["100"]),
        ("gained_link", 3, 2, 0, ["100"]),
        ("new_id", 3, 2, 0, ["100", "101"]),
    ],
)
async def test_feed_progress_uses_linked_ids_and_unlinked_excerpts(
    mode: str,
    reads: int,
    scrolls: int,
    retries: int,
    ids: list[str],
) -> None:
    """Only a fresh post ID or a new unlinked excerpt merits another scroll."""
    from agent_core.adapters.browser.extraction import extracted_observation
    from agent_core.runtime.browser_feed import feed_report_control

    class Provider(FeedProvider):
        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            self.reads += 1
            observed = await self.observe()
            first = self.reads == 1
            age = self.reads if mode in {"changed_time", "mixed_repeat", "mixed_new"} else 1
            post_id = 101 if mode == "new_id" and not first else 100
            linked = not ((mode == "gained_link" and first) or (mode == "lost_link" and not first))
            rows = [
                [
                    {"text": f"Post {age}m", "text_truncated": False},
                    {"text": f"https://x.com/author/status/{post_id}", "text_truncated": False}
                    if linked
                    else None,
                ]
            ]
            if mode == "mixed_repeat" or (mode == "mixed_new" and not first):
                rows.append([{"text": "Unlinked ad", "text_truncated": False}, None])
            if mode == "empty_then_repeat" and self.reads == 2:
                rows = []
            raw = {
                "status": "extracted",
                "source_name": "Home",
                "rows": rows,
                "source_nodes": 2,
                "source_scan_limit_reached": False,
                "row_nodes": len(rows),
                "row_scan_limit_reached": False,
                "omitted_rows": 0,
            }
            result = extracted_observation(raw, request, observed.revision)
            return observed.model_copy(update={"extraction": result})

    provider = Provider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == "insufficient_evidence"
        assert provider.reads == reads
        assert len(provider.actions) == scrolls
        assert state["feed"]["retries"] == retries
        assert state["feed"]["windows"] == reads - retries
        assert state["feed"]["post_ids"] == ids
        assert len(state["feed"]["evidence_call_ids"]) == len(ids)
        report = feed_report_control(state)
        assert "feed repeated" in report
        assert "Unlinked ad" not in report and "Post 1m" not in report
        assert checkpoint.working_state["browser_workflow_report_only"]
        assert not await app.approvals.list_pending(run_id=run_id)


class SlowStartProvider(FeedProvider):
    """The first home navigations outlast the tool's time allowance."""

    def __init__(self, *, timeouts: int) -> None:
        super().__init__()
        self.timeouts = timeouts

    async def navigate(self, url: str) -> BrowserObservation:
        self.navigations.append(url)
        if len(self.navigations) <= self.timeouts:
            raise TimeoutError
        return self._observation(url)


async def test_home_navigation_that_times_out_is_retried_before_collection() -> None:
    # Production 2026-11-12: acquiring and verifying the signed-in browser took 25 of
    # the first call's 30 seconds, the home navigation timed out, and the briefing
    # stopped with nearly all of its collection ceiling unspent.
    provider = SlowStartProvider(timeouts=1)
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == "verified", "one slow home navigation ended the briefing"
        assert provider.navigations == ["https://x.com/home"] * 2
        assert len(state["feed"]["post_ids"]) == 6


async def test_home_navigation_that_keeps_timing_out_stops_bounded() -> None:
    provider = SlowStartProvider(timeouts=100)
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        state = checkpoint.working_state["browser_workflow"]
        assert state["status"] == "unverified"
        assert provider.navigations == ["https://x.com/home"] * 3
        assert not provider.reads and not provider.actions


async def test_stale_extraction_recovers_with_fresh_evidence() -> None:
    class Provider(FeedProvider):
        stale = True

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            if self.stale:
                self.stale = False
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            return await super().extract(request)

    provider = Provider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        assert checkpoint.working_state["browser_workflow"]["status"] == "verified"
        assert checkpoint.working_state["browser_recovery_reads"] == 1
        assert (
            checkpoint.working_state["browser_workflow"]["calls"]
            == (await app.runs.get(run_id)).tool_call_count
        )
        assert len(provider.actions) == 1


@pytest.mark.parametrize("phase", ["navigate", "extract", "scroll", "final_extract"])
async def test_verified_authentication_resumes_without_reply_or_replaying_scroll(
    phase: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta
    from typing import cast
    from uuid import UUID

    from agent_core.application.browser_continuation import VerifiedBrowserRunResumer
    from agent_core.domain.browser import BrowserAuthenticationRecord, BrowserAuthenticationStatus

    class Provider(FeedProvider):
        interrupted = False

        def interrupt_once(self, stage: str) -> None:
            if stage == phase and not self.interrupted:
                self.interrupted = True
                raise BrowserProviderError("tool.browser.needs_user", retryable=False)

        async def navigate(self, url: str) -> BrowserObservation:
            self.interrupt_once("navigate")
            return await super().navigate(url)

        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            if self.reads:
                self.interrupt_once("extract")
                self.interrupt_once("final_extract")
            return await super().extract(request)

        async def act(
            self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
        ) -> BrowserObservation:
            observed = await super().act(action, constraint=constraint)
            self.interrupt_once("scroll")
            if phase == "final_extract":
                raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)
            return observed

    captured = capture_feed_reports(monkeypatch)
    provider = Provider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.WAITING_FOR_USER
        ceremony_id = UUID(int=88559)
        now = app.clock.now()
        async with app.uow_factory() as uow:
            before = await uow.checkpoints.latest(run_id)
            assert before is not None
            old_evidence = (
                before.working_state["browser_workflow"]
                .get("feed", {})
                .get("evidence_call_ids", [])
            )
            profile = await uow.browser_profiles.get(PROFILE_ID, app.principal)
            await uow.browser_authentications.create(
                BrowserAuthenticationRecord(
                    id=ceremony_id,
                    profile_id=PROFILE_ID,
                    tenant_id=profile.tenant_id,
                    principal_id=profile.principal_id,
                    status=BrowserAuthenticationStatus.READY,
                    created_at=now,
                    updated_at=now,
                    expires_at=now + timedelta(minutes=5),
                )
            )
            await uow.browser_profiles.advance_generation(
                PROFILE_ID, app.principal, expected_generation=profile.generation, updated_at=now
            )
        resumer = cast(VerifiedBrowserRunResumer, app.services.runs)
        assert await resumer.resume_verified_browser_authentication(
            app.principal, run_id, ceremony_id
        )
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        assert not await resumer.resume_verified_browser_authentication(
            app.principal, run_id, ceremony_id
        )
        async with app.uow_factory() as uow:
            after = await uow.checkpoints.latest(run_id)
        assert after is not None
        state = after.working_state["browser_workflow"]
        assert state["status"] == (
            "uncertain_scroll" if phase in {"scroll", "final_extract"} else "verified"
        )
        assert not set(old_evidence) & set(state["feed"]["evidence_call_ids"])
        assert len(captured) == 1
        for item in captured[0].conversation:
            if isinstance(item, ToolResultItem) and item.call_id in old_evidence:
                assert "Observed post" not in item.model_dump_json()
        assert "Observed post" in captured[0].model_dump_json()
        assert len(provider.actions) == (2 if phase == "extract" else 1)
        events = await app.runs.events(run_id)
        assert sum(event.event_type == "run.waiting_for_user" for event in events) == 1
        assert sum(event.event_type == "user.message.created" for event in events) == 1


async def test_sign_in_wait_does_not_spend_the_feed_collection_ceiling() -> None:
    """The 2026-10-17 briefing: a three-minute sign-in left the 180-second ceiling spent."""
    from datetime import timedelta
    from typing import cast
    from uuid import UUID

    from agent_core.adapters.determinism import FixedClock
    from agent_core.application.browser_continuation import VerifiedBrowserRunResumer
    from agent_core.domain.browser import BrowserAuthenticationRecord, BrowserAuthenticationStatus

    class Provider(FeedProvider):
        signed_out = True

        async def navigate(self, url: str) -> BrowserObservation:
            """Report a signed-out profile once, then behave like the fixture."""
            if self.signed_out:
                self.signed_out = False
                raise BrowserProviderError("tool.browser.authentication_required", retryable=False)
            return await super().navigate(url)

    provider = Provider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.WAITING_FOR_USER
        # The owner takes longer to sign in than the recipe allows for collection.
        cast(FixedClock, app.clock).advance(timedelta(seconds=200))
        ceremony_id = UUID(int=88560)
        now = app.clock.now()
        async with app.uow_factory() as uow:
            profile = await uow.browser_profiles.get(PROFILE_ID, app.principal)
            await uow.browser_authentications.create(
                BrowserAuthenticationRecord(
                    id=ceremony_id,
                    profile_id=PROFILE_ID,
                    tenant_id=profile.tenant_id,
                    principal_id=profile.principal_id,
                    status=BrowserAuthenticationStatus.READY,
                    created_at=now,
                    updated_at=now,
                    expires_at=now + timedelta(minutes=5),
                )
            )
            await uow.browser_profiles.advance_generation(
                PROFILE_ID, app.principal, expected_generation=profile.generation, updated_at=now
            )
        resumer = cast(VerifiedBrowserRunResumer, app.services.runs)
        assert await resumer.resume_verified_browser_authentication(
            app.principal, run_id, ceremony_id
        )
        assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            after = await uow.checkpoints.latest(run_id)
        assert after is not None
        state = after.working_state["browser_workflow"]
        assert state["status"] == "verified", state["status"]
        assert len(state["feed"]["post_ids"]) == 6
        assert "suspended_at" not in state


def test_feed_report_names_the_reason_collection_stopped() -> None:
    """A stopped collection tells the briefing why, so the owner need not dig."""
    from agent_core.runtime.browser_feed import feed_report_control

    text = feed_report_control({"status": "bounded_stop", "feed": {}})
    assert "Collection outcome: bounded_stop" in text
    assert "ran out of its time or call ceiling" in text
    assert "say why collection stopped" in text
    partial = feed_report_control({"status": "insufficient_evidence", "feed": {}})
    assert "without enough linked-post evidence" in partial
    verified = feed_report_control(
        {"status": "verified", "feed": {"post_ids": [str(i) for i in range(1, 7)]}}
    )
    assert "Collection outcome: verified; unique linked posts: 6" in verified
    assert "ran out of" not in verified


@pytest.mark.parametrize(
    "intent", [INTENT + " Then follow someone.", "Do not " + INTENT, "Give me public X trends."]
)
async def test_nonmatching_owner_intent_cannot_select_the_briefing(intent: str) -> None:
    provider = FeedProvider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        await app.runs.submit(intent, session.id)
    assert provider.navigations == []


async def test_long_schedule_intent_is_matched_exactly_by_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    import agent_core.bootstrap as bootstrap

    instruction = "Read my personalized X feed. " + "Use observed evidence only. " * 40
    catalog = load_config_document(
        load_settings(base_environment()), "runtime/browser-workflows.yaml"
    )
    catalog["recipes"][0]["intent_sha256"] = [
        hashlib.sha256(" ".join(instruction.casefold().split()).rstrip(".!?").encode()).hexdigest()
    ]
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, relative: (
            catalog
            if relative == "runtime/browser-workflows.yaml"
            else load_config_document(settings, relative)
        ),
    )
    provider = FeedProvider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(instruction, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        assert len(provider.actions) == 1


def capture_feed_reports(monkeypatch: pytest.MonkeyPatch) -> list[ModelRequest]:
    import agent_core.runtime.loop as loop

    original = loop._synthesis_only_request
    captured: list[ModelRequest] = []

    def capture(
        request: ModelRequest, dimension: str, workflow: dict[str, Any] | None = None
    ) -> ModelRequest:
        result = original(request, dimension, workflow)
        captured.append(result)
        return result

    monkeypatch.setattr(loop, "_synthesis_only_request", capture)
    return captured


async def test_final_report_has_no_tools_and_only_current_feed_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.messages import UserMessage
    from agent_core.domain.policies import TrustLevel

    captured = capture_feed_reports(monkeypatch)
    async with feed_app(FeedProvider()) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        await app.runs.submit(INTENT, session.id)
    assert len(captured) == 1 and captured[0].tool_choice == "none"
    control = captured[0].conversation[-1]
    assert isinstance(control, UserMessage)
    assert control.trust is TrustLevel.PLATFORM
    text = " ".join(part.text for part in control.content if isinstance(part, TextPart))
    assert "unique linked posts: 6" in text and "not all X activity" in text
    assert "Observed post" not in text
    results = [item for item in captured[0].conversation if isinstance(item, ToolResultItem)]
    assert results and all(item.trust is TrustLevel.EXTERNAL_UNTRUSTED for item in results)
    # ADR-0258: each workflow read names the event a working-state fact cites.
    assert all(item.source_event_sequence is not None for item in results)
    assert "Your Home Timeline" not in captured[0].model_dump_json()
    assert all(f"Observed post {i}:" in captured[0].model_dump_json() for i in range(6))


async def test_replayed_feed_without_event_receipts_counts_intact_results_after_the_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.runs import RunCheckpoint
    from agent_core.runtime import browser_feed

    project = browser_feed.feed_report_checkpoint

    def replay(saved: RunCheckpoint) -> browser_feed.FeedReport:
        conversation = [
            item.model_copy(update={"source_event_sequence": None})
            if isinstance(item, ToolResultItem)
            else item
            for item in saved.conversation
        ]
        return project(saved.model_copy(update={"conversation": conversation}))

    monkeypatch.setattr(browser_feed, "feed_report_checkpoint", replay)
    captured = capture_feed_reports(monkeypatch)
    async with feed_app(FeedProvider()) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        await app.runs.submit(INTENT, session.id)
    [report] = captured
    assert int(report.metadata["region_a_items"]) > 0
    rendered = report.model_dump_json()
    assert all(f"Observed post {i}:" in rendered for i in range(6))
    assert "Collection outcome: verified; unique linked posts: 6" in rendered


@pytest.mark.parametrize("delimiter", ["?", "#"])
async def test_briefing_recounts_legacy_links_before_reporting(
    monkeypatch: pytest.MonkeyPatch, delimiter: str
) -> None:
    from agent_core.domain.messages import UserMessage
    from agent_core.runtime import browser_feed

    class LegacyFeed(FeedProvider):
        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            observed = await super().extract(request)
            if self.reads != 1:
                return observed
            return BrowserObservation.model_validate_json(
                observed.model_dump_json().replace("/status/100", "/status/100" + delimiter)
            )

    # The earlier worker counted the first window with the old URL rules.
    provider = LegacyFeed()
    current = browser_feed._post_id

    def during_upgrade(url: str) -> str | None:
        return current(url.rstrip("?#") if provider.reads == 1 else url)

    monkeypatch.setattr(browser_feed, "_post_id", during_upgrade)
    captured = capture_feed_reports(monkeypatch)
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        await app.runs.submit(INTENT, session.id)
    [report] = captured
    assert len(provider.actions) == 1 and provider.reads == 2
    assert report.tool_choice == "none"
    assert "Observed post 0:" not in report.model_dump_json()
    control = report.conversation[-1]
    assert isinstance(control, UserMessage)
    text = " ".join(part.text for part in control.content if isinstance(part, TextPart))
    assert "unique linked posts: 5" in text
    assert "Collection outcome: insufficient_evidence" in text
    assert "fewer than six qualifying posts remain in this report" in text
    assert "observed set: 101, 102, 103, 104, 105." in text


async def test_briefing_does_not_count_results_replaced_by_budget_pointers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.context.builder import BudgetedContextBuilder
    from agent_core.domain.context import ContextPlan
    from agent_core.domain.messages import ConversationItem

    truncate = BudgetedContextBuilder._truncate_tool_results

    def tiny_budget(
        self: BudgetedContextBuilder, items: list[ConversationItem], plan: ContextPlan
    ) -> tuple[list[ConversationItem], set[int]]:
        budget = plan.budget.model_copy(update={"tool_result_tokens": 1})
        return truncate(self, items, plan.model_copy(update={"budget": budget}))

    monkeypatch.setattr(BudgetedContextBuilder, "_truncate_tool_results", tiny_budget)
    captured = capture_feed_reports(monkeypatch)
    async with feed_app(FeedProvider()) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        await app.runs.submit(INTENT, session.id)
    [report] = captured
    rendered = report.model_dump_json()
    assert "tool result truncated" in rendered and "Observed post" not in rendered
    assert "unique linked posts: 0" in rendered
    assert "Collection outcome: insufficient_evidence" in rendered


async def test_briefing_filters_mixed_rows_without_changing_checkpoint_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from agent_core.context.history import validate_tool_pairs

    class Provider(FeedProvider):
        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            observed = await super().extract(request)
            extraction = observed.extraction
            assert extraction is not None
            first, second, third = extraction.rows
            partial = first.cells[0].model_copy(update={"status": "truncated", "value": None})
            missing = third.cells[1].model_copy(
                update={"status": "missing", "value": None, "text": ""}
            )
            rows = (
                first.model_copy(
                    update={"cells": (partial, first.cells[1]), "schema_valid": False}
                ),
                second.model_copy(update={"cells": (second.cells[0], first.cells[1])}),
                third.model_copy(
                    update={"cells": (third.cells[0], missing), "schema_valid": False}
                ),
            )
            return observed.model_copy(
                update={"extraction": extraction.model_copy(update={"rows": rows})}
            )

    captured = capture_feed_reports(monkeypatch)
    async with feed_app(Provider()) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        async with app.uow_factory() as uow:
            saved = await uow.checkpoints.latest(run_id)
    assert saved is not None
    assert (
        "Observed post 1:" in saved.model_dump_json()
        and "Observed post 2:" in saved.model_dump_json()
    )
    assert len(captured) == 1
    request = captured[0]
    validate_tool_pairs(request.conversation)
    assert "Observed post 1:" not in request.model_dump_json()
    assert "Observed post 2:" not in request.model_dump_json()
    feed = saved.working_state["browser_workflow"]["feed"]
    assert feed["post_ids"] == ["100", "103", "106", "109"]
    results = {
        item.call_id: item for item in request.conversation if isinstance(item, ToolResultItem)
    }
    for window, call_id in enumerate(feed["evidence_call_ids"]):
        item = results[call_id]
        assert isinstance(item.content[0], TextPart)
        opening, payload, closing = item.content[0].text.split("\n")
        assert opening.startswith('<untrusted trust="external_untrusted"')
        assert closing.startswith("</untrusted:")
        assert json.loads(payload) == [
            {
                "excerpt": f"Observed post {3 * window}: agent tooling and model serving.",
                "truncated": True,
                "url": f"https://x.com/author/status/{100 + 3 * window}",
            }
        ]


@pytest.mark.parametrize("startup_failures", [0, 1, 2, 3])
async def test_materialized_morning_schedule_finishes_with_its_read_scope_and_budget(
    startup_failures: int,
) -> None:
    from dataclasses import replace
    from typing import cast

    from agent_core.adapters.browser.hosted_provider import SessionBoundHostedBrowserProvider
    from agent_core.adapters.identity import StaticSchedulePrincipalDirectory
    from agent_core.adapters.schedule_admission import AllowScheduleAdmissionController
    from agent_core.domain.schedules import ScheduleDefinition
    from agent_core.runtime.checkpoints import DurableCheckpointSeeder
    from agent_core.scheduling.materializer import ScheduleMaterializer
    from agent_core.tools.browser_navigate import BrowserNavigateTool
    from agent_core.tools.registry import RegisteredTool
    from tests.gates.test_schedule_api_m11 import _definition
    from tests.unit.test_browser_composition import session_bound_hosted_settings
    from tests.unit.test_hosted_browser_provider import FakeSessions

    provider = FeedProvider()
    async with build(
        settings=replace(session_bound_hosted_settings(), browser_feed_workflow_enabled=True),
        fixed_clock_at=GRANT_NOW,
        script=FakeModelScript(turns=[ScriptedTurn(text="Observed-feed briefing.")]),
    ) as app:
        await seed_feed_profile(app)

        class Sessions(FakeSessions):
            acquire_attempts = 0

            async def acquire(self, *args: Any, **kwargs: Any) -> BrowserLease:
                self.acquire_attempts += 1
                if self.acquire_attempts <= startup_failures:
                    raise BrowserProviderError("tool.browser.provider_unavailable", retryable=True)
                return await super().acquire(*args, **kwargs)

            async def navigate(self, lease_ref: str, url: str) -> BrowserObservation:
                return await provider.navigate(url)

            async def observe(self, lease_ref: str) -> BrowserObservation:
                return await provider.observe()

            async def extract(
                self, lease_ref: str, request: BrowserExtractionRequest
            ) -> BrowserObservation:
                return await provider.extract(request)

            async def act(
                self,
                lease_ref: str,
                action: BrowserAction,
                *,
                sequence: int,
                constraint: BrowserDispatchConstraint | None = None,
            ) -> BrowserObservation:
                return await provider.act(action, constraint=constraint)

        registered = cast(RegisteredTool, app.tool_pipeline._registry.get("browser.navigate"))
        tool = cast(BrowserNavigateTool, registered.implementation)
        hosted = cast(SessionBoundHostedBrowserProvider, tool._provider)
        sessions = Sessions()
        hosted._sessions = sessions
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        definition = ScheduleDefinition.model_validate(
            {
                **_definition(),
                "instruction": INTENT,
                "agent_id": str(session.agent_id),
                "agent_version": session.agent_version,
                "requested_scopes": ["browser.profile.read"],
                "browser_profile_id": str(PROFILE_ID),
                "run_timeout_seconds": 300,
                "cadence": {"kind": "ONCE", "at": GRANT_NOW.isoformat()},
                "limits": {
                    "max_steps": 32,
                    "max_tool_calls": 64,
                    "max_model_calls": 24,
                    "max_cost": "5",
                    "synthesis_reserve_steps": 2,
                    "synthesis_reserve_model_calls": 2,
                    "synthesis_reserve_cost": "1",
                },
            }
        )
        record = await app.services.schedules.create(app.principal, definition, "morning-test")
        materializer = ScheduleMaterializer(
            uow_factory=app.uow_factory,
            principals=StaticSchedulePrincipalDirectory(app.principal),
            admission=AllowScheduleAdmissionController(),
            clock=app.clock,
            ids=app.ids,
            seed_checkpoint=DurableCheckpointSeeder(app.clock),
        )
        occurrence = await materializer.materialize(record.schedule.id)
        assert occurrence is not None and occurrence.run_id is not None
        await app.executor.execute(occurrence.run_id)
        run = await app.runs.get(occurrence.run_id)
        assert run.status is RunStatus.COMPLETED, run.failure
        assert run.principal_scopes == {"browser.profile.read"}
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run.id)
        assert checkpoint is not None
        assert checkpoint.working_state["browser_workflow"]["status"] == (
            "verified" if startup_failures < 3 else "unverified"
        )
        assert sessions.acquire_attempts == min(startup_failures + 1, 3)
        assert run.tool_call_count < 32 and run.model_call_count == 1
        assert len(provider.actions) == (1 if startup_failures < 3 else 0)
        assert not await app.approvals.list_pending(run_id=run.id)


async def test_retry_rechecks_workflow_deadline_before_another_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_core.bootstrap as bootstrap

    catalog = load_config_document(
        load_settings(base_environment()), "runtime/browser-workflows.yaml"
    )
    catalog["recipes"][0]["maximum_seconds"] = 1
    monkeypatch.setattr(
        bootstrap,
        "load_config_document",
        lambda settings, relative: (
            catalog
            if relative == "runtime/browser-workflows.yaml"
            else load_config_document(settings, relative)
        ),
    )
    provider = FeedProvider(empty_reads=100)
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.COMPLETED
        async with app.uow_factory() as uow:
            checkpoint = await uow.checkpoints.latest(run_id)
        assert checkpoint is not None
        assert checkpoint.working_state["browser_workflow"]["status"] == "bounded_stop"
        assert provider.reads == 1 and not provider.actions


async def test_cancelling_during_feed_read_stops_before_scroll() -> None:
    from agent_core.domain.errors import RunCancelledError

    class Provider(FeedProvider):
        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            raise RunCancelledError("cancelled")

    provider = Provider()
    async with feed_app(provider) as app:
        session = await app.services.sessions.create(
            app.principal, "general", {}, browser_profile_id=PROFILE_ID
        )
        run_id = await app.runs.submit(INTENT, session.id)
        assert (await app.runs.get(run_id)).status is RunStatus.CANCELLED
        assert not provider.actions


@pytest.mark.parametrize(
    "url",
    [
        "https://[",
        "https://other.example/author/status/1",
        "https://x.com/author",
        "https://x.com/author/status/1?token=secret",
        "https://x.com/author/status/1?",
        "https://x.com/author/status/1#",
        "https://x.com/author/status/1\n2",
        " https://x.com/author/status/1",
        "https://" + "fixture:fixture@x.com/author/status/1",
    ],
)
async def test_malformed_or_non_post_links_never_count_as_feed_evidence(url: str) -> None:
    from agent_core.runtime.browser_feed import FIELDS, post_ids

    observed = await FeedProvider().extract(
        BrowserExtractionRequest.model_validate(
            {
                "kind": "articles",
                "expected_revision": "before",
                "fields": FIELDS,
                "row_limit": 3,
            }
        )
    )
    extracted = observed.extraction
    assert extracted is not None
    row = extracted.rows[0]
    row = row.model_copy(
        update={
            "cells": (
                row.cells[0],
                row.cells[1].model_copy(update={"value": url, "text": url}),
            )
        }
    )
    observed = observed.model_copy(
        update={"extraction": extracted.model_copy(update={"rows": (row,)})}
    )
    assert post_ids(observed) == []


async def test_feed_rejects_a_link_value_that_disagrees_with_the_extracted_url() -> None:
    from agent_core.runtime.browser_feed import FIELDS, post_ids

    observed = await FeedProvider().extract(
        BrowserExtractionRequest.model_validate(
            {"kind": "articles", "expected_revision": "before", "fields": FIELDS, "row_limit": 3}
        )
    )
    extracted = observed.extraction
    assert extracted is not None
    first, *rest = extracted.rows
    excerpt, link = first.cells
    changed = link.model_copy(update={"value": "https://x.com/other/status/999"})
    row = first.model_copy(update={"cells": (excerpt, changed)})
    observed = observed.model_copy(
        update={"extraction": extracted.model_copy(update={"rows": (row, *rest)})}
    )
    assert post_ids(observed) == ["101", "102"]


@pytest.mark.parametrize("change", ["legacy", "mixed", "selector", "oversized", "foreign_revision"])
async def test_article_tool_preserves_pinned_validation_and_revision_boundaries(
    change: str,
) -> None:
    from agent_core.runtime.browser_feed import FIELDS
    from agent_core.tools.browser_observe import ArticleBrowserObserveTool, BrowserObserveTool
    from tests.contract.support import tool_context

    class Provider(FeedProvider):
        async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
            if request.expected_revision != "current":
                raise BrowserProviderError("tool.browser.page_changed", retryable=False)
            return await super().extract(request)

    provider = Provider()
    arguments: dict[str, Any] = {
        "extract": {
            "kind": "articles",
            "expected_revision": "current",
            "fields": FIELDS,
            "row_limit": 3,
        }
    }
    if change == "mixed":
        arguments["wait_for"] = {"role": "button", "name": "Like"}
    elif change == "selector":
        arguments["extract"]["selector"] = "#private"
    elif change == "oversized":
        arguments["extract"]["row_limit"] = 51
    elif change == "foreign_revision":
        arguments["extract"]["expected_revision"] = "foreign"
    tool = (
        BrowserObserveTool(provider) if change == "legacy" else ArticleBrowserObserveTool(provider)
    )
    result = await tool.execute(arguments, tool_context())
    assert not result.ok and result.failure is not None
    assert result.failure.reason_code == (
        "tool.browser.page_changed" if change == "foreign_revision" else "tool.arguments_invalid"
    )
    assert provider.reads == 0 and not provider.actions
    if change != "foreign_revision":
        assert not provider.execution_contexts
