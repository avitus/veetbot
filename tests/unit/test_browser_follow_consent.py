"""Specific owner consent never becomes general browser permission."""

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.application.browser_follow_consent import BrowserFollowConsentAuthorizer
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionKind,
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserKey,
    BrowserProfileStatus,
    BrowserTargetFacts,
)
from agent_core.domain.browser_classification import dispatch_constraint_coverage
from agent_core.domain.browser_follow import (
    exact_follow_control,
    follow_request,
    friday_follow_approval,
    profile_handle,
)
from agent_core.domain.events import NewEvent
from agent_core.domain.policies import PolicyDecisionType
from agent_core.domain.runs import Run, RunKind
from tests.contract.support import NOW
from tests.unit.test_browser_act_approval_view import snapshot
from tests.unit.test_browser_task_grant_authorizer import (
    SESSION,
    Harness,
    decision,
    harness,
    owner,
    proposed,
    run,
)


def test_friday_approval_with_handle_and_following_precondition() -> None:
    answer = (
        "## Friday follow recommendation — December 18\n\n"
        "**Armin Ronacher — [@mitsuhiko](https://x.com/mitsuhiko)**\n"
        "**Approve or deny following @mitsuhiko, subject to confirming "
        "you're not already following him?**"
    )
    assert friday_follow_approval("Approved", answer) == "mitsuhiko"
    assert friday_follow_approval("Approve", answer.replace("him?", "him and posting?")) is None


def test_friday_approval_requires_one_consistent_profile_and_question() -> None:
    answer = (
        "## Friday follow recommendation — December 25\n\n"
        "### [Armin Ronacher (@mitsuhiko)](https://x.com/mitsuhiko)\n"
        "[Example](https://x.com/mitsuhiko/status/123)\n"
        "**Approve or deny following Armin?** A brief reason will help."
    )
    assert friday_follow_approval("Approve", answer) == "mitsuhiko"
    for reply in ("Deny", "Do not approve", "Approve and message him", '"Approve"', "Yes"):
        assert friday_follow_approval(reply, answer) is None
    for changed in (
        answer.replace("@mitsuhiko", "@other"),
        answer.replace("following Armin", "following Someone"),
        answer.replace("Friday follow recommendation", "Other request"),
        answer.replace("Approve or deny following", "Message"),
        answer + "\nhttps://x.com/other",
        answer + "\nApprove or deny following Someone?",
    ):
        assert friday_follow_approval("Approve", changed) is None


@pytest.mark.parametrize(
    "text,answer,expected",
    [
        ("This is perfect. Follow him", "[Armin](https://x.com/mitsuhiko)", "mitsuhiko"),
        ("Follow @mitsuhiko", "", "mitsuhiko"),
        ("Please follow her", "[Shreya](https://x.com/sh_reya)", "sh_reya"),
        ("Don't follow him", "https://x.com/mitsuhiko", None),
        ('He said "follow him"', "https://x.com/mitsuhiko", None),
        ("Follow him", "https://x.com/a https://x.com/b", None),
        ("Follow him", "https://x.com/mitsuhiko/status/123", None),
        ("Follow him", "https://x.com@evil.test/mitsuhiko", None),
        ("Follow him and send a message", "https://x.com/mitsuhiko", None),
        ("Yes", "https://x.com/mitsuhiko", None),
    ],
)
def test_closed_follow_consent(text: str, answer: str, expected: str | None) -> None:
    assert follow_request(text, answer) == expected


async def consent_harness(
    *,
    actor: str = "principal",
    target: str = "mitsuhiko",
    profile_update: dict[str, Any] | None = None,
    now: datetime = NOW + timedelta(seconds=1),
) -> tuple[Harness, Principal, Run, BrowserFollowConsentAuthorizer]:
    h = await harness(
        with_grant=False,
        profile_update={"allowed_origins": ("https://x.com",)} | (profile_update or {}),
        page=snapshot(url="https://x.com/mitsuhiko", name="Follow @mitsuhiko"),
    )
    principal = owner().model_copy(update={"scopes": {"run.write", "browser.profile.read"}})
    async with h.uow_factory() as uow:
        event = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=run().id,
                event_type="user.message.created",
                actor_type=actor,
                actor_id=principal.principal_id,
                payload={"content": "Follow him", "browser_follow_target": target},
            )
        )
    current = run(principal_scopes=set(principal.scopes), seed_event_sequence=event.sequence)
    authorizer = BrowserFollowConsentAuthorizer(
        provider=h.provider, uow_factory=h.uow_factory, now=lambda: now
    )
    return h, principal, current, authorizer


async def test_follow_consent_is_consumed_once_and_live_target_is_checked() -> None:
    __h, principal, current, authorizer = await consent_harness()
    kwargs: dict[str, Any] = {
        "action": proposed(),
        "decision": decision(),
        "principal": principal,
        "run": current,
        "agent_version": current.agent_version,
        "action_deadline": NOW + timedelta(minutes=1),
    }
    authorized = await authorizer.authorize(**kwargs)
    assert authorized.allowed
    assert not (await authorizer.authorize(**kwargs)).allowed
    constraint = authorized.dispatch_constraint
    assert constraint is not None
    common: dict[str, Any] = {
        "constraint": constraint,
        "action": BrowserAction.model_validate(proposed().arguments),
        "page_url": "https://x.com/mitsuhiko",
        "role": "button",
        "labels": ["Follow @mitsuhiko"],
        "facts": BrowserElementFacts(field_kind=BrowserFieldKind.NONE),
        "option_texts": [],
        "runtime_origins": ["https://x.com"],
        "now": NOW + timedelta(seconds=2),
        "disabled": False,
    }
    assert dispatch_constraint_coverage(**common).covered
    changes: list[dict[str, Any]] = [
        {"labels": ["Follow @someone_else"]},
        {"page_url": "https://x.com/someone_else"},
        {"labels": ["Follow @mitsuhiko", "Send message"]},
        {"disabled": True},
        {"facts": None},
        {"role": "link"},
        {"labels": ["Following @mitsuhiko"]},
        {"page_url": "https://evil.test/mitsuhiko"},
        {"now": NOW + timedelta(minutes=31)},
    ]
    for changed in changes:
        assert not dispatch_constraint_coverage(**(common | changed)).covered


@pytest.mark.parametrize(
    "actor,target", [("scheduler", "mitsuhiko"), ("surface", "mitsuhiko"), ("principal", "another")]
)
async def test_scheduler_surface_and_different_target_have_no_consent(
    actor: str, target: str
) -> None:
    __h, principal, current, authorizer = await consent_harness(actor=actor, target=target)
    result = await authorizer.authorize(
        action=proposed(),
        decision=decision(),
        principal=principal,
        run=current,
        agent_version=current.agent_version,
        action_deadline=NOW + timedelta(minutes=1),
    )
    assert not result.allowed


async def test_later_owner_message_revokes_pending_consent() -> None:
    h, principal, current, authorizer = await consent_harness()
    async with h.uow_factory() as uow:
        await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=current.id,
                event_type="user.message.created",
                actor_type="principal",
                actor_id=principal.principal_id,
                payload={"content": "Actually, cancel that"},
            )
        )
    assert not (
        await authorizer.authorize(
            action=proposed(),
            decision=decision(),
            principal=principal,
            run=current,
            agent_version=current.agent_version,
            action_deadline=NOW + timedelta(minutes=1),
        )
    ).allowed


@pytest.mark.parametrize("evidence", ["confirmed", "missing", "wrong_page"])
async def test_follow_requires_positive_evidence_and_never_retries(evidence: str) -> None:
    from agent_core.domain.browser import BrowserElement, BrowserObservation
    from agent_core.tools.browser_act import BrowserActTool
    from tests.contract.support import tool_context
    from tests.unit.test_browser_tools import FakeBrowserProvider

    class FollowProvider(FakeBrowserProvider):
        def _observation(self, url: str) -> BrowserObservation:
            return BrowserObservation(
                url="https://x.com/another"
                if evidence == "wrong_page"
                else "https://x.com/mitsuhiko",
                title="Profile",
                revision="after",
                text="Profile",
                elements=(
                    BrowserElement(
                        ref="follow",
                        role="button",
                        name="Following @mitsuhiko"
                        if evidence != "missing"
                        else "Follow @mitsuhiko",
                    ),
                ),
            )

    _, principal, current, authorizer = await consent_harness()
    consent = await authorizer.authorize(
        action=proposed(),
        decision=decision(),
        principal=principal,
        run=current,
        agent_version=current.agent_version,
        action_deadline=NOW + timedelta(minutes=1),
    )
    provider = FollowProvider(allowed_origins=("https://x.com",))
    context = replace(tool_context(), dispatch_constraint=consent.dispatch_constraint)
    result = await BrowserActTool(provider).execute(proposed().arguments, context)
    assert result.ok == (evidence == "confirmed")
    if not result.ok:
        assert result.failure is not None
        assert result.failure.reason_code == "tool.browser.outcome_unknown"
        assert not result.failure.retryable
    assert len(provider.actions) == 1


@pytest.mark.parametrize(
    ("url", "handle"),
    [
        ("https://x.com/Mitsuhiko", "mitsuhiko"),
        ("https://x.com/sh_reya/", "sh_reya"),
        ("https://x.com/settings", None),
        ("https://x.com/i", None),
        ("https://x.com/Home", None),
        ("http://x.com/mitsuhiko", None),
        ("https://x.com/mitsuhiko?ref=evil", None),
        ("https://x.com/mitsuhiko#follow", None),
        ("https://www.x.com/mitsuhiko", None),
        ("https://x.com:8443/mitsuhiko", None),
        ("https://x.com/mitsuhiko/status/1", None),
        ("https://x.com/a_name_longer_than_15", None),
        ("https://x.com/", None),
    ],
)
def test_only_a_bare_profile_address_names_a_handle(url: str, handle: str | None) -> None:
    assert profile_handle(url) == handle


def test_a_reserved_page_is_never_a_follow_target() -> None:
    assert follow_request("Follow @settings", "") is None
    assert follow_request("Follow him", "https://x.com/settings") is None


def test_only_the_plain_follow_button_of_that_profile_is_the_control() -> None:
    plain = BrowserElementFacts(field_kind=BrowserFieldKind.NONE)
    target = BrowserTargetFacts(same_origin=True, first_segment="mitsuhiko")
    exact: dict[str, Any] = {
        "action": BrowserAction(
            kind=BrowserActionKind.CLICK, expected_revision="revision-7", ref="revision-7:0"
        ),
        "page_url": "https://x.com/mitsuhiko",
        "role": "button",
        "labels": ["Follow @mitsuhiko", "Follow"],
        "facts": plain,
        "disabled": False,
    }
    press = BrowserAction(
        kind=BrowserActionKind.PRESS,
        expected_revision="revision-7",
        ref="revision-7:0",
        key=BrowserKey.ENTER,
    )

    assert exact_follow_control("mitsuhiko", **exact)
    for changed in (
        {"action": press},
        {"labels": ["Follow"]},
        {"labels": ["", "  "]},
        {"facts": plain.model_copy(update={"context_name": "Subscribe"})},
        {"facts": plain.model_copy(update={"labels_truncated": True})},
        {"facts": plain.model_copy(update={"download": True})},
        {"facts": plain.model_copy(update={"form_target": target})},
        {"facts": plain.model_copy(update={"link_target": target})},
    ):
        assert not exact_follow_control("mitsuhiko", **(exact | changed)), changed
    assert not exact_follow_control("someone_else", **exact)


@pytest.mark.parametrize(
    "missing",
    [
        "expired",
        "job_run",
        "child_run",
        "run_without_write",
        "no_profile_read",
        "profile_needs_sign_in",
        "profile_without_x",
        "stale_page",
        "another_tool",
        "policy_already_allows",
    ],
)
async def test_each_missing_authority_refuses_and_leaves_the_consent_unused(
    missing: str,
) -> None:
    """ADR-0172: the consent is the owner's own fresh request in an interactive
    run on a signed-in X profile; anything less asks on the card instead."""

    profile_update: dict[str, Any] = {}
    if missing == "profile_needs_sign_in":
        profile_update["status"] = BrowserProfileStatus.AUTHENTICATION_REQUIRED
    if missing == "profile_without_x":
        profile_update["allowed_origins"] = ("https://example.org",)
    h, principal, current, authorizer = await consent_harness(
        profile_update=profile_update,
        now=NOW + timedelta(minutes=30 if missing == "expired" else 1),
    )
    if missing == "job_run":
        current = current.model_copy(update={"kind": RunKind.JOB})
    if missing == "child_run":
        current = current.model_copy(update={"parent_run_id": UUID(int=1)})
    if missing == "run_without_write":
        current = current.model_copy(update={"principal_scopes": {"browser.profile.read"}})
    if missing == "no_profile_read":
        principal = principal.model_copy(update={"scopes": {"run.write"}})
    action = proposed()
    if missing == "stale_page":
        action = proposed({"kind": "click", "expected_revision": "old", "ref": "revision-7:0"})
    if missing == "another_tool":
        action = proposed(name="browser.navigate")
    verdict = decision()
    if missing == "policy_already_allows":
        verdict = verdict.model_copy(update={"decision": PolicyDecisionType.ALLOW})

    result = await authorizer.authorize(
        action=action,
        decision=verdict,
        principal=principal,
        run=current,
        agent_version=current.agent_version,
        action_deadline=NOW + timedelta(hours=1),
    )

    async with h.uow_factory() as uow:
        events = await uow.events.list_after(SESSION, 0, owner())
    assert (result.allowed, result.reason_code) == (False, "browser.follow.no_consent")
    assert result.dispatch_constraint is None
    assert "browser.follow.consumed" not in {event.event_type for event in events}


async def test_consent_lasts_thirty_minutes_and_the_constraint_ends_with_it() -> None:
    _h, principal, current, authorizer = await consent_harness(
        now=NOW + timedelta(minutes=29, seconds=59)
    )

    result = await authorizer.authorize(
        action=proposed(),
        decision=decision(),
        principal=principal,
        run=current,
        agent_version=current.agent_version,
        action_deadline=NOW + timedelta(hours=1),
    )

    assert result.allowed, result.reason_code
    assert result.dispatch_constraint is not None
    assert result.dispatch_constraint.not_after == NOW + timedelta(minutes=30)
    assert result.dispatch_constraint.follow_handle == "mitsuhiko"
