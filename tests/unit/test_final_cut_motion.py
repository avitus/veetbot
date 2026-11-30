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
    from contextlib import closing

    from final_cut.jobs import EditJobs
    from final_cut.plan import Change
    from final_cut.protocol import Cut, Revision

    with closing(EditJobs(editor, lambda request: dispatch(editor, request, picker))) as jobs:
        jobs.thread.start()

        def render(request: Cut | Revision) -> dict[str, Any]:
            receipt = jobs.submit(request)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                status = jobs.status(grant, receipt["job"])
                if status["status"] in {"failed", "complete"}:
                    assert status["status"] == "complete", status
                    return dict(status["result"])
                time.sleep(0.02)
            pytest.fail("The background render did not finish.")

        first = Shot.model_validate(shot_data)
        saved = render(Cut(operation="cut", grant=grant, shots=[first]))
        revised = render(
            Revision(
                operation="revise",
                grant=grant,
                version=saved["version"],
                changes=[
                    Change(
                        index=0,
                        action="replace",
                        shot=first.model_copy(update={"end": first.end - 1}),
                    )
                ],
            )
        )
        assert revised["parent"] == saved["version"]
        assert revised["frames"] == saved["frames"] - 1
        assert revised["preview"] != saved["preview"]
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


async def test_short_nominees_can_continue_with_more_than_24_evidence_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import motion, observations
    from final_cut.editor import write_json
    from final_cut.plan import Clip, Shot
    from final_cut.server import create_server

    folder = tmp_path / "footage"
    folder.mkdir()
    editor = Editor(tmp_path / "private", 1234, tmp_path)
    grant = editor.select(folder)["grant"]
    ids = [f"{i:032x}" for i in range(25)]
    clips = [
        Clip(
            id=cid,
            name=cid + ".mov",
            fingerprint=cid,
            fps="1",
            frames=2,
            origin=0,
            channels=0,
            width=48,
            height=32,
        )
        for cid in ids
    ]
    write_json(editor.state / grant / "clips-v3.json", {c.id: c.model_dump() for c in clips})
    sweep = motion.MotionSweep(tmp_path / "snapshot", clips)
    editor.coverage.sweep = sweep
    for cid in ids:
        shot = Shot(clip=cid, first=0, end=2)
        directory = editor.state / grant / cid
        directory.mkdir()
        write_json(directory / "range.json", shot.model_dump())
        write_json(directory / "notes.json", {})
        sweep.rows[sweep.key(shot)] = motion.RangeResult(
            attempts=1,
            measures=motion.Measures(
                video_samples=24,
                local_motion=3,
                reversal_pct=0,
                active_audio_pct=None,
                high_audio_pct=None,
            ),
        )
    monkeypatch.setattr(
        observations, "rank", lambda *_: [(i, "clear_action") for i in range(12, 25)]
    )
    request = Recommend(operation="recommend", grant=grant, evidence=ids, seconds=26)
    result = editor.recommend(grant, request.evidence, request.seconds)
    assert result["additional_frames_needed"] == 0
    assert [s["clip"] for s in result["shots"]] == ids[12:]
    tool = next(
        t for t in await create_server(tmp_path / "unused").list_tools() if t.name == "recommend"
    )
    assert tool.input_schema["properties"]["evidence"]["maxItems"] == 64
    with pytest.raises(ValueError):
        Recommend(operation="recommend", grant=grant, evidence=ids * 3, seconds=26)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires the FFmpeg media fixture.")
def test_motion_audio_measures_a_short_track_and_its_silent_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import coverage, media, motion
    from final_cut.plan import Shot

    folder = tmp_path / "footage"
    folder.mkdir()
    movie = folder / "short.mov"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=96x64:r=24:d=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=500:sample_rate=16000:duration=2",
            "-c:v",
            "mpeg4",
            "-c:a",
            "pcm_s16le",
            str(movie),
        ],
        check=True,
    )
    editor = Editor(tmp_path / "state", 1234)
    grant = editor.select(folder)["grant"]
    with editor.directory(grant) as (directory, _):
        clip = media.inspect_clip(grant, directory, movie.name)
        with media.source(directory, movie.name) as source:
            first = Shot(clip=clip.id, first=0, end=120)
            audible = motion.measure(source.fileno(), clip, first, lambda: None)
            assert audible.active_audio_pct == pytest.approx(40, abs=2)
            tail = Shot(clip=clip.id, first=120, end=240)
            silent = motion.measure(source.fileno(), clip, tail, lambda: None)
            assert silent.active_audio_pct == silent.high_audio_pct == 0
            decode = coverage._decode

            def incomplete(argv: list[str], *args: Any, **kwargs: Any) -> bytes:
                data = decode(argv, *args, **kwargs)
                return data[:4000] if "pcm_s16le" in argv else data

            monkeypatch.setattr(coverage, "_decode", incomplete)
            with pytest.raises(ValueError, match="Incomplete audio decode"):
                motion.measure(source.fileno(), clip, first, lambda: None)
