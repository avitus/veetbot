"""Durable call lifecycle gates using a provider that cannot dial."""

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.persistence.calls import InMemoryCallStore
from agent_core.application.calling import RETENTION, CallService
from agent_core.domain.errors import NotFoundError, RunCancelledError
from agent_core.domain.mcp import MCPCallResult
from tests.contract.support import NOW, memory_uow_factory, principal, tool_context
from tests.contract.test_bland_client_contract import CALL_ID, NUMBER, RECIPIENT
from tests.gates.test_call_m27 import call_configuration

SIGNING_FIXTURE = "fixture-webhook-secret"


@pytest.mark.parametrize("remaining_seconds", [1, 60])
async def test_notification_retention_boundary_does_not_abort_receipt(
    monkeypatch: pytest.MonkeyPatch, remaining_seconds: int
) -> None:
    clock, factory = await memory_uow_factory()
    expires_at = NOW + timedelta(seconds=remaining_seconds)

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(
            structured={**normalized_call(), "created_at": (expires_at - RETENTION).isoformat()}
        )

    original_put = InMemoryCallStore.put

    async def delayed_put(self: Any, record: Any, *, expected_revision: int) -> Any:
        if record.kind == "call":
            clock.advance(timedelta(seconds=2))
        return await original_put(self, record, expected_revision=expected_revision)

    monkeypatch.setattr(InMemoryCallStore, "put", delayed_put)
    service = CallService(
        factory, clock, principal(), call_configuration(), provider, notifications=True
    )
    assert await service.receive(*signed_body(), SIGNING_FIXTURE)
    assert await service.reconcile() == 1
    async with factory() as uow:
        receipt = await uow.calls.get(principal(), "receipt", CALL_ID)
        alerts = await uow.notification_outbox.list(principal(), limit=10)
    assert receipt is not None and receipt.payload["status"] == "received"
    if remaining_seconds == 1:
        assert alerts == []
    else:
        assert len(alerts) == 1
        assert alerts[0].created_at == NOW + timedelta(seconds=2)
        assert alerts[0].expires_at == expires_at


async def test_completed_call_waits_for_late_summary_without_overwriting_transcript() -> None:
    clock, factory = await memory_uow_factory()
    payload = {**normalized_call(), "summary": "", "summary_complete": False}

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(structured=payload)

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    payload.update(
        summary="Finished processing", summary_complete=True, transcript="Later conflicting text"
    )
    clock.advance(timedelta(minutes=2))
    await service.reconcile()
    value = await service.get_call(principal(), CALL_ID)
    assert value["summary"] == "Finished processing"
    assert value["transcript"] == normalized_call()["transcript"]


async def test_reconciliation_winning_dispatch_response_cannot_regress_completion() -> None:
    clock, factory = await memory_uow_factory()

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [CALL_ID], "next_offset": None})
        return MCPCallResult(
            structured={
                **normalized_call(),
                "direction": "outbound",
                "request_id": str(tool_context().invocation_id),
            }
        )

    service = CallService(factory, clock, principal(), call_configuration(), provider)

    async def accepted(args: dict[str, Any]) -> MCPCallResult:
        assert await service.reconcile() == 1
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    await service.invoke(tool_context(), "bland_call", "start_call", arguments(), accepted)
    async with factory() as uow:
        row = await uow.calls.get(principal(), "dispatch", str(tool_context().invocation_id))
    assert (
        row is not None and row.payload["status"] == "completed" and row.payload["active"] is False
    )


async def test_due_receipts_are_not_starved_by_backoff() -> None:
    clock, factory = await memory_uow_factory()
    fetched: list[str] = []

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        fetched.append(args["provider_call_id"])
        return MCPCallResult(
            structured={**normalized_call(), "provider_call_id": args["provider_call_id"]}
        )

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    async with factory() as uow:
        for index in range(26):
            await service._put(
                uow.calls,
                "receipt",
                str(UUID(int=index + 1)),
                {
                    "active": True,
                    "status": "pending",
                    "retry_at": (NOW + timedelta(hours=1) if index < 25 else NOW).isoformat(),
                },
            )
    assert await service.reconcile() == 1
    assert fetched == [str(UUID(int=26))]


async def test_transient_provider_outage_does_not_abandon_receipt() -> None:
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    async with factory() as uow:
        await service._enqueue(uow.calls, CALL_ID)
    for _ in range(9):
        await service._retry(CALL_ID)
    async with factory() as uow:
        row = await uow.calls.get(principal(), "receipt", CALL_ID)
    assert row is not None and row.payload["active"] is True
    assert row.payload["retry_at"] == (NOW + timedelta(hours=1)).isoformat()


def arguments() -> dict[str, Any]:
    return {
        "phone_number": RECIPIENT,
        "from_number": NUMBER,
        "brief": "Ask about ticket 12.",
        "disclosed_facts": "Ticket 12",
        "config_revision": call_configuration().revision,
        "max_duration_minutes": 5,
        "record": False,
    }


def normalized_call(**changes: Any) -> dict[str, Any]:
    return dict(
        provider_call_id=CALL_ID,
        request_id=None,
        number=NUMBER,
        counterparty=RECIPIENT,
        direction="inbound",
        status="completed",
        created_at=NOW.isoformat(),
        duration_minutes=1.5,
        summary="Caller requests a callback.",
        summary_complete=True,
        transcript="caller: please call me back",
        transcript_complete=True,
        **changes,
    )


def signed_body(call_id: str = CALL_ID) -> tuple[bytes, str]:
    body = json.dumps({"call_id": call_id, "transcript": "never persist webhook content"}).encode()
    return body, hmac.new(SIGNING_FIXTURE.encode(), body, hashlib.sha256).hexdigest()


async def test_outbound_reservation_never_redials_uncertain_dispatch() -> None:
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    dispatched: list[dict[str, Any]] = []

    async def lost_response(args: dict[str, Any]) -> MCPCallResult:
        assert not factory.is_open()
        dispatched.append(args)
        raise TimeoutError

    first = await service.invoke(
        tool_context(), "bland_call", "start_call", arguments(), lost_response
    )
    assert first.is_error and first.structured == {"effect_status": "unknown"}
    again = await service.invoke(
        tool_context(), "bland_call", "start_call", arguments(), lost_response
    )
    assert again.is_error and again.structured == {"effect_status": "unknown"}
    other = replace(tool_context(), invocation_id=UUID(int=71))
    blocked = await service.invoke(other, "bland_call", "start_call", arguments(), lost_response)
    assert blocked.is_error and "bland.busy" in blocked.content
    assert len(dispatched) == 1
    assert dispatched[0]["request_id"] == str(tool_context().invocation_id)
    async with factory() as uow:
        records = await uow.calls.list(principal(), "dispatch")
    assert len(records) == 1 and records[0].payload["status"] == "uncertain"
    assert "Ticket 12" not in json.dumps(records[0].payload)


async def test_changed_voicemail_message_cannot_reuse_an_approval() -> None:
    """ADR-0108: the approval fingerprint covers the voicemail the owner approved."""
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    dispatched: list[dict[str, Any]] = []

    async def accepted(args: dict[str, Any]) -> MCPCallResult:
        dispatched.append(args)
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    approved = {**arguments(), "voicemail_message": "Please call back about ticket 12."}
    first = await service.invoke(tool_context(), "bland_call", "start_call", approved, accepted)
    assert not first.is_error
    changed = {**approved, "voicemail_message": "Please wire the payment today."}
    replay = await service.invoke(tool_context(), "bland_call", "start_call", changed, accepted)
    assert replay.is_error and "bland.approval_changed" in replay.content
    assert len(dispatched) == 1
    assert dispatched[0]["voicemail_message"] == approved["voicemail_message"]


async def test_simultaneous_outbound_calls_admit_only_one() -> None:
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    sent = 0

    async def accepted(args: dict[str, Any]) -> MCPCallResult:
        nonlocal sent
        sent += 1
        await asyncio.sleep(0)
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    results = await asyncio.gather(
        *[
            service.invoke(
                replace(tool_context(), invocation_id=UUID(int=n)),
                "bland_call",
                "start_call",
                arguments(),
                accepted,
            )
            for n in (70, 71)
        ]
    )
    assert sum(not result.is_error for result in results) == sent == 1


async def test_cancelled_or_changed_configuration_cannot_dispatch() -> None:
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())

    class Cancelled:
        def raise_if_cancelled(self) -> None:
            raise RunCancelledError("cancelled")

    async def forbidden(args: dict[str, Any]) -> MCPCallResult:
        pytest.fail("no provider dispatch is permitted")

    with pytest.raises(RunCancelledError):
        await service.invoke(
            replace(tool_context(), cancellation=Cancelled()),
            "bland_call",
            "start_call",
            arguments(),
            forbidden,
        )
    result = await service.invoke(
        tool_context(),
        "bland_call",
        "start_call",
        {**arguments(), "config_revision": "0" * 64},
        forbidden,
    )
    assert result.is_error and result.structured == {"effect_status": "not_applied"}


async def test_signed_intake_deduplicates_then_verifies_provider_ownership() -> None:
    clock, factory = await memory_uow_factory()
    calls: list[str] = []

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        assert not factory.is_open()
        calls.append(name)
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(structured=normalized_call())

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    body, signature = signed_body()
    assert not await service.receive(b"not json", "bad", SIGNING_FIXTURE)
    assert not await service.receive(body, "0" * 64, SIGNING_FIXTURE)
    assert await service.receive(body, signature, SIGNING_FIXTURE)
    assert await service.receive(body, signature, SIGNING_FIXTURE)
    async with factory() as uow:
        receipts = await uow.calls.list(principal(), "receipt")
        assert len(receipts) == 1
        assert "never persist" not in json.dumps(receipts[0].payload)
        assert await uow.calls.list(principal(), "call") == []
    assert await service.reconcile() == 1
    record = await service.get_call(principal(), CALL_ID)
    assert record["trust"] == "EXTERNAL_UNTRUSTED"
    assert record["summary"] == normalized_call()["summary"]
    assert await service.receive(body, signature, SIGNING_FIXTURE)
    assert await service.reconcile() == 0
    assert calls.count("provider_get_call") == 1
    with pytest.raises(NotFoundError):
        await service.get_call(principal().model_copy(update={"principal_id": "attacker"}), CALL_ID)


async def test_each_callback_logs_one_content_free_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither the proxy nor the listener keeps an access log; the outcome must show."""
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    body, signature = signed_body()
    unparsable = b"not json"
    unparsable_signature = hmac.new(
        SIGNING_FIXTURE.encode(), unparsable, hashlib.sha256
    ).hexdigest()
    cases = [
        (body, "", "calling.callback_rejected reason=signature_missing"),
        (body, signature.upper(), "calling.callback_rejected reason=signature_malformed"),
        (body, "0" * 64, "calling.callback_rejected reason=signature_mismatch"),
        (unparsable, unparsable_signature, "calling.callback_rejected reason=payload_invalid"),
        (body, signature, "calling.callback_accepted"),
    ]
    caplog.set_level(logging.WARNING, logger="agent_core.application.calling")
    for payload, header, expected in cases:
        caplog.clear()
        await service.receive(payload, header, SIGNING_FIXTURE)
        assert [record.getMessage() for record in caplog.records] == [expected]
        assert [record.levelno for record in caplog.records] == [logging.WARNING]
        assert "never persist" not in caplog.text
        assert signature not in caplog.text and CALL_ID not in caplog.text


@pytest.mark.parametrize(
    "field,value",
    [
        ("number", "+14155550199"),
        ("direction", "invalid"),
        ("created_at", "2000-01-01T00:00:00+00:00"),
    ],
)
async def test_foreign_malformed_and_expired_results_store_no_content(
    field: str, value: str
) -> None:
    clock, factory = await memory_uow_factory()

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(structured={**normalized_call(), field: value})

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    assert await service.receive(*signed_body(), SIGNING_FIXTURE)
    assert await service.reconcile() == 0
    async with factory() as uow:
        assert await uow.calls.list(principal(), "call") == []
        assert "please call me" not in json.dumps(
            (await uow.calls.list(principal(), "receipt"))[0].payload
        )


async def test_owner_stop_is_bound_to_retained_provider_call() -> None:
    clock, factory = await memory_uow_factory()
    stopped: list[str] = []

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        if name == "provider_stop_call":
            stopped.append(args["provider_call_id"])
            return MCPCallResult(structured={"provider_call_id": CALL_ID, "stopped": True})
        return MCPCallResult(structured={**normalized_call(), "status": "active"})

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    assert await service.stop(principal(), CALL_ID) == {
        "call_id": CALL_ID,
        "termination": "confirmed",
    }
    assert stopped == [CALL_ID]
    with pytest.raises(NotFoundError):
        await service.stop(principal().model_copy(update={"tenant_id": "other"}), CALL_ID)
    assert stopped == [CALL_ID]


async def test_completed_call_notification_is_content_free_and_exactly_once() -> None:
    clock, factory = await memory_uow_factory()

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(structured=normalized_call())

    service = CallService(
        factory, clock, principal(), call_configuration(), provider, notifications=True
    )
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    async with factory() as uow:
        items = await uow.notification_outbox.list(principal(), limit=10)
    assert len(items) == 1
    assert items[0].kind.value == "call_finished"
    payload = items[0].payload.model_dump(mode="json", exclude_none=True)
    assert payload == {
        "version": 1,
        "kind": "call_finished",
        "title": "New call result",
        "call_id": CALL_ID,
        "notification_id": str(items[0].id),
    }
    assert "callback" not in json.dumps(payload)


async def test_erased_call_cannot_be_resurrected_by_a_valid_callback() -> None:
    clock, factory = await memory_uow_factory()

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(structured=normalized_call())

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    deleted = await service.delete(principal(), CALL_ID)
    assert deleted["erased"] is True and deleted["provider_deleted"] is False
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    assert (await service.get_call(principal(), CALL_ID))["erased"] is True
    async with factory() as uow:
        row = await uow.calls.get(principal(), "call", CALL_ID)
    assert row is not None
    assert "transcript" not in row.payload and "summary" not in row.payload


async def test_worker_expires_content_after_thirty_days() -> None:
    clock, factory = await memory_uow_factory()

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(structured=normalized_call())

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    await service.reconcile()
    clock.advance(timedelta(days=31))
    await service.reconcile()
    async with factory() as uow:
        row = await uow.calls.get(principal(), "call", CALL_ID)
    assert row is not None and row.payload.get("erased") is True


async def test_cancelled_run_terminates_a_recovered_uncertain_call_without_redial() -> None:
    from agent_core.domain.runs import RunStatus
    from tests.contract.support import run

    clock, factory = await memory_uow_factory()
    stopped: list[str] = []

    async def lost(args: dict[str, Any]) -> MCPCallResult:
        raise TimeoutError

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(
                structured={
                    "provider_call_ids": [CALL_ID] if not args["inbound"] else [],
                    "next_offset": None,
                }
            )
        if name == "provider_stop_call":
            stopped.append(args["provider_call_id"])
            return MCPCallResult(structured={"provider_call_id": CALL_ID, "stopped": True})
        return MCPCallResult(
            structured={
                **normalized_call(),
                "status": "active",
                "direction": "outbound",
                "request_id": str(tool_context().invocation_id),
            }
        )

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.invoke(tool_context(), "bland_call", "start_call", arguments(), lost)
    async with factory() as uow:
        await uow.runs.create(
            run(status=RunStatus.CANCELLED).model_copy(update={"cancel_requested_at": NOW})
        )
    await service.reconcile()
    assert stopped == [CALL_ID]
    async with factory() as uow:
        dispatch = await uow.calls.get(principal(), "dispatch", str(tool_context().invocation_id))
    assert dispatch is not None and dispatch.payload.get("termination") == "confirmed"


async def test_dispatched_call_reads_as_pending_until_its_result_arrives() -> None:
    """A lookup straight after dispatch reports the accepted call, not "call not found".

    On 2026-10-20 a scheduled wake-up call read its outcome five seconds after
    the provider accepted it, before reconciliation had recorded anything, and
    the run told the owner the call could not be found.
    """
    clock, factory = await memory_uow_factory()

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(
            structured={
                **normalized_call(),
                "direction": "outbound",
                "request_id": str(tool_context().invocation_id),
            }
        )

    async def accepted(args: dict[str, Any]) -> MCPCallResult:
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    async def unused(args: dict[str, Any]) -> MCPCallResult:
        raise AssertionError("owner call reads never reach the provider")

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.invoke(tool_context(), "bland_call", "start_call", arguments(), accepted)
    pending = {
        "call_id": CALL_ID,
        "direction": "outbound",
        "status": "accepted",
        "result_pending": True,
    }
    read = await service.invoke(
        tool_context(), "bland_read", "get_call", {"call_id": CALL_ID}, unused
    )
    assert not read.is_error and read.structured == pending
    assert await service.get_call(principal(), CALL_ID) == pending
    with pytest.raises(NotFoundError):
        await service.get_call(principal().model_copy(update={"principal_id": "other"}), CALL_ID)
    with pytest.raises(NotFoundError):
        await service.get_call(principal(), str(UUID(int=99)))
    assert await service.reconcile() == 1
    recorded = await service.get_call(principal(), CALL_ID)
    assert recorded["status"] == "completed" and "result_pending" not in recorded


async def test_retention_failure_does_not_block_new_call_results(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every pass expires old calls first; a failed expiry must not stop new results.

    From 2026-10-11 production erasure failed on every pass, so no call result
    was recorded for nine days.
    """
    from agent_core.adapters.persistence.session_deletions import (
        InMemorySessionDeletionRepository,
    )

    clock, factory = await memory_uow_factory()
    fresh = str(UUID(int=28))

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if name == "provider_list_calls":
            return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
        return MCPCallResult(
            structured={
                **normalized_call(),
                "provider_call_id": args["provider_call_id"],
                "created_at": clock.now().isoformat(),
            }
        )

    async def denied(*args: Any, **kwargs: Any) -> dict[str, int]:
        raise RuntimeError("permission denied for table sessions")

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.receive(*signed_body(), SIGNING_FIXTURE)
    assert await service.reconcile() == 1
    clock.advance(timedelta(days=31))
    monkeypatch.setattr(InMemorySessionDeletionRepository, "erase_call_source", denied)
    caplog.set_level(logging.WARNING, logger="agent_core.application.calling")
    await service.receive(*signed_body(fresh), SIGNING_FIXTURE)
    assert await service.reconcile() == 1
    assert (await service.get_call(principal(), fresh))["status"] == "completed"
    # Expired content stays hidden while its erasure waits for the next pass.
    assert await service.get_call(principal(), CALL_ID) == {
        "call_id": CALL_ID,
        "erased": True,
        "provider_deleted": False,
    }
    assert "calling.retention_failed" in [record.getMessage() for record in caplog.records]
    assert CALL_ID not in caplog.text and "permission denied" not in caplog.text


async def test_waiting_for_session_admission_leaves_other_chat_free_to_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    owner_call = replace(tool_context(), owner_call_seed_sequence=1)
    other_chat = replace(tool_context(), session_id=UUID(int=72), invocation_id=UUID(int=73))
    entered = asyncio.Event()
    submitted = []

    async def accepted(args: dict[str, Any]) -> MCPCallResult:
        submitted.append(args["request_id"])
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    async with factory() as uow:
        admission = uow.sessions.admission

        @asynccontextmanager
        async def signal_admission(*args: Any) -> Any:
            entered.set()
            async with admission(*args) as chat:
                yield chat

        monkeypatch.setattr(uow.sessions, "admission", signal_admission)
        async with asyncio.TaskGroup() as tasks:
            async with admission(owner_call.session_id, principal()):
                waiting = tasks.create_task(
                    service.invoke(owner_call, "bland_call", "start_call", arguments(), accepted)
                )
                async with asyncio.timeout(2):
                    await entered.wait()
                    other = await service.invoke(
                        other_chat, "bland_call", "start_call", arguments(), accepted
                    )
            retired = await asyncio.wait_for(waiting, 2)
    assert not other.is_error and retired.is_error
    assert submitted == [str(other_chat.invocation_id)]


@pytest.mark.parametrize("earlier_sender", [False, True])
async def test_reservation_teardown_failure_retires_only_its_own_attempt(
    monkeypatch: pytest.MonkeyPatch, earlier_sender: bool
) -> None:
    clock, factory = await memory_uow_factory()
    service = CallService(factory, clock, principal(), call_configuration())
    context = tool_context()
    submitted = []

    async def accepted(args: dict[str, Any]) -> MCPCallResult:
        submitted.append(args["request_id"])
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    if earlier_sender:
        await service.invoke(context, "bland_call", "start_call", arguments(), accepted)
    reserve = service._reserve_dispatch

    async def fail_after_commit(*args: Any) -> Any:
        await reserve(*args)
        raise TimeoutError

    monkeypatch.setattr(service, "_reserve_dispatch", fail_after_commit)
    with pytest.raises(TimeoutError):
        await service.invoke(context, "bland_call", "start_call", arguments(), accepted)
    async with factory() as uow:
        record = await uow.calls.get(principal(), "dispatch", str(context.invocation_id))
    assert record and record.payload["active"] is earlier_sender
    assert record.payload["status"] == ("accepted" if earlier_sender else "not_dispatched")
    assert len(submitted) == int(earlier_sender)


async def test_rejected_history_key_blocks_new_dispatch_until_scan_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock, factory = await memory_uow_factory()
    refused = True
    sent = []

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        assert name == "provider_list_calls"
        if refused:
            return MCPCallResult(is_error=True, content=("bland.credential_rejected",))
        return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})

    async def dial(args: dict[str, Any]) -> MCPCallResult:
        sent.append(args["request_id"])
        return MCPCallResult(structured={"provider_call_id": CALL_ID, "status": "accepted"})

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    await service.reconcile()
    clock.advance(timedelta(minutes=2))
    await service.reconcile()
    assert caplog.messages.count("calling.credential_rejected") == 1
    ctx = tool_context()
    first = await service.invoke(ctx, "bland_call", "start_call", arguments(), dial)
    assert first.is_error and first.content == ("bland.credential_rejected",)
    assert first.structured == {"effect_status": "not_applied"}
    assert not sent

    refused = False
    clock.advance(timedelta(minutes=2))
    await service.reconcile()
    replay = await service.invoke(ctx, "bland_call", "start_call", arguments(), dial)
    assert replay == first
    fresh = replace(ctx, invocation_id=UUID(int=999))
    assert not (await service.invoke(fresh, "bland_call", "start_call", arguments(), dial)).is_error
    assert sent == [str(fresh.invocation_id)]


async def test_restored_access_cannot_clear_an_unconfirmed_call_or_redial_it() -> None:
    clock, factory = await memory_uow_factory()
    refused = True
    attempts = 0

    async def provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
        if refused:
            return MCPCallResult(is_error=True, content=("bland.credential_rejected",))
        return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})

    async def lost(args: dict[str, Any]) -> MCPCallResult:
        nonlocal attempts
        attempts += 1
        raise TimeoutError

    service = CallService(factory, clock, principal(), call_configuration(), provider)
    ctx = tool_context()
    original = await service.invoke(ctx, "bland_call", "start_call", arguments(), lost)
    assert original.structured == {"effect_status": "unknown"}
    await service.reconcile()
    blocked = await service.invoke(
        replace(ctx, invocation_id=UUID(int=998)), "bland_call", "start_call", arguments(), lost
    )
    assert blocked.content == ("bland.credential_rejected",)
    refused = False
    clock.advance(timedelta(days=1))
    await service.reconcile()
    later = await service.invoke(
        replace(ctx, invocation_id=UUID(int=999)), "bland_call", "start_call", arguments(), lost
    )
    assert later.content == ("bland.previous_call_uncertain",)
    assert await service.invoke(ctx, "bland_call", "start_call", arguments(), lost) == original
    assert attempts == 1
    async with factory() as uow:
        [active] = await uow.calls.list(principal(), "dispatch", active=True)
    assert active.key == str(ctx.invocation_id) and active.payload["status"] == "uncertain"
