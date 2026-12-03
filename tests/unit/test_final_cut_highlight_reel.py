"""One approved request must take the owner from the Mac picker to a verified preview."""

import contextlib
import json
import socketserver
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult

from final_cut import worker
from final_cut.editor import Editor
from final_cut.plan import Shot
from final_cut.server import create_server
from tests.unit.test_final_cut_readiness import peer

CLIP = "a" * 32
VERSION = "b" * 32


@pytest.mark.parametrize(
    "scenario", ["choose", "reuse", "cancel", "shortfall", "review_gap", "shake", "overrun"]
)
async def test_one_reel_request_reaches_preview_without_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    choose_folder = scenario in {"choose", "cancel"}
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

        def communicate(self) -> tuple[bytes, None]:
            if scenario == "cancel":
                return b"cancelled", None
            return json.dumps({"folder": str(source), "share_notes": False}).encode(), None

    def inventory(grant: str | None = None) -> dict[str, Any]:
        stages.append("inventory")
        return {"grant": editor.active(grant), "clips": [{"id": CLIP}]}

    def coverage(_: Any) -> dict[str, Any]:
        candidates = [shots[0].model_dump()]
        if scenario in {"shake", "overrun"}:
            candidates = [Shot(clip=CLIP, first=0, end=8).model_dump()]
        return {"status": "complete", "motion_audio": {"candidates": candidates}}

    def excerpt(grant: str, shot: Shot, analyze: bool) -> dict[str, Any]:
        editor.active(grant)
        assert analyze
        stages.append(f"review {shot.first}")
        if scenario == "review_gap":
            raise ValueError("Private source label")
        return {"evidence_id": f"{shot.first:032x}", "observations": "private notes"}

    def recommend(grant: str, evidence: list[str], seconds: int, brief: str, **_: Any) -> Any:
        editor.active(grant)
        assert (seconds, brief) == (2, "Natural sound.")
        stages.append("rank")
        if scenario in {"shake", "overrun"}:
            assert evidence == [f"{4:032x}"]
            selected = Shot(clip=CLIP, first=4 if scenario == "shake" else 0, end=8)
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
        if scenario == "shake":
            assert selected == [Shot(clip=CLIP, first=4, end=8)]
        else:
            assert selected == shots
        return {"version": VERSION, "preview": "verified local preview"}

    monkeypatch.setattr("final_cut.picker.subprocess.Popen", lambda *a, **kw: Panel())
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
                assert grant != old_grant and not stages
                pending = await server.call_tool("job_status", {"grant": grant, "job": job})
                assert isinstance(pending, CallToolResult) and pending.structured_content
                assert pending.structured_content["status"] in {"queued", "running"}
                with pytest.raises(ValueError):
                    editor.active(grant)
            release.set()
            for _ in range(300):
                response = await server.call_tool("job_status", {"grant": grant, "job": job})
                assert isinstance(response, CallToolResult)
                status = response.structured_content
                assert status and "private notes" not in json.dumps(status)
                if status["status"] in {"complete", "gaps", "failed"}:
                    break
                time.sleep(0.02)
            if scenario in {"cancel", "shortfall", "review_gap", "overrun"}:
                assert status["status"] == "failed", status
                assert "render" not in stages
                if scenario == "cancel":
                    assert not stages
                if scenario == "review_gap":
                    assert status["gap_count"] == 1 and "rank" not in stages
                return
            assert status["status"] == "complete", status
            assert status["result"]["version"] == VERSION
            if scenario == "shake":
                assert status["result"]["additional_frames_needed"] == 1
                assert "review 4" in stages and "review 0" not in stages
                return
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


async def test_older_queue_never_receives_a_reel_request(tmp_path: Path) -> None:
    path = tmp_path / "edit.sock"
    with peer(path, lambda _: {"editing_protocol": 1, "highlight_reel": True}) as calls:
        result = await create_server(path).call_tool("highlight_reel", {"seconds": 2})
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


async def test_reel_lost_acknowledgement_does_not_open_another_picker(tmp_path: Path) -> None:
    path = tmp_path / "edit.sock"
    with peer(
        path,
        lambda request: (
            {"editing_protocol": 1, "highlight_reel": True, "stability_screening": True}
            if request["operation"] == "capabilities"
            else None
        ),
    ) as calls:
        result = await create_server(path).call_tool("highlight_reel", {"seconds": 60})
    assert isinstance(result, CallToolResult) and result.is_error
    assert result.structured_content == {"effect_status": "unknown", "status": "reply_incomplete"}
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
