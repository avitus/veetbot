"""Revocable, resumable sampling of the current footage selection on the editing Mac."""

from __future__ import annotations

import bisect
import hashlib
import itertools
import json
import math
import os
import tempfile
import threading
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw

from final_cut import media
from final_cut.plan import Clip

if TYPE_CHECKING:
    from final_cut.editor import Editor


def sample_positions(times: list[int]) -> list[int]:
    """Nearest original presentation frames to evenly spaced times, including both ends."""
    if not times or times[0] != 0 or any(b <= a for a, b in itertools.pairwise(times)):
        raise ValueError("Invalid source timestamps.")
    # Even interval count preserves the midpoint. Bound both processing and sheet size.
    intervals = min(32, max(2, 2 * math.ceil(times[-1] / 10_000_000)))
    selected = set()
    for step in range(intervals + 1):
        target = round(Fraction(times[-1] * step, intervals))
        right = bisect.bisect_left(times, target)
        left = max(0, right - 1)
        selected.add(left if target - times[left] < times[right] - target else right)
    return sorted(selected)


def sample(fd: int, clip: Clip, sheet: Path) -> dict[str, Any]:
    args = media.source_args(fd)
    packets = media.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_packets",
            "-show_entries",
            "packet=pts_time:packet_side_data=",
            "-of",
            "csv=p=0",
            *args,
        ],
        (fd,),
    )
    times = sorted(
        round(Fraction(line.split(b",")[0].decode()) * 1_000_000)
        for line in packets.splitlines()
        if line.strip()
    )
    positions = sample_positions(times)
    os.lseek(fd, 0, os.SEEK_SET)
    select = "+".join(f"eq(n\\,{i})" for i in positions)
    width, height = 160, 90
    frames = media.ffmpeg(
        [
            "-xerror",
            "-threads",
            "2",
            *args,
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            f"select={select},scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(len(positions)),
            "-c:v",
            "rawvideo",
            "-threads",
            "1",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        (fd,),
    )
    stride = width * height * 3
    if len(frames) != stride * len(positions):
        raise ValueError("Incomplete frame decode.")
    columns = min(4, len(positions))
    canvas = Image.new(
        "RGB", (columns * width, math.ceil(len(positions) / columns) * (height + 18))
    )
    draw = ImageDraw.Draw(canvas)
    for slot, frame in enumerate(positions):
        x, y = slot % columns * width, slot // columns * (height + 18)
        canvas.paste(
            Image.frombytes("RGB", (width, height), frames[slot * stride : (slot + 1) * stride]),
            (x, y),
        )
        draw.text((x + 2, y + height), f"{frame}   {times[frame] / 1e6:.3f}s", fill="white")
    canvas.save(sheet, "JPEG", quality=82)
    return {
        "source_frames": positions,
        "timestamps_us": [times[i] for i in positions],
        "source_frame_count": len(times),
        "editing_fps": clip.fps,
        "editing_frames": clip.frames,
        "sheet": clip.id + ".jpg",
    }


class FolderCoverage:
    """One decoder job per worker. The socket thread owns job scheduling."""

    def __init__(self, editor: Editor) -> None:
        self.editor = editor
        self.thread: threading.Thread | None = None
        self.cancel = threading.Event()
        self.snapshot = ""
        self.failed_snapshot = ""

    def inspect(self, inventory: dict[str, Any]) -> dict[str, Any]:
        from final_cut.editor import write_json

        grant = inventory["grant"]
        ids = [row[0] if isinstance(row, list) else row["id"] for row in inventory["clips"]]
        unsupported = inventory["unsupported"]
        snapshot = hashlib.sha256(
            json.dumps(["coverage-1", grant, ids, unsupported]).encode()
        ).hexdigest()[:32]
        directory = self.editor.state / grant / snapshot
        path = directory / "coverage.json"
        with self.editor.grant_lock(grant):
            directory.mkdir(exist_ok=True, mode=0o700)
            if path.exists():
                report = json.loads(path.read_bytes())
            else:
                report = {
                    "scan_id": snapshot,
                    "source_ids": ids,
                    "unsupported": unsupported,
                    "clips": {},
                }
                write_json(path, report)
        rows = report["clips"]
        sampled = {
            cid: row
            for cid, row in rows.items()
            if "source_frames" in row and (directory / row["sheet"]).is_file()
        }
        failures = [cid for cid, row in rows.items() if "error" in row]
        pending = [cid for cid in ids if cid not in sampled and cid not in failures]
        if self.snapshot != snapshot:
            self.cancel.set()
        storage_failure = self.failed_snapshot == snapshot
        if pending and not storage_failure and not (self.thread and self.thread.is_alive()):
            clips = self.editor.clips(grant)
            self.snapshot = snapshot
            self.cancel = threading.Event()
            self.thread = threading.Thread(
                target=self._scan,
                args=(grant, directory, [clips[cid] for cid in pending], self.cancel),
                daemon=True,
                name="footage-scan",
            )
            self.thread.start()
        status = (
            "scanning"
            if pending
            else ("incomplete" if failures or unsupported or not ids else "complete")
        )
        if storage_failure:
            status = "incomplete"
        counts = [len(row["source_frames"]) for row in sampled.values()]
        return {
            "status": status,
            "total_clips": len(ids) + unsupported,
            "sampled_clips": len(sampled),
            "pending_clips": len(pending),
            "failed_clips": len(failures),
            "unsupported_clips": unsupported,
            "sampled_frames": sum(counts),
            "min_samples_per_sampled_clip": min(counts, default=0),
            "max_samples_per_sampled_clip": max(counts, default=0),
            "playback_reviewed_clips": 0,
            "report": self.editor.url(grant, path),
            "sampling": (
                "Stills at actual presentation times across every clip, including its first, "
                "middle and last frames."
            ),
            "next_step": {
                "scanning": "The Mac is scanning. Call inventory again before choosing highlights.",
                "incomplete": (
                    "Check disk space and the report. Restore unreadable sources and "
                    "reselect the folder to retry."
                ),
                "complete": "Review candidate excerpts with audio before choosing highlights.",
            }[status],
        }

    def _scan(
        self, grant: str, directory: Path, clips: list[Clip], cancel: threading.Event
    ) -> None:
        from final_cut.editor import write_json

        path = directory / "coverage.json"
        try:
            with self.editor.directory(grant) as (fd, _):
                for clip in clips:
                    if cancel.is_set():
                        return
                    self.editor.active(grant)
                    with tempfile.TemporaryDirectory(dir=directory) as scratch:
                        sheet = Path(scratch) / "sheet.jpg"
                        try:
                            with media.source(fd, clip.name, clip.fingerprint) as source:
                                row = sample(source.fileno(), clip, sheet)
                            with media.source(fd, clip.name, clip.fingerprint):
                                pass
                        except (OSError, ValueError, ArithmeticError):
                            row = {
                                "error": "Source changed or failed to decode. Restore it and retry."
                            }
                        with self.editor.grant_lock(grant, exclusive=True):
                            if cancel.is_set():
                                return
                            report = json.loads(path.read_bytes())
                            if "sheet" in row:
                                sheet.replace(directory / row["sheet"])
                            report["clips"][clip.id] = row
                            write_json(path, report)
        except OSError:
            self.failed_snapshot = directory.name
        except ValueError:
            # Grant suspension stops the job before it can publish.
            return
