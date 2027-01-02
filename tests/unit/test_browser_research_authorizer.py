"""The browser research permission is bound to owner provenance and live constraints."""

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.application.browser_research import BrowserResearchAuthorizer
from agent_core.domain.browser import (
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserProfileStatus,
    BrowserTargetFacts,
)
from agent_core.domain.events import NewEvent
from agent_core.domain.policies import AuthorizationTurn, PolicyDecisionType, TrustLevel
from tests.unit.test_browser_act_approval_view import ORIGIN, snapshot
from tests.unit.test_browser_task_grant_authorizer import (
    BROWSER_TURN,
    RUN,
    SESSION,
    WHEN,
    decision,
    harness,
    owner,
    proposed,
    run,
)

REFUSAL_REASONS = {
    "untrusted_turn": "untrusted_turn",
    "untrusted_seed": "not_owner_seed",
    "different_actor": "not_owner_seed",
    "child": "ineligible_run",
    "agent_changed": "ineligible_run",
    "missing_scope": "ineligible_run",
    "missing_binding": "profile_unavailable",
    "revoked": "profile_unavailable",
    "foreign_profile": "profile_unavailable",
    "foreign_origin": "outside_profile_origin",
    "stale_page": "observation_unavailable",
    "policy_changed": "policy_changed",
    "policy_denied": "policy_changed",
    "expired": "deadline_passed",
    "sensitive_page": "sensitive_path",
    "named_consequence": "excluded.publication",
    "incomplete_facts": "facts_unavailable",
    "cross_origin_link": "link_outside_prefix",
    "typed_text_after_email": "turn_not_browser_only",
    "after_other_tool": "turn_not_browser_only",
    "dashboard_after_mail": "turn_not_browser_only",
}


@pytest.mark.parametrize(
    "problem",
    [
        None,
        "scheduler",
        "dated_post_link",
        "untrusted_turn",
        "untrusted_seed",
        "different_actor",
        "child",
        "agent_changed",
        "missing_binding",
        "revoked",
        "foreign_profile",
        "foreign_origin",
        "stale_page",
        "missing_scope",
        "policy_changed",
        "policy_denied",
        "expired",
        "sensitive_page",
        "named_consequence",
        "incomplete_facts",
        "cross_origin_link",
        "typed_text",
        "typed_text_after_email",
        "after_other_tool",
        "bookkeeping_elsewhere",
        "dashboard_bookkeeping",
        "dashboard_after_mail",
    ],
)
async def test_research_permission_boundaries(problem: str | None) -> None:
    """Allow trusted ordinary controls while each missing authority or live fact fails closed."""
    page = snapshot()
    profile_update: dict[str, Any] = {}
    metadata = None
    if problem in {"dashboard_bookkeeping", "dashboard_after_mail"}:
        profile_update["allowed_origins"] = ("https://secure.chase.com",)
        page = snapshot(
            url="https://secure.chase.com/web/auth/dashboard#/dashboard/transactions/123/CARD/BAC",
            name="See all transactions",
        )
    if problem == "missing_binding":
        metadata = {}
    if problem == "scheduler":
        from tests.unit.test_browser_task_grant_authorizer import PROFILE

        metadata = {"browser_profile_id": str(PROFILE), "schedule_id": str(UUID(int=9))}
    if problem == "revoked":
        profile_update["status"] = BrowserProfileStatus.REVOKED
    if problem == "foreign_profile":
        profile_update["principal_id"] = "someone-else"
    if problem == "foreign_origin":
        page = snapshot(url="https://other.example/lesson")
    if problem == "sensitive_page":
        page = snapshot(url=ORIGIN + "/settings")
    if problem == "named_consequence":
        page = snapshot(name="Send message")
    if problem in {"typed_text", "typed_text_after_email"}:
        page = snapshot(role="textbox", facts=BrowserElementFacts(field_kind=BrowserFieldKind.TEXT))
    if problem == "dated_post_link":
        # Friday's interruption: a dated post link inside the profile's origin.
        page = snapshot(
            url=ORIGIN + "/rasbt",
            role="link",
            name="Sep 9",
            facts=BrowserElementFacts(
                field_kind=BrowserFieldKind.NONE,
                link_target=BrowserTargetFacts(
                    same_origin=True, first_segment="rasbt", sensitive_path=False
                ),
            ),
        )
    if problem in {"incomplete_facts", "cross_origin_link"}:
        assert page.facts is not None
        facts = page.facts.elements["revision-7:0"]
        change = (
            {"labels_truncated": True}
            if problem == "incomplete_facts"
            else {
                "link_target": BrowserTargetFacts(
                    same_origin=False, first_segment="elsewhere", sensitive_path=False
                )
            }
        )
        page.facts.elements["revision-7:0"] = facts.model_copy(update=change)
    h = await harness(page=page, metadata=metadata, profile_update=profile_update, with_grant=False)
    principal = owner().model_copy(update={"scopes": {"browser.profile.read"}})
    if problem == "bookkeeping_elsewhere":
        principal.scopes.add("approval.resolve")
    if problem == "missing_scope":
        principal = principal.model_copy(update={"scopes": set()})
    current = run()
    async with h.uow_factory() as uow:
        await uow.runs.create(current)
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type="surface"
                if problem == "untrusted_seed"
                else "scheduler"
                if problem == "scheduler"
                else "principal",
                actor_id="someone-else" if problem == "different_actor" else principal.principal_id,
                payload={"content": "Research the account."},
            )
        )
    current = current.model_copy(update={"seed_event_sequence": seed.sequence})
    if problem == "child":
        current = current.model_copy(update={"parent_run_id": UUID(int=8)})
    action = proposed()
    if problem in {"typed_text", "typed_text_after_email"}:
        action = proposed(
            {
                "kind": "type",
                "expected_revision": "revision-7",
                "ref": "revision-7:0",
                "value": "private value",
            }
        )
    turn = BROWSER_TURN
    if problem == "untrusted_turn":
        turn = AuthorizationTurn(newest_user_trust=TrustLevel.EXTERNAL_UNTRUSTED)
    if problem in {"typed_text_after_email", "after_other_tool"}:
        # ADR-0129 G5: a turn that read mail, memory or another tool's output
        # could type that data into the page, so it keeps ordinary approval.
        other = "email.read" if problem == "typed_text_after_email" else "web.search"
        turn = AuthorizationTurn(
            newest_user_trust=TrustLevel.USER, tool_names=frozenset({other, "browser.act"})
        )
    if problem in {"dashboard_bookkeeping", "dashboard_after_mail", "bookkeeping_elsewhere"}:
        # ADR-0300: the agent checks the clock to choose a date range.
        names = {"browser.act", "context.update_working_state", "system.current_time"}
        if problem == "dashboard_after_mail":
            names.add("email.read")
        turn = AuthorizationTurn(newest_user_trust=TrustLevel.USER, tool_names=frozenset(names))
    if problem == "stale_page":
        action.arguments["expected_revision"] = "old"
    if problem == "policy_changed":
        h.policy.version = "changed"
    if problem == "policy_denied":
        h.policy.decision = PolicyDecisionType.DENY
    result = await BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    ).authorize(
        action=action,
        decision=decision(),
        principal=principal,
        run=current,
        agent_version="changed" if problem == "agent_changed" else current.agent_version,
        action_deadline=WHEN if problem == "expired" else WHEN + timedelta(seconds=30),
        turn=turn,
    )
    assert result.allowed is (
        problem
        in {
            None,
            "scheduler",
            "dated_post_link",
            "typed_text",
            "dashboard_bookkeeping",
            "bookkeeping_elsewhere",
        }
    )
    if not result.allowed:
        # ADR-0263: each refusal names its closed, content-free reason.
        assert problem is not None
        assert result.authorization_kind == "browser_research"
        assert result.reason_code == f"browser.research.{REFUSAL_REASONS[problem]}"
    if result.allowed:
        assert result.dispatch_constraint is not None
        assert result.dispatch_constraint.grant_kind == "research"
        assert result.dispatch_constraint.path_prefix is None
        assert result.dispatch_constraint.card_activity_only == (problem == "dashboard_bookkeeping")
        assert result.dispatch_constraint.origins == (
            ("https://secure.chase.com",) if problem == "dashboard_bookkeeping" else (ORIGIN,)
        )
        assert result.authorization_ref is not None


@pytest.mark.parametrize("origin", ["https://library.example.org", "https://reports.example.com"])
async def test_owner_script_and_table_read_keep_navigation_for_a_whole_collection(
    origin: str,
) -> None:
    from unittest.mock import Mock

    from agent_core.tools.executor import _active_turn_facts
    from agent_core.tools.project_tables import ProjectTableTool
    from agent_core.tools.sandbox_run_code import SandboxRunCodeTool
    from tests.unit.test_active_turn_facts import call, checkpoint, user

    source = checkpoint(
        user("Read the entire collection."),
        call("tool.call", {"name": "records.read_table", "arguments": {}}, 0),
        call("sandbox.run_code", {}, 1),
    )
    source.pinned_tool_specs["records.read_table"] = ProjectTableTool(
        Mock(), Mock(), owner(), write=False
    ).spec
    source.pinned_tool_specs["sandbox.run_code"] = SandboxRunCodeTool.spec
    turn = _active_turn_facts(source)
    h = await harness(profile_update={"allowed_origins": (origin,)}, with_grant=False)
    principal = owner().model_copy(update={"scopes": {"browser.profile.read", "approval.resolve"}})
    current = run()
    async with h.uow_factory() as uow:
        await uow.runs.create(current)
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type="principal",
                actor_id=principal.principal_id,
                payload={"content": "Read the collection."},
            )
        )
    current = current.model_copy(update={"seed_event_sequence": seed.sequence})
    authorizer = BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    )
    for index in range(63):
        h.provider.snapshots[SESSION] = snapshot(
            url=f"{origin}/collection/{index}", role="link", name=f"Volume {index}"
        )
        result = await authorizer.authorize(
            action=proposed(),
            decision=decision(),
            principal=principal,
            run=current,
            agent_version=current.agent_version,
            action_deadline=WHEN + timedelta(seconds=30),
            turn=turn,
        )
        assert result.allowed, result.reason_code
        assert result.dispatch_constraint is not None
        assert result.dispatch_constraint.navigation_only
        assert result.dispatch_constraint.origins == (origin,)
        assert result.authorization_view is not None
        assert result.authorization_view["element_name"] == f"Volume {index}"


@pytest.mark.parametrize(
    ("kind", "allowed"),
    [("placeholder_link", True), ("typing", False), ("unknown_button", False)],
)
async def test_saving_what_was_read_keeps_only_navigation_for_the_next_entry(
    kind: str, allowed: bool
) -> None:
    """A collection is read and saved in turns. A save, including one refused for
    its arguments before it ran, puts nothing into the page, so the next entry's
    link stays open while typing and unknown buttons still ask (ADR-0386)."""
    from unittest.mock import Mock

    from agent_core.tools.executor import _active_turn_facts
    from agent_core.tools.project_tables import ProjectTableTool
    from agent_core.tools.sandbox_run_code import SandboxRunCodeTool
    from tests.unit.test_active_turn_facts import call, checkpoint, user

    source = checkpoint(
        user("Get every entry and add them to the database."),
        call("tool.call", {"name": "records.read_table", "arguments": {}}, 0),
        call("tool.call", {"name": "records.write_table", "arguments": {}}, 1),
        call("sandbox.run_code", {}, 2),
    )
    for write in (False, True):
        spec = ProjectTableTool(Mock(), Mock(), owner(), write=write).spec
        source.pinned_tool_specs[spec.name] = spec
    source.pinned_tool_specs["sandbox.run_code"] = SandboxRunCodeTool.spec

    page = snapshot(
        role={"placeholder_link": "link", "typing": "textbox", "unknown_button": "button"}[kind],
        name="Volume 2",
        facts=BrowserElementFacts(field_kind=BrowserFieldKind.TEXT)
        if kind == "typing"
        else BrowserElementFacts(
            field_kind=BrowserFieldKind.NONE,
            inert_link=True,
            link_target=BrowserTargetFacts(same_origin=False),
        )
        if kind == "placeholder_link"
        else None,
    )
    h = await harness(page=page, with_grant=False)
    principal = owner().model_copy(update={"scopes": {"browser.profile.read", "approval.resolve"}})
    current = run()
    async with h.uow_factory() as uow:
        await uow.runs.create(current)
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type="principal",
                actor_id=principal.principal_id,
                payload={"content": "Get every entry and add them to the database."},
            )
        )
    action = proposed()
    if kind == "typing":
        action = proposed(
            {
                "kind": "type",
                "expected_revision": "revision-7",
                "ref": "revision-7:0",
                "value": "saved value",
            }
        )
    result = await BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    ).authorize(
        action=action,
        decision=decision(),
        principal=principal,
        run=current.model_copy(update={"seed_event_sequence": seed.sequence}),
        agent_version=current.agent_version,
        action_deadline=WHEN + timedelta(seconds=30),
        turn=_active_turn_facts(source),
    )
    assert result.allowed is allowed, result.reason_code
    if allowed:
        assert result.dispatch_constraint is not None
        assert result.dispatch_constraint.navigation_only
    else:
        assert result.reason_code == "browser.research.turn_not_browser_only"


@pytest.mark.parametrize("opened_by", ["principal", "scheduler"])
async def test_the_owners_reply_in_a_scheduled_chat_can_open_links_after_a_script(
    opened_by: str,
) -> None:
    """ADR-0389: who wrote the request decides, not who started the chat. The
    schedule's own run keeps the narrower rule ADR-0386 gave it."""
    from tests.unit.test_browser_task_grant_authorizer import PROFILE

    h = await harness(
        page=snapshot(role="link", name="34m"),
        metadata={"browser_profile_id": str(PROFILE), "schedule_id": str(UUID(int=9))},
        with_grant=False,
    )
    principal = owner().model_copy(update={"scopes": {"browser.profile.read", "approval.resolve"}})
    current = run()
    async with h.uow_factory() as uow:
        await uow.runs.create(current)
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type=opened_by,
                actor_id=principal.principal_id,
                payload={"content": "What is new in my feed?"},
            )
        )
    result = await BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    ).authorize(
        action=proposed(),
        decision=decision(),
        principal=principal,
        run=current.model_copy(update={"seed_event_sequence": seed.sequence}),
        agent_version=current.agent_version,
        action_deadline=WHEN + timedelta(seconds=30),
        turn=AuthorizationTurn(
            newest_user_trust=TrustLevel.USER,
            tool_names=frozenset({"browser.observe", "sandbox.run_code"}),
        ),
    )
    assert result.allowed is (opened_by == "principal"), result.reason_code
    if result.allowed:
        assert result.dispatch_constraint is not None
        assert result.dispatch_constraint.navigation_only


@pytest.mark.parametrize("page_kind", ["unknown_button", "card", "older_service"])
@pytest.mark.parametrize("mixed_read", [True, False])
async def test_a_navigation_refusal_is_stored_in_words_an_earlier_release_reads(
    mixed_read: bool, page_kind: str
) -> None:
    """A rollback reads pending approvals with the earlier closed list, so a
    refusal ADR-0386 adds keeps the code that release gave the same action. Card
    activity stays closed after an outside read (ADR-0300), and a browser service
    that does not announce the rule would reject the act instead of checking it."""
    from agent_core.domain.browser_task_grants import RESEARCH_NOT_COVERED_REASONS

    card_page = page_kind == "card"
    link = BrowserTargetFacts(same_origin=False)
    page = snapshot(
        url="https://secure.chase.com/web/auth/dashboard#/dashboard/transactions/123/CARD/BAC"
        if card_page
        else ORIGIN + "/lesson",
        role="button" if page_kind == "unknown_button" else "link",
        name="Reveal answer" if page_kind == "unknown_button" else "See all transactions",
        facts=None
        if mixed_read
        else BrowserElementFacts(
            field_kind=BrowserFieldKind.NONE, inert_link=True, link_target=link
        ),
    )
    if page_kind == "older_service":
        assert page.facts is not None
        page = page.model_copy(
            update={"facts": page.facts.model_copy(update={"read_navigation": False})}
        )
    origin = "https://secure.chase.com" if card_page else ORIGIN
    h = await harness(profile_update={"allowed_origins": (origin,)}, with_grant=False)
    h.provider.snapshots[SESSION] = page
    principal = owner().model_copy(update={"scopes": {"browser.profile.read", "approval.resolve"}})
    current = run()
    async with h.uow_factory() as uow:
        await uow.runs.create(current)
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type="principal",
                actor_id=principal.principal_id,
                payload={"content": "Read the collection."},
            )
        )
    names = {"browser.act", "records.read"} if mixed_read else {"browser.act"}
    result = await BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    ).authorize(
        action=proposed(),
        decision=decision(),
        principal=principal,
        run=current.model_copy(update={"seed_event_sequence": seed.sequence}),
        agent_version=current.agent_version,
        action_deadline=WHEN + timedelta(seconds=30),
        turn=AuthorizationTurn(
            newest_user_trust=TrustLevel.USER,
            tool_names=frozenset(names),
        ),
    )
    expected = "turn_not_browser_only" if mixed_read else "link_outside_prefix"
    assert not result.allowed
    assert result.reason_code == f"browser.research.{expected}"
    assert "not_navigation" not in RESEARCH_NOT_COVERED_REASONS


@pytest.mark.parametrize(
    "change",
    ["another_tool", "worker_target", "already_allowed", "denied"],
)
async def test_an_action_the_permission_could_never_cover_names_no_authority(change: str) -> None:
    """Only a ``browser.act`` awaiting approval is the permission's to answer; for
    anything else it names no authorization kind, so no card cites it."""
    h = await harness(with_grant=False)
    action = proposed(name="browser.navigate") if change == "another_tool" else proposed()
    if change == "worker_target":
        action = action.model_copy(
            update={"target": action.target.model_copy(update={"kind": "worker"})}
        )
    verdict = decision()
    if change in {"already_allowed", "denied"}:
        kind = PolicyDecisionType.ALLOW if change == "already_allowed" else PolicyDecisionType.DENY
        verdict = verdict.model_copy(update={"decision": kind})

    result = await BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    ).authorize(
        action=action,
        decision=verdict,
        principal=owner().model_copy(update={"scopes": {"browser.profile.read"}}),
        run=run(),
        agent_version=run().agent_version,
        action_deadline=WHEN + timedelta(seconds=30),
        turn=BROWSER_TURN,
    )

    assert (result.allowed, result.reason_code) == (False, "browser.research.not_applicable")
    assert (result.authorization_kind, result.dispatch_constraint) == (None, None)
    assert h.policy.calls == []


@pytest.mark.parametrize("problem", ["invalid_action", "scheduled_card_activity"])
async def test_research_refuses_malformed_actions_and_scheduled_card_activity(
    problem: str,
) -> None:
    """ADR-0300: card activity opens only for the owner's own message, never a
    schedule's; arguments that are not a browser action are never described."""
    from tests.unit.test_browser_task_grant_authorizer import PROFILE

    scheduled = problem == "scheduled_card_activity"
    h = await harness(
        page=snapshot(
            url="https://secure.chase.com/web/auth/dashboard#/dashboard/transactions/123/CARD/BAC",
            name="See all transactions",
        )
        if scheduled
        else snapshot(),
        metadata={"browser_profile_id": str(PROFILE), "schedule_id": str(UUID(int=9))}
        if scheduled
        else None,
        profile_update={"allowed_origins": ("https://secure.chase.com",)} if scheduled else {},
        with_grant=False,
    )
    principal = owner().model_copy(update={"scopes": {"browser.profile.read"}})
    current = run()
    async with h.uow_factory() as uow:
        await uow.runs.create(current)
        seed = await uow.events.append(
            NewEvent(
                session_id=SESSION,
                run_id=RUN,
                event_type="user.message.created",
                actor_type="scheduler" if scheduled else "principal",
                actor_id=principal.principal_id,
                payload={"content": "Review the card activity."},
            )
        )

    result = await BrowserResearchAuthorizer(
        bookkeeping_owner=owner(),
        provider=h.provider,
        uow_factory=h.uow_factory,
        policy=h.policy,
        now=lambda: WHEN,
    ).authorize(
        action=proposed()
        if scheduled
        else proposed({"kind": "click", "expected_revision": "revision-7"}),
        decision=decision(),
        principal=principal,
        run=current.model_copy(update={"seed_event_sequence": seed.sequence}),
        agent_version=current.agent_version,
        action_deadline=WHEN + timedelta(seconds=30),
        turn=BROWSER_TURN,
    )

    expected = "not_owner_seed" if scheduled else "invalid_action"
    assert (result.allowed, result.reason_code) == (False, f"browser.research.{expected}")
    assert result.authorization_kind == "browser_research"
    assert result.dispatch_constraint is None
