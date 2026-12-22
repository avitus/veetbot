"""Revocable, resumable sampling of the current footage selection on the editing Mac."""

from __future__ import annotations

import bisect
import hashlib
import hmac
import io
import itertools
import json
import math
import os
import re
import secrets
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from PIL import Image, ImageDraw
from pydantic import Field, FiniteFloat

from final_cut import media, motion, still_samples
from final_cut.plan import Clip, Handle, Shot, Strict
from final_cut.progress import completed, quantity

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


_MAX_SHEET_BYTES = still_samples.MAX_SHEET_BYTES
_RETRY_SECONDS = 60


class ScanCancelledError(Exception):
    """The inventory changed or the source grant closed."""


def _decode(
    argv: list[str],
    fd: int,
    seconds: int,
    check_active: Callable[[], None],
    *,
    max_bytes: int,
    max_records: int | None = None,
) -> bytes:
    """Bound the background child independently of socket request deadlines."""
    check_active()
    deadline = time.monotonic() + seconds

    def poll_interval() -> float:
        check_active()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("Footage scan timed out.")
        return min(1, remaining)

    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=media.environment(),
        pass_fds=(fd,),
    ) as child:
        try:
            assert child.stdout is not None
            data = bytearray()
            records = 0
            with selectors.DefaultSelector() as readable:
                readable.register(child.stdout, selectors.EVENT_READ)
                while True:
                    if not readable.select(poll_interval()):
                        continue
                    chunk = os.read(child.stdout.fileno(), min(65536, max_bytes - len(data) + 1))
                    if not chunk:
                        break
                    if len(data) + len(chunk) > max_bytes:
                        raise ValueError("Decoder output exceeded its byte limit.")
                    if max_records is not None:
                        records += chunk.count(b"\n")
                        if records + int(not chunk.endswith(b"\n")) > max_records:
                            raise ValueError("Decoder output exceeded its record limit.")
                    data.extend(chunk)
            while child.poll() is None:
                try:
                    child.wait(timeout=poll_interval())
                except subprocess.TimeoutExpired:
                    continue
            if child.returncode:
                raise ValueError("Footage decoder failed.")
            return bytes(data)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def _decode_seconds(clip: Clip) -> int:
    duration_budget = max(
        180, 2 * math.ceil(clip.frames / Fraction(clip.fps)), math.ceil(clip.frames / 4)
    )
    return min(24 * 3600, duration_budget)


def sample(fd: int, clip: Clip, sheet: Path, check_active: Callable[[], None]) -> dict[str, Any]:
    args = media.source_args(fd)
    seconds = _decode_seconds(clip)
    packets = _decode(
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
        fd,
        seconds,
        check_active,
        max_bytes=32 * 1024**2,
        max_records=1_000_000,
    )
    times = sorted(
        round(Fraction(line.split(b",")[0].decode()) * 1_000_000)
        for line in io.BytesIO(packets)
        if line.strip()
    )
    del packets
    positions = sample_positions(times)
    os.lseek(fd, 0, os.SEEK_SET)
    select = "+".join(f"eq(n\\,{i})" for i in positions)
    width, height = 160, 90
    frames = _decode(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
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
        fd,
        seconds,
        check_active,
        max_bytes=len(positions) * width * height * 3,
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
    if sheet.stat().st_size > _MAX_SHEET_BYTES:
        raise ValueError("Coverage sheet exceeds its storage limit.")
    return {
        "source_frames": positions,
        "timestamps_us": [times[i] for i in positions],
        "source_frame_count": len(times),
        "editing_fps": clip.fps,
        "editing_frames": clip.frames,
        "sheet": clip.id + ".jpg",
    }


class _SampleRow(Strict):
    reused: bool = False
    sheet: str
    source_frame_count: int = Field(gt=0)
    source_frames: Annotated[list[int], Field(min_length=1, max_length=33)]
    timestamps_us: Annotated[list[int], Field(min_length=1, max_length=33)]
    editing_frames: int = Field(gt=0)
    editing_fps: str


class _ErrorRow(Strict):
    error: str
    retry_after: FiniteFloat = 0


class _Report(Strict):
    sample_cache_version: int | None = None
    scan_id: Handle
    source_ids: list[Handle]
    unsupported: int
    clips: dict[Handle, _SampleRow | _ErrorRow]


def _read_report(path: Path) -> _Report:
    with path.open("rb") as stream:
        data = stream.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("Oversized coverage report.")
    saved = _Report.model_validate_json(data)
    if saved.scan_id != path.parent.name or not set(saved.clips).issubset(saved.source_ids):
        raise ValueError("Mismatched coverage report.")
    for cid, row in saved.clips.items():
        if isinstance(row, _SampleRow) and (
            row.sheet != cid + ".jpg"
            or row.source_frames[0] != 0
            or row.source_frames[-1] != row.source_frame_count - 1
            or len(row.timestamps_us) != len(row.source_frames)
            or row.timestamps_us[0] != 0
            or row.source_frames != sorted(set(row.source_frames))
            or row.timestamps_us != sorted(set(row.timestamps_us))
        ):
            raise ValueError("Invalid sampled frames.")
    return saved


def _load_report(path: Path, ids: list[str], unsupported: int) -> dict[str, Any]:
    """Validate the private cache under the grant lock before trusting its rows."""
    from final_cut.editor import write_json

    try:
        saved = _read_report(path)
        if saved.source_ids != ids or saved.unsupported != unsupported:
            raise ValueError("Mismatched coverage inventory.")
        return saved.model_dump(exclude_unset=True)
    except FileNotFoundError:
        pass
    except ValueError:
        path.replace(path.with_suffix(".invalid"))
    empty = {
        "sample_cache_version": 1,
        "scan_id": path.parent.name,
        "source_ids": ids,
        "unsupported": unsupported,
        "clips": {},
    }
    # Future snapshot transitions only need this marker to identify pre-cache sheets.
    (path.parent / ".still-samples-v1").touch()
    write_json(path, empty)
    return empty


def _sampled(directory: Path, row: dict[str, Any]) -> bool:
    return "source_frames" in row and (directory / row["sheet"]).is_file()


def _sweep_scratch(directory: Path) -> None:
    # TemporaryDirectory and write_json both use Python's eight-character tempfile names.
    # The caller owns the only scanner slot and holds the grant publication lock.
    for entry in directory.glob("tmp????????"):
        if not re.fullmatch(r"tmp[a-z0-9_]{8}", entry.name):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _legacy_samples(
    state: Path, check_active: Callable[[], None]
) -> dict[str, tuple[_SampleRow, Path]]:
    """Index verified identities in the parked snapshot. Read JPEGs only on demand."""
    found: dict[str, tuple[_SampleRow, Path]] = {}
    deadline = time.monotonic() + 30
    archive = state / ".legacy-stills-v1"
    if archive.is_symlink():
        return found
    for report in archive.glob("*/*/coverage.json"):
        check_active()
        try:
            saved = _read_report(report)
        except (ValueError, OSError):
            continue
        project = state / report.parent.parent.name
        for cid, row in saved.clips.items():
            check_active()
            if time.monotonic() >= deadline:
                return found
            if isinstance(row, _SampleRow):
                digest = still_samples.recorded_digest(project, cid)
                if digest:
                    found[digest] = (row, report.parent / row.sheet)
    return found


def _expire_old_reports(editor: Editor, grant: str, current: Path) -> None:
    # Only the worker creates a coverage.json in this private, reserved artifact layout.
    for report in editor.state.glob("*/*/coverage.json"):
        directory = report.parent
        project = directory.parent
        if (
            directory != current
            and not project.is_symlink()
            and not directory.is_symlink()
            and re.fullmatch(r"[0-9a-f]{32}", project.name)
            and re.fullmatch(r"[0-9a-f]{32}", directory.name)
        ):
            legacy = not (directory / ".still-samples-v1").exists()
            archive = editor.state / ".legacy-stills-v1"
            if legacy:
                editor.active(grant)
                # The previous archive has no playback URLs. Cleanup needs no grant lock.
                shutil.rmtree(archive, ignore_errors=True)
            with editor.grant_lock(grant, exclusive=True):
                if legacy:
                    # Park one legacy snapshot without opening a report or decoding a sheet.
                    parked = archive / project.name / directory.name
                    try:
                        archive.mkdir(mode=0o700)
                        parked.parent.mkdir(mode=0o700)
                        directory.rename(parked)
                        continue
                    except OSError:
                        # An unavailable optional archive must not prevent normal expiry.
                        pass
                shutil.rmtree(directory)


def inventory_ids(inventory: dict[str, Any]) -> list[str]:
    return [row[0] if isinstance(row, list) else row["id"] for row in inventory["clips"]]


class FolderCoverage:
    """One decoder job per worker. The socket thread owns job scheduling."""

    def __init__(self, editor: Editor) -> None:
        self.editor = editor
        self._link_key = secrets.token_bytes(32)
        self.thread: threading.Thread | None = None
        self.cancel = threading.Event()
        self.snapshot = ""
        self.paused_snapshot = ""
        self.sampling_progress: tuple[Path, str] | None = None
        self.sweep: motion.MotionSweep | None = None
        self.storage_retry: tuple[str, float] = ("", 0)

    def scan_stage(self, grant: str, coverage: dict[str, Any]) -> str | None:
        """Read a running pass without probing the folder or rescheduling the decoder."""
        if "report" not in coverage:
            return None
        directory = self.editor.state / grant / coverage["report"].split("/")[-2]
        if coverage["status"] == "motion_audio_scanning":
            if self.sweep and self.sweep.directory == directory and self.sweep.progress:
                return self.sweep.progress
            summary = coverage["motion_audio"]
            counts = f"{summary['analyzed_clips']} of {summary['total_clips']}"
            return f"Measuring motion and audio · {counts} clips measured"
        if self.sampling_progress and self.sampling_progress[0] == directory:
            return self.sampling_progress[1]
        if "sampled_clips" in coverage:
            counts = f"{coverage['sampled_clips']} of {coverage['total_clips']}"
            return f"Sampling footage · {counts} clips sampled"
        return None

    def _signature(self, grant: str, snapshot: str, expiry: str) -> str:
        return hmac.digest(self._link_key, f"{grant}/{snapshot}/{expiry}".encode(), "sha256").hex()

    def report_url(self, grant: str, snapshot: str) -> str:
        expiry = f"{int(time.time()) + 3600:010x}"
        ticket = expiry + "." + self._signature(grant, snapshot, expiry)
        return f"http://127.0.0.1:{self.editor.port}/coverage/{ticket}/{grant}/{snapshot}/coverage.json"

    def valid_ticket(self, ticket: str, grant: str, snapshot: str) -> bool:
        fields = re.fullmatch(r"([a-f0-9]{10})\.([a-f0-9]{64})", ticket)
        return bool(
            fields
            and int(fields[1], 16) > time.time()
            and hmac.compare_digest(fields[2], self._signature(grant, snapshot, fields[1]))
        )

    def inspect(
        self,
        inventory: dict[str, Any],
        *,
        restore: Callable[[motion.MotionSweep], None] | None = None,
    ) -> dict[str, Any]:
        result = self.still_coverage(inventory)
        if result["status"] == "complete":
            detail = quantity(result["sampled_clips"], "clip")
            if result.get("reused_clips"):
                detail += f" · {result['reused_clips']} reused"
            completed("Sampled footage", detail)
        ids = inventory_ids(inventory)
        result["playback_reviewed_clips"] = self.editor.reviewed_clip_count(
            inventory["grant"], set(ids)
        )
        if (
            result["status"]
            not in {
                "complete",
                "unsupported_media",
                "incomplete",
            }
            or not ids
        ):
            return result
        grant = inventory["grant"]
        directory = self.editor.state / grant / result["report"].split("/")[-2]
        idle = self.thread is None or not self.thread.is_alive()
        if self.sweep is None or self.sweep.directory != directory:
            if not idle:
                return {
                    **result,
                    "status": "scanning",
                    "next_step": "Recheck the current selection.",
                }
            clips = self.editor.clips(grant)
            self.sweep = motion.MotionSweep(directory, [clips[cid] for cid in ids])
        sweep = self.sweep
        if sweep.too_large:
            return {
                **result,
                "status": "analysis_capacity",
                "next_step": "The folder exceeds 65,536 analysis windows. Select a smaller folder.",
            }
        if idle and restore:
            restore(sweep)
        summary, pool, gaps = sweep.snapshot()
        summary["report"] = result["report"].removesuffix("coverage.json") + "motion-audio.json"
        now = time.time()
        pending = len(pool) + len(gaps) < summary["total_ranges"]
        retry = any(gap["retry_after"] <= now for gap in gaps)
        if (pending or retry) and idle and sweep.storage_retry_after <= now:
            self.cancel = threading.Event()
            self.thread = threading.Thread(
                target=sweep.scan,
                args=(self.editor, grant, self.cancel),
                daemon=True,
                name="motion-audio",
            )
            self.thread.start()
        if len(pool) == summary["total_ranges"] and result["status"] == "complete":
            summary["candidates"] = motion.shortlist(pool)
            for candidate in summary["candidates"]:
                shot = Shot(clip=candidate["clip"], first=candidate["first"], end=candidate["end"])
                cache = self.editor.excerpt_directory(grant, shot, analyze=True)
                if all(
                    (cache / name).is_file() for name in ("range.json", "notes.json", "excerpt.mp4")
                ):
                    candidate["evidence_id"] = cache.name
            summary["reviewed_candidates"] = sum("evidence_id" in c for c in summary["candidates"])
            status = "complete"
            step = (
                "Compare the supplied whole-folder candidates on this Mac. Review their exact "
                "ranges with review_excerpts, then use recommend with the evidence IDs. "
                "Explain every selected shot using "
                "shot_reasons and report analysis gaps."
            )
        elif result["status"] != "complete":
            status, step = result["status"], result["next_step"]
        elif len(pool) + len(gaps) == summary["total_ranges"] and (idle or restore is None):
            status = "analysis_gaps"
            step = (
                "Report the failed clip IDs, frame ranges and attempts. Restore the source "
                "and recheck inventory after a minute to retry before choosing highlights."
            )
        else:
            status = "motion_audio_scanning"
            step = (
                "Motion and audio analysis is running on the Mac. Report progress and "
                "recheck before choosing highlights."
            )
        if sweep.storage_retry_after > now:
            status = "analysis_storage_error"
            step = "Check the local editor storage and retry inventory."
        from final_cut.editor import write_json

        with self.editor.grant_lock(grant):
            write_json(
                directory / "motion-audio.json",
                {
                    **summary,
                    "gaps": gaps,
                    "ranges": [
                        {"clip": s.clip, "first": s.first, "end": s.end, **m.model_dump()}
                        for s, m in pool
                    ],
                },
            )
        return {**result, "status": status, "motion_audio": summary, "next_step": step}

    def still_coverage(self, inventory: dict[str, Any]) -> dict[str, Any]:
        grant = inventory["grant"]
        ids = inventory_ids(inventory)
        unsupported = inventory["unsupported"]
        clips = self.editor.clips(grant) if ids else {}
        changes = {}
        with self.editor.directory(grant) as (fd, _):
            for cid in ids:
                self.editor.active(grant)
                media.media_time_left()
                clip = clips[cid]
                with media.source(fd, clip.name, clip.fingerprint, clip.source_ctime_ns) as source:
                    changes[cid] = os.fstat(source.fileno()).st_ctime_ns
        snapshot = hashlib.sha256(
            json.dumps(["coverage-2", grant, changes, unsupported]).encode()
        ).hexdigest()[:32]
        directory = self.editor.state / grant / snapshot
        path = directory / "coverage.json"
        if self.snapshot != snapshot:
            self.cancel.set()
        # Only the socket thread starts jobs. If a job is running at this point, this
        # inventory never schedules another from a potentially stale report read.
        idle = self.thread is None or not self.thread.is_alive()
        switching = idle and self.snapshot != snapshot
        if switching:
            _expire_old_reports(self.editor, grant, directory)
        with self.editor.grant_lock(grant, exclusive=True):
            directory.mkdir(exist_ok=True, mode=0o700)
            if switching:
                _sweep_scratch(directory)
                self.snapshot = snapshot
            report = _load_report(path, ids, unsupported)
        rows = report["clips"]
        sampled = {cid: row for cid, row in rows.items() if _sampled(directory, row)}
        failures = [cid for cid, row in rows.items() if "error" in row]
        pending = [cid for cid in ids if cid not in sampled and cid not in failures]
        now = time.time()
        retry = [cid for cid in failures if rows[cid].get("retry_after", 0) <= now]
        work = pending + retry
        storage_failure = self.storage_retry[0] == snapshot and self.storage_retry[1] > now
        resuming = idle and self.paused_snapshot == snapshot and bool(work)
        if work and idle and not storage_failure:
            self.paused_snapshot = ""
            self.sampling_progress = None
            self.cancel = threading.Event()
            self.thread = threading.Thread(
                target=self._scan,
                args=(
                    grant,
                    directory,
                    [clips[cid] for cid in work],
                    self.cancel,
                    changes,
                    unsupported,
                ),
                daemon=True,
                name="footage-scan",
            )
            self.thread.start()
        status = (
            "scanning"
            if work
            else ("incomplete" if failures or unsupported or not ids else "complete")
        )
        if resuming:
            status = "resuming_after_budget"
        if storage_failure:
            status = "incomplete"
        if unsupported and not work:
            status = "unsupported_media"
        counts = [len(row["source_frames"]) for row in sampled.values()]
        return {
            "status": status,
            "total_clips": len(ids) + unsupported,
            "sampled_clips": len(sampled),
            "reused_clips": sum(row.get("reused", False) for row in sampled.values()),
            "pending_clips": len(pending),
            "failed_clips": len(failures),
            "unsupported_clips": unsupported,
            "sampled_frames": sum(counts),
            "min_samples_per_sampled_clip": min(counts, default=0),
            "max_samples_per_sampled_clip": max(counts, default=0),
            "playback_reviewed_clips": 0,
            "report": self.report_url(grant, snapshot),
            "sampling": (
                "Stills at actual presentation times across every clip, including its first, "
                "middle and last frames."
            ),
            "next_step": {
                "resuming_after_budget": (
                    "The last batch reached its time limit. The Mac is resuming unfinished clips."
                ),
                "scanning": "The Mac is scanning. Call inventory again before choosing highlights.",
                "unsupported_media": (
                    "Some files are unsupported. Select a folder of supported clips or replace "
                    "the unsupported files before requesting whole-folder highlights."
                ),
                "incomplete": (
                    "Check disk space and the report. Restore unreadable sources and call "
                    "inventory again after one minute to retry."
                ),
                "complete": "Review candidate excerpts with audio before choosing highlights.",
            }[status],
        }

    def _scan(
        self,
        grant: str,
        directory: Path,
        clips: list[Clip],
        cancel: threading.Event,
        changes: dict[str, int],
        unsupported: int,
    ) -> None:
        from final_cut.editor import write_json

        # Give the first unfinished clip one full probe and decode on each resumed batch.
        deadline = time.monotonic() + max(900, 2 * _decode_seconds(clips[0]) + 60)

        def check_active() -> None:
            if time.monotonic() >= deadline:
                self.paused_snapshot = directory.name
                raise ScanCancelledError
            if cancel.is_set():
                raise ScanCancelledError
            try:
                self.editor.active(grant)
            except ValueError as exc:
                raise ScanCancelledError from exc

        legacy: dict[str, tuple[_SampleRow, Path]] | None = None
        ids = list(changes)
        path = directory / "coverage.json"
        try:
            with (
                self.editor.directory(grant) as (fd, _),
                still_samples.open_cache(self.editor.state) as cache,
            ):
                for index, clip in enumerate(clips, 1):
                    check_active()
                    position = f"clip {index} of {len(clips)} in this pass"
                    self.sampling_progress = directory, f"Checking saved samples · {position}"
                    with tempfile.TemporaryDirectory(dir=directory) as scratch:
                        sheet = Path(scratch) / "sheet.jpg"
                        try:
                            with media.source(
                                fd, clip.name, clip.fingerprint, clip.source_ctime_ns
                            ) as source:
                                if os.fstat(source.fileno()).st_ctime_ns != changes[clip.id]:
                                    raise ValueError("Source changed before sampling.")
                                digest = still_samples.reuse_digest(
                                    cache,
                                    directory.parent,
                                    clip.id,
                                    source,
                                    check_active,
                                    deadline - 2 * _decode_seconds(clip),
                                )
                                stored = still_samples.restore(cache, digest, sheet)
                                if stored is None and digest is not None:
                                    if legacy is None:
                                        legacy = _legacy_samples(self.editor.state, check_active)
                                    candidate = legacy.pop(digest, None)
                                    if candidate is not None:
                                        prior, jpeg = candidate
                                        check_active()
                                        still_samples.remember(
                                            cache, digest, prior.model_dump(), jpeg, legacy=True
                                        )
                                        check_active()
                                        stored = still_samples.restore(cache, digest, sheet)
                                if stored is None:
                                    self.sampling_progress = (
                                        directory,
                                        f"Sampling footage · {position}",
                                    )
                                    row = sample(source.fileno(), clip, sheet, check_active)
                                else:
                                    self.sampling_progress = (
                                        directory,
                                        f"Reusing verified samples · {position}",
                                    )
                                    row = {
                                        **stored,
                                        "sheet": clip.id + ".jpg",
                                        "editing_fps": clip.fps,
                                        "editing_frames": clip.frames,
                                        "reused": True,
                                    }
                            with media.source(
                                fd, clip.name, clip.fingerprint, clip.source_ctime_ns
                            ) as reopened:
                                if os.fstat(reopened.fileno()).st_ctime_ns != changes[clip.id]:
                                    raise ValueError("Source changed during sampling.")
                        except (OSError, ValueError, ArithmeticError):
                            row = {
                                "error": "Source changed or failed to decode. Restore and retry.",
                                "retry_after": time.time() + _RETRY_SECONDS,
                            }
                        with self.editor.grant_lock(grant, exclusive=True):
                            if cancel.is_set():
                                return
                            report = _load_report(path, ids, unsupported)
                            previous = report["clips"].get(clip.id, {})
                            if "error" in row and _sampled(directory, previous):
                                continue
                            if "sheet" in row:
                                sheet.replace(directory / row["sheet"])
                            report["clips"][clip.id] = row
                            write_json(path, report)
                        if "sheet" in row and not row.get("reused"):
                            still_samples.remember(cache, digest, row, directory / row["sheet"])
        except OSError:
            self.storage_retry = (directory.name, time.time() + _RETRY_SECONDS)
        except (ValueError, ScanCancelledError):
            # Grant suspension stops the job before it can publish.
            return
