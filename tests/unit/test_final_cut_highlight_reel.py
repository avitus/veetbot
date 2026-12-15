"""One approved request must take the owner from the Mac picker to a verified preview."""

import contextlib
import json
import socketserver
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult

from final_cut import media, worker
from final_cut.editor import Editor
from final_cut.plan import Shot
from final_cut.reel import ReelStage
from final_cut.server import create_server
from tests.unit.test_final_cut_readiness import peer

CLIP = "a" * 32
VERSION = "b" * 32


@pytest.mark.parametrize(
    "scenario",
    [
        "choose",
        "reuse",
        "cancel",
        "expire",
        "shortfall",
        "review_gap",
        "shake",
        "focus",
        "overrun",
        "timeout_recovers",
        "timeout_skipped",
    ],
)
async def test_one_reel_request_reaches_preview_without_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    if scenario == "expire":
        monkeypatch.setattr("final_cut.picker.REEL_PICKER_TIMEOUT", 0)
    choose_folder = scenario in {"choose", "cancel", "expire"}
    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    old_grant = editor.select(source)["grant"]
    release = threading.Event()
    stages: list[str] = []
    shots = [Shot(clip=CLIP, first=i, end=i + 1) for i in range(2)]

    class Panel:
        returncode = 0

        def poll(self) -> int | None:
            return 0 if release.is_set() else None

        def terminate(self) -> None:
            release.set()

        def communicate(self, timeout: float | None = None) -> tuple[bytes, None]:
            if scenario == "cancel":
                return b"cancelled", None
            return json.dumps({"folder": str(source), "share_notes": False}).encode(), None

    def inventory(grant: str | None = None, **_: Any) -> dict[str, Any]:
        stages.append("inventory")
        return {"grant": editor.active(grant), "clips": [{"id": CLIP, "fps": "4"}]}

    def coverage(_: Any) -> dict[str, Any]:
        candidates = [shots[0].model_dump()]
        if scenario == "timeout_skipped":
            candidates = [
                Shot(clip=CLIP, first=2, end=3).model_dump(),
                *(s.model_dump() for s in shots),
            ]
        if scenario in {"shake", "focus", "overrun"}:
            candidates = [Shot(clip=CLIP, first=0, end=8).model_dump()]
        return {"status": "complete", "motion_audio": {"candidates": candidates}}

    def excerpt(grant: str, shot: Shot, analyze: bool) -> dict[str, Any]:
        editor.active(grant)
        assert analyze
        stages.append(f"review {shot.first}")
        if (
            scenario == "timeout_recovers" and shot.first == 0 and stages.count("review 0") == 1
        ) or (scenario == "timeout_skipped" and shot.first == 2):
            cause = subprocess.TimeoutExpired(
                ["nice", "-n", "10", "/local/mlx_vlm.generate", "private path"], 270
            )
            raise ValueError(media.EXCERPT_TIMEOUT) from cause
        if scenario == "review_gap":
            raise ValueError("Private source label")
        return {"evidence_id": f"{shot.first:032x}", "observations": "private notes"}

    def recommend(grant: str, evidence: list[str], seconds: int, brief: str, **_: Any) -> Any:
        editor.active(grant)
        assert (seconds, brief) == (2, "Natural sound.")
        stages.append("rank")
        if scenario == "timeout_skipped":
            assert evidence == [f"{s.first:032x}" for s in shots]
        if scenario in {"shake", "focus", "overrun"}:
            assert evidence == [f"{4:032x}"]
            selected = Shot(clip=CLIP, first=4 if scenario in {"shake", "focus"} else 0, end=8)
            return {
                "shots": [selected.model_dump()],
                "additional_frames_needed": 1,
                "additional_candidates": [],
                "shot_reasons": [],
            }
        return {
            "shots": [s.model_dump() for s in shots[: len(evidence)]],
            "additional_frames_needed": 2 - len(evidence),
            "additional_candidates": [shots[1].model_dump()]
            if len(evidence) == 1 and scenario != "shortfall"
            else [],
            "shot_reasons": [],
        }

    def cut(grant: str, selected: list[Shot], *, stability_checked: bool = False) -> dict[str, str]:
        assert stability_checked
        editor.active(grant)
        stages.append("render")
        if scenario in {"shake", "focus"}:
            assert selected == [Shot(clip=CLIP, first=4, end=8)]
        else:
            assert selected == shots
        return {"version": VERSION, "preview": "verified local preview"}

    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *a, **kw: Panel())
    from task_library.video import Span

    monkeypatch.setattr(
        "final_cut.video_tasks.focus_ranges",
        lambda e, g, s: (
            [Span(0, 1, "usable"), Span(1, 4, "excluded"), Span(4, 8, "usable")]
            if scenario == "focus"
            else [Span(s.first, s.end, "usable")],
            "subject_regions",
        ),
    )
    monkeypatch.setattr(
        "final_cut.stability.screen",
        lambda e, g, s, native: (
            [s.model_copy(update={"first": 4})] if scenario in {"shake", "overrun"} else [s],
            "local_motion",
        ),
    )
    monkeypatch.setattr(editor, "inventory", inventory)
    monkeypatch.setattr(editor.coverage, "inspect", coverage)
    monkeypatch.setattr(editor, "excerpt", excerpt)
    monkeypatch.setattr(editor, "recommend", recommend)
    monkeypatch.setattr(editor, "cut", cut)
    servers: list[socketserver.UnixStreamServer] = []

    class Server(socketserver.ThreadingUnixStreamServer):
        def serve_forever(self, poll_interval: float = 0.5) -> None:
            servers.append(self)
            super().serve_forever(0.01)

    monkeypatch.setattr(socketserver, "ThreadingUnixStreamServer", Server)
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        path = Path(short) / "editor.sock"
        with running_worker(editor, path, servers):
            server = create_server(path)
            tools = {tool.name for tool in await server.list_tools()}
            assert "highlight_reel" in tools, "A reel needs a single approved path to its preview"
            args: dict[str, Any] = {"seconds": 2, "brief": "Natural sound."}
            if not choose_folder:
                args["grant"] = old_grant
            response = await server.call_tool("highlight_reel", args)
            assert isinstance(response, CallToolResult) and not response.is_error
            receipt = response.structured_content
            assert receipt and receipt["progress_url"]
            grant, job = receipt["grant"], receipt["job"]
            if choose_folder:
                assert grant == job
            if choose_folder:
                assert grant != old_grant and not stages
                pending = await server.call_tool("job_status", {"grant": grant, "job": job})
                assert isinstance(pending, CallToolResult) and pending.structured_content
                assert pending.structured_content["status"] in {"queued", "running", "failed"}
                with pytest.raises(ValueError):
                    editor.active(grant)
            if scenario != "expire":
                release.set()
            for _ in range(300):
                response = await server.call_tool("job_status", {"grant": grant, "job": job})
                assert isinstance(response, CallToolResult)
                status = response.structured_content
                assert status and "private notes" not in json.dumps(status)
                if status["status"] in {"complete", "gaps", "failed"}:
                    break
                time.sleep(0.02)
            if scenario in {"cancel", "expire", "shortfall", "review_gap", "overrun"}:
                assert status["status"] == "failed", status
                assert "render" not in stages
                if scenario in {"cancel", "expire"}:
                    assert not stages
                    assert editor.active(old_grant) == old_grant
                if scenario == "review_gap":
                    assert status["completed_steps"][0] == {
                        "title": "Scanned folder",
                        "detail": "1 clip",
                    }
                    assert all(s["title"] != "Verified preview" for s in status["completed_steps"])
                    assert status["gap_count"] == 1 and "rank" not in stages
                return
            assert status["status"] == "complete", status
            assert status["result"]["version"] == VERSION
            assert "from 1 clip" in status["stage"]
            if scenario in {"timeout_recovers", "timeout_skipped"}:
                assert (
                    stages.count("review 0" if scenario == "timeout_recovers" else "review 2") == 2
                )
                assert status["gap_count"] == int(scenario == "timeout_skipped")
                assert any(
                    step["title"] == "Retried excerpt reviews" for step in status["completed_steps"]
                )
                if scenario == "timeout_skipped":
                    (gap,) = status["result"]["gaps"]
                    assert (gap["clip"], gap["first"], gap["end"]) == (CLIP, 2, 3)
                    assert gap["reason"] == "Audiovisual model timed out."
                return
            if scenario == "focus":
                assert status["result"]["soft_excluded_frames"] == 3
                assert status["result"]["short_focus_frames"] == 1
                assert status["result"]["focus_methods"] == {"subject_regions": 1}
            if scenario in {"shake", "focus"}:
                assert status["result"]["additional_frames_needed"] == 1
                assert "review 4" in stages and "review 0" not in stages
                return
            from final_cut.jobs import EditJobs

            reopened = EditJobs(editor, lambda _: {}).status(grant, job, public=True)
            history = reopened["completed_steps"]
            assert history == status["completed_steps"]
            assert history[0] == {"title": "Scanned folder", "detail": "1 clip"}
            assert [s["title"] for s in history].count("Reviewed excerpts") == 1
            assert {"title": "Reviewed excerpts", "detail": "2 excerpts from 1 clip"} in history
            assert history[-1]["title"] == "Verified preview"
            assert status["done"] == status["total"] == 2
            assert [s for s in stages if s != "inventory"] == [
                "review 0",
                "rank",
                "review 1",
                "rank",
                "render",
            ]


@contextlib.contextmanager
def running_worker(
    editor: Editor, path: Path, servers: list[socketserver.UnixStreamServer]
) -> Iterator[None]:
    thread = threading.Thread(target=worker.serve, args=(editor, path), daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if servers:
                break
            time.sleep(0.01)
        assert servers
        yield
    finally:
        if servers:
            servers[0].shutdown()
        thread.join(3)


@pytest.fixture
def short_socket() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        yield Path(short) / "edit.sock"


async def test_older_queue_never_receives_a_reel_request(short_socket: Path) -> None:
    path = short_socket
    with peer(path, lambda _: {"editing_protocol": 1, "highlight_reel": True}) as calls:
        result = await create_server(path).call_tool("highlight_reel", {"seconds": 2})
    assert isinstance(result, CallToolResult) and result.structured_content
    assert result.structured_content["status"] == "worker_update_required"
    assert calls == ["capabilities"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_analyzers", {}),
        (
            "analyze_range",
            {"grant": CLIP, "clip": CLIP, "first": 2, "end": 5, "task": "video.subject_sharpness"},
        ),
        ("highlight_reel", {"grant": CLIP, "seconds": 2}),
        (
            "revise",
            {"grant": CLIP, "version": VERSION, "changes": [{"action": "remove", "index": 0}]},
        ),
    ],
)
async def test_shake_only_worker_reports_missing_focus_before_work(
    short_socket: Path, tool: str, arguments: dict[str, Any]
) -> None:
    capabilities = {"editing_protocol": 1, "highlight_reel": True, "stability_screening": True}
    with peer(short_socket, lambda _: capabilities) as calls:
        result = await create_server(short_socket).call_tool(tool, arguments)
    assert isinstance(result, CallToolResult) and result.structured_content
    assert result.structured_content["status"] == "worker_update_required"
    assert calls == ["capabilities"]


def test_reel_declined_by_queue_never_opens_a_picker(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    originals = tmp_path / "originals"
    originals.mkdir()
    grant = editor.select(originals)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    request = HighlightReel(operation="highlight_reel", seconds=1)
    for seconds in range(1, 17):
        jobs.submit(HighlightReel(operation="highlight_reel", seconds=seconds, grant=grant))

    def open_picker() -> str:
        pytest.fail("A refused reel must leave the active selection available.")

    with (
        pytest.raises(ValueError, match="queue is full"),
        jobs.submission(request, select_folder=open_picker),
    ):
        pytest.fail("A full queue issued a receipt.")
    jobs.close()
    with (
        pytest.raises(ValueError, match="stopping"),
        jobs.submission(request, select_folder=open_picker),
    ):
        pytest.fail("A stopping queue issued a receipt.")
    assert editor.active(grant) == grant


async def test_reel_lost_acknowledgement_does_not_open_another_picker(short_socket: Path) -> None:
    path = short_socket
    with peer(
        path,
        lambda request: (
            {
                "editing_protocol": 1,
                "highlight_reel": True,
                "stability_screening": True,
                "subject_sharpness": True,
            }
            if request["operation"] == "capabilities"
            else None
        ),
    ) as calls:
        result = await create_server(path).call_tool("highlight_reel", {"seconds": 60})
    assert isinstance(result, CallToolResult) and result.is_error
    assert result.structured_content
    assert result.structured_content["effect_status"] == "unknown"
    assert result.structured_content["status"] == "reply_incomplete"
    assert len(result.structured_content["grant"]) == 32
    assert result.structured_content["grant"] == result.structured_content["job"]
    assert calls == ["capabilities", "highlight_reel"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"seconds": 0},
        {"seconds": 601},
        {"grant": "/my/footage"},
        {"brief": "x" * 1201},
        {"deliver": True},
    ],
)
def test_worker_rejects_invalid_reel_requests(invalid: dict[str, Any]) -> None:
    from pydantic import ValidationError

    from final_cut.protocol import REQUEST

    with pytest.raises(ValidationError):
        REQUEST.validate_python({"operation": "highlight_reel", "seconds": 60, **invalid})


def test_receipt_survives_unfinished_selection(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    job = jobs.submit(HighlightReel(operation="highlight_reel", seconds=2, grant=grant))["job"]
    editor.begin_selection()
    assert jobs.status(grant, job)["status"] == "queued"
    with pytest.raises(ValueError, match="incomplete"):
        editor.active(grant)


@pytest.mark.parametrize("committed", [False, True])
def test_picker_is_released_only_before_admission_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    import sqlite3
    from unittest.mock import Mock

    from final_cut.jobs import EditJobs
    from final_cut.picker import FolderPicker
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    active = editor.select(folder)["grant"]
    picker = FolderPicker(editor)
    panel = Mock()
    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *args, **kw: panel)
    jobs = EditJobs(editor, lambda _: {})
    monkeypatch.setattr(
        jobs, "receipt" if committed else "_enqueue", Mock(side_effect=sqlite3.OperationalError())
    )
    with (
        pytest.raises(sqlite3.OperationalError),
        jobs.submission(
            HighlightReel(operation="highlight_reel", seconds=2),
            select_folder=picker.start_reel,
            cancel_folder=picker.cancel_reel,
        ),
    ):
        pytest.fail("The receipt failed")
    if committed:
        assert picker.ticket
        assert jobs.status(picker.ticket, picker.ticket)["status"] == "queued"
        panel.terminate.assert_not_called()
        # Even after confirmation, only this reel can consume the panel result.
        panel.poll.return_value = 0
        with pytest.raises(ValueError, match="already open"):
            picker.start_reel()
        pending = picker.result()
        assert pending and pending["status"] == "awaiting_folder"
        restarted = EditJobs(editor, lambda _: {})
        restarted.recover_selection()
        assert "interrupted" in restarted.status(picker.ticket, picker.ticket)["stage"]
        picker.close()
    else:
        panel.terminate.assert_called_once()
    assert editor.active(active) == active


def test_restart_counts_current_reel_review(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    request = HighlightReel(operation="highlight_reel", seconds=2, grant=grant)
    jobs = EditJobs(editor, lambda _: {})
    job = jobs.submit(request)["job"]
    jobs.update(job, "running", "Reviewing excerpts", done=40, total=40)

    def resume(
        req: HighlightReel, selected: str, stage: ReelStage, stopping: threading.Event
    ) -> dict[str, str]:
        stage("Reviewing excerpts", 2, 2)
        return {"preview": "verified", "version": VERSION}

    restarted = EditJobs(editor, lambda _: {}, resume)
    restarted.run(job, request, 40, {})
    status = restarted.status(grant, job)
    assert status["done"] == status["total"] == 2


def test_restart_releases_only_an_orphaned_reel_picker(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    editor.begin_selection(reel=True)
    jobs = EditJobs(editor, lambda _: {})
    jobs.recover_selection()
    assert editor.active(grant) == grant
    editor.begin_selection()
    jobs.recover_selection()
    with pytest.raises(ValueError, match="incomplete"):
        editor.active(grant)


def test_existing_grant_retries_recover_the_same_committed_reel(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    request = HighlightReel(operation="highlight_reel", seconds=2, grant=grant, receipt_id=CLIP)
    job = jobs.submit(request)["job"]
    other = request.model_copy(update={"receipt_id": VERSION})
    assert jobs.submit(other)["job"] == job
    jobs.update(job, "complete", "Preview ready")
    assert jobs.status(grant, VERSION)["status"] == "complete"
    assert jobs.submit(other)["job"] == job


async def test_legacy_worker_cannot_revise_a_screened_parent(short_socket: Path) -> None:
    with peer(short_socket, lambda _: {"editing_protocol": 1, "highlight_reel": True}) as calls:
        response = await create_server(short_socket).call_tool(
            "revise",
            {"grant": CLIP, "version": VERSION, "changes": [{"action": "remove", "index": 0}]},
        )
    assert isinstance(response, CallToolResult) and response.structured_content
    assert response.structured_content["status"] == "worker_update_required"
    assert calls == ["capabilities"]


async def test_reel_postcommit_error_carries_lookup_handles(short_socket: Path) -> None:
    with peer(
        short_socket,
        lambda r: (
            {
                "editing_protocol": 1,
                "highlight_reel": True,
                "stability_screening": True,
                "subject_sharpness": True,
            }
            if r["operation"] == "capabilities"
            else {"error": "Queue storage unavailable"}
        ),
    ):
        response = await create_server(short_socket).call_tool(
            "highlight_reel", {"grant": CLIP, "seconds": 2}
        )
    assert isinstance(response, CallToolResult) and response.structured_content
    assert response.structured_content["effect_status"] == "unknown"
    assert response.structured_content["grant"] == CLIP
    assert len(response.structured_content["job"]) == 32


def test_unfinished_reel_selection_suspends_and_resumes_existing_work(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import Cut, HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]

    def cancel(
        req: HighlightReel, ticket: str, stage: ReelStage, stopping: threading.Event
    ) -> dict[str, str]:
        editor.end_selection(ticket)
        return {"stage": "Folder selection ended."}

    jobs = EditJobs(editor, lambda _: {"preview": "verified", "version": VERSION}, cancel)
    old = jobs.submit(Cut(operation="cut", grant=grant, shots=[Shot(clip=CLIP, first=0, end=24)]))[
        "job"
    ]
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        new = receipt["job"]
    with jobs.db() as db:
        row = db.execute("SELECT * FROM jobs WHERE job=?", (old,)).fetchone()
    jobs.process(row)
    assert jobs.status(grant, old)["status"] == "queued"
    with contextlib.closing(jobs):
        jobs.thread.start()
        for _ in range(150):
            if jobs.status(grant, old)["status"] == "complete":
                break
            time.sleep(0.01)
        assert jobs.status(grant, old)["status"] == "complete"
        assert jobs.status(new, new)["status"] == "failed"


def test_ended_receipt_survives_next_picker_until_grant_changes(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    editor.select(folder)
    jobs = EditJobs(editor, lambda _: {})
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        ticket = receipt["grant"]
    jobs.recover_selection()
    next_ticket = editor.begin_selection(reel=True)
    assert jobs.status(ticket, receipt["job"])["status"] == "failed"
    with pytest.raises(ValueError):
        editor.active(ticket)
    editor.select(folder, ticket=next_ticket)
    with pytest.raises(ValueError):
        jobs.status(ticket, receipt["job"])


def test_restart_finishes_committed_folder_transition(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    jobs = EditJobs(editor, lambda _: {})
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        ticket = receipt["grant"]
    pending = editor.state / "pending-selection.json"
    marker = pending.read_bytes()
    editor.select(folder, ticket=ticket)
    pending.write_bytes(marker)  # Active grant committed, pending-file unlink interrupted.
    jobs.recover_selection()
    assert editor.active(ticket) == ticket
    assert jobs.status(ticket, receipt["job"])["status"] == "queued"


def test_interrupt_during_picker_recovery_preserves_failure_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    jobs = EditJobs(editor, lambda _: {})
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        ticket = receipt["grant"]
    with monkeypatch.context() as patch:

        def interrupt(ticket: str, *, receipt: bool) -> bool:
            raise OSError("Interrupted before release")

        patch.setattr(editor, "release_selection", interrupt)
        with pytest.raises(OSError, match="Interrupted"):
            jobs.recover_selection()
    assert "interrupted" in jobs.status(ticket, receipt["job"])["stage"]
    jobs.recover_selection()
    assert "interrupted" in jobs.status(ticket, receipt["job"])["stage"]
    assert editor.pending_selection()[0] is None


def test_consumer_retries_picker_release_after_storage_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.jobs import EditJobs
    from final_cut.picker import FolderPicker
    from final_cut.protocol import Cut, HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    prior = editor.select(folder)["grant"]
    picker = FolderPicker(editor)
    jobs = EditJobs(editor, lambda _: {"preview": "verified", "version": VERSION})
    old = jobs.submit(Cut(operation="cut", grant=prior, shots=[Shot(clip=CLIP, first=0, end=2)]))[
        "job"
    ]
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        picker.ticket = receipt["grant"]
    ticket = receipt["grant"]
    with monkeypatch.context() as patch:
        patch.setattr(
            editor, "end_selection", Mock(side_effect=OSError("Transient storage failure"))
        )
        picker.cancel_reel(ticket)
    assert picker.ticket == ticket and editor.pending_selection()[0] == ticket
    jobs.update(receipt["job"], "failed", "Picker expired")
    with contextlib.closing(jobs):
        jobs.thread.start()
        for _ in range(150):
            if jobs.status(prior, old)["status"] == "complete":
                break
            time.sleep(0.01)
        assert jobs.status(prior, old)["status"] == "complete"
        assert jobs.status(ticket, receipt["job"])["stage"] == "Picker expired"


def test_slow_picker_shutdown_releases_grant_before_waiting(tmp_path: Path) -> None:
    import subprocess
    from unittest.mock import Mock

    from final_cut.picker import FolderPicker

    editor = Editor(tmp_path / "state", 0)
    picker = FolderPicker(editor)
    ticket = editor.begin_selection(reel=True)
    picker.ticket = ticket
    process = Mock()
    process.poll.return_value = None

    def timeout(*, timeout: int) -> None:
        assert timeout > 0 and editor.pending_selection()[0] is None
        raise subprocess.TimeoutExpired("picker", timeout)

    process.communicate.side_effect = timeout
    picker.process = process
    picker.cancel_reel(ticket)
    assert picker.ticket is None and picker.closing is process
    process.kill.assert_called_once()
    with pytest.raises(ValueError, match="still closing"):
        picker.start_reel()


def test_picker_expires_without_a_free_queue_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.picker import FolderPicker

    editor = Editor(tmp_path / "state", 0)
    source = tmp_path / "originals"
    source.mkdir()
    prior = editor.select(source)["grant"]
    panel = Mock()
    panel.poll.return_value = None
    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *args, **kw: panel)
    monkeypatch.setattr("final_cut.picker.REEL_PICKER_TIMEOUT", 0.05)
    picker = FolderPicker(editor)
    with picker.lock:
        ticket = picker.start_reel()
    try:
        for _ in range(100):
            if editor.pending_selection()[0] is None:
                break
            time.sleep(0.01)
        assert editor.active(prior) == prior
        with picker.lock:
            status = picker.reel_status(ticket)
        assert status and "expired" in status["stage"]
        panel.terminate.assert_called_once()
    finally:
        with picker.lock:
            picker.close()


@pytest.mark.parametrize("late", [False, True])
def test_busy_queue_accepts_only_a_timely_reel_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    from unittest.mock import Mock

    from final_cut.picker import FolderPicker

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    prior = editor.select(folder)["grant"]
    panel = Mock(returncode=0)
    panel.poll.return_value = 0
    panel.communicate.return_value = (
        json.dumps({"folder": str(folder), "share_notes": False}).encode(),
        None,
    )
    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *args, **kw: panel)
    if late:
        monkeypatch.setattr("final_cut.picker.REEL_PICKER_TIMEOUT", 0)
    picker = FolderPicker(editor)
    with picker.lock:
        ticket = picker.start_reel()
    try:
        for _ in range(100):
            if editor.pending_selection()[0] is None:
                break
            time.sleep(0.01)
        assert editor.active(prior if late else ticket) == (prior if late else ticket)
        with picker.lock:
            if not late:
                with pytest.raises(ValueError, match="collecting"):
                    picker.start_reel()
            result = picker.reel_status(ticket)
        assert result
        if late:
            assert "expired" in result["stage"]
        else:
            assert result["grant"] == ticket
    finally:
        picker.stopping.set()
        with picker.lock:
            picker.close()


def test_reel_preserves_an_uncollected_manual_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.picker import FolderPicker

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    prior = editor.select(folder)["grant"]
    panel = Mock(returncode=0)
    panel.poll.return_value = 0
    panel.communicate.return_value = (
        json.dumps({"folder": str(folder), "share_notes": False}).encode(),
        None,
    )
    opener = Mock(return_value=panel)
    monkeypatch.setattr("final_cut.picker.subprocess.Popen", opener)
    picker = FolderPicker(editor)
    picker.start()
    ticket = picker.ticket
    with pytest.raises(ValueError, match="folder"):
        picker.start_reel()
    assert editor.recorded_grant() == prior and picker.ticket == ticket
    result = picker.result()
    assert result and result["grant"] == ticket
    opener.assert_called_once()


@pytest.mark.parametrize("delay", ["lock", "publish"])
def test_late_folder_cannot_publish_active_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: str
) -> None:
    import os
    from unittest.mock import Mock

    from final_cut import editor as editor_module

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    prior = editor.select(folder)["grant"]
    ticket = editor.begin_selection(reel=True)
    now = 0
    monkeypatch.setattr(editor_module, "time", Mock(monotonic=lambda: now))
    acquire = editor.grant_lock

    @contextlib.contextmanager
    def lock() -> Iterator[None]:
        nonlocal now
        with acquire():
            if delay == "lock":
                now = 2
            yield

    monkeypatch.setattr(editor, "grant_lock", lock)
    fsync = os.fsync

    def flush(fd: int) -> None:
        nonlocal now
        fsync(fd)
        if delay == "publish":
            now = 2

    monkeypatch.setattr(os, "fsync", flush)
    with pytest.raises(TimeoutError):
        editor.select(folder, ticket=ticket, deadline=1)
    assert editor.recorded_grant() == prior
    assert not (editor.state / ticket).exists()


def test_committed_choice_outlives_marker_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    prior = editor.select(folder)["grant"]
    ticket = editor.begin_selection(reel=True)
    pending = editor.state / "pending-selection.json"
    unlink = Path.unlink

    def fail_cleanup(path: Path, missing_ok: bool = False) -> None:
        if path == pending:
            raise OSError("Transient cleanup failure")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_cleanup)
        assert editor.select(folder, ticket=ticket)["grant"] == ticket
        assert editor.active(ticket) == ticket
        with pytest.raises(ValueError):
            editor.active(prior)


def test_reel_respects_standalone_reply_until_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.picker import FolderPicker
    from final_cut.protocol import Select

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    panel = Mock(returncode=0)
    panel.poll.return_value = 0
    panel.communicate.return_value = (
        json.dumps({"folder": str(folder), "share_notes": False}).encode(),
        None,
    )
    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *args, **kw: panel)
    picker = FolderPicker(editor)
    picker.start()
    with contextlib.ExitStack() as reply:
        chosen = worker.dispatch(editor, Select(operation="select"), picker, acknowledgement=reply)
        with picker.lock, pytest.raises(ValueError, match="reply"):
            picker.start_reel()
        assert editor.active(chosen["grant"]) == chosen["grant"]
    with picker.lock:
        assert picker.start_reel() != chosen["grant"]
        picker.stopping.set()
        picker.close()


def test_picker_publishes_expiry_with_no_available_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.jobs import EditJobs
    from final_cut.picker import FolderPicker
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    panel = Mock()
    panel.poll.return_value = None
    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *a, **kw: panel)
    monkeypatch.setattr("final_cut.picker.REEL_PICKER_TIMEOUT", 0.05)
    jobs = EditJobs(editor, lambda _: {})
    picker = FolderPicker(editor)
    picker.fail_choice = jobs.fail_choice
    try:
        with (
            picker.lock,
            jobs.submission(
                HighlightReel(operation="highlight_reel", seconds=2),
                select_folder=picker.start_reel,
            ) as receipt,
        ):
            ticket = receipt["grant"]
        for _ in range(150):
            if jobs.status(ticket, receipt["job"])["status"] == "failed":
                break
            time.sleep(0.01)
        jobs.update(receipt["job"], "running", "A stale consumer tried to start the job")
        assert "expired" in jobs.status(ticket, receipt["job"])["stage"]
        assert jobs.status(ticket, receipt["job"])["status"] == "failed"
    finally:
        picker.stopping.set()
        with picker.lock:
            picker.close()


def test_confirmed_reel_choice_remains_reserved_after_restart(tmp_path: Path) -> None:
    from final_cut.jobs import EditJobs
    from final_cut.picker import FolderPicker
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    jobs = EditJobs(editor, lambda _: {})
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        ticket = receipt["grant"]
    editor.select(folder, ticket=ticket)
    restarted = EditJobs(editor, lambda _: {})
    restarted.recover_selection()
    picker = FolderPicker(editor)
    picker.unclaimed_choice = restarted.unclaimed_choice
    with pytest.raises(ValueError, match="collecting"):
        picker.start_reel()
    restarted.claim_choice("not-that-job", ticket)
    assert restarted.unclaimed_choice(ticket)
    restarted.claim_choice(receipt["job"], ticket)
    assert not restarted.unclaimed_choice(ticket)


def test_picker_pause_retries_the_same_range_after_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.editor import ReelSelectionPendingError
    from final_cut.jobs import EditJobs
    from final_cut.protocol import Excerpt, ReviewExcerpts

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    shot = Shot(clip=CLIP, first=0, end=24)
    paused = ReelSelectionPendingError("Picker suspended the grant before cancellation")
    excerpt = Mock(side_effect=[paused, {"evidence_id": VERSION}])
    monkeypatch.setattr(editor, "excerpt", excerpt)
    with pytest.raises(ReelSelectionPendingError):
        worker._dispatch_media(editor, Excerpt(operation="excerpt", grant=grant, shot=shot))
    execute = Mock(side_effect=[paused, {"evidence_id": VERSION}])
    jobs = EditJobs(editor, execute)
    job = jobs.submit(ReviewExcerpts(operation="review_excerpts", grant=grant, shots=[shot]))["job"]
    for expected in ["queued", "complete"]:
        with jobs.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
        jobs.process(row)
        status = jobs.status(grant, job)
        assert status["status"] == expected
        assert status["gap_count"] == 0
    assert status["result"]["evidence"] == [VERSION]
    assert execute.call_count == 2


def test_picker_pause_does_not_exclude_a_reel_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from final_cut.editor import ReelSelectionPendingError
    from final_cut.protocol import HighlightReel
    from final_cut.reel import make_preview

    editor = Mock()
    editor.inventory.return_value = {"clips": [{"id": CLIP, "fps": "24"}]}
    editor.catalog_host = None
    shot = Shot(clip=CLIP, first=0, end=24)
    editor.coverage.inspect.return_value = {
        "status": "complete",
        "motion_audio": {"candidates": [shot.model_dump()]},
    }
    monkeypatch.setattr(
        "final_cut.stability.screen", Mock(side_effect=ReelSelectionPendingError("Paused"))
    )
    with pytest.raises(ReelSelectionPendingError):
        make_preview(
            editor,
            CLIP,
            HighlightReel(operation="highlight_reel", seconds=1, grant=CLIP),
            Mock(),
            Mock(),
            threading.Event(),
        )


@pytest.mark.parametrize("resume", ["cancel", "damaged", "replace"])
def test_finished_reel_waits_for_receipt_without_rescreening(tmp_path: Path, resume: str) -> None:
    from final_cut.editor import movie_digest
    from final_cut.jobs import EditJobs
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    version = editor.state / grant / VERSION
    version.mkdir()
    preview = version / "preview.mp4"
    renders: list[str] = []

    def render(
        req: HighlightReel, job: str, stage: ReelStage, stopping: threading.Event
    ) -> dict[str, str]:
        preview.write_bytes(b"verified render")
        (version / "verified.json").write_text(json.dumps(movie_digest(preview)))
        if not renders:
            renders.append(editor.begin_selection(reel=True))
        else:
            renders.append("replacement")
        return {"preview": "private preview", "version": VERSION}

    jobs = EditJobs(editor, lambda _: {}, render)
    receipt = jobs.submit(HighlightReel(operation="highlight_reel", grant=grant, seconds=2))
    job = receipt["job"]

    def consume(queue: EditJobs) -> None:
        with queue.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
        queue.process(row)

    consume(jobs)
    assert jobs.status(grant, job)["status"] == "queued"
    assert jobs.status(grant, job)["result"] == {}
    if resume == "replace":
        editor.select(folder, ticket=renders[0])
    else:
        editor.end_selection(renders[0])
    if resume == "damaged":
        preview.write_bytes(b"changed")
    restarted = EditJobs(editor, lambda _: {}, render)
    consume(restarted)
    assert len(renders) == (2 if resume == "damaged" else 1)
    if resume == "replace":
        with pytest.raises(ValueError):
            restarted.status(grant, job)
    else:
        assert restarted.status(grant, job)["result"]["version"] == VERSION


def test_expired_picker_restores_grant_before_queue_storage_recovers(tmp_path: Path) -> None:
    import sqlite3

    from final_cut.jobs import EditJobs
    from final_cut.picker import FolderPicker
    from final_cut.protocol import HighlightReel

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "footage"
    folder.mkdir()
    prior = editor.select(folder)["grant"]
    jobs = EditJobs(editor, lambda _: {})
    picker = FolderPicker(editor)
    with jobs.submission(
        HighlightReel(operation="highlight_reel", seconds=2),
        select_folder=lambda: editor.begin_selection(reel=True),
    ) as receipt:
        ticket = picker.ticket = receipt["grant"]

    def busy(handle: str, reason: str) -> None:
        raise sqlite3.OperationalError("Database is locked")

    picker.fail_choice = busy
    picker.cancel_reel(ticket, reason="Picker expired")
    assert editor.active(prior) == prior
    with pytest.raises(ValueError, match="Folder access changed"):
        editor.select(folder, ticket=ticket)
    picker.fail_choice = jobs.fail_choice
    picker.cancel_reel(ticket)
    assert jobs.status(ticket, receipt["job"])["stage"] == "Picker expired"


def test_unmeasured_focus_is_reported_as_a_measurement_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from final_cut.protocol import HighlightReel
    from final_cut.reel import make_preview

    shot = Shot(clip=CLIP, first=0, end=24)
    editor = Mock()
    editor.catalog_host = None
    editor.inventory.return_value = {"fps": "24", "clips": [{"id": CLIP}]}
    editor.coverage.sweep = None
    editor.coverage.inspect.return_value = {
        "status": "complete",
        "motion_audio": {"candidates": [shot.model_dump()]},
    }
    monkeypatch.setattr("final_cut.stability.screen", Mock(return_value=([shot], "local_motion")))
    monkeypatch.setattr(
        "final_cut.video_tasks.focus_ranges", Mock(side_effect=ValueError("Decode failed"))
    )
    result = make_preview(
        editor,
        CLIP,
        HighlightReel(operation="highlight_reel", seconds=1, grant=CLIP),
        Mock(),
        Mock(),
        threading.Event(),
    )
    assert result and "sharpness could not be measured" in result["stage"]
    assert result["focus_unmeasured_ranges"] == 1


def test_additional_screening_stops_at_the_last_evidence_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from final_cut.protocol import HighlightReel
    from final_cut.reel import make_preview
    from task_library.video import Span

    # Nine distinct short candidates initially yield 63 reviewable pieces.
    candidates = [Shot(clip=f"{i:032x}", first=0, end=175) for i in range(12)]
    editor = Mock()
    editor.catalog_host = None
    editor.inventory.return_value = {"fps": "24", "clips": [{"id": s.clip} for s in candidates]}
    editor.coverage.inspect.return_value = {
        "status": "complete",
        "motion_audio": {"candidates": [s.model_dump() for s in candidates[:9]]},
    }
    screen = Mock(side_effect=lambda editor, grant, shot, native: ([shot], "local_motion"))
    monkeypatch.setattr("final_cut.stability.screen", screen)
    focus = []
    for first in range(0, 175, 25):
        focus.extend([Span(first, first + 24, "usable"), Span(first + 24, first + 25, "excluded")])
    monkeypatch.setattr(
        "final_cut.video_tasks.focus_ranges", Mock(return_value=(focus, "subject_regions"))
    )
    execute = Mock(
        side_effect=[
            *[{"evidence_id": f"{i:032x}"} for i in range(63)],
            {
                "additional_frames_needed": 1,
                "additional_candidates": [s.model_dump() for s in candidates[9:]],
            },
            {"evidence_id": f"{63:032x}"},
            {
                "additional_frames_needed": 0,
                "shots": [candidates[0].model_copy(update={"end": 1})],
                "shot_reasons": [],
            },
            {"preview": "receipt"},
        ]
    )
    progress = Mock()
    result = make_preview(
        editor,
        CLIP,
        HighlightReel(operation="highlight_reel", seconds=1, grant=CLIP),
        execute,
        progress,
        threading.Event(),
    )
    assert result and result["preview"] == "receipt"
    assert screen.call_count == 10
    labels = [call.args[0] for call in progress.call_args_list]
    assert "Checking camera stability · 10 ranges from 10 clips considered" in labels
    assert "Choosing highlights · 64 excerpts from 10 clips" in labels
    assert "Rendering preview · 1 shot from 1 clip" in labels


async def test_catalog_folder_is_available_without_a_reel_or_an_open_chat(tmp_path: Path) -> None:
    server = create_server(tmp_path / "paired.sock")
    methods = {tool.name for tool in await server.list_tools()}
    assert "catalog_folder" in methods


def test_reel_honors_editorial_sequence_for_opening_and_ending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from final_cut.observations import rank

    shots = [Shot(clip=f"{i:032x}", first=0, end=60) for i in range(3)]
    decisions = {
        "0": {"quality": "strong", "reason": "clear_action", "position": 1},
        "1": {"quality": "usable", "reason": "natural_sound", "position": 2},
        "2": {"quality": "usable", "reason": "complete_beat", "position": 0},
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps(decisions)),
    )
    assert [i for i, _ in rank(tmp_path, [{}] * 3, shots, 180, "End quietly.")] == [2, 0, 1]
