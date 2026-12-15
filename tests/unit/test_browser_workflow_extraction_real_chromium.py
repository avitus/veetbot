"""Workflow extraction refreshes real page evidence without replaying prior writes."""

from copy import deepcopy
from typing import Any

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
from agent_core.domain.browser_extraction import BrowserExtractionRequest
from agent_core.domain.messages import FakeModelScript, ScriptedTurn, ToolCallItem
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import PROFILE_ID
from tests.unit.test_browser_runtime_real_chromium import browsing, html
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_browser_workflow_extraction import EXTRACT
from tests.unit.test_browser_workflows import CATALOG
from tests.unit.test_config import base_environment


@pytest.mark.parametrize(
    "mode",
    [
        "read",
        "shadow",
        "action",
        "lost_response",
        "stale_extract",
        "recover",
        "recover_shadow",
        "recover_action",
        "recover_lost_response",
        "recover_always",
        "wait_delayed",
        "wait_failed",
        "wait_missing",
        "wait_conflict",
        "wait_row",
        "wait_row_recheck",
        "wait_row_held",
        "recover_wait_failed",
        "recover_wait_lost_response",
    ],
)
async def test_reviewed_extraction_uses_fresh_real_page_evidence(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    effects: list[bool] = []
    waiting = "wait_" in mode
    row_wait = mode.startswith("wait_row")
    stopped = {
        "wait_failed": "observed_failure",
        "wait_missing": "unverified",
        "wait_conflict": "unverified",
        "wait_row_recheck": "unverified",
        "recover_wait_failed": "observed_failure",
        "stale_extract": "unverified",
        "recover_always": "unverified",
    }

    async def home(request: Request) -> Response:
        del request
        return html(
            '<button id="open">Open activity</button>'
            '<p id="loaded">Loading</p>'
            '<p id="status">Pending</p><div id="host"></div>',
            script="const host = document.querySelector('#host'); const root = "
            + (
                "host.attachShadow({mode:'open'});"
                if mode in {"shadow", "recover_shadow", "wait_row_held"}
                else "host;"
            )
            + """
            root.innerHTML = '<table><tr><td>Old</td></tr></table>';
            document.querySelector('#open').onclick = async () => {
                await fetch('/effect', {method:'POST'});
                document.querySelector('#status').textContent = 'Report ready';
            };
            """,
        )

    async def effect(request: Request) -> Response:
        del request
        effects.append(True)
        return Response("ok")

    async with browsing([Route("/account", home), Route("/effect", effect, methods=["POST"])]) as (
        site,
        runtime,
    ):
        catalog = deepcopy(CATALOG)
        recipe = catalog["recipes"][0]
        recipe["origin"] = site.origin
        recipe["steps"][0]["url"] = site.url("/account")
        recipe["steps"][1]["role"] = "button"
        has_action = mode in {
            "action",
            "lost_response",
            "recover_action",
            "recover_lost_response",
            "recover_wait_lost_response",
        }
        if not has_action:
            recipe["steps"] = recipe["steps"][:1]
        extraction: dict[str, Any] = deepcopy(EXTRACT)
        if mode.startswith("recover"):
            extraction["retry_stale"] = True
        if waiting:
            extraction["wait_before_extract"] = {
                "evidence": {
                    "kind": "row",
                    "collection_kind": "table",
                    "fields": [{"name": "item", "column": 0, "type": "string", "value": "New"}],
                }
                if row_wait
                else {"kind": "text", "text": "Loaded"},
                "failure_evidence": {"kind": "text", "text": "Unavailable"},
                "timeout_ms": 1500 if mode == "wait_delayed" or row_wait else 0,
            }
            if mode in {"wait_row_recheck", "wait_row_held"}:
                extraction["recheck_readiness"] = True
        recipe["steps"].append(extraction)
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
            def __init__(self) -> None:
                super().__init__(allowed_origins=(site.origin,))
                self.reads: list[BrowserObservation] = []
                self.requests: list[BrowserExtractionRequest] = []
                self.extracted: BrowserObservation | None = None

            async def navigate(self, url: str) -> BrowserObservation:
                previous = await runtime.navigate(url)
                await runtime._current_page().evaluate("""() => {
                    const host = document.querySelector('#host');
                    (host.shadowRoot || host).querySelector('td').textContent = 'New';
                }""")
                # Retire navigation's revision as another live read would.
                if waiting and mode not in {"wait_delayed", "wait_missing"}:
                    marker = {"wait_failed": "Unavailable", "wait_conflict": "Loaded\nUnavailable"}
                    await (
                        runtime._current_page()
                        .locator("#loaded")
                        .evaluate(
                            "(node, text) => node.innerText = text", marker.get(mode, "Loaded")
                        )
                    )
                await runtime.observe()
                return previous

            async def observe(self) -> BrowserObservation:
                observed = await runtime.observe()
                self.reads.append(observed)
                if mode == "wait_delayed" and len(self.reads) == 1:
                    await runtime._current_page().evaluate("""() => setTimeout(() => {
                        document.querySelector('#loaded').textContent = 'Loaded';
                        document.querySelector('td').textContent = 'Final';
                    }, 100)""")
                return observed

            async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
                self.requests.append(request)
                if mode in {"stale_extract", "recover_always"} or (
                    mode.startswith("recover") and len(self.requests) == 1
                ):
                    await runtime._current_page().evaluate("""() => {
                        const host = document.querySelector('#host');
                        (host.shadowRoot || host).querySelector('td').textContent = 'Recovered';
                    }""")
                    if mode == "recover_wait_failed":
                        await (
                            runtime._current_page()
                            .locator("#loaded")
                            .evaluate("node => node.textContent = 'Unavailable'")
                        )
                    await runtime.observe()
                if mode in {"wait_row", "wait_row_recheck"} and len(self.requests) == 2:
                    assert self.extracted is not None
                    assert request.expected_revision == self.extracted.revision
                    await (
                        runtime._current_page()
                        .locator("td")
                        .evaluate("node => node.textContent = 'Final'")
                    )
                self.extracted = await runtime.extract(request)
                return self.extracted

            async def act(
                self, action: BrowserAction, *, constraint: BrowserDispatchConstraint | None = None
            ) -> BrowserObservation:
                self.actions.append(action)
                result = await runtime.act(action, constraint=constraint)
                if mode.endswith("lost_response"):
                    raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)
                return result

        provider = Provider()
        async with bootstrap.build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=FakeModelScript(turns=[ScriptedTurn(text="Checked the available rows.")]),
            enabled_tools=[
                "browser.navigate",
                "browser.observe",
                "browser.act",
                "conversation.ask_user",
            ],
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
            assert len(approvals) == int(has_action)
            assert not effects
            if approvals:
                await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
            assert (await app.runs.wait_terminal(run_id)).status is RunStatus.COMPLETED
            async with app.uow_factory() as uow:
                checkpoint = await uow.checkpoints.latest(run_id)
            assert checkpoint is not None
            state = checkpoint.working_state["browser_workflow"]
            assert state["status"] == stopped.get(mode, "verified")
            assert state["completed_steps"] == (1 if mode in stopped else 2 + int(has_action))
            if mode == "recover_wait_lost_response":
                waits = [
                    item.arguments.get("wait_for")
                    for item in checkpoint.conversation
                    if isinstance(item, ToolCallItem) and item.name == "browser.observe"
                ]
                assert waits.count(extraction["wait_before_extract"]) == 2
            assert checkpoint.working_state["browser_workflow_report_only"]
            events = await app.runs.events(run_id)
            assert not any(event.event_type == "run.waiting_for_user" for event in events)
        assert effects == [True] * int(has_action)
        assert len(provider.actions) == int(has_action)
        if waiting and mode in stopped and not row_wait:
            assert len(provider.requests) == int(mode == "recover_wait_failed")
            assert provider.extracted is None
            return
        if mode == "wait_delayed" or row_wait:
            assert len(provider.requests) == (2 if row_wait else 1)
            if mode == "wait_delayed":
                assert len(provider.reads) >= 2
                assert provider.requests[0].expected_revision == provider.reads[-1].revision
            assert provider.extracted is not None and provider.extracted.extraction is not None
            expected = "New" if mode == "wait_row_held" else "Final"
            assert provider.extracted.extraction.rows[0].cells[0].value == expected
            return
        assert len(provider.requests) == (2 if mode.startswith("recover") else 1)
        source = provider.reads[-2] if mode == "stale_extract" else provider.reads[-1]
        assert provider.requests[-1].expected_revision == source.revision
        if mode not in {"stale_extract", "recover_always"}:
            assert provider.extracted is not None and provider.extracted.extraction is not None
            assert provider.extracted.extraction.rows[0].cells[0].value == (
                "Recovered" if mode.startswith("recover") else "New"
            )
