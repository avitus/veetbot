"""Telegram transport boundaries: malformed updates, closed failures and the poll lock.

The Milestone 14, inbound surfaces, gates cover the happy path and the token
leak corpus. These cases pin the refusals around them as
``docs/plan/inbound-surfaces.md`` states them: an update is read only when
every identifier is a real one, every transport failure becomes one closed
``surface.*`` code, no redirect is followed, and a worker that does not hold
the poll lock never polls.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from agent_core.adapters.telegram import (
    InMemoryTelegramPollLock,
    TelegramBotTransport,
    TelegramPoller,
    TelegramTransportError,
    normalized_telegram_update,
)
from agent_core.domain.devices import PushProvider, PushTarget
from agent_core.domain.notifications import DeliveryOutcome, PushMessage
from agent_core.domain.surfaces import (
    SurfaceChatKind,
    SurfaceInboundMessage,
    SurfaceMessageKind,
    SurfaceTransportOutcome,
    SurfaceUnreadableUpdate,
)
from tests.contract.test_notification_outbox_contract import new_notification

NOW = datetime(2026, 9, 12, 8, 0, tzinfo=UTC)
SURFACE_ID = UUID("00000000-0000-4000-8000-000000001491")
# Assembled at run time so no scanner reads a bot token in this file.
TOKEN = "123456789:" + "telegram-unit-token-value"

type Handler = Callable[[httpx.Request], httpx.Response]


def _message(**overrides: object) -> dict[str, object]:
    message: dict[str, object] = {
        "message_id": 9,
        "date": int(NOW.timestamp()),
        "chat": {"id": 12345, "type": "private"},
        "from": {"id": 12345, "first_name": "Avi"},
        "text": "Hello Veetbot",
    }
    message.update(overrides)
    return message


def _update(update_id: object = 41, **overrides: object) -> dict[str, object]:
    return {"update_id": update_id, "message": _message(**overrides)}


def _read(update: object) -> SurfaceInboundMessage:
    return normalized_telegram_update(update, surface_id=SURFACE_ID)


@asynccontextmanager
async def _transport(handler: Handler, **options: Any) -> AsyncIterator[TelegramBotTransport]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        yield TelegramBotTransport(token=SecretStr(TOKEN), client=client, **options)
    finally:
        await client.aclose()


def _answering(status: int = 200, **response: Any) -> tuple[Handler, list[httpx.Request]]:
    """Answer every request alike and record each one sent."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, **response)

    return handler, requests


def _ok(result: object) -> dict[str, object]:
    return {"ok": True, "result": result}


async def _refused(call: Awaitable[object]) -> str:
    """The closed code a transport call is refused with."""
    with pytest.raises(TelegramTransportError) as raised:
        await call
    return raised.value.reason_code


# --- reading one update -------------------------------------------------------


@pytest.mark.parametrize("text", [None, "", "   \n", 7, ["photo"]])
def test_a_message_without_readable_text_is_media_and_carries_no_text(text: object) -> None:
    message = _read(_update(text=text))

    assert message.message_kind is SurfaceMessageKind.MEDIA
    assert message.text is None


def test_text_is_kept_exactly_as_sent() -> None:
    assert _read(_update(text="  keep my spacing \n")).text == "  keep my spacing \n"


@pytest.mark.parametrize(
    ("sender", "label"),
    [
        ({"id": 7, "first_name": " Avi ", "last_name": " Vee "}, "Avi Vee"),
        ({"id": 7, "first_name": "  ", "last_name": "Vee"}, "Vee"),
        # A sender with no name is labelled by the handle instead.
        ({"id": 7, "username": " owner "}, "owner"),
        ({"id": 7, "first_name": 12, "username": "owner"}, "owner"),
        ({"id": 7}, None),
        ({"id": 7, "username": "   "}, None),
        ({"id": 7, "first_name": "x" * 300}, "x" * 255),
    ],
)
def test_the_sender_label_comes_from_the_name_then_the_handle(
    sender: dict[str, object], label: str | None
) -> None:
    assert _read(_update(**{"from": sender})).sender_label == label


@pytest.mark.parametrize(
    ("chat_type", "kind"),
    [
        ("private", SurfaceChatKind.DIRECT),
        ("group", SurfaceChatKind.GROUP),
        ("supergroup", SurfaceChatKind.GROUP),
        ("channel", SurfaceChatKind.GROUP),
        # Only the exact private type is a direct chat; anything new is not.
        ("Private", SurfaceChatKind.GROUP),
    ],
)
def test_only_a_private_chat_is_direct(chat_type: str, kind: SurfaceChatKind) -> None:
    message = _read(_update(chat={"id": -100123, "type": chat_type}))

    assert message.chat_kind is kind
    assert message.chat_ref == "-100123"


@pytest.mark.parametrize(
    ("update", "reason"),
    [
        (None, "update is invalid"),
        ([_update()], "update is invalid"),
        (_update(update_id=-1), "update identifier is invalid"),
        (_update(update_id="41"), "update identifier is invalid"),
        # A boolean is an integer to Python, and never an identifier.
        (_update(update_id=True), "update identifier is invalid"),
        ({"update_id": 41}, "message is invalid"),
        ({"update_id": 41, "message": "text"}, "message is invalid"),
        (_update(chat=None), "sender identity is invalid"),
        (_update(**{"from": "12345"}), "sender identity is invalid"),
        (_update(chat={"id": True, "type": "private"}), "message identity is invalid"),
        (_update(chat={"id": "12345", "type": "private"}), "message identity is invalid"),
        (_update(chat={"id": 12345}), "message identity is invalid"),
        (_update(**{"from": {"id": False}}), "message identity is invalid"),
        (_update(**{"from": {"id": 1.5}}), "message identity is invalid"),
        (_update(date=True), "message identity is invalid"),
        (_update(date="1757664000"), "message identity is invalid"),
        (_update(date=None), "message identity is invalid"),
        (_update(date=10**20), "message timestamp is invalid"),
        (_update(date=-(10**20)), "message timestamp is invalid"),
    ],
)
def test_an_update_with_a_malformed_identity_is_not_read(update: object, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        _read(update)


# --- the transport's own refusals ---------------------------------------------


@pytest.mark.parametrize("token", ["", "123/456", "123 456", "123\n456", "../bot"])
def test_a_token_that_could_leave_its_path_segment_is_refused(token: str) -> None:
    """The token is one segment of the request path, so it can never redirect a call."""
    with pytest.raises(ValueError, match="bot token is invalid"):
        TelegramBotTransport(token=SecretStr(token))


@pytest.mark.parametrize("bound", [0, -1])
def test_a_response_bound_must_be_positive(bound: int) -> None:
    with pytest.raises(ValueError, match="response bound must be positive"):
        TelegramBotTransport(token=SecretStr(TOKEN), max_response_bytes=bound)


@pytest.mark.parametrize(
    ("offset", "timeout_seconds"),
    [(-1, 30), (0, 0), (0, -5), (0, 51)],
)
async def test_poll_bounds_are_checked_before_any_request(
    offset: int, timeout_seconds: int
) -> None:
    handler, requests = _answering(json=_ok([]))
    async with _transport(handler) as transport:
        with pytest.raises(ValueError, match="poll bounds are invalid"):
            await transport.get_updates(
                surface_id=SURFACE_ID, offset=offset, timeout_seconds=timeout_seconds
            )

    assert requests == []


@pytest.mark.parametrize(("chat_ref", "text"), [("", "Hello"), ("1" * 256, "Hello"), ("12345", "")])
async def test_an_empty_or_oversized_outbound_message_is_never_sent(
    chat_ref: str, text: str
) -> None:
    handler, requests = _answering(json=_ok({"message_id": 1}))
    async with _transport(handler) as transport:
        with pytest.raises(ValueError, match="outbound message is invalid"):
            await transport.send_text(chat_ref, text)

    assert requests == []


# --- provider answers ---------------------------------------------------------

_UNAVAILABLE = "surface.transport_unavailable"
_REJECTED = "surface.transport_rejected"
_INVALID = "surface.transport_invalid_response"

_ANSWERS: list[tuple[int, dict[str, Any], str]] = [
    # Throttling and provider outages are the only failures worth another try.
    (429, {"json": {"ok": False, "description": "Too Many Requests"}}, _UNAVAILABLE),
    (500, {"text": "provider body"}, _UNAVAILABLE),
    (502, {"text": "<html>bad gateway</html>"}, _UNAVAILABLE),
    # A success status with a body that is not JSON came from something in between.
    (200, {"text": "<html>captive portal</html>"}, _UNAVAILABLE),
    (400, {"json": {"ok": False, "description": "Bad Request: chat not found"}}, _REJECTED),
    (401, {"json": {"ok": False, "description": "Unauthorized"}}, _REJECTED),
    (403, {"json": {"ok": False, "description": "Forbidden: bot was blocked"}}, _REJECTED),
    (404, {"text": "Not Found"}, _REJECTED),
    (302, {"headers": {"location": "https://elsewhere.example.test/bot"}}, _REJECTED),
    (200, {"json": {"ok": False, "result": {"message_id": 1}}}, _INVALID),
    (200, {"json": {"ok": "true", "result": {"message_id": 1}}}, _INVALID),
    (200, {"json": [{"ok": True}]}, _INVALID),
    (200, {"json": "ok"}, _INVALID),
]


@pytest.mark.parametrize(("status", "response", "reason"), _ANSWERS)
async def test_every_failed_send_becomes_one_closed_code_and_only_outages_retry(
    status: int, response: dict[str, Any], reason: str
) -> None:
    handler, requests = _answering(status, **response)
    async with _transport(handler) as transport:
        result = await transport.send_text("12345", "Hello")

    assert result.reason_code == reason
    assert result.outcome is (
        SurfaceTransportOutcome.RETRY
        if reason == _UNAVAILABLE
        else SurfaceTransportOutcome.REJECTED
    )
    assert result.external_message_id is None
    # One request to the fixed origin: a redirect is an answer, never a destination.
    assert [request.url.host for request in requests] == ["api.telegram.org"]


@pytest.mark.parametrize(("status", "response", "reason"), _ANSWERS)
async def test_a_failed_poll_raises_the_same_closed_code_with_no_cause(
    status: int, response: dict[str, Any], reason: str
) -> None:
    handler, _requests = _answering(status, **response)
    async with _transport(handler) as transport:
        with pytest.raises(TelegramTransportError) as raised:
            await transport.get_updates(surface_id=SURFACE_ID, offset=0, timeout_seconds=30)

    assert raised.value.reason_code == reason
    assert str(raised.value) == reason
    assert raised.value.__cause__ is None


async def test_a_response_past_its_bound_is_refused() -> None:
    handler, _requests = _answering(json=_ok({"message_id": 1, "padding": "x" * 64}))
    async with _transport(handler, max_response_bytes=32) as transport:
        result = await transport.send_text("12345", "Hello")
        refusal = await _refused(transport.delete_webhook())

    assert result.outcome is SurfaceTransportOutcome.REJECTED
    assert result.reason_code == refusal == "surface.response_too_large"


@pytest.mark.parametrize("result", [None, "true", 1, {"ok": True}])
async def test_a_webhook_removal_that_does_not_answer_a_boolean_is_invalid(
    result: object,
) -> None:
    handler, _requests = _answering(json=_ok(result))
    async with _transport(handler) as transport:
        assert await _refused(transport.delete_webhook()) == _INVALID


@pytest.mark.parametrize("result", [None, {"update_id": 41}, "updates", 3])
async def test_a_poll_that_does_not_answer_a_list_is_invalid(result: object) -> None:
    handler, _requests = _answering(json=_ok(result))
    async with _transport(handler) as transport:
        refusal = await _refused(
            transport.get_updates(surface_id=SURFACE_ID, offset=0, timeout_seconds=30)
        )

    assert refusal == _INVALID


@pytest.mark.parametrize(
    "unidentified",
    [
        {"message": _message()},
        {"update_id": "43", "message": _message()},
        {"update_id": -1, "message": _message()},
        {"update_id": True, "message": _message()},
        "not an update",
    ],
)
async def test_an_update_with_no_identifier_fails_its_whole_batch(unidentified: object) -> None:
    """Nothing can receipt it or skip it, so no later update may be taken past it."""
    handler, _requests = _answering(json=_ok([_update(41), unidentified, _update(44)]))
    async with _transport(handler) as transport:
        refusal = await _refused(
            transport.get_updates(surface_id=SURFACE_ID, offset=41, timeout_seconds=30)
        )

    assert refusal == _INVALID


async def test_a_poll_asks_only_for_messages_and_receipts_what_it_cannot_read() -> None:
    handler, requests = _answering(
        json=_ok([_update(41), _update(42, date=10**20), _update(43, text=None)])
    )
    async with _transport(handler) as transport:
        updates = await transport.get_updates(surface_id=SURFACE_ID, offset=41, timeout_seconds=50)

    [request] = requests
    assert request.method == "GET"
    assert request.url.path.endswith("/getUpdates")
    assert json.loads(request.url.params["allowed_updates"]) == ["message"]
    assert [type(update) for update in updates] == [
        SurfaceInboundMessage,
        # Identified but unreadable: receipted by identity so the offset passes it.
        SurfaceUnreadableUpdate,
        SurfaceInboundMessage,
    ]
    assert [update.external_update_id for update in updates] == ["41", "42", "43"]
    assert all(update.surface_id == SURFACE_ID for update in updates)


@pytest.mark.parametrize(
    ("result", "message_id"),
    [
        ({"message_id": 77}, "77"),
        ({"message_id": "77"}, None),
        ({}, None),
        (True, None),
    ],
)
async def test_a_delivered_send_reports_the_providers_message_identifier(
    result: object, message_id: str | None
) -> None:
    handler, requests = _answering(json=_ok(result))
    async with _transport(handler) as transport:
        sent = await transport.send_text("12345", "Hello")

    assert sent.outcome is SurfaceTransportOutcome.DELIVERED
    assert sent.external_message_id == message_id
    assert sent.reason_code is None
    [request] = requests
    assert request.method == "POST"
    assert request.url.path.endswith("/sendMessage")
    assert json.loads(request.content) == {"chat_id": "12345", "text": "Hello"}


def _push() -> tuple[PushTarget, PushMessage]:
    notification = new_notification()
    target = PushTarget(
        device_id=UUID(int=7), provider=PushProvider.TELEGRAM, token=SecretStr("12345")
    )
    message = PushMessage(
        notification_id=notification.id,
        dedupe_key=notification.dedupe_key,
        payload=notification.payload,
        priority=notification.priority,
    )
    return target, message


async def test_a_pushed_notification_is_one_fixed_sentence_to_the_paired_chat() -> None:
    """The chat learns that something happened, and nothing of what it was."""
    handler, requests = _answering(json=_ok({"message_id": 77}))
    target, message = _push()
    async with _transport(handler) as transport:
        outcome = await transport.deliver(target, message)

    assert outcome.outcome is DeliveryOutcome.DELIVERED
    assert outcome.provider_id == "77"
    assert outcome.provider_reason is None
    [request] = requests
    assert json.loads(request.content) == {
        "chat_id": "12345",
        "text": "Veetbot has an update available.",
    }
    assert message.payload.title not in request.content.decode()


@pytest.mark.parametrize(
    ("status", "delivery", "reason"),
    [
        (503, DeliveryOutcome.RETRY, _UNAVAILABLE),
        (429, DeliveryOutcome.RETRY, _UNAVAILABLE),
        (403, DeliveryOutcome.REJECTED, _REJECTED),
    ],
)
async def test_a_failed_push_keeps_the_closed_reason_for_the_dispatcher(
    status: int, delivery: DeliveryOutcome, reason: str
) -> None:
    handler, _requests = _answering(status, text="provider body")
    target, message = _push()
    async with _transport(handler) as transport:
        outcome = await transport.deliver(target, message)

    assert outcome.outcome is delivery
    assert outcome.provider_reason == reason
    assert outcome.provider_id is None


# --- the poller ---------------------------------------------------------------


class _ScriptedPolls:
    """A scripted polling transport that records what the poller asked of it."""

    def __init__(self, *batches: tuple[Any, ...], webhook_removed: bool = True) -> None:
        self.batches = list(batches)
        self.webhook_removed = webhook_removed
        self.webhook_removals = 0
        self.offsets: list[int] = []

    async def delete_webhook(self) -> bool:
        self.webhook_removals += 1
        return self.webhook_removed

    async def get_updates(
        self, *, surface_id: UUID, offset: int, timeout_seconds: int
    ) -> tuple[Any, ...]:
        del surface_id, timeout_seconds
        self.offsets.append(offset)
        return self.batches.pop(0) if self.batches else ()


class _HeldElsewhere:
    async def acquire(self) -> bool:
        return False

    async def release(self) -> None:
        return None


def _poller(transport: Any, **options: Any) -> tuple[TelegramPoller, list[str]]:
    taken: list[str] = []

    async def latest() -> int | None:
        return None

    async def take(update: Any) -> None:
        taken.append(update.external_update_id)

    values: dict[str, Any] = {
        "surface_id": SURFACE_ID,
        "transport": transport,
        "latest_committed_update_id": latest,
        "ingest": take,
        "record_unreadable": take,
        "poll_lock": InMemoryTelegramPollLock(),
        "timeout_seconds": 30,
        "fallback_poll_seconds": 0.001,
    }
    values.update(options)
    return TelegramPoller(**values), taken


@pytest.mark.parametrize(
    "limits",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": 51},
        {"fallback_poll_seconds": 0},
        {"fallback_poll_seconds": -1.0},
    ],
)
def test_a_poller_needs_a_bounded_long_poll_and_a_positive_fallback(
    limits: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="poll limits are invalid"):
        _poller(_ScriptedPolls(), **limits)


async def test_a_worker_without_the_poll_lock_never_polls() -> None:
    """Telegram rejects concurrent long polls on one bot, so the second worker waits."""
    transport = _ScriptedPolls((_read(_update(41)),))
    poller, taken = _poller(transport, poll_lock=_HeldElsewhere())

    assert await poller.run_once() == 0

    assert transport.webhook_removals == 0
    assert transport.offsets == []
    assert taken == []


async def test_a_webhook_that_could_not_be_removed_stops_the_poll_until_it_is() -> None:
    transport = _ScriptedPolls((_read(_update(41)),), webhook_removed=False)
    poller, taken = _poller(transport)

    assert await _refused(poller.run_once()) == _REJECTED
    assert transport.offsets == []

    # Startup is retried, and once it succeeds it is not repeated.
    transport.webhook_removed = True
    assert await poller.run_once() == 1
    assert await poller.run_once() == 0

    assert transport.webhook_removals == 2
    assert taken == ["41"]


async def test_a_stop_during_a_batch_leaves_the_rest_for_the_next_poll() -> None:
    """Offsets come only from committed receipts, so what is left is fetched again."""
    transport = _ScriptedPolls((_read(_update(41)), _read(_update(42)), _read(_update(43))))
    taken: list[str] = []

    async def take_then_stop(update: SurfaceInboundMessage) -> None:
        taken.append(update.external_update_id)
        poller.stop()

    poller, _unused = _poller(transport, ingest=take_then_stop)

    assert await poller.run_once() == 3

    assert taken == ["41"]


async def test_an_idle_or_failing_loop_waits_and_polls_again_until_stopped() -> None:
    polls = 0

    class Flaky(_ScriptedPolls):
        async def get_updates(
            self, *, surface_id: UUID, offset: int, timeout_seconds: int
        ) -> tuple[Any, ...]:
            nonlocal polls
            polls += 1
            if polls == 1:
                raise TelegramTransportError(_UNAVAILABLE)
            if polls == 3:
                poller.stop()
            return await super().get_updates(
                surface_id=surface_id, offset=offset, timeout_seconds=timeout_seconds
            )

    poller, _taken = _poller(Flaky())

    await asyncio.wait_for(poller.run_forever(), 5)

    # One failure and one empty poll were each followed by another attempt.
    assert polls == 3


async def test_cancelling_the_loop_ends_it_instead_of_being_logged_as_a_failure() -> None:
    polling = asyncio.Event()

    class Waiting(_ScriptedPolls):
        async def get_updates(
            self, *, surface_id: UUID, offset: int, timeout_seconds: int
        ) -> tuple[Any, ...]:
            polling.set()
            await asyncio.Event().wait()
            raise AssertionError("the long poll is never answered")

    poller, _taken = _poller(Waiting())
    task = asyncio.create_task(poller.run_forever())
    await asyncio.wait_for(polling.wait(), 5)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
