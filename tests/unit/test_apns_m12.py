"""APNs authentication, addressing, and outcome mapping."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from agent_core.adapters.apns import APNsPushTransport
from agent_core.adapters.determinism import FixedClock
from agent_core.domain.devices import PushEnvironment, PushProvider, PushTarget
from agent_core.domain.notifications import (
    NOTIFICATION_TITLES,
    DeliveryOutcome,
    NotificationKind,
    NotificationPayload,
)
from tests.contract.support import NOW
from tests.contract.test_push_transport_contract import push_message, push_target


def _private_key_file(tmp_path: Path) -> tuple[Path, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "AuthKey_TEST.p8"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    os.chmod(path, 0o600)
    return path, key


def _decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


async def test_apns_signs_addresses_and_refreshes_provider_token(
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers={"apns-id": f"apns-{len(requests)}"})

    key_path, key = _private_key_file(tmp_path)
    clients = {
        environment: httpx.AsyncClient(
            base_url=host,
            transport=httpx.MockTransport(handler),
        )
        for environment, host in {
            PushEnvironment.SANDBOX: "https://api.sandbox.push.apple.com:443",
            PushEnvironment.PRODUCTION: "https://api.push.apple.com:443",
        }.items()
    }
    clock = FixedClock(NOW)
    transport = APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=clock,
        clients=clients,
    )
    message = push_message().model_copy(update={"expires_at": NOW + timedelta(hours=1)})

    first = await transport.deliver(push_target(), message)
    production_target = push_target().model_copy(update={"environment": PushEnvironment.PRODUCTION})
    second = await transport.deliver(production_target, message)
    clock.advance(timedelta(minutes=20))
    third = await transport.deliver(push_target(), message)

    assert [first.outcome, second.outcome, third.outcome] == [DeliveryOutcome.DELIVERED] * 3
    assert [request.url.host for request in requests] == [
        "api.sandbox.push.apple.com",
        "api.push.apple.com",
        "api.sandbox.push.apple.com",
    ]
    assert all(request.url.path == "/3/device/fake-device-token" for request in requests)
    first_headers = requests[0].headers
    assert first_headers["apns-topic"] == "com.veetbot.app"
    assert first_headers["apns-push-type"] == "alert"
    assert first_headers["apns-priority"] == "5"
    assert first_headers["apns-collapse-id"] == "test:transport-contract"
    assert message.expires_at is not None
    assert first_headers["apns-expiration"] == str(int(message.expires_at.timestamp()))
    assert json.loads(requests[0].content) == {
        "aps": {
            "alert": {
                "title": "Test notification",
                "body": "Notifications are working on this device.",
            }
        },
        "veetbot": message.payload.model_dump(mode="json", exclude_none=True),
    }

    tokens = [request.headers["authorization"].split(" ", 1)[1] for request in requests]
    assert tokens[0] == tokens[1]
    assert tokens[2] != tokens[0]
    encoded_header, encoded_claims, encoded_signature = tokens[0].split(".")
    assert json.loads(_decode(encoded_header)) == {"alg": "ES256", "kid": "KEY123"}
    assert json.loads(_decode(encoded_claims)) == {
        "iss": "TEAM123",
        "iat": int(NOW.timestamp()),
    }
    signature = _decode(encoded_signature)
    assert len(signature) == 64
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    key.public_key().verify(
        encode_dss_signature(r, s),
        f"{encoded_header}.{encoded_claims}".encode("ascii"),
        ec.ECDSA(hashes.SHA256()),
    )
    assert "fake-device-token" not in repr(transport)
    assert key_path.read_text(encoding="ascii") not in repr(transport)
    await transport.aclose()


_ALERT_CASES = [
    (
        "approval_requested",
        {"status": "WAITING_FOR_APPROVAL", "tool_name": "email.send"},
        "Approval needed",
        "Review email.send to let this run continue.",
    ),
    (
        "approval_requested",
        {"status": "WAITING_FOR_APPROVAL"},
        "Approval needed",
        "This run is paused. Open Veetbot to review the requested action.",
    ),
    (
        "question_asked",
        {"status": "WAITING_FOR_USER"},
        "The agent has a question",
        "This run is waiting for your answer. Open Veetbot to respond.",
    ),
    (
        "run_failed",
        {"status": "FAILED"},
        "Run failed",
        "This run stopped before finishing. Open Veetbot to see the error.",
    ),
    (
        "schedule_run_finished",
        {"status": "COMPLETED"},
        "Scheduled run completed",
        "The scheduled task finished successfully. Open Veetbot to view the result.",
    ),
    (
        "schedule_run_finished",
        {"status": "FAILED"},
        "Scheduled run failed",
        "The scheduled task stopped before finishing. Open Veetbot to see the error.",
    ),
    (
        "schedule_run_finished",
        {"status": "CANCELLED"},
        "Scheduled run cancelled",
        "The scheduled task was cancelled before it finished.",
    ),
    (
        "schedule_occurrence_skipped",
        {"status": "MISSED"},
        "Scheduled run missed",
        "The start window passed before this task could run.",
    ),
    (
        "schedule_occurrence_skipped",
        {"status": "SKIPPED_OVERLAP"},
        "Scheduled run skipped",
        "An earlier run of this schedule was still active.",
    ),
    (
        "schedule_occurrence_skipped",
        {"status": "AUTHORIZATION_FAILED"},
        "Scheduled run blocked",
        "The required access was no longer available. Review the schedule in Veetbot.",
    ),
    (
        "schedule_occurrence_skipped",
        {"status": "CONFIGURATION_FAILED"},
        "Scheduled run needs attention",
        "The schedule could not start with its current configuration. Review it in Veetbot.",
    ),
    (
        "ops_alert",
        {"signal": "disk_free", "severity": "critical", "reason_code": "ops.disk_free"},
        "Production alert",
        "Critical: Disk space needs attention.",
    ),
    (
        "ops_alert",
        {
            "signal": "recurring_error",
            "severity": "warn",
            "reason_code": "ops.recurring_error.completed",
        },
        "Production alert",
        "Veetbot investigated a recurring service error. All linked runs completed.",
    ),
    (
        "ops_alert",
        {
            "signal": "incident_repair",
            "severity": "warn",
            "reason_code": "ops.repair.ready_for_review",
        },
        "Tested fix ready for review",
        "Review the regression and tested diff with agent run review-repair.",
    ),
    (
        "ops_alert",
        {
            "signal": "incident_repair",
            "severity": "info",
            "reason_code": "ops.repair.branch_pushed",
        },
        "Repair ready on GitHub",
        "Review the tested commit on the dev-veetbot branch.",
    ),
    (
        "ops_alert",
        {
            "signal": "incident_repair",
            "severity": "info",
            "reason_code": "ops.repair.already_present",
        },
        "Fix already on GitHub",
        "The tested source and regression already match dev-veetbot. No new commit was needed.",
    ),
    (
        "ops_alert",
        {
            "signal": "service_error",
            "severity": "warn",
            "reason_code": "ops.service.pool_checkout_leak",
        },
        "Service error detected",
        "A database connection was not returned to the pool.",
    ),
    (
        "ops_alert",
        {
            "signal": "incident_repair",
            "severity": "warn",
            "reason_code": "ops.repair.branch_blocked",
        },
        "Repair could not reach GitHub",
        "The tested draft is saved. Check its publication status.",
    ),
    (
        "ops_alert",
        {
            "signal": "incident_repair",
            "severity": "warn",
            "reason_code": "ops.repair.branch_unconfirmed",
        },
        "Check repair publication",
        "Veetbot could not confirm the commit. Check dev-veetbot on GitHub.",
    ),
    (
        "ops_alert",
        {
            "signal": "incident_repair",
            "severity": "warn",
            "reason_code": "ops.repair.branch_changed",
        },
        "Published repair changed",
        "Review the original commit and later edits on dev-veetbot.",
    ),
    (
        "ops_recovered",
        {"signal": "disk_free", "severity": "recovered", "reason_code": "ops.disk_free"},
        "Production recovered",
        "Disk space has recovered.",
    ),
    ("test", {}, "Test notification", "Notifications are working on this device."),
    (
        "device_invocation",
        {"status": "pending", "tool_name": "device.sms.send"},
        "Text message ready to review",
        "Open Veetbot on your iPhone to review the recipient and message, "
        "then choose whether to send.",
    ),
    (
        "device_invocation",
        {"status": "pending"},
        "Your device has a pending action",
        "Open Veetbot on the requested device to review and complete the action.",
    ),
    (
        "device_invocation",
        {"status": "pending", "tool_name": "device.camera.capture"},
        "Your device has a pending action",
        "Open Veetbot on the requested device to review device.camera.capture.",
    ),
    (
        "ops_alert",
        {"signal": "future_signal", "severity": "warn", "reason_code": "ops.future_signal"},
        "Production alert",
        "Warning: A production health check needs attention.",
    ),
    (
        "call_finished",
        {},
        "New call result",
        "Open Veetbot to read the transcript and summary.",
    ),
]


def test_every_notification_kind_has_an_alert_case() -> None:
    """A kind with no case leaves the alert body unbound.

    `apns_alert` then raises, and the dispatcher records every device as
    `TransportError` and retries until the notification expires, so the owner
    never sees it. Production delivered no call result for this reason.
    """

    assert {case[0] for case in _ALERT_CASES} == {kind.value for kind in NotificationKind}


@pytest.mark.parametrize(("kind", "details", "title", "body"), _ALERT_CASES)
async def test_apns_alerts_explain_every_kind_without_changing_the_tap_payload(
    tmp_path: Path,
    kind: str,
    details: dict[str, str],
    title: str,
    body: str,
) -> None:
    identifiers = {
        "approval_requested": ("session_id", "run_id", "approval_id"),
        "question_asked": ("session_id", "run_id", "question_id"),
        "run_failed": ("session_id", "run_id"),
        "schedule_run_finished": ("session_id", "run_id", "schedule_id", "occurrence_id"),
        "schedule_occurrence_skipped": ("schedule_id", "occurrence_id"),
        "device_invocation": ("invocation_id", "device_id"),
        "call_finished": ("call_id",),
    }
    payload = NotificationPayload.model_validate(
        {
            "kind": kind,
            "title": NOTIFICATION_TITLES[NotificationKind(kind)],
            "notification_id": UUID(int=900),
            **{name: UUID(int=index + 1) for index, name in enumerate(identifiers.get(kind, ()))},
            **details,
        }
    )
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    key_path, _key = _private_key_file(tmp_path)
    transport = APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
        clients={
            PushEnvironment.SANDBOX: httpx.AsyncClient(
                base_url="https://api.sandbox.push.apple.com:443",
                transport=httpx.MockTransport(record),
            )
        },
    )
    try:
        await transport.deliver(
            push_target(), push_message().model_copy(update={"payload": payload})
        )
        wire = json.loads(requests[0].content)
        assert wire["aps"]["alert"] == {"title": title, "body": body}
        assert wire["veetbot"] == payload.model_dump(mode="json", exclude_none=True)
        assert len(requests[0].content) < 4096
    finally:
        await transport.aclose()


@pytest.mark.parametrize(
    ("dedupe_key", "expected"),
    [
        ("x" * 64, "x" * 64),
        ("x" * 65, None),
        ("push:✅" * 20, None),
    ],
)
async def test_apns_collapse_identifier_is_bounded_to_64_utf8_bytes(
    tmp_path: Path,
    dedupe_key: str,
    expected: str | None,
) -> None:
    requests: list[httpx.Request] = []
    key_path, _key = _private_key_file(tmp_path)

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    client = httpx.AsyncClient(
        base_url="https://api.sandbox.push.apple.com:443",
        transport=httpx.MockTransport(record),
    )
    transport = APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
        clients={PushEnvironment.SANDBOX: client},
    )

    await transport.deliver(
        push_target(),
        push_message().model_copy(update={"dedupe_key": dedupe_key}),
    )

    collapse_id = requests[0].headers["apns-collapse-id"]
    assert len(collapse_id.encode("utf-8")) <= 64
    if expected is not None:
        assert collapse_id == expected
    else:
        assert collapse_id != dedupe_key
        assert len(collapse_id) == 64
    await transport.aclose()


def test_apns_owned_clients_have_explicit_timeouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_path, _key = _private_key_file(tmp_path)
    created: list[dict[str, object]] = []

    class Client:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(httpx, "AsyncClient", Client)

    APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
    )

    assert len(created) == 2
    assert all(call["http2"] is True for call in created)
    assert all(call["timeout"] == httpx.Timeout(10.0, connect=5.0) for call in created)


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (410, "Unregistered", DeliveryOutcome.UNREGISTERED),
        (400, "BadDeviceToken", DeliveryOutcome.UNREGISTERED),
        (400, "DeviceTokenNotForTopic", DeliveryOutcome.UNREGISTERED),
        (429, "TooManyRequests", DeliveryOutcome.RETRY),
        (500, "InternalServerError", DeliveryOutcome.RETRY),
        (403, "ExpiredProviderToken", DeliveryOutcome.RETRY),
        (403, "InvalidProviderToken", DeliveryOutcome.RETRY),
        (400, "PayloadEmpty", DeliveryOutcome.REJECTED),
    ],
)
async def test_apns_maps_provider_outcomes(
    tmp_path: Path,
    status: int,
    reason: str,
    expected: DeliveryOutcome,
) -> None:
    key_path, _key = _private_key_file(tmp_path)
    client = httpx.AsyncClient(
        base_url="https://api.sandbox.push.apple.com:443",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                status,
                json={"reason": reason},
                headers={"apns-id": "provider-id"},
            )
        ),
    )
    transport = APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
        clients={PushEnvironment.SANDBOX: client},
    )

    outcome = await transport.deliver(push_target(), push_message())

    assert outcome.outcome is expected
    assert outcome.provider_reason == reason
    assert outcome.provider_id == "provider-id"
    await transport.aclose()


@pytest.mark.parametrize("reason", ["ExpiredProviderToken", "InvalidProviderToken"])
async def test_apns_provider_token_rejection_retries_with_a_fresh_token(
    tmp_path: Path,
    reason: str,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(403, json={"reason": reason})
        return httpx.Response(200)

    key_path, _key = _private_key_file(tmp_path)
    client = httpx.AsyncClient(
        base_url="https://api.sandbox.push.apple.com:443",
        transport=httpx.MockTransport(handler),
    )
    transport = APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
        clients={PushEnvironment.SANDBOX: client},
    )

    first = await transport.deliver(push_target(), push_message())
    second = await transport.deliver(push_target(), push_message())

    assert first.outcome is DeliveryOutcome.RETRY
    assert second.outcome is DeliveryOutcome.DELIVERED
    assert requests[0].headers["authorization"] != requests[1].headers["authorization"]
    await transport.aclose()


async def test_apns_network_failure_retries_without_exposing_credentials(tmp_path: Path) -> None:
    key_path, _key = _private_key_file(tmp_path)

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection unavailable", request=request)

    client = httpx.AsyncClient(
        base_url="https://api.sandbox.push.apple.com:443",
        transport=httpx.MockTransport(fail),
    )
    transport = APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
        clients={PushEnvironment.SANDBOX: client},
    )

    outcome = await transport.deliver(push_target(), push_message())

    assert outcome.outcome is DeliveryOutcome.RETRY
    assert outcome.provider_reason == "NetworkError"
    assert "fake-device-token" not in repr(outcome)
    assert key_path.read_text(encoding="ascii") not in repr(transport)
    await transport.aclose()


def test_apns_rejects_non_private_key_file(tmp_path: Path) -> None:
    key_path, _key = _private_key_file(tmp_path)
    os.chmod(key_path, 0o644)

    with pytest.raises(ValueError, match="mode 0600"):
        APNsPushTransport(
            key_file=key_path,
            key_id="KEY123",
            team_id="TEAM123",
            topic="com.veetbot.app",
            clock=FixedClock(NOW),
        )


def _sandbox_transport(
    key_path: Path, handler: httpx.MockTransport | None = None
) -> APNsPushTransport:
    client = httpx.AsyncClient(
        base_url="https://api.sandbox.push.apple.com:443",
        transport=handler or httpx.MockTransport(lambda _request: httpx.Response(200)),
    )
    return APNsPushTransport(
        key_file=key_path,
        key_id="KEY123",
        team_id="TEAM123",
        topic="com.veetbot.app",
        clock=FixedClock(NOW),
        clients={PushEnvironment.SANDBOX: client},
    )


@pytest.mark.parametrize(("priority", "header"), [(10, "10"), (5, "5")])
async def test_apns_priority_is_immediate_only_for_prompt_kinds(
    tmp_path: Path, priority: int, header: str
) -> None:
    """notifications-and-devices.md: 10 for approvals and questions, 5 for terminal notices."""

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    key_path, _key = _private_key_file(tmp_path)
    transport = _sandbox_transport(key_path, httpx.MockTransport(handler))
    message = push_message().model_copy(update={"priority": priority})
    await transport.deliver(push_target(), message)
    assert requests[0].headers["apns-priority"] == header
    await transport.aclose()


@pytest.mark.parametrize(
    "target",
    [
        push_target().model_copy(update={"provider": PushProvider.WHATSAPP}),
        push_target().model_copy(update={"environment": None}),
        push_target().model_copy(update={"environment": PushEnvironment.PRODUCTION}),
    ],
    ids=["other-provider", "no-environment", "unconfigured-environment"],
)
async def test_apns_refuses_a_target_it_cannot_address_before_sending(
    tmp_path: Path, target: PushTarget
) -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("an unaddressable target reached Apple")

    key_path, _key = _private_key_file(tmp_path)
    transport = _sandbox_transport(key_path, httpx.MockTransport(forbidden))
    with pytest.raises(ValueError, match="APNs"):
        await transport.deliver(target, push_message())
    await transport.aclose()


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(400, content=b"not json"), "HTTP400"),
        (httpx.Response(400, json={"reason": "x" * 129}), "HTTP400"),
        (httpx.Response(400, json=["BadDeviceToken"]), "HTTP400"),
    ],
    ids=["not-json", "overlong-reason", "not-an-object"],
)
async def test_apns_reports_only_a_bounded_provider_reason(
    tmp_path: Path, response: httpx.Response, reason: str
) -> None:
    key_path, _key = _private_key_file(tmp_path)
    transport = _sandbox_transport(key_path, httpx.MockTransport(lambda _request: response))
    outcome = await transport.deliver(push_target(), push_message())
    assert outcome.outcome is DeliveryOutcome.REJECTED
    assert outcome.provider_reason == reason
    await transport.aclose()


def _write_private(path: Path, payload: bytes) -> Path:
    path.write_bytes(payload)
    os.chmod(path, 0o600)
    return path


@pytest.mark.parametrize(
    ("key_file", "message"),
    [
        (lambda tmp: tmp / "absent.p8", "unavailable"),
        (lambda tmp: _write_private(tmp / "garbage.p8", b"not a key"), "not a valid private key"),
        (
            lambda tmp: _write_private(
                tmp / "p384.p8",
                ec.generate_private_key(ec.SECP384R1()).private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ),
            ),
            "P-256",
        ),
        (lambda tmp: tmp, "regular file"),
    ],
    ids=["missing", "not-a-key", "wrong-curve", "directory"],
)
def test_apns_refuses_an_unusable_key_file(
    tmp_path: Path, key_file: Callable[[Path], Path], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _sandbox_transport(key_file(tmp_path))


def test_apns_refuses_a_symlinked_key_file(tmp_path: Path) -> None:
    key_path, _key = _private_key_file(tmp_path)
    link = tmp_path / "linked.p8"
    link.symlink_to(key_path)
    with pytest.raises(ValueError, match="regular file"):
        _sandbox_transport(link)
