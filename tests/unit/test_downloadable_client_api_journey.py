"""The shipped client against the real HTTP API, over a real HTTP/1.1 connection.

Every other client test substitutes the opener or the API. Here uvicorn serves the real
application and the client's own urllib stack speaks to it, so request building, error
mapping, the event stream and the entry point are exercised together (docs/client.md).
Static tests may not open TCP sockets, so the server listens on a Unix socket: the socket
family is the only substitution.
"""

from __future__ import annotations

import asyncio
import getpass
import http.client
import io
import socket
import sys
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer
from types import MappingProxyType
from typing import Any, cast
from urllib.request import HTTPHandler, ProxyHandler, Request, build_opener
from uuid import UUID, uuid4

import pytest
import uvicorn
from pydantic import SecretStr

from agent_core.api import create_app
from agent_core.bootstrap import Composition, build
from agent_core.config import AuthMode, DeploymentMode, SandboxMechanism, Settings
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.policy.scopes import PLATFORM_SCOPES
from client.veetbot_client import __main__ as client_main
from client.veetbot_client.api import (
    ApiClient,
    ApiError,
    _NoRedirectHandler,
    _Opener,
)
from client.veetbot_client.chat import ChatApi, ChatApplication, Console

OPAQUE_AUTH_VALUE = "-".join(("journey", "bearer", "value"))
API_URL = "http://localhost"


class _UnixConnection(http.client.HTTPConnection):
    """An ordinary HTTP/1.1 connection whose transport is a Unix socket."""

    def __init__(self, host: str, path: str, timeout: float | None = None) -> None:
        super().__init__(host, timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class _UnixHandler(HTTPHandler):
    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path

    def http_open(self, req: Request) -> http.client.HTTPResponse:
        def connection(host: str, timeout: float | None = None) -> _UnixConnection:
            return _UnixConnection(host, self._path, timeout)

        return self.do_open(cast(Any, connection), req)


def _opener(path: str) -> _Opener:
    """The client's own opener, redirect refusal included, over the Unix socket."""
    return cast(_Opener, build_opener(ProxyHandler({}), _UnixHandler(path), _NoRedirectHandler()))


def _settings(root: Path, *, auth_mode: AuthMode) -> Settings:
    token = auth_mode is AuthMode.TOKEN
    return Settings(
        database_url="postgresql+asyncpg://unused/agent",
        deployment_mode=DeploymentMode.DEVELOPMENT,
        auth_mode=auth_mode,
        auth_token=SecretStr(OPAQUE_AUTH_VALUE) if token else None,
        sandbox=SandboxMechanism.MICROVM if token else SandboxMechanism.FAKE,
        config_dir=None,
        credentials=MappingProxyType({}),
        interpolation=MappingProxyType({"OPENAI_MODEL": ""}),
        artifact_root=root / "artifacts",
        auth_tenant_id="local",
        auth_principal_id="local-user",
        auth_roles=frozenset({"user"}),
        auth_scopes=PLATFORM_SCOPES,
    )


@asynccontextmanager
async def _served_api(
    script: FakeModelScript, *, auth_mode: AuthMode = AuthMode.DEV
) -> AsyncIterator[tuple[str, Composition]]:
    """Serve the real application on a Unix socket for the duration of one journey."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = f"{directory}/api.sock"
        async with build(
            settings=_settings(root, auth_mode=AuthMode.DEV), sequential_ids=True, script=script
        ) as composition:
            api = create_app(
                composition.services,
                _settings(root, auth_mode=auth_mode),
                composition.principal,
                composition.new_request_id,
                composition.readiness_probe,
            )

            async def loopback(scope: dict[str, Any], receive: Any, send: Any) -> None:
                # A Unix socket has no peer address; DEV authentication admits loopback.
                await api({**scope, "client": ("127.0.0.1", 0)}, receive, send)

            server = uvicorn.Server(
                uvicorn.Config(
                    cast(Any, loopback),
                    uds=path,
                    log_config=None,
                    lifespan="off",
                    timeout_graceful_shutdown=2,
                )
            )
            serving = asyncio.create_task(server.serve())
            try:
                async with asyncio.timeout(30):
                    while not server.started:
                        if serving.done():
                            await serving
                        await asyncio.sleep(0.01)
                yield path, composition
            finally:
                server.should_exit = True
                async with asyncio.timeout(30):
                    await serving


def _ask_then_answer() -> FakeModelScript:
    return FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="conversation.ask_user",
                        arguments={"question": "Which region should I use?"},
                        call_id="ask-region",
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="Using the EU region.", stop_reason=StopReason.END_TURN),
        ]
    )


async def test_the_client_asks_answers_and_finishes_a_run_against_the_real_api() -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()
    labels: list[str] = []

    def read_line(label: str) -> str:
        labels.append(label)
        return "Use the EU region."

    async with _served_api(_ask_then_answer()) as (path, composition):
        client = ApiClient(API_URL, opener=_opener(path))
        application = ChatApplication(
            cast(ChatApi, client),
            Console(stdout, stderr, read_line=read_line),
            sleeper=lambda _seconds: None,
        )

        ready = await asyncio.to_thread(client.health_ready)
        status = await asyncio.to_thread(lambda: application.run(once="Choose a region."))

        assert application.session_id is not None
        session = await asyncio.to_thread(client.get_session, application.session_id)
        sessions = await composition.services.sessions.list(composition.principal, 10, None)

    assert ready == {"status": "ready"}
    assert status == 0, stderr.getvalue()
    assert labels == ["agent asks> Which region should I use?\nyou> "]
    transcript = stdout.getvalue()
    lines = transcript.splitlines()
    assert lines[0] == f"Created session {application.session_id}"
    assert transcript.count("Using the EU region.") == 1, transcript
    # Transient text can reach a live stream before the durable tool event that preceded
    # it, so the order of these lines is not asserted; the answer is shown exactly once.
    assert {
        "[tool] conversation.ask_user: started",
        "[tool] conversation.ask_user: completed",
    } <= set(lines)
    assert "assistant> Using the EU region." in lines
    assert session["id"] == application.session_id
    assert session.get("active_run_id") is None
    assert [str(item.id) for item in sessions.items] == [application.session_id]


async def test_the_client_maps_the_real_apis_errors_and_resumes_a_session() -> None:
    script = FakeModelScript(turns=[ScriptedTurn(text="First answer.")])
    async with _served_api(script) as (path, _composition):
        client = ApiClient(API_URL, opener=_opener(path))
        created = await asyncio.to_thread(client.create_session)
        session_id = cast(str, created["id"])

        def missing_session() -> None:
            client.get_session(str(uuid4()))

        def missing_run() -> list[object]:
            return list(client.stream_events(str(uuid4())))

        with pytest.raises(ApiError) as session_error:
            await asyncio.to_thread(missing_session)
        with pytest.raises(ApiError) as stream_error:
            await asyncio.to_thread(missing_run)

        stdout = io.StringIO()
        resumed = ChatApplication(
            cast(ChatApi, client),
            Console(stdout, io.StringIO()),
            session_id=session_id,
            sleeper=lambda _seconds: None,
        )
        status = await asyncio.to_thread(lambda: resumed.run(once="Hello."))

    assert UUID(session_id)
    for raised in (session_error, stream_error):
        assert raised.value.status == 404
        assert raised.value.code == "not_found"
        assert raised.value.request_id
    assert status == 0
    assert stdout.getvalue().splitlines() == [
        f"Resumed session {session_id}",
        "assistant> First answer.",
    ]


def _enter(
    monkeypatch: pytest.MonkeyPatch, path: str, *, interactive: bool
) -> tuple[list[str], Callable[[], int]]:
    """Prepare the entry point with its own client; only the opener is supplied."""
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return OPAQUE_AUTH_VALUE

    def construct(base_url: str, *, token: str | None = None) -> ApiClient:
        return ApiClient(base_url, token=token, opener=_opener(path))

    monkeypatch.setattr(client_main, "ApiClient", construct)
    monkeypatch.setattr(getpass, "getpass", ask)
    monkeypatch.setattr(sys, "stdin", type("Input", (), {"isatty": lambda self: interactive})())

    def run() -> int:
        return client_main.main(["--api-url", API_URL, "--once", "Say hello."])

    return prompts, run


async def test_the_entry_point_completes_a_token_mode_run_with_the_environment_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("VEETBOT_API_TOKEN", OPAQUE_AUTH_VALUE)
    script = FakeModelScript(turns=[ScriptedTurn(text="Hello from the agent.")])
    async with _served_api(script, auth_mode=AuthMode.TOKEN) as (path, _composition):
        prompts, run = _enter(monkeypatch, path, interactive=False)
        status = await asyncio.to_thread(run)

    captured = capsys.readouterr()
    assert status == 0, captured.err
    assert prompts == []
    assert captured.out.splitlines()[-1] == "assistant> Hello from the agent."
    assert OPAQUE_AUTH_VALUE not in captured.out + captured.err


async def test_the_entry_point_prompts_for_the_token_a_token_mode_api_requires(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """docs/client.md, Connect: a 401 on an interactive terminal prompts without echoing."""
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    script = FakeModelScript(turns=[ScriptedTurn(text="Hello from the agent.")])
    async with _served_api(script, auth_mode=AuthMode.TOKEN) as (path, _composition):
        prompts, run = _enter(monkeypatch, path, interactive=True)
        status = await asyncio.to_thread(run)

    captured = capsys.readouterr()
    assert prompts == ["API token: "]
    assert status == 0, captured.err
    assert captured.out.splitlines()[-1] == "assistant> Hello from the agent."
    assert OPAQUE_AUTH_VALUE not in captured.out + captured.err


async def test_the_entry_point_refuses_a_token_mode_api_without_a_terminal_to_ask_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("VEETBOT_API_TOKEN", raising=False)
    script = FakeModelScript(turns=[ScriptedTurn(text="Never reached.")])
    async with _served_api(script, auth_mode=AuthMode.TOKEN) as (path, composition):
        prompts, run = _enter(monkeypatch, path, interactive=False)
        status = await asyncio.to_thread(run)
        sessions = await composition.services.sessions.list(composition.principal, 10, None)

    captured = capsys.readouterr()
    assert status == 1
    assert prompts == []
    assert sessions.items == []
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert "uthentication" in captured.err


class _RedirectingHandler(BaseHTTPRequestHandler):
    """Answer the first path with a redirect and record every request that arrives."""

    seen: list[tuple[str, str | None]]

    def do_GET(self) -> None:
        self.seen.append((self.path, self.headers.get("Authorization")))
        if self.path == "/health/ready":
            self.send_response(302)
            self.send_header("Location", f"{API_URL}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b'{"status":"ready"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args


@contextmanager
def _redirecting_server() -> Iterator[tuple[str, list[tuple[str, str | None]]]]:
    seen: list[tuple[str, str | None]] = []
    handler = type("Handler", (_RedirectingHandler,), {"seen": seen})
    with tempfile.TemporaryDirectory() as directory:
        path = f"{directory}/redirect.sock"
        with UnixStreamServer(path, handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield path, seen
            finally:
                server.shutdown()
                thread.join(timeout=10)


def test_the_client_never_follows_a_redirect_or_carries_its_token_along() -> None:
    with _redirecting_server() as (path, seen):
        client = ApiClient(API_URL, token=OPAQUE_AUTH_VALUE, opener=_opener(path))

        with pytest.raises(ApiError) as raised:
            client.health_ready()

    assert (raised.value.status, raised.value.code) == (302, "http_302")
    assert seen == [("/health/ready", f"Bearer {OPAQUE_AUTH_VALUE}")]
