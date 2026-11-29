"""Whole-folder sampling through the editing socket's normal operations."""

import json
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
    original.touch()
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
        for request in (rank, cut):
            assert dispatch(editor, request, picker)["status"] == "coverage_required"
    finally:
        release.set()
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    failed = dispatch(editor, rank, picker)["coverage"]
    assert failed["failed_clips"] == 1 and failed["sampled_clips"] == 0
    assert failed["status"] == "incomplete"
    original.write_bytes(b"replacement")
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
    first = editor.coverage.inspect(inv)
    assert editor.coverage.thread
    editor.coverage.thread.join(5)
    directory = editor.state / grant / first["report"].split("/")[-2]
    path = directory / "coverage.json"
    report = json.loads(path.read_bytes())
    report["clips"][cid]["retry_after"] = 0
    write_json(path, report)
    completed: dict[str, object] = {"sheet": cid + ".jpg", "source_frames": [0, 1, 2]}

    def success(fd: int, clip: Clip, path: Path, *args: object) -> dict[str, object]:
        path.write_bytes(b"sheet")
        return completed

    monkeypatch.setattr(scanner, "sample", success)
    editor.coverage.inspect(inv)
    editor.coverage.thread.join(5)
    assert editor.coverage.inspect(inv)["sampled_clips"] == 1
    monkeypatch.setattr(scanner, "sample", fail)
    editor.coverage._scan(grant, directory, [clip], threading.Event())
    assert json.loads(path.read_bytes())["clips"][cid] == completed
    old = directory
    editor.coverage.inspect({**inv, "clips": []})
    assert not old.exists()


def test_long_scan_budgets_both_children_and_includes_final_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Callable

    seen: list[int] = []

    def decode(args: list[str], fd: int, seconds: int, active: Callable[[], None]) -> bytes:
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
    import os
    import sys

    marker = tmp_path / "pid"
    script = "import os,time,sys;open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(60)"

    def check_active() -> None:
        if marker.exists():
            raise scanner.ScanCancelledError

    with (tmp_path / "source").open("w+b") as source, pytest.raises(scanner.ScanCancelledError):
        scanner._decode(
            [sys.executable, "-c", script, str(marker)], source.fileno(), 10, check_active
        )
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
