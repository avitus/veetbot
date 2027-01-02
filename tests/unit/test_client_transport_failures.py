"""Every transport failure reaches the downloadable client's caller as a typed error.

`docs/client.md` promises that the client reconnects after a disconnect and
reuses one idempotency key when a submission connection fails. Both depend on
`ConnectionFailureError`; an interruption that escapes as a raw `http.client` or
socket exception skips the reconnect and ends the terminal session with a traceback.
"""

from __future__ import annotations

import http.client
import io
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from client.veetbot_client.api import ApiClient, ApiError, ClientError, ConnectionFailureError
from client.veetbot_client.chat import ChatApi, ChatApplication, Console

INTERRUPTED = "connection to API at https://agent.example was interrupted; retry the request"


class ScriptedResponse:
    """A response whose reads and line iteration follow a script of bytes and failures."""

    status = 200

    def __init__(self, *, reads: list[bytes | Exception], lines: list[bytes | Exception]) -> None:
        self._reads = reads
        self._lines = lines

    def read(self, amount: int = -1) -> bytes:
        del amount
        if not self._reads:
            return b""
        step = self._reads.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def __iter__(self) -> Iterator[bytes]:
        for step in self._lines:
            if isinstance(step, Exception):
                raise step
            yield step

    def __enter__(self) -> ScriptedResponse:
        return self

    def __exit__(self, *exc_info: object) -> None:
        del exc_info


def _body(*reads: bytes | Exception) -> ScriptedResponse:
    return ScriptedResponse(reads=list(reads), lines=[])


def _stream(*lines: bytes | Exception) -> ScriptedResponse:
    return ScriptedResponse(reads=[], lines=list(lines))


class ScriptedOpener:
    def __init__(self, responses: list[ScriptedResponse | Exception]) -> None:
        self.responses = responses
        self.requests: list[Request] = []

    def open(
        self, fullurl: Request, data: bytes | None = None, timeout: float = 0
    ) -> ScriptedResponse:
        del data, timeout
        self.requests.append(fullurl)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _client(*responses: ScriptedResponse | Exception) -> tuple[ApiClient, ScriptedOpener]:
    opener = ScriptedOpener(list(responses))
    return ApiClient("https://agent.example", opener=cast(Any, opener)), opener


TRANSPORT_FAILURES = [
    http.client.IncompleteRead(b"", 12),
    http.client.RemoteDisconnected("closed without response"),
    TimeoutError("timed out"),
    ConnectionResetError("reset by peer"),
]
FAILURE_IDS = ["incomplete-read", "remote-disconnected", "timeout", "reset"]


@pytest.mark.parametrize("failure", TRANSPORT_FAILURES, ids=FAILURE_IDS)
def test_stream_cut_between_frames_is_a_connection_failure(failure: Exception) -> None:
    client, _ = _client(
        _stream(b"id: 4\n", b"event: tool.call.started\n", b'data: {"name":"t"}\n', b"\n", failure)
    )

    stream = client.stream_events("run-1")
    assert next(stream).event_id == 4
    with pytest.raises(ConnectionFailureError, match="event stream was interrupted"):
        next(stream)


def test_chat_resumes_from_the_last_persisted_event_after_a_cut_chunked_stream() -> None:
    client, opener = _client(
        _stream(
            b"id: 4\n",
            b"event: tool.call.started\n",
            b'data: {"name":"math.calculate"}\n',
            b"\n",
            http.client.IncompleteRead(b"", 12),
        ),
        _stream(
            b"id: 9\n",
            b"event: run.completed\n",
            b'data: {"final_message":{"kind":"assistant","content":[]}}\n',
            b"\n",
        ),
    )
    stderr = io.StringIO()
    application = ChatApplication(
        cast(ChatApi, client), Console(io.StringIO(), stderr), sleeper=lambda _seconds: None
    )

    assert application.watch_run("run-1") == "COMPLETED"

    first, second = opener.requests
    assert first.get_header("Last-event-id") is None
    assert second.get_header("Last-event-id") == "4"
    assert "reconnecting from 4" in stderr.getvalue()


@pytest.mark.parametrize("failure", TRANSPORT_FAILURES, ids=FAILURE_IDS)
def test_response_body_cut_while_reading_is_a_connection_failure(failure: Exception) -> None:
    client, _ = _client(_body(failure))

    with pytest.raises(ConnectionFailureError) as raised:
        client.get_run("run-1")

    assert str(raised.value) == INTERRUPTED


@pytest.mark.parametrize(
    "failure",
    [http.client.BadStatusLine("garbage"), http.client.LineTooLong("header line")],
    ids=["bad-status-line", "line-too-long"],
)
def test_unreadable_http_response_is_a_connection_failure(failure: Exception) -> None:
    client, _ = _client(failure)

    with pytest.raises(ConnectionFailureError, match="could not connect to API"):
        client.health_ready()


def test_error_body_cut_mid_read_still_reports_the_http_status() -> None:
    class CutErrorBody:
        def read(self, amount: int = -1) -> bytes:
            del amount
            raise http.client.IncompleteRead(b"", 40)

        def close(self) -> None:
            return None

    error = HTTPError(
        "https://agent.example/v1/runs/run-1",
        503,
        "Unavailable",
        Message(),
        cast(Any, CutErrorBody()),
    )
    client, _ = _client(error)

    with pytest.raises(ApiError) as raised:
        client.get_run("run-1")

    assert (raised.value.status, raised.value.code) == (503, "http_503")


def test_download_cut_mid_body_is_a_connection_failure_and_leaves_no_partial_file(
    tmp_path: Path,
) -> None:
    client, _ = _client(
        _body(b'{"id":"artifact-1","name":"report.txt","size_bytes":8}'),
        _body(b"part", http.client.IncompleteRead(b"", 4)),
    )

    with pytest.raises(ConnectionFailureError) as raised:
        client.download_artifact("artifact-1", tmp_path)

    assert str(raised.value) == INTERRUPTED
    assert list(tmp_path.iterdir()) == []


def test_a_full_disk_during_download_is_not_reported_as_a_network_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _client(
        _body(b'{"id":"artifact-1","name":"report.txt","size_bytes":4}'),
        _body(b"part"),
    )
    opened = Path.open

    class FullDisk:
        def __init__(self, file: Any) -> None:
            self._file = file

        def __enter__(self) -> FullDisk:
            return self

        def __exit__(self, *exc_info: object) -> None:
            del exc_info
            self._file.close()

        def write(self, chunk: bytes) -> int:
            del chunk
            raise OSError(28, "No space left on device")

    def full(self: Path, *args: Any, **kwargs: Any) -> Any:
        return FullDisk(opened(self, *args, **kwargs))

    monkeypatch.setattr(Path, "open", full)

    with pytest.raises(ClientError) as raised:
        client.download_artifact("artifact-1", tmp_path)

    assert not isinstance(raised.value, ConnectionFailureError)
    assert str(raised.value) == f"cannot write {tmp_path / 'report.txt'}: No space left on device"
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []
