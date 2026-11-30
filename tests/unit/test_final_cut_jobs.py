"""Local editing receipts release interactive Chat and survive worker replacement."""

import asyncio
import contextlib
import json
import multiprocessing
import re
import socket
import tempfile
import threading
import time
from http import client
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from agent_core.adapters.mcp.scripted import ScriptedMCPClientFactory
from agent_core.adapters.mcp.sdk import SDKMCPClientFactory
from agent_core.domain.messages import ScriptedTurn
from agent_core.domain.runs import RunStatus
from final_cut.editor import Editor
from final_cut.jobs import EditJobs
from final_cut.plan import Shot
from final_cut.protocol import ReviewExcerpts
from final_cut.worker import playback_handler, serve
from tests.gates.test_deferred_tools_adr0123 import _production, _tool_call


def test_job_recovers_partial_batch_and_reports_gaps(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "private", 1234)
    folder = tmp_path / "original"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    shots = [Shot(clip="a" * 32, first=i, end=i + 1) for i in range(3)]
    request = ReviewExcerpts(operation="review_excerpts", grant=grant, shots=shots)
    seen: list[int] = []

    def execute(work: Any) -> dict[str, Any]:
        seen.append(work.shot.first)
        if work.shot.first == 1:
            raise ValueError("Private source name")
        return {"evidence_id": str(work.shot.first) * 32, "observations": "Private notes"}

    first = EditJobs(editor, execute)
    job = first.submit(request)["job"]
    assert first.submit(request)["job"] == job
    # The process died after publishing its first range checkpoint.
    first.update(job, "running", "Reviewing excerpts", done=1, result={"evidence": ["0" * 32]})
    with contextlib.closing(EditJobs(editor, execute)) as restarted:
        restarted.thread.start()
        for _ in range(200):
            status = restarted.status(grant, job)
            if status["status"] == "gaps":
                break
            time.sleep(0.01)
        assert seen == [1, 2]
        assert status["done"] == 3
        assert status["gap_count"] == 1
        assert status["result"]["gaps"] == [{"clip": "a" * 32, "first": 1, "end": 2}]
        assert status["result"]["evidence"] == ["0" * 32, "2" * 32]
        assert "Private" not in json.dumps(status)
        assert "result" not in restarted.status(grant, job, public=True)
        editor.revoke()
        with pytest.raises(ValueError, match="revoked"):
            restarted.status(grant, job)
        with pytest.raises(ValueError, match="revoked"):
            restarted.submit(request)


def test_inline_progress_omits_media_and_requires_current_grant(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    receipt = jobs.submit(
        ReviewExcerpts(
            operation="review_excerpts", grant=grant, shots=[Shot(clip="a" * 32, first=0, end=1)]
        )
    )
    version = "b" * 32
    jobs.update(
        receipt["job"],
        "complete",
        "Preview ready",
        done=1,
        result={"version": version, "preview": "local", "observations": "Private"},
    )
    handler = playback_handler(editor, jobs)
    address = ("127.0.0.1", editor.port)
    with HTTPServer(address, handler, bind_and_activate=False) as server:
        for revoked in (False, True):
            if revoked:
                editor.revoke()
            reader, writer = socket.socketpair()
            with reader, writer:
                reader.settimeout(2)
                thread = threading.Thread(target=handler, args=(writer, address, server))
                thread.start()
                with contextlib.closing(client.HTTPConnection(*address)) as http:
                    http.sock = reader
                    http.request("GET", urlsplit(receipt["progress_url"]).path)
                    with http.getresponse() as response:
                        assert response.status == (404 if revoked else 200)
                        if not revoked:
                            assert json.load(response) == {
                                "stage": "Preview ready",
                                "status": "complete",
                                "done": 1,
                                "total": 1,
                                "gap_count": 0,
                                "version": version,
                            }
                thread.join(2)


def _serve_review(state: Path, endpoint: Path, port: int, release: Path) -> None:
    class FixtureEditor(Editor):
        def excerpt(self, grant: str, shot: Shot, analyze: bool) -> dict[str, Any]:
            if shot.first == 1:
                for _ in range(6000):
                    if release.exists():
                        break
                    time.sleep(0.02)
                else:
                    raise TimeoutError
            return {"evidence_id": f"{shot.first:032x}", "observations": "Mac only"}

    serve(FixtureEditor(state, port), endpoint)


async def test_second_chat_finishes_during_hundred_range_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.domain.mcp import MCPServerConfig

    original_factory = ScriptedMCPClientFactory.__call__

    def connect(
        factory: ScriptedMCPClientFactory,
        config: MCPServerConfig,
        credential: Any,
        environment: dict[str, str],
    ) -> Any:
        if config.server_id == "final_cut":
            return SDKMCPClientFactory()(config, credential, environment)
        return original_factory(factory, config, credential, environment)

    monkeypatch.setattr(ScriptedMCPClientFactory, "__call__", connect)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    editor = Editor(tmp_path / "state", port)
    folder = tmp_path / "originals"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    shots = [{"clip": "a" * 32, "first": i, "end": i + 1} for i in range(100)]
    release = tmp_path / "release"
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        endpoint = Path(directory) / "edit.sock"
        process = multiprocessing.get_context("spawn").Process(
            target=_serve_review, args=(editor.state, endpoint, port, release)
        )
        process.start()
        try:
            async with asyncio.timeout(60):
                while not endpoint.exists():
                    assert process.is_alive()
                    await asyncio.sleep(0.02)
                _, context = await _production(
                    tmp_path,
                    [
                        ScriptedTurn(
                            tool_calls=[
                                _tool_call(
                                    "mcp.final_cut.review_excerpts",
                                    {"grant": grant, "shots": shots},
                                )
                            ]
                        ),
                        ScriptedTurn(text="Queued the review."),
                        ScriptedTurn(text="The second chat is ready."),
                    ],
                    extra_environment={"AGENT_FINAL_CUT_SOCKET": str(endpoint)},
                )
                async with context as app:
                    reel = await app.sessions.create()
                    first = await app.runs.submit(
                        "Review these 100 selected ranges on my Mac.", reel
                    )
                    assert (await app.runs.wait_terminal(first)).status == RunStatus.COMPLETED
                    async with app.uow_factory() as uow:
                        events = await uow.events.list_after(reel, 0, app.principal)
                    result_event = next(e for e in events if e.event_type == "tool.call.completed")

                    match = re.search(
                        r"http://127\.0\.0\.1:\d+/[0-9a-f]{32}/[0-9a-f]{32}/progress\.json",
                        result_event.payload["result_item"]["content"][0]["text"],
                    )
                    assert match, "The completed tool call must return the real local job receipt"
                    url = match.group()
                    assert (
                        json.loads(result_event.payload["result_item"]["content"][0]["text"])[
                            "progress_url"
                        ]
                        == url
                    )

                    def progress() -> dict[str, Any]:
                        job = urlsplit(url).path.split("/")[2]
                        with socket.socket(socket.AF_UNIX) as sock:
                            sock.settimeout(2)
                            sock.connect(str(endpoint))
                            sock.sendall(
                                json.dumps(
                                    {"operation": "job_status", "grant": grant, "job": job}
                                ).encode()
                                + b"\n"
                            )
                            with sock.makefile("rb") as reply:
                                return dict(json.loads(reply.readline()))

                    while progress()["done"] < 1:
                        await asyncio.sleep(0.01)
                    other = await app.runs.submit("Say hello.", await app.sessions.create())
                    assert (await app.runs.wait_terminal(other)).status == RunStatus.COMPLETED
                    assert progress()["status"] == "running" and progress()["done"] == 1
                    release.touch()
                    while progress()["status"] != "complete":
                        await asyncio.sleep(0.02)
                    assert progress()["done"] == 100
        finally:
            release.touch()
            process.terminate()
            process.join(5)
