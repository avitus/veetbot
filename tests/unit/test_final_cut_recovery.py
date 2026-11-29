"""Preserve usable clips and bound a Mac request across retries and folder changes."""

import contextlib
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from final_cut import media
from final_cut.editor import Editor, write_json
from final_cut.picker import FolderPicker
from final_cut.plan import Clip, Shot


def _clip(folder: Path, name: str, rate: str, frames: int, grant: str) -> Clip:
    identity = media.fingerprint((folder / name).stat())
    return Clip(
        id=media.clip_id(grant, name, identity),
        name=name,
        fingerprint=identity,
        fps=rate,
        frames=frames,
        origin=0,
        width=32,
        height=32,
        channels=0,
    )


def test_unrepresentable_new_grid_keeps_a_saved_native_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "footage"
    source.mkdir()
    (source / "long.mov").touch()
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(source)["grant"]

    def inspect(g: str, fd: int, name: str, *, deadline: float) -> Clip:
        return _clip(
            source,
            name,
            "24" if name == "long.mov" else "30",
            960_000 if name == "long.mov" else 120,
            g,
        )

    monkeypatch.setattr(media, "inspect_clip", inspect)
    pinned = editor.inventory()["clips"][0]["id"]
    for name in ("first.mov", "second.mov"):
        (source / name).touch()
    assert editor.inventory()["unsupported"] == 1
    assert editor.clips(grant)[pinned].fps == "24"
    (source / "long.mov").unlink()
    editor.inventory()
    assert pinned not in editor.clips(grant)


def test_replaced_picker_yields_to_current_selection(tmp_path: Path) -> None:
    source = tmp_path / "footage"
    source.mkdir()
    editor = Editor(tmp_path / "state", 1234)
    picker = FolderPicker(editor)
    picker.ticket = editor.begin_selection()
    picker.process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        grant = editor.select(source)["grant"]
        assert picker.result() is None
        assert editor.inventory()["grant"] == grant
    finally:
        picker.close()


def test_cold_cut_caps_subprocess_time_across_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "footage"
    source.mkdir()
    for name in ("first.mov", "second.mov"):
        (source / name).touch()
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(source)["grant"]
    clips = [_clip(source, name, "24", 24, grant) for name in ("first.mov", "second.mov")]
    write_json(editor.state / grant / "clips.json", {c.id: c.model_dump() for c in clips})
    elapsed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])

    def spend(*args: object, timeout: float, **kwargs: object) -> object:
        if args[0] != ["ffmpeg"]:
            return subprocess.CompletedProcess(["xmllint"], 0, stdout=b"")
        elapsed[0] += min(170, timeout)
        if timeout < 170:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return subprocess.CompletedProcess(["ffmpeg"], 0, stdout=b"")

    monkeypatch.setattr(subprocess, "run", spend)

    @contextlib.contextmanager
    def prepare_source(fd: int, clip: Clip) -> Iterator[None]:
        media.run(["ffmpeg"], timeout=240)
        yield

    monkeypatch.setattr(media, "edit_source", prepare_source)
    with pytest.raises(ValueError, match="Preview timed out"):
        editor.cut(grant, [Shot(clip=c.id, first=0, end=24) for c in clips])
    assert elapsed[0] < 300
    assert not list((editor.state / grant).glob("*/preview.mp4"))
