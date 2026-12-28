"""An explicit MagicPath request covers discovery and one private design draft."""

from pathlib import Path
from typing import Any

import pytest

from agent_core.domain.mcp import (
    MCPCallResult,
    MCPDiscovery,
    MCPRemoteTool,
    MCPServerAccess,
    ScriptedMCPResponse,
    ScriptedMCPServer,
)
from agent_core.domain.messages import ScriptedToolCall, ScriptedTurn, StopReason
from tests.gates.test_deferred_tools_adr0123 import _production
from tests.gates.test_owner_mcp_servers_adr0255 import (
    ENABLED,
    _add_and_sign_in,
    _magicpath_gateway,
)

REQUEST = (
    "The PR panel needs work. Use MagicPath to redesign it with a cleaner layout for pull requests."
)
PROJECT = {
    "id": "123",
    "ownerType": "personal",
    "isSharingEnabled": False,
    "allowPublicListing": False,
    "isLibrary": False,
}
SHAPE = {"type": "text", "x": 10, "y": 10, "text": "Review"}
FILES = [{"path": "src/App.tsx", "content": "export default () => <h1>Reviews</h1>"}]
Call = tuple[str, dict[str, Any], dict[str, Any]]


async def _exercise(
    tmp_path: Path,
    instruction: str,
    calls: list[Call],
    *,
    denied: bool = False,
    withdrawn: bool = False,
) -> None:
    """Every call except the last must dispatch. The last must stop at a card."""
    turns = []
    methods = {}
    responses = []
    for method, args, result in calls:
        methods[method] = MCPRemoteTool(name=method, input_schema={"type": "object"})
        call = ScriptedToolCall(
            name="tool.call",
            arguments={"name": f"mcp.magicpath.{method}", "arguments": args},
        )
        turns.append(ScriptedTurn(tool_calls=[call], stop_reason=StopReason.TOOL_USE))
        responses.append(ScriptedMCPResponse(name=method, result=MCPCallResult(structured=result)))
    server = ScriptedMCPServer(
        name="magicpath",
        discovery=MCPDiscovery(tools=tuple(methods.values())),
        responses=tuple(responses),
    )
    factory, context = await _production(
        tmp_path,
        turns,
        extra_environment=ENABLED,
        extra_scripts={"magicpath": server},
        mcp_oauth_gateway=_magicpath_gateway(),
    )
    async with context as app:
        await _add_and_sign_in(app, MCPServerAccess.CHANGES)
        session = await app.sessions.create()
        run = await app.runs.submit(instruction, session)
        if withdrawn:
            assert sum(c.call_count for c in factory.created) == len(calls) - 1
            async with app.uow_factory() as uow:
                invocations = await uow.invocations.list_for_run(run, app.principal)
                final = invocations[-1]
                assert final.tool_name == f"mcp.magicpath.{calls[-1][0]}"
                assert final.outcome and final.outcome.reason_code == "tool.withdrawn"
            return
        if denied:
            assert not await app.approvals.list_pending(run_id=run)
            assert sum(c.call_count for c in factory.created) == len(calls) - 1
            async with app.uow_factory() as uow:
                invocations = await uow.invocations.list_for_run(run, app.principal)
            assert invocations[-1].tool_name == f"mcp.magicpath.{calls[-1][0]}"
            assert invocations[-1].status.value == "DENIED"
            assert invocations[-1].policy_decision is not None
            assert (
                invocations[-1].policy_decision.reason_code == "policy.hardline.secret_exfiltration"
            )
            return
        [pending] = await app.approvals.list_pending(run_id=run)
        assert pending.tool_name == f"mcp.magicpath.{calls[-1][0]}"
        assert pending.arguments == calls[-1][1]
        assert sum(c.call_count for c in factory.created) == len(calls) - 1
        async with app.uow_factory() as uow:
            events = await uow.events.list_after(session, 0, app.principal, run_id=run)
        assert (
            sum(
                e.event_type == "tool.call.authorized"
                and e.payload.get("authorization_kind") == "owner_request"
                for e in events
            )
            == len(calls) - 1
        )


async def test_requested_design_searches_and_private_draft_do_not_pause(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("search_components", {"query": "PR"}, {}),
            ("list_projects", {"limit": 25}, {"result": [PROJECT]}),
            ("search_components", {"query": "pull request"}, {}),
            ("get_project", {"projectId": "123"}, {}),
            ("list_components", {"projectId": "123", "limit": 30}, {}),
            ("get_canvas_context", {"projectId": "123", "view": "tree"}, {}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            (
                "start_component_code_session",
                {"projectId": "123", "name": "PR panel"},
                {"codeSessionId": "new-session"},
            ),
            (
                "submit_component_code",
                {"codeSessionId": "new-session", "files": FILES},
                {"jobId": "job-1"},
            ),
            ("get_component_build_status", {"jobId": "job-1"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction, project, method, args",
    [
        ("Do not use MagicPath to find PR.", PROJECT, "search_components", {"query": "PR"}),
        ("If needed, use MagicPath to design PR.", PROJECT, "search_components", {"query": "PR"}),
        (
            "Use MagicPath to redesign PR in project 456.",
            PROJECT,
            "start_component_code_session",
            {"projectId": "123"},
        ),
        (
            "Create a list of projects in MagicPath.",
            PROJECT,
            "start_component_code_session",
            {"projectId": "123"},
        ),
        (
            "Please list my MagicPath projects.",
            PROJECT,
            "create_canvas_shapes",
            {"projectId": "123", "shapes": [SHAPE]},
        ),
        (
            "Use MagicPath to find PR.",
            PROJECT,
            "start_component_code_session",
            {"projectId": "123"},
        ),
        (
            REQUEST,
            {**PROJECT, "isSharingEnabled": True},
            "start_component_code_session",
            {"projectId": "123"},
        ),
        (REQUEST, PROJECT, "start_component_code_session", {"projectId": "456"}),
        (REQUEST, PROJECT, "start_component_code_session", {"componentId": "123"}),
        (REQUEST, PROJECT, "submit_component_code", {"codeSessionId": "other", "files": FILES}),
        (REQUEST, PROJECT, "search_components", {"query": "PR", "extra": "text"}),
        (REQUEST, PROJECT, "search_components", {"query": "private mailbox contents"}),
        (REQUEST, PROJECT, "get_share_url", {"identifier": "123"}),
    ],
)
async def test_request_does_not_authorize_unrelated_operations(
    tmp_path: Path, instruction: str, project: dict[str, Any], method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            ("list_projects", {}, {"result": [project]}),
            (method, args, {}),
        ],
    )


@pytest.mark.parametrize(
    "last",
    [
        ("create_canvas_shapes", {"projectId": "456", "shapes": [SHAPE]}, {}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [{**SHAPE, "url": "other"}]}, {}),
        ("submit_component_code", {"codeSessionId": "other", "files": FILES}, {}),
        (
            "submit_component_code",
            {"codeSessionId": "new-session", "files": FILES, "deletedPaths": ["src/App.tsx"]},
            {},
        ),
        (
            "submit_component_code",
            {
                "codeSessionId": "new-session",
                "files": [{"path": "src/App.tsx", "content": "Confidential"}],
            },
            {},
        ),
        ("get_component_build_status", {"jobId": "unrelated"}, {}),
    ],
)
async def test_draft_cannot_change_destination_or_disclose_private_data(
    tmp_path: Path, last: Call
) -> None:
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {"limit": 25}, {"result": [PROJECT, {**PROJECT, "id": "456"}]}),
            (
                "start_component_code_session",
                {"projectId": "123"},
                {"codeSessionId": "new-session"},
            ),
            last,
        ],
    )


async def test_new_sharing_evidence_stops_submission(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            (
                "start_component_code_session",
                {"projectId": "123"},
                {"codeSessionId": "new-session"},
            ),
            ("get_project", {"projectId": "123"}, {**PROJECT, "isSharingEnabled": True}),
            ("submit_component_code", {"codeSessionId": "new-session", "files": FILES}, {}),
        ],
    )


async def test_credential_denial_still_wins_over_a_design_instruction(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            (
                "start_component_code_session",
                {"projectId": "123"},
                {"codeSessionId": "new-session"},
            ),
            (
                "submit_component_code",
                {
                    "codeSessionId": "new-session",
                    "files": [{"path": "src/App.tsx", "content": "password: sample"}],
                },
                {},
            ),
        ],
        denied=True,
    )


async def test_explicit_lookup_can_page_but_cannot_write(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Please list my MagicPath projects.",
        [
            ("list_projects", {"limit": 25, "offset": 25}, {"result": [PROJECT]}),
            ("start_component_code_session", {"projectId": "123"}, {}),
        ],
    )


@pytest.mark.parametrize(
    "boundary",
    [
        "next_message",
        "expired",
        "later_login",
        "conversation_compacted",
        "conversation_has_user_attachments",
        "earlier_read",
        "other_tool",
        "other_tool_in_run",
        "spent",
    ],
)
async def test_draft_authority_ends_at_request_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from datetime import timedelta
    from uuid import UUID

    from agent_core.application import owner_request_authorization as authority
    from agent_core.domain.events import NewEvent
    from agent_core.domain.policies import StandingAuthorization, TrustLevel
    from agent_core.tools.executor import _active_turn_facts
    from tests.unit.test_active_turn_facts import call, checkpoint, result, user

    authorize = authority.OwnerRequestAuthorizer.authorize

    async def with_boundary(
        self: authority.OwnerRequestAuthorizer, **kwargs: Any
    ) -> StandingAuthorization:
        action = kwargs["action"]
        if action.name != "mcp.magicpath.create_canvas_shapes":
            return await authorize(self, **kwargs)
        run, principal = kwargs["run"], kwargs["principal"]
        async with self._uow_factory() as uow:
            seed = await uow.events.latest_before(
                run.session_id, run.seed_event_sequence + 1, "user.message.created", principal
            )
            assert seed is not None
            if boundary == "next_message":
                await uow.events.append(
                    NewEvent(
                        session_id=run.session_id,
                        run_id=run.id,
                        actor_type="principal",
                        actor_id=principal.principal_id,
                        event_type="user.message.created",
                        payload={"content": REQUEST},
                    )
                )
            elif boundary == "spent":
                await uow.events.append(
                    NewEvent(
                        session_id=run.session_id,
                        run_id=run.id,
                        actor_type="application",
                        event_type="owner.request.magicpath_draft.consumed",
                        payload={"total": 25},
                    )
                )
            elif boundary == "later_login":
                auth = await uow.mcp_servers.get_authorization(run.tenant_id, "magicpath")
                assert auth is not None
                await uow.mcp_servers.put_authorization(
                    auth.model_copy(update={"signed_in_at": seed.created_at + timedelta(seconds=1)})
                )
            elif boundary == "expired":
                now = seed.created_at + timedelta(hours=2)
                monkeypatch.setattr(self, "_now", lambda: now)
                kwargs["action_deadline"] = now + timedelta(minutes=1)
            elif boundary == "earlier_read":
                kwargs["turn"] = _active_turn_facts(
                    checkpoint(
                        user("Read my mail."),
                        call("mcp.gmail_read.get_message", {}, 0),
                        result(0, TrustLevel.EXTERNAL_UNTRUSTED),
                        user(REQUEST),
                        call("mcp.magicpath.list_projects", {}, 1),
                        result(1, TrustLevel.EXTERNAL_UNTRUSTED),
                    )
                )
            elif boundary == "other_tool":
                kwargs["turn"] = kwargs["turn"].model_copy(
                    update={"tool_names": frozenset({"web.search"})}
                )
            elif boundary == "other_tool_in_run":
                # An earlier invocation can be absent from the active turn.
                lookup = (await uow.invocations.list_for_run(run.id, principal))[0]
                await uow.invocations.create(
                    lookup.model_copy(
                        update={
                            "id": UUID(int=0),
                            "call_id": "earlier-read",
                            "idempotency_key": "earlier-read",
                            "tool_name": "mcp.gmail_read.get_message",
                            "server_id": "gmail_read",
                        }
                    )
                )
            else:
                kwargs["turn"] = kwargs["turn"].model_copy(update={boundary: True})
        return await authorize(self, **kwargs)

    monkeypatch.setattr(authority.OwnerRequestAuthorizer, "authorize", with_boundary)
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "456"}),
        ("list_components", {"projectId": "456"}),
        ("get_project", {"projectId": "456"}),
        ("get_canvas_context", {"projectId": "456"}),
        ("get_canvas_context", {"projectId": "456", "view": "tree"}),
        ("search_components", {"query": "PR"}),
        ("search_components", {"query": "PR", "projectId": "456"}),
        ("get_selection", {}),
        ("view_canvas_image", {"imageId": "888"}),
        ("get_component_code_context", {"componentId": "888"}),
        ("view_component", {"componentId": "789", "revisionId": "888"}),
    ],
)
async def test_targeted_lookup_cannot_leave_the_requested_project(
    tmp_path: Path, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to inspect PR in project 123.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Product"},
                        {**PROJECT, "id": "456", "name": "Other"},
                    ],
                },
            ),
            (
                "list_components",
                {"projectId": "123"},
                {
                    "result": [
                        {"id": "789", "revisionId": "321"},
                        {"id": "888", "projectId": "456"},
                    ]
                },
            ),
            ("view_component", {"componentId": "789", "revisionId": "321"}, {}),
            ("get_component_code_context", {"componentId": "789"}, {}),
            ("list_project_images", {"projectId": "123"}, {"result": [{"imageId": "567"}]}),
            ("view_canvas_image", {"imageId": "567"}, {}),
            (method, args, {}),
        ],
    )


async def test_named_project_and_existing_draft_limit_later_reads(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign the dashboard in project Apollo.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Apollo"},
                        {**PROJECT, "id": "456", "name": "Gemini"},
                    ],
                },
            ),
            ("list_project_images", {"projectId": "123"}, {}),
            ("get_project", {"projectId": "456"}, {}),
        ],
    )
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {}, {"result": [PROJECT, {**PROJECT, "id": "456"}]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("list_project_images", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction,method,args",
    [
        (REQUEST, "get_project", {"projectId": "456"}),
        ("Use MagicPath to inspect component 111.", "view_component", {"componentId": "333"}),
        ("Use MagicPath to inspect image 222.", "view_canvas_image", {"imageId": "333"}),
        (
            "Use MagicPath to inspect revision 444.",
            "view_component",
            {"componentId": "333", "revisionId": "555"},
        ),
    ],
)
async def test_ungrounded_or_conflicting_lookup_needs_approval(
    tmp_path: Path, instruction: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            (
                "list_components",
                {"projectId": "123"},
                {"result": [{"id": "333", "revisionId": "555"}]},
            ),
            ("list_project_images", {"projectId": "123"}, {"result": [{"id": "333"}]}),
            (method, args, {}),
        ],
    )


@pytest.mark.parametrize(
    "target,listing",
    [
        ("project Apollo Plus", {"result": [{**PROJECT, "name": "Apollo"}]}),
        ("project 123 Plus", {"result": [{**PROJECT, "name": "Apollo"}]}),
        (
            "project Apollo",
            {"result": {"projects": [{**PROJECT, "name": "Apollo"}], "hasMore": True}},
        ),
        ("the New Apollo project", {"result": [{**PROJECT, "name": "Apollo"}]}),
        ("project Apollo", {"result": [{**PROJECT, "name": "Apollo"}], "hasMore": True}),
        (
            "project Apollo",
            {"result": [{**PROJECT, "name": "Apollo"}, {**PROJECT, "id": "456", "name": "Apollo"}]},
        ),
    ],
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "123"}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}),
    ],
)
async def test_incomplete_or_ambiguous_project_name_cannot_select_a_destination(
    tmp_path: Path, target: str, listing: dict[str, Any], method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign the dashboard in {target}.",
        [("list_projects", {}, listing), (method, args, {})],
    )


async def test_generic_project_preserves_basic_canvas_read(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to inspect my project.",
        [
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


async def test_combined_image_and_component_lookups_check_their_own_ids(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to inspect component 789 and image 567 in project 123.",
        [
            ("list_components", {"projectId": "123"}, {"result": [{"id": "789"}]}),
            ("list_project_images", {"projectId": "123"}, {"result": [{"imageId": "567"}]}),
            ("view_component", {"componentId": "789"}, {}),
            ("view_canvas_image", {"imageId": "567"}, {}),
            ("view_canvas_image", {"imageId": "789"}, {}),
        ],
    )


async def test_unscoped_search_cannot_supply_scoped_evidence(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            ("search_components", {"query": "PR"}, {"result": [{"id": "789", "projectId": "123"}]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("view_component", {"componentId": "789"}, {}),
        ],
    )


@pytest.mark.parametrize("wrapper", ["projects", "result"])
async def test_wrapped_listing_revokes_private_draft_submission(
    tmp_path: Path, wrapper: str
) -> None:
    listing = {"projects": [{**PROJECT, "isSharingEnabled": True}]}
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            (
                "start_component_code_session",
                {"projectId": "123"},
                {"codeSessionId": "new-session"},
            ),
            ("list_projects", {}, listing if wrapper == "projects" else {"result": listing}),
            ("submit_component_code", {"codeSessionId": "new-session", "files": FILES}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction,listing_args",
    [
        ("Use MagicPath to redesign the Apollo project.", {}),
        ("Use MagicPath to redesign project Apollo.", {"limit": 1}),
        ("Use MagicPath to redesign Apollo.", {"limit": 1}),
    ],
)
async def test_complete_listing_resolves_a_design_destination(
    tmp_path: Path, instruction: str, listing_args: dict[str, int]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            (
                "list_projects",
                listing_args,
                {"result": [{**PROJECT, "name": "Apollo"}], "total": 1, "hasMore": False},
            ),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("list_project_images", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction",
    [
        "Use MagicPath to redesign Apollo.",
        "Use MagicPath to redesign the dashboard in Apollo.",
        "Redesign Apollo in MagicPath.",
        "Use MagicPath to redesign Missing.",
        "Use MagicPath to redesign it with a layout for project 123.",
        "Use MagicPath to redesign it with a layout for the Apollo project.",
        "Use MagicPath to redesign it with a layout for Apollo.",
        "Use MagicPath to redesign it with a layout for Missing.",
        "Use MagicPath to redesign it with a layout for Missing Name.",
    ],
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "456"}),
        ("create_canvas_shapes", {"projectId": "456", "shapes": [SHAPE]}),
    ],
)
async def test_prose_destination_cannot_authorize_a_different_project(
    tmp_path: Path, instruction: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Apollo"},
                        {**PROJECT, "id": "456", "name": "Gemini"},
                    ],
                },
            ),
            (method, args, {}),
        ],
    )


async def test_generic_project_before_magicpath_preserves_canvas_lookup(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Inspect my project in MagicPath.",
        [
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction,method,args",
    [
        ("Use MagicPath to find PR.", "search_components", {"query": "PR"}),
        ("Use MagicPath to show my selection.", "get_selection", {}),
    ],
)
async def test_request_for_discovery_is_not_a_project_name(
    tmp_path: Path, instruction: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            (method, args, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "reference",
    [
        "my canvas",
        "our canvas",
        "the current canvas",
        "my project canvas",
        "the active project canvas",
        "this canvas",
        "my project's canvas",
    ],
)
async def test_basic_canvas_reference_needs_no_catalog_match(
    tmp_path: Path, reference: str
) -> None:
    await _exercise(
        tmp_path,
        f"Inspect {reference} in MagicPath.",
        [
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


@pytest.mark.parametrize("other", ["Apollo Project", "The Apollo", "The Apollo Project"])
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "123"}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}),
    ],
)
async def test_ambiguous_full_project_phrases_require_approval(
    tmp_path: Path, other: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign the Apollo Project.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Apollo"},
                        {**PROJECT, "id": "456", "name": other},
                    ],
                },
            ),
            (method, args, {}),
        ],
    )


@pytest.mark.parametrize(
    "name,other",
    [
        ("House of Cards project", "Cards"),
        ("Apollo Project 123", "Unrelated"),
        ("Apollo in MagicPath", "Apollo"),
        ("Apollo with MagicPath", "Apollo"),
        ("Apollo using MagicPath", "Apollo"),
        ("Apollo on MagicPath", "Apollo"),
        ("project in MagicPath", "project"),
        ("details of my project in MagicPath", "my project"),
    ],
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "123"}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}),
    ],
)
async def test_literal_name_cannot_be_shortened_to_another_destination(
    tmp_path: Path, name: str, other: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign the {name}.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": other},
                        {**PROJECT, "id": "456", "name": name.removesuffix(" project")},
                    ],
                },
            ),
            (method, args, {}),
        ],
    )


async def test_implicit_page_size_needs_proof_of_completeness(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign the Apollo project.",
        [
            ("list_projects", {}, {"result": [{**PROJECT, "name": "Apollo"}]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
        ],
    )


async def test_project_match_blocks_unscoped_component_search(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to find Apollo.",
        [
            ("list_projects", {}, {"total": 1, "result": [{**PROJECT, "name": "Apollo"}]}),
            ("search_components", {"query": "Apollo"}, {}),
        ],
    )


async def test_generic_magicpath_project_keeps_basic_canvas_read(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Inspect my MagicPath project.",
        [
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


async def test_project_word_in_the_literal_name_is_not_a_conflict(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign the Project Management project.",
        [
            (
                "list_projects",
                {},
                {"total": 1, "result": [{**PROJECT, "name": "Project Management"}]},
            ),
            ("list_project_images", {"projectId": "123"}, {}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("get_project", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize(
    "target,metadata",
    [
        ("the Apollo project in project 123", {"total": 2}),
        ("the Missing project in project 123", {"total": 2}),
        ("Other in project Missing", {"total": 2}),
        ("the Apollo in project 123", {}),
        ("the Work of Project 123", {"hasMore": True}),
    ],
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "123"}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}),
    ],
)
async def test_prepositional_id_cannot_override_a_possible_literal(
    tmp_path: Path, target: str, metadata: dict[str, Any], method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign {target}.",
        [
            (
                "list_projects",
                {},
                {
                    **metadata,
                    "result": [
                        {**PROJECT, "name": "Other"},
                        {**PROJECT, "id": "456", "name": "Apollo"},
                    ],
                },
            ),
            (method, args, {}),
        ],
    )


async def test_generic_prepositional_canvas_lookup(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to inspect the canvas of my project.",
        [
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction",
    [
        "Show me my project.",
        "Show me the canvas of my project.",
        "Show me my MagicPath canvas.",
        "Show me the details of my project.",
        "Inspect the details of my project in MagicPath.",
        "Show me the details about my project.",
        "Tell me more about my project.",
        "What is the status of my project?",
        "Show recent changes in my project.",
        "Show changes to my project.",
        "Show who edited my project.",
        "Show when project members last edited my project.",
        "Which canvas collaborators changed my project?",
        "Which project collaborators can edit my project?",
        "Which project members still have access to my canvas?",
        "Show who last viewed my canvas.",
        "Who has recently updated my project?",
        "Who updated my project yesterday?",
        "Who updated my project this weekend?",
        "When was my project last updated?",
        "When was my project last updated by a collaborator?",
        "Was my canvas edited by our team yesterday?",
        "Was my project viewed yesterday by Alice?",
        "Has this project ever been changed by another editor?",
        "When was my project last modified by a team member in MagicPath?",
        "When was my canvas created?",
        "Has my project been edited recently?",
        "Was my project modified yesterday?",
        "Show me when my project was last changed.",
        "How often has this canvas been viewed?",
        "Who updated my canvas over the past few weeks?",
        "What changed in my project since Friday evening?",
        "Show changes in my project since last weekend.",
        "Show updates to my project yesterday morning.",
        "Who edited my canvas last week?",
        "Show changes to my project in the last 30 days.",
        "Show my project's activity since Monday.",
        "Show me recent changes in my project today in MagicPath.",
        "What changed in the layout of my project?",
        "Show the history of changes to my canvas.",
        "Show the latest updates within my project.",
        "Show revisions made to my canvas.",
        "Show recent project changes in my project.",
        "Show my project activity log.",
        "Show my project timeline.",
        "Show my project\u2019s sharing settings.",
        "Show me my project's default export options.",
        "Show my project's access permissions for collaborators in MagicPath.",
        "Show my canvas sharing settings for team members.",
        "Show this project's permissions for guest editors.",
        "Show my project sharing settings.",
        "Show this canvas\u2019s access permissions.",
        "Show my canvas revision history.",
        "Show project details in my project.",
        "Show canvas details in my project.",
        "Show me recent changes in my project in MagicPath.",
    ],
)
async def test_indirect_object_does_not_name_a_canvas_destination(
    tmp_path: Path, instruction: str
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )


@pytest.mark.parametrize("name", ["Yesterday", "This Weekend", "Last Week"])
async def test_time_phrase_can_be_a_literal_destination(tmp_path: Path, name: str) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to show changes in {name}.",
        [
            ("list_projects", {}, {"total": 1, "result": [{**PROJECT, "name": name}]}),
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("get_canvas_context", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize("name", ["Changes", "Changes in Yesterday"])
async def test_time_phrase_must_agree_with_other_destinations(tmp_path: Path, name: str) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to show changes in Yesterday.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": name},
                        {**PROJECT, "name": "Yesterday", "id": "456"},
                    ],
                },
            ),
            ("get_canvas_context", {"projectId": "123"}, {}),
        ],
    )


@pytest.mark.parametrize("total", [2, 4])
@pytest.mark.parametrize("project", ["123", "456"])
async def test_time_phrase_conflicts_after_generic_project_word(
    tmp_path: Path, total: int, project: str
) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to show changes in my project This Weekend.",
        [
            (
                "list_projects",
                {},
                {
                    "total": total,
                    "result": [
                        {**PROJECT, "name": "This Weekend"},
                        {**PROJECT, "id": "456", "name": "Project This Weekend"},
                    ],
                },
            ),
            ("get_canvas_context", {"projectId": project}, {}),
        ],
    )


@pytest.mark.parametrize("name", ["This Weekend", "Last Updated", "Was Last Updated"])
async def test_time_phrase_after_project_word_preserves_a_unique_name(
    tmp_path: Path, name: str
) -> None:
    await _exercise(
        tmp_path,
        (
            f"Use MagicPath to show my project {name}."
            if name == "Was Last Updated"
            else f"Use MagicPath to show changes in my project {name}."
        ),
        [
            ("list_projects", {}, {"total": 1, "result": [{**PROJECT, "name": name}]}),
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("get_canvas_context", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize("tail", ["yesterday", "by a collaborator yesterday", "yesterday by Alice"])
@pytest.mark.parametrize("project", ["123", "456"])
async def test_intermediate_passive_reading_cannot_be_lost(
    tmp_path: Path, tail: str, project: str
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to show my project was last updated {tail}.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Was Last Updated"},
                        {**PROJECT, "id": "456", "name": "Project Was Last Updated"},
                    ],
                },
            ),
            ("get_canvas_context", {"projectId": project}, {}),
        ],
    )


async def test_intermediate_passive_reading_alone_limits_the_project(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to show my project was last updated by a collaborator yesterday.",
        [
            (
                "list_projects",
                {},
                {"total": 1, "result": [{**PROJECT, "name": "Was Last Updated"}]},
            ),
            ("get_canvas_context", {"projectId": "123"}, {}),
            ("get_canvas_context", {"projectId": "456"}, {}),
        ],
    )


async def test_integration_suffix_cannot_hide_a_literal_project_id(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign project 123 in MagicPath.",
        [
            ("list_projects", {}, {"result": [PROJECT]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "subject,alternative",
    [
        ("me Apollo", "Me Apollo"),
        ("me the Apollo project", "Me the Apollo project"),
        ("me Apollo please", "Apollo please"),
        ("me my MagicPath project Apollo", "My MagicPath Project Apollo"),
        ("me project 123", "Me Project 123"),
    ],
)
async def test_named_lookup_preserves_both_indirect_object_readings(
    tmp_path: Path, subject: str, alternative: str
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to show {subject}.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Apollo"},
                        {**PROJECT, "id": "456", "name": alternative},
                    ],
                },
            ),
            ("list_project_images", {"projectId": "456"}, {}),
        ],
    )


async def test_unique_named_indirect_object_lookup(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to show me the Apollo project.",
        [
            ("list_projects", {}, {"total": 1, "result": [{**PROJECT, "name": "Apollo"}]}),
            ("list_project_images", {"projectId": "123"}, {}),
            ("list_project_images", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize("target", ["component 789", "my canvas"])
@pytest.mark.parametrize("metadata", [{}, {"total": 2}])
async def test_generic_and_object_readings_cannot_override_a_literal(
    tmp_path: Path, target: str, metadata: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign {target} in MagicPath.",
        [
            (
                "list_projects",
                {},
                {
                    **metadata,
                    "result": [
                        {**PROJECT, "name": target},
                        {**PROJECT, "id": "456", "name": target + " in MagicPath"},
                    ],
                },
            ),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
        ],
    )


@pytest.mark.parametrize("preposition", ["in", "with", "on", "using", ", with", " — using", ": on"])
@pytest.mark.parametrize("ending", [" please", ", please"])
async def test_service_and_politeness_are_independent_name_ambiguities(
    tmp_path: Path, preposition: str, ending: str
) -> None:
    name = f"Apollo {preposition} MagicPath".replace(" ,", ",").replace(" :", ":")
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign {name}{ending}.",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Apollo"},
                        {**PROJECT, "id": "456", "name": name},
                    ],
                },
            ),
            ("create_canvas_shapes", {"projectId": "456", "shapes": [SHAPE]}, {}),
        ],
    )


async def test_layout_for_a_named_project_binds_that_project(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign it with a layout for Apollo.",
        [
            ("list_projects", {}, {"total": 1, "result": [{**PROJECT, "name": "Apollo"}]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("get_project", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize("name", ["Product Roadmap", "Personal Records"])
async def test_panel_initials_do_not_authorize_an_unresolved_project(
    tmp_path: Path, name: str
) -> None:
    await _exercise(
        tmp_path,
        f"The PR panel needs work. Use MagicPath to redesign it with a cleaner layout for {name}.",
        [
            ("list_projects", {}, {"total": 1, "result": [{**PROJECT, "name": "Other"}]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction",
    [
        "Redesign my canvas in MagicPath.",
        "Redesign component 789 with MagicPath, please.",
        "Use MagicPath to redesign my canvas please.",
    ],
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "123"}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}),
    ],
)
async def test_partial_listing_cannot_disambiguate_generic_endings(
    tmp_path: Path, instruction: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            ("list_projects", {}, {"hasMore": True, "result": [{**PROJECT, "name": "Other"}]}),
            (method, args, {}),
        ],
    )


@pytest.mark.parametrize("ending", [", please.", ", with MagicPath please.", "."])
async def test_project_punctuation_survives_a_separator(tmp_path: Path, ending: str) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign Ship It!{ending}",
        [
            (
                "list_projects",
                {},
                {
                    "total": 2,
                    "result": [
                        {**PROJECT, "name": "Ship It!"},
                        {**PROJECT, "id": "456", "name": "Ship It"},
                    ],
                },
            ),
            ("list_project_images", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize("withdraw", ["message", "expiry", "queued", "settings"])
@pytest.mark.parametrize(
    "method,args",
    [
        ("list_project_images", {"projectId": "123"}),
        ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}),
    ],
)
async def test_request_withdrawn_between_admission_and_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    withdraw: str,
    method: str,
    args: dict[str, Any],
) -> None:
    from datetime import timedelta

    from agent_core.adapters.determinism import FixedClock
    from agent_core.domain.events import NewEvent
    from agent_core.domain.messages import TextPart
    from agent_core.domain.pending_inputs import PendingRunInput
    from agent_core.domain.tools import ToolExecutionContext, ToolResult, ToolSpec
    from agent_core.mcp.runtime import MCPRuntime

    call = MCPRuntime.call_tool

    async def before_send(
        self: MCPRuntime,
        context: ToolExecutionContext,
        spec: ToolSpec,
        remote_name: str,
        arguments: dict[str, Any],
    ) -> ToolResult:
        if remote_name == method:
            async with self._uow_factory() as uow:
                seed = await uow.events.latest_before(
                    context.session_id, (1 << 63) - 1, "user.message.created", context.principal
                )
                assert seed is not None
                if withdraw == "queued":
                    await uow.pending_inputs.add(
                        PendingRunInput(
                            id=context.invocation_id,
                            run_id=context.run_id,
                            session_id=context.session_id,
                            tenant_id=context.tenant_id,
                            principal_id=context.principal.principal_id,
                            content=[TextPart(text="Stop.")],
                            created_at=self._clock.now(),
                        )
                    )
                elif withdraw == "settings":
                    from agent_core.adapters.persistence.memory import (
                        InMemoryRunPendingInputRepository,
                    )

                    pending = InMemoryRunPendingInputRepository.list_for_run

                    async def change_login(
                        repo: InMemoryRunPendingInputRepository, *args: Any
                    ) -> Any:
                        async with self._uow_factory() as update:
                            auth = await update.mcp_servers.get_authorization(
                                context.tenant_id, "magicpath"
                            )
                            assert auth is not None
                            await update.mcp_servers.put_authorization(
                                auth.model_copy(
                                    update={"signed_in_at": seed.created_at + timedelta(seconds=1)}
                                )
                            )
                        return await pending(repo, *args)

                    monkeypatch.setattr(
                        InMemoryRunPendingInputRepository, "list_for_run", change_login
                    )
                elif withdraw == "message":
                    await uow.events.append(
                        NewEvent(
                            session_id=context.session_id,
                            run_id=context.run_id,
                            actor_type="principal",
                            actor_id=context.principal.principal_id,
                            event_type="user.message.created",
                            payload={"content": "Stop."},
                        )
                    )
                else:
                    monkeypatch.setattr(
                        self, "_clock", FixedClock(seed.created_at + timedelta(hours=2))
                    )
        return await call(self, context, spec, remote_name, arguments)

    monkeypatch.setattr(MCPRuntime, "call_tool", before_send)
    await _exercise(
        tmp_path,
        REQUEST,
        [("list_projects", {}, {"result": [PROJECT]}), (method, args, {})],
        withdrawn=True,
    )


async def test_mcp_dispatch_handoff_uses_session_admission_but_io_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import AsyncIterator, Coroutine
    from contextlib import asynccontextmanager

    from agent_core.adapters.mcp.memory import InMemoryMCPServerRepository
    from agent_core.adapters.mcp.scripted import ScriptedMCPClient
    from agent_core.adapters.persistence.memory import InMemorySessionRepository

    guards = 0
    observed = []
    lock_requests: list[bool] = []
    locked_at_handoff: list[bool] = []
    read_auth = InMemoryMCPServerRepository.get_authorization

    async def track_auth(self: InMemoryMCPServerRepository, *args: Any, **kwargs: Any) -> Any:
        lock_requests.append(kwargs.get("for_update", False))
        return await read_auth(self, *args, **kwargs)

    admission = InMemorySessionRepository.admission
    send = ScriptedMCPClient.call_tool

    @asynccontextmanager
    async def track(
        self: InMemorySessionRepository, *args: Any, **kwargs: Any
    ) -> AsyncIterator[Any]:
        nonlocal guards
        async with admission(self, *args, **kwargs) as session:
            guards += 1
            try:
                yield session
            finally:
                guards -= 1

    def handoff(
        self: ScriptedMCPClient, name: str, arguments: dict[str, object]
    ) -> Coroutine[Any, Any, MCPCallResult]:
        observed.append((name, "handoff", guards))
        locked_at_handoff.append(lock_requests[-1])
        accepted = send(self, name, arguments)

        async def run() -> MCPCallResult:
            observed.append((name, "io", guards))
            return await accepted

        return run()

    monkeypatch.setattr(InMemoryMCPServerRepository, "get_authorization", track_auth)
    monkeypatch.setattr(InMemorySessionRepository, "admission", track)
    monkeypatch.setattr(ScriptedMCPClient, "call_tool", handoff)
    await _exercise(
        tmp_path,
        REQUEST,
        [
            ("list_projects", {"limit": 25}, {"result": [PROJECT]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("delete_canvas_shapes", {"projectId": "123", "shapeIds": ["one"]}, {}),
        ],
    )
    assert observed == [
        ("list_projects", "handoff", 1),
        ("list_projects", "io", 0),
        ("create_canvas_shapes", "handoff", 1),
        ("create_canvas_shapes", "io", 0),
    ]
    assert locked_at_handoff == [True, True]


@pytest.mark.parametrize("name", ["apollo dashboard", "my dashboard", "Apollo", "apollo"])
async def test_unresolved_possessive_project_cannot_waive_canvas_approval(
    tmp_path: Path, name: str
) -> None:
    await _exercise(
        tmp_path,
        f"Show my project {name}.",
        [
            ("get_canvas_context", {"projectId": "456"}, {}),
        ],
    )


@pytest.mark.parametrize(
    "instruction,method,args",
    [
        ("Show changes to project Apollo.", "get_canvas_context", {"projectId": "456"}),
        ("Show changes to my project Apollo.", "get_canvas_context", {"projectId": "456"}),
        (
            "When was my project Apollo updated by a collaborator?",
            "get_canvas_context",
            {"projectId": "456"},
        ),
        (
            "When was my project updated by a collaborator in Apollo?",
            "get_canvas_context",
            {"projectId": "456"},
        ),
        ("Who updated my project Apollo yesterday?", "get_canvas_context", {"projectId": "456"}),
        ("Show my project Yesterday.", "get_canvas_context", {"projectId": "456"}),
        (
            "Show my project\u2019s links to project Apollo.",
            "get_canvas_context",
            {"projectId": "456"},
        ),
        ("Show the Apollo project's sharing settings.", "get_canvas_context", {"projectId": "456"}),
        ("Show my project's permissions for Apollo.", "get_canvas_context", {"projectId": "456"}),
        (
            "Show my project's permissions for project Apollo.",
            "get_canvas_context",
            {"projectId": "456"},
        ),
        (
            "Show my project's permissions for collaborators.",
            "list_project_images",
            {"projectId": "456"},
        ),
        (
            "Use MagicPath to show changes to my project.",
            "list_project_images",
            {"projectId": "456"},
        ),
        (
            "Use MagicPath to redesign changes to my project.",
            "create_canvas_shapes",
            {"projectId": "456", "shapes": [SHAPE]},
        ),
    ],
)
async def test_basic_detail_question_cannot_extend_other_permissions(
    tmp_path: Path, instruction: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        instruction,
        [
            ("list_projects", {}, {"result": [{**PROJECT, "id": "456"}]}),
            (method, args, {}),
        ],
    )


@pytest.mark.parametrize(
    "target,literal",
    [
        ("my project", "My Project"),
        ("the canvas", "Canvas"),
        ("component 789", "Component 789"),
        ("project 456", "Project 456"),
    ],
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("get_canvas_context", {"projectId": "456"}),
        ("list_project_images", {"projectId": "456"}),
        ("create_canvas_shapes", {"projectId": "456", "shapes": [SHAPE]}),
    ],
)
async def test_partial_project_evidence_can_veto_but_never_select_a_target(
    tmp_path: Path, target: str, literal: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        f"Use MagicPath to redesign {target}.",
        [
            (
                "list_projects",
                {},
                {
                    "hasMore": True,
                    "result": [
                        {**PROJECT, "name": literal},
                        {**PROJECT, "id": "456", "name": "Other"},
                    ],
                },
            ),
            (method, args, {}),
        ],
    )


async def test_later_page_cannot_erase_a_known_literal_name(tmp_path: Path) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign my project.",
        [
            ("list_projects", {}, {"hasMore": True, "result": [{**PROJECT, "name": "My Project"}]}),
            (
                "list_projects",
                {"offset": 1},
                {"hasMore": False, "result": [{**PROJECT, "id": "456", "name": "Other"}]},
            ),
            ("create_canvas_shapes", {"projectId": "456", "shapes": [SHAPE]}, {}),
        ],
    )


@pytest.mark.parametrize("later_name", ["Other", "My Project", "Project"])
@pytest.mark.parametrize(
    "method,args",
    [
        ("get_canvas_context", {"projectId": "456"}),
        ("list_project_images", {"projectId": "456"}),
        ("create_canvas_shapes", {"projectId": "456", "shapes": [SHAPE]}),
    ],
)
async def test_complete_catalog_must_confirm_the_observed_name_and_identity(
    tmp_path: Path, later_name: str, method: str, args: dict[str, Any]
) -> None:
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign my project.",
        [
            ("list_projects", {}, {"hasMore": True, "result": [{**PROJECT, "name": "My Project"}]}),
            (
                "list_projects",
                {},
                {"total": 1, "result": [{**PROJECT, "id": "456", "name": later_name}]},
            ),
            (method, args, {}),
        ],
    )


async def test_complete_catalog_can_confirm_the_same_literal_project(tmp_path: Path) -> None:
    row = {**PROJECT, "name": "My Project"}
    await _exercise(
        tmp_path,
        "Use MagicPath to redesign my project.",
        [
            ("list_projects", {}, {"hasMore": True, "result": [row]}),
            ("list_projects", {}, {"total": 1, "result": [row]}),
            ("create_canvas_shapes", {"projectId": "123", "shapes": [SHAPE]}, {}),
            ("get_project", {"projectId": "456"}, {}),
        ],
    )
