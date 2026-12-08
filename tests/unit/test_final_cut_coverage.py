"""Whole-folder sampling through the editing socket's normal operations."""

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from final_cut import coverage as scanner
from final_cut import media
from final_cut.editor import Editor
from final_cut.picker import FolderPicker
from final_cut.plan import Clip, Shot
from final_cut.protocol import Cut, Inventory, Recommend
from final_cut.worker import dispatch


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Requires the Mac media toolchain.",
)
def test_inventory_publishes_decoded_frames_across_every_source(tmp_path: Path) -> None:
    folder = tmp_path / "raw"
    folder.mkdir()
    for name in ("one.mov", "two.mov", "three.mov"):
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=80x64:r=30000/1001",
                "-frames:v",
                "31",
                "-c:v",
                "mpeg4",
                str(folder / name),
            ],
            check=True,
        )
    editor = Editor(tmp_path / "private", 59381)
    grant = editor.select(folder)["grant"]
    picker = FolderPicker(editor)
    for _ in range(100):
        result = dispatch(editor, Inventory(operation="inventory"), picker)
        coverage = result["coverage"]
        if coverage["status"] == "complete":
            break
        time.sleep(0.05)
    assert coverage["sampled_clips"] == coverage["total_clips"] == 3
    assert coverage["sampled_frames"] == 9
    assert coverage["playback_reviewed_clips"] == coverage["failed_clips"] == 0
    report = json.loads(
        (editor.state / grant / "/".join(coverage["report"].split("/")[-2:])).read_text()
    )
    assert set(report["clips"]) == {clip["id"] for clip in result["clips"]}
    for row in report["clips"].values():
        assert row["source_frames"] == [0, 15, 30]
        assert row["timestamps_us"] == [0, 500500, 1001000]
        assert row["source_frame_count"] == 31
        assert (editor.state / grant / report["scan_id"] / row["sheet"]).is_file()
    assert not any(name in json.dumps(result) for name in ("one.mov", "two.mov", "three.mov"))


def test_midpoint_uses_presentation_time_and_keeps_short_sources() -> None:
    assert scanner.sample_positions([0]) == [0]
    assert scanner.sample_positions([0, 800]) == [0, 1]
    times = [0, 14, 26, 47, 2200000, 4000000]
    assert scanner.sample_positions(times) == [0, 4, 5]
    long_times = [i * 1000000 for i in range(1001)]
    samples = scanner.sample_positions(long_times)
    assert len(samples) == 33 and samples[0::16] == [0, 500, 1000]


def test_selection_and_replacement_are_fenced_by_current_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = Editor(tmp_path / "private", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    original = folder / "private-name.mov"
    original.write_bytes(b"A")
    grant = editor.select(folder)["grant"]
    picker = FolderPicker(editor)
    started, release = threading.Event(), threading.Event()

    def inspect(g: str, fd: int, name: str, *, deadline: float) -> Clip:
        fingerprint = media.fingerprint((folder / name).stat())
        return Clip(
            id=media.clip_id(g, name, fingerprint),
            name=name,
            fingerprint=fingerprint,
            fps="30",
            frames=3,
            origin=0,
            width=32,
            height=32,
            channels=0,
        )

    def decode(fd: int, clip: Clip, sheet: Path, *args: object) -> dict[str, object]:
        started.set()
        assert release.wait(5)
        raise ValueError("A decoder diagnostic containing a private filename")

    monkeypatch.setattr(media, "inspect_clip", inspect)
    monkeypatch.setattr(scanner, "sample", decode)
    result = dispatch(editor, Inventory(operation="inventory"), picker)
    clip_id = result["clips"][0]["id"]
    shot = Shot(clip=clip_id, first=0, end=1)
    rank = Recommend(operation="recommend", grant=grant, evidence=["a" * 32], seconds=1)
    cut = Cut(operation="cut", grant=grant, shots=[shot])
    try:
        assert started.wait(5)
        assert editor.coverage.scan_stage(grant, result["coverage"]) == (
            "Sampling footage · clip 1 of 1 in this pass"
        )
        for request in (rank, cut):
            assert dispatch(editor, request, picker)["status"] == "coverage_required"
    finally:
        release.set()
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    failed = dispatch(editor, rank, picker)["coverage"]
    assert failed["failed_clips"] == 1 and failed["sampled_clips"] == 0
    assert failed["status"] == "incomplete"
    # Preserve the indexed device, inode, size and modification time across the edit.
    before = original.stat()
    original.write_bytes(b"B")
    os.utime(original, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert media.fingerprint(original.stat()) == media.fingerprint(before)
    changed = dispatch(editor, cut, picker)["coverage"]
    assert changed["report"] != failed["report"]
    assert changed["sampled_clips"] == 0
    editor.revoke()
    with pytest.raises(ValueError, match="revoked"):
        dispatch(editor, rank, picker)
    editor.coverage.thread.join(5)


def test_failed_row_retries_after_backoff_and_preserves_completed_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.editor import write_json

    editor = Editor(tmp_path / "private", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    source = folder / "clip.mov"
    source.touch()
    grant = editor.select(folder)["grant"]
    cid = "b" * 32
    clip = Clip(
        id=cid,
        name=source.name,
        fingerprint=media.fingerprint(source.stat()),
        fps="30",
        frames=3,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    monkeypatch.setattr(editor, "clips", lambda _: {cid: clip})
    inv = {"grant": grant, "clips": [{"id": cid}], "unsupported": 0}

    def fail(*args: object) -> None:
        raise ValueError("Decode failed")

    monkeypatch.setattr(scanner, "sample", fail)
    first = editor.coverage.still_coverage(inv)
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    directory = editor.state / grant / first["report"].split("/")[-2]
    path = directory / "coverage.json"
    report = json.loads(path.read_bytes())
    report["clips"][cid]["retry_after"] = 0
    write_json(path, report)
    completed: dict[str, object] = {
        "sheet": cid + ".jpg",
        "source_frames": [0, 1, 2],
        "source_frame_count": 3,
        "timestamps_us": [0, 33333, 66667],
        "editing_fps": "30",
        "editing_frames": 3,
    }

    def success(fd: int, clip: Clip, path: Path, *args: object) -> dict[str, object]:
        path.write_bytes(b"sheet")
        return completed

    monkeypatch.setattr(scanner, "sample", success)
    editor.coverage.still_coverage(inv)
    editor.coverage.thread.join(5)
    assert editor.coverage.still_coverage(inv)["sampled_clips"] == 1
    # Exercise the decoder failure even when the successful pass populated the cache.
    (editor.state / "still-samples-v1.sqlite3").unlink()
    monkeypatch.setattr(scanner, "sample", fail)
    editor.coverage._scan(
        grant, directory, [clip], threading.Event(), {cid: source.stat().st_ctime_ns}, 0
    )
    assert json.loads(path.read_bytes())["clips"][cid] == completed
    old = directory
    editor.coverage.still_coverage({**inv, "clips": []})
    assert not old.exists()


def test_long_scan_budgets_both_children_and_includes_final_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Callable

    seen: list[int] = []

    def decode(
        args: list[str], fd: int, seconds: int, active: Callable[[], None], **limits: int
    ) -> bytes:
        seen.append(seconds)
        if args[0] == "ffprobe":
            return b"0\n1800\n3600\n"
        assert r"eq(n\,2)" in args[args.index("-vf") + 1]
        return bytes(3 * 160 * 90 * 3)

    monkeypatch.setattr(scanner, "_decode", decode)
    clip = Clip(
        id="a" * 32,
        name="source.mov",
        fingerprint="test",
        fps="30",
        frames=108001,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    with (tmp_path / "source.mov").open("w+b") as source:
        row = scanner.sample(source.fileno(), clip, tmp_path / "sheet.jpg", lambda: None)
    assert len(seen) == 2 and min(seen) >= 3600
    assert row["source_frames"][-1] == 2


def test_scan_cancels_and_reaps_a_decoder_when_the_grant_closes(tmp_path: Path) -> None:
    import sys

    marker = tmp_path / "pid"
    script = "import os,time,sys;open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(60)"

    def check_active() -> None:
        if marker.exists():
            raise scanner.ScanCancelledError

    with (tmp_path / "source").open("w+b") as source, pytest.raises(scanner.ScanCancelledError):
        scanner._decode(
            [sys.executable, "-c", script, str(marker)],
            source.fileno(),
            10,
            check_active,
            max_bytes=64,
        )
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


@pytest.mark.parametrize("damaged", [b"truncated {", b"null", b'{"clips":[]}'])
def test_corrupt_scan_report_rebuilds_under_the_same_grant(tmp_path: Path, damaged: bytes) -> None:
    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    inv = {"grant": grant, "clips": [], "unsupported": 0}
    info = editor.coverage.inspect(inv)
    path = editor.state / grant / info["report"].split("/")[-2] / "coverage.json"
    path.write_bytes(damaged)
    result = editor.coverage.inspect(inv)
    assert result["status"] == "incomplete" and result["sampled_clips"] == 0
    assert json.loads(path.read_bytes())["source_ids"] == []
    assert path.with_suffix(".invalid").read_bytes() == damaged


def test_scan_time_budget_checkpoints_and_resumes_unfinished_clips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    clips = {}
    for name in ("one.mov", "two.mov"):
        src = folder / name
        src.write_bytes(name.encode())
        fp = media.fingerprint(src.stat())
        cid = media.clip_id(grant, name, fp)
        clips[cid] = Clip(
            id=cid,
            name=name,
            fingerprint=fp,
            fps="30",
            frames=1,
            origin=0,
            width=32,
            height=32,
            channels=0,
        )
    monkeypatch.setattr(editor, "clips", lambda _: clips)
    inv = {"grant": grant, "clips": [{"id": cid} for cid in clips], "unsupported": 0}
    elapsed = [0]
    monkeypatch.setattr(
        scanner, "time", SimpleNamespace(monotonic=lambda: elapsed[0], time=time.time)
    )
    seen = []

    def sample(fd: int, clip: Clip, path: Path, *args: object) -> dict[str, object]:
        seen.append(clip.id)
        elapsed[0] += 901
        path.write_bytes(b"sheet")
        return {
            "source_frames": [0],
            "timestamps_us": [0],
            "sheet": clip.id + ".jpg",
            "source_frame_count": 1,
            "editing_frames": 1,
            "editing_fps": "30",
        }

    monkeypatch.setattr(scanner, "sample", sample)
    editor.coverage.still_coverage(inv)
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    status = editor.coverage.still_coverage(inv)
    assert status["status"] == "resuming_after_budget" and status["sampled_clips"] == 1
    editor.coverage.thread.join(5)
    assert editor.coverage.still_coverage(inv)["status"] == "complete"
    assert seen == list(clips)


def test_restarting_scan_reclaims_only_abandoned_scratch(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    inv = {"grant": grant, "clips": [], "unsupported": 0}
    info = editor.coverage.inspect(inv)
    directory = editor.state / grant / info["report"].split("/")[-2]
    scratch = directory / "tmp12345678"
    scratch.mkdir()
    (scratch / "sheet.jpg").write_bytes(b"unpublished sheet")
    report_temp = directory / "tmpabcdefgh"
    report_temp.write_bytes(b"unpublished report")
    scanner.FolderCoverage(editor).inspect(inv)
    assert not scratch.exists() and not report_temp.exists()
    assert (directory / "coverage.json").is_file()


@pytest.mark.parametrize(("limit", "records", "reason"), [(3, 10, "byte"), (100, 1, "record")])
def test_decoder_caps_output_before_a_noisy_child_exits(
    tmp_path: Path, limit: int, records: int, reason: str
) -> None:
    import sys

    script = "import os,time;os.write(1,b'1\\n2\\n');time.sleep(30)"
    with (tmp_path / "source").open("w+b") as source, pytest.raises(ValueError, match=reason):
        scanner._decode(
            [sys.executable, "-c", script],
            source.fileno(),
            5,
            lambda: None,
            max_bytes=limit,
            max_records=records,
        )


def test_cut_spends_one_reply_window_on_inventory_and_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    elapsed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])

    def inventory(expected_grant: str) -> dict[str, object]:
        elapsed[0] += 230
        return {"grant": grant, "clips": [{"id": "b" * 32}]}

    monkeypatch.setattr(editor, "inventory", inventory)
    monkeypatch.setattr(editor.coverage, "inspect", lambda _: {"status": "complete"})

    @media.reply_budget(media.PREVIEW_TIMEOUT)
    def render(grant: str, shots: list[Shot]) -> dict[str, object]:
        elapsed[0] += 41
        media.media_time_left()
        pytest.fail("A late preview could be published.")

    monkeypatch.setattr(editor, "cut", render)
    shot = Shot(clip="b" * 32, first=0, end=1)
    with pytest.raises(ValueError, match="Preview timed out"):
        dispatch(editor, Cut(operation="cut", grant=grant, shots=[shot]), FolderPicker(editor))


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg."
)
def test_cut_renders_rewritten_source_in_a_fresh_working_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "raw"
    folder.mkdir()
    source = folder / "take.mov"

    def fixture(path: Path, color: str, fps: int) -> None:
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=64x48:r={fps}",
                "-frames:v",
                "24",
                "-c:v",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-threads",
                "1",
                str(path),
            ],
            check=True,
        )

    fixture(source, "black", 24)
    fixture(tmp_path / "replacement.mov", "white", 24)
    for name in ("one.mov", "two.mov"):
        fixture(folder / name, "red", 30)
    editor = Editor(tmp_path / "state", 59381)
    grant = editor.select(folder)["grant"]
    run = media.run

    def media_run(argv: list[str], *args: object, **kwargs: object) -> bytes:
        if argv[0] == "/usr/bin/xmllint":
            return b""  # The Final Cut DTD lives on the editing Mac.
        return run(argv, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(media, "run", media_run)

    def cut() -> tuple[str, int]:
        listed = editor.inventory()["clips"]
        clips = editor.clips(grant)
        take = next(clips[row["id"]] for row in listed if clips[row["id"]].name == source.name)
        assert take.working_file
        version = editor.cut(grant, [Shot(clip=take.id, first=0, end=12)])["version"]
        preview = editor.state / grant / version / "preview.mp4"
        pixel = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(preview),
                "-frames:v",
                "1",
                "-vf",
                "scale=1:1,format=gray",
                "-f",
                "rawvideo",
                "-",
            ]
        )
        return version, pixel[0]

    old_version, dark = cut()
    before = source.stat()
    source.write_bytes((tmp_path / "replacement.mov").read_bytes())
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert media.fingerprint(source.stat()) == media.fingerprint(before)
    new_version, light = cut()
    assert dark < 20 and light > 230
    assert (
        new_version != old_version and (editor.state / grant / old_version / "preview.mp4").exists()
    )


def test_cut_refuses_native_rewrite_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.editor import write_json

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    original = folder / "native.mov"
    original.write_bytes(b"before")
    before = original.stat()
    clip = Clip(
        id="c" * 32,
        name=original.name,
        fingerprint=media.fingerprint(before),
        source_ctime_ns=before.st_ctime_ns,
        fps="30",
        frames=30,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    write_json(editor.state / grant / "clips.json", {clip.id: clip.model_dump()})

    def render(fd: int, shots: list[Shot], clips: dict[str, Clip], path: Path) -> None:
        original.write_bytes(b"after!")
        os.utime(original, ns=(before.st_atime_ns, before.st_mtime_ns))
        path.write_bytes(b"encoded")

    monkeypatch.setattr(media, "render", render)
    monkeypatch.setattr(media, "run", lambda *args: b"")
    with pytest.raises(ValueError, match="source changed"):
        editor.cut(grant, [Shot(clip=clip.id, first=0, end=10)])
    assert not list((editor.state / grant).glob("*/preview.mp4"))


def test_failed_report_write_preserves_committed_bytes_and_cleans_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.editor import write_json

    path = tmp_path / "coverage.json"
    write_json(path, {"committed": True})

    def fail(*args: object) -> None:
        raise OSError("Disk full")

    monkeypatch.setattr(os, "fsync", fail)
    for _ in range(2):
        with pytest.raises(OSError):
            write_json(path, {})
    assert list(tmp_path.iterdir()) == [path]
    assert json.loads(path.read_bytes()) == {"committed": True}


def test_new_registry_preserves_saved_v2_references_and_rollback_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.editor import write_json

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    original = folder / "take.mov"
    original.touch()
    grant = editor.select(folder)["grant"]
    old_id = "e" * 32
    old = Clip(
        id=old_id,
        name=original.name,
        fingerprint=media.fingerprint(original.stat()),
        fps="30",
        frames=30,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    v2 = editor.state / grant / "clips-v2.json"
    write_json(v2, {old_id: old.model_dump(exclude={"source_ctime_ns"})})
    original_registry = v2.read_bytes()
    version = "a" * 32
    project = editor.state / grant / version
    project.mkdir()
    write_json(project / "plan.json", {"shots": [Shot(clip=old_id, first=0, end=1).model_dump()]})
    monkeypatch.setattr(media, "inspect_clip", lambda *args, **kwargs: old)
    new_id = editor.inventory()["clips"][0]["id"]
    assert new_id != old_id
    assert editor.plan(grant, version)[0].clip in editor.clips(grant)
    assert editor.clips(grant)[new_id].source_ctime_ns == original.stat().st_ctime_ns
    assert v2.read_bytes() == original_registry and old_id in json.loads(original_registry)
    editor.revoke()
    with pytest.raises(ValueError, match="revoked"):
        editor.plan(grant, version)
    assert editor.select(folder)["grant"] != grant


def test_revision_checks_new_sources_but_can_trim_the_saved_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.plan import Change
    from final_cut.protocol import Revision

    editor = Editor(tmp_path / "state", 59381)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    old, new = "a" * 32, "b" * 32
    parent = [Shot(clip=old, first=0, end=3)]
    monkeypatch.setattr(editor, "plan", lambda *_: parent)
    monkeypatch.setattr(editor, "cut", lambda *_: {"rendered": True})
    monkeypatch.setattr(editor, "inventory", lambda _: {"grant": grant, "clips": [{"id": new}]})
    status = {"status": "scanning"}
    monkeypatch.setattr(editor.coverage, "inspect", lambda _: status)

    def revise(cid: str) -> dict[str, object]:
        request = Revision(
            operation="revise",
            grant=grant,
            version="c" * 32,
            changes=[Change(index=0, action="replace", shot=Shot(clip=cid, first=0, end=2))],
        )
        return dispatch(editor, request, FolderPicker(editor))

    assert revise(old) == {"rendered": True}
    assert revise(new)["status"] == "coverage_required"
    status["status"] = "complete"
    assert revise(new) == {"rendered": True}
    with pytest.raises(ValueError, match="current"):
        revise("d" * 32)


def test_report_ticket_scopes_local_report_and_sheets_until_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    from http.client import HTTPConnection
    from http.server import HTTPServer
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from final_cut.worker import playback_handler

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    grant = editor.select(folder)["grant"]
    clock = [time.time()]
    monkeypatch.setattr(
        scanner, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
    )
    snapshot = "a" * 32
    directory = editor.state / grant / snapshot
    directory.mkdir()
    (directory / "coverage.json").write_text("{}")
    (directory / "motion-audio.json").write_text("{}")
    sheet = "c" * 32 + ".jpg"
    (directory / sheet).write_bytes(b"sheet")
    address = ("127.0.0.1", 59381)
    editor.port = address[1]
    handler = playback_handler(editor)
    with HTTPServer(address, handler, bind_and_activate=False) as server:

        def status(path: str) -> int:
            reader, writer = socket.socketpair()
            with reader, writer:
                reader.settimeout(5)
                thread = threading.Thread(target=handler, args=(writer, address, server))
                thread.start()
                conn = HTTPConnection(*address)
                conn.sock = reader
                try:
                    conn.request("GET", path)
                    response = conn.getresponse()
                    response.read()
                    return response.status
                finally:
                    conn.close()
                    thread.join(5)

        path = urlsplit(editor.coverage.report_url(grant, snapshot)).path
        assert status(path) == status(path.replace("coverage.json", sheet)) == 200
        assert status(path.replace("coverage.json", "motion-audio.json")) == 200
        assert status(f"/{grant}/{snapshot}/motion-audio.json") == 404
        assert status(f"/{grant}/{snapshot}/coverage.json") == 404
        assert status(f"/{grant}/{snapshot}/{sheet}") == 404
        (editor.state / grant / ("b" * 32)).mkdir()
        (editor.state / grant / ("b" * 32) / "coverage.json").write_text("{}")
        assert status(path.replace(snapshot + "/coverage.json", "b" * 32 + "/coverage.json")) == 404
        clock[0] += 3601
        assert status(path) == 404
        fresh = urlsplit(editor.coverage.report_url(grant, snapshot)).path
        assert status(fresh) == 200
        editor.revoke()
        assert status(fresh) == 404
        assert status(fresh.replace("coverage.json", "motion-audio.json")) == 404


def test_sample_reuse_by_verified_bytes_across_selections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from hashlib import sha256
    from typing import Any

    from PIL import Image

    state = tmp_path / "state"
    folder = tmp_path / "raw"
    folder.mkdir()
    original = folder / "old.mov"
    original.write_bytes(b"original")
    decoded = []

    def sample(fd: int, clip: Clip, sheet: Path, *args: object) -> dict[str, object]:
        data = os.pread(fd, 32, 0)
        decoded.append(data)
        Image.new("RGB", (160, 108), (data[0], 0, 0)).save(sheet, "JPEG")
        return {
            "source_frames": [0],
            "timestamps_us": [0],
            "source_frame_count": 1,
            "editing_fps": clip.fps,
            "editing_frames": clip.frames,
            "sheet": clip.id + ".jpg",
        }

    monkeypatch.setattr(scanner, "sample", sample)

    def select(path: Path) -> tuple[Path, dict[str, Any], Clip]:
        editor = Editor(state, 0)
        grant = editor.select(folder)["grant"]
        stat = path.stat()
        fp = media.fingerprint(stat)
        cid = media.clip_id(grant, path.name, f"generation-1/{fp}/{stat.st_ctime_ns}")
        clip = Clip(
            id=cid,
            name=path.name,
            fingerprint=fp,
            source_ctime_ns=stat.st_ctime_ns,
            fps="30",
            frames=1,
            origin=0,
            channels=0,
            width=32,
            height=32,
        )
        monkeypatch.setattr(editor, "clips", lambda _: {cid: clip})
        inv = {"grant": grant, "clips": [{"id": cid}], "unsupported": 0}
        result = editor.coverage.still_coverage(inv)
        assert editor.coverage.thread
        editor.coverage.thread.join(5)
        result = editor.coverage.still_coverage(inv)
        assert result["status"] == "complete"
        directory = state / grant / result["report"].split("/")[-2]
        return directory, result, clip

    directory, _, clip = select(original)
    # Model the last deployed worker: its only reusable data is the grant-bound
    # SHA-256 receipt, coverage report, and contact sheet. Remove the new cache.
    (state / "still-samples-v1.sqlite3").unlink(missing_ok=True)
    report = directory / "coverage.json"
    (directory / ".still-samples-v1").unlink(missing_ok=True)
    old = json.loads(report.read_bytes())
    old.pop("sample_cache_version", None)
    report.write_text(json.dumps(old))
    old_jpeg = (directory / (clip.id + ".jpg")).read_bytes()
    digests = directory.parent / "source-digests"
    digests.mkdir(exist_ok=True)
    (digests / clip.id).write_text(json.dumps([sha256(b"original").hexdigest(), None, None]))
    renamed = original.rename(folder / "renamed.mov")
    second, result, next_clip = select(renamed)
    assert decoded == [b"original"]
    assert result["reused_clips"] == 1
    assert not directory.exists() and next_clip.id != clip.id
    assert (second / (next_clip.id + ".jpg")).read_bytes() == old_jpeg
    renamed.write_bytes(b"modified")
    _, result, _ = select(renamed)
    assert result["reused_clips"] == 0
    assert decoded == [b"original", b"modified"]
    renamed.write_bytes(b"original")
    _, result, _ = select(renamed)
    assert result["reused_clips"] == 1 and decoded == [b"original", b"modified"]
    parked = state / ".legacy-stills-v1"
    if parked.exists():
        shutil.rmtree(parked)
    with sqlite3.connect(state / "still-samples-v1.sqlite3") as db:
        db.execute(
            "UPDATE samples SET jpeg=? WHERE digest=?",
            (b"damaged", sha256(b"original").hexdigest()),
        )
    _, result, _ = select(renamed)
    assert result["reused_clips"] == 0 and decoded[-2:] == [b"modified", b"original"]


@pytest.mark.parametrize(
    "failure", ["unavailable_cache", "unreadable_fingerprint", "slow_fingerprint"]
)
def test_optional_sample_cache_allows_normal_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typing import Any

    from final_cut import still_samples

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    source = folder / "take.mov"
    source.write_bytes(b"original")
    grant = editor.select(folder)["grant"]
    clip = Clip(
        id="b" * 32,
        name=source.name,
        fingerprint=media.fingerprint(source.stat()),
        fps="30",
        frames=1,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    monkeypatch.setattr(editor, "clips", lambda _: {clip.id: clip})
    if failure == "unavailable_cache":
        monkeypatch.setattr(still_samples, "open_cache", lambda _: nullcontext(None))

        def unexpected_read(*args: Any) -> str:
            raise AssertionError("A worker without a sample cache should go straight to decoding.")

        monkeypatch.setattr(still_samples, "source_digest", unexpected_read)
    elif failure == "unreadable_fingerprint":

        def fail_read(*args: Any, **kwargs: Any) -> str:
            raise OSError("Fingerprint read failed")

        monkeypatch.setattr(still_samples, "source_digest", fail_read)
    else:
        ticks = iter(range(0, 8640000, 90000))
        monkeypatch.setattr(
            still_samples,
            "time",
            SimpleNamespace(monotonic=lambda: next(ticks), time_ns=time.time_ns),
        )

    def decode(fd: int, clip: Clip, path: Path, *args: Any) -> dict[str, Any]:
        assert os.read(fd, 8) == b"original"
        path.write_bytes(b"sheet")
        return {
            "source_frames": [0],
            "timestamps_us": [0],
            "source_frame_count": 1,
            "editing_frames": 1,
            "editing_fps": "30",
            "sheet": clip.id + ".jpg",
        }

    monkeypatch.setattr(scanner, "sample", decode)
    inv = {"grant": grant, "clips": [{"id": clip.id}], "unsupported": 0}
    editor.coverage.still_coverage(inv)
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    assert editor.coverage.still_coverage(inv)["status"] == "complete"
    if failure == "slow_fingerprint":
        import sqlite3

        with sqlite3.connect(editor.state / "still-samples-v1.sqlite3") as db:
            assert db.execute("SELECT count(*) FROM samples").fetchone()[0] == 0


def test_damaged_cache_column_types_are_misses(tmp_path: Path) -> None:
    from final_cut import still_samples

    with still_samples.open_cache(tmp_path) as db:
        assert db is not None
        for metadata, jpeg in [(b"{}", b"jpeg"), ("{}", "wrong type")]:
            db.execute(
                "INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)",
                ("a" * 64, metadata, jpeg, b"checksum", 0),
            )
            assert still_samples.restore(db, "a" * 64, tmp_path / "sheet") is None


def test_legacy_sample_import_releases_permission_lock_between_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    from hashlib import sha256
    from typing import Any

    from final_cut import still_samples

    editor = Editor(tmp_path / "state", 0)
    folder = tmp_path / "raw"
    folder.mkdir()
    old_grant = editor.select(folder)["grant"]
    project = editor.state / old_grant
    directory = project / ("b" * 32)
    directory.mkdir()
    digests = project / "source-digests"
    digests.mkdir()
    clips = {}
    for char in "cd":
        cid = char * 32
        clips[cid] = {
            "sheet": cid + ".jpg",
            "source_frames": [0],
            "source_frame_count": 1,
            "timestamps_us": [0],
            "editing_frames": 1,
            "editing_fps": "30",
        }
        (digests / cid).write_text(json.dumps([sha256(char.encode()).hexdigest(), None, None]))
    (directory / "coverage.json").write_text(
        json.dumps(
            {"scan_id": directory.name, "source_ids": list(clips), "unsupported": 0, "clips": clips}
        )
    )
    grant = editor.select(folder)["grant"]
    selected = {}
    for char in "cd":
        source = folder / (char + ".mov")
        source.write_bytes(char.encode())
        cid = char * 32
        selected[cid] = Clip(
            id=cid,
            name=source.name,
            fingerprint=media.fingerprint(source.stat()),
            fps="30",
            frames=1,
            origin=0,
            width=32,
            height=32,
            channels=0,
        )
    monkeypatch.setattr(editor, "clips", lambda _: selected)
    imports = []

    def revoke_while_importing(*args: Any, **kwargs: Any) -> None:
        with (editor.state / "grant.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        editor.revoke()
        imports.append(True)

    monkeypatch.setattr(still_samples, "remember", revoke_while_importing)
    inv = {"grant": grant, "clips": [{"id": cid} for cid in selected], "unsupported": 0}
    result = editor.coverage.still_coverage(inv)
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    report = editor.state / grant / result["report"].split("/")[-2] / "coverage.json"
    assert json.loads(report.read_bytes())["clips"] == {}
    with pytest.raises(ValueError, match="revoked"):
        editor.active(grant)
    assert imports == [True]


@pytest.mark.parametrize("legacy", [True, False])
def test_cache_writes_run_only_in_background_outside_folder_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    import fcntl
    from hashlib import sha256
    from typing import Any

    from PIL import Image

    from final_cut import still_samples

    editor = Editor(tmp_path / "state", 0)
    root = tmp_path / "raw"
    root.mkdir()
    source = root / "one.mov"
    source.write_bytes(b"original")
    if legacy:
        old = editor.select(root)["grant"]
        project = editor.state / old
        previous = project / ("a" * 32)
        previous.mkdir()
        cid = "b" * 32
        (project / "source-digests").mkdir()
        (project / "source-digests" / cid).write_text(
            json.dumps([sha256(b"original").hexdigest(), None, None])
        )
        Image.new("RGB", (160, 108)).save(previous / (cid + ".jpg"), "JPEG")
        row = {
            "sheet": cid + ".jpg",
            "source_frame_count": 1,
            "source_frames": [0],
            "timestamps_us": [0],
            "editing_frames": 1,
            "editing_fps": "30",
        }
        (previous / "coverage.json").write_text(
            json.dumps(
                {
                    "scan_id": previous.name,
                    "source_ids": [cid],
                    "unsupported": 0,
                    "clips": {cid: row},
                }
            )
        )
    grant = editor.select(root)["grant"]
    clip = Clip(
        id="c" * 32,
        name=source.name,
        fingerprint=media.fingerprint(source.stat()),
        fps="30",
        frames=1,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )
    monkeypatch.setattr(editor, "clips", lambda _: {clip.id: clip})
    inv = {"grant": grant, "clips": [{"id": clip.id}], "unsupported": 0}
    writes = []
    original_remember = still_samples.remember

    def remember(*args: Any, **kwargs: Any) -> None:
        try:
            with (editor.state / "grant.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            free = False
        else:
            free = True
        writes.append((threading.current_thread().name, free))
        original_remember(*args, **kwargs)

    monkeypatch.setattr(still_samples, "remember", remember)

    def decode(fd: int, c: Clip, path: Path, *args: Any) -> dict[str, Any]:
        Image.new("RGB", (160, 108)).save(path, "JPEG")
        return {
            "sheet": c.id + ".jpg",
            "source_frame_count": 1,
            "source_frames": [0],
            "timestamps_us": [0],
            "editing_frames": 1,
            "editing_fps": "30",
        }

    monkeypatch.setattr(scanner, "sample", decode)
    editor.coverage.still_coverage(inv)
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    result = editor.coverage.still_coverage(inv)
    assert result["status"] == "complete" and result["reused_clips"] == int(legacy)
    assert writes == [("footage-scan", True)]


def test_stalled_optional_fingerprint_yields_scanner_and_bounds_pending_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import still_samples

    started, release = threading.Event(), threading.Event()
    calls = []

    def stalled(fd: int, size: int, offset: int) -> bytes:
        calls.append(offset)
        started.set()
        release.wait(3)
        return b""

    monkeypatch.setattr(still_samples, "_HASH_SECONDS", 0.25, raising=False)
    monkeypatch.setattr(os, "pread", stalled)
    path = tmp_path / "original"
    path.write_bytes(b"footage")
    try:
        with path.open("rb") as source:
            before = time.monotonic()
            assert still_samples.source_digest(source, lambda: None) is None
            assert started.is_set() and time.monotonic() - before < 2
            assert still_samples.source_digest(source, lambda: None) is None
            assert calls == [0] and source.read() == b"footage"
    finally:
        release.set()
