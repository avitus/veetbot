"""The same selective erasure contract runs against memory and PostgreSQL."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from agent_core.bootstrap import build
from agent_core.domain.errors import ConflictError, NotFoundError
from agent_core.domain.events import EventEnvelope, NewEvent
from agent_core.domain.memory import MemoryAuthority
from agent_core.domain.messages import (
    AssistantMessage,
    FileReferencePart,
    TextPart,
    ToolCallItem,
    ToolResultItem,
)
from agent_core.domain.policies import RiskLevel, SideEffectClass, TrustLevel
from agent_core.domain.runs import RunCheckpoint, RunStatus
from agent_core.domain.tools import ToolInvocation, ToolInvocationStatus
from agent_core.domain.trajectory import ArtifactRef
from agent_core.ports.persistence import UnitOfWorkFactory
from tests.contract.memory_fixtures import memory, recalled, trace
from tests.contract.semantic_memory_cases import SPACE
from tests.contract.support import NOW, principal, run, session
from tests.contract.test_approval_repository_contract import request as approval_request
from tests.integration.m2_support import memory_settings


async def assert_email_source_erasure(
    factory: UnitOfWorkFactory, *, cached_checkpoint_is_reference: bool = False
) -> None:
    sid, rid, iid, aid, failed_iid = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    belief_id, chat_sid, chat_rid, later_rid = uuid4(), uuid4(), uuid4(), uuid4()
    followup_iid = uuid4()
    # Only the model's response holds this, so it can be looked for anywhere.
    paraphrase = "Paraphrased only in the response"
    metadata = {
        "email_operational": True,
        "email_account_servers": {
            "work": {"read": "gmail_work_read"},
            "personal": {"read": "gmail_personal_read"},
        },
    }
    document = {
        "thread_id": "t1",
        "messages": [
            {"id": "m1", "body": "Sensitive selected source", "from": "ceo@example.test"},
            {"id": "m2", "body": "Keep the other message", "from": "other@example.test"},
        ],
    }
    result = ToolResultItem(
        call_id="c1",
        content=[TextPart(text=json.dumps(document))],
        trust=TrustLevel.EXTERNAL_UNTRUSTED,
    )
    async with factory() as uow:
        await uow.sessions.create(session().model_copy(update={"id": sid, "metadata": metadata}))
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(
                update={
                    "id": rid,
                    "session_id": sid,
                    "final_message": "Sensitive selected source summary",
                }
            )
        )
        source = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="tool.call.completed",
                actor_type="runtime",
                payload={
                    "name": "mcp.gmail_work_read.get_thread_page",
                    "result_item": result.model_dump(mode="json"),
                },
            )
        )
        personal = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="tool.call.completed",
                actor_type="runtime",
                payload={
                    "name": "mcp.gmail_personal_read.get_thread_page",
                    "result_item": result.model_dump(mode="json"),
                },
            )
        )
        followup = ToolCallItem(
            call_id="followup",
            item_index=1,
            name="example.lookup",
            arguments={"query": paraphrase},
            raw_arguments=json.dumps({"query": paraphrase}),
        )
        response = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="model.response.completed",
                actor_type="runtime",
                payload={
                    "conversation_items": [
                        AssistantMessage(
                            content=[TextPart(text=f"Sensitive selected source, {paraphrase}")]
                        ).model_dump(mode="json"),
                        followup.model_dump(mode="json"),
                    ]
                },
            )
        )
        await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="tool.call.completed",
                actor_type="runtime",
                payload={
                    "name": followup.name,
                    "result_item": ToolResultItem(
                        call_id=followup.call_id, trust=TrustLevel.EXTERNAL_UNTRUSTED, content=[]
                    ).model_dump(mode="json"),
                },
            )
        )
        owner = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="user.message.created",
                actor_type="principal",
                actor_id=principal().principal_id,
                payload={"content": "Keep the owner's original note"},
            )
        )
        retained = await uow.memories.upsert_belief(
            memory(statement="Keep the owner's original note").model_copy(
                update={"source_session_id": sid, "source_event_ids": [owner.sequence]}
            )
        )
        retained_source = await uow.semantic_memory.capture(principal(), retained.id, SPACE)
        assert retained_source is not None
        await uow.invocations.create(
            ToolInvocation(
                id=iid,
                run_id=rid,
                session_id=sid,
                step_number=1,
                call_id="c1",
                tool_name="mcp.gmail_work_read.get_thread_page",
                tool_version="1",
                side_effect=SideEffectClass.NONE,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.SUCCEEDED,
                raw_arguments='{"thread_id":"t1"}',
                idempotency_key=str(iid),
                result_item=result,
                structured_result=document,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        failed_arguments = json.dumps(
            {"thread_id": "t1", "id": "m1", "body": "Preserve the owner's rejected arguments"}
        )
        await uow.invocations.create(
            ToolInvocation(
                id=failed_iid,
                run_id=rid,
                session_id=sid,
                step_number=2,
                call_id="rejected",
                tool_name="mcp.gmail_work_read.get_thread_page",
                tool_version="1",
                side_effect=SideEffectClass.NONE,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.FAILED,
                raw_arguments=failed_arguments,
                idempotency_key=str(failed_iid),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        # An ordinary tool's recorded arguments repeat what the run read.
        await uow.invocations.create(
            ToolInvocation(
                id=followup_iid,
                run_id=rid,
                session_id=sid,
                step_number=3,
                call_id=followup.call_id,
                tool_name=followup.name,
                tool_version="1",
                side_effect=SideEffectClass.NONE,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.SUCCEEDED,
                raw_arguments=followup.raw_arguments,
                normalized_arguments=followup.arguments,
                normalized_arguments_hash="b" * 64,
                idempotency_key=str(followup_iid),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await uow.checkpoints.write(
            rid,
            RunCheckpoint(
                run_id=rid,
                version=1,
                status=RunStatus.COMPLETED,
                conversation=[result],
                last_event_sequence=owner.sequence,
                created_at=NOW,
            ),
            full=True,
        )
        await uow.artifacts.create(
            ArtifactRef(
                id=aid,
                tenant_id=principal().tenant_id,
                principal_id=principal().principal_id,
                session_id=sid,
                run_id=rid,
                name="derived.txt",
                media_type="text/plain",
                storage_uri="memory://derived",
                sha256="a" * 64,
                size_bytes=12,
                origin="model_output",
                trust=TrustLevel.EXTERNAL_UNTRUSTED,
                expires_at=None,
                created_at=NOW,
            )
        )
    async with factory() as uow:
        await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="memory.formed",
                actor_type="memory",
                payload={
                    "belief": {
                        "id": str(belief_id),
                        "authority": "inferred",
                        "source_session_id": str(sid),
                        "source_event_ids": [source.sequence],
                        "statement": "Sensitive selected source",
                    }
                },
            )
        )
        await uow.sessions.create(session().model_copy(update={"id": chat_sid}))
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(
                update={"id": chat_rid, "session_id": chat_sid}
            )
        )
        context_document = {
            "context": {
                "source": {
                    "account_id": "personal",
                    "provider_thread_id": "t1",
                    "message_ids": ["m1"],
                },
                "thread": {"id": str(uuid4()), "summary": "Keep personal summary"},
                "messages": [
                    {"id": "m1", "body": "Keep personal context", "from": "owner@example.test"}
                ],
            },
            "writing_profile": {
                "examples": [
                    {
                        "source": {
                            "account_id": "work",
                            "provider_thread_id": "t1",
                            "message_ids": ["m1", "m2"],
                        },
                        "thread": {"summary": "Sensitive selected source"},
                        "messages": document["messages"],
                    }
                ],
            },
        }
        context_result = result.model_copy(
            update={"call_id": "context", "content": [TextPart(text=json.dumps(context_document))]}
        )
        context_event = await uow.events.append(
            NewEvent(
                session_id=chat_sid,
                run_id=chat_rid,
                event_type="tool.call.completed",
                actor_type="runtime",
                payload={
                    "name": "email.context",
                    "result_item": context_result.model_dump(mode="json"),
                },
            )
        )
        context_iid = uuid4()
        await uow.invocations.create(
            ToolInvocation(
                id=context_iid,
                run_id=chat_rid,
                session_id=chat_sid,
                step_number=1,
                call_id="context",
                tool_name="email.context",
                tool_version="1",
                side_effect=SideEffectClass.NONE,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.SUCCEEDED,
                raw_arguments="{}",
                idempotency_key=str(context_iid),
                result_item=context_result,
                structured_result=context_document,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        selected = recalled(
            belief_id=belief_id.int,
            statement="Sensitive selected source",
            authority=MemoryAuthority.INFERRED,
        )
        independent = recalled(statement="Keep unrelated owner memory")
        recall_trace = trace().model_copy(
            update={
                "id": uuid4(),
                "session_id": chat_sid,
                "run_id": chat_rid,
                "beliefs": [selected, independent],
                "rendered": "Sensitive selected source",
                "returned": [belief_id, independent.belief_id],
            }
        )
        await uow.traces.record(recall_trace)
        await uow.checkpoints.write(
            chat_rid,
            RunCheckpoint(
                run_id=chat_rid,
                version=1,
                status=RunStatus.COMPLETED,
                working_state={"memory_id": str(belief_id), "content": "Sensitive selected source"},
                created_at=NOW,
            ),
            full=True,
        )
    async with factory() as uow:
        history = await uow.history.catch_up(sid)
        stale_conversation = [item.model_copy(deep=True) for item in history.items]
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(update={"id": later_rid, "session_id": sid})
        )
        await uow.checkpoints.write(
            later_rid,
            RunCheckpoint(
                run_id=later_rid,
                version=1,
                status=RunStatus.COMPLETED,
                conversation=history.items,
                last_event_sequence=history.through_sequence,
                created_at=NOW,
            ),
            full=True,
        )
        foreign = principal().model_copy(update={"principal_id": "unrelated"})
        assert (
            await uow.session_deletions.erase_email_source(
                foreign, "work", "t1", frozenset({"m1"}), NOW
            )
        ) == {
            "events": 0,
            "invocations": 0,
            "checkpoints": 0,
            "episodes": 0,
            "pending_artifacts": 0,
        }
        counts = await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
        assert {k: v for k, v in counts.items() if k != "checkpoints"} == {
            "events": 2,
            "invocations": 3,
            "episodes": 0,
            "pending_artifacts": 1,
        }
    async with factory() as uow:
        assert (
            await uow.memories.get_at(
                retained.id, principal(), known_at=datetime.max.replace(tzinfo=UTC)
            )
            == retained
        )
        historical_source = await uow.semantic_memory.capture_revision(
            principal(), retained_source.source, SPACE
        )
        assert historical_source is not None and historical_source.record == retained
        events = await uow.events.list_after(sid, 0, principal())
        redacted = next(event for event in events if event.id == source.id)
        assert "Sensitive selected source" not in json.dumps(redacted.payload)
        assert "Keep the other message" in json.dumps(redacted.payload)
        assert redacted.sequence == source.sequence and redacted.created_at == source.created_at
        assert personal in events and owner in events
        context_events = await uow.events.list_after(chat_sid, 0, principal())
        erased_context = next(event for event in context_events if event.id == context_event.id)
        assert "Sensitive selected source" not in json.dumps(erased_context.payload)
        assert "Keep the other message" in json.dumps(erased_context.payload)
        assert "Keep personal context" in json.dumps(erased_context.payload)
        assert "Keep personal summary" in json.dumps(erased_context.payload)
        context_invocation = await uow.invocations.find_by_idempotency_key(
            chat_rid, str(context_iid)
        )
        assert context_invocation is not None
        assert "Sensitive selected source" not in context_invocation.model_dump_json()
        intermediate = next(event for event in events if event.id == response.id)
        assert intermediate.sequence == response.sequence
        assert "Sensitive selected source" not in json.dumps(intermediate.payload)
        assert paraphrase not in json.dumps(intermediate.payload)
        for history in (await uow.history.read(sid), await uow.history.rebuild(sid)):
            cached = history.model_dump_json()
            assert paraphrase not in cached
            assert "Keep the owner's original note" in cached
            assert "Keep the other message" in cached
            [call] = [item for item in history.items if isinstance(item, ToolCallItem)]
            assert (call.call_id, call.name, call.item_index) == ("followup", "example.lookup", 1)
            assert any(
                isinstance(item, ToolResultItem) and item.call_id == call.call_id
                for item in history.items
            )
        invocation = await uow.invocations.find_by_idempotency_key(rid, str(iid))
        assert invocation is not None
        assert "Sensitive selected source" not in invocation.model_dump_json()
        failed_invocation = await uow.invocations.find_by_idempotency_key(rid, str(failed_iid))
        assert failed_invocation is not None
        assert failed_invocation.raw_arguments == failed_arguments
        followed = await uow.invocations.find_by_idempotency_key(rid, str(followup_iid))
        assert followed is not None
        assert (followed.raw_arguments, followed.normalized_arguments) == ("{}", {})
        assert (followed.call_id, followed.tool_name) == ("followup", "example.lookup")
        assert followed.status is ToolInvocationStatus.SUCCEEDED
        assert followed.normalized_arguments_hash == "b" * 64
        later_checkpoint = await uow.checkpoints.latest(later_rid)
        if cached_checkpoint_is_reference:
            assert later_checkpoint is not None
            assert paraphrase not in later_checkpoint.model_dump_json()
        else:
            assert later_checkpoint is None
        assert counts["checkpoints"] == (2 if cached_checkpoint_is_reference else 3)
        assert await uow.checkpoints.latest(rid) is None
        assert await uow.checkpoints.latest(chat_rid) is None
        erased_trace = await uow.traces.get(recall_trace.id, principal())
        assert "Sensitive selected source" not in erased_trace.model_dump_json()
        assert erased_trace.beliefs == [independent]
        assert (await uow.runs.get(rid, principal())).final_message is None
        expired = await uow.artifacts.list_expired(NOW, limit=100)
        assert aid in {artifact.id for artifact in expired}
        repeated = await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
        assert repeated["events"] == repeated["invocations"] == repeated["checkpoints"] == 0
        if not cached_checkpoint_is_reference:
            # A snapshot left by an earlier cleanup may still contain a copied
            # model response even after its source event has been redacted.
            stale_run = uuid4()
            await uow.runs.create(
                run(status=RunStatus.COMPLETED).model_copy(
                    update={"id": stale_run, "session_id": sid}
                )
            )
            await uow.checkpoints.write(
                stale_run,
                RunCheckpoint(
                    run_id=stale_run,
                    version=1,
                    status=RunStatus.COMPLETED,
                    conversation=stale_conversation,
                    last_event_sequence=history.through_sequence,
                    created_at=NOW,
                ),
                full=True,
            )
            retry = await uow.session_deletions.erase_email_source(
                principal(), "work", "t1", frozenset({"m1"}), NOW
            )
            assert retry["checkpoints"] == 1
            assert await uow.checkpoints.latest(stale_run) is None
        assert repeated["pending_artifacts"] == 1
        assert await uow.artifacts.delete_expired(aid, now=NOW)
    async with factory() as uow:
        assert (
            await uow.session_deletions.erase_email_source(
                principal(), "work", "t1", frozenset({"m1"}), NOW
            )
        )["pending_artifacts"] == 0


async def assert_search_preview_erasure(factory: UnitOfWorkFactory, *, redacted: bool) -> None:
    sid, rid, iid, later_rid = uuid4(), uuid4(), uuid4(), uuid4()
    private = "Sensitive search preview"
    tool = "mcp.gmail_work_read.search_threads"
    other = {"thread_id": "t2", "subject": "Keep the other thread", "snippet": "Other preview"}
    document = {"threads": [{"thread_id": "t1", "subject": private, "snippet": private}, other]}
    result = ToolResultItem(
        call_id="search",
        content=[TextPart(text=json.dumps(document))],
        trust=TrustLevel.EXTERNAL_UNTRUSTED,
    )
    event_result = result
    if redacted:
        # The old PostgreSQL path could redact the event while missing its copies.
        marker = {
            "thread_id": "t1",
            "source_erased": True,
            "body_complete": False,
            "headers_complete": False,
        }
        event_result = result.model_copy(
            update={"content": [TextPart(text=json.dumps({"threads": [marker, other]}))]}
        )
    async with factory() as uow:
        await uow.sessions.create(
            session().model_copy(
                update={
                    "id": sid,
                    "metadata": {"email_account_servers": {"work": {"read": "gmail_work_read"}}},
                }
            )
        )
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(
                update={"id": rid, "session_id": sid, "final_message": private}
            )
        )
        source = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="tool.call.completed",
                actor_type="runtime",
                payload={"name": tool, "result_item": event_result.model_dump(mode="json")},
            )
        )
        await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="memory.formed",
                actor_type="memory",
                payload={
                    "belief": {
                        "id": str(uuid4()),
                        "authority": "inferred",
                        "source_session_id": str(sid),
                        "source_event_ids": [source.sequence],
                        "statement": private,
                    }
                },
            )
        )
        reply = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="assistant.message.completed",
                actor_type="runtime",
                payload={
                    "message": AssistantMessage(content=[TextPart(text=private)]).model_dump(
                        mode="json"
                    )
                },
            )
        )
        await uow.invocations.create(
            ToolInvocation(
                id=iid,
                run_id=rid,
                session_id=sid,
                step_number=1,
                call_id="search",
                tool_name=tool,
                tool_version="1",
                side_effect=SideEffectClass.NONE,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.SUCCEEDED,
                raw_arguments="{}",
                idempotency_key=str(iid),
                result_item=result,
                structured_result=document,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await uow.checkpoints.write(
            rid,
            RunCheckpoint(
                run_id=rid,
                version=1,
                status=RunStatus.COMPLETED,
                conversation=[result],
                last_event_sequence=reply.sequence,
                created_at=NOW,
            ),
            full=True,
        )
        # A run seeded since read that reply, whether or not the search event
        # itself had been redacted by then.
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(
                update={"id": later_rid, "session_id": sid, "final_message": private}
            )
        )
        asked = await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=later_rid,
                event_type="user.message.created",
                actor_type="principal",
                payload={"content": "What did it say?"},
            )
        )
        await uow.runs.set_seed_event_sequence(later_rid, asked.sequence)
    async with factory() as uow:
        await uow.history.catch_up(sid)
        assert private in (await uow.history.read(sid)).model_dump_json()
        await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
    async with factory() as uow:
        events = await uow.events.list_after(sid, 0, principal())
        assert all(private not in event.model_dump_json() for event in events)
        erased_source = next(event for event in events if event.id == source.id)
        assert erased_source.sequence == source.sequence
        assert "Keep the other thread" in erased_source.model_dump_json()
        history = (await uow.history.read(sid)).model_dump_json()
        assert private not in history
        assert "Keep the other thread" in history
        invocation = await uow.invocations.find_by_idempotency_key(rid, str(iid))
        assert invocation is not None and private not in invocation.model_dump_json()
        assert await uow.checkpoints.latest(rid) is None
        assert (await uow.runs.get(rid, principal())).final_message is None
        assert (await uow.runs.get(later_rid, principal())).final_message is None


@pytest.mark.parametrize("redacted", [False, True])
async def test_memory_search_preview_erasure(redacted: bool) -> None:
    async with build(
        settings=memory_settings(), storage="memory", principal=principal()
    ) as composition:
        await assert_search_preview_erasure(composition.uow_factory, redacted=redacted)


async def assert_saved_attachment_erased(factory: UnitOfWorkFactory) -> None:
    """A plain chat has no Gmail metadata, and the file name is in its calls (ADR-0296)."""
    sid, rid, iid, aid = uuid4(), uuid4(), uuid4(), uuid4()
    other_iid, kept_aid, unreceipted_rid, unreceipted_aid, unknown_aid = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    promoted_aid, promoted_erased_aid = uuid4(), uuid4()

    def chip(artifact_id: Any) -> FileReferencePart:
        return FileReferencePart(
            artifact_id=artifact_id, media_type="application/pdf", filename="chip.pdf"
        )

    name = "mcp.gmail_read.save_attachment"
    arguments = {"message_id": "m1", "attachment_index": 0, "filename": "invoice.pdf"}
    other = {"message_id": "m2", "attachment_index": 0, "filename": "keep.pdf"}
    receipt = {"thread_id": "t1", **arguments, "artifact_id": str(aid)}
    item = ToolResultItem(
        call_id="c1",
        content=[TextPart(text=json.dumps(receipt))],
        trust=TrustLevel.EXTERNAL_UNTRUSTED,
    )
    wrapped = {"name": name, "arguments": arguments}

    def invocation(identifier: Any, raw: dict[str, Any], **extra: Any) -> ToolInvocation:
        return ToolInvocation(
            id=identifier,
            run_id=rid,
            session_id=sid,
            step_number=1,
            call_id=str(identifier),
            tool_name=name,
            tool_version="1",
            side_effect=SideEffectClass.NETWORK_READ,
            risk=RiskLevel.LOW,
            status=ToolInvocationStatus.SUCCEEDED,
            raw_arguments=json.dumps(raw),
            idempotency_key=str(identifier),
            created_at=NOW,
            updated_at=NOW,
            **extra,
        )

    async with factory() as uow:
        await uow.sessions.create(session().model_copy(update={"id": sid}))
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(update={"id": rid, "session_id": sid})
        )
        for event_type, payload in (
            (
                "model.response.completed",
                {"conversation_items": [], "tool_calls": [{"name": "tool.call", **wrapped}]},
            ),
            ("tool.call.proposed", {"name": "tool.call", "arguments": wrapped}),
            ("tool.call.completed", {"name": name, "result_item": item.model_dump(mode="json")}),
            (
                "assistant.message.completed",
                {
                    "message": AssistantMessage(
                        content=[
                            TextPart(text="Saved invoice.pdf and keep.pdf"),
                            chip(aid),
                            chip(kept_aid),
                            chip(promoted_aid),
                        ]
                    ).model_dump(mode="json")
                },
            ),
        ):
            await uow.events.append(
                NewEvent(
                    session_id=sid,
                    run_id=rid,
                    event_type=event_type,
                    actor_type="runtime",
                    payload=payload,
                )
            )
        await uow.invocations.create(
            invocation(iid, arguments, result_item=item, structured_result=receipt)
        )
        await uow.invocations.create(invocation(other_iid, other))
        # A crash can lose the receipt, so this run names no file at all.
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(
                update={"id": unreceipted_rid, "session_id": sid}
            )
        )
        saved_files: list[tuple[Any, Any, dict[str, Any], Any]] = [
            (
                aid,
                rid,
                {"auto_ingest": "pending", "email_source": {"message_id": "m1"}},
                "email_attachment",
            ),
            # One run can save from two emails; this file is the other email's.
            (
                kept_aid,
                rid,
                {"auto_ingest": "pending", "email_source": {"message_id": "m2"}},
                "email_attachment",
            ),
            (
                unreceipted_aid,
                unreceipted_rid,
                {"email_source": {"message_id": "m1"}},
                "email_attachment",
            ),
            # A source nobody can read is treated as the email being erased.
            (unknown_aid, rid, {}, "email_attachment"),
            # Knowledge taking a file over changes its origin, not its source.
            (promoted_aid, rid, {"email_source": {"message_id": "m2"}}, "knowledge_source"),
            (
                promoted_erased_aid,
                unreceipted_rid,
                {"email_source": {"message_id": "m1"}},
                "knowledge_source",
            ),
        ]
        for artifact_id, artifact_run, metadata, origin in saved_files:
            await uow.artifacts.create(
                ArtifactRef(
                    id=artifact_id,
                    tenant_id=principal().tenant_id,
                    principal_id=principal().principal_id,
                    session_id=sid,
                    run_id=artifact_run,
                    name="invoice.pdf",
                    media_type="application/pdf",
                    storage_uri=f"memory://{artifact_id}",
                    sha256="a" * 64,
                    size_bytes=1,
                    origin=origin,
                    trust=TrustLevel.EXTERNAL_UNTRUSTED,
                    expires_at=None,
                    created_at=NOW,
                    metadata=metadata,
                )
            )
        await uow.approvals.create(
            approval_request().model_copy(
                update={
                    "session_id": sid,
                    "run_id": rid,
                    "action_id": iid,
                    "tool_invocation_id": iid,
                    "tool_name": name,
                    "arguments": arguments,
                }
            )
        )
    async with factory() as uow:
        await uow.history.catch_up(sid)
    async with factory() as uow:
        pending = await uow.artifacts.pending_auto_ingest(principal(), now=NOW, limit=9)
    assert {item.id for item in pending} == {aid, kept_aid}
    # What an intake already under way read before this erasure.
    read_before_erasure = next(item for item in pending if item.id == aid)
    async with factory() as uow:
        counts = await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
    assert counts["pending_artifacts"] == 4
    # An erased file must not come back through a knowledge intake still pending.
    async with factory() as uow:
        assert [
            item.id
            for item in await uow.artifacts.pending_auto_ingest(principal(), now=NOW, limit=9)
        ] == [kept_aid]
    with pytest.raises(NotFoundError):
        async with factory() as uow:
            await uow.artifacts.retain_for_knowledge(aid, principal(), now=NOW)
    # A cutoff sampled just before the erasure must not bring the file back.
    with pytest.raises(NotFoundError):
        async with factory() as uow:
            await uow.artifacts.retain_for_knowledge(
                aid,
                principal(),
                now=NOW - timedelta(seconds=1),
                unchanged_from=read_before_erasure,
            )
    async with factory() as uow:
        events = await uow.events.list_after(sid, 0, principal())
        recorded = {item.id: item for item in await uow.invocations.list_for_run(rid, principal())}
        expired = await uow.artifacts.list_expired(NOW, limit=100)
        approval = await uow.approvals.get_by_action(iid)
    assert approval is not None and "invoice.pdf" not in approval.model_dump_json()
    assert len(events) == 4
    for event in events:
        assert "invoice.pdf" not in json.dumps(event.payload)
    # The reply's text goes; a file that outlives this erasure keeps its link.
    reply = events[3].payload["message"]["content"]
    assert [part.get("artifact_id") for part in reply] == [None, str(kept_aid), str(promoted_aid)]
    assert reply[0]["kind"] == "text"
    assert "keep.pdf" not in json.dumps(reply)
    async with factory() as uow:
        history = await uow.history.read(sid)
    [cached] = [entry for entry in history.items if isinstance(entry, AssistantMessage)]
    assert [getattr(part, "artifact_id", None) for part in cached.content] == [
        None,
        kept_aid,
        promoted_aid,
    ]
    # The call is still identifiable; only the sender's name is gone.
    assert "save_attachment" in json.dumps(events[0].payload)
    assert '"m1"' in json.dumps(events[0].payload)
    assert "invoice.pdf" not in recorded[iid].model_dump_json()
    assert json.loads(recorded[other_iid].raw_arguments)["filename"] == "keep.pdf"
    expired_ids = {artifact.id for artifact in expired}
    assert {aid, unreceipted_aid, unknown_aid, promoted_erased_aid} <= expired_ids
    assert not {kept_aid, promoted_aid} & expired_ids


async def assert_denied_save_erased(factory: UnitOfWorkFactory) -> None:
    """A denied save leaves no receipt, only the calls that named the file (ADR-0296)."""
    sid, rid, iid = uuid4(), uuid4(), uuid4()
    name = "mcp.gmail_read.save_attachment"
    arguments = {"message_id": "m1", "attachment_index": 0, "filename": "invoice.pdf"}
    async with factory() as uow:
        await uow.sessions.create(session().model_copy(update={"id": sid}))
        await uow.runs.create(
            run(status=RunStatus.COMPLETED).model_copy(
                update={"id": rid, "session_id": sid, "final_message": "invoice.pdf was denied"}
            )
        )
        await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=rid,
                event_type="model.response.completed",
                actor_type="runtime",
                payload={"tool_calls": [{"name": "tool.call", "arguments": json.dumps(arguments)}]},
            )
        )
        await uow.invocations.create(
            ToolInvocation(
                id=iid,
                run_id=rid,
                session_id=sid,
                step_number=1,
                call_id="denied",
                tool_name=name,
                tool_version="1",
                side_effect=SideEffectClass.NETWORK_READ,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.DENIED,
                raw_arguments=json.dumps(arguments),
                idempotency_key=str(iid),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await uow.approvals.create(
            approval_request().model_copy(
                update={
                    "session_id": sid,
                    "run_id": rid,
                    "action_id": iid,
                    "tool_invocation_id": iid,
                    "tool_name": name,
                    "arguments": arguments,
                }
            )
        )
    async with factory() as uow:
        await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
    async with factory() as uow:
        [event] = await uow.events.list_after(sid, 0, principal())
        [invocation] = await uow.invocations.list_for_run(rid, principal())
        approval = await uow.approvals.get_by_action(iid)
        finished = await uow.runs.get(rid, principal())
    assert "invoice.pdf" not in json.dumps(event.payload)
    assert "invoice.pdf" not in invocation.model_dump_json()
    assert approval is not None and "invoice.pdf" not in approval.model_dump_json()
    assert finished.final_message is None


async def test_memory_denied_save_erasure_contract() -> None:
    async with build(
        settings=memory_settings(), storage="memory", principal=principal()
    ) as composition:
        await assert_denied_save_erased(composition.uow_factory)


async def test_memory_saved_attachment_erasure_contract() -> None:
    async with build(
        settings=memory_settings(), storage="memory", principal=principal()
    ) as composition:
        await assert_saved_attachment_erased(composition.uow_factory)


async def test_memory_source_erasure_contract() -> None:
    async with build(
        settings=memory_settings(), storage="memory", principal=principal()
    ) as composition:
        await assert_email_source_erasure(composition.uow_factory)


async def assert_erasure_waits_for_potential_producer(
    factory: UnitOfWorkFactory,
    kind: str,
) -> None:
    sid, rid, iid = uuid4(), uuid4(), uuid4()
    metadata = (
        {"email_account_servers": {"work": {"read": "gmail_work_read"}}} if kind == "bound" else {}
    )
    scopes = (
        {"email.read"}
        if kind == "chat_scope"
        else {"mcp.gmail_work_read.read"}
        if kind == "gmail_scope"
        else set()
    )
    async with factory() as uow:
        await uow.sessions.create(session().model_copy(update={"id": sid, "metadata": metadata}))
        await uow.runs.create(
            run(status=RunStatus.RUNNING).model_copy(
                update={"id": rid, "session_id": sid, "principal_scopes": scopes}
            )
        )
        if kind == "invocation":
            await uow.invocations.create(
                ToolInvocation(
                    id=iid,
                    session_id=sid,
                    run_id=rid,
                    step_number=1,
                    call_id="pending",
                    tool_name="email.context",
                    tool_version="1",
                    side_effect=SideEffectClass.NONE,
                    risk=RiskLevel.LOW,
                    status=ToolInvocationStatus.RUNNING,
                    raw_arguments="{}",
                    idempotency_key=str(iid),
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
    if kind == "unrelated":
        async with factory() as uow:
            counts = await uow.session_deletions.erase_email_source(
                principal(), "work", "t1", frozenset({"m1"}), NOW
            )
            assert all(value == 0 for value in counts.values())
        return
    with pytest.raises(ConflictError, match="settle"):
        async with factory() as uow:
            await uow.session_deletions.erase_email_source(
                principal(), "work", "t1", frozenset({"m1"}), NOW
            )
    async with factory() as uow:
        await uow.runs.transition(rid, RunStatus.RUNNING, RunStatus.COMPLETED)
        counts = await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
        assert all(value == 0 for value in counts.values())


@pytest.mark.parametrize("kind", ["bound", "chat_scope", "gmail_scope", "invocation", "unrelated"])
async def test_memory_erasure_waits_for_inflight_source_producer(kind: str) -> None:
    async with build(
        settings=memory_settings(), storage="memory", principal=principal()
    ) as composition:
        await assert_erasure_waits_for_potential_producer(composition.uow_factory, kind)


async def assert_email_working_state_erasure(factory: UnitOfWorkFactory) -> None:
    from agent_core.adapters.determinism import FixedClock
    from agent_core.domain.context import Fact, WorkingState
    from agent_core.domain.messages import ToolCallItem
    from agent_core.runtime.checkpoints import DurableCheckpointSeeder

    sid, first_id, later_id, invocation_id = uuid4(), uuid4(), uuid4(), uuid4()
    appointment_text = "Paraphrased confidential appointment"
    keep = "Owner's independent note"
    tool = "context.update_working_state"

    async with factory() as uow:
        await uow.sessions.create(session().model_copy(update={"id": sid}))
        first = run(status=RunStatus.COMPLETED).model_copy(
            update={"id": first_id, "session_id": sid}
        )
        await uow.runs.create(first)

        async def append(
            run_id: UUID, event_type: str, payload: dict[str, Any], *, actor_type: str = "runtime"
        ) -> EventEnvelope:
            return await uow.events.append(
                NewEvent(
                    session_id=sid,
                    run_id=run_id,
                    event_type=event_type,
                    actor_type=actor_type,
                    payload=payload,
                )
            )

        owner = await append(
            first.id, "user.message.created", {"content": keep}, actor_type="principal"
        )
        await append(
            first.id,
            "model.response.completed",
            {
                "conversation_items": [
                    ToolCallItem(
                        item_index=0,
                        name="email.context",
                        call_id="read",
                        arguments={},
                        raw_arguments="{}",
                    ).model_dump(mode="json")
                ]
            },
        )
        source = await append(
            first.id,
            "tool.call.completed",
            {
                "name": "email.context",
                "result_item": ToolResultItem(
                    call_id="read",
                    content=[
                        TextPart(
                            text=json.dumps(
                                {
                                    "source": {
                                        "account_id": "work",
                                        "provider_thread_id": "thread",
                                        "message_ids": ["message"],
                                    },
                                    "summary": "Original email content",
                                }
                            )
                        )
                    ],
                ).model_dump(mode="json"),
            },
        )
        state = WorkingState(
            established_facts=[
                Fact(
                    statement=statement,
                    source_event_ids=[event.sequence],
                    trust_level=TrustLevel.EXTERNAL_UNTRUSTED,
                    established_at=NOW,
                )
                for event, statement in [(source, appointment_text), (owner, keep)]
            ],
            objective=appointment_text,
        ).model_dump(mode="json")
        args = {
            "add_facts": [{"statement": appointment_text, "source_event_ids": [source.sequence]}]
        }
        call = ToolCallItem(
            item_index=0,
            name=tool,
            call_id="working",
            arguments=args,
            raw_arguments=json.dumps(args),
        )
        result = ToolResultItem(call_id=call.call_id, content=[TextPart(text=appointment_text)])
        await append(
            first.id,
            "model.response.completed",
            {"conversation_items": [call.model_dump(mode="json")]},
        )
        await append(
            first.id,
            "tool.call.completed",
            {"name": tool, "call_id": call.call_id, "result_item": result.model_dump(mode="json")},
        )
        await append(first.id, "context.working_state.updated", {"working_state": state})
        await uow.invocations.create(
            ToolInvocation(
                id=invocation_id,
                run_id=first.id,
                session_id=sid,
                step_number=1,
                call_id=call.call_id,
                tool_name=tool,
                tool_version="1",
                side_effect=SideEffectClass.NONE,
                risk=RiskLevel.LOW,
                status=ToolInvocationStatus.SUCCEEDED,
                raw_arguments=call.raw_arguments,
                normalized_arguments=args,
                idempotency_key=str(invocation_id),
                result_item=result,
                structured_result={"updated": True, "working_state": state},
                created_at=NOW,
                updated_at=NOW,
            )
        )

        later = run(status=RunStatus.COMPLETED).model_copy(
            update={"id": later_id, "session_id": sid, "final_message": appointment_text}
        )
        await uow.runs.create(later)
        seed = await append(
            later.id,
            "user.message.created",
            {"content": "What did we establish?"},
            actor_type="principal",
        )
        await uow.runs.set_seed_event_sequence(later.id, seed.sequence)
        checkpoint = await DurableCheckpointSeeder(FixedClock(NOW))(
            uow, later, seed.sequence, None, principal()
        )
        assert appointment_text in checkpoint.model_dump_json()
        await append(
            later.id,
            "assistant.message.completed",
            {
                "message": AssistantMessage(content=[TextPart(text=appointment_text)]).model_dump(
                    mode="json"
                )
            },
        )
        await uow.history.catch_up(sid)

    async with factory() as uow:
        await uow.session_deletions.erase_email_source(
            principal(), "work", "thread", frozenset({"message"}), NOW
        )
    async with factory() as uow:
        events = await uow.events.list_after(sid, 0, principal())
        assert all(appointment_text not in event.model_dump_json() for event in events)
        invocation = await uow.invocations.find_by_idempotency_key(first.id, str(invocation_id))
        assert invocation is not None and appointment_text not in invocation.model_dump_json()
        assert await uow.checkpoints.latest(later.id) is None
        assert (await uow.runs.get(later.id, principal())).final_message is None
        for history in (await uow.history.read(sid), await uow.history.rebuild(sid)):
            assert appointment_text not in history.model_dump_json()
        reseeded = await DurableCheckpointSeeder(FixedClock(NOW))(
            uow, later, None, None, principal()
        )
        assert appointment_text not in reseeded.model_dump_json()
        assert reseeded.working_state["context"]["established_facts"][0]["statement"] == keep

        # Simulate a retained snapshot with a stale citation. The seeder must
        # reject the fact even when the snapshot itself was not cleaned.
        await uow.events.append(
            NewEvent(
                session_id=sid,
                run_id=later.id,
                event_type="context.working_state.updated",
                actor_type="runtime",
                payload={"working_state": state},
            )
        )
        fresh = later.model_copy(update={"id": uuid4(), "final_message": keep})
        await uow.runs.create(fresh)
        guarded = await DurableCheckpointSeeder(FixedClock(NOW))(
            uow, fresh, None, None, principal()
        )
        await uow.runs.set_seed_event_sequence(fresh.id, guarded.last_event_sequence)
        assert appointment_text not in guarded.model_dump_json()
        assert [
            fact["statement"] for fact in guarded.working_state["context"]["established_facts"]
        ] == [keep]

    async with factory() as uow:
        await uow.session_deletions.erase_email_source(
            principal(), "work", "thread", frozenset({"message"}), NOW
        )
        assert (await uow.runs.get(fresh.id, principal())).final_message == keep
        assert await uow.checkpoints.latest(fresh.id) is not None


async def test_memory_email_working_state_erasure() -> None:
    async with build(settings=memory_settings(), storage="memory", principal=principal()) as app:
        await assert_email_working_state_erasure(app.uow_factory)


async def assert_unrendered_recall_keeps_later_replies(factory: UnitOfWorkFactory) -> None:
    """A belief recall only ranked was never read, so nothing it neighbours is erased."""
    mail_sid, mail_rid, chat_sid, ranked_rid, later_rid = (uuid4() for _ in range(5))
    belief_id = uuid4()
    async with factory() as uow:
        await uow.sessions.create(
            session().model_copy(
                update={
                    "id": mail_sid,
                    "metadata": {"email_account_servers": {"work": {"read": "gmail_work_read"}}},
                }
            )
        )
        await uow.sessions.create(session().model_copy(update={"id": chat_sid}))
        for rid, sid in ((mail_rid, mail_sid), (ranked_rid, chat_sid), (later_rid, chat_sid)):
            await uow.runs.create(
                run(status=RunStatus.COMPLETED).model_copy(
                    update={"id": rid, "session_id": sid, "final_message": "Unrelated reply"}
                )
            )
        source = await uow.events.append(
            NewEvent(
                session_id=mail_sid,
                run_id=mail_rid,
                event_type="tool.call.completed",
                actor_type="runtime",
                payload={
                    "name": "mcp.gmail_work_read.get_thread_page",
                    "result_item": ToolResultItem(
                        call_id="read",
                        content=[
                            TextPart(
                                text=json.dumps(
                                    {"thread_id": "t1", "messages": [{"id": "m1", "body": "x"}]}
                                )
                            )
                        ],
                    ).model_dump(mode="json"),
                },
            )
        )
        await uow.events.append(
            NewEvent(
                session_id=mail_sid,
                run_id=mail_rid,
                event_type="memory.formed",
                actor_type="memory",
                payload={
                    "belief": {
                        "id": str(belief_id),
                        "authority": "inferred",
                        "source_session_id": str(mail_sid),
                        "source_event_ids": [source.sequence],
                        "statement": "x",
                    }
                },
            )
        )
        for rid in (ranked_rid, later_rid):
            asked = await uow.events.append(
                NewEvent(
                    session_id=chat_sid,
                    run_id=rid,
                    event_type="user.message.created",
                    actor_type="principal",
                    payload={"content": "An unrelated question"},
                )
            )
            await uow.runs.set_seed_event_sequence(rid, asked.sequence)
        kept = recalled(statement="Keep unrelated owner memory")
        ranked = trace().model_copy(
            update={
                "id": uuid4(),
                "session_id": chat_sid,
                "run_id": ranked_rid,
                "beliefs": [kept],
                "rendered": "Keep unrelated owner memory",
                "returned": [kept.belief_id],
                "ranked_candidates": [kept.belief_id, belief_id],
                "dropped_for_budget": [belief_id],
            }
        )
        await uow.traces.record(ranked)
    async with factory() as uow:
        await uow.session_deletions.erase_email_source(
            principal(), "work", "t1", frozenset({"m1"}), NOW
        )
    async with factory() as uow:
        scrubbed = await uow.traces.get(ranked.id, principal())
        assert scrubbed.ranked_candidates == [kept.belief_id]
        assert scrubbed.dropped_for_budget == []
        assert scrubbed.rendered == ranked.rendered
        for rid in (ranked_rid, later_rid):
            assert (await uow.runs.get(rid, principal())).final_message == "Unrelated reply"
        assert (await uow.runs.get(mail_rid, principal())).final_message is None


async def test_memory_unrendered_recall_keeps_later_replies() -> None:
    async with build(settings=memory_settings(), storage="memory", principal=principal()) as app:
        await assert_unrendered_recall_keeps_later_replies(app.uow_factory)
