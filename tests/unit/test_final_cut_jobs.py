"""Local editing receipts release interactive Chat and survive worker replacement."""

import asyncio
import contextlib
import json
import multiprocessing
import re
import socket
import socketserver
import sqlite3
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
from final_cut.picker import FolderPicker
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
        assert status["status"] == "gaps"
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


def test_inline_progress_omits_media_and_requires_current_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        for expected_status in (200, 503, 404):
            if expected_status == 404:
                editor.revoke()
            reader, writer = socket.socketpair()
            with reader, writer, monkeypatch.context() as patch:
                if expected_status == 503:

                    def unavailable(*args: Any, **kwargs: Any) -> None:
                        raise sqlite3.OperationalError("Private storage path")

                    patch.setattr(jobs, "status", unavailable)
                reader.settimeout(2)
                thread = threading.Thread(target=handler, args=(writer, address, server))
                thread.start()
                with contextlib.closing(client.HTTPConnection(*address)) as http:
                    http.sock = reader
                    http.request("GET", urlsplit(receipt["progress_url"]).path)
                    with http.getresponse() as response:
                        assert response.status == expected_status
                        if expected_status == 200:
                            assert json.load(response) == {
                                "stage": "Preview ready",
                                "status": "complete",
                                "done": 1,
                                "total": 1,
                                "gap_count": 0,
                                "version": version,
                            }
                        else:
                            body = response.read()
                            assert b"Private" not in body
                            assert version.encode() not in body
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


def test_job_storage_retries_from_committed_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = Editor(tmp_path / "state", 1234)
    folder = tmp_path / "source"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    seen: list[int] = []

    def execute(work: Any) -> dict[str, Any]:
        seen.append(work.shot.first)
        return {"evidence_id": str(work.shot.first)}

    with contextlib.closing(EditJobs(editor, execute)) as jobs:
        request = ReviewExcerpts(
            operation="review_excerpts",
            grant=grant,
            shots=[Shot(clip="a" * 32, first=i, end=i + 1) for i in range(2)],
        )
        job = jobs.submit(request)["job"]
        update = jobs.update

        def interrupted(job: str, status: str, stage: str, **kwargs: Any) -> None:
            if (kwargs.get("done") == 2 and seen == [0, 1]) or status == "failed":
                raise sqlite3.OperationalError("Storage unavailable")
            update(job, status, stage, **kwargs)

        monkeypatch.setattr(jobs, "update", interrupted)
        jobs.thread.start()
        for _ in range(150):
            receipt = jobs.status(grant, job)
            if receipt["status"] == "complete" or not jobs.thread.is_alive():
                break
            time.sleep(0.02)
        assert receipt["status"] == "complete"
        assert receipt["result"]["evidence"] == ["0", "1"]
        assert seen == [0, 1, 1]


def test_repeated_worker_loss_stops_automatic_replay(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 1234)
    folder = tmp_path / "source"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    job = jobs.submit(
        ReviewExcerpts(
            operation="review_excerpts", grant=grant, shots=[Shot(clip="a" * 32, first=0, end=1)]
        )
    )["job"]
    for _ in range(3):
        jobs.update(job, "running", "Rendering")
        jobs = EditJobs(editor, lambda _: {})
    assert jobs.status(grant, job)["status"] == "failed"


def test_queue_control_during_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    editor = Editor(tmp_path / "state", port)
    folder = tmp_path / "source"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    entered, release, ready = threading.Event(), threading.Event(), threading.Event()
    servers: list[socketserver.UnixStreamServer] = []

    def inventory(*_: Any) -> dict[str, Any]:
        entered.set()
        release.wait(8)
        raise ValueError("Inventory fixture finished.")

    monkeypatch.setattr(editor, "inventory", inventory)
    serve_forever = socketserver.UnixStreamServer.serve_forever

    def listen(server: socketserver.UnixStreamServer) -> None:
        servers.append(server)
        ready.set()
        serve_forever(server, poll_interval=0.05)

    monkeypatch.setattr(socketserver.UnixStreamServer, "serve_forever", listen)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        endpoint = Path(directory) / "edit.sock"

        def request(operation: str, **fields: Any) -> dict[str, Any]:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(3)
                sock.connect(str(endpoint))
                sock.sendall(json.dumps(dict(operation=operation, **fields)).encode() + b"\n")
                with sock.makefile("rb") as reply:
                    return dict(json.load(reply))

        worker = threading.Thread(target=serve, args=(editor, endpoint))
        worker.start()
        try:
            assert ready.wait(5)
            with socket.socket(socket.AF_UNIX) as foreground:
                foreground.connect(str(endpoint))
                foreground.sendall(b'{"operation":"inventory"}\n')
                assert entered.wait(2)
                try:
                    receipt = request(
                        "review_excerpts",
                        grant=grant,
                        shots=[{"clip": "a" * 32, "first": 0, "end": 1}],
                    )
                    assert request("job_status", grant=grant, job=receipt["job"])["done"] == 0
                    collected = threading.Event()

                    def collect(_: FolderPicker) -> None:
                        collected.set()

                    monkeypatch.setattr(FolderPicker, "result", collect)
                    assert request("inventory")["status"] == "editor_busy"
                    assert collected.is_set()

                    def unavailable(*args: Any, **kwargs: Any) -> None:
                        raise sqlite3.OperationalError("Private storage path")

                    monkeypatch.setattr(EditJobs, "status", unavailable)
                    error = request("job_status", grant=grant, job=receipt["job"])["error"]
                    assert "retry" in error.lower() and "Private" not in error
                finally:
                    release.set()
                    with foreground.makefile("rb") as reply:
                        assert json.load(reply)["error"] == "Inventory fixture finished."
        finally:
            release.set()
            if servers:
                servers[0].shutdown()
            worker.join(10)
            assert not worker.is_alive()


def test_terminal_receipts_pruned_only_after_completion(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 1234)
    folder = tmp_path / "source"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    with jobs.db() as db:
        db.executemany(
            "INSERT INTO jobs (job,grant_id,request,status,stage,done,total,result) "
            "VALUES (?,?,'{}','complete','Done',1,1,'{}')",
            [(str(i), grant) for i in range(256)],
        )
    receipt = jobs.submit(
        ReviewExcerpts(
            operation="review_excerpts", grant=grant, shots=[Shot(clip="a" * 32, first=0, end=1)]
        )
    )
    assert jobs.status(grant, "0")["status"] == "complete"
    jobs.update(receipt["job"], "gaps", "Finished with gaps", done=1)
    with pytest.raises(ValueError, match="Unknown"):
        jobs.status(grant, "0")
    assert jobs.status(grant, "1")["status"] == "complete"


def test_shutdown_stops_queue_before_draining_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "source"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    queues: list[EditJobs] = []
    late = socket.socket(socket.AF_UNIX)
    late.settimeout(3)
    replies: list[dict[str, Any]] = []

    def capture(editor: Editor, jobs: EditJobs) -> type[Any]:
        queues.append(jobs)
        return playback_handler(editor, jobs)

    monkeypatch.setattr("final_cut.worker.playback_handler", capture)

    def admit_connection(server: socketserver.ThreadingUnixStreamServer) -> None:
        late.connect(server.server_address)
        connection, address = server.get_request()
        server.process_request(connection, address)

    monkeypatch.setattr(socketserver.ThreadingUnixStreamServer, "serve_forever", admit_connection)
    stopping_at_drain: list[bool] = []
    close = socketserver.ThreadingUnixStreamServer.server_close

    def drain(server: socketserver.ThreadingUnixStreamServer) -> None:
        stopping_at_drain.append(queues[0].stopping.is_set())
        if not replies:
            late.sendall(
                json.dumps(
                    {
                        "operation": "review_excerpts",
                        "grant": grant,
                        "shots": [{"clip": "a" * 32, "first": 0, "end": 1}],
                    }
                ).encode()
                + b"\n"
            )
            with late.makefile("rb") as response:
                replies.append(json.load(response))
        close(server)

    monkeypatch.setattr(socketserver.ThreadingUnixStreamServer, "server_close", drain)
    with late, tempfile.TemporaryDirectory(dir="/tmp") as directory:
        serve(editor, Path(directory) / "edit.sock")
    assert stopping_at_drain and all(stopping_at_drain)
    assert "retry" in replies[0].get("error", "").lower()
    with queues[0].db() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.parametrize("operation", ["highlight_reel", "cut", "revise"])
def test_render_progress_remains_live_while_sqlite_is_locked(
    tmp_path: Path, operation: str
) -> None:
    from unittest.mock import patch

    from final_cut import media
    from final_cut.plan import Change
    from final_cut.progress import completed
    from final_cut.protocol import Cut, HighlightReel, Revision
    from final_cut.reel import ReelStage

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    shot = Shot(clip="1" * 32, first=0, end=24)

    def render(*args: Any) -> dict[str, Any]:
        event = media.JOB_STAGE.get()
        assert event is not None
        with (
            queue.db() as writer,
            media.reply_budget(media.PREVIEW_TIMEOUT),
        ):
            writer.execute("BEGIN IMMEDIATE")
            for index in range(3):
                with patch.object(
                    queue, "db", side_effect=AssertionError("Render progress opened SQLite")
                ):
                    event(f"Preparing preview · shot {index + 1} of 3")
                assert queue.status(grant, job, public=True)["stage"].endswith(
                    f"shot {index + 1} of 3"
                )
            with patch.object(
                queue, "db", side_effect=AssertionError("Render milestone opened SQLite")
            ):
                completed("Prepared preview", "3 shots from 1 clip")
                event("Rendering preview · 3 shots from 1 clip")
            live = queue.status(grant, job, public=True)
            assert live["stage"] == "Rendering preview · 3 shots from 1 clip"
            # While storage is locked, the stage stays live and history contains only
            # milestones that reopening the receipt can recover.
            if operation == "highlight_reel":
                assert not live.get("completed_steps")
        return {"preview": "verified", "version": "2" * 32}

    def build(
        req: HighlightReel, job: str, stage: ReelStage, stopping: threading.Event
    ) -> dict[str, Any]:
        outcome = render()
        completed("Verified preview", "3 shots from 1 clip")
        return outcome

    queue = EditJobs(editor, render, build)
    requests: dict[str, Cut | Revision | HighlightReel] = {
        "cut": Cut(operation="cut", grant=grant, shots=[shot]),
        "revise": Revision(
            operation="revise",
            grant=grant,
            version="2" * 32,
            changes=[Change(index=0, action="replace", shot=shot)],
        ),
        "highlight_reel": HighlightReel(operation="highlight_reel", grant=grant, seconds=1),
    }
    request = requests[operation]
    job = queue.submit(request)["job"]
    queue.run(job, request, 0, {})
    receipt = EditJobs(editor, render).status(grant, job, public=True)
    assert receipt["status"] == "complete"
    if operation == "highlight_reel":
        assert receipt["completed_steps"][0]["title"] == "Prepared preview"


@pytest.mark.parametrize("phase", ["discovery", "shutdown"])
def test_reel_discovery_and_clean_stop_preserve_activity(tmp_path: Path, phase: str) -> None:
    from unittest.mock import patch

    from final_cut.progress import completed
    from final_cut.protocol import HighlightReel
    from final_cut.reel import ReelStage

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]

    def build(req: HighlightReel, job: str, stage: ReelStage, stopping: threading.Event) -> None:
        if phase == "discovery":
            with patch.object(
                queue, "db", side_effect=AssertionError("Folder progress opened SQLite")
            ):
                stage("Scanning footage · file 2 of 2, 1 clip found")
            assert queue.status(grant, job, public=True)["stage"].startswith("Scanning footage")
        completed("Scanned folder", "2 clips")
        stopping.set()
        return None

    queue = EditJobs(editor, lambda _: {}, build)
    request = HighlightReel(operation="highlight_reel", grant=grant, seconds=1)
    job = queue.submit(request)["job"]
    with queue.db() as db:
        db.execute("""CREATE TRIGGER fail_history BEFORE INSERT ON completed_steps
            BEGIN SELECT RAISE(ABORT, 'History unavailable'); END""")
    queue.run(job, request, 0, {})
    reopened = EditJobs(editor, lambda _: {}).status(grant, job, public=True)
    assert reopened["status"] == "queued"
    assert reopened["completed_steps"] == [{"title": "Scanned folder", "detail": "2 clips"}]


def test_folder_selection_wait_retains_latest_counts_without_a_new_milestone(
    tmp_path: Path,
) -> None:
    from final_cut.editor import ReelSelectionPendingError
    from final_cut.protocol import HighlightReel
    from final_cut.reel import ReelStage

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]

    def pause(req: HighlightReel, job: str, stage: ReelStage, stopping: threading.Event) -> None:
        stage("Identifying originals", 3, 7)
        raise ReelSelectionPendingError("Awaiting folder selection")

    queue = EditJobs(editor, lambda _: {}, pause)
    job = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=2))["job"]
    with queue.db() as db:
        row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
    queue.process(row)
    receipt = EditJobs(editor, lambda _: {}).status(grant, job, public=True)
    assert receipt["status"] == "queued"
    assert (receipt["done"], receipt["total"]) == (3, 7)


@pytest.mark.parametrize("scoped", [False, True])
def test_dev_checkpoint_upgrades_keep_recorded_work(tmp_path: Path, scoped: bool) -> None:
    from final_cut.protocol import HighlightReel

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    queue = EditJobs(editor, lambda _: {})
    job = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=2))["job"]
    with queue.db() as db:
        db.execute("DROP TABLE reel_checkpoints")
        db.execute("""CREATE TABLE reel_checkpoints (
            job TEXT, phase TEXT, done INTEGER, PRIMARY KEY(job,phase))""")
        db.execute("INSERT INTO reel_checkpoints VALUES (?, 'focus', 4)", (job,))
        if scoped:
            db.execute("ALTER TABLE reel_checkpoints ADD COLUMN scope TEXT DEFAULT 'original'")
    queue = EditJobs(editor, lambda _: {})
    with queue.db() as db:
        db.execute(
            "INSERT INTO reel_checkpoints(job,phase,scope,done) "
            "VALUES (?, 'focus', 'replacement', 1)",
            (job,),
        )
        saved = dict(db.execute("SELECT scope,done FROM reel_checkpoints WHERE job=?", (job,)))
        assert saved == {"original" if scoped else "": 4, "replacement": 1}


def test_reel_display_counts_cannot_reset_initial_restart_budget(tmp_path: Path) -> None:
    from final_cut.protocol import HighlightReel

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    queue = EditJobs(editor, lambda _: {})
    job = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=2))["job"]
    for done, expected in [(4, "queued"), (8, "queued"), (12, "failed")]:
        queue.update(job, "running", "Checking saved measurements", done=done)
        queue = EditJobs(editor, lambda _: {})
        assert queue.status(grant, job)["status"] == expected


@pytest.mark.parametrize("restart", [True, False])
def test_unreadable_publication_preserves_evidence_and_allows_other_jobs_to_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    from final_cut.protocol import HighlightReel
    from final_cut.recovery import ArtifactOwner

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    project = editor.state / grant
    queue = EditJobs(editor, lambda _: {})
    jobs = []
    links = []
    for n in (1, 2):
        request = HighlightReel(operation="highlight_reel", grant=grant, seconds=n)
        job = queue.submit(request)["job"]
        jobs.append(job)
        queue.update(job, "running", "Reviewing excerpts")
        item = str(n) * 32
        output = project / item / "range.json"
        output.parent.mkdir()
        output.write_text("{}")
        link = ArtifactOwner(project, job).marker("excerpts", item)
        link.hardlink_to(output)
        links.append(link)

    with queue.db() as db:
        db.execute("INSERT INTO interruptions VALUES (?,0,2)", (jobs[0],))
    samefile = Path.samefile

    def check_file(path: Path, other: Path) -> bool:
        if path == links[0]:
            raise PermissionError
        return samefile(path, other)

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "samefile", check_file)
        queue = EditJobs(editor, lambda _: {})
        with queue.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE job=?", (jobs[0],)).fetchone()
            assert (
                db.execute("SELECT count FROM interruptions WHERE job=?", (jobs[0],)).fetchone()[0]
                == 2
            )
        queue.process(row)
    assert all(queue.status(grant, job)["status"] == "queued" for job in jobs)
    with queue.db() as db:
        assert [r["job"] for r in db.execute("SELECT job FROM reel_checkpoints")] == [jobs[1]]
    assert links[0].exists() and not links[1].exists()
    if restart:
        queue = EditJobs(editor, lambda _: {})
    else:
        queue.process(row)
    with queue.db() as db:
        assert {r["job"] for r in db.execute("SELECT job FROM reel_checkpoints")} == set(jobs)
    assert not links[0].exists()


@pytest.mark.parametrize("location", ["legacy", "project"])
def test_unlistable_recovery_folder_defers_an_interrupted_reel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    from final_cut.protocol import HighlightReel

    folder = tmp_path / "originals"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(folder)["grant"]
    queue = EditJobs(editor, lambda _: {})
    job = queue.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=1))["job"]
    queue.update(job, "running", "Reviewing excerpts")
    with queue.db() as db:
        db.execute("INSERT INTO interruptions VALUES (?,0,2)", (job,))
    blocked = editor.state / ("reel-recovery" if location == "legacy" else grant)
    blocked.mkdir(exist_ok=True)
    import os

    scandir = os.scandir

    def list_entries(path: Any) -> Any:
        if not isinstance(path, int) and Path(path) == blocked:
            raise PermissionError
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", list_entries)
        recovered = EditJobs(editor, lambda _: {})
    assert recovered.status(grant, job)["status"] == "queued"
    with recovered.db() as db:
        assert db.execute("SELECT count FROM interruptions WHERE job=?", (job,)).fetchone()[0] == 2
    # The folder held no confirming evidence. Charge the deferred interruption when readable.
    assert EditJobs(editor, lambda _: {}).status(grant, job)["status"] == "failed"
