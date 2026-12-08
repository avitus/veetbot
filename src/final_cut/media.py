"""Decode only pinned regular MOV/MP4 files in the selected directory."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import itertools
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from _thread import LockType
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

from PIL import Image, ImageDraw

from final_cut.plan import Clip, Shot, timecode_frames, validate
from final_cut.progress import completed, shot_counts


def editor_busy() -> dict[str, str]:
    return {
        "status": "editor_busy",
        "next_step": "Check the active progress link. Resume when it finishes.",
    }


@contextlib.contextmanager
def foreground_slot(lock: LockType | None) -> Iterator[bool]:
    if lock is None:
        yield True
    elif lock.acquire(blocking=False):
        try:
            yield True
        finally:
            lock.release()
    else:
        yield False


def environment() -> dict[str, str]:
    """Media decoders and local models need executable paths, never provider credentials."""
    return {
        k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL") if k in os.environ
    }


INVENTORY_TIMEOUT = "Inventory timed out. Select a smaller folder and inspect again."


def inventory_time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(INVENTORY_TIMEOUT)
    return remaining


# Leave time for cleanup and a definite reply inside the 300-second socket wait.
_MEDIA_BUDGET: ContextVar[tuple[float, str] | None] = ContextVar("media_budget", default=None)
JOB_STAGE: ContextVar[Callable[[str], None] | None] = ContextVar("job_stage", default=None)
EXCERPT_TIMEOUT = "Excerpt timed out. Try a shorter range or inspect a prepared clip."
PREVIEW_TIMEOUT = "Preview timed out. Retry to reuse completed editing copies or shorten the cut."


@contextlib.contextmanager
def reply_budget(message: str, seconds: int = 270) -> Iterator[None]:
    if _MEDIA_BUDGET.get() is not None:
        media_time_left()
        yield
        return
    token = _MEDIA_BUDGET.set((time.monotonic() + seconds, message))
    try:
        yield
    finally:
        _MEDIA_BUDGET.reset(token)


def in_reply_budget() -> bool:
    return _MEDIA_BUDGET.get() is not None


def media_time_left() -> float | None:
    budget = _MEDIA_BUDGET.get()
    if budget is None:
        return None
    deadline, message = budget
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError(message)
    return remaining


def acquire_lock(file: BinaryIO, mode: int) -> None:
    if _MEDIA_BUDGET.get() is None:
        fcntl.flock(file, mode)
        return
    while (remaining := media_time_left()) is not None:
        try:
            fcntl.flock(file, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(min(0.05, remaining))


def run(
    argv: list[str],
    fds: tuple[int, ...] = (),
    timeout: int = 180,
    *,
    deadline: float | None = None,
    env: dict[str, str] | None = None,
) -> bytes:
    budget = timeout if deadline is None else min(timeout, inventory_time_left(deadline))
    remaining = media_time_left()
    if remaining is not None:
        budget = min(remaining, budget)
    try:
        return subprocess.run(
            ["nice", "-n", "10", *argv] if JOB_STAGE.get() else argv,
            check=True,
            capture_output=True,
            timeout=budget,
            env=environment() if env is None else env,
            pass_fds=fds,
            stdin=subprocess.DEVNULL,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        operation = _MEDIA_BUDGET.get()
        if operation is not None and remaining is not None and remaining <= timeout:
            raise ValueError(operation[1]) from exc
        if deadline is not None:
            raise TimeoutError(INVENTORY_TIMEOUT) from exc
        raise ValueError(f"{Path(argv[0]).name} timed out on the Mac.") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{Path(argv[0]).name} failed or timed out on the Mac.") from exc


def source_args(fd: int) -> list[str]:
    return [
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        "mov",
        "-f",
        "mov",
        "-enable_drefs",
        "0",
        "-i",
        f"/dev/fd/{fd}",
    ]


def fingerprint(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def clip_id(grant: str, name: str, identity: str) -> str:
    return hashlib.sha256(f"{grant}/{name}/{identity}".encode()).hexdigest()[:32]


def source(
    directory: int, name: str, expected: str | None = None, ctime_ns: int | None = None
) -> BinaryIO:
    if name != Path(name).name or name.startswith("."):
        raise ValueError("Invalid source name.")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or (expected and fingerprint(info) != expected)
        or (ctime_ns is not None and info.st_ctime_ns != ctime_ns)
    ):
        os.close(fd)
        raise ValueError("A source changed. Restore it or select the folder again.")
    return os.fdopen(fd, "rb")


def probe(
    args: list[str], fds: tuple[int, ...] = (), *, deadline: float | None = None
) -> dict[str, Any]:
    return dict(
        json.loads(
            run(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", *args],
                fds,
                deadline=deadline,
            )
        )
    )


def inspect_clip(grant: str, directory: int, name: str, *, deadline: float | None = None) -> Clip:
    with source(directory, name) as file:
        fd = file.fileno()
        streams = probe(source_args(fd), (fd,), deadline=deadline)["streams"]
        info = fingerprint(os.fstat(fd))
    video = [s for s in streams if s["codec_type"] == "video"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if len(video) != 1 or len(audio) > 1:
        raise ValueError("Use one video track and at most one audio track.")
    v = video[0]
    fps = Fraction(v["r_frame_rate"])
    if (
        not 1 <= fps <= 120
        or v.get("color_transfer") in {"smpte2084", "arib-std-b67"}
        or v.get("field_order", "progressive") not in ("unknown", "progressive")
        or v.get("sample_aspect_ratio", "1:1") not in ("1:1", "N/A")
        or any(d.get("rotation") for d in v.get("side_data_list", []))
        or any(abs(float(s.get("start_time", 0))) > 0.0001 for s in [v, *audio])
    ):
        raise ValueError("Use progressive constant-rate, square-pixel clips with aligned tracks.")
    frames = int(v["nb_frames"])
    if not 0 < frames <= 1_000_000:
        raise ValueError("Unsupported source length.")
    # Average and nominal rates can agree even on a variable-rate recording.
    # Inspect presentation timestamps in display order, including B-frame sources.
    with source(directory, name, info) as file:
        fd = file.fileno()
        raw = run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_packets",
                "-show_entries",
                "packet=pts:packet_side_data=",
                "-of",
                "csv=p=0",
                *source_args(fd),
            ],
            (fd,),
            deadline=deadline,
        )
    pts = sorted(int(line.split(b",")[0]) for line in raw.splitlines() if line.strip())
    tick = Fraction(v["time_base"])
    # Compare in integer units to bound CPU time on million-frame sources.
    unit = tick.numerator * fps.numerator
    step = tick.denominator * fps.denominator
    end_tick = int(v["duration_ts"])
    if (
        len(pts) != frames
        or pts[0] != 0
        or pts[-1] >= end_tick
        or any(a == b for a, b in itertools.pairwise(pts))
    ):
        raise ValueError("Invalid or incomplete source presentation timestamps.")
    duration = end_tick * tick
    # The final sample can be partial. It must cover the last sample start
    # and end within one nominal frame of the expected grid boundary.
    off_grid = abs(duration * fps - frames) >= 1 or any(
        abs(t * unit - i * step) >= unit for i, t in enumerate(pts)
    )
    if deadline is not None:
        inventory_time_left(deadline)
    tc = v.get("tags", {}).get("timecode", "00:00:00:00")
    return Clip(
        id=clip_id(grant, name, info),
        name=name,
        fingerprint=info,
        fps=str(fps),
        source_duration=str(duration),
        off_grid=off_grid,
        frames=frames,
        origin=timecode_frames(tc, fps),
        width=v["width"],
        height=v["height"],
        channels=audio[0]["channels"] if audio else 0,
    )


def ffmpeg(args: list[str], fds: tuple[int, ...] = ()) -> bytes:
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-n", *args]
    if JOB_STAGE.get():
        return run(command, fds, timeout=3600)
    return run(command, fds)


def copy_fingerprint(clip: Clip, path: Path) -> str:
    receipt = json.loads((path.parent / "verified.json").read_bytes())
    if (
        receipt["source"] != clip.fingerprint
        or receipt.get("source_ctime_ns") != clip.source_ctime_ns
        or receipt["frames"] != clip.frames
        or receipt["fps"] != clip.fps
        or receipt["file"] != fingerprint(path.lstat())
    ):
        raise ValueError("The local editing copy changed. Restore it before using this edit.")
    return str(receipt["file"])


def prepare_copy(fd: int, clip: Clip, path: Path, *, excerpt_first: int | None = None) -> None:
    """Publish a verified master atomically. Concurrent requests reuse the winner."""
    path.parent.parent.mkdir(mode=0o700, exist_ok=True)
    with (path.parent.parent / (clip.id + ".lock")).open("a+b") as lock:
        acquire_lock(lock, fcntl.LOCK_EX)
        if path.parent.exists():
            copy_fingerprint(clip, path)
            return
        with tempfile.TemporaryDirectory(dir=path.parent.parent) as temp:
            work = Path(temp) / "ready"
            work.mkdir(mode=0o700)
            output = work / path.name
            first = excerpt_first or 0
            limit = []
            if excerpt_first is not None:
                # FFmpeg may finish the packet that crosses its file limit. Reserve space
                # for the muxer as well as the proxy and its verification pass.
                budget = min(256 * 1024**2, shutil.disk_usage(work).free // 4)
                if budget < 1024**2:
                    raise ValueError("Free space on the Mac or select a shorter excerpt.")
                limit = ["-fs", str(budget)]
            filters = (
                f"fps={clip.fps}:start_time=0:round=up,"
                "tpad=stop_mode=clone:stop=-1,"
                f"trim=start_frame={first}:end_frame={first + clip.frames},setpts=PTS-STARTPTS"
            )
            samples = round(clip.frames * 48000 / Fraction(clip.fps))
            start_sample = round(first * 48000 / Fraction(clip.fps))
            audio = (
                [
                    "-map",
                    "0:a:0",
                    "-af",
                    f"aresample=48000,apad,atrim=start_sample={start_sample}:"
                    f"end_sample={start_sample + samples},asetpts=PTS-STARTPTS",
                    "-c:a",
                    "pcm_s24le",
                ]
                if clip.channels
                else []
            )
            run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-xerror",
                    "-n",
                    "-threads",
                    "2",
                    "-filter_threads",
                    "2",
                    *source_args(fd),
                    "-map",
                    "0:v:0",
                    *audio,
                    "-map_metadata",
                    "-1",
                    "-vf",
                    filters,
                    "-r",
                    clip.fps,
                    "-fps_mode",
                    "cfr",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "4",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "16",
                    "-write_tmcd",
                    "0",
                    *limit,
                    str(output),
                ],
                (fd,),
                timeout=240,
            )
            if excerpt_first is not None and output.stat().st_size >= budget:
                raise ValueError("Excerpt reached its scratch limit. Select a shorter range.")
            streams = probe(["-i", str(output)])["streams"]
            video = streams[0]
            sound = [s for s in streams if s["codec_type"] == "audio"]
            if (
                int(video["nb_frames"]) != clip.frames
                or Fraction(video["avg_frame_rate"]) != Fraction(clip.fps)
                or int(video["duration_ts"]) * Fraction(video["time_base"])
                != clip.frames / Fraction(clip.fps)
                or (video["width"], video["height"]) != (clip.width, clip.height)
                or [s["channels"] for s in sound] != ([clip.channels] if clip.channels else [])
                or any(
                    int(s["duration_ts"]) * Fraction(s["time_base"]) != Fraction(samples, 48000)
                    for s in sound
                )
            ):
                raise ValueError("Local editing copy failed verification.")
            original = os.fstat(fd)
            if fingerprint(original) != clip.fingerprint or (
                clip.source_ctime_ns is not None and original.st_ctime_ns != clip.source_ctime_ns
            ):
                raise ValueError("The original changed while preparing its editing copy.")
            (work / "verified.json").write_text(
                json.dumps(
                    {
                        "source": clip.fingerprint,
                        "source_ctime_ns": clip.source_ctime_ns,
                        "frames": clip.frames,
                        "fps": clip.fps,
                        "file": fingerprint(output.stat()),
                    }
                )
            )
            work.rename(path.parent)


@contextlib.contextmanager
def inspection_clip(
    directory: int, clip: Clip, shot: Shot, work: Path
) -> Iterator[tuple[Clip, Shot]]:
    if not clip.working_file or Path(clip.working_file).is_file():
        yield clip, shot
        return
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        path = Path(scratch) / clip.id / (clip.id + ".mov")
        frames = shot.end - shot.first
        excerpt = clip.model_copy(update={"working_file": str(path), "frames": frames})
        with source(directory, clip.name, clip.fingerprint, clip.source_ctime_ns) as original:
            prepare_copy(original.fileno(), excerpt, path, excerpt_first=shot.first)
        yield excerpt, shot.model_copy(update={"first": 0, "end": frames})


@contextlib.contextmanager
def edit_source(directory: int, clip: Clip) -> Iterator[BinaryIO]:
    with source(directory, clip.name, clip.fingerprint, clip.source_ctime_ns) as original:
        if clip.working_file is None:
            yield original
            info = os.fstat(original.fileno())
            if fingerprint(info) != clip.fingerprint or (
                clip.source_ctime_ns is not None and info.st_ctime_ns != clip.source_ctime_ns
            ):
                raise ValueError("A source changed during encoding. Inspect the folder again.")
            return
        path = Path(clip.working_file)
        prepare_copy(original.fileno(), clip, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with source(parent, path.name, copy_fingerprint(clip, path)) as working:
                yield working
        finally:
            os.close(parent)


def sheet(fd: int, clip: Clip, first: int, end: int, output: Path, label_offset: int = 0) -> None:
    fps = Fraction(clip.fps)
    frames = sorted({first + (end - first - 1) * i // 7 for i in range(8)})
    canvas = Image.new("RGB", (4 * 240, 2 * 164), "#181818")
    draw = ImageDraw.Draw(canvas)
    for i, frame in enumerate(frames):
        os.lseek(fd, 0, os.SEEK_SET)
        data = ffmpeg(
            [
                "-ss",
                f"{float(frame / fps):.9f}",
                *source_args(fd),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=240:136:force_original_aspect_ratio=decrease",
                "-f",
                "image2pipe",
                "-c:v",
                "mjpeg",
                "pipe:1",
            ],
            (fd,),
        )
        with Image.open(io.BytesIO(data)) as image:
            x, y = (i % 4) * 240, (i // 4) * 164
            canvas.paste(image, (x, y))
            label = frame + label_offset
            draw.text((x + 3, y + 139), f"Frame {label}   {float(label / fps):.3f}s", fill="white")
    canvas.save(output, "JPEG", quality=88)


def render(
    directory: int, shots: list[Shot], clips: dict[str, Clip], movie: Path, *, proxy: bool = False
) -> None:
    stage = None if proxy else JOB_STAGE.get()
    fps = validate(shots, clips)
    first_clip = clips[shots[0].clip]
    inputs: list[str] = []
    filters: list[str] = []
    fds: list[int] = []
    with contextlib.ExitStack() as stack:
        for i, s in enumerate(shots):
            if stage:
                stage(f"Preparing preview · shot {i + 1} of {len(shots)}")
            c = clips[s.clip]
            fd = stack.enter_context(edit_source(directory, c)).fileno()
            fds.append(fd)
            inputs.extend(["-threads", "1", *source_args(fd)])
            scale = ",scale=-2:360" if proxy else ""
            if not proxy and (c.width, c.height) != (first_clip.width, first_clip.height):
                w, h = first_clip.width, first_clip.height
                scale = (
                    f",scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
                )
            filters.append(
                f"[{i}:v:0]trim=start_frame={s.first}:end_frame={s.end},"
                f"settb=expr={fps.denominator}/{fps.numerator},setpts=N{scale},setsar=1[v{i}]"
            )
            start, end = (round(n * 48000 / fps) for n in (s.first, s.end))
            n_samples = round((s.end - s.first) * 48000 / fps)
            if c.channels:
                a = (
                    f"[{i}:a:0]aresample=48000,aformat=channel_layouts=stereo,"
                    f"atrim=start_sample={start}:end_sample={end},asetpts=PTS-STARTPTS,"
                    f"apad,atrim=end_sample={n_samples},volume={s.gain_db:g}dB"
                )
            else:
                a = f"anullsrc=r=48000:cl=stereo,atrim=end_sample={n_samples}"
            for direction, n in (("in", s.fade_in), ("out", s.fade_out)):
                if n:
                    duration = round(n * 48000 / fps)
                    offset = 0 if direction == "in" else n_samples - duration
                    a += f",afade=t={direction}:ss={offset}:ns={duration}"
            filters.append(a + f"[a{i}]")
        for label, flags in (("v", "v=1:a=0"), ("a", "v=0:a=1")):
            joins = "".join(f"[{label}{i}]" for i in range(len(shots)))
            chain = joins + f"concat=n={len(shots)}:{flags}"
            if label == "v":
                chain += f",settb=expr={fps.denominator}/{fps.numerator},setpts=N"
            filters.append(chain + f"[{label}]")
        if stage:
            completed("Prepared preview", shot_counts(shots))
            stage(f"Rendering preview · {shot_counts(shots)}")
        ffmpeg(
            [
                *inputs,
                "-filter_complex_threads",
                "2",
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[v]",
                "-map",
                "[a]",
                "-map_metadata",
                "-1",
                "-write_tmcd",
                "0",
                "-r",
                str(fps),
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "libx264",
                "-threads:v",
                "2",
                "-preset",
                "veryfast",
                "-crf",
                "23" if proxy else "18",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(movie),
            ],
            tuple(fds),
        )
    if stage:
        completed("Rendered preview", shot_counts(shots))
        stage(f"Verifying picture and audio · {shot_counts(shots)}")
    expected = sum(s.end - s.first for s in shots)
    streams = probe(["-i", str(movie)])["streams"]
    if [stream["codec_type"] for stream in streams] != ["video", "audio"]:
        raise ValueError("Movie verification requires one video track and one audio track.")
    video, audio = streams
    if (
        int(video["nb_frames"]) != expected
        or Fraction(video["avg_frame_rate"]) != fps
        or abs(Fraction(audio["duration"]) - expected / fps) > 1 / fps
    ):
        raise ValueError("Movie verification failed on frame count, frame rate or audio duration.")
    ffmpeg(
        [
            "-xerror",
            "-threads",
            "2",
            "-i",
            str(movie),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-f",
            "null",
            "-",
        ]
    )
