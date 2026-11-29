"""Preserve usable clips and bound a Mac request across retries and folder changes."""

import contextlib
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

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


def test_pending_replacement_blocks_grant_scoped_inspection(tmp_path: Path) -> None:
    folder = tmp_path / "footage"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 1234)
    old = editor.select(folder)["grant"]
    editor.inventory()
    editor.begin_selection()
    with pytest.raises(ValueError, match="selection is incomplete"):
        editor.clips(old)
    editor.select(folder)
    with pytest.raises(ValueError, match="permission changed"):
        editor.clips(old)


def test_rescan_preserves_index_for_rollback(tmp_path: Path) -> None:
    folder = tmp_path / "footage"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 1234)
    old = editor.select(folder)["grant"]
    legacy = editor.state / old / "clips.json"
    legacy.write_bytes(b"{   }")
    editor.inventory()
    assert legacy.read_bytes() == b"{   }"


def test_inspection_discards_its_unpinned_working_movie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "footage"
    folder.mkdir()
    (folder / "odd.mov").touch()
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(folder)["grant"]
    clip = _clip(folder, "odd.mov", "24", 48, grant)
    pinned = editor.state / grant / "edit-media" / clip.id / "edit.mov"
    clip = clip.model_copy(update={"working_file": str(pinned)})
    write_json(editor.state / grant / "clips.json", {clip.id: clip.model_dump()})
    paths: list[Path] = []

    @contextlib.contextmanager
    def working(fd: int, c: Clip) -> Iterator[object]:
        assert c.working_file
        path = Path(c.working_file)
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch()
        paths.append(path)
        with path.open("rb") as f:
            yield f

    monkeypatch.setattr(media, "prepare_copy", lambda *args, **kwargs: None)
    monkeypatch.setattr(media, "edit_source", working)
    monkeypatch.setattr(media, "render", lambda *args, **kwargs: None)
    monkeypatch.setattr(media, "sheet", lambda *args: None)
    shot = Shot(clip=clip.id, first=0, end=24)
    result = editor.excerpt(grant, shot, False)
    assert paths and all(not path.exists() for path in paths) and not pinned.exists()
    assert editor.excerpt(grant, shot, False) == result


def test_excerpt_caps_media_work_before_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "footage"
    folder.mkdir()
    (folder / "take.mov").touch()
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(folder)["grant"]
    clip = _clip(folder, "take.mov", "24", 48, grant)
    write_json(editor.state / grant / "clips.json", {clip.id: clip.model_dump()})
    elapsed = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])

    def expire(*args: object, **kwargs: object) -> None:
        elapsed[0] += 275
        media.run([sys.executable, "-c", "pass"])
        raise AssertionError("Inference started after the excerpt deadline.")

    monkeypatch.setattr(media, "render", expire)
    with pytest.raises(ValueError, match="Excerpt timed out"):
        editor.excerpt(grant, Shot(clip=clip.id, first=0, end=24), True)


def test_interrupted_revoke_cannot_resume_a_suspended_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "footage"
    folder.mkdir()
    editor = Editor(tmp_path / "state", 1234)
    previous = editor.select(folder)["grant"]
    editor.begin_selection()
    original = Path.unlink

    def interrupt(path: Path, missing_ok: bool = False) -> None:
        if path == editor.state / "active.json":
            raise OSError("Interrupted before removing the active pointer.")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", interrupt)
    with pytest.raises(OSError, match="Interrupted"):
        editor.revoke()
    with pytest.raises(ValueError, match="selection is incomplete"):
        editor.active(previous)


def test_inspection_preserves_free_disk_space_before_converting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "footage"
    folder.mkdir()
    original = folder / "source.mov"
    original.touch()
    clip = _clip(folder, original.name, "30", 12, "a" * 32)
    path = tmp_path / "scratch" / "range" / "movie.mov"
    monkeypatch.setattr(shutil, "disk_usage", lambda *_: SimpleNamespace(free=1024))
    with original.open("rb") as stream, pytest.raises(ValueError, match="Free space"):
        media.prepare_copy(stream.fileno(), clip, path, excerpt_first=0)
    assert not path.exists()


def test_review_quota_preserves_published_excerpts_and_refuses_new_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import editor as worker

    folder = tmp_path / "footage"
    folder.mkdir()
    (folder / "take.mov").touch()
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(folder)["grant"]
    clip = _clip(folder, "take.mov", "24", 48, grant)
    write_json(editor.state / grant / "clips.json", {clip.id: clip.model_dump()})
    encoded = []

    def render(
        directory: int, shots: list[Shot], clips: dict[str, Clip], movie: Path, *, proxy: bool
    ) -> None:
        encoded.append(shots[0].first)
        movie.write_bytes(b"fixture")

    monkeypatch.setattr(media, "render", render)
    monkeypatch.setattr(media, "sheet", lambda *args: None)
    monkeypatch.setattr(worker, "REVIEW_CACHE_BYTES", 6, raising=False)
    first = Shot(clip=clip.id, first=0, end=24)
    with pytest.raises(ValueError, match="review cache"):
        editor.excerpt(grant, first, False)
    assert not list((editor.state / grant).glob("*/excerpt.mp4"))
    monkeypatch.setattr(worker, "REVIEW_CACHE_BYTES", 7)
    preview = editor.excerpt(grant, first, False)
    assert editor.excerpt(grant, first, False) == preview
    with pytest.raises(ValueError, match="review cache"):
        editor.excerpt(grant, Shot(clip=clip.id, first=24, end=48), False)
    assert encoded == [0, 0]
