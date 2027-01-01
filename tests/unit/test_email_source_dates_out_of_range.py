"""A provider message date that is no instant forms no source and stops nothing.

email-experience.md, the semantic source contract: a receipt the service cannot
check "is rejected like a missing event: that passage forms nothing and the
task continues". The Gmail server bounds `internal_date` to twenty digits of
milliseconds, far more than a calendar holds, and `datetime.fromtimestamp`
reports a count it cannot represent three ways: `ValueError` past year 9999,
`OSError` where the C calendar overflows, and `OverflowError` past the
platform's time type. Only the first was treated as invalid evidence; the
others escaped the registration and ended the mailbox task.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.runtime.email_tasks import _TaskIO

NOW = datetime(2026, 9, 14, tzinfo=UTC)
SENT = int(datetime(2026, 9, 13, tzinfo=UTC).timestamp() * 1000)
# Past year 9999; past the C calendar; past the platform time type; not a number at all.
NOT_INSTANTS: tuple[object, ...] = (
    300_000_000_000_000,
    "9" * 20,
    "-" + "9" * 20,
    "9" * 23,
    None,
    [],
    "soon",
)
KINDS = ("refresh", "catch_up")


def _io(kind: str) -> tuple[_TaskIO, AsyncMock]:
    register = AsyncMock()
    io = _TaskIO.__new__(_TaskIO)
    vars(io).update(
        task=SimpleNamespace(kind=kind),
        context=SimpleNamespace(
            run=SimpleNamespace(session_id=UUID(int=1)), lease=None, clock=FixedClock(NOW)
        ),
        semantics=SimpleNamespace(register_source=register),
    )
    return io, register


def _message(internal_date: object) -> dict[str, Any]:
    return {
        "id": "m1",
        "from": "Colleague <colleague@example.test>",
        "internal_date": internal_date,
        "body": "Please approve the board materials.",
        "body_complete": True,
        "body_available": True,
        "headers_complete": True,
    }


def _page(internal_date: object) -> dict[str, Any]:
    return {
        "thread_id": "t1",
        "source_event_sequence": 1,
        "source_tool_name": "mcp.gmail_read.get_thread_page",
        "messages": [_message(internal_date)],
    }


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("internal_date", NOT_INSTANTS)
async def test_a_page_message_with_no_instant_registers_nothing(
    kind: str, internal_date: object
) -> None:
    io, register = _io(kind)

    await _TaskIO._register_sources(io, "work", _page(internal_date))

    register.assert_not_awaited()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("internal_date", NOT_INSTANTS)
async def test_a_body_passage_with_no_instant_registers_nothing(
    kind: str, internal_date: object
) -> None:
    io, register = _io(kind)
    header = {
        **_message(internal_date),
        "_header_session_id": str(UUID(int=1)),
        "_header_event_sequence": 1,
    }
    body = {
        "body": "the rest of the message",
        "offset": 65536,
        "source_event_sequence": 2,
        "source_tool_name": "mcp.gmail_read.get_message_body",
    }

    await _TaskIO._register_body(io, "work", "t1", header, body)

    register.assert_not_awaited()


@pytest.mark.parametrize("internal_date", NOT_INSTANTS)
def test_a_message_with_no_instant_is_not_recent(internal_date: object) -> None:
    io, _ = _io("refresh")

    assert _TaskIO._recent(io, _message(internal_date)) is False


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("internal_date", [SENT, str(SENT)])
async def test_a_dated_message_still_registers_its_source(kind: str, internal_date: object) -> None:
    io, register = _io(kind)

    await _TaskIO._register_sources(io, "work", _page(internal_date))

    register.assert_awaited_once()
    assert register.await_args is not None
    assert register.await_args.args[0].sent_at == datetime(2026, 9, 13, tzinfo=UTC)
    assert _TaskIO._recent(io, _message(internal_date)) is True


async def test_a_fault_registering_a_dated_source_is_not_mistaken_for_a_bad_date() -> None:
    io, register = _io("catch_up")
    register.side_effect = ConnectionResetError("database connection lost")

    with pytest.raises(ConnectionResetError):
        await _TaskIO._register_sources(io, "work", _page(SENT))
