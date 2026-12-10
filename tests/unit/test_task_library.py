"""The release catalogue, offline authoring fixtures and grant-bound Mac adapter."""

from importlib import import_module
from pathlib import Path

import pytest

from agent_core.adapters.code.source_tree import FilesystemSourceTree
from final_cut.editor import Editor
from final_cut.picker import FolderPicker
from final_cut.protocol import REQUEST, ListAnalyzers
from final_cut.worker import dispatch
from task_library import catalogue, lookup


@pytest.mark.parametrize("name", [t.name for t in catalogue()])
def test_shipped_package_and_authoring_fixture(name: str) -> None:
    task = lookup(name)
    assert len(task.revision) == 64
    import_module(f"task_library.{name}.fixtures").verify()
    root = Path(__file__).resolve().parents[2]
    tree = FilesystemSourceTree(root, release_id="fixture")
    for file in ("manifest.json", "task.py", "fixtures.py"):
        path = "src/task_library/" + name.replace(".", "/") + "/" + file
        assert tree.allows(path) and (root / path).is_file()


def test_library_discovery_never_grants_footage(tmp_path: Path) -> None:
    editor = Editor(tmp_path / "state", 0)
    picker = FolderPicker(editor)
    listed = dispatch(editor, ListAnalyzers(operation="list_analyzers"), picker)
    names = {task["name"] for task in listed["tasks"]}
    assert {"video.subject_sharpness", "video.camera_stability"} <= names
    for name in names:
        request = REQUEST.validate_python(
            {
                "operation": "analyze_range",
                "task": name,
                "grant": "b" * 32,
                "shot": {"clip": "a" * 32, "first": 0, "end": 8},
            }
        )
        with pytest.raises(ValueError):
            dispatch(editor, request, picker)
    with pytest.raises(ValueError):
        lookup("../unreleased")


def test_another_domain_is_discovered_and_runs_without_a_registry_edit(tmp_path: Path) -> None:
    import json
    import os
    import shutil
    import subprocess
    import sys

    import task_library

    packages = tmp_path / "task_library"
    shutil.copytree(Path(task_library.__file__).parent, packages)
    draft = packages / "text" / "word_count"
    draft.mkdir(parents=True)
    (draft / "manifest.json").write_text(
        json.dumps({"inputs": "json.v1", "outputs": "json.v1", "description": "Count words."})
    )
    (draft / "task.py").write_text("def run(value):\n    return len(value.split())\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}

    def run(*args: str) -> bytes:
        return subprocess.check_output(
            [sys.executable, "-m", "task_library", *args],
            input=b'"one two three"',
            cwd=tmp_path,
            env=env,
        )

    entries = {row["name"]: row for row in json.loads(run("list"))}
    assert run("run", "text.word_count").strip() == b"3"
    (draft / "task.py").write_text("def run(value):\n    return len(value)\n")
    changed = {row["name"]: row for row in json.loads(run("list"))}
    assert entries["text.word_count"]["revision"] != changed["text.word_count"]["revision"]


@pytest.mark.parametrize(("rate", "acquired"), [("24", 24), ("30000/1001", 28)])
async def test_exact_source_focus_intervals_and_cached_grant_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: str, acquired: int
) -> None:
    import hashlib
    import shutil
    import subprocess
    import tempfile
    from types import SimpleNamespace

    import numpy as np
    from mcp.types import CallToolResult
    from PIL import Image, ImageFilter

    from final_cut import video_tasks
    from final_cut.plan import Shot
    from final_cut.server import create_server
    from tests.unit.test_final_cut_readiness import peer

    if not shutil.which("ffmpeg"):
        pytest.skip("The source decode requires FFmpeg")

    # Distinct ranges may have the same first byte in the legacy 256-slot cache.
    def colliding_prefix(data: bytes) -> SimpleNamespace:
        digest = hashlib.sha256(data).hexdigest()
        return SimpleNamespace(hexdigest=lambda: "aa" + digest[2:])

    monkeypatch.setattr(video_tasks, "hashlib", SimpleNamespace(sha256=colliding_prefix))
    source = tmp_path / "footage"
    source.mkdir()
    sharp = (np.indices((96, 160)).sum(axis=0) // 13 % 2 * 220 + 15).astype(np.uint8)
    soft = np.asarray(Image.fromarray(sharp).filter(ImageFilter.GaussianBlur(3)))
    movie = source / "focus.mov"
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
            "160x96",
            "-r",
            rate,
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-qp",
            "0",
            str(movie),
        ],
        input=soft.tobytes() * 24 + sharp.tobytes() * 476,
        check=True,
    )
    editor = Editor(tmp_path / "state", 0)
    grant = editor.select(source)["grant"]
    clip = editor.inventory(grant)["clips"][0]["id"]
    shot = Shot(clip=clip, first=4, end=47)
    picker = FolderPicker(editor)
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        socket = Path(short) / "edit.sock"
        with peer(
            socket, lambda req: dispatch(editor, REQUEST.validate_python(req), picker)
        ) as calls:
            response = await create_server(socket).call_tool(
                "analyze_range",
                {"task": video_tasks.FOCUS, "grant": grant, "clip": clip, "first": 4, "end": 47},
            )
    assert calls == ["capabilities", "analyze_range"]
    assert isinstance(response, CallToolResult) and response.structured_content
    report = response.structured_content
    assert report["revision"] == video_tasks.revisions()[video_tasks.FOCUS]
    assert report["frames_by_assessment"] == {
        "excluded": acquired - 4,
        "usable": 47 - acquired,
        "uncertain": 0,
    }

    assert report["ranges"] == [
        {"first": 4, "end": acquired, "state": "excluded"},
        {"first": acquired, "end": 47, "state": "usable"},
    ]
    if rate == "24":
        # A worker upgrade can still read a report stored in the old prefix slot.
        entry = next((editor.state / grant / "video-tasks").glob("*.json"))
        entry.rename(entry.with_name("aa.json"))
    edge = video_tasks.run_range(
        editor, grant, video_tasks.FOCUS, shot.model_copy(update={"first": 499, "end": 500})
    )
    assert edge["ranges"] == [{"first": 499, "end": 500, "state": "usable"}]
    monkeypatch.setattr(
        video_tasks, "_decode", lambda *a, **kw: pytest.fail("Recomputed cached measurement")
    )
    assert video_tasks.run_range(editor, grant, video_tasks.FOCUS, shot) == report
    with pytest.raises(ValueError, match="15 seconds"):
        video_tasks.run_range(
            editor, grant, video_tasks.FOCUS, shot.model_copy(update={"end": 499})
        )
    with pytest.raises(ValueError, match="inside the source"):
        video_tasks.run_range(
            editor, grant, video_tasks.FOCUS, shot.model_copy(update={"first": 500, "end": 501})
        )
    from task_library.video import Span, checked_spans

    def replace_during_read(spans: list[Span], first: int, end: int) -> list[Span]:
        movie.rename(source / "old.mov")
        movie.write_bytes(b"Changed source generation")
        return checked_spans(spans, first, end)

    monkeypatch.setattr(video_tasks, "checked_spans", replace_during_read)
    with pytest.raises(ValueError, match="source changed"):
        video_tasks.run_range(editor, grant, video_tasks.FOCUS, shot)
    editor.revoke()
    with pytest.raises(ValueError):
        video_tasks.run_range(editor, grant, video_tasks.FOCUS, shot)


def test_mac_screening_revision_changes_when_only_native_analysis_changes(tmp_path: Path) -> None:
    import json
    import os
    import shutil
    import subprocess
    import sys

    import final_cut
    import task_library

    for package in (final_cut, task_library):
        assert package.__file__ is not None
        shutil.copytree(Path(package.__file__).parent, tmp_path / package.__name__)
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}

    def revisions() -> dict[str, str]:
        return dict(
            json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-c",
                        "from final_cut.video_tasks import installed, revisions; import json; "
                        "listed = {t['name']: t['revision'] for t in installed()}; "
                        "assert all(listed[k] == v for k, v in revisions().items()); "
                        "print(json.dumps(listed))",
                    ],
                    cwd=tmp_path,
                    env=env,
                )
            )
        )

    before = revisions()
    helper = tmp_path / "final_cut" / "analyze_shake.swift"
    helper.write_bytes(helper.read_bytes() + b"\n// Simulated worker update\n")
    assert revisions()["video.camera_stability"] != before["video.camera_stability"]
