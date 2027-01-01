"""The assistant roster, Mac permission, immutable plan and import receipt boundaries."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_core.config import ConfigurationError, load_settings
from agent_core.domain.mcp import MCPRemoteTool
from agent_core.mcp.configuration import final_cut_config
from agent_core.mcp.mapping import map_discovered_tools
from final_cut.editor import Editor, compare_export, write_json
from final_cut.media import fingerprint, source
from final_cut.plan import Change, Clip, Shot, revised, timecode_frames, timeline
from final_cut.protocol import REQUEST
from final_cut.server import create_server
from tests.unit.test_config import base_environment


def test_operator_socket_enables_the_mac_editor() -> None:
    assert load_settings(base_environment()).final_cut_socket is None
    path = "/private/run/veetbot/cut.sock"
    assert (
        load_settings({**base_environment(), "AGENT_FINAL_CUT_SOCKET": path}).final_cut_socket
        == path
    )
    with pytest.raises(ConfigurationError):
        load_settings({**base_environment(), "AGENT_FINAL_CUT_SOCKET": "relative"})


@pytest.mark.asyncio
async def test_normal_mcp_registry_accepts_every_tool_and_discovers_the_skill(
    tmp_path: Path,
) -> None:
    server = create_server(tmp_path / "missing.sock")
    tools = tuple(
        MCPRemoteTool(name=t.name, description=t.description or "", input_schema=t.input_schema)
        for t in await server.list_tools()
    )
    config = final_cut_config("test", "/private/editor.sock")
    mapped = map_discovered_tools(config, tools)
    assert not mapped.rejected
    assert {tool.remote_name for tool in mapped.accepted} == {
        "inventory",
        "rough_cut",
        "highlight_reel",
        "catalog_folder",
        "list_analyzers",
        "analyze_range",
        "select_folder",
        "review_excerpts",
        "job_status",
        "excerpt",
        "deliver",
        "revise",
        "recommend",
        "reconcile",
    }
    assert {p.name for p in await server.list_prompts()} == {"editing"}
    assert config.required_scopes == {"mcp.final_cut.use"}
    assert config.operator_configured


def test_mac_grant_retains_no_access_after_rotation_or_revocation(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 1234)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    external = tmp_path / "outside.mov"
    external.write_bytes(b"outside")
    (folder / "link.mov").symlink_to(external)
    assert editor.inventory()["clips"] == []
    with editor.directory(grant) as (fd, _), pytest.raises(OSError):
        source(fd, "link.mov")
    with pytest.raises(ValidationError):
        REQUEST.validate_python({"operation": "deliver", "grant": grant, "version": "../outside"})
    editor.select(folder)
    with pytest.raises(ValueError, match="permission changed"):
        editor.plan(grant, "0" * 32)
    (editor.state / "active.json").unlink()
    with pytest.raises(ValueError, match="Select a footage folder"):
        editor.inventory()


def test_round_trip_compares_the_source_link_and_every_rational_frame(tmp_path: Path) -> None:
    original = tmp_path / "take.mov"
    original.touch()
    cid = "1" * 32
    fps = Fraction(30000, 1001)
    clip = Clip(
        id=cid,
        name=original.name,
        fingerprint=fingerprint(original.stat()),
        fps=str(fps),
        frames=360,
        origin=timecode_frames("01:00:00;00", fps),
        width=640,
        height=360,
        channels=1,
    )
    assert clip.origin == 107892
    parent = [Shot(clip=cid, first=10, end=60), Shot(clip=cid, first=92, end=200, fade_in=2)]
    shots = revised(
        parent, [Change(index=0, action="replace", shot=Shot(clip=cid, first=10, end=120))]
    )
    assert parent[0].end == 60 and shots[1] == parent[1]
    version = "2" * 32
    export = tmp_path / "timeline.fcpxml"
    clips = {cid: clip}
    library = tmp_path / "Reel.fcpbundle"
    library.mkdir()
    export.write_bytes(timeline(version, shots, clips, tmp_path, library))
    with pytest.raises(ValueError, match="re-export"):
        compare_export(export, shots, clips, tmp_path, version, library)
    tree = ET.parse(export)
    project = tree.getroot().find("project")
    assert project is not None
    tree.getroot().remove(project)
    project.set("uid", "A7DB6459-00AB-40BB-B04E-56C81946701C")
    exported_library = ET.SubElement(tree.getroot(), "library", location=library.as_uri())
    ET.SubElement(exported_library, "event").append(project)
    tree.write(export)
    compare_export(export, shots, clips, tmp_path, version, library)
    fmt = tree.find("./resources/format")
    assert fmt is not None
    fmt.set("frameDuration", "1001/60000s")
    tree.write(export)
    with pytest.raises(ValueError, match="frame rate"):
        compare_export(export, shots, clips, tmp_path, version, library)
    fmt.set("frameDuration", "2002/60000s")
    node = tree.find(".//spine/asset-clip")
    assert node is not None
    node.set("start", f"{(clip.origin + 11) / fps}s")
    tree.write(export)
    with pytest.raises(ValueError, match="start"):
        compare_export(export, shots, clips, tmp_path, version, library)


@pytest.fixture
def prepared_delivery(tmp_path: Path) -> tuple[Editor, str, str, Path, Path]:
    import hashlib

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    original = folder / "original.mov"
    original.write_bytes(b"fixed original")
    grant = editor.select(folder)["grant"]
    cid = "a" * 32
    version = "b" * 32
    c = Clip(
        id=cid,
        name=original.name,
        fingerprint=fingerprint(original.stat()),
        fps="25",
        frames=150,
        origin=0,
        width=640,
        height=360,
        channels=2,
    )
    write_json(editor.state / grant / "clips.json", {cid: c.model_dump()})
    work = editor.state / grant / version
    work.mkdir()
    write_json(work / "plan.json", {"shots": [Shot(clip=cid, first=3, end=93).model_dump()]})
    (work / "preview.mp4").write_bytes(b"fixture verified render")
    write_json(
        work / "verified.json", hashlib.sha256((work / "preview.mp4").read_bytes()).hexdigest()
    )
    return editor, grant, version, work, original


def test_delivery_replay_after_lost_ack_does_not_reopen_final_cut(
    prepared_delivery: tuple[Editor, str, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    editor, grant, version, work, original = prepared_delivery
    calls = []

    def lost(args: list[str], **_kwargs: object) -> None:
        calls.append(args)
        raise OSError("Launch unavailable")

    monkeypatch.setattr(subprocess, "Popen", lost)
    delivered = editor.deliver(grant, version)
    assert delivered["timeline"].endswith(f"/{version}/timeline.fcpxml")
    assert "unconfirmed" in delivered["import"].lower()
    assert "unconfirmed" in editor.deliver(grant, version)["import"].lower()
    assert "manually" in delivered["import"].lower()
    assert editor.deliver(grant, version)["import"] == delivered["import"]
    assert len(calls) == 1
    assert (work / "movie.mp4").samefile(work / "preview.mp4")
    original.unlink()
    with pytest.raises(FileNotFoundError):
        editor.deliver(grant, version)


def test_local_recommendations_return_only_reviewed_nonoverlapping_ranges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import observations

    editor = Editor(tmp_path / "state", 59381, tmp_path)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    ids = ["1" * 32, "2" * 32]
    clips = {
        cid: Clip(
            id=cid,
            name=f"{cid}.mov",
            fingerprint=cid,
            fps="25",
            frames=150,
            origin=0,
            width=640,
            height=360,
            channels=2,
        ).model_dump()
        for cid in ids
    }
    write_json(editor.state / grant / "clips.json", clips)
    evidence = []
    for i, shot in enumerate(
        [
            Shot(clip=ids[0], first=0, end=50),
            Shot(clip=ids[0], first=25, end=75),
            Shot(clip=ids[1], first=25, end=100),
        ]
    ):
        key = f"{i:032x}"
        evidence.append(key)
        work = editor.state / grant / key
        work.mkdir()
        write_json(work / "range.json", shot.model_dump())
        write_json(work / "notes.json", {"transcript": "Private speech"})
    monkeypatch.setattr(
        observations,
        "rank",
        lambda *_args: [(0, "clear_action"), (1, "steady_composition"), (2, "natural_sound")],
    )
    result = editor.recommend(grant, evidence, 4, "Open with the strongest action.")
    assert [(s["clip"], s["first"], s["end"]) for s in result["shots"]] == [
        (ids[0], 0, 50),
        (ids[1], 25, 75),
    ]
    assert result["additional_frames_needed"] == 0
    assert [r["editorial_reason"] for r in result["shot_reasons"]] == [
        "clear_action",
        "natural_sound",
    ]
    assert "Private speech" not in str(result)
    shots = [
        Shot(clip=ids[0], first=30, end=55),
        Shot(clip=ids[0], first=0, end=50, fade_in=40, fade_out=10),
    ]
    for key, shot in zip(evidence[:2], shots, strict=True):
        write_json(editor.state / grant / key / "range.json", shot.model_dump())
    monkeypatch.setattr(
        observations, "rank", lambda *_args: [(0, "clear_action"), (1, "steady_composition")]
    )
    prefix = editor.recommend(grant, evidence[:2], 2)
    checked = [Shot.model_validate(row) for row in prefix["shots"]]
    assert [(s.first, s.end) for s in checked] == [(30, 55), (0, 25)]
    assert prefix["additional_frames_needed"] == 0

    # A short amount of remaining time must not force a flash at the end.
    for key, shot in zip(
        evidence[:2],
        [Shot(clip=ids[0], first=0, end=46), Shot(clip=ids[1], first=0, end=50)],
        strict=True,
    ):
        write_json(editor.state / grant / key / "range.json", shot.model_dump())
    balanced = editor.recommend(grant, evidence[:2], 2)
    lengths = [row["end"] - row["first"] for row in balanced["shots"]]
    assert lengths == [25, 25]
    assert [r["end"] for r in balanced["shot_reasons"]] == [25, 25]


def test_inventory_skips_disappearing_clip_and_bounds_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from final_cut import media

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    editor.select(folder)
    monkeypatch.setattr(os, "listdir", lambda fd: ["gone.mov"])
    assert editor.inventory()["unsupported"] == 1
    (folder / "gone.mov").touch()

    def expire(*args: object, **kwargs: object) -> Clip:
        assert kwargs.get("deadline") is not None
        raise TimeoutError

    monkeypatch.setattr(media, "inspect_clip", expire)
    with pytest.raises(ValueError, match="smaller folder"):
        editor.inventory()


@pytest.mark.asyncio
async def test_mac_socket_failure_carries_effect_status(tmp_path: Path) -> None:
    import socket
    import threading

    from mcp.types import CallToolResult

    endpoint = tmp_path / "editor.sock"
    server = create_server(endpoint)
    args = {"grant": "a" * 32, "version": "b" * 32}
    result = await server.call_tool("deliver", args)
    assert isinstance(result, CallToolResult) and result.is_error
    assert result.structured_content == {"effect_status": "not_applied"}
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        listener.listen()

        def drop() -> None:
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)

        thread = threading.Thread(target=drop)
        thread.start()
        result = await server.call_tool("deliver", args)
        thread.join(5)
    assert isinstance(result, CallToolResult) and result.is_error
    assert result.structured_content == {"effect_status": "unknown"}


def test_socket_restart_preserves_active_listeners_and_regular_files(tmp_path: Path) -> None:
    import socket

    from final_cut import worker

    path = tmp_path / "editor.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        with pytest.raises(ValueError, match="running"):
            worker.clear_stale_socket(path)
    worker.clear_stale_socket(path)
    assert not path.exists()
    path.touch()
    with pytest.raises(ValueError, match="socket"):
        worker.clear_stale_socket(path)
    assert path.is_file()


def test_damaged_preview_renders_a_new_immutable_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import media

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    original = folder / "clip.mov"
    original.touch()
    grant = editor.select(folder)["grant"]
    cid = "a" * 32
    c = Clip(
        id=cid,
        name=original.name,
        fingerprint=fingerprint(original.stat()),
        fps="25",
        frames=75,
        origin=0,
        width=640,
        height=360,
        channels=1,
    )
    write_json(editor.state / grant / "clips.json", {cid: c.model_dump()})
    shots = [Shot(clip=cid, first=0, end=25)]
    monkeypatch.setattr(media, "run", lambda *_args: b"")
    monkeypatch.setattr(
        media, "render", lambda fd, shots, clips, output: output.write_bytes(b"video")
    )
    first = editor.cut(grant, shots)["version"]
    path = editor.state / grant / first / "preview.mp4"
    path.write_bytes(b"damaged")
    fresh = editor.cut(grant, shots)["version"]
    assert fresh != first and editor.plan(grant, fresh) == shots
    assert editor.cut(grant, shots)["version"] == fresh
    assert path.read_bytes() == b"damaged"


def test_export_input_size_policy(tmp_path: Path) -> None:
    export = tmp_path / "oversize.fcpxml"
    with export.open("wb") as f:
        f.truncate(8_000_001)
    with pytest.raises(ValueError, match="8 MB"):
        compare_export(export, [], {}, tmp_path, "", tmp_path)


def test_playback_withdraws_active_stream_and_never_serves_notes(tmp_path: Path) -> None:
    import http.client
    import socket
    import threading
    from http.server import HTTPServer

    from final_cut.worker import playback_handler

    editor = Editor(tmp_path / "state", 59381)
    raw = tmp_path / "raw"
    raw.mkdir()
    grant = editor.select(raw)["grant"]
    key = "f" * 32
    artifacts = editor.state / grant / key
    artifacts.mkdir()
    (artifacts / "notes.json").write_text("Local notes")
    size = 16 * 1024 * 1024
    with (artifacts / "movie.mp4").open("wb") as movie:
        movie.truncate(size)
    handler = playback_handler(editor)
    address = ("127.0.0.1", editor.port)
    with HTTPServer(address, handler, bind_and_activate=False) as server:

        def handle(connection: socket.socket) -> None:
            with connection:
                handler(connection, address, server)

        for name in ("notes.json", "movie.mp4"):
            reader, writer = socket.socketpair()
            with reader, writer:
                reader.settimeout(10)

                thread = threading.Thread(target=handle, args=(writer,))
                thread.start()
                client = http.client.HTTPConnection(*address)
                client.sock = reader
                try:
                    client.request("GET", f"/{grant}/{key}/{name}")
                    with client.getresponse() as response:
                        if name == "notes.json":
                            assert response.status == 404
                            assert b"Local notes" not in response.read()
                        else:
                            assert response.status == 200
                            editor.revoke()
                            assert len(response.read(size)) < size
                finally:
                    client.close()
                    thread.join(5)


def test_final_cut_launch_wait_releases_the_grant_lock(
    prepared_delivery: tuple[Editor, str, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl
    import subprocess
    from unittest.mock import MagicMock

    editor, grant, version, _, _ = prepared_delivery
    child = MagicMock()
    child.__enter__.return_value = child

    def check_unlocked(*_args: object, **_kwargs: object) -> int:
        with (editor.state / "grant.lock").open("a+b") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return 0

    child.wait.side_effect = check_unlocked
    child.communicate.side_effect = check_unlocked
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: child)
    assert editor.deliver(grant, version)["movie_verified"]
    child.wait.assert_called_once()


@pytest.mark.parametrize(
    ("state", "expected"),
    [("1", True), ("0", False), (1, True), (0, False), ("-1", False)],
)
def test_folder_picker_reports_only_checked_scene_sharing(state: str | int, expected: bool) -> None:
    import json
    import subprocess

    from final_cut.picker import _PANEL

    # Run the actual panel script. The macOS JavaScript bridge can return a string
    # for NSButton.state even after the script sets it with a number.
    appkit = """
    const ObjC = {import() {}, unwrap: value => value}
    const mockPanel = {
        URL: {path: "/footage"},
        get runModal() {
            this.accessoryView.state = JSON.parse(process.argv[1])
            return 1
        }
    }
    const $ = {
        NSApplication: {
            sharedApplication: {setActivationPolicy() {}, activateIgnoringOtherApps() {}}
        },
        NSOpenPanel: {openPanel: mockPanel},
        NSButton: {checkboxWithTitleTargetAction: () => ({})},
        NSModalResponseOK: 1
    }
    """
    output = subprocess.check_output(["node", "-p", appkit + _PANEL, "--", json.dumps(state)])
    assert json.loads(output)["share_notes"] is expected


def test_chat_folder_picker_outlives_request_and_grants_only_the_finished_choice(
    tmp_path: Path,
) -> None:
    import json
    import socket
    import subprocess
    import sys
    import tempfile
    import time
    from typing import Any

    editor = Editor(tmp_path / "state", 0)
    footage = tmp_path / " raw clips "
    footage.mkdir()
    previous_folder = tmp_path / "previous footage"
    previous_folder.mkdir()
    previous = editor.select(previous_folder)["grant"]
    release = tmp_path / "finish"
    # Replace just the native dialog. Exercise the real worker, RPC and grant store.
    script = tmp_path / "picker.py"
    script.write_text(
        "import json, pathlib, sys, time\n"
        "folder, finish = map(pathlib.Path, sys.argv[1:])\n"
        "with finish.with_suffix('.opens').open('a') as log: log.write('open\\n')\n"
        "while not finish.exists(): time.sleep(.01)\n"
        "if finish.read_text() == 'Cancel': print('cancelled'); sys.exit()\n"
        "share_notes = finish.read_text() == 'Share notes'\n"
        "print(json.dumps(dict(folder=str(folder), share_notes=share_notes)))\n"
    )
    boot = """
import subprocess, sys
from pathlib import Path
from final_cut.worker import Editor, serve
state, endpoint, script, folder, finish = map(Path, sys.argv[1:])
popen = subprocess.Popen
def with_dialog(args, **kwargs):
    if args[0] == '/usr/bin/osascript':
        finish.with_suffix('.panel').write_text(args[-1])
        args = [sys.executable, str(script), str(folder), str(finish)]
    return popen(args, **kwargs)
subprocess.Popen = with_dialog
serve(Editor(state, 0), endpoint)
"""
    # macOS Unix socket paths are limited to 104 bytes.
    with tempfile.TemporaryDirectory(dir="/tmp") as sockets:
        endpoint = Path(sockets) / "edit.sock"
        server = subprocess.Popen(
            [sys.executable, "-c", boot, editor.state, endpoint, script, footage, release]
        )

        def request(operation: str) -> dict[str, Any]:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(endpoint))
                client.sendall(json.dumps({"operation": operation}).encode() + b"\n")
                with client.makefile("rb") as reply:
                    result: dict[str, Any] = json.loads(reply.readline())
                    return result

        def finish_choice(choice: str) -> dict[str, Any]:
            release.write_text(choice)
            for _ in range(100):
                outcome = request("inventory")
                if outcome.get("status") != "awaiting_folder":
                    return outcome
                time.sleep(0.02)
            pytest.fail("The worker did not return a completed picker result.")

        try:
            for _ in range(500):
                if endpoint.exists():
                    break
                time.sleep(0.01)
            pending = request("select")
            assert pending["status"] == "awaiting_folder"
            panel = release.with_suffix(".panel").read_text()
            assert "return to Veetbot chat and send Done" in panel
            assert request("select") == request("inventory") == pending
            assert editor.active() == previous
            cancelled = finish_choice("Cancel")
            assert "cancelled" in cancelled["error"]
            assert editor.active(previous) == previous and editor.pending_selection()[0] is None
            assert not editor.ended_tickets()
            assert request("inventory") == cancelled and editor.active() == previous
            release.unlink()
            assert request("select") == pending
            inventory = finish_choice("Local only")
            assert release.with_suffix(".opens").read_text() == "open\nopen\n"
            assert inventory["grant"] != previous
            config = editor.state / inventory["grant"] / "grant.json"
            assert json.loads(config.read_bytes())["share_notes"] is False
            with editor.directory(inventory["grant"]) as (_, selected):
                assert selected == footage
        finally:
            release.touch()
            server.terminate()
            server.wait(timeout=5)


def test_pending_picker_cannot_restore_revoked_or_replaced_grant(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "footage"
    folder.mkdir()
    editor.select(folder)
    ticket = editor.begin_selection()
    with pytest.raises(ValueError, match="selection is incomplete"):
        editor.inventory()
    editor.revoke()
    with pytest.raises(ValueError, match="access changed"):
        editor.select(folder, ticket=ticket)
    with pytest.raises(ValueError, match="Select a footage folder"):
        editor.active()
    ticket = editor.begin_selection()
    latest = editor.select(folder)["grant"]
    with pytest.raises(ValueError, match="access changed"):
        editor.select(folder, share_notes=True, ticket=ticket)
    assert editor.active() == latest


@pytest.mark.parametrize(
    ("pts", "duration", "needs_copy"),
    [
        ([0, 20, 40], 50, False),
        ([0, 10, 40], 60, True),
        ([0, 20, 40], 100, True),
    ],
)
def test_reader_uses_display_times_and_last_frame_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pts: list[int], duration: int, needs_copy: bool
) -> None:
    import os

    from final_cut import media

    (tmp_path / "clip.mov").touch()
    stream = {
        "codec_type": "video",
        "avg_frame_rate": "29/1",
        "r_frame_rate": "30/1",
        "time_base": "1/600",
        "nb_frames": "3",
        "width": 1280,
        "height": 720,
        "duration_ts": duration,
    }
    monkeypatch.setattr(media, "probe", lambda *a, **kw: {"streams": [stream]})
    monkeypatch.setattr(media, "run", lambda *a, **kw: b"\n".join(str(p).encode() for p in pts))
    directory = os.open(tmp_path, os.O_RDONLY)
    try:
        clip = media.inspect_clip("a" * 32, directory, "clip.mov")
        assert clip.fps == "30" and clip.off_grid == needs_copy
    finally:
        os.close(directory)


@pytest.mark.parametrize("count", [210, 281, 1024])
def test_large_mixed_catalog_remains_addressable_in_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    import json
    import os

    from final_cut import media

    editor = Editor(tmp_path / "private", 1234)
    folder = tmp_path / "footage"
    folder.mkdir()
    editor.select(folder)
    for i in range(count):
        (folder / f"{i}.mov").touch()

    calls = 0

    def inspect(grant: str, fd: int, name: str, *, deadline: float) -> Clip:
        nonlocal calls
        calls += 1
        i = int(Path(name).stem)
        identity = media.fingerprint(os.stat(name, dir_fd=fd))
        return Clip(
            id=media.clip_id(grant, name, identity),
            name=name,
            fps="24" if i == 1 else "30",
            origin=0,
            frames=120,
            width=1280,
            height=720,
            fingerprint=identity,
            channels=2,
        )

    monkeypatch.setattr(media, "inspect_clip", inspect)
    result = editor.inventory()
    assert result["total"] == count and result["unsupported"] == 0
    assert len(result["clips"]) == count
    if count == 210:
        assert len(json.dumps(result)) < 15500
    else:
        from uuid import UUID

        from agent_core.domain.captures import CaptureSections, capture_text
        from agent_core.domain.messages import TextPart
        from agent_core.domain.tool_output import content_bytes

        wire = content_bytes([TextPart(text=json.dumps(result))])
        assert len(wire) < 4 * final_cut_config("test", "/private/editor.sock").maximum_output_bytes
        pages = CaptureSections(capture_text(wire), artifact_id=UUID(int=0), tool="inventory")
        restored = "".join(pages.body(i) for i in range(1, pages.count + 1))
        assert json.loads(restored)["clips"] == result["clips"]
        if count == 1024:
            assert pages.count > 1
    clips = editor.clips(result["grant"])
    assert len(clips) == count and all(c.fps == "30" for c in clips.values())
    assert editor.inventory() == result
    assert calls == count
    (folder / "1.mov").write_bytes(b"changed")
    assert editor.inventory()["total"] == count and calls == count + 1


def test_oversized_selection_returns_an_actionable_chat_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import media
    from final_cut.editor import MAX_FOLDER_CLIPS
    from final_cut.picker import FolderPicker
    from final_cut.protocol import Inventory
    from final_cut.worker import dispatch

    editor = Editor(tmp_path / "private", 1234)
    folder = tmp_path / "footage"
    folder.mkdir()
    editor.select(folder)
    for i in range(MAX_FOLDER_CLIPS + 1):
        (folder / f"{i}.mov").touch()

    def inspect(grant: str, fd: int, name: str, *, deadline: float) -> Clip:
        return Clip(
            id=media.clip_id(grant, name, "fixture"),
            name=name,
            fingerprint="fixture",
            fps="30",
            frames=30,
            origin=0,
            channels=2,
            width=1280,
            height=720,
        )

    monkeypatch.setattr(media, "inspect_clip", inspect)
    result = dispatch(editor, Inventory(operation="inventory"), FolderPicker(editor))
    assert result["status"] == "folder_too_large"
    assert result["clip_limit"] == MAX_FOLDER_CLIPS
    assert str(result["clip_limit"]) in result["next_step"]
    assert "clips" not in result and "coverage" not in result


def test_slow_inventory_resumes_before_whole_folder_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections import Counter

    from final_cut import media
    from final_cut.picker import FolderPicker
    from final_cut.protocol import Inventory
    from final_cut.worker import dispatch

    editor = Editor(tmp_path / "private", 1234)
    folder = tmp_path / "footage"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    (folder / "third.mov").touch()
    attempts: Counter[str] = Counter()

    def inspect(grant: str, fd: int, name: str, *, deadline: float) -> Clip:
        import os

        attempts[name] += 1
        if name == "second.mov" and attempts[name] == 1:
            raise TimeoutError
        return Clip(
            id=media.clip_id(grant, name, "fixture"),
            name=name,
            fingerprint=media.fingerprint(os.stat(name, dir_fd=fd)),
            fps="30",
            frames=30,
            origin=0,
            channels=2,
            width=1280,
            height=720,
        )

    monkeypatch.setattr(media, "inspect_clip", inspect)
    assert editor.inventory(grant)["total"] == 1
    for name in ("first.mov", "second.mov"):
        (folder / name).touch()
    progress = dispatch(editor, Inventory(operation="inventory"), FolderPicker(editor))
    assert progress["status"] == "inventory_in_progress" and progress["inspected_clips"] == 1
    assert "coverage" not in progress and "clips" not in progress
    labels: list[str] = []
    (folder / "notes.txt").touch()
    assert Editor(editor.state, 1234).inventory(grant, progress=labels.append)["total"] == 3
    assert labels == [
        "Scanning footage · file 1 of 3, 0 clips found",
        "Scanning footage · file 2 of 3, 1 clip found",
        "Scanning footage · file 3 of 3, 2 clips found",
        "Scanning footage · 3 clips found",
    ]
    assert attempts == {"first.mov": 1, "second.mov": 2, "third.mov": 1}


def test_local_timing_copy_preserves_held_frames_and_pcm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess

    from final_cut import media

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("The native media fixture requires FFmpeg and FFprobe.")
    raw = tmp_path / "raw"
    raw.mkdir()
    original = raw / "variable.mov"
    # Luma identifies a frame. Frames 4 through 7 last two nominal periods each.
    pixels = b"".join(bytes([20 + i * 12]) * (64 * 48) for i in range(16))
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-s",
            "64x48",
            "-r",
            "30",
            "-i",
            "pipe:0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:sample_rate=48000:duration=0.666667",
            "-vf",
            "settb=1/30,setpts='if(lt(N,4),N,if(lt(N,8),2*N-4,N+4))'",
            "-bsf:v",
            "setts=duration=1",
            "-fps_mode",
            "vfr",
            "-enc_time_base",
            "1/30",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-qp",
            "0",
            "-bf",
            "0",
            "-c:a",
            "pcm_s16le",
            str(original),
        ],
        input=pixels,
        check=True,
    )
    editor = Editor(tmp_path / "private", 1234)
    grant = editor.select(raw)["grant"]
    assert editor.inventory()["off_grid"] == 1
    (clip,) = editor.clips(grant).values()
    assert clip.working_file is not None and clip.frames == 20
    # Inspect a late range before any persistent working master has been prepared.
    render = media.render
    excerpt_video: list[bytes] = []
    excerpt_audio: list[bytes] = []

    def record_range(
        directory: int,
        shots: list[Shot],
        clips: dict[str, Clip],
        movie: Path,
        *,
        proxy: bool = False,
    ) -> None:
        selected = clips[clip.id]
        assert selected.frames == 8
        assert selected.working_file
        with media.edit_source(directory, selected):
            excerpt_video.append(decode(Path(selected.working_file), *video))
            excerpt_audio.append(decode(Path(selected.working_file), *audio))
        render(directory, shots, clips, movie, proxy=proxy)

    def decode(path: Path, *options: str) -> bytes:
        return subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), *options, "-"]
        )

    video = ["-vf", "format=gray,crop=1:1:iw/2:ih/2", "-f", "rawvideo", "-fps_mode", "passthrough"]
    audio = ["-map", "0:a:0", "-c:a", "pcm_s16le", "-f", "s16le"]
    with monkeypatch.context() as patch:
        patch.setattr(media, "render", record_range)
        editor.excerpt(grant, Shot(clip=clip.id, first=6, end=14), False)
    assert not Path(clip.working_file).exists()
    with editor.directory(grant) as (directory, _), media.edit_source(directory, clip):
        pass
    working = Path(clip.working_file)

    source_frames = decode(original, *video)
    frame_ids = [0, 1, 2, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    actual = decode(working, *video)
    assert all(abs(source_frames[i] - v) <= 3 for i, v in zip(frame_ids, actual, strict=True))
    assert all(abs(a - b) <= 3 for a, b in zip(excerpt_video[0], actual[6:14], strict=True))
    assert excerpt_audio == [decode(working, *audio)[6 * 1600 * 2 : 14 * 1600 * 2]]
    assert decode(original, *audio) == decode(working, *audio)
    assert fingerprint(original.stat()) == clip.fingerprint
    assert working.as_uri().encode() in timeline(
        "d" * 32,
        [Shot(clip=clip.id, first=4, end=14)],
        {clip.id: clip},
        raw,
        tmp_path / "cut.fcpbundle",
    )


@pytest.mark.parametrize("proxy", [True, False])
def test_verified_movie_from_camera_timecode_source(tmp_path: Path, proxy: bool) -> None:
    import shutil
    import subprocess

    from final_cut import media

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("The camera timecode fixture requires FFmpeg and FFprobe.")
    raw = tmp_path / "raw"
    raw.mkdir()
    original = raw / "camera.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=96x64:r=30",
            "-f",
            "lavfi",
            "-i",
            "sine=r=48000",
            "-t",
            "1",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            "-timecode",
            "01:00:00:00",
            "-metadata",
            "timecode=01:00:00:00",
            "-movflags",
            "use_metadata_tags",
            str(original),
        ],
        check=True,
    )
    assert any(
        s.get("codec_tag_string") == "tmcd" for s in media.probe(["-i", str(original)])["streams"]
    )
    editor = Editor(tmp_path / "private", 1234)
    grant = editor.select(raw)["grant"]
    cid = editor.inventory()["clips"][0]["id"]
    with editor.directory(grant) as (fd, _):
        media.render(
            fd,
            [Shot(clip=cid, first=2, end=20)],
            editor.clips(grant),
            tmp_path / "result.mp4",
            proxy=proxy,
        )
    streams = media.probe(["-i", str(tmp_path / "result.mp4")])["streams"]
    assert [s["codec_type"] for s in streams] == ["video", "audio"]
    assert int(streams[0]["nb_frames"]) == 18


def test_delivery_waits_for_private_final_cut_exit_before_claiming_import(
    prepared_delivery: tuple[Editor, str, str, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    import subprocess
    from unittest.mock import Mock

    from final_cut import media, stability

    editor, grant, version, work, _ = prepared_delivery
    lock = editor.state / "native-stability.lock"
    scratch = editor.state / "native-stability-work"
    scratch.mkdir()
    owner = scratch / "owner.json"
    owner.touch()
    child = Mock()

    def accepted(*args: object, **kwargs: object) -> int:
        assert not owner.exists()
        with lock.open("a+b") as contender, pytest.raises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return 0

    child.wait.side_effect = accepted
    launch = Mock(return_value=child)
    monkeypatch.setattr(subprocess, "Popen", launch)
    with lock.open("a+b") as analyzer:
        fcntl.flock(analyzer, fcntl.LOCK_EX)
        with (
            media.reply_budget("Private analysis busy.", seconds=1),
            pytest.raises(ValueError, match="Private analysis busy"),
        ):
            editor.deliver(grant, version)
    assert not (work / "import-requested").exists()
    launch.assert_not_called()

    def recover(path: Path) -> None:
        assert path == scratch
        raise ValueError("Private Final Cut process remains open.")

    monkeypatch.setattr(stability, "clear_native_scratch", recover)
    with pytest.raises(ValueError, match="remains open"):
        editor.deliver(grant, version)
    assert not (work / "import-requested").exists()
    launch.assert_not_called()
    monkeypatch.setattr(
        stability, "clear_native_scratch", lambda path: (path / "owner.json").unlink()
    )
    assert editor.deliver(grant, version)["movie_verified"]
    launch.assert_called_once()
    child.wait.assert_called_once()
    assert editor.deliver(grant, version)["movie_verified"]
    launch.assert_called_once()


def test_waiting_delivery_leaves_media_slot_available(
    prepared_delivery: tuple[Editor, str, str, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib
    import threading
    from collections.abc import Iterator

    from final_cut import stability
    from final_cut.picker import FolderPicker
    from final_cut.protocol import Handoff
    from final_cut.worker import dispatch

    editor, grant, version, work, _ = prepared_delivery
    slot = threading.Lock()
    picker = FolderPicker(editor)
    request = Handoff(operation="deliver", grant=grant, version=version)

    @contextlib.contextmanager
    def wait_for_analysis(state: Path, message: str) -> Iterator[int]:
        assert slot.acquire(blocking=False), "Waiting for analysis must leave other media work free"
        try:
            yield 7
        finally:
            slot.release()

    monkeypatch.setattr(stability, "analysis_idle", wait_for_analysis)
    assert dispatch(editor, request, picker, media_lock=slot)["status"] == "editor_busy"
    assert not (work / "import-requested").exists()


@pytest.mark.parametrize("damage", ["edited", "unverified", "missing"])
def test_a_preview_that_no_longer_matches_its_verification_is_not_delivered(
    prepared_delivery: tuple[Editor, str, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    """ADR-0359: delivery checks the digest of the render the owner approved."""
    import subprocess
    from unittest.mock import Mock

    editor, grant, version, work, _ = prepared_delivery
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    if damage == "edited":
        (work / "preview.mp4").write_bytes(b"another render")
    elif damage == "unverified":
        (work / "verified.json").unlink()
    else:
        (work / "preview.mp4").unlink()

    with pytest.raises(ValueError, match="approved preview changed"):
        editor.deliver(grant, version)

    assert not (work / "movie.mp4").exists()
    assert not (work / "import-requested").exists()
    launch.assert_not_called()


def test_a_movie_that_is_not_the_approved_render_is_never_handed_to_final_cut(
    prepared_delivery: tuple[Editor, str, str, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivered movie is a hard link to the approved bytes, never a second copy."""
    import subprocess
    from unittest.mock import Mock

    editor, grant, version, work, _ = prepared_delivery
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    (work / "movie.mp4").write_bytes((work / "preview.mp4").read_bytes())

    with pytest.raises(ValueError, match="delivered file changed on disk"):
        editor.deliver(grant, version)

    assert not (work / "import-requested").exists()
    launch.assert_not_called()


def test_delivery_never_imports_over_a_library_that_already_exists(
    prepared_delivery: tuple[Editor, str, str, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from unittest.mock import Mock

    editor, grant, version, work, _ = prepared_delivery
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    (work / "Reel.fcpbundle").mkdir()

    with pytest.raises(ValueError, match="library already exists"):
        editor.deliver(grant, version)

    assert not (work / "import-requested").exists()
    launch.assert_not_called()
