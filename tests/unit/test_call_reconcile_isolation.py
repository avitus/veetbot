"""One faulty step of call reconciliation must not hold back the rest of the pass.

docs/plan/bland-calling.md: each pass expires calls before it reads receipts,
a failed expiry never holds back new results, and receipts back off on their
own so a due receipt is never starved.
"""

import logging
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.persistence.calls import InMemoryCallStore
from agent_core.application.call_worker import CallWorker
from agent_core.application.calling import CallService
from agent_core.domain.mcp import MCPCallResult
from tests.contract.support import NOW, memory_uow_factory, principal
from tests.contract.test_bland_client_contract import NUMBER, RECIPIENT
from tests.gates.test_call_m27 import call_configuration

FIRST = str(UUID(int=1))
SECOND = str(UUID(int=2))


def _call(call_id: str) -> dict[str, Any]:
    return {
        "provider_call_id": call_id,
        "request_id": None,
        "number": NUMBER,
        "counterparty": RECIPIENT,
        "direction": "inbound",
        "status": "completed",
        "created_at": NOW.isoformat(),
        "duration_minutes": 1.5,
        "summary": "Caller requests a callback.",
        "summary_complete": True,
        "transcript": "caller: please call me back",
        "transcript_complete": True,
    }


async def _provider(server: str, name: str, args: dict[str, Any]) -> MCPCallResult:
    if name == "provider_list_calls":
        return MCPCallResult(structured={"provider_call_ids": [], "next_offset": None})
    return MCPCallResult(structured=_call(args["provider_call_id"]))


async def _service_with_receipts(*keys: str) -> tuple[CallService, Any]:
    _clock, factory = await memory_uow_factory()
    service = CallService(factory, _clock, principal(), call_configuration(), _provider)
    async with factory() as uow:
        for key in keys:
            await service._enqueue(uow.calls, key)
    return service, factory


def _error_classes(caplog: pytest.LogCaptureFixture, code: str) -> list[object]:
    """The error class each record of this fixed code names for the operator."""
    return [
        getattr(record, "error_class", None)
        for record in caplog.records
        if record.getMessage() == code
    ]


async def test_a_failed_expiry_scan_does_not_hold_back_new_results(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The expiry's own page read can fail, not only the erasure of one call."""
    service, _factory = await _service_with_receipts(FIRST)
    original = InMemoryCallStore.list

    async def unreadable_calls(self: Any, owner: Any, kind: str, **page: Any) -> Any:
        if kind == "call":
            raise RuntimeError("permission denied for table call_records")
        return await original(self, owner, kind, **page)

    monkeypatch.setattr(InMemoryCallStore, "list", unreadable_calls)
    caplog.set_level(logging.WARNING, logger="agent_core.application.calling")

    assert await service.reconcile() == 1

    assert (await service.get_call(principal(), FIRST))["status"] == "completed"
    assert _error_classes(caplog, "calling.retention_failed") == ["RuntimeError"]
    assert "permission denied" not in caplog.text


async def test_a_receipt_that_cannot_be_recorded_backs_off_alone(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The faulty receipt is first in every page, so it must not stop the ones behind it."""
    service, factory = await _service_with_receipts(FIRST, SECOND)
    original = InMemoryCallStore.put

    async def refuse_first(self: Any, record: Any, *, expected_revision: int) -> Any:
        if record.kind == "call" and record.key == FIRST:
            raise RuntimeError("could not serialize caller: please call me back")
        return await original(self, record, expected_revision=expected_revision)

    monkeypatch.setattr(InMemoryCallStore, "put", refuse_first)
    caplog.set_level(logging.WARNING, logger="agent_core.application.calling")

    assert await service.reconcile() == 1

    assert (await service.get_call(principal(), SECOND))["status"] == "completed"
    async with factory() as uow:
        stuck = await uow.calls.get(principal(), "receipt", FIRST)
        recorded = await uow.calls.get(principal(), "receipt", SECOND)
    assert recorded is not None and recorded.payload["status"] == "received"
    # The faulty receipt stays active and waits, as it does after a provider failure.
    assert stuck is not None and stuck.payload["active"] is True
    assert stuck.payload["attempts"] == 1
    assert stuck.payload["retry_at"] == (NOW + timedelta(seconds=120)).isoformat()
    assert _error_classes(caplog, "calling.receipt_failed") == ["RuntimeError"]
    # Exceptions can quote call content; the log carries only the fixed code and the class.
    assert "please call me back" not in caplog.text and FIRST not in caplog.text


async def test_a_receipt_that_cannot_back_off_still_leaves_the_pass_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _factory = await _service_with_receipts(FIRST, SECOND)
    original = InMemoryCallStore.put

    async def refuse_first(self: Any, record: Any, *, expected_revision: int) -> Any:
        if record.key == FIRST:
            raise RuntimeError("row is unwritable")
        return await original(self, record, expected_revision=expected_revision)

    monkeypatch.setattr(InMemoryCallStore, "put", refuse_first)

    assert await service.reconcile() == 1
    assert (await service.get_call(principal(), SECOND))["status"] == "completed"


async def test_one_erasure_that_fails_names_its_error_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from agent_core.adapters.persistence.session_deletions import (
        InMemorySessionDeletionRepository,
    )

    service, _factory = await _service_with_receipts(FIRST)
    assert await service.reconcile() == 1
    clock = service.clock
    assert isinstance(clock, FixedClock)
    clock.advance(timedelta(days=31))

    async def denied(*args: Any, **kwargs: Any) -> dict[str, int]:
        raise PermissionError("permission denied for table sessions")

    monkeypatch.setattr(InMemorySessionDeletionRepository, "erase_call_source", denied)
    caplog.set_level(logging.WARNING, logger="agent_core.application.calling")

    await service.reconcile()

    assert _error_classes(caplog, "calling.retention_failed") == ["PermissionError"]
    assert "permission denied" not in caplog.text


async def test_the_worker_names_the_error_class_of_a_failed_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fixed code alone left a nine-day outage without a cause in the log."""

    class FailingService:
        async def reconcile(self) -> int:
            worker.stop()
            raise ConnectionError("caller said: please call me back")

    worker = CallWorker(FailingService())  # type: ignore[arg-type]
    caplog.set_level(logging.WARNING, logger="agent_core.application.call_worker")

    await worker.run_forever()

    assert _error_classes(caplog, "calling.reconciliation_failed") == ["ConnectionError"]
    assert "please call me back" not in caplog.text
