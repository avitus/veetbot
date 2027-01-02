"""ADR-0302: the request grant answers only what it was approved for.

docs/plan/browser-automation.md, "One approval for a request (ADR-0302)":
``BrowserRequestGrantAuthorizer`` allows an action when "the agent and policy
versions match the approval's, and request coverage holds on the observation
that named the element". A changed agent, a changed policy and an element the
current page never named each ask again, and a decision that is not an
approval is never the grant's to answer.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from agent_core.domain.browser_request_grants import NO_REQUEST_GRANT
from agent_core.domain.policies import (
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    StandingAuthorization,
)
from agent_core.domain.runs import RunStatus
from tests.unit.test_browser_request_grant import (
    BROWSER_TURN,
    World,
    a_run,
    allowed_by_the_grant,
    owner,
    refused_by_the_grant,
    world,
)
from tests.unit.test_browser_task_grant_authorizer import FakePolicy, decision, proposed


async def authorize(
    subject: World,
    *,
    action: ProposedAction | None = None,
    verdict: PolicyDecision | None = None,
    policy: FakePolicy | None = None,
    agent_version: str = "agent-v1",
) -> StandingAuthorization:
    return await subject.authorizer(policy).authorize(
        action=action or proposed(),
        decision=verdict or decision(),
        principal=owner(),
        run=a_run(status=RunStatus.RUNNING),
        agent_version=agent_version,
        action_deadline=subject.clock[0] + timedelta(seconds=30),
        turn=BROWSER_TURN,
    )


def verdict(kind: PolicyDecisionType) -> PolicyDecision:
    return decision().model_copy(update={"decision": kind})


@pytest.mark.parametrize(
    "change",
    [
        {"action": proposed(name="browser.navigate")},
        {"action": proposed({"kind": "click", "expected_revision": "revision-7"})},
        {"verdict": verdict(PolicyDecisionType.ALLOW)},
        {"verdict": verdict(PolicyDecisionType.DENY)},
    ],
    ids=["another_tool", "invalid_arguments", "already_allowed", "denied"],
)
async def test_the_grant_answers_only_a_valid_browser_action_awaiting_approval(
    change: dict[str, Any],
) -> None:
    subject = await world(granted=True)

    result = await authorize(subject, **change)

    assert (result.allowed, result.reason_code) == (False, NO_REQUEST_GRANT)
    assert (result.authorization_kind, result.dispatch_constraint) == (None, None)


async def test_a_changed_agent_version_asks_again() -> None:
    subject = await world(granted=True)

    refused_by_the_grant(await authorize(subject, agent_version="agent-v2"), "agent_changed")
    allowed_by_the_grant(await authorize(subject))


@pytest.mark.parametrize(
    "policy",
    [FakePolicy(version="policy-v2"), FakePolicy(decision=PolicyDecisionType.DENY)],
    ids=["another_policy_version", "policy_now_denies"],
)
async def test_a_policy_that_changed_since_the_approval_asks_again(policy: FakePolicy) -> None:
    subject = await world(granted=True)

    refused_by_the_grant(await authorize(subject, policy=policy), "policy_changed")


async def test_a_decision_made_under_another_policy_version_asks_again() -> None:
    subject = await world(granted=True)
    newer = decision().model_copy(update={"policy_version": "policy-v2"})

    result = await authorize(subject, verdict=newer, policy=FakePolicy(version="policy-v2"))

    refused_by_the_grant(result, "policy_changed")


@pytest.mark.parametrize(
    "arguments",
    [
        {"kind": "click", "expected_revision": "revision-6", "ref": "revision-7:0"},
        {"kind": "click", "expected_revision": "revision-7", "ref": "revision-7:9"},
    ],
    ids=["stale_revision", "unknown_element"],
)
async def test_an_element_the_current_page_never_named_asks_again(
    arguments: dict[str, Any],
) -> None:
    subject = await world(granted=True)

    refused_by_the_grant(await authorize(subject, action=proposed(arguments)), "unavailable")


async def test_no_page_in_the_session_asks_again() -> None:
    subject = await world(granted=True)
    subject.provider.snapshots.clear()

    refused_by_the_grant(await authorize(subject), "unavailable")
