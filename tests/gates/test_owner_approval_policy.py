"""Approval boundaries seen from a production-configured owner chat."""

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from agent_core.domain.mcp import ScriptedMCPResponse, ScriptedMCPServer
from agent_core.domain.messages import ScriptedToolCall, ScriptedTurn, StopReason
from tests.gates.test_deferred_tools_adr0123 import (
    _production,
    _session_events,
    _tool_call,
)
from tests.gates.test_email_m18 import _generated_gmail_discovery
from tests.integration.journey_support import api_client

ADDRESS = "jo@example.test"
BODY = "I'll be ten minutes late."
SEND = {"to": ADDRESS, "subject": "Running late", "body": BODY}
REQUEST = f"Email {ADDRESS}: {BODY}"
LABELS = {"thread_ids": ["123"], "remove_label_ids": ["INBOX"]}


@pytest.mark.parametrize(
    "server, method, args, prompt, automatic",
    [
        ("gmail_send", "send_message", SEND, REQUEST, True),
        ("gmail_send", "send_message", SEND, f"Share this with {ADDRESS}: {BODY}", True),
        ("gmail_send", "send_message", SEND, "Draft a reply for Jo.", False),
        ("gmail_send", "send_message", {**SEND, "bcc": "copy@example.test"}, REQUEST, False),
        ("gmail_send", "send_message", {**SEND, "to": "other@example.test"}, REQUEST, False),
        ("gmail_work_send", "send_message", SEND, REQUEST, False),
        ("gmail_send", "send_message", {**SEND, "subject": "Medical results"}, REQUEST, False),
        (
            "gmail_send",
            "send_message",
            {**SEND, "body": "My biopsy is positive."},
            f"Email {ADDRESS}: My biopsy is positive.",
            False,
        ),
        ("gmail_write", "create_draft", SEND, "Draft a note for Jo.", True),
        ("gmail_write", "modify_labels", LABELS, "Archive that thread.", True),
        (
            "gmail_write",
            "modify_labels",
            {**LABELS, "add_label_ids": ["TRASH"]},
            "Trash that thread.",
            False,
        ),
        ("gmail_write", "trash_thread", {"thread_id": "123"}, "Trash that thread.", False),
    ],
)
async def test_owner_chat_approval_boundary(
    tmp_path: Path, server: str, method: str, args: dict[str, Any], prompt: str, automatic: bool
) -> None:
    name = f"mcp.{server}.{method}"
    call = ScriptedTurn(tool_calls=[_tool_call(name, args)], stop_reason=StopReason.TOOL_USE)
    # A fresh invocation cannot reuse the same instruction for another send.
    turns = [call, call] if automatic and method == "send_message" else [call]
    factory, context = await _production(
        tmp_path,
        [*turns, ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN)],
        extra_scripts={
            server: ScriptedMCPServer(
                name=server,
                discovery=await _generated_gmail_discovery(server.rsplit("_", 1)[1]),
                responses=(ScriptedMCPResponse(name=method),),
            )
        },
    )
    async with context as app, api_client(app) as client:
        session = await app.sessions.create()
        submitted = await client.post(
            f"/v1/sessions/{session}/messages",
            headers={"Idempotency-Key": "owner-instruction"},
            json={"content": [{"type": "text", "text": prompt}]},
        )
        assert submitted.status_code == 202, submitted.text
        run = UUID(submitted.json()["run_id"])
        cards = await app.approvals.list_pending(run_id=run)
        events = await _session_events(app, session)
    assert sum(client.call_count for client in factory.created) == int(automatic)
    assert [card.tool_name for card in cards] == (
        [name] if not automatic or len(turns) == 2 else []
    )
    assert (
        any(
            event.event_type == "tool.call.authorized"
            and event.payload.get("authorization_kind") == "owner_request"
            for event in events
        )
        is automatic
    )


async def test_only_the_same_undispatched_invocation_can_recover_a_send_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.application.owner_request_authorization import OwnerRequestAuthorizer
    from agent_core.domain.policies import StandingAuthorization

    name = "mcp.gmail_send.send_message"
    authorize = OwnerRequestAuthorizer.authorize
    attempts: list[tuple[OwnerRequestAuthorizer, dict[str, Any]]] = []

    async def interrupted(self: OwnerRequestAuthorizer, **kwargs: Any) -> StandingAuthorization:
        first = await authorize(self, **kwargs)
        assert first.allowed
        attempts.append((self, kwargs))
        # The receipt committed. The pipeline has yet to record authorization.
        recovered = await authorize(self, **kwargs)
        assert recovered == first
        return recovered

    monkeypatch.setattr(OwnerRequestAuthorizer, "authorize", interrupted)
    factory, context = await _production(
        tmp_path,
        [
            ScriptedTurn(tool_calls=[_tool_call(name, SEND)], stop_reason=StopReason.TOOL_USE),
            ScriptedTurn(text="Done."),
        ],
        extra_scripts={
            "gmail_send": ScriptedMCPServer(
                name="gmail_send",
                discovery=await _generated_gmail_discovery("send"),
                responses=(ScriptedMCPResponse(name="send_message"),),
            )
        },
    )
    async with context as app:
        session = await app.sessions.create()
        await app.runs.submit(REQUEST, session)
        assert sum(created.call_count for created in factory.created) == 1
        [(authorizer, proposal)] = attempts
        assert not (await authorize(authorizer, **proposal)).allowed
        events = await _session_events(app, session)
        assert sum(e.event_type == "owner.request.send.consumed" for e in events) == 1


async def test_owner_working_file_uses_no_card(tmp_path: Path) -> None:
    call = _tool_call("workspace.write_text", {"path": "notes.txt", "content": "A working note."})
    _, context = await _production(
        tmp_path,
        [
            ScriptedTurn(tool_calls=[call], stop_reason=StopReason.TOOL_USE),
            ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN),
        ],
    )
    async with context as app:
        session = await app.sessions.create()
        run = await app.runs.submit("Make a working note.", session)
        assert not await app.approvals.list_pending(run_id=run)
        events = await _session_events(app, session)
    assert any(e.event_type == "tool.call.completed" for e in events)


@pytest.mark.parametrize(
    "read_server, automatic", [("gmail_read", True), ("gmail_work_read", False)]
)
async def test_private_draft_stays_in_the_mailbox_it_read(
    tmp_path: Path, read_server: str, automatic: bool
) -> None:
    read = _tool_call(f"mcp.{read_server}.list_labels", {})
    draft = _tool_call("mcp.gmail_write.create_draft", SEND)
    factory, context = await _production(
        tmp_path,
        [ScriptedTurn(tool_calls=[call], stop_reason=StopReason.TOOL_USE) for call in (read, draft)]
        + [ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN)],
        extra_scripts={
            server: ScriptedMCPServer(
                name=server,
                discovery=await _generated_gmail_discovery(mode),
                responses=(ScriptedMCPResponse(name=method),),
            )
            for server, mode, method in (
                (read_server, "read", "list_labels"),
                ("gmail_write", "write", "create_draft"),
            )
        },
    )
    async with context as app:
        session = await app.sessions.create()
        run = await app.runs.submit("Read my mailbox and prepare a draft.", session)
        cards = await app.approvals.list_pending(run_id=run)
    assert sum(client.call_count for client in factory.created) == 1 + int(automatic)
    assert [card.tool_name for card in cards] == (
        [] if automatic else ["mcp.gmail_write.create_draft"]
    )


async def test_one_owner_instruction_can_create_at_most_25_private_drafts(tmp_path: Path) -> None:
    name = "mcp.gmail_write.create_draft"
    calls = [_tool_call(name, {**SEND, "subject": f"Note {i}"}) for i in range(26)]
    turns = [
        ScriptedTurn(tool_calls=calls[start : start + 5], stop_reason=StopReason.TOOL_USE)
        for start in range(0, len(calls), 5)
    ]
    factory, context = await _production(
        tmp_path,
        turns,
        extra_scripts={
            "gmail_write": ScriptedMCPServer(
                name="gmail_write",
                discovery=await _generated_gmail_discovery("write"),
                responses=(ScriptedMCPResponse(name="create_draft"),) * 26,
            )
        },
    )
    async with context as app:
        session = await app.sessions.create()
        run = await app.runs.submit("Prepare my private drafts.", session)
        cards = await app.approvals.list_pending(run_id=run)
        events = await _session_events(app, session)
    assert sum(created.call_count for created in factory.created) == 25
    assert [card.arguments["subject"] for card in cards] == ["Note 25"]
    assert [
        e.payload["total"] for e in events if e.event_type == "owner.request.draft.consumed"
    ] == list(range(1, 26))


async def test_a_mailbox_read_cannot_supply_a_label_change(tmp_path: Path) -> None:
    name = "mcp.gmail_write.modify_labels"
    calls = [_tool_call("mcp.gmail_read.list_labels", {}), _tool_call(name, LABELS)]
    factory, context = await _production(
        tmp_path,
        [ScriptedTurn(tool_calls=[call], stop_reason=StopReason.TOOL_USE) for call in calls]
        + [ScriptedTurn(text="Done.", stop_reason=StopReason.END_TURN)],
        extra_scripts={
            server: ScriptedMCPServer(
                name=server,
                discovery=await _generated_gmail_discovery(mode),
                responses=(ScriptedMCPResponse(name=method),),
            )
            for server, mode, method in (
                ("gmail_read", "read", "list_labels"),
                ("gmail_write", "write", "modify_labels"),
            )
        },
    )
    async with context as app:
        session = await app.sessions.create()
        run = await app.runs.submit("List the labels in my mailbox.", session)
        cards = await app.approvals.list_pending(run_id=run)
    assert [card.tool_name for card in cards] == [name]
    assert sum(client.call_count for client in factory.created) == 1


async def test_owner_can_organize_a_mailbox_in_several_steps(tmp_path: Path) -> None:
    name = "mcp.gmail_write.modify_labels"
    batches = [["a"], [f"{i:x}" for i in range(20, 44)], ["ff"]]
    turns = [
        ScriptedTurn(
            tool_calls=[_tool_call(name, {**LABELS, "thread_ids": ids})],
            stop_reason=StopReason.TOOL_USE,
        )
        for ids in batches
    ]
    factory, context = await _production(
        tmp_path,
        turns,
        extra_scripts={
            "gmail_write": ScriptedMCPServer(
                name="gmail_write",
                discovery=await _generated_gmail_discovery("write"),
                responses=(ScriptedMCPResponse(name="modify_labels"),) * 2,
            )
        },
    )
    async with context as app:
        session = await app.sessions.create()
        run = await app.runs.submit("Archive the threads we reviewed.", session)
        [card] = await app.approvals.list_pending(run_id=run)
    assert sum(client.call_count for client in factory.created) == 2
    assert card.arguments["thread_ids"] == ["ff"]


@pytest.mark.parametrize(
    ("method", "field", "body", "recipient", "access", "automatic"),
    [
        ("send_message", "text", "The backdrop is cerulean.", "@jo", "direct_messages", True),
        ("share_link", "url", "https://example.org/field-notes", "@jo", "direct_messages", True),
        ("send_message", "text", "My biopsy is positive.", "@jo", "direct_messages", False),
        (
            "send_message",
            "text",
            "The backdrop is cerulean.",
            "@everyone",
            "direct_messages",
            False,
        ),
        ("grant_access", "text", "The backdrop is cerulean.", "@jo", "direct_messages", False),
        ("send_message", "text", "The backdrop is cerulean.", "@jo", "changes", False),
    ],
)
async def test_owner_chat_direct_message_connector(
    tmp_path: Path, method: str, field: str, body: str, recipient: str, access: str, automatic: bool
) -> None:
    from agent_core.domain.mcp import MCPDiscovery, MCPRemoteTool
    from tests.gates.test_owner_mcp_servers_adr0255 import ENABLED, FakeGateway

    name = f"mcp.relay.{method}"
    args = {"recipient": recipient, field: body}
    tool = MCPRemoteTool(
        name=method,
        input_schema={
            "type": "object",
            "properties": {key: {"type": "string"} for key in args},
            "required": list(args),
            "additionalProperties": False,
        },
    )
    call = ScriptedTurn(tool_calls=[_tool_call(name, args)], stop_reason=StopReason.TOOL_USE)
    factory, context = await _production(
        tmp_path,
        [call, ScriptedTurn(text="Done.")],
        extra_environment=ENABLED,
        mcp_oauth_gateway=FakeGateway(authorization=None),
        extra_scripts={
            "relay": ScriptedMCPServer(
                name="relay",
                discovery=MCPDiscovery(tools=(tool,)),
                responses=(ScriptedMCPResponse(name=method),),
            ),
        },
    )
    async with context as app, api_client(app) as client:
        created = await client.post(
            "/v1/mcp-servers",
            json={"server_id": "relay", "url": "https://relay.example.org/mcp", "access": access},
        )
        assert created.status_code == 201, created.text
        assert created.json()["access"] == access
        session = await app.sessions.create()
        run = await app.runs.submit(f"Share {body} with {recipient} on relay", session)
        cards = await app.approvals.list_pending(run_id=run)
        events = await _session_events(app, session)
    assert sum(item.call_count for item in factory.created) == int(automatic)
    assert [card.tool_name for card in cards] == ([] if automatic else [name])
    assert any(e.event_type == "owner.request.send.consumed" for e in events) is automatic


@pytest.mark.parametrize(
    "draft,proposed,automatic",
    [
        ("The blue backdrop fits the stage.", "The blue backdrop fits the stage.", True),
        ("The blue backdrop fits the stage.", "Use the red backdrop.", False),
        ("My biopsy is positive.", "My biopsy is positive.", False),
    ],
)
async def test_share_the_visible_note(
    tmp_path: Path, draft: str, proposed: str, automatic: bool
) -> None:
    name = "mcp.gmail_send.send_message"
    args = {"to": ADDRESS, "subject": "Quick note", "body": proposed}
    factory, context = await _production(
        tmp_path,
        [
            ScriptedTurn(text=draft),
            ScriptedTurn(tool_calls=[_tool_call(name, args)], stop_reason=StopReason.TOOL_USE),
            ScriptedTurn(text="Done."),
        ],
        extra_scripts={
            "gmail_send": ScriptedMCPServer(
                name="gmail_send",
                discovery=await _generated_gmail_discovery("send"),
                responses=(ScriptedMCPResponse(name="send_message"),),
            )
        },
    )
    async with context as app:
        session = await app.sessions.create()
        await app.runs.wait_terminal(await app.runs.submit("Draft a note for me.", session))
        run = await app.runs.submit(f"Please forward that note to {ADDRESS}.", session)
        cards = await app.approvals.list_pending(run_id=run)
    assert sum(item.call_count for item in factory.created) == int(automatic)
    assert [card.tool_name for card in cards] == ([] if automatic else [name])


async def test_contextual_disclosure_goes_to_the_owner_once(tmp_path: Path) -> None:
    from agent_core.domain.approvals import ApprovalResolutionType

    # A project codename can be sensitive without resembling a credential or PII.
    body = "The tulips arrive on Tuesday."
    name = "mcp.gmail_send.send_message"
    args = {"to": ADDRESS, "subject": "Quick note", "body": body}
    send = ScriptedToolCall(
        name="tool.call", arguments={"name": name, "arguments": args, "review": True}
    )
    factory, context = await _production(
        tmp_path,
        [
            ScriptedTurn(tool_calls=[send], stop_reason=StopReason.TOOL_USE),
            ScriptedTurn(tool_calls=[_tool_call(name, args)], stop_reason=StopReason.TOOL_USE),
            ScriptedTurn(text="Done."),
        ],
        extra_scripts={
            "gmail_send": ScriptedMCPServer(
                name="gmail_send",
                discovery=await _generated_gmail_discovery("send"),
                responses=(ScriptedMCPResponse(name="send_message"),),
            )
        },
    )
    async with context as app:
        run = await app.runs.submit(f"Email {ADDRESS}: {body}")
        [card] = await app.approvals.list_pending(run_id=run)
        assert card.tool_name == name
        assert {key: value for key, value in card.arguments.items() if value is not None} == args
        assert sum(item.call_count for item in factory.created) == 0
        await app.approvals.resolve(card.id, ApprovalResolutionType.APPROVE_ONCE)
        [retry] = await app.approvals.list_pending(run_id=run)
        assert retry.id != card.id and retry.tool_name == name
        await app.approvals.resolve(retry.id, ApprovalResolutionType.DENY)
        await app.runs.wait_terminal(run)
    assert sum(item.call_count for item in factory.created) == 1
