"""Grant-bound adapters for installed pixel analyzers and Final Cut's native evidence."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from final_cut import media, stability
from final_cut.coverage import _decode
from final_cut.editor import Editor, write_json
from final_cut.plan import Clip, Shot
from final_cut.screening_revision import screening_revision
from task_library import catalogue, lookup
from task_library.video import Box, Samples, Span, analyze, checked_spans
from task_library.video.subject_sharpness import task as sharpness

FOCUS = "video.subject_sharpness"
STABILITY = "video.camera_stability"


def installed() -> list[dict[str, str]]:
    return [
        {
            **asdict(task),
            "package_revision": task.revision,
            "revision": screening_revision(task.name),
        }
        for task in catalogue()
        if task.inputs == "video.gray8.v1"
    ]


def revisions() -> dict[str, str]:
    return {name: screening_revision(name) for name in (STABILITY, FOCUS)}


def face_detector_available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        media.run(["/usr/bin/xcode-select", "-p"], timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return True


def faces(raw: bytes, width: int, height: int, count: int) -> tuple[Box | None, ...]:
    try:
        result = subprocess.run(
            [
                "/usr/bin/swift",
                str(Path(__file__).with_name("locate_faces.swift")),
                str(width),
                str(height),
            ],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=min(20, media.media_time_left() or 20),
            env=media.environment(),
        )
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != count:
            return ()
        boxes: list[Box | None] = []
        for row in rows:
            if row is None:
                boxes.append(None)
                continue
            x, y, right, bottom = row
            if not (0 <= x < right <= width and 0 <= y < bottom <= height):
                return ()
            boxes.append((x, y, right, bottom))
        return tuple(boxes)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return ()


def _sample_range(
    directory: int,
    project: Path,
    clip: Clip,
    shot: Shot,
    name: str,
    active: Callable[[], None],
    local: list[Span] | None = None,
) -> tuple[list[Span], str, list[Span] | None]:
    fps = Fraction(clip.fps)
    hz = min(Fraction(6), fps)
    scale = min(1.0, 768 / max(clip.width, clip.height))
    width, height = max(2, round(clip.width * scale)), max(2, round(clip.height * scale))
    total = math.ceil((shot.end - shot.first) * hz / fps)
    detector = name == FOCUS and face_detector_available()
    values = (
        [
            next(s.state for s in local if s.first <= shot.first + i * fps // hz < s.end)
            for i in range(total)
        ]
        if local is not None
        else []
    )
    if values and not detector:
        return (
            sharpness.sample_spans(values, shot.first, shot.end, fps, hz),
            "subject_regions_no_face_detector",
            local,
        )
    with (
        media.inspection_clip(directory, clip, shot, project) as (source_clip, interval),
        media.edit_source(directory, source_clip) as source,
    ):
        raw = _decode(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-threads",
                "2",
                "-ss",
                f"{float(interval.first / fps):.9f}",
                *media.source_args(source.fileno()),
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                f"trim=end_frame={shot.end - shot.first},"
                f"select=eq(n\\,floor(selected_n*{fps / hz})),"
                f"scale={width}:{height}:flags=area,format=gray",
                "-fps_mode",
                "passthrough",
                "-threads",
                "1",
                "-frames:v",
                str(total),
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            source.fileno(),
            90,
            active,
            max_bytes=total * width * height,
        )
    if len(raw) != total * width * height:
        raise ValueError("Incomplete subject-detail decode.")
    frames = np.frombuffer(raw, np.uint8).reshape(total, height, width)
    if name != FOCUS:
        return analyze(name, Samples(frames, shot.first, shot.end, fps, hz)), "source_frames", None
    boxes = faces(raw, width, height, total) if detector else ()
    if boxes:
        values = [
            values[i] if values and box is None else sharpness.classify(frames[i], box)
            for i, box in enumerate(boxes)
        ]
        method = "vision_faces_and_subject_detail" if any(boxes) else "subject_regions"
    else:
        method = "subject_regions_no_face_detector"
        if local is None:
            values = [sharpness.classify(frame, None) for frame in frames]
            local = sharpness.sample_spans(values, shot.first, shot.end, fps, hz, smooth=False)
    return sharpness.sample_spans(values, shot.first, shot.end, fps, hz), method, local


def reusable_assessment(method: str) -> bool:
    """Only complete native observations may stand in for a later analysis."""
    return method in {
        "vision_faces_and_subject_detail",
        "subject_regions",
        "source_frames",
        "final_cut_tags_and_local_motion",
        "final_cut_no_tags_and_local_motion",
    }


def run_range(
    editor: Editor,
    grant: str,
    name: str,
    shot: Shot,
    native: stability.NativeSession | None = None,
    *,
    catalog: bool = False,
    local: list[Span] | None = None,
) -> dict[str, Any]:
    from_local_sample = local is not None
    task = lookup(name)
    if task.inputs != "video.gray8.v1":
        raise ValueError("Choose an installed video analyzer.")
    revision = screening_revision(name)
    clip = editor.clips(grant).get(shot.clip)
    if clip is None:
        raise ValueError("Unknown source clip.")
    fps = Fraction(clip.fps)
    if shot.end > clip.frames:
        raise ValueError("Choose frames inside the source clip.")
    if shot.end - shot.first > fps * 15:
        raise ValueError("Choose up to 15 seconds inside one source clip.")

    def active() -> None:
        editor.active(grant)
        media.media_time_left()

    with (
        editor.directory(grant) as (directory, _),
        media.source(directory, clip.name, clip.fingerprint, clip.source_ctime_ns),
    ):
        if name == STABILITY:
            session = native or stability.NativeSession()
            if local is not None and (session.unavailable or not stability.FCPTOOL.is_file()):
                spans, method = local, session.unavailable or "local_motion"
            elif catalog:
                with editor.catalog_excerpt(grant, shot, analyze=False) as work:
                    spans, method, local = stability.assess_preview(
                        editor, grant, shot, clip, session, work / "excerpt.mp4", local
                    )
            else:
                spans, method = stability.screen_spans(editor, grant, shot, clip, session)
        else:
            project = editor.state / grant
            key = hashlib.sha256(
                json.dumps(
                    [
                        "sample-v2",
                        revision,
                        clip.model_dump(),
                        shot.first,
                        shot.end,
                        sys.platform,
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            cache = project / "video-tasks" / (key + ".json")
            read_path = cache if cache.is_file() else cache.with_name(key[:2] + ".json")
            cached_report = None
            try:
                with read_path.open("rb") as stream:
                    saved = json.loads(stream.read(65_537))
                if saved["key"] == key:
                    result = saved["report"]
                    checked_spans([Span(**r) for r in result["ranges"]], shot.first, shot.end)
                    if (result["task"], result["revision"], result["clip"]) == (
                        name,
                        revision,
                        shot.clip,
                    ):
                        cached_report = dict(result)
            except (FileNotFoundError, KeyError, TypeError, ValueError):
                pass
            if (
                not from_local_sample
                and cached_report is not None
                and (not catalog or reusable_assessment(cached_report["method"]))
            ):
                with (
                    editor.grant_lock(grant),
                    media.source(directory, clip.name, clip.fingerprint, clip.source_ctime_ns),
                ):
                    media.media_time_left()
                    if catalog:
                        cached_report["restored"] = True
                    return cached_report
            spans, method, local = _sample_range(
                directory, project, clip, shot, name, active, local
            )
        checked_spans(spans, shot.first, shot.end)
        report = {
            "task": name,
            "revision": revision,
            "method": method,
            "clip": shot.clip,
            "frames_by_assessment": {
                state: sum(span.end - span.first for span in spans if span.state == state)
                for state in ("usable", "excluded", "uncertain")
            },
            "ranges": [asdict(span) for span in spans],
        }
        with (
            editor.grant_lock(grant),
            media.source(directory, clip.name, clip.fingerprint, clip.source_ctime_ns),
        ):
            media.media_time_left()
            if (
                name != STABILITY
                and not from_local_sample
                and not (sys.platform == "darwin" and not reusable_assessment(method))
            ):
                cache.parent.mkdir(exist_ok=True)
                write_json(cache, {"key": key, "report": report})
                others = [p for p in cache.parent.glob("*.json") if p != cache]
                if len(others) >= 256:
                    oldest = sorted(others, key=lambda p: (p.stat().st_mtime_ns, p.name))
                    for expired in oldest[: len(others) - 255]:
                        expired.unlink(missing_ok=True)
        if catalog and local is not None and not reusable_assessment(method):
            report["local_ranges"] = [asdict(span) for span in local]
        return report


def focus_ranges(editor: Editor, grant: str, shot: Shot) -> tuple[list[Span], str]:
    report = run_range(editor, grant, FOCUS, shot)
    return [Span(**value) for value in report["ranges"]], report["method"]
