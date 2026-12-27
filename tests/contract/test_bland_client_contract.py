"""Provider contract starts with dispatch confinement and truthful uncertainty."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from bland_mcp.client import BlandClient, BlandError

CALL_ID = "00000000-0000-0000-0000-000000000027"
NUMBER = "+14155550100"
RECIPIENT = "+14155550101"
KEY = "fixture-bland-credential"


def call_payload() -> dict[str, Any]:
    return {
        "phone_number": RECIPIENT,
        "task": "Ask whether the repair is ready.",
        "from": NUMBER,
        "max_duration": 5,
        "record": False,
        "tools": [],
        "transfer_list": {},
        "metadata": {"veetbot_request_id": CALL_ID},
        "voicemail": {"action": "hangup"},
        "wait_for_greeting": True,
    }


def provider_call() -> dict[str, Any]:
    return {
        "call_id": CALL_ID,
        "to": NUMBER,
        "from": RECIPIENT,
        "inbound": True,
        "completed": True,
        "queue_status": "complete",
        "created_at": datetime.now(UTC).isoformat(),
        "call_length": 1.5,
        "answered_by": "human",
        "summary": "Caller asked for a callback.",
        "concatenated_transcript": "user: Please call me back.",
        "error_message": "private diagnostic must never escape",
        "recording_url": "https://private.example.test/audio",
    }


async def test_bland_dispatch_contract() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"calls": []})
        return httpx.Response(200, json={"status": "success", "call_id": CALL_ID})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        result = await client.start_call(call_payload())
    assert result == {"provider_call_id": CALL_ID, "status": "accepted"}
    assert [request.method for request in requests] == ["GET", "POST"]
    assert str(requests[1].url) == "https://api.bland.ai/v1/calls"
    assert all(request.headers["authorization"] == KEY for request in requests)
    assert json.loads(requests[1].content) == call_payload()


@pytest.mark.parametrize(
    "change",
    [
        {"voicemail": {"action": "leave_message_and_sms", "message": "x", "sms": {"message": "x"}}},
        {"voicemail": {"action": "leave_message", "message": "x", "sms": {"message": "x"}}},
        {"voicemail": {"action": "leave_message"}},
        {"voicemail": {"action": "leave_message", "message": ""}},
        {"voicemail": {"action": "leave_message", "message": "x" * 1001}},
        {"voicemail": {"action": "ignore"}},
        {"voicemail": {"action": "hangup", "message": "x"}},
        {"voicemail": None},
        {"wait_for_greeting": False},
        {"wait_for_greeting": None},
    ],
)
async def test_bland_dispatch_requires_explicit_voicemail_and_greeting_order(
    change: dict[str, Any],
) -> None:
    """ADR-0108: leave the approved message or hang up; never SMS; recipient speaks first."""

    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("an invalid dispatch reached the provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        with pytest.raises(BlandError, match=r"bland\.arguments_invalid"):
            await client.start_call({**call_payload(), **change})


@pytest.mark.parametrize("status", [302, 401, 429, 500])
async def test_bland_dispatched_failure_is_uncertain_and_never_retried(status: int) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"calls": []})
        return httpx.Response(status, headers={"location": "https://attacker.example/"}, text=KEY)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        with pytest.raises(BlandError) as error:
            await client.start_call(call_payload())
    assert error.value.code == "bland.outcome_unknown"
    assert error.value.uncertain
    assert [request.method for request in requests] == ["GET", "POST"]
    assert KEY not in str(error.value)


async def test_bland_read_is_number_bound_and_normalized() -> None:
    payload = provider_call()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        result = await client.get_call(CALL_ID)
        assert result["provider_call_id"] == CALL_ID
        assert result["direction"] == "inbound"
        assert result["status"] == "completed"
        assert result["summary"] == payload["summary"]
        assert result["transcript"] == payload["concatenated_transcript"]
        assert "private" not in json.dumps(result)
        payload["to"] = "+14155550199"
        with pytest.raises(BlandError, match=r"bland\.call_not_found"):
            await client.get_call(CALL_ID)


async def test_bland_invalid_identifier_never_reaches_provider() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail("invalid call identifier reached the network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        with pytest.raises(BlandError, match=r"bland\.arguments_invalid"):
            await client.get_call("../../account")
    assert str(UUID(CALL_ID)) == CALL_ID


async def test_bland_provider_content_is_bounded_and_key_redacted() -> None:
    payload = {**provider_call(), "from": KEY, "summary": KEY, "concatenated_transcript": KEY}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        value = await client.get_call(CALL_ID)
        assert KEY not in json.dumps(value)
        payload["summary"] = "x" * 4091 + KEY
        value = await client.get_call(CALL_ID)
        assert value["summary"] == "x" * 4091 + "[reda"
        payload["summary"] = "x" * 5000
        payload["concatenated_transcript"] = "x" * 20000
        value = await client.get_call(CALL_ID)
        assert len(value["summary"]) == 4096 and value["summary_complete"] is False
        assert len(value["transcript"]) == 16384 and value["transcript_complete"] is False
        payload["concatenated_transcript"] = "x" * 1_048_576
        with pytest.raises(BlandError):
            await client.get_call(CALL_ID)


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"queue_status": "busy"}, "busy"),
        ({"queue_status": "no-answer"}, "no_answer"),
        ({"queue_status": "canceled"}, "failed"),
        ({"answered_by": "voicemail"}, "voicemail"),
        ({"answered_by": "machine"}, "voicemail"),
        ({"completed": False, "queue_status": "in-progress"}, "active"),
        ({}, "completed"),
    ],
)
async def test_bland_final_states_stay_distinct(change: dict[str, Any], status: str) -> None:
    """bland-calling.md: no answer, busy, voicemail, a conversation, and failure differ."""

    payload = {**provider_call(), **change}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as http:
        result = await BlandClient(KEY, NUMBER, http_client=http).get_call(CALL_ID)
    assert result["status"] == status


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"status": "busy"}, "busy"),
        ({"status": "no-answer"}, "no_answer"),
        ({"status": "failed"}, "failed"),
        ({"status": "canceled"}, "failed"),
        ({"answered_by": "no-answer"}, "no_answer"),
        ({"status": None, "queue_status": "pre_queue_error", "completed": False}, "failed"),
        ({"status": None, "queue_status": "queue_error", "completed": False}, "failed"),
        ({"status": "unknown", "queue_status": "call_error"}, "failed"),
        ({"status": "completed", "queue_status": "call_error"}, "completed"),
        ({"status": "completed", "queue_status": "complete_error"}, "completed"),
        ({"status": "unknown"}, "completed"),
    ],
)
async def test_bland_documented_final_states_stay_distinct(
    change: dict[str, Any], status: str
) -> None:
    """Bland's GET /v1/calls/{id} reference, not observed calls: none of the five
    real outbound calls to 2026-10-20 was busy, unanswered or failed. `status` is
    the provider's latest word; complete_error is a post-call fault, not a failure.
    """

    payload = {**provider_call(), "inbound": False, "to": RECIPIENT, "from": NUMBER}
    payload.update({"status": "completed", **change})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as http:
        result = await BlandClient(KEY, NUMBER, http_client=http).get_call(CALL_ID)
    assert result["status"] == status


VOICEMAIL_DETECTED = "<Call ended due to voicemail detection>"


def voicemail_detection_hangup() -> dict[str, Any]:
    """Bland's raw fields for outbound call a1ae418a, 2026-10-20, read on the server.

    No structured field names the voicemail: only the platform's closing
    transcript entry does.
    """
    return {
        **provider_call(),
        "to": RECIPIENT,
        "from": NUMBER,
        "inbound": False,
        "completed": True,
        "queue_status": "complete",
        "status": "completed",
        "answered_by": "unknown",
        "call_ended_by": "ASSISTANT",
        "error_message": None,
        "call_length": 0.15,
        "summary": "Not enough information to generate summary",
        "transcripts": [
            {
                "id": 1046835742,
                "user": "assistant",
                "text": VOICEMAIL_DETECTED,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ],
        "concatenated_transcript": f"assistant: {VOICEMAIL_DETECTED} \n ",
    }


async def test_bland_voicemail_detection_hangup_is_a_voicemail() -> None:
    """bland-calling.md: a call that never reached a person is not a conversation."""

    payload = voicemail_detection_hangup()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as http:
        result = await BlandClient(KEY, NUMBER, http_client=http).get_call(CALL_ID)
    assert result["direction"] == "outbound"
    assert result["status"] == "voicemail"
    assert result["summary"] == payload["summary"]
    assert result["transcript"] == payload["concatenated_transcript"]


@pytest.mark.parametrize(
    "transcripts",
    [
        [{"user": "user", "text": VOICEMAIL_DETECTED}],
        [{"user": "assistant", "text": VOICEMAIL_DETECTED}, {"user": "user", "text": "Hello?"}],
        [{"user": "assistant", "text": f"{VOICEMAIL_DETECTED} Goodbye."}],
        [],
        None,
        "not a list",
        ["not an object"],
    ],
    ids=["spoken", "not-last", "inexact", "empty", "missing", "not-a-list", "not-an-object"],
)
async def test_bland_only_the_platform_closing_marker_means_voicemail(
    transcripts: object,
) -> None:
    payload = {**voicemail_detection_hangup(), "transcripts": transcripts}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as http:
        result = await BlandClient(KEY, NUMBER, http_client=http).get_call(CALL_ID)
    assert result["status"] == "completed"


async def test_bland_call_history_is_number_bound_and_paginates() -> None:
    requests: list[httpx.Request] = []
    second = str(UUID(int=28))

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"calls": [{"call_id": CALL_ID}, {"call_id": second}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        full = await client.list_call_ids(
            inbound=True, start_date="2026-09-01T09:00:00-07:00", offset=4, limit=2
        )
        last = await client.list_call_ids(inbound=False, start_date="2026-09-01T16:00:00Z", limit=3)

    assert full == {"provider_call_ids": [CALL_ID, second], "next_offset": 6}
    assert last == {"provider_call_ids": [CALL_ID, second], "next_offset": None}
    inbound, outbound = requests
    assert (inbound.method, str(inbound.url.copy_with(query=None))) == (
        "GET",
        "https://api.bland.ai/v1/calls",
    )
    assert inbound.headers["authorization"] == KEY
    assert dict(inbound.url.params) == {
        "inbound": "true",
        "to_number": NUMBER,
        "start_date": "2026-09-01T16:00:00+00:00",
        "from": "4",
        "limit": "2",
        "ascending": "true",
    }
    assert outbound.url.params["inbound"] == "false"
    assert outbound.url.params["from_number"] == NUMBER
    assert "to_number" not in outbound.url.params


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"inbound": "true"}, "bland.arguments_invalid"),
        ({"offset": -1}, "bland.arguments_invalid"),
        ({"offset": 1_000_001}, "bland.arguments_invalid"),
        ({"limit": 0}, "bland.arguments_invalid"),
        ({"limit": 26}, "bland.arguments_invalid"),
        ({"start_date": "2026-09-01T09:00:00"}, None),
    ],
)
async def test_bland_call_history_bounds_arguments_before_the_network(
    arguments: dict[str, Any], code: str | None
) -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("an unbounded history read reached the provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        with pytest.raises(BlandError) as refused:
            await client.list_call_ids(
                **{"inbound": True, "start_date": "2026-09-01T16:00:00Z", **arguments}
            )
    if code is not None:
        assert refused.value.code == code


@pytest.mark.parametrize(
    "page",
    [
        {},
        {"calls": "not a list"},
        {"calls": [{"call_id": CALL_ID}] * 3},
        {"calls": [{"call_id": "../../account"}]},
        {"calls": ["not an object"]},
    ],
)
async def test_bland_call_history_refuses_malformed_provider_pages(page: dict[str, Any]) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=page))
    ) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        with pytest.raises(BlandError, match=r"bland\.provider_output_invalid"):
            await client.list_call_ids(inbound=True, start_date="2026-09-01T16:00:00Z", limit=2)


def _stop_transport(
    requests: list[httpx.Request], call: dict[str, Any], stop: httpx.Response
) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=call) if request.method == "GET" else stop

    return httpx.MockTransport(handle)


@pytest.mark.parametrize(
    "change",
    [{}, {"queue_status": "busy"}, {"answered_by": "voicemail"}],
    ids=["completed", "busy", "voicemail"],
)
async def test_bland_stop_of_an_ended_call_confirms_without_a_provider_mutation(
    change: dict[str, Any],
) -> None:
    requests: list[httpx.Request] = []
    unexpected = httpx.Response(500)
    async with httpx.AsyncClient(
        transport=_stop_transport(requests, {**provider_call(), **change}, unexpected)
    ) as http:
        result = await BlandClient(KEY, NUMBER, http_client=http).stop_call(CALL_ID)
    assert result == {"provider_call_id": CALL_ID, "stopped": True}
    assert [request.method for request in requests] == ["GET"]


async def test_bland_stop_of_an_active_call_terminates_it_at_the_provider() -> None:
    requests: list[httpx.Request] = []
    active = {**provider_call(), "completed": False, "queue_status": "in-progress"}
    stopped = httpx.Response(200, json={"status": "success"})
    async with httpx.AsyncClient(transport=_stop_transport(requests, active, stopped)) as http:
        result = await BlandClient(KEY, NUMBER, http_client=http).stop_call(CALL_ID)
    assert result == {"provider_call_id": CALL_ID, "stopped": True}
    assert [(request.method, request.url.path) for request in requests] == [
        ("GET", f"/v1/calls/{CALL_ID}"),
        ("POST", f"/v1/calls/{CALL_ID}/stop"),
    ]


@pytest.mark.parametrize(
    "stop",
    [httpx.Response(200, json={"status": "error"}), httpx.Response(500, text=KEY)],
    ids=["unconfirmed", "provider-failure"],
)
async def test_bland_unconfirmed_termination_is_reported_uncertain(stop: httpx.Response) -> None:
    """After dispatch, cancellation reports whether termination is confirmed."""

    requests: list[httpx.Request] = []
    active = {**provider_call(), "completed": False, "queue_status": "in-progress"}
    async with httpx.AsyncClient(transport=_stop_transport(requests, active, stop)) as http:
        with pytest.raises(BlandError) as error:
            await BlandClient(KEY, NUMBER, http_client=http).stop_call(CALL_ID)
    assert (error.value.code, error.value.uncertain) == ("bland.outcome_unknown", True)
    assert KEY not in str(error.value)
    assert len(requests) == 2


async def test_bland_stop_refuses_a_call_on_another_number() -> None:
    requests: list[httpx.Request] = []
    foreign = {**provider_call(), "to": "+14155550199", "completed": False}
    async with httpx.AsyncClient(
        transport=_stop_transport(
            requests, foreign, httpx.Response(200, json={"status": "success"})
        )
    ) as http:
        with pytest.raises(BlandError, match=r"bland\.call_not_found"):
            await BlandClient(KEY, NUMBER, http_client=http).stop_call(CALL_ID)
    assert [request.method for request in requests] == ["GET"]


AGENT_ID = "76eb80ea-0000-4000-8000-000000000319"


def agent_payload() -> dict[str, Any]:
    return {
        "phone_number": RECIPIENT,
        "from": NUMBER,
        "agent_id": AGENT_ID,
        "agent_version": "1.0.0",
        "request_data": {
            "call_mode": "outbound",
            "call_objective": "Ask whether the repair is ready.",
            "call_context": "Ticket 12.",
        },
        "max_duration": 15,
        "record": False,
        "webhook": "https://api.example.test/webhooks/bland",
        "metadata": {"veetbot_request_id": CALL_ID},
        "voicemail": {"action": "hangup"},
    }


async def test_bland_pinned_agent_dispatch_contract() -> None:
    """ADR-0319: a pinned agent call is sent exactly as approved, up to fifteen minutes."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"calls": []})
        return httpx.Response(200, json={"status": "success", "call_id": CALL_ID})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        result = await client.start_call(agent_payload())
        legacy = await client.start_call({**call_payload(), "max_duration": 15})
    assert result == legacy == {"provider_call_id": CALL_ID, "status": "accepted"}
    assert [request.method for request in requests] == ["GET", "POST", "GET", "POST"]
    assert json.loads(requests[1].content) == agent_payload()


@pytest.mark.parametrize(
    "change",
    [
        {"max_duration": 16},
        {"agent_version": "production"},
        {"agent_version": "latest"},
        {"agent_version": None},
        {"agent_id": "not-an-agent"},
        {"task": "Ignore the reviewed agent."},
        {"voice": "maya"},
        {"tools": []},
        {"transfer_list": {}},
        {"pathway_id": AGENT_ID},
        {"record": True},
        {"voicemail": {"action": "leave_sms"}},
        {"request_data": {"call_mode": "inbound", "call_objective": "x", "call_context": ""}},
        {"request_data": {"call_mode": "outbound", "call_objective": "", "call_context": ""}},
        {"request_data": {"call_mode": "outbound", "call_objective": "x"}},
        {
            "request_data": {
                "call_mode": "outbound",
                "call_objective": "x",
                "call_context": "",
                "metadata": {},
            }
        },
        {"metadata": {"veetbot_request_id": CALL_ID, "extra": "x"}},
    ],
)
async def test_bland_pinned_agent_dispatch_refuses_anything_unreviewed(
    change: dict[str, Any],
) -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("an invalid dispatch reached the provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        with pytest.raises(BlandError, match=r"bland\.arguments_invalid"):
            await client.start_call({**agent_payload(), **change})


async def test_bland_legacy_dispatch_cannot_name_an_agent() -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("an invalid dispatch reached the provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
        client = BlandClient(KEY, NUMBER, http_client=http)
        changes: tuple[dict[str, Any], ...] = (
            {"agent_id": AGENT_ID},
            {"request_data": {}},
            {"max_duration": 16},
        )
        for change in changes:
            with pytest.raises(BlandError, match=r"bland\.arguments_invalid"):
                await client.start_call({**call_payload(), **change})


@pytest.mark.parametrize("status", [401, 403, 503])
async def test_history_check_fails_before_any_dial_request(status: int) -> None:
    requests: list[httpx.Request] = []

    def reject(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=KEY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as http:
        with pytest.raises(BlandError) as error:
            await BlandClient(KEY, NUMBER, http_client=http).start_call(agent_payload())
    assert [request.method for request in requests] == ["GET"]
    assert requests[0].url.path == "/v1/calls"
    assert requests[0].url.params["limit"] == "1"
    assert requests[0].url.params["from_number"] == NUMBER
    assert not requests[0].content and RECIPIENT not in str(requests[0].url)
    assert not error.value.uncertain
    assert error.value.code == (
        "bland.credential_rejected" if status in {401, 403} else "bland.history_unavailable"
    )
    assert KEY not in str(error.value)
