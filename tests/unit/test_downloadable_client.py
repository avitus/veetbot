"""The downloadable client follows the public API and SSE contracts."""

from __future__ import annotations

import getpass
import io
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.request import Request
from uuid import UUID

import pytest

from client.veetbot_client import __main__ as client_main
from client.veetbot_client import __version__
from client.veetbot_client.api import (
    MAX_JSON_RESPONSE_BYTES,
    MAX_SSE_FRAME_BYTES,
    ApiClient,
    ApiError,
    ClientError,
    ConfigurationError,
    ConnectionFailureError,
    ProtocolError,
    SSEEvent,
    parse_sse,
)
from client.veetbot_client.chat import ChatApi, ChatApplication, Console
from scripts.build_client import build

ROOT = Path(__file__).resolve().parents[2]
OPAQUE_AUTH_VALUE = "-".join(("top", "secret", "token"))


class FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200) -> None:
        self.status = status
        self._body = body
        self._buffer = io.BytesIO(body)

    def read(self, amount: int = -1) -> bytes:
        return self._buffer.read(amount)

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._body.splitlines(keepends=True))

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        del exc_type, exc_value, traceback


class FakeOpener:
    def __init__(self, responses: list[FakeResponse | Exception]) -> None:
        self.responses = responses
        self.requests: list[Request] = []

    def open(
        self,
        fullurl: Request,
        data: bytes | None = None,
        timeout: float = 0,
    ) -> FakeResponse:
        del data, timeout
        self.requests.append(fullurl)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_api_client_sends_bearer_auth_and_idempotent_message() -> None:
    opener = FakeOpener(
        [
            FakeResponse(b'{"id":"session-1","active_run_id":null}'),
            FakeResponse(b'{"run_id":"run-1","status":"QUEUED"}'),
        ]
    )
    client = ApiClient(
        "https://agent.example",
        token=OPAQUE_AUTH_VALUE,
        opener=opener,
    )

    assert client.create_session()["id"] == "session-1"
    assert (
        client.submit_message("session-1", "hello", idempotency_key="message-key")["run_id"]
        == "run-1"
    )

    create, submit = opener.requests
    assert create.get_method() == "POST"
    assert create.full_url == "https://agent.example/v1/sessions"
    assert create.get_header("Authorization") == f"Bearer {OPAQUE_AUTH_VALUE}"
    assert create.get_header("User-agent") == f"veetbot-client/{__version__}"
    assert submit.get_header("Idempotency-key") == "message-key"
    assert submit.data == b'{"content":[{"text":"hello","type":"text"}]}'


def test_api_client_refuses_remote_plaintext_bearer_token() -> None:
    with pytest.raises(ConfigurationError, match="require HTTPS"):
        ApiClient("http://agent.example", token="unsafe-token")  # noqa: S106

    ApiClient("http://127.0.0.1:8000", token="local-token")  # noqa: S106


def test_api_client_preserves_structured_errors_without_echoing_token() -> None:
    body = (
        b'{"error":{"code":"authentication_error","message":"authentication failed",'
        b'"details":{},"request_id":"request-7"}}'
    )
    error = HTTPError(
        "https://agent.example/v1/sessions", 401, "Unauthorized", Message(), io.BytesIO(body)
    )
    client = ApiClient(
        "https://agent.example",
        token=OPAQUE_AUTH_VALUE,
        opener=FakeOpener([error]),
    )

    with pytest.raises(ApiError) as raised:
        client.create_session()

    assert raised.value.status == 401
    assert raised.value.code == "authentication_error"
    assert raised.value.request_id == "request-7"
    assert OPAQUE_AUTH_VALUE not in str(raised.value)


@pytest.mark.parametrize(
    "read_error",
    [OSError("socket failed"), TimeoutError("socket timed out"), URLError("read failed")],
)
def test_api_client_sanitizes_transport_failure_while_reading_error(
    read_error: OSError,
) -> None:
    class FailingErrorBody:
        def read(self, amount: int = -1) -> bytes:
            del amount
            raise read_error

    error = HTTPError(
        "https://agent.example/v1/sessions",
        503,
        "Unavailable",
        Message(),
        cast(Any, FailingErrorBody()),
    )
    client = ApiClient("https://agent.example", opener=FakeOpener([error]))

    with pytest.raises(ApiError) as raised:
        client.create_session()

    assert raised.value.status == 503
    assert raised.value.code == "http_503"
    assert str(raised.value) == "http_503: API returned HTTP 503"


def test_api_client_connection_error_names_the_api_and_required_action() -> None:
    client = ApiClient(
        "http://127.0.0.1:8000",
        opener=FakeOpener([URLError("connection refused")]),
    )

    with pytest.raises(ConnectionFailureError) as raised:
        client.health_ready()

    assert str(raised.value) == (
        "could not connect to API at http://127.0.0.1:8000; "
        "verify the server is running and the URL is correct"
    )


def test_sse_parser_keeps_transient_frames_unidentified() -> None:
    events = list(
        parse_sse(
            [
                b": heartbeat\n",
                b"\n",
                b"event: message.delta\n",
                b'data: {"text":"hel"}\n',
                b"\n",
                b"id: 42\n",
                b"event: assistant.message.completed\n",
                b'data: {"message":{"kind":"assistant","content":[]}}\n',
                b"\n",
            ]
        )
    )

    assert [(event.event, event.event_id) for event in events] == [
        ("message.delta", None),
        ("assistant.message.completed", 42),
    ]


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ([b"data: not json\n", b"\n"], "not valid JSON"),
        ([b"data: [1, 2]\n", b"\n"], "not a JSON object"),
        ([b"id: seven\n", b"data: {}\n", b"\n"], "not an integer"),
        ([b"id: -1\n", b"data: {}\n", b"\n"], "negative"),
        ([b'data: {"text": "\xff"}\n', b"\n"], "not valid UTF-8"),
        ([b"data: " + b"x" * MAX_SSE_FRAME_BYTES + b"\n"], "safety limit"),
    ],
    ids=["not-json", "not-an-object", "non-integer-id", "negative-id", "not-utf8", "oversized"],
)
def test_sse_parser_refuses_a_malformed_stream(lines: list[bytes], message: str) -> None:
    with pytest.raises(ProtocolError, match=message):
        list(parse_sse(lines))


def test_sse_parser_joins_data_lines_and_flushes_an_unterminated_final_frame() -> None:
    events = list(
        parse_sse([b'data: {"text":\n', b'data: "two lines"}\n', b"\n", b'data: {"n": 1}'])
    )

    assert [(event.event, event.data) for event in events] == [
        ("message", {"text": "two lines"}),
        ("message", {"n": 1}),
    ]


def test_event_stream_sends_only_the_last_persisted_identifier() -> None:
    opener = FakeOpener(
        [
            FakeResponse(
                b"event: message.delta\n"
                b'data: {"text":"a"}\n\n'
                b"id: 9\n"
                b"event: run.completed\n"
                b'data: {"final_message":{"kind":"assistant","content":[]}}\n\n'
            )
        ]
    )
    client = ApiClient("https://agent.example", opener=opener)

    events = list(client.stream_events("run-1", 7))

    assert [event.event_id for event in events] == [None, 9]
    assert opener.requests[0].get_header("Last-event-id") == "7"


class ScriptedChatApi:
    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, str | None]] = []
        self.resolutions: list[tuple[str, str, str | None]] = []
        self.stream_calls: list[int | None] = []
        self._stream_count = 0

    def create_session(self, agent_id: str = "general") -> dict[str, object]:
        assert agent_id == "general"
        return {"id": "session-1", "active_run_id": None}

    def get_session(self, session_id: str) -> dict[str, object]:
        return {"id": session_id, "active_run_id": None}

    def submit_message(
        self,
        session_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        assert (session_id, text) == ("session-1", "help")
        assert idempotency_key is not None
        return {"run_id": "run-1", "status": "QUEUED"}

    def get_run(self, run_id: str) -> dict[str, object]:
        return {"id": run_id, "status": "RUNNING"}

    def cancel_run(self, run_id: str) -> dict[str, object]:
        return {"id": run_id, "status": "CANCELLED"}

    def deliver_input(self, run_id: str, text: str, question_id: str | None) -> dict[str, object]:
        self.delivered.append((run_id, text, question_id))
        return {"run_id": run_id, "status": "QUEUED"}

    def get_approval(self, approval_id: str) -> dict[str, object]:
        return {
            "id": approval_id,
            "action_summary": "Write the report",
            "risk": "MEDIUM",
        }

    def resolve_approval(
        self,
        approval_id: str,
        decision: str,
        reason: str | None = None,
    ) -> dict[str, object]:
        self.resolutions.append((approval_id, decision, reason))
        return {"id": approval_id, "decision": decision}

    def stream_events(self, run_id: str, last_event_id: int | None = None) -> Iterator[SSEEvent]:
        assert run_id == "run-1"
        self.stream_calls.append(last_event_id)
        self._stream_count += 1
        if self._stream_count == 1:
            yield SSEEvent("message.delta", {"text": "Hello"})
            yield SSEEvent("tool.call.started", {"name": "math.calculate"}, 1)
            raise ConnectionFailureError("fixture disconnect")
        yield SSEEvent(
            "context.working_state.updated",
            {"working_state": {"open_questions": ["Which region?"]}},
            2,
        )
        yield SSEEvent("run.waiting_for_user", {"question_id": "question-1"}, 3)
        yield SSEEvent("approval.requested", {"approval_id": "approval-1"}, 4)
        final_message = {
            "kind": "assistant",
            "content": [{"kind": "text", "text": "Hello"}],
        }
        yield SSEEvent("assistant.message.completed", {"message": final_message}, 5)
        yield SSEEvent("run.completed", {"final_message": final_message}, 6)


def test_chat_replays_resolves_suspensions_and_reconciles_final_message() -> None:
    api = ScriptedChatApi()
    stdout = io.StringIO()
    stderr = io.StringIO()
    answers = iter(["EU", "a"])
    console = Console(stdout, stderr, read_line=lambda _label: next(answers))
    application = ChatApplication(
        cast(ChatApi, api),
        console,
        sleeper=lambda _seconds: None,
    )

    assert application.run(once="help") == 0

    assert api.stream_calls == [None, 1]
    assert api.delivered == [("run-1", "EU", "question-1")]
    assert api.resolutions == [("approval-1", "approve_once", None)]
    assert "[tool] math.calculate: started" in stdout.getvalue()
    assert stdout.getvalue().count("assistant> Hello") == 1
    assert "reconnecting from 1" in stderr.getvalue()


def test_chat_labels_non_successful_tool_outcomes_semantically() -> None:
    class OutcomeChatApi(ScriptedChatApi):
        def stream_events(
            self, run_id: str, last_event_id: int | None = None
        ) -> Iterator[SSEEvent]:
            del run_id, last_event_id
            outcome = (
                '{"status":"failed","action":"web.fetch",'
                '"reason_code":"tool.web.provider_rejected",'
                '"message":"The selected web provider rejected this request.",'
                '"retryable":false,"remediation":"none"}'
            )
            yield SSEEvent(
                "tool.call.failed",
                {
                    "name": "web.fetch",
                    "result_item": {
                        "content": [{"type": "text", "text": outcome}],
                        "is_error": True,
                        "trust": "external_untrusted",
                    },
                },
                1,
            )
            unavailable = (
                '{"status":"unavailable","action":"web.fetch",'
                '"reason_code":"tool.web.provider_unavailable",'
                '"message":"The selected web provider is unavailable.",'
                '"retryable":true,"remediation":"none"}'
            )
            yield SSEEvent(
                "tool.call.failed",
                {
                    "name": "web.fetch",
                    "result_item": {
                        "content": [{"type": "text", "text": unavailable}],
                        "is_error": True,
                        "trust": "external_untrusted",
                    },
                },
                2,
            )
            yield SSEEvent("tool.call.denied", {"name": "workspace.write_text"}, 3)
            yield SSEEvent("tool.call.uncertain", {"name": "device.send_sms"}, 4)
            yield SSEEvent(
                "run.completed",
                {"final_message": {"kind": "assistant", "content": []}},
                5,
            )

    stdout = io.StringIO()
    application = ChatApplication(
        cast(ChatApi, OutcomeChatApi()),
        Console(stdout, io.StringIO()),
        sleeper=lambda _seconds: None,
    )

    assert application.watch_run("run-1") == "COMPLETED"
    assert "[tool] web.fetch: rejected" in stdout.getvalue()
    assert "[tool] web.fetch: unavailable" in stdout.getvalue()
    assert "[tool] workspace.write_text: denied" in stdout.getvalue()
    assert "[tool] device.send_sms: uncertain" in stdout.getvalue()


def test_chat_bounds_total_reconnects_even_when_each_stream_yields_an_event() -> None:
    class ReconnectingChatApi(ScriptedChatApi):
        def stream_events(
            self, run_id: str, last_event_id: int | None = None
        ) -> Iterator[SSEEvent]:
            del run_id
            self.stream_calls.append(last_event_id)
            yield SSEEvent(
                "tool.call.started",
                {"name": "math.calculate"},
                len(self.stream_calls),
            )

    api = ReconnectingChatApi()
    application = ChatApplication(
        cast(ChatApi, api),
        Console(io.StringIO(), io.StringIO()),
        sleeper=lambda _seconds: None,
        max_reconnect_attempts=1,
        max_total_reconnects=3,
    )

    with pytest.raises(ConnectionFailureError, match="reconnect limit"):
        application.watch_run("run-1")

    assert api.stream_calls == [None, 1, 2, 3]


def test_chat_renders_only_sanitized_provider_failure_diagnostics() -> None:
    class FailedChatApi(ScriptedChatApi):
        def stream_events(
            self, run_id: str, last_event_id: int | None = None
        ) -> Iterator[SSEEvent]:
            del run_id, last_event_id
            yield SSEEvent(
                "run.failed",
                {
                    "failure": {
                        "reason": "model_permanent_error",
                        "message": "the model provider rejected the request",
                        "details": {
                            "http_status": 400,
                            "provider_code": "missing_required_parameter",
                            "provider_parameter": "input[12].summary",
                            "ignored": "provider body must not be displayed",
                        },
                    }
                },
                1,
            )

    stderr = io.StringIO()
    application = ChatApplication(
        cast(ChatApi, FailedChatApi()),
        Console(io.StringIO(), stderr),
    )

    assert application.run(once="help") == 1
    assert stderr.getvalue() == (
        "Run failed: the model provider rejected the request "
        "(HTTP 400; code=missing_required_parameter; parameter=input[12].summary)\n"
    )
    assert "provider body" not in stderr.getvalue()


def test_interactive_chat_reports_client_error_and_keeps_prompting() -> None:
    class FailingSubmitApi(ScriptedChatApi):
        def submit_message(
            self,
            session_id: str,
            text: str,
            *,
            idempotency_key: str | None = None,
        ) -> dict[str, object]:
            del session_id, text, idempotency_key
            raise ConnectionFailureError("temporary outage")

    api = FailingSubmitApi()
    stdout = io.StringIO()
    stderr = io.StringIO()
    inputs = iter(["help", "/quit"])
    application = ChatApplication(
        cast(ChatApi, api),
        Console(stdout, stderr, read_line=lambda _label: next(inputs)),
        sleeper=lambda _seconds: None,
    )

    assert application.run() == 0
    assert "temporary outage" in stderr.getvalue()


def test_console_removes_terminal_control_sequences_from_remote_text() -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()
    labels: list[str] = []

    def read_line(label: str) -> str:
        labels.append(label)
        return "answer"

    console = Console(stdout, stderr, read_line=read_line)
    console.print("\x1b]52;c;clipboard-payload\x07safe")
    console.write("\x1b[31mred\x1b[0m")
    assert console.prompt("\x9b31mdanger\x9b0m> ") == "answer"

    assert stdout.getvalue() == "safe\nred"
    assert labels == ["danger> "]
    assert "\x1b" not in stdout.getvalue()


def test_interactive_session_commands_report_failures_and_preserve_session() -> None:
    class FailingSessionApi(ScriptedChatApi):
        def __init__(self) -> None:
            super().__init__()
            self.create_calls = 0

        def create_session(self, agent_id: str = "general") -> dict[str, object]:
            self.create_calls += 1
            if self.create_calls > 1:
                raise ConnectionFailureError("new session unavailable")
            return super().create_session(agent_id)

        def get_session(self, session_id: str) -> dict[str, object]:
            if session_id == "missing":
                raise ConnectionFailureError("session lookup unavailable")
            return super().get_session(session_id)

    api = FailingSessionApi()
    stdout = io.StringIO()
    stderr = io.StringIO()
    inputs = iter(["/new", "/session missing", "/quit"])
    application = ChatApplication(
        cast(ChatApi, api),
        Console(stdout, stderr, read_line=lambda _label: next(inputs)),
    )

    assert application.run() == 0
    assert application.session_id == "session-1"
    assert "new session unavailable" in stderr.getvalue()
    assert "session lookup unavailable" in stderr.getvalue()


def test_client_zipapp_builds_and_runs_without_project_dependencies(tmp_path: Path) -> None:
    artifact = build(tmp_path / "veetbot-client.pyz")

    result = subprocess.run(
        [sys.executable, "-I", str(artifact), "--version"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "0.1.0.dev0"
    assert artifact.stat().st_mode & 0o111


def test_client_main_retries_only_readiness_before_running_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubClient:
        def __init__(self) -> None:
            self.has_token = False
            self.health_calls = 0
            self.supplied_token: str | None = None

        def health_ready(self) -> dict[str, object]:
            self.health_calls += 1
            if self.health_calls == 1:
                raise ApiError(status=401, code="authentication_error", message="authenticate")
            return {"status": "ready"}

        def set_token(self, token: str | None) -> None:
            self.supplied_token = token
            self.has_token = bool(token)

    client = StubClient()
    run_calls: list[object] = []
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    monkeypatch.setattr(client_main, "ApiClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: OPAQUE_AUTH_VALUE)
    monkeypatch.setattr(sys, "stdin", type("TTY", (), {"isatty": lambda self: True})())

    def run_once(args: object, api: object) -> int:
        run_calls.append((args, api))
        return 0

    monkeypatch.setattr(client_main, "_run", run_once)

    assert client_main.main(["--once", "hello"]) == 0
    assert client.health_calls == 2
    assert client.supplied_token == OPAQUE_AUTH_VALUE
    assert len(run_calls) == 1


def _artifact_metadata(name: str, size: int) -> FakeResponse:
    return FakeResponse(
        json.dumps(
            {"id": "artifact-1", "name": name, "media_type": "text/plain", "size_bytes": size}
        ).encode()
    )


def test_api_client_downloads_an_artifact_under_its_bare_name(tmp_path: Path) -> None:
    opener = FakeOpener(
        [_artifact_metadata("../reports/Jev Update.txt", 6), FakeResponse(b"hello\n")]
    )
    client = ApiClient("https://agent.example", token=OPAQUE_AUTH_VALUE, opener=opener)

    saved = client.download_artifact("artifact-1", tmp_path)

    assert saved == tmp_path / "Jev Update.txt"
    assert saved.read_bytes() == b"hello\n"
    metadata, content = opener.requests
    assert metadata.full_url == "https://agent.example/v1/artifacts/artifact-1"
    assert content.full_url == "https://agent.example/v1/artifacts/artifact-1/content"
    assert content.get_header("Authorization") == f"Bearer {OPAQUE_AUTH_VALUE}"


def test_api_client_saves_to_an_explicit_file_path(tmp_path: Path) -> None:
    opener = FakeOpener([_artifact_metadata("report.md", 2), FakeResponse(b"# ")])
    client = ApiClient("https://agent.example", opener=opener)

    saved = client.download_artifact("artifact-1", tmp_path / "chosen.md")

    assert saved == tmp_path / "chosen.md"
    assert saved.read_bytes() == b"# "


def test_api_client_never_overwrites_an_existing_file(tmp_path: Path) -> None:
    (tmp_path / "report.txt").write_bytes(b"keep me")
    opener = FakeOpener([_artifact_metadata("report.txt", 3), FakeResponse(b"new")])
    client = ApiClient("https://agent.example", opener=opener)

    with pytest.raises(ClientError, match="already exists"):
        client.download_artifact("artifact-1", tmp_path)

    assert (tmp_path / "report.txt").read_bytes() == b"keep me"


def test_api_client_reports_an_unwritable_destination_as_a_client_error(tmp_path: Path) -> None:
    opener = FakeOpener([_artifact_metadata("report.txt", 3), FakeResponse(b"new")])
    client = ApiClient("https://agent.example", opener=opener)
    missing = tmp_path / "missing" / "report.txt"

    with pytest.raises(ClientError, match=r"cannot write .*report\.txt"):
        client.download_artifact("artifact-1", missing)

    assert not missing.parent.exists()
    assert [request.full_url for request in opener.requests] == [
        "https://agent.example/v1/artifacts/artifact-1"
    ]


def test_api_client_discards_a_download_longer_than_its_metadata(tmp_path: Path) -> None:
    opener = FakeOpener([_artifact_metadata("report.txt", 3), FakeResponse(b"too long")])
    client = ApiClient("https://agent.example", opener=opener)

    with pytest.raises(ProtocolError, match="larger than"):
        client.download_artifact("artifact-1", tmp_path)

    assert not (tmp_path / "report.txt").exists()


def test_api_client_discards_a_download_shorter_than_its_metadata(tmp_path: Path) -> None:
    opener = FakeOpener([_artifact_metadata("report.txt", 9), FakeResponse(b"short")])
    client = ApiClient("https://agent.example", opener=opener)

    with pytest.raises(ProtocolError, match="shorter than"):
        client.download_artifact("artifact-1", tmp_path)

    assert not (tmp_path / "report.txt").exists()


@pytest.mark.parametrize("size", [None, -1, "5", True])
def test_api_client_refuses_metadata_without_a_size_before_downloading(
    tmp_path: Path, size: object
) -> None:
    opener = FakeOpener(
        [
            FakeResponse(
                json.dumps({"id": "artifact-1", "name": "r.txt", "size_bytes": size}).encode()
            ),
            FakeResponse(b"never read"),
        ]
    )
    client = ApiClient("https://agent.example", opener=opener)

    with pytest.raises(ProtocolError, match="omitted its size"):
        client.download_artifact("artifact-1", tmp_path)

    assert len(opener.requests) == 1
    assert list(tmp_path.iterdir()) == []


def test_interactive_download_command_saves_the_named_artifact(tmp_path: Path) -> None:
    class DownloadingApi(ScriptedChatApi):
        def __init__(self) -> None:
            super().__init__()
            self.downloads: list[tuple[str, Path | None]] = []

        def download_artifact(self, artifact_id: str, destination: Path | None = None) -> Path:
            self.downloads.append((artifact_id, destination))
            return tmp_path / "report.txt"

    api = DownloadingApi()
    stdout = io.StringIO()
    inputs = iter(["/download artifact-1", f"/download artifact-2 {tmp_path}", "/help", "/quit"])
    application = ChatApplication(
        cast(ChatApi, api),
        Console(stdout, io.StringIO(), read_line=lambda _label: next(inputs)),
    )

    assert application.run() == 0
    assert api.downloads == [("artifact-1", None), ("artifact-2", tmp_path)]
    assert f"Saved {tmp_path / 'report.txt'}" in stdout.getvalue()
    assert "/download <artifact-id> [path]" in stdout.getvalue()


# --- Configuration and request building ---------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "agent.example",
        "ftp://agent.example",
        "file:///etc/hosts",
        "https://",
        "https://operator@agent.example",
        "https://agent.example/?tenant=a",
        "https://agent.example/#fragment",
    ],
)
def test_api_client_refuses_a_malformed_or_ambiguous_api_url(base_url: str) -> None:
    with pytest.raises(ConfigurationError, match="API URL must"):
        ApiClient(base_url)


@pytest.mark.parametrize("timeout_seconds", [0.0, 15.0])
def test_api_client_refuses_a_timeout_the_stream_heartbeat_cannot_satisfy(
    timeout_seconds: float,
) -> None:
    with pytest.raises(ConfigurationError, match="15-second heartbeat"):
        ApiClient("https://agent.example", timeout_seconds=timeout_seconds)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://127.8.8.8:8000",
        "http://[::1]:8000",
        "https://agent.example",
    ],
)
def test_api_client_accepts_a_token_over_tls_or_loopback(base_url: str) -> None:
    assert ApiClient(base_url, token=OPAQUE_AUTH_VALUE).has_token


@pytest.mark.parametrize(
    "base_url",
    [
        "http://agent.example",
        "http://127.0.0.1.agent.example",
        "http://localhost.agent.example",
        "http://192.168.1.20:8000",
        "http://[2001:db8::1]:8000",
    ],
)
def test_api_client_refuses_a_token_over_plain_http_to_any_other_host(base_url: str) -> None:
    client = ApiClient(base_url)
    with pytest.raises(ConfigurationError, match="require HTTPS"):
        client.set_token(OPAQUE_AUTH_VALUE)
    assert not client.has_token


def test_api_client_trims_a_supplied_token_and_sends_none_once_cleared() -> None:
    opener = FakeOpener([FakeResponse(b"{}"), FakeResponse(b"{}"), FakeResponse(b"{}")])
    client = ApiClient("https://agent.example", token=f"  {OPAQUE_AUTH_VALUE}\n", opener=opener)

    client.health_ready()
    client.set_token("   ")
    assert not client.has_token
    client.health_ready()
    client.set_token(None)
    client.health_ready()

    trimmed, blank, cleared = opener.requests
    assert trimmed.get_header("Authorization") == f"Bearer {OPAQUE_AUTH_VALUE}"
    assert blank.get_header("Authorization") is None
    assert cleared.get_header("Authorization") is None


def test_api_client_builds_every_route_with_escaped_identifiers() -> None:
    opener = FakeOpener([FakeResponse(b"{}") for _ in range(9)])
    client = ApiClient("https://agent.example/base/", opener=opener)
    hostile = "../runs/x?y#z"
    escaped = "..%2Fruns%2Fx%3Fy%23z"

    client.health_ready()
    client.create_session("research")
    client.get_session(hostile)
    client.get_run(hostile)
    client.cancel_run(hostile)
    client.deliver_input(hostile, "Use the EU region.", "question-1")
    client.deliver_input(hostile, "Continue.", None)
    client.get_approval(hostile)
    client.resolve_approval(hostile, "deny", "too risky")

    observed = [
        (request.get_method(), request.full_url, request.data, request.get_header("Content-type"))
        for request in opener.requests
    ]
    root = "https://agent.example/base"
    text = '{"content":[{"text":"%s","type":"text"}]'
    assert observed == [
        ("GET", f"{root}/health/ready", None, None),
        (
            "POST",
            f"{root}/v1/sessions",
            b'{"agent_id":"research","metadata":{}}',
            "application/json",
        ),
        ("GET", f"{root}/v1/sessions/{escaped}", None, None),
        ("GET", f"{root}/v1/runs/{escaped}", None, None),
        ("POST", f"{root}/v1/runs/{escaped}/cancel", None, None),
        (
            "POST",
            f"{root}/v1/runs/{escaped}/input",
            (text % "Use the EU region." + ',"question_id":"question-1"}').encode(),
            "application/json",
        ),
        (
            "POST",
            f"{root}/v1/runs/{escaped}/input",
            (text % "Continue." + "}").encode(),
            "application/json",
        ),
        ("GET", f"{root}/v1/approvals/{escaped}", None, None),
        (
            "POST",
            f"{root}/v1/approvals/{escaped}/resolve",
            b'{"decision":"deny","reason":"too risky"}',
            "application/json",
        ),
    ]
    assert all(request.get_header("Accept") == "application/json" for request in opener.requests)
    assert all(request.get_header("Authorization") is None for request in opener.requests)


def test_api_client_omits_an_empty_approval_reason_and_sends_text_as_utf8() -> None:
    opener = FakeOpener([FakeResponse(b"{}"), FakeResponse(b"{}"), FakeResponse(b"{}")])
    client = ApiClient("https://agent.example", opener=opener)

    client.resolve_approval("approval-1", "approve_once")
    client.resolve_approval("approval-1", "deny", "")
    client.submit_message("session-1", "Grüße, 東京", idempotency_key="message-key")

    approve, deny, message = opener.requests
    assert approve.data == b'{"decision":"approve_once"}'
    assert deny.data == b'{"decision":"deny"}'
    assert message.data == '{"content":[{"text":"Grüße, 東京","type":"text"}]}'.encode()


def test_api_client_generates_a_fresh_idempotency_key_for_each_unkeyed_message() -> None:
    opener = FakeOpener([FakeResponse(b"{}"), FakeResponse(b"{}")])
    client = ApiClient("https://agent.example", opener=opener)

    client.submit_message("session-1", "first")
    client.submit_message("session-1", "second")

    keys = [request.get_header("Idempotency-key") for request in opener.requests]
    assert len({UUID(cast(str, key)) for key in keys}) == 2


def test_api_client_applies_its_timeout_to_every_request(tmp_path: Path) -> None:
    timeouts: list[float] = []

    class TimedOpener(FakeOpener):
        def open(
            self, fullurl: Request, data: bytes | None = None, timeout: float = 0
        ) -> FakeResponse:
            timeouts.append(timeout)
            return super().open(fullurl, data, timeout)

    opener = TimedOpener(
        [
            FakeResponse(b"{}"),
            _artifact_metadata("report.txt", 2),
            FakeResponse(b"ok"),
            FakeResponse(b""),
        ]
    )
    client = ApiClient("https://agent.example", timeout_seconds=30.0, opener=opener)

    client.health_ready()
    client.download_artifact("artifact-1", tmp_path)
    assert list(client.stream_events("run-1")) == []

    assert timeouts == [30.0, 30.0, 30.0, 30.0]


# --- Response and error mapping -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<html>It works</html>", "not valid UTF-8 JSON"),
        (b"\xff\xfe", "not valid UTF-8 JSON"),
        (b"", "not valid UTF-8 JSON"),
        (b'["ready"]', "not a JSON object"),
        (b"null", "not a JSON object"),
        (b" " * (MAX_JSON_RESPONSE_BYTES + 1), "safety limit"),
    ],
    ids=["html", "not-utf8", "empty", "list", "null", "oversized"],
)
def test_api_client_refuses_a_response_outside_the_json_contract(body: bytes, message: str) -> None:
    client = ApiClient("https://agent.example", opener=FakeOpener([FakeResponse(body)]))

    with pytest.raises(ProtocolError, match=message):
        client.health_ready()


def _http_error(status: int, body: bytes) -> HTTPError:
    return HTTPError(
        "https://agent.example/v1/sessions", status, "Error", Message(), io.BytesIO(body)
    )


@pytest.mark.parametrize(
    "body",
    [
        b"<html>Bad gateway</html>",
        b"",
        b'{"detail":"Not Found"}',
        b'{"error":"unavailable"}',
        b'{"error":{"code":502,"message":"bad gateway"}}',
        b'{"error":{"code":"internal_error"}}',
        b'{"error":{"code":"internal_error","message":'
        + b'"'
        + b"x" * MAX_JSON_RESPONSE_BYTES
        + b'"}}',
    ],
    ids=["html", "empty", "no-error", "error-text", "numeric-code", "no-message", "oversized"],
)
def test_api_client_reduces_an_unstructured_error_to_its_status(body: bytes) -> None:
    client = ApiClient("https://agent.example", opener=FakeOpener([_http_error(502, body)]))

    with pytest.raises(ApiError) as raised:
        client.create_session()

    assert (raised.value.status, raised.value.code) == (502, "http_502")
    assert str(raised.value) == "http_502: API returned HTTP 502"
    assert raised.value.details == {}
    assert raised.value.request_id is None


def test_api_client_keeps_structured_error_details_and_ignores_malformed_ones() -> None:
    conflict = (
        b'{"error":{"code":"conflict","message":"a run is active",'
        b'"details":{"reason":"active_run_exists","run_id":"run-9"},"request_id":"request-3"}}'
    )
    loose = (
        b'{"error":{"code":"not_found","message":"no such run","details":"none","request_id":7}}'
    )
    client = ApiClient(
        "https://agent.example",
        opener=FakeOpener([_http_error(409, conflict), _http_error(404, loose)]),
    )

    with pytest.raises(ApiError) as first:
        client.submit_message("session-1", "hello")
    with pytest.raises(ApiError) as second:
        client.get_run("run-1")

    assert first.value.details == {"reason": "active_run_exists", "run_id": "run-9"}
    assert str(first.value) == "conflict: a run is active (request request-3)"
    assert (second.value.status, second.value.code) == (404, "not_found")
    assert second.value.details == {}
    assert str(second.value) == "not_found: no such run"


@pytest.mark.parametrize(
    "failure",
    [URLError("name resolution failed"), TimeoutError("timed out"), ConnectionResetError("reset")],
    ids=["url-error", "timeout", "reset"],
)
def test_api_client_reports_every_transport_failure_as_a_connection_failure(
    failure: OSError,
) -> None:
    client = ApiClient("https://agent.example", opener=FakeOpener([failure]))

    with pytest.raises(ConnectionFailureError, match="could not connect to API"):
        client.get_run("run-1")


# --- Event stream ---------------------------------------------------------------------------------


def test_event_stream_asks_for_sse_and_sends_no_cursor_on_a_first_connection() -> None:
    opener = FakeOpener([FakeResponse(b": heartbeat\n\n")])
    client = ApiClient("https://agent.example", token=OPAQUE_AUTH_VALUE, opener=opener)

    assert list(client.stream_events("run/1")) == []

    (request,) = opener.requests
    assert request.full_url == "https://agent.example/v1/runs/run%2F1/events"
    assert request.get_header("Accept") == "text/event-stream"
    assert request.get_header("Last-event-id") is None
    assert request.get_header("Authorization") == f"Bearer {OPAQUE_AUTH_VALUE}"


def test_event_stream_keeps_events_delivered_before_an_interruption() -> None:
    class DroppingResponse(FakeResponse):
        def __iter__(self) -> Iterator[bytes]:
            yield b"id: 3\n"
            yield b"event: tool.call.started\n"
            yield b'data: {"name":"math.calculate"}\n'
            yield b"\n"
            raise ConnectionResetError("peer reset")

    client = ApiClient("https://agent.example", opener=FakeOpener([DroppingResponse(b"")]))
    stream = client.stream_events("run-1")

    assert next(stream) == SSEEvent("tool.call.started", {"name": "math.calculate"}, 3)
    with pytest.raises(ConnectionFailureError, match="event stream was interrupted"):
        next(stream)


def test_event_stream_surfaces_api_and_protocol_errors_without_masking_them() -> None:
    missing = b'{"error":{"code":"not_found","message":"no such run"}}'
    client = ApiClient(
        "https://agent.example",
        opener=FakeOpener([_http_error(404, missing), FakeResponse(b"data: not json\n\n")]),
    )

    with pytest.raises(ApiError) as raised:
        list(client.stream_events("run-1"))
    assert raised.value.code == "not_found"
    with pytest.raises(ProtocolError, match="not valid JSON"):
        list(client.stream_events("run-1"))


def test_sse_parser_ignores_comments_unknown_fields_and_dataless_frames() -> None:
    events = list(
        parse_sse(
            [
                b"retry: 500\r\n",
                b"event: ignored.without.data\r\n",
                b"\r\n",
                b": keep-alive\r\n",
                b"id: 0\r\n",
                b'data:{"tight":true}\r\n',
                b"\r\n",
            ]
        )
    )

    assert events == [SSEEvent("message", {"tight": True}, 0)]


# --- Chat behaviour -------------------------------------------------------------------------------


class _RecordingChatApi(ScriptedChatApi):
    """Scripted streams, keyed by connection number, with every call recorded."""

    def __init__(self, streams: list[list[SSEEvent | Exception]]) -> None:
        super().__init__()
        self.streams = streams
        self.cancelled: list[str] = []
        self.keys: list[str | None] = []
        self.watched: list[str] = []

    def cancel_run(self, run_id: str) -> dict[str, object]:
        self.cancelled.append(run_id)
        return super().cancel_run(run_id)

    def submit_message(
        self, session_id: str, text: str, *, idempotency_key: str | None = None
    ) -> dict[str, object]:
        self.keys.append(idempotency_key)
        return {"run_id": "run-1", "status": "QUEUED"}

    def stream_events(self, run_id: str, last_event_id: int | None = None) -> Iterator[SSEEvent]:
        self.watched.append(run_id)
        self.stream_calls.append(last_event_id)
        for item in self.streams.pop(0):
            if isinstance(item, Exception):
                raise item
            yield item


def _completed(text: str = "Done.", event_id: int = 99) -> SSEEvent:
    message = {"kind": "assistant", "content": [{"kind": "text", "text": text}]}
    return SSEEvent("run.completed", {"final_message": message}, event_id)


def _application(
    api: ScriptedChatApi, answers: list[str | BaseException] | None = None
) -> tuple[ChatApplication, io.StringIO, io.StringIO, list[float], list[str]]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    delays: list[float] = []
    labels: list[str] = []
    pending = list(answers or [])

    def read_line(label: str) -> str:
        labels.append(label)
        answer = pending.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    application = ChatApplication(
        cast(ChatApi, api), Console(stdout, stderr, read_line=read_line), sleeper=delays.append
    )
    return application, stdout, stderr, delays, labels


def test_send_reuses_one_idempotency_key_when_the_submission_connection_fails() -> None:
    class FlakySubmitApi(_RecordingChatApi):
        def submit_message(
            self, session_id: str, text: str, *, idempotency_key: str | None = None
        ) -> dict[str, object]:
            self.keys.append(idempotency_key)
            if len(self.keys) < 3:
                raise ConnectionFailureError("connection reset during submission")
            return {"run_id": "run-1", "status": "QUEUED"}

    api = FlakySubmitApi([[_completed()]])
    application, stdout, _stderr, delays, _labels = _application(api)

    assert application.send("help") == "COMPLETED"

    assert len(api.keys) == 3
    assert len(set(api.keys)) == 1 and api.keys[0]
    assert delays == [0.25, 0.5]
    assert "assistant> Done." in stdout.getvalue()


def test_send_gives_up_after_three_failed_submissions_without_watching_anything() -> None:
    class DownApi(_RecordingChatApi):
        def submit_message(
            self, session_id: str, text: str, *, idempotency_key: str | None = None
        ) -> dict[str, object]:
            self.keys.append(idempotency_key)
            raise ConnectionFailureError("still down")

    api = DownApi([])
    application, _stdout, _stderr, delays, _labels = _application(api)

    with pytest.raises(ConnectionFailureError, match="still down"):
        application.send("help")

    assert len(api.keys) == 3 and len(set(api.keys)) == 1
    assert delays == [0.25, 0.5]
    assert api.watched == []


def test_send_attaches_to_the_run_a_conflict_names_and_raises_any_other_api_error() -> None:
    class ConflictApi(_RecordingChatApi):
        def __init__(self, error: ApiError) -> None:
            super().__init__([[_completed("Earlier answer.")]])
            self.error = error

        def submit_message(
            self, session_id: str, text: str, *, idempotency_key: str | None = None
        ) -> dict[str, object]:
            raise self.error

    active = ConflictApi(
        ApiError(
            status=409,
            code="conflict",
            message="a run is active",
            details={"reason": "active_run_exists", "run_id": "run-9"},
        )
    )
    application, stdout, _stderr, _delays, _labels = _application(active)
    assert application.send("help") == "COMPLETED"
    assert active.watched == ["run-9"]
    assert "Attaching to active run run-9" in stdout.getvalue()

    for error in (
        ApiError(status=409, code="conflict", message="stale", details={"reason": "stale_write"}),
        ApiError(status=409, code="conflict", message="x", details={"reason": "active_run_exists"}),
        ApiError(status=403, code="authorization_error", message="forbidden"),
    ):
        refused = ConflictApi(error)
        application, _stdout, _stderr, _delays, _labels = _application(refused)
        with pytest.raises(ApiError) as raised:
            application.send("help")
        assert raised.value is error
        assert refused.watched == []


def test_send_refuses_a_submission_response_without_a_run() -> None:
    class RunlessApi(_RecordingChatApi):
        def submit_message(
            self, session_id: str, text: str, *, idempotency_key: str | None = None
        ) -> dict[str, object]:
            return {"status": "QUEUED"}

    application, _stdout, _stderr, _delays, _labels = _application(RunlessApi([]))

    with pytest.raises(ProtocolError, match="omitted run_id"):
        application.send("help")


def test_opening_a_session_attaches_to_its_active_run_before_prompting() -> None:
    class ActiveSessionApi(_RecordingChatApi):
        def get_session(self, session_id: str) -> dict[str, object]:
            return {"id": session_id, "active_run_id": "run-7"}

    api = ActiveSessionApi([[_completed("Still here.")]])
    stdout = io.StringIO()
    application = ChatApplication(
        cast(ChatApi, api), Console(stdout, io.StringIO()), session_id="session-4"
    )

    assert application.open_session() == "session-4"

    assert api.watched == ["run-7"]
    assert stdout.getvalue().splitlines() == [
        "Resumed session session-4",
        "Attaching to active run run-7",
        "assistant> Still here.",
    ]


def test_opening_a_session_refuses_a_created_session_without_an_identifier() -> None:
    class NamelessApi(_RecordingChatApi):
        def create_session(self, agent_id: str = "general") -> dict[str, object]:
            return {"active_run_id": None}

    application, _stdout, _stderr, _delays, _labels = _application(NamelessApi([]))

    with pytest.raises(ProtocolError, match="omitted id"):
        application.open_session()
    assert application.session_id is None


def test_an_approval_can_be_denied_with_a_reason_after_an_unrecognized_answer() -> None:
    api = _RecordingChatApi(
        [[SSEEvent("approval.requested", {"approval_id": "approval-1"}, 1), _completed()]]
    )
    application, stdout, stderr, _delays, labels = _application(
        api, ["maybe", " DENY ", " too risky "]
    )

    assert application.watch_run("run-1") == "COMPLETED"

    assert api.resolutions == [("approval-1", "deny", "too risky")]
    assert "[approval] Write the report (risk: MEDIUM)" in stdout.getvalue()
    assert "Enter a to approve or d to deny." in stderr.getvalue()
    assert labels == [
        "Approve once or deny? [a/d] ",
        "Approve once or deny? [a/d] ",
        "Reason (optional): ",
    ]


def test_a_denial_without_a_reason_sends_none() -> None:
    api = _RecordingChatApi(
        [[SSEEvent("approval.requested", {"approval_id": "approval-1"}, 1), _completed()]]
    )
    application, _stdout, _stderr, _delays, _labels = _application(api, ["d", "   "])

    assert application.watch_run("run-1") == "COMPLETED"
    assert api.resolutions == [("approval-1", "deny", None)]


@pytest.mark.parametrize(
    "suspension",
    [
        SSEEvent("approval.requested", {"approval_id": "approval-1"}, 1),
        SSEEvent("run.waiting_for_user", {"question_id": "question-1"}, 1),
    ],
    ids=["approval", "question"],
)
def test_closed_input_at_a_suspension_requests_cancellation_and_decides_nothing(
    suspension: SSEEvent,
) -> None:
    api = _RecordingChatApi([[suspension, SSEEvent("run.cancelled", {}, 2)]])
    application, _stdout, stderr, _delays, _labels = _application(api, [EOFError()])

    assert application.watch_run("run-1") == "CANCELLED"

    assert api.cancelled == ["run-1"]
    assert api.resolutions == []
    assert api.delivered == []
    assert stderr.getvalue().splitlines() == [
        "Input closed; cancellation requested.",
        "Run cancelled.",
    ]


def test_a_question_shows_the_latest_open_question_and_a_blank_answer_defers() -> None:
    api = _RecordingChatApi(
        [
            [
                SSEEvent(
                    "context.working_state.updated",
                    {"working_state": {"open_questions": ["Old one?", "Which region?"]}},
                    1,
                ),
                SSEEvent("run.waiting_for_user", {"question_id": 7}, 2),
                SSEEvent("run.waiting_for_user", {}, 3),
                _completed(),
            ]
        ]
    )
    application, _stdout, _stderr, _delays, labels = _application(api, ["  ", "EU"])

    assert application.watch_run("run-1") == "COMPLETED"

    assert labels == [
        "agent asks> Which region?\nyou> ",
        "agent asks> The agent needs more information.\nyou> ",
    ]
    assert api.delivered == [
        ("run-1", "Please continue with your best judgment.", None),
        ("run-1", "EU", None),
    ]


def test_a_stream_overflow_replays_from_the_sequence_the_server_names() -> None:
    api = _RecordingChatApi(
        [
            [
                SSEEvent("tool.call.started", {"name": "math.calculate"}, 5),
                SSEEvent("stream.overflow", {"last_sequence": 40}),
            ],
            [SSEEvent("stream.overflow", {"last_sequence": 12})],
            [SSEEvent("stream.overflow", {"last_sequence": "later"})],
            [_completed()],
        ]
    )
    application, _stdout, stderr, delays, _labels = _application(api)

    assert application.watch_run("run-1") == "COMPLETED"

    # The cursor never moves backwards, and a malformed sequence leaves it alone.
    assert api.stream_calls == [None, 40, 40, 40]
    assert stderr.getvalue().count("Event stream overflowed; replaying from durable history.") == 3
    assert delays == [0.25, 0.25, 0.25]


def test_reconnect_delays_double_to_a_cap_and_stop_at_the_consecutive_limit() -> None:
    failures: list[list[SSEEvent | Exception]] = [
        [ConnectionFailureError("event stream was interrupted")] for _ in range(8)
    ]
    api = _RecordingChatApi(failures)
    stdout = io.StringIO()
    delays: list[float] = []
    application = ChatApplication(
        cast(ChatApi, api),
        Console(stdout, io.StringIO()),
        sleeper=delays.append,
        max_reconnect_attempts=6,
    )

    with pytest.raises(ConnectionFailureError, match="reconnect limit"):
        application.watch_run("run-1")

    assert delays == [0.25, 0.5, 1.0, 2.0, 4.0, 4.0]
    assert api.stream_calls == [None] * 7


def test_a_stream_that_ends_without_a_terminal_event_reconnects_from_its_cursor() -> None:
    api = _RecordingChatApi(
        [
            [SSEEvent("tool.call.started", {"name": "math.calculate"}, 3)],
            [SSEEvent("message.delta", {"text": "partial"})],
            [_completed("Whole answer.")],
        ]
    )
    application, stdout, stderr, _delays, _labels = _application(api)

    assert application.watch_run("run-1") == "COMPLETED"

    assert api.stream_calls == [None, 3, 3]
    assert stderr.getvalue().count("reconnecting from 3") == 2
    # The durable answer replaces the partial transient text instead of being lost behind it.
    assert stdout.getvalue().endswith("assistant> partial\nassistant> Whole answer.\n")


def test_the_final_transcript_comes_from_the_durable_message_and_lists_its_artifacts() -> None:
    durable = {
        "kind": "assistant",
        "content": [
            {"kind": "text", "text": "Here is the report."},
            {"kind": "file", "artifact_id": "artifact-1", "filename": "report.pdf"},
            {"kind": "image", "artifact_id": "artifact-2"},
            {"kind": "file", "filename": "no-identifier.txt"},
            {"kind": "tool_use", "artifact_id": "artifact-3"},
        ],
    }
    api = _RecordingChatApi(
        [
            [
                SSEEvent("message.delta", {"text": "Here is"}),
                SSEEvent("message.delta", {"text": 7}),
                SSEEvent("assistant.message.completed", {"message": durable}, 1),
                SSEEvent("run.completed", {}, 2),
            ]
        ]
    )
    application, stdout, _stderr, _delays, _labels = _application(api)

    assert application.watch_run("run-1") == "COMPLETED"

    assert stdout.getvalue() == (
        "assistant> Here is\n"
        "assistant> Here is the report.\n"
        "[artifact] report.pdf: artifact-1\n"
        "[artifact] image: artifact-2\n"
    )


@pytest.mark.parametrize(
    ("terminal", "expected"),
    [
        (SSEEvent("run.cancelled", {}, 1), "Run cancelled.\n"),
        (
            SSEEvent("run.failed", {"failure": {"reason": "step_limit_exceeded"}}, 1),
            "Run failed: step_limit_exceeded\n",
        ),
        (SSEEvent("run.failed", {"failure": "opaque"}, 1), "Run failed: unknown error\n"),
        (
            SSEEvent(
                "run.failed",
                {
                    "failure": {
                        "message": "the model provider rejected the request",
                        "details": {
                            "http_status": 9000,
                            "provider_code": "bad code\x1b[31m",
                            "provider_parameter": "a" * 129,
                        },
                    }
                },
                1,
            ),
            "Run failed: the model provider rejected the request\n",
        ),
    ],
    ids=["cancelled", "reason-only", "unstructured", "unsafe-diagnostics"],
)
def test_a_run_that_does_not_complete_exits_nonzero_with_one_plain_line(
    terminal: SSEEvent, expected: str
) -> None:
    api = _RecordingChatApi([[SSEEvent("message.delta", {"text": "Working"}), terminal]])
    application, stdout, stderr, _delays, _labels = _application(api)

    assert application.run(once="help") == 1

    assert stderr.getvalue() == expected
    assert stdout.getvalue() == "Created session session-1\nassistant> Working\n"
    assert api.watched == ["run-1"]


def test_the_interactive_loop_skips_blank_lines_survives_an_interrupt_and_ends_at_eof() -> None:
    class InterruptedApi(_RecordingChatApi):
        def stream_events(
            self, run_id: str, last_event_id: int | None = None
        ) -> Iterator[SSEEvent]:
            if not self.watched:
                self.watched.append(run_id)
                raise KeyboardInterrupt
            return super().stream_events(run_id, last_event_id)

    api = InterruptedApi([[_completed("Second try.")]])
    application, stdout, stderr, _delays, labels = _application(
        api, ["", "   ", "first", "second", EOFError()]
    )

    assert application.run() == 0

    assert labels == ["you> "] * 5
    assert stderr.getvalue() == "Interrupted.\n"
    assert "assistant> Second try." in stdout.getvalue()
    assert stdout.getvalue().endswith("\n\n")
    assert len(api.keys) == 2 and api.keys[0] != api.keys[1]


# --- Entry point ----------------------------------------------------------------------------------


class _EntryClient:
    def __init__(self, outcomes: list[dict[str, object] | BaseException], has_token: bool) -> None:
        self.outcomes = outcomes
        self.has_token = has_token
        self.tokens: list[str | None] = []

    def health_ready(self) -> dict[str, object]:
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def set_token(self, token: str | None) -> None:
        self.tokens.append(token)
        self.has_token = bool(token)


def _enter(
    monkeypatch: pytest.MonkeyPatch,
    client: _EntryClient,
    *,
    interactive: bool,
    arguments: list[str] | None = None,
    run: Callable[[object, _EntryClient], int] = lambda _args, _client: 0,
) -> tuple[int, list[tuple[tuple[object, ...], dict[str, object]]], list[str]]:
    constructed: list[tuple[tuple[object, ...], dict[str, object]]] = []
    prompts: list[str] = []

    def construct(*args: object, **kwargs: object) -> _EntryClient:
        constructed.append((args, kwargs))
        return client

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return OPAQUE_AUTH_VALUE

    monkeypatch.setattr(client_main, "ApiClient", construct)
    monkeypatch.setattr(getpass, "getpass", ask)
    monkeypatch.setattr(sys, "stdin", type("Input", (), {"isatty": lambda self: interactive})())
    monkeypatch.setattr(client_main, "_run", run)
    return client_main.main(arguments or []), constructed, prompts


def _unauthenticated() -> ApiError:
    return ApiError(status=401, code="authentication_error", message="authentication failed")


def test_client_main_reads_the_url_and_token_from_the_environment_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VEETBOT_API_URL", "https://agent.example")
    monkeypatch.setenv("VEETBOT_API_TOKEN", OPAQUE_AUTH_VALUE)
    client = _EntryClient([{"status": "ready"}], has_token=True)

    status, constructed, prompts = _enter(monkeypatch, client, interactive=True)

    assert status == 0
    assert constructed == [(("https://agent.example",), {"token": OPAQUE_AUTH_VALUE})]
    assert prompts == []
    with pytest.raises(SystemExit):
        client_main.main(["--token", OPAQUE_AUTH_VALUE])


def test_client_main_defaults_to_the_local_development_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VEETBOT_API_URL", raising=False)
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    client = _EntryClient([{"status": "ready"}], has_token=False)

    status, constructed, _prompts = _enter(monkeypatch, client, interactive=False)

    assert status == 0
    assert constructed == [(("http://127.0.0.1:8000",), {"token": None})]


@pytest.mark.parametrize(
    ("interactive", "has_token"),
    [(False, False), (True, True)],
    ids=["no-terminal", "token-already-supplied"],
)
def test_client_main_never_prompts_without_a_terminal_or_over_a_refused_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interactive: bool,
    has_token: bool,
) -> None:
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    client = _EntryClient([_unauthenticated()], has_token=has_token)

    status, _constructed, prompts = _enter(monkeypatch, client, interactive=interactive)

    assert status == 1
    assert prompts == []
    assert client.tokens == []
    assert capsys.readouterr().err == "authentication_error: authentication failed\n"


def test_client_main_stops_when_the_prompted_token_is_refused_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    client = _EntryClient([_unauthenticated(), _unauthenticated()], has_token=False)

    status, _constructed, prompts = _enter(monkeypatch, client, interactive=True)

    assert status == 1
    assert prompts == ["API token: "]
    assert client.tokens == [OPAQUE_AUTH_VALUE]
    captured = capsys.readouterr()
    assert captured.err == "authentication_error: authentication failed\n"
    assert OPAQUE_AUTH_VALUE not in captured.err + captured.out


def test_client_main_prompts_when_the_first_authenticated_request_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness is unauthenticated, so a token-mode API refuses the session request instead."""
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    client = _EntryClient([{"status": "ready"}, {"status": "ready"}], has_token=False)
    attempts: list[bool] = []

    def run(_args: object, api: _EntryClient) -> int:
        attempts.append(api.has_token)
        if not api.has_token:
            raise _unauthenticated()
        return 0

    status, _constructed, prompts = _enter(monkeypatch, client, interactive=True, run=run)

    assert status == 0
    assert prompts == ["API token: "]
    assert client.tokens == [OPAQUE_AUTH_VALUE]
    assert attempts == [False, True]


@pytest.mark.parametrize(
    ("interactive", "has_token", "attempts"),
    [(True, False, 2), (False, False, 1), (True, True, 1)],
    ids=["prompted-token-refused", "no-terminal", "token-already-supplied"],
)
def test_client_main_asks_for_a_token_at_most_once_and_only_when_none_was_tried(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interactive: bool,
    has_token: bool,
    attempts: int,
) -> None:
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    client = _EntryClient([{"status": "ready"}, {"status": "ready"}], has_token=has_token)
    calls: list[object] = []

    def run(args: object, _api: _EntryClient) -> int:
        calls.append(args)
        raise _unauthenticated()

    status, _constructed, prompts = _enter(monkeypatch, client, interactive=interactive, run=run)

    assert status == 1
    assert len(calls) == attempts
    assert len(prompts) == attempts - 1
    captured = capsys.readouterr()
    assert captured.err == "authentication_error: authentication failed\n"
    assert OPAQUE_AUTH_VALUE not in captured.err + captured.out


@pytest.mark.parametrize(
    ("outcome", "status", "message"),
    [
        ({"status": "starting"}, 1, "API is not ready\n"),
        ({}, 1, "API is not ready\n"),
        (
            ApiError(status=503, code="service_unavailable", message="database unavailable"),
            1,
            "service_unavailable: database unavailable\n",
        ),
        (ConnectionFailureError("could not connect to API"), 1, "could not connect to API\n"),
        (ConfigurationError("bearer tokens require HTTPS"), 1, "bearer tokens require HTTPS\n"),
        (KeyboardInterrupt(), 130, "Interrupted.\n"),
    ],
    ids=["starting", "no-status", "unavailable", "unreachable", "unsafe", "interrupted"],
)
def test_client_main_reports_a_failed_start_in_one_line_and_exits_by_kind(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: dict[str, object] | BaseException,
    status: int,
    message: str,
) -> None:
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    client = _EntryClient([outcome], has_token=False)

    observed, _constructed, prompts = _enter(monkeypatch, client, interactive=True)

    assert observed == status
    assert prompts == []
    assert capsys.readouterr().err == message
