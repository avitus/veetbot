"""Motion and sound must cover the selection before the assistant can choose a shot."""

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from final_cut.editor import Editor
from final_cut.picker import FolderPicker
from final_cut.protocol import Inventory, Recommend
from final_cut.worker import dispatch


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires the FFmpeg media fixture.")
def test_inventory_ranks_motion_and_audio_from_the_entire_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import media, observations
    from final_cut.editor import write_json
    from final_cut.plan import Shot

    source = tmp_path / "originals"
    source.mkdir()
    for name, video, sound in (
        ("private-still", "color=c=blue", "anullsrc=r=16000"),
        ("private-action", "testsrc2", "sine=frequency=800:sample_rate=16000"),
    ):
        vf = video + (":" if "=" in video else "=") + "s=96x64:r=24"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                vf,
                "-f",
                "lavfi",
                "-i",
                sound,
                "-t",
                "9",
                "-c:v",
                "mpeg4",
                "-c:a",
                "aac",
                str(source / (name + ".mov")),
            ],
            check=True,
        )
    editor = Editor(tmp_path / "private", 1234, tmp_path)
    grant = editor.select(source)["grant"]
    picker = FolderPicker(editor)
    for _ in range(200):
        coverage = dispatch(editor, Inventory(operation="inventory"), picker)["coverage"]
        if coverage["status"] == "complete":
            break
        time.sleep(0.05)
    assert coverage["status"] == "complete"
    sweep = coverage["motion_audio"]
    assert sweep["analyzed_clips"] == 2 and sweep["gap_count"] == 0
    assert sweep["analyzed_ranges"] >= 4
    best = sweep["candidates"][0]
    assert editor.clips(grant)[best["clip"]].name == "private-action.mov"
    assert "private-action" not in json.dumps(sweep)
    assert best["active_audio_pct"] > 95 and best["local_motion"] > 0
    assert best["reason"]
    evidence = []
    for candidate in sweep["candidates"]:
        shot = Shot(clip=candidate["clip"], first=candidate["first"], end=candidate["end"])
        cache = editor.excerpt_directory(grant, shot, analyze=True)
        cache.mkdir()
        (cache / "excerpt.mp4").touch()
        write_json(cache / "range.json", shot.model_dump())
        write_json(cache / "notes.json", {"transcript": "private local speech"})
        evidence.append(cache.name)
    inventory = dispatch(editor, Inventory(operation="inventory"), picker)
    nominees = inventory["coverage"]["motion_audio"]["candidates"]
    assert [row["evidence_id"] for row in nominees] == evidence
    assert inventory["coverage"]["playback_reviewed_clips"] == len(evidence)
    assert inventory["coverage"]["motion_audio"]["reviewed_candidates"] == len(nominees)

    def recommend(keys: list[str]) -> dict[str, Any]:
        return dispatch(
            editor, Recommend(operation="recommend", grant=grant, evidence=keys, seconds=3), picker
        )

    assert recommend(evidence[:1])["status"] == "candidate_review_required"
    monkeypatch.setattr(observations, "rank", lambda *_: [(0, "clear_action")])
    recommendation = recommend(evidence)
    (explanation,) = recommendation["shot_reasons"]
    (shot_data,) = recommendation["shots"]
    assert explanation["first"] == shot_data["first"] and explanation["end"] == shot_data["end"]
    assert explanation["editorial_reason"] == "clear_action"
    assert explanation["compared_ranges"] == sweep["total_ranges"]
    assert explanation["reason"] and "private local speech" not in json.dumps(recommendation)

    real_run = media.run

    def media_run(argv: list[str], *args: Any, **kwargs: Any) -> bytes:
        if argv[0] == "/usr/bin/xmllint":
            return b""  # The installed Final Cut DTD is Mac-only.
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(media, "run", media_run)
    saved = editor.cut(grant, [Shot.model_validate(shot_data)])
    assert saved["shot_reasons"] == recommendation["shot_reasons"]
    (editor.state / grant / "last-recommendation.json").unlink()
    assert (
        editor.cut(grant, [Shot.model_validate(shot_data)])["shot_reasons"] == saved["shot_reasons"]
    )


def test_failed_range_retries_without_rescanning_successes_and_blocks_highlights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from collections import Counter

    from final_cut import media, motion
    from final_cut.plan import Clip, Shot

    source = tmp_path / "raw"
    source.mkdir()
    original = source / "private.mov"
    original.touch()
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(source)["grant"]
    clip = Clip(
        id="a" * 32,
        name=original.name,
        fingerprint=media.fingerprint(original.stat()),
        fps="1",
        frames=24,
        origin=0,
        channels=0,
        width=48,
        height=32,
    )
    sweep = motion.MotionSweep(tmp_path / "snapshot", [clip])
    calls: Counter[int] = Counter()

    def flaky(fd: int, c: Clip, shot: Shot, check: object) -> motion.Measures:
        calls[shot.first] += 1
        if shot.first == 16 or (shot.first == 8 and calls[8] == 1):
            raise ValueError("Private filename or source error")
        return motion.Measures(
            video_samples=96,
            local_motion=3,
            reversal_pct=1,
            active_audio_pct=None,
            high_audio_pct=None,
        )

    monkeypatch.setattr(motion, "measure", flaky)
    sweep.scan(editor, grant, threading.Event())
    summary, rows, gaps = sweep.snapshot()
    assert calls == {0: 1, 8: 2, 16: 3}
    assert len(rows) == 2 and summary["analyzed_clips"] == 0 and summary["retry_attempts"] == 3
    assert [(g["first"], g["end"], g["attempts"]) for g in gaps] == [(16, 24, 3)]
    restarted = motion.MotionSweep(sweep.directory, [clip])
    assert restarted.snapshot() == sweep.snapshot()
    assert "private.mov" not in json.dumps(summary)
    restarted.scan(editor, grant, threading.Event())
    assert calls[16] == 3
    future = time.time() + 61
    monkeypatch.setattr(time, "time", lambda: future)
    monkeypatch.setattr(motion, "measure", lambda *args: rows[0][1])
    restarted.scan(editor, grant, threading.Event())
    complete, _, remaining = restarted.snapshot()
    assert not remaining and complete["analyzed_clips"] == 1
    assert complete["retry_attempts"] == 4


def test_excerpt_retries_transient_failure_and_reports_exact_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.plan import Shot
    from final_cut.protocol import Excerpt

    editor = Editor(tmp_path / "private", 1234)
    source = tmp_path / "original"
    source.mkdir()
    grant = editor.select(source)["grant"]
    request = Excerpt(operation="excerpt", grant=grant, shot=Shot(clip="a" * 32, first=20, end=75))
    attempts = []

    def fail(*args: object) -> dict[str, object]:
        attempts.append(1)
        raise OSError("private path")

    monkeypatch.setattr(editor, "excerpt", fail)
    result = dispatch(editor, request, FolderPicker(editor))
    assert len(attempts) == 3 and result["status"] == "excerpt_gap"
    assert (result["clip"], result["first"], result["end"]) == (request.shot.clip, 20, 75)
    assert "private path" not in json.dumps(result)


def test_local_ranker_requires_a_decision_for_every_reviewed_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import observations
    from final_cut.plan import Shot

    shots = [Shot(clip=f"{i:032x}", first=0, end=40) for i in range(3)]
    decisions = {
        "0": {"quality": "usable", "reason": "steady_composition"},
        "1": {"quality": "strong", "reason": "clear_action"},
        "2": {"quality": "skip", "reason": "complete_beat"},
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, json.dumps(decisions).encode()),
    )
    assert observations.rank(tmp_path, [{}, {}, {}], shots, 80, "") == [
        (1, "clear_action"),
        (0, "steady_composition"),
    ]
    decisions["0"]["reason"] = "strong_delivery"
    silent = {"transcript": [], "motion_audio_measurement": {"range_rank": 1}}
    assert observations.rank(tmp_path, [silent, {}, {}], shots, 80, "")[-1] == (
        0,
        "whole_folder_score",
    )
    del decisions["0"]
    with pytest.raises(ValueError, match="every reviewed candidate"):
        observations.rank(tmp_path, [{}, {}, {}], shots, 80, "")
