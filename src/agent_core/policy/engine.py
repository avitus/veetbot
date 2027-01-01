"""Pure deterministic policy evaluation and its async port adapter."""

from __future__ import annotations

from pydantic import ValidationError

from agent_core.domain.agents import Principal
from agent_core.domain.artifacts import ARTIFACT_DELETE_TOOL_NAME
from agent_core.domain.browser import BrowserAction, BrowserActionKind, BrowserCondition
from agent_core.domain.devices import FOLDER_WRITE_NAME, folder_permission
from agent_core.domain.email_subscriptions import UNSUBSCRIBE_TOOL_NAME
from agent_core.domain.policies import (
    POLICY_DECISION_RANK,
    ActionKind,
    IdempotencyClass,
    LoadedRuleset,
    PolicyCondition,
    PolicyDecision,
    PolicyDecisionRank,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    TrustLevel,
)
from agent_core.domain.runs import Run
from agent_core.mcp.configuration import (
    is_model_email_attachment_action,
    is_mutating_email_server_id,
)
from agent_core.policy.hardline import hardline_matches

_WEB_PROVIDER_TOOLS = frozenset({"web.search", "web.fetch", "web.fetch_json", "web.inspect_image"})
_BROWSER_PROVIDER_TOOLS = frozenset({"browser.navigate", "browser.observe"})
# The "May authorize" column of the trust table in policy-and-approvals.md.
# Content can inform a decision; only platform configuration and the
# principal's own scopes can authorize one.
AUTHORIZING_ORIGINS = frozenset(
    {
        TrustLevel.PLATFORM,
        TrustLevel.TRUSTED_CONFIGURATION,
        TrustLevel.USER,
    }
)

_RANK = POLICY_DECISION_RANK


def combine_decision_types(
    deterministic: PolicyDecisionType, advisory: PolicyDecisionType | None
) -> PolicyDecisionType:
    """Combine by maximum restrictiveness; advisory abstention is ``None``."""

    if advisory is None or _RANK[deterministic] >= _RANK[advisory]:
        return deterministic
    return advisory


def _path_inside_workspace(action: ProposedAction) -> bool:
    value = action.arguments.get("path")
    if not isinstance(value, str) or value.startswith("/") or "\\" in value:
        return False
    if value == "":
        return action.target.kind in {"in_process", "sandbox"}
    components = tuple(value.split("/"))
    return (
        action.target.kind in {"in_process", "sandbox"}
        and bool(components)
        and all(component not in {"", ".", ".."} for component in components)
    )


def _condition_holds(condition: PolicyCondition | None, action: ProposedAction) -> bool:
    """Match a policy condition against the classified action and its target."""
    if condition is None:
        return True
    if condition is PolicyCondition.PATH_INSIDE_WORKSPACE:
        return _path_inside_workspace(action)
    if condition is PolicyCondition.HOST_ON_ALLOWLIST:
        # Fixed provider targets are constructed only for exact builtin tools.
        # The web adapter fixes its API endpoint, while the browser binding
        # independently enforces its trusted origin policy before navigation.
        # The public image broker pins each hop to a validated public address.
        fixed_provider_target = (
            action.target.kind == "web_provider"
            and action.target.network_enabled
            and action.name in _WEB_PROVIDER_TOOLS
        ) or (
            action.target.kind == "browser_provider"
            and action.target.isolated
            and action.target.network_enabled
            and action.name in _BROWSER_PROVIDER_TOOLS
        )
        operator_classified_mcp_read = action.target.kind == "mcp"
        return (
            (fixed_provider_target or operator_classified_mcp_read)
            and action.side_effect is SideEffectClass.NETWORK_READ
            and action.idempotency is IdempotencyClass.READ_ONLY
        )
    if condition is PolicyCondition.TARGET_ISOLATED:
        return action.target.isolated
    if condition is PolicyCondition.BOUNDED_BROWSER_SCROLL:
        return _bounded_browser_scroll(action)
    return False


def _bounded_browser_scroll(action: ProposedAction) -> bool:
    """Recognize only the explicitly permitted gesture, never page claims of safety."""

    if not (
        action.kind is ActionKind.TOOL_CALL
        and action.name == "browser.act"
        and action.target.kind == "browser_provider"
        and action.target.isolated
        and action.target.network_enabled
        and action.side_effect is SideEffectClass.EXTERNAL_WRITE
        and action.risk is RiskLevel.HIGH
        and action.idempotency is IdempotencyClass.NON_IDEMPOTENT
    ):
        return False
    arguments = action.arguments
    if set(arguments) - {"kind", "expected_revision", "ref", "delta_y", "postcondition"}:
        return False
    # Do not let Pydantic coerce booleans, strings or fractions into a gesture.
    if type(arguments.get("delta_y")) is not int:
        return False
    try:
        if "postcondition" in arguments:
            BrowserCondition.model_validate(arguments["postcondition"])
        scroll = BrowserAction.model_validate(
            {key: value for key, value in arguments.items() if key != "postcondition"}
        )
    except (ValidationError, ValueError):
        return False
    return scroll.kind is BrowserActionKind.SCROLL


def evaluate_deterministic(
    action: ProposedAction,
    principal: Principal,
    run: Run,
    ruleset: LoadedRuleset,
) -> PolicyDecision:
    """Evaluate without I/O, ambient clocks, mutation, or hidden state."""

    del principal, run
    if action.kind is ActionKind.SKILL_AUTHORING and action.origin_trust is not TrustLevel.USER:
        return PolicyDecision(
            decision=PolicyDecisionType.DENY,
            reason_code="policy.skill.origin_untrusted",
            explanation="Skill authoring requires a user-trusted turn.",
            policy_version=ruleset.policy_version,
        )
    for hardline_rule in ruleset.hardline:
        if hardline_matches(hardline_rule, action):
            return PolicyDecision(
                decision=PolicyDecisionType.DENY,
                reason_code=hardline_rule.message_code,
                explanation=f"Hardline rule {hardline_rule.id} denied the action.",
                policy_version=ruleset.policy_version,
            )
    if (
        action.name == ARTIFACT_DELETE_TOOL_NAME
        and action.origin_trust is TrustLevel.EXTERNAL_UNTRUSTED
    ):
        return PolicyDecision(
            decision=PolicyDecisionType.DENY,
            reason_code="artifact.untrusted_turn",
            explanation="Outside content cannot authorize deleting a chat file.",
            policy_version=ruleset.policy_version,
        )
    # A tool-name-keyed entry decides for exactly the tool it names; every other
    # tool in the side-effect class keeps the class's decision. The trust
    # overlay below still applies to whatever the entry decided.
    rule_name = None if action.name == FOLDER_WRITE_NAME else action.name
    if (
        folder_permission(action.name) == FOLDER_WRITE_NAME
        and action.target.kind == "device"
        and action.target.device_id
        and action.side_effect is SideEffectClass.EXTERNAL_WRITE
    ):
        rule_name = FOLDER_WRITE_NAME
    tool_rules = tuple(rule for rule in ruleset.tool_rules if rule.tool_name == rule_name)
    matching = tuple(rule for rule in ruleset.rules if rule.side_effect is action.side_effect)
    if len(tool_rules) > 1 or len(matching) != 1:
        return PolicyDecision(
            decision=ruleset.unknown_tool_decision,
            reason_code="policy.unclassifiable_action",
            explanation="The action could not be classified by the loaded policy profile.",
            policy_version=ruleset.policy_version,
        )
    rule = tool_rules[0] if tool_rules else matching[0]
    allowed = _condition_holds(rule.condition, action)
    decision = rule.decision if allowed else (rule.otherwise or ruleset.default_effect)
    # The argument half of the overlay is normally suppressed only for a rule that
    # explicitly declares its human confirmation: that tool shows the arguments
    # to the person who completes the action, so re-escalating on model-authored
    # arguments would refuse what that person is already looking at.
    #
    # The bounded-scroll exception below carries its own explicit gesture permission.
    # The origin half then follows the trust table's "May authorize" column
    # rather than one label's identity, so MEMORY and KNOWLEDGE escalate exactly
    # as EXTERNAL_UNTRUSTED does. This is defense in depth, not containment:
    # origin trust is scoped to the active turn and resets at the next user
    # message, so a prior-turn injection followed by an owner message is not
    # caught here. The tool's own human confirmation is the control that holds.
    confirmed_by_human = bool(tool_rules) and tool_rules[0].human_confirms_arguments
    # ADR-0168 permits the bounded gesture itself. Its page-derived reference
    # cannot turn it into another action; untrusted origins still cannot authorize.
    permitted_scroll = rule.condition is PolicyCondition.BOUNDED_BROWSER_SCROLL and allowed
    origin_untrusted = (
        action.origin_trust not in AUTHORIZING_ORIGINS
        if tool_rules
        else action.origin_trust is TrustLevel.EXTERNAL_UNTRUSTED
    )
    if permitted_scroll:
        # Reading the feed taints origin_trust. The pipeline separately records
        # who opened this turn; page content cannot supply or replace that fact.
        origin_untrusted = (
            action.newest_user_trust
            if action.newest_user_trust is not None
            else action.origin_trust
        ) not in AUTHORIZING_ORIGINS
    untrusted_input = origin_untrusted or (
        not (confirmed_by_human or permitted_scroll)
        and TrustLevel.EXTERNAL_UNTRUSTED in action.argument_trust.values()
    )
    if (
        (
            action.target.kind == "mcp"
            and (
                is_mutating_email_server_id(action.target.server_id)
                or action.target.server_id == "bland_call"
                or is_model_email_attachment_action(action.target.server_id, action.name)
            )
        )
        or action.name in {UNSUBSCRIBE_TOOL_NAME, ARTIFACT_DELETE_TOOL_NAME}
        or action.submitted_skill_draft
    ) and _RANK[decision] < PolicyDecisionRank.REQUIRE_APPROVAL:
        # ADRs 0071, 0097 and 0112 forbid policy profiles from turning mailbox mutations,
        # sends, telephone calls, or unsubscribe requests into standing allows. A
        # standing-grant design must own any relaxation rather than hiding it in a profile.
        # ADR-0296 holds Chat saving an email attachment to the same floor.
        decision = PolicyDecisionType.REQUIRE_APPROVAL
    escalated = (
        decision
        in {
            PolicyDecisionType.ALLOW,
            PolicyDecisionType.ALLOW_WITH_MODIFICATIONS,
        }
        and ruleset.external_untrusted_requires_approval
        and untrusted_input
        and action.side_effect
        not in {
            SideEffectClass.NONE,
            SideEffectClass.WORKSPACE_READ,
            SideEffectClass.NETWORK_READ,
        }
    )
    if escalated:
        decision = PolicyDecisionType.REQUIRE_APPROVAL
    reason = (
        f"policy.tool.{rule_name}" if tool_rules else f"policy.matrix.{action.side_effect.value}"
    )
    return PolicyDecision(
        decision=decision,
        reason_code=reason,
        explanation=f"The {ruleset.profile_name} profile evaluated {action.side_effect.value}.",
        policy_version=ruleset.policy_version,
        untrusted_escalation=escalated,
    )


class DeterministicPolicyEngine:
    def __init__(self, ruleset: LoadedRuleset) -> None:
        self.ruleset = ruleset

    async def evaluate(
        self, action: ProposedAction, principal: Principal, run: Run
    ) -> PolicyDecision:
        return evaluate_deterministic(action, principal, run, self.ruleset)
