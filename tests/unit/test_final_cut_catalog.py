"""Folder catalog reuse is independent of the chat and selection handle."""

import hashlib
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from final_cut import catalog_store, media, motion, video_tasks
from final_cut.catalog import FootageCatalog
from final_cut.catalog_store import Exchange
from final_cut.editor import Editor, write_json
from final_cut.plan import Clip, Shot


def test_catalog_reuses_the_bytes_and_time_grid_across_folder_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "originals"
    source.mkdir()
    file = source / "First.mov"
    file.write_bytes(b"one original")
    editor = Editor(tmp_path / "state", 0, tmp_path)
    editor.catalog_host = "paired"
    tables: dict[str, dict[str, Any]] = defaultdict(dict)

    def exchange(host: str, request: Exchange, authorize: Any) -> dict[str, Any]:
        with authorize():
            assert host == "paired"
        for row in request.insert:
            assert tables[request.table].setdefault(row.key, row.fields) == row.fields
        return {k: tables[request.table][k] for k in request.lookup if k in tables[request.table]}

    monkeypatch.setattr(catalog_store, "exchange", exchange)
    measured = []

    def analyze(e: Editor, g: str, name: str, shot: Shot, *args: Any, **kwargs: Any) -> Any:
        measured.append(name)
        return {
            "method": "local",
            "revision": video_tasks.revisions()[name],
            "ranges": [{"first": shot.first, "end": shot.end, "state": "usable"}],
        }

    monkeypatch.setattr(video_tasks, "run_range", analyze)
    for i in range(3):
        if i == 1:
            file = file.rename(source / "Renamed.mov")
        if i == 2:
            file.write_bytes(b"new original")
        gid = editor.select(source)["grant"]
        cid = f"{i:032x}"
        clip = Clip(
            id=cid,
            name=file.name,
            fingerprint=media.fingerprint(file.stat()),
            source_ctime_ns=file.stat().st_ctime_ns,
            fps="10",
            frames=120,
            origin=0,
            width=32,
            height=32,
            channels=0,
        )
        write_json(editor.state / gid / "clips-v3.json", {cid: clip.model_dump()})
        sweep = motion.MotionSweep(editor.state / gid, [clip])
        catalog = FootageCatalog(editor, gid, "paired", threading.Event(), lambda *_: None)
        catalog.identify({"clips": [[cid, 120, 0, 0]]})
        catalog.restore_motion(sweep)
        assert len(sweep.rows) == (2 if i == 1 else 0)
        for shot in sweep.ranges:
            sweep.rows.setdefault(
                sweep.key(shot),
                motion.RangeResult(
                    attempts=1,
                    measures=motion.Measures(
                        video_samples=5,
                        local_motion=1,
                        reversal_pct=0,
                        active_audio_pct=None,
                        high_audio_pct=None,
                    ),
                ),
            )
        counts = catalog.build(sweep)
        assert counts["motion_ranges"] == counts["quality_ranges"] == 2
        assert (
            tables["footage_sources"][cid]["sha256"]
            == hashlib.sha256(file.read_bytes()).hexdigest()
        )
        assert len(measured) == (4 if i < 2 else 8)
        assert catalog.spans(sweep.ranges[0], "focus")[0][0].state == "usable"
    assert len(tables["footage_motion"]) == 4
    assert len(tables["footage_quality"]) == 8
    assert not tables["footage_scenes"]


def test_rejected_catalog_table_cannot_be_selected_by_the_caller() -> None:
    with pytest.raises(ValueError):
        Exchange.model_validate({"table": "highlight_reels", "insert": []})


def test_first_catalog_keeps_the_shipped_whole_folder_measurements(tmp_path: Path) -> None:
    """The pre-catalog worker wrote one checked file per range in this namespace."""
    clip = Clip(
        id="a" * 32,
        name="one.mov",
        fingerprint="example",
        fps="24",
        frames=24,
        width=32,
        height=32,
        channels=0,
        origin=0,
    )
    directory = tmp_path / "motion-v2-f1fbed6fdb1c12fe" / clip.id
    directory.mkdir(parents=True)
    write_json(
        directory / "0-24.json",
        {
            "attempts": 1,
            "measures": {
                "video_samples": 12,
                "local_motion": 2,
                "reversal_pct": 0,
                "active_audio_pct": None,
                "high_audio_pct": None,
            },
        },
    )
    status, rows, gaps = motion.MotionSweep(tmp_path, [clip]).snapshot()
    assert status["analyzed_ranges"] == 1 and rows[0][1].local_motion == 2 and not gaps
