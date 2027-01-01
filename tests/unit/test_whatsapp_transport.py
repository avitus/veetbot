"""WhatsApp webhook and Cloud transport boundaries around the Milestone 25 gates.

The Milestone 25, WhatsApp business, gates cover the signature, the handshake,
the body bound and the delivered path. These cases pin the shapes around them
(``docs/plan/whatsapp-surface.md``): a signed delivery that holds nothing for
this number is acknowledged so Meta stops retrying it, a malformed one is
refused whole, every provider answer becomes one closed ``surface.*`` code,
and only the approved template leaves outside the twenty-four-hour window.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from agent_core.adapters.whatsapp import (
    WHATSAPP_FREEFORM_WINDOW,
    WhatsAppCloudTransport,
    WhatsAppDeliveryService,
    create_whatsapp_webhook_app,
)
from agent_core.domain.devices import PushProvider
from agent_core.domain.surfaces import (
    SurfaceChatKind,
    SurfaceInboundMessage,
    SurfaceMessageKind,
    SurfaceTransportOutcome,
    SurfaceTransportResult,
)

NOW = datetime(2026, 9, 10, 22, 0, tzinfo=UTC)
SURFACE_ID = UUID("00000000-0000-4000-8000-000000002501")
SIGNING_KEY = "unit-signing-key"
HANDSHAKE_VALUE = "unit-handshake-value"
BEARER = "unit-bearer-value"
SENDER = "15550002222"

type Handler = Callable[[httpx.Request], httpx.Response]


def _message(message_id: str = "wamid.1", /, **content: object) -> dict[str, object]:
    message: dict[str, object] = {
        "from": SENDER,
        "id": message_id,
        "timestamp": "1789077600",
        "type": "text",
        "text": {"body": "Hello Veetbot"},
    }
    message.update(content)
    return message


def _change(messages: object, **value: object) -> dict[str, object]:
    return {
        "field": "messages",
        "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": "phone-1"},
            "messages": messages,
            **value,
        },
    }


def _delivery(*changes: object) -> dict[str, object]:
    return {"object": "whatsapp_business_account", "entry": [{"changes": list(changes)}]}


async def _post_signed(document: object) -> tuple[int, list[SurfaceInboundMessage]]:
    received: list[SurfaceInboundMessage] = []
    app = create_whatsapp_webhook_app(
        surface_id=SURFACE_ID,
        phone_number_id="phone-1",
        app_secret=SecretStr(SIGNING_KEY),
        verify_token=SecretStr(HANDSHAKE_VALUE),
        ingest=received.append,
    )
    body = json.dumps(document).encode()
    signature = "sha256=" + hmac.new(SIGNING_KEY.encode(), body, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://surface.test"
    ) as client:
        response = await client.post(
            "/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature}
        )
    assert response.content == b""
    return response.status_code, received


# --- the webhook --------------------------------------------------------------


@pytest.mark.parametrize(
    "document",
    [
        {"object": "whatsapp_business_account", "entry": []},
        {"object": "whatsapp_business_account", "entry": ["not an entry", 7, None]},
        {"object": "whatsapp_business_account", "entry": [{"id": "waba-1"}]},
        {"object": "whatsapp_business_account", "entry": [{"changes": "not a list"}]},
        _delivery("not a change", None),
        _delivery({"field": "messages", "value": "not a value"}),
        _delivery({"field": "messages", "value": {"messages": [_message()]}}),
        _delivery({"field": "messages", "value": {"metadata": "phone-1", "messages": []}}),
        # A delivery or read receipt for an outbound message carries no messages.
        _delivery(
            {
                "field": "messages",
                "value": {
                    "metadata": {"phone_number_id": "phone-1"},
                    "statuses": [{"id": "wamid.out", "status": "delivered"}],
                },
            }
        ),
        _delivery(_change(["not a message", 7, None])),
        _delivery(_change([])),
    ],
    ids=[
        "no entries",
        "entries that are not objects",
        "entry without changes",
        "changes that are not a list",
        "changes that are not objects",
        "value that is not an object",
        "no phone number metadata",
        "metadata that is not an object",
        "status update only",
        "messages that are not objects",
        "no messages",
    ],
)
async def test_a_signed_delivery_with_nothing_to_read_is_acknowledged(document: object) -> None:
    """Meta retries anything but a 200 for days, so an irrelevant delivery is accepted."""
    status, received = await _post_signed(document)

    assert status == 200
    assert received == []


@pytest.mark.parametrize(
    "document",
    [
        ["whatsapp_business_account"],
        {"entry": []},
        _delivery(_change({"0": _message()})),
        _delivery(_change("wamid.1")),
        _delivery(_change([_message(id=None)])),
        _delivery(_change([_message(id=7)])),
        _delivery(_change([_message(**{"from": None})])),
        _delivery(_change([_message(**{"from": 15550002222})])),
        _delivery(_change([_message(timestamp=1789077600)])),
        _delivery(_change([_message(timestamp=None)])),
        _delivery(_change([_message(timestamp="")])),
        _delivery(_change([_message(timestamp="17.5")])),
        _delivery(_change([_message(timestamp="9" * 30)])),
        _delivery(_change([_message(text="Hello")])),
        _delivery(_change([_message(text={"body": 7})])),
        _delivery(_change([_message(text={})])),
        _delivery(_change([_message(id="")])),
        _delivery(_change([_message(id="w" * 256)])),
        _delivery(_change([_message(**{"from": "9" * 256})])),
    ],
    ids=[
        "payload is not an object",
        "no object kind",
        "messages is an object",
        "messages is text",
        "no message id",
        "numeric message id",
        "no sender",
        "numeric sender",
        "numeric timestamp",
        "no timestamp",
        "empty timestamp",
        "fractional timestamp",
        "timestamp past the platform range",
        "text that is not an object",
        "text body that is not text",
        "text without a body",
        "empty message id",
        "oversized message id",
        "oversized sender",
    ],
)
async def test_a_signed_but_malformed_delivery_is_refused_without_ingest(
    document: object,
) -> None:
    status, received = await _post_signed(document)

    assert status == 400
    assert received == []


async def test_a_timestamp_the_platform_cannot_represent_is_refused_not_raised() -> None:
    """A seventeen-digit second count overflows the C calendar, not Python's integer."""
    status, received = await _post_signed(
        _delivery(_change([_message(timestamp="99999999999999999")]))
    )

    assert status == 400
    assert received == []


async def test_one_malformed_message_refuses_the_whole_delivery() -> None:
    """Nothing is ingested until every message is read, so Meta's retry repeats nothing."""
    status, received = await _post_signed(
        _delivery(
            _change([_message("wamid.1")]),
            _change([_message("wamid.2"), _message("wamid.3", timestamp="soon")]),
        )
    )

    assert status == 400
    assert received == []


async def test_every_readable_message_is_ingested_in_delivery_order() -> None:
    status, received = await _post_signed(
        _delivery(
            _change([_message("wamid.1"), "not a message", _message("wamid.2")]),
            {"field": "account_update", "value": {"messages": [_message("wamid.skipped")]}},
            _change([_message("wamid.3", type="audio", audio={"id": "media-1"}, text=None)]),
        )
    )

    assert status == 200
    assert [message.external_update_id for message in received] == [
        "wamid.1",
        "wamid.2",
        "wamid.3",
    ]
    voice = received[2]
    assert (voice.message_kind, voice.text) == (SurfaceMessageKind.MEDIA, None)
    assert all(message.provider is PushProvider.WHATSAPP for message in received)
    assert all(message.surface_id == SURFACE_ID for message in received)
    # A WhatsApp chat is the sender: the group shapes stay reserved.
    assert all(
        (message.chat_ref, message.chat_kind) == (SENDER, SurfaceChatKind.DIRECT)
        for message in received
    )
    assert received[0].received_at == datetime.fromtimestamp(1789077600, tz=UTC)


@pytest.mark.parametrize(
    ("contacts", "label"),
    [
        ([{"wa_id": SENDER, "profile": {"name": "Owner"}}], "Owner"),
        ([{"wa_id": SENDER, "profile": {"name": "N" * 300}}], "N" * 255),
        (["not a contact", {"wa_id": SENDER, "profile": {"name": "Owner"}}], "Owner"),
        # Another person's profile never labels this sender.
        ([{"wa_id": "15550009999", "profile": {"name": "Someone Else"}}], None),
        ([{"wa_id": SENDER, "profile": {"name": "   "}}], None),
        ([{"wa_id": SENDER, "profile": "Owner"}], None),
        ([{"wa_id": SENDER}], None),
        ("Owner", None),
        (None, None),
    ],
)
async def test_a_sender_is_labelled_only_by_their_own_profile_name(
    contacts: object, label: str | None
) -> None:
    status, received = await _post_signed(_delivery(_change([_message()], contacts=contacts)))

    assert status == 200
    [message] = received
    assert message.sender_label == label


@pytest.mark.parametrize("phone_number_id", ["", "phone/1", "phone 1", "../phone", "p" * 129])
def test_a_listener_needs_a_plain_phone_number_identifier(phone_number_id: str) -> None:
    with pytest.raises(ValueError, match="phone number id is invalid"):
        create_whatsapp_webhook_app(
            surface_id=SURFACE_ID,
            phone_number_id=phone_number_id,
            app_secret=SecretStr(SIGNING_KEY),
            verify_token=SecretStr(HANDSHAKE_VALUE),
            ingest=lambda message: None,
        )


@pytest.mark.parametrize("bound", [0, -1])
def test_a_listener_needs_a_positive_body_bound(bound: int) -> None:
    with pytest.raises(ValueError, match="body bound must be positive"):
        create_whatsapp_webhook_app(
            surface_id=SURFACE_ID,
            phone_number_id="phone-1",
            app_secret=SecretStr(SIGNING_KEY),
            verify_token=SecretStr(HANDSHAKE_VALUE),
            ingest=lambda message: None,
            max_body_bytes=bound,
        )


# --- the Cloud transport ------------------------------------------------------


@asynccontextmanager
async def _transport(handler: Handler, **options: Any) -> AsyncIterator[WhatsAppCloudTransport]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    values: dict[str, Any] = {
        "access_token": SecretStr(BEARER),
        "phone_number_id": "phone-1",
        "graph_api_version": "v23.0",
        "client": client,
    }
    values.update(options)
    try:
        yield WhatsAppCloudTransport(**values)
    finally:
        await client.aclose()


def _answering(status: int = 200, **response: Any) -> tuple[Handler, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, **response)

    return handler, requests


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"access_token": SecretStr("")}, "access token is empty"),
        ({"phone_number_id": ""}, "phone number id is invalid"),
        ({"phone_number_id": "phone-1/../other"}, "phone number id is invalid"),
        ({"phone_number_id": "phone 1"}, "phone number id is invalid"),
        ({"graph_api_version": ""}, "Graph API version is invalid"),
        ({"graph_api_version": "23.0"}, "Graph API version is invalid"),
        ({"graph_api_version": "v23"}, "Graph API version is invalid"),
        ({"graph_api_version": "v0.1"}, "Graph API version is invalid"),
        ({"graph_api_version": "v23.0/../v1.0"}, "Graph API version is invalid"),
        ({"graph_api_version": "v23.0\n"}, "Graph API version is invalid"),
        ({"template_name": ""}, "template name is invalid"),
        ({"template_name": "t" * 513}, "template name is invalid"),
        ({"template_language": ""}, "template language is invalid"),
        ({"template_language": "l" * 33}, "template language is invalid"),
        ({"max_response_bytes": 0}, "response bound must be positive"),
    ],
)
def test_a_transport_is_built_only_from_values_that_stay_inside_its_url(
    options: dict[str, Any], reason: str
) -> None:
    """The version and the number are path segments of the one fixed origin."""
    values: dict[str, Any] = {
        "access_token": SecretStr(BEARER),
        "phone_number_id": "phone-1",
        "graph_api_version": "v23.0",
    }
    values.update(options)

    with pytest.raises(ValueError, match=reason):
        WhatsAppCloudTransport(**values)


@pytest.mark.parametrize(
    ("chat_ref", "text", "reason"),
    [
        (SENDER, "", "text cannot be empty"),
        ("", "Hello", "chat reference is invalid"),
        ("9" * 256, "Hello", "chat reference is invalid"),
    ],
)
async def test_an_empty_or_unaddressed_message_is_never_sent(
    chat_ref: str, text: str, reason: str
) -> None:
    handler, requests = _answering(json={"messages": [{"id": "wamid.out"}]})
    async with _transport(handler) as transport:
        with pytest.raises(ValueError, match=reason):
            await transport.send_text(chat_ref, text)
        with pytest.raises(ValueError, match="chat reference is invalid"):
            await transport.send_update_template("")

    assert requests == []


async def test_the_update_template_names_only_the_approved_template() -> None:
    """The nudge says that an update exists and carries no reply text."""
    handler, requests = _answering(json={"messages": [{"id": "wamid.template"}]})
    async with _transport(
        handler, template_name="owner_update", template_language="en_GB"
    ) as transport:
        result = await transport.send_update_template(SENDER)

    assert result == SurfaceTransportResult(
        outcome=SurfaceTransportOutcome.DELIVERED, external_message_id="wamid.template"
    )
    [request] = requests
    assert json.loads(request.content) == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": SENDER,
        "type": "template",
        "template": {"name": "owner_update", "language": {"code": "en_GB"}},
    }


_UNAVAILABLE = "surface.transport_unavailable"
_REJECTED = "surface.transport_rejected"
_INVALID = "surface.transport_invalid_response"


@pytest.mark.parametrize(
    ("status", "response", "reason"),
    [
        (429, {"json": {"error": {"message": "rate limit", "code": 4}}}, _UNAVAILABLE),
        (500, {"text": "provider body"}, _UNAVAILABLE),
        (400, {"json": {"error": {"message": "Recipient not in allowed list"}}}, _REJECTED),
        (401, {"json": {"error": {"message": "Invalid OAuth access token"}}}, _REJECTED),
        (403, {"text": "Forbidden"}, _REJECTED),
        (404, {"text": "Not Found"}, _REJECTED),
        (302, {"headers": {"location": "https://elsewhere.example.test/messages"}}, _REJECTED),
        (200, {"text": "<html>captive portal</html>"}, _INVALID),
        (200, {"json": [{"id": "wamid.out"}]}, _INVALID),
        (200, {"json": {"messaging_product": "whatsapp"}}, _INVALID),
        (200, {"json": {"messages": []}}, _INVALID),
        (200, {"json": {"messages": {"id": "wamid.out"}}}, _INVALID),
        (200, {"json": {"messages": ["wamid.out"]}}, _INVALID),
        (200, {"json": {"messages": [{}]}}, _INVALID),
        (200, {"json": {"messages": [{"id": ""}]}}, _INVALID),
        (200, {"json": {"messages": [{"id": 7}]}}, _INVALID),
    ],
)
async def test_every_failed_send_becomes_one_closed_code_and_only_outages_retry(
    status: int, response: dict[str, Any], reason: str
) -> None:
    handler, requests = _answering(status, **response)
    async with _transport(handler) as transport:
        result = await transport.send_text(SENDER, "Hello")

    assert result == SurfaceTransportResult(
        outcome=(
            SurfaceTransportOutcome.RETRY
            if reason == _UNAVAILABLE
            else SurfaceTransportOutcome.REJECTED
        ),
        reason_code=reason,
    )
    # One request to the fixed origin: a redirect is an answer, never a destination.
    assert [request.url.host for request in requests] == ["graph.facebook.com"]


async def test_a_network_failure_is_retried_and_names_neither_target_nor_credential() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} with {BEARER}", request=request)

    async with _transport(handler) as transport:
        result = await transport.send_update_template(SENDER)

    assert result == SurfaceTransportResult(
        outcome=SurfaceTransportOutcome.RETRY, reason_code=_UNAVAILABLE
    )
    assert BEARER not in repr(result)


# --- the twenty-four-hour window ----------------------------------------------


class _Recording:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str]] = []
        self.templates: list[str] = []

    async def send_text(self, chat_ref: str, text: str) -> SurfaceTransportResult:
        self.texts.append((chat_ref, text))
        return SurfaceTransportResult(outcome=SurfaceTransportOutcome.DELIVERED)

    async def send_update_template(self, chat_ref: str) -> SurfaceTransportResult:
        self.templates.append(chat_ref)
        return SurfaceTransportResult(outcome=SurfaceTransportOutcome.DELIVERED)


@pytest.mark.parametrize(
    ("last_inbound_at", "freeform"),
    [
        (NOW - WHATSAPP_FREEFORM_WINDOW, True),
        (NOW - WHATSAPP_FREEFORM_WINDOW - timedelta(microseconds=1), False),
        (NOW, True),
        # A chat that has never written in has no open window.
        (None, False),
        # The window is measured between instants, whatever zone states them.
        (
            (NOW - timedelta(hours=23)).astimezone(timezone(timedelta(hours=9))),
            True,
        ),
        (
            (NOW - timedelta(hours=25)).astimezone(timezone(timedelta(hours=-8))),
            False,
        ),
    ],
)
async def test_freeform_text_leaves_only_inside_the_window(
    last_inbound_at: datetime | None, freeform: bool
) -> None:
    transport = _Recording()
    service = WhatsAppDeliveryService(transport=transport)

    assert service.freeform_allowed(last_inbound_at=last_inbound_at, now=NOW) is freeform
    await service.deliver(SENDER, "The reply", last_inbound_at=last_inbound_at, now=NOW)

    if freeform:
        assert (transport.texts, transport.templates) == ([(SENDER, "The reply")], [])
    else:
        # Outside the window the reply text never leaves; only the nudge does.
        assert (transport.texts, transport.templates) == ([], [SENDER])


@pytest.mark.parametrize(
    ("last_inbound_at", "now", "reason"),
    [
        (NOW, NOW.replace(tzinfo=None), "delivery time must be aware"),
        (NOW.replace(tzinfo=None), NOW, "inbound time must be aware"),
    ],
)
async def test_a_window_is_never_judged_from_a_time_without_a_zone(
    last_inbound_at: datetime, now: datetime, reason: str
) -> None:
    transport = _Recording()
    service = WhatsAppDeliveryService(transport=transport)

    with pytest.raises(ValueError, match=reason):
        await service.deliver(SENDER, "The reply", last_inbound_at=last_inbound_at, now=now)

    assert (transport.texts, transport.templates) == ([], [])
