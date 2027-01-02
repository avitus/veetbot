"""Rendered failure evidence stops a recipe without repeating its server effect."""

from copy import deepcopy

import pytest
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

import agent_core.bootstrap as bootstrap
from agent_core.config import load_config_document, load_settings
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.browser import (
    BrowserAction,
    BrowserDispatchConstraint,
    BrowserObservation,
    BrowserProfile,
    BrowserProfileStatus,
    BrowserProviderError,
)
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import PROFILE_ID
from tests.unit.test_browser_runtime_real_chromium import browsing, html
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_browser_workflow_destination_recheck import completion_catalog
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment


@pytest.mark.parametrize("lost_response", [False, True])
@pytest.mark.parametrize(
    "markup,expected,guarded",
    [
        ("<p>Report rejected</p>", "observed_failure", False),
        ("<p>Report ready</p><p>Report rejected</p>", "unverified", False),
        ("<p>Pending</p><p hidden>Report rejected</p>", "unverified", False),
        ("<p>Account B</p><p>Report ready</p>", "unverified", True),
        ("<p>Account B</p><p>Report rejected</p>", "unverified", True),
        ("<p>Report ready</p>", "unverified", True),
        ("<p>Account A</p><p>Report rejected</p>", "observed_failure", True),
        ("<p>Account A</p><p>Report ready</p>", "verified", True),
    ],
)
async def test_rendered_failure_does_not_advance_or_repeat_the_action(
    monkeypatch: pytest.MonkeyPatch, lost_response: bool, markup: str, expected: str, guarded: bool
) -> None:
    await check_receipt(
        monkeypatch, lost_response, markup, expected, "precondition" if guarded else "none"
    )


@pytest.mark.parametrize("route", ["destination", "branch"])
@pytest.mark.parametrize("lost_response", [False, True])
@pytest.mark.parametrize(
    "markup,expected",
    [
        ("<p>Account unavailable</p><p>Report ready</p>", "unverified"),
        ("<p>Account unavailable</p><p>Report rejected</p>", "unverified"),
        ("<p>Report ready</p>", "unverified"),
        ("<p>Account ready</p><p>Report ready</p>", "verified"),
        ("<p>Account ready</p><p>Report rejected</p>", "observed_failure"),
    ],
)
async def test_rendered_destination_at_completion(
    monkeypatch: pytest.MonkeyPatch, lost_response: bool, markup: str, expected: str, route: str
) -> None:
    await check_receipt(monkeypatch, lost_response, markup, expected, route)


async def check_receipt(
    monkeypatch: pytest.MonkeyPatch, lost_response: bool, markup: str, expected: str, guard: str
) -> None:
    effects: list[bool] = []
    destination = guard in {"destination", "branch"}
    account = "Account ready" if destination else "Account A"
    initial = "Report closed" if guard == "branch" else "Pending"

    async def home(request: Request) -> Response:
        del request
        return html(
            '<button id="open">Open activity</button>'
            f'<section id="status"><p>{account}</p><p>{initial}</p></section>',
            script="document.querySelector('#open').onclick = async () => {"
            "await fetch('/effect', {method:'POST'});"
            f"document.querySelector('#status').innerHTML = '{markup}';"
            "};",
        )

    async def effect(request: Request) -> Response:
        del request
        effects.append(True)
        return Response("ok")

    async with browsing([Route("/account", home), Route("/effect", effect, methods=["POST"])]) as (
        site,
        runtime,
    ):
        catalog = completion_catalog(guard) if destination else deepcopy(CATALOG)
        recipe = catalog["recipes"][0]
        recipe["origin"] = site.origin
        recipe["steps"][0]["url"] = site.url("/account")
        action = recipe["steps"][-1]
        action["role"] = "button"
        action["postcondition"]["failure_evidence"] = {"kind": "text", "text": "Report rejected"}
        if expected != "verified":
            # An unguarded next step would request approval if the runner advanced.
            next_action = deepcopy(CATALOG["recipes"][0]["steps"][1])
            next_action["role"] = "button"
            recipe["steps"].append(next_action)
        if guard == "precondition":
            action["precondition"] = {
                "evidence": {"kind": "text", "text": "Account A"},
                "failure_evidence": {"kind": "text", "text": "Account B"},
                "timeout_ms": 0,
            }
            action["recheck_precondition"] = True
            action["recheck_precondition_on_completion"] = True
        monkeypatch.setattr(
            bootstrap,
            "load_config_document",
            lambda settings, path: (
                catalog
                if path == "runtime/browser-workflows.yaml"
                else load_config_document(settings, path)
            ),
        )

        class Provider(FakeBrowserProvider):
            async def navigate(self, url: str) -> BrowserObservation:
                return await runtime.navigate(url)

            async def observe(self) -> BrowserObservation:
                self.observation_count += 1
                return await runtime.observe()

            async def act(
                self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
            ) -> BrowserObservation:
                self.actions.append(action)
                result = await runtime.act(action, constraint=constraint)
                if lost_response:
                    raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)
                return result

        provider = Provider(allowed_origins=(site.origin,))
        async with bootstrap.build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=FakeModelScript(
                turns=[
                    ScriptedTurn(
                        text="Reported the observed outcome.",
                        context_contains="Report rejected"
                        if expected == "observed_failure"
                        else None,
                    )
                ]
            ),
            enabled_tools=["browser.navigate", "browser.observe", "browser.act"],
            browser_provider_override=provider,
        ) as app:
            async with app.uow_factory() as uow:
                await uow.browser_profiles.create(
                    BrowserProfile(
                        id=PROFILE_ID,
                        tenant_id=app.principal.tenant_id,
                        principal_id=app.principal.principal_id,
                        provider_name="hosted-isolated",
                        provider_ref="fixture",
                        allowed_origins=(site.origin,),
                        status=BrowserProfileStatus.READY,
                        generation=1,
                        encryption_key_version="key-v1",
                        created_at=app.clock.now(),
                        updated_at=app.clock.now(),
                    )
                )
            session = await app.services.sessions.create(
                app.principal, "general", {}, browser_profile_id=PROFILE_ID
            )
            run_id = await app.runs.submit("Read my saved report.", session.id)
            approvals = await app.approvals.list_pending(run_id=run_id)
            assert len(approvals) == 1
            assert not effects and not provider.actions
            await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
            assert not await app.approvals.list_pending(run_id=run_id)
            assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
            assert not await app.approvals.list_pending(run_id=run_id)
            async with app.uow_factory() as uow:
                saved = await uow.checkpoints.latest(run_id)
            assert saved is not None
            assert saved.working_state["browser_workflow"]["status"] == expected
            completed = 1 + int(guard == "branch") + int(expected == "verified")
            assert saved.working_state["browser_workflow"]["completed_steps"] == completed
            assert saved.working_state["browser_workflow_report_only"]
        assert effects == [True]
        assert len(provider.actions) == 1
        if expected == "observed_failure" and not lost_response:
            assert provider.observation_count == 1 + int(guard != "none") + int(guard == "branch")
