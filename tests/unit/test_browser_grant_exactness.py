"""Each pin of a standing browser grant is checked on every action.

docs/plan/browser-automation.md, "Policy, approvals, and standing grants": the
authorizer "requires: profile READY; exact principal, profile, agent version,
policy version, origin, action kind, optional role/name, purpose, and time
match; no revocation; and an expiry after the action deadline", and "a policy
denial, hard exclusion, stale revision, changed profile generation, mismatch,
missing pin, or repository failure falls back to ordinary approval or denial
and never widens authority". One case per pin: the grant authorizes the exact
action and nothing beside it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.browser.grants import InMemoryBrowserGrantRepository
from agent_core.application.browser_grants import (
    ConfiguredBrowserStandingAuthorizer,
    StandingBrowserGrantAuthorizer,
)
from agent_core.domain.agents import Principal
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionConsequence,
    BrowserActionContext,
    BrowserActionKind,
    BrowserGrantAuthorization,
    BrowserProfile,
    BrowserProfileStatus,
    BrowserProviderError,
)
from agent_core.domain.policies import (
    ActionKind,
    ExecutionTarget,
    IdempotencyClass,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run
from tests.contract.support import NOW, memory_uow_factory, principal
from tests.contract.support import run as contract_run
from tests.contract.test_browser_grant_repository_contract import grant, ready_profile
from tests.unit.test_browser_grants import PageProvider, continue_page


class Profiles:
    """The profile the authorizer re-reads, or the failure that read meets."""

    def __init__(self, profile: BrowserProfile, failure: Exception | None = None) -> None:
        self._profile = profile
        self._failure = failure

    async def get(self, profile_id: UUID, owner: Principal) -> BrowserProfile:
        del profile_id, owner
        if self._failure is not None:
            raise self._failure
        return self._profile


async def authorize(
    *,
    now: datetime = NOW + timedelta(hours=1),
    profile: dict[str, Any] | None = None,
    profile_failure: Exception | None = None,
    grant_id: UUID | None = None,
    owner: Principal | None = None,
    agent_version: str | None = None,
    policy_version: str | None = None,
    purpose: str | None = "language-practice",
    action_deadline: datetime = NOW + timedelta(hours=2),
    action: BrowserAction | None = None,
    context: dict[str, Any] | None = None,
) -> BrowserGrantAuthorization:
    grants = InMemoryBrowserGrantRepository()
    await grants.create(grant())
    service = StandingBrowserGrantAuthorizer(
        grants=grants,
        profiles=Profiles(  # type: ignore[arg-type]
            ready_profile().model_copy(update=profile or {}), profile_failure
        ),
        now=lambda: now,
    )
    return await service.authorize(
        grant_id=grant_id or grant().id,
        profile_id=grant().profile_id,
        principal=owner or principal(),
        agent_version=agent_version or grant().agent_version,
        policy_version=policy_version or grant().policy_version,
        purpose=purpose,
        action_deadline=action_deadline,
        action=action
        or BrowserAction(
            kind=BrowserActionKind.CLICK, expected_revision="revision-1", ref="revision-1:0"
        ),
        context=BrowserActionContext.model_validate(
            {
                "origin": "https://example.org",
                "role": "button",
                "name": "Continue",
                "consequence": BrowserActionConsequence.ROUTINE,
                "revision": "revision-1",
                "ref": "revision-1:0",
            }
            | (context or {})
        ),
        deterministic_decision=PolicyDecisionType.REQUIRE_APPROVAL,
    )


MISMATCHES: dict[str, dict[str, Any]] = {
    "another_agent_version": {"agent_version": "2.0.0+h000000000000"},
    "another_policy_version": {"policy_version": "policy-v2"},
    "another_purpose": {"purpose": "bill-payment"},
    "no_purpose": {"purpose": None},
    "another_origin": {"context": {"origin": "https://other.example"}},
    "another_action_kind": {
        "action": BrowserAction(
            kind=BrowserActionKind.TYPE,
            expected_revision="revision-1",
            ref="revision-1:0",
            value="hola",
        )
    },
    "another_role": {"context": {"role": "link"}},
    "another_name": {"context": {"name": "Next"}},
    "before_the_grant_starts": {"now": NOW - timedelta(seconds=1)},
    "at_the_expiry_instant": {
        "now": NOW + timedelta(days=7),
        "action_deadline": NOW + timedelta(days=7),
    },
    "deadline_after_the_expiry": {"action_deadline": NOW + timedelta(days=7, seconds=1)},
    "changed_profile_generation": {"profile": {"generation": 4}},
    "profile_needs_sign_in": {"profile": {"status": BrowserProfileStatus.AUTHENTICATION_REQUIRED}},
    "profile_no_longer_allows_the_origin": {
        "profile": {"allowed_origins": ("https://www.example.org",)}
    },
}


async def test_the_exact_action_is_authorized_until_the_deadline_meets_the_expiry() -> None:
    plain = await authorize()
    last = await authorize(
        now=NOW + timedelta(days=7, seconds=-1), action_deadline=NOW + timedelta(days=7)
    )

    assert (plain.allowed, plain.reason_code) == (True, "browser.grant.authorized")
    assert (last.allowed, last.reason_code) == (True, "browser.grant.authorized")


@pytest.mark.parametrize("pin", sorted(MISMATCHES))
async def test_a_single_changed_pin_is_a_mismatch(pin: str) -> None:
    result = await authorize(**MISMATCHES[pin])

    assert (result.allowed, result.reason_code) == (False, "browser.grant.mismatch")


@pytest.mark.parametrize(
    "context",
    [{"revision": "revision-0"}, {"ref": "revision-1:9"}],
    ids=["stale_revision", "another_element"],
)
async def test_facts_about_another_page_or_element_never_authorize(
    context: dict[str, Any],
) -> None:
    result = await authorize(context=context)

    assert (result.allowed, result.reason_code) == (False, "browser.grant.hard_exclusion")


@pytest.mark.parametrize(
    "missing",
    [
        {"grant_id": UUID(int=0xBAD)},
        {"owner": principal().model_copy(update={"principal_id": "someone-else"})},
        {"profile_failure": OSError("connection reset")},
    ],
    ids=["unknown_grant", "another_principals_grant", "repository_failure"],
)
async def test_a_grant_that_cannot_be_read_is_unavailable(missing: dict[str, Any]) -> None:
    result = await authorize(**missing)

    assert (result.allowed, result.reason_code) == (False, "browser.grant.unavailable")


@dataclass
class Policy:
    decision: PolicyDecisionType = PolicyDecisionType.REQUIRE_APPROVAL
    version: str = "policy-v1"

    async def evaluate(self, action: ProposedAction, owner: Principal, run: Run) -> PolicyDecision:
        del action, owner, run
        return PolicyDecision(
            decision=self.decision,
            reason_code="policy.matrix.external_write",
            explanation="External writes require approval.",
            policy_version=self.version,
        )


class RefusingProvider(PageProvider):
    """A provider that no longer knows the element the action names."""

    async def action_context(self, action: BrowserAction) -> BrowserActionContext:
        del action
        raise BrowserProviderError("tool.browser.element_not_found", retryable=False)


async def configured(
    *,
    policy: Policy | None = None,
    name: str = "browser.act",
    target: str = "browser_provider",
    decision: PolicyDecisionType = PolicyDecisionType.REQUIRE_APPROVAL,
    arguments: dict[str, Any] | None = None,
    provider: PageProvider | None = None,
) -> StandingAuthorization:
    _clock, uow_factory = await memory_uow_factory()
    async with uow_factory() as uow:
        await uow.browser_profiles.create(ready_profile())
        await uow.browser_grants.create(grant())
    authorizer = ConfiguredBrowserStandingAuthorizer(
        grant_id=grant().id,
        profile_id=grant().profile_id,
        purpose="language-practice",
        provider=provider or PageProvider(continue_page()),
        uow_factory=uow_factory,
        policy=policy or Policy(),
        now=lambda: NOW + timedelta(hours=1),
    )
    return await authorizer.authorize(
        action=ProposedAction(
            kind=ActionKind.TOOL_CALL,
            action_id=UUID(int=0xAB),
            tenant_id=principal().tenant_id,
            session_id=contract_run().session_id,
            run_id=contract_run().id,
            step_number=1,
            name=name,
            summary="Run browser.act with validated arguments.",
            side_effect=SideEffectClass.EXTERNAL_WRITE,
            risk=RiskLevel.HIGH,
            idempotency=IdempotencyClass.NON_IDEMPOTENT,
            arguments=arguments
            or {"kind": "click", "expected_revision": "revision-1", "ref": "revision-1:0"},
            normalized_arguments_hash="hash",
            origin_trust=TrustLevel.USER,
            target=ExecutionTarget(kind=target, isolated=True, network_enabled=True),
            evaluated_at=NOW + timedelta(hours=1),
        ),
        decision=PolicyDecision(
            decision=decision,
            reason_code="policy.matrix.external_write",
            explanation="External writes require approval.",
            policy_version=grant().policy_version,
        ),
        principal=principal(),
        run=contract_run(),
        agent_version=grant().agent_version,
        action_deadline=NOW + timedelta(hours=2),
    )


@pytest.mark.parametrize(
    "policy",
    [Policy(version="policy-v2"), Policy(decision=PolicyDecisionType.DENY)],
    ids=["another_policy_version", "policy_now_denies"],
)
async def test_a_policy_that_changed_since_the_decision_never_authorizes(policy: Policy) -> None:
    result = await configured(policy=policy)

    assert (result.allowed, result.reason_code) == (False, "browser.grant.policy_changed")
    assert result.dispatch_constraint is None


@pytest.mark.parametrize(
    "change",
    [
        {"name": "browser.navigate"},
        {"target": "worker"},
        {"decision": PolicyDecisionType.ALLOW},
        {"decision": PolicyDecisionType.DENY},
        {"arguments": {"kind": "click", "expected_revision": "revision-1"}},
        {"provider": RefusingProvider(continue_page())},
    ],
    ids=[
        "another_tool",
        "another_target",
        "already_allowed",
        "denied",
        "invalid_arguments",
        "provider_refuses_the_element",
    ],
)
async def test_the_configured_grant_answers_only_a_browser_action_awaiting_approval(
    change: dict[str, Any],
) -> None:
    result = await configured(**change)

    assert (result.allowed, result.reason_code) == (False, "browser.grant.unavailable")
    assert (result.authorization_kind, result.dispatch_constraint) == (None, None)
