"""Explicit owner-profile permission for ordinary owner browser interactions."""

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from agent_core.domain.agents import Principal, owned_by
from agent_core.domain.argument_views import approval_argument_view
from agent_core.domain.browser import (
    BrowserAction,
    BrowserDispatchConstraint,
    BrowserProfileStatus,
    browser_origin,
)
from agent_core.domain.browser_act_views import (
    BROWSER_TOOL_NAMES,
    RESEARCH_AUTHORIZATION_KIND,
    RESEARCH_REASON_PREFIX,
    describe_browser_action,
    element_labels,
    option_texts,
    turn_is_browser_only,
)
from agent_core.domain.browser_classification import chase_card_activity, task_grant_coverage
from agent_core.domain.browser_task_grants import RESEARCH_NOT_COVERED_REASONS
from agent_core.domain.errors import NotFoundError
from agent_core.domain.job_request_grants import session_is_owner_chat
from agent_core.domain.policies import (
    ActionKind,
    AuthorizationTurn,
    IdempotencyClass,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    StandingAuthorization,
    TrustLevel,
)
from agent_core.domain.runs import Run, RunKind
from agent_core.domain.sessions import (
    SESSION_BROWSER_PROFILE_METADATA_KEY,
    SESSION_SCHEDULE_ID_METADATA_KEY,
)
from agent_core.ports.browser import BrowserProvider, browser_snapshot_in_session
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.ports.policies import PolicyEngine


def _refused(reason: str) -> StandingAuthorization:
    """A refusal that names research and its closed reason (ADR-0263)."""

    if reason not in RESEARCH_NOT_COVERED_REASONS:
        raise ValueError("research reason is not in the closed list")
    return StandingAuthorization(
        allowed=False,
        reason_code=f"{RESEARCH_REASON_PREFIX}{reason}",
        authorization_kind=RESEARCH_AUTHORIZATION_KIND,
    )


class BrowserResearchAuthorizer:
    """Composed only when research is enabled; a refusal uses ordinary approval."""

    def __init__(
        self,
        *,
        bookkeeping_owner: Principal | None = None,
        provider: BrowserProvider,
        uow_factory: UnitOfWorkFactory,
        policy: PolicyEngine,
        now: Callable[[], datetime],
    ) -> None:
        """Bind trusted profile, policy, snapshot and clock dependencies for each authorization."""
        self._bookkeeping_owner = bookkeeping_owner
        self._provider = provider
        self._uow_factory = uow_factory
        self._policy = policy
        self._now = now

    async def authorize(
        self,
        *,
        action: ProposedAction,
        decision: PolicyDecision,
        principal: Principal,
        run: Run,
        agent_version: str,
        action_deadline: datetime,
        turn: AuthorizationTurn | None = None,
    ) -> StandingAuthorization:
        """Authorize an ordinary owner-origin action only with current profile and page evidence."""
        if not (
            action.kind is ActionKind.TOOL_CALL
            and action.name == "browser.act"
            and action.target.kind == "browser_provider"
            and action.target.isolated
            and action.target.network_enabled
            and action.side_effect is SideEffectClass.EXTERNAL_WRITE
            and action.risk is RiskLevel.HIGH
            and action.idempotency is IdempotencyClass.NON_IDEMPOTENT
            and decision.decision is PolicyDecisionType.REQUIRE_APPROVAL
        ):
            # Not a browser action this permission could ever cover; names no reason.
            return StandingAuthorization(
                allowed=False, reason_code=f"{RESEARCH_REASON_PREFIX}not_applicable"
            )
        if not (
            run.kind is RunKind.INTERACTIVE
            and run.parent_run_id is None
            and run.tenant_id == principal.tenant_id
            and run.agent_version == agent_version
            and "browser.profile.read" in principal.scopes
        ):
            return _refused("ineligible_run")
        if turn is None or turn.newest_user_trust is not TrustLevel.USER:
            return _refused("untrusted_turn")
        # ADR-0386: a read or a separately authorized script can precede
        # navigation, never typing what it read into the page.
        bookkeeping = not turn_is_browser_only(turn)
        other = (
            turn.tool_names
            - BROWSER_TOOL_NAMES
            - {
                "context.update_working_state",
                "system.current_time",
            }
        )
        if other - turn.read_only_tools - {"sandbox.run_code"}:
            return _refused("turn_not_browser_only")
        if self._now() >= action_deadline:
            return _refused("deadline_passed")
        try:
            browser_action = BrowserAction.model_validate(action.arguments)
        except ValueError:
            return _refused("invalid_action")
        try:
            async with self._uow_factory() as uow:
                session = await uow.sessions.get(run.session_id, principal)
                if session.principal_id != principal.principal_id:
                    return _refused("not_owner_seed")
                seed = await uow.events.latest_before(
                    session.id, run.seed_event_sequence + 1, "user.message.created", principal
                )
                if not (
                    seed is not None
                    and seed.run_id == run.id
                    and seed.sequence == run.seed_event_sequence
                    and seed.actor_id == principal.principal_id
                    and (
                        seed.actor_type == "principal"
                        or (
                            seed.actor_type == "scheduler"
                            and SESSION_SCHEDULE_ID_METADATA_KEY in session.metadata
                        )
                    )
                ):
                    return _refused("not_owner_seed")
                selected = session.metadata.get(SESSION_BROWSER_PROFILE_METADATA_KEY)
                if not isinstance(selected, str):
                    return _refused("profile_unavailable")
                profile = await uow.browser_profiles.get(UUID(selected), principal)
                if not (
                    profile.status is BrowserProfileStatus.READY
                    and profile.principal_id == principal.principal_id
                ):
                    return _refused("profile_unavailable")
        except (ValueError, NotFoundError):
            return _refused("profile_unavailable")
        page = await browser_snapshot_in_session(self._provider, run.session_id)
        view = describe_browser_action(browser_action, page)
        if not view.described or view.observation is None or view.element is None:
            return _refused("observation_unavailable")
        origin = browser_origin(view.observation.url)
        if origin not in profile.allowed_origins:
            return _refused("outside_profile_origin")
        card_activity = chase_card_activity(view.observation.url)
        if card_activity and seed.actor_type != "principal":
            return _refused("not_owner_seed")
        if card_activity and other:
            # ADR-0300: card activity is never covered after an outside read. Its
            # data requests are not plain reads the navigation rule could admit.
            return _refused("turn_not_browser_only")
        navigation_only = not card_activity and (
            bool(other) or (view.facts is not None and view.facts.inert_link)
        )
        if (navigation_only or (bookkeeping and not card_activity)) and not (
            self._bookkeeping_owner is not None
            and owned_by(self._bookkeeping_owner, principal)
            and "approval.resolve" in principal.scopes
            and seed.actor_type == "principal"
            and session_is_owner_chat(session.metadata)
        ):
            return _refused("turn_not_browser_only")
        covered = task_grant_coverage(
            action=browser_action,
            page_url=view.observation.url,
            role=view.element.role,
            labels=element_labels(view.element, view.facts),
            facts=view.facts,
            option_texts=option_texts(browser_action),
            origin=origin,
            path_prefix=None,
            disabled=view.element.disabled,
            card_activity=card_activity,
            navigation_only=navigation_only,
        )
        enforced = page is not None and page.facts is not None and page.facts.read_navigation
        if covered.reason == "not_navigation" or (
            covered.covered and navigation_only and not enforced
        ):
            # An earlier release rejects a whole approval record whose reason it
            # does not know, so a rollback could neither show, resolve nor expire
            # it. Keep the code that release gave the same action (ADR-0386).
            return _refused("turn_not_browser_only" if other else "link_outside_prefix")
        if not covered.covered:
            return _refused(covered.reason or "facts_unavailable")
        current = await self._policy.evaluate(
            action.model_copy(update={"evaluated_at": self._now()}), principal, run
        )
        if (
            current.decision is not PolicyDecisionType.REQUIRE_APPROVAL
            or current.policy_version != decision.policy_version
        ):
            return _refused("policy_changed")
        return StandingAuthorization(
            allowed=True,
            reason_code=f"{RESEARCH_REASON_PREFIX}authorized",
            authorization_kind=RESEARCH_AUTHORIZATION_KIND,
            authorization_ref=f"{profile.id}:{profile.generation}:{seed.sequence}",
            authorization_view=approval_argument_view(view.arguments),
            dispatch_constraint=BrowserDispatchConstraint(
                grant_kind="research",
                card_activity_only=card_activity,
                navigation_only=navigation_only,
                origins=(origin,),
                not_after=action_deadline,
                consequence_ceiling="unknown",
                max_text_characters=256,
            ),
        )
