"""Typed-row branches use one rendered extraction and retain single-effect approval."""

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
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_composition import PROFILE_ID
from tests.unit.test_browser_runtime_real_chromium import browsing, html
from tests.unit.test_browser_tools import FakeBrowserProvider
from tests.unit.test_browser_workflow_row_branches import row_branch_catalog
from tests.unit.test_config import base_environment


@pytest.mark.parametrize(
    "initial,receipt,lost_response,expected",
    [
        ("Ready", True, False, "verified"),
        ("Shadow", True, False, "verified"),
        ("Changed", True, False, "observed_failure"),
        ("Hidden", True, False, "insufficient_evidence"),
        ("Editable", True, False, "unverified"),
        ("Duplicate", True, False, "unverified"),
        ("Skip", True, False, "verified"),
        ("Closed", True, False, "verified"),
        ("Closed", True, True, "verified"),
        ("Closed", False, False, "unverified"),
        ("Pending", True, False, "insufficient_evidence"),
        ("Both", True, False, "unverified"),
        ("Distinct", True, False, "verified"),
        ("Distinct", True, True, "verified"),
        ("Repeated", True, False, "insufficient_evidence"),
        ("ShadowRepeated", True, False, "insufficient_evidence"),
        ("Partial", True, False, "insufficient_evidence"),
        ("RecheckReady", True, False, "verified"),
        ("RecheckReady", True, True, "verified"),
        ("RecheckMissing", True, False, "unverified"),
        ("RecheckFailed", True, False, "observed_failure"),
        ("RecheckConflict", True, False, "unverified"),
        ("RecheckShadow", True, False, "unverified"),
        ("BranchHeld", True, False, "verified"),
        ("BranchHeld", True, True, "verified"),
        ("BranchBefore", True, False, "unverified"),
        ("BranchResult", True, False, "unverified"),
        ("BranchRetryBefore", True, False, "unverified"),
        ("BranchRetryResult", True, False, "unverified"),
        ("BranchRetryHeld", True, False, "verified"),
        ("BranchScopedDecision", True, False, "observed_failure"),
        ("BranchScopedBefore", True, False, "unverified"),
        ("BranchScopedResult", True, False, "unverified"),
        ("BranchScopedRetryBefore", True, False, "unverified"),
        ("BranchScopedRetryResult", True, False, "unverified"),
        ("BranchScopedHeld", True, False, "verified"),
        ("BranchScopedHeld", True, True, "verified"),
        ("BranchScopedRetryHeld", True, False, "verified"),
        ("DestinationHeld", True, False, "verified"),
        ("DestinationHeld", True, True, "verified"),
        ("DestinationBefore", True, False, "observed_failure"),
        ("DestinationResult", True, False, "observed_failure"),
        ("DestinationRetryBefore", True, False, "observed_failure"),
        ("DestinationRetryResult", True, False, "observed_failure"),
        ("DestinationRetryHeld", True, False, "verified"),
        ("RowsHeld", True, False, "verified"),
        ("RowsHeld", True, True, "verified"),
        ("RowsMixed", True, False, "insufficient_evidence"),
        ("RowsPartial", True, False, "insufficient_evidence"),
        ("RowsRetryMixed", True, False, "insufficient_evidence"),
        ("RowsRetryHeld", True, False, "verified"),
        ("KeysHeld", True, False, "verified"),
        ("KeysHeld", True, True, "verified"),
        ("KeysReplaced", True, False, "insufficient_evidence"),
        ("KeysRetryReplaced", True, False, "insufficient_evidence"),
        ("KeysRetryHeld", True, False, "verified"),
        ("KeysRequiredHeld", True, False, "verified"),
        ("KeysRequiredHeld", True, True, "verified"),
        ("KeysRequiredChanged", True, False, "insufficient_evidence"),
        ("KeysRequiredRetryChanged", True, False, "insufficient_evidence"),
        ("KeysRequiredRetryHeld", True, False, "verified"),
    ],
)
async def test_typed_row_branch_skips_or_approves_exactly_one_effect(
    monkeypatch: pytest.MonkeyPatch,
    initial: str,
    receipt: bool,
    lost_response: bool,
    expected: str,
) -> None:
    effects: list[bool] = []
    keyed = initial in {"Distinct", "Repeated", "ShadowRepeated", "Partial"}
    check_rows = initial.startswith("Rows")
    check_keys = initial.startswith("Keys")
    branch = initial.startswith("Branch")
    scoped_branch = initial.startswith("BranchScoped")
    destination_check = initial.startswith("Destination")
    guarded = branch or destination_check
    retry = "Retry" in initial
    shadow = initial in {"Shadow", "ShadowRepeated", "RecheckShadow"} or retry
    recheck = initial.startswith("Recheck")
    if recheck or guarded:
        items = ["Closed"]
    elif keyed or check_rows or check_keys:
        items = ["Closed", "Other"]
        if initial.endswith("Repeated"):
            items.append("Other")
    elif initial == "Both":
        items = ["Ready", "Closed"]
    elif initial == "Duplicate":
        items = ["Ready", "Ready"]
    elif initial in {"Shadow", "Changed", "Hidden", "Editable", "Skip"}:
        items = ["Ready"]
    else:
        items = [initial]

    async def home(request: Request) -> Response:
        del request
        rows = "".join(f"<tr><td>{item}</td></tr>" for item in items)
        if check_rows or check_keys:
            second = "B" if initial == "RowsMixed" else "A"
            if check_keys:
                second = "C" if initial == "KeysReplaced" else "B"
            item = "Changed" if initial == "KeysRequiredChanged" else "Other"
            rows = f"<tr><td>Closed</td><td>A</td></tr><tr><td>{item}</td><td>{second}</td></tr>"
        return html(
            '<div id="host"></div><p id="state">Pending</p>'
            '<p id="account">Account A</p>'
            '<p id="loaded">Loaded</p>'
            '<button id="open">Open activity</button>',
            script="const host = document.querySelector('#host'); const root = "
            + ("host.attachShadow({mode:'open'});" if shadow else "host;")
            + "root.innerHTML = '<table><caption>Report data</caption>"
            + rows
            + "</table>';"
            + ("root.querySelector('tr').hidden = true;" if initial == "Hidden" else "")
            + (
                "root.querySelector('td').contentEditable = 'true';"
                if initial == "Editable"
                else ""
            )
            + "document.querySelector('#open').onclick = async () => {"
            "await fetch('/effect', {method:'POST'});"
            + ("document.querySelector('#state').textContent = 'Report ready';" if receipt else "")
            + "};",
        )

    async def effect(request: Request) -> Response:
        del request
        effects.append(True)
        return Response("ok")

    async with browsing([Route("/account", home), Route("/effect", effect, methods=["POST"])]) as (
        site,
        runtime,
    ):
        catalog = row_branch_catalog(action=True)
        if initial == "Changed":
            catalog["recipes"][0]["steps"][1]["branches"]["failed"] = 3
        recipe = catalog["recipes"][0]
        if recheck:
            recipe["steps"][1].update(
                wait_before_extract={
                    "evidence": {"kind": "text", "text": "Loaded"},
                    "failure_evidence": {"kind": "text", "text": "Unavailable"},
                    "timeout_ms": 0,
                },
                recheck_readiness=True,
            )
        if keyed:
            recipe["steps"][1]["distinct_by"] = ["item"]
            if initial == "Partial":
                recipe["steps"][1]["row_limit"] = 1
        if check_rows or check_keys:
            extraction = recipe["steps"][1]
            field = {"name": "account", "column": 1, "type": "string"}
            required = {**field, "value": "A"}
            extraction.update(
                fields=[*extraction["fields"], field],
                expected_row=[*extraction["expected_row"], required],
                failure_row=[*extraction["failure_row"], required],
                row_limit=1 if initial == "RowsPartial" else 2,
                retry_stale=retry,
            )
            if check_keys:
                extraction.update(
                    distinct_by=["account"], expected_keys=[{"account": "B"}, {"account": "A"}]
                )
                if initial.startswith("KeysRequired"):
                    extraction["required_rows"] = [{"account": "B", "item": "Other"}]
            else:
                extraction["all_rows_match"] = [required]
        recipe["origin"] = site.origin
        recipe["steps"][0]["url"] = site.url("/account")
        recipe["steps"][2]["role"] = "button"
        account = {
            "evidence": {"kind": "text", "text": "Account A"},
            "failure_evidence": {"kind": "text", "text": "Account B"},
            "timeout_ms": 0,
        }
        if destination_check:
            recipe["steps"][0]["postcondition"] = account
            recipe["steps"][1].update(recheck_destination=True, retry_stale=retry)
        if branch:
            recipe["steps"][1].update(
                recheck_branch=True,
                retry_stale=retry,
                branches={"satisfied": 4, "failed": 3},
            )
            recipe["steps"].insert(
                1,
                {
                    "kind": "observe",
                    "postcondition": account,
                    "branches": {"satisfied": 2, "failed": 4},
                },
            )
            if scoped_branch:
                recipe["steps"][0]["postcondition"] = account
                recipe["steps"][1].update(
                    recheck_destination=True,
                    postcondition={
                        "evidence": {"kind": "text", "text": "Loaded"},
                        "failure_evidence": {"kind": "text", "text": "Unavailable"},
                        "timeout_ms": 0,
                    },
                )
        if initial == "Skip":
            from copy import deepcopy

            recipe["steps"].append(deepcopy(recipe["steps"][2]))
            recipe["steps"][2]["name"] = "Never choose"
            recipe["steps"][1]["branches"] = {"satisfied": 3, "failed": 4}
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
            requests: list[BrowserExtractionRequest]

            async def switch_account(self) -> None:
                await (
                    runtime._current_page()
                    .locator("#account")
                    .evaluate("node => node.textContent = 'Account B'")
                )

            async def navigate(self, url: str) -> BrowserObservation:
                self.navigations.append(url)
                return await runtime.navigate(url)

            async def observe(self) -> BrowserObservation:
                self.observation_count += 1
                result = await runtime.observe()
                if (
                    guarded
                    and initial.endswith("Before")
                    and not retry
                    and self.observation_count == 1 + int(scoped_branch)
                ) or (initial == "BranchScopedDecision" and self.observation_count == 1):
                    await self.switch_account()
                if initial == "Changed":
                    await (
                        runtime._current_page()
                        .locator("td")
                        .evaluate("node => node.textContent = 'Closed'")
                    )
                return result

            async def extract(self, request: BrowserExtractionRequest) -> BrowserObservation:
                self.requests.append(request)
                if retry and len(self.requests) == 1:
                    if initial.endswith("Before"):
                        await self.switch_account()
                    if initial in {"RowsRetryMixed", "KeysRetryReplaced"}:
                        await (
                            runtime._current_page()
                            .locator("tr:last-child td:last-child")
                            .evaluate(
                                "(node, account) => node.textContent = account",
                                "C" if check_keys else "B",
                            )
                        )
                    if initial == "KeysRequiredRetryChanged":
                        await (
                            runtime._current_page()
                            .locator("tr:last-child td:first-child")
                            .evaluate("node => node.textContent = 'Changed'")
                        )
                    # Retire the revision to force a real stale extraction.
                    await runtime.observe()
                elif guarded and initial.endswith("Result"):
                    await self.switch_account()
                if recheck and initial != "RecheckReady":
                    marker = {
                        "RecheckFailed": "Unavailable",
                        "RecheckConflict": "Loaded\nUnavailable",
                    }.get(initial, "Loading")
                    await (
                        runtime._current_page()
                        .locator("#loaded")
                        .evaluate("(node, text) => node.innerText = text", marker)
                    )
                return await runtime.extract(request)

            async def act(
                self,
                action: BrowserAction,
                *,
                constraint: BrowserDispatchConstraint | None = None,
            ) -> BrowserObservation:
                self.actions.append(action)
                observed = await runtime.act(action, constraint=constraint)
                if lost_response:
                    raise BrowserProviderError("tool.browser.outcome_unknown", retryable=False)
                return observed

        provider = Provider(allowed_origins=(site.origin,))
        provider.requests = []
        async with bootstrap.build(
            settings=load_settings({**base_environment(), "SANDBOX_MECHANISM": "fake"}),
            script=FakeModelScript(turns=[ScriptedTurn(text="Report evidence checked.")]),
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
                app.principal,
                "general",
                {},
                browser_profile_id=PROFILE_ID,
            )
            run_id = await app.runs.submit("Read my saved report.", session.id)
            approvals = await app.approvals.list_pending(run_id=run_id)
            needs_action = initial in {
                "Closed",
                "Skip",
                "Distinct",
                "RecheckReady",
                "BranchHeld",
                "BranchRetryHeld",
                "BranchScopedHeld",
                "BranchScopedRetryHeld",
                "DestinationHeld",
                "DestinationRetryHeld",
                "RowsHeld",
                "RowsRetryHeld",
                "KeysHeld",
                "KeysRetryHeld",
                "KeysRequiredHeld",
                "KeysRequiredRetryHeld",
            }
            assert len(approvals) == int(needs_action)
            assert not effects and not provider.actions
            if needs_action:
                async with app.uow_factory() as uow:
                    paused = await uow.checkpoints.latest(run_id)
                assert paused is not None
                state = paused.working_state["browser_workflow"]
                destination = 3 if initial == "Skip" or branch else 2
                assert state["last_branch"] == {
                    "step": 2 if branch else 1,
                    "status": "satisfied" if initial == "Skip" else "failed",
                    "next_step": destination,
                }
                assert state["completed_steps"] == 2 + int(branch)
                assert state["next_step"] == destination
                await app.approvals.resolve(approvals[0].id, ApprovalResolutionType.APPROVE_ONCE)
            result = await app.runs.wait_terminal(run_id)
            assert result.status is RunStatus.COMPLETED
            async with app.uow_factory() as uow:
                checkpoint = await uow.checkpoints.latest(run_id)
            assert checkpoint is not None
            state = checkpoint.working_state["browser_workflow"]
            assert state["status"] == expected
            if (destination_check and not needs_action) or initial == "BranchScopedDecision":
                assert state["completed_steps"] == 1
                assert "last_branch" not in state
            elif branch and not needs_action:
                assert state["completed_steps"] == state["next_step"] == 2
                assert state["last_branch"] == {"step": 1, "status": "satisfied", "next_step": 2}
            if (keyed or recheck or check_rows or check_keys) and not needs_action:
                assert "last_branch" not in state and state["completed_steps"] == 1
            if initial == "Skip":
                assert state["completed_steps"] == 3 and state["next_step"] == 4
            assert checkpoint.working_state["browser_workflow_report_only"]
            events = await app.runs.events(run_id)
            assert not any(event.event_type == "run.waiting_for_user" for event in events)
        assert effects == [True] * int(needs_action)
        assert len(provider.actions) == int(needs_action)
        stopped_early = initial.endswith("Before") or initial == "BranchScopedDecision"
        assert len(provider.requests) == 1 + int(retry) - int(stopped_early)
        for request in provider.requests:
            assert request.model_dump().get("verify_evidence", False) is guarded
