"""Local, time-bounded measurements for screening the whole folder before editorial review."""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Callable, Iterator
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from pydantic import Field

from final_cut import media
from final_cut.plan import Clip, Shot, Strict
from final_cut.screening_revision import motion_revision
from task_library.video.subject_sharpness.task import classify

if TYPE_CHECKING:
    from final_cut.editor import Editor


class Measures(Strict):
    video_samples: int = Field(gt=0)
    sharp_pct: float = Field(default=0, ge=0, le=100)
    soft_pct: float = Field(default=0, ge=0, le=100)
    local_motion: float = Field(ge=0, le=100)
    reversal_pct: float = Field(ge=0, le=100)
    active_audio_pct: float | None = Field(ge=0, le=100)
    high_audio_pct: float | None = Field(ge=0, le=100)


def windows(clip: Clip) -> Iterator[Shot]:
    # Balance adjacent windows so the last few frames of a take aren't stranded.
    count = max(1, math.ceil(clip.frames / (8 * Fraction(clip.fps))))
    for i in range(count):
        yield Shot(clip=clip.id, first=i * clip.frames // count, end=(i + 1) * clip.frames // count)


def measure(fd: int, clip: Clip, shot: Shot, check: Callable[[], None]) -> Measures:
    from final_cut.coverage import _decode

    fps = Fraction(clip.fps)
    first = shot.first / fps
    end = shot.end / fps
    if clip.source_duration and shot.end == clip.frames:
        end = Fraction(clip.source_duration)
    duration = float(end - first)
    args = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-threads",
        "2",
        "-ss",
        f"{float(first):.9f}",
        *media.source_args(fd),
        "-t",
        f"{duration:.9f}",
    ]
    # Decoding each interval independently bounds memory, retries and source seek time.
    hz, width, height = 12, 48, 32
    raw = _decode(
        [
            *args,
            "-an",
            "-map",
            "0:v:0",
            "-vf",
            f"fps={hz}:round=up,scale={width * 4}:{height * 4}:flags=area,format=gray",
            "-threads",
            "1",
            "-c:v",
            "rawvideo",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        fd,
        180,
        check,
        max_bytes=(math.ceil(duration * hz) + 2) * width * height * 16,
    )
    gray_frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, height * 4, width * 4)
    pictures = gray_frames.reshape(-1, height, 4, width, 4).mean(axis=(2, 4)).astype(np.int16)
    if len(pictures) < max(1, math.floor(duration * hz)):
        raise ValueError("Incomplete motion decode.")
    focus = [classify(frame, None) for frame in gray_frames[::3]]
    motion = reversals = 0.0
    if len(pictures) > 1:
        # Compare aligned patches across the frame. Translation that explains the whole
        # picture differs from residual movement within it. Rapid direction reversals
        # are evidence of possible shake, including on otherwise very active shots.
        prev = pictures[:-1]
        now = pictures[1:, 2:-2, 2:-2]
        offsets = [
            (0, 0),
            *((y, x) for y in range(-2, 3) for x in range(-2, 3) if (y, x) != (0, 0)),
        ]
        costs = np.array(
            [
                np.abs(now - prev[:, 2 + y : height - 2 + y, 2 + x : width - 2 + x]).mean(
                    axis=(1, 2)
                )
                for y, x in offsets
            ]
        )
        best = costs.argmin(axis=0)
        best = np.where(costs[0] - costs.min(axis=0) > 1.0, best, 0)
        shifts = np.asarray(offsets)[best]
        residual = costs[best, np.arange(len(best))]
        motion = float(np.percentile(residual, 75)) * 100 / 255
        if len(shifts) > 1:
            reversals = 100 * float(((shifts[1:] * shifts[:-1]).sum(axis=1) < 0).mean())
    active = high = None
    if clip.channels:
        os.lseek(fd, 0, os.SEEK_SET)
        rate = 16000
        pcm = _decode(
            [
                *args,
                "-vn",
                "-map",
                "0:a:0",
                "-ac",
                "2",
                "-ar",
                str(rate),
                "-c:a",
                "pcm_s16le",
                "-f",
                "s16le",
                "pipe:1",
            ],
            fd,
            180,
            check,
            max_bytes=4 * (math.ceil(duration * rate) + 2048),
        )
        samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2).astype(np.float32) / 32768
        # AAC priming, encoder padding and the editing grid can differ by a packet.
        expected = max(1, round(duration * rate))
        if len(samples) < max(1, expected - 1024):
            # Pad only a verified track ending. A short decode inside the
            # declared audio interval remains a gap, even on a clean exit.
            os.lseek(fd, 0, os.SEEK_SET)
            audio_end = Fraction(
                _decode(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-select_streams",
                        "a:0",
                        "-show_entries",
                        "stream=duration",
                        "-of",
                        "default=nw=1:nk=1",
                        *media.source_args(fd),
                    ],
                    fd,
                    180,
                    check,
                    max_bytes=128,
                )
                .decode()
                .strip()
            )
            if audio_end <= 0:
                raise ValueError("Invalid audio track duration.")
            available = max(Fraction(0), min(end, audio_end) - first)
            if len(samples) < max(int(available > 0), round(available * rate) - 1024):
                raise ValueError("Incomplete audio decode.")
        if len(samples) < expected:
            samples = np.pad(samples, ((0, expected - len(samples)), (0, 0)))
        powers = np.square(samples).mean(axis=1)
        starts = np.arange(0, len(samples), rate // 10)
        rms = np.sqrt(np.add.reduceat(powers, starts) / np.diff(np.append(starts, len(samples))))
        active = round(100 * float((rms > 0.01).mean()), 2)
        high = round(100 * float((np.abs(samples) >= 0.98).mean()), 2)
    return Measures(
        video_samples=len(pictures),
        sharp_pct=round(100 * focus.count("usable") / len(focus), 2),
        soft_pct=round(100 * focus.count("excluded") / len(focus), 2),
        local_motion=round(motion, 3),
        reversal_pct=round(reversals, 2),
        active_audio_pct=active,
        high_audio_pct=high,
    )


def priority(m: Measures) -> float:
    # Rank coordinated motion and audible natural sound, discount oscillating camera
    # motion and near-full-scale audio. These are screening cues, not subject labels.
    return (
        m.sharp_pct * 0.15
        - m.soft_pct * 0.45
        + min(m.local_motion, 15) * 3
        + (m.active_audio_pct or 0) * 0.12
        - m.reversal_pct * 0.45
        - min(m.high_audio_pct or 0, 5) * 2
    )


def describe(m: Measures) -> str:
    audio = (
        "No source audio track"
        if m.active_audio_pct is None
        else f"Sound above -40 dBFS in {m.active_audio_pct:g}% of audio blocks"
    )
    return (
        f"{audio}. After compensating for camera translation, picture change was "
        f"{m.local_motion:g}% of the luma scale. Camera direction reversed on "
        f"{m.reversal_pct:g}% of measured steps."
    )


def shortlist(
    rows: list[tuple[Shot, Measures]], limit: int = 12, *, reviewed: tuple[Shot, ...] = ()
) -> list[dict[str, Any]]:
    ordered = sorted(rows, key=lambda row: (-priority(row[1]), row[0].clip, row[0].first))
    seen: set[str] = set()
    result = []
    for rank, (shot, m) in enumerate(ordered, 1):
        if shot.clip in seen or any(
            r.clip == shot.clip and r.first < shot.end and shot.first < r.end for r in reviewed
        ):
            continue
        seen.add(shot.clip)
        result.append(
            {
                "clip": shot.clip,
                "first": shot.first,
                "end": shot.end,
                "range_rank": rank,
                **m.model_dump(),
                "reason": describe(m),
            }
        )
        if len(result) == limit:
            break
    return result


class RangeResult(Strict):
    attempts: int = Field(ge=1)
    retry_after: float = Field(default=0, ge=0)
    measures: Measures | None = None


class MotionSweep:
    """One snapshot per worker. Only complete, generation-matched ranges enter ranking."""

    def __init__(self, directory: Path, clips: list[Clip]) -> None:
        self.directory = directory
        self.clips = {clip.id: clip for clip in clips}
        self.lock = threading.Lock()
        self.rows: dict[tuple[str, int, int], RangeResult] = {}
        self.ranges: list[Shot] = []
        self.progress: str | None = None
        self.storage_retry_after = 0.0
        self.too_large = False
        for clip in clips:
            for shot in windows(clip):
                self.ranges.append(shot)
                if len(self.ranges) > 65536:
                    self.too_large = True
                    return
        for shot in self.ranges:
            path = self._path(shot)
            try:
                with path.open("rb") as stream:
                    row = RangeResult.model_validate_json(stream.read(2049))
                self.rows[self.key(shot)] = row
            except (FileNotFoundError, ValueError):
                continue

    @staticmethod
    def key(shot: Shot) -> tuple[str, int, int]:
        return shot.clip, shot.first, shot.end

    def _path(self, shot: Shot) -> Path:
        return (
            self.directory
            / ("motion-v2-" + motion_revision()[:16])
            / shot.clip
            / f"{shot.first}-{shot.end}.json"
        )

    def scan(self, editor: Editor, grant: str, cancel: threading.Event) -> None:
        from final_cut.coverage import ScanCancelledError
        from final_cut.editor import ReelSelectionPendingError, write_json

        def active() -> None:
            if cancel.is_set():
                raise ScanCancelledError
            try:
                editor.active(grant)
            except ValueError as exc:
                raise ScanCancelledError from exc

        try:
            with editor.directory(grant) as (fd, _):
                # Healthy ranges get a first pass before any problematic range is retried.
                positions = {cid: i for i, cid in enumerate(self.clips, 1)}
                for _ in range(3):
                    for index, shot in enumerate(self.ranges, 1):
                        active()
                        key = self.key(shot)
                        row = self.rows.get(key)
                        if row and (row.measures or row.retry_after > time.time()):
                            continue
                        clip = self.clips[shot.clip]
                        self.progress = (
                            f"Measuring motion and audio · clip {positions[clip.id]} of "
                            f"{len(self.clips)}, range {index} of {len(self.ranges)}"
                        )
                        try:
                            with media.source(
                                fd, clip.name, clip.fingerprint, clip.source_ctime_ns
                            ) as f:
                                measures = measure(f.fileno(), clip, shot, active)
                            with media.source(
                                fd, clip.name, clip.fingerprint, clip.source_ctime_ns
                            ):
                                pass
                        except (ValueError, OSError, ArithmeticError):
                            measures = None
                        attempts = 1 if row is None else row.attempts + 1
                        row = RangeResult(
                            attempts=attempts,
                            measures=measures,
                            retry_after=time.time() + 60 if not measures and attempts >= 3 else 0,
                        )
                        with editor.grant_lock(grant):
                            active()
                            path = self._path(shot)
                            path.parent.mkdir(parents=True, exist_ok=True)
                            write_json(path, row.model_dump())
                            with self.lock:
                                self.rows[key] = row
        except (ScanCancelledError, ReelSelectionPendingError):
            return
        except (OSError, ValueError):
            self.storage_retry_after = time.time() + 60

    def snapshot(self) -> tuple[dict[str, Any], list[tuple[Shot, Measures]], list[dict[str, Any]]]:
        with self.lock:
            rows = self.rows.copy()
        measured = []
        gaps = []
        incomplete = set()
        retries = 0
        for shot in self.ranges:
            row = rows.get(self.key(shot))
            if row:
                retries += row.attempts - 1
            if row and row.measures:
                measured.append((shot, row.measures))
            else:
                incomplete.add(shot.clip)
                if row and row.attempts >= 3:
                    gaps.append(
                        {
                            "clip": shot.clip,
                            "first": shot.first,
                            "end": shot.end,
                            "attempts": row.attempts,
                            "retry_after": row.retry_after,
                            "reason": "Source or decoder unavailable.",
                        }
                    )
        summary = {
            "analyzed_clips": len(self.clips) - len(incomplete),
            "total_clips": len(self.clips),
            "analyzed_ranges": len(measured),
            "total_ranges": len(self.ranges),
            "retry_attempts": retries,
            "retried_ranges": sum(row.attempts > 1 for row in rows.values()),
            "gap_count": len(gaps),
            "gaps": gaps[:12],
            "clips_without_audio": sum(not c.channels for c in self.clips.values()),
        }
        return summary, measured, gaps

    def reasons(self, shots: list[Shot]) -> list[dict[str, Any]]:
        _, pool, _ = self.snapshot()
        ordered = sorted(pool, key=lambda row: (-priority(row[1]), row[0].clip, row[0].first))
        reasons = []
        for position, shot in enumerate(shots, 1):
            matches = [
                (min(shot.end, r.end) - max(shot.first, r.first), rank, r, m)
                for rank, (r, m) in enumerate(ordered, 1)
                if r.clip == shot.clip and r.first < shot.end and shot.first < r.end
            ]
            if not matches:
                raise ValueError("The requested shot has no current motion and audio evidence.")
            # Identify the measurement explicitly when the edited shot trims or spans windows.
            _, rank, window, m = max(matches, key=lambda item: (item[0], -item[1]))
            reasons.append(
                {
                    "shot": position,
                    "clip": shot.clip,
                    "first": shot.first,
                    "end": shot.end,
                    "measured_first": window.first,
                    "measured_end": window.end,
                    "range_rank": rank,
                    "compared_ranges": len(pool),
                    "measurements": m.model_dump(),
                    "reason": describe(m),
                }
            )
        return reasons
